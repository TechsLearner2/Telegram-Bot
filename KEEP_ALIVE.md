# Keep Render awake

Render free-tier web services spin down after ~15 minutes without inbound
HTTP traffic. When that happens the WAR CHAT web door stops answering and
Telegram polling dies until something hits the URL again. This repo uses
two layers so the service is **kept awake** and, if it ever does sleep,
**woken up**:

| Layer | What it does | Needs setup? |
|---|---|---|
| `keepalive.py` (in-app) | Daemon thread pings the service's own public `/health` every 10 min → Render counts it as activity, never spins down while the process runs | Nothing on Render — `RENDER_EXTERNAL_URL` is set automatically |
| `.github/workflows/keep-alive.yml` (external) | GitHub Actions pings `/health` every 10 min; the first request wakes a sleeping service | Set repository variable `KEEP_ALIVE_URL` once |

## 1. In-app keep-alive

Armed automatically in `main.py` → `keepalive.start()`.

- **URL**: `KEEP_ALIVE_URL` if set (full URL), otherwise
  `RENDER_EXTERNAL_URL` + `/health`. On Render you normally set nothing.
- **Interval**: `KEEP_ALIVE_INTERVAL` seconds, default `600`, clamped to a
  minimum of `60`.
- **Disable**: set `KEEP_ALIVE_URL=off`.
- Logs `keep-alive armed: …` at startup, one `ping ok` INFO line after the
  first success, and a WARNING if a ping ever fails.

## 2. GitHub Actions pinger

1. Open the repo on GitHub → **Settings → Secrets and variables →
   Actions → Variables**.
2. Add `KEEP_ALIVE_URL` = your service's health URL, e.g.
   `https://your-service.onrender.com/health`.
3. The workflow (`.github/workflows/keep-alive.yml`) runs every 10 minutes
   and on manual dispatch (`workflow_dispatch`), retries once after 15 s so
   a cold start still wakes, and fails the run with a clear error if the
   variable is missing or the endpoint does not return HTTP 200.

Caveats:

- GitHub disables **scheduled** workflows after 60 days without repository
  activity — push something (or re-run the workflow manually) before then.
- Scheduled runs can be delayed a few minutes when GitHub is busy; that is
  fine, the margin to the 15-minute spin-down is 5 minutes.

## Verify it works

1. `curl https://your-service.onrender.com/health` → `ADHITHIYA is awake`.
2. Leave the service idle for 20+ minutes, then send the bot a message on
   Telegram (or open WAR CHAT) — it should answer without a long cold-start
   pause.
3. In Telegram, `/status` shows the uptime; it should keep climbing across
   idle periods instead of resetting every 15 minutes.
