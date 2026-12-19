"""
NT CRICKET BOT — GitHub Actions starter
Features in this build:
- /newmatch -> Solo / 1vs1 / Team Match
- Custom overs or Infinity overs
- Host-selected wicket limit
- Team size selection for Team Match
- Telegram deep-link joining
- Solo/1vs1 creator is automatically Host
- Team Match has a BECOME HOST button
- /change_host @username (current Host only; new Host must have joined)
- /stop_match and /resume_match (Host only)
- SQLite persistence
- Admin GIF mapping: up to 3 random GIFs per action; /setgif, /giflist, /removegif, /cleargif

This is the match-lobby and match-control foundation. Ball-by-ball batting,
bowling, timers, DRS, GIF animation, league tables and knockout brackets
are not implemented in this starter file yet.
"""

import os
import re
import asyncio
from datetime import timedelta
import sqlite3
import logging
import random
from datetime import datetime, timezone

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup
)
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ContextTypes, filters
)

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
DB_PATH = os.getenv("DB_PATH", "nt_cricket.db")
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
    CREATE TABLE IF NOT EXISTS action_gifs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        action TEXT NOT NULL,
        file_id TEXT NOT NULL,
        added_by INTEGER NOT NULL,
        added_at TEXT NOT NULL
    )
    """)
    # Safe schema upgrades for databases created by earlier versions.
    columns = {row["name"] for row in db.execute("PRAGMA table_info(matches)").fetchall()}
    if "expires_at" not in columns:
        db.execute("ALTER TABLE matches ADD COLUMN expires_at TEXT")
    if "lobby_message_id" not in columns:
        db.execute("ALTER TABLE matches ADD COLUMN lobby_message_id INTEGER")
    db.commit()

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

def match_lobby_text(match):
    overs = "∞" if match["overs"] == "infinity" else match["overs"]
    status = match["status"]
    if status == "LOBBY":
        expiry = match["expires_at"]
        remaining = "02:00"
        if expiry:
            try:
                seconds = max(0, int((datetime.fromisoformat(expiry) - datetime.now(timezone.utc)).total_seconds()))
                remaining = f"{seconds // 60:02d}:{seconds % 60:02d}"
            except Exception:
                pass
        return (
            "⚔️ NT ARENA  •  1v1\\n"
            "━━━━━━━━━━━━━━━━━━\\n"
            f"✅ Overs: {overs} | Wickets: {match['wickets']}\\n\\n"
            "⏳ WAITING FOR OPPONENT\\n"
            f"⌛ {remaining}\\n\\n"
            "🏏 PLAYER COMMANDS\\n"
            " /join  — Enter the arena\\n"
            " /extend — Add 30 seconds\\n\\n"
            "🎮 MATCH CONTROL\\n"
            " /end — End match\\n"
            " /stop_match — Pause match\\n"
            " /resume_match — Resume match\\n"
            "━━━━━━━━━━━━━━━━━━\\n"
            "ONLY ONE MATCH CAN RUN IN THIS GROUP"
        )
    players = get_players(match["code"])
    player_lines = "\\n".join(f"• {p['full_name']}" for p in players) or "No players"
    return (
        "⚔️ NT ARENA\\n"
        "━━━━━━━━━━━━━━━━━━\\n"
        f"🏏 Match: {match['code']}\\n"
        f"📌 Status: {status}\\n"
        f"✅ Overs: {overs} | Wickets: {match['wickets']}\\n\\n"
        f"👥 PLAYERS\\n{player_lines}\\n\\n"
        "🎮 /end  •  /stop_match  •  /resume_match"
    )

def lobby_keyboard(match):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⚔️ JOIN ARENA", callback_data=f'join:{match["code"]}')],
        [InlineKeyboardButton("🔄 Refresh", callback_data=f'refresh:{match["code"]}')]
    ])

def active_match_in_chat(chat_id):
    return db.execute(
        "SELECT * FROM matches WHERE chat_id=? AND status IN ('LOBBY','RUNNING','PAUSED') ORDER BY id DESC LIMIT 1",
        (chat_id,)
    ).fetchone()

async def refresh_lobby_message(context, match):
    message_id = match["lobby_message_id"]
    if not message_id:
        return
    try:
        await context.bot.edit_message_text(
            chat_id=match["chat_id"], message_id=message_id,
            text=match_lobby_text(match), reply_markup=lobby_keyboard(match)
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
                        db.execute(
                            "UPDATE matches SET status='CANCELLED' WHERE code=? AND status='LOBBY'",
                            (match["code"],)
                        )
                        db.commit()
                        try:
                            await app.bot.send_message(
                                chat_id=match["chat_id"],
                                text="🏏 NT ARENA\\n━━━━━━━━━━━━━━━━━━\\n"
                                     "⌛ LOBBY EXPIRED\\n"
                                     "NO OPPONENT FOUND\\n\\n"
                                     "Match automatically cancelled.\\n"
                                     "⚔️ ARENA CLOSED"
                            )
                        except Exception as exc:
                            log.warning("Could not send lobby expiry notice: %s", exc)
                except Exception as exc:
                    log.warning("Lobby expiry check failed: %s", exc)
        except Exception:
            log.exception("Lobby expiry loop error")
        await asyncio.sleep(3)

async def send_lobby(context, chat_id, match):
    await context.bot.send_message(
        chat_id=chat_id,
        text=match_lobby_text(match),
        reply_markup=lobby_keyboard(match)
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

async def callback_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    user = q.from_user

    if data.startswith("mode:"):
        mode = data.split(":", 1)[1]
        context.user_data["draft_mode"] = mode
        keyboard = [
            [InlineKeyboardButton("2 Overs", callback_data="overs:2"),
             InlineKeyboardButton("5 Overs", callback_data="overs:5")],
            [InlineKeyboardButton("10 Overs", callback_data="overs:10"),
             InlineKeyboardButton("20 Overs", callback_data="overs:20")],
            [InlineKeyboardButton("♾ Infinity Overs", callback_data="overs:infinity")],
        ]
        await q.edit_message_text(
            "⏱ SELECT OVERS\n\nChoose an over limit. Infinity continues until the selected wickets fall.",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    if data.startswith("overs:"):
        overs = data.split(":", 1)[1]
        context.user_data["draft_overs"] = overs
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
            await q.answer("Match not found.", show_alert=True)
            return
        if match["status"] != "LOBBY":
            await q.answer("Host can only be selected in the lobby.", show_alert=True)
            return
        if match["host_id"]:
            await q.answer("A Host has already been selected.", show_alert=True)
            return
        joined = db.execute(
            "SELECT 1 FROM players WHERE match_code=? AND user_id=?",
            (code, user.id)
        ).fetchone()
        if not joined:
            await q.answer("Join this match first, then become Host.", show_alert=True)
            return
        db.execute(
            "UPDATE matches SET host_id=?, host_name=? WHERE code=?",
            (user.id, display_name(user), code)
        )
        db.commit()
        match = get_match(code)
        await q.edit_message_text(match_lobby_text(match), reply_markup=lobby_keyboard(match))
        return

    if data.startswith("join:"):
        code = data.split(":", 1)[1]
        await join_match_for_user(q, context, code)
        return

    if data.startswith("refresh:"):
        code = data.split(":", 1)[1]
        match = get_match(code)
        if not match:
            await q.answer("Match not found.", show_alert=True)
            return
        await q.edit_message_text(match_lobby_text(match), reply_markup=lobby_keyboard(match))
        return

async def create_match_from_draft(update, context, team_size=None):
    user = update.callback_query.from_user
    chat_id = context.user_data.get("newmatch_chat_id", update.effective_chat.id)
    mode = context.user_data.get("draft_mode")
    overs = context.user_data.get("draft_overs")
    wickets = context.user_data.get("draft_wickets")
    if not all([mode, overs, wickets]):
        await update.callback_query.edit_message_text("Setup expired. Please use /newmatch again.")
        return

    # Compact unique join code.
    import secrets
    code = secrets.token_hex(3).upper()
    host_id = user.id if mode in ("solo", "one") else None
    host_name = display_name(user) if host_id else None
    db.execute("""
        INSERT INTO matches
        (code, chat_id, creator_id, creator_name, mode, overs, wickets,
         team_size, host_id, host_name, status, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'LOBBY', ?)
    """, (
        code, chat_id, user.id, display_name(user), mode, overs, wickets,
        team_size, host_id, host_name, datetime.now(timezone.utc).isoformat()
    ))
    db.execute(
        "INSERT INTO players(match_code,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",
        (code, user.id, user.username, display_name(user), datetime.now(timezone.utc).isoformat())
    )
    db.commit()

    try:
        me = await context.bot.get_me()
        link = f"https://t.me/{me.username}?start=join_{code}"
    except Exception:
        link = "Could not generate link. Check that the bot token is valid."
    match = get_match(code)
    await update.callback_query.edit_message_text(
        match_lobby_text(match) + f"\n\n🔗 JOINING LINK:\n{link}\n\nShare this link with players.",
        reply_markup=lobby_keyboard(match),
        disable_web_page_preview=True
    )
    context.user_data.clear()

async def join_match_for_user(q, context, code=None):
    chat_id = q.message.chat_id
    match = get_match(code) if code else active_match_in_chat(chat_id)
    if not match or match["status"] != "LOBBY":
        await q.answer("No open lobby in this group.", show_alert=True)
        return
    if match["chat_id"] != chat_id:
        await q.answer("This lobby belongs to another group.", show_alert=True)
        return
    user = q.from_user
    if user.id == match["creator_id"]:
        await q.answer("You created this lobby.", show_alert=True)
        return
    count = db.execute("SELECT COUNT(*) FROM players WHERE match_code=?", (match["code"],)).fetchone()[0]
    if match["mode"] == "one" and count >= 2:
        await q.answer("Opponent slot is already filled.", show_alert=True)
        return
    db.execute(
        "INSERT OR IGNORE INTO players(match_code,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",
        (match["code"], user.id, user.username, display_name(user), datetime.now(timezone.utc).isoformat())
    )
    # A 1v1 lobby closes as soon as the second player joins.
    if match["mode"] == "one":
        db.execute("UPDATE matches SET status='RUNNING', expires_at=NULL WHERE code=?", (match["code"],))
    db.commit()
    await q.answer("You joined NT Arena!")
    updated = get_match(match["code"])
    await refresh_lobby_message(context, updated)
    try:
        await context.bot.send_message(
            chat_id=chat_id,
            text=f"✅ {display_name(user)} joined the arena.\\n"
                 + ("🏏 Both players are in. Match is ready." if updated["status"] == "RUNNING" else "Waiting for more players.")
        )
    except Exception:
        pass

async def join_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if not chat or chat.type not in ("group", "supergroup"):
        await update.message.reply_text("Use /join inside the group where the lobby was created.")
        return
    match = active_match_in_chat(chat.id)
    if not match or match["status"] != "LOBBY":
        await update.message.reply_text("❌ No open NT Arena lobby in this group.")
        return
    user = update.effective_user
    count = db.execute("SELECT COUNT(*) FROM players WHERE match_code=?", (match["code"],)).fetchone()[0]
    if user.id == match["creator_id"]:
        await update.message.reply_text("You created this lobby. Waiting for an opponent.")
        return
    if match["mode"] == "one" and count >= 2:
        await update.message.reply_text("❌ Opponent slot is already filled.")
        return
    db.execute(
        "INSERT OR IGNORE INTO players(match_code,user_id,username,full_name,joined_at) VALUES(?,?,?,?,?)",
        (match["code"], user.id, user.username, display_name(user), datetime.now(timezone.utc).isoformat())
    )
    if match["mode"] == "one":
        db.execute("UPDATE matches SET status='RUNNING', expires_at=NULL WHERE code=?", (match["code"],))
    db.commit()
    updated = get_match(match["code"])
    await refresh_lobby_message(context, updated)
    await update.message.reply_text(
        "✅ You joined NT Arena!" + ("\\n🏏 Both players are in. Match is ready." if updated["status"] == "RUNNING" else "")
    )

async def extend_lobby(update: Update, context: ContextTypes.DEFAULT_TYPE):
    match = active_match_in_chat(update.effective_chat.id)
    if not match or match["status"] != "LOBBY":
        await update.message.reply_text("❌ No open lobby to extend.")
        return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("❌ Only the Host can extend this lobby.")
        return
    expiry = datetime.now(timezone.utc) + timedelta(seconds=30)
    if match["expires_at"]:
        try:
            old_expiry = datetime.fromisoformat(match["expires_at"])
            expiry = max(datetime.now(timezone.utc), old_expiry) + timedelta(seconds=30)
        except Exception:
            pass
    db.execute("UPDATE matches SET expires_at=? WHERE code=?", (expiry.isoformat(), match["code"]))
    db.commit()
    await refresh_lobby_message(context, get_match(match["code"]))
    await update.message.reply_text("➕ Lobby extended by 30 seconds.")

async def end_match(update: Update, context: ContextTypes.DEFAULT_TYPE):
    match = active_match_in_chat(update.effective_chat.id)
    if not match:
        await update.message.reply_text("❌ No active match in this group.")
        return
    if not (is_host(match, update.effective_user.id) or await is_gif_admin(update, context)):
        await update.message.reply_text("❌ Host or group admin permission required.")
        return
    db.execute("UPDATE matches SET status='ENDED', expires_at=NULL WHERE code=?", (match["code"],))
    db.commit()
    await update.message.reply_text(
        "🏆 NT ARENA\\n━━━━━━━━━━━━━━━━━━\\n"
        "⚔️ MATCH ENDED BY HOST / ADMIN\\n"
        "🏏 ARENA CLOSED — GROUP UNLOCKED"
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text(
            "🏏 NT CRICKET BOT\n\nUse /newmatch to create a match.\n"
            "Use /help to see commands."
        )
        return
    payload = context.args[0]
    if not payload.startswith("join_"):
        await update.message.reply_text("Welcome to NT Cricket Bot. Use /newmatch to create a match.")
        return
    code = payload[5:].upper()
    match = get_match(code)
    if not match:
        await update.message.reply_text("❌ Match link is invalid or the match does not exist.")
        return
    user = update.effective_user
    db.execute("""
        INSERT OR IGNORE INTO players(match_code,user_id,username,full_name,joined_at)
        VALUES(?,?,?,?,?)
    """, (code, user.id, user.username, display_name(user), datetime.now(timezone.utc).isoformat()))
    db.commit()
    match = get_match(code)
    await update.message.reply_text(
        "✅ You joined the match lobby!\n\n" + match_lobby_text(match),
        reply_markup=lobby_keyboard(match)
    )

async def change_host(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /change_host @username")
        return
    target = safe_username(context.args[0])
    if not target:
        await update.message.reply_text("Please provide a valid @username.")
        return
    # Find the most recently created lobby/match in this chat for which caller is Host.
    rows = db.execute(
        "SELECT * FROM matches WHERE chat_id=? AND status IN ('LOBBY','RUNNING','PAUSED') ORDER BY id DESC",
        (update.effective_chat.id,)
    ).fetchall()
    match = next((m for m in rows if m["host_id"] == update.effective_user.id), None)
    if not match:
        await update.message.reply_text("❌ Only the current Host can change the Host.")
        return
    player = db.execute(
        "SELECT * FROM players WHERE match_code=? AND lower(username)=?",
        (match["code"], target)
    ).fetchone()
    if not player:
        await update.message.reply_text("❌ That user must join this match first.")
        return
    db.execute(
        "UPDATE matches SET host_id=?, host_name=? WHERE code=?",
        (player["user_id"], player["full_name"], match["code"])
    )
    db.commit()
    await update.message.reply_text(
        f'👑 Host changed successfully.\nNew Host: {player["full_name"]}'
    )

async def match_control(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str):
    if not context.args:
        await update.message.reply_text(f"Usage: /{action}_match MATCH_CODE")
        return
    code = context.args[0].upper()
    match = get_match(code)
    if not match:
        await update.message.reply_text("❌ Match not found.")
        return
    if match["chat_id"] != update.effective_chat.id:
        await update.message.reply_text("❌ This match belongs to another chat.")
        return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("❌ Host permission required.")
        return
    status = "PAUSED" if action == "stop" else "LOBBY"
    if action == "resume":
        status = "RUNNING"
    db.execute("UPDATE matches SET status=? WHERE code=?", (status, code))
    db.commit()
    await update.message.reply_text(f"✅ Match {code} status: {status}")

async def stop_match(update, context):
    await match_control(update, context, "stop")

async def resume_match(update, context):
    await match_control(update, context, "resume")

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏏 NT CRICKET BOT COMMANDS\n\n"
        "/newmatch - Create a match\n"
        "/change_host @username - Transfer Host (current Host only)\n"
        "/stop_match MATCH_CODE - Pause match\n"
        "/resume_match MATCH_CODE - Resume match\n"
        "/setgif ACTION - Add an action GIF (up to 3 per action)\n"
        "/giflist - View GIF mapping status\n"
        "/removegif ACTION - Remove latest GIF for action\n"
        "/cleargif ACTION - Remove all GIFs for action\n"
        "/donegif - Finish adding GIFs\n"
        "/help - Show commands\n\n"
        "One active match per group. Lobby expires after 2 minutes unless extended."
    )


# ---------------- ACTION GIF SYSTEM ----------------
# Each action can store up to 3 GIFs. A random one is selected per action.
GIF_ACTIONS = {
    "waiting_bat": "Batter waiting",
    "waiting_bowl": "Bowler waiting",
    "four": "Four",
    "six": "Six",
    "wicket": "Wicket",
    "dot": "Dot ball",
    "wide": "Wide ball",
    "no_ball": "No ball",
    "start": "Match start",
    "victory": "Match victory",
    "super_over": "Super Over",
    "timeout_bat": "Batter timeout",
    "timeout_bowl": "Bowler timeout",
}

def normalize_gif_action(action):
    return (action or "").strip().lower().replace("-", "_").replace(" ", "_")

async def is_gif_admin(update, context):
    """Allow bot owner (BOT_OWNER_ID) or Telegram chat administrators."""
    user = update.effective_user
    owner_id = os.getenv("BOT_OWNER_ID", "").strip()
    if owner_id.isdigit() and user and user.id == int(owner_id):
        return True
    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup"):
        try:
            member = await context.bot.get_chat_member(chat.id, user.id)
            return member.status in ("administrator", "creator")
        except Exception:
            return False
    # In private chat, only configured BOT_OWNER_ID is allowed.
    return False

async def setgif(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_gif_admin(update, context):
        await update.message.reply_text("❌ Admin permission required.")
        return
    if not context.args:
        actions = "\\n".join(f"• `{key}` — {label}" for key, label in GIF_ACTIONS.items())
        await update.message.reply_text(
            "Usage: /setgif ACTION\\nExample: /setgif six\\n\\nAvailable actions:\\n" + actions,
            parse_mode="Markdown"
        )
        return
    action = normalize_gif_action(context.args[0])
    if action not in GIF_ACTIONS:
        await update.message.reply_text(
            "❌ Unknown action. Use /setgif to see available actions."
        )
        return
    count = db.execute(
        "SELECT COUNT(*) FROM action_gifs WHERE action=?", (action,)
    ).fetchone()[0]
    if count >= 3:
        await update.message.reply_text(
            f"⚠️ `{action}` already has 3 GIFs. Use /removegif {action} or /cleargif {action} first.",
            parse_mode="Markdown"
        )
        return
    context.user_data["pending_gif_action"] = action
    await update.message.reply_text(
        f"🎬 Send the GIF for **{GIF_ACTIONS[action]}** now.\\n"
        f"Saved: {count}/3. You can add up to {3-count} more.",
        parse_mode="Markdown"
    )

async def receive_gif(update: Update, context: ContextTypes.DEFAULT_TYPE):
    action = context.user_data.get("pending_gif_action")
    if not action or not update.message:
        return
    if not await is_gif_admin(update, context):
        context.user_data.pop("pending_gif_action", None)
        return
    animation = update.message.animation
    if not animation:
        await update.message.reply_text("❌ Please send an actual Telegram GIF (animation), not a video or photo.")
        return
    count = db.execute(
        "SELECT COUNT(*) FROM action_gifs WHERE action=?", (action,)
    ).fetchone()[0]
    if count >= 3:
        context.user_data.pop("pending_gif_action", None)
        await update.message.reply_text("⚠️ This action already has 3 GIFs.")
        return
    db.execute(
        "INSERT INTO action_gifs(action,file_id,added_by,added_at) VALUES(?,?,?,?)",
        (action, animation.file_id, update.effective_user.id, datetime.now(timezone.utc).isoformat())
    )
    db.commit()
    count += 1
    if count >= 3:
        context.user_data.pop("pending_gif_action", None)
        await update.message.reply_text(f"✅ GIF saved for {GIF_ACTIONS[action]}. Collection is full (3/3).")
    else:
        await update.message.reply_text(
            f"✅ GIF saved for {GIF_ACTIONS[action]} ({count}/3).\\n"
            f"Send another GIF to add a random variation, or use /donegif."
        )

async def donegif(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("pending_gif_action", None)
    await update.message.reply_text("✅ GIF setup finished.")

async def giflist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    lines = ["🎬 NT CRICKET BOT — GIF COLLECTION"]
    for action, label in GIF_ACTIONS.items():
        count = db.execute(
            "SELECT COUNT(*) FROM action_gifs WHERE action=?", (action,)
        ).fetchone()[0]
        lines.append(f"{'✅' if count else '—'} {action}: {count}/3")
    await update.message.reply_text("\\n".join(lines))

async def removegif(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_gif_admin(update, context):
        await update.message.reply_text("❌ Admin permission required.")
        return
    if not context.args:
        await update.message.reply_text("Usage: /removegif ACTION")
        return
    action = normalize_gif_action(context.args[0])
    row = db.execute(
        "SELECT id FROM action_gifs WHERE action=? ORDER BY id DESC LIMIT 1",
        (action,)
    ).fetchone()
    if not row:
        await update.message.reply_text("No GIF found for that action.")
        return
    db.execute("DELETE FROM action_gifs WHERE id=?", (row["id"],))
    db.commit()
    await update.message.reply_text(f"✅ Removed the latest GIF from `{action}`.", parse_mode="Markdown")

async def cleargif(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_gif_admin(update, context):
        await update.message.reply_text("❌ Admin permission required.")
        return
    if not context.args:
        await update.message.reply_text("Usage: /cleargif ACTION")
        return
    action = normalize_gif_action(context.args[0])
    if action not in GIF_ACTIONS:
        await update.message.reply_text("❌ Unknown action.")
        return
    db.execute("DELETE FROM action_gifs WHERE action=?", (action,))
    db.commit()
    await update.message.reply_text(f"✅ All GIFs cleared for `{action}`.", parse_mode="Markdown")

async def send_action_gif(context: ContextTypes.DEFAULT_TYPE, chat_id: int, action: str):
    """Call this from gameplay events, e.g. await send_action_gif(context, chat_id, 'six')."""
    action = normalize_gif_action(action)
    rows = db.execute(
        "SELECT file_id FROM action_gifs WHERE action=?", (action,)
    ).fetchall()
    if not rows:
        return False
    selected = random.choice(rows)["file_id"]
    await context.bot.send_animation(chat_id=chat_id, animation=selected)
    return True


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Add it in GitHub Secrets.")
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("newmatch", newmatch))
    app.add_handler(CommandHandler("join", join_command))
    app.add_handler(CommandHandler("extend", extend_lobby))
    app.add_handler(CommandHandler("end", end_match))
    app.add_handler(CommandHandler("change_host", change_host))
    app.add_handler(CommandHandler("stop_match", stop_match))
    app.add_handler(CommandHandler("resume_match", resume_match))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("setgif", setgif))
    app.add_handler(CommandHandler("donegif", donegif))
    app.add_handler(CommandHandler("giflist", giflist))
    app.add_handler(CommandHandler("removegif", removegif))
    app.add_handler(CommandHandler("cleargif", cleargif))
    app.add_handler(MessageHandler(filters.ANIMATION, receive_gif))
    app.add_handler(CallbackQueryHandler(callback_router))
    log.info("NT Cricket Bot started.")
    async def post_init(application):
        application.create_task(expire_lobbies(application))
    app.post_init = post_init
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
