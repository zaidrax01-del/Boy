"""
Advanced Telegram Group Management Bot
Supports both Main Bot (Help + Add to Group) and Community Bot (Help + Configure)
Environment variables:
    BOT_TOKEN: your bot token (required)
    BOT_TYPE: 'main' or 'community' (default: main)
"""

import os
import logging
import asyncio
import random
from datetime import datetime, timedelta
from collections import defaultdict
from typing import Optional, Tuple

import aiosqlite
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ChatMember, Chat, User
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application, CommandHandler, MessageHandler, filters,
    CallbackQueryHandler, ContextTypes
)
from telegram.error import TelegramError

# -------------------- Configuration --------------------
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise ValueError("No BOT_TOKEN environment variable set")

BOT_TYPE = os.getenv("BOT_TYPE", "main")          # 'main' or 'community'
DATABASE = "bot_data.db"
FLOOD_WINDOW = 5                                   # seconds
FLOOD_TRIGGER = 3                                   # identical messages in window
MUTE_DURATION = 60                                  # seconds for flood auto‑mute
CAPTCHA_TIMEOUT = 30                                # seconds
MAX_WARNINGS = 3                                     # auto‑mute after this many warns
WARN_EXPIRY = 24 * 3600                              # warnings expire after 24h

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# -------------------- Database Helpers --------------------
async def init_db():
    async with aiosqlite.connect(DATABASE) as db:
        # Groups settings
        await db.execute('''
            CREATE TABLE IF NOT EXISTS groups (
                group_id INTEGER PRIMARY KEY,
                welcome_message TEXT,
                welcome_image_id TEXT,
                flood_limit INTEGER DEFAULT 5,
                mute_time INTEGER DEFAULT 60,
                captcha_enabled INTEGER DEFAULT 1
            )
        ''')
        # Filters (trigger -> response)
        await db.execute('''
            CREATE TABLE IF NOT EXISTS filters (
                group_id INTEGER,
                trigger TEXT,
                response TEXT,
                PRIMARY KEY (group_id, trigger)
            )
        ''')
        # Warnings per user
        await db.execute('''
            CREATE TABLE IF NOT EXISTS warns (
                group_id INTEGER,
                user_id INTEGER,
                count INTEGER DEFAULT 0,
                last_warn TIMESTAMP,
                PRIMARY KEY (group_id, user_id)
            )
        ''')
        # Invite links created by users
        await db.execute('''
            CREATE TABLE IF NOT EXISTS invite_links (
                group_id INTEGER,
                referrer_id INTEGER,
                invite_link TEXT UNIQUE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        ''')
        # Joins tracked via invite links
        await db.execute('''
            CREATE TABLE IF NOT EXISTS joins (
                group_id INTEGER,
                user_id INTEGER,
                referrer_id INTEGER,
                joined_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (group_id, user_id)
            )
        ''')
        # Pending captcha verifications
        await db.execute('''
            CREATE TABLE IF NOT EXISTS captcha (
                group_id INTEGER,
                user_id INTEGER,
                answer INTEGER,
                message_id INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (group_id, user_id)
            )
        ''')
        await db.commit()

async def get_group_setting(group_id: int, key: str, default=None):
    async with aiosqlite.connect(DATABASE) as db:
        async with db.execute(f"SELECT {key} FROM groups WHERE group_id = ?", (group_id,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else default

async def set_group_setting(group_id: int, **kwargs):
    async with aiosqlite.connect(DATABASE) as db:
        await db.execute('''
            INSERT INTO groups (group_id, welcome_message, welcome_image_id, flood_limit, mute_time, captcha_enabled)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                welcome_message=excluded.welcome_message,
                welcome_image_id=excluded.welcome_image_id,
                flood_limit=excluded.flood_limit,
                mute_time=excluded.mute_time,
                captcha_enabled=excluded.captcha_enabled
        ''', (
            group_id,
            kwargs.get('welcome_message'),
            kwargs.get('welcome_image_id'),
            kwargs.get('flood_limit', 5),
            kwargs.get('mute_time', 60),
            kwargs.get('captcha_enabled', 1)
        ))
        await db.commit()

# -------------------- Utility Functions --------------------
async def is_admin(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int = None) -> bool:
    """Check if the user is an admin or creator in the current chat."""
    if user_id is None:
        user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    try:
        member = await context.bot.get_chat_member(chat_id, user_id)
        return member.status in (ChatMember.ADMINISTRATOR, ChatMember.OWNER)
    except TelegramError:
        return False

async def mute_user(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, duration: int = None):
    """Restrict a user from sending messages."""
    chat_id = update.effective_chat.id
    if duration is None:
        duration = await get_group_setting(chat_id, 'mute_time', 60)
    until_date = datetime.now() + timedelta(seconds=duration)
    try:
        await context.bot.restrict_chat_member(
            chat_id, user_id,
            permissions=ChatMember(can_send_messages=False),
            until_date=until_date
        )
        return True
    except TelegramError as e:
        logger.error(f"Failed to mute {user_id}: {e}")
        return False

async def unmute_user(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int):
    """Restore message sending permissions."""
    chat_id = update.effective_chat.id
    try:
        await context.bot.restrict_chat_member(
            chat_id, user_id,
            permissions=ChatMember(
                can_send_messages=True,
                can_send_media_messages=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True
            )
        )
        return True
    except TelegramError:
        return False

async def kick_user(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int, ban: bool = False):
    """Kick or ban a user."""
    chat_id = update.effective_chat.id
    try:
        if ban:
            await context.bot.ban_chat_member(chat_id, user_id)
        else:
            await context.bot.ban_chat_member(chat_id, user_id)
            await context.bot.unban_chat_member(chat_id, user_id)  # unban to allow rejoin
        return True
    except TelegramError:
        return False

async def warn_user(update: Update, context: ContextTypes.DEFAULT_TYPE, user_id: int):
    """Add a warning; auto‑mute if threshold reached."""
    chat_id = update.effective_chat.id
    async with aiosqlite.connect(DATABASE) as db:
        # Clean expired warnings
        await db.execute(
            "DELETE FROM warns WHERE last_warn < datetime('now', ?)",
            (f'-{WARN_EXPIRY} seconds',)
        )
        # Get current count
        async with db.execute(
            "SELECT count FROM warns WHERE group_id = ? AND user_id = ?",
            (chat_id, user_id)
        ) as cursor:
            row = await cursor.fetchone()
            count = row[0] if row else 0
        count += 1
        # Insert or update
        await db.execute(
            "INSERT OR REPLACE INTO warns (group_id, user_id, count, last_warn) VALUES (?, ?, ?, datetime('now'))",
            (chat_id, user_id, count)
        )
        await db.commit()
    if count >= MAX_WARNINGS:
        await mute_user(update, context, user_id)
        await update.effective_chat.send_message(
            f"User {user_id} has been muted due to reaching {MAX_WARNINGS} warnings."
        )
        # Reset warnings after mute
        async with aiosqlite.connect(DATABASE) as db:
            await db.execute("DELETE FROM warns WHERE group_id = ? AND user_id = ?", (chat_id, user_id))
            await db.commit()
    return count

# -------------------- Flood Control --------------------
flood_tracker = defaultdict(list)

async def check_flood(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Detect repeated messages and auto‑mute. Return True if message should be ignored."""
    if not update.message or not update.message.text:
        return False
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    text = update.message.text
    now = datetime.now().timestamp()
    key = (chat_id, user_id)

    # Clean old entries
    flood_tracker[key] = [(ts, txt) for ts, txt in flood_tracker[key] if now - ts < FLOOD_WINDOW]
    # Add current message
    flood_tracker[key].append((now, text))

    identical = sum(1 for _, txt in flood_tracker[key] if txt == text)
    if identical >= FLOOD_TRIGGER:
        await mute_user(update, context, user_id, MUTE_DURATION)
        await update.message.reply_text(f"Flood detected. You've been muted for {MUTE_DURATION} seconds.")
        flood_tracker.pop(key, None)
        return True
    return False

# -------------------- Captcha --------------------
async def send_captcha(update: Update, context: ContextTypes.DEFAULT_TYPE, new_member: User):
    chat_id = update.effective_chat.id
    a = random.randint(1, 10)
    b = random.randint(1, 10)
    answer = a + b
    question = f"{a} + {b} = ?"

    options = [answer, random.randint(1, 20), random.randint(1, 20)]
    random.shuffle(options)
    buttons = [[InlineKeyboardButton(str(opt), callback_data=f"captcha_{new_member.id}_{opt}")] for opt in options]

    sent = await context.bot.send_message(
        chat_id=chat_id,
        text=f"Welcome {new_member.mention_html()}! Please solve this captcha within {CAPTCHA_TIMEOUT} seconds: {question}",
        reply_markup=InlineKeyboardMarkup(buttons),
        parse_mode=ParseMode.HTML
    )

    async with aiosqlite.connect(DATABASE) as db:
        await db.execute(
            "INSERT OR REPLACE INTO captcha (group_id, user_id, answer, message_id) VALUES (?, ?, ?, ?)",
            (chat_id, new_member.id, answer, sent.message_id)
        )
        await db.commit()

    async def timeout_captcha():
        await asyncio.sleep(CAPTCHA_TIMEOUT)
        async with aiosqlite.connect(DATABASE) as db:
            async with db.execute(
                "SELECT message_id FROM captcha WHERE group_id = ? AND user_id = ?",
                (chat_id, new_member.id)
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    try:
                        await context.bot.ban_chat_member(chat_id, new_member.id)
                        await context.bot.unban_chat_member(chat_id, new_member.id)
                        await context.bot.edit_message_text(
                            chat_id=chat_id,
                            message_id=row[0],
                            text="Captcha timeout. You have been removed."
                        )
                    except TelegramError:
                        pass
                    await db.execute("DELETE FROM captcha WHERE group_id = ? AND user_id = ?", (chat_id, new_member.id))
                    await db.commit()

    asyncio.create_task(timeout_captcha())

async def captcha_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data.split('_')
    if len(data) != 3:
        return
    _, user_id_str, answer_str = data
    user_id = int(user_id_str)
    answer = int(answer_str)

    chat_id = update.effective_chat.id
    current_user = update.effective_user

    if current_user.id != user_id:
        await query.edit_message_text("This captcha is not for you.")
        return

    async with aiosqlite.connect(DATABASE) as db:
        async with db.execute(
            "SELECT answer, message_id FROM captcha WHERE group_id = ? AND user_id = ?",
            (chat_id, user_id)
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                await query.edit_message_text("No pending captcha.")
                return
            correct, msg_id = row

        if answer == correct:
            await db.execute("DELETE FROM captcha WHERE group_id = ? AND user_id = ?", (chat_id, user_id))
            await db.commit()
            await query.edit_message_text("✅ Captcha passed! Welcome to the group.")
            try:
                await context.bot.restrict_chat_member(
                    chat_id, user_id,
                    permissions=ChatMember(
                        can_send_messages=True,
                        can_send_media_messages=True,
                        can_send_other_messages=True,
                        can_add_web_page_previews=True
                    )
                )
            except TelegramError:
                pass
        else:
            await query.edit_message_text("❌ Wrong answer. You have been removed.")
            try:
                await context.bot.ban_chat_member(chat_id, user_id)
                await context.bot.unban_chat_member(chat_id, user_id)
            except TelegramError:
                pass
            await db.execute("DELETE FROM captcha WHERE group_id = ? AND user_id = ?", (chat_id, user_id))
            await db.commit()

# -------------------- Welcome & Join Handlers --------------------
async def track_invite(update: Update, context: ContextTypes.DEFAULT_TYPE, new_member: User, via_invite_link: str = None):
    if not via_invite_link:
        return
    chat_id = update.effective_chat.id
    async with aiosqlite.connect(DATABASE) as db:
        async with db.execute(
            "SELECT referrer_id FROM invite_links WHERE group_id = ? AND invite_link = ?",
            (chat_id, via_invite_link)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                referrer = row[0]
                await db.execute(
                    "INSERT OR IGNORE INTO joins (group_id, user_id, referrer_id) VALUES (?, ?, ?)",
                    (chat_id, new_member.id, referrer)
                )
                await db.commit()

async def welcome_new_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    for new_member in update.message.new_chat_members:
        if new_member.is_bot:
            try:
                await context.bot.ban_chat_member(update.effective_chat.id, new_member.id)
                await context.bot.unban_chat_member(update.effective_chat.id, new_member.id)
            except TelegramError:
                pass
            return

        chat_id = update.effective_chat.id
        group_name = update.effective_chat.title

        via_invite = update.message.via_invite_link
        await track_invite(update, context, new_member, via_invite)

        welcome_text = await get_group_setting(chat_id, 'welcome_message') or \
                       f"Welcome {new_member.first_name} to {group_name}! 🚀"
        welcome_image = await get_group_setting(chat_id, 'welcome_image_id')

        if BOT_TYPE == "main":
            buttons = [
                [InlineKeyboardButton("Help", callback_data="help"),
                 InlineKeyboardButton("Add to Group", url=f"https://t.me/{context.bot.username}?startgroup=add")]
            ]
        else:
            buttons = [
                [InlineKeyboardButton("Help", callback_data="help"),
                 InlineKeyboardButton("Configure", callback_data="configure")]
            ]
        reply_markup = InlineKeyboardMarkup(buttons)

        if welcome_image:
            await context.bot.send_photo(
                chat_id=chat_id,
                photo=welcome_image,
                caption=welcome_text,
                reply_markup=reply_markup
            )
        else:
            await context.bot.send_message(
                chat_id=chat_id,
                text=welcome_text,
                reply_markup=reply_markup
            )

        captcha_enabled = await get_group_setting(chat_id, 'captcha_enabled', 1)
        if captcha_enabled:
            try:
                await context.bot.restrict_chat_member(
                    chat_id, new_member.id,
                    permissions=ChatMember(can_send_messages=False)
                )
            except TelegramError:
                pass
            await send_captcha(update, context, new_member)

# -------------------- Filters --------------------
async def handle_filters(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    if not update.message or not update.message.text:
        return False
    chat_id = update.effective_chat.id
    text = update.message.text.lower()
    async with aiosqlite.connect(DATABASE) as db:
        async with db.execute(
            "SELECT trigger, response FROM filters WHERE group_id = ?", (chat_id,)
        ) as cursor:
            async for trigger, response in cursor:
                if trigger.lower() in text:
                    await update.message.reply_text(response)
                    return True
    return False

# -------------------- Command Handlers --------------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != Chat.PRIVATE:
        return
    if BOT_TYPE == "main":
        buttons = [[InlineKeyboardButton("Add to Group", url=f"https://t.me/{context.bot.username}?startgroup=add")]]
    else:
        buttons = []
    buttons.insert(0, [InlineKeyboardButton("Help", callback_data="help")])
    await update.message.reply_text(
        "Hello! I'm a group management bot.",
        reply_markup=InlineKeyboardMarkup(buttons)
    )

async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    help_text = """
*Commands:*
/filter <word> <response> – Add auto‑reply
/block <word> – Remove filter
/mute [@user|reply] – Mute user
/unmute [@user|reply] – Unmute
/ban [@user|reply] – Ban user
/unban [@user|reply] – Unban
/warn [@user|reply] – Warn user
/report [@user|reply] – Report to admins
/invite – Get your invite link
/lb – Invite leaderboard
/tagall – Mention everyone (admin)
/configure – (community bot only) Settings
/help – This message
    """
    try:
        await update.effective_user.send_message(help_text, parse_mode=ParseMode.MARKDOWN)
    except TelegramError:
        await update.message.reply_text("I can't DM you. Please start a private chat with me first.")

async def filter_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    args = context.args
    if len(args) < 2:
        await update.message.reply_text("Usage: /filter <trigger> <response>")
        return
    trigger = args[0].lower()
    response = ' '.join(args[1:])
    chat_id = update.effective_chat.id
    async with aiosqlite.connect(DATABASE) as db:
        await db.execute(
            "INSERT OR REPLACE INTO filters (group_id, trigger, response) VALUES (?, ?, ?)",
            (chat_id, trigger, response)
        )
        await db.commit()
    await update.message.reply_text(f"Filter added: '{trigger}' -> '{response}'")

async def filter_block(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    if not context.args:
        await update.message.reply_text("Usage: /block <trigger>")
        return
    trigger = context.args[0].lower()
    chat_id = update.effective_chat.id
    async with aiosqlite.connect(DATABASE) as db:
        await db.execute("DELETE FROM filters WHERE group_id = ? AND trigger = ?", (chat_id, trigger))
        await db.commit()
    await update.message.reply_text(f"Filter removed: '{trigger}'")

async def extract_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Optional[Tuple[int, str]]:
    if update.message.reply_to_message:
        user = update.message.reply_to_message.from_user
        return user.id, user.full_name
    if context.args:
        username = context.args[0].lstrip('@')
        # Try to find by username (fallback to just returning None for simplicity)
        # In a real bot you might want to resolve via chat members, but for simplicity:
        if update.message.entities:
            for ent in update.message.entities:
                if ent.type == "mention" and ent.user:
                    return ent.user.id, ent.user.full_name
    return None

async def mute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    target = await extract_user(update, context)
    if not target:
        await update.message.reply_text("Please reply to a user or provide @username.")
        return
    user_id, _ = target
    if await mute_user(update, context, user_id):
        await update.message.reply_text(f"User {user_id} muted.")
    else:
        await update.message.reply_text("Failed to mute.")

async def unmute(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    target = await extract_user(update, context)
    if not target:
        await update.message.reply_text("Please reply to a user or provide @username.")
        return
    user_id, _ = target
    if await unmute_user(update, context, user_id):
        await update.message.reply_text(f"User {user_id} unmuted.")
    else:
        await update.message.reply_text("Failed to unmute.")

async def ban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    target = await extract_user(update, context)
    if not target:
        await update.message.reply_text("Please reply to a user or provide @username.")
        return
    user_id, _ = target
    if await kick_user(update, context, user_id, ban=True):
        await update.message.reply_text(f"User {user_id} banned.")
    else:
        await update.message.reply_text("Failed to ban.")

async def unban(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    target = await extract_user(update, context)
    if not target:
        await update.message.reply_text("Please reply to a user or provide @username.")
        return
    user_id, _ = target
    chat_id = update.effective_chat.id
    try:
        await context.bot.unban_chat_member(chat_id, user_id)
        await update.message.reply_text(f"User {user_id} unbanned.")
    except TelegramError:
        await update.message.reply_text("Failed to unban.")

async def warn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    target = await extract_user(update, context)
    if not target:
        await update.message.reply_text("Please reply to a user or provide @username.")
        return
    user_id, _ = target
    count = await warn_user(update, context, user_id)
    await update.message.reply_text(f"User {user_id} warned. Total warnings: {count}")

async def report(update: Update, context: ContextTypes.DEFAULT_TYPE):
    target = await extract_user(update, context)
    if not target:
        await update.message.reply_text("Please reply to a user or provide @username to report.")
        return
    user_id, _ = target
    chat_id = update.effective_chat.id
    admins = await context.bot.get_chat_administrators(chat_id)
    for admin in admins:
        try:
            await context.bot.send_message(
                admin.user.id,
                f"Report in {update.effective_chat.title}:\nUser {user_id} reported by {update.effective_user.mention_html()}",
                parse_mode=ParseMode.HTML
            )
        except TelegramError:
            pass
    await update.message.reply_text("Report sent to admins.")

async def invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    async with aiosqlite.connect(DATABASE) as db:
        async with db.execute(
            "SELECT invite_link FROM invite_links WHERE group_id = ? AND referrer_id = ?",
            (chat_id, user_id)
        ) as cursor:
            row = await cursor.fetchone()
            if row:
                link = row[0]
                await update.message.reply_text(f"Your invite link: {link}")
                return
    try:
        link_name = f"ref_{user_id}"
        invite = await context.bot.create_chat_invite_link(
            chat_id,
            name=link_name,
            member_limit=1
        )
        link = invite.invite_link
        async with aiosqlite.connect(DATABASE) as db:
            await db.execute(
                "INSERT INTO invite_links (group_id, referrer_id, invite_link) VALUES (?, ?, ?)",
                (chat_id, user_id, link)
            )
            await db.commit()
        await update.message.reply_text(f"Your invite link: {link}")
    except TelegramError as e:
        logger.error(f"Failed to create invite link: {e}")
        await update.message.reply_text("Failed to create invite link. Make sure I'm admin with invite link permission.")

async def leaderboard(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    async with aiosqlite.connect(DATABASE) as db:
        async with db.execute('''
            SELECT referrer_id, COUNT(*) as count
            FROM joins
            WHERE group_id = ?
            GROUP BY referrer_id
            ORDER BY count DESC
            LIMIT 10
        ''', (chat_id,)) as cursor:
            rows = await cursor.fetchall()
    if not rows:
        await update.message.reply_text("No invites tracked yet.")
        return
    lines = ["🏆 Invite Leaderboard:"]
    for i, (user_id, cnt) in enumerate(rows, 1):
        try:
            member = await context.bot.get_chat_member(chat_id, user_id)
            name = member.user.full_name
        except:
            name = f"User {user_id}"
        lines.append(f"{i}. {name} – {cnt} invites")
    await update.message.reply_text("\n".join(lines))

async def tagall(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not await is_admin(update, context):
        return
    chat_id = update.effective_chat.id
    try:
        members = []
        async for member in context.bot.get_chat_members(chat_id):
            if not member.user.is_bot:
                members.append(member.user)
    except TelegramError as e:
        await update.message.reply_text(f"Error fetching members: {e}")
        return

    if not members:
        return
    mentions = [f"@{user.username}" if user.username else user.mention_html() for user in members]
    text = " ".join(mentions)
    if len(text) > 4000:
        chunk_size = 50
        for i in range(0, len(mentions), chunk_size):
            chunk = mentions[i:i+chunk_size]
            await update.message.reply_text(" ".join(chunk), parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text(text, parse_mode=ParseMode.HTML)

async def configure(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if BOT_TYPE != "community":
        return
    if not await is_admin(update, context):
        return
    buttons = [
        [InlineKeyboardButton("Welcome Message", callback_data="set_welcome")],
        [InlineKeyboardButton("Welcome Image", callback_data="set_welcome_image")],
        [InlineKeyboardButton("Flood Limit", callback_data="set_flood")],
        [InlineKeyboardButton("Mute Time", callback_data="set_mute_time")],
        [InlineKeyboardButton("Captcha On/Off", callback_data="toggle_captcha")],
        [InlineKeyboardButton("Close", callback_data="close_config")]
    ]
    await update.message.reply_text(
        "⚙️ Group Settings",
        reply_markup=InlineKeyboardMarkup(buttons)
    )

# -------------------- Callback Handlers --------------------
async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    if data == "help":
        await help_command(update, context)
        await query.message.delete()
    elif data == "configure":
        if BOT_TYPE == "community" and await is_admin(update, context, query.from_user.id):
            await configure(update, context)
        await query.message.delete()
    elif data.startswith("captcha_"):
        await captcha_callback(update, context)
    elif data in ("set_welcome", "set_welcome_image", "set_flood", "set_mute_time", "toggle_captcha", "close_config"):
        await handle_config_buttons(update, context)

async def handle_config_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    chat_id = update.effective_chat.id
    user_id = query.from_user.id

    if not await is_admin(update, context, user_id):
        await query.edit_message_text("You are not an admin.")
        return

    if query.data == "set_welcome":
        await query.edit_message_text("Please send the new welcome message (text only).")
        context.user_data['config_action'] = 'set_welcome'
    elif query.data == "set_welcome_image":
        await query.edit_message_text("Please send the new welcome image.")
        context.user_data['config_action'] = 'set_welcome_image'
    elif query.data == "set_flood":
        await query.edit_message_text("Enter flood limit (number of identical messages in 5 sec).")
        context.user_data['config_action'] = 'set_flood'
    elif query.data == "set_mute_time":
        await query.edit_message_text("Enter mute time in seconds.")
        context.user_data['config_action'] = 'set_mute_time'
    elif query.data == "toggle_captcha":
        current = await get_group_setting(chat_id, 'captcha_enabled', 1)
        new = 0 if current else 1
        await set_group_setting(chat_id, captcha_enabled=new)
        await query.edit_message_text(f"Captcha {'enabled' if new else 'disabled'}.")
    elif query.data == "close_config":
        await query.message.delete()

async def handle_config_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    action = context.user_data.get('config_action')
    if not action:
        return
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    if not await is_admin(update, context, user_id):
        return

    if action == 'set_welcome':
        if update.message.text:
            await set_group_setting(chat_id, welcome_message=update.message.text)
            await update.message.reply_text("Welcome message updated.")
            context.user_data.pop('config_action')
    elif action == 'set_welcome_image':
        if update.message.photo:
            file_id = update.message.photo[-1].file_id
            await set_group_setting(chat_id, welcome_image_id=file_id)
            await update.message.reply_text("Welcome image updated.")
            context.user_data.pop('config_action')
    elif action == 'set_flood':
        try:
            value = int(update.message.text)
            await set_group_setting(chat_id, flood_limit=value)
            await update.message.reply_text(f"Flood limit set to {value}.")
            context.user_data.pop('config_action')
        except ValueError:
            await update.message.reply_text("Please enter a number.")
    elif action == 'set_mute_time':
        try:
            value = int(update.message.text)
            await set_group_setting(chat_id, mute_time=value)
            await update.message.reply_text(f"Mute time set to {value} seconds.")
            context.user_data.pop('config_action')
        except ValueError:
            await update.message.reply_text("Please enter a number.")

# -------------------- Error Handler --------------------
async def error_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    logger.error(f"Update {update} caused error {context.error}")

# -------------------- Main --------------------
def main():
    asyncio.run(init_db())
    app = Application.builder().token(BOT_TOKEN).build()

    # Command handlers
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("filter", filter_add))
    app.add_handler(CommandHandler("block", filter_block))
    app.add_handler(CommandHandler("mute", mute))
    app.add_handler(CommandHandler("unmute", unmute))
    app.add_handler(CommandHandler("ban", ban))
    app.add_handler(CommandHandler("unban", unban))
    app.add_handler(CommandHandler("warn", warn))
    app.add_handler(CommandHandler("report", report))
    app.add_handler(CommandHandler("invite", invite))
    app.add_handler(CommandHandler("lb", leaderboard))
    app.add_handler(CommandHandler("tagall", tagall))
    if BOT_TYPE == "community":
        app.add_handler(CommandHandler("configure", configure))

    # Message handlers
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_member))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_filters))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_config_input))
    app.add_handler(MessageHandler(filters.PHOTO, handle_config_input))

    # Callback queries
    app.add_handler(CallbackQueryHandler(button_callback))

    # Flood control (high priority)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, check_flood), group=-1)

    # Error handler
    app.add_error_handler(error_handler)

    logger.info("Bot started")
    app.run_polling()

if __name__ == "__main__":
    main()