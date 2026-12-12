"""Astra LLM Ops: one-person console for the self-hosted model server, plus the gateway apps call.

  * Console (/, /api/*): sign in with OPS_EMAIL + password (hash in OPS_PASSWORD_HASH). Metrics of the
    model server, installed models (pull / load / unload / delete / default), a weekly schedule of which
    model runs when, API accounts (key, limits, prices, usage, cost, rotate, reset), recent requests.
  * Gateway (/v1/*): OpenAI-compatible. Apps send `Authorization: Bearer <account key>`. The gateway
    checks the account, picks the model ("default" = the scheduled one), forwards to the model server's
    agent and records tokens, latency and cost per account.

The model server runs Ollama behind a small agent (llm-ops/agent) that needs AGENT_TOKEN; its URL and
token are set here (env UPSTREAM_URL / UPSTREAM_TOKEN, or the Settings tab).
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("llmops")

IST = timezone(timedelta(hours=5, minutes=30))
DB_PATH = os.getenv("OPS_DB", str(Path(__file__).resolve().parent.parent / "data" / "ops.db"))
WEB = Path(__file__).resolve().parent / "web"
OPS_EMAIL = os.getenv("OPS_EMAIL", "").strip().lower()
OPS_PASSWORD_HASH = os.getenv("OPS_PASSWORD_HASH", "")
OPS_SECRET = os.getenv("OPS_SECRET", "")
COOKIE = "ops_session"
SESSION_TTL = int(os.getenv("OPS_SESSION_TTL", str(12 * 3600)))
SECURE_COOKIE = os.getenv("OPS_COOKIE_SECURE", "true").lower() in ("1", "true", "yes", "on")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
UPSTREAM_TIMEOUT = float(os.getenv("UPSTREAM_TIMEOUT", "300"))

if len(OPS_SECRET) < 32:
    raise RuntimeError("Set OPS_SECRET to a random value of at least 32 characters.")
_KEY = hashlib.sha256(("enc:" + OPS_SECRET).encode()).digest()
_SIGN = hashlib.sha256(("sign:" + OPS_SECRET).encode()).digest()


# ------------------------------------------------------------------ crypto helpers
def enc(value: str) -> str:
    nonce = os.urandom(12)
    return base64.b64encode(nonce + AESGCM(_KEY).encrypt(nonce, value.encode(), None)).decode()


def dec(value: str | None) -> str:
    if not value:
        return ""
    raw = base64.b64decode(value)
    return AESGCM(_KEY).decrypt(raw[:12], raw[12:], None).decode()


def hash_password(password: str, iterations: int = 310_000) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, it, salt, want = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(it))
    return hmac.compare_digest(dk.hex(), want)


def key_hash(key: str) -> str:
    return hmac.new(_SIGN, key.encode(), hashlib.sha256).hexdigest()


def new_api_key() -> str:
    return "sk-astra-" + secrets.token_urlsafe(32)


def sign(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    mac = hmac.new(_SIGN, body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{mac}"


def unsign(token: str) -> dict | None:
    try:
        body, mac = token.rsplit(".", 1)
    except ValueError:
        return None
    if not hmac.compare_digest(hmac.new(_SIGN, body.encode(), hashlib.sha256).hexdigest(), mac):
        return None
    data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    return data if data.get("exp", 0) > time.time() else None


# ------------------------------------------------------------------ storage
SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
  key_enc TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE, key_prefix TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1, models TEXT NOT NULL DEFAULT '[]',
  monthly_token_limit INTEGER NOT NULL DEFAULT 0, rpm_limit INTEGER NOT NULL DEFAULT 0,
  price_in REAL NOT NULL DEFAULT 0, price_out REAL NOT NULL DEFAULT 0,
  usage_reset_at TEXT, key_rotated_at TEXT, created_at TEXT NOT NULL, last_used_at TEXT);
CREATE TABLE IF NOT EXISTS usage (
  id INTEGER PRIMARY KEY AUTOINCREMENT, account_id TEXT NOT NULL, at TEXT NOT NULL, model TEXT NOT NULL,
  prompt_tokens INTEGER NOT NULL DEFAULT 0, completion_tokens INTEGER NOT NULL DEFAULT 0,
  latency_ms INTEGER NOT NULL DEFAULT 0, status INTEGER NOT NULL, error TEXT, stream INTEGER NOT NULL DEFAULT 0,
  cost REAL NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS usage_at ON usage(at);
CREATE INDEX IF NOT EXISTS usage_acct ON usage(account_id, at);
CREATE TABLE IF NOT EXISTS schedule (
  id INTEGER PRIMARY KEY AUTOINCREMENT, model TEXT NOT NULL, days TEXT NOT NULL, start TEXT NOT NULL,
  end TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS login_fails (ip TEXT NOT NULL, at REAL NOT NULL);
"""


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH, timeout=10, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def init_db() -> None:
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    with closing(db()) as con, con:
        con.executescript(SCHEMA)
        con.execute("PRAGMA journal_mode=WAL")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def event(action: str, detail: str = "") -> None:
    with closing(db()) as con, con:
        con.execute("INSERT INTO events(at, action, detail) VALUES (?,?,?)", (now_iso(), action, detail[:500]))


def get_setting(key: str, default: str = "") -> str:
    with closing(db()) as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with closing(db()) as con, con:
        con.execute("INSERT INTO settings(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value))


def upstream() -> tuple[str, str]:
    url = get_setting("upstream_url") or os.getenv("UPSTREAM_URL", "")
    tok = dec(get_setting("upstream_token_enc")) if get_setting("upstream_token_enc") else os.getenv("UPSTREAM_TOKEN", "")
    return url.rstrip("/"), tok


def default_prices() -> tuple[float, float]:
    return float(get_setting("price_in", "0.10")), float(get_setting("price_out", "0.40"))


# ------------------------------------------------------------------ upstream (agent on the model server)
class UpstreamError(Exception):
    pass


def agent(method: str, path: str, timeout: float = 20, **kw) -> httpx.Response:
    url, tok = upstream()
    if not url:
        raise UpstreamError("The model server is not set: add its agent URL and token in Settings.")
    try:
        r = httpx.request(method, f"{url}{path}", headers={"Authorization": f"Bearer {tok}"}, timeout=timeout, **kw)
    except httpx.HTTPError as e:
        raise UpstreamError(f"Model server unreachable ({type(e).__name__})") from e
    if r.status_code == 401:
        raise UpstreamError("The model server refused the agent token.")
    return r


def agent_json(method: str, path: str, timeout: float = 20, **kw) -> dict:
    r = agent(method, path, timeout, **kw)
    if r.status_code >= 400:
        raise UpstreamError(f"Model server: HTTP {r.status_code} {r.text[:200]}")
    return r.json() if r.content else {}


# ------------------------------------------------------------------ schedule
def scheduled_model(at: datetime | None = None) -> tuple[str | None, dict | None]:
    """The model the schedule wants now (IST), or the default model. (model, rule)."""
    t = (at or datetime.now(timezone.utc)).astimezone(IST)
    day, hm = DAYS[t.weekday()], t.strftime("%H:%M")
    with closing(db()) as con:
        rules = con.execute("SELECT * FROM schedule WHERE enabled=1 ORDER BY id").fetchall()
    for r in rules:
        days = r["days"].split(",")
        s, e = r["start"], r["end"]
        inside = (s <= hm < e) if s < e else (hm >= s or hm < e)   # overnight windows, e.g. 22:00-06:00
        # an overnight window that started yesterday still belongs to yesterday's day list
        prev_day = DAYS[(t.weekday() - 1) % 7]
        if inside and (day in days or (s >= e and hm < e and prev_day in days)):
            return r["model"], dict(r)
    return (get_setting("default_model") or None), None


_sched_state = {"last_run": None, "last_action": "", "wanted": None, "error": ""}


def scheduler_tick() -> None:
    wanted, rule = scheduled_model()
    _sched_state.update(last_run=now_iso(), wanted=wanted, error="")
    if not wanted or get_setting("schedule_enforce", "on") != "on":
        return
    try:
        running = [m["name"] for m in agent_json("GET", "/ollama/api/ps").get("models", [])]
        if wanted not in running:
            agent_json("POST", "/ollama/api/generate", timeout=600, json={"model": wanted, "keep_alive": -1})
            _sched_state["last_action"] = f"loaded {wanted}"
            event("schedule.load", f"{wanted}" + (f" (rule {rule['id']})" if rule else " (default)"))
        if get_setting("schedule_exclusive", "on") == "on":
            for m in running:
                if m != wanted:
                    agent_json("POST", "/ollama/api/generate", json={"model": m, "keep_alive": 0})
                    event("schedule.unload", m)
                    _sched_state["last_action"] = f"unloaded {m}"
    except UpstreamError as e:
        _sched_state["error"] = str(e)


def scheduler_loop(stop: threading.Event) -> None:
    while not stop.wait(60):
        try:
            scheduler_tick()
        except Exception as e:  # never let the loop die
            log.exception("scheduler: %s", e)
            _sched_state["error"] = str(e)


# ------------------------------------------------------------------ app
@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if not (OPS_EMAIL and OPS_PASSWORD_HASH):
        log.error("OPS_EMAIL and OPS_PASSWORD_HASH must be set; nobody can sign in.")
    stop = threading.Event()
    t = threading.Thread(target=scheduler_loop, args=(stop,), daemon=True)
    t.start()
    yield
    stop.set()


app = FastAPI(title="Astra LLM Ops", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers.update({
        "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                                   "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'",
        "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
    })
    return resp


def client_ip(request: Request) -> str:
    """The visitor's address. Behind Caddy on the same host (reached via loopback or the docker bridge), the
    proxy appends the real client address as the LAST X-Forwarded-For entry; earlier entries are whatever the
    client sent and must not be trusted."""
    peer = request.client.host if request.client else ""
    if peer.startswith(("127.", "172.", "::1")):
        hops = [h.strip() for h in request.headers.get("x-forwarded-for", "").split(",") if h.strip()]
        return hops[-1] if hops else peer
    return peer


def require_login(request: Request) -> dict:
    s = unsign(request.cookies.get(COOKIE, ""))
    if not s or s.get("e") != OPS_EMAIL:
        raise HTTPException(401, "Please sign in")
    if request.method not in ("GET", "HEAD") and request.headers.get("x-ops") != "1":
        raise HTTPException(403, "Missing X-Ops header")
    return s


# ------------------------------------------------------------------ auth
class LoginIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


FAILS_WINDOW, FAILS_MAX = 900, 8
FAILS_MAX_ALL = 40   # all addresses together: there is one account, so slow down any distributed guessing too


@app.post("/api/login")
def login(body: LoginIn, request: Request, response: Response):
    ip = client_ip(request)
    with closing(db()) as con, con:
        con.execute("DELETE FROM login_fails WHERE at < ?", (time.time() - FAILS_WINDOW,))
        fails = con.execute("SELECT COUNT(*) FROM login_fails WHERE ip=?", (ip,)).fetchone()[0]
        fails_all = con.execute("SELECT COUNT(*) FROM login_fails").fetchone()[0]
    if fails >= FAILS_MAX or fails_all >= FAILS_MAX_ALL:
        raise HTTPException(429, "Too many attempts. Wait 15 minutes.")
    ok = bool(OPS_EMAIL) and hmac.compare_digest(body.email.strip().lower(), OPS_EMAIL) \
        and verify_password(body.password, OPS_PASSWORD_HASH)
    if not ok:
        with closing(db()) as con, con:
            con.execute("INSERT INTO login_fails(ip, at) VALUES (?,?)", (ip, time.time()))
        event("auth.fail", ip)
        raise HTTPException(401, "Wrong email or password")
    response.set_cookie(COOKIE, sign({"e": OPS_EMAIL, "exp": time.time() + SESSION_TTL}), max_age=SESSION_TTL,
                        httponly=True, secure=SECURE_COOKIE, samesite="strict", path="/")
    event("auth.login", ip)
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@app.get("/api/me")
def me(s: dict = Depends(require_login)):
    return {"email": s["e"]}


# ------------------------------------------------------------------ overview & metrics
def _usage_rows(since: str, account_id: str | None = None):
    q = "SELECT * FROM usage WHERE at >= ?" + (" AND account_id = ?" if account_id else "")
    with closing(db()) as con:
        return con.execute(q, (since, account_id) if account_id else (since,)).fetchall()


@app.get("/api/overview")
def overview(_: dict = Depends(require_login)):
    server, err = None, None
    try:
        server = agent_json("GET", "/metrics", timeout=8)
    except UpstreamError as e:
        err = str(e)
    now = datetime.now(timezone.utc)
    rows = _usage_rows((now - timedelta(hours=24)).isoformat(timespec="seconds"))
    hours = {}
    for i in range(24):
        h = (now - timedelta(hours=23 - i)).astimezone(IST).strftime("%H:00")
        hours[h] = {"hour": h, "requests": 0, "tokens": 0, "errors": 0}
    for r in rows:
        h = datetime.fromisoformat(r["at"]).astimezone(IST).strftime("%H:00")
        if h in hours:
            hours[h]["requests"] += 1
            hours[h]["tokens"] += r["prompt_tokens"] + r["completion_tokens"]
            hours[h]["errors"] += r["status"] >= 400
    ok = [r for r in rows if r["status"] < 400]
    lat = sorted(r["latency_ms"] for r in ok)
    wanted, rule = scheduled_model()
    return {
        "server": server, "server_error": err, "upstream_url": upstream()[0],
        "last_24h": {
            "requests": len(rows), "errors": len(rows) - len(ok),
            "prompt_tokens": sum(r["prompt_tokens"] for r in rows), "completion_tokens": sum(r["completion_tokens"] for r in rows),
            "cost": round(sum(r["cost"] for r in rows), 4),
            "p50_ms": lat[len(lat) // 2] if lat else None, "p95_ms": lat[int(len(lat) * 0.95)] if lat else None,
        },
        "hourly": list(hours.values()),
        "schedule": {"wanted": wanted, "rule": rule, **_sched_state},
    }


# ------------------------------------------------------------------ models
_pulls: dict[str, dict] = {}


def _pull(name: str) -> None:
    _pulls[name] = {"status": "starting", "completed": 0, "total": 0, "error": ""}
    url, tok = upstream()
    try:
        with httpx.stream("POST", f"{url}/ollama/api/pull", json={"model": name, "stream": True},
                          headers={"Authorization": f"Bearer {tok}"}, timeout=httpx.Timeout(30, read=3600)) as r:
            if r.status_code >= 400:
                raise UpstreamError(f"HTTP {r.status_code}")
            for line in r.iter_lines():
                if not line:
                    continue
                d = json.loads(line)
                if d.get("error"):
                    raise UpstreamError(d["error"])
                _pulls[name].update(status=d.get("status", ""), completed=d.get("completed", _pulls[name]["completed"]),
                                    total=d.get("total", _pulls[name]["total"]))
        _pulls[name]["status"] = "success"
        event("model.pulled", name)
    except Exception as e:
        _pulls[name].update(status="failed", error=str(e)[:300])
        event("model.pull_failed", f"{name}: {e}")


@app.get("/api/models")
def models(_: dict = Depends(require_login)):
    try:
        tags = agent_json("GET", "/ollama/api/tags").get("models", [])
        ps = agent_json("GET", "/ollama/api/ps").get("models", [])
        err = None
    except UpstreamError as e:
        tags, ps, err = [], [], str(e)
    running = {m["name"]: m for m in ps}
    wanted, _ = scheduled_model()
    return {
        "error": err, "default": get_setting("default_model") or None, "scheduled": wanted,
        "installed": [{"name": m["name"], "size": m.get("size"), "modified_at": m.get("modified_at"),
                       "family": (m.get("details") or {}).get("family"),
                       "parameters": (m.get("details") or {}).get("parameter_size"),
                       "quantization": (m.get("details") or {}).get("quantization_level"),
                       "running": m["name"] in running,
                       "vram": (running.get(m["name"]) or {}).get("size_vram"),
                       "expires_at": (running.get(m["name"]) or {}).get("expires_at")} for m in tags],
        "pulls": _pulls,
    }


class NameIn(BaseModel):
    name: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._:/-]+$")


@app.post("/api/models/pull")
def pull(body: NameIn, _: dict = Depends(require_login)):
    if (_pulls.get(body.name) or {}).get("status") not in (None, "success", "failed"):
        raise HTTPException(409, "Already downloading")
    upstream_url, _tok = upstream()
    if not upstream_url:
        raise HTTPException(400, "Set the model server in Settings first")
    threading.Thread(target=_pull, args=(body.name,), daemon=True).start()
    event("model.pull", body.name)
    return {"ok": True}


def _upstream_call(fn):
    try:
        return fn()
    except UpstreamError as e:
        raise HTTPException(502, str(e))


@app.post("/api/models/load")
def load(body: NameIn, _: dict = Depends(require_login)):
    _upstream_call(lambda: agent_json("POST", "/ollama/api/generate", timeout=600, json={"model": body.name, "keep_alive": -1}))
    event("model.load", body.name)
    return {"ok": True}


@app.post("/api/models/unload")
def unload(body: NameIn, _: dict = Depends(require_login)):
    _upstream_call(lambda: agent_json("POST", "/ollama/api/generate", json={"model": body.name, "keep_alive": 0}))
    event("model.unload", body.name)
    return {"ok": True}


@app.post("/api/models/delete")
def delete_model(body: NameIn, _: dict = Depends(require_login)):
    _upstream_call(lambda: agent_json("DELETE", "/ollama/api/delete", json={"model": body.name}))
    if get_setting("default_model") == body.name:
        set_setting("default_model", "")
    event("model.delete", body.name)
    return {"ok": True}


@app.post("/api/models/default")
def set_default(body: NameIn, _: dict = Depends(require_login)):
    set_setting("default_model", body.name)
    event("model.default", body.name)
    return {"ok": True}


class TryIn(BaseModel):
    model: str = Field(max_length=200)
    prompt: str = Field(max_length=4000)


@app.post("/api/models/try")
def try_model(body: TryIn, _: dict = Depends(require_login)):
    t0 = time.monotonic()
    out = _upstream_call(lambda: agent_json("POST", "/v1/chat/completions", timeout=UPSTREAM_TIMEOUT, json={
        "model": body.model, "messages": [{"role": "user", "content": body.prompt}], "max_tokens": 400}))
    msg = ((out.get("choices") or [{}])[0].get("message") or {}).get("content", "")
    return {"reply": msg, "usage": out.get("usage"), "ms": round((time.monotonic() - t0) * 1000)}


# ------------------------------------------------------------------ schedule API
class RuleIn(BaseModel):
    model: str = Field(min_length=1, max_length=200)
    days: list[str]
    start: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    end: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    enabled: bool = True
    note: str = Field("", max_length=200)


@app.get("/api/schedule")
def schedule(_: dict = Depends(require_login)):
    with closing(db()) as con:
        rules = [dict(r) for r in con.execute("SELECT * FROM schedule ORDER BY id")]
    wanted, rule = scheduled_model()
    return {"rules": rules, "wanted": wanted, "rule": rule, "enforce": get_setting("schedule_enforce", "on"),
            "exclusive": get_setting("schedule_exclusive", "on"), "state": _sched_state,
            "now_ist": datetime.now(IST).strftime("%a %H:%M")}


def _check_rule(body: RuleIn) -> str:
    days = [d for d in body.days if d in DAYS]
    if not days:
        raise HTTPException(400, "Pick at least one day")
    if body.start == body.end:
        raise HTTPException(400, "Start and end must differ")
    return ",".join(days)


@app.post("/api/schedule")
def add_rule(body: RuleIn, _: dict = Depends(require_login)):
    days = _check_rule(body)
    with closing(db()) as con, con:
        con.execute("INSERT INTO schedule(model, days, start, end, enabled, note) VALUES (?,?,?,?,?,?)",
                    (body.model, days, body.start, body.end, int(body.enabled), body.note))
    event("schedule.add", f"{body.model} {days} {body.start}-{body.end}")
    threading.Thread(target=scheduler_tick, daemon=True).start()
    return {"ok": True}


@app.put("/api/schedule/{rid}")
def edit_rule(rid: int, body: RuleIn, _: dict = Depends(require_login)):
    days = _check_rule(body)
    with closing(db()) as con, con:
        con.execute("UPDATE schedule SET model=?, days=?, start=?, end=?, enabled=?, note=? WHERE id=?",
                    (body.model, days, body.start, body.end, int(body.enabled), body.note, rid))
    event("schedule.edit", str(rid))
    threading.Thread(target=scheduler_tick, daemon=True).start()
    return {"ok": True}


@app.delete("/api/schedule/{rid}")
def del_rule(rid: int, _: dict = Depends(require_login)):
    with closing(db()) as con, con:
        con.execute("DELETE FROM schedule WHERE id=?", (rid,))
    event("schedule.delete", str(rid))
    return {"ok": True}


class ScheduleOpts(BaseModel):
    enforce: bool
    exclusive: bool


@app.put("/api/schedule-options")
def schedule_opts(body: ScheduleOpts, _: dict = Depends(require_login)):
    set_setting("schedule_enforce", "on" if body.enforce else "off")
    set_setting("schedule_exclusive", "on" if body.exclusive else "off")
    return {"ok": True}


# ------------------------------------------------------------------ accounts
class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    note: str = Field("", max_length=300)
    models: list[str] = Field(default_factory=list)
    monthly_token_limit: int = Field(0, ge=0)
    rpm_limit: int = Field(0, ge=0)
    price_in: float | None = Field(None, ge=0)
    price_out: float | None = Field(None, ge=0)
    active: bool = True


def _month_start() -> str:
    t = datetime.now(IST)
    return t.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc).isoformat(timespec="seconds")


def _account_out(a: sqlite3.Row) -> dict:
    since_month = max(_month_start(), a["usage_reset_at"] or "")
    month = _usage_rows(since_month, a["id"])
    total = _usage_rows(a["usage_reset_at"] or "0", a["id"])

    def agg(rows):
        return {"requests": len(rows), "prompt_tokens": sum(r["prompt_tokens"] for r in rows),
                "completion_tokens": sum(r["completion_tokens"] for r in rows),
                "tokens": sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows),
                "cost": round(sum(r["cost"] for r in rows), 4), "errors": sum(r["status"] >= 400 for r in rows)}
    return {"id": a["id"], "name": a["name"], "note": a["note"], "key_prefix": a["key_prefix"], "active": bool(a["active"]),
            "models": json.loads(a["models"]), "monthly_token_limit": a["monthly_token_limit"], "rpm_limit": a["rpm_limit"],
            "price_in": a["price_in"], "price_out": a["price_out"], "created_at": a["created_at"],
            "last_used_at": a["last_used_at"], "usage_reset_at": a["usage_reset_at"], "key_rotated_at": a["key_rotated_at"],
            "month": agg(month), "since_reset": agg(total)}


def _get_account(aid: str) -> sqlite3.Row:
    with closing(db()) as con:
        a = con.execute("SELECT * FROM accounts WHERE id=?", (aid,)).fetchone()
    if not a:
        raise HTTPException(404, "Account not found")
    return a


@app.get("/api/accounts")
def accounts(_: dict = Depends(require_login)):
    with closing(db()) as con:
        rows = con.execute("SELECT * FROM accounts ORDER BY created_at").fetchall()
    pin, pout = default_prices()
    return {"accounts": [_account_out(a) for a in rows], "default_price_in": pin, "default_price_out": pout}


@app.post("/api/accounts")
def add_account(body: AccountIn, _: dict = Depends(require_login)):
    key = new_api_key()
    aid = secrets.token_hex(6)
    pin, pout = default_prices()
    with closing(db()) as con, con:
        con.execute("""INSERT INTO accounts(id, name, note, key_enc, key_hash, key_prefix, active, models,
                       monthly_token_limit, rpm_limit, price_in, price_out, created_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (aid, body.name, body.note, enc(key), key_hash(key), key[:14], int(body.active), json.dumps(body.models),
                     body.monthly_token_limit, body.rpm_limit, body.price_in if body.price_in is not None else pin,
                     body.price_out if body.price_out is not None else pout, now_iso()))
    event("account.add", body.name)
    return {"id": aid, "key": key}


@app.patch("/api/accounts/{aid}")
def edit_account(aid: str, body: AccountIn, _: dict = Depends(require_login)):
    a = _get_account(aid)
    with closing(db()) as con, con:
        con.execute("""UPDATE accounts SET name=?, note=?, active=?, models=?, monthly_token_limit=?, rpm_limit=?,
                       price_in=?, price_out=? WHERE id=?""",
                    (body.name, body.note, int(body.active), json.dumps(body.models), body.monthly_token_limit, body.rpm_limit,
                     body.price_in if body.price_in is not None else a["price_in"],
                     body.price_out if body.price_out is not None else a["price_out"], aid))
    event("account.edit", body.name)
    return _account_out(_get_account(aid))


@app.get("/api/accounts/{aid}/key")
def reveal_key(aid: str, _: dict = Depends(require_login)):
    a = _get_account(aid)
    event("account.key_revealed", a["name"])
    return {"key": dec(a["key_enc"])}


@app.post("/api/accounts/{aid}/rotate")
def rotate(aid: str, _: dict = Depends(require_login)):
    a = _get_account(aid)
    key = new_api_key()
    with closing(db()) as con, con:
        con.execute("UPDATE accounts SET key_enc=?, key_hash=?, key_prefix=?, key_rotated_at=? WHERE id=?",
                    (enc(key), key_hash(key), key[:14], now_iso(), aid))
    event("account.key_rotated", a["name"])
    return {"key": key}


@app.post("/api/accounts/{aid}/reset-usage")
def reset_usage(aid: str, _: dict = Depends(require_login)):
    a = _get_account(aid)
    with closing(db()) as con, con:
        con.execute("UPDATE accounts SET usage_reset_at=? WHERE id=?", (now_iso(), aid))
    event("account.usage_reset", a["name"])
    return _account_out(_get_account(aid))


@app.delete("/api/accounts/{aid}")
def delete_account(aid: str, _: dict = Depends(require_login)):
    a = _get_account(aid)
    with closing(db()) as con, con:
        con.execute("DELETE FROM accounts WHERE id=?", (aid,))
    event("account.delete", a["name"])
    return {"ok": True}


# ------------------------------------------------------------------ requests, events, settings
@app.get("/api/requests")
def requests_log(limit: int = 200, _: dict = Depends(require_login)):
    with closing(db()) as con:
        rows = con.execute("""SELECT u.*, a.name AS account FROM usage u LEFT JOIN accounts a ON a.id = u.account_id
                              ORDER BY u.id DESC LIMIT ?""", (min(limit, 1000),)).fetchall()
        evs = con.execute("SELECT * FROM events ORDER BY id DESC LIMIT 100").fetchall()
    return {"requests": [dict(r) for r in rows], "events": [dict(e) for e in evs]}


class SettingsIn(BaseModel):
    upstream_url: str | None = Field(None, max_length=300)
    upstream_token: str | None = Field(None, max_length=300)
    price_in: float | None = Field(None, ge=0)
    price_out: float | None = Field(None, ge=0)
    server_cost_month: float | None = Field(None, ge=0)


@app.get("/api/settings")
def get_settings(_: dict = Depends(require_login)):
    url, tok = upstream()
    pin, pout = default_prices()
    return {"upstream_url": url, "upstream_token_set": bool(tok), "upstream_token_hint": ("…" + tok[-4:]) if tok else "",
            "price_in": pin, "price_out": pout, "server_cost_month": float(get_setting("server_cost_month", "0"))}


@app.put("/api/settings")
def put_settings(body: SettingsIn, _: dict = Depends(require_login)):
    if body.upstream_url is not None:
        u = body.upstream_url.strip().rstrip("/")
        if u and not (u.startswith("https://") or u.startswith(("http://127.", "http://localhost", "http://[::1]"))):
            raise HTTPException(400, "The model server URL must use https:// (the agent token travels with every request)")
        set_setting("upstream_url", u)
    if body.upstream_token:
        set_setting("upstream_token_enc", enc(body.upstream_token.strip()))
    for k in ("price_in", "price_out", "server_cost_month"):
        v = getattr(body, k)
        if v is not None:
            set_setting(k, str(v))
    event("settings.changed", ", ".join(k for k, v in body.model_dump().items() if v not in (None, "")))
    return get_settings(_)


# ------------------------------------------------------------------ gateway (/v1, OpenAI-compatible)
_rpm: dict[str, list[float]] = {}
_rpm_lock = threading.Lock()
_reserved: dict[str, int] = {}      # tokens promised to requests still running, per account
_inflight: dict[str, int] = {}
MAX_TOKENS_CAP = int(os.getenv("GATEWAY_MAX_TOKENS", "4096"))
MAX_CONCURRENT = int(os.getenv("GATEWAY_MAX_CONCURRENT", "8"))


def _estimate_prompt(body: dict) -> int:
    return max(1, len(json.dumps(body.get("messages", []), ensure_ascii=False)) // 3)


def _release(aid: str, reserved: int) -> None:
    with _rpm_lock:
        _reserved[aid] = max(0, _reserved.get(aid, 0) - reserved)
        _inflight[aid] = max(0, _inflight.get(aid, 0) - 1)


def _gateway_account(request: Request) -> sqlite3.Row:
    auth = request.headers.get("authorization", "")
    key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not key:
        raise HTTPException(401, "Missing API key (Authorization: Bearer ...)")
    with closing(db()) as con:
        a = con.execute("SELECT * FROM accounts WHERE key_hash=?", (key_hash(key),)).fetchone()
    if not a or not a["active"]:
        raise HTTPException(401, "Invalid or disabled API key")
    return a


def _err(status: int, msg: str, kind: str = "invalid_request_error") -> JSONResponse:
    return JSONResponse({"error": {"message": msg, "type": kind}}, status_code=status)


def _record(a, model: str, pt: int, ct: int, ms: int, status: int, error: str | None, stream: bool) -> None:
    cost = (pt * a["price_in"] + ct * a["price_out"]) / 1_000_000
    with closing(db()) as con, con:
        con.execute("""INSERT INTO usage(account_id, at, model, prompt_tokens, completion_tokens, latency_ms, status, error,
                       stream, cost) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (a["id"], now_iso(), model, pt, ct, ms, status, (error or "")[:300] or None, int(stream), cost))
        con.execute("UPDATE accounts SET last_used_at=? WHERE id=?", (now_iso(), a["id"]))


@app.get("/v1/models")
def v1_models(request: Request):
    a = _gateway_account(request)
    allowed = json.loads(a["models"])
    try:
        names = [m["name"] for m in agent_json("GET", "/ollama/api/tags").get("models", [])]
    except UpstreamError as e:
        return _err(502, str(e), "upstream_error")
    names = [n for n in names if not allowed or n in allowed]
    return {"object": "list", "data": [{"id": n, "object": "model", "owned_by": "astra"} for n in ["default"] + names]}


@app.post("/v1/chat/completions")
async def v1_chat(request: Request):
    a = _gateway_account(request)
    try:
        body = await request.json()
    except ValueError:
        return _err(400, "Body must be JSON")
    if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
        return _err(400, "messages is required")
    model = str(body.get("model") or "default")
    if model in ("default", "astra", "auto"):
        model = scheduled_model()[0] or ""
        if not model:
            return _err(503, "No model is scheduled or set as default. Choose one in the console.", "upstream_error")
    allowed = json.loads(a["models"])
    if allowed and model not in allowed:
        return _err(403, f"This key may not use {model}", "permission_error")
    try:
        want_out = int(body.get("max_completion_tokens") or body.get("max_tokens") or MAX_TOKENS_CAP)
    except (TypeError, ValueError):
        return _err(400, "max_tokens must be a number")
    want_out = max(1, min(want_out, MAX_TOKENS_CAP))
    prompt_est = _estimate_prompt(body)
    used = 0
    if a["monthly_token_limit"]:
        rows = _usage_rows(max(_month_start(), a["usage_reset_at"] or ""), a["id"])
        used = sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows)
    with _rpm_lock:   # check and reserve in one step, so parallel requests cannot all pass the same check
        if a["monthly_token_limit"]:
            left = a["monthly_token_limit"] - used - _reserved.get(a["id"], 0) - prompt_est
            if left <= 0:
                return _err(429, "Monthly token limit reached for this key", "rate_limit_error")
            want_out = min(want_out, left)      # never let one answer run past the budget
        if _inflight.get(a["id"], 0) >= MAX_CONCURRENT:
            return _err(429, "Too many requests at once for this key", "rate_limit_error")
        if a["rpm_limit"]:
            now = time.monotonic()
            recent = [t for t in _rpm.get(a["id"], []) if now - t < 60]
            if len(recent) >= a["rpm_limit"]:
                return _err(429, "Too many requests per minute for this key", "rate_limit_error")
            _rpm[a["id"]] = recent + [now]
        reserved = prompt_est + want_out
        _reserved[a["id"]] = _reserved.get(a["id"], 0) + reserved
        _inflight[a["id"]] = _inflight.get(a["id"], 0) + 1
    body.pop("max_completion_tokens", None)
    body["max_tokens"] = want_out
    body["model"] = model
    stream = bool(body.get("stream"))
    if stream:
        body["stream_options"] = {"include_usage": True}
    url, tok = upstream()
    if not url:
        _release(a["id"], reserved)
        return _err(503, "The model server is not configured", "upstream_error")
    t0 = time.monotonic()
    client = httpx.AsyncClient(timeout=httpx.Timeout(30, read=UPSTREAM_TIMEOUT))
    try:
        req = client.build_request("POST", f"{url}/v1/chat/completions", json=body, headers={"Authorization": f"Bearer {tok}"})
        r = await client.send(req, stream=stream)
    except httpx.HTTPError as e:
        await client.aclose()
        _release(a["id"], reserved)
        _record(a, model, 0, 0, round((time.monotonic() - t0) * 1000), 502, type(e).__name__, stream)
        return _err(502, "Model server unreachable", "upstream_error")
    if not stream:
        await client.aclose()
        _release(a["id"], reserved)
        ms = round((time.monotonic() - t0) * 1000)
        try:
            out = r.json()
        except ValueError:
            out = {"error": {"message": r.text[:300]}}
        u = out.get("usage") or {}
        _record(a, model, int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0), ms, r.status_code,
                None if r.status_code < 400 else json.dumps(out.get("error"))[:300], False)
        return JSONResponse(out, status_code=r.status_code)

    async def relay():
        pt = ct = 0
        streamed_chars = 0     # fallback when the server sends no usage chunk (or the client hangs up first)
        try:
            async for line in r.aiter_lines():
                if line.startswith("data: ") and line[6:].strip() not in ("", "[DONE]"):
                    try:
                        chunk = json.loads(line[6:])
                        u = chunk.get("usage") or {}
                        pt, ct = int(u.get("prompt_tokens") or pt), int(u.get("completion_tokens") or ct)
                        for ch in chunk.get("choices") or []:
                            streamed_chars += len(str((ch.get("delta") or {}).get("content") or ""))
                    except (ValueError, AttributeError):
                        pass
                yield line + "\n"
        finally:
            await r.aclose()
            await client.aclose()
            _release(a["id"], reserved)
            if not ct and streamed_chars:
                pt, ct = pt or prompt_est, max(1, streamed_chars // 3)
            _record(a, model, pt, ct, round((time.monotonic() - t0) * 1000), r.status_code, None, True)
    return StreamingResponse(relay(), status_code=r.status_code, media_type="text/event-stream")


@app.get("/health")
def health():
    return {"ok": True}


app.mount("/", StaticFiles(directory=WEB, html=True), name="web")
