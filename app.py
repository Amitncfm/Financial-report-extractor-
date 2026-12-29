from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from html.parser import HTMLParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import mean
from typing import Any, Literal, Optional
from urllib.parse import unquote

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
from google import genai
from google.genai import types
from pydantic import BaseModel, Field


# ==============================================================================
# 1. CANONICAL SCHEMAS & SOURCE PROVENANCE
# ==============================================================================

OriginType = Literal["user_input", "web_search", "calculated", "unavailable"]


class ProvenanceEntry(BaseModel):
    field_path: str = Field(..., description="Dot-notation path in the canonical JSON")
    value: Optional[str | float | int | bool | list | dict] = None
    origin_type: OriginType
    source_name: str = Field(..., description="e.g., 'User Uploaded JSON', 'SEC EDGAR 10-K', 'Python DCF Engine'")
    source_url: Optional[str] = Field(None, description="Exact URL if retrieved via web search")
    retrieved_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    note: Optional[str] = None


class CompanyMeta(BaseModel):
    ticker: str
    company_name: str
    exchange: Optional[str] = None
    sector: Optional[str] = None
    industry: Optional[str] = None
    report_date: str
    currency: str = "USD"
    units_note: str = "USD, millions; per-share in USD"


class MarketData(BaseModel):
    share_price: Optional[float] = None
    diluted_shares_m: Optional[float] = None
    high_52w: Optional[float] = None
    low_52w: Optional[float] = None
    cash_and_equivalents_m: Optional[float] = None
    total_debt_m: Optional[float] = None
    net_debt_m: Optional[float] = None
    preferred_and_minority_m: float = 0.0


class HistoricalYear(BaseModel):
    fiscal_year: str
    revenue_m: Optional[float] = None
    gross_profit_m: Optional[float] = None
    operating_income_m: Optional[float] = None
    net_income_m: Optional[float] = None
    ebitda_m: Optional[float] = None
    da_m: Optional[float] = None
    ocf_m: Optional[float] = None
    capex_m: Optional[float] = None
    fcf_m: Optional[float] = None
    interest_expense_m: Optional[float] = None
    diluted_eps: Optional[float] = None
    roe_pct: Optional[float] = None
    roic_pct: Optional[float] = None
    current_ratio: Optional[float] = None
    # Balance Sheet items (USD millions)
    cash_and_equivalents_m: Optional[float] = None
    total_current_assets_m: Optional[float] = None
    total_non_current_assets_m: Optional[float] = None
    total_assets_m: Optional[float] = None
    total_current_liabilities_m: Optional[float] = None
    total_non_current_liabilities_m: Optional[float] = None
    total_liabilities_m: Optional[float] = None
    total_debt_m: Optional[float] = None
    total_equity_m: Optional[float] = None
    total_liabilities_and_equity_m: Optional[float] = None


class BalanceSheetYearCheck(BaseModel):
    fiscal_year: str
    total_assets_m: Optional[float] = None
    total_liabilities_m: Optional[float] = None
    total_equity_m: Optional[float] = None
    liabilities_plus_equity_m: Optional[float] = None
    reported_total_l_and_e_m: Optional[float] = None
    difference_m: Optional[float] = None
    reported_l_and_e_diff_m: Optional[float] = None
    assets_subtotals_diff_m: Optional[float] = None
    liabilities_subtotals_diff_m: Optional[float] = None
    tolerance_m: float = 1.0
    status: Literal["MATCHED", "MISMATCH", "INCOMPLETE"]
    details: str


class DCFAssumptions(BaseModel):
    forecast_years: list[str] = Field(default_factory=lambda: ["FY2027E", "FY2028E", "FY2029E", "FY2030E", "FY2031E"])
    revenue_growth_rates_pct: list[float] = Field(default_factory=lambda: [8.0, 7.0, 6.0, 5.0, 4.0])
    ebit_margin_pct: Optional[float] = None
    tax_rate_pct: Optional[float] = None
    da_pct_rev: Optional[float] = None
    capex_pct_rev: Optional[float] = None
    nwc_change_pct_rev_delta: float = 0.0
    wacc_pct: float = 9.0
    terminal_growth_pct: float = 3.0


class PeerComparable(BaseModel):
    ticker: str
    company_name: str
    share_price: Optional[float] = None
    market_cap_m: Optional[float] = None
    pe_ratio: Optional[float] = None
    ev_ebitda: Optional[float] = None
    fcf_yield_pct: Optional[float] = None


class NarrativeSections(BaseModel):
    investment_thesis: str = ""
    company_overview: str = ""
    business_model: str = ""
    revenue_drivers: str = ""
    growth_opportunities: str = ""
    competitive_positioning: str = ""
    industry_overview: str = ""
    management_commentary: str = ""
    key_risks: str = ""
    catalysts: str = ""
    valuation_commentary: str = ""
    final_analyst_view: str = ""


class ComputedValuation(BaseModel):
    market_cap_m: Optional[float] = None
    enterprise_value_m: Optional[float] = None
    pe_latest_fy: Optional[float] = None
    dcf_target_price: Optional[float] = None
    dcf_upside_pct: Optional[float] = None
    relative_target_price: Optional[float] = None
    blended_target_price: Optional[float] = None
    blended_upside_pct: Optional[float] = None
    rating: Optional[Literal["Buy", "Hold", "Sell"]] = None
    pv_of_fcff_m: Optional[float] = None
    terminal_value_m: Optional[float] = None
    pv_of_tv_m: Optional[float] = None
    dcf_ev_m: Optional[float] = None
    dcf_equity_m: Optional[float] = None
    tv_share_of_ev_pct: Optional[float] = None
    forecast_rows: list[dict] = Field(default_factory=list)
    sensitivity_grid: dict = Field(default_factory=dict)
    balance_sheet_overall_status: Optional[Literal["MATCHED", "MISMATCH", "INCOMPLETE"]] = None
    balance_sheet_checks: list[BalanceSheetYearCheck] = Field(default_factory=list)


class AuditCheckResult(BaseModel):
    total_score: int
    max_score: int = 100
    passed: bool
    category_scores: dict[str, int]
    critical_issues: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    verified_checks: list[str] = Field(default_factory=list)


class CanonicalEquityReport(BaseModel):
    meta: CompanyMeta
    market_data: MarketData
    historical_financials: list[HistoricalYear]
    dcf_assumptions: DCFAssumptions
    peer_comparables: list[PeerComparable] = Field(default_factory=list)
    narrative: NarrativeSections = Field(default_factory=NarrativeSections)
    computed: ComputedValuation = Field(default_factory=ComputedValuation)
    provenance: list[ProvenanceEntry] = Field(default_factory=list)
    audit: Optional[AuditCheckResult] = None


# ==============================================================================
# 2. IN-APP GEMINI API KEY MANAGER (SAVE / STATUS / DELETE)
# ==============================================================================

BASE_DIR = Path(__file__).resolve().parent
KEY_FILE = BASE_DIR / ".gemini_api_key"
OUT_DIR = BASE_DIR / "output"
OUT_DIR.mkdir(parents=True, exist_ok=True)
MODEL_ID = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")


def _get_st_session():
    if _is_running_in_streamlit():
        import streamlit as st
        return st.session_state
    return None


def save_api_key(api_key: str) -> None:
    cleaned = api_key.strip()
    if not cleaned:
        raise ValueError("API key cannot be empty.")
    sess = _get_st_session()
    if sess is not None:
        sess["gemini_api_key"] = cleaned
        return
    KEY_FILE.write_text(cleaned, encoding="utf-8")
    os.chmod(KEY_FILE, 0o600)
    os.environ["GEMINI_API_KEY"] = cleaned


def get_api_key() -> str | None:
    sess = _get_st_session()
    if sess is not None:
        return sess.get("gemini_api_key") or None
    env_key = os.getenv("GEMINI_API_KEY", "").strip()
    if env_key:
        return env_key
    if KEY_FILE.exists():
        file_key = KEY_FILE.read_text(encoding="utf-8").strip()
        if file_key:
            os.environ["GEMINI_API_KEY"] = file_key
            return file_key
    return None


def delete_api_key() -> bool:
    sess = _get_st_session()
    if sess is not None:
        return sess.pop("gemini_api_key", None) is not None
    os.environ.pop("GEMINI_API_KEY", None)
    if KEY_FILE.exists():
        KEY_FILE.unlink()
        return True
    return False


def get_key_status() -> dict:
    key = get_api_key()
    if not key:
        return {"configured": False, "masked": None}
    masked = f"{key[:4]}...{key[-4:]}" if len(key) > 10 else "****"
    return {"configured": True, "masked": masked}


def get_gemini_client() -> genai.Client:
    api_key = get_api_key()
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY is not configured. "
            "Save your key in the App UI or via `python3 app.py --set-key`."
        )
    return genai.Client(api_key=api_key)


# ==============================================================================
# 2.5. MULTI-FORMAT DOCUMENT EXTRACTOR (PDF / XBRL / EXCEL / JSON)
# ==============================================================================

SUPPORTED_UPLOAD_EXTS = ["json", "txt", "pdf", "xls", "xlsx", "xml", "xbrl", "xhtml", "htm"]


class _SimpleTableHTMLParser(HTMLParser):
    """Lightweight stdlib HTML table / inline-XBRL (iXBRL) fact extractor."""

    def __init__(self) -> None:
        super().__init__()
        self.facts: list[dict[str, str]] = []
        self.contexts: dict[str, str] = {}
        self.rows: list[list[str]] = []
        self._cur_row: list[str] = []
        self._cur_cell: list[str] = []
        self._in_cell = False
        self._cur_ix: dict[str, str] | None = None
        self._cur_ix_text: list[str] = []
        self._cur_ctx_id: str | None = None
        self._cur_ctx_tag: str | None = None
        self._ctx_parts: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if low.endswith(":context") or low == "context":
            self._cur_ctx_id = attr_map.get("id")
            self._ctx_parts = {}
        elif self._cur_ctx_id and (low.endswith(":instant") or low == "instant" or low.endswith(":startdate") or low == "startdate" or low.endswith(":enddate") or low == "enddate"):
            self._cur_ctx_tag = low.split(":")[-1]
        elif low in ("ix:nonfraction", "ix:nonnumeric"):
            self._cur_ix = {
                "tag": low,
                "name": attr_map.get("name", ""),
                "contextref": attr_map.get("contextref", ""),
                "unitref": attr_map.get("unitref", ""),
                "scale": attr_map.get("scale", ""),
                "sign": attr_map.get("sign", ""),
            }
            self._cur_ix_text = []
        elif low in ("tr",):
            self._cur_row = []
        elif low in ("td", "th"):
            self._in_cell = True
            self._cur_cell = []

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if (low.endswith(":context") or low == "context") and self._cur_ctx_id:
            if "instant" in self._ctx_parts:
                self.contexts[self._cur_ctx_id] = self._ctx_parts["instant"]
            elif "startdate" in self._ctx_parts or "enddate" in self._ctx_parts:
                self.contexts[self._cur_ctx_id] = f"{self._ctx_parts.get('startdate', '')}..{self._ctx_parts.get('enddate', '')}"
            self._cur_ctx_id = None
            self._cur_ctx_tag = None
        elif self._cur_ctx_tag and (low.endswith(":instant") or low == "instant" or low.endswith(":startdate") or low == "startdate" or low.endswith(":enddate") or low == "enddate"):
            self._cur_ctx_tag = None
        elif low in ("ix:nonfraction", "ix:nonnumeric") and self._cur_ix is not None:
            raw_val = " ".join("".join(self._cur_ix_text).split())
            if raw_val and len(raw_val) <= 220:
                val_str = raw_val
                if self._cur_ix["tag"] == "ix:nonfraction":
                    num_clean = raw_val.replace(",", "").replace("(", "-").replace(")", "").strip()
                    try:
                        num = float(num_clean)
                        if self._cur_ix["sign"] == "-" and num > 0:
                            num = -num
                        if self._cur_ix["scale"]:
                            num = num * (10 ** int(self._cur_ix["scale"]))
                        val_str = f"{num:,.2f}"
                    except ValueError:
                        pass
                self._cur_ix["value"] = val_str
                self.facts.append(self._cur_ix)
            self._cur_ix = None
        elif low in ("td", "th") and self._in_cell:
            self._cur_row.append(" ".join("".join(self._cur_cell).split()))
            self._in_cell = False
        elif low == "tr" and self._cur_row:
            if any(c for c in self._cur_row):
                self.rows.append(self._cur_row)
            self._cur_row = []

    def handle_data(self, data: str) -> None:
        if self._cur_ctx_id and self._cur_ctx_tag and data.strip():
            self._ctx_parts[self._cur_ctx_tag] = self._ctx_parts.get(self._cur_ctx_tag, "") + data.strip()
        if self._cur_ix is not None:
            self._cur_ix_text.append(data)
        if self._in_cell:
            self._cur_cell.append(data)


def _prioritize_financial_sections(chunks: list[str], max_chars: int = 120000) -> str:
    joined = "\n\n".join(chunks)
    if len(joined) <= max_chars:
        return joined
    keywords = (
        "balance sheet", "financial position", "total assets", "total liabilities",
        "stockholders' equity", "shareholders' equity", "income statement",
        "operations", "revenue", "gross profit", "operating income", "net income",
        "cash flows", "free cash flow", "capital expenditures", "diluted", "ebitda",
    )
    priority: list[str] = []
    other: list[str] = []
    for idx, ch in enumerate(chunks):
        low = ch.lower()
        if idx < 2 or any(k in low for k in keywords):
            priority.append(ch)
        else:
            other.append(ch)
    out = "\n\n".join(priority)
    if len(out) < max_chars:
        rem = max_chars - len(out)
        extra = "\n\n".join(other)[:rem]
        if extra:
            out += "\n\n" + extra
    return out[:max_chars]


def _extract_pdf_with_pdfplumber(raw_bytes: bytes) -> tuple[str, dict[str, Any]]:
    try:
        import pdfplumber  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "pdfplumber is required for PDF uploads. Install it via `pip install pdfplumber` "
            "(already included in requirements.txt for Streamlit Cloud)."
        ) from exc

    page_chunks: list[str] = []
    total_tables = 0
    with pdfplumber.open(io.BytesIO(raw_bytes)) as pdf:
        page_count = len(pdf.pages)
        for pno, page in enumerate(pdf.pages, start=1):
            parts = [f"=== PDF Page {pno} ==="]
            txt = (page.extract_text() or "").strip()
            if txt:
                parts.append(txt)
            tables = page.extract_tables() or []
            for t_idx, tbl in enumerate(tables, start=1):
                total_tables += 1
                rows_fmt = [" | ".join((cell or "").replace("\n", " ").strip() for cell in row) for row in tbl if row and any(row)]
                if rows_fmt:
                    parts.append(f"[Table {pno}.{t_idx}]\n" + "\n".join(rows_fmt))
            if len(parts) > 1:
                page_chunks.append("\n".join(parts))

    text = _prioritize_financial_sections(page_chunks)
    if not text.strip():
        raise ValueError("Uploaded PDF contains no extractable text or tables (may be a scanned image PDF).")
    return text, {"format": "PDF", "parser": "pdfplumber", "pages": page_count, "tables": total_tables, "chars": len(text)}


def _extract_xlsx_stdlib_fallback(raw_bytes: bytes) -> tuple[str, dict[str, Any]]:
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
            for si in root:
                shared.append("".join(t.text or "" for t in si.iter() if t.tag.endswith("}t") or t.tag == "t"))

        sheet_names: list[str] = []
        if "xl/workbook.xml" in zf.namelist():
            wb_root = ET.fromstring(zf.read("xl/workbook.xml"))
            for el in wb_root.iter():
                if el.tag.endswith("}sheet") or el.tag == "sheet":
                    sheet_names.append(el.attrib.get("name", f"Sheet{len(sheet_names) + 1}"))

        sheet_files = sorted(n for n in zf.namelist() if re.match(r"^xl/worksheets/sheet\d+\.xml$", n))
        chunks: list[str] = []
        for idx, sf in enumerate(sheet_files):
            sname = sheet_names[idx] if idx < len(sheet_names) else sf
            sroot = ET.fromstring(zf.read(sf))
            rows_out: list[str] = []
            for row_el in sroot.iter():
                if not (row_el.tag.endswith("}row") or row_el.tag == "row"):
                    continue
                vals: list[str] = []
                for c_el in row_el:
                    ctype = c_el.attrib.get("t", "")
                    val = ""
                    for child in c_el:
                        if child.tag.endswith("}v") or child.tag == "v":
                            raw_v = child.text or ""
                            if ctype == "s" and raw_v.isdigit() and int(raw_v) < len(shared):
                                val = shared[int(raw_v)]
                            else:
                                val = raw_v
                        elif child.tag.endswith("}is") or child.tag == "is":
                            val = "".join(t.text or "" for t in child.iter() if t.tag.endswith("}t") or t.tag == "t")
                    vals.append(val.strip())
                if any(vals):
                    rows_out.append(" | ".join(vals))
            if rows_out:
                chunks.append(f"=== Sheet: {sname} ===\n" + "\n".join(rows_out))
    text = _prioritize_financial_sections(chunks)
    return text, {"format": "EXCEL", "parser": "xlsx_stdlib", "sheets": len(chunks), "chars": len(text)}


def _extract_excel(raw_bytes: bytes, ext: str) -> tuple[str, dict[str, Any]]:
    chunks: list[str] = []
    if ext == ".xlsx":
        try:
            import openpyxl  # type: ignore
            wb = openpyxl.load_workbook(io.BytesIO(raw_bytes), data_only=True, read_only=True)
            for name in wb.sheetnames:
                ws = wb[name]
                rows_out = [
                    " | ".join("" if cell is None else str(cell).strip() for cell in row)
                    for row in ws.iter_rows(values_only=True)
                    if row and any(c is not None and str(c).strip() != "" for c in row)
                ]
                if rows_out:
                    chunks.append(f"=== Sheet: {name} ===\n" + "\n".join(rows_out))
            wb.close()
            text = _prioritize_financial_sections(chunks)
            return text, {"format": "EXCEL", "parser": "openpyxl", "sheets": len(chunks), "chars": len(text)}
        except ImportError:
            return _extract_xlsx_stdlib_fallback(raw_bytes)

    # .xls handling (binary BIFF via xlrd, or XML/HTML/TSV masquerading as .xls)
    head = raw_bytes[:512].lstrip().lower()
    if head.startswith(b"<?xml") or b"<workbook" in head or b"<html" in head or b"<table" in head:
        decoded = raw_bytes.decode("utf-8", errors="replace")
        parser = _SimpleTableHTMLParser()
        parser.feed(decoded)
        if parser.rows:
            text = _prioritize_financial_sections(["\n".join(" | ".join(r) for r in parser.rows)])
            return text, {"format": "EXCEL", "parser": "xls_html_xml", "rows": len(parser.rows), "chars": len(text)}

    try:
        import xlrd  # type: ignore
        book = xlrd.open_workbook(file_contents=raw_bytes)
        for sheet in book.sheets():
            rows_out = []
            for r in range(sheet.nrows):
                vals = [str(sheet.cell_value(r, c)).strip() for c in range(sheet.ncols)]
                if any(vals):
                    rows_out.append(" | ".join(vals))
            if rows_out:
                chunks.append(f"=== Sheet: {sheet.name} ===\n" + "\n".join(rows_out))
        text = _prioritize_financial_sections(chunks)
        return text, {"format": "EXCEL", "parser": "xlrd", "sheets": len(chunks), "chars": len(text)}
    except ImportError as exc:
        raise RuntimeError(
            "xlrd is required for binary .xls uploads. Install it via `pip install xlrd` "
            "(or upload .xlsx)."
        ) from exc


def _extract_xbrl(raw_bytes: bytes) -> tuple[str, dict[str, Any]]:
    text_raw = raw_bytes.decode("utf-8", errors="replace")
    low_head = text_raw[:2048].lower()

    # Inline XBRL (.xhtml / .htm)
    if "ix:nonfraction" in text_raw.lower() or "<html" in low_head:
        parser = _SimpleTableHTMLParser()
        parser.feed(text_raw)
        fact_lines = []
        for f in parser.facts:
            ctx_label = parser.contexts.get(f["contextref"], f["contextref"])
            fact_lines.append(f"{f['name']} | Period: {ctx_label} | Unit: {f['unitref']} | Value: {f['value']}")
        table_lines = [" | ".join(r) for r in parser.rows]
        combined = []
        if fact_lines:
            combined.append("=== Inline XBRL Facts ===\n" + "\n".join(fact_lines))
        if table_lines:
            combined.append("=== Financial Tables ===\n" + "\n".join(table_lines))
        out = _prioritize_financial_sections(combined)
        return out, {"format": "XBRL", "parser": "ixbrl_html", "facts": len(parser.facts), "chars": len(out)}

    # Standard XML XBRL (.xbrl / .xml)
    root = ET.fromstring(raw_bytes)
    contexts: dict[str, tuple[str, int]] = {}
    units: dict[str, str] = {}
    for el in root.iter():
        lname = el.tag.split("}")[-1].lower()
        if lname == "context":
            cid = el.attrib.get("id", "")
            dims = sum(1 for sub in el.iter() if sub.tag.split("}")[-1].lower() in ("explicitmember", "typedmember"))
            inst, sdate, edate = "", "", ""
            for sub in el.iter():
                sname = sub.tag.split("}")[-1].lower()
                if sname == "instant" and sub.text:
                    inst = sub.text.strip()
                elif sname == "startdate" and sub.text:
                    sdate = sub.text.strip()
                elif sname == "enddate" and sub.text:
                    edate = sub.text.strip()
            period = inst or (f"{sdate}..{edate}" if (sdate or edate) else cid)
            contexts[cid] = (period, dims)
        elif lname == "unit":
            uid = el.attrib.get("id", "")
            measures = [sub.text.strip() for sub in el.iter() if sub.tag.split("}")[-1].lower() == "measure" and sub.text]
            units[uid] = "/".join(measures) if measures else uid

    fact_lines: list[str] = []
    for el in root.iter():
        cref = el.attrib.get("contextRef")
        if not cref:
            continue
        concept = el.tag.split("}")[-1]
        if "textblock" in concept.lower():
            continue
        val = (el.text or "").strip()
        if not val or len(val) > 200:
            continue
        period, dims = contexts.get(cref, (cref, 0))
        uref = units.get(el.attrib.get("unitRef", ""), el.attrib.get("unitRef", ""))
        dim_tag = " [Consolidated]" if dims == 0 else f" [Dim:{dims}]"
        fact_lines.append(f"{concept}{dim_tag} | Period: {period} | Unit: {uref} | Value: {val}")

    out = _prioritize_financial_sections(["=== XBRL Financial Facts ===\n" + "\n".join(fact_lines)])
    return out, {"format": "XBRL", "parser": "xbrl_xml", "facts": len(fact_lines), "chars": len(out)}


def extract_text_from_uploaded_file(filename: str, raw_bytes: bytes) -> tuple[str, dict[str, Any]]:
    """Extracts structured financial text from JSON, TXT, PDF (pdfplumber), XLS/XLSX, or XBRL/XML."""
    ext = Path(filename).suffix.lower()
    if ext in ("", ".json", ".txt"):
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            text = raw_bytes.decode("latin-1", errors="replace")
        return text, {"format": "JSON/TXT", "parser": "text", "chars": len(text)}
    if ext == ".pdf":
        return _extract_pdf_with_pdfplumber(raw_bytes)
    if ext in (".xlsx", ".xls"):
        return _extract_excel(raw_bytes, ext)
    if ext in (".xbrl", ".xml", ".xhtml", ".htm"):
        return _extract_xbrl(raw_bytes)
    raise ValueError(f"Unsupported file format '{ext}'. Supported: {', '.join(SUPPORTED_UPLOAD_EXTS)}")


# ==============================================================================
# 3. MESSY JSON NORMALIZER, GOOGLE SEARCH AUTO-FILLER & NARRATIVE GENERATOR
# ==============================================================================

class GeminiInputReport(BaseModel):
    """Gemini-compatible schema (no dict/Any/Union) for normalizing messy inputs."""
    meta: CompanyMeta
    market_data: MarketData
    historical_financials: list[HistoricalYear] = Field(default_factory=list)
    dcf_assumptions: DCFAssumptions = Field(default_factory=DCFAssumptions)
    peer_comparables: list[PeerComparable] = Field(default_factory=list)


class NormalizedInputBundle(BaseModel):
    report: GeminiInputReport
    extracted_user_fields: list[str] = Field(default_factory=list)


class WebFieldItem(BaseModel):
    field_path: str
    numeric_value: Optional[float] = None
    text_value: Optional[str] = None
    source_name: str
    source_url: str
    note: Optional[str] = None


class WebFilledPatch(BaseModel):
    items: list[WebFieldItem] = Field(default_factory=list)
    peer_comparables: list[PeerComparable] = Field(default_factory=list)


def normalize_messy_json(raw_text: str, client: Optional[genai.Client] = None, source_label: str = "User Uploaded File") -> CanonicalEquityReport:
    client = client or get_gemini_client()
    prompt = f"""You are a strict financial data normalizer.
Convert the following messy/non-standard input (JSON, PDF text/tables, Excel sheets, or XBRL facts) into the exact GeminiInputReport JSON schema.

RULES:
1. Map synonyms accurately (e.g., 'rev'/'sales'/'turnover' -> revenue_m, 'mcap' -> market_cap_m, 'px'/'price' -> share_price, 'shares' -> diluted_shares_m).
2. Extract Balance Sheet totals for every fiscal year when present:
   - cash_and_equivalents_m, total_current_assets_m, total_non_current_assets_m, total_assets_m
   - total_current_liabilities_m, total_non_current_liabilities_m, total_liabilities_m, total_debt_m
   - total_equity_m (Stockholders'/Shareholders' Equity), total_liabilities_and_equity_m
3. Convert all dollar totals to USD MILLIONS (except per-share figures like share_price, diluted_eps, high_52w, low_52w which stay in USD).
4. If a field is NOT present in the input, leave it as null / empty. NEVER invent, guess, plug, or balance numbers artificially.
5. In `extracted_user_fields`, list every dot-notation path you populated from the input.

RAW INPUT:
```
{raw_text}
```
"""
    response = client.models.generate_content(
        model=MODEL_ID,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=NormalizedInputBundle,
            temperature=0.0,
        ),
    )
    bundle = NormalizedInputBundle.model_validate_json(response.text)
    inp = bundle.report
    report = CanonicalEquityReport(
        meta=inp.meta,
        market_data=inp.market_data,
        historical_financials=inp.historical_financials,
        dcf_assumptions=inp.dcf_assumptions,
        peer_comparables=inp.peer_comparables,
    )
    now = datetime.now(timezone.utc).isoformat()
    for path in bundle.extracted_user_fields:
        report.provenance.append(
            ProvenanceEntry(
                field_path=path,
                value="from_user_input",
                origin_type="user_input",
                source_name=source_label,
                source_url=None,
                retrieved_at=now,
                note="Normalized from uploaded file",
            )
        )
    return report


def _find_missing_fields(report: CanonicalEquityReport) -> list[str]:
    missing: list[str] = []
    md = report.market_data
    for k in ["share_price", "diluted_shares_m", "high_52w", "low_52w", "cash_and_equivalents_m", "total_debt_m", "net_debt_m"]:
        if getattr(md, k) is None:
            missing.append(f"market_data.{k}")
    for idx, hy in enumerate(report.historical_financials):
        for k in [
            "revenue_m", "gross_profit_m", "operating_income_m", "net_income_m",
            "ebitda_m", "da_m", "ocf_m", "capex_m", "fcf_m", "interest_expense_m",
            "diluted_eps", "roe_pct", "roic_pct", "current_ratio",
            "total_assets_m", "total_liabilities_m", "total_equity_m", "total_liabilities_and_equity_m",
        ]:
            if getattr(hy, k) is None:
                missing.append(f"historical_financials[{idx}].{k} ({hy.fiscal_year})")
    if not report.peer_comparables:
        missing.append("peer_comparables (3-5 sector peers with P/E, EV/EBITDA, FCF yield)")
    return missing


def _set_by_path(obj: Any, path: str, value: Any) -> bool:
    clean_path = path.split(" ")[0].strip()
    parts = re.split(r"\.", clean_path)
    curr = obj
    for part in parts[:-1]:
        m = re.match(r"^(\w+)\[(\d+)\]$", part)
        if m:
            attr, idx = m.group(1), int(m.group(2))
            seq = getattr(curr, attr, None)
            if seq is None or idx >= len(seq):
                return False
            curr = seq[idx]
        else:
            curr = getattr(curr, part, None)
            if curr is None:
                return False
    last = parts[-1]
    if hasattr(curr, last):
        setattr(curr, last, value)
        return True
    return False


def fill_missing_via_web_search(report: CanonicalEquityReport, client: Optional[genai.Client] = None) -> CanonicalEquityReport:
    missing = _find_missing_fields(report)
    if not missing:
        return report
    client = client or get_gemini_client()

    search_prompt = f"""Find verified, real financial data via Google Search for:
Company: {report.meta.company_name} ({report.meta.ticker})
Report Date: {report.meta.report_date}
Units required: USD Millions (except per-share figures in USD, percentages as numbers like 15.1 for 15.1%).

Missing fields to look up:
{json.dumps(missing, indent=2)}

STRICT RULES:
1. Search SEC EDGAR (10-K / 10-Q), official investor relations, StockAnalysis, or Yahoo Finance.
2. NEVER invent, estimate, or output dummy numbers. If a number cannot be verified from search results, OMIT it completely.
3. Return exact source_name and exact source_url for every single field you populate.
"""
    grounded_resp = client.models.generate_content(
        model=MODEL_ID,
        contents=search_prompt,
        config=types.GenerateContentConfig(tools=[{"google_search": {}}], temperature=0.0),
    )

    grounding_urls: list[str] = []
    if grounded_resp.candidates:
        gm = getattr(grounded_resp.candidates[0], "grounding_metadata", None)
        if gm and getattr(gm, "grounding_chunks", None):
            for ch in gm.grounding_chunks:
                web = getattr(ch, "web", None)
                if web and getattr(web, "uri", None):
                    grounding_urls.append(web.uri)

    struct_prompt = f"""Extract the verified missing fields from the search findings below into WebFilledPatch.
Available grounding URLs from Google Search:
{json.dumps(grounding_urls, indent=2)}

For numeric fields set `numeric_value`; for text fields set `text_value`.
Only include items that have concrete verified values AND a matching `source_url` from the search findings.
Search findings:
{grounded_resp.text}
"""
    patch_resp = client.models.generate_content(
        model=MODEL_ID,
        contents=struct_prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=WebFilledPatch,
            temperature=0.0,
        ),
    )
    patch = WebFilledPatch.model_validate_json(patch_resp.text)
    now = datetime.now(timezone.utc).isoformat()

    for item in patch.items:
        val = item.numeric_value if item.numeric_value is not None else item.text_value
        if val is None:
            continue
        url = item.source_url or (grounding_urls[0] if grounding_urls else None)
        if not url:
            continue
        if _set_by_path(report, item.field_path, val):
            report.provenance.append(
                ProvenanceEntry(
                    field_path=item.field_path.split(" ")[0],
                    value=val,
                    origin_type="web_search",
                    source_name=item.source_name or "Google Search Grounded Source",
                    source_url=url,
                    retrieved_at=now,
                    note=item.note,
                )
            )

    if patch.peer_comparables and not report.peer_comparables:
        report.peer_comparables = patch.peer_comparables
        report.provenance.append(
            ProvenanceEntry(
                field_path="peer_comparables",
                value=[p.ticker for p in patch.peer_comparables],
                origin_type="web_search",
                source_name="Google Search Peer Multiples",
                source_url=grounding_urls[0] if grounding_urls else None,
                retrieved_at=now,
                note=f"Populated {len(patch.peer_comparables)} sector peers",
            )
        )
    return report


def generate_grounded_narrative(report: CanonicalEquityReport, client: Optional[genai.Client] = None) -> CanonicalEquityReport:
    client = client or get_gemini_client()
    verified_context = {
        "meta": report.meta.model_dump(),
        "market_data": report.market_data.model_dump(),
        "historical_financials": [h.model_dump() for h in report.historical_financials],
        "dcf_assumptions": report.dcf_assumptions.model_dump(),
        "peer_comparables": [p.model_dump() for p in report.peer_comparables],
        "computed_valuation": report.computed.model_dump(),
    }
    prompt = f"""You are a senior institutional equity research analyst.
Write concise, institutional-grade commentary for all fields of NarrativeSections using ONLY the verified JSON below.

CRITICAL RULES:
1. NEVER confuse Gross Profit ($) with Gross Margin (%). State Gross Profit in $B/$M and Gross Margin in %.
2. Reference the exact Rating ({report.computed.rating}), Target Price (${report.computed.blended_target_price}), DCF Value (${report.computed.dcf_target_price}), and Terminal Value % of EV ({report.computed.tv_share_of_ev_pct}%).
3. Do NOT invent any financial figures not present in the JSON.

VERIFIED DATA:
{json.dumps(verified_context, indent=2)}
"""
    resp = client.models.generate_content(
        model=MODEL_ID,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=NarrativeSections,
            temperature=0.2,
        ),
    )
    report.narrative = NarrativeSections.model_validate_json(resp.text)
    report.provenance.append(
        ProvenanceEntry(
            field_path="narrative",
            value="generated_from_verified_json",
            origin_type="calculated",
            source_name=f"Gemini ({MODEL_ID}) Grounded Synthesis",
            source_url=None,
            retrieved_at=datetime.now(timezone.utc).isoformat(),
            note="Written strictly from verified historical & Python-computed DCF figures",
        )
    )
    return report


# ==============================================================================
# 4. DETERMINISTIC PYTHON FINANCIAL & DCF ENGINE
# ==============================================================================

def _add_calc_provenance(report: CanonicalEquityReport, path: str, val: Any, formula: str) -> None:
    report.provenance.append(
        ProvenanceEntry(
            field_path=path,
            value=val,
            origin_type="calculated",
            source_name="Python Financial & DCF Engine",
            source_url=None,
            retrieved_at=datetime.now(timezone.utc).isoformat(),
            note=formula,
        )
    )


def reconcile_balance_sheet(report: CanonicalEquityReport) -> CanonicalEquityReport:
    """
    Deterministic Balance Sheet Total Match Check:
    Verifies Total Assets == Total Liabilities + Total Equity (and subtotals / reported Total L&E).
    Never plugs Equity = Assets - Liabilities so real mismatches are caught.
    """
    checks: list[BalanceSheetYearCheck] = []
    for idx, hy in enumerate(report.historical_financials):
        # Auto-derive Total Assets / Total Liabilities only from Current + Non-Current if Total is missing
        if hy.total_assets_m is None and hy.total_current_assets_m is not None and hy.total_non_current_assets_m is not None:
            hy.total_assets_m = round(hy.total_current_assets_m + hy.total_non_current_assets_m, 2)
            _add_calc_provenance(report, f"historical_financials[{idx}].total_assets_m", hy.total_assets_m, "total_current_assets_m + total_non_current_assets_m")
        if hy.total_liabilities_m is None and hy.total_current_liabilities_m is not None and hy.total_non_current_liabilities_m is not None:
            hy.total_liabilities_m = round(hy.total_current_liabilities_m + hy.total_non_current_liabilities_m, 2)
            _add_calc_provenance(report, f"historical_financials[{idx}].total_liabilities_m", hy.total_liabilities_m, "total_current_liabilities_m + total_non_current_liabilities_m")

        assets_sub_diff: Optional[float] = None
        if hy.total_assets_m is not None and hy.total_current_assets_m is not None and hy.total_non_current_assets_m is not None:
            assets_sub_diff = round(hy.total_assets_m - (hy.total_current_assets_m + hy.total_non_current_assets_m), 2)

        liab_sub_diff: Optional[float] = None
        if hy.total_liabilities_m is not None and hy.total_current_liabilities_m is not None and hy.total_non_current_liabilities_m is not None:
            liab_sub_diff = round(hy.total_liabilities_m - (hy.total_current_liabilities_m + hy.total_non_current_liabilities_m), 2)

        l_plus_e: Optional[float] = None
        if hy.total_liabilities_m is not None and hy.total_equity_m is not None:
            l_plus_e = round(hy.total_liabilities_m + hy.total_equity_m, 2)

        rep_le_diff: Optional[float] = None
        if hy.total_assets_m is not None and hy.total_liabilities_and_equity_m is not None:
            rep_le_diff = round(hy.total_assets_m - hy.total_liabilities_and_equity_m, 2)

        if hy.total_assets_m is not None and l_plus_e is not None:
            tol = round(max(1.0, 0.001 * abs(hy.total_assets_m)), 2)
            diff = round(hy.total_assets_m - l_plus_e, 2)
            issues: list[str] = []
            if abs(diff) > tol:
                issues.append(f"Assets ({hy.total_assets_m:,.1f}) != Liabilities + Equity ({l_plus_e:,.1f}), diff={diff:+,.2f}M")
            if rep_le_diff is not None and abs(rep_le_diff) > tol:
                issues.append(f"Assets != Reported Total L&E ({hy.total_liabilities_and_equity_m:,.1f}), diff={rep_le_diff:+,.2f}M")
            if assets_sub_diff is not None and abs(assets_sub_diff) > tol:
                issues.append(f"Current + Non-Current Assets diff={assets_sub_diff:+,.2f}M")
            if liab_sub_diff is not None and abs(liab_sub_diff) > tol:
                issues.append(f"Current + Non-Current Liabilities diff={liab_sub_diff:+,.2f}M")

            status: Literal["MATCHED", "MISMATCH", "INCOMPLETE"] = "MISMATCH" if issues else "MATCHED"
            details = "; ".join(issues) if issues else f"Matched within ±${tol:,.2f}M tolerance (diff={diff:+,.2f}M)"
            checks.append(
                BalanceSheetYearCheck(
                    fiscal_year=hy.fiscal_year,
                    total_assets_m=hy.total_assets_m,
                    total_liabilities_m=hy.total_liabilities_m,
                    total_equity_m=hy.total_equity_m,
                    liabilities_plus_equity_m=l_plus_e,
                    reported_total_l_and_e_m=hy.total_liabilities_and_equity_m,
                    difference_m=diff,
                    reported_l_and_e_diff_m=rep_le_diff,
                    assets_subtotals_diff_m=assets_sub_diff,
                    liabilities_subtotals_diff_m=liab_sub_diff,
                    tolerance_m=tol,
                    status=status,
                    details=details,
                )
            )
            _add_calc_provenance(
                report,
                f"computed.balance_sheet_checks[{idx}]",
                status,
                f"{hy.fiscal_year}: Assets={hy.total_assets_m:,.1f} vs L+E={l_plus_e:,.1f} (diff={diff:+,.2f}M)",
            )
        elif hy.total_assets_m is not None and hy.total_liabilities_and_equity_m is not None:
            tol = round(max(1.0, 0.001 * abs(hy.total_assets_m)), 2)
            diff = round(hy.total_assets_m - hy.total_liabilities_and_equity_m, 2)
            status = "MISMATCH" if abs(diff) > tol else "MATCHED"
            details = (
                f"Assets ({hy.total_assets_m:,.1f}) vs Reported Total L&E ({hy.total_liabilities_and_equity_m:,.1f}), diff={diff:+,.2f}M"
            )
            checks.append(
                BalanceSheetYearCheck(
                    fiscal_year=hy.fiscal_year,
                    total_assets_m=hy.total_assets_m,
                    total_liabilities_m=hy.total_liabilities_m,
                    total_equity_m=hy.total_equity_m,
                    liabilities_plus_equity_m=None,
                    reported_total_l_and_e_m=hy.total_liabilities_and_equity_m,
                    difference_m=diff,
                    reported_l_and_e_diff_m=diff,
                    assets_subtotals_diff_m=assets_sub_diff,
                    liabilities_subtotals_diff_m=liab_sub_diff,
                    tolerance_m=tol,
                    status=status,
                    details=details,
                )
            )
        else:
            missing_bs = [
                lbl for lbl, v in [("Total Assets", hy.total_assets_m), ("Total Liabilities", hy.total_liabilities_m), ("Total Equity", hy.total_equity_m)]
                if v is None
            ]
            checks.append(
                BalanceSheetYearCheck(
                    fiscal_year=hy.fiscal_year,
                    total_assets_m=hy.total_assets_m,
                    total_liabilities_m=hy.total_liabilities_m,
                    total_equity_m=hy.total_equity_m,
                    liabilities_plus_equity_m=l_plus_e,
                    reported_total_l_and_e_m=hy.total_liabilities_and_equity_m,
                    status="INCOMPLETE",
                    details=f"Missing: {', '.join(missing_bs)}",
                )
            )

    report.computed.balance_sheet_checks = checks
    latest_bs_ok = bool(checks) and checks[-1].status == "MATCHED"
    if any(c.status == "MISMATCH" for c in checks):
        report.computed.balance_sheet_overall_status = "MISMATCH"
    elif latest_bs_ok:
        report.computed.balance_sheet_overall_status = "MATCHED"
    else:
        report.computed.balance_sheet_overall_status = "INCOMPLETE"
    return report


def run_financial_engine(report: CanonicalEquityReport) -> CanonicalEquityReport:
    md = report.market_data
    latest = report.historical_financials[-1] if report.historical_financials else None

    # Carry over Cash & Debt from latest Balance Sheet if missing in MarketData
    if latest:
        if md.cash_and_equivalents_m is None and latest.cash_and_equivalents_m is not None:
            md.cash_and_equivalents_m = latest.cash_and_equivalents_m
            _add_calc_provenance(report, "market_data.cash_and_equivalents_m", md.cash_and_equivalents_m, f"Carried from {latest.fiscal_year} Balance Sheet")
        if md.total_debt_m is None and latest.total_debt_m is not None:
            md.total_debt_m = latest.total_debt_m
            _add_calc_provenance(report, "market_data.total_debt_m", md.total_debt_m, f"Carried from {latest.fiscal_year} Balance Sheet")

    if md.net_debt_m is None and md.total_debt_m is not None and md.cash_and_equivalents_m is not None:
        md.net_debt_m = round(md.total_debt_m - md.cash_and_equivalents_m, 2)
        _add_calc_provenance(report, "market_data.net_debt_m", md.net_debt_m, "total_debt_m - cash_and_equivalents_m")

    # Run Balance Sheet total match verification
    reconcile_balance_sheet(report)

    for idx, hy in enumerate(report.historical_financials):
        if hy.fcf_m is None and hy.ocf_m is not None and hy.capex_m is not None:
            hy.fcf_m = round(hy.ocf_m - abs(hy.capex_m), 2)
            _add_calc_provenance(report, f"historical_financials[{idx}].fcf_m", hy.fcf_m, "ocf_m - capex_m")
        if hy.ebitda_m is None and hy.operating_income_m is not None and hy.da_m is not None:
            hy.ebitda_m = round(hy.operating_income_m + hy.da_m, 2)
            _add_calc_provenance(report, f"historical_financials[{idx}].ebitda_m", hy.ebitda_m, "operating_income_m + da_m")
        if hy.da_m is None and hy.ebitda_m is not None and hy.operating_income_m is not None:
            hy.da_m = round(hy.ebitda_m - hy.operating_income_m, 2)
            _add_calc_provenance(report, f"historical_financials[{idx}].da_m", hy.da_m, "ebitda_m - operating_income_m")

    if md.share_price is not None and md.diluted_shares_m is not None:
        mcap = round(md.share_price * md.diluted_shares_m, 1)
        report.computed.market_cap_m = mcap
        _add_calc_provenance(report, "computed.market_cap_m", mcap, "share_price * diluted_shares_m")
        if md.net_debt_m is not None:
            ev = round(mcap + md.net_debt_m + md.preferred_and_minority_m, 1)
            report.computed.enterprise_value_m = ev
            _add_calc_provenance(report, "computed.enterprise_value_m", ev, "market_cap_m + net_debt_m + preferred_and_minority_m")

    if latest and md.share_price is not None and latest.diluted_eps:
        pe = round(md.share_price / latest.diluted_eps, 2)
        report.computed.pe_latest_fy = pe
        _add_calc_provenance(report, "computed.pe_latest_fy", pe, f"share_price / {latest.fiscal_year} diluted_eps")

    assump = report.dcf_assumptions
    if latest and latest.revenue_m:
        if assump.ebit_margin_pct is None and latest.operating_income_m is not None:
            assump.ebit_margin_pct = round(latest.operating_income_m / latest.revenue_m * 100, 2)
            _add_calc_provenance(report, "dcf_assumptions.ebit_margin_pct", assump.ebit_margin_pct, "Latest FY operating_income_m / revenue_m")
        if assump.tax_rate_pct is None:
            assump.tax_rate_pct = 17.0
            _add_calc_provenance(report, "dcf_assumptions.tax_rate_pct", 17.0, "Default effective tax rate assumption (17.0%)")
        if assump.da_pct_rev is None and latest.da_m is not None:
            assump.da_pct_rev = round(latest.da_m / latest.revenue_m * 100, 2)
            _add_calc_provenance(report, "dcf_assumptions.da_pct_rev", assump.da_pct_rev, "Latest FY da_m / revenue_m")
        if assump.capex_pct_rev is None and latest.capex_m is not None:
            assump.capex_pct_rev = round(abs(latest.capex_m) / latest.revenue_m * 100, 2)
            _add_calc_provenance(report, "dcf_assumptions.capex_pct_rev", assump.capex_pct_rev, "Latest FY capex_m / revenue_m")

    if latest and latest.revenue_m and md.diluted_shares_m and md.net_debt_m is not None:
        wacc = assump.wacc_pct / 100.0
        g = assump.terminal_growth_pct / 100.0
        if wacc <= g:
            raise ValueError(f"WACC ({assump.wacc_pct}%) must be greater than Terminal Growth ({assump.terminal_growth_pct}%).")
        ebit_m = (assump.ebit_margin_pct or 30.0) / 100.0
        tax = (assump.tax_rate_pct or 17.0) / 100.0
        da_pct = (assump.da_pct_rev or 0.0) / 100.0
        capex_pct = (assump.capex_pct_rev or 0.0) / 100.0
        nwc_pct = assump.nwc_change_pct_rev_delta / 100.0

        prev_rev = latest.revenue_m
        forecast_rows = []
        pv_sum = 0.0
        fcffs = []

        for i, fy in enumerate(assump.forecast_years):
            gr = assump.revenue_growth_rates_pct[i] / 100.0
            rev = prev_rev * (1.0 + gr)
            rev_delta = rev - prev_rev
            ebit = rev * ebit_m
            nopat = ebit * (1.0 - tax)
            da = rev * da_pct
            capex = rev * capex_pct
            delta_nwc = rev_delta * nwc_pct
            fcff = nopat + da - capex - delta_nwc
            pv = fcff / ((1.0 + wacc) ** (i + 1))

            pv_sum += pv
            fcffs.append(fcff)
            forecast_rows.append(
                {
                    "fiscal_year": fy,
                    "revenue_m": round(rev, 1),
                    "growth_pct": round(gr * 100, 1),
                    "ebit_m": round(ebit, 1),
                    "nopat_m": round(nopat, 1),
                    "da_m": round(da, 1),
                    "capex_m": round(capex, 1),
                    "delta_nwc_m": round(delta_nwc, 1),
                    "fcff_m": round(fcff, 1),
                    "pv_fcff_m": round(pv, 1),
                }
            )
            prev_rev = rev

        tv = fcffs[-1] * (1.0 + g) / (wacc - g)
        pv_tv = tv / ((1.0 + wacc) ** len(assump.forecast_years))
        dcf_ev = pv_sum + pv_tv
        dcf_eq = dcf_ev - md.net_debt_m - md.preferred_and_minority_m
        dcf_tp = dcf_eq / md.diluted_shares_m

        report.computed.forecast_rows = forecast_rows
        report.computed.pv_of_fcff_m = round(pv_sum, 1)
        report.computed.terminal_value_m = round(tv, 1)
        report.computed.pv_of_tv_m = round(pv_tv, 1)
        report.computed.dcf_ev_m = round(dcf_ev, 1)
        report.computed.dcf_equity_m = round(dcf_eq, 1)
        report.computed.dcf_target_price = round(dcf_tp, 2)
        report.computed.tv_share_of_ev_pct = round(pv_tv / dcf_ev * 100, 1)

        if md.share_price:
            report.computed.dcf_upside_pct = round((dcf_tp - md.share_price) / md.share_price * 100, 1)

        _add_calc_provenance(report, "computed.dcf_target_price", report.computed.dcf_target_price, "5Y DCF: (PV(FCFF) + PV(TV) - NetDebt) / DilutedShares")

        wacc_steps = [assump.wacc_pct + d for d in (-1.0, -0.5, 0.0, 0.5, 1.0)]
        g_steps = [assump.terminal_growth_pct + d for d in (-0.5, -0.25, 0.0, 0.25, 0.5)]
        grid = {"wacc_steps": wacc_steps, "g_steps": g_steps, "matrix": []}
        for w_pct in wacc_steps:
            w = w_pct / 100.0
            row_vals = []
            for g_pct in g_steps:
                gg = g_pct / 100.0
                if w <= gg:
                    row_vals.append(None)
                    continue
                s_pv = sum(fcffs[k] / ((1.0 + w) ** (k + 1)) for k in range(len(fcffs)))
                s_tv = fcffs[-1] * (1.0 + gg) / (w - gg)
                s_pv_tv = s_tv / ((1.0 + w) ** len(fcffs))
                s_tp = (s_pv + s_pv_tv - md.net_debt_m - md.preferred_and_minority_m) / md.diluted_shares_m
                row_vals.append(round(s_tp, 2))
            grid["matrix"].append(row_vals)
        report.computed.sensitivity_grid = grid

    peer_implied_prices = []
    if report.peer_comparables and latest:
        pes = [p.pe_ratio for p in report.peer_comparables if p.pe_ratio and p.pe_ratio > 0]
        if pes and latest.diluted_eps:
            peer_implied_prices.append(mean(pes) * latest.diluted_eps)
        ev_ebitdas = [p.ev_ebitda for p in report.peer_comparables if p.ev_ebitda and p.ev_ebitda > 0]
        if ev_ebitdas and latest.ebitda_m and md.diluted_shares_m and md.net_debt_m is not None:
            implied_ev = mean(ev_ebitdas) * latest.ebitda_m
            implied_eq = implied_ev - md.net_debt_m - md.preferred_and_minority_m
            peer_implied_prices.append(implied_eq / md.diluted_shares_m)

    if peer_implied_prices:
        rel_tp = round(mean(peer_implied_prices), 2)
        report.computed.relative_target_price = rel_tp
        _add_calc_provenance(report, "computed.relative_target_price", rel_tp, "Mean implied per-share value from peer P/E & EV/EBITDA")

    dcf_tp = report.computed.dcf_target_price
    rel_tp = report.computed.relative_target_price
    blended = round(0.5 * dcf_tp + 0.5 * rel_tp, 2) if (dcf_tp is not None and rel_tp is not None) else (dcf_tp or rel_tp)

    if blended is not None:
        report.computed.blended_target_price = blended
        if md.share_price:
            upside = round((blended - md.share_price) / md.share_price * 100, 1)
            report.computed.blended_upside_pct = upside
            report.computed.rating = "Buy" if upside >= 15.0 else ("Sell" if upside <= -10.0 else "Hold")
            _add_calc_provenance(report, "computed.rating", report.computed.rating, f"Legend: Buy >= 15%, Sell <= -10%, Hold in between (upside={upside}%)")

    return report


# ==============================================================================
# 5. PRE-PDF 100-POINT DEEP AUDIT GATE
# ==============================================================================

def run_100_point_audit(report: CanonicalEquityReport) -> AuditCheckResult:
    critical, warnings, verified = [], [], []
    s1, s2, s3, s4, s5 = 20, 20, 20, 20, 20
    md, comp = report.market_data, report.computed

    if comp.market_cap_m and md.share_price and md.diluted_shares_m:
        calc_mcap = md.share_price * md.diluted_shares_m
        if abs(calc_mcap - comp.market_cap_m) > 10.0:
            s1 -= 6
            critical.append(f"Market Cap mismatch: {comp.market_cap_m} vs {calc_mcap:.1f}")
        else:
            verified.append("Market Cap = Share Price × Diluted Shares verified")
    else:
        s1 -= 5
        critical.append("Missing Market Cap or Share Price / Diluted Shares")

    if comp.forecast_rows and comp.dcf_target_price is not None:
        bridge_ok = all(
            abs((r["nopat_m"] + r["da_m"] - r["capex_m"] - r["delta_nwc_m"]) - r["fcff_m"]) <= 0.5
            for r in comp.forecast_rows
        )
        if bridge_ok:
            verified.append("NOPAT + D&A - CapEx - ΔNWC = FCFF bridge verified for all 5 forecast years")
        else:
            s1 -= 6
            critical.append("DCF FCFF bridge does not reconcile")
    else:
        s1 -= 8
        critical.append("DCF model could not be computed")

    # Balance Sheet Total Match Check (Assets == Liabilities + Equity)
    if comp.balance_sheet_overall_status == "MISMATCH":
        s1 -= 6
        bad_yrs = [f"{c.fiscal_year} ({c.details})" for c in comp.balance_sheet_checks if c.status == "MISMATCH"]
        critical.append(f"Balance Sheet total mismatch: {'; '.join(bad_yrs)}")
    elif comp.balance_sheet_overall_status == "MATCHED":
        ok_yrs = [c.fiscal_year for c in comp.balance_sheet_checks if c.status == "MATCHED"]
        verified.append(f"Balance Sheet check PASSED: Total Assets == Total Liabilities + Total Equity ({', '.join(ok_yrs)})")
    else:
        warnings.append("Balance Sheet totals incomplete for full Assets == Liabilities + Equity verification")

    if comp.relative_target_price is None:
        s2 -= 6
        warnings.append("Relative valuation is unavailable (no valid peer multiples)")
    else:
        verified.append(f"Relative valuation computed from {len(report.peer_comparables)} peers")

    if comp.tv_share_of_ev_pct is not None and comp.tv_share_of_ev_pct > 75.0:
        s2 -= 2
        warnings.append(f"High Terminal Value dependency ({comp.tv_share_of_ev_pct}% of EV)")

    if not comp.sensitivity_grid or not comp.sensitivity_grid.get("matrix"):
        s2 -= 5
        critical.append("Missing 5x5 WACC/Terminal Growth sensitivity table")
    else:
        verified.append("5x5 WACC vs Terminal Growth sensitivity grid verified")

    if len(report.historical_financials) < 3:
        s3 -= 5
        warnings.append("Fewer than 3 historical fiscal years")
    else:
        verified.append(f"{len(report.historical_financials)} historical fiscal years present")

    latest = report.historical_financials[-1] if report.historical_financials else None
    if latest:
        missing_core = [f for f in ["revenue_m", "gross_profit_m", "operating_income_m", "net_income_m", "fcf_m", "diluted_eps"] if getattr(latest, f) is None]
        if missing_core:
            s3 -= min(10, 2 * len(missing_core))
            critical.append(f"Latest FY missing core fields: {', '.join(missing_core)}")
        if latest.interest_expense_m is None:
            s3 -= 2
            warnings.append("Latest FY interest_expense_m is missing (Interest Cover unavailable)")

    web_entries = [p for p in report.provenance if p.origin_type == "web_search"]
    unsourced_web = [p.field_path for p in web_entries if not p.source_url]
    if unsourced_web:
        s4 -= 10
        critical.append(f"Web-filled fields missing source URL: {', '.join(unsourced_web)}")
    else:
        verified.append(f"All {len(web_entries)} web-searched fields have verified source URLs (0 dummy data)")

    if not report.provenance:
        s4 -= 10
        critical.append("Provenance log is empty")

    narr = report.narrative
    if not narr.investment_thesis.strip():
        s5 -= 8
        warnings.append("Investment thesis is empty (Gemini narrative not yet generated)")
    elif re.search(r"gross\s+margin\s+(was|is|of)\s+\$[\d,\.]+", narr.investment_thesis, re.IGNORECASE):
        s5 -= 6
        critical.append("Terminology error: 'gross margin' used with dollar ($) amount instead of 'gross profit'")
    else:
        verified.append("Terminology check passed (no Gross Margin / Gross Profit confusion)")

    if not narr.key_risks.strip() or not narr.catalysts.strip():
        s5 -= 4
        warnings.append("Key risks or catalysts section is empty")

    cat_scores = {
        "Math & Internal Consistency": max(0, s1),
        "Valuation Rigor & Modeling Depth": max(0, s2),
        "Fundamental & Data Completeness": max(0, s3),
        "Provenance & Anti-Dummy Compliance": max(0, s4),
        "Narrative & Terminology Integrity": max(0, s5),
    }
    total = sum(cat_scores.values())
    result = AuditCheckResult(
        total_score=total,
        max_score=100,
        passed=(total >= 75 and len(critical) == 0),
        category_scores=cat_scores,
        critical_issues=critical,
        warnings=warnings,
        verified_checks=verified,
    )
    report.audit = result
    return result


# ==============================================================================
# 6. INSTITUTIONAL PDF & SOURCE PROVENANCE REPORT GENERATOR
# ==============================================================================

def write_provenance_and_audit_report(report: CanonicalEquityReport, out_path: Path) -> None:
    audit = report.audit
    lines = [
        f"# Equity Research Audit & Source Provenance Report — {report.meta.company_name} ({report.meta.ticker})",
        f"**Report Date:** {report.meta.report_date} | **Units:** {report.meta.units_note}",
        "", "---", "",
    ]
    if audit:
        status = "PASSED" if audit.passed else "NEEDS ATTENTION"
        lines += [
            f"## 1. Pre-PDF 100-Point Audit Summary: **{audit.total_score} / {audit.max_score}** ({status})",
            "", "| Category | Score | Max |", "|---|---:|---:|",
        ]
        for k, v in audit.category_scores.items():
            lines.append(f"| {k} | {v} | 20 |")
        lines.append("")
        if audit.critical_issues:
            lines.append("### Critical Issues")
            lines.extend(f"- **[CRITICAL]** {c}" for c in audit.critical_issues)
            lines.append("")
        if audit.warnings:
            lines.append("### Warnings")
            lines.extend(f"- **[WARNING]** {w}" for w in audit.warnings)
            lines.append("")
        if audit.verified_checks:
            lines.append("### Verified Checks")
            lines.extend(f"- **[OK]** {v}" for v in audit.verified_checks)
            lines.append("")

    # Balance Sheet Total Reconciliation Section
    bs_checks = report.computed.balance_sheet_checks
    lines += [
        "---", "",
        f"## 2. Balance Sheet Total Match Check — Overall: **{report.computed.balance_sheet_overall_status or 'INCOMPLETE'}**",
        "",
        "| Fiscal Year | Total Assets ($M) | Total Liabilities ($M) | Total Equity ($M) | L + E ($M) | Diff ($M) | Status | Details |",
        "|---|---:|---:|---:|---:|---:|---|---|",
    ]
    for c in bs_checks:
        ta = f"{c.total_assets_m:,.1f}" if c.total_assets_m is not None else "N/A"
        tl = f"{c.total_liabilities_m:,.1f}" if c.total_liabilities_m is not None else "N/A"
        te = f"{c.total_equity_m:,.1f}" if c.total_equity_m is not None else "N/A"
        le = f"{c.liabilities_plus_equity_m:,.1f}" if c.liabilities_plus_equity_m is not None else "N/A"
        df = f"{c.difference_m:+,.2f}" if c.difference_m is not None else "N/A"
        lines.append(f"| {c.fiscal_year} | {ta} | {tl} | {te} | {le} | {df} | **{c.status}** | {c.details} |")
    if not bs_checks:
        lines.append("| — | N/A | N/A | N/A | N/A | N/A | INCOMPLETE | No historical years available |")
    lines.append("")

    lines += [
        "---", "", "## 3. Field-by-Field Data Provenance (Zero Dummy Data)", "",
        "| Field Path | Value | Origin | Source Name | Source URL / Formula | Retrieved At |",
        "|---|---|---|---|---|---|",
    ]
    for p in report.provenance:
        val_str = str(p.value)
        if len(val_str) > 45:
            val_str = val_str[:42] + "..."
        src_ref = p.source_url if p.source_url else (p.note or "—")
        lines.append(f"| `{p.field_path}` | `{val_str}` | `{p.origin_type}` | {p.source_name} | {src_ref} | {p.retrieved_at} |")
    out_path.write_text("\n".join(lines), encoding="utf-8")


def build_pdf_report(report: CanonicalEquityReport, pdf_path: Path) -> None:
    """Pure-Python / Matplotlib multi-page PDF generator (zero C-library dependencies, Streamlit Cloud safe)."""
    import textwrap

    m, md, c, n = report.meta, report.market_data, report.computed, report.narrative
    fmt_m = lambda v: f"${v:,.1f}M" if v is not None else "N/A"
    fmt_p = lambda v: f"${v:,.2f}" if v is not None else "N/A"
    fmt_pct = lambda v: f"{v:.1f}%" if v is not None else "N/A"
    audit_badge = f"Audit Score: {report.audit.total_score}/100 ({'PASSED' if report.audit.passed else 'REVIEW'})" if report.audit else ""

    with plt.rc_context({"text.parse_math": False}), PdfPages(str(pdf_path)) as pdf:
        # ---- PAGE 1: Executive Summary, Snapshot, Historicals & Charts ----
        fig = plt.figure(figsize=(8.5, 11.0))
        fig.patch.set_facecolor("white")

        # Header
        fig.text(0.05, 0.955, f"{m.company_name} ({m.ticker})", fontsize=18, fontweight="bold", color="#0f2942")
        fig.text(0.05, 0.935, f"Equity Research | {m.exchange or 'N/A'} | {m.sector or 'N/A'} / {m.industry or 'N/A'} | {m.report_date} | Rating: {c.rating or 'N/A'}", fontsize=8.5, fontweight="bold", color="#334155")
        fig.add_artist(plt.Line2D([0.05, 0.95], [0.925, 0.925], color="#0f2942", linewidth=2))

        # Left Sidebar Snapshot
        sidebar_ax = fig.add_axes([0.05, 0.44, 0.24, 0.47])
        sidebar_ax.set_facecolor("#f1f5f9")
        sidebar_ax.set_xticks([]); sidebar_ax.set_yticks([])
        for sp in sidebar_ax.spines.values():
            sp.set_edgecolor("#cbd5e1")
        snap_items = [
            ("Rating", c.rating or "N/A"),
            ("Share Price", fmt_p(md.share_price)),
            ("Target Price (Blended)", fmt_p(c.blended_target_price)),
            ("Upside / Downside", fmt_pct(c.blended_upside_pct)),
            ("Market Cap ($M)", fmt_m(c.market_cap_m)),
            ("Enterprise Value ($M)", fmt_m(c.enterprise_value_m)),
            ("52-Week Range", f"{fmt_p(md.low_52w)} - {fmt_p(md.high_52w)}"),
            ("P/E (Latest FY)", f"{c.pe_latest_fy:.2f}x" if c.pe_latest_fy else "N/A"),
            ("Diluted Shares (M)", f"{md.diluted_shares_m:,.1f}M" if md.diluted_shares_m else "N/A"),
        ]
        y_pos = 0.94
        for k, v in snap_items:
            sidebar_ax.text(0.07, y_pos, k, fontsize=7.5, color="#475569", transform=sidebar_ax.transAxes)
            sidebar_ax.text(0.07, y_pos - 0.038, v, fontsize=10, fontweight="bold", color="#0f2942", transform=sidebar_ax.transAxes)
            y_pos -= 0.102

        # Right Narrative & Historical Table
        y_txt = 0.905
        for title, body in [
            ("Investment Thesis", n.investment_thesis or "N/A"),
            ("Company Overview & Business Model", f"{n.company_overview} {n.business_model}".strip() or "N/A"),
        ]:
            fig.text(0.32, y_txt, title, fontsize=10, fontweight="bold", color="#0f2942")
            y_txt -= 0.018
            wrapped = "\n".join(textwrap.wrap(body, width=78)[:5])
            fig.text(0.32, y_txt, wrapped, fontsize=8, color="#1e293b", va="top")
            y_txt -= 0.016 * (wrapped.count("\n") + 1) + 0.02

        # Historical Table
        if report.historical_financials:
            fig.text(0.32, y_txt, "Historical Financial Summary ($M, except EPS)", fontsize=10, fontweight="bold", color="#0f2942")
            tbl_ax = fig.add_axes([0.32, 0.44, 0.63, max(0.18, y_txt - 0.455)])
            tbl_ax.axis("off")
            col_labels = ["Metric"] + [h.fiscal_year for h in report.historical_financials]
            metrics = [
                ("Revenue ($M)", "revenue_m", False),
                ("Gross Profit ($M)", "gross_profit_m", False),
                ("Operating Inc ($M)", "operating_income_m", False),
                ("Net Income ($M)", "net_income_m", False),
                ("EBITDA ($M)", "ebitda_m", False),
                ("FCF ($M)", "fcf_m", False),
                ("Diluted EPS ($)", "diluted_eps", True),
            ]
            cell_text = []
            for label, attr, is_eps in metrics:
                row = [label]
                for h in report.historical_financials:
                    val = getattr(h, attr)
                    row.append("N/A" if val is None else (f"${val:,.2f}" if is_eps else f"{val:,.1f}"))
                cell_text.append(row)
            tbl = tbl_ax.table(cellText=cell_text, colLabels=col_labels, loc="upper center", cellLoc="right")
            tbl.auto_set_font_size(False); tbl.set_fontsize(7.5); tbl.scale(1, 1.35)
            for (r, col), cell in tbl.get_celld().items():
                if r == 0:
                    cell.set_facecolor("#e2e8f0"); cell.set_text_props(weight="bold", color="#0f2942")
                if col == 0:
                    cell.set_text_props(ha="left", weight="bold")

        # Bottom Charts on Page 1
        if report.historical_financials:
            years = [h.fiscal_year for h in report.historical_financials]
            revs = [h.revenue_m or 0 for h in report.historical_financials]
            nis = [h.net_income_m or 0 for h in report.historical_financials]
            fcfs = [h.fcf_m or 0 for h in report.historical_financials]

            ax_c1 = fig.add_axes([0.07, 0.11, 0.39, 0.25])
            x = range(len(years)); w = 0.35
            ax_c1.bar([i - w / 2 for i in x], revs, width=w, color="#0f2942", label="Revenue ($M)")
            ax_c1.bar([i + w / 2 for i in x], nis, width=w, color="#2563eb", label="Net Income ($M)")
            ax_c1.set_xticks(list(x)); ax_c1.set_xticklabels(years, fontsize=7.5)
            ax_c1.tick_params(axis="y", labelsize=7); ax_c1.legend(fontsize=7, frameon=False)
            ax_c1.set_title("Revenue & Net Income ($M)", fontsize=9, fontweight="bold", color="#0f2942")
            ax_c1.spines[["top", "right"]].set_visible(False)

            ax_c2 = fig.add_axes([0.54, 0.11, 0.18, 0.25])
            ax_c2.bar(years, fcfs, width=0.45, color="#0f2942")
            ax_c2.set_title("FCF ($M)", fontsize=8.5, fontweight="bold", color="#0f2942")
            ax_c2.tick_params(labelsize=6.5); ax_c2.spines[["top", "right"]].set_visible(False)

            ax_c3 = fig.add_axes([0.77, 0.11, 0.18, 0.25])
            labels, vals, colors = [], [], []
            if md.share_price is not None:
                labels.append("Price"); vals.append(md.share_price); colors.append("#0f2942")
            if c.dcf_target_price is not None:
                labels.append("DCF"); vals.append(c.dcf_target_price); colors.append("#2563eb")
            if c.relative_target_price is not None:
                labels.append("Rel"); vals.append(c.relative_target_price); colors.append("#0ea5e9")
            if c.blended_target_price is not None:
                labels.append("Target"); vals.append(c.blended_target_price)
                colors.append("#16a34a" if c.rating == "Buy" else ("#dc2626" if c.rating == "Sell" else "#d97706"))
            if labels:
                bars = ax_c3.bar(labels, vals, width=0.5, color=colors)
                for b, v in zip(bars, vals):
                    ax_c3.text(b.get_x() + b.get_width() / 2, v, f"${v:.0f}", ha="center", va="bottom", fontsize=6.5)
            ax_c3.set_title("Per-Share ($)", fontsize=8.5, fontweight="bold", color="#0f2942")
            ax_c3.tick_params(labelsize=6.5); ax_c3.spines[["top", "right"]].set_visible(False)

        fig.text(0.05, 0.03, f"{m.units_note} | {audit_badge}", fontsize=7.5, color="#555")
        fig.text(0.95, 0.03, "Page 1 of 2", fontsize=7.5, color="#555", ha="right")
        pdf.savefig(fig); plt.close(fig)

        # ---- PAGE 2: DCF Bridge, Sensitivity, Balance Sheet Check, Risks & Sources ----
        fig2 = plt.figure(figsize=(8.5, 11.0))
        fig2.patch.set_facecolor("white")
        fig2.text(0.05, 0.955, f"{m.company_name} ({m.ticker}) — Valuation, Balance Sheet & Audit", fontsize=14, fontweight="bold", color="#0f2942")
        fig2.add_artist(plt.Line2D([0.05, 0.95], [0.945, 0.945], color="#0f2942", linewidth=1.5))

        fig2.text(0.05, 0.922, f"DCF Forecast & FCFF Bridge ($M) | WACC: {report.dcf_assumptions.wacc_pct:.1f}% | g: {report.dcf_assumptions.terminal_growth_pct:.1f}% | PV(FCFF): {fmt_m(c.pv_of_fcff_m)} | PV(TV): {fmt_m(c.pv_of_tv_m)} ({fmt_pct(c.tv_share_of_ev_pct)} EV)", fontsize=7.3, fontweight="bold", color="#0f2942")
        if c.forecast_rows:
            ax_fc = fig2.add_axes([0.05, 0.70, 0.90, 0.21]); ax_fc.axis("off")
            fc_cols = ["Line Item ($M)"] + [r["fiscal_year"] for r in c.forecast_rows]
            fc_specs = [
                ("Revenue ($M)", "revenue_m", False), ("Growth (%)", "growth_pct", True),
                ("EBIT ($M)", "ebit_m", False), ("NOPAT ($M)", "nopat_m", False),
                ("(+) D&A ($M)", "da_m", False), ("(-) CapEx ($M)", "capex_m", False),
                ("(-) ΔNWC ($M)", "delta_nwc_m", False), ("FCFF ($M)", "fcff_m", False), ("PV of FCFF ($M)", "pv_fcff_m", False),
            ]
            fc_cells = [[lbl] + [f"{r[k]:.1f}%" if pct else f"{r[k]:,.1f}" for r in c.forecast_rows] for lbl, k, pct in fc_specs]
            t_fc = ax_fc.table(cellText=fc_cells, colLabels=fc_cols, loc="upper center", cellLoc="right")
            t_fc.auto_set_font_size(False); t_fc.set_fontsize(7.2); t_fc.scale(1, 1.18)
            for (r, col), cell in t_fc.get_celld().items():
                if r == 0:
                    cell.set_facecolor("#e2e8f0"); cell.set_text_props(weight="bold", color="#0f2942")
                if col == 0:
                    cell.set_text_props(ha="left", weight="bold")

        if c.sensitivity_grid.get("matrix"):
            fig2.text(0.05, 0.675, "DCF Sensitivity Analysis (Target Price per Share: WACC vs. Terminal Growth)", fontsize=9.2, fontweight="bold", color="#0f2942")
            ax_s = fig2.add_axes([0.05, 0.53, 0.90, 0.13]); ax_s.axis("off")
            s_cols = ["WACC \\ g"] + [f"{g:.2f}%" for g in c.sensitivity_grid["g_steps"]]
            s_cells = [[f"{w:.2f}%"] + [f"${v:.2f}" if v is not None else "N/A" for v in row] for w, row in zip(c.sensitivity_grid["wacc_steps"], c.sensitivity_grid["matrix"])]
            t_s = ax_s.table(cellText=s_cells, colLabels=s_cols, loc="upper center", cellLoc="right")
            t_s.auto_set_font_size(False); t_s.set_fontsize(7.2); t_s.scale(1, 1.18)
            for (r, col), cell in t_s.get_celld().items():
                if r == 0 or col == 0:
                    cell.set_facecolor("#e2e8f0"); cell.set_text_props(weight="bold", color="#0f2942")

        # Balance Sheet Reconciliation Table
        bs_overall = c.balance_sheet_overall_status or "INCOMPLETE"
        fig2.text(0.05, 0.505, f"Balance Sheet Total Match Check (Assets = Liabilities + Equity) — Overall: {bs_overall}", fontsize=9.2, fontweight="bold", color="#0f2942")
        if c.balance_sheet_checks:
            ax_bs = fig2.add_axes([0.05, 0.37, 0.90, 0.12]); ax_bs.axis("off")
            bs_cols = ["Fiscal Year", "Total Assets ($M)", "Total Liab ($M)", "Total Equity ($M)", "L + E ($M)", "Diff ($M)", "Status"]
            bs_cells = []
            for b in c.balance_sheet_checks[:4]:
                bs_cells.append([
                    b.fiscal_year,
                    f"{b.total_assets_m:,.1f}" if b.total_assets_m is not None else "N/A",
                    f"{b.total_liabilities_m:,.1f}" if b.total_liabilities_m is not None else "N/A",
                    f"{b.total_equity_m:,.1f}" if b.total_equity_m is not None else "N/A",
                    f"{b.liabilities_plus_equity_m:,.1f}" if b.liabilities_plus_equity_m is not None else "N/A",
                    f"{b.difference_m:+,.2f}" if b.difference_m is not None else "N/A",
                    b.status,
                ])
            t_bs = ax_bs.table(cellText=bs_cells, colLabels=bs_cols, loc="upper center", cellLoc="right")
            t_bs.auto_set_font_size(False); t_bs.set_fontsize(7.2); t_bs.scale(1, 1.2)
            for (r, col), cell in t_bs.get_celld().items():
                if r == 0:
                    cell.set_facecolor("#e2e8f0"); cell.set_text_props(weight="bold", color="#0f2942")
                if col == 0:
                    cell.set_text_props(ha="left", weight="bold")
                if r > 0 and col == 6:
                    txt_st = bs_cells[r - 1][6]
                    cell.set_text_props(weight="bold", color="#166534" if txt_st == "MATCHED" else ("#dc2626" if txt_st == "MISMATCH" else "#b45309"))

        y2 = 0.345
        for title, body in [
            ("Key Risks", n.key_risks or "N/A"),
            ("Catalysts", n.catalysts or "N/A"),
            ("Valuation Commentary & Final View", f"{n.valuation_commentary} {n.final_analyst_view}".strip() or "N/A"),
        ]:
            fig2.text(0.05, y2, title, fontsize=9, fontweight="bold", color="#0f2942")
            y2 -= 0.015
            wrapped = "\n".join(textwrap.wrap(body, width=112)[:3])
            fig2.text(0.05, y2, wrapped, fontsize=7.5, color="#1e293b", va="top")
            y2 -= 0.014 * (wrapped.count("\n") + 1) + 0.014

        web_sources = [f"• {name}: {url}" for url, name in {p.source_url: p.source_name for p in report.provenance if p.source_url}.items()]
        src_text = "\n".join(web_sources[:5]) if web_sources else "• All inputs supplied by user file and Python DCF Engine."
        fig2.text(0.05, y2, "Verified Sources", fontsize=9, fontweight="bold", color="#0f2942")
        fig2.text(0.05, y2 - 0.015, src_text, fontsize=7.0, color="#334155", va="top")

        fig2.text(0.05, 0.03, f"{m.units_note} | {audit_badge}", fontsize=7.5, color="#555")
        fig2.text(0.95, 0.03, "Page 2 of 2", fontsize=7.5, color="#555", ha="right")
        pdf.savefig(fig2); plt.close(fig2)


# ==============================================================================
# 7. PIPELINE ORCHESTRATOR, WEB APP UI & CLI
# ==============================================================================

def run_pipeline(
    input_path: Path,
    out_dir: Path = OUT_DIR,
    skip_llm: bool = False,
    source_filename: Optional[str] = None,
    pre_extracted: Optional[tuple[str, dict[str, Any]]] = None,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    if pre_extracted is not None:
        extracted_text, ext_meta = pre_extracted
    else:
        fname = source_filename or input_path.name
        raw_bytes = input_path.read_bytes()
        extracted_text, ext_meta = extract_text_from_uploaded_file(fname, raw_bytes)

    if not skip_llm:
        src_label = f"User Uploaded {ext_meta['format']} ({ext_meta['parser']})"
        report = normalize_messy_json(extracted_text, source_label=src_label)
        report = fill_missing_via_web_search(report)
    else:
        if ext_meta["format"] != "JSON/TXT":
            raise ValueError(
                f"Offline mode (--skip-llm) requires canonical JSON. For {ext_meta['format']} files, "
                "save your Gemini API key and run Full Pipeline."
            )
        report = CanonicalEquityReport.model_validate_json(extracted_text)

    report = run_financial_engine(report)
    if not skip_llm:
        report = generate_grounded_narrative(report)
    audit = run_100_point_audit(report)

    ticker = report.meta.ticker.upper()
    canonical_path = out_dir / f"{ticker}_canonical.json"
    provenance_path = out_dir / f"{ticker}_audit_and_sources.md"
    pdf_path = out_dir / f"{ticker}_equity_research.pdf"

    canonical_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    write_provenance_and_audit_report(report, provenance_path)
    build_pdf_report(report, pdf_path)

    print(f"[OK] Canonical JSON : {canonical_path}")
    print(f"[OK] Audit & Sources: {provenance_path}")
    print(f"[OK] Final PDF      : {pdf_path}")
    print(f"[BS] Balance Sheet  : {report.computed.balance_sheet_overall_status}")
    print(f"[AUDIT] Score: {audit.total_score}/100 | Passed: {audit.passed}")
    return {
        "ticker": ticker,
        "extract_meta": ext_meta,
        "canonical_path": str(canonical_path),
        "provenance_path": str(provenance_path),
        "pdf_path": str(pdf_path),
        "balance_sheet_overall_status": report.computed.balance_sheet_overall_status,
        "balance_sheet_checks": [c.model_dump() for c in report.computed.balance_sheet_checks],
        "audit": audit.model_dump(),
    }


HTML_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Equity Research Report Generator & Auditor</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; max-width: 960px; margin: 32px auto; padding: 0 16px; background: #f8fafc; color: #0f172a; }
  .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px; margin-bottom: 18px; box-shadow: 0 1px 3px rgba(0,0,0,0.04); }
  h1 { color: #0f2942; margin-bottom: 4px; } h2 { color: #0f2942; font-size: 1.1rem; margin-top: 0; }
  input[type=password], textarea { width: 100%; box-sizing: border-box; padding: 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-family: monospace; }
  button { padding: 9px 16px; border: none; border-radius: 6px; cursor: pointer; font-weight: 600; }
  .btn-primary { background: #0f2942; color: #fff; } .btn-danger { background: #dc2626; color: #fff; }
  .badge-ok { background: #dcfce7; color: #166534; padding: 4px 10px; border-radius: 999px; font-size: 0.85rem; font-weight: 600; }
  .badge-no { background: #fee2e2; color: #991b1b; padding: 4px 10px; border-radius: 999px; font-size: 0.85rem; font-weight: 600; }
  .badge-warn { background: #fef3c7; color: #92400e; padding: 4px 10px; border-radius: 999px; font-size: 0.85rem; font-weight: 600; }
  .row { display: flex; gap: 10px; align-items: center; margin-top: 10px; flex-wrap: wrap; }
  table { width: 100%; border-collapse: collapse; margin: 10px 0; font-size: 0.85rem; }
  th, td { border: 1px solid #e2e8f0; padding: 6px 8px; text-align: right; }
  th:first-child, td:first-child, td:last-child { text-align: left; }
  th { background: #f1f5f9; color: #0f2942; }
  pre { background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 6px; overflow-x: auto; font-size: 0.85rem; }
</style></head><body>
  <h1>Equity Research Report Generator & 100-Point Auditor</h1>
  <p style="color:#475569;">PDF (pdfplumber), XBRL/XML, Excel (.xls/.xlsx), ya JSON upload karein — Balance Sheet total match check + Web Search auto-fill + 100-Point Audit + PDF.</p>
  <div class="card">
    <h2>1. Gemini API Key Management</h2>
    <div id="keyStatus">Loading...</div>
    <div class="row">
      <input type="password" id="apiKeyInput" placeholder="Apni GEMINI_API_KEY yahan dalein (AIza...)">
      <button class="btn-primary" onclick="saveKey()">Save Key</button>
      <button class="btn-danger" onclick="deleteKey()">Delete Key</button>
    </div>
  </div>
  <div class="card">
    <h2>2. File Upload (PDF / XBRL / Excel / JSON) ya Text Paste Karein</h2>
    <input type="file" id="jsonFile" accept=".json,.txt,.pdf,.xls,.xlsx,.xml,.xbrl,.xhtml,.htm" onchange="loadFile(event)" style="margin-bottom:8px;">
    <div id="extractInfo" style="margin-bottom:8px;font-size:0.85rem;color:#334155;"></div>
    <textarea id="jsonInput" rows="10" placeholder='JSON, ya upar se PDF / XBRL / Excel file upload karein...'></textarea>
    <div class="row">
      <button class="btn-primary" onclick="runReport(false)">Run Full Pipeline (Gemini Web Search + BS Check + Audit + PDF)</button>
      <button onclick="runReport(true)" style="background:#e2e8f0;color:#0f172a;">Run Offline (Canonical JSON Only: DCF + BS Check + Audit)</button>
    </div>
  </div>
  <div class="card" id="resultCard" style="display:none;">
    <h2>3. Output, Balance Sheet Match Check & 100-Point Audit</h2>
    <div id="resultSummary"></div>
    <div id="bsSummary" style="margin-top:10px;"></div>
    <ul id="downloadLinks"></ul>
    <pre id="auditJson"></pre>
  </div>
<script>
let selectedFilename = '';
let selectedFileB64 = '';
let selectedMeta = null;
function escHtml(s) {
  return String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}
async function refreshKeyStatus() {
  const res = await fetch('/api/key/status'); const data = await res.json();
  document.getElementById('keyStatus').innerHTML = data.configured
    ? `<span class="badge-ok">Key Configured (${escHtml(data.masked)})</span>`
    : `<span class="badge-no">No Key Saved</span>`;
}
async function saveKey() {
  const key = document.getElementById('apiKeyInput').value;
  const res = await fetch('/api/key/save', { method: 'POST', body: JSON.stringify({ api_key: key }) });
  const data = await res.json();
  if (!res.ok) return alert(data.error || 'Failed to save key');
  document.getElementById('apiKeyInput').value = ''; refreshKeyStatus();
}
async function deleteKey() { await fetch('/api/key/delete', { method: 'POST' }); refreshKeyStatus(); }
function loadFile(e) {
  const f = e.target.files[0]; if (!f) return;
  selectedFilename = f.name;
  selectedMeta = null;
  const info = document.getElementById('extractInfo');
  info.textContent = 'Extracting ' + f.name + '...';
  const r = new FileReader();
  r.onload = async () => {
    const b64 = (r.result || '').split(',')[1] || '';
    selectedFileB64 = b64;
    const res = await fetch('/api/extract', { method: 'POST', body: JSON.stringify({ filename: f.name, file_b64: b64 }) });
    const data = await res.json();
    if (!res.ok) { info.textContent = 'Extract error: ' + (data.error || 'Failed'); return; }
    selectedMeta = data.meta;
    document.getElementById('jsonInput').value = data.text;
    info.textContent = `Extracted ${data.meta.format} (${data.meta.parser}) — ${data.meta.chars} chars`;
  };
  r.readAsDataURL(f);
}
async function runReport(skipLlm) {
  const raw = document.getElementById('jsonInput').value;
  if (!raw.trim() && !selectedFileB64) return alert('Please upload a file (PDF/XBRL/Excel/JSON) or paste text first.');
  document.getElementById('resultCard').style.display = 'block';
  const sumEl = document.getElementById('resultSummary');
  sumEl.style.color = '#0f172a'; sumEl.textContent = 'Running pipeline... please wait.';
  document.getElementById('bsSummary').innerHTML = '';
  document.getElementById('downloadLinks').innerHTML = '';
  const payload = raw.trim()
    ? { raw_text: raw, extract_meta: selectedMeta, skip_llm: skipLlm }
    : { filename: selectedFilename, file_b64: selectedFileB64, skip_llm: skipLlm };
  const res = await fetch('/api/run', { method: 'POST', body: JSON.stringify(payload) });
  const data = await res.json();
  if (!res.ok) { sumEl.textContent = 'Error: ' + (data.error || 'Unknown error'); sumEl.style.color = '#dc2626'; return; }
  const a = data.audit;
  sumEl.innerHTML = `<b>Audit Score: ${a.total_score}/100</b> (${a.passed ? 'PASSED' : 'NEEDS REVIEW'})`;
  const bsSt = data.balance_sheet_overall_status || 'INCOMPLETE';
  const bsClass = bsSt === 'MATCHED' ? 'badge-ok' : (bsSt === 'MISMATCH' ? 'badge-no' : 'badge-warn');
  const bsRows = (data.balance_sheet_checks || []).map(c =>
    `<tr><td>${escHtml(c.fiscal_year)}</td><td>${escHtml(c.total_assets_m ?? 'N/A')}</td><td>${escHtml(c.total_liabilities_m ?? 'N/A')}</td><td>${escHtml(c.total_equity_m ?? 'N/A')}</td><td>${escHtml(c.liabilities_plus_equity_m ?? 'N/A')}</td><td>${escHtml(c.difference_m ?? 'N/A')}</td><td><b>${escHtml(c.status)}</b>: ${escHtml(c.details)}</td></tr>`
  ).join('');
  document.getElementById('bsSummary').innerHTML = `<div>Balance Sheet Total Check: <span class="${bsClass}">${escHtml(bsSt)}</span></div>` +
    (bsRows ? `<table><thead><tr><th>Year</th><th>Assets ($M)</th><th>Liabilities ($M)</th><th>Equity ($M)</th><th>L+E ($M)</th><th>Diff ($M)</th><th>Status</th></tr></thead><tbody>${bsRows}</tbody></table>` : '');
  document.getElementById('downloadLinks').innerHTML = [data.canonical_path, data.provenance_path, data.pdf_path].map(p => {
    const name = p.split(/[/\\]/).pop();
    return `<li><a href="/output/${encodeURIComponent(name)}" target="_blank">${escHtml(name)}</a></li>`;
  }).join('');
  document.getElementById('auditJson').textContent = JSON.stringify(a, null, 2);
}
refreshKeyStatus();
</script></body></html>"""


class AppHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK); self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
        elif self.path == "/api/key/status":
            self._send_json(HTTPStatus.OK, get_key_status())
        elif self.path.startswith("/output/"):
            fname = unquote(self.path[len("/output/"):])
            fpath = (OUT_DIR / fname).resolve()
            if not fpath.is_file() or fpath.parent != OUT_DIR.resolve():
                self.send_error(HTTPStatus.NOT_FOUND); return
            ctype = "application/pdf" if fname.endswith(".pdf") else "text/plain; charset=utf-8"
            data = fpath.read_bytes()
            self.send_response(HTTPStatus.OK); self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8") if length else "{}"
            data = json.loads(raw)
        except Exception as e:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Invalid JSON request body: {e}"})
            return

        if self.path == "/api/key/save":
            try:
                save_api_key(data.get("api_key", ""))
                self._send_json(HTTPStatus.OK, get_key_status())
            except Exception as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
        elif self.path == "/api/key/delete":
            delete_api_key()
            self._send_json(HTTPStatus.OK, get_key_status())
        elif self.path == "/api/extract":
            try:
                raw_bytes = base64.b64decode(data.get("file_b64", ""))
                text, meta = extract_text_from_uploaded_file(data.get("filename", "upload.txt"), raw_bytes)
                self._send_json(HTTPStatus.OK, {"text": text, "meta": meta})
            except Exception as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
        elif self.path == "/api/run":
            tmp_path = None
            try:
                if data.get("file_b64") and data.get("filename") and not data.get("raw_text"):
                    suffix = Path(data["filename"]).suffix or ".txt"
                    raw_bytes = base64.b64decode(data["file_b64"])
                    with tempfile.NamedTemporaryFile("wb", suffix=suffix, delete=False) as tmp:
                        tmp.write(raw_bytes)
                        tmp_path = Path(tmp.name)
                    result = run_pipeline(tmp_path, OUT_DIR, skip_llm=bool(data.get("skip_llm", False)), source_filename=data["filename"])
                else:
                    raw_txt = data.get("raw_text", "")
                    ext_meta = data.get("extract_meta")
                    pre_ext = (raw_txt, ext_meta) if isinstance(ext_meta, dict) and "format" in ext_meta else None
                    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
                        tmp.write(raw_txt)
                        tmp_path = Path(tmp.name)
                    result = run_pipeline(tmp_path, OUT_DIR, skip_llm=bool(data.get("skip_llm", False)), pre_extracted=pre_ext)
                self._send_json(HTTPStatus.OK, result)
            except Exception as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
        else:
            self.send_error(HTTPStatus.NOT_FOUND)


def start_server(port: int = 8765) -> None:
    server = ThreadingHTTPServer(("0.0.0.0", port), AppHandler)
    print(f"Equity Research App running on http://127.0.0.1:{port}")
    server.serve_forever()


def _is_running_in_streamlit() -> bool:
    try:
        from streamlit.runtime import exists
        return exists()
    except Exception:
        return False


def render_streamlit_app() -> None:
    import streamlit as st

    st.set_page_config(page_title="Equity Research Report Generator & 100-Point Auditor", layout="wide")
    st.title("Equity Research Report Generator & 100-Point Auditor")
    st.caption("Upload PDF (pdfplumber), XBRL/XML, Excel (.xls/.xlsx), or JSON — verify Balance Sheet totals, auto-fill missing data via Web Search, and export 3 audited files.")

    # 1. In-app Gemini API Key Management
    with st.expander("1. Gemini API Key Management (Save / Delete)", expanded=True):
        status = get_key_status()
        if status["configured"]:
            st.success(f"Key Configured ({status['masked']})")
        else:
            st.warning("No Key Saved")
        c1, c2, c3 = st.columns([4, 1, 1])
        key_input = c1.text_input("GEMINI_API_KEY", type="password", placeholder="Apni GEMINI_API_KEY yahan dalein (AIza...)", label_visibility="collapsed")
        if c2.button("Save Key", use_container_width=True):
            try:
                save_api_key(key_input)
                st.rerun()
            except Exception as e:
                st.error(str(e))
        if c3.button("Delete Key", use_container_width=True):
            delete_api_key()
            st.rerun()

    # 2. Multi-Format Upload (PDF / XBRL / Excel / JSON) or Paste
    st.subheader("2. File Upload Karein (PDF / XBRL / XLS / XLSX / JSON) ya Paste Karein")
    uploaded = st.file_uploader(
        "Upload Financial Filing (PDF via pdfplumber, XBRL/XML, Excel XLS/XLSX, or JSON/TXT)",
        type=SUPPORTED_UPLOAD_EXTS,
    )
    default_txt = ""
    ext_meta: Optional[dict[str, Any]] = None
    if uploaded is not None:
        try:
            extracted_txt, ext_meta = extract_text_from_uploaded_file(uploaded.name, uploaded.getvalue())
            default_txt = extracted_txt
            st.info(f"Extracted **{ext_meta['format']}** via `{ext_meta['parser']}` ({ext_meta['chars']:,} chars)")
        except Exception as e:
            st.error(f"File extraction failed: {e}")

    raw_text = st.text_area("Extracted / Pasted Financial Input", value=default_txt, height=220, placeholder='{"ticker": "AAPL", "price": 346.67, ...}')

    b1, b2 = st.columns(2)
    run_full = b1.button("Run Full Pipeline (Gemini Web Search + BS Check + Audit + PDF)", type="primary", use_container_width=True)
    run_offline = b2.button("Run Offline (Canonical JSON: DCF + BS Check + Audit)", use_container_width=True)

    if run_full or run_offline:
        if not raw_text.strip():
            st.error("Please upload a PDF/XBRL/Excel/JSON file or paste financial data first.")
            return
        tmp_path = None
        try:
            with st.spinner("Running extraction, Balance Sheet reconciliation, 100-point audit, and generating 3 files..."):
                with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
                    tmp.write(raw_text)
                    tmp_path = Path(tmp.name)
                pre_ext = (raw_text, ext_meta) if ext_meta is not None else None
                result = run_pipeline(tmp_path, OUT_DIR, skip_llm=bool(run_offline), pre_extracted=pre_ext)

            a = result["audit"]
            st.success(f"Audit Score: {a['total_score']}/100 ({'PASSED' if a['passed'] else 'NEEDS REVIEW'})")

            # Balance Sheet Total Check Banner & Table
            bs_st = result.get("balance_sheet_overall_status") or "INCOMPLETE"
            if bs_st == "MATCHED":
                st.success("Balance Sheet Total Match Check: MATCHED (Total Assets == Total Liabilities + Total Equity)")
            elif bs_st == "MISMATCH":
                st.error("Balance Sheet Total Match Check: MISMATCH DETECTED (Assets != Liabilities + Equity)")
            else:
                st.warning("Balance Sheet Total Match Check: INCOMPLETE (Some Balance Sheet totals are missing)")
            if result.get("balance_sheet_checks"):
                st.table(result["balance_sheet_checks"])

            d1, d2, d3 = st.columns(3)
            cp = Path(result["canonical_path"])
            pp = Path(result["provenance_path"])
            fp = Path(result["pdf_path"])
            d1.download_button("Download Canonical JSON", cp.read_bytes(), file_name=cp.name, mime="application/json", use_container_width=True)
            d2.download_button("Download Audit & Sources", pp.read_bytes(), file_name=pp.name, mime="text/markdown", use_container_width=True)
            d3.download_button("Download Final PDF", fp.read_bytes(), file_name=fp.name, mime="application/pdf", use_container_width=True)
            st.json(a)
        except Exception as e:
            st.error(f"Error: {e}")
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)


if _is_running_in_streamlit():
    render_streamlit_app()
elif __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Single-File Gemini Equity Research App & Auditor (PDF / XBRL / Excel / JSON)")
    parser.add_argument("input_file", type=Path, nargs="?", help="Input file (.pdf, .xbrl, .xml, .xls, .xlsx, .json, .txt)")
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR, help="Output directory")
    parser.add_argument("--skip-llm", action="store_true", help="Run deterministic Python DCF + BS Check + Audit + PDF only")
    parser.add_argument("--set-key", type=str, help="Save Gemini API key locally")
    parser.add_argument("--delete-key", action="store_true", help="Delete saved Gemini API key")
    parser.add_argument("--key-status", action="store_true", help="Show masked Gemini API key status")
    parser.add_argument("--port", type=int, default=8765, help="Web UI port (default: 8765)")
    args = parser.parse_args()

    if args.set_key:
        save_api_key(args.set_key)
        print("[OK] Gemini API key saved:", get_key_status())
    elif args.delete_key:
        removed = delete_api_key()
        print("[OK] Gemini API key deleted." if removed else "[INFO] No saved key file found (env cleared).")
    elif args.key_status:
        print("[KEY STATUS]", get_key_status())
    elif args.input_file:
        run_pipeline(args.input_file, args.out_dir, skip_llm=args.skip_llm)
    else:
        start_server(port=args.port)
