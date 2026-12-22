import asyncio
import html
import io
import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from PIL import Image, ImageDraw, ImageFont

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


def safe_plain(val: Any, fallback: str = "N/A") -> str:
    if val is None:
        return fallback
    text = str(val).strip()
    if text == "" or text.lower() in {"none", "null"}:
        return fallback
    return text


def safe_str(val: Any, fallback: str = "N/A") -> str:
    return html.escape(safe_plain(val, fallback))


def format_gender(raw_gender: Any) -> str:
    if raw_gender is None:
        return "N/A"
    val = str(raw_gender).strip().lower()
    if val in {"", "none", "null"}:
        return "N/A"
    if val in {"male", "m", "1", "gender_male", "boy"}:
        return "Male"
    if val in {"female", "f", "2", "gender_female", "girl"}:
        return "Female"
    return f"Unknown ({str(raw_gender).strip()})"


def format_item_id(item_id: Any) -> str:
    raw = "" if item_id is None else str(item_id).strip()
    if not raw or raw.lower() in {"none", "null"}:
        return "N/A"
    mapped = ITEM_NAMES.get(raw)
    return f"{raw} ({mapped})" if mapped else raw


def format_timestamp(value: Any) -> str:
    if not value or str(value).lower() in {"none", "null"}:
        return "N/A"
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text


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


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _render_table_png(title: str, sections: list[tuple[str, list[tuple[str, str]]]]) -> io.BytesIO:
    width = 960
    pad_x = 42
    col_split = 360
    row_h = 62
    sec_h = 68
    title_h = 104
    section_gap = 30

    total_h = title_h + 36
    for sec_title, rows in sections:
        total_h += (sec_h + 6 if sec_title else 0) + len(rows) * row_h + section_gap

    img = Image.new("RGB", (width, total_h), "#EEF2F7")
    draw = ImageDraw.Draw(img)

    f_title = _load_font(29, bold=True)
    f_sec = _load_font(22, bold=True)
    f_key = _load_font(20, bold=False)
    f_val = _load_font(20, bold=True)

    # Top Title Bar with generous vertical spacing
    draw.rounded_rectangle(
        [(28, 22), (width - 28, title_h)],
        radius=16,
        fill="#FFFFFF",
        outline="#CBD5E1",
        width=2,
    )
    draw.text(
        (width // 2, 22 + (title_h - 22) // 2),
        title,
        fill="#0F172A",
        font=f_title,
        anchor="mm",
    )

    y = title_h + 26
    for sec_title, rows in sections:
        if sec_title:
            draw.text(
                (width // 2, y + sec_h // 2),
                sec_title,
                fill="#1E293B",
                font=f_sec,
                anchor="mm",
            )
            y += sec_h + 6

        table_top = y
        table_bottom = y + len(rows) * row_h
        draw.rounded_rectangle(
            [(pad_x, table_top), (width - pad_x, table_bottom)],
            radius=14,
            fill="#FFFFFF",
            outline="#CBD5E1",
            width=2,
        )

        for idx, (k, v) in enumerate(rows):
            ry = table_top + idx * row_h
            if idx % 2 == 1:
                draw.rectangle(
                    [(pad_x + 2, ry + 1), (width - pad_x - 2, ry + row_h - 1)],
                    fill="#F8FAFC",
                )
            if idx > 0:
                draw.line([(pad_x, ry), (width - pad_x, ry)], fill="#E2E8F0", width=2)
            draw.line([(col_split, ry), (col_split, ry + row_h)], fill="#E2E8F0", width=2)

            draw.text(
                (pad_x + 24, ry + row_h // 2),
                k[:28],
                fill="#334155",
                font=f_key,
                anchor="lm",
            )
            draw.text(
                (col_split + 26, ry + row_h // 2),
                " ".join(v.split())[:42],
                fill="#0F172A",
                font=f_val,
                anchor="lm",
            )

        y = table_bottom + section_gap

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    buf.seek(0)
    return buf


def generate_profile_png(data: dict[str, Any], elapsed_sec: float = 0.0, from_cache: bool = False) -> io.BytesIO:
    p = get_player(data)
    g = p.get("guild") if isinstance(p.get("guild"), dict) else {}
    pet = p.get("pet") if isinstance(p.get("pet"), dict) else {}
    br = p.get("battle_royale") if isinstance(p.get("battle_royale"), dict) else {}
    cs = p.get("clash_squad") if isinstance(p.get("clash_squad"), dict) else {}
    eq = p.get("equipment") if isinstance(p.get("equipment"), dict) else {}
    outfits = parse_id_list(eq.get("outfits") or p.get("equipped_outfit"))
    weapons = parse_id_list(eq.get("weapons") or p.get("equipped_weapon"))
    bdt_now = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime("%I:%M:%S %p BDT")
    api_status = "Cached OK" if from_cache else "1/1 online SUCCESS"
    raw_gender = p.get("gender") or p.get("gender_name") or p.get("sex")

    sections = [
        ("", [
            ("Name", safe_plain(p.get("name"), "Unknown")),
            ("UID", safe_plain(p.get("uid"))),
            ("Region", safe_plain(p.get("region_name") or p.get("region"))),
            ("Level", safe_plain(p.get("level"))),
            ("EXP", safe_plain(p.get("exp"))),
            ("Likes", safe_plain(p.get("likes"))),
            ("Gender", format_gender(raw_gender)),
            ("Credit / Honor", f"{safe_plain(p.get('credit_score'))} / {safe_plain(p.get('honor_score'))}"),
            ("Account Age", f"{safe_plain(p.get('days_old'))} days ({safe_plain(p.get('years_old'))} yrs)"),
            ("Created At", format_timestamp(p.get("created_at"))),
            ("Last Login", format_timestamp(p.get("last_login"))),
            ("Version", safe_plain(p.get("release_version") or p.get("most_recent_ob"))),
            ("Bio", safe_plain(p.get("signature"), "No signature")),
        ]),
        ("Rank Details", [
            ("Season ID", safe_plain(p.get("season_id"))),
            ("BR Points", safe_plain(br.get("points") or p.get("br_rank_point"))),
            ("BR Max Rank", safe_plain(br.get("max_rank") or p.get("br_max_rank"))),
            ("CS Points", safe_plain(cs.get("points") or p.get("cs_points"))),
            ("CS Max Rank", safe_plain(cs.get("max_rank") or p.get("cs_max_rank"))),
        ]),
        ("Equipped Loadout", [
            ("Avatar", format_item_id(eq.get("avatar_id") or p.get("equipped_avatar_id"))),
            ("Banner", format_item_id(eq.get("banner_id") or p.get("equipped_banner_id"))),
            ("BP Badges", safe_plain(eq.get("bp_badges") or p.get("bp_badges"))),
            ("Weapons", ", ".join(weapons[:2]) if weapons else "N/A"),
            ("Outfits", f"{len(outfits)} equipped"),
        ]),
        ("Pet Info", [
            ("Pet ID", format_item_id(pet.get("id") or p.get("pet_id"))),
            ("Pet Level", safe_plain(pet.get("level") or p.get("pet_level"))),
            ("Pet EXP", safe_plain(pet.get("exp") or p.get("pet_exp"))),
        ]),
        ("Guild & Leader", [
            ("Guild Name", safe_plain(g.get("name") or p.get("guild_name"))),
            ("Guild ID", safe_plain(g.get("id") or p.get("guild_id"))),
            ("Guild Level", safe_plain(g.get("level") or p.get("guild_level"))),
            ("Members", f"{safe_plain(g.get('member_count') or p.get('guild_members'))}/{safe_plain(g.get('capacity') or p.get('guild_capacity'))}"),
        ]),
        ("API Telemetry", [
            ("API", api_status),
            ("SPEED", f"{elapsed_sec:.2f} sec"),
            ("TIME", bdt_now),
        ]),
    ]
    return _render_table_png("FREE FIRE PLAYER FULL INFO", sections)


def generate_guild_png(data: dict[str, Any], elapsed_sec: float = 0.0) -> io.BytesIO:
    p = get_player(data)
    g = p.get("guild") if isinstance(p.get("guild"), dict) else {}
    bdt_now = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime("%I:%M:%S %p BDT")
    sections = [
        ("Guild Overview", [
            ("Guild Name", safe_plain(g.get("name") or p.get("guild_name"))),
            ("Guild ID", safe_plain(g.get("id") or p.get("guild_id"))),
            ("Guild Level", safe_plain(g.get("level") or p.get("guild_level"))),
            ("Members", f"{safe_plain(g.get('member_count') or p.get('guild_members'))}/{safe_plain(g.get('capacity') or p.get('guild_capacity'))}"),
            ("Owner ID", safe_plain(g.get("owner_id") or p.get("guild_owner_id"))),
        ]),
        ("Leader Info", [
            ("Name", safe_plain(g.get("leader_name") or p.get("guild_leader_name"))),
            ("UID", safe_plain(g.get("leader_uid") or p.get("guild_leader_uid"))),
            ("Region", safe_plain(g.get("leader_region") or p.get("guild_leader_region"))),
            ("Level / Likes", f"{safe_plain(g.get('leader_level') or p.get('guild_leader_level'))} / {safe_plain(g.get('leader_likes') or p.get('guild_leader_likes'))}"),
            ("BR Rank", f"#{safe_plain(g.get('leader_br_rank') or p.get('guild_leader_br_rank'))} ({safe_plain(g.get('leader_br_points') or p.get('guild_leader_br_points'))} pts)"),
            ("CS Rank", f"#{safe_plain(g.get('leader_cs_rank') or p.get('guild_leader_cs_rank'))} ({safe_plain(g.get('leader_cs_points') or p.get('guild_leader_cs_points'))} pts)"),
            ("Created", format_timestamp(g.get("leader_created_at") or p.get("guild_leader_created_at"))),
            ("Last Login", format_timestamp(g.get("leader_last_login") or p.get("guild_leader_last_login"))),
        ]),
        ("API Telemetry", [
            ("SPEED", f"{elapsed_sec:.2f} sec"),
            ("TIME", bdt_now),
        ]),
    ]
    return _render_table_png("GUILD & LEADER DETAILS", sections)


def generate_equipment_png(data: dict[str, Any], elapsed_sec: float = 0.0) -> io.BytesIO:
    p = get_player(data)
    eq = p.get("equipment") if isinstance(p.get("equipment"), dict) else {}
    pet = p.get("pet") if isinstance(p.get("pet"), dict) else {}
    outfits = parse_id_list(eq.get("outfits") or p.get("equipped_outfit"))
    skills = parse_id_list(eq.get("skills") or p.get("equipped_skills"))
    weapons = parse_id_list(eq.get("weapons") or p.get("equipped_weapon"))
    bdt_now = (datetime.now(timezone.utc) + timedelta(hours=6)).strftime("%I:%M:%S %p BDT")
    sections = [
        ("Equipped Loadout", [
            ("Player Name", safe_plain(p.get("name"), "Unknown")),
            ("Avatar ID", format_item_id(eq.get("avatar_id") or p.get("equipped_avatar_id"))),
            ("Banner ID", format_item_id(eq.get("banner_id") or p.get("equipped_banner_id"))),
            ("BP Badges", safe_plain(eq.get("bp_badges") or p.get("bp_badges"))),
            ("Head ID", format_item_id(eq.get("head_id") or p.get("head_id"))),
            ("Outfits", f"{len(outfits)} ({', '.join(outfits[:2])})" if outfits else "None"),
            ("Skills", f"{len(skills)} ({', '.join(skills[:2])})" if skills else "None"),
            ("Weapons", f"{len(weapons)} ({', '.join(weapons[:2])})" if weapons else "None"),
        ]),
        ("Pet Details", [
            ("Pet ID", format_item_id(pet.get("id") or p.get("pet_id"))),
            ("Pet Level", safe_plain(pet.get("level") or p.get("pet_level"))),
            ("Pet EXP", safe_plain(pet.get("exp") or p.get("pet_exp"))),
            ("Skill ID", format_item_id(pet.get("skill_id") or p.get("pet_selected_skill_id"))),
            ("Skin ID", format_item_id(pet.get("skin_id") or p.get("pet_skin_id"))),
        ]),
        ("API Telemetry", [
            ("SPEED", f"{elapsed_sec:.2f} sec"),
            ("TIME", bdt_now),
        ]),
    ]
    return _render_table_png("EQUIPMENT & PET INFO", sections)


def pick_keyboard(uid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🆔 Player ID Check", callback_data=f"pick:profile:{uid}"),
            InlineKeyboardButton(text="🛡️ Guild & Leader", callback_data=f"pick:guild:{uid}"),
        ],
        [
            InlineKeyboardButton(text="🎒 Equipment & Pet", callback_data=f"pick:eq:{uid}"),
            InlineKeyboardButton(text="📋 All Fields (104)", callback_data=f"pick:fields:{uid}"),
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


async def get_or_fetch_data(uid: str, user_id: int | None = None, force_refresh: bool = False) -> tuple[dict[str, Any], bool, float]:
    t0 = time.perf_counter()
    if not force_refresh:
        cached = storage.get_cache(uid)
        if cached:
            return cached, True, time.perf_counter() - t0
    try:
        data = await fetch_player_data(uid)
        storage.save_cache(uid, data)
        if user_id:
            storage.increment_search(user_id)
        return data, False, time.perf_counter() - t0
    except Exception:
        cached = storage.get_cache(uid)
        if cached:
            return cached, True, time.perf_counter() - t0
        raise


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
        "🆕 <b>New Bot User Joined</b>\n\n"
        f"• <b>Name:</b> {safe_str(u.full_name)}\n\n"
        f"• <b>Username:</b> @{safe_str(u.username, 'none')}\n\n"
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
        "👋 স্বাগতম! <b>Israfil UID Checker</b>-এ Free Fire ID-র তথ্য দেখতে পাঠান:\n"
        "<code>/&lt;UID&gt;</code>\n\n"
        "📌 UID পাঠানোর পর নিচে ইনলাইন বাটন আসবে—আপনার যেটি খুশি সেটি বেছে নিয়ে সুন্দর PNG কার্ড আকারে চেক করতে পারবেন।"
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
    await message.answer(
        f"🆔 UID: <code>{uid}</code>\n\n"
        "আপনি কোন তথ্যটি চেক করতে চান? নিচের বাটন থেকে বেছে নিন 👇",
        reply_markup=pick_keyboard(uid),
    )


@dp.callback_query(F.data.startswith("pick:"))
async def cb_pick(callback: CallbackQuery) -> None:
    _, target, uid = callback.data.split(":", 2)
    await callback.answer("কার্ড তৈরি হচ্ছে...")
    try:
        data, from_cache, elapsed = await get_or_fetch_data(uid, callback.from_user.id)
    except Exception as exc:
        await callback.message.answer(
            f"❌ ডেটা আনা যায়নি (<code>{html.escape(type(exc).__name__)}</code>)। পরে আবার চেষ্টা করুন।"
        )
        return

    if target == "profile":
        png_buf = generate_profile_png(data, elapsed_sec=elapsed, from_cache=from_cache)
        photo = BufferedInputFile(png_buf.read(), filename=f"profile_{uid}.png")
        await callback.message.answer_photo(
            photo=photo,
            caption=f"🆔 <b>UID:</b> <code>{uid}</code>",
            reply_markup=pick_keyboard(uid),
        )
    elif target == "guild":
        png_buf = generate_guild_png(data, elapsed_sec=elapsed)
        photo = BufferedInputFile(png_buf.read(), filename=f"guild_{uid}.png")
        await callback.message.answer_photo(
            photo=photo,
            caption=f"🛡️ <b>Guild Details — UID:</b> <code>{uid}</code>",
            reply_markup=pick_keyboard(uid),
        )
    elif target == "eq":
        png_buf = generate_equipment_png(data, elapsed_sec=elapsed)
        photo = BufferedInputFile(png_buf.read(), filename=f"equipment_{uid}.png")
        await callback.message.answer_photo(
            photo=photo,
            caption=f"🎒 <b>Equipment & Pet — UID:</b> <code>{uid}</code>",
            reply_markup=pick_keyboard(uid),
        )
    elif target == "fields":
        all_fields = data.get("all_fields") or get_player(data).get("all_fields") or []
        lines = [
            f"• <b>{safe_str(item.get('label'))}:</b> <code>{safe_str(item.get('value'))}</code>\n"
            for item in all_fields if isinstance(item, dict)
        ]
        if not lines:
            await callback.message.answer("ℹ️ এই UID-র জন্য কোনো অতিরিক্ত ফিল্ড পাওয়া যায়নি।")
            return
        chunk, part = "", 1
        for line in lines:
            if chunk and len(chunk) + len(line) + 1 > 3800:
                await callback.message.answer(f"📋 <b>All Fields (Part {part})</b>\n\n" + chunk)
                chunk, part = line + "\n", part + 1
            else:
                chunk += line + "\n"
        if chunk:
            await callback.message.answer(f"📋 <b>All Fields (Part {part})</b>\n\n" + chunk)


@dp.callback_query(F.data.startswith("refresh:"))
async def cb_refresh(callback: CallbackQuery) -> None:
    uid = callback.data.split(":", 1)[1]
    if storage.get_setting("maintenance", "0") == "1" and not is_admin(callback.from_user.id):
        await callback.answer("🛠️ বট মেইনটেন্যান্স মোডে আছে।", show_alert=True)
        return
    await callback.answer("রিফ্রেশ হচ্ছে...")
    try:
        data, from_cache, elapsed = await get_or_fetch_data(uid, callback.from_user.id, force_refresh=True)
        png_buf = generate_profile_png(data, elapsed_sec=elapsed, from_cache=from_cache)
        photo = BufferedInputFile(png_buf.read(), filename=f"profile_{uid}.png")
        title = "⚠️ <b>Cached — UID:</b>" if from_cache else "🔄 <b>Updated — UID:</b>"
        await callback.message.answer_photo(
            photo=photo,
            caption=f"{title} <code>{uid}</code>",
            reply_markup=pick_keyboard(uid),
        )
    except Exception as exc:
        print(f"[refresh] failed: {type(exc).__name__}")
        await callback.message.answer("⚠️ রিফ্রেশ করা যায়নি।")


def admin_text() -> str:
    users_cnt, total_searches, cached_cnt = storage.get_stats()
    api_url = storage.get_setting("api_url", DEFAULT_API_URL)
    maint = "ON" if storage.get_setting("maintenance", "0") == "1" else "OFF"
    return (
        "⚙️ <b>ADMIN PANEL</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
        f"• <b>Total Users:</b> <code>{users_cnt}</code>\n\n"
        f"• <b>Total Searches:</b> <code>{total_searches}</code>\n\n"
        f"• <b>Cached UIDs:</b> <code>{cached_cnt}</code>\n\n"
        f"• <b>Maintenance:</b> <code>{maint}</code>\n\n"
        f"• <b>API URL:</b> <code>{html.escape(api_url)}</code>\n\n"
        "কমান্ডসমূহ:\n• <code>/setapi &lt;url_with_{uid}&gt;</code>\n• <code>/broadcast &lt;message&gt;</code>"
    )


@dp.message(Command("admin"))
async def cmd_admin(message: Message) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await message.answer("⛔ এই প্যানেলে ঢোকার অনুমতি আপনার নেই।")
        return
    await message.answer(admin_text(), reply_markup=admin_keyboard())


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
    await message.answer(f"✅ API URL আপডেট হয়েছে:\n<code>{html.escape(new_url)}</code>")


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
        await callback.answer("Maintenance আপডেট হয়েছে")
    else:
        await callback.answer("Stats আপডেট হয়েছে")
    try:
        await callback.message.edit_text(admin_text(), reply_markup=admin_keyboard())
    except TelegramBadRequest as exc:
        # Telegram rejects an edit when nothing has changed
        if "message is not modified" not in str(exc):
            raise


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
