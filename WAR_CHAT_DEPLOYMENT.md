# WAR CHAT deployment

WAR CHAT runs beside the Telegram bot in the same service. The web UI opens directly without a passcode, and the HTTP endpoints do not require authentication.

## Public-access behavior

Anyone who can reach the service URL can:

- Read the stored chat history through `/api/poll`.
- Send messages through `/api/send` and mark messages seen through `/api/seen`.
- Fetch uploaded files and media from `/media/...`.
- Submit messages under either accepted chat identity (`tatharaj` or `adhithiya`).

Do not use this deployment for private conversations, secrets, credentials, or sensitive media. The service stores messages and media; text prompts are sent to the configured AI provider for replies.

## Run / deploy

1. Keep `main.py`, `app_web.py`, `index.html`, and the `bot/` package in the same repository as configured by the service.
2. Configure the normal Telegram and AI provider environment variables required by the bot. WAR CHAT no longer requires `WARCHAT_CODE` or `BOT_PASSCODE`.
3. Deploy the service. The web server listens on `0.0.0.0` using the `PORT` environment variable (default `10000`); the Telegram bot runs in a background thread.
4. Open the service URL. WAR CHAT starts polling immediately; there is no login step.

This document describes application behavior only. It does not configure a host firewall, reverse proxy, or network access policy.
