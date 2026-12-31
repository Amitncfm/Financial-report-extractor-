#!/usr/bin/env python3
"""Annual Report PDF / SEC 10-K + Yahoo Finance -> JSON (Streamlit App).

Chalane ke liye:
    pip install streamlit pdfplumber yfinance openpyxl
    streamlit run app.py
"""

import copy
import io
import json
import re
import urllib.error
import urllib.request
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import pdfplumber
import streamlit as st

MAX_PDF_BYTES = 100 * 1024 * 1024  # 100 MB

# field -> label patterns (poori label match honi chahiye)
FIELDS = {
    "Income statement": {
        "Revenue": r"(total )?(net )?(revenues?|sales)( from operations?)?",
        "Cost of revenue": r"(total )?cost of (revenues?|sales|goods sold|materials consumed)",
        "Gross profit": r"gross (profit|margin)",
        "R&D": r"research and development( expenses?)?",
        "SG&A": r"selling general and administrat\w+( expenses?)?",
        "D&A": r"depreciation( and amorti[sz]ation)?( expenses?)?",
        "Operating expenses": r"total operating expenses",
        "Operating income": r"operating (profit|income|loss)( loss)?|(income|loss)( loss)? from operations",
        "Interest expense": r"finance costs?|interest expense",
        "Pretax income": r"(profit|income|earnings|loss)( loss)? before (provision for )?(income )?tax(es)?",
        "Tax expense": r"(total )?(income )?tax expense|provision for income taxes",
        "Net income": r"net (profit|income|earnings|loss)( loss| income)?( for the (year|period))?|(profit|loss)( loss)? for the (year|period)",
    },
    "Balance sheet": {
        "Cash": r"cash and cash equivalents",
        "Short-term investments": r"short term investments|current investments|marketable securities",
        "Receivables": r"trade receivables|accounts receivable( net)?( of .*)?",
        "Inventory": r"inventor(y|ies)",
        "Prepaid expenses": r"prepaid expenses?( and other( current)? assets)?",
        "Current assets": r"total current assets",
        "Total assets": r"total assets",
        "Payables": r"trade payables|accounts payable",
        "Short-term debt": r"short term (debt|borrowings)|commercial paper|current (portion|maturities) of long term (debt|borrowings)",
        "Current liabilities": r"total current liabilities",
        "Long-term debt": r"long term (debt|borrowings)( net.*)?",
        "Total liabilities": r"total liabilities",
        "Equity": r"total equity|total (\w+ )?(share|stock)(holders|owners) equity( deficit)?",
        "Retained earnings": r"retained earnings.*|accumulated deficit",
        "Preferred stock": r"preferred stock",
        "Minority interest": r"non controlling interests?|minority interest",
        "_TEL": r"total (equity and liabilities|liabilities and (\w+ )?equity)",
        "_NCL": r"total non current liabilities",
    },
    "Cash flow": {
        "D&A": r"depreciation.*",
        "Operating cash flow": r"(net )?cash (flows? )?(generated |provided |used )?.*operating activities",
        "Capex (positive)": r"(purchases?|payments?|expenditure|additions|acquisitions?)\b.*(property|capital assets|fixed assets).*|capital expenditures?",
        "Investing cash flow": r"(net )?cash .*investing activities",
        "Financing cash flow": r"(net )?cash .*financing activities",
        "Dividends": r"(?!.*received)((payments? (of|for) )?(cash )?dividends?|dividends? paid).*",
        "Buybacks": r"(payments? for )?(buy ?back|repurchases?) of .*(shares|stock)",
        "Debt issued": r"proceeds from .*(borrowings|debt|notes).*",
        "Debt repaid": r"repayments? of .*(borrowings|debt|notes).*",
        "Working capital change": r"(net )?((increase |decrease )+in |changes? in |movements? in )(net )?working capital( changes)?|(net )?working capital (changes?|adjustments)",
        "Reported FCF": r"free cash flows?",
    },
}

HEAD = {
    "Income statement": r"statements? of (profit and loss|operations|income|earnings)",
    "Balance sheet": r"balance sheets?|statements? of financial position",
    "Cash flow": r"statements? of cash flows?|cash flow statement",
}

MUST = {
    "Income statement": r"revenue|net sales",
    "Balance sheet": r"total assets",
    "Cash flow": r"operating activities",
}

END = {
    "Income statement": r"diluted",
    "Balance sheet": r"total (equity and liabilities|liabilities and)",
    "Cash flow": r"financing activities",
}

ABS = (
    "Cost of revenue",
    "R&D",
    "SG&A",
    "D&A",
    "Operating expenses",
    "Interest expense",
    "Capex (positive)",
    "Dividends",
    "Buybacks",
    "Debt repaid",
)

NUM = re.compile(r"\(?-?\d[\d,]*(?:\.\d+)?\)?|(?<!\S)[-–—](?!\S)")
TAIL = re.compile(r"^(.*?)((?:\s+(?:\(?-?\d[\d,]*(?:\.\d+)?\)?|[-–—]))+)\s*$")
YEAR_RE = re.compile(r"(?<![\d,])20[1-3]\d(?![\d,]|\.\d)")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

CO = (
    "Company name,Ticker,Exchange,Industry,Sector,Country,Currency,"
    "Unit (e.g. millions),Fiscal year-end,Fiscal period,Report date,"
    "Share price,52-week high,52-week low,Diluted shares outstanding"
).split(",")

# SEC XBRL tags: pehla mila hua tag liya jata hai
TAGS = {
    "Revenue": "RevenueFromContractWithCustomerExcludingAssessedTax Revenues SalesRevenueNet RevenueFromContractWithCustomerIncludingAssessedTax",
    "Cost of revenue": "CostOfRevenue CostOfGoodsAndServicesSold CostOfGoodsSold",
    "Gross profit": "GrossProfit",
    "R&D": "ResearchAndDevelopmentExpense",
    "SG&A": "SellingGeneralAndAdministrativeExpense",
    "Operating expenses": "OperatingExpenses",
    "Operating income": "OperatingIncomeLoss",
    "Interest expense": "InterestExpense InterestExpenseNonoperating",
    "Pretax income": "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
    "Tax expense": "IncomeTaxExpenseBenefit",
    "Net income": "NetIncomeLoss ProfitLoss",
    "Basic EPS": "EarningsPerShareBasic",
    "Diluted EPS": "EarningsPerShareDiluted",
    "Basic shares": "WeightedAverageNumberOfSharesOutstandingBasic",
    "Diluted shares": "WeightedAverageNumberOfDilutedSharesOutstanding",
    "Cash": "CashAndCashEquivalentsAtCarryingValue",
    "Short-term investments": "ShortTermInvestments MarketableSecuritiesCurrent",
    "Receivables": "AccountsReceivableNetCurrent",
    "Inventory": "InventoryNet",
    "Prepaid expenses": "PrepaidExpenseAndOtherAssetsCurrent PrepaidExpenseCurrent",
    "Current assets": "AssetsCurrent",
    "Total assets": "Assets",
    "Payables": "AccountsPayableCurrent",
    "Current liabilities": "LiabilitiesCurrent",
    "Long-term debt": "LongTermDebtNoncurrent LongTermDebtAndCapitalLeaseObligations",
    "Total liabilities": "Liabilities",
    "Equity": "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
    "_EQ_PAR": "StockholdersEquity",
    "Retained earnings": "RetainedEarningsAccumulatedDeficit",
    "Preferred stock": "PreferredStockValue",
    "Minority interest": "MinorityInterest",
    "_TEL": "LiabilitiesAndStockholdersEquity",
    "_STB": "ShortTermBorrowings",
    "_CP": "CommercialPaper",
    "_CUR": "LongTermDebtCurrent",
    "_LTD": "LongTermDebt",
    "_DC": "DebtCurrent",
    "D&A": "DepreciationDepletionAndAmortization DepreciationAmortizationAndAccretionNet DepreciationAndAmortization",
    "Operating cash flow": "NetCashProvidedByUsedInOperatingActivities",
    "Capex (positive)": "PaymentsToAcquirePropertyPlantAndEquipment PaymentsToAcquireProductiveAssets",
    "Investing cash flow": "NetCashProvidedByUsedInInvestingActivities",
    "Financing cash flow": "NetCashProvidedByUsedInFinancingActivities",
    "Dividends": "PaymentsOfDividends PaymentsOfDividendsCommonStock",
    "Buybacks": "PaymentsForRepurchaseOfCommonStock",
    "Debt issued": "ProceedsFromIssuanceOfLongTermDebt",
    "Debt repaid": "RepaymentsOfLongTermDebt",
}

GROUPS = {
    "Income statement": [
        "Revenue", "Cost of revenue", "Gross profit", "R&D", "SG&A", "D&A",
        "Operating expenses", "Operating income", "Interest expense",
        "Pretax income", "Tax expense", "Net income", "Basic EPS",
        "Diluted EPS", "Basic shares", "Diluted shares",
    ],
    "Balance sheet": [
        "Cash", "Short-term investments", "Receivables", "Inventory", "Prepaid expenses",
        "Current assets", "Total assets", "Payables", "Short-term debt",
        "Current liabilities", "Long-term debt", "Total debt",
        "Total liabilities", "Equity", "Retained earnings",
        "Preferred stock", "Minority interest",
    ],
    "Cash flow": [
        "D&A", "Working capital change", "Operating cash flow",
        "Capex (positive)", "Investing cash flow", "Financing cash flow",
        "Reported FCF", "Dividends", "Buybacks", "Debt issued", "Debt repaid",
    ],
}

# Yahoo Finance helper mappings (strictly aligned with index_final_v2.html)
EXCHANGE_MAP = {
    "NSI": "NSE",
    "BSE": "BSE",
    "BOM": "BSE",
    "NMS": "NASDAQ",
    "NGM": "NASDAQ",
    "NCM": "NASDAQ",
    "NAS": "NASDAQ",
    "NYQ": "NYSE",
    "ASE": "NYSE American",
    "PCX": "NYSE Arca",
    "LSE": "LSE",
    "TOR": "TSX",
}

# Subunit quote currencies on Yahoo Finance (e.g., LSE pence GBp -> GBP / 100)
SUBUNIT_CURRENCIES = {
    "GBp": ("GBP", Decimal("100")),
    "GBX": ("GBP", Decimal("100")),
    "ZAc": ("ZAR", Decimal("100")),
    "ZAC": ("ZAR", Decimal("100")),
    "ILA": ("ILS", Decimal("100")),
}

UNIT_DIVISORS = {
    "crore": Decimal("10000000"),
    "crores": Decimal("10000000"),
    "lakh": Decimal("100000"),
    "lakhs": Decimal("100000"),
    "million": Decimal("1000000"),
    "millions": Decimal("1000000"),
    "billion": Decimal("1000000000"),
    "billions": Decimal("1000000000"),
    "thousand": Decimal("1000"),
    "thousands": Decimal("1000"),
}

PEER_KEYS = ("Name", "P/E", "Forward P/E", "EV/EBITDA", "EV/Sales", "P/B")


def clean(label):
    s = label.lower().replace("’", "").replace("‘", "").replace("'", "")
    s = re.sub(r"\(.*?\)|[₹$`]", " ", s)
    s = re.sub(r"[^a-z ]", " ", s.replace("&", " and "))
    s = " ".join(s.split())
    return re.sub(r"^([ivx]{1,4}|[a-h]) (?=\w{3})", "", s)


def value(tok):
    tok = tok.strip().replace("\u2212", "-")
    if tok in ("-", "–", "—"):
        return Decimal(0)
    neg = tok.startswith("(") or tok.startswith("-")
    cleaned = tok.strip("()-").replace(",", "")
    if not cleaned:
        return None
    try:
        d = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    if d == 0:
        return Decimal(0)
    return -d if neg else d


def fmt_dec(d):
    if not isinstance(d, Decimal):
        d = Decimal(str(d))
    if not d.is_finite():
        return str(d)
    if d == 0:
        return "0"
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s


def fmt_comma(d):
    if not isinstance(d, Decimal):
        d = Decimal(str(d))
    if not d.is_finite():
        return str(d)
    s = fmt_dec(d)
    neg = s.startswith("-")
    if neg:
        s = s[1:]
    if "." in s:
        whole, frac = s.split(".", 1)
        out = f"{int(whole):,}.{frac}"
    else:
        out = f"{int(s):,}"
    return f"-{out}" if neg else out


def _update_section(c, current_section):
    if not c or c.startswith("total "):
        return current_section
    if re.search(r"non ?current assets|long term assets", c):
        return "nca"
    if c == "current assets":
        return "ca"
    if (
        re.search(r"non ?current liabilities|long term liabilities", c)
        and not re.search(r"current (portion|maturities)", c)
    ):
        return "ncl"
    if "current liabilities" in c:
        return "cl"
    if c in ("equity", "shareholders equity", "stockholders equity", "shareholders funds"):
        return "eq"
    if re.search(r"weighted average|shares used|number of shares", c):
        return "shares"
    if "per share" in c:
        return "eps"
    return current_section


def rows(stmt, lines, n):
    if n <= 0:
        return {}
    out, section, pending = {}, "", ""
    tax_parts = {}
    for line in lines:
        m = TAIL.match(line.strip())
        if not m:
            c = clean(line)
            section = _update_section(c, section)
            pending = c
            continue

        label, nums = clean(m.group(1)), NUM.findall(m.group(2))
        if len(nums) < n:
            section = _update_section(label, section)
            pending = label
            continue

        prev_pending = pending
        pending = ""

        vals = [value(x) for x in nums[-n:]]
        if any(v is None for v in vals):
            continue

        key, add = None, False
        if stmt == "Income statement" and re.match(r"(basic|diluted)\b", label):
            word = label.split()[0].title()
            repeat = (word + " EPS" in out) and (max(abs(v) for v in vals) >= 1000)
            explicit_shares = bool(
                re.search(r"weighted average|shares\b", label)
                and not re.search(r"per\s+(?:\w+\s+)?share", label)
            )
            kind = "shares" if (section == "shares" or repeat or explicit_shares) else "EPS"
            key = word + " " + kind
            if label.startswith("basic and diluted"):
                out.setdefault("Diluted " + kind, list(vals))
        elif (
            stmt == "Balance sheet"
            and label in ("borrowings", "term debt", "debt")
            and section in ("cl", "ncl")
        ):
            key = "Long-term debt" if section == "ncl" else "Short-term debt"
            add = True
        elif stmt == "Balance sheet" and label == "investments" and section == "ca":
            key = "Short-term investments"
        elif (
            stmt == "Balance sheet"
            and section == "cl"
            and (
                "outstanding dues" in label
                or ("outstanding dues" in prev_pending and not label.startswith("total "))
            )
        ):
            key, add = "Payables", True
        else:
            for k, pat in FIELDS[stmt].items():
                if re.fullmatch(pat, label):
                    key = k
                    add = k in ("Debt issued", "Debt repaid", "Short-term debt")
                    break

        if stmt == "Income statement" and label in ("current tax", "deferred tax"):
            tax_parts.setdefault(label, vals)
        if not key or (key == "Gross profit" and "%" in m.group(1)):  # "Gross margin %" ratio line nahi leni
            continue
        if key in ABS:
            vals = [abs(v) for v in vals]
        if key not in out or label == "total equity":
            out[key] = vals
        elif add:
            out[key] = [a + b for a, b in zip(out[key], vals)]
    if "Tax expense" not in out and "current tax" in tax_parts:
        out["Tax expense"] = [sum(x, Decimal(0)) for x in zip(*tax_parts.values())]
        out["_TAXSUM"] = [Decimal(1)] * n
    return out


def _normalize_pdf_text(text):
    return (
        re.sub(r"[$₹`]", " ", text)
        .replace("\u2212", "-")
        .replace("( ", "(")
        .replace(" )", ")")
    )


def _fy_ranges(line):
    """'2024-25' ya '2024-2025' ko ek saal (khatam hone wala, 2025) banayen."""
    def repl(m):
        nxt = int(m.group(1)) + 1
        return str(nxt) if int(m.group(2)) in (nxt, nxt % 100) else m.group(0)

    return re.sub(r"(?<![\d,])(20[1-3]\d)\s*[-–]\s*(\d{4}|\d{2})(?![\d-]|,\d)", repl, line)


def parse(texts, stmt, start):
    text = texts[start]
    # Agla page tabhi jodo jab statement is page par poora na hua ho
    for page in texts[start + 1 : start + 3]:
        if re.search(END[stmt], text, re.I):
            break
        text += "\n" + page
    text = _normalize_pdf_text(text)
    lines = text.split("\n")
    years = []
    heading = [_fy_ranges(x) for x in lines[:14]]
    for line in heading:
        every = YEAR_RE.findall(line)
        found = list(dict.fromkeys(every))
        if len(found) >= 2 and len(every) > len(found):
            return [], {}  # Dohraye column: galat column lene se bachen
        if len(found) >= 2:  # Column wali heading line (saare column rakho taaki index na khiske)
            years = found
            break
    if not years:
        head = " ".join(heading)
        years = list(dict.fromkeys(YEAR_RE.findall(head)))
    if len(years) < 2:  # Column pakke nahi, to andaza nahi lagana
        return [], {}
    return years, rows(stmt, lines, len(years))


def interim(texts, basis):
    """SEBI Q2 results: 3 quarter, 2 half-year, 1 saal ke column; 2-column BS aur cash flow."""

    def section(pattern, stop):
        for i, t in enumerate(texts):
            t_clean = _normalize_pdf_text(t)
            m = re.search(pattern, t_clean, re.I)
            if m:
                part = t_clean[m.start():]
                end = re.search(stop, part, re.I)
                return i + 1, (part[:end.start()] if end else part).split("\n")
        return None, []

    alone = basis == "standalone"
    pi, inc = section(
        r"Statement of (?:Un)?audited results of" if alone else r"Statement of Consolidated (?:Un)?audited Results",
        r"\n1\. Notes",
    )
    pb, bal = section(
        r"Audited Standalone Balance Sheet" if alone else r"Audited Consolidated Balance Sheet",
        r"extract of the (?:un)?audited",
    )
    pc, cf = section(
        r"Audited Standalone Statement of Cash ?flows" if alone else r"Audited Consolidated Statement of Cash ?flows",
        r"Supplementary information",
    )

    head = next(
        (y for y in (re.findall(r"\b20\d\d\b", line) for line in inc[:14]) if len(y) == 6),
        None,
    )
    top_low = " ".join(inc[:14]).lower()
    if not (
        head
        and "half-year" in top_low
        and "september" in top_low
        and "march" in top_low
        and head[0] == head[3]
        and int(head[3]) == int(head[4]) + 1
    ):
        raise ValueError(
            "Ye timahi/chhamahi result ka dhaancha abhi samarthit nahi hai (sirf SEBI Q2/H1)."
        )

    prev = f"H1 FY{int(head[4]) + 1}"
    cur = f"H1 FY{int(head[3]) + 1}"
    full = f"FY{head[5]}"
    data, pages = {prev: {}, cur: {}, full: {}}, {}

    def put(label, field, v):
        data[label].setdefault(field, v)

    r = rows("Income statement", inc, 6)
    for field, v in r.items():
        put(prev, field, v[4])
        put(cur, field, v[3])
        put(full, field, v[5])

    bal_rows = rows("Balance sheet", bal, 2)
    for field, v in bal_rows.items():
        put(cur, field, v[0])
        put(full, field, v[1])

    cf_rows = rows("Cash flow", cf, 2)
    for field, v in cf_rows.items():
        put(cur, field, v[0])
        put(prev, field, v[1])

    for name, page, got in (
        ("Income statement", pi, r),
        ("Balance sheet", pb, bal_rows),
        ("Cash flow", pc, cf_rows),
    ):
        if page is not None and got:
            pages[name] = page

    if not pages:
        raise ValueError("Timahi/chhamahi statements ke figures pehchaan me nahi aaye.")

    return data, pages, [[prev, cur], [full]]


def find_page(texts, stmt, basis):
    best, score = None, 0
    for i, t in enumerate(texts):
        low = t.lower()
        top = "\n".join(low.split("\n")[:8])
        if not re.search(HEAD[stmt], top) or not re.search(MUST[stmt], low) or "notes to " in top:
            continue
        if basis == "standalone" and "consolidated" in top:
            continue
        if basis == "consolidated" and "consolidated" not in top:
            continue
        n = len(parse(texts, stmt, i)[1])
        if n:
            n += 1000 if "consolidated" in top else 0
        if n > score:
            best, score = i, n
    return best


def _normalize_tax(d, calc, y):
    """Tax expense ka sign theek karen: agar Pretax - Tax se Net income na mile, par Pretax - |Tax| mile, to |Tax| rakhen."""
    if "Tax expense" not in d or "Pretax income" not in d or "Net income" not in d:
        return
    p, ni, t = d["Pretax income"], d["Net income"], d["Tax expense"]
    tol = max(Decimal("1"), abs(ni) * Decimal("0.001"))
    if abs(p - t - ni) > tol and abs(p - abs(t) - ni) <= tol:
        d["Tax expense"] = abs(t)
        calc.append(f"{y}: Tax expense ka sign Pretax − Net income se theek kiya (positive)")
    elif abs(p - t - ni) > tol and abs(p + abs(t) - ni) <= tol:
        d["Tax expense"] = -abs(t)
        calc.append(f"{y}: Tax expense ka sign Pretax − Net income se theek kiya (tax benefit, negative)")


def _bs_ok(a, b):
    """Rounding tolerance: reported values ki aakhri digit ke 2 unit tak, par Total assets ke 0.1% se zyada kabhi nahi."""
    unit = Decimal(1).scaleb(min(0, a.as_tuple().exponent, b.as_tuple().exponent))
    return abs(a - b) <= min(2 * unit, abs(a) * Decimal("0.001"))


def extract(blob, filename, basis="consolidated"):
    with pdfplumber.open(io.BytesIO(blob)) as pdf:
        texts = [p.extract_text() or "" for p in pdf.pages]
    if len("".join(texts).strip()) < 200:
        raise ValueError("Is PDF me text nahi mila (scanned image hai). Text wali PDF upload karen.")

    calculated = []
    used_interim = False
    interim_err = None

    if any("half-year" in t.lower() and "quarter" in t.lower() for t in texts):
        try:
            data, pages, groups = interim(texts, basis)
            years = [y for g in groups for y in g]
            used_interim = True
        except ValueError as e:
            interim_err = e

    not_consolidated = []
    if not used_interim:
        data, pages = {}, {}
        for stmt in FIELDS:
            i = find_page(texts, stmt, basis)
            if i is None:
                continue
            pages[stmt] = i + 1
            top = "\n".join(texts[i].lower().split("\n")[:8])
            if basis == "consolidated" and "consolidated" not in top:
                not_consolidated.append(stmt)
            st_years, parsed_rows = parse(texts, stmt, i)
            for field, vals in parsed_rows.items():
                for y, v in zip(st_years, vals):
                    data.setdefault(y, {}).setdefault(field, v)
        years = sorted(data)[-3:]
        if not years:
            if interim_err is not None:
                raise interim_err
            if basis == "consolidated":
                raise ValueError("Consolidated financial statements nahi mile, isliye extraction roka gaya. Sirf standalone chahiye to Basis me 'Standalone' chunen.")
            raise ValueError("Financial statements pehchaan me nahi aaye.")
        groups = [years]

    for y in years:
        d = data[y]
        if "_TAXSUM" in d:
            calculated.append(f"{y}: Tax expense = current tax + deferred tax")
        _normalize_tax(d, calculated, y)
        if "Total liabilities" not in d and "_NCL" in d and "Current liabilities" in d:
            d["Total liabilities"] = d["_NCL"] + d["Current liabilities"]
            calculated.append(f"{y}: Total liabilities = non-current + current")
        if "Short-term debt" in d and "Long-term debt" in d:
            d["Total debt"] = d["Short-term debt"] + d["Long-term debt"]
            calculated.append(f"{y}: Total debt = short-term + long-term")

    checks = []
    for y in years:
        d = data[y]
        a = d.get("Total assets")
        tests = []
        if a is not None and "_TEL" in d:
            tests.append(("Total assets = Total equity and liabilities", d["_TEL"]))
        if a is not None and "Total liabilities" in d and "Equity" in d:
            tests.append(("Total assets = Liabilities + Equity", d["Total liabilities"] + d["Equity"]))
        if not tests:
            checks.append({"year": y, "name": "Zaroori total nahi mile", "status": "na"})
        for name, b in tests:
            checks.append(
                {
                    "year": y,
                    "name": name,
                    "left": fmt_comma(a),
                    "right": fmt_comma(b),
                    "diff": fmt_comma(a - b),
                    "status": "ok" if _bs_ok(a, b) else "fail",
                }
            )

    sample = "\n".join(
        texts[p - 1] for p in pages.values() if isinstance(p, int) and 1 <= p <= len(texts)
    )
    company = {k: "" for k in CO}
    company["Buy if return is at least %"] = "15"
    company["Sell if return is at most %"] = "-10"

    unit = re.search(r"\b(crores?|lakhs?|millions?|thousands?|billions?)\b", sample, re.I)
    company["Unit (e.g. millions)"] = unit.group(1).lower() if unit else ""

    inr = re.search(r"₹|\bINR\b|\bRs\.|\bRs\s+(?:in\b|\d)|`\s*in\s|crore|lakh", sample, re.I)
    # Akela "rupee" shabd $ wali report me bhi aa sakta hai, isliye $ ke baad dekhen
    if inr or ("$" not in sample and re.search(r"\brupees?\b", sample, re.I)):
        company["Currency"], company["Country"] = "INR", "India"
    elif "$" in sample:
        company["Currency"] = "USD"

    name_match = re.search(
        r"^.{2,60}?\b(Limited|Ltd\.?|Inc\.?|Corporation|PLC)\b",
        "\n".join(texts[:5]),
        re.M | re.I,
    )
    company["Company name"] = name_match.group(0).strip() if name_match else ""
    month = (
        r"(?:January|February|March|April|May|June|July|August|"
        r"September|October|November|December)"
    )
    fye = re.search(
        rf"(?:years? ended|as at|as of)\s+(\d{{1,2}}(?:st|nd|rd|th)?\s+{month}|{month}\s+\d{{1,2}})\b",
        sample,
        re.I,
    )
    company["Fiscal year-end"] = fye.group(1) if fye else ""

    if len(groups) > 1:
        company["Fiscal year-end"] = "March 31"
        interim_name = re.search(r"^([A-Z][\w&. ]{2,50}? Limited)$", sample, re.M)
        if interim_name:
            company["Company name"] = interim_name.group(1)

    wanted = [f for stmt in FIELDS for f in FIELDS[stmt] if not f.startswith("_")]
    wanted += [
        "Total debt", "Basic EPS", "Diluted EPS", "Basic shares",
        "Diluted shares", "Working capital change", "Reported FCF",
    ]
    wanted = list(dict.fromkeys(wanted))

    records = []
    for group in groups:  # chhamahi aur saal ko alag report rakha gaya hai (bina khali saal jode)
        rows_out = [
            {
                "y": y,
                "v": {k: fmt_dec(v) for k, v in data[y].items() if not k.startswith("_")},
            }
            for y in group
        ]
        records.append(
            {
                "c": dict(company, **({"Fiscal period": group[-1]} if len(groups) > 1 else {})),
                "years": rows_out,
                "custom": [],
                "v": {},
                "peers": [],
                "t": {},
                "exc": {},
                "src": [
                    {
                        "Source name": filename,
                        "Filing type": "Financial results" if len(groups) > 1 else "Annual report",
                        "Section": s,
                        "Page": str(p),
                    }
                    for s, p in pages.items()
                ],
            }
        )

    info_missing = _compute_info_missing(records, is_multi=(len(groups) > 1))
    report = {
        "years": years,
        "pages": pages,
        "not_consolidated": not_consolidated,
        "calculated": calculated,
        "checks": checks,
        "found": {y: sorted(k for k in data[y] if k in wanted) for y in years},
        "missing": {y: [k for k in wanted if k not in data[y]] for y in years},
        "info_missing": info_missing,
        "coverage": round(100 * sum(k in data[years[-1]] for k in wanted) / len(wanted)),
        "no_statement": [s for s in FIELDS if s not in pages],
    }
    return {"data": records if len(records) > 1 else records[0], "report": report}


def get_json(url, email):
    req = urllib.request.Request(url, headers={"User-Agent": "ReportExtractor " + email})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r, parse_float=Decimal)


def from_sec(ticker, email):
    ticker = ticker.strip().upper().replace(".", "-")
    email = email.strip()
    if not ticker:
        raise ValueError("Kripya valid US Ticker likhen (jaise AAPL, MSFT).")
    if not EMAIL_RE.fullmatch(email):
        raise ValueError("SEC ke liye apna sahi email likhen (jaise name@example.com).")

    listing = get_json("https://www.sec.gov/files/company_tickers.json", email)
    if not isinstance(listing, dict):
        raise ValueError("SEC ticker list sahi format me nahi mili.")
    hit = next((x for x in listing.values() if isinstance(x, dict) and x.get("ticker") == ticker), None)
    if not hit:
        raise ValueError("Ye ticker SEC ki list me nahi mila.")

    cik = int(hit["cik_str"])
    doc = get_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json", email)
    if not isinstance(doc, dict):
        raise ValueError("SEC companyfacts data sahi format me nahi mila.")
    facts = (doc.get("facts") or {}).get("us-gaap") or {}

    def annual(tag):
        out = {}
        tag_units = (facts.get(tag) or {}).get("units") or {}
        if not isinstance(tag_units, dict):
            return out
        for unit, items in tag_units.items():
            if unit not in ("USD", "USD/shares", "shares") or not isinstance(items, list):
                continue
            for f in sorted(items, key=lambda x: (x.get("filed") or "") if isinstance(x, dict) else ""):
                if not isinstance(f, dict):
                    continue
                if not (f.get("form") or "").startswith("10-K"):
                    continue
                end_str = f.get("end")
                raw_val = f.get("val")
                if not end_str or raw_val is None or isinstance(raw_val, bool):
                    continue
                try:
                    end_dt = date.fromisoformat(end_str)
                except (TypeError, ValueError):
                    continue
                start_str = f.get("start")
                if start_str:
                    try:
                        days = (end_dt - date.fromisoformat(start_str)).days
                    except (TypeError, ValueError):
                        continue
                    if not 340 <= days <= 385:
                        continue
                try:
                    v = Decimal(str(raw_val))
                except InvalidOperation:
                    continue
                if not v.is_finite():
                    continue
                out[end_str] = v if unit == "USD/shares" else v / Decimal(1000000)
        return out

    values = {}
    for field, tags in TAGS.items():
        values[field] = {}
        for tag in tags.split():
            for end, v in annual(tag).items():
                values[field].setdefault(end, v)

    ends = sorted(values["Net income"])[-3:]
    if not ends:
        raise ValueError("10-K ka US GAAP data nahi mila (20-F / IFRS company abhi samarthit nahi).")

    # fiscal saal: har 10-K ki sabse nayi period ka SEC 'fy' (purane saal ke comparative bhi wahi 'fy' rakhte hain)
    filing = {}
    for tag in TAGS["Net income"].split():
        for items in ((facts.get(tag) or {}).get("units") or {}).values():
            for f in items:
                if (
                    isinstance(f, dict)
                    and (f.get("form") or "").startswith("10-K")
                    and f.get("fp") == "FY"
                    and f.get("accn")
                    and str(f.get("fy")).isdigit()
                    and (f.get("end") or "") > filing.get(f["accn"], ("", 0))[0]
                ):
                    filing[f["accn"]] = (f["end"], int(f["fy"]))
    fy_of = {}
    for end, fy in filing.values():
        if int(end[:4]) - fy in (0, 1):
            fy_of[end] = min(fy, fy_of.get(end, fy))
    offset = int(max(fy_of)[:4]) - fy_of[max(fy_of)] if fy_of else 0

    data, calculated, checks = {}, [], []
    for end in ends:
        y = str(fy_of.get(end, int(end[:4]) - offset))
        d = {f: v[end] for f, v in values.items() if end in v}

        # Expense / outflow fields ko positive normalize karen (HTML schema ke anusaar)
        for k in ABS:
            if k in d:
                d[k] = abs(d[k])

        if y in data:
            checks = [c for c in checks if c["year"] != y]
            calculated = [c for c in calculated if not c.startswith(f"{y}: ")]

        # LongTermDebt me current hissa shamil hota hai, isliye use ghatate hain
        if "Long-term debt" not in d and "_LTD" in d:
            d["Long-term debt"] = d["_LTD"] - d.get("_CUR", 0)
            calculated.append(f"{y}: Long-term debt = total long-term debt - current portion")
        short = d.get("_DC")
        # ShortTermBorrowings me commercial paper pehle se shamil hota hai
        keys = ("_STB", "_CUR") if "_STB" in d else ("_CP", "_CUR")
        parts = [d[k] for k in keys if k in d]
        if short is None and parts:
            short = sum(parts, Decimal(0))
            if len(parts) > 1:
                calculated.append(f"{y}: Short-term debt = sum of short-term debt components")
        if short is not None:
            d["Short-term debt"] = short
            if "Long-term debt" in d:
                d["Total debt"] = short + d["Long-term debt"]
                calculated.append(f"{y}: Total debt = short-term + long-term")

        if "Gross profit" not in d and "Revenue" in d and "Cost of revenue" in d:
            d["Gross profit"] = d["Revenue"] - d["Cost of revenue"]
            calculated.append(f"{y}: Gross profit = revenue - cost")

        if "Equity" not in d and "_EQ_PAR" in d:
            eq_par = d["_EQ_PAR"]
            mi = d.get("Minority interest", Decimal(0))
            if mi != 0:
                if "Total assets" in d and "Total liabilities" in d:
                    a_chk = d["Total assets"]
                    tl_chk = d["Total liabilities"]
                    if abs(a_chk - (tl_chk + eq_par + mi)) < abs(a_chk - (tl_chk + eq_par)):
                        d["Equity"] = eq_par + mi
                        calculated.append(f"{y}: Equity = stockholders equity + minority interest")
                    else:
                        d["Equity"] = eq_par
                else:
                    d["Equity"] = eq_par + mi
                    calculated.append(f"{y}: Equity = stockholders equity + minority interest")
            else:
                d["Equity"] = eq_par

        a, tests = d.get("Total assets"), []
        if a is not None and "_TEL" in d:
            tests.append(("Total assets = Liabilities and equity", d["_TEL"]))
        if a is not None and "Total liabilities" in d and "Equity" in d:
            tests.append(
                (
                    "Total assets = Liabilities + Equity",
                    d["Total liabilities"] + d["Equity"],
                )
            )
        for name, b in tests:
            checks.append(
                {
                    "year": y,
                    "name": name,
                    "left": fmt_comma(a),
                    "right": fmt_comma(b),
                    "diff": fmt_comma(a - b),
                    "status": "ok" if _bs_ok(a, b) else "fail",
                }
            )
        if not tests:
            checks.append({"year": y, "name": "Zaroori total nahi mile", "status": "na"})
        data[y] = d

    years = list(data)
    company = {k: "" for k in CO}
    company.update(
        {
            "Company name": doc.get("entityName", "") or "",
            "Ticker": ticker,
            "Country": "United States",
            "Currency": "USD",
            "Unit (e.g. millions)": "millions",
            "Fiscal year-end": date.fromisoformat(ends[-1]).strftime("%B %d"),
            "Buy if return is at least %": "15",
            "Sell if return is at most %": "-10",
        }
    )

    wanted = list(dict.fromkeys(f for g in GROUPS.values() for f in g))
    rows_out = [
        {"y": y, "v": {k: fmt_dec(v) for k, v in data[y].items() if k in wanted}}
        for y in years
    ]
    record = {
        "c": company,
        "years": rows_out,
        "custom": [],
        "v": {},
        "peers": [],
        "t": {},
        "exc": {},
        "src": [
            {
                "Source name": "SEC EDGAR companyfacts",
                "Filing type": "10-K",
                "URL": f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json",
            }
        ],
    }

    report = {
        "years": years,
        "pages": {"Source": "SEC XBRL"},
        "calculated": calculated,
        "checks": checks,
        "found": {y: [k for k in wanted if k in data[y]] for y in years},
        "missing": {y: [k for k in wanted if k not in data[y]] for y in years},
        "info_missing": _compute_info_missing([record], is_multi=False),
        "no_statement": [],
        "coverage": round(100 * sum(k in data[years[-1]] for k in wanted) / len(wanted)),
    }
    return {"data": record, "report": report}


# ============================================================================
# Yahoo Finance Market Data & Peers Enrichment (strictly matched to HTML schema)
# ============================================================================

def _yf_clean_str(val):
    if val is None or isinstance(val, bool):
        return ""
    s = str(val).strip()
    if s.lower() in ("none", "nan", "inf", "-inf", "+inf", "infinity", "-infinity"):
        return ""
    return s


def _yf_num_str(val, *, positive_only=False, places=2, divisor=Decimal("1")):
    if val is None or isinstance(val, bool):
        return None
    s = str(val).strip()
    if not s or s.lower() in ("none", "nan", "inf", "-inf", "+inf", "infinity", "-infinity"):
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    if not d.is_finite():
        return None
    if positive_only and d <= 0:
        return None
    if divisor != Decimal("1"):
        d = d / divisor
    if places is not None:
        q = Decimal(10) ** (-places)
        d = d.quantize(q, rounding=ROUND_HALF_UP)
        if positive_only and d <= 0:
            return None
    return fmt_dec(d)


def _has_latest_diluted_shares(rec):
    """Check whether the record's latest year already has a valid positive Diluted shares figure."""
    yrs_list = rec.get("years")
    if not isinstance(yrs_list, list) or not yrs_list:
        return False
    valid_yrs = [
        y for y in yrs_list
        if isinstance(y, dict) and _yf_clean_str(y.get("y", ""))
    ]
    latest = valid_yrs[-1] if valid_yrs else (yrs_list[-1] if isinstance(yrs_list[-1], dict) else None)
    if not latest:
        return False
    yv = latest.get("v")
    if not isinstance(yv, dict):
        return False
    return _yf_num_str(yv.get("Diluted shares"), positive_only=True, places=None) is not None


def _compute_info_missing(records, is_multi=False):
    return [
        k for k in CO
        if any(
            not _yf_clean_str(rec.get("c", {}).get(k, ""))
            and not (k == "Diluted shares outstanding" and _has_latest_diluted_shares(rec))
            for rec in records
        )
        and not (is_multi and k == "Fiscal period")
    ]


def _yf_clean_ticker_display(symbol):
    sym = symbol.strip().upper()
    if sym.endswith((".NS", ".BO")):
        return sym[:-3]
    return sym


def _yf_map_exchange(raw_exch):
    ex = _yf_clean_str(raw_exch).upper()
    if not ex:
        return ""
    return EXCHANGE_MAP.get(ex, ex)


def _yf_scale_shares(raw_shares, unit_str):
    if raw_shares is None or isinstance(raw_shares, bool):
        return None, None
    try:
        d = Decimal(str(raw_shares).strip())
    except InvalidOperation:
        return None, None
    if not d.is_finite() or d <= 0:
        return None, None
    unit_key = _yf_clean_str(unit_str).lower()
    divisor = UNIT_DIVISORS.get(unit_key)
    if divisor is None:
        return None, (
            "Unit khali ya anjaan hai, isliye 'Diluted shares outstanding' auto-fill "
            "nahi kiya gaya (galat scaling se bachne ke liye)."
        )
    scaled = (d / divisor).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if scaled <= 0:
        return None, None
    return fmt_dec(scaled), None


def _fetch_yf_info(symbol):
    try:
        import yfinance as yf
    except ImportError as exc:
        raise ImportError(
            "yfinance package install nahi hai. Kripya terminal me chalayen: pip install yfinance"
        ) from exc

    tk = yf.Ticker(symbol)
    info = {}
    try:
        raw_info = tk.info
        if isinstance(raw_info, dict):
            info = dict(raw_info)
    except Exception:
        info = {}

    # Fallback: fast_info se price/52W high-low/shares lein agar info adhura ho
    try:
        fi = tk.fast_info
        if fi is not None:
            for src_key, dst_key in (
                ("last_price", "regularMarketPrice"),
                ("previous_close", "previousClose"),
                ("year_high", "fiftyTwoWeekHigh"),
                ("year_low", "fiftyTwoWeekLow"),
                ("shares", "sharesOutstanding"),
                ("currency", "currency"),
                ("exchange", "exchange"),
            ):
                if info.get(dst_key) is None:
                    try:
                        val = fi[src_key] if hasattr(fi, "__getitem__") else getattr(fi, src_key, None)
                    except Exception:
                        val = None
                    if val is not None:
                        info[dst_key] = val
    except Exception:
        pass

    return info


def _has_meaningful_yf_data(info):
    if not isinstance(info, dict) or not info:
        return False
    check_keys = (
        "currentPrice",
        "regularMarketPrice",
        "previousClose",
        "fiftyTwoWeekHigh",
        "fiftyTwoWeekLow",
        "longName",
        "shortName",
        "sector",
        "industry",
        "beta",
        "forwardEps",
        "trailingPE",
        "forwardPE",
        "enterpriseToEbitda",
        "enterpriseToRevenue",
        "priceToBook",
    )
    for k in check_keys:
        val = info.get(k)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, str):
            if _yf_clean_str(val):
                return True
        else:
            if _yf_num_str(val, positive_only=False, places=None) is not None:
                return True
    return False


def _enforce_html_schema(rec):
    """Ensure every dict value in rec is strictly a clean str (matches index_final_v2.html valid())."""
    for dict_key in ("c", "v", "t", "exc"):
        d = rec.get(dict_key)
        if not isinstance(d, dict):
            rec[dict_key] = {}
        else:
            rec[dict_key] = {str(k): _yf_clean_str(v) for k, v in d.items()}

    if not isinstance(rec.get("years"), list):
        rec["years"] = []
    else:
        clean_years = []
        for yr in rec["years"]:
            if isinstance(yr, dict):
                y_lbl = _yf_clean_str(yr.get("y", "")).replace("|", "")
                yv = yr.get("v")
                clean_yv = (
                    {str(k): _yf_clean_str(v) for k, v in yv.items()}
                    if isinstance(yv, dict)
                    else {}
                )
                if y_lbl or clean_yv:
                    clean_years.append({"y": y_lbl, "v": clean_yv})
        rec["years"] = clean_years

    if not isinstance(rec.get("custom"), list):
        rec["custom"] = []
    else:
        rec["custom"] = [_yf_clean_str(x).replace("|", "") for x in rec["custom"] if _yf_clean_str(x)]

    for list_key in ("peers", "src"):
        lst = rec.get(list_key)
        if not isinstance(lst, list):
            rec[list_key] = []
        else:
            rec[list_key] = [
                {str(k): _yf_clean_str(v) for k, v in item.items()}
                for item in lst
                if isinstance(item, dict)
            ]


def enrich_with_yfinance(
    result,
    company_ticker="",
    peer_tickers_str="",
    overwrite_company=False,
    replace_peers=True,
    fetcher=None,
):
    """Enrich extracted result dict with Yahoo Finance market data, Beta, Forward EPS, and Peers."""
    company_sym = company_ticker.strip().upper()
    raw_peers = [t.strip().upper() for t in re.split(r"[,;\n]+", peer_tickers_str or "") if t.strip()]
    # Deduplicate peer tickers preserving order
    peer_syms = list(dict.fromkeys(raw_peers))

    if not company_sym and not peer_syms:
        raise ValueError("Kripya kam se kam Company Ticker ya Peer Tickers likhen.")

    fetch_fn = fetcher or _fetch_yf_info
    res = copy.deepcopy(result)
    records = res["data"] if isinstance(res["data"], list) else [res["data"]]
    is_multi = isinstance(res["data"], list) and len(res["data"]) > 1

    today_iso = date.today().isoformat()
    warnings = []
    filled_summary = []
    used_tickers = []

    # 1. Company Market Data + Beta + Forward EPS
    if company_sym:
        c_fetch_failed = False
        try:
            c_info = fetch_fn(company_sym)
        except ImportError:
            raise
        except Exception as exc:
            c_info = {}
            c_fetch_failed = True
            warnings.append(f"Company ticker '{company_sym}' fetch karne me dikkat: {exc}")

        if c_fetch_failed:
            pass
        elif not _has_meaningful_yf_data(c_info):
            warnings.append(
                f"Company ticker '{company_sym}' ka valid data Yahoo Finance par nahi mila."
            )
        else:
            used_tickers.append(company_sym)
            raw_cur = _yf_clean_str(c_info.get("currency"))
            subunit_info = SUBUNIT_CURRENCIES.get(raw_cur)
            if subunit_info:
                currency_str, price_divisor = subunit_info
                warnings.append(
                    f"{company_sym}: Yahoo Finance currency '{raw_cur}' (subunit) mili; "
                    f"Share price aur 52-week range ko {fmt_dec(price_divisor)} se bhaag dekar "
                    f"'{currency_str}' me badla gaya hai. Forward EPS skip kiya gaya hai "
                    f"(subunit mismatch se bachne ke liye)."
                )
            else:
                currency_str, price_divisor = raw_cur.upper(), Decimal("1")

            price_str = (
                _yf_num_str(c_info.get("currentPrice"), positive_only=True, places=2, divisor=price_divisor)
                or _yf_num_str(c_info.get("regularMarketPrice"), positive_only=True, places=2, divisor=price_divisor)
                or _yf_num_str(c_info.get("previousClose"), positive_only=True, places=2, divisor=price_divisor)
            )
            hi52_str = _yf_num_str(
                c_info.get("fiftyTwoWeekHigh"), positive_only=True, places=2, divisor=price_divisor
            )
            lo52_str = _yf_num_str(
                c_info.get("fiftyTwoWeekLow"), positive_only=True, places=2, divisor=price_divisor
            )
            if hi52_str and lo52_str and Decimal(hi52_str) < Decimal(lo52_str):
                hi52_str, lo52_str = None, None
                warnings.append(f"{company_sym}: 52-week high/low range valid nahi mili, skip kiya gaya.")

            exch_str = _yf_map_exchange(c_info.get("exchange"))
            sector_str = _yf_clean_str(c_info.get("sector"))
            industry_str = _yf_clean_str(c_info.get("industry"))
            country_str = _yf_clean_str(c_info.get("country"))
            cname_str = _yf_clean_str(c_info.get("longName")) or _yf_clean_str(c_info.get("shortName"))
            ticker_display = _yf_clean_ticker_display(company_sym)

            beta_str = _yf_num_str(c_info.get("beta"), positive_only=False, places=2)
            feps_str = (
                None
                if subunit_info
                else _yf_num_str(c_info.get("forwardEps"), positive_only=True, places=2)
            )

            company_updates = {
                "Share price": price_str,
                "52-week high": hi52_str,
                "52-week low": lo52_str,
                "Ticker": ticker_display,
                "Exchange": exch_str,
                "Sector": sector_str,
                "Industry": industry_str,
                "Country": country_str,
                "Currency": currency_str,
                "Company name": cname_str,
            }

            shares_warned = False
            diluted_preserved_warned = False
            currency_warned = False
            fields_set = set()
            price_sensitive_keys = {"Currency", "Share price", "52-week high", "52-week low"}

            for rec in records:
                c = rec.setdefault("c", {})
                v = rec.setdefault("v", {})

                existing_cur = _yf_clean_str(c.get("Currency", "")).upper()
                currency_mismatch = not currency_str or existing_cur != currency_str
                if currency_mismatch and not currency_warned and not (existing_cur and currency_str):
                    warnings.append(
                        f"{company_sym}: currency confirm nahi hui (Yahoo: '{currency_str or '-'}', "
                        f"Report: '{existing_cur or '-'}'). Currency, Share price, 52-week range aur "
                        f"Forward EPS skip kiye gaye."
                    )
                    currency_warned = True
                if currency_mismatch and not currency_warned:
                    warnings.append(
                        f"Currency mismatch: Report '{existing_cur}' me hai lekin Yahoo Finance ticker "
                        f"'{company_sym}' '{currency_str}' me hai (Indian stocks ke liye .NS / .BO lagayen). "
                        f"Currency, Share price, 52-week range, Forward EPS aur Shares skip kiye gaye."
                    )
                    currency_warned = True

                for k, val_s in company_updates.items():
                    if not val_s:
                        continue
                    if currency_mismatch and k in price_sensitive_keys:
                        continue
                    if overwrite_company or not _yf_clean_str(c.get(k, "")):
                        c[k] = val_s
                        fields_set.add(k)

                if not _yf_clean_str(c.get("Report date", "")):
                    c["Report date"] = today_iso
                    fields_set.add("Report date")

                # Yahoo ka sharesOutstanding BASIC shares hai: 'Diluted shares outstanding' me kabhi nahi likhte
                if c_info.get("sharesOutstanding") is not None and not shares_warned:
                    warnings.append(
                        "Yahoo Finance ke BASIC shares 'Diluted shares outstanding' me nahi bhare gaye. "
                        "Filing ke 'Diluted shares' use honge; na hon to khud bharen."
                    )
                    shares_warned = True

                if beta_str is not None and (overwrite_company or not _yf_clean_str(v.get("beta", ""))):
                    v["beta"] = beta_str
                    fields_set.add("beta (WACC helper)")

                if not currency_mismatch and feps_str is not None and (
                    overwrite_company or not _yf_clean_str(v.get("feps", ""))
                ):
                    v["feps"] = feps_str
                    fields_set.add("feps (Forward EPS)")

            if fields_set:
                filled_summary.append(
                    f"Company ({company_sym}): {', '.join(sorted(fields_set))}"
                )

    # 2. Peer Multiples
    fetched_peers = []
    for p_sym in peer_syms:
        try:
            p_info = fetch_fn(p_sym)
        except ImportError:
            raise
        except Exception as exc:
            warnings.append(f"Peer '{p_sym}' fetch nahi hua: {exc}")
            continue

        if not _has_meaningful_yf_data(p_info):
            warnings.append(f"Peer '{p_sym}' ka valid data Yahoo Finance par nahi mila (skip kiya gaya).")
            continue

        p_name = _yf_clean_str(p_info.get("shortName")) or _yf_clean_str(p_info.get("longName")) or p_sym
        peer_row = {
            "Name": p_name,
            "P/E": _yf_num_str(p_info.get("trailingPE"), positive_only=True, places=2) or "",
            "Forward P/E": _yf_num_str(p_info.get("forwardPE"), positive_only=True, places=2) or "",
            "EV/EBITDA": _yf_num_str(p_info.get("enterpriseToEbitda"), positive_only=True, places=2) or "",
            "EV/Sales": _yf_num_str(p_info.get("enterpriseToRevenue"), positive_only=True, places=2) or "",
            "P/B": _yf_num_str(p_info.get("priceToBook"), positive_only=True, places=2) or "",
        }
        # Ensure exact PE keys only and all strings
        peer_row = {k: _yf_clean_str(peer_row.get(k, "")) for k in PEER_KEYS}
        fetched_peers.append(peer_row)
        used_tickers.append(p_sym)

    if fetched_peers:
        for rec in records:
            if replace_peers:
                rec["peers"] = copy.deepcopy(fetched_peers)
            else:
                existing = rec.setdefault("peers", [])
                by_name = {
                    _yf_clean_str(p.get("Name", "")).lower(): idx
                    for idx, p in enumerate(existing)
                    if isinstance(p, dict)
                }
                for fp in fetched_peers:
                    key = fp["Name"].lower()
                    if key in by_name:
                        existing[by_name[key]] = copy.deepcopy(fp)
                    else:
                        existing.append(copy.deepcopy(fp))
                        by_name[key] = len(existing) - 1
        filled_summary.append(
            f"Peers ({len(fetched_peers)}): {', '.join(p['Name'] for p in fetched_peers)}"
        )

    # 3. Source entry (deduplicated & merges tickers across multiple Yahoo Finance runs)
    if used_tickers:
        for rec in records:
            src_list = rec.setdefault("src", [])
            prev_tickers = []
            kept_src = []
            for s in src_list:
                if isinstance(s, dict) and s.get("Source name") == "Yahoo Finance":
                    notes = _yf_clean_str(s.get("Notes", ""))
                    if notes.startswith("Tickers:"):
                        prev_tickers.extend(
                            t.strip() for t in notes.split(":", 1)[1].split(",") if t.strip()
                        )
                else:
                    kept_src.append(s)
            all_tickers = list(dict.fromkeys(prev_tickers + used_tickers))
            kept_src.append(
                {
                    "Source name": "Yahoo Finance",
                    "Filing type": "Market Data & Peers",
                    "Filing date": today_iso,
                    "Notes": f"Tickers: {', '.join(all_tickers)}",
                }
            )
            rec["src"] = kept_src

    # 4. Enforce strict HTML JSON schema on all records & refresh report["info_missing"]
    for rec in records:
        _enforce_html_schema(rec)

    rp = res.get("report")
    if isinstance(rp, dict):
        rp["info_missing"] = _compute_info_missing(records, is_multi=is_multi)

    return res, filled_summary, warnings


def keep(result, chosen):
    """Sirf chuni hui statements rakho (original data ko bina badle)."""
    res = copy.deepcopy(result)
    chosen = [g for g in chosen if g in GROUPS] or list(GROUPS)
    allowed = {f for g in chosen for f in GROUPS[g]}

    records = res["data"] if isinstance(res["data"], list) else [res["data"]]
    for rec in records:
        for yr in rec["years"]:
            yr["v"] = {k: v for k, v in yr["v"].items() if k in allowed}
        if isinstance(rec.get("src"), list):
            rec["src"] = [
                s for s in rec["src"]
                if not isinstance(s, dict)
                or s.get("Section") not in GROUPS
                or s.get("Section") in chosen
            ]

    rp = res["report"]
    for key in ("found", "missing"):
        rp[key] = {y: [k for k in v if k in allowed] for y, v in rp[key].items()}

    if rp["years"]:
        latest = rp["years"][-1]
        total = len(rp["found"].get(latest, [])) + len(rp["missing"].get(latest, []))
        rp["coverage"] = round(100 * len(rp["found"].get(latest, [])) / max(total, 1))
    else:
        rp["coverage"] = 0

    rp["pages"] = {k: v for k, v in rp["pages"].items() if k not in GROUPS or k in chosen}
    rp["calculated"] = [
        c for c in rp["calculated"]
        if (": " not in c or " = " not in c)
        or c.split(": ", 1)[1].split(" = ", 1)[0] in allowed
    ]
    rp["calculated"] = [c for c in rp["calculated"] if " ka sign " not in c or "Tax expense" in allowed]
    rp["not_consolidated"] = [x for x in rp.get("not_consolidated", []) if x in chosen]
    rp["no_statement"] = [x for x in rp["no_statement"] if x in chosen]
    if "Balance sheet" not in chosen:
        rp["checks"] = []
    is_multi = isinstance(res["data"], list) and len(res["data"]) > 1
    rp["info_missing"] = _compute_info_missing(records, is_multi=is_multi)
    return res


def render_yfinance_section():
    """Optional Yahoo Finance enrichment UI for extracted data."""
    with st.expander("📈 Yahoo Finance se Market Data & Peers Joden (Optional)", expanded=bool(st.session_state.get("yf_feedback"))):
        st.caption(
            "Share price, 52-week high/low, Sector, Industry, Beta, Forward EPS aur Peer multiples "
            "direct Yahoo Finance se JSON me joden (Indian stocks ke liye .NS / .BO lagayen)."
        )
        c1, c2 = st.columns(2)
        with c1:
            yf_company = st.text_input(
                "Company Ticker (Yahoo Finance)",
                placeholder="Jaise INFY.NS, TCS.NS, AAPL",
                key="yf_company_ticker",
            )
        with c2:
            yf_peers = st.text_input(
                "Peer Tickers (comma separated)",
                placeholder="Jaise TCS.NS, WIPRO.NS, HCLTECH.NS",
                key="yf_peer_tickers",
            )

        o1, o2 = st.columns(2)
        with o1:
            overwrite_company = st.checkbox(
                "Overwrite existing Company fields",
                value=False,
                key="yf_overwrite_company",
            )
        with o2:
            replace_peers = st.checkbox(
                "Replace existing Peers list",
                value=True,
                key="yf_replace_peers",
            )

        if st.button(
            "📈 Yahoo Finance se Market Data & Peers Joden",
            type="secondary",
            use_container_width=True,
            key="btn_yf_enrich",
        ):
            with st.spinner("⏳ Yahoo Finance se live market data aur peers laaye ja rahe hain..."):
                try:
                    enriched, filled, warns = enrich_with_yfinance(
                        st.session_state.raw_result,
                        company_ticker=yf_company,
                        peer_tickers_str=yf_peers,
                        overwrite_company=overwrite_company,
                        replace_peers=replace_peers,
                    )
                    st.session_state.raw_result = enriched
                    st.session_state.yf_feedback = {
                        "filled": filled,
                        "warnings": warns,
                        "error": None,
                    }
                    st.rerun()
                except (ValueError, ImportError) as e:
                    st.session_state.yf_feedback = {
                        "filled": [],
                        "warnings": [],
                        "error": str(e),
                    }
                except Exception as e:
                    st.session_state.yf_feedback = {
                        "filled": [],
                        "warnings": [],
                        "error": f"Yahoo Finance data laane me dikkat ({type(e).__name__}): {e}",
                    }

        fb = st.session_state.get("yf_feedback")
        if fb:
            if fb.get("error"):
                st.error(f"❌ {fb['error']}")
            if fb.get("filled"):
                st.success("✅ Yahoo Finance data jud gaya:\n\n" + "\n\n".join(f"- {x}" for x in fb["filled"]))
            for w in fb.get("warnings", []):
                st.warning(f"⚠️ {w}")


def render_results(filtered, source_name):
    rp = filtered["report"]
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", source_name).strip("._") or "report"
    json_bytes = json.dumps(filtered["data"], indent=2, ensure_ascii=False).encode("utf-8")

    st.success("✅ Data taiyar hai. Neeche se JSON download karen aur Balance Sheet jaanchen.")

    render_yfinance_section()

    col_dl, col_clr = st.columns([3, 1])
    with col_dl:
        st.download_button(
            label="⬇️ JSON download karen",
            data=json_bytes,
            file_name=f"{safe_name}.json",
            mime="application/json",
            type="primary",
            use_container_width=True,
            key="btn_json_download",
        )
    with col_clr:
        if st.button("🗑️ Clear", use_container_width=True, key="btn_clear"):
            st.session_state.raw_result = None
            st.session_state.source_name = "report"
            st.session_state.error_msg = None
            st.session_state.yf_feedback = None
            st.session_state._clear_yf_inputs = True
            st.rerun()

    tab_report, tab_bs, tab_json = st.tabs(
        ["📊 Extraction Report", "⚖️ Balance Sheet Check", "🔍 JSON Preview"]
    )

    with tab_report:
        st.metric("Latest saal me mili figures (Coverage)", f"{rp['coverage']}%")
        st.info(
            "Har figure PDF ya SEC filing se milaayen. Share count ki unit paise wali unit se alag ho sakti hai."
        )

        has_missing = (
            any(rp["missing"].get(y, []) for y in rp["years"])
            or bool(rp["info_missing"])
            or bool(rp["no_statement"])
        )
        if has_missing:
            st.warning("⚠️ Kuch cheezen NAHI mili (neeche dekhen).")
        else:
            st.success("✅ Saari list wali cheezen mil gayi.")

        if rp["pages"]:
            pages_str = ", ".join(f"{k}: {v}" for k, v in rp["pages"].items())
            st.write(f"**Page number / Source (milaan karen):** {pages_str}")

        if rp.get("not_consolidated"):
            st.warning(
                f"⚠️ {', '.join(rp['not_consolidated'])}: page heading me 'Consolidated' nahi mila. "
                "Ye standalone figures ho sakte hain, PDF se milaayen."
            )

        if rp["no_statement"]:
            st.error(f"**Statement nahi mila:** {', '.join(rp['no_statement'])}")

        for y in rp["years"]:
            found_list = rp["found"].get(y, [])
            missing_list = rp["missing"].get(y, [])
            with st.expander(
                f"📅 {y} — Mila: {len(found_list)} | Nahi mila: {len(missing_list)}",
                expanded=(y == rp["years"][-1]),
            ):
                st.write(
                    f"**Mila ({len(found_list)}):** "
                    + (", ".join(found_list) if found_list else "kuch nahi")
                )
                st.write(
                    f"**Nahi mila ({len(missing_list)}):** "
                    + (", ".join(missing_list) if missing_list else "kuch nahi")
                )

        if rp["info_missing"]:
            st.warning(f"**Ye aapko khud bharna hoga:** {', '.join(rp['info_missing'])}")

        if rp["calculated"]:
            st.info(
                "**Jod / ghata kar nikale gaye:**\n\n"
                + "\n\n".join(f"- {c}" for c in rp["calculated"])
            )

    with tab_bs:
        checks = rp["checks"]
        if not checks:
            st.info("Balance Sheet chuni nahi gayi hai ya Balance Sheet check uplabdh nahi hai.")
        else:
            for c in checks:
                if c["status"] == "na":
                    st.warning(f"**{c['year']}: {c['name']}**\n\n⚠️ Jaanch nahi ho saki")
                elif c["status"] == "ok":
                    st.success(
                        f"**{c['year']}: {c['name']}**\n\n"
                        f"Left: `{c['left']}` | Right: `{c['right']}` | Antar: `{c['diff']}` — ✅ Match"
                    )
                else:
                    st.error(
                        f"**{c['year']}: {c['name']}**\n\n"
                        f"Left: `{c['left']}` | Right: `{c['right']}` | Antar: `{c['diff']}` — ❌ Match nahi"
                    )

    with tab_json:
        st.json(filtered["data"])


def main():
    st.set_page_config(
        page_title="Annual Report Extractor",
        page_icon="📄",
        layout="centered",
    )

    st.markdown(
        """
        <style>
        .app-header {
            background: #3730a3;
            color: #ffffff;
            padding: 20px 16px;
            border-radius: 12px;
            text-align: center;
            border-bottom: 6px solid #f59e0b;
            margin-bottom: 18px;
        }
        .app-header h1 {
            margin: 0 0 6px 0;
            font-size: 1.7rem;
            color: #ffffff;
        }
        .app-header p {
            margin: 0;
            font-size: 1rem;
            color: #e0e7ff;
        }
        </style>
        <div class="app-header">
            <h1>📄 Annual Report Extractor</h1>
            <p>PDF upload karen ya SEC se data laayen, Yahoo Finance joden, JSON download karen aur Balance Sheet jaanchen</p>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if "raw_result" not in st.session_state:
        st.session_state.raw_result = None
    if "source_name" not in st.session_state:
        st.session_state.source_name = "report"
    if "error_msg" not in st.session_state:
        st.session_state.error_msg = None
    if "yf_feedback" not in st.session_state:
        st.session_state.yf_feedback = None
    if st.session_state.pop("_clear_yf_inputs", False):
        st.session_state.yf_company_ticker = ""
        st.session_state.yf_peer_tickers = ""

    with st.container(border=True):
        st.subheader("Kaunsi statements chahiye?")
        c1, c2, c3 = st.columns(3)
        inc_on = c1.checkbox("Profit & Loss", value=True, key="chk_inc")
        bs_on = c2.checkbox("Balance Sheet", value=True, key="chk_bs")
        cf_on = c3.checkbox("Cash Flow", value=True, key="chk_cf")

    chosen = []
    if inc_on:
        chosen.append("Income statement")
    if bs_on:
        chosen.append("Balance sheet")
    if cf_on:
        chosen.append("Cash flow")

    if not chosen:
        st.warning("⚠️ Kam se kam ek statement zaroor chunen.")

    tab_pdf, tab_sec = st.tabs(["📄 Annual Report PDF", "🇺🇸 SEC EDGAR (US 10-K)"])

    with tab_pdf:
        basis = st.selectbox(
            "PDF Basis chunen",
            options=["consolidated", "standalone"],
            format_func=lambda x: "Consolidated" if x == "consolidated" else "Standalone",
            key="pdf_basis",
        )
        uploaded_pdf = st.file_uploader(
            "Annual Report PDF upload karen (Max 100 MB)",
            type=["pdf"],
            key="pdf_uploader",
        )
        if st.button(
            "📄 PDF se Data Nikalen",
            type="primary",
            use_container_width=True,
            disabled=(uploaded_pdf is None or not chosen),
            key="btn_pdf_extract",
        ):
            st.session_state.error_msg = None
            st.session_state.yf_feedback = None
            st.session_state.yf_company_ticker = ""
            st.session_state.yf_peer_tickers = ""
            blob = uploaded_pdf.getvalue()
            if len(blob) > MAX_PDF_BYTES:
                st.session_state.raw_result = None
                st.session_state.error_msg = "PDF 100 MB se badi hai."
            else:
                with st.spinner(f"⏳ {uploaded_pdf.name} padha ja raha hai..."):
                    try:
                        res = extract(blob, uploaded_pdf.name, basis=basis)
                        st.session_state.raw_result = res
                        st.session_state.source_name = (
                            re.sub(r"\.pdf$", "", uploaded_pdf.name, flags=re.I) or "report"
                        )
                    except ValueError as e:
                        st.session_state.raw_result = None
                        st.session_state.error_msg = str(e)
                    except Exception as e:
                        st.session_state.raw_result = None
                        if "password" in type(e).__name__.lower() or "password" in str(e).lower():
                            st.session_state.error_msg = "Ye PDF password-protected hai. Kripya bina password wali PDF upload karen."
                        else:
                            st.session_state.error_msg = f"PDF padhne me dikkat: {type(e).__name__}: {e}"

    with tab_sec:
        ticker = st.text_input("US Ticker", placeholder="Jaise AAPL, MSFT", key="sec_ticker")
        email = st.text_input(
            "Aapka Email (SEC EDGAR User-Agent ke liye zaroori)",
            placeholder="name@example.com",
            key="sec_email",
        )
        if st.button(
            "🇺🇸 SEC se Data Laayen",
            type="primary",
            use_container_width=True,
            disabled=not chosen,
            key="btn_sec_fetch",
        ):
            st.session_state.error_msg = None
            st.session_state.yf_feedback = None
            with st.spinner(f"⏳ {ticker.strip().upper() or 'SEC'} ka data laaya ja raha hai..."):
                try:
                    res = from_sec(ticker, email)
                    st.session_state.raw_result = res
                    norm_ticker = ticker.strip().upper().replace(".", "-")
                    st.session_state.source_name = norm_ticker or "SEC"
                    st.session_state.yf_company_ticker = norm_ticker
                    st.session_state.yf_peer_tickers = ""
                except ValueError as e:
                    st.session_state.raw_result = None
                    st.session_state.error_msg = str(e)
                except urllib.error.HTTPError as e:
                    st.session_state.raw_result = None
                    st.session_state.error_msg = (
                        f"SEC server error (HTTP {e.code}). Kripya sahi email aur ticker jaanchen."
                    )
                except urllib.error.URLError:
                    st.session_state.raw_result = None
                    st.session_state.error_msg = "SEC se sampark nahi ho saka. Internet connection jaanchen."
                except Exception as e:
                    st.session_state.raw_result = None
                    st.session_state.error_msg = f"SEC se data nahi aaya ({type(e).__name__})."

    if st.session_state.error_msg:
        st.error(f"❌ {st.session_state.error_msg}")

    if st.session_state.raw_result is not None and chosen:
        filtered = keep(st.session_state.raw_result, chosen)
        render_results(filtered, st.session_state.source_name)


if __name__ == "__main__":
    main()

# ERG3SM-START  (Three-Statement Model data upload; additive only)
import csv as _e3csv

_E3F = [['g', 'Revenue growth %', 0, 1], ['gm', 'Gross margin %', 0, 1], ['rdp', 'R&D % revenue', 0, 1], ['sgap', 'SG&A % revenue', 0, 1], ['oxp', 'Other opex % revenue', 0, 1], ['dap', 'D&A % opening PP&E', 0, 1], ['ic', 'Interest rate on opening cash %', 0, 1], ['kd', 'Interest rate on average debt %', 0, 1], ['t', 'Tax rate %', 0, 1], ['nop', 'Other non-operating', 0, 1], ['dso', 'Receivable days', 0, 1], ['dio', 'Inventory days', 0, 1], ['dpo', 'Payable days', 0, 1], ['prep', 'Prepaid % revenue', 0, 1], ['accp', 'Accrued % revenue', 0, 1], ['capex', 'Capex (positive)', 0, 1], ['disp', 'Disposals at book value', 0, 1], ['acq', 'Acquisitions (to goodwill)', 0, 1], ['buy', 'Investment purchases', 0, 1], ['sale', 'Investment sales', 0, 1], ['sbca', 'Stock-based comp', 0, 1], ['dtax', 'Deferred tax expense', 0, 1], ['stdi', 'Short-term debt issued', 0, 1], ['stdr', 'Short-term debt repaid', 0, 1], ['di', 'Long-term debt issued', 0, 1], ['dr', 'Long-term debt repaid', 0, 1], ['eqi', 'Equity issued', 0, 1], ['bbv', 'Buybacks (value)', 0, 1], ['shi', 'Shares issued', 0, 1], ['shr', 'Shares repurchased', 0, 1], ['po', 'Dividend payout %', 0, 1], ['dil', 'Dilutive shares', 0, 1], ['rev', 'Revenue', 1, 0], ['cogs', 'COGS', 1, 0], ['rd', 'R&D', 1, 0], ['sga', 'SG&A', 1, 0], ['da', 'D&A', 1, 0], ['oox', 'Other operating expenses', 1, 0], ['intinc', 'Interest income', 1, 0], ['intexp', 'Interest expense', 1, 0], ['nonop', 'Other non-operating', 1, 0], ['tax', 'Income tax', 1, 0], ['sh', 'Basic weighted shares', 1, 0], ['dsh', 'Diluted weighted shares', 1, 0], ['cash', 'Cash', 1, 0], ['sti', 'Short-term investments', 1, 0], ['ar', 'Receivables', 1, 0], ['inv', 'Inventory', 1, 0], ['pre', 'Prepaid', 1, 0], ['oca', 'Other current assets', 1, 0], ['ppe', 'PP&E', 1, 0], ['intg', 'Intangibles', 1, 0], ['gw', 'Goodwill', 1, 0], ['lti', 'Long-term investments', 1, 0], ['dta', 'Deferred tax assets', 1, 0], ['onca', 'Other non-current assets', 1, 0], ['ap', 'Payables', 1, 0], ['acc', 'Accrued expenses', 1, 0], ['std', 'Short-term debt', 1, 0], ['cpltd', 'Current portion LTD', 1, 0], ['ocl', 'Other current liabilities', 1, 0], ['ltd', 'Long-term debt', 1, 0], ['dtl', 'Deferred tax liabilities', 1, 0], ['oncl', 'Other non-current liabilities', 1, 0], ['cs', 'Common stock and APIC', 1, 0], ['re', 'Retained earnings', 1, 0], ['pref', 'Preferred stock', 1, 0], ['nci', 'Non-controlling interest', 1, 0], ['oe', 'Other equity (incl. treasury)', 1, 0], ['cni', 'Net income', 1, 0], ['cda', 'D&A', 1, 0], ['sbc', 'Stock-based comp', 1, 0], ['cdt', 'Deferred tax', 1, 0], ['car', 'Change in receivables', 1, 0], ['cin', 'Change in inventory', 1, 0], ['cpr', 'Change in prepaid', 1, 0], ['cap', 'Change in payables', 1, 0], ['cac', 'Change in accruals', 1, 0], ['onc', 'Other non-cash', 1, 0], ['cx', 'Capital expenditure', 1, 0], ['aq', 'Acquisitions', 1, 0], ['ads', 'Asset disposals', 1, 0], ['pin', 'Purchase of investments', 1, 0], ['sin', 'Sale of investments', 1, 0], ['oin', 'Other investing', 1, 0], ['iss', 'Debt issuance', 1, 0], ['rep', 'Debt repayment', 1, 0], ['eq', 'Equity issuance', 1, 0], ['bb', 'Share buybacks', 1, 0], ['dv', 'Dividends paid', 1, 0], ['ofn', 'Other financing', 1, 0], ['fx', 'FX impact', 1, 0], ['beg', 'Beginning cash', 1, 0], ['she', 'Ending shares', 1, 0]]
_E3Y = ["FY-2A", "FY-1A", "FY0A", "FY+1E", "FY+2E", "FY+3E", "FY+4E", "FY+5E"]
_E3M = {"co": "Company name", "tk": "Ticker", "cur": "Currency", "fye": "Year-end", "std": "US GAAP / IFRS", "unit": "Unit"}


def erg3sm_template():
    buf = io.StringIO()
    w = _e3csv.writer(buf)
    w.writerow(["key", "Line item"] + _E3Y)
    for k, label in _E3M.items():
        w.writerow(["meta_" + k, label, ""])
    for k, label, h, f in _E3F:
        w.writerow([k, label] + ["" if (h if i < 3 else f) else "n/a" for i in range(8)])
    return buf.getvalue().encode("utf-8-sig")


def erg3sm_parse(table):
    model, errors, seen = {"v": {}}, [], set()
    fields = {k: (label, h, f) for k, label, h, f in _E3F}
    table = [["" if c is None else str(c).strip() for c in row] for row in table]
    if not table or table[0][2:10] != _E3Y:
        return model, ["Header row template se match nahi karti."]
    for row in table[1:]:
        k = row[0] if row else ""
        if not k:
            continue
        if k in seen or (k not in fields and not (k.startswith("meta_") and k[5:] in _E3M)):
            errors.append(f"Duplicate ya unknown key: {k}")
            continue
        seen.add(k)
        if k.startswith("meta_"):
            model[k[5:]] = row[2] if len(row) > 2 else ""
            continue
        label, h, f = fields[k]
        for i, s in enumerate(row[2:10]):
            if not (h if i < 3 else f) or s.lower() in ("", "n/a"):
                continue
            t = re.sub(r"[$₹€£\s]", "", s.replace(",", "").replace("\u2212", "-"))
            neg = t.startswith("(") and t.endswith(")")
            t = t[1:-1] if neg else t
            pct = t.endswith("%")
            try:
                n = Decimal(t[:-1] if pct else t)
                if not n.is_finite() or (pct and "%" not in label) or (neg and t.startswith(("-", "+"))):
                    raise InvalidOperation
            except InvalidOperation:
                errors.append(f"{label} {_E3Y[i]}: galat value '{s}'")
                continue
            if "%" in label and not pct and abs(n) > 1:
                errors.append(f"{label} {_E3Y[i]}: '{s}' ko % chinh ke saath likhen")
                continue
            n = -n if neg else n
            model["v"][f"{k}|{i}"] = str(n / 100 if pct else n)
    return model, errors


def erg3sm_upload():
    with st.expander("🧮 Three-Statement Model: data upload"):
        st.download_button("⬇️ Template (CSV)", erg3sm_template(), "3_statement_template.csv", "text/csv", key="erg3sm_t")
        up = st.file_uploader("Bhari hui template (CSV ya XLSX)", type=["csv", "xlsx"], key="erg3sm_u")
        if up is None:
            return
        try:
            if up.name.lower().endswith(".xlsx"):
                import openpyxl
                book = openpyxl.load_workbook(io.BytesIO(up.getvalue()), data_only=True)
                table = [
                    [
                        f"{Decimal(str(c.value)) * 100}%"
                        if "%" in c.number_format and type(c.value) in (int, float)
                        else c.value
                        for c in row
                    ]
                    for row in book.active.iter_rows()
                ]
                raw = openpyxl.load_workbook(io.BytesIO(up.getvalue())).active
                if any(c.data_type == "f" and book.active[c.coordinate].value is None for r in raw.iter_rows() for c in r):
                    st.warning("Kuch formula cells ki value saved nahi hai. File Excel me Save karke dobara upload karein.")
            else:
                table = list(_e3csv.reader(io.StringIO(up.getvalue().decode("utf-8-sig"))))
            model, errors = erg3sm_parse(table)
            for key, val in model["v"].items():
                k, i = key.split("|")
                label = next(x[1] for x in _E3F if x[0] == k)
                if int(i) < 3 and k in "cx aq pin rep bb dv".split() and Decimal(val) > 0:
                    errors.append(f"{label} {_E3Y[int(i)]}: cash outflow negative me likhen")
                if int(i) >= 3 and k in "capex disp acq buy sale sbca stdi stdr di dr eqi bbv shi shr po dso dio dpo".split() and Decimal(val) < 0:
                    errors.append(f"{label} {_E3Y[int(i)]}: negative value allowed nahi hai")
        except ImportError:
            st.error("openpyxl install nahi hai. Chalayen: pip install openpyxl")
            return
        except Exception as e:
            st.error(f"File padhi nahi ja saki ({type(e).__name__}).")
            return
        if errors:
            st.error("\n\n".join(errors[:20]))
            return
        assets = "cash sti ar inv pre oca ppe intg gw lti dta onca".split()
        claims = "ap acc std cpltd ocl ltd dtl oncl cs re pref nci oe".split()
        for i in range(3):
            if any(f"{k}|{i}" not in model["v"] for k in assets + claims):
                st.warning(f"{_E3Y[i]}: Balance Sheet adhoori hai (zero ho to 0 likhein).")
                continue
            diff = sum(Decimal(model["v"][f"{k}|{i}"]) for k in assets) - sum(Decimal(model["v"][f"{k}|{i}"]) for k in claims)
            if abs(diff) > Decimal("0.001"):
                st.warning(f"{_E3Y[i]}: Balance Sheet match nahi, difference {diff}")
        st.download_button("⬇️ Model JSON (HTML mein Import JSON karein)", json.dumps(model), "model_3sm.json", "application/json", key="erg3sm_j")


if __name__ == "__main__":
    erg3sm_upload()
# ERG3SM-END
