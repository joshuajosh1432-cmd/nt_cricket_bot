"""
NT CRICKET BOT — GitHub Actions starter
Features in this build:
- /newgame -> Solo / 1vs1 / Team Match
- Custom overs or Infinity overs
- Host-selected wicket limit
- Team size selection for Team Match
- Telegram deep-link joining
- Solo/1vs1 creator is automatically Host
- Team Match has a BECOME HOST button
- /change_host @username (current Host only; new Host must have joined)
- /stop_match and /resume_match (Host only)
- SQLite persistence
- Admin GIF mapping: up to 5 random GIF/video clips per action; /setgif, /giflist, /removegif, /cleargif

Team mode includes automatic non-overlapping team assignment by join order,
plus Host commands /teams, /bat N and /bowl N. 1v1 two-innings chase gameplay with private bowling, public batting, delivery/shot
varieties, scoring and one-minute action timers. Solo mode: every joined player bats for the selected overs; highest individual score wins. Team full gameplay, DRS, league tables and knockout brackets are not yet implemented.
"""

import os
import re
import html
import asyncio
from datetime import timedelta
import sqlite3
import logging
import random
import tempfile
from pathlib import Path
from datetime import datetime, timezone

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters, TypeHandler, ApplicationHandlerStop
)


# Global NT ARENA display font: bold sans-serif. Keeps Telegram commands,
# HTML markup/attributes and URLs unchanged while styling visible text.
_FONT_TRANS = str.maketrans(
    'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789',
    '𝗔𝗕𝗖𝗗𝗘𝗙𝗚𝗛𝗜𝗝𝗞𝗟𝗠𝗡𝗢𝗣𝗤𝗥𝗦𝗧𝗨𝗩𝗪𝗫𝗬𝗭'
    '𝗮𝗯𝗰𝗱𝗲𝗳𝗴𝗵𝗶𝗷𝗸𝗹𝗺𝗻𝗼𝗽𝗾𝗿𝘀𝘁𝘂𝘃𝘄𝘅𝘆𝘇'
    '𝟬𝟭𝟮𝟯𝟰𝟱𝟲𝟳𝟴𝟵'
)

def nt_font(value):
    if not isinstance(value, str):
        return value
    # Preserve HTML tags/attributes and slash commands; style visible copy only.
    parts = re.split(r'(<[^>]*>|/[_A-Za-z0-9@]+)', value)
    return ''.join(part if (part.startswith('<') or part.startswith('/'))
                   else part.translate(_FONT_TRANS) for part in parts)

# Apply consistently to Telegram message text, captions and inline button labels.
from telegram import Bot as _TelegramBot, Message as _TelegramMessage, InlineKeyboardButton as _InlineButton

for _method_name in ('send_message', 'edit_message_text', 'send_photo', 'send_video',
                     'send_animation', 'send_document'):
    _original_method = getattr(_TelegramBot, _method_name)
    async def _font_bot_method(self, *args, __original=_original_method, __name=_method_name, **kwargs):
        for _key in ('text', 'caption'):
            if _key in kwargs:
                kwargs[_key] = nt_font(kwargs[_key])
        _text_index = 1 if __name == 'send_message' else 0
        if __name in ('send_message', 'edit_message_text') and len(args) > _text_index:
            _args = list(args)
            _args[_text_index] = nt_font(_args[_text_index])
            args = tuple(_args)
        return await __original(self, *args, **kwargs)
    setattr(_TelegramBot, _method_name, _font_bot_method)

_original_reply_text = _TelegramMessage.reply_text
async def _font_reply_text(self, text, *args, **kwargs):
    return await _original_reply_text(self, nt_font(text), *args, **kwargs)
_TelegramMessage.reply_text = _font_reply_text

_original_button_init = _InlineButton.__init__
def _font_button_init(self, text, *args, **kwargs):
    return _original_button_init(self, nt_font(text), *args, **kwargs)
_InlineButton.__init__ = _font_button_init

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "nt.db")
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO
)
log = logging.getLogger("nt-cricket")

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row

def init_db():
    db.execute("""
    CREATE TABLE IF NOT EXISTS matches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT UNIQUE NOT NULL,
        chat_id INTEGER NOT NULL,
        creator_id INTEGER NOT NULL,
        creator_name TEXT NOT NULL,
        mode TEXT NOT NULL,
        overs TEXT NOT NULL,
        wickets INTEGER NOT NULL,
        team_size INTEGER,
        host_id INTEGER,
        host_name TEXT,
        status TEXT NOT NULL DEFAULT 'LOBBY',
        created_at TEXT NOT NULL,
        expires_at TEXT,
        lobby_message_id INTEGER
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS players (
        match_code TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        username TEXT,
        full_name TEXT NOT NULL,
        joined_at TEXT NOT NULL,
        PRIMARY KEY(match_code, user_id)
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS match_team_players (
        match_code TEXT NOT NULL,
        team TEXT NOT NULL,
        slot INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        full_name TEXT NOT NULL,
        PRIMARY KEY(match_code, team, slot),
        UNIQUE(match_code, user_id)
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS team_selections (
        match_code TEXT PRIMARY KEY,
        batting_team TEXT NOT NULL DEFAULT 'A',
        bowling_team TEXT NOT NULL DEFAULT 'B',
        batting_player_id INTEGER,
        bowling_player_id INTEGER
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS toss_state (
        match_code TEXT PRIMARY KEY,
        phase TEXT NOT NULL,
        caller_id INTEGER NOT NULL,
        method TEXT,
        choice TEXT,
        toss_winner_id INTEGER,
        decision TEXT
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS innings_state (
        match_code TEXT PRIMARY KEY,
        phase TEXT NOT NULL,
        innings INTEGER NOT NULL DEFAULT 1,
        batting_id INTEGER NOT NULL,
        bowling_id INTEGER NOT NULL,
        runs INTEGER NOT NULL DEFAULT 0,
        wickets INTEGER NOT NULL DEFAULT 0,
        over_no INTEGER NOT NULL DEFAULT 0,
        ball_no INTEGER NOT NULL DEFAULT 0,
        delivery TEXT,
        bowl_number INTEGER,
        shot TEXT,
        batter_number INTEGER,
        first_innings_runs INTEGER,
        target INTEGER,
        updated_at TEXT NOT NULL
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS solo_scores (
        match_code TEXT NOT NULL,
        player_id INTEGER NOT NULL,
        player_order INTEGER NOT NULL,
        runs INTEGER NOT NULL DEFAULT 0,
        balls INTEGER NOT NULL DEFAULT 0,
        completed INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(match_code, player_id)
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS action_gifs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT NOT NULL,
        file_id TEXT NOT NULL,
        added_by INTEGER NOT NULL,
        added_at TEXT NOT NULL,
        media_type TEXT NOT NULL DEFAULT 'animation'
    )
    """)
    db.execute("""
    CREATE TABLE IF NOT EXISTS team_captains (
        match_code TEXT NOT NULL, team TEXT NOT NULL, user_id INTEGER NOT NULL,
        PRIMARY KEY(match_code, team)
    )
    """)
    gif_columns = {row["name"] for row in db.execute("PRAGMA table_info(action_gifs)").fetchall()}
    if "media_type" not in gif_columns:
        db.execute("ALTER TABLE action_gifs ADD COLUMN media_type TEXT NOT NULL DEFAULT 'animation'")
    # Safe schema upgrades for databases created by earlier versions.
    columns = {row["name"] for row in db.execute("PRAGMA table_info(matches)").fetchall()}
    if "expires_at" not in columns:
        db.execute("ALTER TABLE matches ADD COLUMN expires_at TEXT")
    if "lobby_message_id" not in columns:
        db.execute("ALTER TABLE matches ADD COLUMN lobby_message_id INTEGER")
    if "active_turn_message_id" not in columns:
        db.execute("ALTER TABLE matches ADD COLUMN active_turn_message_id INTEGER")
    innings_columns = {row["name"] for row in db.execute("PRAGMA table_info(innings_state)").fetchall()}
    if "first_innings_runs" not in innings_columns:
        db.execute("ALTER TABLE innings_state ADD COLUMN first_innings_runs INTEGER")
    if "target" not in innings_columns:
        db.execute("ALTER TABLE innings_state ADD COLUMN target INTEGER")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS bot_admins (
        user_id INTEGER PRIMARY KEY, display_name TEXT NOT NULL, added_by INTEGER NOT NULL,
        added_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS admin_permissions (
        user_id INTEGER NOT NULL, permission TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 0,
        updated_by INTEGER NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(user_id, permission)
    );
    CREATE TABLE IF NOT EXISTS admin_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, actor_id INTEGER NOT NULL, target_id INTEGER,
        action TEXT NOT NULL, details TEXT, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS bot_settings (
        setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL
    );
    """)
    db.commit()

# ---------------- OWNER / ADMIN / GROUP ACCESS ----------------
ADMIN_PERMISSION_NAMES = {
    "match_control": "Manage and end active matches",
    "tournament_manage": "Manage tournament operations",
    "gif_manage": "Manage action GIFs",
    "backup": "Create database backups",
}


def owner_id_value():
    raw = os.getenv("BOT_OWNER_ID", "8572442396").strip()
    return int(raw) if raw.isdigit() else None


def is_owner(user_id):
    return bool(user_id and owner_id_value() == user_id)


def log_admin_action(actor_id, target_id, action, details=""):
    db.execute(
        "INSERT INTO admin_logs(actor_id,target_id,action,details,created_at) VALUES(?,?,?,?,?)",
        (actor_id, target_id, action, details, datetime.now(timezone.utc).isoformat())
    )
    db.commit()


def admin_has_permission(user_id, permission):
    if is_owner(user_id):
        return True
    row = db.execute(
        "SELECT enabled FROM admin_permissions WHERE user_id=? AND permission=?",
        (user_id, permission)
    ).fetchone()
    return bool(row and row["enabled"])


async def require_owner(update, context):
    if is_owner(update.effective_user.id if update.effective_user else None):
        return True
    await update.effective_message.reply_text("❌ Owner permission required.")
    return False


def admin_target_from_update(update, context):
    reply = update.effective_message.reply_to_message if update.effective_message else None
    if reply and reply.from_user:
        return reply.from_user.id, display_name(reply.from_user)
    if context.args and context.args[0].isdigit():
        uid = int(context.args[0])
        row = db.execute("SELECT display_name FROM bot_admins WHERE user_id=?", (uid,)).fetchone()
        return uid, row["display_name"] if row else str(uid)
    return None, None


async def add_admin_cmd(update, context):
    if not await require_owner(update, context): return
    uid, name = admin_target_from_update(update, context)
    if not uid:
        await update.effective_message.reply_text("Reply to a user's message with /add_admin, or use /add_admin USER_ID.")
        return
    if is_owner(uid):
        await update.effective_message.reply_text("Owner is already the highest role.")
        return
    db.execute("INSERT OR REPLACE INTO bot_admins(user_id,display_name,added_by,added_at) VALUES(?,?,?,?)",
               (uid, name, update.effective_user.id, datetime.now(timezone.utc).isoformat()))
    log_admin_action(update.effective_user.id, uid, "ADD_ADMIN", name)
    await update.effective_message.reply_text(f"✅ Admin added: {name} ({uid}).\nPermissions are OFF until Owner enables them.")


async def remove_admin_cmd(update, context):
    if not await require_owner(update, context): return
    uid, name = admin_target_from_update(update, context)
    if not uid:
        await update.effective_message.reply_text("Reply to an admin with /remove_admin, or use /remove_admin USER_ID.")
        return
    if is_owner(uid):
        await update.effective_message.reply_text("❌ Owner cannot be removed.")
        return
    db.execute("DELETE FROM bot_admins WHERE user_id=?", (uid,))
    db.execute("DELETE FROM admin_permissions WHERE user_id=?", (uid,))
    log_admin_action(update.effective_user.id, uid, "REMOVE_ADMIN", name or "")
    db.commit()
    await update.effective_message.reply_text(f"✅ Admin removed: {name or uid}. All permissions revoked.")


async def set_admin_permission_cmd(update, context):
    if not await require_owner(update, context): return
    uid, name = admin_target_from_update(update, context)
    args = context.args or []
    if update.effective_message.reply_to_message:
        args = context.args or []
    if not uid or len(args) < (1 if update.effective_message.reply_to_message else 2):
        await update.effective_message.reply_text(
            "Usage: reply /set_admin_permission match_control on\n"
            "or /set_admin_permission USER_ID match_control on\nPermissions: " + ", ".join(ADMIN_PERMISSION_NAMES)
        )
        return
    if update.effective_message.reply_to_message:
        permission, value = args[0].lower(), args[1].lower() if len(args)>1 else ""
    else:
        permission, value = args[1].lower(), args[2].lower() if len(args)>2 else ""
    if permission not in ADMIN_PERMISSION_NAMES or value not in ("on", "off"):
        await update.effective_message.reply_text("❌ Invalid permission/value. Use a listed permission and on/off.")
        return
    if not db.execute("SELECT 1 FROM bot_admins WHERE user_id=?", (uid,)).fetchone():
        await update.effective_message.reply_text("❌ This user is not a registered bot admin. Add them first.")
        return
    enabled = 1 if value == "on" else 0
    db.execute("INSERT OR REPLACE INTO admin_permissions(user_id,permission,enabled,updated_by,updated_at) VALUES(?,?,?,?,?)",
               (uid, permission, enabled, update.effective_user.id, datetime.now(timezone.utc).isoformat()))
    log_admin_action(update.effective_user.id, uid, "SET_PERMISSION", f"{permission}={value}")
    await update.effective_message.reply_text(f"✅ {name}: {permission} {value.upper()}.")


async def list_admins_cmd(update, context):
    if not await require_owner(update, context): return
    rows = db.execute("SELECT * FROM bot_admins ORDER BY added_at").fetchall()
    if not rows:
        await update.effective_message.reply_text("No additional admins registered.")
        return
    lines = ["👑 NT ARENA ADMINS"]
    for r in rows:
        enabled = [x["permission"] for x in db.execute("SELECT permission FROM admin_permissions WHERE user_id=? AND enabled=1", (r["user_id"],)).fetchall()]
        lines.append(f"• {r['display_name']} ({r['user_id']}) — {', '.join(enabled) if enabled else 'No permissions'}")
    await update.effective_message.reply_text("\n".join(lines))


async def admin_info_cmd(update, context):
    uid, name = admin_target_from_update(update, context)
    if not uid: uid = update.effective_user.id; name = display_name(update.effective_user)
    if not is_owner(update.effective_user.id) and uid != update.effective_user.id:
        await update.effective_message.reply_text("❌ Owner permission required to inspect another admin."); return
    row = db.execute("SELECT * FROM bot_admins WHERE user_id=?", (uid,)).fetchone()
    perms = db.execute("SELECT permission,enabled FROM admin_permissions WHERE user_id=?", (uid,)).fetchall()
    await update.effective_message.reply_text(
        f"ADMIN INFO\nName: {row['display_name'] if row else name}\nID: {uid}\n"
        f"Role: {'OWNER' if is_owner(uid) else 'ADMIN' if row else 'PLAYER'}\n"
        "Permissions:\n" + "\n".join(f"• {k}: {'ON' if any(p['permission']==k and p['enabled'] for p in perms) else 'OFF'}" for k in ADMIN_PERMISSION_NAMES)
    )


async def admin_permissions_cmd(update, context):
    uid, name = admin_target_from_update(update, context)
    if not uid: uid = update.effective_user.id; name = display_name(update.effective_user)
    if not is_owner(update.effective_user.id) and uid != update.effective_user.id:
        await update.effective_message.reply_text("❌ Owner permission required."); return
    rows = db.execute("SELECT permission,enabled FROM admin_permissions WHERE user_id=?", (uid,)).fetchall()
    values = {r['permission']:r['enabled'] for r in rows}
    lines = [f"🔐 PERMISSIONS — {name} ({uid})"]
    lines.extend(f"• {key}: {'ON' if values.get(key,0) else 'OFF'} — {label}" for key,label in ADMIN_PERMISSION_NAMES.items())
    await update.effective_message.reply_text("\n".join(lines))


async def admin_groups_cmd(update, context):
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("❌ Owner permission required."); return
    rows = db.execute("SELECT chat_id,chat_title,tournament_code FROM tournament_groups ORDER BY tournament_code,chat_title").fetchall()
    await update.effective_message.reply_text("🔗 LINKED GROUPS\n" + ("\n".join(f"{r['tournament_code']} — {r['chat_title']} ({r['chat_id']})" for r in rows) if rows else "No linked groups."))


async def admin_log_cmd(update, context):
    if not is_owner(update.effective_user.id):
        await update.effective_message.reply_text("❌ Owner permission required."); return
    rows = db.execute("SELECT * FROM admin_logs ORDER BY id DESC LIMIT 20").fetchall()
    lines = ["📜 ADMIN ACTIVITY — LAST 20"]
    lines.extend(f"{r['created_at'][:19]} | {r['actor_id']} → {r['target_id']} | {r['action']} {r['details'] or ''}" for r in rows)
    await update.effective_message.reply_text("\n".join(lines))


async def admin_help_cmd(update, context):
    await update.effective_message.reply_text(
        "ADMIN COMMANDS\n/add_admin (reply) or /add_admin USER_ID\n"
        "/remove_admin (reply) or /remove_admin USER_ID\n"
        "/list_admins\n/admin_info [USER_ID]\n/admin_permissions [USER_ID]\n"
        "/set_admin_permission USER_ID PERMISSION on|off\n/admin_groups\n/admin_log\n/myrole"
    )


async def myrole_cmd(update, context):
    uid = update.effective_user.id
    if is_owner(uid): role = "OWNER"
    elif db.execute("SELECT 1 FROM bot_admins WHERE user_id=?", (uid,)).fetchone(): role = "ADMIN"
    else: role = "PLAYER"
    await update.effective_message.reply_text(f"Your NT ARENA role: {role}")


async def only_this_group_cmd(update, context):
    if not await require_owner(update, context): return
    chat = update.effective_chat
    if chat.type not in ("group", "supergroup"):
        await update.effective_message.reply_text("Use this command inside the group you want to keep active."); return
    db.execute("INSERT OR REPLACE INTO bot_settings(setting_key,setting_value) VALUES('group_mode','single')")
    db.execute("INSERT OR REPLACE INTO bot_settings(setting_key,setting_value) VALUES('active_group_id',?)", (str(chat.id),))
    db.commit()
    await update.effective_message.reply_text("✅ NT ARENA is now active only in this group.")


async def active_all_group_cmd(update, context):
    if not await require_owner(update, context): return
    db.execute("INSERT OR REPLACE INTO bot_settings(setting_key,setting_value) VALUES('group_mode','all')")
    db.execute("DELETE FROM bot_settings WHERE setting_key='active_group_id'")
    db.commit()
    await update.effective_message.reply_text("✅ NT ARENA is active in all groups again.")


async def gate_group_updates(update, context):
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        return
    mode = db.execute("SELECT setting_value FROM bot_settings WHERE setting_key='group_mode'").fetchone()
    if not mode or mode["setting_value"] != "single":
        return
    active = db.execute("SELECT setting_value FROM bot_settings WHERE setting_key='active_group_id'").fetchone()
    if active and str(chat.id) == active["setting_value"]:
        return
    msg = update.effective_message
    command = (msg.text or "").split()[0].split("@",1)[0].lower() if msg and msg.text else ""
    if command in ("/active_all_group", "/only_this_group"):
        return
    await context.bot.send_message(chat.id, "NT ARENA is currently active only in another group.")
    raise ApplicationHandlerStop


async def backup_cmd(update, context):
    if not await require_owner(update, context): return
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    fd, backup_path = tempfile.mkstemp(prefix=f"NT_ARENA_backup_{timestamp}_", suffix=".db")
    os.close(fd)
    try:
        target = sqlite3.connect(backup_path)
        with target:
            db.backup(target)
        target.close()
        with open(backup_path, "rb") as handle:
            await update.effective_message.reply_document(document=handle, filename=f"NT_ARENA_backup_{timestamp}.db", caption="✅ NT ARENA database backup. Running matches were not stopped.")
        log_admin_action(update.effective_user.id, None, "BACKUP", f"NT_ARENA_backup_{timestamp}.db")
    except Exception as exc:
        log.exception("Backup failed")
        await update.effective_message.reply_text(f"❌ Backup failed: {exc}")
    finally:
        try: os.remove(backup_path)
        except OSError: pass


def get_match(code):
    return db.execute("SELECT * FROM matches WHERE code=?", (code,)).fetchone()

def get_players(code):
    return db.execute(
        "SELECT * FROM players WHERE match_code=? ORDER BY joined_at",
        (code,)
    ).fetchall()

def is_host(match, user_id):
    return match and match["host_id"] == user_id

def display_name(user):
    return (user.full_name or user.username or str(user.id)).strip()

def safe_username(value):
    return value.lstrip("@").lower() if value else ""


def user_mention(user_id, name):
    return f'<a href="tg://user?id={int(user_id)}">{html.escape(str(name or user_id))}</a>'


def group_message_url(chat_id, message_id=None):
    raw = str(chat_id)
    if raw.startswith("-100"):
        short_id = raw[4:]
        return f"https://t.me/c/{short_id}/{message_id}" if message_id else f"https://t.me/c/{short_id}"
    return None

def back_to_group_keyboard(match):
    target_id = match["active_turn_message_id"] or match["lobby_message_id"]
    back_url = group_message_url(match["chat_id"], target_id)
    if not back_url:
        return None
    return InlineKeyboardMarkup([[InlineKeyboardButton("↗ Back to Group", url=back_url)]])

def get_team_players(code, team):
    return db.execute(
        "SELECT * FROM match_team_players WHERE match_code=? AND team=? ORDER BY slot",
        (code, team)
    ).fetchall()


def setup_teams_if_ready(match):
    """Split joiners into two non-overlapping teams, preserving join order."""
    if match["mode"] != "team" or not match["team_size"]:
        return False
    players = get_players(match["code"])
    required = match["team_size"] * 2
    if len(players) < required:
        return False
    existing = db.execute(
        "SELECT COUNT(*) FROM match_team_players WHERE match_code=?", (match["code"],)
    ).fetchone()[0]
    if existing:
        return True
    for index, player in enumerate(players[:required]):
        team = "A" if index < match["team_size"] else "B"
        slot = index + 1 if team == "A" else index - match["team_size"] + 1
        db.execute(
            "INSERT INTO match_team_players(match_code,team,slot,user_id,full_name) VALUES(?,?,?,?,?)",
            (match["code"], team, slot, player["user_id"], player["full_name"])
        )
    db.execute(
        "INSERT OR IGNORE INTO team_selections(match_code,batting_team,bowling_team) VALUES(?,'A','B')",
        (match["code"],)
    )
    return True


def team_list_text(match):
    lines = ["🏏 TEAM LINE-UP"]
    for team in ("A", "B"):
        lines.append(f"\nTEAM {team}")
        players = get_team_players(match["code"], team)
        if players:
            lines.extend(f"{p['slot']}. {p['full_name']}" for p in players)
        else:
            lines.append("Waiting for players")
    state = db.execute(
        "SELECT batting_team,bowling_team,batting_player_id,bowling_player_id "
        "FROM team_selections WHERE match_code=?", (match["code"],)
    ).fetchone()
    if state:
        lines.append(f"\n🏏 Batting: Team {state['batting_team']} | 🎯 Bowling: Team {state['bowling_team']}")
        if state["batting_player_id"]:
            p = db.execute("SELECT full_name FROM players WHERE match_code=? AND user_id=?",
                           (match["code"], state["batting_player_id"])).fetchone()
            if p: lines.append(f"🏏 Selected batter: {p['full_name']}")
        if state["bowling_player_id"]:
            p = db.execute("SELECT full_name FROM players WHERE match_code=? AND user_id=?",
                           (match["code"], state["bowling_player_id"])).fetchone()
            if p: lines.append(f"🎯 Selected bowler: {p['full_name']}")
    return "\n".join(lines)


def _team_lobby_columns(match):
    """Build a compact side-by-side Team A / Team B roster for Telegram."""
    team_a = get_team_players(match["code"], "A")
    team_b = get_team_players(match["code"], "B")
    width = 19

    def cell(value):
        value = str(value)
        if len(value) > width:
            value = value[:width - 1] + "…"
        return value.ljust(width)

    rows = [
        "┌" + "─" * width + "┬" + "─" * width + "┐",
        "│" + cell(f"TEAM A  ({len(team_a)})") + "│" + cell(f"TEAM B  ({len(team_b)})") + "│",
        "├" + "─" * width + "┼" + "─" * width + "┤",
    ]
    total = max(len(team_a), len(team_b), 1)
    for index in range(total):
        left = f"{index + 1}. {team_a[index]['full_name']}" if index < len(team_a) else ""
        right = f"{index + 1}. {team_b[index]['full_name']}" if index < len(team_b) else ""
        rows.append("│" + cell(left) + "│" + cell(right) + "│")
    rows.append("└" + "─" * width + "┴" + "─" * width + "┘")
    return "\n".join(rows)


def match_lobby_text(match):
    overs = "∞" if match["overs"] == "infinity" else match["overs"]
    players = get_players(match["code"])
    count = len(players)
    mode = match["mode"]
    mode_label = {"one": "1 VS 1", "solo": "SOLO CHALLENGE", "team": "TEAM BATTLE"}.get(mode, mode.upper())

    if match["status"] == "LOBBY":
        if mode == "team":
            a_count = len(get_team_players(match["code"], "A"))
            b_count = len(get_team_players(match["code"], "B"))
            return (
                "<b>NT ARENA</b>\n"
                "<i>TEAM BATTLE</i>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"OVERS  : {html.escape(str(overs))}\n"
                f"PLAYERS: {a_count + b_count} JOINED\n\n"
                f"<pre>{html.escape(_team_lobby_columns(match))}</pre>\n"
                "<i>SELECT YOUR TEAM TO JOIN</i>"
            )

        if mode == "solo":
            settings = f"OVERS PER PLAYER : {html.escape(str(overs))}"
            player_status = f"PLAYERS : {count} JOINED"
            status = "PLAYERS ARE JOINING"
            subtitle = "EVERY PLAYER GETS A BATTING TURN"
        else:
            settings = f"OVERS : {html.escape(str(overs))}  |  WICKETS : {match['wickets']}"
            player_status = f"PLAYERS : {count}/2"
            status = "WAITING FOR OPPONENT"
            subtitle = "JOIN THE MATCH TO PLAY"
        return (
            "<b>NT ARENA</b>\n"
            f"<i>{mode_label}</i>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"{settings}\n"
            f"{player_status}\n\n"
            f"<b>{status}</b>\n"
            f"<i>{subtitle}</i>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "PLAYER COMMAND\n"
            "/join\n\n"
            "MATCH CONTROL\n"
            "/extend  ·  /end\n"
            "/stop_match  ·  /resume_match"
        )

    if mode == "team":
        player_section = team_list_text(match)
    else:
        player_lines = "\n".join(f"• {p['full_name']}" for p in players) or "No players"
        player_section = f"👥 PLAYERS ({count})\n{player_lines}"
    return (
        f"⚔️ NT ARENA  •  {mode_label}\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"📌 Status: {match['status']}\n"
        + (f"🏏 Overs per player: {overs}\n\n" if mode == "solo" else f"🏏 Overs: {overs}  |  Wickets: {match['wickets']}\n\n")
        + f"{player_section}\n\n"
        "MATCH CONTROL\n/end  •  /stop_match  •  /resume_match"
    )

def lobby_keyboard(match):
    if match["mode"] == "team" and match["status"] == "LOBBY":
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton("JOIN TEAM A", callback_data=f"teamjoin:{match['code']}:A"),
                InlineKeyboardButton("JOIN TEAM B", callback_data=f"teamjoin:{match['code']}:B"),
            ],
            [InlineKeyboardButton("REFRESH", callback_data=f"refresh:{match['code']}")]
        ])
    return None

def active_match_in_chat(chat_id):
    return db.execute(
        "SELECT * FROM matches WHERE chat_id=? AND status IN ('LOBBY','RUNNING','PAUSED') ORDER BY id DESC LIMIT 1",
        (chat_id,)
    ).fetchone()


async def end_match_cmd(update, context):
    """Allow the match creator/host to close the active match in this group."""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    if not chat or chat.type == "private":
        await message.reply_text("❌ Use /end inside the match group.")
        return

    match = active_match_in_chat(chat.id)
    if not match:
        await message.reply_text("ℹ️ இந்த group-ல் active match இல்லை.")
        return

    if user.id not in (match["creator_id"], match["host_id"]):
        await message.reply_text("❌ /end command-ஐ match creator அல்லது current host மட்டும் பயன்படுத்தலாம்.")
        return

    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (match["code"],)).fetchone()
    db.execute("UPDATE matches SET status='ENDED', expires_at=NULL WHERE code=?", (match["code"],))
    db.execute("UPDATE innings_state SET phase='DONE', delivery=NULL, bowl_number=NULL, shot=NULL, batter_number=NULL, updated_at=? WHERE match_code=?",
               (datetime.now(timezone.utc).isoformat(), match["code"]))
    db.commit()

    if state:
        score_line = f"📊 Score: {state['runs']}/{state['wickets']} | Over: {state['over_no']}.{state['ball_no']}"
        if state["innings"] == 2 and state["target"] is not None:
            score_line += f" | Target: {state['target']}"
    else:
        score_line = "📊 Match ended before the innings started."

    await message.reply_text(
        "🛑 NT ARENA • MATCH ENDED BY HOST\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"🏏 Match: {match['code']}\n"
        f"{score_line}\n\n"
        "✅ Match closed. You can create the next match using /newgame."
    )

async def refresh_lobby_message(context, match):
    message_id = match["lobby_message_id"]
    if not message_id:
        return
    try:
        await context.bot.edit_message_text(
            chat_id=match["chat_id"], message_id=message_id,
            text=match_lobby_text(match), reply_markup=lobby_keyboard(match),
            parse_mode="HTML" if match["status"] == "LOBBY" else None
        )
    except Exception as exc:
        log.debug("Lobby refresh skipped: %s", exc)

async def expire_lobbies(app):
    while True:
        try:
            rows = db.execute(
                "SELECT * FROM matches WHERE status='LOBBY' AND expires_at IS NOT NULL"
            ).fetchall()
            now = datetime.now(timezone.utc)
            for match in rows:
                try:
                    expiry = datetime.fromisoformat(match["expires_at"])
                    if expiry <= now:
                        joined = get_players(match["code"])
                        team_a = len(get_team_players(match["code"], "A"))
                        team_b = len(get_team_players(match["code"], "B"))
                        if match["mode"] == "solo" and len(joined) >= 3:
                            db.execute("UPDATE matches SET status='RUNNING', expires_at=NULL WHERE code=? AND status='LOBBY'", (match["code"],))
                            db.commit()
                            await app.bot.send_message(match["chat_id"], f"⌛ SOLO LOBBY CLOSED\n👥 {len(joined)} players locked in.\n🏏 Everyone gets {match['overs']} overs. Highest individual score wins!")
                            if not db.execute("SELECT 1 FROM toss_state WHERE match_code=?", (match["code"],)).fetchone():
                                await start_toss(app, get_match(match["code"]))
                        elif match["mode"] == "team" and team_a >= 4 and team_b >= 4:
                            db.execute("UPDATE matches SET status='RUNNING', expires_at=NULL WHERE code=? AND status='LOBBY'", (match["code"],))
                            db.commit()
                            await app.bot.send_message(match["chat_id"], f"🏏 TEAM LOBBY CLOSED\nTeam A: {team_a} | Team B: {team_b}\nBoth teams reached minimum 4. Match setup begins.")
                            await start_toss(app, get_match(match["code"]))
                        else:
                            db.execute(
                                "UPDATE matches SET status='CANCELLED', expires_at=NULL "
                                "WHERE code=? AND status='LOBBY'",
                                (match["code"],)
                            )
                            db.commit()
                            try:
                                await app.bot.send_message(
                                    chat_id=match["chat_id"],
                                    text=(
                                        "⚔️ NT ARENA\n━━━━━━━━━━━━━━━━━━\n⌛ ARENA CLOSED\n"
                                        "Minimum players did not join in time.\nMatch automatically ended."
                                    )
                                )
                            except Exception as exc:
                                log.warning("Could not send arena expiry notice: %s", exc)
                except Exception as exc:
                    log.warning("Lobby expiry check failed: %s", exc)
        except Exception:
            log.exception("Lobby expiry loop error")
        await asyncio.sleep(3)

async def send_lobby(context, chat_id, match):
    await context.bot.send_message(
        chat_id=chat_id,
        text=match_lobby_text(match),
        reply_markup=lobby_keyboard(match),
        parse_mode="HTML" if match["status"] == "LOBBY" else None
    )

async def newmatch(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.effective_chat or not update.effective_user:
        return
    existing = active_match_in_chat(update.effective_chat.id)
    if existing:
        await update.message.reply_text(
            f"❌ This group already has an active match ({existing['code']}). "
            "Finish or cancel it before creating another."
        )
        return
    keyboard = [
        [InlineKeyboardButton("🧍 SOLO", callback_data="mode:solo")],
        [InlineKeyboardButton("⚔️ 1 VS 1", callback_data="mode:one")],
        [InlineKeyboardButton("🏏 TEAM MATCH", callback_data="mode:team")]
    ]
    context.user_data["newmatch_chat_id"] = update.effective_chat.id
    await update.message.reply_text(
        "🏏 NT CRICKET BOT\n\nSELECT MATCH MODE:",
        reply_markup=InlineKeyboardMarkup(keyboard)
    )

async def start_toss(context, match):
    """Begin toss after the required players have joined."""
    players = get_players(match["code"])
    if len(players) < 2:
        return
    # In 1v1 and Solo, the /newgame creator calls the toss. Team mode
    # keeps the randomly selected joined-player/captain flow.
    if match["mode"] in ("one", "solo"):
        caller = next((p for p in players if p["user_id"] == match["creator_id"]), players[0])
    else:
        caller = random.choice(players)
    db.execute(
        "INSERT OR REPLACE INTO toss_state(match_code,phase,caller_id,method,choice,toss_winner_id,decision) "
        "VALUES(?,'METHOD',?,NULL,NULL,NULL,NULL)",
        (match["code"], caller["user_id"])
    )
    db.commit()
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("🪙 COIN", callback_data=f"tossm:{match['code']}:coin"),
        InlineKeyboardButton("🎲 DICE", callback_data=f"tossm:{match['code']}:dice")
    ]])
    await context.bot.send_message(
        chat_id=match["chat_id"],
        text=(
            "⚔️ NT ARENA\n━━━━━━━━━━━━━━━━━━\n"
            "✅ PLAYERS READY\n"
            f"👥 {len(players)} players joined.\n\n"
            f"👑 TOSS CALLER: {user_mention(caller['user_id'], caller['full_name'])}\n"
            "Only this player can choose the toss method.\n"
            "🪙 Choose Coin or Dice:"
        ),
        reply_markup=keyboard,
        parse_mode="HTML"
    )


DELIVERIES = [
    ("fast", "Fast"), ("yorker", "Yorker"),
    ("bouncer", "Bouncer"), ("swing", "Swing"),
    ("spin", "Spin"), ("slower", "Slower Ball")
]
# Shot choices are shown only after the batter types the run number.
# 1, 2, 3 and 5 resolve directly; 4 and 6 have their own shot menus.
FOUR_SHOTS = [
    ("cover_drive", "Cover Drive"),
    ("square_cut", "Square Cut"),
    ("flick", "Flick Shot"),
    ("late_cut", "Late Cut"),
]
SIX_SHOTS = [
    ("helicopter", "Helicopter Shot"),
    ("pull", "Pull Shot"),
    ("sweep_backward_square", "Sweep over Backward Square Leg"),
    ("lofted", "Lofted"),
]
SHOT_LABELS = dict(FOUR_SHOTS + SIX_SHOTS)


def player_name(code, uid):
    row = db.execute("SELECT full_name FROM players WHERE match_code=? AND user_id=?", (code, uid)).fetchone()
    return row["full_name"] if row else str(uid)


def action_keyboard(prefix, code, choices, page):
    # Compact NT ARENA layout: two evenly-sized buttons per row.
    buttons = [InlineKeyboardButton(label, callback_data=f"{prefix}:{code}:{key}") for key, label in choices]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


async def send_action_gif(context, chat_id, action, caption=None, parse_mode=None):
    """Send one configured action clip; optional caption keeps Ball Update in the same media message."""
    try:
        rows = db.execute(
            "SELECT file_id, media_type FROM action_gifs WHERE action=? ORDER BY RANDOM() LIMIT 5",
            (action,)
        ).fetchall()
        if not rows:
            return False
        item = rows[0]
        file_id = item["file_id"]
        media_type = (item["media_type"] or "animation").lower()
        if media_type in ("video", "mp4"):
            await context.bot.send_video(chat_id=chat_id, video=file_id, caption=caption, parse_mode=parse_mode)
        else:
            await context.bot.send_animation(chat_id=chat_id, animation=file_id, caption=caption, parse_mode=parse_mode)
        return True
    except Exception:
        log.exception("Could not send action media for %s; continuing match flow", action)
        return False


async def start_innings(context, match, toss_winner_id, decision):
    players = get_players(match["code"])
    if match["mode"] == "solo":
        if len(players) < 3:
            await context.bot.send_message(match["chat_id"], "❌ Solo match needs at least 3 players.")
            return
        # Toss winner choosing BAT starts first; choosing BOWL gives first turn to the next joiner.
        order = [p["user_id"] for p in players]
        first_id = toss_winner_id if decision == "bat" else next(uid for uid in order if uid != toss_winner_id)
        order = order[order.index(first_id):] + order[:order.index(first_id)]
        db.execute("DELETE FROM solo_scores WHERE match_code=?", (match["code"],))
        for idx, uid in enumerate(order, 1):
            db.execute("INSERT INTO solo_scores(match_code,player_id,player_order,runs,balls,completed) VALUES(?,?,?,0,0,0)",
                       (match["code"], uid, idx))
        batter_id = order[0]
        bowler_id = next(uid for uid in order if uid != batter_id)
        db.execute("""INSERT OR REPLACE INTO innings_state
            (match_code,phase,innings,batting_id,bowling_id,runs,wickets,over_no,ball_no,updated_at)
            VALUES(?,'BOWL_DELIVERY',1,?,?,0,0,0,0,?)""",
            (match["code"], batter_id, bowler_id, datetime.now(timezone.utc).isoformat()))
        db.commit()
        await send_action_gif(context, match["chat_id"], "start")
        await context.bot.send_message(
            match["chat_id"],
            "🏏 SOLO MATCH STARTS!\n━━━━━━━━━━━━━━━━━━\n"
            f"👥 Players: {len(order)}\n⏱️ Overs per player: {match['overs']}\n"
            "🚫 Wickets: Not used\n🏆 Highest individual runs wins!\n\n"
            f"🏏 First batter: {player_name(match['code'], batter_id)}\n"
            f"🎯 First bowler: {player_name(match['code'], bowler_id)}"
        )
        await ask_bowler(context, match["code"])
        return

    if match["mode"] == "team":
        selection = db.execute("SELECT batting_team,bowling_team FROM team_selections WHERE match_code=?", (match["code"],)).fetchone()
        if not selection:
            await context.bot.send_message(match["chat_id"], "❌ Team line-up is missing. Use /teams."); return
        batting_team, bowling_team = selection["batting_team"], selection["bowling_team"]
        batter = get_team_players(match["code"], batting_team)
        bowler = get_team_players(match["code"], bowling_team)
        if not batter or not bowler:
            await context.bot.send_message(match["chat_id"], "❌ Both teams need players before starting."); return
        batting_id, bowling_id = batter[0]["user_id"], bowler[0]["user_id"]
    else:
        other = next((p for p in players if p["user_id"] != toss_winner_id), None)
        if not other:
            return
        batting_id = toss_winner_id if decision == "bat" else other["user_id"]
        bowling_id = other["user_id"] if decision == "bat" else toss_winner_id
    db.execute("""INSERT OR REPLACE INTO innings_state
        (match_code,phase,innings,batting_id,bowling_id,runs,wickets,over_no,ball_no,updated_at)
        VALUES(?,'BOWL_DELIVERY',1,?,?,0,0,0,0,?)""",
        (match["code"], batting_id, bowling_id, datetime.now(timezone.utc).isoformat()))
    db.commit()
    await send_action_gif(context, match["chat_id"], "start")
    await context.bot.send_message(
        chat_id=match["chat_id"],
        text=("🏏 MATCH STARTS!\n━━━━━━━━━━━━━━━━━━\n"
              f"🏏 {player_name(match['code'], batting_id)} BATS\n"
              f"🎯 {player_name(match['code'], bowling_id)} BOWLS\n"
              f"Overs: {match['overs']}\n\n"
              "⚡ First delivery is ready. Bowler, check the next message.")
    )
    await ask_bowler(context, match["code"])


async def next_solo_batter(context, code):
    match = get_match(code)
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
    if not match or not state:
        return
    db.execute("UPDATE solo_scores SET runs=?,balls=?,completed=1 WHERE match_code=? AND player_id=?",
               (state["runs"], state["over_no"] * 6 + state["ball_no"], code, state["batting_id"]))
    next_row = db.execute("SELECT * FROM solo_scores WHERE match_code=? AND completed=0 ORDER BY player_order LIMIT 1", (code,)).fetchone()
    if not next_row:
        rows = db.execute("SELECT s.*,p.full_name FROM solo_scores s JOIN players p ON p.match_code=s.match_code AND p.user_id=s.player_id WHERE s.match_code=? ORDER BY s.runs DESC,s.player_order ASC", (code,)).fetchall()
        highest = rows[0]["runs"]
        winners = [r["full_name"] for r in rows if r["runs"] == highest]
        lines = [f"{i}. {r['full_name']} — {r['runs']} runs ({r['balls']} balls)" for i,r in enumerate(rows,1)]
        winner_text = " & ".join(winners)
        db.execute("UPDATE innings_state SET phase='DONE' WHERE match_code=?", (code,))
        db.execute("UPDATE matches SET status='ENDED' WHERE code=?", (code,))
        db.commit()
        await send_action_gif(context, match["chat_id"], "victory")
        await context.bot.send_message(match["chat_id"],
            "🏆 SOLO MATCH RESULT\n━━━━━━━━━━━━━━━━━━\n"
            f"🥇 WINNER: {winner_text} — {highest} RUNS\n\n"
            "📊 FINAL SCOREBOARD\n" + "\n".join(lines))
        return
    all_players = [p["user_id"] for p in get_players(code)]
    batter_id = next_row["player_id"]
    # Bowlers rotate with the batter order; never assign the current batter to bowl.
    batter_index = all_players.index(batter_id)
    bowler_id = all_players[(batter_index + 1) % len(all_players)]
    db.execute("""UPDATE innings_state SET phase='BOWL_DELIVERY',batting_id=?,bowling_id=?,
        runs=0,wickets=0,over_no=0,ball_no=0,delivery=NULL,bowl_number=NULL,shot=NULL,batter_number=NULL,
        updated_at=? WHERE match_code=?""",
        (batter_id, bowler_id, datetime.now(timezone.utc).isoformat(), code))
    db.commit()
    await context.bot.send_message(match["chat_id"],
        f"✅ {player_name(code, state['batting_id'])} completed: {state['runs']} runs\n\n"
        f"🏏 NEXT BATTER: {player_name(code, batter_id)}\n🎯 BOWLER: {player_name(code, bowler_id)}\n"
        f"⏱️ Overs: {match['overs']} per player"
    )
    await ask_bowler(context, code)


async def ask_bowler(context, code):
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
    match = get_match(code)
    if not state or not match or state["phase"] != "BOWL_DELIVERY":
        return

    score_label = f"{state['runs']} runs" if match["mode"] == "solo" else f"{state['runs']}/{state['wickets']}"
    bowler_name = player_name(code, state["bowling_id"])
    batter_name = player_name(code, state["batting_id"])
    group_text = (
        "🎯 YOUR TURN TO BOWL!\n"
        f"👤 Bowler : {user_mention(state['bowling_id'], bowler_name)}\n"
        f"🏏 Batter : {html.escape(batter_name)} ({score_label})\n"
        f"Overs : {state['over_no']}.{state['ball_no']} / {match['overs']}"
    )
    try:
        bot_info = await context.bot.get_me()
        group_keyboard = None
        if bot_info.username:
            bowl_dm_url = f"https://t.me/{bot_info.username}?start=bowl_{code}"
            group_keyboard = InlineKeyboardMarkup([[
                InlineKeyboardButton("🎯 GO TO BOWL (DM)", url=bowl_dm_url)
            ]])
        group_message = await context.bot.send_message(
            match["chat_id"], group_text, parse_mode="HTML", reply_markup=group_keyboard
        )
        db.execute("UPDATE matches SET active_turn_message_id=? WHERE code=?", (group_message.message_id, code))
        db.commit()
        match = get_match(code)
    except Exception as exc:
        log.warning("Could not send group bowling alert: %s", exc)

    # Do not push delivery buttons automatically into the bowler's DM.
    # The bowler opens the private flow only by tapping GO TO BOWL (DM)
    # in the match group; the /start deep-link handler then shows the buttons.
    try:
        await context.bot.send_message(
            state["bowling_id"],
            "🏏 NT ARENA • BOWLER ALERT\n\n"
            "Your bowling turn is ready. Tap GO TO BOWL (DM) in the match group to choose a delivery.",
            parse_mode="HTML"
        )
    except Exception as exc:
        log.info("Could not send bowling DM notice to %s: %s", state["bowling_id"], exc)

    timer_token = state["updated_at"]
    context.application.create_task(action_timeout(context, code, "BOWL_DELIVERY", 60, timer_token))

async def action_timeout(context, code, phase, seconds, timer_token=None):
    # Group countdown reminders are sent at 30, 15, 10 and 5 seconds.
    # Every reminder is guarded by the turn token so stale timers cannot ping
    # players after a delivery/shot has already been submitted.
    elapsed = 0
    for remaining in (30, 15, 10, 5):
        wait_for = 60 - remaining - elapsed
        if wait_for > 0:
            await asyncio.sleep(wait_for)
        elapsed = 60 - remaining
        state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
        match = get_match(code)
        valid_phases = (phase, "BOWL_NUMBER") if phase == "BOWL_DELIVERY" else (phase, "BAT_NUMBER", "BAT_CHOOSE_SHOT")
        if (not state or not match or state["phase"] not in valid_phases or
                match["status"] != "RUNNING" or
                (timer_token is not None and state["updated_at"] != timer_token)):
            return
        player_id = state["bowling_id"] if phase == "BOWL_DELIVERY" else state["batting_id"]
        player_name = player_name_for_timeout = player_name(code, player_id)
        mention = user_mention(player_id, player_name_for_timeout)
        try:
            await context.bot.send_message(
                match["chat_id"],
                f"⏳ {mention} — {remaining} seconds remaining! Please complete your turn.",
                parse_mode="HTML"
            )
        except Exception as exc:
            log.info("Could not send group countdown reminder for %s: %s", player_id, exc)
    await asyncio.sleep(5)

    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
    match = get_match(code)
    if (not state or not match or state["phase"] not in ((phase, "BOWL_NUMBER") if phase == "BOWL_DELIVERY" else (phase, "BAT_NUMBER", "BAT_CHOOSE_SHOT")) or
            match["status"] != "RUNNING" or
            (timer_token is not None and state["updated_at"] != timer_token)):
        return

    if phase == "BOWL_DELIVERY":
        expired_token = datetime.now(timezone.utc).isoformat()
        cur = db.execute(
            "UPDATE innings_state SET runs=runs+10,phase='BOWL_DELIVERY',updated_at=? "
            "WHERE match_code=? AND phase IN ('BOWL_DELIVERY','BOWL_NUMBER') AND updated_at=?",
            (expired_token, code, timer_token)
        )
        if cur.rowcount != 1:
            db.rollback()
            return
        db.commit()

        # Keep Solo's per-player leaderboard in sync immediately. The live
        # innings_state score is authoritative; solo_scores is the persisted
        # individual score used by the final Solo leaderboard.
        if match["mode"] == "solo":
            db.execute(
                "UPDATE solo_scores SET runs=?, balls=? WHERE match_code=? AND player_id=?",
                (state["runs"] + 10, state["over_no"] * 6 + state["ball_no"], code, state["batting_id"])
            )
            db.commit()

        updated_state = db.execute(
            "SELECT * FROM innings_state WHERE match_code=?", (code,)
        ).fetchone()
        score_text = (f"{updated_state['runs']} runs" if match["mode"] == "solo"
                      else f"{updated_state['runs']}/{updated_state['wickets']}")
        await context.bot.send_message(
            match["chat_id"],
            "⏰ NT ARENA • BOWLER TIME UP\n\n"
            "+10 RUNS PENALTY\n"
            f"Score : {score_text}\n"
            f"Overs : {updated_state['over_no']}.{updated_state['ball_no']}\n\n"
            "Fresh delivery is ready."
        )
        await ask_bowler(context, code)

    elif phase == "BAT_SHOT":
        if match["mode"] == "solo":
            balls = state["ball_no"] + 1
            overs = state["over_no"] + (1 if balls >= 6 else 0)
            balls = 0 if balls >= 6 else balls
            db.execute(
                "UPDATE innings_state SET phase='BOWL_DELIVERY',over_no=?,ball_no=?,"
                "delivery=NULL,bowl_number=NULL,updated_at=? WHERE match_code=?",
                (overs, balls, datetime.now(timezone.utc).isoformat(), code)
            )
            db.commit()
            await context.bot.send_message(
                match["chat_id"], "⏰ BATTER TIME UP! Dot ball — no wicket in Solo."
            )
            if match["overs"] != "infinity" and overs >= int(match["overs"]):
                await next_solo_batter(context, code)
            else:
                await ask_bowler(context, code)
        else:
            db.execute(
                "UPDATE innings_state SET wickets=wickets+1,phase='BOWL_DELIVERY',"
                "delivery=NULL,bowl_number=NULL,updated_at=? WHERE match_code=?",
                (datetime.now(timezone.utc).isoformat(), code)
            )
            db.commit()
            await context.bot.send_message(
                match["chat_id"], "⏰ BATTER TIME UP! WICKET — batter is OUT."
            )
            await check_innings_end(context, code)
            await ask_bowler(context, code)


async def check_innings_end(context, code):
    """Finish an innings and, after innings one, automatically start the chase (1v1)."""
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
    match = get_match(code)
    if not state or not match:
        return True

    # Chasing side wins immediately when it passes the first-innings score.
    if state["innings"] == 2 and state["target"] is not None and state["runs"] >= state["target"]:
        db.execute("UPDATE innings_state SET phase='DONE' WHERE match_code=?", (code,))
        db.execute("UPDATE matches SET status='ENDED' WHERE code=?", (code,))
        db.commit()
        margin = max(0, match["wickets"] - state["wickets"])
        await send_action_gif(context, match["chat_id"], "victory")
        await context.bot.send_message(
            match["chat_id"],
            "🏆 NT ARENA • MATCH RESULT\n\n"
            f"Final Score : {state['runs']}/{state['wickets']}\n"
            f"Target      : {state['target']}\n\n"
            f"🏆 {player_name(code, state['batting_id'])} WON\n"
            f"Won by {margin} wicket(s)\n"
            "━━━━━━━━━━━━━━━━\n"
            "MATCH COMPLETED"
        )
        return True

    over_limit = match["overs"] != "infinity" and state["over_no"] >= int(match["overs"])
    innings_over = over_limit or state["wickets"] >= match["wickets"]
    if not innings_over:
        return False

    if state["innings"] == 1:
        if match["mode"] not in ("one", "team"):
            db.execute("UPDATE innings_state SET phase='DONE' WHERE match_code=?", (code,))
            db.execute("UPDATE matches SET status='ENDED' WHERE code=?", (code,))
            db.commit()
            return True
        first_runs = state["runs"]
        target = first_runs + 1
        batting_id, bowling_id = state["bowling_id"], state["batting_id"]
        if match["mode"] == "team":
            selection = db.execute("SELECT batting_team,bowling_team FROM team_selections WHERE match_code=?", (code,)).fetchone()
            if selection:
                new_batting, new_bowling = selection["bowling_team"], selection["batting_team"]
                db.execute("UPDATE team_selections SET batting_team=?,bowling_team=?,batting_player_id=NULL,bowling_player_id=NULL WHERE match_code=?", (new_batting,new_bowling,code))
                bp = db.execute("SELECT user_id FROM match_team_players WHERE match_code=? AND team=? ORDER BY slot LIMIT 1", (code,new_batting)).fetchone()
                bw = db.execute("SELECT user_id FROM match_team_players WHERE match_code=? AND team=? ORDER BY slot LIMIT 1", (code,new_bowling)).fetchone()
                if bp and bw: batting_id,bowling_id=bp["user_id"],bw["user_id"]
        db.execute("""UPDATE innings_state SET phase='BOWL_DELIVERY', innings=2,
            batting_id=?, bowling_id=?, runs=0, wickets=0, over_no=0, ball_no=0,
            delivery=NULL, bowl_number=NULL, shot=NULL, batter_number=NULL,
            first_innings_runs=?, target=?, updated_at=? WHERE match_code=?""",
            (batting_id, bowling_id, first_runs, target,
             datetime.now(timezone.utc).isoformat(), code))
        db.commit()
        await context.bot.send_message(
            match["chat_id"],
            f"🏏 1ST INNINGS COMPLETE\n━━━━━━━━━━━━━━━━━━\n"
            f"Score: {first_runs}/{state['wickets']}\n"
            f"🎯 TARGET: {target}\n\n"
            f"🔁 2ND INNINGS STARTS!\n"
            f"🏏 Batter: {player_name(code, batting_id)}\n"
            f"🎯 Bowler: {player_name(code, bowling_id)}\n"
            "Chasing team must reach the target before the wicket/over limit."
        )
        await ask_bowler(context, code)
        return True

    # Second innings ended without reaching the target.
    first_runs = state["first_innings_runs"] or 0
    if state["runs"] == first_runs:
        result = "🤝 MATCH TIED!"
    else:
        result = f"🏆 {player_name(code, state['bowling_id'])} WINS!"
    db.execute("UPDATE innings_state SET phase='DONE' WHERE match_code=?", (code,))
    db.execute("UPDATE matches SET status='ENDED' WHERE code=?", (code,))
    db.commit()
    await context.bot.send_message(
        match["chat_id"],
        "🏆 NT ARENA • MATCH RESULT\n\n"
        f"Chase Score : {state['runs']}/{state['wickets']}\n"
        f"Target      : {state['target']} RUNS\n\n"
        f"{result}\n"
        "━━━━━━━━━━━━━━━━\n"
        "MATCH COMPLETED"
    )
    return True


async def start_batting_turn(context, code):
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
    match = get_match(code)
    if not state or not match:
        return
    token = datetime.now(timezone.utc).isoformat()
    db.execute("UPDATE innings_state SET phase='BAT_SHOT',shot=NULL,batter_number=NULL,updated_at=? WHERE match_code=?",
               (token, code))
    db.commit()
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
    score_label = f"{state['runs']} runs" if match["mode"] == "solo" else f"{state['runs']}/{state['wickets']}"
    text = ("🏏 NT ARENA • BATTING ALERT\n\n"
            "🎯 YOUR TURN TO BAT\n\n"
            f"👤 Batter : {user_mention(state['batting_id'], player_name(code, state['batting_id']))}\n"
            f"Delivery : {dict(DELIVERIES).get(state['delivery'], state['delivery'])}\n"
            f"Score    : {score_label}\n"
            f"Overs    : {state['over_no']}.{state['ball_no']}\n"
            "━━━━━━━━━━━━━━━━\n"
            "Enter your number (1–6) in the group\n"
            "4 = FOUR SHOT\n6 = SIX SHOT\nOthers = Direct Play\n\n"
            "⏱ 60 Seconds")
    await context.bot.send_message(match["chat_id"], text, parse_mode="HTML")
    context.application.create_task(action_timeout(context, code, "BAT_SHOT", 60, token))


async def resolve_ball(context, code, shot, batter_number):
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
    match = get_match(code)
    if not state or not match:
        return
    bowl_number = state["bowl_number"]
    delivery_type = state["delivery"]
    bat_name = player_name(code, state["batting_id"])
    bowl_name = player_name(code, state["bowling_id"])
    # Wide rule for normal matches only: (bowler 1, batter 3) or (bowler 3, batter 1).
    # Tournament gameplay is handled separately and must not award wides.
    wide = match["mode"] in ("solo", "one", "1v1", "team") and {int(batter_number), int(bowl_number)} == {1, 3}
    if wide:
        wickets = state["wickets"]
        runs = state["runs"] + 1
        result = "🚩 WIDE BALL! +1 RUN — THIS BALL DOES NOT COUNT. REPLAY THE DELIVERY!"
    elif match["mode"] == "solo":
        wickets = 0
        if batter_number == bowl_number:
            runs = state["runs"]
            result = "🛡️ DOT BALL — NO WICKET IN SOLO!"
        else:
            runs = state["runs"] + batter_number
            result = f"✅ {batter_number} RUN(S)!"
    elif batter_number == bowl_number:
        wickets = state["wickets"] + 1
        runs = state["runs"]
        result = f"💥 WICKET! {bat_name} is OUT!"
    else:
        wickets = state["wickets"]
        runs = state["runs"] + batter_number
        result = f"✅ {batter_number} RUN(S)!"
    balls = state["ball_no"] if wide else state["ball_no"] + 1
    overs = state["over_no"]
    event_name = "WICKET" if (not wide and batter_number == bowl_number and match["mode"] != "solo") else ("WIDE" if wide else ("SIX" if batter_number == 6 else "FOUR" if batter_number == 4 else "DOT" if batter_number == bowl_number else "RUN"))
    db.execute("""INSERT INTO match_ball_history(match_code,innings,over_no,ball_no,batting_id,bowling_id,
        batter_number,bowl_number,runs_before,wickets_before,runs_after,wickets_after,event,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (code,state["innings"],state["over_no"],state["ball_no"],state["batting_id"],state["bowling_id"],
         batter_number,bowl_number,state["runs"],state["wickets"],runs,wickets,event_name,datetime.now(timezone.utc).isoformat()))
    if balls >= 6:
        overs += 1
        balls = 0
    db.execute("""UPDATE innings_state SET phase='BOWL_DELIVERY',runs=?,wickets=?,over_no=?,ball_no=?,
        delivery=NULL,bowl_number=NULL,shot=NULL,batter_number=NULL,updated_at=? WHERE match_code=?""",
        (runs, wickets, overs, balls, datetime.now(timezone.utc).isoformat(), code))
    db.commit()
    result_label = ("WIDE +1 RUN" if wide else "WICKET" if "WICKET" in result else
                    f"SIX! +{batter_number} RUNS" if batter_number == 6 else
                    f"FOUR! +{batter_number} RUNS" if batter_number == 4 else
                    f"{batter_number} RUN" if batter_number > 0 else "DOT BALL")
    ball_update = (
        "🏏 NT ARENA • BALL UPDATE\n━━━━━━━━━━━━━━━━\n"
        f"🏏 Batter : {user_mention(state['batting_id'], bat_name)}\n"
        f"🎯 Bowler : {user_mention(state['bowling_id'], bowl_name)}\n"
        + (f"🚀 Shot : {html.escape(SHOT_LABELS.get(shot, 'Normal Play' if shot == 'standard' else shot))}\n" if not wide else "")
        + f"🔥 {result_label}\n\n"
        + f"Score : {runs}" + ("" if match["mode"] == "solo" else f"/{wickets}")
        + f"\nOvers : {overs}.{balls}"
    )
    is_wicket = "WICKET" in result
    if wide:
        gif_sent = await send_action_gif(context, match["chat_id"], "wide", caption=ball_update, parse_mode="HTML")
    elif is_wicket:
        wicket_action = f"{delivery_type}_wicket" if delivery_type else "wicket"
        gif_sent = await send_action_gif(context, match["chat_id"], wicket_action, caption=ball_update, parse_mode="HTML")
        if not gif_sent and wicket_action != "wicket":
            gif_sent = await send_action_gif(context, match["chat_id"], "wicket", caption=ball_update, parse_mode="HTML")
    else:
        gif_key = {"sweep_backward_square": "sweep"}.get(shot, shot)
        gif_action = f"{gif_key}_{batter_number}"
        gif_sent = await send_action_gif(context, match["chat_id"], gif_action, caption=ball_update, parse_mode="HTML")
        if not gif_sent:
            gif_sent = await send_action_gif(context, match["chat_id"], gif_key, caption=ball_update, parse_mode="HTML")
        if not gif_sent:
            fallback_action = "six" if batter_number == 6 else "four" if batter_number == 4 else ("dot" if batter_number == bowl_number else None)
            if fallback_action:
                gif_sent = await send_action_gif(context, match["chat_id"], fallback_action, caption=ball_update, parse_mode="HTML")
    if not gif_sent:
        await context.bot.send_message(match["chat_id"], ball_update, parse_mode="HTML")
    if wide:
        await ask_bowler(context, code)
        return
    if match["mode"] == "solo":
        if match["overs"] != "infinity" and overs >= int(match["overs"]):
            await next_solo_batter(context, code)
            return
        await ask_bowler(context, code)
        return
    if await check_innings_end(context, code):
        return

    # Three consecutive boundaries by the same batter offer an optional tease.
    recent_batter = db.execute(
        "SELECT event,batting_id FROM match_ball_history WHERE match_code=? AND innings=? ORDER BY id DESC LIMIT 3",
        (code, state["innings"])
    ).fetchall()
    if (len(recent_batter) == 3 and all(r["batting_id"] == state["batting_id"] and r["event"] in ("FOUR", "SIX") for r in recent_batter)):
        tease_keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("😏 TEASE", callback_data=f"tease:{code}:yes"),
            InlineKeyboardButton("NO TEASE", callback_data=f"tease:{code}:no")
        ]])
        await context.bot.send_message(match["chat_id"], "🔥 BOUNDARY STREAK!\n😏 Tease the bowler?", reply_markup=tease_keyboard)
        return

    recent_bowler = db.execute(
        "SELECT event,bowling_id FROM match_ball_history WHERE match_code=? AND innings=? ORDER BY id DESC LIMIT 3",
        (code, state["innings"])
    ).fetchall()
    if len(recent_bowler) == 3 and all(r["bowling_id"] == state["bowling_id"] and r["event"] == "DOT" for r in recent_bowler):
        await send_action_gif(context, match["chat_id"], "dot_streak")
    elif len(recent_bowler) == 3 and all(r["bowling_id"] == state["bowling_id"] and r["event"] == "WICKET" for r in recent_bowler):
        await send_action_gif(context, match["chat_id"], "hat_trick")

    if match["mode"] == "team" and event_name == "WICKET":
        db.execute("UPDATE innings_state SET phase='WAIT_HOST_BATTER' WHERE match_code=?", (code,)); db.commit()
        await context.bot.send_message(match["chat_id"], "🚨 WICKET! Host, select the next batter using /batter N (team-specific player number).")
        return
    if match["mode"] == "team" and balls == 0:
        db.execute("UPDATE innings_state SET phase='WAIT_HOST_BOWLER' WHERE match_code=?", (code,)); db.commit()
        await context.bot.send_message(match["chat_id"], "🔁 OVER COMPLETE! Host, select the next bowler using /bowler N (team-specific player number).")
        return
    await ask_bowler(context, code)


async def receive_game_number(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    user = update.effective_user
    chat = update.effective_chat
    if not msg or not user or not (msg.text or "").strip().isdigit():
        return
    number = int(msg.text.strip())
    if number < 1 or number > 6:
        return
    # Bowler types only in private chat; batter types only in the match group.
    rows = db.execute("SELECT * FROM innings_state WHERE phase IN ('BOWL_NUMBER','BAT_NUMBER','BAT_SHOT')").fetchall()
    for state in rows:
        match = get_match(state["match_code"])
        if not match or match["status"] != "RUNNING":
            continue
        if state["phase"] == "BOWL_NUMBER" and chat.type == "private" and user.id == state["bowling_id"]:
            db.execute("UPDATE innings_state SET bowl_number=?,phase='BAT_SHOT',updated_at=? WHERE match_code=?", (number,datetime.now(timezone.utc).isoformat(),state["match_code"]))
            db.commit()
            await msg.reply_text(
                "✅ Delivery locked. Return to the match group.",
                reply_markup=back_to_group_keyboard(match)
            )
            await send_action_gif(context, match["chat_id"], state["delivery"])
            await start_batting_turn(context, state["match_code"])
            return
        if state["phase"] == "BAT_SHOT" and chat.id == match["chat_id"] and user.id == state["batting_id"]:
            if number in (4, 6):
                choices = FOUR_SHOTS if number == 4 else SIX_SHOTS
                token = datetime.now(timezone.utc).isoformat()
                db.execute("UPDATE innings_state SET phase='BAT_CHOOSE_SHOT',batter_number=?,updated_at=? WHERE match_code=?",
                           (number, token, state["match_code"]))
                db.commit()
                await msg.reply_text(
                    f"🏏 You typed {number}. Choose a shot that matches {number} runs:",
                    reply_markup=action_keyboard("shot", state["match_code"], choices, "shot")
                )
                context.application.create_task(action_timeout(context, state["match_code"], "BAT_SHOT", 60, token))
            else:
                await msg.reply_text("✅ Number locked. Result incoming!")
                await resolve_ball(context, state["match_code"], "standard", number)
            return


async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    user = q.from_user

    if data.startswith("tease:"):
        _, code, choice = data.split(":", 2)
        state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
        match = get_match(code)
        if not state or not match or state["phase"] != "BOWL_DELIVERY":
            await q.edit_message_text("This tease option has expired.")
            return
        await q.edit_message_text("😏 TEASE SENT" if choice == "yes" else "TEASE SKIPPED")
        if choice == "yes":
            await send_action_gif(context, match["chat_id"], "tease")
            await asyncio.sleep(2)
        await ask_bowler(context, code)
        return

    if data.startswith("delivery:"):
        _, code, delivery = data.split(":", 2)
        state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
        if not state or state["phase"] != "BOWL_DELIVERY" or user.id != state["bowling_id"]:
            await q.message.reply_text("This is not your active bowling turn.")
            return
        db.execute("UPDATE innings_state SET delivery=?,phase='BOWL_NUMBER' WHERE match_code=?", (delivery, code))
        db.commit()
        await q.edit_message_text(f"🎯 {dict(DELIVERIES).get(delivery, delivery)} selected.\nType your bowling number (1–6) here in DM:")
        return

    if data.startswith("bnum:"):
        _, code, delivery, number = data.split(":", 3)
        state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
        match = get_match(code)
        if not state or not match or state["phase"] != "BOWL_DELIVERY" or user.id != state["bowling_id"]:
            await q.message.reply_text("This is not your active bowling turn.")
            return
        db.execute("UPDATE innings_state SET phase='BAT_SHOT',delivery=?,bowl_number=?,updated_at=? WHERE match_code=?",
                   (delivery, int(number), datetime.now(timezone.utc).isoformat(), code))
        db.commit()
        await q.edit_message_text(
            "✅ Delivery locked. Return to the match group.",
            reply_markup=back_to_group_keyboard(match)
        )
        # Show the selected bowling action in the group.
        await send_action_gif(context, match["chat_id"], delivery)
        await start_batting_turn(context, code)
        return

    if data.startswith("shot:"):
        _, code, shot = data.split(":", 2)
        state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
        if not state or state["phase"] != "BAT_CHOOSE_SHOT" or user.id != state["batting_id"]:
            await q.message.reply_text("Not your active shot-selection turn.")
            return
        allowed = dict(FOUR_SHOTS if state["batter_number"] == 4 else SIX_SHOTS if state["batter_number"] == 6 else [])
        if shot not in allowed:
            await q.answer("That shot does not match your number.", show_alert=True)
            return
        number = state["batter_number"]
        # Remove the temporary shot-picker message. The selected shot is shown
        # in the single NT ARENA • BALL UPDATE message produced by resolve_ball.
        try:
            await q.message.delete()
        except Exception:
            pass
        await resolve_ball(context, code, shot, number)
        return

    if data.startswith("snum:"):
        _, code, shot, number = data.split(":", 3)
        state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
        if not state or state["phase"] != "BAT_SHOT" or user.id != state["batting_id"]:
            await q.message.reply_text("Not your batting turn.")
            return
        await q.edit_message_text("✅ Shot played!")
        await resolve_ball(context, code, shot, int(number))
        return

    if data.startswith("tossm:"):
        _, code, method = data.split(":", 2)
        state = db.execute("SELECT * FROM toss_state WHERE match_code=?", (code,)).fetchone()
        match = get_match(code)
        if not state or not match or state["phase"] != "METHOD":
            await q.message.reply_text("Toss step is no longer active.")
            return
        if user.id != state["caller_id"]:
            await q.message.reply_text("Only the selected Toss Caller can choose.")
            return
        db.execute("UPDATE toss_state SET phase='CHOICE',method=? WHERE match_code=?", (method, code))
        db.commit()
        if method == "coin":
            buttons = [[InlineKeyboardButton("HEADS", callback_data=f"tossc:{code}:heads"),
                        InlineKeyboardButton("TAILS", callback_data=f"tossc:{code}:tails")]]
            prompt = "🪙 COIN TOSS\nChoose Heads or Tails:"
        else:
            buttons = [[InlineKeyboardButton("EVEN", callback_data=f"tossc:{code}:even"),
                        InlineKeyboardButton("ODD", callback_data=f"tossc:{code}:odd")]]
            prompt = "🎲 DICE TOSS\nChoose Even or Odd:"
        await q.edit_message_text(prompt, reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data.startswith("tossc:"):
        _, code, choice = data.split(":", 2)
        state = db.execute("SELECT * FROM toss_state WHERE match_code=?", (code,)).fetchone()
        match = get_match(code)
        if not state or not match or state["phase"] != "CHOICE":
            await q.message.reply_text("Toss choice is no longer active.")
            return
        if user.id != state["caller_id"]:
            await q.message.reply_text("Only the Toss Caller can make this choice.")
            return
        if state["method"] == "coin":
            result = random.choice(["heads", "tails"])
        else:
            result = "even" if random.randint(1, 6) % 2 == 0 else "odd"
        won = result == choice
        winner_id = state["caller_id"] if won else random.choice([p["user_id"] for p in get_players(code) if p["user_id"] != state["caller_id"]])
        winner = db.execute("SELECT full_name FROM players WHERE match_code=? AND user_id=?", (code, winner_id)).fetchone()
        db.execute("UPDATE toss_state SET phase='DECISION',choice=?,toss_winner_id=? WHERE match_code=?", (choice, winner_id, code))
        db.commit()
        await q.edit_message_text(
            f"🎯 TOSS RESULT: {result.upper()}\n"
            f"🏆 Toss Winner: {user_mention(winner_id, winner['full_name'])}\n\n"
            "Winner, choose Bat or Bowl:",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🏏 BAT", callback_data=f"tossd:{code}:bat"),
                InlineKeyboardButton("🎯 BOWL", callback_data=f"tossd:{code}:bowl")
            ]])
        )
        return

    if data.startswith("tossd:"):
        _, code, decision = data.split(":", 2)
        state = db.execute("SELECT * FROM toss_state WHERE match_code=?", (code,)).fetchone()
        match = get_match(code)
        if not state or not match or state["phase"] != "DECISION":
            await q.message.reply_text("Toss decision is no longer active.")
            return
        if user.id != state["toss_winner_id"]:
            await q.message.reply_text("Only the Toss Winner can choose Bat or Bowl.")
            return
        db.execute("UPDATE toss_state SET phase='DONE',decision=? WHERE match_code=?", (decision, code))
        db.commit()
        winner = db.execute("SELECT full_name FROM players WHERE match_code=? AND user_id=?", (code, user.id)).fetchone()
        if match["mode"] == "team":
            # Team toss winner's side bats/bowls; first team is Team A.
            team = db.execute("SELECT team FROM match_team_players WHERE match_code=? AND user_id=?", (code, user.id)).fetchone()
            winning_team = team["team"] if team else "A"
            batting = winning_team if decision == "bat" else ("B" if winning_team == "A" else "A")
            bowling = "B" if batting == "A" else "A"
            db.execute("UPDATE team_selections SET batting_team=?,bowling_team=? WHERE match_code=?", (batting, bowling, code))
            db.commit()
            detail = f"🏏 Batting: Team {batting}\n🎯 Bowling: Team {bowling}"
        else:
            detail = f"🏏 {winner['full_name']} won the toss and chose to {decision.upper()}."
        await q.edit_message_text(
            "🏏 NT ARENA — TOSS COMPLETE\n━━━━━━━━━━━━━━━━━━\n"
            f"👑 Toss Winner: {user_mention(user.id, winner['full_name'])}\n"
            f"✅ Decision: {decision.upper()}\n\n{detail}\n\n"
            "🏟️ Match setup is ready. Starting the first delivery...",
            parse_mode="HTML"
        )
        await start_innings(context, match, user.id, decision)
        return

    if data.startswith("mode:"):
        mode = data.split(":", 1)[1]
        context.user_data["draft_mode"] = mode
        keyboard = [
            [InlineKeyboardButton("2 Overs", callback_data="overs:2"),
             InlineKeyboardButton("5 Overs", callback_data="overs:5")],
            [InlineKeyboardButton("10 Overs", callback_data="overs:10"),
             InlineKeyboardButton("20 Overs", callback_data="overs:20")],
        ]
        if context.user_data.get("draft_mode") != "solo":
            keyboard.append([InlineKeyboardButton("♾ Infinity Overs", callback_data="overs:infinity")])
        prompt = ("⏱ SELECT OVERS PER PLAYER\n\nEvery joined Solo player gets this many overs to bat. No wickets; highest score wins."
                  if context.user_data.get("draft_mode") == "solo" else
                  "⏱ SELECT OVERS\n\nChoose an over limit. Infinity continues until the selected wickets fall.")
        await q.edit_message_text(prompt, reply_markup=InlineKeyboardMarkup(keyboard))
        return

    if data.startswith("overs:"):
        overs = data.split(":", 1)[1]
        context.user_data["draft_overs"] = overs
        if context.user_data.get("draft_mode") == "solo":
            context.user_data["draft_wickets"] = 0
            await create_match_from_draft(update, context, team_size=None)
            return
        keyboard = [
            [InlineKeyboardButton("1 Wicket", callback_data="wickets:1"),
             InlineKeyboardButton("2 Wickets", callback_data="wickets:2")],
            [InlineKeyboardButton("3 Wickets", callback_data="wickets:3"),
             InlineKeyboardButton("4 Wickets", callback_data="wickets:4")],
            [InlineKeyboardButton("5 Wickets", callback_data="wickets:5"),
             InlineKeyboardButton("6 Wickets", callback_data="wickets:6")],
            [InlineKeyboardButton("10 Wickets", callback_data="wickets:10")],
        ]
        await q.edit_message_text(
            "🎯 SELECT WICKETS\n\nThe innings ends when this wicket limit is reached.",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    if data.startswith("wickets:"):
        wickets = int(data.split(":", 1)[1])
        context.user_data["draft_wickets"] = wickets
        # Remove the wicket-selection prompt for every match mode once a
        # selection is made; the next setup/lobby message is sent separately.
        try:
            await q.message.delete()
        except Exception:
            pass
        mode = context.user_data.get("draft_mode")
        if mode == "team":
            keyboard = [
                [InlineKeyboardButton("2 players per team", callback_data="teamsize:2")],
                [InlineKeyboardButton("3 players per team", callback_data="teamsize:3")],
                [InlineKeyboardButton("4 players per team", callback_data="teamsize:4")],
                [InlineKeyboardButton("5 players per team", callback_data="teamsize:5")],
                [InlineKeyboardButton("6 players per team", callback_data="teamsize:6")],
                [InlineKeyboardButton("11 players per team", callback_data="teamsize:11")],
            ]
            await q.edit_message_text(
                "👥 SELECT PLAYERS PER TEAM",
                reply_markup=InlineKeyboardMarkup(keyboard)
            )
        else:
            await create_match_from_draft(update, context, team_size=None)
        return

    if data.startswith("teamsize:"):
        team_size = int(data.split(":", 1)[1])
        await create_match_from_draft(update, context, team_size=team_size)
        return

    if data.startswith("host:"):
        code = data.split(":", 1)[1]
        match = get_match(code)
        if not match:
            await q.message.reply_text("Match not found.")
            return
        if match["status"] != "LOBBY":
            await q.message.reply_text("Host can only be selected in the lobby.")
            return
        if match["host_id"]:
            await q.message.reply_text("A Host has already been selected.")
            return
        joined = db.execute(
            "SELECT 1 FROM players WHERE match_code=? AND user_id=?",
            (code, user.id)
        ).fetchone()
        if not joined:
            await q.message.reply_text("Join this match first, then become Host.")
            return
        db.execute(
            "UPDATE matches SET host_id=?, host_name=? WHERE code=?",
            (user.id, display_name(user), code)
        )
        db.commit()
        match = get_match(code)
        await q.edit_message_text(
            match_lobby_text(match), reply_markup=lobby_keyboard(match),
            parse_mode="HTML" if match["status"] == "LOBBY" else None
        )
        return

    if data.startswith("teamjoin:"):
        _, code, team = data.split(":", 2)
        match = get_match(code)
        if not match or match["mode"] != "team" or match["status"] != "LOBBY" or match["chat_id"] != q.message.chat_id:
            await q.answer("Team lobby is not open.", show_alert=True); return
        if team not in ("A", "B"):
            await q.answer("Invalid team selection.", show_alert=True); return
        existing_team = db.execute(
            "SELECT team FROM match_team_players WHERE match_code=? AND user_id=?",
            (code, user.id)
        ).fetchone()
        if existing_team:
            await q.answer(f"You already joined Team {existing_team['team']}.", show_alert=True); return
        team_count = len(get_team_players(code, team))
        team_limit = match["team_size"] or 0
        if team_limit and team_count >= team_limit:
            await q.answer(f"Team {team} is full.", show_alert=True); return

        # The creator is already in the general players table; let them pick a team too.
        already_in_players = db.execute(
            "SELECT 1 FROM players WHERE match_code=? AND user_id=?", (code, user.id)
        ).fetchone()
        if not already_in_players:
            now = datetime.now(timezone.utc).isoformat()
            db.execute(
                "INSERT INTO players(match_code,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",
                (code, user.id, user.username, display_name(user), now)
            )
        slot = db.execute(
            "SELECT COALESCE(MAX(slot),0)+1 FROM match_team_players WHERE match_code=? AND team=?",
            (code, team)
        ).fetchone()[0]
        db.execute(
            "INSERT INTO match_team_players(match_code,team,slot,user_id,full_name) VALUES(?,?,?,?,?)",
            (code, team, slot, user.id, display_name(user))
        )
        db.execute(
            "INSERT OR IGNORE INTO team_selections(match_code,batting_team,bowling_team) VALUES(?,'A','B')",
            (code,)
        )
        db.commit()
        await q.answer(f"Joined Team {team}!")
        await refresh_lobby_message(context, get_match(code))
        return

    if data.startswith("join:"):
        code = data.split(":", 1)[1]
        await join_match_for_user(q, context, code)
        return

    if data.startswith("refresh:"):
        code = data.split(":", 1)[1]
        match = get_match(code)
        if not match:
            await q.message.reply_text("Match not found.")
            return
        await q.edit_message_text(
            match_lobby_text(match), reply_markup=lobby_keyboard(match),
            parse_mode="HTML" if match["status"] == "LOBBY" else None
        )
        return

async def create_match_from_draft(update, context, team_size=None):
    user = update.callback_query.from_user
    chat_id = context.user_data.get("newmatch_chat_id", update.effective_chat.id)
    mode = context.user_data.get("draft_mode")
    overs = context.user_data.get("draft_overs")
    wickets = context.user_data.get("draft_wickets")
    if mode == "solo":
        wickets = 0
    if mode is None or overs is None or wickets is None:
        await update.callback_query.edit_message_text("Setup expired. Please use /newgame again.")
        return

    import secrets
    code = secrets.token_hex(3).upper()
    host_id = user.id
    host_name = display_name(user)
    created = datetime.now(timezone.utc)
    expires = created + timedelta(minutes=2)

    db.execute("""
        INSERT INTO matches
        (code, chat_id, creator_id, creator_name, mode, overs, wickets,
         team_size, host_id, host_name, status, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'LOBBY', ?, ?)
    """, (
        code, chat_id, user.id, display_name(user), mode, overs, wickets,
        team_size, host_id, host_name, created.isoformat(), expires.isoformat()
    ))
    db.execute(
        "INSERT INTO players(match_code,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",
        (code, user.id, user.username, display_name(user), created.isoformat())
    )
    db.commit()

    match = get_match(code)
    sent = await context.bot.send_message(
        chat_id=chat_id, text=match_lobby_text(match), reply_markup=lobby_keyboard(match),
        parse_mode="HTML" if match["status"] == "LOBBY" else None
    )
    db.execute("UPDATE matches SET lobby_message_id=? WHERE code=?", (sent.message_id, code))
    db.commit()
    context.user_data.clear()

async def join_match_for_user(q, context, code=None):
    chat_id = q.message.chat_id
    match = get_match(code) if code else active_match_in_chat(chat_id)
    if not match or match["status"] != "LOBBY" or match["chat_id"] != chat_id:
        await q.message.reply_text("No open arena in this group.")
        return
    await add_player_to_match(context, chat_id, match, q.from_user, query=q)


async def add_player_to_match(context, chat_id, match, user, query=None, message=None):
    existing = db.execute(
        "SELECT 1 FROM players WHERE match_code=? AND user_id=?",
        (match["code"], user.id)
    ).fetchone()
    if existing:
        reply = "You are already in this arena."
        if query:
            await query.answer(reply, show_alert=True)
        elif message:
            await message.reply_text(reply)
        return

    count = db.execute(
        "SELECT COUNT(*) FROM players WHERE match_code=?", (match["code"],)
    ).fetchone()[0]

    if match["mode"] == "one" and count >= 2:
        reply = "Both player slots are filled."
        if query:
            await query.answer(reply, show_alert=True)
        elif message:
            await message.reply_text(reply)
        return

    if match["mode"] == "team":
        reply = "For Team Match, use JOIN TEAM A or JOIN TEAM B buttons."
        if query:
            await query.answer(reply, show_alert=True)
        elif message:
            await message.reply_text(reply)
        return

    if match["mode"] == "team" and count >= (match["team_size"] or 0) * 2:
        reply = "Both teams are full."
        if query:
            await query.answer(reply, show_alert=True)
        elif message:
            await message.reply_text(reply)
        return

    now = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO players(match_code,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",
        (match["code"], user.id, user.username, display_name(user), now)
    )

    new_count = count + 1
    minimum = 2 if match["mode"] == "one" else 3 if match["mode"] == "solo" else None
    team_ready = match["mode"] == "team" and new_count >= (match["team_size"] or 0) * 2
    if ((minimum and new_count >= minimum and match["mode"] != "solo") or team_ready):
        db.execute(
            "UPDATE matches SET status='RUNNING', expires_at=NULL WHERE code=?",
            (match["code"],)
        )
    db.commit()
    if team_ready:
        setup_teams_if_ready(get_match(match["code"]))
        db.commit()

    updated = get_match(match["code"])
    await refresh_lobby_message(context, updated)

    if query:
        await query.answer("Joined NT Arena!")
    if message:
        await message.reply_text(
            "✅ Joined NT Arena." if updated["status"] == "LOBBY"
            else "✅ Joined NT Arena.\n🏏 Minimum players reached — next step is ready."
        )

    if updated["status"] == "RUNNING":
        await refresh_lobby_message(context, updated)
        existing_toss = db.execute("SELECT 1 FROM toss_state WHERE match_code=?", (updated["code"],)).fetchone()
        if not existing_toss:
            await start_toss(context, updated)

async def join_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        await update.message.reply_text("Use /join in the group where the arena is open.")
        return
    match = active_match_in_chat(chat.id)
    if not match or match["status"] != "LOBBY":
        await update.message.reply_text("❌ No open NT Arena in this group.")
        return
    await add_player_to_match(context, chat.id, match, update.effective_user, message=update.message)

async def start_match_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    match = active_match_in_chat(update.effective_chat.id)
    if not match or match["mode"] != "team" or match["status"] != "LOBBY":
        await update.message.reply_text("❌ No Team Match lobby is waiting."); return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("❌ Host only."); return
    a, b = len(get_team_players(match["code"], "A")), len(get_team_players(match["code"], "B"))
    if a < 4 or b < 4:
        await update.message.reply_text(f"❌ Need minimum 4 players in each team. Team A: {a}, Team B: {b}."); return
    db.execute("UPDATE matches SET status='RUNNING',expires_at=NULL WHERE code=?", (match["code"],)); db.commit()
    await update.message.reply_text("✅ Both teams ready. Starting toss...")
    await start_toss(context, get_match(match["code"]))

async def add_team_player(update: Update, context: ContextTypes.DEFAULT_TYPE, team: str):
    match = active_match_in_chat(update.effective_chat.id)
    if not match or match["mode"] != "team" or match["status"] not in ("LOBBY", "RUNNING"):
        await update.message.reply_text("❌ No active Team Match."); return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("❌ Host only."); return
    target = update.message.reply_to_message.from_user if update.message.reply_to_message else None
    if target is None:
        await update.message.reply_text(f"Reply to a player's message with /add_{team.lower()} to add them."); return
    if db.execute("SELECT 1 FROM players WHERE match_code=? AND user_id=?", (match["code"],target.id)).fetchone():
        await update.message.reply_text("Player is already in this match."); return
    now=datetime.now(timezone.utc).isoformat()
    db.execute("INSERT INTO players(match_code,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",(match["code"],target.id,target.username,display_name(target),now))
    slot=db.execute("SELECT COALESCE(MAX(slot),0)+1 FROM match_team_players WHERE match_code=? AND team=?",(match["code"],team)).fetchone()[0]
    db.execute("INSERT INTO match_team_players(match_code,team,slot,user_id,full_name) VALUES(?,?,?,?,?)",(match["code"],team,slot,target.id,display_name(target)))
    db.commit()
    await update.message.reply_text(f"✅ {display_name(target)} added to Team {team} as Player {slot}.")

async def add_a_cmd(update, context): await add_team_player(update, context, "A")
async def add_b_cmd(update, context): await add_team_player(update, context, "B")

async def change_captain(update: Update, context: ContextTypes.DEFAULT_TYPE):
    match=active_match_in_chat(update.effective_chat.id)
    if not match or match["mode"] != "team": await update.message.reply_text("❌ No active Team Match."); return
    if not is_host(match,update.effective_user.id): await update.message.reply_text("❌ Host only."); return
    if not context.args or context.args[0].upper() not in ("A","B") or not update.message.reply_to_message:
        await update.message.reply_text("Reply to the player and use /change_captain A or /change_captain B."); return
    team=context.args[0].upper(); target=update.message.reply_to_message.from_user
    member=db.execute("SELECT 1 FROM match_team_players WHERE match_code=? AND team=? AND user_id=?",(match["code"],team,target.id)).fetchone()
    if not member: await update.message.reply_text(f"That player is not in Team {team}."); return
    db.execute("INSERT OR REPLACE INTO team_captains(match_code,team,user_id) VALUES(?,?,?)",(match["code"],team,target.id)); db.commit()
    await update.message.reply_text(f"👑 Team {team} captain changed to {display_name(target)}.")

async def teams_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    match = active_match_in_chat(update.effective_chat.id)
    if not match or match["mode"] != "team":
        await update.message.reply_text("❌ No active Team Match in this group.")
        return
    if match["status"] == "LOBBY":
        await update.message.reply_text(
            f"⏳ Waiting for {match['team_size'] * 2} players. Use /join to join the match."
        )
        return
    await update.message.reply_text(team_list_text(match))


async def select_team_player(update: Update, context: ContextTypes.DEFAULT_TYPE, role: str):
    match = active_match_in_chat(update.effective_chat.id)
    if not match or match["mode"] != "team" or match["status"] != "RUNNING":
        await update.message.reply_text("❌ No running Team Match in this group.")
        return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("❌ Only the match Host can select players.")
        return
    if len(context.args) != 1 or not context.args[0].isdigit():
        await update.message.reply_text(f"Usage: /{role} PLAYER_NUMBER")
        return
    innings = db.execute("SELECT * FROM innings_state WHERE match_code=?", (match["code"],)).fetchone()
    teams = db.execute("SELECT batting_team,bowling_team FROM team_selections WHERE match_code=?", (match["code"],)).fetchone()
    if not innings or not teams:
        await update.message.reply_text("❌ Team line-up or innings state is not ready.")
        return
    expected_phase = "WAIT_HOST_BATTER" if role == "bat" else "WAIT_HOST_BOWLER"
    if innings["phase"] != expected_phase:
        await update.message.reply_text("❌ Player selection is not currently requested. Batter selection is allowed after a wicket; bowler selection is allowed at the end of an over.")
        return
    team = teams["batting_team"] if role == "bat" else teams["bowling_team"]
    number = int(context.args[0])
    player = db.execute("SELECT * FROM match_team_players WHERE match_code=? AND team=? AND slot=?",
                        (match["code"], team, number)).fetchone()
    if not player:
        await update.message.reply_text(f"❌ Team {team} has no Player {number}. Check /teams.")
        return
    if role == "bat" and player["user_id"] == innings["bowling_id"]:
        await update.message.reply_text("❌ The active bowler cannot be selected as batter.")
        return
    if role == "bowl" and player["user_id"] == innings["batting_id"]:
        await update.message.reply_text("❌ The active batter cannot be selected as bowler.")
        return
    if role == "bat":
        db.execute("UPDATE team_selections SET batting_player_id=? WHERE match_code=?", (player["user_id"], match["code"]))
        db.execute("UPDATE innings_state SET batting_id=?,phase='BOWL_DELIVERY',updated_at=? WHERE match_code=?",
                   (player["user_id"], datetime.now(timezone.utc).isoformat(), match["code"]))
    else:
        db.execute("UPDATE team_selections SET bowling_player_id=? WHERE match_code=?", (player["user_id"], match["code"]))
        db.execute("UPDATE innings_state SET bowling_id=?,phase='BOWL_DELIVERY',updated_at=? WHERE match_code=?",
                   (player["user_id"], datetime.now(timezone.utc).isoformat(), match["code"]))
    db.commit()
    role_label = "BATTER" if role == "bat" else "BOWLER"
    await update.message.reply_text(f"✅ {role_label} SELECTED\nTeam {team} — Player {number}: {player['full_name']}")
    await ask_bowler(context, match["code"])


async def batter_cmd(update, context):
    await select_team_player(update, context, "bat")

async def bowler_cmd(update, context):
    await select_team_player(update, context, "bowl")

async def drs_cmd(update, context):
    """Two reviews per batting side per innings; failed reviews are consumed."""
    match = active_match_in_chat(update.effective_chat.id)
    if not match or match["status"] != "RUNNING":
        await update.message.reply_text("❌ No running match to review."); return
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (match["code"],)).fetchone()
    if not state:
        await update.message.reply_text("❌ Match state unavailable."); return
    last = db.execute("SELECT * FROM match_ball_history WHERE match_code=? ORDER BY id DESC LIMIT 1", (match["code"],)).fetchone()
    if not last or last["event"] != "WICKET" or last["wickets_after"] != state["wickets"]:
        await update.message.reply_text("❌ DRS is available only immediately after a wicket, before the next delivery."); return
    if update.effective_user.id != last["batting_id"] and not is_host(match, update.effective_user.id):
        await update.message.reply_text("❌ Only the dismissed batter or Host can request DRS."); return
    if db.execute("SELECT 1 FROM match_reviews WHERE ball_history_id=?", (last["id"],)).fetchone():
        await update.message.reply_text("ℹ️ This delivery has already been reviewed."); return

    batting_id = last["batting_id"]
    db.execute("INSERT OR IGNORE INTO match_review_balance(match_code,innings,batting_id,reviews_left) VALUES(?,?,?,2)",
               (match["code"], last["innings"], batting_id))
    balance = db.execute("SELECT reviews_left FROM match_review_balance WHERE match_code=? AND innings=? AND batting_id=?",
                         (match["code"], last["innings"], batting_id)).fetchone()
    if not balance or balance["reviews_left"] <= 0:
        await update.message.reply_text("❌ No DRS reviews remaining for this batting side in this innings."); return

    # The current game engine awards a wicket only when both chosen numbers match.
    # A review can overturn a future/legacy wicket record only if that evidence contradicts the wicket rule.
    overturned = last["batter_number"] != last["bowl_number"]
    decision = "OVERTURNED" if overturned else "UPHELD"
    db.execute("INSERT INTO match_reviews(match_code,ball_history_id,reviewed_by,decision,created_at) VALUES(?,?,?,?,?)",
               (match["code"], last["id"], update.effective_user.id, decision, datetime.now(timezone.utc).isoformat()))
    if overturned:
        # Successful reviews are retained; restore the dismissed batter and the pre-wicket score.
        db.execute("UPDATE innings_state SET wickets=?,runs=?,phase='BOWL_DELIVERY',updated_at=? WHERE match_code=?",
                   (last["wickets_before"], last["runs_before"], datetime.now(timezone.utc).isoformat(), match["code"]))
        db.execute("UPDATE match_ball_history SET event='DRS_OVERTURNED',wickets_after=wickets_before,runs_after=runs_before WHERE id=?", (last["id"],))
        db.commit()
        await update.message.reply_text(f"🟢 DRS SUCCESS — WICKET OVERTURNED. Review retained: {balance['reviews_left']}/2.")
    else:
        db.execute("UPDATE match_review_balance SET reviews_left=MAX(0,reviews_left-1) WHERE match_code=? AND innings=? AND batting_id=?",
                   (match["code"], last["innings"], batting_id))
        db.commit()
        left = max(0, balance["reviews_left"] - 1)
        await update.message.reply_text(f"🔴 DRS UNSUCCESSFUL — ORIGINAL WICKET STANDS. Reviews left: {left}/2.")

async def auction_start_cmd(update, context):
    t = current_tournament(context.args[0] if context.args else None)
    if not t or t["mode"] != "AUCTION" or not _tour_actor_ok(t, update.effective_user.id):
        await update.message.reply_text("❌ Tournament Owner/Committee permission required for an Auction tournament."); return
    if t["status"] not in ("REGISTRATION_CLOSED", "AUCTION"):
        await update.message.reply_text("❌ Close auction registration first with /tour_close CODE."); return
    teams = db.execute("SELECT * FROM tournament_teams WHERE tournament_code=? ORDER BY team_name", (t["code"],)).fetchall()
    players = db.execute("SELECT * FROM tournament_registrations WHERE tournament_code=? AND registration_type='AUCTION' ORDER BY registered_at", (t["code"],)).fetchall()
    if not teams or not players:
        await update.message.reply_text("❌ Create teams and register auction players first."); return
    db.execute("INSERT OR REPLACE INTO auction_state(tournament_code,status,current_player_id,current_bid,highest_team,highest_bidder,started_at) VALUES(?,'RUNNING',?,0,NULL,NULL,?)",
               (t["code"],players[0]["user_id"],datetime.now(timezone.utc).isoformat()))
    db.execute("UPDATE tournaments SET status='AUCTION' WHERE code=?", (t["code"],)); db.commit()
    await update.message.reply_text(f"🔨 AUCTION STARTED — {t['name']}\nCurrent player: {players[0]['display_name']}\nBase bid: 0\nTeams bid using /bid AMOUNT TEAM_NAME\nNext player: /auction_next")

async def bid_cmd(update, context):
    t = current_tournament(context.args[-1] if len(context.args) >= 2 else None)
    if not t:
        # Resolve tournament from the active auction if the user omitted its ID.
        row = db.execute("SELECT tournament_code FROM auction_state WHERE status='RUNNING' ORDER BY started_at DESC LIMIT 1").fetchone()
        t = current_tournament(row[0]) if row else None
    if not t or t["mode"] != "AUCTION":
        await update.message.reply_text("❌ No active auction."); return
    a = db.execute("SELECT * FROM auction_state WHERE tournament_code=?", (t["code"],)).fetchone()
    if not a or a["status"] != "RUNNING" or not a["current_player_id"]:
        await update.message.reply_text("❌ Auction is not running or no player is on the block."); return
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /bid AMOUNT TEAM_NAME"); return
    amount = int(context.args[0]); team = " ".join(context.args[1:]).strip()
    squad = db.execute("SELECT * FROM tournament_teams WHERE tournament_code=? AND lower(team_name)=lower(?)", (t["code"],team)).fetchone()
    if not squad:
        await update.message.reply_text("❌ Team not found."); return
    if amount < a["current_bid"] + a["bid_increment"]:
        await update.message.reply_text(f"❌ Minimum next bid is {a['current_bid'] + a['bid_increment']}."); return
    if amount > squad["purse"]:
        await update.message.reply_text("❌ Bid exceeds remaining team purse."); return
    db.execute("UPDATE auction_state SET current_bid=?,highest_team=?,highest_bidder=? WHERE tournament_code=?", (amount,team,update.effective_user.id,t["code"]))
    db.execute("INSERT INTO auction_bids(tournament_code,player_id,team_name,bidder_id,amount,created_at) VALUES(?,?,?,?,?,?)",
               (t["code"],a["current_player_id"],team,update.effective_user.id,amount,datetime.now(timezone.utc).isoformat()))
    db.commit()
    await update.message.reply_text(f"🔨 BID: {team} — {amount:,}\nPlayer: {a['current_player_id']}\nNext minimum: {amount+a['bid_increment']:,}")

async def auction_next_cmd(update, context):
    t = current_tournament(context.args[0] if context.args else None)
    if not t or t["mode"] != "AUCTION" or not _tour_actor_ok(t, update.effective_user.id):
        await update.message.reply_text("❌ Owner/Committee permission required."); return
    a = db.execute("SELECT * FROM auction_state WHERE tournament_code=?", (t["code"],)).fetchone()
    if not a or a["status"] != "RUNNING":
        await update.message.reply_text("❌ Auction is not running."); return
    if a["highest_team"]:
        player = db.execute("SELECT * FROM tournament_registrations WHERE tournament_code=? AND user_id=?", (t["code"],a["current_player_id"])).fetchone()
        team = db.execute("SELECT * FROM tournament_teams WHERE tournament_code=? AND team_name=?", (t["code"],a["highest_team"])).fetchone()
        if player and team and team["purse"] >= a["current_bid"]:
            db.execute("UPDATE tournament_registrations SET team_name=? WHERE tournament_code=? AND user_id=?", (a["highest_team"],t["code"],a["current_player_id"]))
            db.execute("UPDATE tournament_teams SET purse=purse-? WHERE tournament_code=? AND team_name=?", (a["current_bid"],t["code"],a["highest_team"]))
    remaining = db.execute("SELECT * FROM tournament_registrations WHERE tournament_code=? AND registration_type='AUCTION' AND team_name IS NULL ORDER BY registered_at", (t["code"],)).fetchall()
    if not remaining:
        db.execute("UPDATE auction_state SET status='COMPLETED',current_player_id=NULL WHERE tournament_code=?", (t["code"]))
        db.execute("UPDATE tournaments SET status='AUCTION_COMPLETED' WHERE code=?", (t["code"],)); db.commit()
        await update.message.reply_text("🏁 AUCTION COMPLETED — all registered players have been sold or remain unassigned."); return
    nxt = remaining[0]
    db.execute("UPDATE auction_state SET current_player_id=?,current_bid=0,highest_team=NULL,highest_bidder=NULL WHERE tournament_code=?", (nxt["user_id"],t["code"]))
    db.commit()
    await update.message.reply_text(f"🔨 NEXT PLAYER: {nxt['display_name']}\nUse /bid AMOUNT TEAM_NAME")

async def tour_generate_cmd(update, context):
    t = current_tournament(context.args[0] if context.args else None)
    if not t or not _tour_actor_ok(t, update.effective_user.id):
        await update.message.reply_text("❌ Tournament Owner/Committee permission required."); return
    if t["mode"] == "AUCTION":
        pending = db.execute("SELECT COUNT(*) FROM tournament_registrations WHERE tournament_code=? AND registration_type='AUCTION' AND team_name IS NULL", (t["code"],)).fetchone()[0]
        if pending: await update.message.reply_text("❌ Complete the auction before generating fixtures."); return
    teams = db.execute("SELECT team_name FROM tournament_teams WHERE tournament_code=? ORDER BY team_name", (t["code"],)).fetchall()
    names = [x[0] for x in teams]
    if len(names) < 2:
        await update.message.reply_text("❌ At least two teams are required."); return
    existing = db.execute("SELECT COUNT(*) FROM tournament_fixtures WHERE tournament_code=?", (t["code"],)).fetchone()[0]
    if existing:
        await update.message.reply_text("ℹ️ Fixtures already exist; they will not be duplicated."); return
    idx=1
    for i in range(len(names)):
        for j in range(i+1,len(names)):
            code=f"NT-{idx:02d}"; idx+=1
            db.execute("INSERT INTO tournament_fixtures(tournament_code,match_code,stage,group_name,team_a,team_b) VALUES(?,?, 'LEAGUE','A',?,?)", (t["code"],code,names[i],names[j]))
            for name in (names[i],names[j]):
                db.execute("INSERT OR IGNORE INTO tournament_points(tournament_code,group_name,team_name) VALUES(?,'A',?)", (t["code"],name))
    db.execute("UPDATE tournaments SET status='FIXTURES_READY' WHERE code=?", (t["code"],)); db.commit()
    rows=db.execute("SELECT match_code,team_a,team_b FROM tournament_fixtures WHERE tournament_code=? ORDER BY id", (t["code"],)).fetchall()
    await update.message.reply_text("🏆 LEAGUE FIXTURES\n"+"\n".join(f"{r['match_code']}: {r['team_a']} vs {r['team_b']}" for r in rows))

async def tour_result_cmd(update, context):
    args=context.args
    if len(args)==4:
        code,a_score,b_score,winner=args
        t=current_tournament()
    elif len(args)==3:
        code,a_score,b_score=args
        fixture_lookup=db.execute("SELECT tournament_code FROM tournament_fixtures WHERE match_code=?",(code,)).fetchone()
        t=current_tournament(fixture_lookup[0]) if fixture_lookup else None
        if a_score.isdigit() and b_score.isdigit():
            winner="TIE" if int(a_score)==int(b_score) else ("A" if int(a_score)>int(b_score) else "B")
        else:
            winner=""
    else:
        await update.message.reply_text("Usage: /tour_result MATCH_CODE RUNS_A RUNS_B [A|B|TIE]"); return
    if not t or not _tour_actor_ok(t,update.effective_user.id):
        await update.message.reply_text("❌ Owner/Committee permission required."); return
    if not a_score.isdigit() or not b_score.isdigit():
        await update.message.reply_text("Scores must be numbers."); return
    fixture=db.execute("SELECT * FROM tournament_fixtures WHERE tournament_code=? AND match_code=?",(t['code'],code)).fetchone()
    if not fixture or fixture['status']=='COMPLETED':
        await update.message.reply_text("❌ Fixture not found or already completed."); return
    if winner not in ('A','B','TIE'): await update.message.reply_text("Winner must be A, B or TIE."); return
    sa,sb=int(a_score),int(b_score); winning=fixture['team_a'] if winner=='A' else fixture['team_b'] if winner=='B' else None
    for team,scored,conceded in ((fixture['team_a'],sa,sb),(fixture['team_b'],sb,sa)):
        p=db.execute("SELECT * FROM tournament_points WHERE tournament_code=? AND group_name=? AND team_name=?",(t['code'],fixture['group_name'] or 'A',team)).fetchone()
        points=2 if winning==team else 1 if winner=='TIE' else 0
        db.execute("UPDATE tournament_points SET played=played+1,won=won+?,tied=tied+?,lost=lost+?,points=points+?,runs_for=runs_for+?,runs_against=runs_against+? WHERE tournament_code=? AND group_name=? AND team_name=?",
                   (1 if winning==team else 0,1 if winner=='TIE' else 0,1 if winning and winning!=team else 0,points,scored,conceded,t['code'],fixture['group_name'] or 'A',team))
    db.execute("UPDATE tournament_fixtures SET status='COMPLETED',winner=?,score_a=?,score_b=?,played_at=? WHERE id=?",(winning,sa,sb,datetime.now(timezone.utc).isoformat(),fixture['id']))
    db.commit()
    await update.message.reply_text(f"✅ Result saved: {fixture['team_a']} {sa} — {sb} {fixture['team_b']}\nPoints table updated.")

async def tour_table_cmd(update, context):
    t=current_tournament(context.args[0] if context.args else None)
    if not t: await update.message.reply_text("❌ Tournament not found."); return
    rows=db.execute("SELECT * FROM tournament_points WHERE tournament_code=? ORDER BY points DESC, team_name ASC",(t['code'],)).fetchall()
    if not rows: await update.message.reply_text("No points table yet. Generate fixtures first."); return
    await update.message.reply_text("🏆 POINTS TABLE\n"+"\n".join(f"{i}. {r['team_name']} — P {r['played']} | W {r['won']} | L {r['lost']} | Pts {r['points']}" for i,r in enumerate(rows,1)))



# ---------------- TOURNAMENT MODE + REGISTRATION ----------------
# Tournament records are independent of Telegram group IDs, so one tournament
# can be managed from multiple groups. Auction and Normal registration paths
# are intentionally separated.
def init_tournament_db():
    db.executescript("""
    CREATE TABLE IF NOT EXISTS tournaments (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      code TEXT UNIQUE NOT NULL,
      name TEXT NOT NULL,
      mode TEXT NOT NULL CHECK(mode IN ('NORMAL','AUCTION')),
      owner_id INTEGER NOT NULL,
      owner_name TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'REGISTRATION',
      created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS tournament_committee (
      tournament_code TEXT NOT NULL, user_id INTEGER NOT NULL,
      display_name TEXT NOT NULL,
      PRIMARY KEY(tournament_code,user_id)
    );
    CREATE TABLE IF NOT EXISTS tournament_teams (
      tournament_code TEXT NOT NULL, team_name TEXT NOT NULL,
      captain_id INTEGER, captain_name TEXT,
      purse INTEGER NOT NULL DEFAULT 10000000,
      PRIMARY KEY(tournament_code,team_name)
    );
    CREATE TABLE IF NOT EXISTS tournament_registrations (
      tournament_code TEXT NOT NULL, user_id INTEGER NOT NULL,
      display_name TEXT NOT NULL, username TEXT,
      team_name TEXT, registration_type TEXT NOT NULL,
      registered_at TEXT NOT NULL,
      PRIMARY KEY(tournament_code,user_id)
    );
    CREATE TABLE IF NOT EXISTS tournament_groups (
      tournament_code TEXT NOT NULL,
      chat_id INTEGER NOT NULL UNIQUE,
      chat_title TEXT NOT NULL,
      linked_by INTEGER NOT NULL,
      linked_at TEXT NOT NULL,
      PRIMARY KEY(tournament_code, chat_id),
      FOREIGN KEY(tournament_code) REFERENCES tournaments(code)
    );
    CREATE TABLE IF NOT EXISTS auction_state (
      tournament_code TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'IDLE',
      current_player_id INTEGER, current_bid INTEGER NOT NULL DEFAULT 0,
      highest_team TEXT, highest_bidder INTEGER, bid_increment INTEGER NOT NULL DEFAULT 10000,
      started_at TEXT
    );
    CREATE TABLE IF NOT EXISTS auction_bids (
      id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_code TEXT NOT NULL,
      player_id INTEGER NOT NULL, team_name TEXT NOT NULL, bidder_id INTEGER NOT NULL,
      amount INTEGER NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS tournament_fixtures (
      id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_code TEXT NOT NULL,
      match_code TEXT NOT NULL, stage TEXT NOT NULL, group_name TEXT,
      team_a TEXT NOT NULL, team_b TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'SCHEDULED',
      winner TEXT, score_a INTEGER, score_b INTEGER, played_at TEXT,
      UNIQUE(tournament_code,match_code)
    );
    CREATE TABLE IF NOT EXISTS tournament_points (
      tournament_code TEXT NOT NULL, group_name TEXT NOT NULL, team_name TEXT NOT NULL,
      played INTEGER NOT NULL DEFAULT 0, won INTEGER NOT NULL DEFAULT 0,
      tied INTEGER NOT NULL DEFAULT 0, no_result INTEGER NOT NULL DEFAULT 0,
      lost INTEGER NOT NULL DEFAULT 0, points INTEGER NOT NULL DEFAULT 0,
      runs_for INTEGER NOT NULL DEFAULT 0, balls_for INTEGER NOT NULL DEFAULT 0,
      runs_against INTEGER NOT NULL DEFAULT 0, balls_against INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY(tournament_code,group_name,team_name)
    );
    CREATE TABLE IF NOT EXISTS match_ball_history (
      id INTEGER PRIMARY KEY AUTOINCREMENT, match_code TEXT NOT NULL,
      innings INTEGER NOT NULL, over_no INTEGER NOT NULL, ball_no INTEGER NOT NULL,
      batting_id INTEGER NOT NULL, bowling_id INTEGER NOT NULL,
      batter_number INTEGER NOT NULL, bowl_number INTEGER NOT NULL,
      runs_before INTEGER NOT NULL, wickets_before INTEGER NOT NULL,
      runs_after INTEGER NOT NULL, wickets_after INTEGER NOT NULL,
      event TEXT NOT NULL, created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS match_reviews (
      id INTEGER PRIMARY KEY AUTOINCREMENT, match_code TEXT NOT NULL,
      ball_history_id INTEGER NOT NULL, reviewed_by INTEGER NOT NULL,
      decision TEXT NOT NULL, created_at TEXT NOT NULL
    );
    """)
    db.commit()


def current_tournament(code=None):
    if code:
        return db.execute("SELECT * FROM tournaments WHERE upper(code)=upper(?)", (code,)).fetchone()
    return db.execute("SELECT * FROM tournaments WHERE status='REGISTRATION' ORDER BY id DESC LIMIT 1").fetchone()


def tournament_admin(t, user_id):
    if not t:
        return False
    if t['owner_id'] == user_id:
        return True
    return db.execute("SELECT 1 FROM tournament_committee WHERE tournament_code=? AND user_id=?",
                      (t['code'], user_id)).fetchone() is not None


async def tour_link_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Link this Telegram group to a tournament shared across groups."""
    chat = update.effective_chat
    user = update.effective_user
    if chat.type not in ("group", "supergroup"):
        await update.message.reply_text("❌ /tour_link must be used inside the Telegram group you want to link.")
        return
    if len(context.args) != 1:
        await update.message.reply_text("Usage: /tour_link TOURNAMENT_ID\nExample: /tour_link NT98322")
        return
    code = context.args[0].strip().upper()
    t = current_tournament(code)
    if not t:
        await update.message.reply_text(f"❌ Tournament ID {code} not found. Check the ID and try again.")
        return
    if not tournament_admin(t, user.id):
        await update.message.reply_text("❌ Only this Tournament's Host or Committee can link a group.")
        return
    existing = db.execute("SELECT tournament_code, chat_title FROM tournament_groups WHERE chat_id=?", (chat.id,)).fetchone()
    if existing and existing["tournament_code"] != t["code"]:
        await update.message.reply_text(
            f"❌ This group is already linked to Tournament {existing['tournament_code']} ({existing['chat_title']}).\n"
            "Unlink it from that tournament before linking another one."
        )
        return
    title = chat.title or str(chat.id)
    db.execute(
        "INSERT INTO tournament_groups(tournament_code,chat_id,chat_title,linked_by,linked_at) VALUES(?,?,?,?,?) "
        "ON CONFLICT(tournament_code,chat_id) DO UPDATE SET chat_title=excluded.chat_title, linked_by=excluded.linked_by, linked_at=excluded.linked_at",
        (t["code"], chat.id, title, user.id, datetime.now(timezone.utc).isoformat())
    )
    db.commit()
    count = db.execute("SELECT COUNT(*) FROM tournament_groups WHERE tournament_code=?", (t["code"],)).fetchone()[0]
    await update.message.reply_text(
        f"✅ GROUP LINKED TO NT ARENA\n━━━━━━━━━━━━━━━━━━\n"
        f"Tournament: {t['name']}\nID: {t['code']}\nGroup: {title}\n"
        f"Linked groups: {count}\n\nAll linked groups will use this shared tournament record."
    )


async def tour_groups_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) != 1:
        await update.message.reply_text("Usage: /tour_groups TOURNAMENT_ID")
        return
    t = current_tournament(context.args[0])
    if not t:
        await update.message.reply_text("❌ Tournament not found.")
        return
    if not tournament_admin(t, update.effective_user.id):
        await update.message.reply_text("❌ Tournament Host/Committee permission required.")
        return
    rows = db.execute("SELECT chat_title,chat_id FROM tournament_groups WHERE tournament_code=? ORDER BY chat_title", (t["code"],)).fetchall()
    if not rows:
        await update.message.reply_text(f"No groups linked to {t['code']} yet.")
        return
    lines = [f"🔗 LINKED GROUPS — {t['code']}"]
    lines.extend(f"{i}. {r['chat_title']} ({r['chat_id']})" for i, r in enumerate(rows, 1))
    await update.message.reply_text("\n".join(lines))


async def new_tournament_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.message.reply_text(
            "Usage: /newtournament NAME normal|auction\n"
            "Example: /newtournament NT_CUP auction\n"
            "The creator becomes Tournament Host."
        )
        return
    mode = context.args[-1].upper()
    name = " ".join(context.args[:-1]).strip()
    if mode not in ('NORMAL', 'AUCTION') or not name:
        await update.message.reply_text("Choose either NORMAL or AUCTION as the tournament type.")
        return
    code = f"NT{random.randint(10000,99999)}"
    while db.execute("SELECT 1 FROM tournaments WHERE code=?", (code,)).fetchone():
        code = f"NT{random.randint(10000,99999)}"
    db.execute("INSERT INTO tournaments(code,name,mode,owner_id,owner_name,created_at) VALUES(?,?,?,?,?,?)",
               (code, name, mode, update.effective_user.id, display_name(update.effective_user), datetime.now(timezone.utc).isoformat()))
    db.commit()
    await update.message.reply_text(
        f"🏆 NT ARENA TOURNAMENT CREATED\n━━━━━━━━━━━━━━━━━━\n"
        f"Name: {name}\nID: {code}\nType: {mode} TOURNAMENT\n"
        f"Host: {display_name(update.effective_user)}\n\n"
        + ("Players: use /reg_auction to enter the auction registration list.\n"
           "Teams are formed through the auction process."
           if mode == 'AUCTION' else
           "Create teams with /tour_team TEAM_NAME.\n"
           "Host/Committee add players by replying to a player's message and using /tour_add TEAM_NAME.\n"
           "No auction registration is used in this mode.")
    )


async def reg_auction_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = current_tournament(context.args[0] if context.args else None)
    if not t:
        await update.message.reply_text("❌ No open tournament found. Give its ID after /reg_auction if needed.")
        return
    if t['mode'] != 'AUCTION':
        await update.message.reply_text("❌ /reg_auction is only available in an AUCTION tournament. This tournament is NORMAL.")
        return
    if t['status'] != 'REGISTRATION':
        await update.message.reply_text("❌ Auction registration is closed.")
        return
    u = update.effective_user
    try:
        db.execute("INSERT INTO tournament_registrations(tournament_code,user_id,display_name,username,registration_type,registered_at) VALUES(?,?,?,?,?,?)",
                   (t['code'], u.id, display_name(u), u.username, 'AUCTION', datetime.now(timezone.utc).isoformat()))
        db.commit()
    except sqlite3.IntegrityError:
        await update.message.reply_text("ℹ️ You are already registered for this auction.")
        return
    await update.message.reply_text(f"✅ Auction registration complete.\nTournament: {t['name']}\nID: {t['code']}\nPlayer: {display_name(u)}")


async def tour_team_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = current_tournament(context.args[0] if len(context.args) > 1 else None)
    if not t:
        await update.message.reply_text("Use /tour_team TEAM_NAME [TOURNAMENT_ID] inside an open tournament.")
        return
    if not tournament_admin(t, update.effective_user.id):
        await update.message.reply_text("❌ Only Tournament Host/Committee can create teams.")
        return
    team = " ".join(context.args[:-1] if len(context.args)>1 else context.args).strip()
    if not team:
        await update.message.reply_text("Usage: /tour_team TEAM_NAME [TOURNAMENT_ID]")
        return
    db.execute("INSERT OR IGNORE INTO tournament_teams(tournament_code,team_name) VALUES(?,?)", (t['code'], team))
    db.commit()
    await update.message.reply_text(f"✅ Auction/Team roster **{team}** is ready in {t['name']}.", parse_mode='Markdown')


async def tour_add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = current_tournament()
    if not t:
        await update.message.reply_text("❌ No open tournament.")
        return
    if t['mode'] != 'NORMAL':
        await update.message.reply_text("❌ /tour_add is for Normal tournaments. Auction players must use /reg_auction.")
        return
    if not tournament_admin(t, update.effective_user.id):
        await update.message.reply_text("❌ Only Tournament Host/Committee can register players.")
        return
    if not update.message.reply_to_message or len(context.args) != 1:
        await update.message.reply_text("Reply to a player's message: /tour_add TEAM_NAME")
        return
    team = context.args[0]
    if not db.execute("SELECT 1 FROM tournament_teams WHERE tournament_code=? AND lower(team_name)=lower(?)", (t['code'], team)).fetchone():
        await update.message.reply_text("❌ Team not found. Create it first with /tour_team TEAM_NAME.")
        return
    u = update.message.reply_to_message.from_user
    try:
        db.execute("INSERT INTO tournament_registrations(tournament_code,user_id,display_name,username,team_name,registration_type,registered_at) VALUES(?,?,?,?,?,'NORMAL',?)",
                   (t['code'],u.id,display_name(u),u.username,team,datetime.now(timezone.utc).isoformat()))
        db.commit()
    except sqlite3.IntegrityError:
        await update.message.reply_text("❌ This player is already registered in this tournament.")
        return
    await update.message.reply_text(f"✅ {display_name(u)} registered for Team {team}.")


async def tour_committee_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = current_tournament()
    if not t or t['owner_id'] != update.effective_user.id:
        await update.message.reply_text("❌ Only the Tournament Host can manage Committee Members.")
        return
    if not update.message.reply_to_message:
        await update.message.reply_text("Reply to a user's message with /tour_committee to add them.")
        return
    u = update.message.reply_to_message.from_user
    db.execute("INSERT OR IGNORE INTO tournament_committee(tournament_code,user_id,display_name) VALUES(?,?,?)",
               (t['code'],u.id,display_name(u)))
    db.commit()
    await update.message.reply_text(f"✅ {display_name(u)} added to Tournament Committee.")


async def tour_info_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = current_tournament(context.args[0] if context.args else None)
    if not t:
        await update.message.reply_text("❌ Tournament not found.")
        return
    regs = db.execute("SELECT * FROM tournament_registrations WHERE tournament_code=? ORDER BY registered_at", (t['code'],)).fetchall()
    teams = db.execute("SELECT * FROM tournament_teams WHERE tournament_code=? ORDER BY team_name", (t['code'],)).fetchall()
    lines = [f"🏆 {t['name']}", f"ID: {t['code']}", f"Type: {t['mode']}", f"Status: {t['status']}", f"Registered players: {len(regs)}"]
    if t['mode']=='NORMAL':
        lines.append("Teams: " + (", ".join(x['team_name'] for x in teams) if teams else "Not created"))
        for team in teams:
            names=[r['display_name'] for r in regs if r['team_name']==team['team_name']]
            lines.append(f"\n{team['team_name']}: " + (", ".join(names) if names else "No players"))
    else:
        lines.append("\nAuction registration:")
        lines.extend(f"{i}. {r['display_name']}" for i,r in enumerate(regs,1))
    await update.message.reply_text("\n".join(lines))


async def tour_close_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t = current_tournament(context.args[0] if context.args else None)
    if not t or not tournament_admin(t, update.effective_user.id):
        await update.message.reply_text("❌ Tournament Host/Committee permission required.")
        return
    db.execute("UPDATE tournaments SET status='REGISTRATION_CLOSED' WHERE code=?", (t['code'],))
    db.commit()
    await update.message.reply_text(f"🔒 Registration closed for {t['name']} ({t['code']}).")



# ---------------- TEAM MATCH / DRS / AUCTION / TOURNAMENT ENGINE EXTENSIONS ----------------

def _tour_actor_ok(t, uid):
    return bool(t and (t["owner_id"] == uid or tournament_admin(t, uid)))

async def batter_cmd(update, context):
    await select_team_player(update, context, "bat")

async def bowler_cmd(update, context):
    await select_team_player(update, context, "bowl")

async def drs_cmd(update, context):
    """Review the latest wicket using the recorded ball evidence; only the batting side may review."""
    match = active_match_in_chat(update.effective_chat.id)
    if not match or match["status"] != "RUNNING":
        await update.message.reply_text("❌ No running match to review."); return
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (match["code"],)).fetchone()
    if not state:
        await update.message.reply_text("❌ Match state unavailable."); return
    last = db.execute("SELECT * FROM match_ball_history WHERE match_code=? ORDER BY id DESC LIMIT 1", (match["code"],)).fetchone()
    if not last or last["event"] != "WICKET" or last["wickets_after"] != state["wickets"]:
        await update.message.reply_text("❌ DRS is available only immediately after a wicket, before the next delivery."); return
    if update.effective_user.id != last["batting_id"] and not is_host(match, update.effective_user.id):
        await update.message.reply_text("❌ Only the dismissed batter or Host can request DRS."); return
    already = db.execute("SELECT 1 FROM match_reviews WHERE ball_history_id=?", (last["id"],)).fetchone()
    if already:
        await update.message.reply_text("ℹ️ This delivery has already been reviewed."); return
    # The game engine's wicket rule is exact number equality. Recorded values are the review evidence.
    overturned = last["batter_number"] != last["bowl_number"]
    decision = "OVERTURNED" if overturned else "UPHELD"
    db.execute("INSERT INTO match_reviews(match_code,ball_history_id,reviewed_by,decision,created_at) VALUES(?,?,?,?,?)",
               (match["code"],last["id"],update.effective_user.id,decision,datetime.now(timezone.utc).isoformat()))
    if overturned:
        db.execute("UPDATE innings_state SET wickets=?,runs=?,phase='BOWL_DELIVERY' WHERE match_code=?",
                   (last["wickets_before"],last["runs_after"],match["code"]))
        db.execute("UPDATE match_ball_history SET event='DRS_OVERTURNED' WHERE id=?", (last["id"],))
        db.commit()
        await update.message.reply_text("🟢 DRS SUCCESS — WICKET OVERTURNED. Batter continues.")
    else:
        db.commit()
        await update.message.reply_text("🔴 DRS UNSUCCESSFUL — ORIGINAL WICKET STANDS.")

async def auction_start_cmd(update, context):
    t = current_tournament(context.args[0] if context.args else None)
    if not t or t["mode"] != "AUCTION" or not _tour_actor_ok(t, update.effective_user.id):
        await update.message.reply_text("❌ Tournament Owner/Committee permission required for an Auction tournament."); return
    if t["status"] not in ("REGISTRATION_CLOSED", "AUCTION"):
        await update.message.reply_text("❌ Close auction registration first with /tour_close CODE."); return
    teams = db.execute("SELECT * FROM tournament_teams WHERE tournament_code=? ORDER BY team_name", (t["code"],)).fetchall()
    players = db.execute("SELECT * FROM tournament_registrations WHERE tournament_code=? AND registration_type='AUCTION' ORDER BY registered_at", (t["code"],)).fetchall()
    if not teams or not players:
        await update.message.reply_text("❌ Create teams and register auction players first."); return
    db.execute("INSERT OR REPLACE INTO auction_state(tournament_code,status,current_player_id,current_bid,highest_team,highest_bidder,started_at) VALUES(?,'RUNNING',?,0,NULL,NULL,?)",
               (t["code"],players[0]["user_id"],datetime.now(timezone.utc).isoformat()))
    db.execute("UPDATE tournaments SET status='AUCTION' WHERE code=?", (t["code"],)); db.commit()
    await update.message.reply_text(f"🔨 AUCTION STARTED — {t['name']}\nCurrent player: {players[0]['display_name']}\nBase bid: 0\nTeams bid using /bid AMOUNT TEAM_NAME\nNext player: /auction_next")

async def bid_cmd(update, context):
    t = current_tournament(context.args[-1] if len(context.args) >= 2 else None)
    if not t:
        # Resolve tournament from the active auction if the user omitted its ID.
        row = db.execute("SELECT tournament_code FROM auction_state WHERE status='RUNNING' ORDER BY started_at DESC LIMIT 1").fetchone()
        t = current_tournament(row[0]) if row else None
    if not t or t["mode"] != "AUCTION":
        await update.message.reply_text("❌ No active auction."); return
    a = db.execute("SELECT * FROM auction_state WHERE tournament_code=?", (t["code"],)).fetchone()
    if not a or a["status"] != "RUNNING" or not a["current_player_id"]:
        await update.message.reply_text("❌ Auction is not running or no player is on the block."); return
    if len(context.args) < 2 or not context.args[0].isdigit():
        await update.message.reply_text("Usage: /bid AMOUNT TEAM_NAME"); return
    amount = int(context.args[0]); team = " ".join(context.args[1:]).strip()
    squad = db.execute("SELECT * FROM tournament_teams WHERE tournament_code=? AND lower(team_name)=lower(?)", (t["code"],team)).fetchone()
    if not squad:
        await update.message.reply_text("❌ Team not found."); return
    if amount < a["current_bid"] + a["bid_increment"]:
        await update.message.reply_text(f"❌ Minimum next bid is {a['current_bid'] + a['bid_increment']}."); return
    if amount > squad["purse"]:
        await update.message.reply_text("❌ Bid exceeds remaining team purse."); return
    db.execute("UPDATE auction_state SET current_bid=?,highest_team=?,highest_bidder=? WHERE tournament_code=?", (amount,team,update.effective_user.id,t["code"]))
    db.execute("INSERT INTO auction_bids(tournament_code,player_id,team_name,bidder_id,amount,created_at) VALUES(?,?,?,?,?,?)",
               (t["code"],a["current_player_id"],team,update.effective_user.id,amount,datetime.now(timezone.utc).isoformat()))
    db.commit()
    await update.message.reply_text(f"🔨 BID: {team} — {amount:,}\nPlayer: {a['current_player_id']}\nNext minimum: {amount+a['bid_increment']:,}")

async def auction_next_cmd(update, context):
    t = current_tournament(context.args[0] if context.args else None)
    if not t or t["mode"] != "AUCTION" or not _tour_actor_ok(t, update.effective_user.id):
        await update.message.reply_text("❌ Owner/Committee permission required."); return
    a = db.execute("SELECT * FROM auction_state WHERE tournament_code=?", (t["code"],)).fetchone()
    if not a or a["status"] != "RUNNING":
        await update.message.reply_text("❌ Auction is not running."); return
    if a["highest_team"]:
        player = db.execute("SELECT * FROM tournament_registrations WHERE tournament_code=? AND user_id=?", (t["code"],a["current_player_id"])).fetchone()
        team = db.execute("SELECT * FROM tournament_teams WHERE tournament_code=? AND team_name=?", (t["code"],a["highest_team"])).fetchone()
        if player and team and team["purse"] >= a["current_bid"]:
            db.execute("UPDATE tournament_registrations SET team_name=? WHERE tournament_code=? AND user_id=?", (a["highest_team"],t["code"],a["current_player_id"]))
            db.execute("UPDATE tournament_teams SET purse=purse-? WHERE tournament_code=? AND team_name=?", (a["current_bid"],t["code"],a["highest_team"]))
    remaining = db.execute("SELECT * FROM tournament_registrations WHERE tournament_code=? AND registration_type='AUCTION' AND team_name IS NULL ORDER BY registered_at", (t["code"],)).fetchall()
    if not remaining:
        db.execute("UPDATE auction_state SET status='COMPLETED',current_player_id=NULL WHERE tournament_code=?", (t["code"]))
        db.execute("UPDATE tournaments SET status='AUCTION_COMPLETED' WHERE code=?", (t["code"],)); db.commit()
        await update.message.reply_text("🏁 AUCTION COMPLETED — all registered players have been sold or remain unassigned."); return
    nxt = remaining[0]
    db.execute("UPDATE auction_state SET current_player_id=?,current_bid=0,highest_team=NULL,highest_bidder=NULL WHERE tournament_code=?", (nxt["user_id"],t["code"]))
    db.commit()
    await update.message.reply_text(f"🔨 NEXT PLAYER: {nxt['display_name']}\nUse /bid AMOUNT TEAM_NAME")

async def tour_generate_cmd(update, context):
    t = current_tournament(context.args[0] if context.args else None)
    if not t or not _tour_actor_ok(t, update.effective_user.id):
        await update.message.reply_text("❌ Tournament Owner/Committee permission required."); return
    if t["mode"] == "AUCTION":
        pending = db.execute("SELECT COUNT(*) FROM tournament_registrations WHERE tournament_code=? AND registration_type='AUCTION' AND team_name IS NULL", (t["code"],)).fetchone()[0]
        if pending: await update.message.reply_text("❌ Complete the auction before generating fixtures."); return
    teams = db.execute("SELECT team_name FROM tournament_teams WHERE tournament_code=? ORDER BY team_name", (t["code"],)).fetchall()
    names = [x[0] for x in teams]
    if len(names) < 2:
        await update.message.reply_text("❌ At least two teams are required."); return
    existing = db.execute("SELECT COUNT(*) FROM tournament_fixtures WHERE tournament_code=?", (t["code"],)).fetchone()[0]
    if existing:
        await update.message.reply_text("ℹ️ Fixtures already exist; they will not be duplicated."); return
    idx=1
    for i in range(len(names)):
        for j in range(i+1,len(names)):
            code=f"NT-{idx:02d}"; idx+=1
            db.execute("INSERT INTO tournament_fixtures(tournament_code,match_code,stage,group_name,team_a,team_b) VALUES(?,?, 'LEAGUE','A',?,?)", (t["code"],code,names[i],names[j]))
            for name in (names[i],names[j]):
                db.execute("INSERT OR IGNORE INTO tournament_points(tournament_code,group_name,team_name) VALUES(?,'A',?)", (t["code"],name))
    db.execute("UPDATE tournaments SET status='FIXTURES_READY' WHERE code=?", (t["code"],)); db.commit()
    rows=db.execute("SELECT match_code,team_a,team_b FROM tournament_fixtures WHERE tournament_code=? ORDER BY id", (t["code"],)).fetchall()
    await update.message.reply_text("🏆 LEAGUE FIXTURES\n"+"\n".join(f"{r['match_code']}: {r['team_a']} vs {r['team_b']}" for r in rows))

async def tour_result_cmd(update, context):
    args=context.args
    if len(args)==4:
        code,a_score,b_score,winner=args
        t=current_tournament()
    elif len(args)==3:
        code,a_score,b_score=args
        fixture_lookup=db.execute("SELECT tournament_code FROM tournament_fixtures WHERE match_code=?",(code,)).fetchone()
        t=current_tournament(fixture_lookup[0]) if fixture_lookup else None
        if a_score.isdigit() and b_score.isdigit():
            winner="TIE" if int(a_score)==int(b_score) else ("A" if int(a_score)>int(b_score) else "B")
        else:
            winner=""
    else:
        await update.message.reply_text("Usage: /tour_result MATCH_CODE RUNS_A RUNS_B [A|B|TIE]"); return
    if not t or not _tour_actor_ok(t,update.effective_user.id):
        await update.message.reply_text("❌ Owner/Committee permission required."); return
    if not a_score.isdigit() or not b_score.isdigit():
        await update.message.reply_text("Scores must be numbers."); return
    fixture=db.execute("SELECT * FROM tournament_fixtures WHERE tournament_code=? AND match_code=?",(t['code'],code)).fetchone()
    if not fixture or fixture['status']=='COMPLETED':
        await update.message.reply_text("❌ Fixture not found or already completed."); return
    if winner not in ('A','B','TIE'): await update.message.reply_text("Winner must be A, B or TIE."); return
    sa,sb=int(a_score),int(b_score); winning=fixture['team_a'] if winner=='A' else fixture['team_b'] if winner=='B' else None
    for team,scored,conceded in ((fixture['team_a'],sa,sb),(fixture['team_b'],sb,sa)):
        p=db.execute("SELECT * FROM tournament_points WHERE tournament_code=? AND group_name=? AND team_name=?",(t['code'],fixture['group_name'] or 'A',team)).fetchone()
        points=2 if winning==team else 1 if winner=='TIE' else 0
        db.execute("UPDATE tournament_points SET played=played+1,won=won+?,tied=tied+?,lost=lost+?,points=points+?,runs_for=runs_for+?,runs_against=runs_against+? WHERE tournament_code=? AND group_name=? AND team_name=?",
                   (1 if winning==team else 0,1 if winner=='TIE' else 0,1 if winning and winning!=team else 0,points,scored,conceded,t['code'],fixture['group_name'] or 'A',team))
    db.execute("UPDATE tournament_fixtures SET status='COMPLETED',winner=?,score_a=?,score_b=?,played_at=? WHERE id=?",(winning,sa,sb,datetime.now(timezone.utc).isoformat(),fixture['id']))
    db.commit()
    await update.message.reply_text(f"✅ Result saved: {fixture['team_a']} {sa} — {sb} {fixture['team_b']}\nPoints table updated.")

async def tour_table_cmd(update, context):
    t=current_tournament(context.args[0] if context.args else None)
    if not t: await update.message.reply_text("❌ Tournament not found."); return
    rows=db.execute("SELECT * FROM tournament_points WHERE tournament_code=? ORDER BY points DESC, team_name ASC",(t['code'],)).fetchall()
    if not rows: await update.message.reply_text("No points table yet. Generate fixtures first."); return
    await update.message.reply_text("🏆 POINTS TABLE\n"+"\n".join(f"{i}. {r['team_name']} — P {r['played']} | W {r['won']} | L {r['lost']} | Pts {r['points']}" for i,r in enumerate(rows,1)))






# ---------------- ACTION GIF MANAGEMENT ----------------
GIF_ACTIONS = {"tease", "dot_streak", "hat_trick", "six", "four", "helicopter", "pull", "lofted", "upper_cut", "switch_hit", "sweep_backward_square", "cover_drive", "square_cut", "late_cut", "flick", "sweep", "dot", "wicket", "wide", "victory", "fast_wicket", "yorker_wicket", "bouncer_wicket", "swing_wicket", "spin_wicket", "slower_wicket"}

async def setgif_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    msg = update.effective_message
    if not user or not admin_has_permission(user.id, "gif_manage"):
        await msg.reply_text("❌ GIF management permission required.")
        return
    if not context.args or context.args[0].lower() not in GIF_ACTIONS:
        await msg.reply_text("Usage: Reply to a GIF/video with /setgif tease\nActions: tease, dot_streak, hat_trick, six, four, helicopter, pull, lofted, upper_cut, switch_hit, sweep_backward_square, cover_drive, square_cut, late_cut, flick, sweep, dot, wicket, wide, victory, fast_wicket, yorker_wicket, bouncer_wicket, swing_wicket, spin_wicket, slower_wicket")
        return
    action = context.args[0].lower()
    source = msg.reply_to_message
    if not source:
        await msg.reply_text("Reply directly to a GIF or video with /setgif ACTION.")
        return
    media_type, file_id = None, None
    if source.animation:
        media_type, file_id = "animation", source.animation.file_id
    elif source.video:
        media_type, file_id = "video", source.video.file_id
    elif source.document and (source.document.mime_type or "").startswith("video/"):
        media_type, file_id = "video", source.document.file_id
    if not file_id:
        await msg.reply_text("❌ Reply to a Telegram GIF/animation or video file.")
        return
    db.execute("INSERT INTO action_gifs(action,file_id,added_by,added_at,media_type) VALUES(?,?,?,?,?)",
               (action, file_id, user.id, datetime.now(timezone.utc).isoformat(), media_type))
    db.commit()
    log_admin_action(user.id, None, "SET_GIF", action)
    await msg.reply_text(f"✅ {action.upper()} GIF saved.")

async def giflist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_has_permission(update.effective_user.id, "gif_manage"):
        await update.effective_message.reply_text("❌ GIF management permission required."); return
    rows = db.execute("SELECT action,COUNT(*) AS total FROM action_gifs GROUP BY action ORDER BY action").fetchall()
    await update.effective_message.reply_text("🎞️ NT ARENA • GIF LIST\n\n" + ("\n".join(f"{r['action']} : {r['total']}" for r in rows) if rows else "No GIFs saved."))

async def removegif_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_has_permission(update.effective_user.id, "gif_manage"):
        await update.effective_message.reply_text("❌ GIF management permission required."); return
    if not context.args or context.args[0].lower() not in GIF_ACTIONS:
        await update.effective_message.reply_text("Usage: /removegif ACTION"); return
    action=context.args[0].lower()
    cur=db.execute("DELETE FROM action_gifs WHERE id=(SELECT id FROM action_gifs WHERE action=? ORDER BY id DESC LIMIT 1)",(action,))
    db.commit()
    await update.effective_message.reply_text("✅ Latest " + action + " GIF removed." if cur.rowcount else "No GIF found for that action.")

async def cleargif_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_has_permission(update.effective_user.id, "gif_manage"):
        await update.effective_message.reply_text("❌ GIF management permission required."); return
    if not context.args or context.args[0].lower() not in GIF_ACTIONS:
        await update.effective_message.reply_text("Usage: /cleargif ACTION"); return
    action=context.args[0].lower()
    cur=db.execute("DELETE FROM action_gifs WHERE action=?",(action,)); db.commit()
    await update.effective_message.reply_text(f"✅ Removed {cur.rowcount} {action} GIF(s).")

async def h2h_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user=update.effective_user
    if not user: return
    rows=db.execute("""SELECT m.code,p.user_id,p.full_name FROM matches m
        JOIN players p ON p.match_code=m.code WHERE m.mode='one' AND m.status='ENDED'
        ORDER BY m.id DESC""").fetchall()
    opponents={}
    for row in rows:
        if row['user_id'] == user.id: continue
        code=row['code']
        participants=db.execute("SELECT user_id,full_name FROM players WHERE match_code=?",(code,)).fetchall()
        ids={x['user_id'] for x in participants}
        if user.id not in ids or len(ids)!=2: continue
        opponent=next(x for x in participants if x['user_id']!=user.id)
        state=db.execute("SELECT * FROM innings_state WHERE match_code=?",(code,)).fetchone()
        if not state or state['innings']!=2 or state['target'] is None: continue
        if state['runs'] >= state['target']:
            winner=state['batting_id']
        elif state['runs'] < (state['first_innings_runs'] or 0):
            winner=state['bowling_id']
        else:
            winner=None
        key=opponent['user_id']
        item=opponents.setdefault(key,{'name':opponent['full_name'],'matches':0,'wins':0,'losses':0,'draws':0})
        item['matches']+=1
        if winner is None: item['draws']+=1
        elif winner==user.id: item['wins']+=1
        else: item['losses']+=1
    if not opponents:
        await update.effective_message.reply_text("⚔️ NT ARENA • H2H\n\nNo completed 1v1 records found for you yet.")
        return
    lines=["⚔️ NT ARENA • H2H", f"Player : {display_name(user)}", "━━━━━━━━━━━━━━━━"]
    for item in sorted(opponents.values(),key=lambda x:(-x['matches'],x['name'].lower())):
        lines += [f"VS {item['name']}",f"Matches : {item['matches']} | W : {item['wins']} | L : {item['losses']} | D : {item['draws']}",""]
    await update.effective_message.reply_text("\n".join(lines).strip())


async def mycareer_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user: return
    uid = user.id
    matches = db.execute("SELECT COUNT(DISTINCT m.code) FROM matches m JOIN players p ON p.match_code=m.code WHERE p.user_id=? AND m.status='ENDED'", (uid,)).fetchone()[0]
    bat = db.execute("""SELECT COALESCE(SUM(runs_after-runs_before),0) runs,
        SUM(CASE WHEN event!='WIDE' THEN 1 ELSE 0 END) balls,
        SUM(CASE WHEN event='FOUR' THEN 1 ELSE 0 END) fours,
        SUM(CASE WHEN event='SIX' THEN 1 ELSE 0 END) sixes,
        SUM(CASE WHEN event='WICKET' THEN 1 ELSE 0 END) outs
        FROM match_ball_history h JOIN matches m ON m.code=h.match_code
        WHERE h.batting_id=? AND m.status='ENDED'""", (uid,)).fetchone()
    bowl = db.execute("""SELECT SUM(CASE WHEN event='WICKET' THEN 1 ELSE 0 END) wickets,
        SUM(CASE WHEN event!='WIDE' THEN 1 ELSE 0 END) balls,
        COALESCE(SUM(runs_after-runs_before),0) conceded
        FROM match_ball_history h JOIN matches m ON m.code=h.match_code
        WHERE h.bowling_id=? AND m.status='ENDED'""", (uid,)).fetchone()
    innings_scores = db.execute("""SELECT SUM(runs_after-runs_before) score
        FROM match_ball_history h JOIN matches m ON m.code=h.match_code
        WHERE h.batting_id=? AND m.status='ENDED' GROUP BY h.match_code,h.innings""", (uid,)).fetchall()
    scores = [r["score"] or 0 for r in innings_scores]
    high = max(scores, default=0)
    fifties = sum(1 for value in scores if 50 <= value < 100)
    hundreds = sum(1 for value in scores if value >= 100)
    best_bowling = db.execute("""SELECT SUM(CASE WHEN event='WICKET' THEN 1 ELSE 0 END) wk,
        SUM(runs_after-runs_before) conceded FROM match_ball_history h
        JOIN matches m ON m.code=h.match_code WHERE h.bowling_id=? AND m.status='ENDED'
        GROUP BY h.match_code,h.innings ORDER BY wk DESC,conceded ASC LIMIT 1""", (uid,)).fetchone()
    runs, balls, outs = bat['runs'] or 0, bat['balls'] or 0, bat['outs'] or 0
    bowl_balls = bowl['balls'] or 0
    # Clean, aligned career layout approved for NT ARENA.
    name = html.escape(display_name(user))
    wickets = bowl['wickets'] or 0
    fours = bat['fours'] or 0
    sixes = bat['sixes'] or 0
    economy = ((bowl['conceded'] or 0) * 6 / bowl_balls) if bowl_balls else 0
    best = (f"{best_bowling['wk'] or 0}/{best_bowling['conceded'] or 0}") if best_bowling else "0/0"
    career_rows = (
        f"Matches       {matches:02d}\n"
        f"Runs          {runs}\n"
        f"Wickets       {wickets:02d}\n\n"
        f"Average       {(runs/outs if outs else float(runs)):.2f}\n"
        f"Strike Rate   {(runs*100/balls if balls else 0):.2f}\n"
        f"High Score    {high}\n\n"
        f"4s   {fours:02d}       6s   {sixes:02d}\n"
        f"50s  {fifties:02d}      100s  {hundreds:02d}\n\n"
        f"Economy       {economy:.2f}\n"
        f"Best Bowling  {best}"
    )
    caption = (
        "🏏 NT ARENA • PLAYER CAREER\n\n"
        f"<b>{name}</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        f"<pre>{career_rows}</pre>"
        "━━━━━━━━━━━━━━━━━━"
    )
    try:
        photos = await context.bot.get_user_profile_photos(uid, limit=1)
        if photos.total_count:
            await update.effective_message.reply_photo(photos.photos[0][-1].file_id, caption=caption)
            return
    except Exception as exc:
        log.info("Profile photo unavailable for %s: %s", uid, exc)
    await update.effective_message.reply_text(caption)


async def score_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show only the clean live scoreboard."""
    chat = update.effective_chat
    match = db.execute(
        "SELECT * FROM matches WHERE chat_id=? AND status IN ('RUNNING','ENDED') ORDER BY id DESC LIMIT 1",
        (chat.id,)
    ).fetchone()
    if not match:
        await update.effective_message.reply_text("🏏 NT ARENA • SCOREBOARD\n\nNo match score available.")
        return

    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (match["code"],)).fetchone()
    if not state:
        await update.effective_message.reply_text("🏏 NT ARENA • SCOREBOARD\n\nScore is not available yet.")
        return

    solo = match["mode"] == "solo"
    score_label = f"{state['runs']} runs" if solo else f"{state['runs']}/{state['wickets']}"
    batting_name = player_name(match["code"], state["batting_id"])
    bowling_name = player_name(match["code"], state["bowling_id"])
    status = "LIVE" if match["status"] == "RUNNING" else "COMPLETED"
    lines = [
        "🏏 NT ARENA • SCOREBOARD", "",
        f"Match   : {match['code']}",
        f"Innings : {state['innings']}",
        f"Score   : {score_label}",
        f"Overs   : {state['over_no']}.{state['ball_no']} / {match['overs']}",
        f"Batter  : {batting_name}",
        f"Bowler  : {bowling_name}",
    ]
    if state["target"] is not None:
        lines += [f"Target  : {state['target']}",
                  f"Need    : {max(0, state['target'] - state['runs'])} runs"]

    lines += ["", f"Status : {status}"]
    await update.effective_message.reply_text("\n".join(lines))


# Telegram deep-link entry point for the private bowling flow.
async def start(update, context):
    message = update.effective_message
    user = update.effective_user
    args = context.args or []

    if args and args[0].startswith("bowl_"):
        code = args[0][5:]
        state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
        match = get_match(code)
        if not state or not match or match["status"] != "RUNNING":
            await message.reply_text("❌ This match is not active. Return to the match group.")
            return
        if state["phase"] != "BOWL_DELIVERY":
            await message.reply_text("⏳ Bowling turn is not waiting for a delivery selection. Check the match group.")
            return
        if user.id != state["bowling_id"]:
            await message.reply_text("❌ This is a private bowling link for the current bowler only.")
            return
        delivery_buttons = [InlineKeyboardButton(label, callback_data=f"delivery:{code}:{key}") for key, label in DELIVERIES]
        keyboard_rows = [delivery_buttons[i:i + 2] for i in range(0, len(delivery_buttons), 2)]
        back_url = group_message_url(match["chat_id"], match["active_turn_message_id"] or match["lobby_message_id"])
        if back_url:
            keyboard_rows.append([InlineKeyboardButton("↗ BACK TO GROUP", url=back_url)])
        keyboard = InlineKeyboardMarkup(keyboard_rows)
        await message.reply_text(
            "🏏 NT ARENA • BOWLER ALERT\n\n"
            "🎯 YOUR BOWLING TURN\n\n"
            f"Batter : {player_name(code, state['batting_id'])} (0 Runs)\n\n"
            f"Overs  : {state['over_no']}.{state['ball_no']} / {match['overs']}\n"
            "━━━━━━━━━━━━━━━━\n"
            "Choose your delivery, then enter your number (1–6).\n\n"
            "⏱ 60 Seconds",
            reply_markup=keyboard
        )
        return

    await message.reply_text("🏏 NT ARENA is online. Use /newgame to create a match.")

async def bat_cmd(update, context):
    await batter_cmd(update, context)

async def bowl_cmd(update, context):
    await bowler_cmd(update, context)


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Set BOT_TOKEN in your Fadehost environment variables.")
    init_db()
    init_tournament_db()
    app = Application.builder().token(BOT_TOKEN).build()
    # Group access gate runs before normal handlers.
    app.add_handler(TypeHandler(Update, gate_group_updates), group=-1)
    app.add_handler(CommandHandler("add_admin", add_admin_cmd))
    app.add_handler(CommandHandler("promote", add_admin_cmd))
    app.add_handler(CommandHandler("remove_admin", remove_admin_cmd))
    app.add_handler(CommandHandler("demote", remove_admin_cmd))
    app.add_handler(CommandHandler("set_admin_permission", set_admin_permission_cmd))
    app.add_handler(CommandHandler("list_admins", list_admins_cmd))
    app.add_handler(CommandHandler("admin_info", admin_info_cmd))
    app.add_handler(CommandHandler("admin_permissions", admin_permissions_cmd))
    app.add_handler(CommandHandler("admin_groups", admin_groups_cmd))
    app.add_handler(CommandHandler("admin_log", admin_log_cmd))
    app.add_handler(CommandHandler("admin_help", admin_help_cmd))
    app.add_handler(CommandHandler("myrole", myrole_cmd))
    app.add_handler(CommandHandler("only_this_group", only_this_group_cmd))
    app.add_handler(CommandHandler("active_all_group", active_all_group_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("newtournament", new_tournament_cmd))
    app.add_handler(CommandHandler("tour_link", tour_link_cmd))
    app.add_handler(CommandHandler("tour_groups", tour_groups_cmd))
    app.add_handler(CommandHandler("reg_auction", reg_auction_cmd))
    app.add_handler(CommandHandler("tour_team", tour_team_cmd))
    app.add_handler(CommandHandler("tour_add", tour_add_cmd))
    app.add_handler(CommandHandler("tour_committee", tour_committee_cmd))
    app.add_handler(CommandHandler("tour_info", tour_info_cmd))
    app.add_handler(CommandHandler("tour_close", tour_close_cmd))
    app.add_handler(CommandHandler("batter", batter_cmd))
    app.add_handler(CommandHandler("bowler", bowler_cmd))
    app.add_handler(CommandHandler("drs", drs_cmd))
    app.add_handler(CommandHandler("auction_start", auction_start_cmd))
    app.add_handler(CommandHandler("bid", bid_cmd))
    app.add_handler(CommandHandler("auction_next", auction_next_cmd))
    app.add_handler(CommandHandler("tour_generate", tour_generate_cmd))
    app.add_handler(CommandHandler("tour_result", tour_result_cmd))
    app.add_handler(CommandHandler("tour_table", tour_table_cmd))
    app.add_handler(CommandHandler("setgif", setgif_cmd))
    app.add_handler(CommandHandler("giflist", giflist_cmd))
    app.add_handler(CommandHandler("removegif", removegif_cmd))
    app.add_handler(CommandHandler("cleargif", cleargif_cmd))
    app.add_handler(CommandHandler("h2h", h2h_cmd))
    app.add_handler(CommandHandler("mycareer", mycareer_cmd))
    app.add_handler(CommandHandler("score", score_cmd))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("newgame", newmatch))
    app.add_handler(CommandHandler("end", end_match_cmd))
    app.add_handler(CommandHandler("join", join_command))
    app.add_handler(CommandHandler("teams", teams_cmd))
    app.add_handler(CommandHandler("start_match", start_match_cmd))
    app.add_handler(CommandHandler("add_a", add_a_cmd))
    app.add_handler(CommandHandler("add_b", add_b_cmd))
    app.add_handler(CommandHandler("change_captain", change_captain))
    app.add_handler(CommandHandler("bat", bat_cmd))
    app.add_handler(CommandHandler("bowl", bowl_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_game_number))
    app.add_handler(CallbackQueryHandler(callback_router))
    log.info("NT Cricket Bot started.")
    async def post_init(application):
        # Show the complete command list in Telegram's slash-command menu.
        commands = [
            BotCommand("add_admin", "Owner: add admin by reply or user ID"),
            BotCommand("remove_admin", "Owner: remove admin by reply or user ID"),
            BotCommand("list_admins", "List registered bot admins"),
            BotCommand("admin_info", "View admin information"),
            BotCommand("admin_permissions", "View admin permissions"),
            BotCommand("set_admin_permission", "Owner: set an admin permission"),
            BotCommand("admin_groups", "View tournament linked groups"),
            BotCommand("admin_log", "View admin activity log"),
            BotCommand("admin_help", "Show admin commands"),
            BotCommand("myrole", "Check your NT ARENA role"),
            BotCommand("only_this_group", "Activate bot only in this group"),
            BotCommand("active_all_group", "Activate bot in all groups"),
            BotCommand("backup", "Owner: send a database backup"),
            BotCommand("newtournament", "Create Normal or Auction tournament"),
            BotCommand("tour_link", "Link this group to a tournament"),
            BotCommand("tour_groups", "List groups linked to a tournament"),
            BotCommand("reg_auction", "Register as an auction player"),
            BotCommand("tour_team", "Create a Normal tournament team"),
            BotCommand("tour_add", "Register a player to a Normal team"),
            BotCommand("tour_committee", "Add a tournament committee member"),
            BotCommand("tour_info", "View tournament details"),
            BotCommand("tour_close", "Close tournament registration"),
            BotCommand("auction_start", "Start registered player auction"),
            BotCommand("bid", "Place a team auction bid"),
            BotCommand("auction_next", "Close current bid and call next player"),
            BotCommand("tour_generate", "Generate round-robin league fixtures"),
            BotCommand("tour_result", "Record a tournament fixture result"),
            BotCommand("tour_table", "Show tournament points table"),
            BotCommand("mycareer", "View your NT ARENA career card"),
            BotCommand("drs", "Review the latest wicket"),
            BotCommand("batter", "Host selects batting player by team slot"),
            BotCommand("bowler", "Host selects bowling player by team slot"),
            BotCommand("score", "View the latest match scoreboard"),
            BotCommand("start", "Open NT Cricket Bot"),
            BotCommand("newgame", "Create a new match"),
            BotCommand("join", "Join the active match"),
            BotCommand("extend", "Extend lobby by 30 seconds"),
            BotCommand("end", "End the active match"),
            BotCommand("stop_match", "Pause the match"),
            BotCommand("resume_match", "Resume the match"),
            BotCommand("change_host", "Change match host"),
            BotCommand("teams", "Show team line-ups"),
            BotCommand("start_match", "Host starts Team Match when both teams have 4+"),
            BotCommand("add_a", "Host adds a replied player to Team A"),
            BotCommand("add_b", "Host adds a replied player to Team B"),
            BotCommand("change_captain", "Host changes Team A/B captain by reply"),
            BotCommand("bat", "Select batting player: /bat N"),
            BotCommand("bowl", "Select bowling player: /bowl N"),
            BotCommand("setgif", "Add GIFs for an action (admin)"),
            BotCommand("donegif", "Finish adding GIFs (admin)"),
            BotCommand("giflist", "List saved GIF actions (admin)"),
            BotCommand("removegif", "Remove action GIFs (admin)"),
            BotCommand("cleargif", "Clear action GIFs (admin)"),
            BotCommand("help", "Show all bot commands"),
        ]
        await application.bot.set_my_commands(commands)
        application.create_task(expire_lobbies(application))
    app.post_init = post_init
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
