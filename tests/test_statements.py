"""Statement import tests. All files are generated here (synthetic data, made-up names and account numbers)."""
import io
from datetime import date, datetime

import pytest

from backend.statements import MAX_BYTES, StatementError, parse_statement

TODAY = date(2026, 12, 20)

HDFC_CSV = (
    "Account Name,TEST USER\r\nStatement From,01/12/2026\r\n\r\n"
    "Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance\r\n"
    "14/12/26,UPI-SWIGGY-SWIGGY@ICICI-ICIC0000001-600000000211-UPI,0000600000000211,14/12/26,479.86,,12345.00\r\n"
    "13/12/26,UPI-BIGBASKET-BIGBASKET@OKAXIS-HDFC0000001-534512345602-UPI,0000534512345602,13/12/26,\"1,250.00\",,12824.86\r\n"
    "01/12/26,NEFT CR-ACME CORP-SALARY,N123456,01/12/26,,\"50,000.00\",\"62,000.00\"\r\n"
).encode()

ROWS = [["14/12/2026", "UPI-SWIGGY-SWIGGY@ICICI-ICIC0000001-600000000211-UPI", "479.86", "", "12,345.00"],
        ["13/12/2026", "UPI/534512345678/UBER INDIA/uber@ybl/Yes Bank", "320.00", "", "12,824.86"],
        ["12/12/2026", "TO TRANSFER-UPI/DR/534512345679/AMAZON PAY/YESB/amazon@apl/UPI", "99.00", "", "13,144.86"],
        ["01/12/2026", "NEFT CR-ACME CORP-SALARY", "", "50,000.00", "13,243.86"]]
HEAD = ["Date", "Narration", "Withdrawal Amt.", "Deposit Amt.", "Balance"]


def tuples(res):
    return [(i["date"], i["desc"], i["amount"], i["kind"], i["cat"]) for i in res["items"]]


# ---------- CSV ----------
def test_hdfc_style_csv_finds_header_after_preamble():
    r = parse_statement("Acct.csv", HDFC_CSV, today=TODAY)
    assert r["format"] == "csv"
    assert tuples(r) == [("2026-12-14", "Swiggy", 479.86, "expense", "Dining"),
                         ("2026-12-13", "Bigbasket", 1250.0, "expense", "Groceries"),
                         ("2026-12-01", "Acme Corp Salary", 50000.0, "income", "Other")]


def test_single_amount_column_direction_from_balance_and_suffix():
    csv_bytes = ("Txn Date,Description,Amount,Balance\n"
                 "10-12-2026,UPI/111111111111/CHAI POINT/chai@ybl/HDFC Bank,50.00,950.00\n"
                 "11-12-2026,NEFT CR-FRIEND,500.00,1450.00\n"
                 "12-12-2026,ATM CASH,200.00 Dr,1250.00\n").encode()
    assert [(i["desc"], i["kind"]) for i in parse_statement("x.csv", csv_bytes, today=TODAY)["items"]] == [("Chai Point", "expense"), ("Friend", "income"), ("ATM cash withdrawal", "expense")]


def test_semicolon_delimited_and_latin1_file():
    data = "Date;Particulars;Debit;Credit;Balance\n05/12/2026;POS 4567XXXXXX1234 CAFÉ COFFEE DAY;150.00;;1000.00\n".encode("latin-1")
    r = parse_statement("s.csv", data, today=TODAY)
    assert len(r["items"]) == 1 and r["items"][0]["amount"] == 150.0 and "Caf" in r["items"][0]["desc"]


def test_users_custom_category_and_unparseable_rows():
    data = (b"Date,Narration,Debit,Credit\n12/12/2026,UPI-PETSWORLD-petsworld@ybl-X-1-UPI,640.00,\nTotal,,640.00,\n12/12/2026,Fee waived,,\n")
    r = parse_statement("s.csv", data, custom=["Pets"], today=TODAY)
    assert [i["cat"] for i in r["items"]] == ["Pets"] and any("No amount" in s["reason"] for s in r["skipped"])


def test_not_a_statement_returns_nothing_rather_than_guessing():
    assert parse_statement("notes.csv", b"hello,world\nfoo,bar\n", today=TODAY) == {"items": [], "skipped": [], "format": "csv"}


# ---------- Excel ----------
def make_xlsx():
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Statement of account"])
    ws.append(HEAD)
    ws.append([datetime(2026, 12, 14), ROWS[0][1], 479.86, None, 12345.0])
    ws.append([datetime(2026, 12, 1), ROWS[3][1], None, 50000.0, 62000.0])
    bio = io.BytesIO()
    wb.save(bio)
    return bio.getvalue()


def test_xlsx_with_real_date_and_number_cells():
    r = parse_statement("s.xlsx", make_xlsx(), today=TODAY)
    assert r["format"] == "xlsx" and tuples(r) == [("2026-12-14", "Swiggy", 479.86, "expense", "Dining"), ("2026-12-01", "Acme Corp Salary", 50000.0, "income", "Other")]


def test_password_protected_xlsx_roundtrip():
    import msoffcrypto
    plain = make_xlsx()
    out = io.BytesIO()
    try:
        msoffcrypto.OfficeFile(io.BytesIO(plain)).encrypt("s3cret!", out)
    except Exception as e:  # older msoffcrypto without encryption support
        pytest.skip(f"cannot create an encrypted xlsx here: {e}")
    enc = out.getvalue()
    with pytest.raises(StatementError) as e1:
        parse_statement("s.xlsx", enc, today=TODAY)
    assert e1.value.code == "password_required"
    with pytest.raises(StatementError) as e2:
        parse_statement("s.xlsx", enc, password="nope", today=TODAY)
    assert e2.value.code == "wrong_password"
    assert len(parse_statement("s.xlsx", enc, password="s3cret!", today=TODAY)["items"]) == 2


# ---------- PDF ----------
def make_pdf(ruled=True):
    from fpdf import FPDF
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=8)
    if ruled:
        with pdf.table(col_widths=(20, 85, 25, 25, 25)) as table:
            for r in [HEAD] + ROWS:
                row = table.row()
                for c in r:
                    row.cell(c)
    else:   # plain text lines, no ruled table, no debit/credit columns: direction must come from the balance change
        pdf.cell(0, 5, "Statement of Account", new_x="LMARGIN", new_y="NEXT")
        for r in ROWS:
            amt = r[2] or r[3]
            pdf.cell(0, 5, f"{r[0]} {r[1]} {amt} {r[4]}", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def encrypt_pdf(data, password, algorithm):
    from pypdf import PdfReader, PdfWriter
    w = PdfWriter(clone_from=PdfReader(io.BytesIO(data)))
    w.encrypt(password, algorithm=algorithm)
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


EXPECT = [("2026-12-14", "Swiggy", 479.86, "expense", "Dining"), ("2026-12-13", "Uber India", 320.0, "expense", "Transport"),
          ("2026-12-12", "Amazon Pay", 99.0, "expense", "Shopping"), ("2026-12-01", "Acme Corp Salary", 50000.0, "income", "Other")]


def test_plain_pdf_with_ruled_table():
    r = parse_statement("s.pdf", make_pdf(), today=TODAY)
    assert r["format"] == "pdf" and tuples(r) == EXPECT


def test_plain_pdf_text_lines_use_balance_change_for_direction():
    r = parse_statement("s.pdf", make_pdf(ruled=False), today=TODAY)       # fixture is newest-first with consistent balances
    got = tuples(r)
    assert [g[2:4] for g in got] == [(479.86, "expense"), (320.0, "expense"), (99.0, "expense"), (50000.0, "income")]
    assert [g[1] for g in got] == ["Swiggy", "Uber India", "Amazon Pay", "Acme Corp Salary"]


def test_balance_logic_handles_oldest_first_statements_too():
    csv_bytes = ("Date,Description,Amount,Balance\n"
                 "01/12/2026,Opening deposit,1000.00,1000.00\n"
                 "02/12/2026,UPI/111111111111/CHAI POINT/chai@ybl/HDFC Bank,50.00,950.00\n"
                 "03/12/2026,UPI/222222222222/RAHUL/rahul@ybl/SBI,500.00,1450.00\n").encode()
    assert [i["kind"] for i in parse_statement("s.csv", csv_bytes, today=TODAY)["items"]][1:] == ["expense", "income"]
    newest_first = ("Date,Description,Amount,Balance\n"
                    "03/12/2026,UPI/222222222222/RAHUL/rahul@ybl/SBI,500.00,1450.00\n"
                    "02/12/2026,UPI/111111111111/CHAI POINT/chai@ybl/HDFC Bank,50.00,950.00\n"
                    "01/12/2026,Opening deposit,1000.00,1000.00\n").encode()
    assert [i["kind"] for i in parse_statement("s.csv", newest_first, today=TODAY)["items"]][:2] == ["income", "expense"]

@pytest.mark.parametrize("algorithm", ["AES-256", "AES-128", "RC4-128"])
def test_password_protected_pdf(algorithm):
    enc = encrypt_pdf(make_pdf(), "Dob@1990", algorithm)
    with pytest.raises(StatementError) as no_pw:
        parse_statement("s.pdf", enc, today=TODAY)
    assert no_pw.value.code == "password_required" and "password-protected" in str(no_pw.value)
    with pytest.raises(StatementError) as bad:
        parse_statement("s.pdf", enc, password="wrong", today=TODAY)
    assert bad.value.code == "wrong_password" and "Dob@1990" not in str(bad.value) and "wrong" not in str(bad.value)   # password never echoed
    assert tuples(parse_statement("s.pdf", enc, password="Dob@1990", today=TODAY)) == EXPECT


def test_password_protected_text_style_pdf():
    enc = encrypt_pdf(make_pdf(ruled=False), "pw123", "AES-128")
    assert len(parse_statement("s.pdf", enc, password="pw123", today=TODAY)["items"]) == 4


# ---------- limits and bad input ----------
def test_rejects_oversized_empty_and_corrupt_files():
    with pytest.raises(StatementError) as e1:
        parse_statement("big.csv", b"x" * (MAX_BYTES + 1))
    assert e1.value.code == "too_large"
    with pytest.raises(StatementError):
        parse_statement("empty.csv", b"")
    with pytest.raises(StatementError) as e2:
        parse_statement("broken.pdf", b"%PDF-1.7 this is not really a pdf")
    assert e2.value.code == "bad_file"
    with pytest.raises(StatementError) as e3:
        parse_statement("old.xls", b"\x00\x01\x02")
    assert e3.value.code == "unsupported"


def test_zip_bomb_style_xlsx_is_refused(monkeypatch):
    import backend.statements as st
    monkeypatch.setattr(st, "MAX_UNPACKED", 10)
    with pytest.raises(StatementError) as e:
        parse_statement("s.xlsx", make_xlsx(), today=TODAY)
    assert e.value.code == "too_large"
