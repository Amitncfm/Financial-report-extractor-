#!/usr/bin/env python3
"""Annual Report PDF -> JSON (Equity Research Report Generator ke liye).
Chalane ke liye:  pip install flask pdfplumber   phir   python app.py
Browser me kholen: http://127.0.0.1:5000
"""
import io, json, re, urllib.request
from datetime import date
from decimal import Decimal
import pdfplumber
from flask import Flask, request, jsonify

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 100 * 1024 * 1024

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
HEAD = {"Income statement": r"statements? of (profit and loss|operations|income|earnings)",
        "Balance sheet": r"balance sheets?|statements? of financial position",
        "Cash flow": r"statements? of cash flows?|cash flow statement"}
MUST = {"Income statement": r"revenue|net sales", "Balance sheet": r"total assets",
        "Cash flow": r"operating activities"}
NUM = re.compile(r"\(?-?\d[\d,]*(?:\.\d+)?\)?|(?<!\S)[-–—](?!\S)")
TAIL = re.compile(r"^(.*?)((?:\s+(?:\(?-?\d[\d,]*(?:\.\d+)?\)?|[-–—]))+)\s*$")
CO = ("Company name,Ticker,Exchange,Industry,Sector,Country,Currency,Unit (e.g. millions),"
      "Fiscal year-end,Fiscal period,Report date,Share price,52-week high,52-week low,"
      "Diluted shares outstanding").split(",")


def clean(label):
    s = label.lower().replace("’", "").replace("'", "")
    s = re.sub(r"\(.*?\)|[₹$`]", " ", s)
    s = re.sub(r"[^a-z& ]", " ", s)
    s = " ".join(s.split())
    return re.sub(r"^([ivx]{1,4}|[a-h]) (?=\w{3})", "", s)


def value(tok):
    if tok in "-–—":
        return Decimal(0)
    neg = tok.startswith("(") or tok.startswith("-")
    d = Decimal(tok.strip("()-").replace(",", ""))
    return -d if neg else d


END = {"Income statement": r"diluted", "Balance sheet": r"total (equity and liabilities|liabilities and)",
       "Cash flow": r"financing activities"}
ABS = ("Cost of revenue", "R&D", "SG&A", "D&A", "Operating expenses", "Interest expense",
       "Capex (positive)", "Dividends", "Buybacks", "Debt repaid")


def parse(texts, st, start):
    text = texts[start]
    # agla page tabhi jodo jab statement is page par poora na hua ho
    if start + 1 < len(texts) and not re.search(END[st], text, re.I):
        text += "\n" + texts[start + 1]
    text = re.sub(r"[$₹`]", " ", text).replace("( ", "(").replace(" )", ")")
    lines = text.split("\n")
    years = []
    for l in lines[:14]:
        found = list(dict.fromkeys(re.findall(r"(?<![\d,])20[1-3]\d(?![\d,])", l)))
        every = re.findall(r"(?<![\d,])20[1-3]\d(?![\d,])", l)
        if len(found) >= 2 and len(every) > len(found):
            return [], {}            # dohraye column: galat column lene se bachen
        if len(found) >= 2:          # column wali heading line
            years = found[:3]
            break
    if not years:
        head = " ".join(lines[:14])
        years = list(dict.fromkeys(re.findall(r"(?<![\d,])20[1-3]\d(?![\d,])", head)))[:3]
    if len(years) < 2:               # column pakke nahi, to andaza nahi lagana
        return [], {}
    return years, rows(st, lines, len(years))


def rows(st, lines, n):
    out, section, pending = {}, "", ""
    for line in lines:
        m = TAIL.match(line.strip())
        if not m:
            c = clean(line)
            if c == "current assets":
                section = "ca"
            elif re.search(r"non ?current liabilities|long term liabilities", c):
                section = "ncl"
            elif "current liabilities" in c:
                section = "cl"
            elif re.search(r"weighted average|shares used|number of shares", c):
                section = "shares"
            elif "per share" in c:
                section = "eps"
            pending = c
            continue
        label, nums = clean(m.group(1)), NUM.findall(m.group(2))
        if len(nums) < n:
            continue
        vals = [value(x) for x in nums[-n:]]
        key, add = None, False
        if st == "Income statement" and re.match(r"(basic|diluted)\b", label):
            word = label.split()[0].title()
            repeat = word + " EPS" in out and abs(vals[0]) >= 1000
            kind = "shares" if section == "shares" or repeat else "EPS"
            key = word + " " + kind
            if label.startswith("basic and diluted"):
                out.setdefault("Diluted " + kind, vals)
        elif st == "Balance sheet" and label in ("borrowings", "term debt", "debt") and section in ("cl", "ncl"):
            key = "Long-term debt" if section == "ncl" else "Short-term debt"
            add = True
        elif st == "Balance sheet" and label == "investments" and section == "ca":
            key = "Short-term investments"
        elif "outstanding dues" in (label + " " + pending) and section == "cl":
            key, add = "Payables", True
        else:
            for k, pat in FIELDS[st].items():
                if re.fullmatch(pat, label):
                    key, add = k, k in ("Debt issued", "Debt repaid", "Short-term debt")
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


def interim(texts, basis):
    """SEBI Q2 results: 3 quarter, 2 half-year, 1 saal ke column; 2-column BS aur cash flow."""
    def section(pattern, stop):
        for i, t in enumerate(texts):
            t = re.sub(r"[$₹`]", " ", t).replace("( ", "(").replace(" )", ")")
            m = re.search(pattern, t, re.I)
            if m:
                part = t[m.start():]
                end = re.search(stop, part, re.I)
                return i + 1, (part[:end.start()] if end else part).split("\n")
        return None, []

    alone = basis == "standalone"
    pi, inc = section(r"Statement of Audited results of" if alone else r"Statement of Consolidated Audited Results", r"\n1\. Notes")
    pb, bal = section(r"Audited Standalone Balance Sheet" if alone else r"Audited Consolidated Balance Sheet", r"extract of the audited")
    pc, cf = section(r"Audited Standalone Statement of Cash ?flows" if alone else r"Audited Consolidated Statement of Cash ?flows", r"Supplementary information")
    head = next((y for y in (re.findall(r"\b20\d\d\b", l) for l in inc[:14]) if len(y) == 6), None)
    top = " ".join(inc[:14])
    if not (head and "Half-year" in top and "September" in top and "March" in top
            and head[0] == head[3] and int(head[3]) == int(head[4]) + 1):
        raise ValueError("Ye timahi/chhamahi result ka dhaancha abhi samarthit nahi hai (sirf consolidated Q2/H1).")
    prev, cur, full = f"H1 FY{int(head[4]) + 1}", f"H1 FY{int(head[3]) + 1}", f"FY{head[5]}"
    data, pages = {prev: {}, cur: {}, full: {}}, {}

    def put(label, field, v):
        data[label].setdefault(field, v)

    r = rows("Income statement", inc, 6)
    for line in inc:                      # current + deferred tax ka jod
        m = TAIL.match(line.strip())
        if m and clean(m.group(1)) in ("current tax", "deferred tax"):
            v = [value(x) for x in NUM.findall(m.group(2))[-6:]]
            r["Tax expense"] = [a + b for a, b in zip(r.get("Tax expense", [0] * 6), v)]
    for field, v in r.items():
        put(prev, field, v[4])
        put(cur, field, v[3])
        put(full, field, v[5])
    for field, v in rows("Balance sheet", bal, 2).items():
        put(cur, field, v[0])
        put(full, field, v[1])
    for field, v in rows("Cash flow", cf, 2).items():
        put(cur, field, v[0])
        put(prev, field, v[1])
    for name, page, got in (("Income statement", pi, r), ("Balance sheet", pb, bal), ("Cash flow", pc, cf)):
        if got:
            pages[name] = page
    return data, pages, [[prev, cur], [full]]


def find_page(texts, st, basis):
    best, score = None, 0
    for i, t in enumerate(texts):
        low = t.lower()
        top = "\n".join(low.split("\n")[:8])
        if not re.search(HEAD[st], top) or not re.search(MUST[st], low) or "notes to " in top:
            continue
        if basis == "standalone" and "consolidated" in top:
            continue
        n = len(parse(texts, st, i)[1])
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
    if any("Half-year" in t and "Quarter" in t for t in texts):
        data, pages, groups = interim(texts, basis)
        years = [y for g in groups for y in g]
    else:
        data, pages = {}, {}
        for st in FIELDS:
            i = find_page(texts, st, basis)
            if i is None:
                continue
            pages[st] = i + 1
            years, rows = parse(texts, st, i)
            for field, vals in rows.items():
                for y, v in zip(years, vals):
                    data.setdefault(y, {}).setdefault(field, v)
        years = sorted(data)[-3:]
        if not years:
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
            checks.append({"year": y, "name": name, "left": f"{a:,}", "right": f"{b:,}",
                           "diff": f"{a - b:,}", "status": "ok" if a == b else "fail"})

    sample = "\n".join(texts[p - 1] for p in pages.values())
    company = {k: "" for k in CO}
    company["Buy if return is at least %"] = "15"
    company["Sell if return is at most %"] = "-10"
    unit = re.search(r"\b(crores?|lakhs?|millions?|thousands?|billions?)\b", sample, re.I)
    company["Unit (e.g. millions)"] = unit.group(1).lower() if unit else ""
    if re.search(r"₹|\bINR\b|crore|lakh", sample):
        company["Currency"], company["Country"] = "INR", "India"
    elif "$" in sample:
        company["Currency"] = "USD"
    name = re.search(r"^.{2,60}?\b(Limited|Ltd\.?|Inc\.?|Corporation|PLC)\b",
                     "\n".join(texts[:5]), re.M | re.I)
    company["Company name"] = name.group(0).strip() if name else ""
    company["Fiscal year-end"] = years[-1]
    if len(groups) > 1:
        company["Fiscal year-end"] = "March 31"
        name = re.search(r"^([A-Z][\w&. ]{2,50}? Limited)$", sample, re.M)
        company["Company name"] = name.group(1) if name else ""

    wanted = [f for st in FIELDS for f in FIELDS[st] if not f.startswith("_")]
    wanted += ["Total debt", "Basic EPS", "Diluted EPS", "Basic shares",
               "Diluted shares", "Working capital change", "Reported FCF"]
    wanted = list(dict.fromkeys(wanted))     # D&A do baar na gine
    records = []
    for group in groups:       # chhamahi aur saal ko alag report rakha gaya hai
        blank = [{"y": "", "v": {}} for _ in range(3 - len(group))]
        rows_out = [{"y": y, "v": {k: str(v) for k, v in data[y].items()
                                   if not k.startswith("_")}} for y in group]
        records.append({
            "c": dict(company, **({"Fiscal period": group[-1]} if len(groups) > 1 else {})),
            "years": blank + rows_out,
            "custom": [], "v": {}, "peers": [], "t": {}, "exc": {},
            "src": [{"Source name": filename, "Filing type": "Financial results" if len(groups) > 1 else "Annual report",
                     "Section": s, "Page": str(p)} for s, p in pages.items()],
        })
    report = {
        "years": years, "pages": pages, "calculated": calculated, "checks": checks,
        "found": {y: sorted(k for k in data[y] if k in wanted) for y in years},
        "missing": {y: [k for k in wanted if k not in data[y]] for y in years},
        "info_missing": [k for k in CO if not company[k]],
        "coverage": round(100 * sum(k in data[years[-1]] for k in wanted) / len(wanted)),
        "no_statement": [s for s in FIELDS if s not in pages],
    }
    return {"data": records if len(records) > 1 else records[0], "report": report}


# SEC XBRL tags: pehla mila hua tag liya jata hai
TAGS = {
 "Revenue": "RevenueFromContractWithCustomerExcludingAssessedTax Revenues SalesRevenueNet RevenueFromContractWithCustomerIncludingAssessedTax",
 "Cost of revenue": "CostOfRevenue CostOfGoodsAndServicesSold CostOfGoodsSold", "Gross profit": "GrossProfit",
 "R&D": "ResearchAndDevelopmentExpense", "SG&A": "SellingGeneralAndAdministrativeExpense",
 "Operating expenses": "OperatingExpenses", "Operating income": "OperatingIncomeLoss",
 "Interest expense": "InterestExpense InterestExpenseNonoperating",
 "Pretax income": "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
 "Tax expense": "IncomeTaxExpenseBenefit", "Net income": "NetIncomeLoss ProfitLoss",
 "Basic EPS": "EarningsPerShareBasic", "Diluted EPS": "EarningsPerShareDiluted",
 "Basic shares": "WeightedAverageNumberOfSharesOutstandingBasic",
 "Diluted shares": "WeightedAverageNumberOfDilutedSharesOutstanding",
 "Cash": "CashAndCashEquivalentsAtCarryingValue", "Short-term investments": "ShortTermInvestments MarketableSecuritiesCurrent",
 "Receivables": "AccountsReceivableNetCurrent", "Inventory": "InventoryNet", "Current assets": "AssetsCurrent",
 "Total assets": "Assets", "Payables": "AccountsPayableCurrent", "Current liabilities": "LiabilitiesCurrent",
 "Long-term debt": "LongTermDebtNoncurrent LongTermDebtAndCapitalLeaseObligations",
 "Total liabilities": "Liabilities", "Equity": "StockholdersEquity",
 "Retained earnings": "RetainedEarningsAccumulatedDeficit", "Preferred stock": "PreferredStockValue",
 "Minority interest": "MinorityInterest", "_TEL": "LiabilitiesAndStockholdersEquity",
 "_STB": "ShortTermBorrowings CommercialPaper", "_CUR": "LongTermDebtCurrent", "_DC": "DebtCurrent",
 "D&A": "DepreciationDepletionAndAmortization DepreciationAmortizationAndAccretionNet DepreciationAndAmortization",
 "Operating cash flow": "NetCashProvidedByUsedInOperatingActivities",
 "Capex (positive)": "PaymentsToAcquirePropertyPlantAndEquipment PaymentsToAcquireProductiveAssets",
 "Investing cash flow": "NetCashProvidedByUsedInInvestingActivities",
 "Financing cash flow": "NetCashProvidedByUsedInFinancingActivities",
 "Dividends": "PaymentsOfDividends PaymentsOfDividendsCommonStock",
 "Buybacks": "PaymentsForRepurchaseOfCommonStock", "Debt issued": "ProceedsFromIssuanceOfLongTermDebt",
 "Debt repaid": "RepaymentsOfLongTermDebt",
}
GROUPS = {
 "Income statement": ["Revenue","Cost of revenue","Gross profit","R&D","SG&A","Operating expenses","Operating income",
     "Interest expense","Pretax income","Tax expense","Net income","Basic EPS","Diluted EPS","Basic shares","Diluted shares"],
 "Balance sheet": ["Cash","Short-term investments","Receivables","Inventory","Current assets","Total assets","Payables",
     "Short-term debt","Current liabilities","Long-term debt","Total debt","Total liabilities","Equity",
     "Retained earnings","Preferred stock","Minority interest"],
 "Cash flow": ["D&A","Working capital change","Operating cash flow","Capex (positive)","Investing cash flow",
     "Financing cash flow","Reported FCF","Dividends","Buybacks","Debt issued","Debt repaid"],
}


def get_json(url, email):
    req = urllib.request.Request(url, headers={"User-Agent": "ReportExtractor " + email})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r, parse_float=Decimal)


def from_sec(ticker, email):
    ticker = ticker.strip().upper().replace(".", "-")
    if "@" not in email:
        raise ValueError("SEC ke liye apna email likhen.")
    listing = get_json("https://www.sec.gov/files/company_tickers.json", email)
    hit = next((x for x in listing.values() if x["ticker"] == ticker), None)
    if not hit:
        raise ValueError("Ye ticker SEC ki list me nahi mila.")
    cik = int(hit["cik_str"])
    doc = get_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json", email)
    facts = doc["facts"].get("us-gaap", {})

    def annual(tag):
        out = {}
        for unit, items in facts.get(tag, {}).get("units", {}).items():
            if unit not in ("USD", "USD/shares", "shares"):
                continue
            for f in sorted(items, key=lambda x: x["filed"]):   # naya (restated) jeetega
                if not f.get("form", "").startswith("10-K"):
                    continue
                if "start" in f and not 340 <= (date.fromisoformat(f["end"]) - date.fromisoformat(f["start"])).days <= 385:
                    continue
                v = Decimal(f["val"])
                out[f["end"]] = v if unit == "USD/shares" else v / 1000000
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
        y = end[:4] if end[5:7] > "05" else str(int(end[:4]) - 1)    # fiscal saal
        d = {f: v[end] for f, v in values.items() if end in v}
        short = d.get("_DC")
        parts = [d[k] for k in ("_STB", "_CUR") if k in d]
        if short is None and parts:
            short = sum(parts)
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
            tests.append(("Total assets = Liabilities + Equity",
                          d["Total liabilities"] + d["Equity"] + d.get("Minority interest", 0)))
        for name, b in tests:
            checks.append({"year": y, "name": name, "left": f"{a:,}", "right": f"{b:,}",
                           "diff": f"{a - b:,}", "status": "ok" if a == b else "fail"})
        if not tests:
            checks.append({"year": y, "name": "Zaroori total nahi mile", "status": "na"})
        data[y] = d
    years = list(data)
    company = {k: "" for k in CO}
    company.update({"Company name": doc.get("entityName", ""), "Ticker": ticker, "Country": "United States",
                    "Currency": "USD", "Unit (e.g. millions)": "millions", "Fiscal year-end": ends[-1],
                    "Buy if return is at least %": "15", "Sell if return is at most %": "-10"})
    wanted = [f for g in GROUPS.values() for f in g]
    record = {"c": company, "years": [{"y": "", "v": {}}] * (3 - len(years)) +
              [{"y": y, "v": {k: format(v, "f") for k, v in data[y].items() if k in wanted}} for y in years],
              "custom": [], "v": {}, "peers": [], "t": {}, "exc": {},
              "src": [{"Source name": "SEC EDGAR companyfacts", "Filing type": "10-K",
                       "URL": f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"}]}
    report = {"years": years, "pages": {"Source": "SEC XBRL"}, "calculated": calculated, "checks": checks,
              "found": {y: [k for k in wanted if k in data[y]] for y in years},
              "missing": {y: [k for k in wanted if k not in data[y]] for y in years},
              "info_missing": [k for k in CO if not company[k]], "no_statement": [],
              "coverage": round(100 * sum(k in data[years[-1]] for k in wanted) / len(wanted))}
    return {"data": record, "report": report}


def keep(result, chosen):
    """Sirf chuni hui statements rakho."""
    chosen = [g for g in chosen if g in GROUPS] or list(GROUPS)
    allowed = {f for g in chosen for f in GROUPS[g]}
    records = result["data"] if isinstance(result["data"], list) else [result["data"]]
    for rec in records:
        for yr in rec["years"]:
            yr["v"] = {k: v for k, v in yr["v"].items() if k in allowed}
    rp = result["report"]
    for key in ("found", "missing"):
        rp[key] = {y: [k for k in v if k in allowed] for y, v in rp[key].items()}
    total = len(rp["found"][rp["years"][-1]]) + len(rp["missing"][rp["years"][-1]])
    rp["coverage"] = round(100 * len(rp["found"][rp["years"][-1]]) / max(total, 1))
    rp["no_statement"] = [x for x in rp["no_statement"] if x in chosen]
    if "Balance sheet" not in chosen:
        rp["checks"] = []
    return result


PAGE = r"""<!doctype html><html lang="hi"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Annual Report Extractor</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#eef2ff;color:#172554;font:17px/1.6 system-ui,"Noto Sans Devanagari",sans-serif}
header{background:#3730a3;color:#fff;padding:28px 16px;text-align:center;border-bottom:8px solid #f59e0b}
h1{margin:0;font-size:1.8rem}main{max-width:760px;margin:auto;padding:18px}
.big{display:block;width:100%;min-height:76px;margin:14px 0;border:0;border-radius:14px;color:#fff;font:700 1.3rem system-ui;cursor:pointer;padding:14px;text-align:center}
#up{background:#db2777;min-height:130px;border:4px dashed #fbcfe8;display:flex;align-items:center;justify-content:center}
#dl{background:#047857}#bs{background:#c2410c}.big:disabled{opacity:.4;cursor:not-allowed}
.big:focus-visible,#up:focus-within{outline:4px solid #172554}
#file{position:absolute;opacity:0;width:1px}input[type=checkbox]{width:22px;height:22px;margin:8px}label{margin-right:12px}.t{width:100%;font-size:1.1rem;padding:12px;margin:6px 0;border:2px solid #3730a3;border-radius:8px}#sec{background:#1d4ed8}
.box{background:#fff;border-radius:12px;padding:14px 18px;margin:12px 0;border-left:8px solid #3730a3}
.ok{border-color:#059669;background:#ecfdf5}.fail{border-color:#dc2626;background:#fef2f2}.na{border-color:#d97706;background:#fffbeb}
</style></head><body>
<header><h1>Annual Report Extractor</h1>PDF upload karen, JSON download karen, Balance Sheet jaanchen</header>
<main>
<div class="box"><b>Kaunsi statements chahiye?</b><br>
<label><input type="checkbox" class="st" value="Income statement" checked> Profit &amp; Loss</label>
<label><input type="checkbox" class="st" value="Balance sheet" checked> Balance Sheet</label>
<label><input type="checkbox" class="st" value="Cash flow" checked> Cash Flow</label></div>
<div class="box"><b>America: SEC se seedha (consolidated, 10-K)</b><br>
<input class="t" id="tk" placeholder="Ticker, jaise AAPL"><input class="t" id="em" type="email" placeholder="Aapka email (SEC ko bheja jayega)">
<button class="big" id="sec">🇺🇸 SEC se data laayen</button></div>
<div class="box"><b>PDF ke liye:</b> <select class="t" id="basis"><option value="consolidated">Consolidated</option><option value="standalone">Standalone</option></select></div>
<label class="big" id="up">📄 Annual Report PDF upload karen<input type="file" id="file" accept=".pdf"></label>
<div id="msg" role="status"></div>
<button class="big" id="dl" disabled>⬇️ JSON download karen</button>
<button class="big" id="bs" disabled>⚖️ Balance Sheet check karen</button>
<div id="out" aria-live="polite"></div>
</main><script>
const $=i=>document.getElementById(i);let R=null,name="report";
const esc=s=>String(s).replace(/[&<>"]/g,c=>"&#"+c.charCodeAt(0)+";");
const box=(t,c="")=>`<div class="box ${c}">${t}</div>`;
async function load(url,fd,label){
 R=null;$("dl").disabled=$("bs").disabled=true;$("out").innerHTML="";
 document.querySelectorAll(".st:checked").forEach(x=>fd.append("st",x.value));
 $("msg").innerHTML=box("⏳ "+esc(label)+" padha ja raha hai...","na");
 try{const r=await fetch(url,{method:"POST",body:fd}),j=await r.json();
  if(!r.ok)throw Error(j.error);R=j;name=label.replace(/\.pdf$/i,"");
  $("dl").disabled=false;$("bs").disabled=!j.report.checks.length;
  $("msg").innerHTML=box("✅ Data taiyar hai. Ab neeche ke button dabayen.","ok");
 }catch(x){$("msg").innerHTML=box("❌ "+esc(x.message),"fail")}
}
$("file").onchange=async e=>{
 const f=e.target.files[0];if(!f)return;
 const fd=new FormData();fd.append("pdf",f);fd.append("basis",$("basis").value);
 await load("/extract",fd,f.name);e.target.value="";
};
$("sec").onclick=()=>{
 const fd=new FormData();fd.append("ticker",$("tk").value);fd.append("email",$("em").value);
 load("/sec",fd,$("tk").value.trim().toUpperCase()||"SEC");
};
$("dl").onclick=()=>{
 const a=document.createElement("a");
 a.href=URL.createObjectURL(new Blob([JSON.stringify(R.data,null,2)],{type:"application/json"}));
 a.download=name+".json";a.click();
 const p=R.report,miss=p.years.some(y=>p.missing[y].length)||p.info_missing.length||p.no_statement.length;
 let h=box(`<b>Latest saal me ${p.coverage}% figures mili.</b> Har figure PDF se milaayen. Share count ki unit paise wali unit se alag ho sakti hai.`,"na");
 h+=box(miss?"⚠️ JSON download shuru ho gaya, lekin kuch cheezen NAHI mili (neeche dekhen).":"✅ JSON download shuru ho gaya, saari list wali cheezen mil gayi.",miss?"na":"ok");
 h+=box("<b>Page number (PDF se milaan karen):</b> "+esc(Object.entries(p.pages).map(x=>x.join(": ")).join(", ")));
 if(p.no_statement.length)h+=box("<b>Statement nahi mila:</b> "+esc(p.no_statement.join(", ")),"fail");
 for(const y of p.years)h+=box(`<b>${y}</b><br>Mila (${p.found[y].length}): ${esc(p.found[y].join(", "))}<br><br><b>Nahi mila (${p.missing[y].length}):</b> ${esc(p.missing[y].join(", ")||"kuch nahi")}`);
 h+=box("<b>Ye aapko khud bharna hoga:</b> "+esc(p.info_missing.join(", ")),"na");
 if(p.calculated.length)h+=box("<b>Jod kar nikale gaye:</b><br>"+p.calculated.map(esc).join("<br>"));
 $("out").innerHTML=h;
};
$("bs").onclick=()=>{
 $("out").innerHTML=R.report.checks.map(c=>box(`<b>${c.year}: ${esc(c.name)}</b><br>`+(c.status=="na"?"⚠️ Jaanch nahi ho saki":
 `Left: ${c.left}<br>Right: ${c.right}<br>Antar: ${c.diff}<br>${c.status=="ok"?"✅ Match":"❌ Match nahi"}`),c.status)).join("");
};
</script></body></html>"""


@app.errorhandler(413)
def too_big(e):
    return jsonify(error="PDF 100 MB se badi hai."), 413


@app.get("/")
def home():
    return PAGE


@app.post("/extract")
def run():
    f = request.files.get("pdf")
    if not f:
        return jsonify(error="PDF file chunen."), 400
    try:
        return jsonify(keep(extract(f.read(), f.filename, request.form.get("basis", "consolidated")),
                            request.form.getlist("st")))
    except ValueError as e:
        return jsonify(error=str(e)), 422
    except Exception as e:
        return jsonify(error=f"PDF padhne me dikkat: {type(e).__name__}"), 500


@app.post("/sec")
def run_sec():
    try:
        return jsonify(keep(from_sec(request.form.get("ticker", ""), request.form.get("email", "").strip()),
                            request.form.getlist("st")))
    except ValueError as e:
        return jsonify(error=str(e)), 422
    except Exception as e:
        return jsonify(error=f"SEC se data nahi aaya ({type(e).__name__}). Internet aur email jaanchen."), 502


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000)
