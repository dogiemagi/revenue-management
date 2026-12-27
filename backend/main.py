"""FinFlow API (FastAPI). Run: uvicorn backend.main:app  — also serves the HTML/JS frontend from /public."""
import csv
import html
import json
import re
import io
import os
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import coach as coach_mod
from . import statements
from . import inbox as inbox_mod
from . import services as svc
from .importer import parse_messages
from .calc import calculate
from .models import Category, Challenge, Family, Goal, Holding, InboxItem, Payslip, SessionLocal, Transaction, User, init_db
from .schemas import (CATS, CategoryIn, ChallengeIn, CoachIn, FamilyCreate, InboxSaveIn, FamilyJoin, GoalIn, HoldingBulk, HoldingIn, HoldingPatch, LoginIn, PayslipIn, ProfileIn,
                      ImportIn, RegisterIn, SettingsIn, TxBulk, TxIn)
from .security import check_pw, hash_pw, limited, make_token, read_token, SESSION_DAYS

PUBLIC = Path(__file__).resolve().parent.parent / "public"
COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1"

init_db()
app = FastAPI(title="FinFlow API", version="3.0")


# ---------- plumbing ----------
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def bad(msg: str, status: int = 400) -> HTTPException:
    return HTTPException(status, msg)


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    uid = read_token(request.cookies.get("ff"))
    user = db.get(User, uid) if uid else None
    if not user:
        raise bad("Please sign in", 401)
    return user


def set_session(response: Response, uid: int) -> None:
    response.set_cookie("ff", make_token(uid), max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax", secure=COOKIE_SECURE, path="/")


LABELS = {"desc": "description", "cat": "category", "kind": "type", "pay_date": "pay date", "current": "current value", "sip": "SIP",
          "tax_rate": "tax rate", "pension_rate": "pension rate", "infl": "inflation", "step": "step-up", "ret": "return"}


@app.exception_handler(StarletteHTTPException)
async def http_error(_: Request, exc: StarletteHTTPException):
    return JSONResponse({"error": exc.detail if isinstance(exc.detail, str) else "Request failed"}, status_code=exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_error(_: Request, exc: RequestValidationError):
    err = exc.errors()[0]
    loc = [p for p in err["loc"] if p != "body"]
    row = ""
    if "items" in loc and loc.index("items") + 1 < len(loc) and isinstance(loc[loc.index("items") + 1], int):
        row = f"Row {loc[loc.index('items') + 1] + 1}: "
    elif loc and loc[-1] == "items":
        return JSONResponse({"error": "Provide between 1 and 200 rows"}, status_code=400)
    field = next((p for p in reversed(loc) if isinstance(p, str)), "input")
    return JSONResponse({"error": f"{row}Invalid {LABELS.get(field, field.replace('_', ' '))}"}, status_code=400)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    limit = None
    if request.url.path == "/api/import/statement":
        limit = statements.MAX_BYTES + 512 * 1024
    elif request.url.path.startswith("/api/ingest/"):
        limit = inbox_mod.MAX_BODY_BYTES
    if limit is not None:
        try:
            too_big = int(request.headers.get("content-length") or 0) > limit
        except ValueError:
            too_big = True
        if too_big:
            return JSONResponse({"error": "That message or file is too large.", "code": "too_large"}, status_code=413)
    resp = await call_next(request)
    p = request.url.path
    resp.headers["Cache-Control"] = "no-store" if p.startswith(("/api", "/print")) else "no-cache"
    resp.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin"})
    if "content-security-policy" not in resp.headers:
        cdn = " https://cdn.jsdelivr.net" if p.startswith(("/docs", "/redoc")) else ""
        resp.headers["Content-Security-Policy"] = (f"default-src 'self'; script-src 'self' 'unsafe-inline'{cdn}; style-src 'self' 'unsafe-inline'{cdn}; "
                                                   "img-src 'self' data: https://fastapi.tiangolo.com; frame-ancestors 'none'" if cdn else
                                                   "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
    return resp


def ip_of(request: Request) -> str:
    return request.client.host if request.client else ""


# ---------- auth ----------
@app.post("/api/register", tags=["auth"])
def register(body: RegisterIn, request: Request, response: Response, db: Session = Depends(get_db)):
    if limited(ip_of(request), "reg", 10, 3600):
        raise bad("Too many attempts, try later", 429)
    name, email = body.name.strip(), body.email.strip().lower()
    if not name or len(name) > 80:
        raise bad("Invalid name")
    if not (3 < len(email) <= 120) or "@" not in email or " " in email or "." not in email.split("@")[-1] or email.endswith("@finflow.local"):
        raise bad("Invalid email")
    if not 8 <= len(body.password) <= 200:
        raise bad("Password must be at least 8 characters")
    if db.scalar(select(User).where(User.email == email)):
        raise bad("Email already registered")
    user = User(name=name, email=email, pass_hash=hash_pw(body.password))
    db.add(user)
    db.commit()
    set_session(response, user.id)
    return svc.full_state(db, user)


@app.post("/api/login", tags=["auth"])
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    if limited(ip_of(request), "login", 10, 15 * 60):
        raise bad("Too many attempts, try again in a few minutes", 429)
    user = db.scalar(select(User).where(User.email == body.email.strip().lower()))
    if not user or user.is_demo or not check_pw(body.password, user.pass_hash):
        raise bad("Invalid email or password", 401)
    set_session(response, user.id)
    return svc.full_state(db, user)


@app.post("/api/demo", tags=["auth"])
def demo(response: Response, db: Session = Depends(get_db)):
    user = svc.ensure_demo(db)
    set_session(response, user.id)
    return svc.full_state(db, user)


@app.post("/api/logout", tags=["auth"])
def logout(response: Response):
    response.delete_cookie("ff", path="/")
    return {"ok": True}


@app.get("/api/state", tags=["state"])
def state(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return svc.full_state(db, user)


@app.post("/api/demo/reset", tags=["auth"])
def demo_reset(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.email != "demo@finflow.local":
        raise bad("Only the demo account can be reset", 403)
    svc.seed_user(db, user.id)
    db.commit()
    return svc.full_state(db, user)


# ---------- settings & salary ----------
@app.put("/api/settings", tags=["salary"])
def put_settings(body: SettingsIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = svc.get_settings(db, user.id)
    if body.currency is not None:
        s["currency"] = body.currency
    if body.theme is not None:
        s["theme"] = body.theme
    if body.cash is not None:
        s["cash"] = body.cash
    if body.onboarded is not None:
        s["onboarded"] = body.onboarded
    if body.auto_save is not None:
        s["auto_save"] = body.auto_save
    if body.alloc:
        s["alloc"] = body.alloc.model_dump()
    if body.growth:
        g = body.growth.model_dump()
        g["years"] = round(g["years"])
        s["growth"] = g
    svc.put_settings(db, user.id, s)
    db.commit()
    return {"ok": True}


@app.put("/api/profile", tags=["salary"])
def put_profile(body: ProfileIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    s = svc.get_settings(db, user.id)
    s["profile"] = body.profile()
    if body.cash is not None:
        s["cash"] = body.cash
    svc.put_settings(db, user.id, s)
    db.commit()
    return {"profile": s["profile"], "cash": s["cash"], "calc": calculate(s["profile"])}


@app.post("/api/calc", tags=["salary"])
def calc(body: ProfileIn, user: User = Depends(current_user)):
    return calculate(body.profile())


# ---------- holdings ----------
def _holding(user_id: int, b: HoldingIn) -> Holding:
    return Holding(user_id=user_id, name=b.name, type=b.type, invested=b.invested, current=b.invested if b.current is None else b.current, sip=b.sip)


@app.post("/api/holdings", tags=["investments"])
def add_holding(body: HoldingIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    h = _holding(user.id, body)
    db.add(h)
    db.commit()
    return h.dict()


@app.post("/api/holdings/bulk", tags=["investments"])
def add_holdings_bulk(body: HoldingBulk, user: User = Depends(current_user), db: Session = Depends(get_db)):
    rows = [_holding(user.id, b) for b in body.items]
    db.add_all(rows)
    db.commit()
    return {"items": [h.dict() for h in rows]}


def _owned(db: Session, model, id_: int, user: User):
    row = db.get(model, id_)
    return row if row and row.user_id == user.id else None


@app.put("/api/holdings/{id_}", tags=["investments"])
def edit_holding(id_: int, body: HoldingIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    h = _owned(db, Holding, id_, user)
    if not h:
        raise bad("Not found", 404)
    h.name, h.type, h.invested, h.sip = body.name, body.type, body.invested, body.sip
    h.current = body.invested if body.current is None else body.current
    db.commit()
    return h.dict()


@app.patch("/api/holdings/{id_}", tags=["investments"])
def patch_holding(id_: int, body: HoldingPatch, user: User = Depends(current_user), db: Session = Depends(get_db)):
    h = _owned(db, Holding, id_, user)
    if not h:
        raise bad("Not found", 404)
    h.current = body.current
    db.commit()
    return {"ok": True}


def _delete(model):
    def handler(id_: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
        row = _owned(db, model, id_, user)
        if row:
            db.delete(row)
            db.commit()
        return {"ok": True}
    handler.__name__ = f"delete_{model.__tablename__}"
    return handler


app.delete("/api/holdings/{id_}", tags=["investments"])(_delete(Holding))
app.delete("/api/transactions/{id_}", tags=["spending"])(_delete(Transaction))
app.delete("/api/goals/{id_}", tags=["goals"])(_delete(Goal))
app.delete("/api/payslips/{id_}", tags=["payslips"])(_delete(Payslip))


# ---------- categories ----------
NAME_OK = re.compile(r"^[\w &/'+.,()-]{1,30}$")


def allowed_categories(db: Session, user: User) -> set:
    return set(CATS) | {c.name for c in db.scalars(select(Category).where(Category.user_id == user.id))}


@app.post("/api/categories", tags=["spending"])
def add_category(body: CategoryIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    name = body.name
    if not NAME_OK.match(name) or name == "__new__":
        raise bad("Invalid category name")
    mine = db.scalars(select(Category).where(Category.user_id == user.id)).all()
    if len(mine) >= 30:
        raise bad("You can have up to 30 custom categories")
    if name.lower() in {n.lower() for n in allowed_categories(db, user)}:
        raise bad("That category already exists")
    c = Category(user_id=user.id, name=name, bucket=body.bucket)
    db.add(c)
    db.commit()
    return c.dict()


app.delete("/api/categories/{id_}", tags=["spending"])(_delete(Category))


# ---------- smart import (paste bank / UPI SMS text, review, then save through /api/transactions/bulk) ----------
def _enrich_import(db: Session, user: User, res: dict) -> dict:
    return inbox_mod.enrich(db, user, res)

@app.post("/api/import/parse", tags=["spending"])
def import_parse(body: ImportIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    custom = [c.name for c in db.scalars(select(Category).where(Category.user_id == user.id))]
    return _enrich_import(db, user, parse_messages(body.text, custom))    # parsed in memory; the pasted text is never stored or logged


@app.post("/api/import/statement", tags=["spending"])
def import_statement(file: UploadFile = File(...), password: str = Form("", max_length=200), user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Bank statement (CSV, Excel or PDF, password-protected files supported). The file and the password are used once,
    in this request only: never saved, never logged, never echoed back."""
    if limited(str(user.id), "stmt", 20, 3600):
        raise bad("Too many uploads. Please try again later.", 429)
    data = file.file.read(statements.MAX_BYTES + 1)
    custom = [c.name for c in db.scalars(select(Category).where(Category.user_id == user.id))]
    try:
        res = statements.parse_statement(file.filename or "", data, password, custom)
    except statements.StatementError as e:
        return JSONResponse({"error": str(e), "code": e.code}, status_code=422 if e.code in ("password_required", "wrong_password") else 400)
    return _enrich_import(db, user, res)

# ---------- hands-free import: private phone link + Incoming inbox ----------
@app.post("/api/import/token", tags=["import"])
def create_import_key(user: User = Depends(current_user), db: Session = Depends(get_db)):
    key = inbox_mod.create_key(db, user)            # shown once; the app only keeps its hash
    return {"path": f"/api/ingest/{key}"}


@app.delete("/api/import/token", tags=["import"])
def revoke_import_key(user: User = Depends(current_user), db: Session = Depends(get_db)):
    inbox_mod.revoke_key(db, user)
    return {"ok": True}


def _ingest_key(request: Request, path_key: str = "") -> str:
    """Prefer the key in a header; fall back to the path for forwarder apps that cannot send headers.
    A key in the URL ends up in access logs and anything the URL is pasted into, so the header is the safer route."""
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return request.headers.get("x-ingest-key", "").strip() or path_key


async def _ingest(request: Request, db: Session, path_key: str = ""):
    ip = ip_of(request)
    key = _ingest_key(request, path_key)
    user = inbox_mod.user_for_key(db, key)
    if user is None:
        # Nothing is written for a bad key, or a stranger could fill the database. The budget is global, not
        # per IP, because the caller controls X-Forwarded-For. Valid keys are checked first, so never affected.
        if limited("", "badkey", inbox_mod.BAD_KEYS_PER_MINUTE, 60):
            raise bad("Too many attempts. Please slow down.", 429)
        raise HTTPException(404, "Not found")          # same answer for every bad key, so accounts cannot be probed
    if limited(str(user.id), "ingest", inbox_mod.INGEST_PER_MINUTE, 60):
        if not limited(str(user.id), "ingest_limit_logged", 1, 60):    # one row a minute, not one per request
            inbox_mod.log_event(db, user.id, "rate_limited", "", ip)
        raise bad("Too many messages. Please slow down.", 429)
    ctype = (request.headers.get("content-type") or "text/plain").split(";")[0].strip().lower()
    if ctype not in ("text/plain", "application/json", "application/x-www-form-urlencoded", ""):
        inbox_mod.log_event(db, user.id, "bad_request", "unsupported content type", ip)
        raise HTTPException(415, "Unsupported media type")
    raw = await request.body()
    if len(raw) > inbox_mod.MAX_BODY_BYTES:
        inbox_mod.log_event(db, user.id, "too_large", "", ip)
        raise HTTPException(413, "Too large")
    signature = request.headers.get("x-signature", "")
    if signature and not inbox_mod.verify_signature(key, raw, signature):
        inbox_mod.log_event(db, user.id, "bad_signature", "", ip)   # a wrong signature is never accepted
        raise HTTPException(401, "Bad signature")
    if ctype == "application/json":
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            inbox_mod.log_event(db, user.id, "bad_request", "invalid JSON", ip)
            raise bad("Invalid JSON")
        message = str((data or {}).get("message") or (data or {}).get("text") or "") if isinstance(data, dict) else ""
    else:
        message = raw.decode("utf-8", "replace")
    stats = inbox_mod.ingest(db, user, message)
    outcome = "accepted" if stats["received"] else ("duplicate" if stats["duplicates"] else "unreadable")
    inbox_mod.log_event(db, user.id, outcome, stats.get("reason", "")[:80], ip)
    return stats


@app.post("/api/ingest", tags=["import"])
async def ingest_header(request: Request, db: Session = Depends(get_db)):
    """Preferred: the key travels in an Authorization: Bearer header, not in the URL.
    Body: the message as plain text, or JSON {"message": "..."}. Message text is never logged."""
    return await _ingest(request, db)


@app.post("/api/ingest/{key}", tags=["import"])
async def ingest_sms(key: str, request: Request, db: Session = Depends(get_db)):
    """Fallback for forwarder apps that cannot send headers."""
    return await _ingest(request, db, key)


@app.get("/api/inbox", tags=["import"])
def get_inbox(user: User = Depends(current_user), db: Session = Depends(get_db)):
    return inbox_mod.list_items(db, user)


@app.post("/api/inbox/{id_}/save", tags=["import"])
def inbox_save(id_: int, body: InboxSaveIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = _owned(db, InboxItem, id_, user)
    if not row or row.status != "pending":
        raise bad("Not found", 404)
    cat = body.cat or row.cat
    if cat not in inbox_mod.allowed_categories(db, user):
        raise bad("Invalid category")
    t = Transaction(user_id=user.id, date=body.date or row.date, description=(body.desc or row.description)[:120], cat=cat,
                    amount=body.amount or row.amount, kind=body.kind or row.kind)
    db.add(t)
    db.flush()
    row.status, row.transaction_id, row.raw = "saved", t.id, ""
    db.commit()
    return {"transaction": t.dict()}


@app.post("/api/inbox/{id_}/dismiss", tags=["import"])
def inbox_dismiss(id_: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = _owned(db, InboxItem, id_, user)
    if not row or row.status != "pending":
        raise bad("Not found", 404)
    row.status, row.raw = "dismissed", ""
    db.commit()
    return {"ok": True}


@app.post("/api/inbox/{id_}/undo", tags=["import"])
def inbox_undo(id_: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Reverses an automatic save: removes the transaction and puts the message back in the inbox for review."""
    row = _owned(db, InboxItem, id_, user)
    if not row or row.status != "auto_saved":
        raise bad("Not found", 404)
    t = _owned(db, Transaction, row.transaction_id, user) if row.transaction_id else None
    if t:
        db.delete(t)
    row.status, row.transaction_id = "pending", None
    db.commit()
    return {"ok": True}

# ---------- challenges ----------
def _challenge_fields(body: ChallengeIn, db: Session, user: User) -> dict:
    if body.category != "All" and body.category not in allowed_categories(db, user):
        raise bad("Invalid category")
    name = body.name or (f"{body.category} budget" if body.category != "All" else "Overall spending budget")
    return {"name": name, "category": body.category, "limit_amount": body.limit, "period": body.period}


@app.post("/api/challenges", tags=["challenges"])
def add_challenge(body: ChallengeIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if len(db.scalars(select(Challenge).where(Challenge.user_id == user.id)).all()) >= 20:
        raise bad("You can have up to 20 challenges")
    c = Challenge(user_id=user.id, **_challenge_fields(body, db, user))
    db.add(c)
    db.commit()
    return c.dict()


@app.put("/api/challenges/{id_}", tags=["challenges"])
def edit_challenge(id_: int, body: ChallengeIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    c = _owned(db, Challenge, id_, user)
    if not c:
        raise bad("Not found", 404)
    for k, v in _challenge_fields(body, db, user).items():
        setattr(c, k, v)
    db.commit()
    return c.dict()


app.delete("/api/challenges/{id_}", tags=["challenges"])(_delete(Challenge))


# ---------- spending coach (rule-based tips always; AI answer when ANTHROPIC_API_KEY is configured) ----------
@app.post("/api/coach", tags=["coach"])
def coach(body: CoachIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    summary = coach_mod.summarize(db, user)
    tips = coach_mod.rule_tips(summary)
    if not svc.coach_enabled():
        return {"ai": False, "tips": tips}
    if limited(str(user.id), "coach", 10, 3600):
        raise bad("You have reached the hourly coach limit. Please try again later.", 429)
    try:
        return {"ai": True, "text": coach_mod.ask_claude(summary, body.question), "tips": tips}
    except coach_mod.CoachUnavailable as e:
        return {"ai": False, "tips": tips, "notice": str(e)}


# ---------- transactions ----------
def _tx(user_id: int, b: TxIn) -> Transaction:
    return Transaction(user_id=user_id, date=b.date, description=b.desc, cat=b.cat, amount=b.amount, kind=b.kind)


@app.post("/api/transactions", tags=["spending"])
def add_tx(body: TxIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if body.cat not in allowed_categories(db, user):
        raise bad("Invalid category")
    t = _tx(user.id, body)
    db.add(t)
    db.commit()
    return t.dict()


@app.put("/api/transactions/{id_}", tags=["spending"])
def edit_tx(id_: int, body: TxIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    t = _owned(db, Transaction, id_, user)
    if not t:
        raise bad("Not found", 404)
    if body.cat not in allowed_categories(db, user) and body.cat != t.cat:   # keep an old (since deleted) category editable
        raise bad("Invalid category")
    t.date, t.description, t.cat, t.amount, t.kind = body.date, body.desc, body.cat, body.amount, body.kind
    db.commit()
    return t.dict()


@app.post("/api/transactions/bulk", tags=["spending"])
def add_tx_bulk(body: TxBulk, user: User = Depends(current_user), db: Session = Depends(get_db)):
    allowed = allowed_categories(db, user)
    for i, b in enumerate(body.items):
        if b.cat not in allowed:
            raise bad(f"Row {i + 1}: Invalid category")
    rows = [_tx(user.id, b) for b in body.items]   # all validated first -> all-or-nothing
    db.add_all(rows)
    db.commit()
    return {"items": [t.dict() for t in rows]}


# ---------- goals ----------
@app.post("/api/goals", tags=["goals"])
def add_goal(body: GoalIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    g = Goal(user_id=user.id, name=body.name, target=body.target, saved=body.saved, date=body.date)
    db.add(g)
    db.commit()
    return g.dict()


@app.put("/api/goals/{id_}", tags=["goals"])
def edit_goal(id_: int, body: GoalIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    g = _owned(db, Goal, id_, user)
    if not g:
        raise bad("Not found", 404)
    g.name, g.target, g.saved, g.date = body.name, body.target, body.saved, body.date
    db.commit()
    return g.dict()


# ---------- pay slips ----------
def _slip_fields(body: PayslipIn, user: User, db: Session) -> dict:
    if body.fromProfile:
        s = svc.slip_from_profile(svc.get_settings(db, user.id)["profile"], body.pay_date, body.title or "Salary", body.category)
    else:
        if not body.title:
            raise bad("Invalid title")
        if body.gross is None:
            raise bad("Invalid gross")
        net = max(0.0, round(body.gross - body.tax - body.pension - body.insurance - body.other, 2))
        s = {"title": body.title, "pay_date": body.pay_date, "category": body.category, "gross": body.gross, "allowances": body.allowances,
             "tax": body.tax, "pension": body.pension, "insurance": body.insurance, "other": body.other, "net": net}
    s["notes"] = body.notes[:500]
    return s


@app.post("/api/payslips", tags=["payslips"])
def add_payslip(body: PayslipIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = Payslip(user_id=user.id, **_slip_fields(body, user, db))
    db.add(p)
    db.commit()
    return p.dict()


@app.put("/api/payslips/{id_}", tags=["payslips"])
def edit_payslip(id_: int, body: PayslipIn, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _owned(db, Payslip, id_, user)
    if not p:
        raise bad("Not found", 404)
    for k, v in _slip_fields(body, user, db).items():
        setattr(p, k, v)
    db.commit()
    return p.dict()


def _csv_cell(v) -> str:
    s = "" if v is None else str(v)
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s   # block spreadsheet formula injection


@app.get("/api/payslips/export.csv", tags=["payslips"])
def export_csv(user: User = Depends(current_user), db: Session = Depends(get_db)):
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\r\n")
    w.writerow(["Date", "Title", "Category", "Gross", "Allowances", "Tax", "Pension", "Insurance", "Other deductions", "Net", "Notes"])
    for p in db.scalars(select(Payslip).where(Payslip.user_id == user.id).order_by(Payslip.pay_date.desc(), Payslip.id.desc())):
        w.writerow([_csv_cell(x) for x in (p.pay_date, p.title, p.category, p.gross, p.allowances, p.tax, p.pension, p.insurance, p.other, p.net, p.notes)])
    return Response(out.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": 'attachment; filename="payslips.csv"'})


@app.get("/print/{id_}", response_class=HTMLResponse, tags=["payslips"])
def print_slip(id_: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    p = _owned(db, Payslip, id_, user)
    if not p:
        raise bad("Not found", 404)
    cur = {"INR": "₹", "USD": "$", "EUR": "€", "GBP": "£"}[svc.get_settings(db, user.id)["currency"]]
    e = lambda v: html.escape(str(v if v is not None else ""), quote=True)  # noqa: E731
    m = lambda n: f"{cur}{n:,.2f}"  # noqa: E731
    row = lambda a, b, cls="": f'<tr class="{cls}"><td>{a}</td><td class="r">{b}</td></tr>'  # noqa: E731
    page = f"""<!doctype html><meta charset=utf-8><title>Pay slip – {e(p.title)}</title>
<style>body{{font:15px system-ui,sans-serif;max-width:640px;margin:30px auto;padding:0 20px;color:#111}}h1{{margin:0}}table{{width:100%;border-collapse:collapse;margin:14px 0}}td{{padding:8px;border-bottom:1px solid #ddd}}.r{{text-align:right}}.t td{{font-weight:700;border-top:2px solid #111}}.m{{color:#666}}button{{padding:8px 16px;margin-top:10px}}@media print{{button{{display:none}}}}</style>
<h1>Pay Slip</h1><div class=m>{e(user.name)} · {e(p.title)} · {e(p.pay_date)} · {e(p.category.replace('_', ' '))}</div>
<table><tr><td colspan=2><b>Earnings</b></td></tr>{row('Gross pay', m(p.gross))}{row('&nbsp;&nbsp;of which allowances', m(p.allowances))}
<tr><td colspan=2><b>Deductions</b></td></tr>{row('Income tax', m(p.tax))}{row('Pension / PF', m(p.pension))}{row('Insurance', m(p.insurance))}{row('Other', m(p.other))}{row('Total deductions', m(p.tax + p.pension + p.insurance + p.other))}{row('Net pay', m(p.net), 't')}</table>
{f'<p class=m>{e(p.notes)}</p>' if p.notes else ''}<button onclick="print()">Print / Save as PDF</button>"""
    return HTMLResponse(page, headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; frame-ancestors 'none'"})


# ---------- family ----------
@app.post("/api/family/create", tags=["family"])
def family_create(body: FamilyCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.family_id:
        raise bad("You are already in a family")
    for _ in range(6):
        fam = Family(name=body.name, invite_code=svc.invite_code())
        db.add(fam)
        try:
            db.flush()
            break
        except IntegrityError:
            db.rollback()
    user.family_id, user.is_family_admin = fam.id, 1
    db.commit()
    return {"family": svc.family_view(db, user)}


@app.post("/api/family/join", tags=["family"])
def family_join(body: FamilyJoin, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if limited(ip_of(request), "join", 15, 3600):
        raise bad("Too many attempts", 429)
    if user.family_id:
        raise bad("You are already in a family")
    fam = db.scalar(select(Family).where(Family.invite_code == body.code.strip().upper()))
    if not fam:
        raise bad("Invite code not found")
    user.family_id, user.is_family_admin = fam.id, 0
    db.commit()
    return {"family": svc.family_view(db, user)}


@app.post("/api/family/leave", tags=["family"])
def family_leave(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if not user.family_id:
        raise bad("Not in a family")
    fid, was_admin = user.family_id, user.is_family_admin
    user.family_id, user.is_family_admin = None, 0
    db.flush()
    rest = db.scalars(select(User).where(User.family_id == fid).order_by(User.id)).all()
    if not rest:
        db.delete(db.get(Family, fid))
    elif was_admin:
        rest[0].is_family_admin = 1
    db.commit()
    return {"family": None}


# ---------- frontend (plain HTML/JS/CSS) ----------
app.mount("/", StaticFiles(directory=PUBLIC, html=True), name="frontend")
