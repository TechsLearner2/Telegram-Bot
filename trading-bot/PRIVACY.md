# Privacy Policy — WEBULL AI BOT (`@webull_ai_arenabot`)

*Last updated: 17 December 2026*

## Summary

This bot is a **personal, owner-operated paper-trading assistant**. It trades
only in Webull's **sandbox (play money)**. It has no users other than its
owner, shows no ads, and sells no data — because there is nothing to sell.

## What we store

| Data | Where | For how long |
|---|---|---|
| Your Telegram user ID (the owner ID) | Environment variable on the hosting server | As long as the bot runs |
| Trade events, order records, day-start equity, kill-switch flag | SQLite database on the hosting server | Until the next restart/redeploy (the disk is ephemeral) |
| Webull **sandbox** App Key / App Secret | Environment variables on the hosting server | As long as the bot runs |

## What we do NOT store

- **Message content** — commands are processed in memory; your chat text is
  never written to our database.
- Media, contacts, or location.
- Any real-money broker credentials (only sandbox/paper keys are accepted;
  production endpoints are unreachable by design).

## Third parties

- **Telegram** — message delivery, per [Telegram's Privacy Policy](https://telegram.org/privacy).
- **Webull (sandbox API)** — order placement and market data for your
  paper-trading account only.
- **Render** — hosting (environment variables and database).
- **GitHub Actions** — sends an HTTP keep-alive ping to the bot's
  `/health` endpoint every 10 minutes (the URL only, no content).

## Data deletion

The database is wiped on every restart/redeploy. To erase everything
immediately, delete the bot chat in Telegram and remove the service on
Render.

## Contact

Open an issue at [github.com/TechsLearner2/Telegram-Bot](https://github.com/TechsLearner2/Telegram-Bot).
