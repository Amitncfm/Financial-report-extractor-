import csv, difflib, io, json, os, re, threading, uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional, Union

import pdfplumber
import uvicorn
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel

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

def norm(s: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", str(s).lower()).split())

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
    y = re.search(r"\d+$", p).group()
    y = y if len(y) == 4 else "20" + y
    q = re.match(r"Q[1-4]", p, re.I)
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
    clean = re.sub(r"\(\s*notes?\b[^)]*\)", "", label, flags=re.I)
    k = norm(clean)
    if not k:
        return ""
    if k in LABELS:
        field = LABELS[k]
    else:
        m = difflib.get_close_matches(k, LABELS.keys(), n=1, cutoff=0.92)
        field = LABELS[m[0]] if m else ""
    if field == "Gross profit" and "%" in str(raw_val):
        return ""
    if sec == "Cash flow" and field == "Cash":
        return ""
    return field

def detect_context(text: str):
    low = text.lower()
    scope = "Consolidated" if "consolidated" in low else ("Standalone" if "standalone" in low else "")
    sec = ""
    if "balance sheet" in low or "financial position" in low:
        sec = "Balance sheet"
    elif "cash flow" in low:
        sec = "Cash flow"
    elif "statement of profit" in low or "income statement" in low or "statement of operations" in low:
        sec = "Income statement"
    u = UNIT_RE.search(text)
    unit = u.group(1) if u else ""
    return scope, sec, unit

def conflicts(items):
    for i in items:
        i["flags"] = [f for f in i["flags"] if f != "CONFLICT"]
    seen = {}
    for i in items:
        if i["status"] != "REJECTED" and i["field_name"] and i["year"] and i["value"] != "":
            seen.setdefault((i["field_name"], i["year"]), []).append(i)
    for group in seen.values():
        if len({i["value"] for i in group}) > 1:
            for i in group:
                i["flags"].append("CONFLICT")
                if i["status"] == "OK":
                    i["status"] = "REVIEW"

def make_item(pno, tidx, ridx, cidx, label, raw, year, aligned, unit, scope, sec):
    is_dash = str(raw).strip().lower() in DASHES
    val = Decimal("0") if is_dash else dec(raw)
    field = lookup_field(label, raw, sec)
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
        label=label.strip(),
        year=year if aligned else "",
        value="" if val is None else str(val),
        status=status,
        approved=False,
        flags=flags,
        provenance=dict(
            page=pno, table_index=tidx, row_index=ridx, col_index=cidx,
            raw_text=str(raw).strip(), detected_year_column=year if aligned else "",
        ),
    )

def extract(file_obj, max_pages: int = 600):
    items, empty = [], []
    with pdfplumber.open(file_obj) as pdf:
        if len(pdf.pages) > max_pages:
            raise HTTPException(400, f"{max_pages} पन्नों तक की PDF चुनें")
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
                    row_periods = [(ci, parse_period(m[0])) for ci, c in enumerate(cells) if (m := PERIOD_RE.findall(c))]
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
                                items.append(make_item(pno, tidx, ridx, ci, label, raw, years[idx], True, unit, scope, sec))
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
                        items.append(make_item(pno, 0, ridx, cidx, label, raw, yr, aligned, unit, scope, sec))
    conflicts(items)
    return items, empty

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
        if i["field_name"] and i["year"] and i["value"] != "":
            v = years.setdefault(i["year"], {})
            val = Decimal(i["value"])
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
            if v.get(f, 0) < 0:
                errors.append(f"{y}: {f} ऋणात्मक है")
        ta, tl, eq = v.get("Total assets"), v.get("Total liabilities"), v.get("Equity")
        status, diff = "INCOMPLETE", ""
        if None not in (ta, tl, eq):
            extra = v.get("Minority interest", 0) + v.get("Preferred stock", 0)
            diff = str(ta - (tl + eq))
            status = "MISMATCH" if strict(ta, tl + eq) and strict(ta, tl + eq + extra) else "MATCHED"
            if status == "MISMATCH":
                errors.append(f"{y}: Balance Sheet का अंतर {diff}")
        elif ta is not None and eq is not None:
            warnings.append(f"{y}: Total liabilities नहीं मिली, Balance Sheet जाँच अधूरी")
        checks.append(dict(
            year=y,
            total_assets=str(ta if ta is not None else ""),
            liabilities_plus_equity=str(tl + eq) if None not in (tl, eq) else "",
            difference=diff,
            status=status,
        ))

    c = d["c"]
    for k in ["Company name", "Currency", "Unit (e.g. millions)", "Report date", "Share price"]:
        if not c.get(k, "").strip():
            errors.append(f"भरें: {k}")
    for k in ["Share price", "52-week high", "52-week low", "Diluted shares outstanding"]:
        if c.get(k):
            dv = dec(c[k])
            if dv is None:
                errors.append(f"संख्या सही लिखें: {k}")
            elif dv <= 0:
                errors.append(f"शून्य से बड़ा मान लिखें: {k}")

    def valid_dt(x, fmt):
        try:
            return bool(datetime.strptime(x.strip(), fmt))
        except ValueError:
            return False

    if c.get("Report date") and not any(
        valid_dt(c["Report date"], fmt) for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %B %Y")
    ):
        errors.append("Report date ऐसे लिखें: 2026-12-28")
    if not c.get("Diluted shares outstanding") and not any("Diluted shares" in v for v in years.values()):
        errors.append("भरें: Diluted shares outstanding")
    if not any({"Revenue", "Net income"} <= v.keys() for v in years.values()):
        errors.append("कम से कम एक वर्ष का Revenue और Net income चाहिए")

    return dict(can_export=not errors, errors=errors, warnings=warnings, checks=checks, years=years)

def build_report(d, years):
    c = {k: d["c"].get(k, "") for k in C_KEYS}
    src = []
    for i in d["items"]:
        if i["status"] == "REJECTED" or not i["field_name"]:
            continue
        p = i["provenance"]
        sec = next((s for s, f in SECTIONS.items() if i["field_name"] in f), "")
        src.append({
            "Source name": d["filename"], "Filing type": "", "Period": i["year"],
            "Filing date": c["Report date"], "Page": str(p["page"]), "Section": sec,
            "URL": "", "XBRL tag": "", "Original value": p["raw_text"],
            "Currency": c["Currency"], "Unit": c["Unit (e.g. millions)"],
            "Notes": f'Field: {i["field_name"]}; Table: {p["table_index"]}; Row: {p["row_index"]}; Col: {p["col_index"]}; Status: {i["status"]}',
        })
    return {
        "c": c,
        "years": [{"y": y, "v": {f: str(v.get(f, "")) for f in FIELDS}} for y, v in sorted(years.items())],
        "custom": [], "v": dict.fromkeys(V_KEYS, ""), "peers": [],
        "t": dict.fromkeys(T_KEYS, ""), "src": src, "exc": {},
    }

# ================== FASTAPI APP ==================
app = FastAPI()
ROOT = Path(__file__).parent
DRAFTS = ROOT / "drafts"
DRAFTS.mkdir(exist_ok=True)
LOCK = threading.Lock()

class Req(BaseModel):
    session_id: str
    item_id: Optional[str] = None
    mode: Optional[str] = None
    section: Optional[str] = None
    data: Optional[dict] = None
    field_name: Optional[str] = None
    value: Union[str, int, float, None] = None
    year: Union[str, int, None] = None

def draft_path(sid: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{8,64}", str(sid)):
        raise HTTPException(400, "गलत session")
    return DRAFTS / f"{sid}.json"

def load_draft(sid: str) -> dict:
    p = draft_path(sid)
    if not p.exists():
        raise HTTPException(404, "Draft नहीं मिला")
    return json.loads(p.read_text(encoding="utf-8"))

def save_draft(d: dict) -> dict:
    p = draft_path(d["id"])
    tmp = p.with_suffix(f".{uuid.uuid4().hex}.tmp")
    with LOCK:
        tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, p)
    r = validate(d)
    r.pop("years")
    return {**d, **r, "fields": FIELDS, "c_keys": C_KEYS, "c_main": C_MAIN}

def apply_edit(i: dict, b: dict):
    f = b.get("field_name")
    y = str(b.get("year") ),
