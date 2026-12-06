# PR Social Instagram Task Bot — PC worker (10 profiles)
# ========================================================
# Runs on the USER'S OWN computer (own Wi-Fi / IP, own Instagram accounts).
# Headed Chromium via Playwright, one persistent browser profile PER
# PROFILE (10 profiles = 10 independent agents on one PC).
#
# How it works (exactly as the user described it):
#   1. The PC is on and the worker is running (it starts itself when
#      Windows starts — see install-autostart.bat).
#   2. The worker OPENS a Chrome profile (browser-profiles/profile-N).
#      Chrome does NOT need to be open beforehand — the worker opens it.
#   3. That profile's server is connected by the CHROME EXTENSION inside
#      that profile (NOT a VPN, NOT a proxy setting in code). The extension
#      is installed once in that profile's browser window and stays saved
#      there; it connects the same server every time that profile opens.
#   4. The Telegram bot starts the run; tasks run automatically.
#   5. When one profile's batch is done, the worker CLOSES that Chrome
#      and OPENS the next profile's Chrome — same way, through all 10
#      profiles, fully automatic. While profile 1 is on its break, the
#      worker works on the others; when profile 1's break is over, its
#      turn comes again. The user never opens or closes Chrome by hand.
#
# Per profile (independent — nothing is shared between profiles):
#   - Own browser profile folder, own Instagram account (spare only),
#     own PR Social login, own server/IP, own stats, own stop rules.
#   - Highest-paying task first, sorted PURELY by reward amount
#     (a higher-paying Like beats a lower-paying Follow and vice versa;
#     the task TYPE never influences the order).
#   - 19 tasks per batch, then a RANDOM break of 1 to 1.5 hours,
#     then the next batch — until no tasks are left. The final batch
#     does whatever remains (e.g. 6 tasks left -> do those 6 and stop).
#   - Stops for the day on an Instagram action block, immediately on a
#     verification code / checkpoint, and when Verify keeps failing.
#     A block stops ONLY that profile — the other 9 keep working.
#
# What it NEVER does: post, unfollow, like/comment outside tasks, switch
# accounts mid-run, use a VPN/proxy, run headless, or write passwords
# anywhere. Passwords from the Telegram bot live in memory only.
#
# Install:  pip install -r requirements.txt
#           python -m playwright install chromium
# Run:      python worker.py --pair 123456        (first time only)
#           python worker.py                       (after that)
# Probe:    python worker.py --probe [--profile N]  (open a profile's
#           tasks page and list the buttons it can see — use this if a
#           selector needs fixing)
#
# Logs: pr-social-bot.log in this folder (one line per task).
# Per-profile state: profiles-state.json (tasks, $, breaks, blocks).

import argparse
import json
import logging
import math
import os
import random
import re
import sys
import time
import urllib.request
import urllib.error
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

# ------------------------------------------------------------------ config --
API_URL = os.environ.get("RAILWAY_API_URL", "").rstrip("/")
TELEGRAM_USER_ID = os.environ.get("TELEGRAM_USER_ID", "")
WORKER_TOKEN_FILE = Path(__file__).with_name(".worker_token")
PROFILE_DIR = os.environ.get("PROFILE_DIR", str(Path(__file__).with_name("browser-profile")))
LOG_FILE = os.environ.get("LOG_FILE", str(Path(__file__).with_name("pr-social-bot.log")))
IG_USERNAME = os.environ.get("IG_USERNAME", "rat_ulhasan7")
# 10 profiles — see profiles.json (one entry per profile).
PROFILES_FILE = os.environ.get("PROFILES_FILE", str(Path(__file__).with_name("profiles.json")))
PROFILES_BASE_DIR = Path(__file__).with_name("browser-profiles")
PROFILE_STATE_FILE = Path(__file__).with_name("profiles-state.json")
BATCH_SIZE = int(os.environ.get("BATCH_SIZE", "19"))
BREAK_MIN_S = int(os.environ.get("BREAK_MIN_S", "3600"))    # 1 hour
BREAK_MAX_S = int(os.environ.get("BREAK_MAX_S", "5400"))    # 1.5 hours
POLL_MIN_S = 15
POLL_MAX_S = 25

# ------------------------------------------------------------ profile config --
DEFAULT_PROFILE = {
    "enabled": True,
    "ig_username": "",
    "pr_login": "",
    # Server for this profile — connected by the Chrome extension inside
    # this profile's browser (NOT a VPN, NOT a proxy setting in code).
    # Put the server address here as a reminder, e.g. "server-1.example.com".
    "server": "",
    # Optional: folder of an unpacked Chrome extension to auto-load into
    # this profile's browser (leave empty to install it by hand once —
    # it stays saved in the profile folder afterwards).
    "extension_path": "",
    # Optional: use an existing Chrome profile folder instead of
    # browser-profiles/profile-N (leave empty for the default).
    "profile_dir": "",
}


def load_profiles() -> list:
    """Load the 10 profiles from profiles.json (placeholders if missing)."""
    try:
        data = json.loads(Path(PROFILES_FILE).read_text())
        entries = data if isinstance(data, list) else data.get("profiles", [])
    except Exception:
        entries = []
    profiles = []
    for i in range(1, 11):
        cfg = dict(DEFAULT_PROFILE)
        if i - 1 < len(entries) and isinstance(entries[i - 1], dict):
            cfg.update({k: v for k, v in entries[i - 1].items() if k in DEFAULT_PROFILE})
        cfg["number"] = i
        profiles.append(cfg)
    return profiles


def profile_dir(cfg: dict) -> str:
    if (cfg.get("profile_dir") or "").strip():
        return cfg["profile_dir"]
    return str(PROFILES_BASE_DIR / f"profile-{cfg['number']}")


def load_profile_state() -> dict:
    try:
        return json.loads(PROFILE_STATE_FILE.read_text())
    except Exception:
        return {}


def save_profile_state(state: dict) -> None:
    try:
        PROFILE_STATE_FILE.write_text(json.dumps(state, indent=2))
    except Exception:
        pass

PR_SOCIAL = "https://pr.social"
TASKS_URL = "https://pr.social/tasks"
IG_HOME = "https://www.instagram.com/"

# Rewards seen so far: Follow $0.0019-$0.0021, Like $0.0009, some $0.0039.
REWARD_RE = re.compile(r"\$(\d+\.\d+)")
BLOCK_RES = [
    r"try again later",
    r"action blocked",
    r"temporarily blocked",
    r"we restrict certain activity",
    r"we limit how often you can do certain things",
]
CHECKPOINT_RES = [
    r"checkpoint",
    r"verify your account",
    r"confirm your identity",
    r"suspicious login attempt",
    r"enter the.*code",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("pr-social-worker")


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- API client --
def api(method: str, path: str, body: dict | None = None, token: str | None = None) -> dict:
    if not API_URL:
        raise RuntimeError("RAILWAY_API_URL is not set — copy .env.example to .env first.")
    req = urllib.request.Request(
        API_URL + path,
        method=method,
        data=json.dumps(body or {}).encode() if method == "POST" else None,
        headers={
            "Content-Type": "application/json",
            **({"X-Worker-Token": token} if token else {}),
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read() or b"{}")
        except Exception:
            return {"error": f"HTTP {e.code}"}
    except Exception as e:
        return {"error": str(e)}


def load_token() -> str:
    try:
        return WORKER_TOKEN_FILE.read_text().strip()
    except Exception:
        return ""


def save_token(token: str) -> None:
    WORKER_TOKEN_FILE.write_text(token)


def pair(code: str) -> str:
    res = api("POST", "/api/pair", {"user_id": int(TELEGRAM_USER_ID), "pair_code": code})
    if not res.get("ok"):
        raise SystemExit(f"Pairing failed: {res.get('error', res)}")
    save_token(res["worker_token"])
    log.info("Paired ✓ — this worker now belongs to Telegram user %s only.", TELEGRAM_USER_ID)
    return res["worker_token"]


def post_progress(token: str, event: dict) -> None:
    api("POST", "/api/progress", event, token=token)


# ------------------------------------------------------------- human helpers --
def rsleep(a: float, b: float) -> None:
    """Random sleep between a and b seconds — never a fixed delay."""
    time.sleep(random.uniform(a, b))


def human_click(page, locator, description: str = "button") -> bool:
    """Scroll to an element, move the mouse in a curve, click a random
    point inside it — like a person, never straight to the center."""
    try:
        locator.first.scroll_into_view_if_needed(timeout=8000)
        rsleep(0.4, 1.0)
        box = locator.first.bounding_box(timeout=8000)
        if not box:
            return False
        x = box["x"] + random.uniform(0.15, 0.85) * box["width"]
        y = box["y"] + random.uniform(0.2, 0.8) * box["height"]
        # Curved mouse move in small steps.
        cur = page.mouse  # noqa: F841 (kept for clarity)
        steps = random.randint(6, 12)
        start_x, start_y = random.uniform(100, 500), random.uniform(100, 400)
        page.mouse.move(start_x, start_y)
        for i in range(1, steps + 1):
            t = i / steps
            mx = start_x + (x - start_x) * t + random.uniform(-14, 14) * math.sin(t * 3.14)
            my = start_y + (y - start_y) * t + random.uniform(-10, 10) * math.sin(t * 3.14)
            page.mouse.move(mx, my)
            time.sleep(random.uniform(0.01, 0.04))
        rsleep(0.15, 0.5)
        page.mouse.click(x, y)
        log.info("Clicked %s", description)
        return True
    except Exception as e:
        log.warning("Click failed (%s): %s", description, e)
        return False


def human_type(locator, text: str) -> None:
    """Type like a person — a little at a time, uneven speed."""
    locator.first.click()
    rsleep(0.3, 0.7)
    for ch in text:
        locator.first.type(ch, delay=random.uniform(30, 120))
        if random.random() < 0.06:
            time.sleep(random.uniform(0.2, 0.5))


def page_text(page) -> str:
    try:
        return (page.content() or "").lower()
    except Exception:
        return ""


def visible_text(page) -> str:
    """Visible page text (what a person actually sees) — never raw HTML.
    Instagram/PR pages ship JS bundles whose source contains phrases like
    'suspicious login attempt', 'verify your account' and 'try again
    later'; matching raw HTML makes a plain login page look like a
    checkpoint/block and aborts the login wait after seconds."""
    try:
        return (page.locator("body").inner_text(timeout=8000) or "").lower()
    except Exception:
        return page_text(page)


def detect_block(page) -> str | None:
    """Return the block message if Instagram/PR Social shows one."""
    text = visible_text(page)
    for pat in BLOCK_RES:
        m = re.search(pat, text)
        if m:
            return m.group(0)
    return None


def detect_checkpoint(page) -> str | None:
    text = visible_text(page)
    for pat in CHECKPOINT_RES:
        m = re.search(pat, text)
        if m:
            return m.group(0)
    return None


def parse_money(text: str) -> float | None:
    m = REWARD_RE.search(text or "")
    return float(m.group(1)) if m else None


# ------------------------------------------------------------- login helpers --
def pr_logged_in(page) -> bool:
    """True only if the tasks page shows tasks WITHOUT a login form.
    The logged-out login page itself contains the word 'task' (e.g. the
    'Tasks done' stats), so a bare word check calls a logged-out page
    logged in and skips the login entirely."""
    try:
        page.goto(TASKS_URL, wait_until="domcontentloaded", timeout=30000)
        rsleep(2, 4)
        if page.locator('input[type="password"]').count():
            return False
        return "task" in page_text(page)
    except Exception as e:
        log.warning("PR login check failed: %s", e)
        return False


def pr_currently_logged_in(page) -> bool:
    """PR login state of the CURRENT page, without navigating — so a user
    logging in by hand is not interrupted by a reload every 10 seconds."""
    try:
        if page.locator('input[type="password"]').count():
            return False
        return "task" in visible_text(page)
    except Exception:
        return False


def pr_login(page, email: str, password: str) -> bool:
    """Log in to PR Social. If no credentials are given, open the login
    page and wait for the user to type them in the real browser window."""
    for url in (f"{PR_SOCIAL}/login", f"{PR_SOCIAL}/signin", PR_SOCIAL):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=30000)
            rsleep(2, 3)
            break
        except Exception:
            continue
    if pr_logged_in(page):
        return True
    if email and password:
        try:
            email_box = page.locator('input[type="email"], input[name*="email" i], input[placeholder*="mail" i]').first
            pass_box = page.locator('input[type="password"]').first
            if email_box.count() and pass_box.count():
                human_type(email_box, email)
                human_type(pass_box, password)
                rsleep(0.5, 1.2)
                btn = page.locator('button[type="submit"], button:has-text("Log in"), button:has-text("Login"), button:has-text("Sign in")').first
                human_click(page, btn, "PR Social login button")
                rsleep(3, 5)
        except Exception as e:
            log.warning("PR auto-login failed: %s", e)
    else:
        log.info("No PR Social credentials from Telegram — log in by hand in the browser window (10 min).")
    # Wait for the user / auto-login to finish (up to 10 minutes).
    # No navigation here: reloading would wipe what the user is typing.
    for _ in range(60):
        if pr_currently_logged_in(page):
            return True
        time.sleep(10)
    return False


def ig_logged_in(page) -> bool:
    """True only if Instagram shows no login form (no password field).
    A raw-HTML word check is unreliable here: a logged-in page's scripts
    contain 'log in'/'password' strings, and a logged-out page's scripts
    contain checkpoint phrases."""
    try:
        page.goto(IG_HOME, wait_until="domcontentloaded", timeout=30000)
        rsleep(2, 4)
        if page.locator('input[name="password"]').count():
            return False
        return True
    except Exception as e:
        log.warning("IG login check failed: %s", e)
        return False


def ig_currently_logged_in(page) -> bool:
    """Instagram login state of the CURRENT page, without navigating — so
    a user logging in by hand is not interrupted by a reload."""
    try:
        if "accounts/login" in (page.url or "").lower():
            return False
        if page.locator('input[name="password"]').count():
            return False
        txt = visible_text(page)
        if "log in" in txt and "password" in txt:
            return False
        return True
    except Exception:
        return False


def ig_login(page, username: str, password: str) -> bool:
    """Log in to Instagram (spare account). Same manual fallback as above."""
    try:
        page.goto("https://www.instagram.com/accounts/login/", wait_until="domcontentloaded", timeout=30000)
        rsleep(2, 3)
    except Exception:
        pass
    if ig_logged_in(page):
        return True
    if username and password:
        try:
            user_box = page.locator('input[name="username"]').first
            pass_box = page.locator('input[name="password"]').first
            if user_box.count() and pass_box.count():
                human_type(user_box, username)
                human_type(pass_box, password)
                rsleep(0.5, 1.0)
                btn = page.locator('button[type="submit"]').first
                human_click(page, btn, "Instagram login button")
                rsleep(4, 6)
                # Dismiss "Save login info" / "Turn on notifications".
                for label in ("Not Now", "Not now"):
                    try:
                        b = page.locator(f'button:has-text("{label}")').first
                        if b.count():
                            human_click(page, b, f"Instagram '{label}'")
                    except Exception:
                        pass
        except Exception as e:
            log.warning("IG auto-login failed: %s", e)
    else:
        log.info("No Instagram credentials from Telegram — log in by hand in the browser window (10 min).")
    # Wait for the user / auto-login to finish (up to 10 minutes).
    # No navigation here, and a checkpoint does NOT end the wait: the
    # user is at the browser and may finish the check by hand.
    checkpoint_noted = False
    for _ in range(60):
        if detect_checkpoint(page):
            if not checkpoint_noted:
                log.info("Instagram is showing a verification/checkpoint — finish it by hand in the browser window; still waiting the full 10 minutes.")
                checkpoint_noted = True
        elif ig_currently_logged_in(page):
            return True
        time.sleep(10)
    return False


def read_balance(page) -> float | None:
    """Best effort: read the PR Social balance/earnings figure, if the
    page shows one. Returns None when it cannot be found."""
    try:
        page.goto(PR_SOCIAL, wait_until="domcontentloaded", timeout=30000)
        rsleep(2, 3)
        text = page.locator("body").inner_text(timeout=10000)
        for label in ("balance", "earnings", "wallet"):
            m = re.search(label + r"[^$]{0,40}\$(\d+\.\d+)", text, re.I)
            if m:
                return float(m.group(1))
    except Exception:
        pass
    return None


# -------------------------------------------------------------- task parsing --
def find_task_cards(page) -> list[dict]:
    """Read the PR Social tasks page and return tasks sorted PURELY by
    reward, highest first. The task TYPE never influences the order —
    a higher-paying Like comes before a lower-paying Follow, and vice
    versa. Only the reward amount decides."""
    page.goto(TASKS_URL, wait_until="domcontentloaded", timeout=30000)
    rsleep(2, 4)
    cards: list[dict] = []

    # Strategy 1: elements that look like task cards.
    locators = [
        "a[href*='task']",
        "[data-task-id]",
        ".task-card",
        ".task-item",
        "[class*='task']",
    ]
    seen_texts: set[str] = set()
    for sel in locators:
        try:
            els = page.locator(sel)
            for i in range(min(els.count(), 60)):
                try:
                    el = els.nth(i)
                    txt = el.inner_text(timeout=3000)
                except Exception:
                    continue
                reward = parse_money(txt)
                low = txt.lower()
                if reward is None or ("follow" not in low and "like" not in low):
                    continue
                if txt in seen_texts:
                    continue
                seen_texts.add(txt)
                # Kind rule: the word that appears first in the card wins.
                kind = "follow" if "follow" in low else "like"
                if "like" in low and "follow" in low:
                    kind = "follow" if low.index("follow") < low.index("like") else "like"
                cards.append({"reward": reward, "kind": kind, "text": txt, "selector": sel, "index": i})
        except Exception:
            continue

    # Strategy 2 (fallback): any button/link whose text holds a reward.
    if not cards:
        try:
            els = page.locator("button, a")
            for i in range(min(els.count(), 200)):
                try:
                    txt = els.nth(i).inner_text(timeout=2000)
                except Exception:
                    continue
                reward = parse_money(txt)
                low = txt.lower()
                if reward is None or ("follow" not in low and "like" not in low):
                    continue
                kind = "follow" if "follow" in low else "like"
                if "like" in low and "follow" in low:
                    kind = "follow" if low.index("follow") < low.index("like") else "like"
                if txt not in seen_texts:
                    seen_texts.add(txt)
                    cards.append({"reward": reward, "kind": kind, "text": txt, "selector": "button, a", "index": i})
        except Exception:
            pass

    # PURE reward sort — highest first. Type plays no part.
    cards.sort(key=lambda c: c["reward"], reverse=True)
    return cards


def open_task(page, card: dict) -> bool:
    """Click the chosen task card so its detail / Start button shows."""
    try:
        els = page.locator(card["selector"])
        el = els.nth(card["index"])
        el.scroll_into_view_if_needed(timeout=8000)
        rsleep(0.5, 1.0)
        human_click(page, el, f"task card ({card['kind']} ${card['reward']})")
        rsleep(2, 3)
        return True
    except Exception as e:
        log.warning("Could not open task card: %s", e)
        return False


def instagram_target(page) -> str | None:
    """Find the Instagram profile/post link on the open PR Social task."""
    try:
        links = page.locator("a[href*='instagram.com']")
        for i in range(links.count()):
            href = links.nth(i).get_attribute("href")
            if href and "instagram.com" in href:
                return href
    except Exception:
        pass
    return None


# ------------------------------------------------------------ task execution --
def do_follow(pr_page, ig_page, card: dict) -> dict:
    """Follow task: open the Instagram profile, tap Follow, wait until the
    button says Following (6-9 seconds), go back and tap Check on PR
    Social (12-15 seconds). Returns result info."""
    result = {"kind": "follow", "reward": card["reward"], "username": "", "followed": False, "verified": False}
    target = instagram_target(pr_page)
    if not target:
        log.warning("Follow task: no Instagram link found on the task page.")
        return result
    result["username"] = target.rstrip("/").split("/")[-1].split("?")[0]

    ig_page.goto(target, wait_until="domcontentloaded", timeout=30000)
    rsleep(2, 3)
    if detect_checkpoint(ig_page):
        result["checkpoint"] = True
        return result
    block = detect_block(ig_page)
    if block:
        result["block"] = block
        return result

    follow_btn = ig_page.locator('button:has-text("Follow")').first
    following_btn = ig_page.locator('button:has-text("Following")').first
    try:
        if following_btn.count():
            log.info("@%s already followed — skipping the follow step.", result["username"])
            result["followed"] = True
        elif follow_btn.count():
            human_click(ig_page, follow_btn, f"Follow @{result['username']}")
            # 6-9 seconds for the follow action, as specified.
            rsleep(6, 9)
            for _ in range(10):
                if ig_page.locator('button:has-text("Following")').count():
                    result["followed"] = True
                    break
                time.sleep(1)
    except Exception as e:
        log.warning("Follow step failed: %s", e)

    block = detect_block(ig_page)
    if block:
        result["block"] = block
        return result
    if detect_checkpoint(ig_page):
        result["checkpoint"] = True
        return result

    # Back on PR Social: tap Check (12-15 seconds).
    pr_page.bring_to_front()
    rsleep(1, 2)
    check_btn = pr_page.locator('button:has-text("Check")').first
    if human_click(pr_page, check_btn, "Check button"):
        rsleep(12, 15)
        txt = page_text(pr_page)
        if "on review" in txt:
            result["verified"] = True
    return result


def do_like(pr_page, ig_page, card: dict) -> dict:
    """Like task: open the post, tap the heart until it is filled, go
    back and tap 'Check my like' on PR Social. Returns result info."""
    result = {"kind": "like", "reward": card["reward"], "username": "", "followed": False, "verified": False}
    target = instagram_target(pr_page)
    if not target:
        log.warning("Like task: no Instagram link found on the task page.")
        return result
    result["username"] = target.rstrip("/").split("/")[-1].split("?")[0]

    ig_page.goto(target, wait_until="domcontentloaded", timeout=30000)
    rsleep(2, 3)
    if detect_checkpoint(ig_page):
        result["checkpoint"] = True
        return result
    block = detect_block(ig_page)
    if block:
        result["block"] = block
        return result

    try:
        heart = ig_page.locator('[aria-label="Like"]').first
        if heart.count():
            human_click(ig_page, heart, "heart (Like)")
            rsleep(6, 9)
            result["followed"] = True  # "action done" for a Like task
        else:
            like_btn = ig_page.locator('button:has-text("Like")').first
            if like_btn.count():
                human_click(ig_page, like_btn, "Like button")
                rsleep(6, 9)
                result["followed"] = True
    except Exception as e:
        log.warning("Like step failed: %s", e)

    block = detect_block(ig_page)
    if block:
        result["block"] = block
        return result
    if detect_checkpoint(ig_page):
        result["checkpoint"] = True
        return result

    pr_page.bring_to_front()
    rsleep(1, 2)
    check_btn = pr_page.locator('button:has-text("Check my like"), button:has-text("Check")').first
    if human_click(pr_page, check_btn, "'Check my like' button"):
        rsleep(12, 15)
        txt = page_text(pr_page)
        if "on review" in txt:
            result["verified"] = True
    return result


# ------------------------------------------------------------------- runner --
class ProfileRunner:
    """One profile = one independent agent (own browser, own accounts,
    own server, own stats, own stop rules). Nothing is shared with the
    other profiles."""

    def __init__(self, token: str, number: int, cfg: dict, saved: dict | None = None):
        self.token = token
        self.number = number
        self.cfg = cfg
        saved = saved or {}
        self.tasks_done = saved.get("tasks_done", 0)
        self.failed = saved.get("failed", 0)
        self.on_review_usd = saved.get("on_review_usd", 0.0)
        self.paid_usd = saved.get("paid_usd", 0.0)
        self.batches_done = saved.get("batches_done", 0)
        self.verify_fail_streak = 0
        self.stopped = False       # stopped for today / by the user (this profile only)
        self.no_tasks = False      # no tasks left for this profile
        self.blocked_until = saved.get("blocked_until", 0)
        self.next_available_at = saved.get("next_available_at", 0)
        self.status = saved.get("status", "idle")

    def snapshot(self) -> dict:
        return {
            "tasks_done": self.tasks_done,
            "failed": self.failed,
            "on_review_usd": self.on_review_usd,
            "paid_usd": self.paid_usd,
            "batches_done": self.batches_done,
            "blocked_until": self.blocked_until,
            "next_available_at": self.next_available_at,
            "status": self.status,
        }

    def progress(self, event: dict) -> None:
        event["profile"] = self.number
        post_progress(self.token, event)

    def run_one_batch(self, pr_page, ig_page) -> tuple[int, int]:
        batch_done = 0
        batch_failed = 0
        for n in range(1, BATCH_SIZE + 1):
            if self.stopped:
                break
            t0 = time.time()
            cards = find_task_cards(pr_page)
            if not cards:
                log.info("No tasks on the page right now.")
                break
            card = cards[0]  # highest reward first (pure reward sort)
            if not open_task(pr_page, card):
                batch_failed += 1
                continue
            if card["kind"] == "follow":
                res = do_follow(pr_page, ig_page, card)
            else:
                res = do_like(pr_page, ig_page, card)

            if res.get("checkpoint"):
                self.progress({"event": "checkpoint"})
                log.info("Profile %d: Instagram checkpoint — stopping immediately.", self.number)
                self.stopped = True
                self.status = "stopped"
                break
            if res.get("block"):
                until = next_day_midnight()
                self.blocked_until = until
                self.progress({"event": "blocked", "detail": f"Instagram says: “{res['block']}” (detected {now_str()}).",
                               "blocked_until": until})
                log.info("Profile %d: Instagram block (%s) — stopping for today.", self.number, res["block"])
                self.stopped = True
                self.status = "blocked"
                break

            # Pad the task out to a randomized 18-25 second total.
            spent = time.time() - t0
            want = random.uniform(18, 25)
            if spent < want:
                time.sleep(want - spent)
            total_s = round(time.time() - t0, 1)

            if res.get("verified"):
                self.tasks_done += 1
                batch_done += 1
                self.on_review_usd += res["reward"]
                self.verify_fail_streak = 0
            else:
                self.failed += 1
                batch_failed += 1
                self.verify_fail_streak += 1

            line = (f"Task {batch_done + batch_failed}/{BATCH_SIZE} | "
                    f"{res['kind']} @{res.get('username', '?')} | "
                    f"action={'yes' if res.get('followed') else 'no'} | "
                    f"verified={'yes' if res.get('verified') else 'no'} | "
                    f"${res['reward']:.4f} | {total_s}s")
            log.info(line)
            self.progress({
                "event": "task",
                "n": batch_done + batch_failed,
                "kind": res["kind"],
                "username": res.get("username", "?"),
                "followed": bool(res.get("followed")),
                "verified": bool(res.get("verified")),
                "reward": res["reward"],
                "tasks_done": self.tasks_done,
                "batch_done": batch_done + batch_failed,
                "on_review_usd": self.on_review_usd,
                "failed": self.failed,
            })

            if self.verify_fail_streak >= 3:
                self.progress({"event": "verify_failed",
                               "detail": "3 tasks in a row failed verification."})
                log.info("Profile %d: Verify keeps failing — stopping.", self.number)
                self.stopped = True
                self.status = "stopped"
                break
        return batch_done, batch_failed


def next_day_midnight() -> float:
    """Epoch seconds for the next local midnight (block lasts the rest of today)."""
    now = datetime.now()
    nxt = now.replace(hour=0, minute=0, second=0, microsecond=0)
    nxt = nxt.fromordinal(nxt.toordinal() + 1)
    return nxt.timestamp()


# --------------------------------------------------------------------- main --
def ensure_logged_in(pr_page, ig_page, runner: "ProfileRunner", creds: dict | None) -> bool:
    """Verify both logins for ONE profile; log in (auto or by hand) if needed."""
    if creds:
        log.info("Profile %d: logins received from Telegram — using them.", runner.number)
    else:
        log.info("Profile %d: NO logins from Telegram — manual login in the browser window (10 min each).", runner.number)
    ig_name = (creds or {}).get("ig_username") or runner.cfg.get("ig_username") or IG_USERNAME
    pr_login_name = (creds or {}).get("pr_login") or runner.cfg.get("pr_login", "")
    pr_ok = pr_logged_in(pr_page)
    if not pr_ok and creds:
        pr_ok = pr_login(pr_page, pr_login_name, creds.get("pr_password", ""))
    elif not pr_ok:
        pr_ok = pr_login(pr_page, pr_login_name, "")
    ig_ok = ig_logged_in(ig_page)
    if not ig_ok and creds:
        ig_ok = ig_login(ig_page, ig_name, creds.get("ig_password", ""))
    elif not ig_ok:
        ig_ok = ig_login(ig_page, ig_name, "")
    return pr_ok and ig_ok


def launch_profile_context(p, runner: "ProfileRunner"):
    """Open ONE profile's Chrome: its own persistent folder (own cookies,
    own saved extension, own sessions). The profile's server is connected
    by the Chrome extension inside that profile — NOT a VPN, NOT a proxy
    setting in code. If profiles.json gives an unpacked extension folder,
    it is auto-loaded as well."""
    args = ["--disable-blink-features=AutomationControlled"]
    ext = (runner.cfg.get("extension_path") or "").strip()
    if ext and not Path(ext).is_absolute():
        # Resolve a relative extension folder against this file's folder,
        # not the shell's working directory, so it loads no matter where
        # the worker was started from.
        ext = str(Path(__file__).parent / ext)
    if ext and Path(ext).exists():
        args += [f"--disable-extensions-except={ext}", f"--load-extension={ext}"]
        log.info("Profile %d: auto-loading extension from %s", runner.number, ext)
    context = p.chromium.launch_persistent_context(
        user_data_dir=profile_dir(runner.cfg),
        headless=False,
        viewport={"width": 1366, "height": 768},
        locale="en-US",
        timezone_id="Asia/Dhaka",
        user_agent=(
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        args=args,
    )
    # Hide the webdriver flag.
    context.add_init_script(
        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
    )
    return context


def poll_control(token: str, control: dict, runners: list) -> None:
    """Poll the Railway API once for commands. Handles: stop (all),
    stop_profile (one profile only), and a fresh start carrying new
    per-profile logins (merged into control['creds_by_profile'])."""
    res = api("GET", "/api/command", token=token)
    if res.get("error"):
        return
    if res.get("credentials_one_time") and res.get("credentials"):
        creds = res["credentials"]
        if isinstance(creds.get("profiles"), dict):
            control["creds_by_profile"].update(creds["profiles"])
        elif creds.get("pr_login") or creds.get("ig_username"):
            control["creds_by_profile"]["1"] = creds
        api("POST", "/api/ack", {"ack": "credentials_received"}, token=token)
        log.info("Logins received from Telegram (memory only).")
    cmd = res.get("command", "idle")
    if cmd == "stop":
        control["stop_all"] = True
        log.info("Stop command received — stopping all profiles.")
    elif cmd == "stop_profile":
        try:
            n = int(res.get("profile") or 0)
        except (TypeError, ValueError):
            n = 0
        for r in runners:
            if r.number == n:
                r.stopped = True
                r.status = "stopped"
                r.progress({"event": "stopped", "detail": f"Profile {n} stopped from Telegram."})
                log.info("Stop command received for profile %d.", n)


def save_all_state(runners: list) -> None:
    save_profile_state({str(r.number): r.snapshot() for r in runners})


def run_rotation(p, token: str, runners: list, settings: dict, control: dict) -> None:
    """Run the 10 profiles ONE AT A TIME in rotation, fully automatic:
    open profile N's Chrome -> do ONE batch (19 tasks) -> CLOSE that
    Chrome -> open the next profile's Chrome -> ... While a profile is
    on its random 1–1.5 h break, the worker works on the others; when
    its break is over, its turn comes again. The user never opens or
    closes Chrome by hand."""
    target = int(settings.get("target_tasks") or 0)
    log.info("Rotation started — %d profiles, one at a time.", len(runners))
    while not control["stop_all"]:
        total_done = sum(r.tasks_done for r in runners)
        if target and total_done >= target:
            log.info("Target of %d tasks reached — stopping rotation.", target)
            break
        now = time.time()
        eligible = [
            r for r in runners
            if r.cfg.get("enabled", True)
            and not r.stopped and not r.no_tasks
            and r.next_available_at <= now
            and not (r.blocked_until and now < r.blocked_until)
        ]
        if not eligible:
            live = [r for r in runners if r.cfg.get("enabled", True) and not r.stopped and not r.no_tasks]
            if not live:
                log.info("No profile has work left — stopping rotation.")
                break
            # Everyone is on break (or blocked until later) — sleep until
            # the earliest profile is ready again, polling for Stop.
            soonest = min(r.next_available_at for r in live)
            if soonest <= now:
                soonest = now + 60
            log.info("All profiles on break — next turn in ~%d minutes.", int((soonest - now) // 60))
            while time.time() < soonest and not control["stop_all"]:
                time.sleep(min(30, max(1, soonest - time.time())))
                poll_control(token, control, runners)
            continue
        # Round-robin: the profile whose break expired longest ago goes first.
        runner = min(eligible, key=lambda r: (r.next_available_at, r.number))
        log.info("Profile %d's turn (@%s) — opening its Chrome…",
                 runner.number, runner.cfg.get("ig_username") or "?")
        if runner.cfg.get("server"):
            log.info("Profile %d: connect its server via the Chrome extension (%s).",
                     runner.number, runner.cfg["server"])
        runner.status = "running"
        context = launch_profile_context(p, runner)
        try:
            pr_page = context.new_page()
            ig_page = context.new_page()
            creds = control["creds_by_profile"].get(str(runner.number))
            if ensure_logged_in(pr_page, ig_page, runner, creds):
                runner.progress({"event": "login_ok"})
                log.info("Profile %d: PR Social logged in ✓ | Instagram logged in ✓", runner.number)
                done, failed = runner.run_one_batch(pr_page, ig_page)
                runner.batches_done += 1
                if done == 0 and failed == 0:
                    runner.no_tasks = True
                    runner.status = "done"
                    runner.progress({"event": "done", "detail": "No tasks left for this profile."})
                    log.info("Profile %d: no tasks left.", runner.number)
                else:
                    # Random break: 1 to 1.5 hours — never exactly the same.
                    break_s = random.uniform(BREAK_MIN_S, BREAK_MAX_S)
                    runner.next_available_at = time.time() + break_s
                    runner.status = "break"
                    paid = read_balance(pr_page)
                    if paid is not None:
                        runner.paid_usd = paid
                    runner.progress({
                        "event": "batch", "done": done, "failed": failed,
                        "batches_done": runner.batches_done,
                        "next_batch_at": runner.next_available_at,
                        "paid_usd": runner.paid_usd,
                    })
                    log.info("Profile %d: batch done %d/%d — next turn in ~%d minutes.",
                             runner.number, done, BATCH_SIZE, int(break_s // 60))
                save_all_state(runners)
            else:
                runner.progress({"event": "login_failed",
                                 "detail": "Could not log in to PR Social / Instagram. Check the logins in Telegram (/start) and try again."})
                log.info("Profile %d: login failed — stopping this profile (no password retries).", runner.number)
                runner.stopped = True
                runner.status = "stopped"
                save_all_state(runners)
        finally:
            # CLOSE this Chrome, then open the next profile's Chrome.
            context.close()
            log.info("Profile %d: Chrome closed.", runner.number)
        poll_control(token, control, runners)


def run_worker(token: str) -> None:
    from playwright.sync_api import sync_playwright

    profiles = load_profiles()
    saved = load_profile_state()
    runners = [ProfileRunner(token, cfg["number"], cfg, saved.get(str(cfg["number"]), {})) for cfg in profiles]
    log.info("Worker started — 10 profiles, polling Railway for commands (Telegram user %s).", TELEGRAM_USER_ID)
    for r in runners:
        if r.cfg.get("enabled", True):
            ig = r.cfg.get("ig_username") or (IG_USERNAME if r.number == 1 else "")
            log.info("Profile %d: @%s | server: %s | %s",
                     r.number, ig or "(no Instagram username yet)",
                     r.cfg.get("server") or "(extension will connect the server)",
                     "enabled" if r.cfg.get("enabled", True) else "disabled")
    control: dict = {"stop_all": False, "creds_by_profile": {}}
    with sync_playwright() as p:
        while True:
            res = api("GET", "/api/command", token=token)
            if res.get("error"):
                log.warning("Command poll failed: %s", res.get("error"))
                rsleep(POLL_MIN_S, POLL_MAX_S)
                continue
            cmd = res.get("command", "idle")
            if cmd == "stop":
                log.info("Stop command received.")
                break
            if cmd == "start":
                settings = res.get("settings", {})
                if res.get("credentials_one_time") and res.get("credentials"):
                    creds = res["credentials"]
                    if isinstance(creds.get("profiles"), dict):
                        control["creds_by_profile"].update(creds["profiles"])
                    elif creds.get("pr_login") or creds.get("ig_username"):
                        control["creds_by_profile"]["1"] = creds
                    api("POST", "/api/ack", {"ack": "credentials_received"}, token=token)
                    log.info("Logins received from Telegram (memory only).")
                # A fresh start clears per-profile "stopped" flags (but NOT
                # today's Instagram blocks — those last until tomorrow).
                now = time.time()
                for r in runners:
                    if r.blocked_until and now < r.blocked_until:
                        continue
                    r.stopped = False
                    r.no_tasks = False
                    if r.status in ("stopped", "done"):
                        r.status = "idle"
                control["stop_all"] = False
                log.info("Start command received — rotation begins.")
                run_rotation(p, token, runners, settings, control)
                for r in runners:
                    r.progress({"event": "stopped", "detail": "Run finished."})
                save_all_state(runners)
            rsleep(POLL_MIN_S, POLL_MAX_S)


def probe(profile_no: int = 1) -> None:
    """Open one profile's pr.social/tasks in a headed browser and list
    the clickable elements it can see — use this to fix selectors if the
    site changes."""
    from playwright.sync_api import sync_playwright

    profiles = load_profiles()
    cfg = profiles[max(1, min(10, profile_no)) - 1]
    runner = ProfileRunner("", cfg["number"], cfg)
    with sync_playwright() as p:
        context = launch_profile_context(p, runner)
        page = context.new_page()
        page.goto(TASKS_URL, wait_until="domcontentloaded", timeout=30000)
        time.sleep(4)
        print("--- profile", cfg["number"], "| task cards found:", len(find_task_cards(page)))
        for c in find_task_cards(page)[:10]:
            print(f"  ${c['reward']:.4f} | {c['kind']} | {(c['text'][:80]).replace(chr(10), ' ')}")
        print("--- first 40 clickable elements ---")
        els = page.locator("button, a")
        for i in range(min(els.count(), 40)):
            try:
                print(f"  [{i}] {(els.nth(i).inner_text(timeout=1000) or '').strip()[:100]!r}")
            except Exception:
                pass
        print("Close the browser window to exit probe mode.")
        try:
            while True:
                time.sleep(5)
                if not context.pages:
                    break
        except KeyboardInterrupt:
            pass
        context.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="PR Social Instagram task worker (PC) — 10 profiles")
    ap.add_argument("--pair", metavar="CODE", help="Pair this worker with your Telegram account (first run)")
    ap.add_argument("--probe", action="store_true", help="Open pr.social/tasks and list buttons (selector debugging)")
    ap.add_argument("--profile", type=int, default=1, help="Profile number for --probe (1-10)")
    args = ap.parse_args()

    if not TELEGRAM_USER_ID:
        raise SystemExit("Set TELEGRAM_USER_ID in .env (get it from @userinfobot on Telegram).")
    if not API_URL:
        raise SystemExit("Set RAILWAY_API_URL in .env (your Railway app URL, e.g. https://xxx.up.railway.app).")

    if args.probe:
        probe(args.profile)
        return

    token = load_token()
    if args.pair:
        token = pair(args.pair)
    if not token:
        raise SystemExit(
            "This worker is not paired yet.\n"
            "1) In Telegram, open the bot and tap 'Link PC worker' to get a code.\n"
            "2) Run: python worker.py --pair 123456\n"
            "3) Then run: python worker.py"
        )
    run_worker(token)


if __name__ == "__main__":
    main()
