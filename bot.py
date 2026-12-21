import os
import re
import html
import time
from datetime import datetime, timezone
import logging
import threading

import requests
import telebot
from flask import Flask

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("player-bot")

BOT_TOKEN = os.environ.get("BOT_TOKEN")
if not BOT_TOKEN:
    raise SystemExit("BOT_TOKEN environment variable সেট করা নেই!")

API_URL = os.environ.get(
    "API_URL", "https://auraffxserverinfocheckerapi.onrender.com/api/player"
)
PORT = int(os.environ.get("PORT", 10000))
SELF_URL = os.environ.get("RENDER_EXTERNAL_URL")  # Render নিজে থেকে দেয়
PING_EVERY = int(os.environ.get("PING_EVERY", 300))  # সেকেন্ড (ডিফল্ট ৫ মিনিট)

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=True, num_threads=8)


# ---------------------------------------------------------------- API
def fetch_player(uid: str):
    """API কল করে। API নিজেও Render-এ থাকলে ঘুমিয়ে থাকতে পারে, তাই retry আছে।"""
    last_err = None
    for attempt in range(3):
        try:
            r = requests.get(API_URL, params={"uid": uid}, timeout=60)
            if r.status_code == 200:
                return r.json(), None
            if r.status_code == 404:
                return None, "❌ এই UID-র কোনো প্লেয়ার পাওয়া যায়নি।"
            last_err = f"API Error (HTTP {r.status_code})"
        except requests.exceptions.Timeout:
            last_err = "API সাড়া দিতে দেরি করছে (timeout)।"
        except ValueError:
            last_err = "API থেকে ভুল ডেটা এসেছে।"
        except requests.exceptions.RequestException as e:
            last_err = f"নেটওয়ার্ক সমস্যা: {e}"
        time.sleep(2)
    return None, f"⚠️ {last_err}"


# ---------------------------------------------------------------- Format
LINE = "━━━━━━━━━━━━━━━━━━"

ICONS = [
    ("uid", "🆔"), ("nick", "👤"), ("name", "👤"), ("level", "⭐"), ("exp", "✨"),
    ("like", "❤️"), ("region", "🌍"), ("server", "🌍"), ("guild", "🛡️"), ("clan", "🛡️"),
    ("rank", "🏆"), ("score", "🏆"), ("point", "🏆"), ("pet", "🐾"), ("bio", "📝"),
    ("signature", "📝"), ("create", "📅"), ("login", "🕒"), ("time", "🕒"), ("date", "📅"),
    ("badge", "🎖️"), ("title", "🎖️"), ("version", "🔖"), ("status", "📡"),
    ("kill", "🎯"), ("win", "🥇"), ("match", "🎮"),
]
SKIP_KEYS = {"success", "ok"}
TIME_HINTS = ("time", "date", "create", "login", "update", "last")


def pretty_key(k):
    return str(k).replace("_", " ").replace("-", " ").strip().title()


def icon(k):
    low = str(k).lower()
    if low == "id" or low.endswith("_id"):
        return "🆔"
    for sub, ic in ICONS:
        if sub in low:
            return ic
    return "▫️"


def fmt_value(k, v):
    low = str(k).lower()
    if isinstance(v, bool):
        return "✅ হ্যাঁ" if v else "❌ না"
    sv = str(v)
    if sv.isdigit() and any(h in low for h in TIME_HINTS) and len(sv) in (10, 13):
        ts = int(sv) / (1000 if len(sv) == 13 else 1)
        try:
            return datetime.fromtimestamp(ts, timezone.utc).strftime("%d %b %Y, %I:%M %p UTC")
        except Exception:
            pass
    if isinstance(v, int) and not (low == "id" or low.endswith("id") or "uid" in low):
        return f"{v:,}"
    return sv


def is_empty(v):
    return v is None or v == "" or v == [] or v == {}


def body_lines(d, seen, indent=0):
    pad = "   " * indent
    out = []
    for k, v in d.items():
        if k in SKIP_KEYS or is_empty(v):
            continue
        t = html.escape(pretty_key(k))
        if isinstance(v, dict):
            sub = body_lines(v, seen, indent + 1)
            if sub:
                out.append(f"{pad}<b>▸ {t}</b>")
                out += sub
        elif isinstance(v, list):
            if all(not isinstance(x, (dict, list)) for x in v):
                items = ", ".join(html.escape(str(x)) for x in v)
                out.append(f"{pad}{icon(k)} <b>{t}:</b> {items}")
            else:
                out.append(f"{pad}<b>▸ {t}</b>")
                for i, item in enumerate(v, 1):
                    if isinstance(item, dict):
                        sub = body_lines(item, seen, indent + 2)
                        if sub:
                            out.append(f"{pad}   <i>#{i}</i>")
                            out += sub
                    elif not is_empty(item):
                        out.append(f"{pad}   • {html.escape(str(item))}")
        else:
            sig = (str(k).lower(), str(v))
            if sig in seen:
                continue
            seen.add(sig)
            out.append(f"{pad}{icon(k)} <b>{t}:</b> <code>{html.escape(fmt_value(k, v))}</code>")
    return out


def section(title, lines):
    return f"{LINE}\n<b>{title}</b>\n{LINE}\n" + "\n".join(lines)


def render(data):
    seen = set()
    if isinstance(data, dict):
        useful = {k: v for k, v in data.items() if k not in SKIP_KEYS and k != "message"}
        containers = [k for k, v in useful.items() if isinstance(v, dict)]
        # শুধু একটা wrapper থাকলে (যেমন {"data": {...}}) ভেতরেরটা খুলে নেয়
        if len(useful) == 1 and len(containers) == 1:
            return render(useful[containers[0]])
        scalars = {k: v for k, v in data.items() if not isinstance(v, (dict, list))}
        blocks = []
        main = body_lines(scalars, seen)
        if main:
            blocks.append(section("👤 PLAYER INFO", main))
        for k, v in data.items():
            if isinstance(v, (dict, list)) and not is_empty(v):
                sub = body_lines({k: v}, seen)
                if sub:
                    if isinstance(v, dict):
                        sub = sub[1:]  # শিরোনাম সেকশনেই আছে
                        sub = [x[3:] if x.startswith("   ") else x for x in sub]
                    blocks.append(section(f"📌 {html.escape(pretty_key(k)).upper()}", sub))
        return "\n\n".join(blocks)
    if isinstance(data, list):
        lines = body_lines({"result": data}, seen)
        return section("👤 PLAYER INFO", lines) if lines else ""
    return section("👤 PLAYER INFO", [html.escape(str(data))])


def send_long(chat_id, text, reply_to=None):
    """Telegram-এর 4096 অক্ষরের লিমিট মেনে ভেঙে পাঠায়।"""
    chunk, size = [], 0
    for line in text.split("\n"):
        if size + len(line) + 1 > 3800:
            bot.send_message(chat_id, "\n".join(chunk), reply_to_message_id=reply_to)
            reply_to, chunk, size = None, [], 0
        chunk.append(line)
        size += len(line) + 1
    if chunk:
        bot.send_message(chat_id, "\n".join(chunk), reply_to_message_id=reply_to)


# ---------------------------------------------------------------- Handlers
WELCOME = (
    "👋 <b>স্বাগতম!</b>\n\n"
    "আমি একটি <b>Player ID Checker</b> বট।\n\n"
    "🔍 <b>ব্যবহারের নিয়ম:</b>\n"
    "<code>/1234567890</code>\n\n"
    "👆 <code>/</code> দিয়ে শুরু করে সরাসরি প্লেয়ারের UID লিখুন।"
)
USAGE = "⚠️ সঠিকভাবে লিখুন:\n<code>/1234567890</code>\n\n(<code>/</code> এর পরে সরাসরি UID, মাঝে স্পেস নেই)"
UID_RE = re.compile(r"^/(\d{5,15})(?:@\w+)?$")


@bot.message_handler(commands=["start", "help"])
def start(m):
    bot.send_message(m.chat.id, WELCOME)


@bot.message_handler(func=lambda m: bool(m.text) and bool(UID_RE.match(m.text.strip())))
def check_uid(m):
    uid = UID_RE.match(m.text.strip()).group(1)

    wait = bot.reply_to(m, "⏳ তথ্য খোঁজা হচ্ছে, একটু অপেক্ষা করুন...")
    data, err = fetch_player(uid)
    try:
        bot.delete_message(m.chat.id, wait.message_id)
    except Exception:
        pass

    if err:
        bot.reply_to(m, err)
        return

    body = render(data)
    if not body.strip():
        bot.reply_to(m, "❌ কোনো তথ্য পাওয়া যায়নি।")
        return
    header = f"🎮 <b>PLAYER ID CHECKER</b>\n🆔 UID: <code>{uid}</code>\n\n"
    send_long(m.chat.id, header + body, reply_to=m.message_id)


@bot.message_handler(func=lambda m: m.chat.type == "private")
def fallback(m):
    bot.reply_to(m, USAGE)


# ---------------------------------------------------------------- Web server (Render-এর জন্য)
app = Flask(__name__)


@app.route("/")
def home():
    return "✅ Player ID Checker Bot is running!"


@app.route("/health")
def health():
    return "OK", 200


def run_bot():
    try:
        bot.remove_webhook()
    except Exception as e:
        log.warning("remove_webhook: %s", e)
    while True:
        try:
            log.info("Bot polling শুরু হলো...")
            bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)
        except Exception as e:
            log.error("Polling crash: %s — ৫ সেকেন্ড পরে আবার চালু হচ্ছে", e)
            time.sleep(5)


def keep_alive():
    """প্রতি ৫ মিনিটে নিজের URL-এ ping — Render free-এ ঘুমানো আটকায়।"""
    if not SELF_URL:
        return
    while True:
        time.sleep(PING_EVERY)
        try:
            requests.get(f"{SELF_URL}/health", timeout=20)
            log.info("keep-alive ping OK")
        except Exception as e:
            log.warning("keep-alive failed: %s", e)


if __name__ == "__main__":
    threading.Thread(target=run_bot, daemon=True).start()
    threading.Thread(target=keep_alive, daemon=True).start()
    app.run(host="0.0.0.0", port=PORT)
