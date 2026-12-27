"""Hands-free import: a private link the phone posts bank SMS to.

Flow: phone forwards a bank SMS -> POST /api/ingest/<key> -> parsed in memory -> stored in the user's Incoming inbox.
Only messages from merchants the user has already categorised can be saved automatically, and only when auto-save is
on, the amount is modest, and the message has a date. Every automatic save can be undone from the app.

Security notes
  * The ingest key is random (256 bits). Only its SHA-256 hash is stored, so a database leak does not expose a usable key.
  * Creating a new key revokes the old one. Revoking removes the key entirely.
  * Lookups by key return a generic 404 for any unknown key, so callers cannot tell whether an account exists.
  * Message text is kept only while the item is pending (or auto-saved, so it can be reviewed). It is cleared when the
    item is resolved and purged after RAW_RETENTION.
  * Duplicate messages (same text, sent twice by the forwarder) are stored once.
"""
import hashlib
import hmac
import re
import secrets
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from .importer import parse_messages
from .models import Category, ImportToken, InboxItem, IngestEvent, Transaction, User
from .schemas import CATS
from .services import get_settings

MAX_BODY_BYTES = 8 * 1024          # one bank SMS is well under this
BAD_KEYS_PER_MINUTE = 60           # across all callers; past this, bad keys get 429 instead of 404
MAX_EVENTS_PER_USER = 200          # the activity log keeps only the newest entries
INGEST_PER_MINUTE = 60             # a phone forwarding real bank SMS sends far fewer than this
AUTO_MAX_AMOUNT = 20000.0          # larger amounts always wait for a tap
RAW_RETENTION = timedelta(days=30)
RECENT_AUTO_DAYS = 14
MAX_SKEW_SECONDS = 15 * 60
KEY_PREFIX = "ffk_"            # recognisable shape, so secret scanners can spot a leaked key

# Characters that can forge log lines, flip text direction, or hide inside a merchant name.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_INVISIBLE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def sanitize(text: str) -> str:
    """Normalise and strip invisible or control characters before the text is parsed, stored or displayed.
    NFKC runs first so that look-alike digits and currency signs become their plain forms."""
    t = unicodedata.normalize("NFKC", text or "")
    t = _INVISIBLE.sub("", t)
    t = _CONTROL.sub(" ", t)
    return t.strip()


def verify_signature(key: str, body: bytes, signature: str) -> bool:
    """HMAC-SHA256 of the raw body, hex, as SMS to URL Forwarder sends in X-Signature."""
    expected = hmac.new(key.encode(), body, hashlib.sha256).hexdigest()
    sig = (signature or "").strip().lower()
    if sig.startswith("sha256="):
        sig = sig[7:]
    return hmac.compare_digest(expected, sig)


def log_event(db: Session, user_id, outcome: str, detail: str = "", ip: str = "") -> None:
    db.add(IngestEvent(user_id=user_id, at=_now().isoformat(), outcome=outcome, detail=detail[:80], ip=(ip or "")[:64]))
    db.flush()
    oldest_kept = db.scalar(select(IngestEvent.id).where(IngestEvent.user_id == user_id)
                            .order_by(IngestEvent.id.desc()).offset(MAX_EVENTS_PER_USER - 1).limit(1))
    if oldest_kept is not None:
        db.execute(delete(IngestEvent).where(IngestEvent.user_id == user_id, IngestEvent.id < oldest_kept))
    db.commit()


def recent_events(db: Session, user: User, limit: int = 20) -> list:
    rows = db.scalars(select(IngestEvent).where(IngestEvent.user_id == user.id).order_by(IngestEvent.id.desc()).limit(limit)).all()
    return [r.dict() for r in rows]


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------- keys ----------
def create_key(db: Session, user: User) -> str:
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    row = db.scalar(select(ImportToken).where(ImportToken.user_id == user.id))
    if row:
        row.token_hash, row.created_at = _sha(key), _now().isoformat()
    else:
        db.add(ImportToken(user_id=user.id, token_hash=_sha(key), created_at=_now().isoformat()))
    db.commit()
    return key


def revoke_key(db: Session, user: User) -> None:
    row = db.scalar(select(ImportToken).where(ImportToken.user_id == user.id))
    if row:
        db.delete(row)
        db.commit()


def user_for_key(db: Session, key: str) -> Optional[User]:
    if not key.startswith(KEY_PREFIX) or len(key) > 120:      # obvious junk never reaches the database
        return None
    row = db.scalar(select(ImportToken).where(ImportToken.token_hash == _sha(key)))
    return db.get(User, row.user_id) if row else None


# ---------- categories and merchant memory ----------
def allowed_categories(db: Session, user: User) -> set:
    return set(CATS) | {c.name for c in db.scalars(select(Category).where(Category.user_id == user.id))}


def enrich(db: Session, user: User, res: dict) -> dict:
    """Shared by SMS paste, statement upload and the phone link: flag transactions the user already has, and prefer the
    category they previously chose for the same merchant over keyword guesses."""
    items = res["items"]
    dates = {i["date"] for i in items}
    existing = set()
    if dates:
        existing = {(t.date, round(t.amount, 2), t.kind) for t in db.scalars(select(Transaction).where(Transaction.user_id == user.id, Transaction.date.in_(dates)))}
    allowed = allowed_categories(db, user)
    history = {}
    for desc, cat in db.execute(select(Transaction.description, Transaction.cat).where(Transaction.user_id == user.id, Transaction.kind == "expense")
                                .order_by(Transaction.date.desc(), Transaction.id.desc()).limit(1500)):
        history.setdefault(desc.strip().lower(), cat)
    for i in items:
        i["duplicate"] = (i["date"], i["amount"], i["kind"]) in existing
        learned = history.get(i["desc"].strip().lower())
        if i["kind"] == "expense" and learned in allowed:
            i["cat"], i["learned"] = learned, True
    return res


# ---------- ingest ----------
def _auto_ok(it: dict, auto_on: bool) -> bool:
    return (auto_on and it["kind"] == "expense" and bool(it.get("learned")) and not it["duplicate"]
            and not it["date_guessed"] and 0 < it["amount"] <= AUTO_MAX_AMOUNT)


def ingest(db: Session, user: User, body: str) -> dict:
    stats = {"received": 0, "auto_saved": 0, "duplicates": 0, "unreadable": 0}
    text = sanitize(body)
    if not text:
        stats["unreadable"] = 1
        return stats
    fp = _sha(re.sub(r"\s+", " ", text).lower())
    if db.scalar(select(InboxItem.id).where(InboxItem.user_id == user.id, InboxItem.fingerprint == fp)):
        stats["duplicates"] = 1
        return stats
    custom = [c.name for c in db.scalars(select(Category).where(Category.user_id == user.id))]
    parsed = parse_messages(text, custom)
    items = enrich(db, user, parsed)["items"]
    if not items:
        # A message the classifier recognised as a non-transaction (OTP, promo, failed payment, future-payment
        # notice) is correctly ignored and nothing is stored: keeping OTP text would be a privacy risk.
        # Anything else we simply could not read, so it is kept visible rather than dropped in silence, which is
        # how other trackers lose transactions without the user ever knowing.
        reason = parsed["skipped"][0]["reason"] if parsed["skipped"] else "Could not read this message"
        stats["unreadable"] = 1
        stats["reason"] = reason
        if reason.startswith("Could not read") or reason.startswith("No amount"):
            db.add(InboxItem(user_id=user.id, received_at=_now().isoformat(), status="unparsed", fingerprint=fp,
                             raw=text[:1000], date=_now().date().isoformat(), amount=0.0, kind="expense",
                             description="Could not read this message", cat="Other", ref="", duplicate=0,
                             date_guessed=1, learned=0))
            db.commit()
            stats["kept_for_review"] = 1
        return stats
    auto_on = bool(get_settings(db, user.id).get("auto_save", True))
    for n, it in enumerate(items):
        key = fp if len(items) == 1 else _sha(f"{fp}#{n}")
        if db.scalar(select(InboxItem.id).where(InboxItem.user_id == user.id, InboxItem.fingerprint == key)):
            stats["duplicates"] += 1
            continue
        row = InboxItem(user_id=user.id, received_at=_now().isoformat(), status="pending", fingerprint=key, raw=text[:1000],
                        date=it["date"], amount=it["amount"], kind=it["kind"], description=it["desc"][:120], cat=it["cat"],
                        ref=(it.get("ref") or "")[:40], duplicate=int(it["duplicate"]), date_guessed=int(it["date_guessed"]),
                        learned=int(bool(it.get("learned"))))
        if _auto_ok(it, auto_on):
            t = Transaction(user_id=user.id, date=it["date"], description=it["desc"][:120], cat=it["cat"], amount=it["amount"], kind="expense")
            db.add(t)
            db.flush()
            row.status, row.transaction_id = "auto_saved", t.id
            stats["auto_saved"] += 1
        db.add(row)
        stats["received"] += 1
    db.commit()
    return stats


# ---------- inbox ----------
def view(r: InboxItem) -> dict:
    return {"id": r.id, "received_at": r.received_at, "status": r.status, "date": r.date, "amount": r.amount, "kind": r.kind,
            "desc": r.description, "cat": r.cat, "ref": r.ref, "duplicate": bool(r.duplicate), "date_guessed": bool(r.date_guessed),
            "learned": bool(r.learned), "raw": r.raw or "", "transaction_id": r.transaction_id}


def purge_old_text(db: Session, user: User) -> None:
    cutoff = (_now() - RAW_RETENTION).isoformat()
    db.execute(update(InboxItem).where(InboxItem.user_id == user.id, InboxItem.received_at < cutoff).values(raw=""))
    db.commit()


def list_items(db: Session, user: User) -> dict:
    purge_old_text(db, user)
    pending = db.scalars(select(InboxItem).where(InboxItem.user_id == user.id, InboxItem.status == "pending")
                         .order_by(InboxItem.id.desc()).limit(200)).all()
    unparsed = db.scalars(select(InboxItem).where(InboxItem.user_id == user.id, InboxItem.status == "unparsed")
                          .order_by(InboxItem.id.desc()).limit(50)).all()
    cutoff = (_now() - timedelta(days=RECENT_AUTO_DAYS)).isoformat()
    auto = db.scalars(select(InboxItem).where(InboxItem.user_id == user.id, InboxItem.status == "auto_saved", InboxItem.received_at >= cutoff)
                      .order_by(InboxItem.id.desc()).limit(50)).all()
    return {"pending": [view(r) for r in pending], "auto_saved": [view(r) for r in auto],
            "unparsed": [view(r) for r in unparsed], "events": recent_events(db, user)}
