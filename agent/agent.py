"""Model-server agent: runs next to Ollama on the LLM box, so the console never talks to Ollama directly.

  GET  /metrics          CPU, memory, disk, network, GPUs (nvidia-smi), Ollama version and loaded models
  ANY  /ollama/api/...   a fixed list of Ollama admin calls (tags, ps, pull, delete, generate, show, version)
  POST /v1/...           Ollama's OpenAI-compatible API (chat completions, models, embeddings)

Every request needs `Authorization: Bearer $AGENT_TOKEN`. Ollama itself listens only inside the
compose network; only this agent is published.
"""

import hmac
import os
import shutil
import subprocess
import time

import httpx
import psutil
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

TOKEN = os.getenv("AGENT_TOKEN", "")
OLLAMA = os.getenv("OLLAMA_URL", "http://ollama:11434").rstrip("/")
if len(TOKEN) < 24:
    raise RuntimeError("Set AGENT_TOKEN (24+ random characters).")

ALLOWED = {("GET", "api/tags"), ("GET", "api/ps"), ("GET", "api/version"), ("POST", "api/pull"), ("DELETE", "api/delete"),
           ("POST", "api/generate"), ("POST", "api/show"), ("POST", "api/chat")}
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
BOOT = time.time()


@app.middleware("http")
async def auth(request: Request, call_next):
    if request.url.path != "/health":
        got = request.headers.get("authorization", "")[7:]
        if not hmac.compare_digest(got.encode(), TOKEN.encode()):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
    return await call_next(request)


@app.get("/health")
def health():
    return {"ok": True}


def _gpus() -> list[dict]:
    if not shutil.which("nvidia-smi"):
        return []
    q = "name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit"
    try:
        out = subprocess.run(["nvidia-smi", f"--query-gpu={q}", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    gpus = []
    for line in out.strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        num = lambda v: float(v) if v.replace(".", "", 1).isdigit() else None  # noqa: E731
        gpus.append({"name": p[0], "util": num(p[1]), "mem_used_mb": num(p[2]), "mem_total_mb": num(p[3]),
                     "temp_c": num(p[4]), "power_w": num(p[5]), "power_limit_w": num(p[6])})
    return gpus


@app.get("/metrics")
def metrics():
    vm, sw, du = psutil.virtual_memory(), psutil.swap_memory(), psutil.disk_usage(os.getenv("DISK_PATH", "/"))
    net = psutil.net_io_counters()
    ollama = {"up": False}
    try:
        with httpx.Client(timeout=4) as c:
            ollama = {"up": True, "version": c.get(f"{OLLAMA}/api/version").json().get("version"),
                      "running": c.get(f"{OLLAMA}/api/ps").json().get("models", []),
                      "installed": len(c.get(f"{OLLAMA}/api/tags").json().get("models", []))}
    except (httpx.HTTPError, ValueError):
        pass
    return {
        "host": os.uname().nodename if hasattr(os, "uname") else "",
        "cpu": {"percent": psutil.cpu_percent(interval=0.3), "cores": psutil.cpu_count(), "load": list(os.getloadavg())},
        "memory": {"total": vm.total, "used": vm.total - vm.available, "percent": vm.percent},
        "swap": {"total": sw.total, "used": sw.used},
        "disk": {"total": du.total, "used": du.used, "percent": du.percent},
        "net": {"sent": net.bytes_sent, "recv": net.bytes_recv},
        "uptime_s": round(time.time() - psutil.boot_time()), "agent_uptime_s": round(time.time() - BOOT),
        "gpus": _gpus(), "ollama": ollama,
    }


async def _relay(request: Request, url: str):
    client = httpx.AsyncClient(timeout=httpx.Timeout(30, read=3600))
    body = await request.body()
    req = client.build_request(request.method, url, content=body,
                               headers={"content-type": request.headers.get("content-type", "application/json")})
    try:
        r = await client.send(req, stream=True)
    except httpx.HTTPError as e:
        await client.aclose()
        raise HTTPException(502, f"Ollama unreachable ({type(e).__name__})")

    async def gen():
        try:
            async for chunk in r.aiter_raw():
                yield chunk
        finally:
            await r.aclose()
            await client.aclose()
    return StreamingResponse(gen(), status_code=r.status_code, media_type=r.headers.get("content-type"))


@app.api_route("/ollama/{path:path}", methods=["GET", "POST", "DELETE"])
async def ollama(path: str, request: Request):
    if (request.method, path) not in ALLOWED:
        raise HTTPException(404, "Not allowed")
    return await _relay(request, f"{OLLAMA}/{path}")


@app.api_route("/v1/{path:path}", methods=["GET", "POST"])
async def openai(path: str, request: Request):
    if path not in ("chat/completions", "completions", "models", "embeddings"):
        raise HTTPException(404, "Not allowed")
    return await _relay(request, f"{OLLAMA}/v1/{path}")
