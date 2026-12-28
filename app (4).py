import csv
import difflib
import inspect
import io
import json
import re
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional
from xml.sax.saxutils import escape

import openpyxl
import pdfplumber
import streamlit as st
from fpdf import FPDF

# ================== CONFIG & LABELS ==================
SECTIONS = {
    "Income statement": [
        "Revenue", "Cost of revenue", "Gross profit", "R&D", "SG&A", "D&A",
        "Operating expenses", "Operating income", "Interest expense",
        "Pretax income", "Tax expense", "Net income", "Basic EPS",
        "Diluted EPS", "Basic shares", "Diluted shares",
    ],
    "Balance sheet": [
        "Cash", "Short-term investments", "Receivables", "Inventory",
        "Current assets", "Total assets", "Payables", "Short-term debt",
        "Current liabilities", "Long-term debt", "Total debt",
        "Total liabilities", "Equity", "Retained earnings",
        "Preferred stock", "Minority interest",
    ],
    "Cash flow": [
        "Working capital change", "Operating cash flow", "Capex (positive)",
        "Investing cash flow", "Financing cash flow", "Reported FCF",
        "Dividends", "Buybacks", "Debt issued", "Debt repaid",
    ],
}
FIELDS = [f for v in SECTIONS.values() for f in v]
C_MAIN = [
    "Company name", "Ticker", "Currency", "Unit (e.g. millions)",
    "Report date", "Share price", "Diluted shares outstanding",
]
C_KEYS = [
    "Company name", "Ticker", "Exchange", "Industry", "Sector", "Country",
    "Currency", "Unit (e.g. millions)", "Fiscal year-end", "Fiscal period",
    "Report date", "Share price", "52-week high", "52-week low",
    "Diluted shares outstanding", "Analyst name", "Rating (optional)",
    "Report version", "Firm / research name", "Buy if return is at least %",
    "Sell if return is at most %", "noconf",
]
V_KEYS = (
    "g m tax da cx nwc w tg wt feps bull_g bull_m bull_tg bull_p base_p "
    "bear_g bear_m bear_tg bear_p u0 u1 u2 u3 u4 rf beta erp kd kt dw"
).split()
T_KEYS = [
    "Company overview", "Business model", "Investment thesis",
    "Competitive positioning", "Industry overview", "Revenue drivers",
    "Financial performance", "Management commentary", "Growth opportunities",
    "Key risks", "Catalysts", "Valuation commentary", "Final analyst view",
    "Disclosures",
]


def norm(s) -> str:
    txt = "" if s is None else str(s)
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", txt.lower()).split())


LABELS = {norm(f): f for f in FIELDS}
SYNONYMS = {
    "Revenue": "revenues|net sales|total revenue|total revenues|revenue from operations|net revenue",
    "Cost of revenue": "cost of sales|cost of goods sold|total cost of revenues|cost of materials consumed",
    "Gross profit": "gross margin",
    "Interest expense": "finance costs|finance cost",
    "Total assets": "total asset",
    "Total liabilities": "total liability",
    "Short-term debt": "short term borrowings|current borrowings",
    "Long-term debt": "long term borrowings|non current borrowings",
    "Total debt": "total borrowings|borrowings",
    "Retained earnings": "accumulated deficit",
    "Preferred stock": "preference share capital",
    "Minority interest": "non controlling interests|non controlling interest",
    "Basic shares": "weighted average basic shares|basic weighted average shares",
    "Diluted shares": "weighted average diluted shares|diluted weighted average shares",
    "Working capital change": "changes in working capital",
    "Debt issued": "proceeds from borrowings|proceeds from issuance of debt",
    "Debt repaid": "repayment of borrowings|repayments of debt",
    "R&D": "research and development|research and development expenses",
    "SG&A": "selling general and administrative|selling general and administrative expenses",
    "D&A": "depreciation and amortization|depreciation and amortisation",
    "Operating expenses": "total operating expenses",
    "Operating income": "income from operations|operating profit",
    "Pretax income": "income before income taxes|profit before tax|income before provision for income taxes",
    "Tax expense": "provision for income taxes|income tax expense",
    "Net income": "net earnings|profit for the year|profit for the period",
    "Basic EPS": "basic earnings per share",
    "Diluted EPS": "diluted earnings per share",
    "Cash": "cash and cash equivalents",
    "Short-term investments": "marketable securities|short term marketable securities",
    "Receivables": "accounts receivable|accounts receivable net|trade receivables",
    "Inventory": "inventories",
    "Current assets": "total current assets",
    "Payables": "accounts payable|trade payables",
    "Current liabilities": "total current liabilities",
    "Equity": "total equity|total stockholders equity|total shareholders equity",
    "Operating cash flow": "net cash provided by operating activities|net cash from operating activities",
    "Capex (positive)": "capital expenditures|purchases of property and equipment|purchase of property plant and equipment",
    "Investing cash flow": "net cash used in investing activities|net cash provided by investing activities",
    "Financing cash flow": "net cash used in financing activities|net cash provided by financing activities",
    "Reported FCF": "free cash flow",
    "Dividends": "dividends paid",
    "Buybacks": "repurchases of common stock",
}
for _f, _names in SYNONYMS.items():
    for _n in _names.split("|"):
        LABELS[norm(_n)] = _f

POSITIVE = {
    "Cost of revenue", "R&D", "SG&A", "D&A", "Operating expenses",
    "Interest expense", "Dividends", "Buybacks", "Debt repaid", "Capex (positive)",
}
DASHES = {"—", "–", "-", "--", "nil", "n/a"}
NUM_RE = re.compile(r"^([$€£₹]?\(?-?[$€£₹]?\d[\d,]*(\.\d+)?%?\)?(\(\d+\))?[*†‡]?|—|–|-)$")
M_RE = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*"
PERIOD_RE = re.compile(
    rf"\b(Q[1-4]\s?FY\s?\d{{2,4}}|FY\s?\d{{2,4}}|20\d\d[-–]\d\d|\d{{1,2}}\s+{M_RE},?\s+20\d\d|{M_RE}\s+\d{{1,2}},?\s+20\d\d|{M_RE}[-']\d\d|20\d\d)(?![\d,])",
    re.I,
)
UNIT_RE = re.compile(r"\b(crores?|lakhs?|millions?|billions?|thousands?)\b", re.I)


# ================== CORE PARSING & VALIDATION ==================
def dec(s) -> Optional[Decimal]:
    if s is None:
        return None
    t = str(s).strip()
    if not t or t.lower() in DASHES:
        return None
    t = re.sub(r"(?i)\brs\.\s*|\b(?:rs|inr|usd)\b", "", t)
    t = re.sub(r"[$€£₹,%\s*†‡]", "", t)
    t = re.sub(r"(?<=[\d)])\(\d+\)$", "", t)
    if t.startswith("(") and t.endswith(")"):
        t = "-" + t[1:-1]
    try:
        d = Decimal(t)
        return d if d.is_finite() else None
    except InvalidOperation:
        return None


def parse_period(p: str) -> str:
    p_str = "" if p is None else str(p)
    m_y = re.search(r"\d+$", p_str)
    if not m_y:
        return p_str.strip()
    y = m_y.group()
    y = y if len(y) == 4 else "20" + y
    q = re.match(r"Q[1-4]", p_str, re.I)
    return f"{q.group().upper()} FY{y}" if q else y


def detect_header_periods(line: str):
    found = PERIOD_RE.findall(line)
    rest = re.sub(
        r"\b(particulars|notes?|no|sch|as|at|for|the|year|quarter|period|ended|in|crores?|lakhs?|millions?|billions?|thousands?|rs|inr|usd)\b",
        " ", PERIOD_RE.sub(" ", line), flags=re.I,
    )
    if len(found) >= 2 and len(re.findall(r"[A-Za-z]{2,}", rest)) <= 3:
        return [parse_period(p) for p in found]
    return []


def lookup_field(label: str, raw_val: str = "", sec: str = "") -> str:
    clean = re.sub(r"\(\s*notes?\b[^)]*\)", "", "" if label is None else str(label), flags=re.I)
    k = norm(clean)
    if not k:
        return ""
    if k in LABELS:
        field = LABELS[k]
    else:
        m = difflib.get_close_matches(k, LABELS.keys(), n=1, cutoff=0.92)
        field = LABELS[m[0]] if m else ""
    if field == "Gross profit" and "%" in str(raw_val or ""):
        return ""
    if sec == "Cash flow" and field == "Cash":
        return ""
    return field


def detect_context(text: str):
    low = (text or "").lower()
    scope = "Consolidated" if "consolidated" in low else ("Standalone" if "standalone" in low else "")
    sec = ""
    if "balance sheet" in low or "financial position" in low:
        sec = "Balance sheet"
    elif "cash flow" in low:
        sec = "Cash flow"
    elif "statement of profit" in low or "income statement" in low or "statement of operations" in low:
        sec = "Income statement"
    u = UNIT_RE.search(text or "")
    unit = u.group(1) if u else ""
    return scope, sec, unit


def conflicts(items):
    for i in items:
        i["flags"] = [f for f in i["flags"] if f != "CONFLICT"]
    seen = {}
    for i in items:
        if i["status"] != "REJECTED" and i["field_name"] and i["year"] and i["value"] not in ("", None):
            seen.setdefault((i["field_name"], i["year"]), []).append(i)
    for group in seen.values():
        if len({i["value"] for i in group}) > 1:
            for i in group:
                i["flags"].append("CONFLICT")
                if i["status"] == "OK":
                    i["status"] = "REVIEW"


def make_item(pno, tidx, ridx, cidx, label, raw, year, aligned, unit, scope, sec):
    raw_str = "" if raw is None else str(raw).strip()
    is_dash = raw_str.lower() in DASHES
    val = Decimal("0") if is_dash else dec(raw_str)
    field = lookup_field(label, raw_str, sec)
    flags = [] if field else ["UNMAPPED"]
    if not aligned:
        flags.append("AMBIGUOUS_YEAR")
    if is_dash:
        flags.append("DASH_VALUE")
    elif val is None:
        flags.append("PARSE_FAILED")
    elif field in POSITIVE and val < 0:
        val = -val
        flags.append("SIGN_NORMALIZED")
    if scope:
        flags.append(scope.upper())
    if unit:
        flags.append(f"UNIT:{unit}")
    status = "FAIL" if (val is None and not is_dash) else ("REVIEW" if (not field or not aligned or is_dash) else "OK")
    return dict(
        item_id=f"{pno}-{tidx}-{ridx}-{cidx}",
        field_name=field,
        label=("" if label is None else str(label)).strip(),
        year=year if aligned else "",
        value="" if val is None else str(val),
        status=status,
        approved=False,
        flags=flags,
        provenance=dict(
            page=pno, table_index=tidx, row_index=ridx, col_index=cidx,
            raw_text=raw_str, detected_year_column=year if aligned else "",
        ),
    )


def extract(file_obj, max_pages: int = 600):
    items, empty = [], []
    with pdfplumber.open(file_obj) as pdf:
        if len(pdf.pages) > max_pages:
            raise ValueError(f"{max_pages} पन्नों तक की PDF चुनें")
        for pno, page in enumerate(pdf.pages, 1):
            text = page.extract_text() or ""
            if len(text.strip()) < 50 and page.images:
                empty.append(pno)
                continue
            scope, sec, unit = detect_context(text)
            tables = page.extract_tables() or []
            found_in_tables = False
            for tidx, tbl in enumerate(tables):
                years, year_cols = [], []
                for ridx, row in enumerate(tbl):
                    cells = [str(c or "").replace("\n", " ").strip() for c in row]
                    if not any(cells):
                        continue
                    row_periods = [
                        (ci, parse_period(m[0]))
                        for ci, c in enumerate(cells)
                        if (m := PERIOD_RE.findall(c))
                    ]
                    if len(row_periods) >= 2 and not years:
                        year_cols = [ci for ci, _ in row_periods]
                        years = [yr for _, yr in row_periods]
                        continue
                    if not years:
                        continue
                    label = cells[0]
                    if not label or re.fullmatch(r"[\d.\s-]+", label):
                        continue
                    for idx, ci in enumerate(year_cols):
                        if ci < len(cells) and cells[ci]:
                            raw = cells[ci]
                            if dec(raw) is not None or raw.lower() in DASHES:
                                items.append(
                                    make_item(pno, tidx, ridx, ci, label, raw, years[idx], True, unit, scope, sec)
                                )
                                found_in_tables = True
            if not found_in_tables:
                years = []
                for ridx, line in enumerate(text.splitlines()):
                    hdr = detect_header_periods(line)
                    if hdr:
                        years = hdr
                        continue
                    if not years:
                        continue
                    tok = [t for t in line.split() if t not in ("$", "€", "£", "₹", "Rs.", "INR")]
                    nums = []
                    while tok and NUM_RE.match(tok[-1]):
                        nums.insert(0, tok.pop())
                    if len(nums) == len(years) + 1 and re.fullmatch(r"\d{1,2}(\.\d)?", nums[0]):
                        nums.pop(0)
                    label = " ".join(tok).strip()
                    if not nums or not label:
                        continue
                    aligned = len(nums) == len(years)
                    for cidx, raw in enumerate(nums):
                        yr = years[cidx] if aligned else ""
                        items.append(
                            make_item(pno, 0, ridx, cidx, label, raw, yr, aligned, unit, scope, sec)
                        )
    conflicts(items)
    return items, empty


def parse_report_date_iso(raw_date) -> Optional[str]:
    if raw_date is None:
        return None
    s = str(raw_date).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def validate(d):
    errors, warnings, checks, years = [], [], [], {}
    for i in d["items"]:
        if i["status"] == "REJECTED":
            continue
        name = f'{i["field_name"] or i["label"]} {i["year"]} (page {i["provenance"]["page"]})'
        if i["status"] == "FAIL":
            errors.append(f"गलत मान: {name}")
        elif i["status"] == "REVIEW" and not i["approved"]:
            errors.append(f"जाँच बाकी: {name}")
        if i["field_name"] and i["year"] and i["value"] not in ("", None):
            val = dec(i["value"])
            if val is None:
                errors.append(f"गलत मान: {name}")
                continue
            v = years.setdefault(i["year"], {})
            if v.get(i["field_name"], val) != val:
                errors.append(f"एक ही मद के दो अलग मान: {name}")
            v[i["field_name"]] = val
        elif i["status"] != "REVIEW" or i["approved"]:
            errors.append(f"मद या वर्ष अधूरा है, अस्वीकार करें: {name}")

    def off(a, b):
        return abs(a - b) > max(Decimal("0.005") * abs(b), Decimal("0.01"))

    def strict(a, b):
        return abs(a - b) > max(min(Decimal("0.0005") * abs(b), Decimal(1)), Decimal("0.01"))

    for y, v in sorted(years.items()):
        for f, a, b, op in [
            ("Gross profit", "Revenue", "Cost of revenue", "-"),
            ("Net income", "Pretax income", "Tax expense", "-"),
            ("Reported FCF", "Operating cash flow", "Capex (positive)", "-"),
            ("Total debt", "Short-term debt", "Long-term debt", "+"),
        ]:
            if {f, a, b} <= v.keys() and off(v[f], v[a] - v[b] if op == "-" else v[a] + v[b]):
                warnings.append(f"{y}: {f} का जोड़ मेल नहीं खाता")
        if {"Diluted EPS", "Net income", "Diluted shares"} <= v.keys() and v["Diluted shares"]:
            if off(v["Diluted EPS"], v["Net income"] / v["Diluted shares"]):
                warnings.append(f"{y}: Diluted EPS मेल नहीं खाता (इकाई भी जाँचें)")
        for total, part in [("Total assets", "Current assets"), ("Total liabilities", "Current liabilities")]:
            if {total, part} <= v.keys() and v[total] < v[part]:
                errors.append(f"{y}: {total} < {part}")
        for f in ["Revenue", "Cash", "Inventory", "Total assets", "Diluted shares"]:
            if v.get(f, Decimal("0")) < 0:
                errors.append(f"{y}: {f} ऋणात्मक है")
        ta, tl, eq = v.get("Total assets"), v.get("Total liabilities"), v.get("Equity")
        status, diff = "INCOMPLETE", ""
        if None not in (ta, tl, eq):
            extra = v.get("Minority interest", Decimal("0")) + v.get("Preferred stock", Decimal("0"))
            diff = str(ta - (tl + eq))
            status = "MISMATCH" if strict(ta, tl + eq) and strict(ta, tl + eq + extra) else "MATCHED"
            if status == "MISMATCH":
                errors.append(f"{y}: Balance Sheet का अंतर {diff}")
        elif ta is not None and eq is not None:
            warnings.append(f"{y}: Total liabilities नहीं मिली, Balance Sheet जाँच अधूरी")
        checks.append(
            dict(
                year=y,
                total_assets=str(ta if ta is not None else ""),
                liabilities_plus_equity=str(tl + eq) if None not in (tl, eq) else "",
                difference=diff,
                status=status,
            )
        )

    c = d["c"]
    for k in ["Company name", "Currency", "Unit (e.g. millions)", "Report date", "Share price"]:
        if not (c.get(k) or "").strip():
            errors.append(f"भरें: {k}")
    for k in ["Share price", "52-week high", "52-week low", "Diluted shares outstanding"]:
        if (c.get(k) or "").strip():
            dv = dec(c[k])
            if dv is None:
                errors.append(f"संख्या सही लिखें: {k}")
            elif dv <= 0:
                errors.append(f"शून्य से बड़ा मान लिखें: {k}")

    if (c.get("Report date") or "").strip() and parse_report_date_iso(c["Report date"]) is None:
        errors.append("Report date ऐसे लिखें: 2026-12-28")
    if not (c.get("Diluted shares outstanding") or "").strip() and not any("Diluted shares" in v for v in years.values()):
        errors.append("भरें: Diluted shares outstanding")
    if not any({"Revenue", "Net income"} <= v.keys() for v in years.values()):
        errors.append("कम से कम एक वर्ष का Revenue और Net income चाहिए")

    return dict(can_export=not errors, errors=errors, warnings=warnings, checks=checks, years=years)


def build_report(d, years):
    c = {k: ("" if d["c"].get(k) is None else str(d["c"].get(k))) for k in C_KEYS}
    src = []
    for i in d["items"]:
        if i["status"] == "REJECTED" or not i["field_name"]:
            continue
        p = i["provenance"]
        sec = next((s for s, f in SECTIONS.items() if i["field_name"] in f), "")
        src.append(
            {
                "Source name": d.get("filename") or "",
                "Filing type": "",
                "Period": i["year"] or "",
                "Filing date": c["Report date"],
                "Page": str(p.get("page", "")),
                "Section": sec,
                "URL": "",
                "XBRL tag": "",
                "Original value": "" if p.get("raw_text") is None else str(p.get("raw_text")),
                "Currency": c["Currency"],
                "Unit": c["Unit (e.g. millions)"],
                "Notes": f'Field: {i["field_name"]}; Table: {p.get("table_index", 0)}; Row: {p.get("row_index", 0)}; Col: {p.get("col_index", 0)}; Status: {i["status"]}',
            }
        )
    return {
        "c": c,
        "years": [
            {"y": str(y), "v": {f: ("" if v.get(f) is None else str(v.get(f))) for f in FIELDS}}
            for y, v in sorted(years.items())
        ],
        "custom": [],
        "v": dict.fromkeys(V_KEYS, ""),
        "peers": [],
        "t": dict.fromkeys(T_KEYS, ""),
        "src": src,
        "exc": {},
    }


# ================== EXPORT GENERATORS (DECIMAL SAFE) ==================
def export_json_bytes(report: dict) -> bytes:
    return json.dumps(report, ensure_ascii=False, indent=2).encode("utf-8")


def export_csv_bytes(report: dict) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    yr_list = [row["y"] for row in report["years"]]
    writer.writerow(["Section", "Field", *yr_list])
    for sec, flds in SECTIONS.items():
        for fld in flds:
            vals = ["" if row["v"].get(fld) is None else str(row["v"].get(fld)) for row in report["years"]]
            writer.writerow([sec, fld, *vals])
    writer.writerow([])
    writer.writerow(["Company Metadata", "Value"])
    for k in C_KEYS:
        val = report["c"].get(k)
        if val not in (None, ""):
            writer.writerow([k, str(val)])
    return buf.getvalue().encode("utf-8-sig")


def export_xlsx_bytes(report: dict, checks: list) -> bytes:
    wb = openpyxl.Workbook()
    ws_fin = wb.active
    ws_fin.title = "Financials"
    yr_list = [row["y"] for row in report["years"]]
    ws_fin.append(["Section", "Field", *yr_list])
    for sec, flds in SECTIONS.items():
        for fld in flds:
            row_cells = [sec, fld]
            for row in report["years"]:
                raw_v = row["v"].get(fld)
                dv = dec(raw_v) if raw_v not in (None, "") else None
                row_cells.append(dv if dv is not None else "")
            ws_fin.append(row_cells)

    ws_comp = wb.create_sheet("Company")
    ws_comp.append(["Key", "Value"])
    for k in C_KEYS:
        val = report["c"].get(k)
        ws_comp.append([k, "" if val is None else str(val)])

    ws_bs = wb.create_sheet("BS_Check")
    ws_bs.append(["Year", "Total Assets", "Liabilities + Equity", "Difference", "Status"])
    for chk in checks:
        ta_v = dec(chk.get("total_assets")) if chk.get("total_assets") not in (None, "") else None
        le_v = dec(chk.get("liabilities_plus_equity")) if chk.get("liabilities_plus_equity") not in (None, "") else None
        df_v = dec(chk.get("difference")) if chk.get("difference") not in (None, "") else None
        ws_bs.append([
            chk.get("year") or "",
            ta_v if ta_v is not None else "",
            le_v if le_v is not None else "",
            df_v if df_v is not None else "",
            chk.get("status") or "",
        ])

    ws_src = wb.create_sheet("Audit_Trail")
    src_headers = [
        "Source name", "Period", "Filing date", "Page", "Section",
        "Original value", "Currency", "Unit", "Notes",
    ]
    ws_src.append(src_headers)
    for s in report["src"]:
        ws_src.append(["" if s.get(h) is None else str(s.get(h)) for h in src_headers])

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def export_pdf_bytes(report: dict, checks: list) -> bytes:
    pdf = FPDF()
    pdf.set_auto_page_break(auto=True, margin=12)
    pdf.add_page()

    is_fpdf2 = hasattr(pdf, "epw")
    dejavu = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    use_unicode = False
    font_name = "Helvetica"
    if dejavu.exists():
        try:
            if is_fpdf2:
                pdf.add_font("DejaVu", "", str(dejavu))
            else:
                pdf.add_font("DejaVu", "", str(dejavu), uni=True)
            font_name = "DejaVu"
            use_unicode = True
        except Exception:
            font_name = "Helvetica"
            use_unicode = False

    def clean_txt(val) -> str:
        s = "" if val is None else str(val)
        s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
        s = re.sub(r"\S{61,}", lambda m: " ".join(m.group(0)[idx:idx + 60] for idx in range(0, len(m.group(0)), 60)), s)
        return s if use_unicode else s.encode("latin-1", "replace").decode("latin-1")

    usable_w = max(10.0, pdf.w - pdf.l_margin - pdf.r_margin)
    mc_params = inspect.signature(pdf.multi_cell).parameters
    has_new_xy = "new_x" in mc_params and "new_y" in mc_params

    def write_line(h: float, text) -> None:
        txt = clean_txt(text)
        if not txt:
            txt = " "
        pdf.set_x(pdf.l_margin)
        if has_new_xy:
            pdf.multi_cell(usable_w, h, txt, new_x="LMARGIN", new_y="NEXT")
        else:
            pdf.multi_cell(usable_w, h, txt)
            pdf.set_x(pdf.l_margin)

    c_map = report.get("c") or {}
    pdf.set_font(font_name, size=14)
    comp = c_map.get("Company name") or "Financial Report"
    write_line(9, f"{comp} - Extracted Financial Summary")

    pdf.set_font(font_name, size=9)
    meta = (
        f"Ticker: {c_map.get('Ticker') or '-'} | "
        f"Currency: {c_map.get('Currency') or '-'} | "
        f"Unit: {c_map.get('Unit (e.g. millions)') or '-'} | "
        f"Report Date: {c_map.get('Report date') or '-'} | "
        f"Share Price: {c_map.get('Share price') or '-'}"
    )
    write_line(6, meta)
    pdf.ln(3)

    if checks:
        pdf.set_font(font_name, size=11)
        write_line(7, "Balance Sheet Reconciliation")
        pdf.set_font(font_name, size=9)
        for chk in checks:
            ta_s = "-" if chk.get("total_assets") in (None, "") else str(chk["total_assets"])
            le_s = "-" if chk.get("liabilities_plus_equity") in (None, "") else str(chk["liabilities_plus_equity"])
            df_s = "-" if chk.get("difference") in (None, "") else str(chk["difference"])
            line = (
                f"{chk.get('year') or '-'}: Assets={ta_s} | "
                f"Liab+Eq={le_s} | "
                f"Diff={df_s} | Status={chk.get('status') or '-'}"
            )
            write_line(5.5, line)
        pdf.ln(3)

    years_list = report.get("years") or []
    yr_list = [row.get("y") or "-" for row in years_list]
    for sec, flds in SECTIONS.items():
        pdf.set_font(font_name, size=11)
        write_line(7, sec)
        pdf.set_font(font_name, size=8.5)
        for fld in flds:
            has_any = any((row.get("v") or {}).get(fld) not in (None, "") for row in years_list)
            if has_any:
                vals = [
                    f"{y}: {'-' if (row.get('v') or {}).get(fld) in (None, '') else (row.get('v') or {}).get(fld)}"
                    for y, row in zip(yr_list, years_list)
                ]
                write_line(5, f"{fld} -> " + " | ".join(vals))
        pdf.ln(2)

    out = pdf.output() if is_fpdf2 else pdf.output(dest="S")
    return out.encode("latin-1") if isinstance(out, str) else bytes(out)


def export_xbrl_bytes(report: dict) -> bytes:
    c = report.get("c") or {}
    raw_curr = str(c.get("Currency") or "INR").strip()
    curr_map = {
        "₹": "INR", "rs": "INR", "rs.": "INR", "inr": "INR",
        "$": "USD", "usd": "USD", "€": "EUR", "eur": "EUR", "£": "GBP", "gbp": "GBP",
    }
    curr = escape(curr_map.get(raw_curr.lower(), re.sub(r"[^A-Za-z]", "", raw_curr).upper() or "INR"))
    entity = escape(str(c.get("Ticker") or c.get("Company name") or "ENTITY"))
    iso_date = parse_report_date_iso(c.get("Report date")) or str(c.get("Report date") or "2026-12-31")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" '
        'xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
        'xmlns:fin="http://example.com/financial-extractor/2026">',
        '  <xbrli:unit id="U_MONETARY">',
        f'    <xbrli:measure>iso4217:{curr}</xbrli:measure>',
        '  </xbrli:unit>',
        '  <xbrli:unit id="U_SHARES">',
        '    <xbrli:measure>xbrli:shares</xbrli:measure>',
        '  </xbrli:unit>',
    ]
    for row in report.get("years") or []:
        yr = re.sub(r"[^a-zA-Z0-9_-]", "_", str(row.get("y") or "UNKNOWN"))
        lines.extend([
            f'  <xbrli:context id="CTX_{escape(yr)}">',
            '    <xbrli:entity>',
            f'      <xbrli:identifier scheme="http://example.com/entity">{entity}</xbrli:identifier>',
            '    </xbrli:entity>',
            '    <xbrli:period>',
            f'      <xbrli:instant>{escape(iso_date)}</xbrli:instant>',
            '    </xbrli:period>',
            '  </xbrli:context>',
        ])
    for row in report.get("years") or []:
        yr = re.sub(r"[^a-zA-Z0-9_-]", "_", str(row.get("y") or "UNKNOWN"))
        for fld, val in (row.get("v") or {}).items():
            if val not in ("", None):
                tag = re.sub(r"[^a-zA-Z0-9]", "", str(fld))
                unit_ref = "U_SHARES" if "shares" in str(fld).lower() else "U_MONETARY"
                lines.append(
                    f'  <fin:{tag} contextRef="CTX_{escape(yr)}" unitRef="{unit_ref}" decimals="INF">{escape(str(val))}</fin:{tag}>'
                )
    lines.append("</xbrli:xbrl>")
    return "\n".join(lines).encode("utf-8")


# ================== STREAMLIT UI ==================
st.set_page_config(
    page_title="Financial Report Extractor",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="collapsed",
)

st.markdown(
    """
    <style>
    .stButton > button, .stDownloadButton > button {
        width: 100%;
        min-height: 44px;
        font-weight: 600;
        border-radius: 10px;
    }
    .block-container {
        padding-top: 1.1rem;
        padding-bottom: 2rem;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

st.title("📊 Financial Report Extractor")
st.caption("PDF से वित्तीय आँकड़े निकालें, जाँचें और JSON / Excel / CSV / PDF / XBRL में डाउनलोड करें")

if "draft" not in st.session_state:
    st.session_state.draft = None
if "file_sig" not in st.session_state:
    st.session_state.file_sig = None
if "uploader_key" not in st.session_state:
    st.session_state.uploader_key = 0
if "ed_ver" not in st.session_state:
    st.session_state.ed_ver = 0


def reset_widget_states():
    for k in list(st.session_state.keys()):
        if k.startswith(("c_main_", "c_ext_", "ed_f_", "ed_y_", "ed_v_")):
            del st.session_state[k]
    st.session_state.ed_ver = st.session_state.get("ed_ver", 0) + 1


uploaded = st.file_uploader(
    "कंपनी की Financial Report (PDF) चुनें",
    type=["pdf"],
    key=f"pdf_uploader_{st.session_state.uploader_key}",
)

if uploaded is not None:
    raw_bytes = uploaded.getvalue()
    sig = f"{uploaded.name}:{len(raw_bytes)}"
    col_u1, col_u2 = st.columns(2)
    with col_u1:
        reextract_clicked = st.button("🔄 PDF दोबारा पार्स करें", key="btn_reextract")
    with col_u2:
        clear_clicked = st.button("🗑️ नया सत्र शुरू करें", key="btn_clear")

    if clear_clicked:
        st.session_state.draft = None
        st.session_state.file_sig = None
        reset_widget_states()
        st.session_state.uploader_key += 1
        st.rerun()

    if st.session_state.file_sig != sig or reextract_clicked or st.session_state.draft is None:
        try:
            with st.spinner("PDF से तालिकाएँ और आँकड़े निकाले जा रहे हैं..."):
                reset_widget_states()
                items, empty_pages = extract(io.BytesIO(raw_bytes))
                detected_unit = ""
                for it in items:
                    u_flag = next((fl.split(":", 1)[1] for fl in it["flags"] if fl.startswith("UNIT:")), "")
                    if u_flag:
                        detected_unit = u_flag
                        break
                comp_init = {k: "" for k in C_KEYS}
                if detected_unit:
                    comp_init["Unit (e.g. millions)"] = detected_unit
                st.session_state.draft = {
                    "id": uuid.uuid4().hex[:12],
                    "filename": uploaded.name,
                    "c": comp_init,
                    "items": items,
                    "empty_pages": empty_pages,
                }
                st.session_state.file_sig = sig
        except Exception as exc:
            st.error(f"PDF पढ़ने में समस्या आई: {exc}")

draft = st.session_state.draft

if draft is None:
    st.info("ऊपर से PDF फ़ाइल अपलोड करें। आप सीधे मोबाइल से बैलेंस शीट, P&L और कैश फ्लो निकाल सकते हैं।")
    st.stop()

conflicts(draft["items"])
val_res = validate(draft)

if draft.get("empty_pages"):
    pages_txt = ", ".join(map(str, draft["empty_pages"][:15]))
    st.warning(f"चेतावनी: पन्ना {pages_txt} स्कैन/इमेज रूप में है, इसलिए उन पन्नों से टेक्स्ट नहीं निकल सका।")

# Top summary KPIs
total_cnt = len(draft["items"])
ok_cnt = sum(1 for i in draft["items"] if i["status"] == "OK")
rev_cnt = sum(1 for i in draft["items"] if i["status"] == "REVIEW" and not i["approved"])
fail_cnt = sum(1 for i in draft["items"] if i["status"] == "FAIL")
rej_cnt = sum(1 for i in draft["items"] if i["status"] == "REJECTED")

m1, m2, m3, m4, m5 = st.columns(5)
m1.metric("कुल मदें", total_cnt)
m2.metric("OK", ok_cnt)
m3.metric("जाँच बाकी", rev_cnt)
m4.metric("FAIL", fail_cnt)
m5.metric("अस्वीकृत", rej_cnt)

tab_items, tab_company, tab_bs, tab_export = st.tabs(
    ["1️⃣ मदें व सुधार", "2️⃣ कंपनी विवरण", "3️⃣ बैलेंस शीट व जाँच", "4️⃣ डाउनलोड (5 फॉर्मेट)"]
)

# ================== TAB 1: ITEMS & REVIEW ==================
with tab_items:
    f_col1, f_col2, f_col3 = st.columns(3)
    with f_col1:
        st_filter = st.selectbox(
            "स्थिति फ़िल्टर",
            ["सभी (All)", "जाँच बाकी (REVIEW)", "गलत (FAIL)", "सही (OK)", "अस्वीकृत (REJECTED)"],
            key="sel_status_filter",
        )
    with f_col2:
        sec_filter = st.selectbox(
            "विवरण फ़िल्टर",
            ["सभी", "Income statement", "Balance sheet", "Cash flow", "Unmapped"],
            key="sel_sec_filter",
        )
    with f_col3:
        q_search = st.text_input("खोजें (नाम या वर्ष)", key="txt_search_items").strip().lower()

    def match_filter(it: dict) -> bool:
        if st_filter == "जाँच बाकी (REVIEW)" and not (it["status"] == "REVIEW" and not it["approved"]):
            return False
        if st_filter == "गलत (FAIL)" and it["status"] != "FAIL":
            return False
        if st_filter == "सही (OK)" and it["status"] != "OK":
            return False
        if st_filter == "अस्वीकृत (REJECTED)" and it["status"] != "REJECTED":
            return False

        it_sec = next((s for s, fl in SECTIONS.items() if it["field_name"] in fl), "Unmapped")
        if sec_filter != "सभी" and it_sec != sec_filter:
            return False

        if q_search:
            hay = f"{it['field_name']} {it['label']} {it['year']} {it['value']}".lower()
            if q_search not in hay:
                return False
        return True

    filtered = [it for it in draft["items"] if match_filter(it)]

    b1, b2, b3 = st.columns(3)
    with b1:
        if st.button("✅ फ़िल्टर REVIEW स्वीकृत करें", key="btn_approve_filtered"):
            for it in filtered:
                if it["status"] == "REVIEW" and it["field_name"] and it["year"] and it["value"] not in ("", None):
                    it["approved"] = True
            st.rerun()
    with b2:
        if st.button("🚫 Unmapped अस्वीकार करें", key="btn_reject_unmapped"):
            for it in draft["items"]:
                if not it["field_name"] and it["status"] != "REJECTED":
                    it["status"] = "REJECTED"
            st.rerun()
    with b3:
        if st.button("🚫 अधूरा वर्ष अस्वीकार करें", key="btn_reject_noyear"):
            for it in draft["items"]:
                if not it["year"] and it["status"] != "REJECTED":
                    it["status"] = "REJECTED"
            st.rerun()

    if filtered:
        table_rows = [
            {
                "ID": it["item_id"],
                "Page": it["provenance"]["page"],
                "Status": "APPROVED" if (it["status"] == "REVIEW" and it["approved"]) else it["status"],
                "Field": it["field_name"] or "(Unmapped)",
                "PDF Label": it["label"],
                "Year": it["year"],
                "Value": it["value"],
                "Raw": it["provenance"]["raw_text"],
                "Flags": ", ".join(it["flags"]),
            }
            for it in filtered
        ]
        st.dataframe(table_rows, use_container_width=True, hide_index=True)

        st.subheader("चयनित मद सुधारें")
        opt_map = {
            f"{it['item_id']} | {it['field_name'] or it['label']} | {it['year'] or 'NoYear'} | {it['value']} [{it['status']}]": it["item_id"]
            for it in filtered
        }
        chosen_label = st.selectbox("सुधारने के लिए मद चुनें", list(opt_map.keys()), key="sel_edit_item")
        chosen_id = opt_map[chosen_label]
        target = next(it for it in draft["items"] if it["item_id"] == chosen_id)

        e1, e2, e3 = st.columns(3)
        field_choices = [""] + FIELDS
        cur_f_idx = field_choices.index(target["field_name"]) if target["field_name"] in field_choices else 0
        ev = st.session_state.ed_ver
        with e1:
            new_field = st.selectbox("मानक फ़ील्ड (Field)", field_choices, index=cur_f_idx, key=f"ed_f_{chosen_id}_{ev}")
        with e2:
            new_year = st.text_input("वर्ष / अवधि (Year)", value=target["year"] or "", key=f"ed_y_{chosen_id}_{ev}")
        with e3:
            new_val = st.text_input("मान (Decimal Value)", value=target["value"] or "", key=f"ed_v_{chosen_id}_{ev}")

        eb1, eb2, eb3 = st.columns(3)
        with eb1:
            if st.button("💾 सेव और स्वीकृत करें", key=f"btn_save_{chosen_id}"):
                dv = dec(new_val)
                if dv is None:
                    st.error("कृपया सही संख्या लिखें।")
                elif not new_field.strip() or not new_year.strip():
                    st.error("Field और Year दोनों भरना ज़रूरी है।")
                else:
                    if new_field in POSITIVE and dv < 0:
                        dv = -dv
                    target["field_name"] = new_field.strip()
                    target["year"] = new_year.strip()
                    target["value"] = str(dv)
                    target["status"] = "OK"
                    target["approved"] = True
                    target["flags"] = [fl for fl in target["flags"] if fl not in ("UNMAPPED", "AMBIGUOUS_YEAR", "PARSE_FAILED")]
                    st.session_state.ed_ver += 1
                    st.rerun()
        with eb2:
            rej_text = "♻️ मद बहाल करें" if target["status"] == "REJECTED" else "❌ मद अस्वीकार करें"
            if st.button(rej_text, key=f"btn_rej_{chosen_id}"):
                if target["status"] == "REJECTED":
                    target["status"] = "REVIEW"
                    target["approved"] = False
                else:
                    target["status"] = "REJECTED"
                st.rerun()
        with eb3:
            if st.button("➕ चिह्न धनात्मक (+) करें", key=f"btn_pos_{chosen_id}"):
                dv = dec(target["value"])
                if dv is not None and dv < 0:
                    target["value"] = str(-dv)
                    if "SIGN_NORMALIZED" not in target["flags"]:
                        target["flags"].append("SIGN_NORMALIZED")
                    st.session_state.ed_ver += 1
                    st.rerun()
    else:
        st.info("इस फ़िल्टर में कोई मद नहीं मिली।")

    with st.expander("➕ नई मद मैन्युअल जोड़ें (Manual Entry)"):
        mc1, mc2, mc3, mc4 = st.columns(4)
        with mc1:
            m_field = st.selectbox("फ़ील्ड चुनें", FIELDS, key="man_field")
        with mc2:
            m_year = st.text_input("वर्ष (जैसे 2025)", key="man_year")
        with mc3:
            m_val = st.text_input("मान (संख्या)", key="man_val")
        with mc4:
            m_page = st.text_input("पन्ना संख्या", value="1", key="man_page")
        if st.button("नई मद जोड़ें", key="btn_add_manual"):
            dv = dec(m_val)
            if dv is None or not m_year.strip():
                st.error("सही वर्ष और संख्या दर्ज करें।")
            else:
                if m_field in POSITIVE and dv < 0:
                    dv = -dv
                draft["items"].append(
                    dict(
                        item_id=f"M-{uuid.uuid4().hex[:6]}",
                        field_name=m_field,
                        label=m_field,
                        year=m_year.strip(),
                        value=str(dv),
                        status="OK",
                        approved=True,
                        flags=["MANUAL"],
                        provenance=dict(
                            page=int(m_page) if m_page.strip().isdigit() else 1,
                            table_index=0,
                            row_index=0,
                            col_index=0,
                            raw_text=m_val.strip(),
                            detected_year_column=m_year.strip(),
                        ),
                    )
                )
                st.rerun()

# ================== TAB 2: COMPANY DETAILS ==================
with tab_company:
    st.subheader("अनिवार्य कंपनी जानकारी")
    c_cols = st.columns(2)
    for idx, k in enumerate(C_MAIN):
        with c_cols[idx % 2]:
            placeholder = "2026-12-28" if k == "Report date" else ("INR" if k == "Currency" else "")
            draft["c"][k] = st.text_input(
                k,
                value=draft["c"].get(k) or "",
                placeholder=placeholder,
                key=f"c_main_{k}",
            )

    with st.expander("अतिरिक्त कंपनी व विश्लेषक विवरण (Optional)"):
        extra_keys = [k for k in C_KEYS if k not in C_MAIN and k != "noconf"]
        ex_cols = st.columns(2)
        for idx, k in enumerate(extra_keys):
            with ex_cols[idx % 2]:
                draft["c"][k] = st.text_input(
                    k,
                    value=draft["c"].get(k) or "",
                    key=f"c_ext_{k}",
                )

    if st.button("💾 कंपनी विवरण सुरक्षित करें", key="btn_save_company"):
        st.rerun()

# ================== TAB 3: BALANCE SHEET & VALIDATION ==================
with tab_bs:
    st.subheader("वार्षिक Balance Sheet मिलान (Assets = Liabilities + Equity)")
    if val_res["checks"]:
        st.dataframe(val_res["checks"], use_container_width=True, hide_index=True)
    else:
        st.info("अभी किसी वर्ष का Balance Sheet डेटा तैयार नहीं है।")

    st.subheader("वैलिडेशन परिणाम")
    if val_res["can_export"]:
        st.success("✅ सभी अनिवार्य जाँच पूरी हैं। रिपोर्ट एक्सपोर्ट के लिए तैयार है।")
    else:
        st.error(f"⚠️ एक्सपोर्ट से पहले {len(val_res['errors'])} त्रुटियाँ ठीक करें:")
        for err in val_res["errors"]:
            st.write(f"- ❌ {err}")

    if val_res["warnings"]:
        st.warning("लेखांकन चेतावनियाँ (Warnings):")
        for w in val_res["warnings"]:
            st.write(f"- ⚠️ {w}")

    if val_res["years"]:
        st.subheader("समेकित वित्तीय तालिका (Normalized Values)")
        yr_sorted = sorted(val_res["years"].keys())
        preview_rows = []
        for sec, flds in SECTIONS.items():
            for fld in flds:
                if any(fld in val_res["years"][y] for y in yr_sorted):
                    r = {"Section": sec, "Field": fld}
                    for y in yr_sorted:
                        r[y] = str(val_res["years"][y].get(fld, ""))
                    preview_rows.append(r)
        if preview_rows:
            st.dataframe(preview_rows, use_container_width=True, hide_index=True)

# ================== TAB 4: EXPORT (5 FORMATS) ==================
with tab_export:
    st.subheader("5 फॉर्मेट में रिपोर्ट डाउनलोड करें")
    report_obj = build_report(draft, val_res["years"])
    safe_base = (
        re.sub(r"[^a-zA-Z0-9_-]+", "_", (draft["c"].get("Company name") or "").strip() or "financial_report").strip("_")
        or "financial_report"
    )

    if not val_res["can_export"]:
        st.warning("नोट: कुछ वैलिडेशन त्रुटियाँ बाकी हैं (टैब 3 देखें), फिर भी आप ड्राफ्ट या आंशिक रिपोर्ट डाउनलोड कर सकते हैं।")

    d1, d2, d3 = st.columns(3)
    with d1:
        try:
            st.download_button(
                "⬇️ JSON डाउनलोड करें",
                data=export_json_bytes(report_obj),
                file_name=f"{safe_base}.json",
                mime="application/json",
                key="dl_json",
            )
        except Exception as exc:
            st.error(f"JSON बनाने में त्रुटि: {exc}")
    with d2:
        try:
            st.download_button(
                "⬇️ Excel (.xlsx) डाउनलोड करें",
                data=export_xlsx_bytes(report_obj, val_res["checks"]),
                file_name=f"{safe_base}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="dl_xlsx",
            )
        except Exception as exc:
            st.error(f"Excel बनाने में त्रुटि: {exc}")
    with d3:
        try:
            st.download_button(
                "⬇️ CSV डाउनलोड करें",
                data=export_csv_bytes(report_obj),
                file_name=f"{safe_base}.csv",
                mime="text/csv",
                key="dl_csv",
            )
        except Exception as exc:
            st.error(f"CSV बनाने में त्रुटि: {exc}")

    d4, d5 = st.columns(2)
    with d4:
        try:
            st.download_button(
                "⬇️ PDF सारांश डाउनलोड करें",
                data=export_pdf_bytes(report_obj, val_res["checks"]),
                file_name=f"{safe_base}.pdf",
                mime="application/pdf",
                key="dl_pdf",
            )
        except Exception as exc:
            st.error(f"PDF बनाने में त्रुटि: {exc}")
    with d5:
        try:
            st.download_button(
                "⬇️ XBRL (.xbrl) डाउनलोड करें",
                data=export_xbrl_bytes(report_obj),
                file_name=f"{safe_base}.xbrl",
                mime="application/xml",
                key="dl_xbrl",
            )
        except Exception as exc:
            st.error(f"XBRL बनाने में त्रुटि: {exc}")
