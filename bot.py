# PR Social Instagram Task Bot — Railway control plane
# ======================================================
# Shared Telegram bot (ANYONE can /start and use it) + a tiny HTTPS API
# that each user's OWN PC worker polls for commands and posts progress to.
#
# Architecture (accepted by the user):
#   - This app on Railway = control plane only. It NEVER opens a browser,
#     NEVER touches Instagram, and NEVER does tasks itself.
#   - One PC worker PER USER runs on that user's own computer (their Wi-Fi /
#     IP, their Instagram account, headed Chromium). The worker polls this
#     API. A worker is bound to exactly ONE Telegram user id — it can only
#     receive that user's commands and only that user's tasks are reported.
#
# Security:
#   - Passwords live ONLY in memory (never state.json, never logs, never
#     code). They are passed to the paired worker over HTTPS with every
#     Start Task — the worker keeps them only in its own process memory,
#     so a worker restart would otherwise lose them for good (that is
#     exactly what happened on 2026-12-07: the first ack deleted them,
#     the worker was restarted, and later Starts delivered nothing).
#     They are cleared on Disconnect, when new logins are entered, or
#     when this bot restarts.
#   - Telegram messages that contain a password are deleted right away.
#   - Worker auth = per-user pairing code -> per-user token (in-memory).
#     A Railway restart means: /start again + re-link the worker.
#
# Run:  python bot.py   (needs TELEGRAM_BOT_TOKEN env var)
# API:  GET  /health
#       POST /api/pair      {"user_id": int, "pair_code": "123456"}
#       GET  /api/command   (header X-Worker-Token)  -> pending command
#       POST /api/ack       {"ack": "credentials_received"}
#       POST /api/progress  {"event": "...", ...}
#       POST /api/heartbeat {}

import asyncio
import json
import os
import queue
import random
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

load_dotenv()

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
ALLOWED_IDS = {
    int(x) for x in os.environ.get("ALLOWED_IDS", "").split(",") if x.strip()
}
PORT = int(os.environ.get("PORT", "8080"))
HOST = os.environ.get("HOST", "0.0.0.0")

PR_SOCIAL_URL = "https://pr.social"
TASKS_URL = "https://pr.social/tasks"
BATCH_SIZE = 19
BREAK_MIN_S = 3600   # 1 hour
BREAK_MAX_S = 5400   # 1.5 hours

STATE_PATH = Path(__file__).with_name("state.json")

# ------------------------------------------------------------------ state ---
# Non-secret per-user state, persisted to state.json (same pattern as the
# BAGENT bot). Passwords and worker tokens are NEVER written here.
# 10 profiles: each profile has its own logins + stats. "stats" at the top
# level is the TOTALS across all profiles (for the dashboard summary).
def default_profile_stats() -> dict:
    return {
        "tasks_done": 0,
        "on_review_usd": 0.0,
        "paid_usd": 0.0,
        "batches_done": 0,
        "current_batch": 0,    # tasks done in the current batch
        "failed": 0,
        "status": "idle",      # idle | running | break | blocked | stopped | done
        "next_batch_at": 0,    # epoch seconds, 0 = none
        "block_info": "",      # human text about the Instagram block
        "blocked_until": 0,    # epoch seconds, 0 = not blocked
        "last_task_at": 0,
        "login_verified": False,
    }


def default_profile() -> dict:
    return {
        "stage": "new",
        "pr_login": "",        # PR Social email/username (not a secret)
        "ig_username": "",     # Instagram username (not a secret)
        "stats": default_profile_stats(),
    }


DEFAULT_USER = {
    "stage": "new",            # new | await_pr_login | await_pr_pass |
                               # await_ig_login | await_ig_pass | await_target | ready
    "setup_profile": 1,        # which profile (1-10) the login flow is setting up
    "target_tasks": 0,         # 0 = keep going while tasks remain
    "worker_linked": False,
    "last_seen": 0,            # epoch seconds of last worker poll
    "dashboard_msg_id": None,
    "profiles": {str(i): default_profile() for i in range(1, 11)},
    "stats": default_profile_stats(),  # totals across profiles
}

# In-memory only (lost on restart — by design):
USERS = {}          # chat_id (str) -> state dict (mirrors state.json)
SECRETS = {}        # chat_id (str) -> {"1": {"pr_password": str, "ig_password": str}, ...}
PAIR_CODES = {}     # "123456" -> {"chat_id": str, "expires": epoch}
WORKER_TOKENS = {}  # token -> chat_id (str)
COMMANDS = {}       # chat_id (str) -> pending command dict for the worker
PROGRESS_QUEUE = queue.Queue()  # events from workers -> Telegram messages


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


def save_state() -> None:
    try:
        STATE_PATH.write_text(json.dumps(USERS, indent=2))
    except Exception:
        pass


def user_state(chat_id: int) -> dict:
    cid = str(chat_id)
    if cid not in USERS:
        import copy

        USERS[cid] = copy.deepcopy(DEFAULT_USER)
    st = USERS[cid]
    if "profiles" not in st:
        # Migrate a single-profile state from the first version.
        import copy

        profs = {str(i): default_profile() for i in range(1, 11)}
        p1 = profs["1"]
        p1["pr_login"] = st.get("pr_login", "")
        p1["ig_username"] = st.get("ig_username", "")
        p1["stats"] = st.get("stats", default_profile_stats())
        st["profiles"] = profs
        st["setup_profile"] = 1
        st.pop("pr_login", None)
        st.pop("ig_username", None)
        save_state()
    return st


def configured_profiles(st: dict) -> list:
    """Profile numbers (1-10) that have an Instagram username set."""
    return [n for n in range(1, 11) if st["profiles"][str(n)].get("ig_username")]


def recompute_totals(chat_id: int) -> None:
    """Rebuild the totals in st['stats'] from the 10 per-profile stats."""
    st = user_state(chat_id)
    tot = default_profile_stats()
    statuses = []
    next_batches = []
    blocked_untils = []
    for n in range(1, 11):
        p = st["profiles"][str(n)]
        if not p.get("ig_username"):
            continue
        s = p["stats"]
        for k in ("tasks_done", "failed", "batches_done"):
            tot[k] += s.get(k, 0)
        for k in ("on_review_usd", "paid_usd"):
            tot[k] += s.get(k, 0.0)
        tot["current_batch"] = max(tot["current_batch"], s.get("current_batch", 0))
        if s.get("login_verified"):
            tot["login_verified"] = True
        statuses.append(s.get("status", "idle"))
        if s.get("next_batch_at"):
            next_batches.append(s["next_batch_at"])
        if s.get("blocked_until"):
            blocked_untils.append(s["blocked_until"])
        if s.get("block_info"):
            tot["block_info"] = s["block_info"]
    if "running" in statuses:
        tot["status"] = "running"
    elif statuses and all(s == "blocked" for s in statuses):
        tot["status"] = "blocked"
    elif statuses and all(s == "done" for s in statuses):
        tot["status"] = "done"
    elif "break" in statuses:
        tot["status"] = "break"
    elif "stopped" in statuses:
        tot["status"] = "stopped"
    else:
        tot["status"] = "idle"
    tot["next_batch_at"] = min(next_batches) if next_batches else 0
    tot["blocked_until"] = max(blocked_untils) if blocked_untils else 0
    st["stats"] = tot


def set_user(chat_id: int, patch: dict) -> None:
    st = user_state(chat_id)
    st.update(patch)
    save_state()


def user_stats(chat_id: int) -> dict:
    return user_state(chat_id)["stats"]


def fmt_money(v: float) -> str:
    return f"${v:.4f}"


def fmt_countdown(epoch: float) -> str:
    """'in ~1h 23m' / 'tomorrow' for a future epoch timestamp."""
    if not epoch:
        return ""
    left = epoch - time.time()
    if left <= 0:
        return "now"
    h, m = int(left // 3600), int((left % 3600) // 60)
    if h > 0:
        return f"in ~{h}h {m}m"
    return f"in ~{m}m"


def md_escape(s: str) -> str:
    """Escape Telegram legacy-Markdown special chars in user/worker text.

    BUG FIX: Instagram usernames like ``rat_tulhasan7`` contain an unpaired
    ``_``. Sent raw inside a ``parse_mode="Markdown"`` message, the Bot API
    rejects the WHOLE message ("can't parse entities") — so
    ``refresh_dashboard`` raised on every send and the dashboard (and its
    keyboard) was never delivered at all. Escape dynamic text before it is
    interpolated into any Markdown message.
    """
    return (
        str(s)
        .replace("\\", "\\\\")
        .replace("_", "\\_")
        .replace("*", "\\*")
        .replace("`", "\\`")
        .replace("[", "\\[")
    )


# ---------------------------------------------------------------------- API --
class ApiHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # keep Railway logs clean
        pass

    def _send(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def _authed_user(self):
        """Return the chat_id (str) for a valid worker token, else None."""
        token = self.headers.get("X-Worker-Token", "")
        return WORKER_TOKENS.get(token)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            return self._send(200, {"ok": True})
        if parsed.path == "/api/command":
            cid = self._authed_user()
            if not cid:
                return self._send(401, {"error": "bad worker token — re-link with /link"})
            st = user_state(int(cid))
            st["last_seen"] = time.time()
            save_state()
            cmd = COMMANDS.pop(cid, {"command": "idle"})
            # Credentials ride along with EVERY start command, one set per
            # profile (passwords live in memory only). They must NOT be
            # one-time: the worker keeps them only in process memory, so
            # after any worker restart the next Start has to re-deliver
            # them, or the worker runs with no logins at all.
            if cmd.get("command") == "start" and cid in SECRETS:
                profs = {}
                for n, sec in SECRETS[cid].items():
                    pst = st["profiles"].get(str(n))
                    if not pst:
                        continue
                    profs[str(n)] = {
                        "pr_login": pst.get("pr_login", ""),
                        "pr_password": sec.get("pr_password", ""),
                        "ig_username": pst.get("ig_username", ""),
                        "ig_password": sec.get("ig_password", ""),
                    }
                if profs:
                    cmd["credentials"] = {"profiles": profs}
                    cmd["credentials_one_time"] = True
            cmd.setdefault("settings", {})
            cmd["settings"].update(
                {
                    "batch_size": BATCH_SIZE,
                    "break_min_s": BREAK_MIN_S,
                    "break_max_s": BREAK_MAX_S,
                    "target_tasks": st.get("target_tasks", 0),
                }
            )
            return self._send(200, cmd)
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        data = self._read_json()
        if parsed.path == "/api/pair":
            cid = str(data.get("user_id", ""))
            code = str(data.get("pair_code", "")).strip()
            rec = PAIR_CODES.get(code)
            if not rec or rec["chat_id"] != cid or rec["expires"] < time.time():
                return self._send(403, {"error": "bad or expired pair code"})
            token = secrets.token_hex(16)
            WORKER_TOKENS[token] = cid
            del PAIR_CODES[code]
            st = user_state(int(cid))
            st["worker_linked"] = True
            save_state()
            PROGRESS_QUEUE.put(
                {"type": "worker_linked", "chat_id": int(cid)}
            )
            return self._send(200, {"ok": True, "worker_token": token})
        if parsed.path == "/api/ack":
            cid = self._authed_user()
            if not cid:
                return self._send(401, {"error": "bad worker token"})
            # The ack is only a receipt — credentials are deliberately NOT
            # deleted here (see the note in /api/command). Deleting them
            # on first ack left later Starts with nothing to send after
            # any worker restart.
            return self._send(200, {"ok": True})
        if parsed.path == "/api/heartbeat":
            cid = self._authed_user()
            if not cid:
                return self._send(401, {"error": "bad worker token"})
            st = user_state(int(cid))
            st["last_seen"] = time.time()
            save_state()
            return self._send(200, {"ok": True})
        if parsed.path == "/api/progress":
            cid = self._authed_user()
            if not cid:
                return self._send(401, {"error": "bad worker token"})
            data["chat_id"] = int(cid)
            PROGRESS_QUEUE.put(data)
            return self._send(200, {"ok": True})
        return self._send(404, {"error": "not found"})


def run_api_server() -> None:
    server = ThreadingHTTPServer((HOST, PORT), ApiHandler)
    print(f"API listening on {HOST}:{PORT}", flush=True)
    server.serve_forever()


# ---------------------------------------------------------------------- UI --
def dashboard_keyboard(st: dict) -> InlineKeyboardMarkup:
    """The dashboard keyboard. It ALWAYS carries the five main buttons —
    Start Task, Review, Add profile, Link PC worker, Disconnect — in every
    state, so the user can never end up on a dashboard with no buttons.
    (The Add-profile handler answers "All 10 profiles are set up" when the
    list is full; Link PC worker always issues a fresh pairing code.)"""
    stats = st["stats"]
    rows = [
        [InlineKeyboardButton("▶️ Start Task", callback_data="start_tasks")],
    ]
    if stats["status"] == "running":
        rows.append(
            [InlineKeyboardButton("⏹ Stop tasks", callback_data="stop_tasks")]
        )
    rows.append(
        [
            InlineKeyboardButton("📊 Review", callback_data="review"),
            InlineKeyboardButton("🎯 Target", callback_data="set_target"),
        ]
    )
    rows.append(
        [InlineKeyboardButton("➕ Add profile", callback_data="add_profile")]
    )
    rows.append(
        [InlineKeyboardButton("🔗 Link PC worker", callback_data="link_worker")]
    )
    rows.append(
        [
            InlineKeyboardButton("🌐 PR Social tasks", url=TASKS_URL),
            InlineKeyboardButton("❌ Disconnect", callback_data="disconnect"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def dashboard_text(st: dict) -> str:
    s = st["stats"]
    lines = ["**🤖 PR Social Task Bot — 10 profiles**\n"]
    # One line per configured profile.
    for n in configured_profiles(st):
        p = st["profiles"][str(n)]
        ps = p["stats"]
        verified = "✓" if ps.get("login_verified") else "…"
        lines.append(
            f"P{n} @{md_escape(p['ig_username'])}: {verified} {ps['tasks_done']} tasks • "
            f"{fmt_money(ps['on_review_usd'])} review • {fmt_money(ps['paid_usd'])} paid • {ps['status']}"
        )
    if not configured_profiles(st):
        lines.append("No profile set up yet — tap /start and follow the steps.")
    # Worker line
    if st.get("worker_linked"):
        ago = int(time.time() - st.get("last_seen", 0)) if st.get("last_seen") else None
        if ago is not None and ago < 120:
            lines.append(f"PC worker: online ✓ (last seen {ago}s ago)")
        else:
            lines.append("PC worker: linked, last seen a while ago — is it running?")
    else:
        lines.append("PC worker: not linked yet — tap “Link PC worker”.")
    lines.append("")
    status_map = {
        "idle": "Idle",
        "running": f"Running — Task {s['current_batch']}/{BATCH_SIZE} done",
        "break": f"On break — next batch {fmt_countdown(s['next_batch_at'])}",
        "blocked": "⛔ Instagram blocked — stopped for today",
        "stopped": "Stopped",
        "done": "Done — no tasks left",
    }
    lines.append(f"Status: {status_map.get(s['status'], s['status'])}")
    lines.append(f"Tasks done: {s['tasks_done']}  •  Failed: {s['failed']}")
    lines.append(
        f"On review: {fmt_money(s['on_review_usd'])}  •  Paid: {fmt_money(s['paid_usd'])}"
    )
    if s.get("block_info"):
        lines.append(f"\n⛔ {md_escape(s['block_info'])}")
    if s.get("next_batch_at") and s["status"] == "break":
        lines.append(f"Next batch {fmt_countdown(s['next_batch_at'])}.")
    lines.append("\n_Spare Instagram account only. Never share one account or one IP between users._")
    return "\n".join(lines)


async def safe_edit(query, text: str, reply_markup=None):
    try:
        await query.edit_message_text(
            text, reply_markup=reply_markup, parse_mode="Markdown"
        )
        return query.message.message_id
    except Exception:
        pass
    try:
        msg = await query.message.reply_text(
            text, reply_markup=reply_markup, parse_mode="Markdown"
        )
        return msg.message_id
    except Exception:
        return None


async def refresh_dashboard(bot, chat_id: int) -> None:
    st = user_state(chat_id)
    text = dashboard_text(st)
    kb = dashboard_keyboard(st)
    mid = st.get("dashboard_msg_id")
    if mid:
        # Edit the existing dashboard. If the edit fails for any reason,
        # fall through and send a fresh dashboard instead — never silently
        # drop it. Each attempt is tried as Markdown first, then as plain
        # text, so a Markdown parse problem can no longer swallow the
        # dashboard (and its keyboard) entirely.
        for kwargs in ({"parse_mode": "Markdown"}, {}):
            try:
                await bot.edit_message_text(
                    text,
                    chat_id=chat_id,
                    message_id=mid,
                    reply_markup=kb,
                    **kwargs,
                )
                return
            except Exception:
                continue
    for kwargs in ({"parse_mode": "Markdown"}, {}):
        try:
            msg = await bot.send_message(chat_id, text, reply_markup=kb, **kwargs)
            set_user(chat_id, {"dashboard_msg_id": msg.message_id})
            return
        except Exception:
            continue


def owner_ok(update: Update) -> bool:
    """Public bot: anyone may use it when ALLOWED_IDS is empty."""
    if ALLOWED_IDS:
        return update.effective_user.id in ALLOWED_IDS
    return True


async def guard(update: Update) -> bool:
    if owner_ok(update):
        return True
    if update.callback_query:
        await update.callback_query.answer("This bot is public.", show_alert=True)
    elif update.message:
        await update.message.reply_text("Sorry, this bot is private.")
    return False


WELCOME = (
    "**👋 PR Social Task Bot — 10 profiles**\n\n"
    "I do PR Social Instagram **Follow** and **Like** tasks for you — "
    "highest-paying task first, 19 tasks per batch, with a random "
    "1–1.5 hour break between batches, until no tasks are left.\n\n"
    "**How it works:**\n"
    "1️⃣ You give me the PR Social + Instagram logins for each profile "
    "(in this chat) — up to **10 profiles**.\n"
    "2️⃣ You run the small worker on your **own PC** — it opens one "
    "profile's Chrome at a time, that profile's server connects through "
    "its Chrome extension, and the work runs automatically in rotation. "
    "When one profile's batch is done, it closes that Chrome and opens "
    "the next profile's Chrome.\n"
    "3️⃣ You control it from here: ▶️ Start Task, 📊 Review (per-profile "
    "totals), ➕ Add profile.\n\n"
    "**⚠️ Use spare Instagram accounts, never your main one.** Instagram "
    "can block automated follows, and PR Social can refuse payment or ban "
    "the account. I never ask for your password in a group, and I never "
    "store passwords — they live in memory only, for first login.\n\n"
    "Tap **Start** below, or just send /start again."
)

# ----------------------------------------------------------------- handlers --
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    chat_id = update.effective_chat.id
    st = user_state(chat_id)
    # BUG FIX: the welcome message used to be sent with NO reply_markup, so
    # the user read "Tap Start below" with no buttons under it. The welcome
    # message itself now carries the dashboard keyboard.
    await update.message.reply_text(
        WELCOME, parse_mode="Markdown", reply_markup=dashboard_keyboard(st)
    )
    if not configured_profiles(st):
        set_user(chat_id, {"stage": "await_pr_login", "setup_profile": 1})
        await update.message.reply_text(
            "**Profile 1** — first, your **PR Social login** — send the PR Social email or username for this profile:"
        )
    else:
        await refresh_dashboard(context.bot, chat_id)


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if not await guard(update):
        return
    await query.answer()
    chat_id = update.effective_chat.id
    cid = str(chat_id)
    st = user_state(chat_id)
    data = query.data

    if data == "start_tasks":
        s = st["stats"]
        if s.get("blocked_until", 0) > time.time() and not any(
            st["profiles"][str(n)]["stats"].get("status") in ("running", "break", "idle")
            for n in configured_profiles(st)
        ):
            await query.answer(
                "Instagram blocked — stopped until tomorrow.", show_alert=True
            )
            return
        if not st.get("worker_linked"):
            await query.answer(
                "Link your PC worker first (button below).", show_alert=True
            )
            return
        if not configured_profiles(st):
            await query.answer("Give the logins first — send /start.", show_alert=True)
            return
        COMMANDS[cid] = {"command": "start"}
        for n in configured_profiles(st):
            ps = st["profiles"][str(n)]["stats"]
            if ps.get("status") in ("stopped", "idle"):
                ps["status"] = "running"
                ps["current_batch"] = 0
        recompute_totals(chat_id)
        save_state()
        await safe_edit(
            query,
            "▶️ Starting… the PC worker will run the 10 profiles one at a time in rotation.\n"
            "Live progress will appear here: Task 1/19, 2/19, …",
            dashboard_keyboard(st),
        )
        return

    if data == "stop_tasks":
        COMMANDS[cid] = {"command": "stop"}
        for n in configured_profiles(st):
            st["profiles"][str(n)]["stats"]["status"] = "stopped"
        recompute_totals(chat_id)
        save_state()
        await safe_edit(query, "⏹ Stop sent — the worker will finish the current task, then stop.", dashboard_keyboard(st))
        return

    if data.startswith("stop_p"):
        try:
            n = int(data[6:])
        except ValueError:
            return
        if str(n) not in st["profiles"]:
            return
        COMMANDS[cid] = {"command": "stop_profile", "profile": n}
        st["profiles"][str(n)]["stats"]["status"] = "stopped"
        recompute_totals(chat_id)
        save_state()
        await safe_edit(query, f"⏹ Stop sent for Profile {n} — it will finish the current task, then stop. The other profiles keep working.", dashboard_keyboard(st))
        return

    if data == "add_profile":
        nxt = next((n for n in range(1, 11) if not st["profiles"][str(n)].get("ig_username")), None)
        if nxt is None:
            await query.answer("All 10 profiles are set up.", show_alert=True)
            return
        set_user(chat_id, {"stage": "await_pr_login", "setup_profile": nxt})
        await query.message.reply_text(
            f"**Profile {nxt}** — send the PR Social email or username for this profile:"
        )
        return

    if data == "review":
        s = st["stats"]
        lines = ["**📊 Review — per profile**\n"]
        for n in configured_profiles(st):
            p = st["profiles"][str(n)]
            ps = p["stats"]
            lines.append(
                f"P{n} @{md_escape(p['ig_username'])}: {ps['tasks_done']} tasks, {ps['failed']} failed, "
                f"{fmt_money(ps['on_review_usd'])} on review, {fmt_money(ps['paid_usd'])} paid — {ps['status']}"
            )
            if ps.get("block_info"):
                lines.append(f"   ⛔ {md_escape(ps['block_info'])}")
        lines.append("")
        lines.append(f"**Total:** {s['tasks_done']} tasks • {fmt_money(s['on_review_usd'])} on review • {fmt_money(s['paid_usd'])} paid")
        if s.get("next_batch_at") and s["status"] == "break":
            lines.append(f"Next batch {fmt_countdown(s['next_batch_at'])}.")
        rows = [
            [InlineKeyboardButton(f"⏹ Stop P{n}", callback_data=f"stop_p{n}")]
            for n in configured_profiles(st)
            if st["profiles"][str(n)]["stats"]["status"] in ("running", "break")
        ]
        kb = InlineKeyboardMarkup(rows) if rows else None
        # Same Markdown-parse guard as the dashboard: never let a bad entity
        # drop the whole reply — retry as plain text.
        try:
            await query.message.reply_text("\n".join(lines), parse_mode="Markdown", reply_markup=kb)
        except Exception:
            await query.message.reply_text("\n".join(lines), reply_markup=kb)
        return

    if data == "set_target":
        set_user(chat_id, {"stage": "await_target"})
        await query.message.reply_text(
            "How many tasks in total should the bot do? Send a number "
            "(e.g. 100).\nSend **0** = keep going while tasks remain (no target)."
        )
        return

    if data == "link_worker":
        code = f"{random.randint(100000, 999999)}"
        PAIR_CODES[code] = {"chat_id": cid, "expires": time.time() + 600}
        await query.message.reply_text(
            "🔗 **Link your PC worker**\n\n"
            f"Your pairing code (valid 10 minutes): `{code}`\n\n"
            "On your PC, in the `pc-worker` folder, run:\n"
            "```\n"
            "python worker.py --pair " + code + "\n"
            "```\n"
            "The worker binds itself to YOUR Telegram account only. "
            "One worker install covers all 10 profiles on your PC — never "
            "share a worker, an IP, or an Instagram account between users.",
            parse_mode="Markdown",
        )
        return

    if data == "disconnect":
        SECRETS.pop(cid, None)
        COMMANDS.pop(cid, None)
        import copy

        fresh = copy.deepcopy(DEFAULT_USER)
        fresh["dashboard_msg_id"] = user_state(chat_id).get("dashboard_msg_id")
        USERS[cid] = fresh
        save_state()
        await query.message.reply_text(
            "Disconnected. Logins removed from memory. Send /start to set up again."
        )
        return


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await guard(update):
        return
    chat_id = update.effective_chat.id
    cid = str(chat_id)
    st = user_state(chat_id)
    text = (update.message.text or "").strip()
    stage = st.get("stage", "new")
    n = int(st.get("setup_profile") or 1)
    prof = st["profiles"][str(n)]

    if stage == "await_pr_login":
        prof["pr_login"] = text
        set_user(chat_id, {"stage": "await_pr_pass"})
        await update.message.reply_text(
            f"**Profile {n}** — now send the **PR Social password** for this profile.\n"
            "⚠️ I will delete this message right away and keep the password "
            "in memory only — never in code or files."
        )
        return

    if stage == "await_pr_pass":
        SECRETS.setdefault(cid, {}).setdefault(str(n), {})["pr_password"] = text
        try:
            await update.message.delete()
        except Exception:
            pass
        set_user(chat_id, {"stage": "await_ig_login"})
        await update.message.reply_text(
            f"PR Social login saved ✓ for Profile {n} (password deleted from chat).\n"
            f"Now the **Instagram username** for Profile {n} (spare account):"
        )
        return

    if stage == "await_ig_login":
        prof["ig_username"] = text.lstrip("@")
        set_user(chat_id, {"stage": "await_ig_pass"})
        await update.message.reply_text(
            f"**Profile {n}** — now send the **Instagram password** for this profile.\n"
            "⚠️ I will delete this message right away — memory only, never stored."
        )
        return

    if stage == "await_ig_pass":
        SECRETS.setdefault(cid, {}).setdefault(str(n), {})["ig_password"] = text
        try:
            await update.message.delete()
        except Exception:
            pass
        set_user(chat_id, {"stage": "ready"})
        save_state()
        more = "Tap ➕ Add profile to add Profile {} next.".format(n + 1) if n < 10 else "All 10 profiles are set up."
        await update.message.reply_text(
            f"Instagram login saved ✓ for Profile {n} (password deleted from chat).\n\n"
            f"{more}\n"
            "Next: link your PC worker (button below), then tap ▶️ Start Task.\n"
            "The worker will verify the logins in a real browser and show:\n"
            "PR Social: logged in ✓\nInstagram: logged in ✓"
        )
        await refresh_dashboard(context.bot, chat_id)
        return

    if stage == "await_target":
        try:
            n = max(0, int(text))
        except ValueError:
            await update.message.reply_text("Send a number, e.g. 100, or 0 for no target.")
            return
        set_user(chat_id, {"stage": "ready", "target_tasks": n})
        await update.message.reply_text(
            f"Target set: {'no target — until tasks run out' if n == 0 else f'{n} tasks total'}."
        )
        await refresh_dashboard(context.bot, chat_id)
        return

    # Any other text: show the dashboard.
    await refresh_dashboard(context.bot, chat_id)


# ------------------------------------------------------------ progress pump --
async def progress_pump(app: Application) -> None:
    """Drain worker progress events (from the API thread) and message users."""
    while True:
        try:
            ev = PROGRESS_QUEUE.get(timeout=3)
        except queue.Empty:
            await asyncio.sleep(0.5)
            continue
        chat_id = ev.get("chat_id")
        if not chat_id:
            continue
        st = user_state(chat_id)
        etype = ev.get("event")
        # Per-profile event? (Older worker events have no "profile" -> 1.)
        try:
            pn = int(ev.get("profile") or 1)
        except (TypeError, ValueError):
            pn = 1
        prof = st["profiles"].get(str(pn)) or st["profiles"]["1"]
        s = prof["stats"]
        tag = f"[P{pn}] " if pn else ""

        if etype == "worker_linked":
            await app.bot.send_message(
                chat_id,
                "🔗 PC worker linked ✓ — it runs on YOUR computer, YOUR Wi-Fi, YOUR Instagram accounts (10 profiles).",
            )
            await refresh_dashboard(app.bot, chat_id)

        elif etype == "login_ok":
            s["login_verified"] = True
            recompute_totals(chat_id)
            save_state()
            await app.bot.send_message(
                chat_id,
                f"{tag}PR Social: logged in ✓\n{tag}Instagram: logged in ✓",
            )
            await refresh_dashboard(app.bot, chat_id)

        elif etype == "login_failed":
            s["status"] = "stopped"
            recompute_totals(chat_id)
            save_state()
            await app.bot.send_message(
                chat_id,
                f"❌ {tag}Login failed: {ev.get('detail', 'check the logins and try again.')}\n"
                "This profile stopped — it will NOT retry the password again and again.\n"
                "Send /start to give the logins again.",
            )

        elif etype == "task":
            s["tasks_done"] = ev.get("tasks_done", s["tasks_done"])
            s["current_batch"] = ev.get("batch_done", s["current_batch"])
            s["on_review_usd"] = ev.get("on_review_usd", s["on_review_usd"])
            s["failed"] = ev.get("failed", s["failed"])
            s["last_task_at"] = time.time()
            s["status"] = "running"
            recompute_totals(chat_id)
            save_state()
            # Live counter: update the dashboard text, no spam message.
            await refresh_dashboard(app.bot, chat_id)

        elif etype == "batch":
            s["batches_done"] = ev.get("batches_done", s["batches_done"])
            s["status"] = "break"
            s["next_batch_at"] = ev.get("next_batch_at", 0)
            s["paid_usd"] = ev.get("paid_usd", s["paid_usd"])
            recompute_totals(chat_id)
            save_state()
            await app.bot.send_message(
                chat_id,
                f"✅ {tag}Batch done: {ev.get('done', 0)}/{BATCH_SIZE} tasks, "
                f"{ev.get('failed', 0)} failed.\n"
                f"Next turn for this profile {fmt_countdown(s['next_batch_at'])} — "
                "the worker moves on to the next profile now.",
            )
            await refresh_dashboard(app.bot, chat_id)

        elif etype == "done":
            s["status"] = "done"
            recompute_totals(chat_id)
            save_state()
            await app.bot.send_message(
                chat_id,
                f"🏁 {tag}No tasks left for this profile.\n"
                f"Profile total: {s['tasks_done']} tasks, "
                f"On review {fmt_money(s['on_review_usd'])}, "
                f"Paid {fmt_money(s['paid_usd'])}.",
            )
            await refresh_dashboard(app.bot, chat_id)

        elif etype == "blocked":
            s["status"] = "blocked"
            s["block_info"] = ev.get("detail", "Instagram action block detected.")
            until = ev.get("blocked_until", 0)
            s["blocked_until"] = until
            recompute_totals(chat_id)
            save_state()
            when = ""
            if until:
                dt = datetime.fromtimestamp(until, tz=timezone.utc).astimezone()
                when = f"\nNext try: {dt.strftime('%Y-%m-%d %H:%M')}."
            await app.bot.send_message(
                chat_id,
                f"⛔ {tag}Instagram action block — this profile stops for today, "
                f"the other profiles keep working.\n"
                f"{s['block_info']}{when}",
            )
            await refresh_dashboard(app.bot, chat_id)

        elif etype == "verify_failed":
            s["status"] = "stopped"
            recompute_totals(chat_id)
            save_state()
            await app.bot.send_message(
                chat_id,
                f"⚠️ {tag}Verify keeps failing ({ev.get('detail', '')}). "
                "This profile stopped — running further is useless until this is fixed.",
            )

        elif etype == "stopped":
            s["status"] = "stopped"
            recompute_totals(chat_id)
            save_state()
            await app.bot.send_message(chat_id, f"⏹ {tag}Stopped: {ev.get('detail', '')}")
            await refresh_dashboard(app.bot, chat_id)

        elif etype == "checkpoint":
            s["status"] = "stopped"
            recompute_totals(chat_id)
            save_state()
            await app.bot.send_message(
                chat_id,
                f"🛑 {tag}Instagram asked for a verification code / checkpoint — "
                "this profile stopped immediately. Open Instagram yourself, finish "
                "the check, then start again tomorrow. The other profiles keep working.",
            )

        elif etype == "log":
            # Plain log lines from the worker (already in the log file too).
            pass


async def post_init(app: Application) -> None:
    # Load persisted (non-secret) state, then start the API + pump.
    global USERS
    USERS = load_state()
    threading.Thread(target=run_api_server, daemon=True).start()
    asyncio.create_task(progress_pump(app))
    print("Telegram bot starting…", flush=True)


def main():
    if not TELEGRAM_TOKEN:
        raise SystemExit("Set TELEGRAM_BOT_TOKEN in Railway Variables (or .env).")
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.run_polling()


if __name__ == "__main__":
    main()
