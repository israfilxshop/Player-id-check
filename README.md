# FF Telegram Bot

## Files
- `app.py` — bot application
- `requirements.txt` — Python dependencies
- `.env.example` — environment variable template
- `Procfile` — Render start command

## Run locally
1. Install Python 3.10 or newer.
2. Install dependencies:
   `pip install -r requirements.txt`
3. Set environment variables from `.env.example`.
4. Run:
   `python app.py`

## Render deployment
- Runtime: Python
- Build command: `pip install -r requirements.txt`
- Start command: `python app.py`
- Add environment variables in Render Dashboard > Environment.

## Important configuration
- `BOT_TOKEN`: create/get this from Telegram BotFather. Never share it publicly.
- `ADMIN_IDS`: your numeric Telegram account ID(s), comma-separated.
- `NOTIFY_CHAT_ID`: optional group ID for new-user alerts. Add the bot to that group and grant permission to send messages.
- `FF_API_URL`: API URL template. It must contain `{uid}` exactly.
- Persistent SQLite storage: configure a persistent disk and set `DB_PATH` to its mounted path (for example `/var/data/bot_data.db`) if deploying on a platform with ephemeral filesystems.

## Bot commands
- `/start` — welcome message and registration
- `/<UID>` — fetch Free Fire profile, e.g. `/123456789`
- `/admin` — admin stats and maintenance toggle
- `/setapi https://example.com/api/player?uid={uid}` — change API URL
- `/broadcast message` — send announcement to registered users

The bot uses the API endpoint configured by `FF_API_URL`. The included endpoint is a default from the supplied source and should be verified before production use.
