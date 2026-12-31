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
from datetime import datetime, timezone

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand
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
    innings_columns = {row["name"] for row in db.execute("PRAGMA table_info(innings_state)").fetchall()}
    if "first_innings_runs" not in innings_columns:
        db.execute("ALTER TABLE innings_state ADD COLUMN first_innings_runs INTEGER")
    if "target" not in innings_columns:
        db.execute("ALTER TABLE innings_state ADD COLUMN target INTEGER")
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
            f"👑 TOSS CALLER: {caller['full_name']}\n"
            "Only this player can choose the toss method.\n"
            "🪙 Choose Coin or Dice:"
        ),
        reply_markup=keyboard
    )


DELIVERIES = [
    ("fast", "⚡ Fast Ball"), ("yorker", "🎯 Yorker"),
    ("bouncer", "🔥 Bouncer"), ("swing", "🌪️ Swing"),
    ("spin", "🌀 Spin"), ("slower", "🐢 Slower Ball")
]
# Shot choices are shown only after the batter types the run number.
# 1, 2, 3 and 5 resolve directly; 4 and 6 have their own shot menus.
FOUR_SHOTS = [
    ("cover_drive", "🔥 Cover Drive"),
    ("square_cut", "⚡ Square Cut"),
    ("flick", "💥 Flick Shot"),
    ("on_drive", "🏏 On Drive"),
]
SIX_SHOTS = [
    ("helicopter", "🚁 Helicopter Shot"),
    ("pull", "💥 Pull Shot"),
    ("straight_drive", "🔥 Straight Drive"),
    ("sweep_backward_square", "🎯 Sweep over Backward Square Leg"),
]
SHOT_LABELS = dict(FOUR_SHOTS + SIX_SHOTS)


def player_name(code, uid):
    row = db.execute("SELECT full_name FROM players WHERE match_code=? AND user_id=?", (code, uid)).fetchone()
    return row["full_name"] if row else str(uid)


def action_keyboard(prefix, code, choices, page):
    rows = [[InlineKeyboardButton(label, callback_data=f"{prefix}:{code}:{key}")] for key, label in choices]
    return InlineKeyboardMarkup(rows)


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
        award_host_points(code)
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
    me = await context.bot.get_me()
    deep_link = f"https://t.me/{me.username}?start=bowl_{code}"
    alerts = [
        "🎯 BOWLER ON DECK — TAKE YOUR MARK!",
        "⚡ THE NEXT BALL IS YOURS!",
        "🏏 TIME TO DELIVER — BOWLER READY?",
        "🔥 BUILD THE PRESSURE — YOUR TURN TO BOWL!",
        "📣 THE ARENA IS WAITING FOR THE BOWLER!",
        "🎳 STEP UP — SEND IN THE NEXT DELIVERY!",
    ]
    alert = random.choice(alerts)
    await context.bot.send_message(
        chat_id=match["chat_id"],
        text=(f"{alert}\n━━━━━━━━━━━━━━━━━━\n"
              f"🎯 Bowler: {player_name(code, state['bowling_id'])}\n"
              f"🏏 Batter: {player_name(code, state['batting_id'])}\n"
              f"📊 Score: {score_label} | Over: {state['over_no']}.{state['ball_no']}\n"
              "👇 Choose your delivery privately in the bot."),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("🏏 ENTER BOWLING ARENA (DM)", url=deep_link)
        ]])
    )
    # The deep-link /start handler sends the private delivery buttons.
    # Do not send a second private prompt here.
    timer_token = state["updated_at"]
    context.application.create_task(action_timeout(context, code, "BOWL_DELIVERY", 60, timer_token))


async def action_timeout(context, code, phase, seconds, timer_token=None):
    # Bowler gets a visible reminder at 30 seconds, then the timeout is
    # revalidated before any penalty is applied at 60 seconds.
    if phase == "BOWL_DELIVERY":
        await asyncio.sleep(30)
        state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
        match = get_match(code)
        if (not state or not match or state["phase"] not in ((phase, "BOWL_NUMBER") if phase == "BOWL_DELIVERY" else (phase, "BAT_NUMBER", "BAT_CHOOSE_SHOT")) or
                match["status"] != "RUNNING" or
                (timer_token is not None and state["updated_at"] != timer_token)):
            return
        me = await context.bot.get_me()
        deep_link = f"https://t.me/{me.username}?start=bowl_{code}"
        await context.bot.send_message(
            match["chat_id"],
            f"⏳ BOWLING REMINDER\n{player_name(code, state['bowling_id'])}, "
            "your delivery is still waiting. You have 30 seconds left!",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🎯 BOWL NOW (DM)", url=deep_link)
            ]])
        )
        await asyncio.sleep(30)
    else:
        await asyncio.sleep(seconds)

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
        db.execute("INSERT INTO match_penalties(match_code,penalty_count) VALUES(?,1) ON CONFLICT(match_code) DO UPDATE SET penalty_count=penalty_count+1", (code,))
        db.commit()
        await context.bot.send_message(
            match["chat_id"],
            "⏰ BOWLER TIME UP! +10 RUNS PENALTY. A fresh delivery is ready."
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
        award_host_points(code)
        margin = max(0, match["wickets"] - state["wickets"])
        await send_action_gif(context, match["chat_id"], "victory")
        await context.bot.send_message(
            match["chat_id"],
            "🏆 NT ARENA • FINAL VERDICT\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "👑 CHASE COMPLETED!\n\n"
            f"🥇 WINNER: {player_name(code, state['batting_id'])}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 TARGET  : {state['target']} RUNS\n"
            f"📊 FINAL   : {state['runs']}/{state['wickets']}\n"
            f"⚡ VICTORY : BY {margin} WICKET(S)\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🔥 THE ARENA HAS A WINNER!"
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
    award_host_points(code)
    await context.bot.send_message(
        match["chat_id"],
        "🏆 NT ARENA • MATCH CLOSED\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 CHASE SCORE: {state['runs']}/{state['wickets']}\n"
        f"🎯 TARGET     : {state['target']} RUNS\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{result}\n"
        "🏟️ FULL TIME — THANKS FOR PLAYING!"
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
    text = ("🎯 YOUR TURN TO BAT!\n━━━━━━━━━━━━━━━━━━\n"
            f"🎳 Delivery: {dict(DELIVERIES).get(state['delivery'], state['delivery'])}\n"
            f"🏏 Score: {score_label}\n"
            "🔢 First type your batting number (1–6) in the group.\n"
            "4 = choose a FOUR shot | 6 = choose a SIX shot\n"
            "1, 2, 3, 5 = direct result\n⏱️ 1 minute!")
    await context.bot.send_message(match["chat_id"], text)
    context.application.create_task(action_timeout(context, code, "BAT_SHOT", 60, token))


async def resolve_ball(context, code, shot, batter_number):
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
    match = get_match(code)
    if not state or not match:
        return
    bowl_number = state["bowl_number"]
    bat_name = player_name(code, state["batting_id"])
    bowl_name = player_name(code, state["bowling_id"])
    # Wide rule for normal matches only: (bowler 1, batter 3) or (bowler 3, batter 1).
    # Tournament gameplay is handled separately and must not award wides.
    wide = match["mode"] in ("solo", "1v1", "team") and {batter_number, bowl_number} == {1, 3}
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
    if balls >= 6:
        overs += 1
        balls = 0
    db.execute("""UPDATE innings_state SET phase='BOWL_DELIVERY',runs=?,wickets=?,over_no=?,ball_no=?,
        delivery=NULL,bowl_number=NULL,shot=NULL,batter_number=NULL,updated_at=? WHERE match_code=?""",
        (runs, wickets, overs, balls, datetime.now(timezone.utc).isoformat(), code))
    db.commit()
    if not wide:
        batter_row=db.execute('SELECT full_name FROM players WHERE match_code=? AND user_id=?',(code,state['batting_id'])).fetchone()
        if batter_row:
            db.execute('INSERT INTO player_stats(user_id,display_name) VALUES(?,?) ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name',(state['batting_id'],batter_row['full_name']))
            db.execute('UPDATE player_stats SET runs=runs+?,balls=balls+1,fours=fours+?,sixes=sixes+?,highest_score=MAX(highest_score,?),xp=xp+? WHERE user_id=?',
                       (0 if batter_number==bowl_number else batter_number,1 if batter_number==4 and batter_number!=bowl_number else 0,1 if batter_number==6 and batter_number!=bowl_number else 0,runs,1+max(0,batter_number),state['batting_id']))
            if batter_number==bowl_number:
                db.execute('INSERT INTO player_stats(user_id,display_name) VALUES(?,?) ON CONFLICT(user_id) DO NOTHING',(state['bowling_id'],player_name(code,state['bowling_id'])))
                db.execute('UPDATE player_stats SET wickets=wickets+1,xp=xp+20 WHERE user_id=?',(state['bowling_id'],))
            db.commit()
    shot_gif_sent = await send_action_gif(context, match["chat_id"], "wide" if wide else f"{shot}_{batter_number}")
    if not shot_gif_sent and not wide:
        shot_gif_sent = await send_action_gif(context, match["chat_id"], shot)
    if not shot_gif_sent and not wide:
        fallback_action = "wicket" if "WICKET" in result else (
            "six" if batter_number == 6 else "four" if batter_number == 4 else
            "dot" if batter_number == bowl_number else None
        )
        if fallback_action:
            await send_action_gif(context, match["chat_id"], fallback_action)

    await context.bot.send_message(match["chat_id"],
        f"🏏 BALL RESULT\n━━━━━━━━━━━━━━━━━━\n"
        f"🎯 {bowl_name}: {dict(DELIVERIES).get(state['delivery'], state['delivery'])}\n"
        + ("" if wide else f"🏏 {bat_name}: {SHOT_LABELS.get(shot, 'Normal Play' if shot == 'standard' else shot)} — {batter_number}\n\n")
        + f"{result}\n📊 SCORE: {runs}" + ("" if match["mode"] == "solo" else f"/{wickets}") + f"\n⏱️ OVERS: {overs}.{balls}")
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
            await msg.reply_text("✅ Delivery locked. Return to the match group.")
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
        await q.edit_message_text("✅ Ball Delivered! Return to group!")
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
        await q.edit_message_text(f"🏏 {allowed[shot]} selected for {number} runs!")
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
            f"🏆 Toss Winner: {winner['full_name']}\n\n"
            "Winner, choose Bat or Bowl:",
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
            f"👑 Toss Winner: {winner['full_name']}\n"
            f"✅ Decision: {decision.upper()}\n\n{detail}\n\n"
            "🏟️ Match setup is ready. Starting the first delivery..."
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
    state = db.execute(
        "SELECT batting_team,bowling_team FROM team_selections WHERE match_code=?",
        (match["code"],)
    ).fetchone()
    if not state:
        await update.message.reply_text("❌ Team line-up is not ready. Use /teams.")
        return
    team = state["batting_team"] if role == "bat" else state["bowling_team"]
    number = int(context.args[0])
    player = db.execute(
        "SELECT * FROM match_team_players WHERE match_code=? AND team=? AND slot=?",
        (match["code"], team, number)
    ).fetchone()
    if not player:
        await update.message.reply_text(
            f"❌ Team {team} has no Player {number}. Check /teams."
        )
        return
    column = "batting_player_id" if role == "bat" else "bowling_player_id"
    db.execute(f"UPDATE team_selections SET {column}=? WHERE match_code=?",
               (player["user_id"], match["code"]))
    state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (match["code"],)).fetchone()
    if state and state["phase"] in ("BOWL_DELIVERY", "BAT_SHOT"):
        state_column = "batting_id" if role == "bat" else "bowling_id"
        db.execute(f"UPDATE innings_state SET {state_column}=? WHERE match_code=?",
                   (player["user_id"], match["code"]))
    db.commit()
    role_label = "BATTER" if role == "bat" else "BOWLER"
    await update.message.reply_text(
        f"✅ {role_label} SELECTED\nTeam {team} — Player {number}: {player['full_name']}"
    )


async def bat_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await select_team_player(update, context, "bat")


async def bowl_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await select_team_player(update, context, "bowl")


async def extend_lobby(update: Update, context: ContextTypes.DEFAULT_TYPE):
    match = active_match_in_chat(update.effective_chat.id)
    if not match or match["status"] != "LOBBY":
        await update.message.reply_text("❌ No waiting arena to extend.")
        return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("❌ Only the arena Host can use /extend.")
        return

    now = datetime.now(timezone.utc)
    expiry = now + timedelta(seconds=30)
    if match["expires_at"]:
        try:
            old_expiry = datetime.fromisoformat(match["expires_at"])
            expiry = max(now, old_expiry) + timedelta(seconds=30)
        except Exception:
            pass
    db.execute("UPDATE matches SET expires_at=? WHERE code=?", (expiry.isoformat(), match["code"]))
    db.commit()
    await refresh_lobby_message(context, get_match(match["code"]))
    await update.message.reply_text("➕ Waiting time extended by 30 seconds.")

async def end_match(update: Update, context: ContextTypes.DEFAULT_TYPE):
    match = active_match_in_chat(update.effective_chat.id)
    if not match:
        await update.message.reply_text("❌ No active arena in this group.")
        return
    if not (is_host(match, update.effective_user.id) or await is_gif_admin(update, context)):
        await update.message.reply_text("❌ Host or group admin permission required.")
        return
    db.execute("UPDATE matches SET status='ENDED', expires_at=NULL WHERE code=?", (match["code"],))
    db.commit()
    award_host_points(match["code"])
    await update.message.reply_text(
        "🏆 NT ARENA\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "⚔️ MATCH ENDED\n"
        "🏏 ARENA CLOSED — GROUP UNLOCKED"
    )

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args and context.args[0].startswith("bowl_"):
        code = context.args[0][5:].upper()
        state = db.execute("SELECT * FROM innings_state WHERE match_code=?", (code,)).fetchone()
        if state and state["phase"] == "BOWL_DELIVERY" and state["bowling_id"] == update.effective_user.id:
            await update.message.reply_text(
                "🏏 NT CRICKET BOT\nYou are the active bowler. Choose your delivery:",
                reply_markup=action_keyboard("delivery", code, DELIVERIES, "delivery"))
            return
        await update.message.reply_text("No active bowling turn was found for you.")
        return
    await update.message.reply_text(
        "🏏 NT CRICKET BOT\n\nUse /newgame to start a new arena.\nUse /help to view commands."
    )

async def change_host(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target_user = update.message.reply_to_message.from_user if update.message.reply_to_message else None
    target = safe_username(context.args[0]) if context.args else ""
    if not target and not target_user:
        await update.message.reply_text("Reply to a joined player's message with /change_host, or use /change_host @username.")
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
    player = (db.execute("SELECT * FROM players WHERE match_code=? AND user_id=?", (match["code"],target_user.id)).fetchone()
              if target_user else db.execute("SELECT * FROM players WHERE match_code=? AND lower(username)=?", (match["code"], target)).fetchone())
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
    match = active_match_in_chat(update.effective_chat.id)
    if not match:
        await update.message.reply_text("❌ No active arena in this group.")
        return
    if not is_host(match, update.effective_user.id):
        await update.message.reply_text("❌ Only the arena Host can use this command.")
        return

    if action == "stop":
        if match["status"] == "PAUSED":
            await update.message.reply_text("⏸ Arena is already paused.")
            return
        new_status = "PAUSED"
    else:
        if match["status"] != "PAUSED":
            await update.message.reply_text("❌ Arena is not paused.")
            return
        new_status = "RUNNING"

    db.execute("UPDATE matches SET status=? WHERE code=?", (new_status, match["code"]))
    db.commit()
    await refresh_lobby_message(context, get_match(match["code"]))
    await update.message.reply_text("⏸ Match paused." if action == "stop" else "▶️ Match resumed.")

async def stop_match(update, context):
    await match_control(update, context, "stop")

async def resume_match(update, context):
    await match_control(update, context, "resume")

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "🏏 NT CRICKET BOT — ALL COMMANDS\n"
        "━━━━━━━━━━━━━━━━━━\n\n"
        "🎮 MATCH COMMANDS\n"
        "/newgame — Create a new match\n"
        "/join — Join the active lobby\n"
        "/extend — Add 30 seconds to lobby (Host)\n"
        "/end — End the match (Host/Admin)\n"
        "/stop_match — Pause the match (Host)\n"
        "/resume_match — Resume the match (Host)\n"
        "/change_host @username — Change match host\n\n"
        "👥 TEAM COMMANDS\n"
        "/teams — Show Team A and Team B line-ups\n"
        "/start_match — Host starts Team Match (4+ each)\n"
        "/add_a / /add_b — Host adds replied player to a team\n"
        "/change_captain A/B — Host changes captain by reply\n"
        "/bat N — Select Player N from batting team (Host)\n"
        "/bowl N — Select Player N from bowling team (Host)\n\n"
        "🎞️ GIF ADMIN COMMANDS\n"
        "/setgif ACTION — Start adding GIFs for an action\n"
        "/donegif — Finish adding GIFs\n"
        "/giflist — Show saved GIF actions\n"
        "/removegif ACTION — Remove GIFs for an action\n"
        "/cleargif ACTION — Clear all GIFs for an action\n\n"
        "/help — Show this command list\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Note: GIF commands are for bot admins. Some match commands work only for the Host."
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
    # Bowling action GIFs
    "fast": "Fast Ball bowling action",
    "yorker": "Yorker bowling action",
    "bouncer": "Bouncer bowling action",
    "swing": "Swing bowling action",
    "spin": "Spin bowling action",
    "slower": "Slower Ball bowling action",
    # Batting shot GIFs
    "helicopter": "Helicopter Shot",
    "drive": "Drive Shot",
    "pull": "Pull Shot",
    "cut": "Cut Shot",
    "sweep": "Sweep Shot",
    "lofted": "Lofted Shot",
    "defensive": "Defensive Shot",
    "cover_drive": "Cover Drive — Four",
    "square_cut": "Square Cut — Four",
    "late_cut": "Late Cut — Four",
    "flick": "Flick Shot — Four",
    "straight_drive": "Straight Drive",
    "upper_cut": "Upper Cut — Six",
    "switch_hit": "Switch Hit — Six",
    "sweep_backward_square": "Sweep over Backward Square Leg — Six",
    "drive_6": "Drive — Six", "drive_5": "Drive — Five", "drive_4": "Drive — Four", "drive_3": "Drive — Three", "drive_2": "Drive — Two", "drive_1": "Drive — One",
    "helicopter_6": "Helicopter — Six", "helicopter_5": "Helicopter — Five", "helicopter_4": "Helicopter — Four", "helicopter_3": "Helicopter — Three", "helicopter_2": "Helicopter — Two", "helicopter_1": "Helicopter — One",
    "pull_6": "Pull — Six", "pull_5": "Pull — Five", "pull_4": "Pull — Four", "pull_3": "Pull — Three", "pull_2": "Pull — Two", "pull_1": "Pull — One",
    "cut_6": "Cut — Six", "cut_5": "Cut — Five", "cut_4": "Cut — Four", "cut_3": "Cut — Three", "cut_2": "Cut — Two", "cut_1": "Cut — One",
    "sweep_6": "Sweep — Six", "sweep_5": "Sweep — Five", "sweep_4": "Sweep — Four", "sweep_3": "Sweep — Three", "sweep_2": "Sweep — Two", "sweep_1": "Sweep — One",
    "lofted_6": "Lofted — Six", "lofted_5": "Lofted — Five", "lofted_4": "Lofted — Four", "lofted_3": "Lofted — Three", "lofted_2": "Lofted — Two", "lofted_1": "Lofted — One",
}

def normalize_gif_action(action):
    return (action or "").strip().lower().replace("-", "_").replace(" ", "_")

async def is_gif_admin(update, context):
    """Allow bot owner (BOT_OWNER_ID) or Telegram chat administrators."""
    user = update.effective_user
    owner_id = os.getenv("BOT_OWNER_ID", "8572442396").strip()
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
    if count >= 5:
        await update.message.reply_text(
            f"⚠️ `{action}` already has 5 media clips. Use /removegif {action} or /cleargif {action} first.",
            parse_mode="Markdown"
        )
        return
    context.user_data["pending_gif_action"] = action
    await update.message.reply_text(
        f"🎬 Send the GIF for **{GIF_ACTIONS[action]}** now.\\n"
        f"Saved: {count}/5. You can add up to {5-count} more.",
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
    video = update.message.video
    if not animation and not video:
        await update.message.reply_text("❌ Send a Telegram GIF or MP4 video clip.")
        return
    media = animation or video
    media_type = "animation" if animation else "video"
    count = db.execute(
        "SELECT COUNT(*) FROM action_gifs WHERE action=?", (action,)
    ).fetchone()[0]
    if count >= 5:
        context.user_data.pop("pending_gif_action", None)
        await update.message.reply_text("⚠️ This action already has 5 media clips.")
        return
    db.execute(
        "INSERT INTO action_gifs(action,file_id,added_by,added_at,media_type) VALUES(?,?,?,?,?)",
        (action, media.file_id, update.effective_user.id, datetime.now(timezone.utc).isoformat(), media_type)
    )
    db.commit()
    count += 1
    if count >= 5:
        context.user_data.pop("pending_gif_action", None)
        await update.message.reply_text(f"✅ Media saved for {GIF_ACTIONS[action]}. Collection is full (5/5).")
    else:
        await update.message.reply_text(
            f"✅ GIF saved for {GIF_ACTIONS[action]} ({count}/5).\\n"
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
        "SELECT file_id,media_type FROM action_gifs WHERE action=?", (action,)
    ).fetchall()
    if not rows:
        return False
    selected = random.choice(rows)
    if selected["media_type"] == "video":
        await context.bot.send_video(chat_id=chat_id, video=selected["file_id"])
    else:
        await context.bot.send_animation(chat_id=chat_id, animation=selected["file_id"])
    return True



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
    CREATE TABLE IF NOT EXISTS host_points (
      user_id INTEGER PRIMARY KEY, display_name TEXT NOT NULL,
      points INTEGER NOT NULL DEFAULT 0, matches_hosted INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS drs_reviews (
      match_code TEXT NOT NULL, team TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY(match_code,team)
    );
    CREATE TABLE IF NOT EXISTS match_penalties (match_code TEXT PRIMARY KEY, penalty_count INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE IF NOT EXISTS host_awards (match_code TEXT PRIMARY KEY, host_id INTEGER NOT NULL, points INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS drs_requests (
      match_code TEXT PRIMARY KEY, requester_id INTEGER NOT NULL,
      team TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'PENDING',
      created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS player_stats (
      user_id INTEGER PRIMARY KEY, display_name TEXT NOT NULL,
      matches INTEGER NOT NULL DEFAULT 0, runs INTEGER NOT NULL DEFAULT 0,
      wickets INTEGER NOT NULL DEFAULT 0, fours INTEGER NOT NULL DEFAULT 0,
      sixes INTEGER NOT NULL DEFAULT 0, balls INTEGER NOT NULL DEFAULT 0,
      highest_score INTEGER NOT NULL DEFAULT 0, xp INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS auction_bids (
      id INTEGER PRIMARY KEY AUTOINCREMENT, tournament_code TEXT NOT NULL,
      user_id INTEGER NOT NULL, team_name TEXT NOT NULL, bid_amount INTEGER NOT NULL,
      bid_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS tournament_results (
      tournament_code TEXT NOT NULL, match_code TEXT NOT NULL,
      team_a TEXT NOT NULL, team_b TEXT NOT NULL, winner TEXT,
      runs_a INTEGER NOT NULL DEFAULT 0, runs_b INTEGER NOT NULL DEFAULT 0,
      overs_a REAL NOT NULL DEFAULT 0, overs_b REAL NOT NULL DEFAULT 0,
      result_type TEXT NOT NULL DEFAULT 'PLAYED',
      PRIMARY KEY(tournament_code,match_code)
    );
    CREATE TABLE IF NOT EXISTS tournament_fixtures (
      tournament_code TEXT NOT NULL, match_code TEXT NOT NULL,
      round_no INTEGER NOT NULL, team_a TEXT NOT NULL, team_b TEXT NOT NULL,
      status TEXT NOT NULL DEFAULT 'SCHEDULED', winner TEXT,
      PRIMARY KEY(tournament_code,match_code)
    );
    CREATE TABLE IF NOT EXISTS tournament_substitutions (
      tournament_code TEXT NOT NULL, team_name TEXT NOT NULL,
      original_id INTEGER NOT NULL, replacement_id INTEGER NOT NULL,
      kind TEXT NOT NULL, created_at TEXT NOT NULL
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
    if t['mode'] != 'NORMAL':
        await update.message.reply_text("❌ Normal team creation is disabled in Auction tournaments. Teams are formed through auction.")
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
    await update.message.reply_text(f"✅ Team **{team}** is ready in {t['name']}.", parse_mode='Markdown')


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



# ---------------- NT ARENA EXTENDED FEATURES ----------------
BOT_OWNER_ID = 8572442396

def _ensure_host_points_schema():
    db.execute("CREATE TABLE IF NOT EXISTS host_points(user_id INTEGER PRIMARY KEY,display_name TEXT NOT NULL,points INTEGER NOT NULL DEFAULT 0,matches_hosted INTEGER NOT NULL DEFAULT 0)")
    db.commit()

def award_host_points(match_code):
    match=get_match(match_code)
    if not match or not match['host_id']:
        return
    if db.execute('SELECT 1 FROM host_awards WHERE match_code=?',(match_code,)).fetchone():
        return
    penalty=db.execute('SELECT penalty_count FROM match_penalties WHERE match_code=?',(match_code,)).fetchone()
    points=15 if penalty and penalty['penalty_count']>0 else 25
    name=match['host_name'] or match['creator_name']
    db.execute('INSERT INTO host_points(user_id,display_name,points,matches_hosted) VALUES(?,?,?,1) ON CONFLICT(user_id) DO UPDATE SET display_name=excluded.display_name,points=host_points.points+excluded.points,matches_hosted=host_points.matches_hosted+1',(match['host_id'],name,points))
    db.execute('INSERT INTO host_awards(match_code,host_id,points) VALUES(?,?,?)',(match_code,match['host_id'],points))
    db.commit()

async def drs_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    match = active_match_in_chat(update.effective_chat.id)
    if not match or match['status'] != 'RUNNING' or match['mode'] not in ('one','team'):
        await update.message.reply_text('❌ DRS is available only during a running 1v1 or Team match.')
        return
    state = db.execute('SELECT * FROM innings_state WHERE match_code=?',(match['code'],)).fetchone()
    if not state or state['wickets'] < 1:
        await update.message.reply_text('❌ DRS can be requested only immediately after a wicket.')
        return
    if match['mode']=='team':
        row=db.execute('SELECT batting_team FROM team_selections WHERE match_code=?',(match['code'],)).fetchone()
        team=row['batting_team'] if row else 'A'
    else:
        team='A' if state['innings']==1 else 'B'
    used=db.execute('SELECT used FROM drs_reviews WHERE match_code=? AND team=?',(match['code'],team)).fetchone()
    if used and used['used']>=2:
        await update.message.reply_text(f'❌ Team {team} has used both DRS reviews.')
        return
    if db.execute("SELECT 1 FROM drs_requests WHERE match_code=? AND status='PENDING'",(match['code'],)).fetchone():
        await update.message.reply_text('A DRS review is already pending.')
        return
    db.execute('INSERT OR REPLACE INTO drs_requests(match_code,requester_id,team,status,created_at) VALUES(?,?,?,\'PENDING\',?)',
               (match['code'],update.effective_user.id,team,datetime.now(timezone.utc).isoformat()))
    db.commit()
    await update.message.reply_text('📺 DRS REQUEST SENT. Host will review the decision.')
    try:
        await context.bot.send_message(match['host_id'],
            f'📺 DRS request in match {match["code"]} from Team {team}.\n'
            f'Current wicket count: {state["wickets"]}.\nUse /drs_review out or /drs_review notout in the match group.')
    except Exception:
        pass

async def drs_review_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    match=active_match_in_chat(update.effective_chat.id)
    if not match or not is_host(match,update.effective_user.id):
        await update.message.reply_text('❌ Only the match Host can decide a DRS review.')
        return
    req=db.execute("SELECT * FROM drs_requests WHERE match_code=? AND status='PENDING'",(match['code'],)).fetchone()
    if not req or len(context.args)!=1 or context.args[0].lower() not in ('out','notout'):
        await update.message.reply_text('Usage: /drs_review out OR /drs_review notout')
        return
    decision=context.args[0].lower()
    db.execute('INSERT INTO drs_reviews(match_code,team,used) VALUES(?,?,1) ON CONFLICT(match_code,team) DO UPDATE SET used=used+1',(match['code'],req['team']))
    db.execute('UPDATE drs_requests SET status=? WHERE match_code=?',('UPHELD' if decision=='out' else 'REVERSED',match['code']))
    if decision=='notout':
        db.execute('UPDATE innings_state SET wickets=MAX(0,wickets-1),phase=\'BOWL_DELIVERY\',updated_at=? WHERE match_code=?',
                   (datetime.now(timezone.utc).isoformat(),match['code']))
    db.commit()
    await update.message.reply_text(f'📺 DRS RESULT: {decision.upper()}\nTeam {req["team"]} reviews remaining: {max(0,2-db.execute("SELECT used FROM drs_reviews WHERE match_code=? AND team=?",(match["code"],req["team"]).fetchone()[0]) )}/2')

async def host_top_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _ensure_host_points_schema()
    rows=db.execute('SELECT * FROM host_points ORDER BY points DESC,matches_hosted DESC,display_name LIMIT 7').fetchall()
    if not rows:
        await update.message.reply_text('🏆 HOST TOP 7\nNo completed hosted matches yet.')
        return
    lines=['🏆 NT ARENA — HOST TOP 7','━━━━━━━━━━━━━━━━━━']
    for i,r in enumerate(rows,1): lines.append(f'{i}. {r["display_name"]} — {r["points"]} pts')
    uid=update.effective_user.id
    own=db.execute('SELECT * FROM host_points WHERE user_id=?',(uid,)).fetchone()
    if own and all(x['user_id']!=uid for x in rows):
        rank=db.execute('SELECT COUNT(*)+1 FROM host_points WHERE points>?',(own['points'],)).fetchone()[0]
        lines += ['',f'Your rank: #{rank}',f'Your points: {own["points"]}']
    await update.message.reply_text('\n'.join(lines))

async def my_stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    _ensure_host_points_schema()
    uid=update.effective_user.id
    r=db.execute('SELECT * FROM player_stats WHERE user_id=?',(uid,)).fetchone()
    if not r:
        await update.message.reply_text('📊 PLAYER PROFILE\nNo recorded match statistics yet.')
        return
    level_names=['Bronze','Silver','Gold','Diamond','Master']
    level=min(4,r['xp']//500)
    await update.message.reply_text(
        f'🏏 NT ARENA PLAYER PROFILE\n━━━━━━━━━━━━━━━━━━\n{r["display_name"]}\n'
        f'Level: {level_names[level]} | XP: {r["xp"]}\nMatches: {r["matches"]}\n'
        f'Runs: {r["runs"]} | Wickets: {r["wickets"]}\nFours: {r["fours"]} | Sixes: {r["sixes"]}\n'
        f'Highest score: {r["highest_score"]}')

async def tour_sub_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t=current_tournament(context.args[0] if len(context.args)>2 else None)
    if not t or not tournament_admin(t,update.effective_user.id):
        await update.message.reply_text('❌ Tournament Host/Committee permission required.'); return
    if not update.message.reply_to_message or len(context.args)<1:
        await update.message.reply_text('Reply to the incoming substitute and use /tour_sub TEAM_NAME [TOURNAMENT_ID].'); return
    team=context.args[0]; new=update.message.reply_to_message.from_user
    old=db.execute('SELECT * FROM tournament_registrations WHERE tournament_code=? AND lower(team_name)=lower(?) ORDER BY registered_at LIMIT 1',(t['code'],team)).fetchone()
    if not old:
        await update.message.reply_text('❌ No registered player found in that team.'); return
    db.execute('INSERT INTO tournament_substitutions VALUES(?,?,?,?,?,?)',(t['code'],team,old['user_id'],new.id,'TEMP',datetime.now(timezone.utc).isoformat()))
    db.commit(); await update.message.reply_text(f'✅ Temporary substitute recorded for Team {team}: {new.full_name}.')

async def tour_replacement_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t=current_tournament(context.args[0] if len(context.args)>3 else None)
    if not t or not tournament_admin(t,update.effective_user.id):
        await update.message.reply_text('❌ Tournament Host/Committee permission required.'); return
    if not update.message.reply_to_message or len(context.args)<1:
        await update.message.reply_text('Reply to replacement player: /tour_replacement TEAM_NAME'); return
    team=context.args[0]; new=update.message.reply_to_message.from_user
    old=db.execute('SELECT * FROM tournament_registrations WHERE tournament_code=? AND lower(team_name)=lower(?) ORDER BY registered_at LIMIT 1',(t['code'],team)).fetchone()
    if not old:
        await update.message.reply_text('❌ No registered player found in that team.'); return
    db.execute('UPDATE tournament_registrations SET user_id=?,display_name=?,username=? WHERE tournament_code=? AND user_id=?',
               (new.id,display_name(new),new.username,t['code'],old['user_id']))
    db.execute('INSERT INTO tournament_substitutions VALUES(?,?,?,?,?,?)',(t['code'],team,old['user_id'],new.id,'PERMANENT',datetime.now(timezone.utc).isoformat()))
    db.commit(); await update.message.reply_text(f'✅ Permanent replacement recorded for Team {team}: {display_name(new)}.')

async def tour_bid_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t=current_tournament(context.args[0] if len(context.args)>2 else None)
    if not t or t['mode']!='AUCTION' or not tournament_admin(t,update.effective_user.id):
        await update.message.reply_text('❌ Auction Host/Committee permission required.'); return
    if not update.message.reply_to_message or len(context.args)<2 or not context.args[-1].isdigit():
        await update.message.reply_text('Reply to a registered auction player: /tour_bid TEAM_NAME AMOUNT'); return
    team=' '.join(context.args[:-1]); amount=int(context.args[-1]); player=update.message.reply_to_message.from_user
    reg=db.execute('SELECT 1 FROM tournament_registrations WHERE tournament_code=? AND user_id=?',(t['code'],player.id)).fetchone()
    tm=db.execute('SELECT purse FROM tournament_teams WHERE tournament_code=? AND lower(team_name)=lower(?)',(t['code'],team)).fetchone()
    if not reg or not tm or amount<=0 or amount>tm['purse']:
        await update.message.reply_text('❌ Player/team not found or bid exceeds remaining purse.'); return
    db.execute('INSERT INTO auction_bids(tournament_code,user_id,team_name,bid_amount,bid_at) VALUES(?,?,?,?,?)',(t['code'],player.id,team,amount,datetime.now(timezone.utc).isoformat()))
    db.commit(); await update.message.reply_text(f'🔨 Bid recorded: {display_name(player)} — {team} — {amount:,}. Use /tour_sold TEAM_NAME AMOUNT to confirm sale.')

async def tour_sold_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t=current_tournament(context.args[0] if len(context.args)>2 else None)
    if not t or t['mode']!='AUCTION' or not tournament_admin(t,update.effective_user.id):
        await update.message.reply_text('❌ Auction Host/Committee permission required.'); return
    if len(context.args)<2 or not context.args[-1].isdigit():
        await update.message.reply_text('Usage: /tour_sold TEAM_NAME AMOUNT (reply to player)'); return
    if not update.message.reply_to_message: await update.message.reply_text('Reply to the player message.'); return
    team=' '.join(context.args[:-1]); amount=int(context.args[-1]); u=update.message.reply_to_message.from_user
    bid=db.execute('SELECT MAX(bid_amount) m FROM auction_bids WHERE tournament_code=? AND user_id=? AND lower(team_name)=lower(?)',(t['code'],u.id,team)).fetchone()['m']
    tm=db.execute('SELECT purse FROM tournament_teams WHERE tournament_code=? AND lower(team_name)=lower(?)',(t['code'],team)).fetchone()
    if bid is None or bid!=amount or not tm or amount>tm['purse']:
        await update.message.reply_text('❌ Sale must match a recorded bid and remain within purse.'); return
    db.execute('UPDATE tournament_teams SET purse=purse-? WHERE tournament_code=? AND lower(team_name)=lower(?)',(amount,t['code'],team))
    db.execute('UPDATE tournament_registrations SET team_name=? WHERE tournament_code=? AND user_id=?',(team,t['code'],u.id))
    db.commit(); await update.message.reply_text(f'🔨 SOLD! {display_name(u)} → {team} for {amount:,}.')

async def tour_fixtures_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t=current_tournament(context.args[0] if context.args else None)
    if not t or not tournament_admin(t,update.effective_user.id): await update.message.reply_text('❌ Tournament Host/Committee permission required.'); return
    teams=[r['team_name'] for r in db.execute('SELECT team_name FROM tournament_teams WHERE tournament_code=? ORDER BY team_name',(t['code'],)).fetchall()]
    if len(teams)<2: await update.message.reply_text('❌ At least two teams are required.'); return
    fmt=(context.args[1].upper() if len(context.args)>1 else 'LEAGUE')
    db.execute('DELETE FROM tournament_fixtures WHERE tournament_code=?',(t['code'],))
    n=1; round_no=1
    if fmt=='LEAGUE':
        for i in range(len(teams)):
            for j in range(i+1,len(teams)):
                code=f'{t["code"]}-{n:02d}'; db.execute('INSERT INTO tournament_fixtures VALUES(?,?,?,?,?,?,NULL)',(t['code'],code,round_no,teams[i],teams[j],'SCHEDULED')); n+=1
    elif fmt=='KNOCKOUT':
        for i in range(0,len(teams)-1,2):
            code=f'{t["code"]}-R1-{n:02d}'; db.execute('INSERT INTO tournament_fixtures VALUES(?,?,?,?,?,?,NULL)',(t['code'],code,round_no,teams[i],teams[i+1],'SCHEDULED')); n+=1
    else: await update.message.reply_text('Format must be LEAGUE or KNOCKOUT.'); db.rollback(); return
    db.commit()
    rows=db.execute('SELECT * FROM tournament_fixtures WHERE tournament_code=? ORDER BY round_no,match_code',(t['code'],)).fetchall()
    await update.message.reply_text('🏆 FIXTURES\n'+'\n'.join(f'{r["match_code"]}: {r["team_a"]} vs {r["team_b"]}' for r in rows))

async def tour_result_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t=current_tournament(context.args[0] if len(context.args)>4 else None)
    if not t or not tournament_admin(t,update.effective_user.id): await update.message.reply_text('❌ Tournament Host/Committee permission required.'); return
    if len(context.args)<4: await update.message.reply_text('Usage: /tour_result MATCH_CODE TEAM_A_RUNS TEAM_B_RUNS TEAM_A_OVERS TEAM_B_OVERS'); return
    try: code=context.args[0]; ra,rb=int(context.args[1]),int(context.args[2]); oa,ob=float(context.args[3]),float(context.args[4])
    except (ValueError,IndexError): await update.message.reply_text('Invalid result values.'); return
    f=db.execute('SELECT * FROM tournament_fixtures WHERE tournament_code=? AND match_code=?',(t['code'],code)).fetchone()
    if not f: await update.message.reply_text('❌ Fixture not found.'); return
    winner=f['team_a'] if ra>rb else f['team_b'] if rb>ra else None
    db.execute('INSERT OR REPLACE INTO tournament_results VALUES(?,?,?,?,?,?,?,?,?,?)',(t['code'],code,f['team_a'],f['team_b'],winner,ra,rb,oa,ob,'PLAYED'))
    db.execute('UPDATE tournament_fixtures SET status=\'COMPLETED\',winner=? WHERE tournament_code=? AND match_code=?',(winner,t['code'],code))
    db.commit(); await update.message.reply_text('✅ Tournament result saved. Use /tour_table to view standings.')

async def tour_table_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    t=current_tournament(context.args[0] if context.args else None)
    if not t: await update.message.reply_text('❌ Tournament not found.'); return
    teams=db.execute('SELECT team_name FROM tournament_teams WHERE tournament_code=? ORDER BY team_name',(t['code'],)).fetchall()
    lines=['🏆 POINTS TABLE','TEAM | P | W | T | L | PTS | NRR']
    for tm in teams:
        name=tm['team_name']; rr=db.execute('SELECT * FROM tournament_results WHERE tournament_code=? AND (team_a=? OR team_b=?)',(t['code'],name,name)).fetchall()
        played=len(rr); wins=sum(1 for x in rr if x['winner']==name); ties=sum(1 for x in rr if x['winner'] is None)
        runs_for=runs_against=overs_for=overs_against=0.0
        for x in rr:
            if x['team_a']==name: runs_for+=x['runs_a']; runs_against+=x['runs_b']; overs_for+=x['overs_a']; overs_against+=x['overs_b']
            else: runs_for+=x['runs_b']; runs_against+=x['runs_a']; overs_for+=x['overs_b']; overs_against+=x['overs_a']
        nrr=(runs_for/overs_for-runs_against/overs_against) if overs_for and overs_against else 0.0
        lines.append(f'{name} | {played} | {wins} | {ties} | {played-wins-ties} | {wins*2+ties} | {nrr:+.3f}')
    await update.message.reply_text('\n'.join(lines))

async def backup_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id!=BOT_OWNER_ID: await update.message.reply_text('❌ Owner only.'); return
    import tempfile, shutil
    db.commit()
    target=f'nt_arena_backup_{datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")}.db'
    backup=sqlite3.connect(target)
    db.backup(backup); backup.close()
    with open(target,'rb') as f: await context.bot.send_document(chat_id=BOT_OWNER_ID,document=f,filename=target,caption='NT ARENA database backup')
    os.remove(target)


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing. Add it in GitHub Secrets.")
    init_db()
    init_tournament_db()
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("newtournament", new_tournament_cmd))
    app.add_handler(CommandHandler("reg_auction", reg_auction_cmd))
    app.add_handler(CommandHandler("tour_team", tour_team_cmd))
    app.add_handler(CommandHandler("tour_add", tour_add_cmd))
    app.add_handler(CommandHandler("tour_committee", tour_committee_cmd))
    app.add_handler(CommandHandler("tour_info", tour_info_cmd))
    app.add_handler(CommandHandler("tour_close", tour_close_cmd))
    app.add_handler(CommandHandler("drs", drs_cmd))
    app.add_handler(CommandHandler("drs_review", drs_review_cmd))
    app.add_handler(CommandHandler("host_top", host_top_cmd))
    app.add_handler(CommandHandler("mystats", my_stats_cmd))
    app.add_handler(CommandHandler("tour_sub", tour_sub_cmd))
    app.add_handler(CommandHandler("tour_replacement", tour_replacement_cmd))
    app.add_handler(CommandHandler("tour_bid", tour_bid_cmd))
    app.add_handler(CommandHandler("tour_sold", tour_sold_cmd))
    app.add_handler(CommandHandler("tour_fixtures", tour_fixtures_cmd))
    app.add_handler(CommandHandler("tour_result", tour_result_cmd))
    app.add_handler(CommandHandler("tour_table", tour_table_cmd))
    app.add_handler(CommandHandler("backup", backup_cmd))
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("newgame", newmatch))
    app.add_handler(CommandHandler("join", join_command))
    app.add_handler(CommandHandler("teams", teams_cmd))
    app.add_handler(CommandHandler("start_match", start_match_cmd))
    app.add_handler(CommandHandler("add_a", add_a_cmd))
    app.add_handler(CommandHandler("add_b", add_b_cmd))
    app.add_handler(CommandHandler("change_captain", change_captain))
    app.add_handler(CommandHandler("bat", bat_cmd))
    app.add_handler(CommandHandler("bowl", bowl_cmd))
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
    app.add_handler(MessageHandler(filters.ANIMATION | filters.VIDEO, receive_gif))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, receive_game_number))
    app.add_handler(CallbackQueryHandler(callback_router))
    log.info("NT Cricket Bot started.")
    async def post_init(application):
        # Show the complete command list in Telegram's slash-command menu.
        commands = [
            BotCommand("newtournament", "Create Normal or Auction tournament"),
            BotCommand("reg_auction", "Register as an auction player"),
            BotCommand("tour_team", "Create a Normal tournament team"),
            BotCommand("tour_add", "Register a player to a Normal team"),
            BotCommand("tour_committee", "Add a tournament committee member"),
            BotCommand("tour_info", "View tournament details"),
            BotCommand("tour_close", "Close tournament registration"),
            BotCommand("drs", "Request DRS after a wicket"),
            BotCommand("drs_review", "Host decides DRS review"),
            BotCommand("host_top", "Host Top 7 leaderboard"),
            BotCommand("mystats", "View player statistics and level"),
            BotCommand("tour_fixtures", "Generate tournament fixtures"),
            BotCommand("tour_result", "Record tournament result"),
            BotCommand("tour_table", "View points table and NRR"),
            BotCommand("tour_bid", "Record auction bid"),
            BotCommand("tour_sold", "Confirm auction sale"),
            BotCommand("tour_sub", "Register temporary substitute"),
            BotCommand("tour_replacement", "Register permanent replacement"),
            BotCommand("backup", "Owner database backup"),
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
