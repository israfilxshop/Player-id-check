import asyncio
import html
import json
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
DEFAULT_API_URL = os.getenv(
    "FF_API_URL",
    "https://auraffxserverinfocheckerapi.onrender.com/api/player?uid={uid}",
)
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
NOTIFY_CHAT_ID = os.getenv("NOTIFY_CHAT_ID", "").strip()
DB_PATH = os.getenv("DB_PATH", "bot_data.db")
PORT = int(os.getenv("PORT", "10000"))
PING_INTERVAL_SEC = int(os.getenv("PING_INTERVAL_SEC", "600"))
PING_PROBE_UID = os.getenv("PING_PROBE_UID", "").strip()
SELF_PING_URL = os.getenv("SELF_PING_URL", "").strip()

ITEM_NAMES: dict[str, str] = {"1300000118": "Pet #1300000118"}


class Storage:
    def __init__(self, db_path: str) -> None:
        parent = os.path.dirname(db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        with self.conn:
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
                    joined_at TEXT, searches INTEGER DEFAULT 0
                )
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS cache (
                    uid TEXT PRIMARY KEY, payload TEXT, updated_at TEXT
                )
            """)
            self.conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                ("api_url", DEFAULT_API_URL),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                ("maintenance", "0"),
            )

    def register_user(self, user_id: int, username: str | None, first_name: str | None) -> bool:
        is_new = self.conn.execute(
            "SELECT user_id FROM users WHERE user_id = ?", (user_id,)
        ).fetchone() is None
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            if is_new:
                self.conn.execute(
                    "INSERT INTO users (user_id, username, first_name, joined_at, searches) VALUES (?, ?, ?, ?, 0)",
                    (user_id, username or "", first_name or "", now),
                )
            else:
                self.conn.execute(
                    "UPDATE users SET username = ?, first_name = ? WHERE user_id = ?",
                    (username or "", first_name or "", user_id),
                )
        return is_new

    def increment_search(self, user_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE users SET searches = searches + 1 WHERE user_id = ?", (user_id,)
            )

    def get_all_user_ids(self) -> list[int]:
        return [int(r["user_id"]) for r in self.conn.execute("SELECT user_id FROM users")]

    def get_stats(self) -> tuple[int, int, int]:
        row = self.conn.execute(
            "SELECT COUNT(*) AS users_cnt, COALESCE(SUM(searches), 0) AS total_searches FROM users"
        ).fetchone()
        cache_row = self.conn.execute("SELECT COUNT(*) AS cached_cnt FROM cache").fetchone()
        return int(row["users_cnt"]), int(row["total_searches"]), int(cache_row["cached_cnt"])

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def save_cache(self, uid: str, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False)
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                "INSERT INTO cache (uid, payload, updated_at) VALUES (?, ?, ?) ON CONFLICT(uid) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at",
                (uid, raw, now),
            )

    def get_cache(self, uid: str) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT payload FROM cache WHERE uid = ?", (uid,)).fetchone()
        if not row:
            return None
        try:
            return json.loads(row["payload"])
        except json.JSONDecodeError:
            return None


storage = Storage(DB_PATH)


def is_admin(user_id: int | None) -> bool:
    return bool(ADMIN_IDS) and user_id is not None and user_id in ADMIN_IDS


def safe_str(val: Any, fallback: str = "N/A") -> str:
    if val is None:
        return fallback
    text = str(val).strip()
    if text == "" or text.lower() in {"none", "null"}:
        return fallback
    return html.escape(text)


def format_item_id(item_id: Any) -> str:
    raw = "" if item_id is None else str(item_id).strip()
    if not raw or raw.lower() in {"none", "null"}:
        return "N/A"
    mapped = ITEM_NAMES.get(raw)
    if mapped:
        return f"<code>{html.escape(raw)}</code> ({html.escape(mapped)})"
    return f"<code>{html.escape(raw)}</code>"


def format_timestamp(value: Any) -> str:
    if not value or str(value).lower() in {"none", "null"}:
        return "N/A"
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
        return dt.strftime("%d %b %Y, %H:%M UTC")
    except ValueError:
        return html.escape(text)


def parse_id_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(x) for x in value if x is not None]
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("[") and text.endswith("]"):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return [str(x) for x in parsed if x is not None]
            except json.JSONDecodeError:
                pass
    return []


def get_player(data: dict[str, Any]) -> dict[str, Any]:
    return data.get("player") if isinstance(data.get("player"), dict) else data


def extract_image_url(data: dict[str, Any]) -> str | None:
    p = get_player(data)
    for key in ("banner_image", "avatar_image", "banner_url", "avatar_url"):
        val = p.get(key) or data.get(key)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            return val
    return None


def build_profile_card(data: dict[str, Any]) -> str:
    p = get_player(data)
    guild = p.get("guild") if isinstance(p.get("guild"), dict) else {}
    pet = p.get("pet") if isinstance(p.get("pet"), dict) else {}
    br = p.get("battle_royale") if isinstance(p.get("battle_royale"), dict) else {}
    cs = p.get("clash_squad") if isinstance(p.get("clash_squad"), dict) else {}
    equip = p.get("equipment") if isinstance(p.get("equipment"), dict) else {}
    val = p.get("valuation") if isinstance(p.get("valuation"), dict) else {}
    outfits = parse_id_list(equip.get("outfits") or p.get("equipped_outfit"))
    skills = parse_id_list(equip.get("skills") or p.get("equipped_skills"))
    weapons = parse_id_list(equip.get("weapons") or p.get("equipped_weapon"))
    source_tag = "Cached" if data.get("cached") or p.get("cached") else "Live API"
    lines = [
        f"🎮 <b>FREE FIRE FULL PROFILE</b> <code>[{source_tag}]</code>",
        "━━━━━━━━━━━━━━━━━━━━",
        f"👤 <b>Name:</b> {safe_str(p.get('name'), 'Unknown')}",
        f"🆔 <b>UID:</b> <code>{safe_str(p.get('uid'))}</code>",
        f"🌍 <b>Region:</b> {safe_str(p.get('region_flag'), '')} {safe_str(p.get('region_name') or p.get('region'))} | <b>OB:</b> <code>{safe_str(p.get('release_version') or p.get('most_recent_ob'))}</code> (S{safe_str(p.get('season_id'))})",
        f"⭐ <b>Level:</b> <code>{safe_str(p.get('level'))}</code> | <b>EXP:</b> <code>{safe_str(p.get('exp'))}</code>",
        f"❤️ <b>Likes:</b> <code>{safe_str(p.get('likes'))}</code> | <b>Gender:</b> {safe_str(p.get('gender'))}",
        f"🏅 <b>Honor/Credit:</b> <code>{safe_str(p.get('honor_score'))}</code> / <code>{safe_str(p.get('credit_score'))}</code>",
        f"🎟️ <b>BP Badges:</b> <code>{safe_str(p.get('bp_badges'))}</code> | <b>Cost:</b> <code>{safe_str(p.get('diamond_cost'))}💎</code>",
        f"📝 <b>Bio:</b> <i>{safe_str(p.get('signature'), 'No signature')}</i>",
        "", "⏳ <b>Account Timeline</b>",
        f"• <b>Created:</b> {format_timestamp(p.get('created_at'))}",
        f"• <b>Last Login:</b> {format_timestamp(p.get('last_login'))}",
        f"• <b>Age:</b> <code>{safe_str(p.get('days_old'))}</code> days (<code>{safe_str(p.get('years_old'))}</code> yrs)",
        f"• <b>Mode Prefer:</b> {safe_str(p.get('mode_prefer'))} | <b>Active:</b> {safe_str(p.get('time_active'))}",
        "", "🏆 <b>Ranked Overview</b>",
        f"• <b>BR:</b> <b>{safe_str(br.get('tier'))}</b> — <code>{safe_str(br.get('points') or p.get('br_rank_point'))}</code> pts (#<code>{safe_str(br.get('current_rank') or p.get('br_rank'))}</code> | Max #{safe_str(br.get('max_rank') or p.get('br_max_rank'))})",
        f"• <b>CS:</b> <b>{safe_str(cs.get('tier'))}</b> — <code>{safe_str(cs.get('points') or p.get('cs_points'))}</code> pts (#<code>{safe_str(cs.get('current_rank') or p.get('cs_rank'))}</code> | Max #{safe_str(cs.get('max_rank') or p.get('cs_max_rank'))})",
        "", "🛡️ <b>Guild Snapshot</b>",
        f"• <b>Name:</b> {safe_str(guild.get('name') or p.get('guild_name'))} (Lv.<code>{safe_str(guild.get('level') or p.get('guild_level'))}</code>)",
        f"• <b>Members:</b> <code>{safe_str(guild.get('member_count') or p.get('guild_members'))}</code>/<code>{safe_str(guild.get('capacity') or p.get('guild_capacity'))}</code> | <b>ID:</b> <code>{safe_str(guild.get('id') or p.get('guild_id'))}</code>",
        "", "🐾 <b>Pet & Loadout Count</b>",
        f"• <b>Pet:</b> {format_item_id(pet.get('id') or p.get('pet_id'))} — Lv.<code>{safe_str(pet.get('level') or p.get('pet_level'))}</code> (EXP <code>{safe_str(pet.get('exp') or p.get('pet_exp'))}</code>)",
        f"• <b>Equipped:</b> <code>{len(outfits)}</code> outfits • <code>{len(skills)}</code> skills • <code>{len(weapons)}</code> weapons",
        "", "💎 <b>Valuation</b>",
        f"• <b>Tier:</b> <b>{safe_str(val.get('rarity_tier'))}</b> | <b>{safe_str(val.get('bdt'))}</b> (<code>{safe_str(val.get('usd'))}</code>)",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    return "\n".join(lines)


def build_guild_details(data: dict[str, Any]) -> str:
    p = get_player(data)
    g = p.get("guild") if isinstance(p.get("guild"), dict) else {}
    return "\n".join([
        "🛡️ <b>GUILD & LEADER DETAILS</b>", "━━━━━━━━━━━━━━━━━━━━",
        f"• <b>Guild Name:</b> {safe_str(g.get('name') or p.get('guild_name'))}",
        f"• <b>Guild ID:</b> <code>{safe_str(g.get('id') or p.get('guild_id'))}</code>",
        f"• <b>Level:</b> <code>{safe_str(g.get('level') or p.get('guild_level'))}</code> | <b>Members:</b> <code>{safe_str(g.get('member_count') or p.get('guild_members'))}</code>/<code>{safe_str(g.get('capacity') or p.get('guild_capacity'))}</code>",
        f"• <b>Owner ID:</b> <code>{safe_str(g.get('owner_id') or p.get('guild_owner_id'))}</code>", "",
        "👑 <b>Leader Info</b>",
        f"• <b>Name:</b> {safe_str(g.get('leader_name') or p.get('guild_leader_name'))}",
        f"• <b>UID:</b> <code>{safe_str(g.get('leader_uid') or p.get('guild_leader_uid'))}</code>",
        f"• <b>Region:</b> {safe_str(g.get('leader_region') or p.get('guild_leader_region'))} | <b>Lv:</b> <code>{safe_str(g.get('leader_level') or p.get('guild_leader_level'))}</code> | <b>Likes:</b> <code>{safe_str(g.get('leader_likes') or p.get('guild_leader_likes'))}</code>",
        f"• <b>EXP:</b> <code>{safe_str(g.get('leader_exp') or p.get('guild_leader_exp'))}</code>",
        f"• <b>BR Rank:</b> #<code>{safe_str(g.get('leader_br_rank') or p.get('guild_leader_br_rank'))}</code> (<code>{safe_str(g.get('leader_br_points') or p.get('guild_leader_br_points'))}</code> pts)",
        f"• <b>CS Rank:</b> #<code>{safe_str(g.get('leader_cs_rank') or p.get('guild_leader_cs_rank'))}</code> (<code>{safe_str(g.get('leader_cs_points') or p.get('guild_leader_cs_points'))}</code> pts)",
        f"• <b>Created:</b> {format_timestamp(g.get('leader_created_at') or p.get('guild_leader_created_at'))}",
        f"• <b>Last Login:</b> {format_timestamp(g.get('leader_last_login') or p.get('guild_leader_last_login'))}",
    ])


def build_equipment_text(data: dict[str, Any]) -> str:
    p = get_player(data)
    eq = p.get("equipment") if isinstance(p.get("equipment"), dict) else {}
    pet = p.get("pet") if isinstance(p.get("pet"), dict) else {}
    outfits = parse_id_list(eq.get("outfits") or p.get("equipped_outfit"))
    skills = parse_id_list(eq.get("skills") or p.get("equipped_skills"))
    weapons = parse_id_list(eq.get("weapons") or p.get("equipped_weapon"))
    return "\n".join([
        f"🎒 <b>EQUIPMENT & PET — {safe_str(p.get('name'))}</b>", "━━━━━━━━━━━━━━━━━━━━",
        f"• <b>Avatar ID:</b> {format_item_id(eq.get('avatar_id') or p.get('equipped_avatar_id'))}",
        f"• <b>Banner ID:</b> {format_item_id(eq.get('banner_id') or p.get('equipped_banner_id'))}",
        f"• <b>Badge/BP ID:</b> {format_item_id(eq.get('bp_id') or p.get('equipped_bp_id'))} ({safe_str(eq.get('bp_badges') or p.get('bp_badges'))} badges)",
        f"• <b>Head ID:</b> {format_item_id(eq.get('head_id') or p.get('head_id'))} | <b>Title:</b> {format_item_id(p.get('title'))}",
        f"• <b>Outfits ({len(outfits)}):</b> {', '.join(format_item_id(x) for x in outfits) or 'None'}",
        f"• <b>Skills ({len(skills)}):</b> {', '.join(format_item_id(x) for x in skills) or 'None'}",
        f"• <b>Weapons ({len(weapons)}):</b> {', '.join(format_item_id(x) for x in weapons) or 'None'}", "",
        "🐾 <b>Pet Details</b>",
        f"• <b>Pet:</b> {format_item_id(pet.get('id') or p.get('pet_id'))} | Lv.<code>{safe_str(pet.get('level') or p.get('pet_level'))}</code> (EXP <code>{safe_str(pet.get('exp') or p.get('pet_exp'))}</code>)",
        f"• <b>Skill:</b> {format_item_id(pet.get('skill_id') or p.get('pet_selected_skill_id'))}",
        f"• <b>Skin:</b> {format_item_id(pet.get('skin_id') or p.get('pet_skin_id'))}",
    ])


def action_keyboard(uid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🛡️ Guild & Leader", callback_data=f"guild:{uid}"),
            InlineKeyboardButton(text="🎒 Equipment & Pet", callback_data=f"eq:{uid}"),
        ],
        [
            InlineKeyboardButton(text="📋 All Fields (104)", callback_data=f"fields:{uid}"),
            InlineKeyboardButton(text="📄 Summary JSON", callback_data=f"json:{uid}"),
        ],
        [InlineKeyboardButton(text="🔄 Refresh Data", callback_data=f"refresh:{uid}")],
    ])


def admin_keyboard() -> InlineKeyboardMarkup:
    maint = storage.get_setting("maintenance", "0") == "1"
    label = "🟢 Maintenance: ON (Click OFF)" if maint else "🔴 Maintenance: OFF (Click ON)"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data="adm:toggle_maint")],
        [InlineKeyboardButton(text="📊 Refresh Stats", callback_data="adm:stats")],
    ])


async def fetch_player_data(uid: str) -> dict[str, Any]:
    api_template = storage.get_setting("api_url", DEFAULT_API_URL)
    url = api_template.format(uid=uid)
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            resp.raise_for_status()
            result = await resp.json()
            if not isinstance(result, dict):
                raise ValueError("API returned a non-object JSON response")
            return result


async def keepalive_loop() -> None:
    if PING_INTERVAL_SEC <= 0:
        return
    timeout = aiohttp.ClientTimeout(total=15)
    while True:
        await asyncio.sleep(PING_INTERVAL_SEC)
        api_template = storage.get_setting("api_url", DEFAULT_API_URL)
        api_probe = api_template.format(uid=PING_PROBE_UID) if PING_PROBE_UID else api_template.split("?")[0]
        targets = [api_probe]
        if SELF_PING_URL:
            targets.append(SELF_PING_URL.rstrip("/") + "/health")
        for url in targets:
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url) as resp:
                        print(f"[keepalive] {url} -> {resp.status}")
            except Exception as exc:
                print(f"[keepalive] {url} failed: {type(exc).__name__}")


async def start_web_server() -> web.AppRunner:
    async def health(_: web.Request) -> web.Response:
        return web.json_response({"status": "ok", "service": "ff-telegram-bot"})
    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"[web] listening on 0.0.0.0:{PORT}")
    return runner


async def notify_new_user(bot: Bot, message: Message) -> None:
    if not NOTIFY_CHAT_ID or not message.from_user:
        return
    u = message.from_user
    text = (
        "🆕 <b>New Bot User Joined</b>\n"
        f"• <b>Name:</b> {safe_str(u.full_name)}\n"
        f"• <b>Username:</b> @{safe_str(u.username, 'none')}\n"
        f"• <b>ID:</b> <code>{u.id}</code>"
    )
    try:
        await bot.send_message(chat_id=NOTIFY_CHAT_ID, text=text)
    except Exception as exc:
        print(f"[notify] failed: {type(exc).__name__}")


dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(message: Message, bot: Bot) -> None:
    if message.from_user:
        is_new = storage.register_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
        if is_new:
            await notify_new_user(bot, message)
    await message.answer(
        "👋 স্বাগতম! Free Fire প্লেয়ারের সব ডিটেলস দেখতে লিখুন:\n"
        "<code>/&lt;UID&gt;</code>\n\n"
        "⚠️ <b>নিয়ম:</b> শুধু <code>/&lt;UID&gt;</code> ফরম্যাটে দিতে হবে।\n"
        "• <code>/uid &lt;UID&gt;</code> দিলে কাজ করবে না\n"
        "• শুধু <code>&lt;UID&gt;</code> দিলে কাজ করবে না"
    )


@dp.message(F.text.regexp(r"^/\d{5,15}$"))
async def cmd_slash_uid(message: Message, bot: Bot) -> None:
    if message.from_user:
        is_new = storage.register_user(message.from_user.id, message.from_user.username, message.from_user.first_name)
        if is_new:
            await notify_new_user(bot, message)
    if storage.get_setting("maintenance", "0") == "1" and not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("🛠️ বট বর্তমানে মেইনটেন্যান্স মোডে আছে। কিছুক্ষণ পর চেষ্টা করুন।")
        return
    uid = (message.text or "").lstrip("/").strip()
    loading_msg = await message.answer(f"⏳ UID <code>{uid}</code> এর সব তথ্য আনা হচ্ছে...")
    try:
        data = await fetch_player_data(uid)
        storage.save_cache(uid, data)
        if message.from_user:
            storage.increment_search(message.from_user.id)
        card = build_profile_card(data)
        img_url = extract_image_url(data)
        await loading_msg.delete()
        if img_url and len(card) <= 1024:
            await message.answer_photo(photo=img_url, caption=card, reply_markup=action_keyboard(uid))
        else:
            await message.answer(card, reply_markup=action_keyboard(uid))
    except Exception as exc:
        cached = storage.get_cache(uid)
        if cached:
            card = build_profile_card(cached) + "\n<i>⚠️ Live API ডাউন, DB Cache দেখানো হচ্ছে।</i>"
            await loading_msg.edit_text(card, reply_markup=action_keyboard(uid))
        else:
            await loading_msg.edit_text(
                f"❌ ডেটা আনা যায়নি (<code>{html.escape(type(exc).__name__)}</code>)। পরে আবার চেষ্টা করুন।"
            )


@dp.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("⛔ এই প্যানেলে ঢোকার অনুমতি আপনার নেই।")
        return
    users_cnt, total_searches, cached_cnt = storage.get_stats()
    api_url = storage.get_setting("api_url", DEFAULT_API_URL)
    maint = "ON" if storage.get_setting("maintenance", "0") == "1" else "OFF"
    text = (
        "⚙️ <b>ADMIN PANEL</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Total Users:</b> <code>{users_cnt}</code>\n"
        f"• <b>Total Searches:</b> <code>{total_searches}</code>\n"
        f"• <b>Cached UIDs:</b> <code>{cached_cnt}</code>\n"
        f"• <b>Maintenance:</b> <code>{maint}</code>\n"
        f"• <b>API URL:</b> <code>{html.escape(api_url)}</code>\n\n"
        "কমান্ডসমূহ:\n• <code>/setapi &lt;url_with_{uid}&gt;</code>\n• <code>/broadcast &lt;message&gt;</code>"
    )
    await message.answer(text, reply_markup=admin_keyboard())


@dp.message(Command("setapi"))
async def cmd_setapi(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("⛔ অনুমতি নেই।")
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or "{uid}" not in parts[1]:
        await message.answer("⚠️ ব্যবহার: <code>/setapi https://.../api/player?uid={uid}</code>")
        return
    new_url = parts[1].strip()
    storage.set_setting("api_url", new_url)
    await message.answer(f"✅ API URL আপডেট হয়েছে:\n<code>{html.escape(new_url)}</code>")


@dp.message(Command("broadcast"))
async def cmd_broadcast(message: Message, bot: Bot) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("⛔ অনুমতি নেই।")
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.answer("⚠️ ব্যবহার: <code>/broadcast আপনার মেসেজ</code>")
        return
    msg_text = parts[1].strip()
    user_ids = storage.get_all_user_ids()
    sent = failed = 0
    status_msg = await message.answer(f"📣 ব্রডকাস্ট শুরু হচ্ছে ({len(user_ids)} users)...")
    for uid in user_ids:
        try:
            await bot.send_message(uid, f"📢 <b>Announcement</b>\n\n{html.escape(msg_text)}")
            sent += 1
            await asyncio.sleep(0.05)
        except Exception:
            failed += 1
    await status_msg.edit_text(f"✅ ব্রডকাস্ট সম্পন্ন: Sent <code>{sent}</code>, Failed <code>{failed}</code>")


@dp.callback_query(F.data.startswith("adm:"))
async def cb_admin(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    action = callback.data.split(":", 1)[1]
    if action == "toggle_maint":
        cur = storage.get_setting("maintenance", "0")
        storage.set_setting("maintenance", "0" if cur == "1" else "1")
        await callback.answer("Maintenance আপডেট হয়েছে")
    else:
        await callback.answer("Stats আপডেট হয়েছে")
    users_cnt, total_searches, cached_cnt = storage.get_stats()
    api_url = storage.get_setting("api_url", DEFAULT_API_URL)
    maint = "ON" if storage.get_setting("maintenance", "0") == "1" else "OFF"
    text = (
        "⚙️ <b>ADMIN PANEL</b>\n━━━━━━━━━━━━━━━━━━━━\n"
        f"• <b>Total Users:</b> <code>{users_cnt}</code>\n"
        f"• <b>Total Searches:</b> <code>{total_searches}</code>\n"
        f"• <b>Cached UIDs:</b> <code>{cached_cnt}</code>\n"
        f"• <b>Maintenance:</b> <code>{maint}</code>\n"
        f"• <b>API URL:</b> <code>{html.escape(api_url)}</code>"
    )
    await callback.message.edit_text(text, reply_markup=admin_keyboard())


@dp.callback_query(F.data.startswith("guild:"))
async def cb_guild(callback: CallbackQuery) -> None:
    uid = callback.data.split(":", 1)[1]
    data = storage.get_cache(uid)
    if not data:
        await callback.answer("ক্যাশ শেষ, আবার /<UID> দিন।", show_alert=True)
        return
    await callback.message.answer(build_guild_details(data))
    await callback.answer()


@dp.callback_query(F.data.startswith("eq:"))
async def cb_eq(callback: CallbackQuery) -> None:
    uid = callback.data.split(":", 1)[1]
    data = storage.get_cache(uid)
    if not data:
        await callback.answer("ক্যাশ শেষ, আবার /<UID> দিন।", show_alert=True)
        return
    await callback.message.answer(build_equipment_text(data))
    await callback.answer()


@dp.callback_query(F.data.startswith("fields:"))
async def cb_fields(callback: CallbackQuery) -> None:
    uid = callback.data.split(":", 1)[1]
    data = storage.get_cache(uid)
    if not data:
        await callback.answer("ক্যাশ শেষ, আবার /<UID> দিন।", show_alert=True)
        return
    all_fields = data.get("all_fields") or get_player(data).get("all_fields") or []
    lines = [
        f"• <b>{safe_str(item.get('label'))}:</b> <code>{safe_str(item.get('value'))}</code>"
        for item in all_fields if isinstance(item, dict)
    ]
    chunk, part = "", 1
    for line in lines:
        if len(chunk) + len(line) + 1 > 3800:
            await callback.message.answer(f"📋 <b>All Fields (Part {part})</b>\n" + chunk)
            chunk, part = line + "\n", part + 1
        else:
            chunk += line + "\n"
    if chunk:
        await callback.message.answer(f"📋 <b>All Fields (Part {part})</b>\n" + chunk)
    await callback.answer()


@dp.callback_query(F.data.startswith("json:"))
async def cb_json(callback: CallbackQuery) -> None:
    uid = callback.data.split(":", 1)[1]
    data = storage.get_cache(uid)
    if not data:
        await callback.answer("ক্যাশ শেষ, আবার /<UID> দিন।", show_alert=True)
        return
    clean_copy = {k: v for k, v in data.items() if k not in {"all_fields", "raw_data"}}
    pretty = json.dumps(clean_copy, ensure_ascii=False, indent=2)[:3800]
    await callback.message.answer(f"<pre>{html.escape(pretty)}</pre>")
    await callback.answer()


@dp.callback_query(F.data.startswith("refresh:"))
async def cb_refresh(callback: CallbackQuery) -> None:
    uid = callback.data.split(":", 1)[1]
    await callback.answer("রিফ্রেশ হচ্ছে...")
    try:
        data = await fetch_player_data(uid)
        storage.save_cache(uid, data)
        card = build_profile_card(data)
        if callback.message.photo:
            await callback.message.edit_caption(caption=card, reply_markup=action_keyboard(uid))
        else:
            await callback.message.edit_text(card, reply_markup=action_keyboard(uid))
    except Exception:
        await callback.message.answer("⚠️ রিফ্রেশ করা যায়নি।")


async def main() -> None:
    if BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        raise RuntimeError("Set BOT_TOKEN environment variable before starting the bot.")
    runner = await start_web_server()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    keepalive_task = asyncio.create_task(keepalive_loop())
    try:
        await dp.start_polling(bot)
    finally:
        keepalive_task.cancel()
        await runner.cleanup()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
