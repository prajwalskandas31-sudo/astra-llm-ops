"""LLM Ops console + gateway, against an in-process fake of the model-server agent."""

import os
import secrets
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
PW = secrets.token_urlsafe(16)                      # generated at run time: nothing secret-looking is committed
os.environ.update(OPS_DB=os.path.join(tempfile.mkdtemp(), "ops.db"), OPS_EMAIL="owner@example.com",
                  OPS_SECRET=secrets.token_urlsafe(40), OPS_COOKIE_SECURE="false",
                  UPSTREAM_URL="https://agent.test", UPSTREAM_TOKEN="fake-agent-credential")
from app import main  # noqa: E402

main.OPS_PASSWORD_HASH = main.hash_password(PW, 1000)

# ------------------------------------------------------------------ fake agent
fake = FastAPI()
STATE = {"running": [], "calls": []}


@fake.middleware("http")
async def tok(request: Request, call_next):
    if request.headers.get("authorization") != "Bearer fake-agent-credential":
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


@fake.get("/metrics")
def metrics():
    return {"host": "llm-box", "cpu": {"percent": 12.5, "cores": 8, "load": [0.5, 0.4, 0.3]},
            "memory": {"total": 32e9, "used": 8e9, "percent": 25}, "swap": {"total": 0, "used": 0},
            "disk": {"total": 500e9, "used": 100e9, "percent": 20}, "net": {"sent": 1, "recv": 2},
            "uptime_s": 7200, "agent_uptime_s": 60, "gpus": [], "ollama": {"up": True, "version": "0.9", "running": [], "installed": 2}}


@fake.get("/ollama/api/tags")
def tags():
    return {"models": [{"name": "qwen-small:latest", "size": 4e9, "details": {"family": "qwen2", "parameter_size": "7B"}},
                       {"name": "llama-tiny:latest", "size": 2e9, "details": {}}]}


@fake.get("/ollama/api/ps")
def ps():
    return {"models": [{"name": n, "size_vram": 1e9} for n in STATE["running"]]}


@fake.post("/ollama/api/generate")
async def generate(request: Request):
    b = await request.json()
    STATE["calls"].append(("generate", b))
    if b.get("keep_alive") == 0:
        STATE["running"] = [m for m in STATE["running"] if m != b["model"]]
    elif b["model"] not in STATE["running"]:
        STATE["running"].append(b["model"])
    return {"done": True}


@fake.post("/v1/chat/completions")
async def chat(request: Request):
    b = await request.json()
    STATE["calls"].append(("chat", b))
    return {"id": "x", "object": "chat.completion", "model": b["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "KYC means know your customer."}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}}


def _sync_request(method, url, headers=None, timeout=None, **kw):
    with TestClient(fake) as c:
        r = c.request(method, url.replace("https://agent.test", ""), headers=headers, **kw)
    return httpx.Response(r.status_code, content=r.content, headers=r.headers)


class _AsyncClient(httpx.AsyncClient):
    def __init__(self, *a, **k):
        k.pop("transport", None)
        super().__init__(*a, transport=httpx.ASGITransport(app=fake), base_url="https://agent.test", **k)


@pytest.fixture(autouse=True)
def wire(monkeypatch):
    monkeypatch.setattr(main.httpx, "request", _sync_request)
    monkeypatch.setattr(main.httpx, "AsyncClient", _AsyncClient)
    STATE.update(running=[], calls=[])


def ops(login=True) -> TestClient:
    c = TestClient(main.app)
    c.__enter__()
    if login:
        r = c.post("/api/login", json={"email": "Owner@Example.com", "password": PW})
        assert r.status_code == 200, r.text
    c.headers.update({"X-Ops": "1"})
    return c


# ------------------------------------------------------------------ tests
def test_only_the_owner_signs_in_and_bad_passwords_lock_out():
    c = ops(login=False)
    assert c.get("/api/overview").status_code == 401
    assert c.post("/api/login", json={"email": "owner@example.com", "password": "nope"}).status_code == 401
    assert c.post("/api/login", json={"email": "someone@else.com", "password": PW}).status_code == 401
    c2 = ops()
    assert c2.get("/api/me").json()["email"] == "owner@example.com"
    no_header = TestClient(main.app)
    no_header.cookies = c2.cookies
    assert no_header.post("/api/accounts", json={"name": "x"}).status_code == 403   # CSRF header required
    for _ in range(main.FAILS_MAX):
        c.post("/api/login", json={"email": "owner@example.com", "password": "wrong"})
    assert c.post("/api/login", json={"email": "owner@example.com", "password": PW}).status_code == 429
    with main.closing(main.db()) as con, con:
        con.execute("DELETE FROM login_fails")


def test_overview_shows_server_metrics():
    d = ops().get("/api/overview").json()
    assert d["server"]["host"] == "llm-box" and d["server_error"] is None


def test_accounts_keys_gateway_usage_cost_limits_and_reset():
    c = ops()
    r = c.post("/api/accounts", json={"name": "Astra Voice", "price_in": 0.2, "price_out": 0.8,
                                      "monthly_token_limit": 2000, "models": ["qwen-small:latest"]})
    assert r.status_code == 200, r.text
    aid, key = r.json()["id"], r.json()["key"]
    assert key.startswith("sk-astra-") and c.get(f"/api/accounts/{aid}/key").json()["key"] == key
    gw = TestClient(main.app)
    auth = {"Authorization": f"Bearer {key}"}
    assert gw.post("/v1/chat/completions", json={"messages": []}).status_code == 401
    assert gw.post("/v1/chat/completions", headers={"Authorization": "Bearer sk-astra-wrong"}, json={"messages": []}).status_code == 401
    assert gw.post("/v1/chat/completions", headers=auth, json={"model": "llama-tiny:latest", "messages": []}).status_code == 403
    assert gw.post("/v1/chat/completions", headers=auth, json={"model": "default", "messages": []}).status_code == 503  # nothing scheduled
    c.post("/api/models/default", json={"name": "qwen-small:latest"})
    r = gw.post("/v1/chat/completions", headers=auth, json={"model": "default", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"].startswith("KYC")
    assert STATE["calls"][-1][1]["model"] == "qwen-small:latest"      # "default" resolved to the default model
    acct = next(a for a in c.get("/api/accounts").json()["accounts"] if a["id"] == aid)
    assert acct["month"]["tokens"] == 1500 and acct["month"]["cost"] == pytest.approx((1000 * 0.2 + 500 * 0.8) / 1e6)
    gw.post("/v1/chat/completions", headers=auth, json={"model": "qwen-small:latest", "messages": []})
    over = gw.post("/v1/chat/completions", headers=auth, json={"model": "qwen-small:latest", "messages": []})
    assert over.status_code == 429                                      # 3000 >= 2000 monthly limit
    assert c.post(f"/api/accounts/{aid}/reset-usage").json()["month"]["tokens"] == 0
    assert gw.post("/v1/chat/completions", headers=auth, json={"model": "qwen-small:latest", "messages": []}).status_code == 200
    new = c.post(f"/api/accounts/{aid}/rotate").json()["key"]
    assert gw.post("/v1/chat/completions", headers=auth, json={"model": "qwen-small:latest", "messages": []}).status_code == 401
    assert gw.get("/v1/models", headers={"Authorization": f"Bearer {new}"}).json()["data"][1]["id"] == "qwen-small:latest"
    reqs = c.get("/api/requests").json()["requests"]
    assert reqs and reqs[0]["account"] == "Astra Voice"
    patch = {"name": "Astra Voice", "active": False, "models": [], "monthly_token_limit": 0}
    assert c.patch(f"/api/accounts/{aid}", json=patch).status_code == 200
    assert gw.get("/v1/models", headers={"Authorization": f"Bearer {new}"}).status_code == 401  # disabled
    assert c.delete(f"/api/accounts/{aid}").status_code == 200


def test_schedule_picks_the_model_by_day_and_time_and_loads_it():
    c = ops()
    c.post("/api/models/default", json={"name": "llama-tiny:latest"})
    r = c.post("/api/schedule", json={"model": "qwen-small:latest", "days": ["mon", "tue"], "start": "22:00", "end": "06:00"})
    assert r.status_code == 200
    mon_23 = datetime(2026, 12, 14, 17, 45, tzinfo=timezone.utc)      # Monday 23:15 IST
    tue_02 = datetime(2026, 12, 14, 20, 45, tzinfo=timezone.utc)      # Tuesday 02:15 IST (Monday's overnight window)
    wed_23 = datetime(2026, 12, 16, 17, 45, tzinfo=timezone.utc)      # Wednesday 23:15 IST (no rule) -> default
    thu_02 = datetime(2026, 12, 17, 20, 45, tzinfo=timezone.utc)      # Thursday 02:15 IST: Wednesday is not in the rule
    assert main.scheduled_model(mon_23)[0] == "qwen-small:latest"
    assert main.scheduled_model(tue_02)[0] == "qwen-small:latest"
    assert main.scheduled_model(wed_23)[0] == "llama-tiny:latest"
    assert main.scheduled_model(thu_02)[0] == "llama-tiny:latest"
    assert c.post("/api/schedule", json={"model": "x", "days": [], "start": "01:00", "end": "02:00"}).status_code == 400
    STATE["running"] = ["qwen-small:latest"]
    main.scheduler_tick()                         # whatever the clock says, it loads the wanted model and unloads others
    wanted = main.scheduled_model()[0]
    assert STATE["running"] == [wanted]
    for rule in c.get("/api/schedule").json()["rules"]:
        c.delete(f"/api/schedule/{rule['id']}")


def test_model_controls_and_settings():
    c = ops()
    m = c.get("/api/models").json()
    assert [x["name"] for x in m["installed"]] == ["qwen-small:latest", "llama-tiny:latest"]
    assert c.post("/api/models/load", json={"name": "llama-tiny:latest"}).status_code == 200
    assert next(x for x in c.get("/api/models").json()["installed"] if x["name"] == "llama-tiny:latest")["running"]
    assert c.post("/api/models/unload", json={"name": "llama-tiny:latest"}).status_code == 200
    assert c.post("/api/models/load", json={"name": "bad name; rm -rf"}).status_code == 422
    s = c.put("/api/settings", json={"upstream_url": "https://agent.test", "upstream_token": "fake-agent-credential", "price_in": 0.15}).json()
    assert s["upstream_token_hint"] == "…" + "fake-agent-credential"[-4:] and s["price_in"] == 0.15
    assert c.put("/api/settings", json={"upstream_url": "ftp://x"}).status_code == 400
    assert "fake-agent-credential" not in c.get("/api/settings").text


def test_spoofed_forwarded_for_does_not_escape_the_lockout():
    from starlette.requests import Request as R

    def req(xff):
        return R({"type": "http", "client": ("172.18.0.1", 5000), "headers": [(b"x-forwarded-for", xff.encode())]})
    assert main.client_ip(req("1.2.3.4, 203.0.113.9")) == "203.0.113.9"   # the proxy's entry, not the client's claim
    assert main.client_ip(R({"type": "http", "client": ("198.51.100.7", 1), "headers": [(b"x-forwarded-for", b"9.9.9.9")]})) == "198.51.100.7"


def test_answers_are_capped_to_the_remaining_monthly_budget():
    c = ops()
    c.post("/api/models/default", json={"name": "qwen-small:latest"})
    r = c.post("/api/accounts", json={"name": "Capped", "monthly_token_limit": 5000})
    key, aid = r.json()["key"], r.json()["id"]
    gw = TestClient(main.app)
    out = gw.post("/v1/chat/completions", headers={"Authorization": f"Bearer {key}"},
                  json={"model": "default", "max_tokens": 100000, "messages": [{"role": "user", "content": "hi"}]})
    assert out.status_code == 200
    sent = STATE["calls"][-1][1]["max_tokens"]
    assert 0 < sent < 5000                                    # clamped to what is left, not the 100000 asked for
    assert main._reserved.get(aid, 0) == 0 and main._inflight.get(aid, 0) == 0   # reservation released
    c.delete(f"/api/accounts/{aid}")


def test_agent_url_must_be_https():
    c = ops()
    assert c.put("/api/settings", json={"upstream_url": "http://203.0.113.5:8080"}).status_code == 400
    assert c.put("/api/settings", json={"upstream_url": "http://127.0.0.1:8080"}).status_code == 200
    assert c.put("/api/settings", json={"upstream_url": "https://agent.test"}).status_code == 200
