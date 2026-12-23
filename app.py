import asyncio
import html
import json
import os
import sqlite3
import time
from datetime import datetime, timezone, timedelta
from typing import Any

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
DEFAULT_API_URL = os.getenv("FF_API_URL", "https://auraffxserverinfocheckerapi.onrender.com/api/player?uid={uid}")
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
NOTIFY_CHAT_ID = os.getenv("NOTIFY_CHAT_ID", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.db")
CACHE_TTL_SEC = int(os.getenv("CACHE_TTL_SEC", "300"))
TYPING_DELAY_SEC = float(os.getenv("TYPING_DELAY_SEC", "1.2"))
PORT = int(os.getenv("PORT", "10000"))
PING_INTERVAL_SEC = int(os.getenv("PING_INTERVAL_SEC", "600"))
PING_PROBE_UID = os.getenv("PING_PROBE_UID", "").strip()
SELF_PING_URL = os.getenv("SELF_PING_URL", "").strip()
USD_BDT_RATE = float(os.getenv("USD_BDT_RATE", "123"))
PRICE_PER_LEVEL = float(os.getenv("PRICE_PER_LEVEL", "20"))
PRICE_PER_1000_LIKES = float(os.getenv("PRICE_PER_1000_LIKES", "30"))
PRICE_PER_YEAR = float(os.getenv("PRICE_PER_YEAR", "200"))
PRICE_PER_BADGE = float(os.getenv("PRICE_PER_BADGE", "2"))
ITEM_NAMES = {"1300000118": "Pet 1300000118"}


class Storage:
    def __init__(self, path):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.conn:
            self.conn.execute("""CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
                joined_at TEXT, searches INTEGER DEFAULT 0)""")
            self.conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)")
            self.conn.execute("CREATE TABLE IF NOT EXISTS cache (uid TEXT PRIMARY KEY, payload TEXT, updated_at TEXT)")
            self.conn.execute("INSERT OR IGNORE INTO settings VALUES ('api_url', ?)", (DEFAULT_API_URL,))
            self.conn.execute("INSERT OR IGNORE INTO settings VALUES ('maintenance', '0')")

    def register_user(self, uid, username, first_name):
        new = self.conn.execute("SELECT 1 FROM users WHERE user_id=?", (uid,)).fetchone() is None
        with self.conn:
            if new:
                self.conn.execute("INSERT INTO users VALUES (?, ?, ?, ?, 0)",
                                  (uid, username or "", first_name or "", datetime.now(timezone.utc).isoformat()))
            else:
                self.conn.execute("UPDATE users SET username=?, first_name=? WHERE user_id=?",
                                  (username or "", first_name or "", uid))
        return new

    def increment_search(self, uid):
        with self.conn:
            self.conn.execute("UPDATE users SET searches=searches+1 WHERE user_id=?", (uid,))

    def users(self):
        return [int(r[0]) for r in self.conn.execute("SELECT user_id FROM users")]

    def stats(self):
        r = self.conn.execute("SELECT COUNT(*), COALESCE(SUM(searches),0) FROM users").fetchone()
        c = self.conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        return int(r[0]), int(r[1]), int(c)

    def get(self, key, default=""):
        r = self.conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return str(r[0]) if r else default

    def set(self, key, value):
        with self.conn:
            self.conn.execute("INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                              (key, value))

    def save_cache(self, uid, data):
        with self.conn:
            self.conn.execute("""INSERT INTO cache VALUES (?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET payload=excluded.payload, updated_at=excluded.updated_at""",
                (uid, json.dumps(data, ensure_ascii=False), datetime.now(timezone.utc).isoformat()))

    def cache(self, uid, max_age=None):
        r = self.conn.execute("SELECT payload, updated_at FROM cache WHERE uid=?", (uid,)).fetchone()
        if not r:
            return None
        if max_age is not None:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(r["updated_at"])).total_seconds()
            if age > max_age:
                return None
        try:
            return json.loads(r["payload"])
        except json.JSONDecodeError:
            return None


db = Storage(DB_PATH)
dp = Dispatcher()


def is_admin(uid):
    return bool(ADMIN_IDS) and uid is not None and uid in ADMIN_IDS


def plain(v, fallback="N/A"):
    if v is None or str(v).strip().lower() in ("", "none", "null"):
        return fallback
    return str(v).strip()


def esc(v, fallback="N/A"):
    return html.escape(plain(v, fallback))


def player(data):
    return data.get("player") if isinstance(data.get("player"), dict) else data


def item(v):
    v = plain(v)
    return f"{v} ({ITEM_NAMES[v]})" if v in ITEM_NAMES else v


def timestamp(v):
    if not v or str(v).lower() in ("none", "null"):
        return "N/A"
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except ValueError:
        return str(v)


def id_list(v):
    if isinstance(v, list):
        return [str(x) for x in v if x is not None]
    if isinstance(v, str):
        try:
            parsed = json.loads(v)
            return [str(x) for x in parsed if x is not None] if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def gender(v):
    s = str(v or "").strip().lower()
    if s in ("male", "m", "1", "gender_male", "boy"): return "Male"
    if s in ("female", "f", "2", "gender_female", "girl"): return "Female"
    return "N/A" if not s else f"Unknown ({v})"


def price_estimate(p):
    eq = p.get("equipment") if isinstance(p.get("equipment"), dict) else {}
    try:
        level = max(float(str(p.get("level", 0)).replace(",", "")), 0)
        likes = max(float(str(p.get("likes", 0)).replace(",", "")), 0)
        years = max(float(str(p.get("years_old", 0)).replace(",", "")), 0)
        badges = max(float(str(eq.get("bp_badges") or p.get("bp_badges") or 0)), 0)
    except (ValueError, TypeError):
        return "N/A"
    if not level:
        return "N/A"
    amount = level*PRICE_PER_LEVEL + likes/1000*PRICE_PER_1000_LIKES + years*PRICE_PER_YEAR + badges*PRICE_PER_BADGE
    return f"৳{amount*.8:,.0f} - ৳{amount*1.2:,.0f} (আনুমানিক)"


def render(title, sections):
    out = [f"✨ <b>{html.escape(title)}</b> ✨"]
    for heading, rows in sections:
        out.append("━━━━━━━━━━━━━━━━━━\n📌 <b>" + html.escape(heading) + "</b>\n━━━━━━━━━━━━━━━━━━")
        for k, v in rows:
            out.append(f"🔹 <b>{html.escape(str(k))}:</b> <code>{html.escape(str(v))}</code>")
    return "\n\n".join(out)


def profile_text(data, elapsed=0, cached=False):
    p = player(data)
    g = p.get("guild") if isinstance(p.get("guild"), dict) else {}
    pet = p.get("pet") if isinstance(p.get("pet"), dict) else {}
    br = p.get("battle_royale") if isinstance(p.get("battle_royale"), dict) else {}
    cs = p.get("clash_squad") if isinstance(p.get("clash_squad"), dict) else {}
    eq = p.get("equipment") if isinstance(p.get("equipment"), dict) else {}
    outfits = id_list(eq.get("outfits") or p.get("equipped_outfit"))
    weapons = id_list(eq.get("weapons") or p.get("equipped_weapon"))
    now = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime("%I:%M:%S %p BDT")
    return render("FREE FIRE PLAYER FULL INFO", [
        ("Basic Info", [
            ("Name", plain(p.get("name"), "Unknown")), ("UID", plain(p.get("uid"))),
            ("Region", plain(p.get("region_name") or p.get("region"))), ("Level", plain(p.get("level"))),
            ("EXP", plain(p.get("exp"))), ("Likes", plain(p.get("likes"))),
            ("Gender", gender(p.get("gender") or p.get("gender_name") or p.get("sex"))),
            ("Credit / Honor", f"{plain(p.get('credit_score'))} / {plain(p.get('honor_score'))}"),
            ("Account Age", f"{plain(p.get('days_old'))} days ({plain(p.get('years_old'))} yrs)"),
            ("Created At", timestamp(p.get("created_at"))), ("Last Login", timestamp(p.get("last_login"))),
            ("Version", plain(p.get("release_version") or p.get("most_recent_ob"))),
            ("Bio", plain(p.get("signature"), "No signature"))]),
        ("Rank Details", [
            ("Season ID", plain(p.get("season_id"))), ("BR Points", plain(br.get("points") or p.get("br_rank_point"))),
            ("BR Max Rank", plain(br.get("max_rank") or p.get("br_max_rank"))),
            ("CS Points", plain(cs.get("points") or p.get("cs_points"))),
            ("CS Max Rank", plain(cs.get("max_rank") or p.get("cs_max_rank")))]),
        ("Equipped Loadout", [
            ("Avatar", item(eq.get("avatar_id") or p.get("equipped_avatar_id"))),
            ("Banner", item(eq.get("banner_id") or p.get("equipped_banner_id"))),
            ("BP Badges", plain(eq.get("bp_badges") or p.get("bp_badges"))),
            ("Weapons", ", ".join(weapons[:2]) if weapons else "N/A"),
            ("Outfits", f"{len(outfits)} equipped")]),
        ("Pet Info", [
            ("Pet ID", item(pet.get("id") or p.get("pet_id"))),
            ("Pet Level", plain(pet.get("level") or p.get("pet_level"))),
            ("Pet EXP", plain(pet.get("exp") or p.get("pet_exp")))]),
        ("Guild & Leader", [
            ("Guild Name", plain(g.get("name") or p.get("guild_name"))),
            ("Guild ID", plain(g.get("id") or p.get("guild_id"))),
            ("Guild Level", plain(g.get("level") or p.get("guild_level"))),
            ("Members", f"{plain(g.get('member_count') or p.get('guild_members'))}/{plain(g.get('capacity') or p.get('guild_capacity'))}")]),
        ("ID Price", [("Estimate", price_estimate(p)), ("Note", "আনুমানিক, অফিসিয়াল দাম নয়")]),
        ("API Telemetry", [("API", "Cached OK" if cached else "1/1 online SUCCESS"),
                           ("SPEED", f"{elapsed:.2f} sec"), ("TIME", now)])
    ])


def guild_text(data, elapsed=0):
    p = player(data); g = p.get("guild") if isinstance(p.get("guild"), dict) else {}
    return render("GUILD & LEADER DETAILS", [
        ("Guild Overview", [(k, v) for k, v in [
            ("Guild Name", g.get("name") or p.get("guild_name")), ("Guild ID", g.get("id") or p.get("guild_id")),
            ("Guild Level", g.get("level") or p.get("guild_level")),
            ("Members", f"{plain(g.get('member_count') or p.get('guild_members'))}/{plain(g.get('capacity') or p.get('guild_capacity'))}"),
            ("Owner ID", g.get("owner_id") or p.get("guild_owner_id"))]]),
        ("Leader Info", [(k, v) for k, v in [
            ("Name", g.get("leader_name") or p.get("guild_leader_name")), ("UID", g.get("leader_uid") or p.get("guild_leader_uid")),
            ("Region", g.get("leader_region") or p.get("guild_leader_region")),
            ("Level / Likes", f"{plain(g.get('leader_level') or p.get('guild_leader_level'))} / {plain(g.get('leader_likes') or p.get('guild_leader_likes'))}"),
            ("Created", timestamp(g.get("leader_created_at") or p.get("guild_leader_created_at"))),
            ("Last Login", timestamp(g.get("leader_last_login") or p.get("guild_leader_last_login")))]]),
        ("API Telemetry", [("SPEED", f"{elapsed:.2f} sec")])])


def equipment_text(data, elapsed=0):
    p = player(data); eq = p.get("equipment") if isinstance(p.get("equipment"), dict) else {}
    pet = p.get("pet") if isinstance(p.get("pet"), dict) else {}
    outfits = id_list(eq.get("outfits") or p.get("equipped_outfit"))
    skills = id_list(eq.get("skills") or p.get("equipped_skills"))
    weapons = id_list(eq.get("weapons") or p.get("equipped_weapon"))
    return render("EQUIPMENT & PET INFO", [
        ("Equipped Loadout", [
            ("Player Name", plain(p.get("name"), "Unknown")), ("Avatar ID", item(eq.get("avatar_id") or p.get("equipped_avatar_id"))),
            ("Banner ID", item(eq.get("banner_id") or p.get("equipped_banner_id"))),
            ("BP Badges", plain(eq.get("bp_badges") or p.get("bp_badges"))),
            ("Head ID", item(eq.get("head_id") or p.get("head_id"))),
            ("Outfits", f"{len(outfits)} ({', '.join(outfits[:2])})" if outfits else "None"),
            ("Skills", f"{len(skills)} ({', '.join(skills[:2])})" if skills else "None"),
            ("Weapons", f"{len(weapons)} ({', '.join(weapons[:2])})" if weapons else "None")]),
        ("Pet Details", [("Pet ID", item(pet.get("id") or p.get("pet_id"))),
                         ("Pet Level", plain(pet.get("level") or p.get("pet_level"))),
                         ("Pet EXP", plain(pet.get("exp") or p.get("pet_exp"))),
                         ("Skill ID", item(pet.get("skill_id") or p.get("pet_selected_skill_id"))),
                         ("Skin ID", item(pet.get("skin_id") or p.get("pet_skin_id")))]),
        ("API Telemetry", [("SPEED", f"{elapsed:.2f} sec")])])


def pick_keyboard(uid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🆔 Player ID Check", callback_data=f"pick:profile:{uid}"),
         InlineKeyboardButton(text="🛡️ Guild & Leader", callback_data=f"pick:guild:{uid}")],
        [InlineKeyboardButton(text="🎒 Equipment & Pet", callback_data=f"pick:eq:{uid}")],
        [InlineKeyboardButton(text="🔄 Refresh Data", callback_data=f"refresh:{uid}")]])


def admin_keyboard():
    maint = db.get("maintenance", "0") == "1"
    label = "🟢 Maintenance: ON (Click OFF)" if maint else "🔴 Maintenance: OFF (Click ON)"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data="adm:toggle_maint")],
        [InlineKeyboardButton(text="📊 Refresh Stats", callback_data="adm:stats")]])


async def notify_new_user(bot, message):
    if not NOTIFY_CHAT_ID or not message.from_user:
        return
    u = message.from_user
    text = ("🆕 <b>New Bot User Joined</b>\n\n"
            f"• <b>Name:</b> {esc(u.full_name)}\n"
            f"• <b>Username:</b> @{esc(u.username, 'none')}\n"
            f"• <b>ID:</b> <code>{u.id}</code>")
    try:
        await bot.send_message(chat_id=NOTIFY_CHAT_ID, text=text)
    except Exception as e:
        print("[notify] failed:", type(e).__name__)


async def fetch_data(uid):
    url = db.get("api_url", DEFAULT_API_URL).format(uid=uid)
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            data = await response.json()
            if not isinstance(data, dict):
                raise ValueError("API returned a non-object JSON response")
            return data


async def get_data(uid, user_id=None, refresh=False):
    start = time.perf_counter()
    if not refresh:
        cached = db.cache(uid, CACHE_TTL_SEC)
        if cached:
            return cached, True, time.perf_counter() - start
    try:
        data = await fetch_data(uid)
        db.save_cache(uid, data)
        if user_id:
            db.increment_search(user_id)
        return data, False, time.perf_counter() - start
    except Exception:
        cached = db.cache(uid)
        if cached:
            return cached, True, time.perf_counter() - start
        raise


async def send_chunked(message, text, markup=None, limit=3900):
    if len(text) <= limit:
        await message.answer(text, reply_markup=markup)
        return
    chunks, current = [], ""
    for part in text.split("\n\n"):
        candidate = current + ("\n\n" if current else "") + part
        if len(candidate) > limit and current:
            chunks.append(current); current = part
        else:
            current = candidate
    if current: chunks.append(current)
    for i, chunk in enumerate(chunks):
        await message.answer(chunk, reply_markup=markup if i == len(chunks)-1 else None)


async def typing(bot, chat_id):
    try:
        await bot.send_chat_action(chat_id, ChatAction.TYPING)
        await asyncio.sleep(min(max(TYPING_DELAY_SEC, 0), 2))
    except Exception:
        pass


@dp.message(CommandStart())
async def start(message: Message, bot: Bot):
    if message.from_user:
        if db.register_user(message.from_user.id, message.from_user.username, message.from_user.first_name):
            await notify_new_user(bot, message)
    await message.answer("👋 স্বাগতম! <b>Israfil UID Checker</b>-এ Free Fire ID-র তথ্য দেখতে UID পাঠান:\n\n<code>/123456789</code>\n\nUID পাঠানোর পর নিচের বাটন থেকে তথ্য বেছে নিন।")


@dp.message(F.text.regexp(r"^/\d{5,15}$"))
async def slash_uid(message: Message, bot: Bot):
    if message.from_user and db.register_user(message.from_user.id, message.from_user.username, message.from_user.first_name):
        await notify_new_user(bot, message)
    if db.get("maintenance", "0") == "1" and not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("🛠️ বট বর্তমানে মেইনটেন্যান্স মোডে আছে।")
        return
    uid = (message.text or "").lstrip("/").strip()
    await message.answer(f"🆔 UID: <code>{uid}</code>\n\nকোন তথ্যটি চেক করতে চান?", reply_markup=pick_keyboard(uid))


@dp.callback_query(F.data.startswith("pick:"))
async def pick(callback: CallbackQuery):
    if db.get("maintenance", "0") == "1" and not is_admin(callback.from_user.id):
        await callback.answer("🛠️ বট মেইনটেন্যান্স মোডে আছে।", show_alert=True); return
    _, target, uid = callback.data.split(":", 2)
    await callback.answer("তথ্য আনা হচ্ছে...")
    if callback.message: await typing(callback.bot, callback.message.chat.id)
    try:
        data, cached, elapsed = await get_data(uid, callback.from_user.id)
    except Exception as e:
        if callback.message:
            await callback.message.answer(f"❌ ডেটা আনা যায়নি (<code>{html.escape(type(e).__name__)}</code>)। পরে আবার চেষ্টা করুন।")
        return
    builders = {"profile": lambda: profile_text(data, elapsed, cached),
                "guild": lambda: guild_text(data, elapsed),
                "eq": lambda: equipment_text(data, elapsed)}
    if target in builders and callback.message:
        await send_chunked(callback.message, builders[target](), pick_keyboard(uid))


@dp.callback_query(F.data.startswith("refresh:"))
async def refresh(callback: CallbackQuery):
    uid = callback.data.split(":", 1)[1]
    if db.get("maintenance", "0") == "1" and not is_admin(callback.from_user.id):
        await callback.answer("🛠️ বট মেইনটেন্যান্স মোডে আছে।", show_alert=True); return
    await callback.answer("রিফ্রেশ হচ্ছে...")
    if callback.message: await typing(callback.bot, callback.message.chat.id)
    try:
        data, cached, elapsed = await get_data(uid, callback.from_user.id, True)
        title = "⚠️ <b>Cached Data</b>\n\n" if cached else "🔄 <b>Updated</b>\n\n"
        if callback.message:
            await send_chunked(callback.message, title + profile_text(data, elapsed, cached), pick_keyboard(uid))
    except Exception as e:
        print("[refresh] failed:", type(e).__name__)
        if callback.message: await callback.message.answer("⚠️ রিফ্রেশ করা যায়নি।")


def admin_text():
    users, searches, cached = db.stats()
    return ("⚙️ <b>ADMIN PANEL</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
            f"• <b>Total Users:</b> <code>{users}</code>\n"
            f"• <b>Total Searches:</b> <code>{searches}</code>\n"
            f"• <b>Cached UIDs:</b> <code>{cached}</code>\n"
            f"• <b>Maintenance:</b> <code>{'ON' if db.get('maintenance') == '1' else 'OFF'}</code>\n"
            f"• <b>API URL:</b> <code>{html.escape(db.get('api_url', DEFAULT_API_URL))}</code>\n\n"
            "কমান্ড:\n• <code>/setapi https://.../api/player?uid={uid}</code>\n• <code>/broadcast আপনার মেসেজ</code>")


@dp.message(Command("admin"))
async def admin(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("⛔ এই প্যানেলে ঢোকার অনুমতি আপনার নেই।"); return
    await message.answer(admin_text(), reply_markup=admin_keyboard())


@dp.message(Command("setapi"))
async def setapi(message: Message):
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("⛔ অনুমতি নেই।"); return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or "{uid}" not in parts[1]:
        await message.answer("⚠️ ব্যবহার: <code>/setapi https://.../api/player?uid={uid}</code>"); return
    db.set("api_url", parts[1].strip())
    await message.answer(f"✅ API URL আপডেট হয়েছে:\n<code>{html.escape(parts[1].strip())}</code>")


@dp.message(Command("broadcast"))
async def broadcast(message: Message, bot: Bot):
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("⛔ অনুমতি নেই।"); return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("⚠️ ব্যবহার: <code>/broadcast আপনার মেসেজ</code>"); return
    users = db.users()
    status = await message.answer(f"📣 ব্রডকাস্ট শুরু হচ্ছে ({len(users)} users)...")
    sent = failed = 0
    for user_id in users:
        try:
            await bot.send_message(user_id, "📢 <b>Announcement</b>\n\n" + html.escape(parts[1].strip()))
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await status.edit_text(f"✅ ব্রডকাস্ট সম্পন্ন: Sent <code>{sent}</code>, Failed <code>{failed}</code>")


@dp.callback_query(F.data.startswith("adm:"))
async def admin_callback(callback: CallbackQuery):
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True); return
    action = callback.data.split(":", 1)[1]
    if action == "toggle_maint":
        db.set("maintenance", "0" if db.get("maintenance", "0") == "1" else "1")
        await callback.answer("Maintenance আপডেট হয়েছে")
    else:
        await callback.answer("Stats আপডেট হয়েছে")
    try:
        if callback.message:
            await callback.message.edit_text(admin_text(), reply_markup=admin_keyboard())
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e):
            raise


async def health_server():
    async def health(_):
        return web.json_response({"status": "ok", "service": "ff-telegram-bot"})
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    print(f"[web] listening on 0.0.0.0:{PORT}")
    return runner


async def keepalive():
    if PING_INTERVAL_SEC <= 0:
        return
    timeout = aiohttp.ClientTimeout(total=15)
    while True:
        await asyncio.sleep(PING_INTERVAL_SEC)
        api = db.get("api_url", DEFAULT_API_URL)
        urls = [api.format(uid=PING_PROBE_UID) if PING_PROBE_UID else api.split("?")[0]]
        if SELF_PING_URL:
            urls.append(SELF_PING_URL.rstrip("/") + "/health")
        for url in urls:
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url) as response:
                        print(f"[keepalive] {url} -> {response.status}")
            except Exception as e:
                print("[keepalive] failed:", type(e).__name__)


async def main():
    if BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        raise RuntimeError("Set BOT_TOKEN environment variable before starting the bot.")
    runner = await health_server()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    task = asyncio.create_task(keepalive())
    try:
        await dp.start_polling(bot)
    finally:
        task.cancel()
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
