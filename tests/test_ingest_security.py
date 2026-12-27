"""Security and robustness of the phone ingest endpoint.

These follow published webhook-security guidance: the key belongs in a header rather than the URL, a signature
must never be accepted when wrong, unknown keys must not reveal whether an account exists, and text arriving
from outside must not be able to forge log lines or hide inside a merchant name.
"""
import hashlib
import hmac
import itertools

import pytest

PW = "password123"
_ref = itertools.count(960000000001)


def sms(to="Corner Shop", amount="42.00"):
    return f"Sent Rs.{amount}\nFrom HDFC Bank A/C *0000\nTo {to}\nOn 14/12/26\nRef {next(_ref)}"


@pytest.fixture(scope="module")
def acct(make_client):
    c = make_client()
    assert c.post("/api/register", json={"name": "Sec", "email": "sec-ingest@x.com", "password": PW}).status_code == 200
    return c


@pytest.fixture
def key(acct):
    return acct.post("/api/import/token").json()["path"].rsplit("/", 1)[-1]


def post(make_client, body, headers=None, path="/api/ingest"):
    return make_client().post(path, content=body.encode() if isinstance(body, str) else body,
                              headers={"Content-Type": "text/plain", **(headers or {})})


def test_key_travels_in_a_header(make_client, key):
    r = post(make_client, sms(), {"Authorization": f"Bearer {key}"})
    assert r.status_code == 200 and r.json()["received"] == 1
    r2 = post(make_client, sms(), {"X-Ingest-Key": key})
    assert r2.status_code == 200 and r2.json()["received"] == 1


def test_key_has_a_recognisable_prefix_so_leaks_can_be_spotted(acct):
    assert acct.post("/api/import/token").json()["path"].rsplit("/", 1)[-1].startswith("ffk_")


def test_unknown_key_in_header_or_path_gives_the_same_generic_404(make_client):
    a = post(make_client, sms(), {"Authorization": "Bearer ffk_not-a-real-key"})
    b = post(make_client, sms(), path="/api/ingest/ffk_not-a-real-key")
    assert a.status_code == b.status_code == 404
    assert a.json() == b.json() == {"error": "Not found"}


def test_correct_signature_is_accepted_and_a_wrong_one_is_refused(make_client, key):
    body = sms()
    good = hmac.new(key.encode(), body.encode(), hashlib.sha256).hexdigest()
    assert post(make_client, body, {"Authorization": f"Bearer {key}", "X-Signature": good}).status_code == 200
    body2 = sms()
    assert post(make_client, body2, {"Authorization": f"Bearer {key}", "X-Signature": "00" * 32}).status_code == 401
    assert post(make_client, body2, {"Authorization": f"Bearer {key}", "X-Signature": f"sha256={hmac.new(key.encode(), body2.encode(), hashlib.sha256).hexdigest()}"}).status_code == 200


def test_signature_must_cover_the_exact_body(make_client, key):
    signed_for_something_else = hmac.new(key.encode(), b"a different message", hashlib.sha256).hexdigest()
    assert post(make_client, sms(), {"Authorization": f"Bearer {key}", "X-Signature": signed_for_something_else}).status_code == 401


def test_unsupported_content_type_is_refused(make_client, key):
    r = make_client().post("/api/ingest", content=b"<x/>", headers={"Content-Type": "application/xml", "Authorization": f"Bearer {key}"})
    assert r.status_code == 415


def test_invisible_and_control_characters_are_stripped(make_client, acct, key):
    """Zero-width and bidi characters can hide text inside a merchant name; control characters can forge log lines."""
    body = "Sent Rs.75.00\nFrom HDFC Bank A/C *0000\nTo Cof\u200bfee\u202e Bar\x07\nOn 14/12/26\nRef 970000000001"
    assert post(make_client, body, {"Authorization": f"Bearer {key}"}).status_code == 200
    descs = [i["desc"] for i in acct.get("/api/inbox").json()["pending"]]
    assert any("Coffee" in d for d in descs), descs
    assert not any(ch in d for d in descs for ch in "\u200b\u202e\x07")


def test_html_in_a_message_is_stored_as_text_not_markup(make_client, acct, key):
    body = 'Sent Rs.10.00\nFrom HDFC Bank A/C *0000\nTo <img src=x onerror=alert(1)>\nOn 14/12/26\nRef 970000000002'
    post(make_client, body, {"Authorization": f"Bearer {key}"})
    items = acct.get("/api/inbox").json()["pending"]
    assert any("<img" in (i["desc"] + i["raw"]) for i in items)   # kept verbatim; the page escapes it on display


def test_a_message_we_cannot_read_is_kept_for_review_not_dropped(make_client, acct, key):
    """Silently discarding unreadable messages is how other trackers lose transactions invisibly."""
    before = len(acct.get("/api/inbox").json().get("unparsed", []))
    r = post(make_client, "Some bank wording we have never seen, amount 123", {"Authorization": f"Bearer {key}"})
    assert r.json()["unreadable"] == 1 and r.json().get("kept_for_review") == 1
    after = acct.get("/api/inbox").json()["unparsed"]
    assert len(after) == before + 1 and after[0]["status"] == "unparsed"


def test_an_otp_is_ignored_and_its_text_is_never_stored(make_client, acct, key):
    """An OTP is correctly not a transaction, so it must not be kept anywhere."""
    otp = "Your OTP is 918273 for a txn of Rs 5,000. Do not share it with anyone."
    r = post(make_client, otp, {"Authorization": f"Bearer {key}"})
    assert r.json()["unreadable"] == 1 and "kept_for_review" not in r.json()
    inbox = acct.get("/api/inbox").json()
    stored = " ".join(i["raw"] for group in inbox.values() if isinstance(group, list) for i in group if isinstance(i, dict) and "raw" in i)
    assert "918273" not in stored


def test_recent_activity_is_visible_so_misuse_can_be_spotted(make_client, acct, key):
    post(make_client, sms(), {"Authorization": f"Bearer {key}"})
    post(make_client, sms(), {"Authorization": "Bearer ffk_wrong-key"})
    events = acct.get("/api/inbox").json()["events"]
    assert events and {"at", "outcome", "detail", "ip"} <= set(events[0])
    assert any(e["outcome"] == "accepted" for e in events)


def test_a_rejected_key_does_not_appear_in_another_users_activity(make_client, acct, key):
    other = make_client()
    other.post("/api/register", json={"name": "Other", "email": "other-sec@x.com", "password": PW})
    post(make_client, sms(), {"Authorization": "Bearer ffk_someone-elses-bad-key"})
    assert other.get("/api/inbox").json()["events"] == []


def _event_rows():
    from sqlalchemy import func, select
    from backend.models import IngestEvent, SessionLocal
    with SessionLocal() as db:
        return db.scalar(select(func.count(IngestEvent.id)))


def test_bad_keys_write_nothing_are_limited_and_never_block_a_valid_key(make_client, key):
    from backend.security import _hits
    _hits.clear()
    before = _event_rows()
    codes = [post(make_client, sms(), {"Authorization": f"Bearer ffk_bad{i}", "X-Forwarded-For": f"10.0.0.{i}"}).status_code
             for i in range(65)]
    assert codes[:60] == [404] * 60 and codes[60:] == [429] * 5
    assert _event_rows() == before
    assert post(make_client, sms(), {"Authorization": f"Bearer {key}"}).status_code == 200


def test_flood_with_a_valid_key_logs_the_limit_once(make_client, acct, key, monkeypatch):
    from backend import inbox
    from backend.security import _hits
    _hits.clear()
    monkeypatch.setattr(inbox, "INGEST_PER_MINUTE", 2)
    before = _event_rows()
    codes = [post(make_client, sms(), {"Authorization": f"Bearer {key}"}).status_code for _ in range(8)]
    assert codes == [200, 200] + [429] * 6
    assert _event_rows() == before + 3          # two accepted, one note about the limit


def test_activity_log_keeps_only_the_newest_entries(acct, monkeypatch):
    from backend import inbox
    from backend.models import SessionLocal
    monkeypatch.setattr(inbox, "MAX_EVENTS_PER_USER", 5)
    uid = acct.get("/api/state").json()["user"]["id"]
    with SessionLocal() as db:
        for i in range(12):
            inbox.log_event(db, uid, "accepted", f"n{i}")
    assert [e["detail"] for e in acct.get("/api/inbox").json()["events"]] == ["n11", "n10", "n9", "n8", "n7"]


def test_rate_limiter_memory_stays_bounded():
    from backend.security import _hits, limited
    assert [limited("ip", "membound", 3, 60) for _ in range(50)] == [False] * 3 + [True] * 47
    assert len(_hits["memboundip"]) == 4
