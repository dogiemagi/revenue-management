"""POST /api/import/statement end to end (synthetic files from test_statements)."""
import pytest
from test_statements import HDFC_CSV, encrypt_pdf, make_pdf

PW = "password123"


@pytest.fixture(scope="module")
def stmt_user(make_client):
    c = make_client()
    assert c.post("/api/register", json={"name": "Stmt", "email": "stmt@x.com", "password": PW}).status_code == 200
    return c


def upload(c, name, data, password=None, ctype="application/octet-stream"):
    return c.post("/api/import/statement", files={"file": (name, data, ctype)}, data={"password": password} if password is not None else None)


def test_requires_sign_in(make_client):
    assert upload(make_client(), "a.csv", HDFC_CSV).status_code == 401


def test_csv_upload_then_save_roundtrip(stmt_user):
    r = upload(stmt_user, "hdfc.csv", HDFC_CSV)
    assert r.status_code == 200
    body = r.json()
    assert body["format"] == "csv" and [(i["desc"], i["amount"], i["kind"], i["cat"]) for i in body["items"]] == [
        ("Swiggy", 479.86, "expense", "Dining"), ("Bigbasket", 1250.0, "expense", "Groceries"), ("Acme Corp Salary", 50000.0, "income", "Other")]
    assert all(i["duplicate"] is False for i in body["items"])
    assert stmt_user.get("/api/state").json()["tx"] == []                     # parsing alone saves nothing
    saved = stmt_user.post("/api/transactions/bulk", json={"items": [{k: i[k] for k in ("date", "desc", "cat", "amount", "kind")} for i in body["items"]]})
    assert saved.status_code == 200 and len(saved.json()["items"]) == 3
    again = upload(stmt_user, "hdfc.csv", HDFC_CSV).json()["items"]           # same file again: everything flagged as already added
    assert [i["duplicate"] for i in again] == [True, True, True]


def test_merchant_memory_applies_to_statements(stmt_user):
    tx = stmt_user.get("/api/state").json()["tx"]
    swiggy = next(t for t in tx if t["desc"] == "Swiggy")
    stmt_user.put(f"/api/transactions/{swiggy['id']}", json={"date": swiggy["date"], "desc": "Swiggy", "cat": "Entertainment", "amount": swiggy["amount"], "kind": "expense"})
    first = upload(stmt_user, "hdfc.csv", HDFC_CSV).json()["items"][0]
    assert first["cat"] == "Entertainment" and first["learned"] is True        # the user's own choice beats the keyword guess


def test_password_protected_pdf_flow_over_http(stmt_user):
    enc = encrypt_pdf(make_pdf(), "Dob@1990", "AES-128")
    need = upload(stmt_user, "s.pdf", enc)
    assert need.status_code == 422 and need.json()["code"] == "password_required"
    wrong = upload(stmt_user, "s.pdf", enc, password="nope-nope")
    assert wrong.status_code == 422 and wrong.json()["code"] == "wrong_password" and "nope-nope" not in wrong.text
    ok = upload(stmt_user, "s.pdf", enc, password="Dob@1990")
    assert ok.status_code == 200 and ok.json()["format"] == "pdf" and len(ok.json()["items"]) == 4
    assert "Dob@1990" not in ok.text


def test_bad_files_get_clear_errors(stmt_user):
    assert upload(stmt_user, "broken.pdf", b"%PDF-1.7 not a pdf").status_code == 400
    old = upload(stmt_user, "old.xls", b"\x00\x01")
    assert old.status_code == 400 and old.json()["code"] == "unsupported"
    assert upload(stmt_user, "empty.csv", b"").status_code in (400, 422)
    assert upload(stmt_user, "notes.csv", b"hello,world\n").json() == {"items": [], "skipped": [], "format": "csv"}


def test_oversized_upload_is_refused_before_parsing(stmt_user):
    r = upload(stmt_user, "big.csv", b"a," * (3 * 1024 * 1024))              # ~6 MB
    assert r.status_code == 413 and r.json()["code"] == "too_large"


def test_upload_rate_limit(stmt_user):
    """Uploads are capped per user per hour (this account has already used part of its budget above)."""
    codes = [upload(stmt_user, "a.csv", HDFC_CSV).status_code for _ in range(25)]
    assert 200 in codes and 429 in codes and codes[-1] == 429
