#!/usr/bin/env python3
"""
ATP Network Hosting Bot V2
Dependencies:
    pip install pyTelegramBotAPI psutil

Environment:
    BOT_TOKEN=...
    OWNER_ID=9232177140   # optional; defaults to the configured owner below

Docker is mandatory. Uploaded code is NEVER executed on the host.
Each hosted bot gets its own Docker container with memory/CPU/PID limits.
Storage uses Docker's per-container writable-layer quota (--storage-opt size=...).
That quota requires a Docker storage driver/filesystem that supports it (commonly
overlay2 on XFS with project quotas). The bot fails closed if Docker rejects it.
"""

import os
import re
import time
import shutil
import sqlite3
import threading
import subprocess
from pathlib import Path
from datetime import datetime, timezone

import psutil
import telebot
from telebot import types

# ------------------------- CONFIG -------------------------

BOT_TOKEN = os.getenv("BOT_TOKEN", "9060657390:AAFQX2IEikwf5mgK_ahC0IyF7eoFe8ENI8s").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "9232177140"))

CHANNELS = ("@atp_nst", "@atp_nst_group")
BASE_DIR = Path(os.getenv("ATP_DATA_DIR", "./atp_hosting_v2")).resolve()
UPLOAD_DIR = BASE_DIR / "uploads"
DB_PATH = BASE_DIR / "hosting.sqlite3"

MAX_USER_BOTS = 5
DEFAULT_STORAGE_MB = 100
MAX_STORAGE_MB = 512
MAX_RAM_MB = 512
CONTAINER_CPUS = "0.50"
CONTAINER_PIDS = "128"
MAX_UPLOAD_MB = 10
DOCKER_IMAGE = "python:3.12-slim"
MONITOR_INTERVAL = 10

BASE_DIR.mkdir(parents=True, exist_ok=True)
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)

if not BOT_TOKEN:
    raise RuntimeError("Set BOT_TOKEN environment variable before starting the bot.")

bot = telebot.TeleBot(BOT_TOKEN, parse_mode="Markdown")
db_lock = threading.RLock()
docker_ready = False
docker_error = "Docker has not been checked yet."
upload_states = {}  # chat_id -> pending upload metadata


# ------------------------- DATABASE -------------------------

def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_lock, db() as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS hosted_bots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT,
                bot_name TEXT NOT NULL,
                main_file TEXT NOT NULL,
                requirements_file TEXT,
                host_dir TEXT NOT NULL,
                container_name TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                storage_mb INTEGER NOT NULL DEFAULT 100,
                ram_mb INTEGER NOT NULL DEFAULT 512,
                created_at TEXT NOT NULL,
                reviewed_at TEXT,
                reviewer_id INTEGER,
                last_error TEXT
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS user_blocks (
                user_id INTEGER PRIMARY KEY,
                blocked_at TEXT NOT NULL,
                reason TEXT
            )
        """)
        con.commit()


def get_bot(bot_id):
    with db() as con:
        return con.execute("SELECT * FROM hosted_bots WHERE id=?", (bot_id,)).fetchone()


def update_bot(bot_id, **fields):
    if not fields:
        return
    allowed = {
        "status", "container_name", "storage_mb", "ram_mb",
        "reviewed_at", "reviewer_id", "last_error"
    }
    if not set(fields).issubset(allowed):
        raise ValueError("Invalid database update field")
    assignments = ", ".join(f"{key}=?" for key in fields)
    values = list(fields.values()) + [bot_id]
    with db_lock, db() as con:
        con.execute(f"UPDATE hosted_bots SET {assignments} WHERE id=?", values)
        con.commit()


def user_bot_count(user_id):
    with db() as con:
        row = con.execute(
            "SELECT COUNT(*) AS n FROM hosted_bots WHERE user_id=? AND status NOT IN ('deleted','declined')",
            (user_id,),
        ).fetchone()
    return int(row["n"])


def list_user_bots(user_id):
    with db() as con:
        return con.execute(
            "SELECT * FROM hosted_bots WHERE user_id=? AND status!='deleted' ORDER BY id DESC",
            (user_id,),
        ).fetchall()


def list_all_bots(status=None):
    with db() as con:
        if status:
            return con.execute(
                "SELECT * FROM hosted_bots WHERE status=? ORDER BY id DESC", (status,)
            ).fetchall()
        return con.execute("SELECT * FROM hosted_bots WHERE status!='deleted' ORDER BY id DESC").fetchall()


# ------------------------- COMMON HELPERS -------------------------

def run_cmd(args, timeout=120, check=True, capture=True):
    """Run a fixed Docker CLI command; never uses shell=True."""
    result = subprocess.run(
        args, text=True, stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
        stderr=subprocess.PIPE if capture else subprocess.DEVNULL,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "unknown Docker error").strip()
        raise RuntimeError(detail[-1800:])
    return result


def docker_check():
    global docker_ready, docker_error
    try:
        run_cmd(["docker", "info"], timeout=15)
        docker_ready = True
        docker_error = ""
    except Exception as exc:
        docker_ready = False
        docker_error = str(exc)
    return docker_ready


def safe_name(value):
    return re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value or "") is not None


def user_folder(user_id, bot_id):
    return UPLOAD_DIR / str(user_id) / f"bot_{bot_id}"


def container_name(bot_id):
    return f"atp-hosted-{bot_id}"


def is_owner(user_id):
    return int(user_id) == OWNER_ID


def is_blocked(user_id):
    with db() as con:
        row = con.execute("SELECT 1 FROM user_blocks WHERE user_id=?", (user_id,)).fetchone()
    return row is not None


def member_check(user_id):
    for channel in CHANNELS:
        try:
            member = bot.get_chat_member(channel, user_id)
            if member.status in ("left", "kicked"):
                return False, None
        except Exception as exc:
            return False, channel
    return True, None


def join_markup():
    markup = types.InlineKeyboardMarkup()
    markup.add(types.InlineKeyboardButton("Join @atp_nst", url="https://t.me/atp_nst"))
    markup.add(types.InlineKeyboardButton("Join @atp_nst_group", url="https://t.me/atp_nst_group"))
    markup.add(types.InlineKeyboardButton("✅ Check membership", callback_data="membership_check"))
    return markup


def allowed(message):
    uid = message.from_user.id
    if is_blocked(uid) and not is_owner(uid):
        bot.send_message(message.chat.id, "⛔ Hosting access is disabled for your account.")
        return False
    ok, failed_channel = member_check(uid)
    if failed_channel:
        bot.send_message(
            message.chat.id,
            f"⚠️ I cannot verify `{failed_channel}`. Ask the owner to add this bot as an administrator there.",
        )
        return False
    if not ok:
        bot.send_message(
            message.chat.id,
            "🔒 Join both required channels before using hosting.",
            reply_markup=join_markup(),
        )
        return False
    return True


def user_keyboard():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.add("📦 My Bots", "➕ Host New Bot")
    m.add("📊 My Usage", "❓ Help")
    return m


def owner_keyboard():
    m = types.ReplyKeyboardMarkup(resize_keyboard=True, row_width=2)
    m.add("📥 Pending Requests", "📦 All Hosted Bots")
    m.add("📊 VPS Monitor", "👥 Users / Access")
    m.add("📢 Broadcast", "❓ Help")
    return m


def main_keyboard(uid):
    return owner_keyboard() if is_owner(uid) else user_keyboard()


def human_time(value):
    try:
        return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return value or "Unknown"


# ------------------------- DOCKER CONTAINERS -------------------------

def create_container(row):
    """
    Create an isolated long-lived container. Bot code is copied into its
    writable layer, not mounted from the host. --storage-opt is mandatory:
    if the host filesystem cannot enforce it, creation fails closed.
    """
    if not docker_check():
        raise RuntimeError(f"Docker unavailable: {docker_error}")

    name = container_name(row["id"])
    # Remove a stale container with the same name, if any.
    run_cmd(["docker", "rm", "-f", name], timeout=30, check=False)

    cmd = [
        "docker", "create",
        "--name", name,
        "--memory", f"{int(row['ram_mb'])}m",
        "--memory-swap", f"{int(row['ram_mb'])}m",
        "--cpus", CONTAINER_CPUS,
        "--pids-limit", CONTAINER_PIDS,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--network", "bridge",
        "--storage-opt", f"size={int(row['storage_mb'])}m",
        "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m",
        DOCKER_IMAGE,
        "sh", "-c", "while :; do sleep 3600; done",
    ]
    result = run_cmd(cmd, timeout=90)
    actual_name = name
    run_cmd(["docker", "start", actual_name], timeout=30)
    run_cmd(["docker", "exec", actual_name, "mkdir", "-p", "/app"], timeout=30)

    folder = Path(row["host_dir"])
    main_path = folder / row["main_file"]
    if not main_path.is_file():
        raise RuntimeError("Uploaded main Python file is missing.")
    run_cmd(["docker", "cp", str(main_path), f"{actual_name}:/app/main.py"], timeout=60)

    req_name = row["requirements_file"]
    if req_name:
        req_path = folder / req_name
        if req_path.is_file():
            run_cmd(["docker", "cp", str(req_path), f"{actual_name}:/app/requirements.txt"], timeout=60)
            # Keep dependencies isolated in this bot's own virtual environment.
            run_cmd(["docker", "exec", actual_name, "python", "-m", "venv", "/opt/venv"], timeout=90)
            run_cmd(
                ["docker", "exec", actual_name, "/opt/venv/bin/pip", "install",
                 "--no-cache-dir", "-r", "/app/requirements.txt"],
                timeout=600,
            )

    # Bot code runs as an unprivileged UID; prepare its log file for appends.
    run_cmd(["docker", "exec", actual_name, "sh", "-c",
             "touch /app/runtime.log && chmod 666 /app/runtime.log && chmod 777 /app"],
            timeout=30)
    update_bot(row["id"], container_name=actual_name, status="stopped", last_error=None)
    return actual_name


def start_container(row):
    if not docker_check():
        raise RuntimeError(f"Docker unavailable: {docker_error}")
    name = row["container_name"] or container_name(row["id"])
    inspect = run_cmd(["docker", "inspect", name], check=False)
    if inspect.returncode != 0:
        raise RuntimeError("Container does not exist. Ask the owner to re-approve/recreate it.")
    state = run_cmd(["docker", "inspect", "--format", "{{.State.Running}}", name], check=False)
    if state.returncode != 0:
        raise RuntimeError("Container is missing. Contact the owner.")
    if state.stdout.strip().lower() != "true":
        run_cmd(["docker", "start", name], timeout=30)
    # Remove stale PID metadata before launching a fresh process.
    run_cmd(["docker", "exec", name, "rm", "-f", "/app/bot.pid"], check=False, timeout=20)
    interpreter = "/opt/venv/bin/python" if row["requirements_file"] else "python"
    run_cmd([
        "docker", "exec", "--user", "10001:10001", name, "sh", "-c",
        f"cd /app; nohup {interpreter} -u /app/main.py >> /app/runtime.log 2>&1 & echo $! > /app/bot.pid"
    ], timeout=30)
    update_bot(row["id"], status="running", last_error=None)


def stop_container(row, status="stopped"):
    name = row["container_name"] or container_name(row["id"])
    run_cmd(["docker", "stop", "--time", "5", name], check=False, timeout=20)
    update_bot(row["id"], status=status)


def delete_container(row):
    name = row["container_name"] or container_name(row["id"])
    run_cmd(["docker", "rm", "-f", name], check=False, timeout=30)


def container_log(row):
    name = row["container_name"] or container_name(row["id"])
    result = run_cmd(
        ["docker", "exec", name, "sh", "-c",
         "tail -c 3500 /app/runtime.log 2>/dev/null || echo 'No runtime logs yet.'"],
        check=False, timeout=20,
    )
    return result.stdout or result.stderr or "No logs available."


def container_usage(row):
    name = row["container_name"] or container_name(row["id"])
    mem = run_cmd(
        ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", name],
        check=False, timeout=20,
    ).stdout.strip()
    size = run_cmd(
        ["docker", "inspect", "--size", "--format", "{{.SizeRw}}", name],
        check=False, timeout=20,
    ).stdout.strip()
    try:
        size_mb = int(size) / (1024 * 1024)
    except Exception:
        size_mb = 0.0
    return mem or "Unavailable", size_mb


def extend_container_storage(row, new_mb):
    """Increase Docker writable-layer quota by committing and recreating stopped container."""
    if not 100 <= new_mb <= MAX_STORAGE_MB:
        raise ValueError("Storage must be between 100 MB and 512 MB.")
    if not docker_check():
        raise RuntimeError(f"Docker unavailable: {docker_error}")
    name = row["container_name"] or container_name(row["id"])
    inspect = run_cmd(["docker", "inspect", name], check=False)
    if inspect.returncode != 0:
        raise RuntimeError("Container not found.")
    # Ensure bot process is stopped before snapshotting.
    stop_container(row, status="stopped")
    snapshot = f"atp-snapshot-{row['id']}"
    run_cmd(["docker", "commit", name, snapshot], timeout=180)
    run_cmd(["docker", "rm", "-f", name], timeout=30)
    try:
        run_cmd([
            "docker", "create", "--name", name,
            "--memory", f"{int(row['ram_mb'])}m",
            "--memory-swap", f"{int(row['ram_mb'])}m",
            "--cpus", CONTAINER_CPUS,
            "--pids-limit", CONTAINER_PIDS,
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true",
            "--network", "bridge",
            "--storage-opt", f"size={new_mb}m",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=32m",
            snapshot, "sh", "-c", "while :; do sleep 3600; done",
        ], timeout=90)
        run_cmd(["docker", "start", name], timeout=30)
        update_bot(row["id"], storage_mb=new_mb, container_name=name, status="stopped")
    except Exception:
        # Do not silently run without the requested quota.
        update_bot(row["id"], status="error", last_error="Storage extension failed; container needs owner attention.")
        raise
    finally:
        run_cmd(["docker", "image", "rm", snapshot], check=False, timeout=30)


# ------------------------- APPROVAL FLOW -------------------------

def notify_owner_request(row):
    uid = row["user_id"]
    username = ("@" + row["username"]) if row["username"] else "not set"
    text = (
        "🆕 *New hosting approval request*\n\n"
        f"🆔 Request: `#{row['id']}`\n"
        f"👤 User ID: `{uid}`\n"
        f"🔗 Username: {username}\n"
        f"🤖 Bot name: `{row['bot_name']}`\n"
        f"📄 Main file: `{row['main_file']}`\n"
        f"📦 Requirements: `{row['requirements_file'] or 'Not supplied'}`\n"
        f"💾 Initial storage: `{row['storage_mb']} MB`\n"
        f"🧠 RAM limit: `{row['ram_mb']} MB`\n"
        "\nReview the attached files before accepting."
    )
    markup = types.InlineKeyboardMarkup(row_width=2)
    markup.add(
        types.InlineKeyboardButton("✅ Accept & Host", callback_data=f"approve:{row['id']}"),
        types.InlineKeyboardButton("❌ Decline", callback_data=f"decline:{row['id']}"),
    )
    bot.send_message(OWNER_ID, text, reply_markup=markup)
    folder = Path(row["host_dir"])
    with open(folder / row["main_file"], "rb") as f:
        bot.send_document(OWNER_ID, f, caption=f"Request #{row['id']} — main Python file")
    if row["requirements_file"]:
        with open(folder / row["requirements_file"], "rb") as f:
            bot.send_document(OWNER_ID, f, caption=f"Request #{row['id']} — requirements.txt")


def create_request(user, chat_id, bot_name, main_file, requirements_file):
    if not is_owner(user.id) and user_bot_count(user.id) >= MAX_USER_BOTS:
        raise RuntimeError("You have reached the maximum of 5 hosted bots.")
    with db_lock, db() as con:
        cur = con.execute(
            """INSERT INTO hosted_bots
            (user_id, username, bot_name, main_file, requirements_file, host_dir,
             status, storage_mb, ram_mb, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
            (
                user.id, user.username, bot_name, main_file, requirements_file,
                str(user_folder(user.id, 0)), DEFAULT_STORAGE_MB, MAX_RAM_MB,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        bot_id = cur.lastrowid
        folder = user_folder(user.id, bot_id)
        folder.mkdir(parents=True, exist_ok=True)
        # Update path now that the ID is known.
        con.execute("UPDATE hosted_bots SET host_dir=? WHERE id=?", (str(folder), bot_id))
        con.commit()
    return get_bot(bot_id)


# ------------------------- BOT COMMANDS / MENUS -------------------------

@bot.message_handler(commands=["start", "help"])
def start(message):
    if not allowed(message):
        return
    bot.send_message(
        message.chat.id,
        "🚀 *ATP Network Hosting Bot V2*\n\n"
        "Host Python Telegram bots in isolated Docker containers.\n"
        "Every new bot requires owner approval before it can run.\n\n"
        "Use ➕ Host New Bot to submit a request.",
        reply_markup=main_keyboard(message.from_user.id),
    )


@bot.message_handler(commands=["status"])
def status_command(message):
    if not allowed(message):
        return
    send_user_usage(message.chat.id, message.from_user.id)


@bot.message_handler(commands=["owner"])
def owner_command(message):
    if not is_owner(message.from_user.id):
        bot.reply_to(message, "⛔ Owner only.")
        return
    bot.send_message(message.chat.id, "👑 *Owner dashboard*", reply_markup=owner_keyboard())


def send_user_bots(chat_id, user_id):
    rows = list_user_bots(user_id)
    if not rows:
        bot.send_message(chat_id, "📦 You haven't submitted any bots yet.")
        return
    markup = types.InlineKeyboardMarkup(row_width=1)
    for row in rows:
        markup.add(types.InlineKeyboardButton(
            f"#{row['id']} · {row['bot_name']} · {row['status']}",
            callback_data=f"details:{row['id']}",
        ))
    bot.send_message(chat_id, "📦 *Your hosted bots and requests:*", reply_markup=markup)


def send_user_usage(chat_id, user_id):
    rows = list_user_bots(user_id)
    active = sum(1 for r in rows if r["status"] == "running")
    limit = "Unlimited" if is_owner(user_id) else str(MAX_USER_BOTS)
    text = (
        "📊 *Your Hosting Usage*\n\n"
        f"🤖 Hosted / requested: `{len(rows)}` / `{limit}`\n"
        f"🟢 Running: `{active}`\n"
        f"💾 Default storage per bot: `{DEFAULT_STORAGE_MB} MB`\n"
        f"📈 Maximum storage per bot: `{MAX_STORAGE_MB} MB`\n"
        f"🧠 RAM limit per bot: `{MAX_RAM_MB} MB`\n"
        f"🔁 Restart policy: `Manual`"
    )
    bot.send_message(chat_id, text)


def send_bot_details(chat_id, row, viewer_id):
    if row["user_id"] != viewer_id and not is_owner(viewer_id):
        bot.send_message(chat_id, "⛔ You cannot manage another user's bot.")
        return
    markup = types.InlineKeyboardMarkup(row_width=2)
    if row["status"] == "running":
        markup.add(types.InlineKeyboardButton("🛑 Stop", callback_data=f"stop:{row['id']}"))
    elif row["status"] in ("stopped", "approved", "crashed", "limit_stopped", "storage_limit"):
        markup.add(types.InlineKeyboardButton("▶️ Start", callback_data=f"startbot:{row['id']}"))
    markup.add(
        types.InlineKeyboardButton("📋 Logs", callback_data=f"logs:{row['id']}"),
        types.InlineKeyboardButton("📊 Usage", callback_data=f"usage:{row['id']}"),
    )
    if is_owner(viewer_id):
        markup.add(
            types.InlineKeyboardButton("💾 Extend Storage", callback_data=f"extend:{row['id']}"),
            types.InlineKeyboardButton("🧠 Set RAM", callback_data=f"ram:{row['id']}"),
        )
        markup.add(types.InlineKeyboardButton("🗑️ Delete Bot", callback_data=f"remove:{row['id']}"))
    text = (
        f"🤖 *Bot #{row['id']} — {row['bot_name']}*\n\n"
        f"👤 Owner: `{row['user_id']}`\n"
        f"📄 File: `{row['main_file']}`\n"
        f"📦 Requirements: `{row['requirements_file'] or 'None'}`\n"
        f"📌 Status: `{row['status']}`\n"
        f"💾 Storage quota: `{row['storage_mb']} MB`\n"
        f"🧠 RAM limit: `{row['ram_mb']} MB`\n"
        f"🗓 Created: `{human_time(row['created_at'])}`"
    )
    if row["last_error"]:
        text += f"\n⚠️ Last error: `{row['last_error'][:500]}`"
    bot.send_message(chat_id, text, reply_markup=markup)


@bot.message_handler(content_types=["document"])
def receive_document(message):
    if not allowed(message):
        return
    state = upload_states.get(message.chat.id)
    if not state:
        bot.send_message(message.chat.id, "First choose ➕ Host New Bot.")
        return

    doc = message.document
    filename = doc.file_name or ""
    expected = state["stage"]
    if (doc.file_size or 0) > MAX_UPLOAD_MB * 1024 * 1024:
        bot.send_message(message.chat.id, f"❌ Maximum file size is {MAX_UPLOAD_MB} MB.")
        return

    if expected == "main":
        if not filename.endswith(".py") or not re.fullmatch(r"[A-Za-z0-9_. -]{1,100}\.py", filename):
            bot.send_message(message.chat.id, "Send a valid `.py` file name.")
            return
        try:
            info = bot.get_file(doc.file_id)
            data = bot.download_file(info.file_path)
            state["main_file"] = "main.py"
            state["main_data"] = data
            state["stage"] = "requirements"
            bot.send_message(
                message.chat.id,
                "✅ Main script received.\n\n"
                "Now send `requirements.txt` as a document, or send /skip if no extra packages are needed.",
            )
        except Exception as exc:
            bot.send_message(message.chat.id, f"Upload failed: {exc}")

    elif expected == "requirements":
        if filename != "requirements.txt":
            bot.send_message(message.chat.id, "Please send a file named exactly `requirements.txt`, or /skip.")
            return
        try:
            info = bot.get_file(doc.file_id)
            data = bot.download_file(info.file_path)
            state["requirements_data"] = data
            finish_submission(message.chat.id, message.from_user, state)
        except Exception as exc:
            bot.send_message(message.chat.id, f"Requirements upload failed: {exc}")


def finish_submission(chat_id, user, state):
    try:
        row = create_request(
            user, chat_id, state["bot_name"], state["main_file"],
            "requirements.txt" if state.get("requirements_data") is not None else None,
        )
        folder = Path(row["host_dir"])
        (folder / "main.py").write_bytes(state["main_data"])
        if state.get("requirements_data") is not None:
            (folder / "requirements.txt").write_bytes(state["requirements_data"])
        upload_states.pop(chat_id, None)
        notify_owner_request(get_bot(row["id"]))
        bot.send_message(
            chat_id,
            f"📨 *Hosting request submitted!*\n\n"
            f"Request ID: `#{row['id']}`\n"
            "Your files have been sent to the owner for review.\n"
            "Your script will not run until it is approved.",
            reply_markup=main_keyboard(user.id),
        )
    except Exception as exc:
        bot.send_message(chat_id, f"❌ Could not submit request: {exc}")


@bot.message_handler(commands=["skip"])
def skip_requirements(message):
    state = upload_states.get(message.chat.id)
    if not state or state.get("stage") != "requirements":
        bot.send_message(message.chat.id, "There is no requirements step to skip.")
        return
    finish_submission(message.chat.id, message.from_user, state)


@bot.message_handler(func=lambda m: True, content_types=["text"])
def menu(message):
    if not allowed(message):
        return
    uid, chat_id, text = message.from_user.id, message.chat.id, (message.text or "").strip()

    if text == "➕ Host New Bot":
        if not is_owner(uid) and user_bot_count(uid) >= MAX_USER_BOTS:
            bot.send_message(chat_id, "⛔ You have reached your limit of 5 hosted bots.")
            return
        msg = bot.send_message(chat_id, "Send a short bot name (letters, numbers, _ or -; max 32 characters).")
        bot.register_next_step_handler(msg, receive_bot_name)

    elif text == "📦 My Bots":
        send_user_bots(chat_id, uid)

    elif text == "📊 My Usage":
        send_user_usage(chat_id, uid)

    elif text == "📥 Pending Requests" and is_owner(uid):
        rows = list_all_bots("pending")
        if not rows:
            bot.send_message(chat_id, "No pending hosting requests.")
        else:
            markup = types.InlineKeyboardMarkup()
            for row in rows:
                markup.add(types.InlineKeyboardButton(
                    f"#{row['id']} · {row['bot_name']} · {row['user_id']}",
                    callback_data=f"details:{row['id']}",
                ))
            bot.send_message(chat_id, "📥 *Pending requests:*", reply_markup=markup)

    elif text == "📦 All Hosted Bots" and is_owner(uid):
        rows = list_all_bots()
        if not rows:
            bot.send_message(chat_id, "No hosted bot records.")
        else:
            markup = types.InlineKeyboardMarkup()
            for row in rows[:100]:
                markup.add(types.InlineKeyboardButton(
                    f"#{row['id']} · {row['bot_name']} · {row['status']}",
                    callback_data=f"details:{row['id']}",
                ))
            bot.send_message(chat_id, "📦 *Hosted bots:*", reply_markup=markup)

    elif text == "📊 VPS Monitor" and is_owner(uid):
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(str(BASE_DIR))
        bot.send_message(
            chat_id,
            "🖥️ *VPS Monitor*\n\n"
            f"CPU: `{psutil.cpu_percent(interval=0.5)}%`\n"
            f"RAM: `{vm.percent}%` used / `{vm.available / 1024**3:.2f} GB` available\n"
            f"Disk: `{disk.percent}%` used / `{disk.free / 1024**3:.2f} GB` free\n"
            f"Docker: `{'Online' if docker_check() else 'Unavailable'}`\n"
            f"{('' if docker_ready else 'Docker error: ' + docker_error[:500])}"
        )

    elif text == "👥 Users / Access" and is_owner(uid):
        bot.send_message(
            chat_id,
            "Owner commands:\n"
            "`/ban USER_ID reason`\n"
            "`/unban USER_ID`\n"
            "`/extend BOT_ID MB` (100–512)\n"
            "`/setram BOT_ID MB` (64–512)\n"
            "`/deletebot BOT_ID`\n"
            "`/broadcast message`",
        )

    elif text == "📢 Broadcast" and is_owner(uid):
        msg = bot.send_message(chat_id, "Send the broadcast text.")
        bot.register_next_step_handler(msg, do_broadcast)

    elif text == "❓ Help":
        bot.send_message(
            chat_id,
            "📖 *Help*\n\n"
            "1. Choose Host New Bot.\n"
            "2. Send the bot name and `.py` file.\n"
            "3. Optionally send `requirements.txt` or `/skip`.\n"
            "4. Wait for owner approval.\n"
            "5. Manage the bot from My Bots.\n\n"
            "Restart is manual. Each bot runs in its own restricted Docker container.",
        )


def receive_bot_name(message):
    if not allowed(message):
        return
    name = (message.text or "").strip()
    if not safe_name(name):
        bot.send_message(message.chat.id, "Invalid name. Use 1–32 letters, numbers, _ or -.")
        return
    upload_states[message.chat.id] = {"bot_name": name, "stage": "main"}
    bot.send_message(message.chat.id, "Now upload the main Python bot file (`.py`) as a Telegram document.")


def do_broadcast(message):
    if not is_owner(message.from_user.id):
        return
    text = (message.text or "").strip()
    if not text:
        bot.send_message(message.chat.id, "Broadcast cancelled: empty message.")
        return
    # Send to distinct user IDs from the bot registry.
    with db() as con:
        users = [r["user_id"] for r in con.execute("SELECT DISTINCT user_id FROM hosted_bots")]
    sent = failed = 0
    for uid in users:
        try:
            bot.send_message(uid, text)
            sent += 1
        except Exception:
            failed += 1
    bot.send_message(message.chat.id, f"📢 Broadcast complete. Sent: {sent}; failed: {failed}.")


# ------------------------- CALLBACKS -------------------------

@bot.callback_query_handler(func=lambda c: True)
def callbacks(call):
    uid, chat_id = call.from_user.id, call.message.chat.id
    data = call.data or ""

    if data == "membership_check":
        ok, err = member_check(uid)
        if err:
            bot.answer_callback_query(call.id, f"Cannot verify {err}.", show_alert=True)
        elif not ok:
            bot.answer_callback_query(call.id, "Join both channels first.", show_alert=True)
        else:
            bot.answer_callback_query(call.id, "Membership verified.")
            bot.send_message(chat_id, "✅ Membership verified.", reply_markup=main_keyboard(uid))
        return

    if is_blocked(uid) and not is_owner(uid):
        bot.answer_callback_query(call.id, "Hosting access is disabled.", show_alert=True)
        return
    if not is_owner(uid):
        ok, err = member_check(uid)
        if not ok:
            bot.answer_callback_query(call.id, "Join required channels first.", show_alert=True)
            return

    parts = data.split(":")
    action = parts[0]
    if len(parts) < 2 or not parts[1].isdigit():
        bot.answer_callback_query(call.id, "Invalid action.", show_alert=True)
        return
    bot_id = int(parts[1])
    row = get_bot(bot_id)
    if not row:
        bot.answer_callback_query(call.id, "Bot record not found.", show_alert=True)
        return

    if action in ("approve", "decline") and not is_owner(uid):
        bot.answer_callback_query(call.id, "Owner only.", show_alert=True)
        return

    if action not in ("approve", "decline") and row["user_id"] != uid and not is_owner(uid):
        bot.answer_callback_query(call.id, "Not your bot.", show_alert=True)
        return

    try:
        if action == "approve":
            if row["status"] != "pending":
                bot.answer_callback_query(call.id, "Request is no longer pending.", show_alert=True)
                return
            if not docker_check():
                bot.answer_callback_query(call.id, "Docker unavailable. Request not approved.", show_alert=True)
                bot.send_message(OWNER_ID, f"⚠️ Docker is unavailable: {docker_error[:700]}")
                return
            update_bot(bot_id, status="provisioning", reviewer_id=uid,
                       reviewed_at=datetime.now(timezone.utc).isoformat())
            try:
                # Ensure the base image exists before creating the container.
                run_cmd(["docker", "pull", DOCKER_IMAGE], timeout=600)
                fresh = get_bot(bot_id)
                create_container(fresh)
                bot.answer_callback_query(call.id, "Approved and container created.")
                bot.send_message(row["user_id"],
                    f"✅ *Hosting approved!*\n\nBot: `{row['bot_name']}`\n"
                    f"Request: `#{bot_id}`\nContainer created. It is stopped until you press Start.")
                bot.send_message(OWNER_ID, f"✅ Request #{bot_id} approved. Container `{container_name(bot_id)}` created.")
            except Exception as exc:
                update_bot(bot_id, status="error", last_error=str(exc)[:1000])
                bot.answer_callback_query(call.id, "Provisioning failed.", show_alert=True)
                bot.send_message(OWNER_ID, f"❌ Provisioning failed for #{bot_id}: `{str(exc)[:1200]}`")
                bot.send_message(row["user_id"], f"⚠️ Your request was reviewed, but hosting setup failed. The owner has been notified.")
        elif action == "decline":
            update_bot(bot_id, status="declined", reviewer_id=uid,
                       reviewed_at=datetime.now(timezone.utc).isoformat())
            bot.answer_callback_query(call.id, "Request declined.")
            bot.send_message(row["user_id"], f"❌ Your hosting request `#{bot_id}` ({row['bot_name']}) was declined by the owner.")
        else:
            bot.answer_callback_query(call.id, "Unknown or unauthorized action.", show_alert=True)
    except Exception as exc:
        bot.answer_callback_query(call.id, "Action failed. Check owner logs.", show_alert=True)
        bot.send_message(OWNER_ID, f"⚠️ Action `{action}` failed for bot #{bot_id}: `{str(exc)[:1000]}`")


def owner_extend_storage(message, bot_id):
    if not is_owner(message.from_user.id):
        return
    try:
        new_mb = int((message.text or "").strip())
        row = get_bot(bot_id)
        if not row:
            raise ValueError("Bot not found.")
        if new_mb <= row["storage_mb"] or new_mb > MAX_STORAGE_MB or new_mb < 100:
            raise ValueError(f"Enter a value greater than current ({row['storage_mb']} MB) and at most 512 MB.")
        extend_container_storage(row, new_mb)
        bot.send_message(message.chat.id, f"✅ Storage for bot #{bot_id} extended to {new_mb} MB. Bot remains stopped; start it manually.")
        bot.send_message(row["user_id"], f"💾 Storage for your bot #{bot_id} is now {new_mb} MB.")
    except Exception as exc:
        bot.send_message(message.chat.id, f"❌ Storage extension failed: {exc}")


def owner_set_ram(message, bot_id):
    if not is_owner(message.from_user.id):
        return
    try:
        new_mb = int((message.text or "").strip())
        if not 64 <= new_mb <= MAX_RAM_MB:
            raise ValueError("RAM must be between 64 and 512 MB.")
        row = get_bot(bot_id)
        if not row:
            raise ValueError("Bot not found.")
        name = row["container_name"] or container_name(bot_id)
        run_cmd(["docker", "update", "--memory", f"{new_mb}m",
                 "--memory-swap", f"{new_mb}m", name], timeout=30)
        update_bot(bot_id, ram_mb=new_mb)
        bot.send_message(message.chat.id, f"✅ RAM limit for bot #{bot_id} set to {new_mb} MB.")
        bot.send_message(row["user_id"], f"🧠 RAM limit for your bot #{bot_id} changed to {new_mb} MB by the owner.")
    except Exception as exc:
        bot.send_message(message.chat.id, f"❌ RAM update failed: {exc}")


# ------------------------- OWNER TEXT COMMANDS -------------------------

@bot.message_handler(commands=["ban", "unban", "extend", "setram", "deletebot", "broadcast"])
def owner_text_commands(message):
    if not is_owner(message.from_user.id):
        bot.reply_to(message, "⛔ Owner only.")
        return
    args = (message.text or "").split(maxsplit=2)
    command = args[0].split("@")[0]

    try:
        if command == "/ban":
            if len(args) < 2:
                raise ValueError("Usage: /ban USER_ID [reason]")
            target = int(args[1])
            reason = args[2] if len(args) > 2 else "No reason supplied"
            with db() as con:
                con.execute("INSERT OR REPLACE INTO user_blocks VALUES (?, ?, ?)",
                            (target, datetime.now(timezone.utc).isoformat(), reason))
                con.commit()
            bot.reply_to(message, f"⛔ User `{target}` blocked.")
        elif command == "/unban":
            target = int(args[1])
            with db() as con:
                con.execute("DELETE FROM user_blocks WHERE user_id=?", (target,))
                con.commit()
            bot.reply_to(message, f"✅ User `{target}` unblocked.")
        elif command == "/extend":
            if len(args) < 3:
                raise ValueError("Usage: /extend BOT_ID MB")
            row = get_bot(int(args[1]))
            if not row:
                raise ValueError("Bot not found.")
            new_mb = int(args[2])
            if new_mb <= row["storage_mb"] or new_mb > MAX_STORAGE_MB:
                raise ValueError("New quota must be greater than current and no more than 512 MB.")
            extend_container_storage(row, new_mb)
            bot.reply_to(message, f"✅ Bot #{row['id']} storage is now {new_mb} MB. It remains stopped.")
        elif command == "/setram":
            if len(args) < 3:
                raise ValueError("Usage: /setram BOT_ID MB")
            row = get_bot(int(args[1]))
            if not row:
                raise ValueError("Bot not found.")
            new_mb = int(args[2])
            if not 64 <= new_mb <= MAX_RAM_MB:
                raise ValueError("RAM must be 64–512 MB.")
            name = row["container_name"] or container_name(row["id"])
            run_cmd(["docker", "update", "--memory", f"{new_mb}m",
                     "--memory-swap", f"{new_mb}m", name])
            update_bot(row["id"], ram_mb=new_mb)
            bot.reply_to(message, f"✅ Bot #{row['id']} RAM set to {new_mb} MB.")
        elif command == "/deletebot":
            row = get_bot(int(args[1]))
            if not row:
                raise ValueError("Bot not found.")
            delete_container(row)
            update_bot(row["id"], status="deleted")
            shutil.rmtree(Path(row["host_dir"]), ignore_errors=True)
            bot.reply_to(message, f"🗑️ Bot #{row['id']} deleted.")
        elif command == "/broadcast":
            if len(args) < 2:
                raise ValueError("Usage: /broadcast MESSAGE")
            text = message.text.split(maxsplit=1)[1]
            with db() as con:
                users = [r["user_id"] for r in con.execute("SELECT DISTINCT user_id FROM hosted_bots")]
            sent = failed = 0
            for target in users:
                try:
                    bot.send_message(target, text)
                    sent += 1
                except Exception:
                    failed += 1
            bot.reply_to(message, f"Broadcast complete. Sent {sent}; failed {failed}.")
    except Exception as exc:
        bot.reply_to(message, f"❌ {exc}")


# ------------------------- RESOURCE MONITOR -------------------------

def monitor_loop():
    while True:
        try:
            for row in list_all_bots("running"):
                name = row["container_name"] or container_name(row["id"])
                inspect = run_cmd(
                    ["docker", "inspect", "--format",
                     "{{.State.Running}} {{.State.OOMKilled}} {{.State.ExitCode}}",
                     name],
                    check=False, timeout=15,
                )
                state = inspect.stdout.strip().split()
                if inspect.returncode != 0 or not state:
                    update_bot(row["id"], status="error", last_error="Container disappeared or could not be inspected.")
                    try:
                        bot.send_message(row["user_id"], f"⚠️ Your bot #{row['id']} container is unavailable. Contact the owner.")
                    except Exception:
                        pass
                    continue
                running = state[0].lower() == "true"
                oom = len(state) > 1 and state[1].lower() == "true"
                process_check = run_cmd(
                    ["docker", "exec", name, "sh", "-c",
                     "pid=$(cat /app/bot.pid 2>/dev/null); "
                     "if [ -z \"$pid\" ] || ! kill -0 \"$pid\" 2>/dev/null; then exit 1; fi; "
                     "state=$(awk '{print $3}' /proc/$pid/stat 2>/dev/null); "
                     "[ \"$state\" != \"Z\" ]"],
                    check=False, timeout=10,
                )
                bot_process_alive = process_check.returncode == 0
                size_result = run_cmd(
                    ["docker", "inspect", "--size", "--format", "{{.SizeRw}}", name],
                    check=False, timeout=10,
                )
                try:
                    used_mb = int(size_result.stdout.strip()) / (1024 * 1024)
                except Exception:
                    used_mb = 0
                if running and used_mb >= row["storage_mb"] * 0.95:
                    stop_container(row, status="storage_limit")
                    try:
                        bot.send_message(
                            row["user_id"],
                            f"💾 Your bot #{row['id']} reached 95% of its {row['storage_mb']} MB storage quota and was stopped to protect its workspace. Ask the owner to extend storage (maximum 512 MB). Restart is manual.",
                        )
                        bot.send_message(
                            OWNER_ID,
                            f"⚠️ Bot #{row['id']} ({row['bot_name']}) is near its storage limit: {used_mb:.1f} MB / {row['storage_mb']} MB.",
                        )
                    except Exception:
                        pass
                elif oom or (running and not bot_process_alive):
                    # Stop the entire container so child processes cannot linger.
                    run_cmd(["docker", "stop", "--time", "5", name], check=False, timeout=20)
                    update_bot(row["id"], status="limit_stopped" if oom else "crashed",
                               last_error="Bot process exited inside its container. This may be an out-of-memory event; manual restart required.")
                    try:
                        bot.send_message(
                            row["user_id"],
                            f"🛑 Your bot #{row['id']} ({row['bot_name']}) stopped inside its container. "
                            f"It may have exceeded its {row['ram_mb']} MB RAM limit or crashed. "
                            "Check logs; restart is manual.",
                        )
                    except Exception:
                        pass
                elif not running:
                    update_bot(row["id"], status="crashed", last_error=f"Container exited (code {state[2] if len(state)>2 else 'unknown'}). Manual restart required.")
                    try:
                        bot.send_message(
                            row["user_id"],
                            f"⚠️ Your bot #{row['id']} stopped unexpectedly. It was not restarted automatically. Check its logs and restart manually.",
                        )
                    except Exception:
                        pass
        except Exception as exc:
            print("Monitor error:", exc)
        time.sleep(MONITOR_INTERVAL)


# ------------------------- STARTUP -------------------------

def main():
    init_db()
    ok = docker_check()
    print("ATP Hosting Bot V2 starting.")
    print("Owner ID:", OWNER_ID)
    print("Docker:", "ready" if ok else f"unavailable: {docker_error}")
    if ok:
        print("Docker storage quota support is checked when each container is created.")
    else:
        print("Hosting requests can be submitted, but approval/provisioning is disabled until Docker works.")
    threading.Thread(target=monitor_loop, daemon=True).start()
    bot.infinity_polling(skip_pending=True, timeout=30, long_polling_timeout=30)


if __name__ == "__main__":
    main()
