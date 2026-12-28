# Render deploy — visitor logger + Telegram bot

## Files

- `appp.py` — Flask app (entrypoint: `appp:app`)
- `requirements.txt` — dependencies
- `render.yaml` — Render blueprint (start command, env vars)
- `Procfile` — fallback start command

## Steps

1. Push this folder to a GitHub repo.
2. Telegram: create a bot with `@BotFather` → copy the token.
3. Telegram: message your new bot once (so it can find your chat id).
4. Render → **New +** → **Blueprint** → pick the repo (reads `render.yaml`).
5. Fill env vars:

   | Key | Value |
   |---|---|
   | `TELEGRAM_BOT_TOKEN` | token from BotFather |
   | `TELEGRAM_CHAT_ID` | your chat id (send `/id` in the bot, or use `@userinfobot`) |
   | `REDIRECT_URL` | default redirect website (optional) |
   | `TRUST_PROXY` | `1` (keeps real client IP behind Render proxy) |

6. Deploy. Open the Render URL — it logs the visit and redirects.

## Bot commands (send in Telegram chat)

- `/set https://example.com` — change redirect website
- `/get` — show current redirect website
- `/logs 5` — last 5 visitor logs
- `/clear` — clear local log file
- `/id` — show your chat id
- `/help`

Only `TELEGRAM_CHAT_ID` may command the bot. Other chats get rejected.

## Notes

- **Single worker required.** The bot poller runs in a background thread.
  `render.yaml`/`Procfile` pin `--workers 1 --threads 4`. More than one
  worker = duplicate `getUpdates` polls.
- **Ephemeral disk.** Render free tier wipes `visitors_log.json` and
  `config.json` on redeploy/restart. Every visit is pushed to Telegram
  immediately, so chat history is the durable log. Re-run `/set` after a
  restart, or put the redirect in `REDIRECT_URL` env var as the fallback.
- **Free tier spin-down.** Service sleeps after ~15 min idle; bot wakes on
  the next HTTP request. Ping the URL with an uptime monitor if you want the
  bot always responsive.
- Local run: `pip install -r requirements.txt && python3 appp.py`
