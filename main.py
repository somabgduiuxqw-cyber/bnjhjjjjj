#!/usr/bin/env python3
"""
Zak Script Hub — complete Telegram bot

Features:
- Public categories: Lua, GG/APK, Tutorials, JSON, About, Support
- Individual uploads with display name + description
- Bulk uploads with automatic filename/category detection
- Telegram storage-channel copies (not forwards)
- Deep-link sharing
- Admins can add, rename and delete their own categories (saved in the database)
- Manage/delete uploads and edit display names/descriptions
- Admin statistics, support inbox, admin help
- Owner-only user/admin management, ban/unban, broadcast
- SQLite export/import and pinned Telegram-channel backups/recovery

Install:
    pip install -r requirements.txt

Set BOT_TOKEN in the environment (never paste it into this file).
"""

import asyncio
import logging
import os
import re
import secrets
import shutil
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatType
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ------------------------------- CONFIG ------------------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "9190998333:AAEKZo1McnIoEbgCu1dGKKgGlXXdFfutkYI").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "6191108339"))
PRESET_ADMIN_IDS = {
    int(v.strip())
    for v in os.getenv("PRESET_ADMIN_IDS", "9232177140").split(",")
    if v.strip().isdigit()
}
STORAGE_CHANNEL_ID = int(os.getenv("STORAGE_CHANNEL_ID", "-1004455377525"))
ABOUT_URL = os.getenv("ABOUT_URL", "https://telegra.ph/HCR2-Hack-08-12-3")
DB_PATH = Path(os.getenv("DB_PATH", "zak_script_hub.sqlite3"))
BACKUP_INTERVAL_MINUTES = max(5, int(os.getenv("BACKUP_INTERVAL_MINUTES", "30")))
PAGE_SIZE = 10

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
log = logging.getLogger("zak-script-hub")

# Built-in categories. Extra ones are added from the dashboard and stored in the database,
# so they are included in DB export, import and channel backups.
DEFAULT_CATEGORIES = {
    "scripts": ("📜 Scripts (.lua)", {".lua"}),
    "apps": ("🎮 GG / APK Files", {".apk", ".apks", ".xapk", ".apkm"}),
    "videos": ("🎥 Tutorial Videos", {".mp4", ".mkv", ".mov", ".webm", ".m4v"}),
    "json": ("📄 JSON Files", {".json"}),
}
# Live tables, filled from the database by load_categories(). An empty extension set means "any file".
CATEGORIES = dict(DEFAULT_CATEGORIES)
EXTENSION_CATEGORY = {ext: key for key, (_, exts) in CATEGORIES.items() for ext in exts}
DB_EXTENSIONS = {".db", ".sqlite", ".sqlite3"}
UPLOAD_LABELS = {"scripts": "➕ Upload Lua Script", "apps": "➕ Upload GG / APK",
                 "videos": "➕ Upload Tutorial Video", "json": "➕ Upload JSON"}


# ------------------------------- DATABASE ----------------------------------

def now_text():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def db_connect(path=DB_PATH):
    con = sqlite3.connect(str(path), timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db_connect() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            first_name TEXT,
            joined_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS admins (
            user_id INTEGER PRIMARY KEY,
            added_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS banned (
            user_id INTEGER PRIMARY KEY,
            banned_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            display_name TEXT NOT NULL,
            original_name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL,
            storage_message_id INTEGER NOT NULL,
            uploader_id INTEGER,
            uploaded_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS support_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            sender_id INTEGER NOT NULL,
            sender_username TEXT,
            sender_name TEXT,
            target_admin_id INTEGER NOT NULL,
            message_text TEXT NOT NULL,
            created_at TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open'
        );
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS categories (
            key TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            extensions TEXT NOT NULL DEFAULT '',
            position INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        """)
        for position, (key, (label, extensions)) in enumerate(DEFAULT_CATEGORIES.items()):
            con.execute(
                "INSERT OR IGNORE INTO categories(key,label,extensions,position,created_at) VALUES(?,?,?,?,?)",
                (key, label, " ".join(sorted(extensions)), position, now_text()),
            )
        # Add columns when upgrading a database created by an earlier bot build.
        existing = {
            row["name"] for row in con.execute("PRAGMA table_info(files)").fetchall()
        }
        if "description" not in existing:
            con.execute("ALTER TABLE files ADD COLUMN description TEXT NOT NULL DEFAULT ''")
        support_columns = {
            row["name"] for row in con.execute("PRAGMA table_info(support_messages)").fetchall()
        }
        if "sender_name" not in support_columns:
            con.execute("ALTER TABLE support_messages ADD COLUMN sender_name TEXT DEFAULT ''")
        con.execute(
            "INSERT OR IGNORE INTO settings(key,value) VALUES('welcome_text',?)",
            ("Hill Climb Racing 2 Hack\n\nHi, here are the most popular files for HCR2\nLet me know if you'd like to add anything to the bot:",),
        )
        for admin_id in PRESET_ADMIN_IDS:
            con.execute(
                "INSERT OR IGNORE INTO admins(user_id,added_at) VALUES(?,?)",
                (admin_id, now_text()),
            )
    load_categories()


def load_categories():
    """Refresh the in-memory category tables from the database."""
    with db_connect() as con:
        rows = con.execute("SELECT key,label,extensions FROM categories ORDER BY position, created_at").fetchall()
    CATEGORIES.clear()
    EXTENSION_CATEGORY.clear()
    for row in rows:
        extensions = set(row["extensions"].split())
        CATEGORIES[row["key"]] = (row["label"], extensions)
        for ext in extensions:
            EXTENSION_CATEGORY.setdefault(ext, row["key"])   # first category wins for a shared extension


def parse_extensions(text):
    """'.py .txt' -> {'.py', '.txt'}; 'any' -> empty set; None if the text is not valid."""
    text = text.strip().lower()
    if text in ("any", "all", "*"):
        return set()
    extensions = set()
    for part in re.split(r"[\s,]+", text):
        if not part:
            continue
        ext = "." + part.lstrip("*.")
        if not re.fullmatch(r"\.[a-z0-9_+-]{1,12}", ext) or ext in DB_EXTENSIONS:
            return None
        extensions.add(ext)
    return extensions or None


def extensions_text(extensions):
    return ", ".join(sorted(extensions)) if extensions else "any file type"


def label_taken(label, except_key=None):
    return any(name.lower() == label.lower() and key != except_key for key, (name, _) in CATEGORIES.items())


def add_category(label, extensions):
    key = "u" + secrets.token_hex(3)
    with db_connect() as con:
        position = con.execute("SELECT COALESCE(MAX(position),0)+1 FROM categories").fetchone()[0]
        con.execute(
            "INSERT INTO categories(key,label,extensions,position,created_at) VALUES(?,?,?,?,?)",
            (key, label, " ".join(sorted(extensions)), position, now_text()),
        )
    load_categories()
    return key


def register_user(user):
    with db_connect() as con:
        con.execute(
            """INSERT INTO users(user_id,username,first_name,joined_at)
               VALUES(?,?,?,?)
               ON CONFLICT(user_id) DO UPDATE SET
                 username=excluded.username, first_name=excluded.first_name""",
            (user.id, user.username, user.first_name or "", now_text()),
        )


def is_owner(user_id):
    return int(user_id) == OWNER_ID


def is_admin(user_id):
    if is_owner(user_id):
        return True
    with db_connect() as con:
        return con.execute(
            "SELECT 1 FROM admins WHERE user_id=?", (user_id,)
        ).fetchone() is not None


def is_banned(user_id):
    with db_connect() as con:
        return con.execute(
            "SELECT 1 FROM banned WHERE user_id=?", (user_id,)
        ).fetchone() is not None


def setting(key, default=""):
    with db_connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    with db_connect() as con:
        con.execute(
            """INSERT INTO settings(key,value) VALUES(?,?)
               ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
            (key, value),
        )


def fetch_file(file_id):
    with db_connect() as con:
        return con.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()


def list_files(category=None, offset=0, limit=PAGE_SIZE):
    with db_connect() as con:
        if category:
            return con.execute(
                "SELECT * FROM files WHERE category=? ORDER BY id DESC LIMIT ? OFFSET ?",
                (category, limit, offset),
            ).fetchall()
        return con.execute(
            "SELECT * FROM files ORDER BY id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()


def count_files(category=None):
    with db_connect() as con:
        if category:
            return con.execute(
                "SELECT COUNT(*) FROM files WHERE category=?", (category,)
            ).fetchone()[0]
        return con.execute("SELECT COUNT(*) FROM files").fetchone()[0]


# ------------------------------- KEYBOARDS ---------------------------------

def home_markup(user_id):
    rows = [
        [InlineKeyboardButton(label, callback_data=f"cat:{key}:0")] for key, (label, _) in CATEGORIES.items()
    ] + [
        [InlineKeyboardButton("🆘 Support", callback_data="support:choose")],
        [InlineKeyboardButton("ℹ️ About", url=ABOUT_URL)],
    ]
    if is_admin(user_id):
        rows.append([InlineKeyboardButton("👑 Owner / Admin Dashboard", callback_data="panel")])
    return InlineKeyboardMarkup(rows)


def admin_markup(user_id):
    rows = [
        [InlineKeyboardButton("📦 Upload Bulk Files", callback_data="bulk:start")],
        *[[InlineKeyboardButton(UPLOAD_LABELS.get(key, f"➕ Upload to {label}"), callback_data=f"upload:{key}")]
          for key, (label, _) in CATEGORIES.items()],
        [InlineKeyboardButton("🗂 Categories (add / edit)", callback_data="catadm:menu")],
        [InlineKeyboardButton("🗑 Manage / Delete Uploads", callback_data="manage:0")],
        [InlineKeyboardButton("✏️ Edit File Name / Description", callback_data="edit:list:0")],
        [InlineKeyboardButton("📊 Statistics", callback_data="stats")],
        [InlineKeyboardButton("📨 Support Messages", callback_data="support:inbox:0")],
        # Visible to every admin, but callback authorization below is owner-only.
        [InlineKeyboardButton("📢 Broadcast", callback_data="owner:broadcast")],
        [InlineKeyboardButton("❔ Admin Help", callback_data="adminhelp")],
        [InlineKeyboardButton("⬅️ Home", callback_data="home")],
    ]
    # Database import/export/backup are available to both admins and the owner.
    rows.insert(-2, [InlineKeyboardButton("🗄 Add DB File", callback_data="db:importhelp")])
    rows.insert(-2, [InlineKeyboardButton("📤 Export Latest DB", callback_data="db:export")])
    rows.insert(-2, [InlineKeyboardButton("♻️ Backup Now", callback_data="db:backup")])
    if is_owner(user_id):
        rows.insert(-2, [InlineKeyboardButton("👥 User List", callback_data="owner:users:0")])
        rows.insert(-2, [InlineKeyboardButton("⚙️ Owner Commands", callback_data="owner:help")])
    return InlineKeyboardMarkup(rows)


def back_home_markup():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Home", callback_data="home")]])


# ------------------------------- BACKUPS -----------------------------------

def sqlite_snapshot(source, destination):
    src = sqlite3.connect(str(source), timeout=30)
    dst = sqlite3.connect(str(destination))
    try:
        src.backup(dst)
        dst.commit()
    finally:
        dst.close()
        src.close()


def valid_sqlite(path):
    try:
        con = sqlite3.connect(str(path))
        integrity = con.execute("PRAGMA integrity_check").fetchone()
        tables = {
            row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        con.close()
        return bool(integrity and integrity[0] == "ok" and "files" in tables and "users" in tables)
    except sqlite3.Error:
        return False


async def create_backup(bot):
    with tempfile.TemporaryDirectory() as folder:
        backup_path = Path(folder) / f"zak_script_hub_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
        sqlite_snapshot(DB_PATH, backup_path)
        with backup_path.open("rb") as handle:
            msg = await bot.send_document(
                chat_id=STORAGE_CHANNEL_ID,
                document=handle,
                filename=backup_path.name,
                caption=f"Zak Script Hub database backup\nCreated: {now_text()}",
            )
        await bot.pin_chat_message(
            chat_id=STORAGE_CHANNEL_ID,
            message_id=msg.message_id,
            disable_notification=True,
        )
        return msg.message_id


async def restore_pinned_backup(bot):
    # Restore only if no local DB exists. Never overwrite a live DB automatically.
    if DB_PATH.exists() and DB_PATH.stat().st_size > 0:
        return False
    chat = await bot.get_chat(STORAGE_CHANNEL_ID)
    pinned = chat.pinned_message
    if not pinned or not pinned.document:
        log.warning("No pinned DB backup was found in the storage channel.")
        return False
    name = pinned.document.file_name or ""
    if not (name.startswith("zak_script_hub_backup_") and name.lower().endswith(".db")):
        log.warning("Pinned channel message is not a recognised database backup.")
        return False
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "recovery.db"
        telegram_file = await bot.get_file(pinned.document.file_id)
        await telegram_file.download_to_drive(custom_path=str(path))
        if not valid_sqlite(path):
            raise RuntimeError("Pinned backup failed SQLite integrity validation.")
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, DB_PATH)
    log.info("Recovered database from pinned Telegram channel backup.")
    return True


# ------------------------------- FILE UPLOADS ------------------------------

def safe_name(value):
    value = Path(value or "uploaded_file").name
    value = re.sub(r"[\x00-\x1f]", "", value).strip()
    return value or "uploaded_file"


def category_from_filename(filename):
    return EXTENSION_CATEGORY.get(Path(filename).suffix.lower(), "other")


def default_display_name(filename):
    return Path(filename).stem or filename


def extract_upload(message):
    if message.document:
        return message.document.file_name or "uploaded_file", message.document.file_id
    if message.video:
        return message.video.file_name or f"video_{message.message_id}.mp4", message.video.file_id
    if message.animation:
        return message.animation.file_name or f"animation_{message.message_id}.mp4", message.animation.file_id
    return None, None


async def store_file(bot, source_chat_id, source_message_id, uploader_id,
                     filename, display_name, description, category):
    copied = await bot.copy_message(
        chat_id=STORAGE_CHANNEL_ID,
        from_chat_id=source_chat_id,
        message_id=source_message_id,
    )
    with db_connect() as con:
        cur = con.execute(
            """INSERT INTO files
               (display_name,original_name,description,category,storage_message_id,uploader_id,uploaded_at)
               VALUES(?,?,?,?,?,?,?)""",
            (
                display_name,
                filename,
                description or "",
                category,
                copied.message_id,
                uploader_id,
                now_text(),
            ),
        )
        new_id = cur.lastrowid
    return new_id, copied.message_id


async def upload_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    if not message or not user or message.chat.type != ChatType.PRIVATE or not is_admin(user.id):
        return

    filename, _ = extract_upload(message)
    if not filename:
        return
    filename = safe_name(filename)
    extension = Path(filename).suffix.lower()

    # DB files are handled separately for the owner, never inserted into the public catalogue.
    if extension in DB_EXTENSIONS:
        if not is_admin(user.id):
            await message.reply_text("Admins and the owner can import a database file.")
            return
        context.user_data["pending_db_import"] = {
            "file_id": extract_upload(message)[1],
            "filename": filename,
        }
        await message.reply_text(
            f"Database file received: {filename}\n"
            "Importing replaces the live database. The current database will first be backed up. "
            "Press Confirm to continue.",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Confirm DB Import", callback_data="db:confirm"),
                InlineKeyboardButton("Cancel", callback_data="db:cancel"),
            ]]),
        )
        return

    # Bulk mode: register immediately with filename-derived display name.
    if context.user_data.get("bulk_mode"):
        category = context.user_data.get("bulk_category")
        if category in CATEGORIES:
            allowed = CATEGORIES[category][1]
            if allowed and extension not in allowed:
                await message.reply_text(f"Skipped {filename}: this category accepts {extensions_text(allowed)}.")
                return
        else:
            category = category_from_filename(filename)
        display = default_display_name(filename)
        try:
            file_id, _ = await store_file(
                context.bot, message.chat_id, message.message_id, user.id,
                filename, display, "", category,
            )
            await message.reply_text(
                f"✅ Added: {display}\nCategory: {CATEGORIES.get(category, ('Other Files', set()))[0]}\n"
                f"Share link: https://t.me/{context.bot_data.get('bot_username', 'YOUR_BOT_USERNAME')}?start=file_{file_id}"
            )
            await create_backup(context.bot)
        except TelegramError:
            log.exception("Bulk upload failed")
            await message.reply_text("❌ Could not copy this file to the storage channel. Check bot channel permissions.")
        return

    # Individual upload: category button must have been selected first.
    category = context.user_data.get("upload_category")
    if category not in CATEGORIES:
        await message.reply_text("Choose an upload option from the Admin Dashboard, or start Bulk File Upload.")
        return
    expected_exts = CATEGORIES[category][1]
    if expected_exts and extension not in expected_exts:
        await message.reply_text(
            f"This upload option expects: {', '.join(sorted(expected_exts))}\n"
            "Please send a matching file or use /cancel."
        )
        return

    try:
        copied = await context.bot.copy_message(
            chat_id=STORAGE_CHANNEL_ID,
            from_chat_id=message.chat_id,
            message_id=message.message_id,
        )
        context.user_data["pending_catalogue_file"] = {
            "filename": filename,
            "category": category,
            "storage_message_id": copied.message_id,
            "uploader_id": user.id,
        }
        context.user_data["upload_step"] = "name"
        await message.reply_text("File received. Send the display name users should see.")
    except TelegramError:
        log.exception("Individual upload copy failed")
        await message.reply_text("Could not copy the file to the storage channel. Check bot permissions.")


async def finish_individual_upload(update, context, display_name, description):
    pending = context.user_data.get("pending_catalogue_file")
    if not pending:
        return False
    if pending["category"] not in CATEGORIES:
        context.user_data.pop("pending_catalogue_file", None)
        context.user_data.pop("upload_step", None)
        await update.effective_message.reply_text("That category was deleted. Please upload the file again.")
        return False
    with db_connect() as con:
        cur = con.execute(
            """INSERT INTO files
               (display_name,original_name,description,category,storage_message_id,uploader_id,uploaded_at)
               VALUES(?,?,?,?,?,?,?)""",
            (
                display_name,
                pending["filename"],
                description,
                pending["category"],
                pending["storage_message_id"],
                pending["uploader_id"],
                now_text(),
            ),
        )
        file_id = cur.lastrowid
    context.user_data.pop("pending_catalogue_file", None)
    context.user_data.pop("upload_category", None)
    context.user_data.pop("upload_step", None)
    username = context.bot_data.get("bot_username", "YOUR_BOT_USERNAME")
    await update.effective_message.reply_text(
        f"✅ Uploaded to {CATEGORIES[pending['category']][0]}!\n\n"
        f"Display name: {display_name}\n"
        f"Description: {description or 'No description'}\n\n"
        f"Share link:\nhttps://t.me/{username}?start=file_{file_id}",
        reply_markup=admin_markup(update.effective_user.id),
    )
    await create_backup(context.bot)
    return True


# ------------------------------- PUBLIC MENU -------------------------------

async def send_home(message, user_id):
    await message.reply_text(setting("welcome_text", "Welcome to Zak Script Hub!"), reply_markup=home_markup(user_id))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    if not user or not message:
        return
    register_user(user)
    if is_banned(user.id):
        await message.reply_text("Access to this bot is disabled.")
        return
    if context.args and context.args[0].startswith("file_"):
        try:
            file_id = int(context.args[0][5:])
        except ValueError:
            await send_home(message, user.id)
            return
        row = fetch_file(file_id)
        if not row:
            await message.reply_text("This shared file is no longer available.")
            return
        if row["description"]:
            await message.reply_text(f"**{row['display_name']}**\n\n{row['description']}", parse_mode="Markdown")
        try:
            await context.bot.copy_message(
                chat_id=message.chat_id,
                from_chat_id=STORAGE_CHANNEL_ID,
                message_id=row["storage_message_id"],
            )
        except TelegramError:
            await message.reply_text("The file could not be retrieved from storage.")
        return
    await send_home(message, user.id)


async def show_category(query, category, page):
    if category not in CATEGORIES:
        return
    total = count_files(category)
    rows = list_files(category, page * PAGE_SIZE, PAGE_SIZE)
    buttons = [
        [InlineKeyboardButton(row["display_name"], callback_data=f"file:{row['id']}")]
        for row in rows
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"cat:{category}:{page-1}"))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"cat:{category}:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("⬅️ Home", callback_data="home")])
    await query.edit_message_text(
        f"{CATEGORIES[category][0]}\nChoose a file:",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


# ------------------------------- CATEGORY MANAGEMENT -----------------------

def categories_menu_markup():
    rows = [
        [InlineKeyboardButton(f"{label} ({count_files(key)})", callback_data=f"catadm:view:{key}")]
        for key, (label, _) in CATEGORIES.items()
    ]
    rows.append([InlineKeyboardButton("➕ Add category", callback_data="catadm:add")])
    rows.append([InlineKeyboardButton("⬅️ Dashboard", callback_data="panel")])
    return InlineKeyboardMarkup(rows)


async def category_admin(query, context, data):
    """All catadm:* buttons. The caller has already checked that the user is an admin."""
    parts = data.split(":")
    action = parts[1]
    key = parts[2] if len(parts) > 2 else None
    context.user_data.pop("cat_state", None)

    if action == "menu":
        await query.edit_message_text("🗂 Categories\nTap one to manage it, or add a new one.",
                                      reply_markup=categories_menu_markup())
        return
    if action == "add":
        context.user_data["cat_state"] = "new_label"
        await query.edit_message_text(
            "Send the name of the new category, for example: 🐍 Python Scripts\nUse /cancel to stop.")
        return
    if key not in CATEGORIES:
        await query.edit_message_text("That category no longer exists.", reply_markup=categories_menu_markup())
        return

    label, extensions = CATEGORIES[key]
    if action == "view":
        rows = [
            [InlineKeyboardButton("➕ Upload one file", callback_data=f"upload:{key}")],
            [InlineKeyboardButton("📦 Bulk upload into this category", callback_data=f"catadm:bulk:{key}")],
        ]
        if key not in DEFAULT_CATEGORIES:
            rows.append([InlineKeyboardButton("✏️ Rename", callback_data=f"catadm:rename:{key}"),
                         InlineKeyboardButton("🧩 File types", callback_data=f"catadm:ext:{key}")])
            rows.append([InlineKeyboardButton("🗑 Delete category", callback_data=f"catadm:del:{key}")])
        rows.append([InlineKeyboardButton("⬅️ Categories", callback_data="catadm:menu")])
        await query.edit_message_text(
            f"{label}\nFile types: {extensions_text(extensions)}\nFiles: {count_files(key)}",
            reply_markup=InlineKeyboardMarkup(rows))
    elif action == "bulk":
        context.user_data["bulk_mode"] = True
        context.user_data["bulk_category"] = key
        context.user_data.pop("upload_category", None)
        context.user_data.pop("upload_step", None)
        await query.edit_message_text(
            f"📦 Bulk upload into {label} is ON.\nSend the files. Use /done when finished.",
            reply_markup=back_home_markup())
    elif action in ("rename", "ext") and key not in DEFAULT_CATEGORIES:
        context.user_data["cat_state"] = "rename" if action == "rename" else "change_ext"
        context.user_data["cat_key"] = key
        await query.edit_message_text(
            f"Send the new name for {label}." if action == "rename"
            else "Send the file types, for example: .py .txt  (or send: any)")
    elif action in ("del", "delyes") and key not in DEFAULT_CATEGORIES:
        total = count_files(key)
        if total:
            await query.edit_message_text(
                f"{label} still has {total} file(s). Delete them first (Manage / Delete Uploads).",
                reply_markup=categories_menu_markup())
        elif action == "del":
            await query.edit_message_text(
                f"Delete the category {label}?",
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton("Yes, delete", callback_data=f"catadm:delyes:{key}"),
                    InlineKeyboardButton("Cancel", callback_data=f"catadm:view:{key}"),
                ]]))
        else:
            with db_connect() as con:
                con.execute("DELETE FROM categories WHERE key=?", (key,))
            load_categories()
            await query.edit_message_text("Category deleted.", reply_markup=categories_menu_markup())
            await create_backup(context.bot)


async def category_text(update, context, text):
    """Typed replies of the add / rename / file-type steps."""
    message = update.effective_message
    state = context.user_data["cat_state"]
    text = text.strip()
    if state in ("new_label", "rename"):
        key = context.user_data.get("cat_key") if state == "rename" else None
        if not text or len(text) > 40 or label_taken(text, key):
            await message.reply_text("Send a unique name of 1-40 characters, or /cancel.")
            return
        if state == "new_label":
            context.user_data["cat_label"] = text
            context.user_data["cat_state"] = "new_ext"
            await message.reply_text(
                "Which file types belong in it? For example: .py .txt\nSend: any  to accept every file type.")
            return
        with db_connect() as con:
            con.execute("UPDATE categories SET label=? WHERE key=?", (text, key))
    else:
        extensions = parse_extensions(text)
        if extensions is None:
            await message.reply_text("Send file types like .py .txt (database types are not allowed), or: any")
            return
        if state == "new_ext":
            add_category(context.user_data["cat_label"], extensions)
        else:
            with db_connect() as con:
                con.execute("UPDATE categories SET extensions=? WHERE key=?",
                            (" ".join(sorted(extensions)), context.user_data.get("cat_key")))
    load_categories()
    for name in ("cat_state", "cat_key", "cat_label"):
        context.user_data.pop(name, None)
    await message.reply_text("✅ Categories updated.", reply_markup=categories_menu_markup())
    await create_backup(context.bot)


# ------------------------------- SUPPORT -----------------------------------

async def begin_support(query, context):
    targets = [(OWNER_ID, "👑 Owner")]
    with db_connect() as con:
        admins = con.execute("SELECT user_id FROM admins ORDER BY user_id").fetchall()
    seen = {OWNER_ID}
    for row in admins:
        admin_id = row["user_id"]
        if admin_id not in seen:
            targets.append((admin_id, f"🛡 Admin {admin_id}"))
            seen.add(admin_id)
    buttons = [
        [InlineKeyboardButton(label, callback_data=f"support:target:{admin_id}")]
        for admin_id, label in targets
    ]
    buttons.append([InlineKeyboardButton("⬅️ Home", callback_data="home")])
    await query.edit_message_text("Choose who should receive your support message:", reply_markup=InlineKeyboardMarkup(buttons))


async def show_support_inbox(query, user_id, page):
    if not is_admin(user_id):
        return
    with db_connect() as con:
        rows = con.execute(
            """SELECT * FROM support_messages WHERE target_admin_id=?
               ORDER BY id DESC LIMIT ? OFFSET ?""",
            (user_id, PAGE_SIZE, page * PAGE_SIZE),
        ).fetchall()
        total = con.execute(
            "SELECT COUNT(*) FROM support_messages WHERE target_admin_id=?", (user_id,)
        ).fetchone()[0]
    buttons = []
    for row in rows:
        who = f"@{row['sender_username']}" if row["sender_username"] else row["sender_name"]
        label = f"#{row['id']} · {who or row['sender_id']}"
        buttons.append([InlineKeyboardButton(label[:60], callback_data=f"support:view:{row['id']}")])
    nav = []
    if page:
        nav.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"support:inbox:{page-1}"))
    if (page + 1) * PAGE_SIZE < total:
        nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"support:inbox:{page+1}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton("⬅️ Dashboard", callback_data="panel")])
    await query.edit_message_text("📨 Your Support Messages:", reply_markup=InlineKeyboardMarkup(buttons))


# ------------------------------- CALLBACKS ---------------------------------

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = query.from_user.id
    data = query.data or ""

    if is_banned(user_id) and not is_owner(user_id):
        return

    if data.startswith("catadm:"):
        if is_admin(user_id):
            await category_admin(query, context, data)
        return

    if data == "home":
        await query.edit_message_text(
            setting("welcome_text", "Welcome to Zak Script Hub!"),
            reply_markup=home_markup(user_id),
        )
        return

    if data == "panel":
        if not is_admin(user_id):
            await query.answer("Admins only.", show_alert=True)
            return
        await query.edit_message_text("👑 Owner / Admin Dashboard", reply_markup=admin_markup(user_id))
        return

    if data.startswith("cat:"):
        _, category, page = data.split(":")
        await show_category(query, category, int(page))
        return

    if data.startswith("file:"):
        row = fetch_file(int(data.split(":")[1]))
        if not row:
            await query.message.reply_text("This file is no longer in the catalogue.")
            return
        if row["description"]:
            await query.message.reply_text(f"{row['display_name']}\n\n{row['description']}")
        try:
            await context.bot.copy_message(
                chat_id=query.message.chat_id,
                from_chat_id=STORAGE_CHANNEL_ID,
                message_id=row["storage_message_id"],
            )
        except TelegramError:
            await query.message.reply_text("Could not retrieve this file from the storage channel.")
        return

    if data.startswith("upload:"):
        if not is_admin(user_id):
            return
        category = data.split(":")[1]
        if category not in CATEGORIES:
            return
        context.user_data.pop("cat_state", None)
        context.user_data["upload_category"] = category
        context.user_data["bulk_mode"] = False
        context.user_data.pop("upload_step", None)
        await query.edit_message_text(
            f"Upload mode: {CATEGORIES[category][0]}\nSend the file now. "
            "The bot will ask for a display name and description. Use /cancel to stop.",
            reply_markup=back_home_markup(),
        )
        return

    if data == "bulk:start":
        if not is_admin(user_id):
            return
        context.user_data["bulk_mode"] = True
        context.user_data.pop("bulk_category", None)     # auto-detect by file type
        context.user_data.pop("upload_category", None)
        context.user_data.pop("upload_step", None)
        await query.edit_message_text(
            "📦 Bulk upload mode is ON.\n\n"
            "Send multiple files, one after another or as an album. "
            "Each file is copied to storage and registered automatically using its filename "
            "without the extension as the display name.\n\n"
            "Use /done when finished or /cancel to stop.",
            reply_markup=back_home_markup(),
        )
        return

    if data.startswith("manage:") and not data.startswith("manage:file:"):
        if not is_admin(user_id):
            return
        page = int(data.split(":")[1])
        rows = list_files(None, page * PAGE_SIZE, PAGE_SIZE)
        total = count_files()
        buttons = [
            [InlineKeyboardButton(
                f"{r['display_name']} · {r['original_name']}"[:60],
                callback_data=f"manage:file:{r['id']}",
            )]
            for r in rows
        ]
        nav = []
        if page:
            nav.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"manage:{page-1}"))
        if (page + 1) * PAGE_SIZE < total:
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"manage:{page+1}"))
        if nav:
            buttons.append(nav)
        buttons.append([InlineKeyboardButton("⬅️ Dashboard", callback_data="panel")])
        await query.edit_message_text("Select an upload to manage:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data.startswith("manage:file:"):
        if not is_admin(user_id):
            return
        file_id = int(data.rsplit(":", 1)[1])
        row = fetch_file(file_id)
        if not row:
            await query.edit_message_text("File not found.")
            return
        await query.edit_message_text(
            f"**{row['display_name']}**\nOriginal: {row['original_name']}\n"
            f"Category: {CATEGORIES.get(row['category'], ('Other', set()))[0]}\n"
            f"Description: {row['description'] or 'None'}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✏️ Edit name / description", callback_data=f"edit:file:{file_id}")],
                [InlineKeyboardButton("🗑 Delete upload", callback_data=f"delete:ask:{file_id}")],
                [InlineKeyboardButton("⬅️ Back", callback_data="manage:0")],
            ]),
        )
        return

    if data.startswith("edit:list:"):
        if not is_admin(user_id):
            return
        page = int(data.split(":")[2])
        rows = list_files(None, page * PAGE_SIZE, PAGE_SIZE)
        buttons = [
            [InlineKeyboardButton(r["display_name"][:55], callback_data=f"edit:file:{r['id']}")]
            for r in rows
        ]
        if page:
            buttons.append([InlineKeyboardButton("⬅️ Previous", callback_data=f"edit:list:{page-1}")])
        if (page + 1) * PAGE_SIZE < count_files():
            buttons.append([InlineKeyboardButton("Next ➡️", callback_data=f"edit:list:{page+1}")])
        buttons.append([InlineKeyboardButton("⬅️ Dashboard", callback_data="panel")])
        await query.edit_message_text("Choose a file to edit:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data.startswith("edit:file:"):
        if not is_admin(user_id):
            return
        file_id = int(data.rsplit(":", 1)[1])
        row = fetch_file(file_id)
        if not row:
            await query.edit_message_text("File not found.")
            return
        context.user_data["editing_file_id"] = file_id
        context.user_data["edit_step"] = "name"
        await query.edit_message_text(
            f"Current name: {row['display_name']}\n"
            "Send the new display name, or send /skip to keep it."
        )
        return

    if data.startswith("delete:ask:"):
        if not is_admin(user_id):
            return
        file_id = int(data.rsplit(":", 1)[1])
        await query.edit_message_text(
            "Delete this catalogue entry and try to delete its stored channel copy?",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("Yes, delete", callback_data=f"delete:yes:{file_id}"),
                InlineKeyboardButton("Cancel", callback_data=f"manage:file:{file_id}"),
            ]]),
        )
        return

    if data.startswith("delete:yes:"):
        if not is_admin(user_id):
            return
        file_id = int(data.rsplit(":", 1)[1])
        row = fetch_file(file_id)
        if row:
            try:
                await context.bot.delete_message(STORAGE_CHANNEL_ID, row["storage_message_id"])
            except TelegramError:
                log.warning("Could not delete channel copy for catalogue file %s", file_id)
            with db_connect() as con:
                con.execute("DELETE FROM files WHERE id=?", (file_id,))
            await create_backup(context.bot)
        await query.edit_message_text("Upload deleted from the catalogue.", reply_markup=admin_markup(user_id))
        return

    if data == "stats":
        if not is_admin(user_id):
            return
        with db_connect() as con:
            users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            admins = con.execute("SELECT COUNT(*) FROM admins").fetchone()[0] + 1
            support = con.execute("SELECT COUNT(*) FROM support_messages").fetchone()[0]
            banned = con.execute("SELECT COUNT(*) FROM banned").fetchone()[0]
        lines = [
            "📊 Zak Script Hub Statistics",
            f"Registered users: {users}",
            f"Admins (including owner): {admins}",
            f"Total uploads: {count_files()}",
        ]
        for key, (label, _) in CATEGORIES.items():
            lines.append(f"{label}: {count_files(key)}")
        lines.extend([f"Support messages: {support}", f"Banned users: {banned}"])
        await query.edit_message_text("\n".join(lines), reply_markup=back_home_markup())
        return

    if data == "adminhelp":
        if not is_admin(user_id):
            return
        await query.edit_message_text(
            "Zak Script Hub — Admin Help\n\n"
            "• Upload Bulk Files: send several files; names/categories are detected automatically.\n"
            "• Upload Lua / GG-APK / Video / JSON: upload one file, then provide its display name and description.\n"
            "• Categories: add, rename or delete your own categories; they are saved in the database.\n"
            "• Manage / Delete Uploads: inspect and remove catalogue entries.\n"
            "• Edit File Name / Description: change catalogue details without re-uploading.\n"
            "• Statistics: view users, uploads, categories and support counts.\n"
            "• Support Messages: read messages addressed to your account.\n\n"
            "Commands:\n/adminhelp — show this help\n/cancel — cancel current action\n/done — finish bulk upload mode\n\n"
            "Broadcast is visible in the dashboard to admins, but only the owner can use it.\n"
            "Only the owner can manage admins and ban/unban users. Database tools are available to admins and owner.",
            reply_markup=back_home_markup(),
        )
        return

    if data == "support:choose":
        await begin_support(query, context)
        return

    if data.startswith("support:target:"):
        target = int(data.rsplit(":", 1)[1])
        context.user_data["support_target"] = target
        context.user_data["support_state"] = "write"
        await query.edit_message_text("Send your support message as a text message. Use /cancel to stop.")
        return

    if data.startswith("support:inbox:"):
        await show_support_inbox(query, user_id, int(data.split(":")[2]))
        return

    if data.startswith("support:view:"):
        if not is_admin(user_id):
            return
        support_id = int(data.rsplit(":", 1)[1])
        with db_connect() as con:
            row = con.execute(
                "SELECT * FROM support_messages WHERE id=? AND target_admin_id=?",
                (support_id, user_id),
            ).fetchone()
        if not row:
            await query.edit_message_text("Message not found.")
            return
        who = f"@{row['sender_username']}" if row["sender_username"] else row["sender_name"]
        await query.edit_message_text(
            f"🆘 Support Message #{row['id']}\n\n"
            f"Username: {who or 'Not set'}\nUser ID: {row['sender_id']}\n"
            f"Date: {row['created_at']}\n\nMessage:\n{row['message_text']}",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️ Inbox", callback_data="support:inbox:0")
            ]]),
        )
        return

    if data == "db:importhelp":
        if not is_admin(user_id):
            return
        await query.edit_message_text(
            "Send an older SQLite database as a document (.db, .sqlite or .sqlite3). "
            "The bot will validate it and ask for confirmation before replacing the live database.",
            reply_markup=back_home_markup(),
        )
        return

    if data == "db:confirm":
        if not is_admin(user_id):
            return
        await import_database(query, context)
        return

    if data == "db:cancel":
        context.user_data.pop("pending_db_import", None)
        await query.edit_message_text("Database import cancelled.", reply_markup=admin_markup(user_id))
        return

    if data == "db:export":
        if not is_admin(user_id):
            return
        await export_database(query.message.chat_id, context)
        return

    if data == "db:backup":
        if not is_admin(user_id):
            return
        try:
            message_id = await create_backup(context.bot)
            await query.message.reply_text(f"Database backup created and pinned. Channel message ID: {message_id}")
        except Exception as exc:
            log.exception("Manual backup failed")
            await query.message.reply_text(f"Backup failed: {exc}")
        return

    if data == "owner:broadcast":
        if not is_owner(user_id):
            await query.answer("Only the owner can send broadcasts.", show_alert=True)
            return
        context.user_data["broadcast_state"] = "message"
        await query.edit_message_text(
            "📢 Broadcast\n\nSend the text message you want delivered to all registered users.\n"
            "Use /cancel to cancel.",
            reply_markup=back_home_markup(),
        )
        return

    if data.startswith("owner:users:"):
        if not is_owner(user_id):
            return
        page = int(data.split(":")[2])
        with db_connect() as con:
            rows = con.execute(
                "SELECT * FROM users ORDER BY joined_at DESC LIMIT ? OFFSET ?",
                (PAGE_SIZE, page * PAGE_SIZE),
            ).fetchall()
            total = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            admin_ids = {r["user_id"] for r in con.execute("SELECT user_id FROM admins")}
        lines = ["👥 Registered users:"]
        for row in rows:
            name = f"@{row['username']}" if row["username"] else (row["first_name"] or "No name")
            tag = " [ADMIN]" if row["user_id"] == OWNER_ID or row["user_id"] in admin_ids else ""
            lines.append(f"{name} — {row['user_id']}{tag}")
        buttons = []
        nav = []
        if page:
            nav.append(InlineKeyboardButton("⬅️ Previous", callback_data=f"owner:users:{page-1}"))
        if (page + 1) * PAGE_SIZE < total:
            nav.append(InlineKeyboardButton("Next ➡️", callback_data=f"owner:users:{page+1}"))
        if nav:
            buttons.append(nav)
        buttons.append([InlineKeyboardButton("⬅️ Dashboard", callback_data="panel")])
        await query.edit_message_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data == "owner:help":
        if not is_owner(user_id):
            return
        await query.edit_message_text(
            "Owner commands:\n"
            "/addadmin USER_ID\n/removeadmin USER_ID\n"
            "/ban USER_ID\n/unban USER_ID\n"
            "/broadcast MESSAGE\n/cancel\n\n"
            "Owner-only commands: /addadmin USER_ID, /removeadmin USER_ID, /ban USER_ID, /unban USER_ID, /broadcast MESSAGE.\n"
            "The Broadcast dashboard button is visible to admins, but only the owner can use it.\n"
            "Database tools are available to admins and owner; User List and Owner Commands are owner-only.",
            reply_markup=back_home_markup(),
        )
        return


# ------------------------------- TEXT / SUPPORT / EDIT ---------------------

async def text_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    message = update.effective_message
    if not user or not message or message.chat.type != ChatType.PRIVATE:
        return
    if is_banned(user.id):
        return
    text = message.text or ""

    # Dashboard broadcast composer: button is visible to admins, owner-only to use.
    if context.user_data.get("broadcast_state") == "message":
        if not is_owner(user.id):
            context.user_data.pop("broadcast_state", None)
            await message.reply_text("Only the owner can send broadcasts.")
            return
        broadcast_text = text.strip()
        if not broadcast_text:
            await message.reply_text("Broadcast message cannot be empty. Send text or /cancel.")
            return
        context.user_data.pop("broadcast_state", None)
        sent, failed = await send_broadcast(context.bot, broadcast_text)
        await message.reply_text(
            f"📢 Broadcast complete.\nSent: {sent}\nFailed: {failed}",
            reply_markup=admin_markup(user.id),
        )
        return

    # Add / rename category steps.
    if context.user_data.get("cat_state") and is_admin(user.id):
        await category_text(update, context, text)
        return

    # Individual upload wizard: display name then description.
    step = context.user_data.get("upload_step")
    if step == "name" and is_admin(user.id):
        if text.strip().lower() == "/skip":
            text = default_display_name(context.user_data["pending_catalogue_file"]["filename"])
        if not text.strip():
            await message.reply_text("Display name cannot be empty. Send a name or /skip.")
            return
        context.user_data["pending_catalogue_file"]["display_name"] = text.strip()
        context.user_data["upload_step"] = "description"
        await message.reply_text("Now send a description/message for this file. Send /skip for no description.")
        return

    if step == "description" and is_admin(user.id):
        description = "" if text.strip().lower() == "/skip" else text.strip()
        display_name = context.user_data["pending_catalogue_file"]["display_name"]
        await finish_individual_upload(update, context, display_name, description)
        return

    # Edit wizard: name then description.
    edit_step = context.user_data.get("edit_step")
    if edit_step and is_admin(user.id):
        file_id = context.user_data.get("editing_file_id")
        row = fetch_file(file_id) if file_id else None
        if not row:
            context.user_data.pop("edit_step", None)
            context.user_data.pop("editing_file_id", None)
            await message.reply_text("That file no longer exists.")
            return
        if edit_step == "name":
            new_name = row["display_name"] if text.strip().lower() == "/skip" else text.strip()
            if not new_name:
                await message.reply_text("Name cannot be empty. Send a name or /skip.")
                return
            context.user_data["edit_new_name"] = new_name
            context.user_data["edit_step"] = "description"
            await message.reply_text("Send the new description, or /skip to clear it.")
            return
        if edit_step == "description":
            new_description = "" if text.strip().lower() == "/skip" else text.strip()
            with db_connect() as con:
                con.execute(
                    "UPDATE files SET display_name=?, description=? WHERE id=?",
                    (context.user_data["edit_new_name"], new_description, file_id),
                )
            context.user_data.pop("edit_step", None)
            context.user_data.pop("editing_file_id", None)
            context.user_data.pop("edit_new_name", None)
            await message.reply_text("✅ File name and description updated. The stored file was not re-uploaded.")
            await create_backup(context.bot)
            return

    # Support submission.
    if context.user_data.get("support_state") == "write":
        target = context.user_data.get("support_target")
        if not target:
            context.user_data.pop("support_state", None)
            await message.reply_text("Please start Support again from the home menu.")
            return
        with db_connect() as con:
            cur = con.execute(
                """INSERT INTO support_messages
                   (sender_id,sender_username,sender_name,target_admin_id,message_text,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (user.id, user.username, user.first_name or "", target, text, now_text()),
            )
            support_id = cur.lastrowid
        sender = f"@{user.username}" if user.username else (user.first_name or "Unknown")
        try:
            await context.bot.send_message(
                chat_id=target,
                text=f"🆘 NEW SUPPORT MESSAGE #{support_id}\n\n"
                     f"Username: {sender}\nUser ID: {user.id}\n\nMessage:\n{text}",
            )
        except TelegramError:
            await message.reply_text("I couldn't deliver your message to that contact. Please choose another contact.")
        else:
            await message.reply_text("✅ Your support message has been sent.")
            await create_backup(context.bot)
        context.user_data.pop("support_state", None)
        context.user_data.pop("support_target", None)
        return



async def skip_command(update, context):
    user = update.effective_user
    message = update.effective_message
    if not user or not message or not is_admin(user.id):
        return
    step = context.user_data.get("upload_step")
    if step == "name":
        pending = context.user_data.get("pending_catalogue_file")
        if not pending:
            return
        display_name = default_display_name(pending["filename"])
        pending["display_name"] = display_name
        context.user_data["upload_step"] = "description"
        await message.reply_text(
            f"Using filename as display name: {display_name}. "
            "Now send a description, or /skip for no description."
        )
        return
    if step == "description":
        pending = context.user_data.get("pending_catalogue_file")
        if pending:
            await finish_individual_upload(update, context, pending["display_name"], "")
        return
    if context.user_data.get("edit_step") == "name":
        file_id = context.user_data.get("editing_file_id")
        row = fetch_file(file_id) if file_id else None
        if row:
            context.user_data["edit_new_name"] = row["display_name"]
            context.user_data["edit_step"] = "description"
            await message.reply_text("Keeping the current name. Send the new description, or /skip to clear it.")
        return
    if context.user_data.get("edit_step") == "description":
        file_id = context.user_data.get("editing_file_id")
        if file_id:
            with db_connect() as con:
                con.execute(
                    "UPDATE files SET display_name=?, description=? WHERE id=?",
                    (context.user_data.get("edit_new_name", ""), "", file_id),
                )
            context.user_data.pop("edit_step", None)
            context.user_data.pop("editing_file_id", None)
            context.user_data.pop("edit_new_name", None)
            await message.reply_text("✅ File details updated. The stored file was not re-uploaded.")
            await create_backup(context.bot)
        return
    await message.reply_text("There is no step that needs /skip right now.")

# ------------------------------- DB IMPORT / EXPORT ------------------------

async def export_database(chat_id, context):
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "zak_script_hub_latest.db"
        sqlite_snapshot(DB_PATH, path)
        with path.open("rb") as handle:
            await context.bot.send_document(
                chat_id=chat_id,
                document=handle,
                filename="zak_script_hub_latest.db",
                caption="Latest live Zak Script Hub database.",
            )


async def import_database(query, context):
    pending = context.user_data.get("pending_db_import")
    if not pending:
        await query.message.reply_text("No database file is pending. Send it again.")
        return
    with tempfile.TemporaryDirectory() as folder:
        candidate = Path(folder) / "uploaded_database.db"
        tg_file = await context.bot.get_file(pending["file_id"])
        await tg_file.download_to_drive(custom_path=str(candidate))
        if not valid_sqlite(candidate):
            await query.message.reply_text(
                "❌ Invalid or incompatible SQLite database. The live database was not changed."
            )
            context.user_data.pop("pending_db_import", None)
            return
        # Keep an emergency local copy and a channel backup of the current live DB.
        if DB_PATH.exists() and DB_PATH.stat().st_size:
            try:
                await create_backup(context.bot)
            except Exception:
                log.exception("Could not back up current DB before import")
                await query.message.reply_text(
                    "Could not back up the current database to the storage channel. Import cancelled for safety."
                )
                return
            safety = DB_PATH.with_name(
                f"{DB_PATH.stem}_before_import_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
            )
            shutil.copy2(DB_PATH, safety)
        shutil.copy2(candidate, DB_PATH)
        try:
            init_db()
        except Exception:
            log.exception("Imported database schema migration failed")
            await query.message.reply_text("Database migration failed. Restore the previous database backup.")
            return
        context.user_data.pop("pending_db_import", None)
        await query.message.reply_text("✅ Database imported. Creating a fresh recovery backup now.")
        await create_backup(context.bot)


# ------------------------------- OWNER COMMANDS ----------------------------

async def addadmin(update, context):
    if not is_owner(update.effective_user.id):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /addadmin USER_ID")
        return
    target = int(context.args[0])
    with db_connect() as con:
        con.execute("INSERT OR IGNORE INTO admins(user_id,added_at) VALUES(?,?)", (target, now_text()))
    await update.effective_message.reply_text(f"Admin added: {target}")
    await create_backup(context.bot)


async def removeadmin(update, context):
    if not is_owner(update.effective_user.id):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /removeadmin USER_ID")
        return
    target = int(context.args[0])
    if target == OWNER_ID:
        await update.effective_message.reply_text("The owner cannot be removed.")
        return
    with db_connect() as con:
        con.execute("DELETE FROM admins WHERE user_id=?", (target,))
    await update.effective_message.reply_text(f"Admin removed: {target}")
    await create_backup(context.bot)


async def ban_user(update, context):
    if not is_owner(update.effective_user.id):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /ban USER_ID")
        return
    target = int(context.args[0])
    with db_connect() as con:
        con.execute("INSERT OR IGNORE INTO banned(user_id,banned_at) VALUES(?,?)", (target, now_text()))
    await update.effective_message.reply_text(f"User banned: {target}")
    await create_backup(context.bot)


async def unban_user(update, context):
    if not is_owner(update.effective_user.id):
        return
    if not context.args or not context.args[0].isdigit():
        await update.effective_message.reply_text("Usage: /unban USER_ID")
        return
    target = int(context.args[0])
    with db_connect() as con:
        con.execute("DELETE FROM banned WHERE user_id=?", (target,))
    await update.effective_message.reply_text(f"User unbanned: {target}")
    await create_backup(context.bot)


async def send_broadcast(bot, broadcast_text):
    with db_connect() as con:
        ids = [r["user_id"] for r in con.execute("SELECT user_id FROM users").fetchall()]
    sent = failed = 0
    for user_id in ids:
        try:
            await bot.send_message(chat_id=user_id, text=broadcast_text)
            sent += 1
        except TelegramError:
            failed += 1
        await asyncio.sleep(0.05)
    return sent, failed


async def broadcast(update, context):
    if not is_owner(update.effective_user.id):
        return
    broadcast_text = " ".join(context.args).strip()
    if not broadcast_text:
        await update.effective_message.reply_text("Usage: /broadcast Your message")
        return
    sent, failed = await send_broadcast(context.bot, broadcast_text)
    await update.effective_message.reply_text(
        f"Broadcast complete.\nSent: {sent}\nFailed: {failed}"
    )

async def adminhelp_command(update, context):
    if is_admin(update.effective_user.id):
        await update.effective_message.reply_text(
            "Admin Help is available from the Owner / Admin Dashboard."
        )


async def cancel(update, context):
    context.user_data.clear()
    await update.effective_message.reply_text("Current action cancelled.")


async def done(update, context):
    if not is_admin(update.effective_user.id):
        return
    context.user_data["bulk_mode"] = False
    context.user_data.pop("bulk_category", None)
    await update.effective_message.reply_text("✅ Bulk upload mode finished.", reply_markup=admin_markup(update.effective_user.id))


# ------------------------------- STARTUP / JOBS ----------------------------

async def periodic_backup(context):
    try:
        await create_backup(context.bot)
        log.info("Scheduled database backup completed.")
    except Exception:
        log.exception("Scheduled database backup failed")


async def post_init(application):
    try:
        await restore_pinned_backup(application.bot)
    except Exception:
        log.exception("Automatic database recovery failed")
    init_db()
    try:
        chat = await application.bot.get_chat(STORAGE_CHANNEL_ID)
        pinned = chat.pinned_message
        if not pinned or not (
            pinned.document
            and (pinned.document.file_name or "").startswith("zak_script_hub_backup_")
        ):
            await create_backup(application.bot)
    except Exception:
        log.exception("Could not verify/create initial pinned backup")
    me = await application.bot.get_me()
    application.bot_data["bot_username"] = me.username or "YOUR_BOT_USERNAME"


def main():
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is missing. Set it as an environment variable.")
    # Restore is attempted in post_init if DB is absent. Existing DB gets migrations here.
    if DB_PATH.exists() and DB_PATH.stat().st_size:
        init_db()

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("addadmin", addadmin))
    app.add_handler(CommandHandler("removeadmin", removeadmin))
    app.add_handler(CommandHandler("ban", ban_user))
    app.add_handler(CommandHandler("unban", unban_user))
    app.add_handler(CommandHandler("broadcast", broadcast))
    app.add_handler(CommandHandler("adminhelp", adminhelp_command))
    app.add_handler(CommandHandler("cancel", cancel))
    app.add_handler(CommandHandler("skip", skip_command))
    app.add_handler(CommandHandler("done", done))

    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & (filters.Document.ALL | filters.VIDEO | filters.ANIMATION),
        upload_message,
    ))
    app.add_handler(MessageHandler(
        filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
        text_handler,
    ))

    if app.job_queue:
        app.job_queue.run_repeating(
            periodic_backup,
            interval=BACKUP_INTERVAL_MINUTES * 60,
            first=BACKUP_INTERVAL_MINUTES * 60,
        )
    else:
        log.warning("Install python-telegram-bot[job-queue] to enable scheduled backups.")
    log.info("Zak Script Hub starting.")
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
