import asyncio
import html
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
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

# ================= CONFIG =================
BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
DEFAULT_API_URL = os.getenv(
    "FF_API_URL",
    "https://auraffxserverinfocheckerapi.onrender.com/api/player?uid={uid}",
)
# Owner IDs (cannot be blocked or removed as admin)
ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}
# Group/Channel ID where new user alerts, auto-mirrored checks, and broadcasts can be sent
NOTIFY_CHAT_ID = os.getenv("NOTIFY_CHAT_ID", "").strip()
GROUP_CHAT_ID = os.getenv("GROUP_CHAT_ID", NOTIFY_CHAT_ID).strip()
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "IsrafilxShop").lstrip("@").strip()

DB_PATH = os.getenv("DB_PATH", "bot_data.db")
CACHE_TTL_SEC = int(os.getenv("CACHE_TTL_SEC", "300"))
TYPING_DELAY_SEC = float(os.getenv("TYPING_DELAY_SEC", "1.0"))
# Fixed to False (Normal) by default so Male/Female is NOT flipped
FLIP_GENDER = os.getenv("FLIP_GENDER", "0").strip().lower() in {"1", "true", "yes", "on"}
PORT = int(os.getenv("PORT", "10000"))
PING_INTERVAL_SEC = int(os.getenv("PING_INTERVAL_SEC", "600"))
PING_PROBE_UID = os.getenv("PING_PROBE_UID", "").strip()
SELF_PING_URL = os.getenv("SELF_PING_URL", "").strip()

# Price estimate settings
USD_BDT_RATE = float(os.getenv("USD_BDT_RATE", "123"))
PRICE_PER_LEVEL = float(os.getenv("PRICE_PER_LEVEL", "20"))
PRICE_PER_1000_LIKES = float(os.getenv("PRICE_PER_1000_LIKES", "30"))
PRICE_PER_YEAR = float(os.getenv("PRICE_PER_YEAR", "200"))
PRICE_PER_BADGE = float(os.getenv("PRICE_PER_BADGE", "2"))

ITEM_NAMES: dict[str, str] = {"1300000118": "Pet 1300000118"}


# ================= FSM STATES =================
class AdminStates(StatesGroup):
    waiting_api_url = State()
    waiting_broadcast_msg = State()


# ================= STORAGE =================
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
                    user_id INTEGER PRIMARY KEY,
                    username TEXT,
                    first_name TEXT,
                    joined_at TEXT,
                    searches INTEGER DEFAULT 0,
                    is_blocked INTEGER DEFAULT 0,
                    is_admin INTEGER DEFAULT 0
                )
            """)
            # Migrate existing DB columns safely if upgrading from older version
            cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(users)")}
            if "is_blocked" not in cols:
                self.conn.execute("ALTER TABLE users ADD COLUMN is_blocked INTEGER DEFAULT 0")
            if "is_admin" not in cols:
                self.conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER DEFAULT 0")

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)
            """)
            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS cache (
                    uid TEXT PRIMARY KEY, payload TEXT, updated_at TEXT
                )
            """)
            defaults = {
                "api_url": DEFAULT_API_URL,
                "maintenance": "0",
                "bot_reply_enabled": "1",
            }
            for k, v in defaults.items():
                self.conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v)
                )

    def register_user(self, user_id: int, username: str | None, first_name: str | None) -> bool:
        is_new = self.conn.execute(
            "SELECT user_id FROM users WHERE user_id = ?", (user_id,)
        ).fetchone() is None
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            if is_new:
                self.conn.execute(
                    """INSERT INTO users (user_id, username, first_name, joined_at, searches, is_blocked, is_admin)
                       VALUES (?, ?, ?, ?, 0, 0, 0)""",
                    (user_id, username or "", first_name or "", now),
                )
            else:
                self.conn.execute(
                    "UPDATE users SET username = ?, first_name = ? WHERE user_id = ?",
                    (username or "", first_name or "", user_id),
                )
        return is_new

    def get_user(self, user_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)).fetchone()

    def get_users_page(self, offset: int = 0, limit: int = 8) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM users ORDER BY joined_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            )
        )

    def get_users_count(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        return int(row["cnt"]) if row else 0

    def is_user_blocked(self, user_id: int | None) -> bool:
        if user_id is None or user_id in ADMIN_IDS:
            return False
        row = self.conn.execute(
            "SELECT is_blocked FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return bool(row and row["is_blocked"])

    def set_user_blocked(self, user_id: int, blocked: bool) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE users SET is_blocked = ? WHERE user_id = ?",
                (1 if blocked else 0, user_id),
            )

    def is_db_admin(self, user_id: int | None) -> bool:
        if user_id is None:
            return False
        row = self.conn.execute(
            "SELECT is_admin FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
        return bool(row and row["is_admin"])

    def set_user_admin(self, user_id: int, is_adm: bool) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE users SET is_admin = ? WHERE user_id = ?",
                (1 if is_adm else 0, user_id),
            )

    def increment_search(self, user_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE users SET searches = searches + 1 WHERE user_id = ?", (user_id,)
            )

    def get_all_user_ids(self) -> list[int]:
        return [
            int(r["user_id"])
            for r in self.conn.execute("SELECT user_id FROM users WHERE is_blocked = 0")
        ]

    def get_stats(self) -> tuple[int, int, int, int]:
        row = self.conn.execute(
            """SELECT COUNT(*) AS users_cnt,
                      COALESCE(SUM(searches), 0) AS total_searches,
                      COALESCE(SUM(CASE WHEN is_blocked = 1 THEN 1 ELSE 0 END), 0) AS blocked_cnt
               FROM users"""
        ).fetchone()
        cache_row = self.conn.execute("SELECT COUNT(*) AS cached_cnt FROM cache").fetchone()
        return (
            int(row["users_cnt"]),
            int(row["total_searches"]),
            int(cache_row["cached_cnt"]),
            int(row["blocked_cnt"]),
        )

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO settings (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (key, value),
            )

    def save_cache(self, uid: str, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False)
        now = datetime.now(timezone.utc).isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT INTO cache (uid, payload, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(uid) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at""",
                (uid, raw, now),
            )

    def get_cache(self, uid: str, max_age_sec: int | None = None) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT payload, updated_at FROM cache WHERE uid = ?", (uid,)
        ).fetchone()
        if not row:
            return None
        if max_age_sec is not None:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row["updated_at"])
            if age.total_seconds() > max_age_sec:
                return None
        try:
            return json.loads(row["payload"])
        except json.JSONDecodeError:
            return None


storage = Storage(DB_PATH)


# ================= HELPERS & FORMATTERS =================
def is_owner(user_id: int | None) -> bool:
    return bool(ADMIN_IDS) and user_id is not None and user_id in ADMIN_IDS


def is_admin(user_id: int | None) -> bool:
    return is_owner(user_id) or storage.is_db_admin(user_id)


def is_bot_reply_enabled() -> bool:
    return storage.get_setting("bot_reply_enabled", "1") == "1"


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
        mapped = "Male"
    elif val in {"female", "f", "2", "gender_female", "girl"}:
        mapped = "Female"
    else:
        return f"Unknown ({str(raw_gender).strip()})"

    if FLIP_GENDER:
        return "Female" if mapped == "Male" else "Male"
    return mapped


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


def to_number(val: Any) -> float:
    try:
        return max(float(str(val).replace(",", "").strip()), 0.0)
    except ValueError:
        return 0.0


def find_api_price(node: Any) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    if isinstance(node, list):
        for item in node:
            found += find_api_price(item)
    elif isinstance(node, dict):
        label = str(node.get("label", ""))
        if any(w in label.lower() for w in ("price", "worth")) and safe_plain(node.get("value")) != "N/A":
            found.append((label, safe_plain(node.get("value"))))
        for key, value in node.items():
            if isinstance(value, (dict, list)):
                found += find_api_price(value)
            elif any(w in str(key).lower() for w in ("price", "worth")) and safe_plain(value) != "N/A":
                found.append((str(key).replace("_", " ").title(), safe_plain(value)))
    return list(dict.fromkeys(found))[:6]


def estimate_price(p: dict[str, Any]) -> list[tuple[str, str]]:
    eq = p.get("equipment") if isinstance(p.get("equipment"), dict) else {}
    level = to_number(p.get("level"))
    if not level:
        return [("Price", "N/A")]
    bdt = (
        level * PRICE_PER_LEVEL
        + to_number(p.get("likes")) / 1000 * PRICE_PER_1000_LIKES
        + to_number(p.get("years_old")) * PRICE_PER_YEAR
        + to_number(eq.get("bp_badges") or p.get("bp_badges")) * PRICE_PER_BADGE
    )
    low, high = bdt * 0.8, bdt * 1.2
    return [
        ("BDT", f"৳{low:,.0f} - ৳{high:,.0f}"),
        ("USD", f"${low / USD_BDT_RATE:,.2f} - ${high / USD_BDT_RATE:,.2f}"),
        ("Note", "আনুমানিক, অফিসিয়াল দাম নয়"),
    ]


def _render_text(title: str, sections: list[tuple[str, list[tuple[str, str]]]]) -> str:
    line = "━━━━━━━━━━━━━━━━━━"
    blocks = [f"✨ <b>{html.escape(title)}</b> ✨"]
    for sec_title, rows in sections:
        header = html.escape(sec_title or "Basic Info")
        blocks.append(f"{line}\n📌 <b>{header}</b>\n{line}")
        for key, value in rows:
            blocks.append(f"🔹 <b>{html.escape(key)}:</b>  <code>{html.escape(value)}</code>")
    return "\n\n".join(blocks)


def build_profile_text(data: dict[str, Any], elapsed_sec: float = 0.0, from_cache: bool = False) -> str:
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
        ("ID Price", find_api_price(data) or estimate_price(p)),
        ("API Telemetry", [
            ("API", api_status),
            ("SPEED", f"{elapsed_sec:.2f} sec"),
            ("TIME", bdt_now),
        ]),
    ]
    return _render_text("FREE FIRE PLAYER FULL INFO", sections)


def build_guild_text(data: dict[str, Any], elapsed_sec: float = 0.0) -> str:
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
            ("Level", safe_plain(g.get("leader_level") or p.get("guild_leader_level"))),
            ("Likes", safe_plain(g.get("leader_likes") or p.get("guild_leader_likes"))),
            ("BR Rank", f"{safe_plain(g.get('leader_br_rank') or p.get('guild_leader_br_rank'))} ({safe_plain(g.get('leader_br_points') or p.get('guild_leader_br_points'))} pts)"),
            ("CS Rank", f"{safe_plain(g.get('leader_cs_rank') or p.get('guild_leader_cs_rank'))} ({safe_plain(g.get('leader_cs_points') or p.get('guild_leader_cs_points'))} pts)"),
            ("Created", format_timestamp(g.get("leader_created_at") or p.get("guild_leader_created_at"))),
            ("Last Login", format_timestamp(g.get("leader_last_login") or p.get("guild_leader_last_login"))),
        ]),
        ("API Telemetry", [
            ("SPEED", f"{elapsed_sec:.2f} sec"),
            ("TIME", bdt_now),
        ]),
    ]
    return _render_text("GUILD & LEADER DETAILS", sections)


def build_equipment_text(data: dict[str, Any], elapsed_sec: float = 0.0) -> str:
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
    return _render_text("EQUIPMENT & PET INFO", sections)


# ================= KEYBOARDS =================
def start_dashboard_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📩 সাপোর্ট / যোগাযোগ (@IsrafilxShop)", url=f"https://t.me/{SUPPORT_USERNAME}")],
    ])


def pick_keyboard(uid: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🆔 Player ID Check", callback_data=f"pick:profile:{uid}"),
            InlineKeyboardButton(text="🛡️ Guild & Leader", callback_data=f"pick:guild:{uid}"),
        ],
        [
            InlineKeyboardButton(text="🎒 Equipment & Pet", callback_data=f"pick:eq:{uid}"),
        ],
        [InlineKeyboardButton(text="🔄 Refresh Data", callback_data=f"refresh:{uid}")],
    ])


def admin_keyboard() -> InlineKeyboardMarkup:
    maint = storage.get_setting("maintenance", "0") == "1"
    bot_on = is_bot_reply_enabled()

    maint_row = [
        InlineKeyboardButton(
            text="✅ Maintenance: ON" if maint else "Maintenance: ON",
            callback_data="adm:maint:on",
        ),
        InlineKeyboardButton(
            text="✅ Maintenance: OFF" if not maint else "Maintenance: OFF",
            callback_data="adm:maint:off",
        ),
    ]
    reply_row = [
        InlineKeyboardButton(
            text="✅ Bot Reply: ON" if bot_on else "Bot Reply: ON",
            callback_data="adm:reply:on",
        ),
        InlineKeyboardButton(
            text="✅ Bot Reply: OFF" if not bot_on else "Bot Reply: OFF",
            callback_data="adm:reply:off",
        ),
    ]
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="👥 Users & Control", callback_data="adm:users:0"),
            InlineKeyboardButton(text="🔗 Set API", callback_data="adm:setapi"),
        ],
        maint_row,
        reply_row,
        [
            InlineKeyboardButton(text="📢 Broadcast / Boost", callback_data="adm:broadcast"),
            InlineKeyboardButton(text="📊 Refresh Stats", callback_data="adm:stats"),
        ],
    ])


def broadcast_target_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="👤 শুধু বটের ইউজারদের", callback_data="adm:btarget:users")],
        [InlineKeyboardButton(text="👥 শুধু গ্রুপে", callback_data="adm:btarget:group")],
        [InlineKeyboardButton(text="🚀 দুইটাতেই (বট + গ্রুপ)", callback_data="adm:btarget:both")],
        [InlineKeyboardButton(text="❌ বাতিল", callback_data="adm:back")],
    ])


# ================= CHUNKING & MIRROR =================
def split_chunks(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for part in text.split("\n\n"):
        candidate = f"{current}\n\n{part}" if current else part
        if len(candidate) > limit:
            if current:
                chunks.append(current)
            current = part
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


async def send_chunked(
    message: Message,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    limit: int = 3900,
) -> None:
    chunks = split_chunks(text, limit)
    for idx, chunk in enumerate(chunks):
        kb = reply_markup if idx == len(chunks) - 1 else None
        await message.answer(chunk, reply_markup=kb)


async def mirror_to_group(bot: Bot, text: str, limit: int = 3900) -> bool:
    """Send exact same report text to GROUP_CHAT_ID automatically."""
    if not GROUP_CHAT_ID:
        return False
    chunks = split_chunks(text, limit)
    try:
        for chunk in chunks:
            await bot.send_message(chat_id=GROUP_CHAT_ID, text=chunk)
        return True
    except Exception as exc:
        print(f"[group-mirror] failed: {type(exc).__name__}: {exc}")
        return False


async def pulse_typing(bot: Bot | None, chat_id: int | None, delay_sec: float = TYPING_DELAY_SEC) -> None:
    if not bot or chat_id is None:
        return
    try:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        if delay_sec > 0:
            await asyncio.sleep(min(delay_sec, 2.0))
    except Exception:
        pass


# ================= API & KEEPALIVE =================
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


async def get_or_fetch_data(
    uid: str, user_id: int | None = None, force_refresh: bool = False
) -> tuple[dict[str, Any], bool, float]:
    t0 = time.perf_counter()
    if not force_refresh:
        cached = storage.get_cache(uid, CACHE_TTL_SEC)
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
        f"• <b>Name:</b> {safe_str(u.full_name)}\n"
        f"• <b>Username:</b> @{safe_str(u.username, 'none')}\n"
        f"• <b>ID:</b> <code>{u.id}</code>"
    )
    try:
        await bot.send_message(chat_id=NOTIFY_CHAT_ID, text=text)
    except Exception as exc:
        print(f"[notify] failed: {type(exc).__name__}")


# ================= DISPATCHER & HANDLERS =================
dp = Dispatcher(storage=MemoryStorage())


def can_user_proceed(user_id: int | None) -> bool:
    """Returns False when bot reply is globally OFF (non-owners) or user is blocked."""
    if storage.is_user_blocked(user_id):
        return False
    if not is_bot_reply_enabled() and not is_owner(user_id):
        return False
    return True


@dp.message(CommandStart())
async def cmd_start(message: Message, bot: Bot, state: FSMContext) -> None:
    await state.clear()
    uid = message.from_user.id if message.from_user else None
    if message.from_user:
        is_new = storage.register_user(uid, message.from_user.username, message.from_user.first_name)
        if is_new:
            await notify_new_user(bot, message)

    if not can_user_proceed(uid):
        return

    dashboard_text = (
        "🔥 <b>Free Fire UID Checker</b>\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "👋 স্বাগতম! আপনার Free Fire ID চেক করতে পাঠান:\n\n"
        "🆔 <code>/XXXXXXXX</code>  (যেমন: <code>/1234••••</code>)\n\n"
        f"📩 সাপোর্ট: @{html.escape(SUPPORT_USERNAME)}"
    )
    await message.answer(
        dashboard_text,
        reply_markup=start_dashboard_keyboard(),
        disable_web_page_preview=True,
    )


@dp.message(F.text.regexp(r"^/\d{5,15}$"))
async def cmd_slash_uid(message: Message, bot: Bot) -> None:
    user_id = message.from_user.id if message.from_user else None
    if message.from_user:
        is_new = storage.register_user(user_id, message.from_user.username, message.from_user.first_name)
        if is_new:
            await notify_new_user(bot, message)

    if not can_user_proceed(user_id):
        return

    if storage.get_setting("maintenance", "0") == "1" and not is_admin(user_id):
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
    user_id = callback.from_user.id
    if not can_user_proceed(user_id):
        await callback.answer()
        return

    if storage.get_setting("maintenance", "0") == "1" and not is_admin(user_id):
        await callback.answer("🛠️ বট মেইনটেন্যান্স মোডে আছে।", show_alert=True)
        return

    _, target, uid = callback.data.split(":", 2)
    await callback.answer("তথ্য আনা হচ্ছে...")
    chat_id = callback.message.chat.id if callback.message else None
    await pulse_typing(callback.bot, chat_id)
    try:
        data, from_cache, elapsed = await get_or_fetch_data(uid, user_id)
    except Exception as exc:
        if callback.message:
            await callback.message.answer(
                f"❌ ডেটা আনা যায়নি (<code>{html.escape(type(exc).__name__)}</code>)। পরে আবার চেষ্টা করুন।"
            )
        return

    builders = {
        "profile": lambda: build_profile_text(data, elapsed_sec=elapsed, from_cache=from_cache),
        "guild": lambda: build_guild_text(data, elapsed_sec=elapsed),
        "eq": lambda: build_equipment_text(data, elapsed_sec=elapsed),
    }
    if target in builders and callback.message:
        report_text = builders[target]()
        is_private = callback.message.chat.type == "private"
        mirrored = False
        if is_private and GROUP_CHAT_ID:
            mirrored = await mirror_to_group(callback.bot, report_text)

        user_text = report_text
        if is_private and GROUP_CHAT_ID:
            note = (
                "\n\n📢 <i>এই রিপোর্টটির হুবহু একটি কপি অটোমেটিক গ্রুপেও পোস্ট করা হয়েছে।</i>"
                if mirrored
                else "\n\n⚠️ <i>নোট: গ্রুপে কপি পোস্ট করা যায়নি।</i>"
            )
            user_text = report_text + note

        await send_chunked(callback.message, user_text, reply_markup=pick_keyboard(uid))


@dp.callback_query(F.data.startswith("refresh:"))
async def cb_refresh(callback: CallbackQuery) -> None:
    user_id = callback.from_user.id
    if not can_user_proceed(user_id):
        await callback.answer()
        return

    if storage.get_setting("maintenance", "0") == "1" and not is_admin(user_id):
        await callback.answer("🛠️ বট মেইনটেন্যান্স মোডে আছে।", show_alert=True)
        return

    uid = callback.data.split(":", 1)[1]
    await callback.answer("রিফ্রেশ হচ্ছে...")
    chat_id = callback.message.chat.id if callback.message else None
    await pulse_typing(callback.bot, chat_id)
    try:
        data, from_cache, elapsed = await get_or_fetch_data(uid, user_id, force_refresh=True)
        report_text = build_profile_text(data, elapsed_sec=elapsed, from_cache=from_cache)
        title = "⚠️ <b>Cached Data</b>" if from_cache else "🔄 <b>Updated</b>"
        full_report = f"{title}\n\n{report_text}"

        if callback.message:
            is_private = callback.message.chat.type == "private"
            mirrored = False
            if is_private and GROUP_CHAT_ID:
                mirrored = await mirror_to_group(callback.bot, full_report)

            user_text = full_report
            if is_private and GROUP_CHAT_ID:
                note = (
                    "\n\n📢 <i>এই রিপোর্টটির হুবহু একটি কপি অটোমেটিক গ্রুপেও পোস্ট করা হয়েছে।</i>"
                    if mirrored
                    else "\n\n⚠️ <i>নোট: গ্রুপে কপি পোস্ট করা যায়নি।</i>"
                )
                user_text = full_report + note

            await send_chunked(callback.message, user_text, reply_markup=pick_keyboard(uid))
    except Exception as exc:
        print(f"[refresh] failed: {type(exc).__name__}")
        if callback.message:
            await callback.message.answer("⚠️ রিফ্রেশ করা যায়নি।")


# ================= ADMIN PANEL =================
def admin_text() -> str:
    users_cnt, total_searches, cached_cnt, blocked_cnt = storage.get_stats()
    api_url = storage.get_setting("api_url", DEFAULT_API_URL)
    maint = "ON" if storage.get_setting("maintenance", "0") == "1" else "OFF"
    reply_state = "ON" if is_bot_reply_enabled() else "OFF (Silent)"
    flip_status = "ON (Flipped)" if FLIP_GENDER else "OFF (Normal)"
    group_status = html.escape(GROUP_CHAT_ID) if GROUP_CHAT_ID else "Not Set"
    return (
        "⚙️ <b>ADMIN PANEL</b>\n━━━━━━━━━━━━━━━━━━━━\n\n"
        f"• <b>Total Users:</b> <code>{users_cnt}</code> (Blocked: <code>{blocked_cnt}</code>)\n"
        f"• <b>Total Searches:</b> <code>{total_searches}</code>\n"
        f"• <b>Cached UIDs:</b> <code>{cached_cnt}</code>\n"
        f"• <b>Maintenance:</b> <code>{maint}</code>\n"
        f"• <b>Bot Reply:</b> <code>{reply_state}</code>\n"
        f"• <b>Gender Flip:</b> <code>{flip_status}</code>\n"
        f"• <b>Auto Group ID:</b> <code>{group_status}</code>\n"
        f"• <b>API URL:</b> <code>{html.escape(api_url)}</code>"
    )


@dp.message(Command("admin"))
async def cmd_admin(message: Message, state: FSMContext) -> None:
    await state.clear()
    user_id = message.from_user.id if message.from_user else None
    if not is_admin(user_id):
        if can_user_proceed(user_id):
            await message.answer("⛔ এই প্যানেলে ঢোকার অনুমতি আপনার নেই।")
        return
    await message.answer(admin_text(), reply_markup=admin_keyboard())


@dp.callback_query(F.data == "adm:back")
async def cb_admin_back(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    await state.clear()
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(admin_text(), reply_markup=admin_keyboard())


@dp.callback_query(F.data == "adm:stats")
async def cb_admin_stats(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    await callback.answer("Stats আপডেট হয়েছে")
    try:
        if callback.message:
            await callback.message.edit_text(admin_text(), reply_markup=admin_keyboard())
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise


@dp.callback_query(F.data.startswith("adm:maint:"))
async def cb_admin_maint(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    mode = callback.data.split(":")[-1]
    storage.set_setting("maintenance", "1" if mode == "on" else "0")
    await callback.answer(f"Maintenance {mode.upper()} করা হয়েছে")
    try:
        if callback.message:
            await callback.message.edit_text(admin_text(), reply_markup=admin_keyboard())
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise


@dp.callback_query(F.data.startswith("adm:reply:"))
async def cb_admin_reply(callback: CallbackQuery) -> None:
    if not is_owner(callback.from_user.id):
        await callback.answer("⛔ এটি শুধু ওনার পরিবর্তন করতে পারবেন।", show_alert=True)
        return
    mode = callback.data.split(":")[-1]
    storage.set_setting("bot_reply_enabled", "1" if mode == "on" else "0")
    await callback.answer(f"Bot Reply {mode.upper()} করা হয়েছে")
    try:
        if callback.message:
            await callback.message.edit_text(admin_text(), reply_markup=admin_keyboard())
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise


# ---------- Users Management ----------
def render_users_list(offset: int = 0, limit: int = 8) -> tuple[str, InlineKeyboardMarkup]:
    total = storage.get_users_count()
    rows = storage.get_users_page(offset=offset, limit=limit)
    text = f"👥 <b>Users List</b> (Total: <code>{total}</code>)\nকোনো ইউজারের ডিটেলস দেখতে/ব্লক বা অ্যাডমিন করতে ক্লিক করুন:"
    kb_rows: list[list[InlineKeyboardButton]] = []
    for r in rows:
        uid = int(r["user_id"])
        name = (r["first_name"] or r["username"] or str(uid))[:22]
        badges = ""
        if is_owner(uid):
            badges += "👑 "
        elif r["is_admin"]:
            badges += "🛡️ "
        if r["is_blocked"]:
            badges += "🚫 "
        kb_rows.append([
            InlineKeyboardButton(text=f"{badges}{name} ({uid})", callback_data=f"adm:user:{uid}:{offset}")
        ])

    nav: list[InlineKeyboardButton] = []
    if offset > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Prev", callback_data=f"adm:users:{max(offset - limit, 0)}"))
    if offset + limit < total:
        nav.append(InlineKeyboardButton(text="Next ➡️", callback_data=f"adm:users:{offset + limit}"))
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton(text="🔙 Back to Admin", callback_data="adm:back")])
    return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)


@dp.callback_query(F.data.startswith("adm:users:"))
async def cb_admin_users(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    offset = int(callback.data.split(":")[-1])
    text, kb = render_users_list(offset=offset)
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(text, reply_markup=kb)


@dp.callback_query(F.data.startswith("adm:user:"))
async def cb_admin_user_detail(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    parts = callback.data.split(":")
    target_uid = int(parts[2])
    offset = int(parts[3]) if len(parts) > 3 else 0
    row = storage.get_user(target_uid)
    if not row:
        await callback.answer("ইউজার পাওয়া যায়নি", show_alert=True)
        return

    role = "Owner 👑" if is_owner(target_uid) else ("Admin 🛡️" if row["is_admin"] else "User")
    status = "Blocked 🚫" if row["is_blocked"] else "Active ✅"
    text = (
        "👤 <b>User Details</b>\n━━━━━━━━━━━━━━━━━━\n\n"
        f"• <b>Name:</b> {safe_str(row['first_name'])}\n"
        f"• <b>Username:</b> @{safe_str(row['username'], 'none')}\n"
        f"• <b>User ID:</b> <code>{target_uid}</code>\n"
        f"• <b>Searches:</b> <code>{row['searches']}</code>\n"
        f"• <b>Joined:</b> <code>{format_timestamp(row['joined_at'])}</code>\n"
        f"• <b>Role:</b> <code>{role}</code>\n"
        f"• <b>Status:</b> <code>{status}</code>"
    )
    kb_rows: list[list[InlineKeyboardButton]] = []
    if not is_owner(target_uid):
        block_btn = (
            InlineKeyboardButton(text="✅ Unblock User", callback_data=f"adm:ublk:{target_uid}:0:{offset}")
            if row["is_blocked"]
            else InlineKeyboardButton(text="🚫 Block User", callback_data=f"adm:ublk:{target_uid}:1:{offset}")
        )
        adm_btn = (
            InlineKeyboardButton(text="❌ Remove Admin", callback_data=f"adm:uadm:{target_uid}:0:{offset}")
            if row["is_admin"]
            else InlineKeyboardButton(text="🛡️ Make Admin", callback_data=f"adm:uadm:{target_uid}:1:{offset}")
        )
        kb_rows.append([block_btn])
        if is_owner(callback.from_user.id):
            kb_rows.append([adm_btn])

    kb_rows.append([InlineKeyboardButton(text="🔙 Back to Users", callback_data=f"adm:users:{offset}")])
    await callback.answer()
    if callback.message:
        await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=kb_rows))


@dp.callback_query(F.data.startswith("adm:ublk:"))
async def cb_admin_toggle_block(callback: CallbackQuery) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    _, _, uid_str, val_str, offset_str = callback.data.split(":")
    target_uid = int(uid_str)
    if is_owner(target_uid):
        await callback.answer("⛔ ওনারকে ব্লক করা যাবে না!", show_alert=True)
        return
    blocked = val_str == "1"
    storage.set_user_blocked(target_uid, blocked)
    await callback.answer("ইউজার ব্লক করা হয়েছে" if blocked else "ইউজার আনব্লক করা হয়েছে")
    # Re-render user detail
    callback.data = f"adm:user:{target_uid}:{offset_str}"
    await cb_admin_user_detail(callback)


@dp.callback_query(F.data.startswith("adm:uadm:"))
async def cb_admin_toggle_role(callback: CallbackQuery) -> None:
    if not is_owner(callback.from_user.id):
        await callback.answer("⛔ শুধু ওনার অ্যাডমিন দিতে বা সরাতে পারবেন।", show_alert=True)
        return
    _, _, uid_str, val_str, offset_str = callback.data.split(":")
    target_uid = int(uid_str)
    if is_owner(target_uid):
        await callback.answer("ওনার সবসময় ওনার থাকবেন।", show_alert=True)
        return
    make_admin = val_str == "1"
    storage.set_user_admin(target_uid, make_admin)
    await callback.answer("অ্যাডমিন করা হয়েছে" if make_admin else "অ্যাডমিন সরানো হয়েছে")
    callback.data = f"adm:user:{target_uid}:{offset_str}"
    await cb_admin_user_detail(callback)


# ---------- Set API via Inline Button ----------
@dp.callback_query(F.data == "adm:setapi")
async def cb_admin_setapi(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_api_url)
    await callback.answer()
    cur = storage.get_setting("api_url", DEFAULT_API_URL)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ বাতিল", callback_data="adm:back")]
    ])
    if callback.message:
        await callback.message.edit_text(
            "🔗 <b>Set API URL</b>\n\n"
            f"বর্তমান API:\n<code>{html.escape(cur)}</code>\n\n"
            "নতুন API URL লিখে পাঠান (URL-এর ভেতর <code>{uid}</code> থাকতে হবে):",
            reply_markup=kb,
        )


@dp.message(AdminStates.waiting_api_url)
async def msg_receive_api_url(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    new_url = (message.text or "").strip()
    if "{uid}" not in new_url or not new_url.startswith(("http://", "https://")):
        await message.answer("⚠️ সঠিক URL দিন যেখানে <code>{uid}</code> আছে। আবার চেষ্টা করুন অথবা /admin দিন।")
        return
    storage.set_setting("api_url", new_url)
    await state.clear()
    await message.answer(
        f"✅ API URL আপডেট হয়েছে:\n<code>{html.escape(new_url)}</code>",
        reply_markup=admin_keyboard(),
    )


# ---------- Broadcast / Boost via Inline Button ----------
@dp.callback_query(F.data == "adm:broadcast")
async def cb_admin_broadcast(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    await state.set_state(AdminStates.waiting_broadcast_msg)
    await callback.answer()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ বাতিল", callback_data="adm:back")]
    ])
    if callback.message:
        await callback.message.edit_text(
            "📢 <b>Broadcast / Boost</b>\n\n"
            "আপনি যে মেসেজটি পাঠাতে চান তা এখন লিখে পাঠান।\n"
            "মেসেজ দেওয়ার পর কোথায় পাঠাবেন (বট / গ্রুপ / দুইটাতেই) তা বেছে নিতে পারবেন।",
            reply_markup=kb,
        )


@dp.message(AdminStates.waiting_broadcast_msg)
async def msg_receive_broadcast(message: Message, state: FSMContext) -> None:
    if not is_admin(message.from_user.id if message.from_user else None):
        await state.clear()
        return
    msg_text = (message.text or "").strip()
    if not msg_text:
        await message.answer("⚠️ খালি মেসেজ পাঠানো যাবে না। টেক্সট লিখে পাঠান।")
        return
    await state.update_data(broadcast_text=msg_text)
    await message.answer(
        f"📝 <b>প্রিভিউ:</b>\n{html.escape(msg_text)}\n\nকোথায় পাঠাতে চান? নিচের বাটন বেছে নিন:",
        reply_markup=broadcast_target_keyboard(),
    )


@dp.callback_query(F.data.startswith("adm:btarget:"))
async def cb_admin_broadcast_send(callback: CallbackQuery, state: FSMContext) -> None:
    if not is_admin(callback.from_user.id):
        await callback.answer("⛔ অনুমতি নেই", show_alert=True)
        return
    target = callback.data.split(":")[-1]
    data = await state.get_data()
    msg_text = data.get("broadcast_text", "").strip()
    await state.clear()

    if not msg_text:
        await callback.answer("মেসেজ পাওয়া যায়নি, আবার চেষ্টা করুন।", show_alert=True)
        return

    await callback.answer("পাঠানো হচ্ছে...")
    formatted = f"📢 <b>Announcement</b>\n\n{html.escape(msg_text)}"
    sent_users = failed_users = 0
    group_ok = None

    if target in {"users", "both"}:
        user_ids = storage.get_all_user_ids()
        for uid in user_ids:
            try:
                await callback.bot.send_message(uid, formatted)
                sent_users += 1
                await asyncio.sleep(0.05)
            except Exception:
                failed_users += 1

    if target in {"group", "both"}:
        if GROUP_CHAT_ID:
            try:
                await callback.bot.send_message(GROUP_CHAT_ID, formatted)
                group_ok = True
            except Exception as exc:
                print(f"[broadcast-group] failed: {type(exc).__name__}")
                group_ok = False
        else:
            group_ok = False

    summary = ["✅ <b>ব্রডকাস্ট সম্পন্ন</b>"]
    if target in {"users", "both"}:
        summary.append(f"• Users Sent: <code>{sent_users}</code>, Failed: <code>{failed_users}</code>")
    if target in {"group", "both"}:
        g_txt = "Sent ✅" if group_ok else "Failed / GROUP_CHAT_ID Not Set ❌"
        summary.append(f"• Group: {g_txt}")

    if callback.message:
        await callback.message.edit_text("\n".join(summary), reply_markup=admin_keyboard())


# ================= MAIN =================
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
