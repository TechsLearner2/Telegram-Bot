# Privacy Policy — Telegram Paper Trading Bot (`@webull_ai_arenabot`)

*Last updated: 15 December 2026*

## Summary

This is a personal, owner-operated paper-trading assistant. The current Moomoo
configuration is intended for **US stocks/ETFs in simulated paper trading**.
It has no advertising or data-sales model. Live-money trading is not enabled by
the Moomoo client.

## What the bot stores

| Data | Where | Purpose / retention |
|---|---|---|
| Telegram owner/user IDs and authorization state | Environment and SQLite | Command authorization and passcode controls |
| Trade events, order records, positions snapshots, day-start equity, kill-switch flag | SQLite on the hosting service | Trading journal, risk controls, and diagnostics |
| Chat messages, conversation context, and learned preferences | SQLite | AI/research context and owner-requested learning features |
| Moomoo OAuth access/refresh tokens and optional client secret | Hosting environment variables | API authentication and token renewal; not written to source control |
| Optional AI/OpenRouter and Render configuration | Hosting environment variables | Optional advisor and deployment persistence |

SQLite retention depends on the hosting disk. Render's ephemeral disk may be
reset on redeploy; a persistent disk retains its data until deleted.

## What the bot does not intentionally store or expose

- Moomoo access tokens, refresh tokens, client secrets, Telegram tokens, AI
  keys, or passcodes in commits, URLs, or application logs.
- Live-money order requests through the Moomoo paper client.
- Advertising identifiers, contacts, or precise location data.

The adapter does not log authorization headers. Hosting providers and connected
AI services may process data according to their own privacy policies.

## Third parties

- **Telegram** — message delivery, under [Telegram's Privacy Policy](https://telegram.org/privacy).
- **Moomoo OpenAPI** — US quote data and simulated paper-account data/orders.
- **OpenRouter or another configured AI provider** — optional advisor/research
  requests, only when those features are enabled and configured.
- **Render** — hosting, environment variables, and database storage.
- **GitHub Actions** — optional HTTP keep-alive ping to `/health`; no chat content.

## Data deletion

To erase stored bot data, delete the SQLite database and associated hosting
storage, remove the service/environment credentials, and delete the bot chat in
Telegram. To revoke API access, follow Moomoo's OAuth revocation/authorization
instructions and remove the registered client when appropriate.

## Contact

Open an issue at [github.com/TechsLearner2/Telegram-Bot](https://github.com/TechsLearner2/Telegram-Bot).
