# PR Social Task Bot — Railway part (Telegram control plane)

This is the **shared Telegram bot**. Anyone can `/start` and use it.
It does **no tasks itself** — it only takes logins, shows buttons, and
tells each user's own PC worker what to do.

## What it does

- `/start` → asks for PR Social + Instagram logins, **profile by profile**
  (up to 10 profiles — passwords are deleted from chat right away and
  kept in memory only).
- ▶️ **Start Task** → starts all configured profiles in rotation on YOUR
  PC worker (one profile's Chrome at a time).
- 📊 **Review** → per-profile totals (tasks done, $ On review, $ Paid for
  each of profiles 1–10) plus grand totals, with a ⏹ Stop button per
  running profile.
- 🎯 **Target** → total task target (0 = until tasks run out).
- ➕ **Add profile** → set up the next profile's logins.
- 🔗 **Link PC worker** → gives a 6-digit pairing code (10 min). One
  pairing covers the whole PC (all 10 profiles).
- ❌ **Disconnect** → removes logins from memory.

## API (for the PC worker)

- `GET /health`
- `POST /api/pair` — `{"user_id": 123, "pair_code": "123456"}` → worker token
- `GET /api/command` — header `X-Worker-Token` → pending command
  (`start` carries `credentials: {"profiles": {"1": {...}, ...}}` once;
  `stop_profile` carries `{"profile": N}`)
- `POST /api/ack` — `{"ack": "credentials_received"}`
- `POST /api/progress` — worker progress events (each carries
  `"profile": N`) → forwarded to Telegram
- `POST /api/heartbeat`

## Deploy on Railway (new project)

1. Create a new bot with **@BotFather** on Telegram → copy the token.
2. Create a **new GitHub repo**, upload the files in this folder.
3. Create a **new Railway project** → Deploy from GitHub repo.
4. Railway → Variables → add:
   - `TELEGRAM_BOT_TOKEN` = the BotFather token
   - `ALLOWED_IDS` = (leave empty = public bot, anyone can use it)
5. Deploy. After every GitHub upload, tap **Check for updates** in Railway
   (Settings → Source).
6. Open your bot in Telegram and send `/start`.

## Notes

- State (logins are NOT included) is kept in `state.json` — now with 10
  per-profile entries plus grand totals. A Railway redeploy wipes it —
  users must `/start` again and re-link their worker.
- Passwords are never written to disk, logs, or code. They are passed to
  the worker once, over HTTPS, for first login only, then deleted.
- One worker install per user, covering all 10 profiles: a worker token
  is bound to one Telegram user id. A worker can never receive another
  user's commands.
