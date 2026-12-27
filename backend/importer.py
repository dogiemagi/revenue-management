"""Smart Import: turn pasted bank / UPI SMS text into transaction candidates.

A web page cannot read SMS, so the user pastes messages (copied from their phone or Messages for Web) and this
module extracts date, amount, direction, counterparty and a suggested category. Nothing here touches the database
or logs the text. Bank wording varies, so the parser is deliberately generic (amount + direction keyword +
counterparty heuristics) rather than one regex per bank; unrecognised messages are reported back, never guessed.
"""
import re
from datetime import date, timedelta
from typing import Optional

MAX_MESSAGES = 200

_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

_AMOUNT_RS = re.compile(r"(?:\brs\.?|\binr|₹)\s*([\d,]+(?:\.\d{1,2})?)", re.I)
_AMOUNT_BARE = re.compile(r"\b(?:debited|credited)\s+(?:by|for|with)\s+([\d,]+\.\d{1,2})\b", re.I)    # SBI style: "debited by 450.00"
_BALANCE_CTX = re.compile(r"(?:bal(?:ance)?|avl|avail(?:able)?|lmt|limit|min(?:imum)?|outstanding|o/s)\W{0,12}$", re.I)
_DEBIT = re.compile(r"\b(debited|debit|spent|sent|paid|withdrawn|purchase|payment)\b", re.I)
_CREDIT = re.compile(r"\b(credited|credit|received|deposited|refund(?:ed)?|cashback)\b", re.I)
_REF = re.compile(r"(?:\bref(?:erence)?\.?(?:\s*(?:no|num|number)\.?)?|\bupi(?:\s*ref)?|\butr|\brrn|\brefno)\s*[:.\-]?\s*(\d{9,14})", re.I)

# ---------- message classification (runs before any amount is read) ----------
# A completed payment is the only kind that becomes a transaction. The rest are reported, never guessed at.
_NOT_A_TRANSACTION = [
    ("failed", re.compile(r"\b(?:fail(?:ed|ure)|declin(?:ed|e)|unsuccessful|not\s+(?:be\s+)?process(?:ed)?|cancell?ed|timed?\s*out)\b", re.I),
     "Looks like a failed or cancelled payment"),
    ("upcoming", re.compile(r"\b(?:will\s+be\s+debited|shall\s+be\s+debited|is\s+due|due\s+on|scheduled|upcoming|pre-?notification|e-?mandate|mandate|standing\s+instruction|\bNACH\b|SIP\s+of)\b", re.I),
     "Looks like a notice about an upcoming payment, not one that happened"),
    ("request", re.compile(r"\b(?:collect\s+request|requesting\s+payment|has\s+requested|payment\s+request|approve\s+the\s+request)\b", re.I),
     "Looks like a payment request, not a completed payment"),
    ("promo", re.compile(r"\b(?:pre-?approved|apply\s+now|avail\s+(?:a\s+)?loan|instant\s+loan|offer\s+ends|lowest\s+interest|click\s+here|t\s*&\s*c\s+apply|congratulations)\b", re.I),
     "Looks like a promotional message"),
    ("otp", re.compile(r"\b(?:otp|one[- ]time\s+password|verification\s+code|do\s+not\s+share)\b", re.I),
     "Looks like a one-time password"),
]

# Money that moved, but is not spending: counting these as expenses double-counts the real spending.
_TRANSFER_KINDS = [
    (re.compile(r"\b(?:atm|cash\s+withdraw(?:al|n)|withdrawn\s+at|nwd|cash\s+wdl)\b", re.I), "ATM cash withdrawal"),
    (re.compile(r"(?:received\s+towards\s+your\s+(?:\w+\s+){0,2}card|towards\s+(?:your\s+)?(?:credit\s+)?card\s+(?:bill|payment|due)|credit\s+card\s+(?:bill\s+)?payment|card\s+bill\s+paid|\bCC\s*PMT\b|\bcredit\s+card\s+bill\b)", re.I), "Credit card bill payment"),
    (re.compile(r"\b(?:transferred\s+to\s+your\s+own|self\s+transfer|own\s+account)\b", re.I), "Transfer between your accounts"),
]

_REFUND = re.compile(r"\b(?:refund(?:ed)?|reversal|reversed|charge-?back)\b", re.I)


def classify(text: str):
    """Returns (kind, label). kind is one of:
       'payment'  - real money moved, record it
       'transfer' - money moved but it is not spending (ATM, card bill, own-account transfer)
       'refund'   - money coming back
       anything else - do not record; label explains why."""
    for name, pattern, reason in _NOT_A_TRANSACTION:
        if pattern.search(text):
            # "any amount debited will be reversed" is a failure notice; a settled refund is not
            if name == "failed" and _REFUND.search(text) and re.search(r"\bhas\s+been\s+(?:refunded|reversed)\b", text, re.I):
                break
            return name, reason
    for pattern, label in _TRANSFER_KINDS:
        if pattern.search(text):
            return "transfer", label
    if _REFUND.search(text):
        return "refund", "Refund"
    return "payment", ""


_DATE_NAMED = re.compile(r"\b(\d{1,2})[\s\-/.]?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[\s\-/.,]*(\d{2,4})\b", re.I)
_DATE_NUM = re.compile(r"\b(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})\b")
_DATE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")

_NAME = r"([A-Za-z][A-Za-z0-9@._&'\- ]{1,38}?)"
_END = r"(?=\s*(?:\(|\[|\.\s|\.$|,|;|\bon\b|\bref\b|\brefno\b|\bupi\b|\butr\b|\bfrom\b|\bavl\b|\bbal\b|\bcredited\b|\bdebited\b|\bnot you\b|\bif not\b|$))"
_TO_PATTERNS = [
    re.compile(r"\b(?:trf|transfer(?:red)?|paid|sent)?\s*to\s+(?:vpa\s+)?" + _NAME + _END, re.I),
    re.compile(r";\s*" + _NAME + r"\s+credited", re.I),                                # ICICI: "debited ...; MERCHANT credited."
    re.compile(r"\bat\s+" + _NAME + _END, re.I),                                        # card-style: "spent at MERCHANT"
]
_FROM_PATTERNS = [
    re.compile(r"\b(?:trf|transfer(?:red)?)?\s*from\s+(?:vpa\s+)?" + _NAME + _END, re.I),
    re.compile(r"\bby\s+(?!\d)" + _NAME + _END, re.I),
]
_STOP_NAMES = {"a/c", "ac", "acct", "account", "your", "bank", "upi", "vpa", "the", "you", "xx", "avl", "bal"}

# suggested category by keyword (checked against counterparty + whole message, lowercase)
KEYWORDS = [
    ("Dining", ["swiggy", "zomato", "restaurant", "cafe", "dominos", "pizza", "mcdonald", "kfc", "starbucks", "bakery", "biryani", "eatery"]),
    ("Groceries", ["bigbasket", "blinkit", "zepto", "dmart", "grocery", "supermarket", "instamart", "jiomart", "fresh", "kirana", "vegetable"]),
    ("Transport", ["uber", "ola", "rapido", "metro", "irctc", "redbus", "fuel", "petrol", "diesel", "hp pay", "fastag", "parking", "cab"]),
    ("Shopping", ["amazon", "flipkart", "myntra", "ajio", "nykaa", "meesho", "lifestyle", "decathlon", "croma", "reliance retail"]),
    ("Entertainment", ["netflix", "spotify", "hotstar", "bookmyshow", "prime video", "youtube", "gaana", "inox", "pvr"]),
    ("Utilities", ["airtel", "jio", "vodafone", "vi prepaid", "bsnl", "electricity", "bescom", "tneb", "water", "gas", "broadband", "act fibernet", "dth", "tata play", "recharge", "bill"]),
    ("Health", ["apollo", "pharm", "medplus", "hospital", "clinic", "1mg", "netmeds", "diagnostic", "lab", "doctor"]),
    ("Rent", ["rent", "landlord", "nobroker", "housing"]),
    ("Travel", ["makemytrip", "goibibo", "yatra", "hotel", "oyo", "airline", "indigo", "air india", "cleartrip", "airbnb"]),
]


def _money(s: str) -> float:
    return float(s.replace(",", ""))


def _pick_amount(text: str) -> Optional[float]:
    """First money amount that is not a balance / limit figure."""
    found = [(m.start(), m.group(1)) for m in _AMOUNT_RS.finditer(text)] + [(m.start(1), m.group(1)) for m in _AMOUNT_BARE.finditer(text)]
    for pos, raw in sorted(found):
        if _BALANCE_CTX.search(text[max(0, pos - 18):pos]):
            continue
        try:
            v = _money(raw)
        except ValueError:
            continue
        if 0 < v < 1e9:
            return v
    return None


def _direction(text: str) -> Optional[str]:
    d, c = _DEBIT.search(text), _CREDIT.search(text)
    if d and c:
        return "expense" if d.start() < c.start() else "income"
    return "expense" if d else "income" if c else None


def _year(y: str) -> int:
    n = int(y)
    return 2000 + n if n < 100 else n


def _parse_date(text: str, today: date) -> Optional[date]:
    try:
        if m := _DATE_ISO.search(text):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := _DATE_NAMED.search(text):
            return date(_year(m[3]), _MONTHS[m[2][:3].lower()], int(m[1]))
        if m := _DATE_NUM.search(text):
            return date(_year(m[3]), int(m[2]), int(m[1]))        # Indian format: day first
    except ValueError:
        return None
    return None


def _clean_name(raw: str) -> str:
    s = raw.strip(" .,-;:")
    s = re.sub(r"\b(?:refno|ref|upi|utr)\b.*$", "", s, flags=re.I).strip(" .,-;:")
    if "@" in s:                                   # VPA like swiggy@okaxis -> Swiggy (people's numeric VPAs are kept)
        handle = s.split("@")[0]
        s = handle if handle.isdigit() else re.sub(r"[._\-]+", " ", handle)
    s = re.sub(r"\s+", " ", s)
    if s.lower() in _STOP_NAMES or len(s) < 2:
        return ""
    return s.title() if (s.isupper() or s.islower()) else s


def _counterparty(text: str, kind: str) -> str:
    for pat in (_TO_PATTERNS if kind == "expense" else _FROM_PATTERNS):
        for m in pat.finditer(text):
            name = _clean_name(m.group(1))
            if name:
                return name
    return ""


def _category(name: str, text: str, kind: str, custom: list) -> str:
    low = f"{name} {text}".lower()
    for c in custom:                                # a user's own category named in the message wins
        if c.lower() in low:
            return c
    if kind == "income":
        return "Other"
    for cat, words in KEYWORDS:
        if any(re.search(r"\b" + re.escape(w), low) for w in words):
            return cat
    return "Other"


def _split_messages(text: str) -> list:
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text.strip()) if b.strip()]
    out = []
    for b in blocks:
        lines = [l.strip() for l in b.splitlines() if l.strip()]
        full = [l for l in lines if _pick_amount(l) is not None and _direction(l)]
        out.extend(full if len(full) >= 2 else [" ".join(lines)])
    return out[:MAX_MESSAGES]


def parse_messages(text: str, custom_categories: Optional[list] = None, today: Optional[date] = None) -> dict:
    today = today or date.today()
    custom = custom_categories or []
    items, skipped, seen = [], [], set()
    for raw in _split_messages(text):
        short = raw[:140]
        what, label = classify(raw)                      # decide what the message IS before reading any amount
        if what not in ("payment", "transfer", "refund"):
            skipped.append({"raw": short, "reason": label})
            continue
        amount, kind = _pick_amount(raw), _direction(raw)
        if amount is None or kind is None:
            skipped.append({"raw": short, "reason": "No amount or debit/credit wording found"})
            continue
        if what == "transfer":
            kind = "transfer"                            # money moved, but it is not spending
        elif what == "refund" and kind == "income":
            kind = "income"
        ref = (m.group(1) if (m := _REF.search(raw)) else "")
        key = ref or (raw[:60], amount)
        if key in seen:
            skipped.append({"raw": short, "reason": "Duplicate of an earlier message"})
            continue
        seen.add(key)
        d = _parse_date(raw, today)
        guessed = d is None or d > today + timedelta(days=1)
        if guessed:
            d = today
        who = _counterparty(raw, "expense" if kind == "transfer" else kind)
        if kind == "transfer":
            who = label or who or "Transfer"
        default_desc = {"expense": "UPI payment", "income": "UPI credit", "transfer": "Transfer"}[kind]
        items.append({
            "date": d.isoformat(), "date_guessed": guessed, "amount": round(amount, 2), "kind": kind,
            "desc": who or default_desc, "note": label if what == "refund" else "",
            "cat": _category(who, raw, kind, custom), "ref": ref, "raw": short, "duplicate": False,
        })
    return {"items": items, "skipped": skipped}
