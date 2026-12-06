# Gmail and Google Calendar setup

The bot already has optional Gmail and Calendar tools. The token file must belong to the bot owner; these tools are only exposed to configured bot owners.

## Create a local OAuth token

1. In Google Cloud Console, enable the Gmail API and Google Calendar API.
2. Configure the OAuth consent screen and add your account as a test user if the app is in testing.
3. Create an OAuth client ID with application type **Desktop app** and download its client JSON.
4. Save that JSON as `google_credentials.json` in the repository root (or set `GOOGLE_CREDENTIALS_FILE`). This file is ignored by Git.
5. On your own computer, install the repository requirements and run `python scripts/google_auth.py`. Sign in directly with Google in the browser and approve the requested scopes.
6. The script writes `google_token.json` with owner-only permissions. Never commit, upload to a public service, or paste either OAuth file into chat.

## Enable on Render

1. Encode the contents of `google_token.json` locally as base64, keeping the output on one line.
2. Add that value to Render as the secret environment variable `GOOGLE_TOKEN_B64`.
3. Deploy/restart. The bot validates the token JSON and materializes `GOOGLE_TOKEN_FILE` (default `google_token.json`) with restrictive file permissions. No token is stored in Git.
4. If you want read-only access, set `GOOGLE_READ_ONLY=true`; otherwise Gmail send/reply and Calendar create/update/delete tools are also available to bot owners.

If `GOOGLE_TOKEN_B64` is absent or invalid, the integration stays unavailable; startup logs an error without logging the token contents. Do not send the OAuth token or client secret to the assistant.
