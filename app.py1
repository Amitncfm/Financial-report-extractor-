#!/usr/bin/env python3
"""Annual Report PDF / SEC 10-K -> JSON (Streamlit App).

Chalane ke liye:
    pip install streamlit pdfplumber
    streamlit run app.py
"""

import copy
import io
import json
import re
import urllib.error
import urllib.request
from datetime import date
from decimal import Decimal, InvalidOperation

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
        "Operating expenses": r"total (operating expenses|costs and expenses)",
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
        "Capex (positive)": r"(purchases?|payments?|expenditure|additions)\b.*(property|capital assets).*|capital expenditures?",
        "Investing cash flow": r"(net )?cash .*investing activities",
        "Financing cash flow": r"(net )?cash .*financing activities",
        "Dividends": r"(?!.*received)((payments? (of|for) )?(cash )?dividends?|dividends? paid).*",
        "Buybacks": r"(payments? for )?(buy ?back|repurchases?) of .*(shares|stock)",
        "Debt issued": r"proceeds from .*(borrowings|debt|notes).*",
        "Debt repaid": r"repayments? of .*(borrowings|debt|notes).*",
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
    "Current assets": "AssetsCurrent",
    "Total assets": "Assets",
    "Payables": "AccountsPayableCurrent",
    "Current liabilities": "LiabilitiesCurrent",
    "Long-term debt": "LongTermDebtNoncurrent LongTermDebtAndCapitalLeaseObligations",
    "Total liabilities": "Liabilities",
    "Equity": "StockholdersEquity",
    "Retained earnings": "RetainedEarningsAccumulatedDeficit",
    "Preferred stock": "PreferredStockValue",
    "Minority interest": "MinorityInterest",
    "_TEL": "LiabilitiesAndStockholdersEquity",
    "_STB": "ShortTermBorrowings CommercialPaper",
    "_CUR": "LongTermDebtCurrent",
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
        "Cash", "Short-term investments", "Receivables", "Inventory",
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


def clean(label):
    s = label.lower().replace("’", "").replace("‘", "").replace("'", "")
    s = re.sub(r"\(.*?\)|[₹$`]", " ", s)
    s = re.sub(r"[^a-z& ]", " ", s)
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

        if not key:
            continue
        if key in ABS:
            vals = [abs(v) for v in vals]
        if key not in out or label == "total equity":
            out[key] = vals
        elif add:
            out[key] = [a + b for a, b in zip(out[key], vals)]
    return out


def _normalize_pdf_text(text):
    return (
        re.sub(r"[$₹`]", " ", text)
        .replace("\u2212", "-")
        .replace("( ", "(")
        .replace(" )", ")")
    )


def parse(texts, stmt, start):
    text = texts[start]
    # Agla page tabhi jodo jab statement is page par poora na hua ho
    if start + 1 < len(texts) and not re.search(END[stmt], text, re.I):
        text += "\n" + texts[start + 1]
    text = _normalize_pdf_text(text)
    lines = text.split("\n")
    years = []
    for line in lines[:14]:
        every = YEAR_RE.findall(line)
        found = list(dict.fromkeys(every))
        if len(found) >= 2 and len(every) > len(found):
            return [], {}  # Dohraye column: galat column lene se bachen
        if len(found) >= 2:  # Column wali heading line (saare column rakho taaki index na khiske)
            years = found
            break
    if not years:
        head = " ".join(lines[:14])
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
        r"Statement of Audited results of" if alone else r"Statement of Consolidated Audited Results",
        r"\n1\. Notes",
    )
    pb, bal = section(
        r"Audited Standalone Balance Sheet" if alone else r"Audited Consolidated Balance Sheet",
        r"extract of the audited",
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
    if "Tax expense" not in r:
        tax_parts = [Decimal(0)] * 6
        found_tax = False
        for line in inc:  # current + deferred tax ka jod (sirf tab jab total tax na mila ho)
            m = TAIL.match(line.strip())
            if m and clean(m.group(1)) in ("current tax", "deferred tax"):
                nums = NUM.findall(m.group(2))
                if len(nums) >= 6:
                    v = [value(x) for x in nums[-6:]]
                    if all(x is not None for x in v):
                        tax_parts = [a + b for a, b in zip(tax_parts, v)]
                        found_tax = True
        if found_tax:
            r["Tax expense"] = tax_parts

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
        n = len(parse(texts, stmt, i)[1])
        if n:
            n += 1000 if "consolidated" in top else 0
        if n > score:
            best, score = i, n
    return best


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

    if not used_interim:
        data, pages = {}, {}
        for stmt in FIELDS:
            i = find_page(texts, stmt, basis)
            if i is None:
                continue
            pages[stmt] = i + 1
            st_years, parsed_rows = parse(texts, stmt, i)
            for field, vals in parsed_rows.items():
                for y, v in zip(st_years, vals):
                    data.setdefault(y, {}).setdefault(field, v)
        years = sorted(data)[-3:]
        if not years:
            if interim_err is not None:
                raise interim_err
            raise ValueError("Financial statements pehchaan me nahi aaye.")
        groups = [years]

    for y in years:
        d = data[y]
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
                    "status": "ok" if a == b else "fail",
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

    if re.search(r"₹|\bINR\b|crore|lakh", sample, re.I):
        company["Currency"], company["Country"] = "INR", "India"
    elif "$" in sample:
        company["Currency"] = "USD"

    name_match = re.search(
        r"^.{2,60}?\b(Limited|Ltd\.?|Inc\.?|Corporation|PLC)\b",
        "\n".join(texts[:5]),
        re.M | re.I,
    )
    company["Company name"] = name_match.group(0).strip() if name_match else ""
    company["Fiscal year-end"] = years[-1]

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
    for group in groups:  # chhamahi aur saal ko alag report rakha gaya hai
        blank = [{"y": "", "v": {}} for _ in range(max(0, 3 - len(group)))]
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
                "years": blank + rows_out,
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

    info_missing = [
        k for k in CO
        if not company[k] and not (len(groups) > 1 and k == "Fiscal period")
    ]
    report = {
        "years": years,
        "pages": pages,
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

    data, calculated, checks = {}, [], []
    for end in ends:
        y = end[:4] if end[5:7] > "05" else str(int(end[:4]) - 1)  # fiscal saal
        d = {f: v[end] for f, v in values.items() if end in v}

        if y in data:
            checks = [c for c in checks if c["year"] != y]
            calculated = [c for c in calculated if not c.startswith(f"{y}: ")]

        short = d.get("_DC")
        parts = [d[k] for k in ("_STB", "_CUR") if k in d]
        if short is None and parts:
            short = sum(parts, Decimal(0))
        if short is not None:
            d["Short-term debt"] = short
            if "Long-term debt" in d:
                d["Total debt"] = short + d["Long-term debt"]
                calculated.append(f"{y}: Total debt = short-term + long-term")

        if "Gross profit" not in d and "Revenue" in d and "Cost of revenue" in d:
            d["Gross profit"] = d["Revenue"] - d["Cost of revenue"]
            calculated.append(f"{y}: Gross profit = revenue - cost")

        a, tests = d.get("Total assets"), []
        if a is not None and "_TEL" in d:
            tests.append(("Total assets = Liabilities and equity", d["_TEL"]))
        if a is not None and "Total liabilities" in d and "Equity" in d:
            tests.append(
                (
                    "Total assets = Liabilities + Equity",
                    d["Total liabilities"] + d["Equity"] + d.get("Minority interest", Decimal(0)),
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
                    "status": "ok" if a == b else "fail",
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
            "Fiscal year-end": ends[-1],
            "Buy if return is at least %": "15",
            "Sell if return is at most %": "-10",
        }
    )

    wanted = list(dict.fromkeys(f for g in GROUPS.values() for f in g))
    blank = [{"y": "", "v": {}} for _ in range(max(0, 3 - len(years)))]
    rows_out = [
        {"y": y, "v": {k: fmt_dec(v) for k, v in data[y].items() if k in wanted}}
        for y in years
    ]
    record = {
        "c": company,
        "years": blank + rows_out,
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
        "info_missing": [k for k in CO if not company[k]],
        "no_statement": [],
        "coverage": round(100 * sum(k in data[years[-1]] for k in wanted) / len(wanted)),
    }
    return {"data": record, "report": report}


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
    rp["no_statement"] = [x for x in rp["no_statement"] if x in chosen]
    if "Balance sheet" not in chosen:
        rp["checks"] = []
    return res


def render_results(filtered, source_name):
    rp = filtered["report"]
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", source_name).strip("._") or "report"
    json_bytes = json.dumps(filtered["data"], indent=2, ensure_ascii=False).encode("utf-8")

    st.success("✅ Data taiyar hai. Neeche se JSON download karen aur Balance Sheet jaanchen.")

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
            <p>PDF upload karen ya SEC se data laayen, JSON download karen aur Balance Sheet jaanchen</p>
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
            with st.spinner(f"⏳ {ticker.strip().upper() or 'SEC'} ka data laaya ja raha hai..."):
                try:
                    res = from_sec(ticker, email)
                    st.session_state.raw_result = res
                    st.session_state.source_name = ticker.strip().upper() or "SEC"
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
