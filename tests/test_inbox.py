"""Hands-free import tests: key handling, ingest, auto-save rules, review, undo and privacy. All data is synthetic."""
import itertools
import re

import pytest

PW = "password123"
OTP = "Your OTP is 482910. Do not share it with anyone."
_ref = itertools.count(700000000001)


def sms(to="Quirky Cafe Nowhere", amount="80.00", date="14/12/26"):
    """A bank-style SMS with a unique reference, as real messages have."""
    return f"Sent Rs.{amount}\nFrom HDFC Bank A/C *0000\nTo {to}\nOn {date}\nRef {next(_ref)}"


def learned_sms(amount="120.00", date="14/12/26"):
    return sms("SWIGGY", amount, date)


@pytest.fixture(scope="module")
def _account(make_client):
    """One account for the whole module: registering is rate limited per IP."""
    c = make_client()
    assert c.post("/api/register", json={"name": "Phone", "email": "phone@x.com", "password": PW}).status_code == 200
    return c


@pytest.fixture
def phone_user(_account):
    """Fresh start for each test: empty inbox and ledger, auto-save on, and SWIGGY already categorised
    (so that merchant counts as 'learned')."""
    c = _account
    for item in c.get("/api/inbox").json()["pending"]:
        c.post(f"/api/inbox/{item['id']}/dismiss")
    for item in c.get("/api/inbox").json()["auto_saved"]:
        c.post(f"/api/inbox/{item['id']}/undo")
        c.post(f"/api/inbox/{item['id']}/dismiss")
    for t in c.get("/api/state").json()["tx"]:
        c.delete(f"/api/transactions/{t['id']}")
    c.put("/api/settings", json={"auto_save": True})
    c.post("/api/transactions", json={"date": "2026-11-01", "desc": "SWIGGY", "cat": "Dining", "amount": 300})
    return c


def make_key(c):
    r = c.post("/api/import/token")
    assert r.status_code == 200
    return r.json()["path"]


def send(make_client, path, body, ctype="text/plain"):
    return make_client().post(path, content=body.encode(), headers={"Content-Type": ctype})


def inbox(c):
    return c.get("/api/inbox").json()


def turn_auto(c, on):
    assert c.put("/api/settings", json={"auto_save": on}).status_code == 200


def tx_descs(c):
    return [t["desc"] for t in c.get("/api/state").json()["tx"]]


def test_key_is_private_and_shown_as_a_path(phone_user):
    path = make_key(phone_user)
    assert re.fullmatch(r"/api/ingest/[A-Za-z0-9_-]{40,}", path)
    st = phone_user.get("/api/state").json()
    assert st["import_configured"] is True and "token" not in str(st)           # the state never repeats the key


def test_new_key_revokes_old_and_revoke_removes_it(make_client, phone_user):
    old = make_key(phone_user)
    new = make_key(phone_user)
    assert old != new
    assert send(make_client, old, sms()).status_code == 404
    assert send(make_client, new, sms()).status_code == 200
    phone_user.delete("/api/import/token")
    assert send(make_client, new, sms()).status_code == 404
    assert phone_user.get("/api/state").json()["import_configured"] is False


def test_bad_keys_get_the_same_generic_404(make_client):
    c = make_client()
    for k in ("/api/ingest/nope", "/api/ingest/" + "x" * 300, "/api/ingest/%00"):
        r = send(make_client, k, sms())
        assert r.status_code == 404 and r.json() == {"error": "Not found"}


def test_unknown_sms_waits_in_inbox_and_is_not_saved(make_client, phone_user):
    path = make_key(phone_user)
    r = send(make_client, path, sms()).json()
    assert r["received"] == 1 and r["auto_saved"] == 0
    items = inbox(phone_user)["pending"]
    assert len(items) == 1 and items[0]["status"] == "pending" and items[0]["amount"] == 80.0
    assert "Quirky" in items[0]["desc"] or "Quirky" in items[0]["raw"]
    assert "Quirky Cafe" not in " ".join(tx_descs(phone_user))            # nothing silently saved


def test_learned_merchant_is_auto_saved_and_can_be_undone(make_client, phone_user):
    path = make_key(phone_user)
    r = send(make_client, path, learned_sms()).json()
    assert r["auto_saved"] == 1
    auto = inbox(phone_user)["auto_saved"]
    assert len(auto) == 1 and auto[0]["cat"] == "Dining" and auto[0]["transaction_id"]
    assert "SWIGGY" in tx_descs(phone_user)
    assert phone_user.post(f"/api/inbox/{auto[0]['id']}/undo").status_code == 200
    assert inbox(phone_user)["pending"][0]["status"] == "pending"
    assert inbox(phone_user)["auto_saved"] == []
    assert tx_descs(phone_user).count("SWIGGY") == 1                  # only the manual one left: the auto one was removed


def test_auto_save_off_keeps_everything_for_review(make_client, phone_user):
    turn_auto(phone_user, False)
    path = make_key(phone_user)
    assert send(make_client, path, learned_sms()).json()["auto_saved"] == 0
    assert len(inbox(phone_user)["pending"]) == 1
    turn_auto(phone_user, True)


def test_auto_save_never_takes_income_big_amounts_or_undated_messages(make_client, phone_user):
    path = make_key(phone_user)
    credit = "Rs 500.00 credited to A/c XX1 on 14-12-26 from SWIGGY. UPI Ref 700000000003"
    big = "Sent Rs.25000.00\nFrom HDFC Bank A/C *0000\nTo SWIGGY\nOn 14/12/26\nRef 700000000004"
    undated = "Rs 120.00 debited from A/c XX1 to SWIGGY. UPI Ref 700000000005"
    for sms in (credit, big, undated):
        send(make_client, path, sms)
    pend = inbox(phone_user)["pending"]
    assert len(pend) == 3 and all(p["status"] == "pending" for p in pend)
    assert inbox(phone_user)["auto_saved"] == []


def test_same_message_sent_twice_is_stored_once(make_client, phone_user):
    path = make_key(phone_user)
    text = sms()
    send(make_client, path, text)
    again = send(make_client, path, text).json()
    assert again["duplicates"] == 1 and len(inbox(phone_user)["pending"]) == 1


def test_already_recorded_transaction_is_flagged_not_auto_saved(make_client, phone_user):
    phone_user.post("/api/transactions", json={"date": "2026-12-14", "desc": "SWIGGY", "cat": "Dining", "amount": 120})
    path = make_key(phone_user)
    assert send(make_client, path, learned_sms()).json()["auto_saved"] == 0
    assert inbox(phone_user)["pending"][0]["duplicate"] is True


def test_otp_and_junk_are_ignored_without_storing_anything(make_client, phone_user):
    path = make_key(phone_user)
    assert send(make_client, path, OTP).json()["unreadable"] == 1
    assert send(make_client, path, "").json()["unreadable"] == 1
    i = inbox(phone_user)
    assert i["pending"] == [] and i["auto_saved"] == [] and i["unparsed"] == []


def test_json_body_is_accepted(make_client, phone_user):
    path = make_key(phone_user)
    r = send(make_client, path, '{"message": "' + sms().replace("\n", "\\n") + '"}', ctype="application/json")
    assert r.json()["received"] == 1


def test_review_save_with_edits_then_text_is_cleared(make_client, phone_user):
    path = make_key(phone_user)
    send(make_client, path, sms())
    item = inbox(phone_user)["pending"][0]
    r = phone_user.post(f"/api/inbox/{item['id']}/save", json={"desc": "Quirky Cafe", "cat": "Dining", "amount": 85})
    assert r.status_code == 200 and r.json()["transaction"]["amount"] == 85
    assert "Quirky Cafe" in tx_descs(phone_user)
    assert inbox(phone_user)["pending"] == []
    assert phone_user.post(f"/api/inbox/{item['id']}/save", json={}).status_code == 404     # cannot save twice
    assert phone_user.post("/api/inbox/999999/save", json={}).status_code == 404


def test_review_rejects_bad_edits(make_client, phone_user):
    send(make_client, make_key(phone_user), sms())
    item = inbox(phone_user)["pending"][0]
    assert phone_user.post(f"/api/inbox/{item['id']}/save", json={"cat": "Nope"}).status_code == 400
    assert phone_user.post(f"/api/inbox/{item['id']}/save", json={"amount": -5}).status_code == 400
    assert phone_user.post(f"/api/inbox/{item['id']}/save", json={"date": "2026-13-40"}).status_code == 400


def test_dismiss_clears_text_and_hides_item(make_client, phone_user):
    send(make_client, make_key(phone_user), sms())
    item = inbox(phone_user)["pending"][0]
    assert phone_user.post(f"/api/inbox/{item['id']}/dismiss").status_code == 200
    assert inbox(phone_user)["pending"] == []


def test_undo_only_applies_to_auto_saved_items(make_client, phone_user):
    send(make_client, make_key(phone_user), sms())
    item = inbox(phone_user)["pending"][0]
    assert phone_user.post(f"/api/inbox/{item['id']}/undo").status_code == 404


def test_users_cannot_see_or_touch_each_others_inbox(make_client, phone_user):
    send(make_client, make_key(phone_user), sms())
    item = inbox(phone_user)["pending"][0]
    other = make_client()
    other.post("/api/register", json={"name": "Other", "email": "other-inbox@x.com", "password": PW})
    oi = inbox(other)
    assert oi["pending"] == [] and oi["auto_saved"] == [] and oi["unparsed"] == []
    assert other.post(f"/api/inbox/{item['id']}/save", json={}).status_code == 404
    assert other.post(f"/api/inbox/{item['id']}/dismiss").status_code == 404
    assert len(inbox(phone_user)["pending"]) == 1


def test_ingest_is_rate_limited(make_client, _account):
    path = make_key(_account)
    codes = [send(make_client, path, sms(f"Shop {i}", f"{i}.00")).status_code for i in range(1, 135)]
    assert 429 in codes


def test_oversized_message_is_refused_before_parsing(make_client, phone_user):
    path = make_key(phone_user)
    r = make_client().post(path, content=b"x" * (9 * 1024), headers={"Content-Type": "text/plain"})
    assert r.status_code == 413


def test_default_is_auto_save_on_and_setting_persists(phone_user):
    assert phone_user.get("/api/state").json()["auto_save"] is True
    turn_auto(phone_user, False)
    assert phone_user.get("/api/state").json()["auto_save"] is False
    turn_auto(phone_user, True)
