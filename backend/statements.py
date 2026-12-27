"""Bank statement import: CSV, Excel (.xlsx) and PDF, including password-protected PDFs and Excel files.

Privacy / safety:
  * The file is parsed in memory and is never saved; the password is used once to open it, then dropped. Neither is
    stored or logged and error messages never include them. (The web framework may buffer a large upload in a
    temporary file, which is deleted when the request ends.)
  * Untrusted files: hard limits on size, pages, rows and unpacked Excel size; any parser failure becomes a generic
    "could not read this file" message.
Banks format statements differently, so columns are detected from the header row (Date / Narration / Withdrawal /
Deposit / Balance ...) instead of hard-coding one layout per bank. Rows that cannot be understood are reported, not guessed.
"""
import csv
import io
import re
import zipfile
from datetime import date, datetime
from typing import Optional

from .importer import _category, _clean_name, _parse_date

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 3000
MAX_PAGES = 60
MAX_UNPACKED = 60 * 1024 * 1024        # Excel files are zip archives: refuse decompression bombs


class StatementError(Exception):
    """User-facing problem with an uploaded statement. `code` lets the UI react (e.g. ask for a password)."""

    def __init__(self, message: str, code: str = "bad_file"):
        super().__init__(message)
        self.code = code


# ---------- cell helpers ----------
def _norm(c) -> str:
    return re.sub(r"\s+", " ", str(c if c is not None else "")).strip().lower()


def _to_date(v) -> Optional[date]:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = re.split(r"\s+\d{1,2}:\d{2}", str(v or "").strip())[0]
    return _parse_date(s, date.today()) if s else None


def _to_amount(v) -> Optional[float]:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    neg = (s.startswith("(") and s.endswith(")")) or s.startswith("-")
    digits = re.sub(r"[^\d.]", "", s.replace(",", ""))
    if not digits or digits == ".":
        return None
    try:
        x = float(digits)
    except ValueError:
        return None
    return -x if neg else x


def _drcr(v) -> Optional[str]:
    m = re.search(r"(?<![A-Za-z])(cr|dr|credit|debit)(?![A-Za-z])", str(v or ""), re.I)
    return None if not m else ("income" if m[1].lower() in ("cr", "credit") else "expense")


# ---------- header detection ----------
def _header_map(row) -> dict:
    m = {}
    for i, c in enumerate(_norm(x) for x in row):
        if not c:
            continue
        if "balance" in c or c == "bal":
            m.setdefault("balance", i)
        elif "withdrawal" in c or "debit" in c or c in ("dr", "paid out", "money out"):
            m.setdefault("debit", i)
        elif "deposit" in c or "credit" in c or c in ("cr", "paid in", "money in"):
            m.setdefault("credit", i)
        elif "date" in c and "value" not in c:
            m.setdefault("date", i)
        elif any(k in c for k in ("narration", "description", "particulars", "details", "remarks")):
            m.setdefault("desc", i)
        elif c.startswith("amount") or c in ("txn amount", "transaction amount"):
            m.setdefault("amount", i)
        elif c in ("dr/cr", "cr/dr", "type", "txn type", "transaction type"):
            m.setdefault("type", i)
    return m


def _is_header(m: dict) -> bool:
    return "date" in m and ("debit" in m or "credit" in m or "amount" in m)


# ---------- narration -> readable merchant ----------
_BANK_CODES = {"SBIN", "HDFC", "ICIC", "UTIB", "KKBK", "YESB", "PUNB", "BARB", "CNRB", "IDIB", "UBIN", "INDB", "FDRL", "PYTM", "IBKL", "SCBL", "CIUB", "KARB", "RATN", "MAHB", "AIRP", "ESFB", "UCBA"}
_IFSC = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_GENERIC = re.compile(r"^(?:payment|paid|pay|sent|transfer|to transfer|by transfer|upi|upiar|upiab|merchant|p2m|p2a)\b", re.I)


def _merchant(narr: str) -> str:
    n = re.sub(r"\s+", " ", narr or "").strip()
    if not n:
        return ""
    if "UPI" in n.upper():
        vpa, name = "", ""
        for t in (t.strip() for t in re.split(r"[-/]", n) if t.strip()):
            tu = t.upper()
            if "@" in t:
                vpa = vpa or t
            elif tu in ("UPI", "DR", "CR") or tu in _BANK_CODES or _IFSC.match(tu) or re.fullmatch(r"\d{6,}", t) or _GENERIC.match(t) or not re.search(r"[A-Za-z]{2}", t):
                continue
            elif not name:
                name = t
        cleaned = _clean_name(name or vpa)
        return cleaned or "UPI payment"
    if re.match(r"^(?:ATW|ATM|NWD|EAW)\b", n, re.I):
        return "ATM cash withdrawal"
    t = re.sub(r"^(?:POS|ATW|ATM|NEFT|IMPS|RTGS|ACH|ECS|NACH|MB|IB|BIL|INF|CMS|TPT|EMI|PUR)\b[-/ ]*(?:DR|CR)?[-/ ]*", "", n, flags=re.I)
    t = re.sub(r"\b\d{6,}\b|[Xx*]{2,}\d*", " ", t)
    t = re.sub(r"[-/_]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" .,-")[:40]
    if not t:
        return n[:40]
    return t.title() if (t.isupper() or t.islower()) else t


_INCOME_HINT = re.compile(r"\b(?:cr|credit|refund|salary|interest|reversal|cashback|deposit)\b", re.I)


def _explicit_kind(amount_cell, type_cell):
    """Debit/credit when the file says so (Dr/Cr marker or a negative number); otherwise None (decided later from balances)."""
    hint = _drcr(type_cell) or _drcr(amount_cell)
    if hint:
        return hint
    a = _to_amount(amount_cell)
    return "expense" if a is not None and a < 0 else None


def _narration_kind(narr: str) -> str:
    return "income" if _INCOME_HINT.search(narr or "") and not re.search(r"\bdr\b", narr or "", re.I) else "expense"


# ---------- rows -> candidates ----------
def _cell(row, m, key):
    i = m.get(key)
    return row[i] if i is not None and i < len(row) else None


def _item(row, m, custom):
    """Returns (item, meta) or (None, reason). meta['unknown'] means the debit/credit side still has to be worked out."""
    d = _to_date(_cell(row, m, "date"))
    if d is None:
        return None, "no date"
    narr = re.sub(r"\s+", " ", str(_cell(row, m, "desc") or "")).strip()
    deb, cred = _to_amount(_cell(row, m, "debit")), _to_amount(_cell(row, m, "credit"))
    bal = _to_amount(_cell(row, m, "balance"))
    kind = None
    if deb and deb > 0:
        kind, amount = "expense", deb
    elif cred and cred > 0:
        kind, amount = "income", cred
    elif "amount" in m and _to_amount(_cell(row, m, "amount")):
        a = _to_amount(_cell(row, m, "amount"))
        kind, amount = _explicit_kind(_cell(row, m, "amount"), _cell(row, m, "type")), abs(a)
    else:
        return None, "no amount"
    if amount <= 0 or amount >= 1e9:
        return None, "no amount"
    who = _merchant(narr)
    item = {"date": d.isoformat(), "date_guessed": False, "amount": round(amount, 2), "kind": kind or "expense", "desc": who,
            "cat": _category(who, narr, kind or "expense", custom), "ref": "", "raw": narr[:140], "duplicate": False}
    return item, {"unknown": kind is None, "bal": bal, "narr": narr, "who": who, "amount": amount}


def _resolve_unknown(items, metas, custom):
    """Debit vs credit for rows with a single amount column: compare balances with the row that came earlier in time.
    Statements list oldest-first or newest-first, so the order is detected from the dates."""
    descending = len(items) > 1 and items[0]["date"] > items[-1]["date"]
    for i, (it, meta) in enumerate(zip(items, metas)):
        if not meta["unknown"]:
            continue
        j = i + 1 if descending else i - 1
        earlier = metas[j]["bal"] if 0 <= j < len(metas) else None
        kind = None
        if meta["bal"] is not None and earlier is not None:
            delta = meta["bal"] - earlier
            if abs(abs(delta) - meta["amount"]) < 0.02:
                kind = "income" if delta > 0 else "expense"
        it["kind"] = kind or _narration_kind(meta["narr"])
        it["cat"] = _category(meta["who"], meta["narr"], it["kind"], custom)


def _from_rows(rows, custom, today):
    items, metas, skipped, m = [], [], [], None
    for row in rows:
        if not row or all(c in (None, "") for c in row):
            continue
        hm = _header_map(row)
        if _is_header(hm):
            m = hm
            continue
        if m is None:
            continue
        it, meta = _item(row, m, custom)
        if it is None:
            if meta == "no amount" and _to_date(_cell(row, m, "date")):
                skipped.append({"raw": " ".join(str(c) for c in row if c)[:140], "reason": "No amount on this row"})
            continue                                        # rows without a date are page furniture / wrapped narration
        items.append(it)
        metas.append(meta)
        if len(items) >= MAX_ROWS:
            skipped.append({"raw": "", "reason": f"Only the first {MAX_ROWS} rows were read"})
            break
    _resolve_unknown(items, metas, custom)
    for it in items:
        it["desc"] = it["desc"] or ("Bank credit" if it["kind"] == "income" else "Bank debit")
    return items, skipped

_LINE = re.compile(r"^\s*(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}[ -][A-Za-z]{3}[ -]\d{2,4})\s+(.*?)\s+([\d,]+\.\d{2}(?:\s?(?:Dr|Cr))?)\s+([\d,]+\.\d{2}(?:\s?(?:Dr|Cr))?)\s*$", re.I)


def _from_text_lines(lines, custom, today):
    """Fallback for PDFs without ruled tables: 'date  narration  amount  balance' lines; direction from the balance change."""
    rows = [["Date", "Narration", "Amount", "Balance"]]
    for ln in lines:
        mm = _LINE.match(ln)
        if mm:
            rows.append([mm[1], mm[2], mm[3], mm[4]])
    return _from_rows(rows, custom, today)


# ---------- readers ----------
def _rows_csv(data: bytes) -> list:
    enc = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        text = data.decode(enc)
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return [r for r in csv.reader(io.StringIO(text), dialect)][: MAX_ROWS * 2]


def _rows_xlsx(data: bytes, password: str) -> list:
    import msoffcrypto
    import openpyxl

    bio = io.BytesIO(data)
    try:
        office = msoffcrypto.OfficeFile(bio)
        encrypted = office.is_encrypted()
    except Exception:
        office, encrypted = None, False
    if encrypted:
        if not password:
            raise StatementError("This Excel file is password-protected. Enter its password.", "password_required")
        out = io.BytesIO()
        try:
            office.load_key(password=password)
            office.decrypt(out)
        except Exception:
            raise StatementError("That password did not open the file. Check it and try again.", "wrong_password") from None
        bio = out
    bio.seek(0)
    try:
        with zipfile.ZipFile(bio) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
                raise StatementError("This Excel file is too large to read safely.", "too_large")
        bio.seek(0)
        wb = openpyxl.load_workbook(bio, read_only=True, data_only=True)
        rows = []
        for ws in wb.worksheets[:3]:
            for r in ws.iter_rows(values_only=True, max_row=MAX_ROWS + 200):
                rows.append(list(r))
        wb.close()
        return rows
    except StatementError:
        raise
    except Exception:
        raise StatementError("Could not read this Excel file. Try exporting it as CSV.", "bad_file") from None


def _is_password_error(exc: BaseException, password_cls) -> bool:
    seen = exc
    for _ in range(5):
        if isinstance(seen, password_cls):
            return True
        nxt = seen.__cause__ or seen.__context__ or next((a for a in seen.args if isinstance(a, BaseException)), None)
        if nxt is None:
            break
        seen = nxt
    return "PDFPasswordIncorrect" in repr(exc)


def _rows_pdf(data: bytes, password: str):
    import pdfplumber
    from pdfminer.pdfdocument import PDFPasswordIncorrect

    try:
        pdf = pdfplumber.open(io.BytesIO(data), password=password or "")
    except Exception as e:      # pdfplumber wraps pdfminer's PDFPasswordIncorrect in its own exception type
        if _is_password_error(e, PDFPasswordIncorrect):
            if password:
                raise StatementError("That password did not open the PDF. Check it and try again.", "wrong_password") from None
            raise StatementError("This PDF is password-protected. Enter its password.", "password_required") from None
        raise StatementError("Could not read this PDF.", "bad_file") from None
    rows, lines = [], []
    try:
        with pdf:
            for page in pdf.pages[:MAX_PAGES]:
                for table in page.extract_tables() or []:
                    rows.extend(table)
                lines.extend((page.extract_text() or "").splitlines())
    except Exception:
        raise StatementError("Could not read the pages of this PDF.", "bad_file") from None
    return rows, lines


def _sniff(filename: str, data: bytes) -> str:
    name = (filename or "").lower()
    if data[:5] == b"%PDF-" or name.endswith(".pdf"):
        return "pdf"
    if data[:2] == b"PK" or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" or name.endswith((".xlsx", ".xlsm")):
        return "xlsx"
    if name.endswith(".xls"):
        raise StatementError("Old .xls files are not supported. Save it as .xlsx or .csv and upload again.", "unsupported")
    return "csv"


def parse_statement(filename: str, data: bytes, password: str = "", custom: Optional[list] = None, today: Optional[date] = None) -> dict:
    today = today or date.today()
    custom = custom or []
    if not data:
        raise StatementError("The file is empty.", "bad_file")
    if len(data) > MAX_BYTES:
        raise StatementError("That file is too large (maximum 5 MB).", "too_large")
    kind = _sniff(filename, data)
    if kind == "pdf":
        rows, lines = _rows_pdf(data, password)
        items, skipped = _from_rows(rows, custom, today)
        if not items:
            items, skipped = _from_text_lines(lines, custom, today)
    else:
        rows = _rows_xlsx(data, password) if kind == "xlsx" else _rows_csv(data)
        items, skipped = _from_rows(rows, custom, today)
    return {"items": items, "skipped": skipped, "format": kind}
