# Ethical hacking lab (`/lab`)

Owner-only, MFA-gated lab mode for hands-on **authorized** security work:
recon, web exploitation practice, CTFs, PoC development, crypto/stego
exercises — with a Python sandbox that can (optionally) reach the network
and browser "eyes" for reading target pages.

## Enable it

Set these in **Render → Environment** (never in git), then redeploy:

| Variable | Requirement |
|---|---|
| `LAB_OWNER_ID` | Your Telegram numeric user ID |
| `LAB_ACCESS_CODE` | Random string, 32+ characters |
| `LAB_TOTP_SECRET` | Base32 secret for Google Authenticator (16+ decoded bytes) |

Then in a **private** chat with the bot: `/lab` → confirm the consent
button → send the access code within 90 s → send the current 6-digit
Authenticator code. Five failed factors trigger a breach alert and a
15-minute lockout.

- `/lab status` — session time left, turns used, network policy, MFA health
- `/lab off` — end now and wipe the volatile session history

## Tools inside the lab

`run_python` (offline sandbox by default), `web_search`, `fetch_webpage`,
`browser_open` / `browser_act` / `browser_look` (headless browser eyes),
`calculate`, `get_datetime`. Everything else (media generation, workspace,
Gmail/Calendar, reminders) is stripped from the model's schema.

## Python sandbox network policy

| `LAB_NETWORK_MODE` | Behavior |
|---|---|
| `off` *(default)* | Fully offline — every outbound socket raises `PermissionError` (today's behavior) |
| `allowlist` | Sockets only to `LAB_TARGET_ALLOWLIST` hosts/CIDRs (e.g. `127.0.0.1, 10.10.10.0/24, dvwa.local`); hostnames are resolved and matched too |
| `all` | Full egress from the bot host — traffic leaves from your server's IP |

Guarantees that hold in **every** mode: no listening sockets (`bind`), no
AF_UNIX sockets, no subprocesses, 15–60 s wall clock, memory/CPU/file
caps, secrets stripped from the environment, protected app files locked.

The policy is enforced by a C-level PEP 578 audit hook inside the sandbox
subprocess — user code cannot disable it. The consent prompt and
`/lab status` always show the active policy.

**Scope discipline:** only point `LAB_TARGET_ALLOWLIST` at systems you own
or are explicitly authorized to assess. `all` mode means every scan leaves
from your Render IP — abuse complaints will reach your service.

## Session behavior

- Idle expiry: **60 minutes** (history wiped on expiry)
- History cap: **40 turns** (volatile, in bot memory only)
- Messages auto-delete after ~60 s where Telegram permits
- Media uploads and non-`/lab` commands are rejected during a session
- Lab turns never touch the persistent chat database or workspace

## Security model (unchanged)

Owner ID + private chat + access code + TOTP + lockout, hidden gates
aside — the protection is the MFA, not obscurity. `/help` lists `/lab`
so the mode is discoverable by you; everyone else still hits the wall.
