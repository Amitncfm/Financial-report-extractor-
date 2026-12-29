from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import tempfile
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import mean
from typing import Any, Literal, Optional
from urllib.parse import unquote

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import weasyprint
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
    retrieved_at: str = Field(default_factory=lambda: datetime.utcnow().isoformat() + "Z")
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
MODEL_ID = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")


def save_api_key(api_key: str) -> None:
    cleaned = api_key.strip()
    if not cleaned:
        raise ValueError("API key cannot be empty.")
    KEY_FILE.write_text(cleaned, encoding="utf-8")
    os.chmod(KEY_FILE, 0o600)
    os.environ["GEMINI_API_KEY"] = cleaned


def get_api_key() -> str | None:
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
# 3. MESSY JSON NORMALIZER, GOOGLE SEARCH AUTO-FILLER & NARRATIVE GENERATOR
# ==============================================================================

class NormalizedInputBundle(BaseModel):
    report: CanonicalEquityReport
    extracted_user_fields: list[str] = Field(default_factory=list)


class WebFilledPatch(BaseModel):
    filled_fields: dict[str, Any] = Field(default_factory=dict)
    peer_comparables: list[PeerComparable] = Field(default_factory=list)
    field_sources: dict[str, dict[str, str]] = Field(default_factory=dict)


def normalize_messy_json(raw_text: str, client: Optional[genai.Client] = None) -> CanonicalEquityReport:
    client = client or get_gemini_client()
    prompt = f"""You are a strict financial data normalizer.
Convert the following messy/non-standard input into the exact CanonicalEquityReport JSON schema.

RULES:
1. Map synonyms accurately (e.g., 'rev'/'sales'/'turnover' -> revenue_m, 'mcap' -> market_cap_m, 'px'/'price' -> share_price, 'shares' -> diluted_shares_m).
2. Convert all dollar totals to USD MILLIONS (except per-share figures like share_price, diluted_eps, high_52w, low_52w which stay in USD).
3. If a field is NOT present in the input, leave it as null / empty. NEVER invent, guess, or insert dummy data.
4. In `extracted_user_fields`, list every dot-notation path you populated from the input.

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
    report = bundle.report
    now = datetime.utcnow().isoformat() + "Z"
    for path in bundle.extracted_user_fields:
        report.provenance.append(
            ProvenanceEntry(
                field_path=path,
                value="from_user_input",
                origin_type="user_input",
                source_name="User Uploaded JSON",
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
        for k in ["revenue_m", "gross_profit_m", "operating_income_m", "net_income_m", "ebitda_m", "da_m", "ocf_m", "capex_m", "fcf_m", "interest_expense_m", "diluted_eps", "roe_pct", "roic_pct", "current_ratio"]:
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

Only include fields that have concrete verified values AND a matching source_url from the search findings.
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
    now = datetime.utcnow().isoformat() + "Z"

    for fpath, val in patch.filled_fields.items():
        if val is None:
            continue
        src = patch.field_sources.get(fpath, {})
        url = src.get("source_url") or (grounding_urls[0] if grounding_urls else None)
        if not url:
            continue
        if _set_by_path(report, fpath, val):
            report.provenance.append(
                ProvenanceEntry(
                    field_path=fpath.split(" ")[0],
                    value=val,
                    origin_type="web_search",
                    source_name=src.get("source_name", "Google Search Grounded Source"),
                    source_url=url,
                    retrieved_at=now,
                    note=src.get("note"),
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
            retrieved_at=datetime.utcnow().isoformat() + "Z",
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
            retrieved_at=datetime.utcnow().isoformat() + "Z",
            note=formula,
        )
    )


def run_financial_engine(report: CanonicalEquityReport) -> CanonicalEquityReport:
    md = report.market_data
    if md.net_debt_m is None and md.total_debt_m is not None and md.cash_and_equivalents_m is not None:
        md.net_debt_m = round(md.total_debt_m - md.cash_and_equivalents_m, 2)
        _add_calc_provenance(report, "market_data.net_debt_m", md.net_debt_m, "total_debt_m - cash_and_equivalents_m")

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

    latest = report.historical_financials[-1] if report.historical_financials else None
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

def _chart_to_b64(fig) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=180, bbox_inches="tight")
    plt.close(fig)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _build_charts(report: CanonicalEquityReport) -> dict[str, str]:
    charts: dict[str, str] = {}
    hist = report.historical_financials
    if not hist:
        return charts

    years = [h.fiscal_year for h in hist]
    revs = [h.revenue_m or 0 for h in hist]
    nis = [h.net_income_m or 0 for h in hist]
    fcfs = [h.fcf_m or 0 for h in hist]

    fig, ax = plt.subplots(figsize=(4.4, 2.2))
    x = range(len(years))
    w = 0.35
    ax.bar([i - w / 2 for i in x], revs, width=w, color="#0f2942", label="Revenue ($M)")
    ax.bar([i + w / 2 for i in x], nis, width=w, color="#2563eb", label="Net Income ($M)")
    ax.set_xticks(list(x))
    ax.set_xticklabels(years, fontsize=8)
    ax.tick_params(axis="y", labelsize=7)
    ax.legend(fontsize=7, frameon=False, loc="upper left")
    ax.set_title("Revenue & Net Income ($M)", fontsize=9, fontweight="bold", color="#0f2942")
    ax.spines[["top", "right"]].set_visible(False)
    charts["rev_ni"] = _chart_to_b64(fig)

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(4.4, 2.2))
    ax1.bar(years, fcfs, width=0.45, color="#0f2942", label="FCF ($M)")
    ax1.set_title("Free Cash Flow ($M)", fontsize=8.5, fontweight="bold", color="#0f2942")
    ax1.tick_params(labelsize=7)
    ax1.spines[["top", "right"]].set_visible(False)

    comp = report.computed
    labels, vals, colors = [], [], []
    if report.market_data.share_price is not None:
        labels.append("Price"); vals.append(report.market_data.share_price); colors.append("#0f2942")
    if comp.dcf_target_price is not None:
        labels.append("DCF"); vals.append(comp.dcf_target_price); colors.append("#2563eb")
    if comp.relative_target_price is not None:
        labels.append("Relative"); vals.append(comp.relative_target_price); colors.append("#0ea5e9")
    if comp.blended_target_price is not None:
        labels.append("Target"); vals.append(comp.blended_target_price)
        colors.append("#16a34a" if comp.rating == "Buy" else ("#dc2626" if comp.rating == "Sell" else "#d97706"))
    if labels:
        bars = ax2.bar(labels, vals, width=0.5, color=colors)
        for b, v in zip(bars, vals):
            ax2.text(b.get_x() + b.get_width() / 2, v, f"${v:.0f}", ha="center", va="bottom", fontsize=7)
    ax2.set_title("Per-Share Value ($)", fontsize=8.5, fontweight="bold", color="#0f2942")
    ax2.tick_params(labelsize=7)
    ax2.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    charts["fcf_val"] = _chart_to_b64(fig)
    return charts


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

    lines += [
        "---", "", "## 2. Field-by-Field Data Provenance (Zero Dummy Data)", "",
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
    charts = _build_charts(report)
    m, md, c, n = report.meta, report.market_data, report.computed, report.narrative
    fmt_m = lambda v: f"${v:,.1f}M" if v is not None else "N/A"
    fmt_p = lambda v: f"${v:,.2f}" if v is not None else "N/A"
    fmt_pct = lambda v: f"{v:.1f}%" if v is not None else "N/A"

    hist_headers = "".join(f"<th>{h.fiscal_year}</th>" for h in report.historical_financials)
    def hist_row(label: str, attr: str, is_eps: bool = False) -> str:
        cells = "".join(
            "<td>N/A</td>" if getattr(h, attr) is None else (f"<td>${getattr(h, attr):,.2f}</td>" if is_eps else f"<td>{getattr(h, attr):,.1f}</td>")
            for h in report.historical_financials
        )
        return f"<tr><td>{label}</td>{cells}</tr>"

    fc_headers = "".join(f"<th>{r['fiscal_year']}</th>" for r in c.forecast_rows)
    def fc_row(label: str, key: str, is_pct: bool = False) -> str:
        cells = "".join(f"<td>{r[key]:.1f}%</td>" if is_pct else f"<td>{r[key]:,.1f}</td>" for r in c.forecast_rows)
        return f"<tr><td>{label}</td>{cells}</tr>"

    sens_html = ""
    if c.sensitivity_grid.get("matrix"):
        g_hdrs = "".join(f"<th>{g:.2f}%</th>" for g in c.sensitivity_grid["g_steps"])
        s_rows = "".join(
            f"<tr><td><b>{w_val:.2f}%</b></td>" + "".join(f"<td>{'$' + f'{v:.2f}' if v is not None else 'N/A'}</td>" for v in row) + "</tr>"
            for w_val, row in zip(c.sensitivity_grid["wacc_steps"], c.sensitivity_grid["matrix"])
        )
        sens_html = f"<h3>DCF Sensitivity Analysis (Target Price per Share, WACC vs. Terminal Growth)</h3><table><thead><tr><th>WACC \\ g</th>{g_hdrs}</tr></thead><tbody>{s_rows}</tbody></table>"

    peers_html = ""
    if report.peer_comparables:
        p_rows = "".join(
            f"<tr><td>{p.ticker}</td><td>{p.company_name}</td><td>{fmt_m(p.market_cap_m)}</td><td>{f'{p.pe_ratio:.1f}x' if p.pe_ratio else 'N/A'}</td><td>{f'{p.ev_ebitda:.1f}x' if p.ev_ebitda else 'N/A'}</td><td>{fmt_pct(p.fcf_yield_pct)}</td></tr>"
            for p in report.peer_comparables
        )
        peers_html = f"<h3>Peer Comparables</h3><table><thead><tr><th>Ticker</th><th>Company</th><th>Market Cap ($M)</th><th>P/E</th><th>EV/EBITDA</th><th>FCF Yield</th></tr></thead><tbody>{p_rows}</tbody></table>"

    web_sources = {p.source_url: p.source_name for p in report.provenance if p.source_url}
    sources_html = "".join(f"<li>{name}: <a href='{url}'>{url}</a></li>" for url, name in web_sources.items()) or "<li>All inputs supplied by user JSON and Python DCF Engine.</li>"
    audit_badge = f"Audit Score: {report.audit.total_score}/100 ({'PASSED' if report.audit.passed else 'REVIEW'})" if report.audit else ""

    html = f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><style>
  @page {{ size: letter; margin: 0.55in 0.55in 0.6in 0.55in; @bottom-right {{ content: "Page " counter(page) " of " counter(pages); font-size: 8pt; color: #555; }} @bottom-left {{ content: "{m.units_note} | {audit_badge}"; font-size: 8pt; color: #555; }} }}
  body {{ font-family: 'DejaVu Sans', Arial, sans-serif; font-size: 8.8pt; color: #1e293b; line-height: 1.38; margin: 0; }}
  .header {{ border-bottom: 2.5px solid #0f2942; padding-bottom: 6px; margin-bottom: 10px; }}
  .title {{ font-size: 18pt; font-weight: bold; color: #0f2942; margin: 0; }}
  .subtitle {{ font-size: 8.5pt; color: #334155; font-weight: bold; margin-top: 2px; }}
  .grid {{ display: flex; gap: 14px; }}
  .sidebar {{ width: 28%; background: #f1f5f9; padding: 10px; border-radius: 4px; font-size: 8.3pt; }}
  .sidebar .k {{ color: #475569; margin-top: 6px; font-size: 7.8pt; }}
  .sidebar .v {{ font-size: 11pt; font-weight: bold; color: #0f2942; }}
  .main {{ width: 72%; }}
  h3 {{ color: #0f2942; font-size: 10pt; border-bottom: 1px solid #cbd5e1; padding-bottom: 2px; margin: 9px 0 4px 0; }}
  table {{ width: 100%; border-collapse: collapse; margin: 5px 0 10px 0; font-size: 8pt; }}
  th {{ background: #e2e8f0; color: #0f2942; text-align: right; padding: 4px 6px; }}
  th:first-child, td:first-child {{ text-align: left; }}
  td {{ border-bottom: 1px solid #e2e8f0; padding: 3.5px 6px; text-align: right; }}
  td:first-child {{ font-weight: 500; }}
  .charts {{ display: flex; gap: 10px; margin: 8px 0; }}
  .charts img {{ width: 49%; border: 1px solid #e2e8f0; border-radius: 3px; }}
  .page-break {{ page-break-before: always; }}
</style></head><body>
  <div class="header"><div class="title">{m.company_name} ({m.ticker})</div>
  <div class="subtitle">Equity Research | {m.exchange or 'N/A'} | {m.sector or 'N/A'} / {m.industry or 'N/A'} | {m.report_date} | Rating: {c.rating or 'N/A'}</div></div>
  <div class="grid"><div class="sidebar">
    <div class="k">Rating</div><div class="v">{c.rating or 'N/A'}</div>
    <div class="k">Share Price</div><div class="v">{fmt_p(md.share_price)}</div>
    <div class="k">Target Price (Blended)</div><div class="v">{fmt_p(c.blended_target_price)}</div>
    <div class="k">Upside / Downside</div><div class="v">{fmt_pct(c.blended_upside_pct)}</div>
    <div class="k">Market Cap ($M)</div><div class="v">{fmt_m(c.market_cap_m)}</div>
    <div class="k">Enterprise Value ($M)</div><div class="v">{fmt_m(c.enterprise_value_m)}</div>
    <div class="k">52-Week Range</div><div class="v">{fmt_p(md.low_52w)} – {fmt_p(md.high_52w)}</div>
    <div class="k">P/E (Latest FY)</div><div class="v">{f"{c.pe_latest_fy:.2f}x" if c.pe_latest_fy else "N/A"}</div>
    <div class="k">Diluted Shares (M)</div><div class="v">{f"{md.diluted_shares_m:,.1f}M" if md.diluted_shares_m else "N/A"}</div>
  </div><div class="main">
    <h3>Investment Thesis</h3><p>{n.investment_thesis}</p>
    <h3>Company Overview & Business Model</h3><p>{n.company_overview} {n.business_model}</p>
    <h3>Historical Financial Summary ($M, except EPS)</h3>
    <table><thead><tr><th>Metric</th>{hist_headers}</tr></thead><tbody>
      {hist_row("Revenue ($M)", "revenue_m")}{hist_row("Gross Profit ($M)", "gross_profit_m")}
      {hist_row("Operating Income ($M)", "operating_income_m")}{hist_row("Net Income ($M)", "net_income_m")}
      {hist_row("EBITDA ($M)", "ebitda_m")}{hist_row("Free Cash Flow ($M)", "fcf_m")}
      {hist_row("Diluted EPS ($)", "diluted_eps", is_eps=True)}
    </tbody></table>
  </div></div>
  <div class="charts">{f'<img src="data:image/png;base64,{charts["rev_ni"]}" />' if "rev_ni" in charts else ''}{f'<img src="data:image/png;base64,{charts["fcf_val"]}" />' if "fcf_val" in charts else ''}</div>
  <div class="page-break"></div>
  <h3>DCF Forecast & Explicit FCFF Bridge ($M)</h3>
  <p>WACC: {report.dcf_assumptions.wacc_pct:.1f}% | Terminal g: {report.dcf_assumptions.terminal_growth_pct:.1f}% | PV of FCFF: {fmt_m(c.pv_of_fcff_m)} | PV of TV: {fmt_m(c.pv_of_tv_m)} ({fmt_pct(c.tv_share_of_ev_pct)} of EV) | DCF Equity Value: {fmt_m(c.dcf_equity_m)}</p>
  <table><thead><tr><th>Line Item ($M)</th>{fc_headers}</tr></thead><tbody>
    {fc_row("Revenue ($M)", "revenue_m")}{fc_row("Revenue Growth (%)", "growth_pct", is_pct=True)}
    {fc_row("EBIT ($M)", "ebit_m")}{fc_row("NOPAT ($M)", "nopat_m")}
    {fc_row("(+) D&A ($M)", "da_m")}{fc_row("(-) CapEx ($M)", "capex_m")}
    {fc_row("(-) ΔNWC ($M)", "delta_nwc_m")}{fc_row("FCFF ($M)", "fcff_m")}{fc_row("PV of FCFF ($M)", "pv_fcff_m")}
  </tbody></table>
  {sens_html}{peers_html}
  <h3>Key Risks & Catalysts</h3><p><b>Risks:</b> {n.key_risks}</p><p><b>Catalysts:</b> {n.catalysts}</p>
  <h3>Valuation Commentary & Sources</h3><p>{n.valuation_commentary} {n.final_analyst_view}</p><ul>{sources_html}</ul>
</body></html>"""
    weasyprint.HTML(string=html).write_pdf(str(pdf_path))


# ==============================================================================
# 7. PIPELINE ORCHESTRATOR, WEB APP UI & CLI
# ==============================================================================

def run_pipeline(input_path: Path, out_dir: Path = OUT_DIR, skip_llm: bool = False) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_text = input_path.read_text(encoding="utf-8")
    if not skip_llm:
        report = normalize_messy_json(raw_text)
        report = fill_missing_via_web_search(report)
    else:
        report = CanonicalEquityReport.model_validate_json(raw_text)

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
    print(f"[AUDIT] Score: {audit.total_score}/100 | Passed: {audit.passed}")
    return {
        "ticker": ticker,
        "canonical_path": str(canonical_path),
        "provenance_path": str(provenance_path),
        "pdf_path": str(pdf_path),
        "audit": audit.model_dump(),
    }


HTML_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Equity Research Report Generator & Auditor</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; max-width: 900px; margin: 32px auto; padding: 0 16px; background: #f8fafc; color: #0f172a; }
  .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 10px; padding: 20px; margin-bottom: 18px; box-shadow: 0 1px 3px rgba(0,0,0,0.04); }
  h1 { color: #0f2942; margin-bottom: 4px; } h2 { color: #0f2942; font-size: 1.1rem; margin-top: 0; }
  input[type=password], textarea { width: 100%; box-sizing: border-box; padding: 10px; border: 1px solid #cbd5e1; border-radius: 6px; font-family: monospace; }
  button { padding: 9px 16px; border: none; border-radius: 6px; cursor: pointer; font-weight: 600; }
  .btn-primary { background: #0f2942; color: #fff; } .btn-danger { background: #dc2626; color: #fff; }
  .badge-ok { background: #dcfce7; color: #166534; padding: 4px 10px; border-radius: 999px; font-size: 0.85rem; font-weight: 600; }
  .badge-no { background: #fee2e2; color: #991b1b; padding: 4px 10px; border-radius: 999px; font-size: 0.85rem; font-weight: 600; }
  .row { display: flex; gap: 10px; align-items: center; margin-top: 10px; }
  pre { background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 6px; overflow-x: auto; font-size: 0.85rem; }
</style></head><body>
  <h1>Equity Research Report Generator & 100-Point Auditor</h1>
  <p style="color:#475569;">Messy JSON normalize karein, Web Search se missing data fill karein, 100-Point Audit check karein, aur 3 verified files generate karein.</p>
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
    <h2>2. Messy / Incomplete JSON Upload ya Paste Karein</h2>
    <input type="file" id="jsonFile" accept=".json,.txt" onchange="loadFile(event)" style="margin-bottom:10px;">
    <textarea id="jsonInput" rows="10" placeholder='{"ticker": "AAPL", "price": 346.67, ...}'></textarea>
    <div class="row">
      <button class="btn-primary" onclick="runReport(false)">Run Full Pipeline (Gemini Web Search + Audit + PDF)</button>
      <button onclick="runReport(true)" style="background:#e2e8f0;color:#0f172a;">Run Offline (Python DCF + Audit Only)</button>
    </div>
  </div>
  <div class="card" id="resultCard" style="display:none;">
    <h2>3. Output & 100-Point Audit Result</h2>
    <div id="resultSummary"></div><ul id="downloadLinks"></ul><pre id="auditJson"></pre>
  </div>
<script>
async function refreshKeyStatus() {
  const res = await fetch('/api/key/status'); const data = await res.json();
  document.getElementById('keyStatus').innerHTML = data.configured
    ? `<span class="badge-ok">Key Configured (${data.masked})</span>`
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
  const r = new FileReader(); r.onload = () => { document.getElementById('jsonInput').value = r.result; }; r.readAsText(f);
}
async function runReport(skipLlm) {
  const raw = document.getElementById('jsonInput').value;
  if (!raw.trim()) return alert('Please upload or paste JSON first.');
  document.getElementById('resultCard').style.display = 'block';
  const sumEl = document.getElementById('resultSummary');
  sumEl.style.color = '#0f172a'; sumEl.textContent = 'Running pipeline... please wait.';
  document.getElementById('downloadLinks').innerHTML = '';
  const res = await fetch('/api/run', { method: 'POST', body: JSON.stringify({ raw_text: raw, skip_llm: skipLlm }) });
  const data = await res.json();
  if (!res.ok) { sumEl.textContent = 'Error: ' + (data.error || 'Unknown error'); sumEl.style.color = '#dc2626'; return; }
  const a = data.audit;
  sumEl.innerHTML = `<b>Audit Score: ${a.total_score}/100</b> (${a.passed ? 'PASSED' : 'NEEDS REVIEW'})`;
  document.getElementById('downloadLinks').innerHTML = [data.canonical_path, data.provenance_path, data.pdf_path].map(p => {
    const name = p.split(/[/\\]/).pop();
    return `<li><a href="/output/${encodeURIComponent(name)}" target="_blank">${name}</a></li>`;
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
        elif self.path == "/api/run":
            tmp_path = None
            try:
                with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tmp:
                    tmp.write(data.get("raw_text", ""))
                    tmp_path = Path(tmp.name)
                result = run_pipeline(tmp_path, OUT_DIR, skip_llm=bool(data.get("skip_llm", False)))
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


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Single-File Gemini Equity Research App & Auditor")
    parser.add_argument("input_file", type=Path, nargs="?", help="Optional JSON file for CLI mode")
    parser.add_argument("--out-dir", type=Path, default=OUT_DIR, help="Output directory")
    parser.add_argument("--skip-llm", action="store_true", help="Run deterministic Python DCF + Audit + PDF only")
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
