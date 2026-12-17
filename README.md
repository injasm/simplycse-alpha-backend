# Simply CSE — Alpha Backend (Render)

Python standard-library HTTP backend for the Simply CSE Alpha research
layer, packaged for deployment on Render as a **Web Service**.

## What is inside

- `server.py` and `alpha/` — API server (chat, auth, screener, research
  notes, PDF reports, audit logging, rate limiting).
- `data/` — the end-of-day CSE universe snapshot (261 companies),
  price history and verified fundamentals (9 covered companies).
- `requirements.txt`, `.python-version`, `render.yaml` — Render build/runtime
  configuration.

## Render service settings

- **Language / runtime:** Python 3
- **Build command:** `pip install -r requirements.txt`
- **Start command:** `python server.py --host 0.0.0.0 --port $PORT`
- **Health check path:** `/api/health`
- **Plan:** Free

## Environment variables

| Key | Value |
| --- | --- |
| `PYTHON_VERSION` | `3.13.7` |
| `CSE_ALPHA_ALLOWED_ORIGINS` | `https://simplycse.injasmohamed123.workers.dev,http://localhost:8000,http://127.0.0.1:8000` |
| `CSE_ALPHA_SECURE_COOKIES` | `1` |
| `CSE_ALPHA_TRUST_PROXY` | `1` |

Optional: `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL`,
`CSE_ALPHA_LLM` (`auto` | `off` | `on`) enable server-side LLM answers.

## Notes

- Free-tier services spin down after ~15 minutes of inactivity and cold-start
  on the next request (typically 30–60 seconds).
- Render's free filesystem is ephemeral: the SQLite database
  (`data/alpha/research.db` — user accounts, sessions, portfolios, audit log)
  is recreated on every deploy or restart. Attach a persistent disk for durable
  accounts.
- Market data is the end-of-day snapshot in `data/`; no licensed real-time feed
  is connected.
