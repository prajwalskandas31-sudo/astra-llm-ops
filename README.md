# Astra LLM Ops

A small, single-owner console for running your own LLM server, plus an OpenAI-compatible gateway in front of it.

- **Metrics**: CPU, memory, disk and GPU of the model server; which models are loaded; requests, tokens, errors and latency over the last 24 hours.
- **Models**: download, load, unload, delete, set a default, and try any model from the browser. Models are served by [Ollama](https://ollama.com).
- **Schedule**: say which model runs on which days and hours (India time). The scheduler loads it and, if you choose, unloads the others to free GPU memory. Apps that ask for model `default` get the scheduled one.
- **Accounts**: one API key per app or person. Each account has allowed models, a monthly token limit, a requests-per-minute limit and its own price per million tokens. The console shows tokens used and the cost in dollars, and lets you show, rotate or reset a key and its usage.
- **Gateway**: `POST /v1/chat/completions` (streaming too) and `GET /v1/models`. Point any OpenAI-compatible client at `https://<your-console>/v1` and use an account key.

```
apps ──► console + gateway (app server) ──► agent ──► Ollama (model server)
          /v1/*  key check, metering            token-protected
```

## Layout

| Path | What |
| --- | --- |
| `app/` | Console and gateway (FastAPI + one static page). Runs on the app server. |
| `agent/` | Runs on the model server next to Ollama. Reports metrics and passes through a fixed list of Ollama calls. It needs `AGENT_TOKEN`. |
| `tools/hash_password.py` | Makes the `OPS_PASSWORD_HASH` for the login. |
| `deploy.sh` | Pulls `main`, rebuilds, checks health and rolls back if the check fails. |

## Model server (with Ollama)

```bash
cd agent
echo "AGENT_TOKEN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(36))')" > .env
docker compose up -d --build          # GPU: uncomment the deploy block in docker-compose.yml first
```

The agent listens on `127.0.0.1:8080` only. Publish it through an HTTPS reverse proxy on the model server (for example Caddy with its own subdomain), and if you can, allow only the app server's IP. The console accepts only `https://` agent URLs, or loopback ones such as an SSH tunnel.

## App server (console + gateway)

```bash
cp .env.example .env                  # then fill it in:
python3 tools/hash_password.py        # paste the output as OPS_PASSWORD_HASH, writing every $ as $$
docker compose -p llm-ops up -d --build
```

It listens on `127.0.0.1:3010`. Put a reverse proxy with HTTPS in front of it, for example in Caddy:

```
llm.example.com {
	encode gzip
	reverse_proxy 127.0.0.1:3010
}
```

Sign in, open **Settings**, and enter the agent URL and token (or set `UPSTREAM_URL` / `UPSTREAM_TOKEN` in `.env`).

## Security notes

- There is one login, set by `OPS_EMAIL` and a PBKDF2 password hash. Repeated wrong passwords lock that address out for 15 minutes.
- The session cookie is HttpOnly, Secure and SameSite=Strict. Every state-changing request must also carry an `X-Ops` header.
- API keys are stored twice: an HMAC for lookup and an AES-GCM copy so the owner can show a key again. The agent token is encrypted the same way. Both use keys derived from `OPS_SECRET`.
- Model names are checked against a strict pattern before they reach the model server. The agent only passes through a fixed list of Ollama endpoints, and runs as a non-root user.
- Quotas: before a request is forwarded, its tokens are reserved against the account's monthly budget. `max_tokens` is capped to what is left (and to `GATEWAY_MAX_TOKENS`), and concurrent requests per key are limited (`GATEWAY_MAX_CONCURRENT`). If a stream ends without a usage chunk, its tokens are estimated from the streamed text.
- Behind the proxy, only the last `X-Forwarded-For` entry (added by your own proxy) counts as the client address. Uvicorn's own proxy-header handling is off.

## Tests

```bash
pip install -r requirements-dev.txt && python -m pytest -q
```
