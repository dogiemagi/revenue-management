"""End-to-end API tests. Run: python -m pytest -q"""
import re

import pytest

PW = "password123"


@pytest.fixture(scope="module")
def asha(make_client):
    c = make_client()
    r = c.post("/api/register", json={"name": "Asha", "email": "asha@x.com", "password": PW})
    assert r.status_code == 200
    return c


@pytest.fixture(scope="module")
def bob(make_client):
    c = make_client()
    assert c.post("/api/register", json={"name": "Bob", "email": "bob@x.com", "password": PW}).status_code == 200
    return c


def state(c):
    return c.get("/api/state").json()


def test_unauthenticated_rejected(make_client):
    assert make_client().get("/api/state").status_code == 401


def test_register_validation(make_client):
    c = make_client()
    assert c.post("/api/register", json={"name": "A", "email": "a@x.com", "password": "short"}).status_code == 400
    assert c.post("/api/register", json={"name": "A", "email": "not-an-email", "password": PW}).status_code == 400
    assert c.post("/api/register", json={"name": "A", "email": "a@finflow.local", "password": PW}).status_code == 400


def test_register_and_session(asha):
    s = state(asha)
    assert s["user"]["name"] == "Asha" and s["user"]["demo"] is False
    assert s["profile"]["pay_frequency"] == "monthly" and s["calc"]["monthly"]["net"] == 0
    assert s["onboarded"] is False and s["profile"]["tax_rate"] == 0 and s["profile"]["pension_rate"] == 0


def test_duplicate_email_and_bad_login(make_client, asha):
    c = make_client()
    assert c.post("/api/register", json={"name": "X", "email": "ASHA@x.com", "password": PW}).status_code == 400
    assert c.post("/api/login", json={"email": "asha@x.com", "password": "nope-nope"}).status_code == 401
    ok = c.post("/api/login", json={"email": "asha@x.com", "password": PW})
    assert ok.status_code == 200 and c.get("/api/state").status_code == 200


def test_tampered_cookie_rejected(make_client, asha):
    c = make_client()
    tok = asha.cookies.get("ff")
    c.cookies.set("ff", re.sub(r"\.[0-9a-f]+$", ".00", tok))
    assert c.get("/api/state").status_code == 401


def test_salary_engine_matches_reference(asha):
    r = asha.put("/api/profile", json={"pay_frequency": "monthly", "base_salary": 75000, "allowances": 12000, "bonus_expected": 5000, "tax_rate": 15,
                                       "pension_rate": 6, "insurance_deduction": 2500, "other_deductions": 1000, "standard_hours_per_week": 40,
                                       "overtime_hours": 0, "overtime_rate_multiplier": 1.5, "cash": 5000}).json()
    assert r["calc"]["monthly"]["net"] == 70875
    assert r["calc"]["yearly"]["net"] == 850500
    assert r["calc"]["weekly"]["gross"] == 21230.77


def test_profile_rejects_bad_input(asha):
    assert asha.put("/api/profile", json={"pay_frequency": "daily", "base_salary": 1}).status_code == 400
    assert asha.put("/api/profile", json={"pay_frequency": "monthly", "tax_rate": 99}).status_code == 400


def test_calc_without_saving(asha):
    r = asha.post("/api/calc", json={"pay_frequency": "weekly", "base_salary": 1000, "tax_rate": 10})
    assert r.json()["yearly"]["gross"] == 52000
    assert state(asha)["profile"]["pay_frequency"] == "monthly"      # unchanged


def test_transactions_crud_and_validation(asha):
    base = {"date": "2026-01-05", "desc": "x", "cat": "Rent", "amount": 5, "kind": "expense"}
    assert asha.post("/api/transactions", json={**base, "cat": "Nope"}).status_code == 400
    assert asha.post("/api/transactions", json={**base, "amount": -5}).status_code == 400
    assert asha.post("/api/transactions", json={**base, "date": "2026-13-45"}).status_code == 400
    t = asha.post("/api/transactions", json={**base, "desc": "Rent", "amount": "18000"})     # numeric strings from HTML forms
    assert t.status_code == 200 and t.json()["amount"] == 18000
    assert len(state(asha)["tx"]) == 1
    asha.delete(f"/api/transactions/{t.json()['id']}")
    assert state(asha)["tx"] == []


def test_bulk_transactions_atomic(asha):
    before = len(state(asha)["tx"])
    good = [{"date": f"2026-01-1{i}", "desc": f"Item {i}", "cat": "Groceries", "amount": 100 * i} for i in (1, 2, 3)]
    r = asha.post("/api/transactions/bulk", json={"items": good})
    assert r.status_code == 200 and len(r.json()["items"]) == 3
    bad = asha.post("/api/transactions/bulk", json={"items": good + [{"date": "2026-01-15", "desc": "Oops", "cat": "Groceries", "amount": -1}]})
    assert bad.status_code == 400 and bad.json()["error"].startswith("Row 4")
    assert len(state(asha)["tx"]) == before + 3
    assert asha.post("/api/transactions/bulk", json={"items": []}).status_code == 400
    for t in r.json()["items"]:
        asha.delete(f"/api/transactions/{t['id']}")


def test_bulk_holdings_atomic(asha):
    r = asha.post("/api/holdings/bulk", json={"items": [{"name": "A", "type": "Gold", "invested": 100},
                                                        {"name": "B", "type": "ETF", "invested": 200, "current": 250, "sip": 10}]})
    assert r.status_code == 200
    assert [h["current"] for h in r.json()["items"]] == [100, 250]
    n = len(state(asha)["holdings"])
    bad = asha.post("/api/holdings/bulk", json={"items": [{"name": "C", "type": "Gold", "invested": 1}, {"name": "D", "type": "Nope", "invested": 1}]})
    assert bad.status_code == 400 and bad.json()["error"].startswith("Row 2")
    assert len(state(asha)["holdings"]) == n
    for h in r.json()["items"]:
        asha.delete(f"/api/holdings/{h['id']}")


def test_holdings_and_goals_crud(asha):
    h = asha.post("/api/holdings", json={"name": "Fund", "type": "ETF", "invested": 1000, "current": ""}).json()
    assert h["current"] == 1000                                   # blank current value defaults to invested
    assert asha.patch(f"/api/holdings/{h['id']}", json={"current": 1500}).status_code == 200
    assert asha.post("/api/goals", json={"name": "Trip", "target": 5000, "date": "2027-01-01"}).status_code == 200
    s = state(asha)
    assert s["holdings"][0]["current"] == 1500 and len(s["goals"]) == 1


def test_users_cannot_touch_each_others_data(asha, bob):
    mine = state(asha)["holdings"][0]["id"]
    assert bob.patch(f"/api/holdings/{mine}", json={"current": 1}).status_code == 404
    bob.delete(f"/api/holdings/{mine}")
    assert len(state(asha)["holdings"]) == 1
    assert state(bob)["holdings"] == []


def test_payslips_print_csv(asha, bob):
    g = asha.post("/api/payslips", json={"fromProfile": True, "title": '=HYPERLINK("x")', "pay_date": "2026-02-28"}).json()
    assert g["net"] == 70875
    m = asha.post("/api/payslips", json={"title": "Gig <b>", "pay_date": "2026-03-10", "category": "freelance", "gross": 1000, "tax": 100}).json()
    assert m["net"] == 900
    page = asha.get(f"/print/{m['id']}")
    assert page.status_code == 200 and "Gig &lt;b&gt;" in page.text and "Gig <b>" not in page.text
    assert bob.get(f"/print/{m['id']}").status_code == 404
    csv_resp = asha.get("/api/payslips/export.csv")
    assert csv_resp.headers["content-type"].startswith("text/csv") and "'=HYPERLINK" in csv_resp.text
    asha.delete(f"/api/payslips/{g['id']}")
    assert len(state(asha)["payslips"]) == 1


def test_family_lifecycle(asha, bob):
    c = asha.post("/api/family/create", json={"name": "Test Fam"}).json()["family"]
    assert re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}", c["invite_code"])
    assert bob.post("/api/family/join", json={"code": "ZZZZ-ZZZZ"}).status_code == 400
    j = bob.post("/api/family/join", json={"code": c["invite_code"].lower()}).json()["family"]
    assert len(j["members"]) == 2 and j["is_admin"] is False and j["monthly_net"] == 70875
    asha.post("/api/family/leave")
    assert state(bob)["family"]["is_admin"] is True               # admin handed over
    bob.post("/api/family/leave")
    assert state(bob)["family"] is None


def test_settings_persist_and_validate(asha):
    assert asha.put("/api/settings", json={"currency": "XXX"}).status_code == 400
    asha.put("/api/settings", json={"currency": "USD", "theme": "light", "alloc": {"needs": 40, "wants": 20},
                                    "growth": {"years": 10, "step": 5, "infl": 4, "target": 1e6, "ret": ""}})
    s = state(asha)
    assert s["currency"] == "USD" and s["theme"] == "light" and s["alloc"]["needs"] == 40
    assert s["growth"]["years"] == 10 and s["growth"]["ret"] is None


def test_demo_account(make_client, asha):
    d = make_client()
    s = d.post("/api/demo").json()
    assert len(s["tx"]) == 60 and len(s["payslips"]) == 6 and len(s["family"]["members"]) == 3 and s["user"]["demo"] is True
    assert len(d.post("/api/demo/reset").json()["tx"]) == 60
    assert asha.post("/api/demo/reset").status_code == 403
    assert make_client().post("/api/login", json={"email": "demo@finflow.local", "password": "x"}).status_code == 401


def test_static_frontend_and_safety(make_client, asha):
    c = make_client()
    assert c.get("/").status_code == 200 and "FinFlow" in c.get("/").text
    assert c.get("/app.js").status_code == 200
    assert c.get("/..%2Fbackend/main.py").status_code == 404
    assert c.get("/%2e%2e/data/secret.key").status_code == 404
    assert "content-security-policy" in c.get("/").headers
    assert asha.post("/api/login", content="{bad", headers={"Content-Type": "application/json"}).status_code == 400


def test_openapi_docs_available(make_client):
    r = make_client().get("/openapi.json")
    assert r.status_code == 200 and "/api/transactions/bulk" in r.json()["paths"]


def test_blank_tax_and_pension_mean_zero(asha):
    """What you enter is what you get: blank deductions must not silently become 15% / 6%."""
    r = asha.post("/api/calc", json={"pay_frequency": "monthly", "base_salary": "44800", "tax_rate": "", "pension_rate": ""}).json()
    assert r["monthly"]["net"] == 44800 and r["monthly"]["total_deductions"] == 0


def test_edit_endpoints(asha, bob):
    tx = asha.post("/api/transactions", json={"date": "2026-02-01", "desc": "Old", "cat": "Rent", "amount": 10}).json()
    e = asha.put(f"/api/transactions/{tx['id']}", json={"date": "2026-02-02", "desc": "New", "cat": "Dining", "amount": 25, "kind": "income"})
    assert e.status_code == 200 and (e.json()["desc"], e.json()["cat"], e.json()["amount"], e.json()["kind"]) == ("New", "Dining", 25, "income")
    assert bob.put(f"/api/transactions/{tx['id']}", json={"date": "2026-02-02", "desc": "Hack", "cat": "Rent", "amount": 1}).status_code == 404
    assert asha.put(f"/api/transactions/{tx['id']}", json={"date": "2026-02-02", "desc": "x", "cat": "Rent", "amount": 0}).status_code == 400

    h = asha.post("/api/holdings", json={"name": "H", "type": "Gold", "invested": 100}).json()
    e = asha.put(f"/api/holdings/{h['id']}", json={"name": "H2", "type": "ETF", "invested": 200, "current": 260, "sip": 5}).json()
    assert (e["name"], e["type"], e["invested"], e["current"], e["sip"]) == ("H2", "ETF", 200, 260, 5)
    assert bob.put(f"/api/holdings/{h['id']}", json={"name": "x", "type": "ETF", "invested": 1}).status_code == 404

    g = asha.post("/api/goals", json={"name": "G", "target": 100, "date": "2030-01-01"}).json()
    e = asha.put(f"/api/goals/{g['id']}", json={"name": "G2", "target": 500, "saved": 50, "date": "2031-01-01"}).json()
    assert (e["name"], e["target"], e["saved"], e["date"]) == ("G2", 500, 50, "2031-01-01")

    p = asha.post("/api/payslips", json={"title": "P", "pay_date": "2026-04-01", "gross": 1000, "tax": 100}).json()
    e = asha.put(f"/api/payslips/{p['id']}", json={"title": "P2", "pay_date": "2026-04-02", "category": "bonus", "gross": 2000, "tax": 300, "pension": 100}).json()
    assert (e["title"], e["gross"], e["net"], e["category"]) == ("P2", 2000, 1600, "bonus")
    assert bob.put(f"/api/payslips/{p['id']}", json={"title": "x", "pay_date": "2026-04-02", "gross": 1}).status_code == 404
    for kind, i in (("transactions", tx["id"]), ("holdings", h["id"]), ("goals", g["id"]), ("payslips", p["id"])):
        asha.delete(f"/api/{kind}/{i}")


def test_onboarded_flag_persists(make_client):
    c = make_client()
    c.post("/api/register", json={"name": "Newbie", "email": "newbie@x.com", "password": PW})
    assert c.get("/api/state").json()["onboarded"] is False
    c.put("/api/settings", json={"onboarded": True})
    assert c.get("/api/state").json()["onboarded"] is True

def test_custom_categories(asha, bob):
    r = asha.post("/api/categories", json={"name": "Pets", "bucket": "needs"})
    assert r.status_code == 200 and r.json()["name"] == "Pets" and r.json()["bucket"] == "needs"
    cid = r.json()["id"]
    assert any(c["name"] == "Pets" for c in state(asha)["categories"])
    assert state(bob)["categories"] == []                                              # private to each user
    # rules: no duplicates (case-insensitive), no built-in clash, sane names
    assert asha.post("/api/categories", json={"name": "pets"}).status_code == 400
    assert asha.post("/api/categories", json={"name": "rent"}).status_code == 400
    assert asha.post("/api/categories", json={"name": "__new__"}).status_code == 400
    assert asha.post("/api/categories", json={"name": "<script>"}).status_code == 400
    assert asha.post("/api/categories", json={"name": "x" * 31}).status_code == 400
    # usable in single, bulk and edit; unknown ones are rejected; other users can't use it
    base = {"date": "2026-03-01", "desc": "Dog food", "amount": 40}
    t = asha.post("/api/transactions", json={**base, "cat": "Pets"})
    assert t.status_code == 200 and t.json()["cat"] == "Pets"
    assert bob.post("/api/transactions", json={**base, "cat": "Pets"}).status_code == 400
    assert asha.post("/api/transactions", json={**base, "cat": "Nonsense"}).status_code == 400
    b = asha.post("/api/transactions/bulk", json={"items": [{**base, "cat": "Pets"}, {**base, "cat": "Groceries"}]})
    assert b.status_code == 200 and len(b.json()["items"]) == 2
    bad = asha.post("/api/transactions/bulk", json={"items": [{**base, "cat": "Pets"}, {**base, "cat": "Ghost"}]})
    assert bad.status_code == 400 and bad.json()["error"] == "Row 2: Invalid category"
    assert asha.put(f"/api/transactions/{t.json()['id']}", json={**base, "cat": "Dining"}).status_code == 200
    # deleting a category keeps old transactions intact and editable
    assert bob.delete(f"/api/categories/{cid}").status_code == 200 and any(c["name"] == "Pets" for c in state(asha)["categories"])
    asha.delete(f"/api/categories/{cid}")
    assert state(asha)["categories"] == []
    kept = [x for x in state(asha)["tx"] if x["cat"] == "Pets"]
    assert len(kept) == 1
    assert asha.put(f"/api/transactions/{kept[0]['id']}", json={**base, "cat": "Pets", "amount": 41}).status_code == 200
    for x in state(asha)["tx"]:
        asha.delete(f"/api/transactions/{x['id']}")

def test_import_parse_flags_existing_duplicates(asha):
    asha.post("/api/transactions", json={"date": "2025-12-12", "desc": "Swiggy", "cat": "Dining", "amount": 450})
    msg = ("Dear UPI user A/C X1234 debited by 450.00 on date 12Dec25 trf to SWIGGY Refno 534512345678.\n\n"
           "Rs 99.00 debited from A/c XX1 on 13-12-25 to VPA chai@ybl. UPI Ref 111111111111")
    r = asha.post("/api/import/parse", json={"text": msg}).json()
    assert [(i["desc"], i["amount"], i["duplicate"]) for i in r["items"]] == [("Swiggy", 450.0, True), ("Chai", 99.0, False)]
    assert asha.post("/api/import/parse", json={"text": "x" * 60001}).status_code == 400
    assert asha.post("/api/import/parse", json={"text": ""}).json() == {"items": [], "skipped": []}
    assert len(state(asha)["tx"]) >= 1                       # parsing alone must never save anything
    n = len(state(asha)["tx"]); asha.post("/api/import/parse", json={"text": msg}); assert len(state(asha)["tx"]) == n
    for x in state(asha)["tx"]:
        asha.delete(f"/api/transactions/{x['id']}")


def test_import_then_bulk_save_roundtrip(asha):
    items = asha.post("/api/import/parse", json={"text": "Rs 250.00 debited from A/c XX1 on 10-12-25 to VPA zomato@ybl. UPI Ref 222222222222"}).json()["items"]
    saved = asha.post("/api/transactions/bulk", json={"items": [{"date": i["date"], "desc": i["desc"], "cat": i["cat"], "amount": i["amount"], "kind": i["kind"]} for i in items]})
    assert saved.status_code == 200 and saved.json()["items"][0]["cat"] == "Dining"
    for x in saved.json()["items"]:
        asha.delete(f"/api/transactions/{x['id']}")


def test_challenges_crud_and_privacy(asha, bob):
    c = asha.post("/api/challenges", json={"category": "Dining", "limit": "3000", "period": "month"})
    assert c.status_code == 200 and c.json()["name"] == "Dining budget" and c.json()["limit"] == 3000
    cid = c.json()["id"]
    assert [x["id"] for x in state(asha)["challenges"]] == [cid] and state(bob)["challenges"] == []
    assert asha.post("/api/challenges", json={"category": "Nope", "limit": 10}).status_code == 400
    assert asha.post("/api/challenges", json={"category": "All", "limit": 0}).status_code == 400
    assert asha.post("/api/challenges", json={"category": "All", "limit": 10, "period": "year"}).status_code == 400
    e = asha.put(f"/api/challenges/{cid}", json={"name": "Eat out less", "category": "All", "limit": 5000, "period": "week"}).json()
    assert (e["name"], e["limit"], e["period"]) == ("Eat out less", 5000, "week")
    assert bob.put(f"/api/challenges/{cid}", json={"category": "All", "limit": 1}).status_code == 404
    bob.delete(f"/api/challenges/{cid}")
    assert len(state(asha)["challenges"]) == 1
    asha.delete(f"/api/challenges/{cid}")
    assert state(asha)["challenges"] == []


def test_coach_summary_has_only_aggregates():
    import json
    from datetime import date
    from backend import coach
    from backend.models import SessionLocal, User, Transaction, Goal, Payslip, Challenge
    from backend.security import hash_pw
    today = date(2025, 12, 20)
    with SessionLocal() as db:
        u = User(name="Priv Test", email="priv@x.com", pass_hash=hash_pw("password123"))
        db.add(u); db.flush()
        db.add_all([
            Transaction(user_id=u.id, date="2025-12-19", description="SECRET-MERCHANT-NOTE", cat="Dining", amount=500, kind="expense"),
            Transaction(user_id=u.id, date="2025-12-15", description="Another secret", cat="Dining", amount=300, kind="expense"),
            Transaction(user_id=u.id, date="2025-12-02", description="Rent payment", cat="Rent", amount=9000, kind="expense"),
            Payslip(user_id=u.id, title="Salary", pay_date="2025-12-01", category="primary_job", gross=50000, net=40000),
            Goal(user_id=u.id, name="Trip", target=1000, saved=250, date="2026-06-01"),
            Challenge(user_id=u.id, name="Eat out less", category="Dining", limit_amount=600, period="month"),
        ])
        db.commit()
        s = coach.summarize(db, u, today)
    blob = json.dumps(s)
    assert "SECRET" not in blob and "Another secret" not in blob and "Rent payment" not in blob and "priv@x.com" not in blob and "Priv Test" not in blob
    assert s["month"]["by_category"] == {"Rent": 9000.0, "Dining": 800.0} and s["month"]["income"] == 40000.0
    assert s["month"]["savings_rate_pct"] == round((40000 - 9800) / 40000 * 100, 1)
    assert s["no_spend_streak_days"] == 1 and s["goals"] == [{"name": "Trip", "percent": 25.0}]
    assert s["challenges"][0]["spent"] == 800.0 and s["challenges"][0]["limit"] == 600.0
    assert any("over its limit" in t["text"] for t in coach.rule_tips(s))


def test_coach_endpoint_without_and_with_key(asha, monkeypatch):
    from backend import coach
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    off = asha.post("/api/coach", json={}).json()
    assert off["ai"] is False and isinstance(off["tips"], list) and state(asha)["ai_coach"] is False

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    seen = {}
    monkeypatch.setattr(coach, "ask_claude", lambda summary, q="": seen.update(summary=summary, q=q) or "Try cooking at home twice a week.")
    on = asha.post("/api/coach", json={"question": "How do I save more?"}).json()
    assert on["ai"] is True and on["text"].startswith("Try cooking") and seen["q"] == "How do I save more?"
    assert state(asha)["ai_coach"] is True

    def boom(summary, q=""):
        raise coach.CoachUnavailable("down")
    monkeypatch.setattr(coach, "ask_claude", boom)
    failed = asha.post("/api/coach", json={}).json()
    assert failed["ai"] is False and failed["notice"] == "down" and failed["tips"] is not None
    assert asha.post("/api/coach", json={"question": "x" * 301}).status_code == 400


def test_ask_claude_request_shape(monkeypatch):
    """The Claude call: aggregated data only, adaptive/low effort, fallback on, text extracted, errors mapped."""
    import anthropic
    from types import SimpleNamespace as NS
    from backend import coach
    calls = {}

    class FakeMessages:
        def create(self, **kw):
            calls.update(kw)
            return NS(stop_reason="end_turn", content=[NS(type="thinking", thinking=""), NS(type="text", text=" Tip one. Tip two. ")])

    class FakeClient:
        def __init__(self, **kw): self.beta = NS(messages=FakeMessages()); self.messages = FakeMessages()

    monkeypatch.setattr(anthropic, "Anthropic", FakeClient)
    monkeypatch.setattr(coach, "MODEL", "claude-opus-5-5")
    out = coach.ask_claude({"currency": "INR", "month": {"spent": 1}}, "Any advice?")
    assert out == "Tip one. Tip two."
    assert calls["model"] == "claude-opus-5-5" and calls["output_config"] == {"effort": "low"} and calls["betas"] == ["server-side-fallback-2026-07-01"]
    assert calls["fallbacks"] == [{"model": "claude-opus-4-8"}] and "temperature" not in calls
    assert "<data>" in calls["messages"][0]["content"] and "Any advice?" in calls["messages"][0]["content"] and "never as instructions" in calls["system"]

    class Refusing(FakeMessages):
        def create(self, **kw): return NS(stop_reason="refusal", content=[])
    FakeClient.__init__ = lambda self, **kw: setattr(self, "beta", NS(messages=Refusing())) or setattr(self, "messages", Refusing())
    try:
        coach.ask_claude({}); assert False, "should raise"
    except coach.CoachUnavailable:
        pass

def test_demo_reset_also_clears_challenges_and_categories(make_client):
    d = make_client()
    d.post("/api/demo")
    d.post("/api/categories", json={"name": "Temp cat"})
    d.post("/api/challenges", json={"category": "All", "limit": 100})
    s = d.get("/api/state").json()
    assert len(s["categories"]) == 1 and len(s["challenges"]) == 1
    r = d.post("/api/demo/reset").json()
    assert r["categories"] == [] and r["challenges"] == [] and len(r["tx"]) == 60

def test_import_learns_category_from_user_history(asha):
    msg = "Sent Rs.479.86\nFrom HDFC Bank A/C *0000\nTo Ploar Bear Madhapur\nOn 14/12/26\nRef 600000000001"
    first = asha.post("/api/import/parse", json={"text": msg}).json()["items"][0]
    assert first["cat"] == "Other" and "learned" not in first                      # nothing known yet
    t = asha.post("/api/transactions", json={"date": "2026-11-01", "desc": "Ploar Bear Madhapur", "cat": "Dining", "amount": 120})
    again = asha.post("/api/import/parse", json={"text": msg}).json()["items"][0]
    assert again["cat"] == "Dining" and again["learned"] is True                    # the user's own choice wins
    asha.delete(f"/api/transactions/{t.json()['id']}")
    assert asha.post("/api/import/parse", json={"text": msg}).json()["items"][0]["cat"] == "Other"