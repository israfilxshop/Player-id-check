import os
import html
import time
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
def pretty_key(k: str) -> str:
    return str(k).replace("_", " ").replace("-", " ").strip().title()


def flatten(data, indent=0):
    """যেকোনো JSON structure সুন্দর লাইনে সাজায় — API-র ফরম্যাট যাই হোক কাজ করবে।"""
    pad = "    " * indent
    lines = []
    if isinstance(data, dict):
        for k, v in data.items():
            if v in (None, "", [], {}):
                continue
            if isinstance(v, (dict, list)):
                lines.append(f"{pad}<b>{html.escape(pretty_key(k))}</b>")
                lines.extend(flatten(v, indent + 1))
            else:
                lines.append(
                    f"{pad}• <b>{html.escape(pretty_key(k))}:</b> <code>{html.escape(str(v))}</code>"
                )
    elif isinstance(data, list):
        for i, item in enumerate(data, 1):
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}<i>#{i}</i>")
                lines.extend(flatten(item, indent + 1))
            else:
                lines.append(f"{pad}• <code>{html.escape(str(item))}</code>")
    else:
        lines.append(f"{pad}<code>{html.escape(str(data))}</code>")
    return lines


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
    "🔍 প্লেয়ারের তথ্য দেখতে পাঠান:\n"
    "<code>/check 123456789</code>\n"
    "অথবা শুধু UID লিখে পাঠান।"
)


@bot.message_handler(commands=["start", "help"])
def start(m):
    bot.send_message(m.chat.id, WELCOME)


def handle_uid(m, uid):
    uid = uid.strip()
    if not uid.isdigit() or not (5 <= len(uid) <= 15):
        bot.reply_to(m, "⚠️ সঠিক UID দিন (শুধু সংখ্যা)।\nউদাহরণ: <code>/check 123456789</code>")
        return

    wait = bot.reply_to(m, "⏳ তথ্য খোঁজা হচ্ছে, একটু অপেক্ষা করুন...")
    data, err = fetch_player(uid)
    try:
        bot.delete_message(m.chat.id, wait.message_id)
    except Exception:
        pass

    if err:
        bot.reply_to(m, err)
        return

    body = "\n".join(flatten(data))
    if not body.strip():
        bot.reply_to(m, "❌ কোনো তথ্য পাওয়া যায়নি।")
        return
    send_long(m.chat.id, f"✅ <b>Player Info</b>  (UID: <code>{uid}</code>)\n\n{body}", reply_to=m.message_id)


@bot.message_handler(commands=["check", "get", "player", "uid"])
def check_cmd(m):
    parts = m.text.split(maxsplit=1)
    if len(parts) < 2:
        bot.reply_to(m, "⚠️ UID দিন।\nউদাহরণ: <code>/check 123456789</code>")
        return
    handle_uid(m, parts[1])


@bot.message_handler(func=lambda m: m.text and m.text.strip().isdigit())
def plain_uid(m):
    handle_uid(m, m.text)


@bot.message_handler(func=lambda m: True)
def fallback(m):
    bot.reply_to(m, "ℹ️ UID পাঠান বা <code>/check UID</code> ব্যবহার করুন।")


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
