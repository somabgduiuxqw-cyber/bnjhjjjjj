#!/usr/bin/env python3
"""
ATP AI bot - a standalone, private, multi-user Telegram coding assistant in ONE file.

    python atp_ai_bot.py            # first run: installs what it needs, asks for API key, model and bot token

Setup: create a bot with @BotFather, run the script, then send  /pair <code>  to your bot to become the owner.
The owner sends /invite and gives the code to a friend, who sends  /join <code>  (or start with --open to let anyone in).

Privacy between regular users:
  * every user has a separate folder (chats, uploads, workspace, settings, GitHub login), and every lookup uses the
    sender's own Telegram id - buttons, chat ids and paths typed by another regular user never resolve to your data
  * the AI's file tools are sandboxed to the user's own folder (symlinks are resolved); guests cannot run shell commands
  * each user signs in to GitHub with their own account
  * the owner CAN view every user's chats and a log of every file (owner dashboard → All chats / Recent files),
    and, if a storage channel is set, keeps a copy of every file and database backups there
  * /wipe deletes your local data, /remove (owner) deletes a user's local data
Honest limits: messages go to your AI provider, and whoever hosts the bot can read its disk.

Features: chats are named by the AI and saved - /chats to browse, open, rename, export, delete; /search; send a file with a
message and the AI reads it (kept until /new); queue while busy; /btw; /ctypes1 detailed or /ctypes2 clean view;
GitHub (/ghauth, /repos, /clone, /create, /fork, /commit, /push); inline permission buttons for the owner.
Owner dashboard (/panel): users, ban/unban, admins, limits, broadcast, all chats, recent files, storage channel
(copies every file + backs up the database there), export/import database, change the AI API base URL and key.

What it installs by itself (first run, no root): pypdf (PDF reading, pip into ~/.atp/pylibs) and git (asks first).
Everything else is the Python standard library. Python 3.8+.  Set ATP_SKIP_SETUP=1 to skip the requirement check.
Environment: TELEGRAM_BOT_TOKEN, MASB_API_KEY, MASB_BASE_URL, MASB_MODEL, ATP_BOT_HOME (data folder, default ~/.atp-bot),
ATP_OPEN=1, ATP_DAILY_LIMIT (guest messages/day), ATP_UPLOAD_TTL_HOURS (auto-delete uploads, default 24), GITHUB_CLIENT_ID.
"""

# ╔══════════════════════════════════════════════════════════════════════════════╗
# ║                         BOT TOKEN CONFIGURATION                              ║
# ║  Fill in between the quotes, save, then run:  python atp_ai_bot.py           ║
# ║  Anything left empty is asked for at start-up (or taken from the environment).║
# ║  KEEP THIS FILE PRIVATE once it holds your token and key.                    ║
# ╚══════════════════════════════════════════════════════════════════════════════╝

BOT_TOKEN = "9137664831:AAHAQz2iGGCSdKn-Wr3u6pKiOhNYFmmBCGM"             # from @BotFather, e.g. "123456789:AAF..."
OWNER_ID = "9232177140"              # your numeric Telegram ID, e.g. "123456789" (empty = pair with /pair CODE)

API_BASE_URL = "https://ai.masb.web.id/v1"          # main AI API, e.g. "https://ai.masb.web.id/v1"
API_KEY = "sk-bansos247-free-ai"               # main AI API key
API_MODEL = ""             # optional: default model ID (empty = pick at first start)

STORAGE_CHANNEL_ID = "-1004455377525"    # channel that receives a copy of every file, e.g. "-1001234567890"
BACKUP_CHANNEL_ID = "-1004455377525"     # channel for database backup files (empty = use the storage channel)

GITHUB_CLIENT_ID = ""      # optional: OAuth App Client ID for GitHub sign-in

# The bot must be an ADMIN of both channels. If you later change the API or a channel from inside the
# bot, that change is kept; editing the value here again overrides it at the next start.
# ═══════════════════════════ end of configuration ═════════════════════════════

import sys

if sys.version_info < (3, 8):
    sys.exit("ATP AI bot needs Python 3.8 or newer (found %d.%d)." % sys.version_info[:2])

import argparse
import base64
import collections
import concurrent.futures
import datetime
import difflib
import fnmatch
import getpass
import hashlib
import html
import io
import importlib
import importlib.util
import json
import os
import platform
import queue
import re
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import zipfile
from pathlib import Path

# packages installed by the first-run setup live here
PYLIBS = Path.home() / ".atp" / "pylibs"
if PYLIBS.is_dir() and str(PYLIBS) not in sys.path:
    sys.path.insert(0, str(PYLIBS))

# ───────────────────────── engine (API client, agent, GitHub) ─────────────────────────
VERSION = "2.1"
CONFIG_PATH = Path.home() / ".masb-code.json"
CHATS_DIR = Path.home() / ".atp" / "chats"
DEFAULT_BASE_URL = "https://ai.masb.web.id/v1"
log = print  # UIs may replace this (used for retry notices)


# ───────────────────────── config ─────────────────────────
def _load_cfg():
    try:
        return json.loads(CONFIG_PATH.read_text())
    except Exception:
        return {}


CFG = _load_cfg()


def save_cfg(**kw):
    """Merge keys into the config file (value None deletes the key). File is chmod 600."""
    for k, v in kw.items():
        if v is None:
            CFG.pop(k, None)
        else:
            CFG[k] = v
    try:
        CONFIG_PATH.write_text(json.dumps(CFG, indent=2))
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass
    except OSError as e:
        log(f"Could not save config: {e}")


class _Settings:
    pass


SET = _Settings()
SET.base_url = (os.environ.get("MASB_BASE_URL") or CFG.get("base_url") or DEFAULT_BASE_URL).rstrip("/")
SET.api_key = os.environ.get("MASB_API_KEY") or CFG.get("api_key") or ""
SET.model = os.environ.get("MASB_MODEL") or CFG.get("model") or ""


def workspace_base():
    env = os.environ.get("MASB_WORKSPACE") or CFG.get("workspace")
    if env:
        return Path(os.path.expanduser(env))
    dl = Path.home() / "Downloads"
    return dl if dl.is_dir() else Path.cwd()


# ───────────────────────── API client ─────────────────────────
class Stopped(Exception):
    pass


RETRY_CODES = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 530}


ROUTER = None          # optional: model -> (base_url, api_key, real_model) for extra API providers
GIT_HOME = None        # optional: empty HOME for git so the server's own git logins are never used


def api_request(path, payload=None, stream=False, stop=None, base=None, key=None):
    req = urllib.request.Request(
        (base or SET.base_url) + path,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={
            "Authorization": f"Bearer {key or SET.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if stream else "application/json",
            "User-Agent": "atp-code/" + VERSION,
        },
        method="POST" if payload is not None else "GET",
    )
    delays = [2, 4, 8, 15]
    for attempt in range(len(delays) + 1):
        try:
            return urllib.request.urlopen(req, timeout=300)
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_CODES or attempt == len(delays):
                raise
            why = f"HTTP {e.code}"
        except urllib.error.URLError as e:
            if attempt == len(delays):
                raise
            why = str(e.reason)
        log(f"  {why} - retrying in {delays[attempt]}s ({attempt + 1}/{len(delays)})...")
        if stop is not None:
            if stop.wait(delays[attempt]):
                raise Stopped()
        else:
            time.sleep(delays[attempt])


def http_error_text(e):
    try:
        body = e.read().decode("utf-8", "replace")
    except Exception:
        body = ""
    if "<html" in body[:600].lower() or "<!doctype" in body[:100].lower():
        m = re.search(r"<title>(.*?)</title>", body, re.S | re.I)
        title = re.sub(r"\s+", " ", m.group(1)).strip() if m else "HTML error page"
        hint = " (Cloudflare can't reach the API server; it is probably offline)" if e.code in (520, 521, 522, 523, 530) else ""
        return f"HTTP {e.code}: {title}{hint}"
    return f"HTTP {e.code}: {body[:800]}"


def describe_error(e):
    if isinstance(e, urllib.error.HTTPError):
        msg = http_error_text(e)
        if e.code in (400, 422):
            msg += "\n(If the model doesn't support tool calling, pick another with /model.)"
        return msg
    if isinstance(e, urllib.error.URLError):
        return f"Connection error: {e.reason}"
    return f"{type(e).__name__}: {e}"


def list_models():
    with api_request("/models") as r:
        data = json.load(r)
    return [m.get("id") for m in data.get("data", []) if m.get("id")]


def _finish_calls(calls):
    return [{"id": calls[i]["id"] or f"call_{i}", "name": calls[i]["name"], "args": calls[i]["args"] or "{}"}
            for i in sorted(calls)]


def chat(messages, tools=None, on_text=None, stream=True, stop=None, resp_slot=None, model=None):
    """One model call. Returns (text, tool_calls). Raises Stopped if `stop` is set meanwhile."""
    payload = {"model": model or SET.model, "messages": messages}
    base = key = None
    route = ROUTER(payload["model"]) if ROUTER else None
    if route:
        base, key, payload["model"] = route
    if tools:
        payload["tools"] = tools
    try:
        if not stream:
            r = api_request("/chat/completions", payload, stop=stop, base=base, key=key)
            if resp_slot is not None:
                resp_slot[:] = [r]
            with r:
                data = json.load(r)
            msg = data["choices"][0]["message"]
            text = msg.get("content") or ""
            if text and on_text:
                on_text(text + "\n")
            calls = {i: {"id": tc.get("id", ""), "name": tc["function"]["name"],
                         "args": tc["function"].get("arguments", "")}
                     for i, tc in enumerate(msg.get("tool_calls") or [])}
            return text, _finish_calls(calls)

        payload["stream"] = True
        parts, calls = [], {}
        r = api_request("/chat/completions", payload, stream=True, stop=stop, base=base, key=key)
        if resp_slot is not None:
            resp_slot[:] = [r]
        with r:
            for raw in r:
                if stop is not None and stop.is_set():
                    raise Stopped()
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                if "error" in chunk:
                    raise RuntimeError(str(chunk["error"]))
                choices = chunk.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    parts.append(piece)
                    if on_text:
                        on_text(piece)
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "args": ""})
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name") and not slot["name"]:
                        slot["name"] = fn["name"]
                    if fn.get("arguments"):
                        slot["args"] += fn["arguments"]
        if parts and on_text:
            on_text("\n" if not parts[-1].endswith("\n") else "")
        return "".join(parts), _finish_calls(calls)
    except Stopped:
        raise
    except Exception:
        if stop is not None and stop.is_set():
            raise Stopped() from None
        raise


# ───────────────────────── tools ─────────────────────────
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", ".idea"}
MAX_OUT = 30000
SAFE_BASH = re.compile(
    r"^(ls|pwd|cat|head|tail|wc|echo|which|whoami|date|uname|tree|du|df|git (status|diff|log|branch|show))\b[^;&|><`$]*$")


DOC_EXTS = {".docx", ".pptx", ".xlsx", ".pdf"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}


def _xml_text(xml):
    xml = re.sub(r"</w:p>|</a:p>|<w:br/>|</row>", "\n", xml)
    xml = re.sub(r"<w:tab/>", "\t", xml)
    xml = re.sub(r"<[^>]+>", "", xml)
    import html
    return html.unescape(xml)


def extract_text(p):
    """Readable text from .docx/.pptx/.xlsx (zip+xml) and .pdf (needs `pdftotext`). Raises ValueError if impossible."""
    import zipfile
    ext = p.suffix.lower()
    if ext == ".pdf":
        try:
            from pypdf import PdfReader  # pip package, installed automatically by atp.py
            reader = PdfReader(str(p))
            if reader.is_encrypted:
                reader.decrypt("")
            return "\n".join((page.extract_text() or "") for page in reader.pages)
        except ImportError:
            pass
        exe = shutil.which("pdftotext")
        if not exe:
            raise ValueError("reading PDFs needs the 'pdftotext' tool (or the 'pypdf' Python package); or ask the user for a text version")
        r = subprocess.run([exe, "-layout", str(p), "-"], capture_output=True, text=True, errors="replace", timeout=60)
        return r.stdout
    with zipfile.ZipFile(p) as z:
        names = z.namelist()
        nat = lambda n: int(re.search(r"(\d+)\.xml$", n).group(1))  # noqa: E731
        if ext == ".docx":
            return _xml_text(z.read("word/document.xml").decode("utf-8", "replace"))
        if ext == ".pptx":
            slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)), key=nat)
            return "\n".join(f"--- slide {i} ---\n" + _xml_text(re.sub(r"</a:t>", "</a:t> ", z.read(n).decode("utf-8", "replace")))
                             for i, n in enumerate(slides, 1))
        shared = []
        if "xl/sharedStrings.xml" in names:
            sx = z.read("xl/sharedStrings.xml").decode("utf-8", "replace")
            shared = [_xml_text(m) for m in re.findall(r"<si>(.*?)</si>", sx, re.S)]
        out = []
        for n in sorted((n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n)), key=nat):
            out.append(f"--- sheet {nat(n)} ---")
            for row in re.findall(r"<row[^>]*>(.*?)</row>", z.read(n).decode("utf-8", "replace"), re.S):
                cells = []
                for attrs, inner in re.findall(r"<c([^>]*)>(.*?)</c>", row, re.S):
                    v = re.search(r"<v>(.*?)</v>", inner, re.S)
                    if 't="s"' in attrs and v and v.group(1).isdigit() and int(v.group(1)) < len(shared):
                        cells.append(shared[int(v.group(1))])
                    elif v:
                        cells.append(v.group(1))
                    elif "<is>" in inner:
                        cells.append(_xml_text(inner))
                    else:
                        cells.append("")
                out.append("\t".join(cells))
        return "\n".join(out)


def _text_of(content):
    if isinstance(content, str) or content is None:
        return content or ""
    return " ".join(part.get("text", "") if part.get("type") == "text" else "[image]" for part in content)


def trunc(s, n=MAX_OUT):
    return s if len(s) <= n else s[:n] + f"\n... [truncated {len(s) - n} chars]"


def diff_lines(old, new, name, limit=60):
    out = list(difflib.unified_diff(old.splitlines(), new.splitlines(), f"a/{name}", f"b/{name}", lineterm="", n=2))
    if len(out) > limit:
        out = out[:limit] + ["... (diff truncated)"]
    return out


def _fn(name, desc, props, required):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": props, "required": required}}}


_S = {"type": "string"}
TOOLS = [
    _fn("read_file", "Read a text file with line numbers. Use offset/limit for large files.",
        {"path": _S, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, ["path"]),
    _fn("write_file", "Create a new file or fully overwrite one. Prefer edit_file for existing files.",
        {"path": _S, "content": _S}, ["path", "content"]),
    _fn("edit_file", "Replace an exact string in a file. old_string must match exactly and be unique unless replace_all is true.",
        {"path": _S, "old_string": _S, "new_string": _S, "replace_all": {"type": "boolean"}},
        ["path", "old_string", "new_string"]),
    _fn("list_dir", "List files and folders in a directory.", {"path": _S}, []),
    _fn("glob", "Find files by glob pattern, e.g. '**/*.py'. Sorted by modification time.",
        {"pattern": _S, "path": _S}, ["pattern"]),
    _fn("grep", "Search file contents with a regex. Returns file:line:text.",
        {"pattern": _S, "path": _S, "include": _S, "case_insensitive": {"type": "boolean"}}, ["pattern"]),
    _fn("bash", "Run a shell command in the project directory (each call is a fresh shell).",
        {"command": _S, "timeout": {"type": "integer", "description": "seconds, max 600"}}, ["command"]),
]

INIT_PROMPT = ("Analyze this codebase and create an AGENT.md file in the project root with: what the project is, "
               "how to build/run/test it, the directory structure, and key conventions a coding agent should follow. "
               "Keep it under 60 lines.")


def _under_any(path, roots):
    return any(path == r or path.startswith(r + os.sep) for r in roots)


def scrub_messages(messages, base, roots):
    """Blank out everything a conversation holds from files under `roots` (tool inputs and outputs)."""
    gone_note = "[removed: the user deleted this file]"

    def gone(path):
        if not path:
            return False
        full = path if os.path.isabs(path) else os.path.join(str(base), path)
        return _under_any(os.path.realpath(full), roots)

    stale = set()
    for m in messages:
        for call in m.get("tool_calls") or []:
            try:
                args = json.loads(call["function"]["arguments"] or "{}")
            except ValueError:
                continue
            if isinstance(args, dict) and gone(str(args.get("path") or "")):
                stale.add(call["id"])
                for key in ("content", "old_string", "new_string"):
                    if key in args:
                        args[key] = gone_note
                call["function"]["arguments"] = json.dumps(args)
        if m["role"] == "tool":
            if m.get("tool_call_id") in stale:
                m["content"] = gone_note
            else:   # grep results look like  path:line:text
                m["content"] = "\n".join(
                    gone_note if (hit := re.match(r"(.+?):\d+:", line)) and gone(hit.group(1)) else line
                    for line in str(m["content"]).split("\n"))
        elif isinstance(m.get("content"), list):   # attached images of deleted files
            text = _text_of(m["content"])
            if any(r in text for r in roots):
                m["content"] = text + " " + gone_note
    # the AI's own replies in a turn that touched a deleted file may quote it: drop them too
    start = 0
    for i in range(len(messages) + 1):
        if i == len(messages) or messages[i]["role"] == "user":
            turn = messages[start:i]
            if any(c["id"] in stale for m in turn for c in (m.get("tool_calls") or [])):
                for m in turn:
                    if m["role"] == "assistant" and m.get("content"):
                        m["content"] = "[reply removed: it was about a file the user deleted]"
            start = i


class Agent:
    """One conversation + working directory.

    emit(kind, text, extra="")  kinds: text | tool | result | info | warn | error
    confirm_cb(summary, preview_lines) -> "y" | "n" | "a"
    """

    def __init__(self, workdir, emit=None, confirm_cb=None):
        self.cwd = Path(workdir).resolve()
        self.emit = emit or (lambda *a, **k: None)
        self.confirm_cb = confirm_cb or (lambda summary, preview: "n")
        self.model = SET.model
        self.auto = False
        self.stream = True
        self.allow = set()
        self.undo_stack = []
        self.stop = threading.Event()
        self._resp = []
        self.extra = {}  # name -> (schema, fn(args)) : frontends can add tools (e.g. send_file)
        self.persist = True  # save conversations to chats_dir
        self.chats_dir = CHATS_DIR
        self.sandbox = None          # Path: file tools may only touch files inside this folder
        self.extra_roots = []        # more folders allowed besides the sandbox (a shared group repository)
        self.allow_shell = True      # False: the bash tool is disabled
        self.gh_token_fn = gh_token  # whose GitHub login git uses inside the shell tool
        self.free_space = None       # callable -> bytes this user may still write (None = unlimited)
        self.conv_id = self.title = self.created = None
        self._save_lock = threading.Lock()
        self.messages = []
        self.reset()

    # ---- state ----
    def system_prompt(self):
        proj = ""
        for name in ("AGENT.md", "CLAUDE.md"):
            f = self.cwd / name
            if f.is_file():
                proj = f"\n\n# Project instructions ({name})\n{f.read_text('utf-8', 'replace')[:8000]}"
                break
        return f"""You are ATP Code, an interactive coding agent. You help users with software engineering tasks by exploring their codebase and using the tools provided.

Guidelines:
- Be concise and direct. Output is shown in a terminal or chat; avoid heavy markdown.
- Explore before you act: use list_dir, glob and grep to find things, and read_file before editing a file.
- Prefer edit_file for changes to existing files; use write_file only for new files or full rewrites.
- Make the smallest change that solves the task and match the existing code style.
- Use bash to run tests, builds, linters and git. Do not run destructive commands unless the user asked.
- Never create documentation files unless asked. Do not invent file contents or paths - check first.
- When done, give a brief summary of what changed.

Environment:
- Working directory: {self.cwd}
- Git repo: {"yes" if (self.cwd / ".git").exists() else "no"}
- Platform: {platform.system()} {platform.release()}
- Today's date: {datetime.date.today().isoformat()}{proj}"""

    def reset(self):
        """Start a fresh conversation (the previous one stays saved)."""
        self.messages = [{"role": "system", "content": self.system_prompt()}]
        self.undo_stack.clear()
        self.conv_id = self.title = self.created = None

    # ---- saved conversations ----
    def _saveable(self):
        msgs = [dict(m, content=_text_of(m["content"]) + (" (image omitted)" if isinstance(m.get("content"), list) else ""))
                if isinstance(m.get("content"), list) else m for m in self.messages[1:]]
        while msgs and msgs[-1]["role"] == "assistant" and msgs[-1].get("tool_calls"):
            msgs.pop()  # never save a half-finished tool round
        return msgs

    def save(self):
        if not self.persist or not self.conv_id:
            return
        with self._save_lock:
            msgs = self._saveable()
            if not msgs:
                return
            data = {"id": self.conv_id, "title": self.title or "", "created": self.created or time.time(),
                    "updated": time.time(), "cwd": str(self.cwd), "model": self.model, "messages": msgs}
            try:
                self.chats_dir.mkdir(parents=True, exist_ok=True)
                tmp = self.chats_dir / (self.conv_id + ".tmp")
                tmp.write_text(json.dumps(data), encoding="utf-8")
                os.replace(tmp, self.chats_dir / (self.conv_id + ".json"))
            except OSError as e:
                log(f"Could not save conversation: {e}")

    def load_conv(self, data):
        """Switch to a saved conversation. Returns False if its folder no longer exists."""
        folder = Path(data.get("cwd") or ".")
        ok = folder.is_dir()
        if ok:
            self.cwd = folder.resolve()
        self.messages = [{"role": "system", "content": self.system_prompt()}] + \
                        [m for m in data["messages"] if m["role"] != "system"]
        self.conv_id, self.title, self.created = data["id"], data.get("title") or None, data.get("created")
        self.undo_stack.clear()
        return ok

    def _name_it(self, text, cid):
        fallback = re.sub(r"\s+", " ", text).strip()[:40] or "Conversation"
        try:
            t, _ = chat([{"role": "system", "content": "Give a short title (2 to 5 words) for a conversation that begins with "
                          "the user's message below. Reply with the title only: no quotes, no trailing punctuation."},
                         {"role": "user", "content": text[:1500]}], stream=False, model=self.model)
            title = re.sub(r"[\r\n\"\u201c\u201d]+", " ", t).strip(" .") or fallback
        except Exception:
            title = fallback
        if self.conv_id == cid:
            self.title = title[:60]
            self.save()
            self.emit("saved", self.title)

    def set_workdir(self, path, reset=False):
        if not self.inside(path):
            raise PermissionError("access denied: that folder is outside your own workspace")
        self.cwd = Path(path).resolve()
        if reset:
            self.reset()
        else:
            self.messages[0]["content"] = self.system_prompt()

    def interrupt(self):
        self.stop.set()
        try:
            if self._resp:
                r = self._resp[0]
                try:  # wake a read that is blocked waiting for the model
                    import socket
                    r.fp.raw._sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                r.close()
        except Exception:
            pass

    # ---- permission ----
    def confirm(self, key, summary, preview=None):
        if self.auto or key in self.allow:
            return True
        ans = self.confirm_cb(summary, preview)
        if ans == "a":
            self.allow.add(key)
            return True
        return ans == "y"

    # ---- paths ----
    def inside(self, p):
        """True if p is within the sandbox (always True when there is no sandbox). Symlinks are resolved."""
        if self.sandbox is None:
            return True
        target = Path(p).resolve()
        for root in [self.sandbox] + list(self.extra_roots):
            try:
                target.relative_to(Path(root).resolve())
                return True
            except ValueError:
                pass
        return False

    def resolve(self, p):
        path = Path(os.path.expanduser(p))
        r = (path if path.is_absolute() else self.cwd / path).resolve()
        if not self.inside(r):
            raise PermissionError("access denied: that path is outside your own workspace")
        if not self.allow_shell and any(part.lower() == ".git" for part in r.parts):
            raise PermissionError("access denied: git's internal files can't be read or changed")
        return r

    def rel(self, p):
        try:
            return os.path.relpath(p, self.cwd)
        except ValueError:
            return str(p)

    @staticmethod
    def walk_files(root):
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d not in SKIP_DIRS]
            for fn in fns:
                yield Path(dp) / fn

    # ---- tool implementations ----
    def t_read_file(self, a):
        p = self.resolve(a["path"])
        if not p.is_file():
            return f"Error: not a file: {p}"
        if p.suffix.lower() in DOC_EXTS:
            try:
                lines = extract_text(p).splitlines()
            except Exception as e:  # noqa: BLE001
                return f"Error: could not read {p.name}: {e}"
        elif p.suffix.lower() in IMAGE_EXTS:
            return "Error: this is an image. If the model supports vision the image is already attached to the conversation."
        else:
            data = p.read_bytes()
            if b"\0" in data[:8000]:
                return "Error: file looks binary"
            lines = data.decode("utf-8", "replace").splitlines()
        off = max(int(a.get("offset") or 1), 1)
        lim = int(a.get("limit") or 2000)
        chunk = lines[off - 1: off - 1 + lim]
        out = "\n".join(f"{i:>6}\t{l[:2000]}" for i, l in enumerate(chunk, off))
        rest = len(lines) - (off - 1 + lim)
        if rest > 0:
            out += f"\n... ({rest} more lines, use offset/limit)"
        return out or "(empty file)"

    def _no_space(self, path, text):
        """Error message if writing `text` to `path` would exceed the user's storage, else None."""
        left = self.free_space() if self.free_space else None
        if left is None:
            return None
        grow = len(text.encode("utf-8", "replace")) - (path.stat().st_size if path.is_file() else 0)
        if grow <= max(left, 0):
            return None
        self.emit("quota", "full")
        return ("Error: STORAGE FULL - this user has no storage space left. Do not retry. Tell them: "
                "please clear up your old files (/files) to generate more files.")

    def t_write_file(self, a):
        p = self.resolve(a["path"])
        new = a["content"]
        existed = p.is_file()
        old = p.read_text("utf-8", "replace") if existed else ""
        full = self._no_space(p, new)
        if full:
            return full
        verb = "Overwrite" if existed else "Create"
        if not self.confirm("write_file", f"{verb} {self.rel(p)}", diff_lines(old, new, p.name)):
            return "User denied permission."
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(new, encoding="utf-8")
        self._remember(p, old if existed else None)
        self.emit("change", "overwrote" if existed else "created", self.rel(p))
        return f"Wrote {len(new.splitlines())} lines to {self.rel(p)}"

    def t_edit_file(self, a):
        p = self.resolve(a["path"])
        if not p.is_file():
            return f"Error: file not found: {p}"
        old_s, new_s = a["old_string"], a["new_string"]
        text = p.read_text("utf-8")
        count = text.count(old_s)
        if count == 0:
            return "Error: old_string not found. Read the file again and copy the text exactly (including whitespace)."
        if count > 1 and not a.get("replace_all"):
            return f"Error: old_string matches {count} places. Add more context or set replace_all=true."
        new_text = text.replace(old_s, new_s) if a.get("replace_all") else text.replace(old_s, new_s, 1)
        full = self._no_space(p, new_text)
        if full:
            return full
        if not self.confirm("edit_file", f"Edit {self.rel(p)}", diff_lines(text, new_text, p.name)):
            return "User denied permission."
        p.write_text(new_text, encoding="utf-8")
        self._remember(p, text)
        self.emit("change", "edited", self.rel(p))
        return f"Edited {self.rel(p)} ({count if a.get('replace_all') else 1} replacement(s))"

    def t_list_dir(self, a):
        p = self.resolve(a.get("path") or ".")
        if not p.is_dir():
            return f"Error: not a directory: {p}"
        items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        return "\n".join(f"{x.name}/" if x.is_dir() else x.name for x in items) or "(empty)"

    def t_glob(self, a):
        root = self.resolve(a.get("path") or ".")
        found = [x for x in root.glob(a["pattern"]) if not any(part in SKIP_DIRS for part in x.parts)]
        found.sort(key=lambda x: x.stat().st_mtime, reverse=True)
        return "\n".join(self.rel(x) for x in found[:300]) or "No matches."

    def t_grep(self, a):
        rx = re.compile(a["pattern"], re.I if a.get("case_insensitive") else 0)
        root = self.resolve(a.get("path") or ".")
        inc = a.get("include")
        files = [root] if root.is_file() else self.walk_files(root)
        results = []
        for f in files:
            if inc and not fnmatch.fnmatch(f.name, inc):
                continue
            if self.sandbox is not None and not self.inside(f):  # e.g. a symlink pointing outside
                continue
            try:
                text = f.read_text("utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for n, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    results.append(f"{self.rel(f)}:{n}:{line[:300]}")
                    if len(results) >= 200:
                        return "\n".join(results) + "\n... (stopped at 200 matches)"
        return "\n".join(results) or "No matches."

    def t_bash(self, a):
        if not self.allow_shell:
            return "Error: shell commands are disabled for this account. Write or edit files instead, and tell the user how to run them."
        cmd = a["command"]
        timeout = min(int(a.get("timeout") or 120), 600)
        first = cmd.strip().split()[0] if cmd.strip() else ""
        if not SAFE_BASH.match(cmd.strip()):
            if not self.confirm(f"bash:{first}", f"Run: {cmd}"):
                return "User denied permission."
            self.emit("change", "ran", cmd.strip().splitlines()[0][:90])
        code, out = self.shell(cmd, timeout)
        return trunc(out.strip() or "(no output)") + f"\n[exit code {code}]"

    def shell(self, cmd, timeout=120):
        """Run a shell command in the project dir with GitHub auth for git. Stoppable. Returns (code, output)."""
        kw = {"start_new_session": True} if os.name != "nt" else {}
        proc = subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                errors="replace", cwd=str(self.cwd), env=git_env(self.gh_token_fn()), **kw)
        t0 = time.time()
        while True:
            try:
                out, err = proc.communicate(timeout=0.3)
                break
            except subprocess.TimeoutExpired:
                why = "interrupted" if self.stop.is_set() else ("timed out" if time.time() - t0 > timeout else "")
                if why:
                    try:
                        if os.name != "nt":
                            import signal
                            os.killpg(proc.pid, signal.SIGKILL)
                        else:
                            proc.kill()
                    except Exception:
                        pass
                    proc.communicate()
                    return -1, f"Error: command {why}"
        text = out + (("\n" if out else "") + "[stderr]\n" + err if err else "")
        return proc.returncode, text

    # ---- undo ----
    def _remember(self, path, old):
        self.undo_stack.append((str(path), old))
        del self.undo_stack[:-50]

    def undo_last(self):
        if not self.undo_stack:
            return "Nothing to undo."
        path, old = self.undo_stack.pop()
        p = Path(path)
        if old is None:
            p.unlink(missing_ok=True)
            return f"Removed {self.rel(p)} (it was created by the agent)."
        p.write_text(old, encoding="utf-8")
        return f"Restored {self.rel(p)} to its previous content."

    def forget(self, deleted, shown):
        """The user deleted these paths: remove their contents from this conversation and from undo."""
        roots = [os.path.realpath(str(d)) for d in deleted]
        self.undo_stack = [(p, old) for p, old in self.undo_stack if not _under_any(os.path.realpath(p), roots)]
        if len(self.messages) > 1:
            scrub_messages(self.messages, self.cwd, roots)
            self.messages.append({"role": "user", "content": f"[Note: I deleted these files from the server: {shown}. "
                                  "They no longer exist - do not use or repeat their earlier contents.]"})
            self.messages.append({"role": "assistant", "content": "Understood. Those files are gone and I won't use them."})
            self.save()

    # ---- agent loop ----
    @staticmethod
    def _label(args):
        return ", ".join(f"{k}={json.dumps(v)[:60]}" for k, v in args.items()
                         if k not in ("content", "old_string", "new_string"))

    def execute(self, name, raw):
        if name in self.extra:
            fn = self.extra[name][1]
        else:
            fn = getattr(self, "t_" + name, None)
            if not fn or name not in {t["function"]["name"] for t in TOOLS}:
                return f"Error: unknown tool '{name}'"
        try:
            args = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError as e:
            return f"Error: arguments were not valid JSON: {e}"
        self.emit("tool", name, self._label(args))
        try:
            result = trunc(str(fn(args)))
        except KeyError as e:
            return f"Error: missing required argument {e}"
        except Exception as e:  # noqa: BLE001
            return f"Error: {type(e).__name__}: {e}"
        if result.startswith("User denied"):
            self.emit("change", "denied", f"{name} {self._label(args)[:60]}")
        lines = result.splitlines()
        self.emit("result", (lines[0][:100] if lines else "") + (f" (+{len(lines) - 1} lines)" if len(lines) > 1 else ""))
        return result

    def _strip_images(self):
        for m in self.messages:
            if isinstance(m.get("content"), list):
                m["content"] = _text_of(m["content"]) + " (image omitted: this model can't view images)"

    def run(self, user_text, images=None):
        """Process one user request to completion (may take many model/tool rounds).
        images: optional [(mime, bytes)] sent to the model as image_url parts (vision)."""
        if self.persist and self.conv_id is None:
            self.conv_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex()
            self.created = time.time()
            threading.Thread(target=self._name_it, args=(user_text, self.conv_id), daemon=True).start()
        try:
            self._run(user_text, images)
        finally:
            self.save()

    def _run(self, user_text, images):
        self.stop.clear()
        content = user_text
        if images:
            content = [{"type": "text", "text": user_text}] + [
                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(raw).decode()}"}}
                for mime, raw in images]
        self.messages.append({"role": "user", "content": content})
        tools = TOOLS + [schema for schema, _ in self.extra.values()]
        while True:
            self.emit("assistant", "")
            try:
                text, calls = chat(self.messages, tools, on_text=lambda t: self.emit("text", t),
                                   stream=self.stream, stop=self.stop, resp_slot=self._resp, model=self.model)
            except Stopped:
                self.emit("info", "interrupted")
                return
            except urllib.error.HTTPError as e:
                if e.code in (400, 422) and any(isinstance(m.get("content"), list) for m in self.messages):
                    self._strip_images()
                    self.emit("warn", "The model rejected the image - continuing without it.")
                    continue
                raise
            msg = {"role": "assistant", "content": text or ""}
            if calls:
                msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                      "function": {"name": c["name"], "arguments": c["args"]}} for c in calls]
            self.messages.append(msg)
            if not calls:
                return
            for c in calls:
                result = "Interrupted by user." if self.stop.is_set() else self.execute(c["name"], c["args"])
                self.messages.append({"role": "tool", "tool_call_id": c["id"], "content": result})
            self.save()
            if self.stop.is_set():
                self.emit("info", "interrupted")
                return

    # ---- side features ----
    def transcript(self, n=30, limit=12000):
        out = []
        for m in self.messages[1:][-n:]:
            if m["role"] == "tool":
                out.append(f"[tool result] {_text_of(m['content'])[:300]}")
            elif m.get("tool_calls"):
                names = ", ".join(t["function"]["name"] for t in m["tool_calls"])
                out.append(f"assistant: {_text_of(m['content'])[:600]} [called: {names}]")
            else:
                out.append(f"{m['role']}: {_text_of(m['content'])[:800]}")
        return "\n".join(out)[-limit:]

    def btw(self, question):
        """Answer a side question using the conversation as context, without touching the history."""
        msgs = [
            {"role": "system", "content": "You answer a quick side question while the user's main coding task continues "
                                          "in the background. Use the transcript only as context. Be brief (under 120 words). "
                                          "You cannot use tools or change files."},
            {"role": "user", "content": f"Conversation so far:\n{self.transcript()}\n\nSide question: {question}"},
        ]
        text, _ = chat(msgs, stream=False, model=self.model)
        return text.strip()

    def compact(self):
        req = self.messages + [{"role": "user", "content":
                                "Summarize our conversation so far in detail: goals, files read or changed, decisions, "
                                "current state and next steps. This summary will replace the history."}]
        text, _ = chat(req, stream=False, model=self.model)
        self.messages = [self.messages[0],
                         {"role": "user", "content": "Summary of the conversation so far:\n" + text},
                         {"role": "assistant", "content": "Understood. I'll continue from that summary."}]
        return len(text)

    def export_markdown(self, path):
        lines = [f"# ATP session - {datetime.datetime.now():%Y-%m-%d %H:%M}", f"\nFolder: `{self.cwd}`  \nModel: `{self.model}`\n"]
        for m in self.messages[1:]:
            if m["role"] == "user":
                lines.append(f"\n## You\n\n{_text_of(m['content'])}")
            elif m["role"] == "assistant":
                if m.get("content"):
                    lines.append(f"\n## ATP\n\n{m['content']}")
                for t in m.get("tool_calls") or []:
                    lines.append(f"\n> tool: `{t['function']['name']}` {t['function']['arguments'][:200]}")
        Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def context_info(self):
        chars = sum(len(_text_of(m.get("content"))) for m in self.messages)
        return len(self.messages) - 1, chars // 4


# ───────────────────────── GitHub ─────────────────────────
GH_API = "https://api.github.com"
REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


class GitHubError(Exception):
    pass


def gh_token():
    return CFG.get("github_token") or os.environ.get("GITHUB_TOKEN") or ""


def gh_user():
    return CFG.get("github_user") or {}


def isolate_git(env):
    """Ignore the server's global git config, credential stores and ~/.netrc."""
    if GIT_HOME:
        env.update(HOME=str(GIT_HOME), XDG_CONFIG_HOME=str(GIT_HOME), GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        env.pop("GIT_ASKPASS", None)
        env.pop("SSH_ASKPASS", None)
    return env


def git_env(token=None):
    """Environment that lets `git` talk to github.com with our token, without writing it to disk."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if token:
        b64 = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                   GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {b64}")
    return env


def gh_api(method, path, token, body=None):
    req = urllib.request.Request(
        GH_API + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "atp-code", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read().decode()).get("message", "")
        except Exception:
            msg = ""
        raise GitHubError(f"GitHub {e.code}: {msg or e.reason}") from None
    except urllib.error.URLError as e:
        raise GitHubError(f"Could not reach GitHub: {e.reason}") from None


def _gh_form(url, data):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(),
                                 headers={"Accept": "application/json", "User-Agent": "atp-code"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise GitHubError(f"GitHub {e.code}: {e.read().decode('utf-8', 'replace')[:200]}") from None
    except urllib.error.URLError as e:
        raise GitHubError(f"Could not reach GitHub: {e.reason}") from None


def gh_save_token(token):
    u = gh_api("GET", "/user", token)
    save_cfg(github_token=token, github_user={"login": u["login"], "id": u["id"], "name": u.get("name") or u["login"]})
    return CFG["github_user"]


def gh_device_login(client_id, on_code, open_browser=True, stop=None, save=True):
    """GitHub device flow. on_code(user_code, verification_uri) is called once; blocks until authorised.
    save=True stores the login in the config file; save=False returns {token, login, id, name} for the caller to keep."""
    dc = _gh_form("https://github.com/login/device/code", {"client_id": client_id, "scope": "repo workflow"})
    if "device_code" not in dc:
        raise GitHubError(dc.get("error_description") or dc.get("error") or "GitHub refused the request "
                          "(is 'Enable Device Flow' ticked on your OAuth app?)")
    on_code(dc["user_code"], dc["verification_uri"])
    if open_browser:
        open_url(dc["verification_uri"])
    interval, deadline = int(dc.get("interval", 5)), time.time() + int(dc.get("expires_in", 900))
    while time.time() < deadline:
        if (stop.wait(interval) if stop is not None else time.sleep(interval)):
            raise Stopped()
        r = _gh_form("https://github.com/login/oauth/access_token",
                     {"client_id": client_id, "device_code": dc["device_code"],
                      "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        if r.get("access_token"):
            if save:
                return gh_save_token(r["access_token"])
            u = gh_api("GET", "/user", r["access_token"])
            return {"token": r["access_token"], "login": u["login"], "id": u["id"], "name": u.get("name") or u["login"]}
        err = r.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval = int(r.get("interval", interval + 5))
            continue
        raise GitHubError(r.get("error_description") or err or "authorisation failed")
    raise GitHubError("The code expired. Run /ghauth again.")


def open_url(url):
    """Open a link in the user's browser (Termux has its own opener)."""
    try:
        if shutil.which("termux-open-url"):
            subprocess.run(["termux-open-url", url], capture_output=True, timeout=10)
        else:
            webbrowser.open(url)
    except Exception:
        pass


def gh_logout():
    save_cfg(github_token=None, github_user=None)


def gh_list_repos(token):
    repos = gh_api("GET", "/user/repos?per_page=100&sort=pushed&affiliation=owner,collaborator,organization_member", token)
    return [{"full_name": r["full_name"], "private": r["private"], "description": r.get("description") or ""}
            for r in repos]


def gh_create_repo(token, name, description="", private=True):
    return gh_api("POST", "/user/repos", token, {"name": name, "description": description,
                                                  "private": private, "auto_init": True})


def gh_fork(token, full_name):
    if not REPO_RE.match(full_name):
        raise GitHubError("Use the form owner/name")
    return gh_api("POST", f"/repos/{full_name}/forks", token, {})


def origin_repo(path):
    """owner/name of a cloned GitHub repository, read from its config."""
    try:
        m = re.search(r"github\.com[/:]([\w.-]+/[\w.-]+?)(?:\.git)?\s*$", (Path(path) / ".git" / "config").read_text(), re.M)
        return m.group(1) if m else ""
    except OSError:
        return ""


def gh_clone(full_name, parent, token, say=None, upstream=None, user=None):
    """Clone owner/name into parent/<name> (reuses an existing clone). Returns the path."""
    say = say or (lambda m: None)
    if not REPO_RE.match(full_name) or {".", ".."} & set(full_name.split("/")):
        raise GitHubError("Use the form owner/name")
    parent = Path(parent)
    parent.mkdir(parents=True, exist_ok=True)
    dest = parent / full_name.split("/")[1]
    env = isolate_git(git_env(token))
    if (dest / ".git").is_dir() and origin_repo(dest).lower() != full_name.lower():
        dest = parent / full_name.replace("/", "-")          # same name, different owner: keep them apart
    if (dest / ".git").is_dir():
        say(f"Using existing clone at {dest}")
        subprocess.run(["git", "pull", "--ff-only"], cwd=dest, env=env, capture_output=True, text=True)
        return dest
    if dest.exists() and any(dest.iterdir()):
        dest = parent / full_name.replace("/", "-")
    say(f"Cloning {full_name} ...")
    err = ""
    for attempt in range(5):  # a fresh fork can take a few seconds to become cloneable
        r = subprocess.run(["git", "clone", f"https://github.com/{full_name}.git", str(dest)],
                           env=env, capture_output=True, text=True)
        if r.returncode == 0:
            break
        err = (r.stderr or r.stdout).strip()
        if "not found" in err.lower() and attempt < 4:
            time.sleep(3)
            continue
        raise GitHubError(err or "git clone failed")
    if upstream:
        subprocess.run(["git", "remote", "add", "upstream", f"https://github.com/{upstream}.git"], cwd=dest,
                       capture_output=True, text=True)
    gh_git_identity(dest, user)
    return dest


def gh_git_identity(repo, user=None):
    """Give the repo a commit identity if git has none configured."""
    u = user or gh_user()
    if not u:
        return
    have = subprocess.run(["git", "config", "user.email"], cwd=repo, capture_output=True, text=True).stdout.strip()
    if not have:
        subprocess.run(["git", "config", "user.name", u.get("name") or u["login"]], cwd=repo)
        subprocess.run(["git", "config", "user.email", f"{u['id']}+{u['login']}@users.noreply.github.com"], cwd=repo)


def git_run(cwd, *args, token=None):
    """token=None uses the config-file login; pass a string (even "") to use exactly that login."""
    r = subprocess.run(["git", *args], cwd=str(cwd), env=git_env(gh_token() if token is None else token),
                       capture_output=True, text=True)
    return r.returncode, ((r.stdout or "") + (r.stderr or "")).rstrip()


# ───────────────────────── saved conversations ─────────────────────────
def list_chats(d=None):
    out = []
    for f in Path(d or CHATS_DIR).glob("*.json"):
        try:
            d = json.loads(f.read_text("utf-8"))
            out.append({"id": d["id"], "title": d.get("title") or "(untitled)", "updated": d.get("updated", 0),
                        "cwd": d.get("cwd", ""), "model": d.get("model", ""),
                        "n": sum(1 for m in d["messages"] if m["role"] == "user")})
        except Exception:
            continue
    return sorted(out, key=lambda x: -x["updated"])


def read_chat(cid, d=None):
    return json.loads((Path(d or CHATS_DIR) / f"{cid}.json").read_text("utf-8"))


def delete_chat(cid, d=None):
    (Path(d or CHATS_DIR) / f"{cid}.json").unlink(missing_ok=True)


def rename_chat(cid, title, d=None):
    path = Path(d or CHATS_DIR) / f"{cid}.json"
    data = json.loads(path.read_text("utf-8"))
    data["title"] = title[:60]
    path.write_text(json.dumps(data), encoding="utf-8")


def messages_to_markdown(data):
    lines = [f"# {data.get('title') or 'Conversation'}", f"\nModel: `{data.get('model', '')}`\n"]
    for m in data["messages"]:
        if m["role"] == "user":
            lines.append(f"\n## You\n\n{_text_of(m['content'])}")
        elif m["role"] == "assistant" and m.get("content"):
            lines.append(f"\n## ATP\n\n{_text_of(m['content'])}")
    return "\n".join(lines) + "\n"


def ago(ts):
    d = max(0, time.time() - ts)
    if d < 60:
        return "just now"
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= size:
            return f"{int(d // size)}{unit} ago"


def change_from_call(name, raw_args):
    """(verb, subject) for a stored tool call, used when replaying a saved conversation in the clean view."""
    try:
        a = json.loads(raw_args or "{}")
    except json.JSONDecodeError:
        return None
    if name == "write_file":
        return "wrote", a.get("path", "")
    if name == "edit_file":
        return "edited", a.get("path", "")
    if name == "bash" and not SAFE_BASH.match(str(a.get("command", "")).strip()):
        return "ran", str(a.get("command", "")).splitlines()[0][:90] if a.get("command") else ""
    return None


# ═════════════════════════ ATP AI bot: multi-user Telegram bot, private by design ═════════════════════════
core = sys.modules[__name__]   # engine and bot live in this one file

BOT_HOME = Path(os.environ.get("ATP_BOT_HOME") or Path.home() / ".atp-bot")
USERS_DIR = BOT_HOME / "users"
ACCESS_FILE = BOT_HOME / "access.json"
TG_BASE = os.environ.get("TG_API_BASE", "https://api.telegram.org")
MAX_DOWNLOAD = 20 * 1024 * 1024      # Telegram bots can only download files up to 20 MB
MAX_VISION = 5 * 1024 * 1024
CHAT_ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
DAILY_LIMIT = int(os.environ.get("ATP_DAILY_LIMIT", "0") or 0)      # messages per day for guests, 0 = unlimited
esc = html.escape

COMMANDS = [
    ("menu", "Main menu with buttons"),
    ("new", "Start a new chat (your uploads from the old one are deleted)"),
    ("chats", "Browse, open, rename, export or delete your saved chats"),
    ("search", "Search your chats: /search words"),
    ("rename", "Rename the current chat: /rename title"),
    ("export", "Send the current chat as a markdown file"),
    ("files", "Browse your files and folders, select and delete"),
    ("usage", "Your storage and today's usage"),
    ("settings", "Chat view, auto-send, photos, model"),
    ("support", "Send a message to the owner or an admin"),
    ("github", "GitHub menu: sign in, repos, commit, push"),
    ("library", "Browse and download shared files"),
    ("group", "Group work: share a repository by link"),
    ("pull", "git pull"),
    ("get", "Send me a file from your workspace: /get name"),
    ("stop", "Stop the running task (/stop all also clears the queue)"),
    ("queue", "Show queued requests"),
    ("btw", "Side question without interrupting: /btw question"),
    ("model", "Pick the model"),
    ("ctypes1", "Chat view 1: detailed (tool steps)"),
    ("ctypes2", "Chat view 2: clean (messages + one-line file info)"),
    ("autosend", "Toggle: automatically receive files the AI creates or edits"),
    ("vision", "Toggle sending photos to the model"),
    ("undo", "Undo the last file change"),
    ("repos", "Pick one of your GitHub repositories"),
    ("clone", "Clone a repo: /clone owner/name"),
    ("create", "Create a repo: /create name [public]"),
    ("fork", "Fork a repo: /fork owner/name"),
    ("ghauth", "Sign in to GitHub (device code)"),
    ("ghlogout", "Sign out of GitHub"),
    ("status", "git status"),
    ("diff", "git diff"),
    ("commit", "Commit everything: /commit message"),
    ("push", "git push"),
    ("privacy", "How your data is kept private"),
    ("wipe", "Delete ALL your chats, files and GitHub login"),
    ("whoami", "Show your model, folder and GitHub account"),
    ("help", "Show help"),
]
OWNER_COMMANDS = [
    ("panel", "Owner panel (buttons)"),
    ("stats", "Status: users, active, usage, admins, banned"),
    ("broadcast", "Message all users: /broadcast text"),
    ("addadmin", "/addadmin USER_ID"),
    ("removeadmin", "/removeadmin USER_ID"),
    ("ban", "/ban USER_ID"),
    ("unban", "/unban USER_ID"),
    ("setlimit", "Storage limit: /setlimit USER_ID MB"),
    ("users", "User list"),
    ("invite", "One-time invite code"),
    ("remove", "Remove a user and their data: /remove USER_ID"),
    ("auto", "Toggle auto-approve for your own commands"),
    ("allchats", "Browse every user's saved chats"),
    ("changeapi", "Set the main API base URL and key"),
    ("apis", "Main and extra AI APIs: add or delete"),
    ("exportdb", "Export the bot's database"),
    ("importdb", "Import a database file"),
]
SEND_FILE = core._fn("send_file", "Send a file from the user's workspace to them in Telegram.",
                     {"path": core._S, "caption": core._S}, ["path"])
CHANGE_FMT = {"created": "✚ Created", "overwrote": "✎ Rewrote", "edited": "✎ Edited", "ran": "▶ Ran", "denied": "✖ Denied"}
GH_HELP = ("To sign in with a device code the bot owner needs a free GitHub OAuth App (once):\n"
           "GitHub > Settings > Developer settings > OAuth Apps > New. Any name, callback http://localhost, "
           "tick <b>Enable Device Flow</b>, then send:\n<code>/ghauth YOUR_CLIENT_ID</code>")
PRIVACY = ("🔒 <b>Privacy</b>\n"
           "• Every user has a separate space: chats, files, settings and GitHub login are stored per user - "
           "other regular users cannot see them.\n"
           "• The bot owner can view any user's chats and a log of every file from their dashboard (for support and moderation).\n"
           "• Files may also be copied to the owner's storage channel as a backup.\n"
           "• Your files are only visible to the AI working for you; guests cannot run shell commands or leave their own folder.\n"
           "• Uploaded files are deleted when you send /new. /wipe deletes your local copy (a storage-channel backup, if any, is separate).\n"
           "• Be aware: your messages are sent to the AI provider, and whoever hosts this bot can technically read its disk.")


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def write_private(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(data, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


class TgError(Exception):
    pass


# ───────────────────────── users, roles, limits, usage, support (SQLite) ─────────────────────────
DEFAULT_STORAGE_MB = int(os.environ.get("ATP_STORAGE_MB", "100") or 100)
DEFAULT_MIN_FREE_MB = 300      # keep at least this much free on the VPS for guests' uploads and files
MB = 1024 * 1024


def today():
    return time.strftime("%Y-%m-%d")


class Access:
    def __init__(self):
        private_dir(BOT_HOME)
        self.lock = threading.RLock()
        path = BOT_HOME / "bot.sqlite3"
        self.con = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self.con.row_factory = sqlite3.Row
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        with self.lock, self.con:
            self.con.executescript("""
            CREATE TABLE IF NOT EXISTS users (user_id INTEGER PRIMARY KEY, name TEXT, role TEXT NOT NULL DEFAULT 'user',
                joined_at REAL, last_active REAL, storage_mb INTEGER, daily_limit INTEGER);
            CREATE TABLE IF NOT EXISTS banned (user_id INTEGER PRIMARY KEY, banned_at REAL);
            CREATE TABLE IF NOT EXISTS invites (code TEXT PRIMARY KEY, expires REAL);
            CREATE TABLE IF NOT EXISTS usage (day TEXT, user_id INTEGER, messages INTEGER NOT NULL DEFAULT 0,
                files INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, user_id));
            CREATE TABLE IF NOT EXISTS support (id INTEGER PRIMARY KEY AUTOINCREMENT, sender_id INTEGER, sender_name TEXT,
                target_id INTEGER, text TEXT, created_at REAL, status TEXT NOT NULL DEFAULT 'open');
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
            CREATE TABLE IF NOT EXISTS file_log (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER,
                name TEXT, relpath TEXT, kind TEXT, size INTEGER, storage_message_id INTEGER, created_at REAL);
            CREATE TABLE IF NOT EXISTS repo_groups (code TEXT PRIMARY KEY, creator INTEGER, repo TEXT, dir TEXT, created_at REAL);
            CREATE TABLE IF NOT EXISTS group_members (code TEXT, user_id INTEGER, joined_at REAL, PRIMARY KEY (code, user_id));
            CREATE TABLE IF NOT EXISTS categories (key TEXT PRIMARY KEY, label TEXT, extensions TEXT, position INTEGER);
            CREATE TABLE IF NOT EXISTS library (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, original_name TEXT, category TEXT,
                description TEXT, file_id TEXT, kind TEXT, size INTEGER, storage_message_id INTEGER, uploaded_by INTEGER,
                uploaded_at REAL, downloads INTEGER NOT NULL DEFAULT 0);
            """)
        self._migrate_json()

    def _migrate_json(self):
        """Import users from the earlier access.json version of this bot, once."""
        if self.setting("migrated") or not ACCESS_FILE.is_file():
            return
        try:
            old = json.loads(ACCESS_FILE.read_text("utf-8"))
            for uid, info in old.get("members", {}).items():
                self.add(int(uid), info.get("name") or uid)
            if old.get("owner"):
                self.set_owner(old["owner"], "owner")
        except Exception as e:  # noqa: BLE001
            print(f"Could not import access.json: {e}")
        self.set_setting("migrated", "1")

    def q(self, sql, *args):
        with self.lock:
            return self.con.execute(sql, args).fetchall()

    def x(self, sql, *args):
        with self.lock, self.con:
            return self.con.execute(sql, args)

    def setting(self, key, default=""):
        rows = self.q("SELECT value FROM settings WHERE key=?", key)
        return rows[0]["value"] if rows else default

    def set_setting(self, key, value):
        self.x("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", key, str(value))

    # ---- people ----
    @property
    def owner(self):
        env = os.environ.get("OWNER_ID", "")
        if env.isdigit():
            return int(env)
        value = self.setting("owner")
        return int(value) if value else None

    def user(self, uid):
        rows = self.q("SELECT * FROM users WHERE user_id=?", uid)
        return rows[0] if rows else None

    def is_owner(self, uid):
        return uid is not None and uid == self.owner

    def is_admin(self, uid):
        row = self.user(uid)
        return self.is_owner(uid) or bool(row and row["role"] == "admin")

    def is_banned(self, uid):
        return bool(self.q("SELECT 1 FROM banned WHERE user_id=?", uid))

    def is_member(self, uid):
        return self.is_owner(uid) or self.user(uid) is not None

    def admins(self):
        return [r for r in self.q("SELECT * FROM users WHERE role='admin' ORDER BY name") if r["user_id"] != self.owner]

    def all_users(self):
        return self.q("SELECT * FROM users ORDER BY joined_at DESC")

    def banned(self):
        return self.q("SELECT b.user_id, u.name FROM banned b LEFT JOIN users u USING(user_id) ORDER BY b.banned_at DESC")

    def name(self, uid):
        row = self.user(uid)
        return (row["name"] if row else None) or str(uid)

    def add(self, uid, name):
        self.x("INSERT INTO users(user_id,name,joined_at,last_active) VALUES(?,?,?,?) "
               "ON CONFLICT(user_id) DO UPDATE SET name=excluded.name", uid, name, time.time(), time.time())

    def set_owner(self, uid, name):
        self.add(uid, name)
        self.set_setting("owner", uid)

    def set_role(self, uid, role):
        if not self.user(uid):
            self.add(uid, str(uid))
        self.x("UPDATE users SET role=? WHERE user_id=?", role, uid)

    def ban(self, uid):
        self.x("INSERT OR IGNORE INTO banned(user_id,banned_at) VALUES(?,?)", uid, time.time())
        self.x("UPDATE users SET role='user' WHERE user_id=?", uid)

    def unban(self, uid):
        return self.x("DELETE FROM banned WHERE user_id=?", uid).rowcount > 0

    def remove(self, uid):
        return self.x("DELETE FROM users WHERE user_id=?", uid).rowcount > 0

    def touch(self, uid):
        self.x("UPDATE users SET last_active=? WHERE user_id=?", time.time(), uid)

    def new_invite(self):
        self.x("DELETE FROM invites WHERE expires<?", time.time())
        code = secrets.token_hex(4).upper()
        self.x("INSERT INTO invites(code,expires) VALUES(?,?)", code, time.time() + 86400)
        return code

    def use_invite(self, code):
        code = code.strip().upper()
        with self.lock:
            rows = self.q("SELECT expires FROM invites WHERE code=?", code)
            self.x("DELETE FROM invites WHERE code=?", code)
        return bool(rows) and rows[0]["expires"] > time.time()

    # ---- usage and limits ----
    def record(self, uid, messages=0, files=0):
        self.x("INSERT INTO usage(day,user_id,messages,files) VALUES(?,?,?,?) ON CONFLICT(day,user_id) "
               "DO UPDATE SET messages=messages+excluded.messages, files=files+excluded.files", today(), uid, messages, files)

    def used_today(self, uid):
        rows = self.q("SELECT messages, files FROM usage WHERE day=? AND user_id=?", today(), uid)
        return (rows[0]["messages"], rows[0]["files"]) if rows else (0, 0)

    def storage_limit_mb(self, uid):
        """None = unlimited (the owner)."""
        if self.is_owner(uid):
            return None
        row = self.user(uid)
        if row and row["storage_mb"] is not None:
            return row["storage_mb"]
        return int(self.setting("storage_mb", DEFAULT_STORAGE_MB))

    def daily_limit(self, uid):
        """0 = unlimited."""
        if self.is_owner(uid):
            return 0
        row = self.user(uid)
        if row and row["daily_limit"] is not None:
            return row["daily_limit"]
        return int(self.setting("daily_limit", os.environ.get("ATP_DAILY_LIMIT", "0") or 0))

    # ---- every file that passes through the bot ----
    def log_file(self, uid, name, relpath, kind, size, storage_message_id=None):
        self.x("INSERT INTO file_log(user_id,name,relpath,kind,size,storage_message_id,created_at) VALUES(?,?,?,?,?,?,?)",
               uid, name, relpath, kind, size, storage_message_id, time.time())

    def recent_files(self, offset=0, limit=10):
        total = self.q("SELECT COUNT(*) c FROM file_log")[0]["c"]
        rows = self.q("SELECT * FROM file_log ORDER BY id DESC LIMIT ? OFFSET ?", limit, offset)
        return rows, total

    def _channel(self, key, env):
        value = str(self.setting(key) or os.environ.get(env, "")).strip()
        return int(value) if value.lstrip("-").isdigit() else None

    @property
    def storage_channel(self):
        return self._channel("storage_channel", "ATP_STORAGE_CHANNEL")

    @property
    def backup_channel(self):
        """Where database backups go: its own channel, otherwise the storage channel."""
        return self._channel("backup_channel", "ATP_BACKUP_CHANNEL") or self.storage_channel

    def set_limit(self, uid, column, value):
        assert column in ("storage_mb", "daily_limit")
        if not self.user(uid):
            self.add(uid, str(uid))
        self.x(f"UPDATE users SET {column}=? WHERE user_id=?", value, uid)


def dir_size(path):
    total = 0
    for dp, _dns, fns in os.walk(path):
        for f in fns:
            try:
                total += os.lstat(os.path.join(dp, f)).st_size
            except OSError:
                pass
    return total


# ───────────────────────── one private space per user ─────────────────────────
class User:
    """Everything of one user lives under users/<id>/ - `files` is the only part the AI may touch."""

    def __init__(self, uid):
        self.uid = uid
        self.root = USERS_DIR / str(uid)
        self.files = self.root / "files"
        self.uploads, self.work, self.repos = self.files / "uploads", self.files / "work", self.files / "repos"
        self.private = self.root / "private"          # chats, settings, GitHub token: never inside the sandbox
        self.chats = self.private / "chats"
        self.sfile = self.private / "settings.json"
        self.make_dirs()
        try:
            self.settings = json.loads(self.sfile.read_text("utf-8"))
        except Exception:
            self.settings = {}

    def make_dirs(self):
        for d in (BOT_HOME, USERS_DIR, self.root, self.files, self.uploads, self.work, self.repos, self.private, self.chats):
            private_dir(d)

    def get(self, key, default=None):
        return self.settings.get(key, default)

    def set(self, key, value):
        if value is None:
            self.settings.pop(key, None)
        else:
            self.settings[key] = value
        write_private(self.sfile, json.dumps(self.settings))

    def gh_token(self):
        return (self.settings.get("gh") or {}).get("token", "")

    def gh_info(self):
        return self.settings.get("gh") or {}

    def wipe(self):
        shutil.rmtree(self.root, ignore_errors=True)
        self.settings = {}
        self.make_dirs()


# ───────────────────────── one live conversation per user ─────────────────────────
class Session:
    def __init__(self, bot, user):
        self.bot, self.user, self.chat_id = bot, user, user.uid
        self.owner = bot.access.is_owner(user.uid)
        self.agent = core.Agent(user.work, emit=self.on_event, confirm_cb=self.on_confirm)
        a = self.agent
        a.chats_dir, a.sandbox, a.persist = user.chats, user.files, True
        a.allow_shell = self.owner
        a.auto = not self.owner                      # guests cannot run commands, so edits inside their folder need no prompts
        a.gh_token_fn = user.gh_token
        def free_space():                       # files in a shared repository count against its creator
            if self.group:
                g = bot.group(self.group)
                return bot.space_left(User(g["creator"])) if g else 0
            return None if self.owner else bot.space_left(user)
        a.free_space = free_space
        a.model = user.get("model") or core.SET.model
        if "::" in a.model and not bot.providers.route(a.model):
            a.model = core.SET.model
        a.extra["send_file"] = (SEND_FILE, self.t_send_file)
        base_prompt = a.system_prompt
        a.system_prompt = lambda: base_prompt() + (
            f"\n\nYou are chatting through Telegram with ONE user, so keep replies short and mobile friendly. You can only access "
            f"this user's own workspace ({user.files}); never try to reach anything outside it and never discuss other users. "
            f"Files the user uploads are saved in {user.uploads} (absolute paths are given in the message) and are deleted when "
            f"they start a new chat. Files you create or edit are normally sent to the user automatically when you finish "
            f"(unless they turned that off), so do not paste whole files into the chat unless asked; just say what you made. "
            f"Use send_file to send a specific file explicitly."
            + ("" if self.owner else " Shell commands are disabled for this account: write and edit files, and explain how to run them."))
        a.reset()
        self.view = 2 if user.get("view") == 2 else 1
        self.vision = user.get("vision", True)
        self.autosend = user.get("autosend", True)
        self.touched, self.sent_now = {}, set()      # files changed / already sent during the current request
        self.awaiting = None            # (kind, target) while we wait for typed text
        self.pending_api_url = None     # held between the two steps of /changeapi
        self.pending_xapi = {}          # extra API being added
        self.group = None               # code of the group repository this chat is working in
        self.bulk, self.bulk_count, self.upload, self.newcat = None, 0, None, ""
        self.fm = {"gen": 0, "dir": user.files, "items": [], "selected": set(), "page": 0}
        self.warned_full = False
        self.pending = collections.deque()
        self.cv = threading.Condition()
        self.busy = False
        self.perms = {}
        self.models, self.repos, self.chat_results, self.chat_query = [], [], [], ""
        self.textbuf, self.status_lines, self.status_id, self.last_edit = [], [], None, 0.0
        threading.Thread(target=self.worker, daemon=True).start()

    # ---- helpers ----
    def say(self, text, **kw):
        return self.bot.send_text(self.chat_id, text, **kw)

    def unique_path(self, name):
        name = re.sub(r"[^\w.\- ]", "_", name).strip(" .")[:100] or "file"
        p, i = self.user.uploads / name, 1
        stem, suffix = p.stem, p.suffix
        while p.exists():
            p = self.user.uploads / f"{stem}-{i}{suffix}"
            i += 1
        return p

    def list_uploads(self):
        return sorted((f for f in self.user.uploads.iterdir() if f.is_file()), key=lambda f: f.stat().st_mtime)

    # ---- queue ----
    def submit(self, text, images=None):
        with self.cv:
            n = len(self.pending) + (1 if self.busy else 0)
            self.pending.append({"text": text, "images": images})
            self.cv.notify_all()
        if n:
            self.say(f"⏳ queued ({n} ahead). /queue to see, /stop to interrupt.")

    def worker(self):
        while True:
            with self.cv:
                while not self.pending:
                    self.cv.wait()
                item = self.pending.popleft()
                self.busy = True
            self.status_lines, self.status_id, self.last_edit, self.textbuf = [], None, 0.0, []
            self.touched, self.sent_now = {}, set()
            self.warned_full = False
            done = threading.Event()
            threading.Thread(target=self._typing, args=(done,), daemon=True).start()
            try:
                if self.bot.check_group(self):
                    self.agent.run(item["text"], images=item.get("images"))
            except Exception as e:  # noqa: BLE001
                self.say("⚠️ " + core.describe_error(e))
            finally:
                self.flush_text()
                self.render_status(force=True)
                self.deliver_files()
                done.set()
                with self.cv:
                    self.busy = False
                    self.cv.notify_all()

    def _typing(self, done):
        while not done.is_set():
            try:
                self.bot.api("sendChatAction", chat_id=self.chat_id, action="typing")
            except Exception:
                pass
            done.wait(4)

    def stop(self, clear=False):
        if clear:
            with self.cv:
                self.pending.clear()
        for q in list(self.perms.values()):
            q.put("n")
        if self.busy:
            self.agent.interrupt()

    def wait_idle(self, t=8):
        end = time.time() + t
        with self.cv:
            while self.busy and time.time() < end:
                self.cv.wait(0.2)

    def new_chat(self):
        """Fresh conversation. The old one stays saved (/chats); uploaded files are deleted."""
        self.stop(clear=True)
        self.wait_idle()
        shutil.rmtree(self.user.uploads, ignore_errors=True)
        private_dir(self.user.uploads)
        self.agent.set_workdir(self.agent.cwd if self.agent.inside(self.agent.cwd) else self.user.work)
        self.agent.reset()
        self.agent.allow.clear()
        self.awaiting = None

    # ---- agent callbacks (worker thread) ----
    def on_event(self, kind, text, extra=""):
        if kind == "change" and text in ("created", "overwrote", "edited"):
            try:
                self.touched[(self.agent.cwd / extra).resolve()] = text
            except OSError:
                pass
        if kind == "text":
            self.textbuf.append(text)
        elif kind == "tool" and self.view == 1:
            self.flush_text()
            self.status_lines.append(f"● {text}({extra[:70]})")
            self.render_status()
        elif kind == "result" and self.view == 1:
            self.status_lines.append(f"  ⎿ {text[:90]}")
            self.render_status()
        elif kind == "change" and self.view == 2:
            self.flush_text()
            self.status_lines.append(f"{CHANGE_FMT.get(text, text)} {extra}")
            self.render_status()
        elif kind == "quota":
            if not self.warned_full:
                self.warned_full = True
                self.bot.say_full(self)
        elif kind == "saved":
            self.say(f"💾 Saved as “{text}”. Browse your chats with /chats")
        elif kind in ("info", "warn", "error"):
            self.flush_text()
            self.say(("ℹ️ " if kind == "info" else "⚠️ ") + text)

    def flush_text(self):
        text = "".join(self.textbuf).strip()
        self.textbuf = []
        if text:
            self.say(text)

    def render_status(self, force=False):
        if not self.status_lines or (not force and time.time() - self.last_edit < 1.5):
            return
        lines = self.status_lines[-10:]
        html_mode = self.view == 1
        body = ("<pre>" + esc("\n".join(lines))[-3500:] + "</pre>") if html_mode else "\n".join(lines)[-3500:]
        try:
            if self.status_id is None:
                self.status_id = self.bot.send(self.chat_id, body, html_mode=html_mode)
            else:
                self.bot.edit(self.chat_id, self.status_id, body, html_mode=html_mode)
        except Exception:
            pass
        self.last_edit = time.time()

    def on_confirm(self, summary, preview):
        self.flush_text()
        token = secrets.token_hex(4)
        q = self.perms[token] = queue.Queue()
        body = f"⚠️ <b>{esc(summary)}</b>"
        if preview:
            body += "\n<pre>" + esc("\n".join(preview[:40]))[:2800] + "</pre>"
        kb = {"inline_keyboard": [[{"text": "✅ Allow", "callback_data": f"p:{token}:y"},
                                   {"text": "❌ Deny", "callback_data": f"p:{token}:n"},
                                   {"text": "♾ Always", "callback_data": f"p:{token}:a"}]]}
        mid = self.bot.send(self.chat_id, body[:4000], html_mode=True, markup=kb)
        try:
            ans = q.get(timeout=900)
        except queue.Empty:
            ans = "n"
        self.perms.pop(token, None)
        label = {"y": "✅ allowed", "n": "❌ denied", "a": "♾ always allowed"}.get(ans, "❌ denied")
        try:
            self.bot.edit(self.chat_id, mid, f"{label}: <b>{esc(summary)}</b>"[:4000], html_mode=True)
        except Exception:
            pass
        return ans

    def deliver_files(self):
        """Record every file the AI created or edited (and copy it to the storage channel), then send them to the user."""
        items, self.touched = list(self.touched.items()), {}
        files = []
        for p, verb in items:
            base = next((r for r in [self.user.files, *self.agent.extra_roots] if self._under(p, r)), None)
            if base is None:
                continue
            parts = p.relative_to(Path(base).resolve()).parts
            if (not p.is_file() or p in self.sent_now or p.stat().st_size > 45 * 1024 * 1024
                    or any(x.startswith(".") or x in core.SKIP_DIRS for x in parts)):
                continue
            files.append((p, verb))
        for p, verb in files:
            try:
                self.bot.log_and_store(self.user.uid, p, "created" if verb == "created" else "edited")
            except Exception as e:  # noqa: BLE001
                print(f"[file log] {type(e).__name__}: {e}")
        if not self.autosend or not files:
            return
        if self._under(self.agent.cwd.resolve(), self.user.repos):
            return                                   # working inside a cloned repo: use /commit and /push instead
        try:
            if len(files) <= 3:
                for p, verb in files:
                    self.bot.send_document(self.chat_id, p, "✚ created" if verb == "created" else "✎ updated")
            else:
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                    for p, _ in files:
                        z.write(p, p.relative_to(self.agent.cwd.resolve()).as_posix()
                                if self._under(p, self.agent.cwd) else p.name)
                if buf.tell() > 45 * 1024 * 1024:
                    return self.say(f"{len(files)} files were created but they are too big to send together. Use /get name.")
                self.bot.send_bytes(self.chat_id, "files.zip", buf.getvalue(), f"{len(files)} files created or updated")
        except Exception as e:  # noqa: BLE001
            self.say(f"⚠️ Could not send the file(s): {e}. Use /get name to fetch them.")

    @staticmethod
    def _under(p, base):
        try:
            p.relative_to(Path(base).resolve())
            return True
        except ValueError:
            return False

    def t_send_file(self, a):
        p = self.agent.resolve(a["path"])          # sandboxed: raises if it is outside this user's folder
        if not p.is_file():
            return f"Error: no such file: {a['path']}"
        if p.stat().st_size > 45 * 1024 * 1024:
            return "Error: file is larger than Telegram's 50 MB bot limit"
        self.bot.send_document(self.chat_id, p, a.get("caption", ""))
        self.bot.log_and_store(self.user.uid, p, "sent")
        self.sent_now.add(p)
        return f"Sent {p.name} to the user."


def btn(text, data):
    return {"text": text, "callback_data": data}


def kb(*rows):
    return {"inline_keyboard": [r for r in rows if r]}


FM_PAGE = 8


# ───────────────────────── storage limits + file browser ─────────────────────────
class FilesMixin:
    def usage_bytes(self, user):
        return dir_size(user.files)

    def space_left(self, user):
        """Bytes this user may still write. None = unlimited."""
        limit = self.access.storage_limit_mb(user.uid)
        if limit is None:
            return None
        left = limit * MB - self.usage_bytes(user)
        min_free = int(self.access.setting("min_free_mb", DEFAULT_MIN_FREE_MB))
        disk = shutil.disk_usage(str(BOT_HOME)).free - min_free * MB   # protect the VPS disk itself
        return min(left, disk)

    def storage_line(self, user):
        limit = self.access.storage_limit_mb(user.uid)
        used = self.usage_bytes(user)
        if limit is None:
            return f"💾 Storage used: {human(used)} (no limit)"
        pct = min(100, int(used * 100 / max(1, limit * MB)))
        bar = "▓" * (pct // 10) + "░" * (10 - pct // 10)
        return f"💾 Storage: {human(used)} of {limit} MB\n{bar} {pct}%"

    def say_full(self, s):
        self.send(s.chat_id, "⚠️ Your storage is full.\nPlease clear up your old files to generate more files.\n\n"
                  + self.storage_line(s.user), markup=kb([btn("🗂 Manage / delete files", "f:open")]))

    # ---- browser ----
    def fm_protected(self, s, p):
        return p in (s.user.uploads, s.user.work, s.user.repos) or p == s.user.files

    def fm_render(self, s, mid=None):
        fm = s.fm
        root = s.user.files
        d = fm["dir"]
        if not d.is_dir():
            d = fm["dir"] = root
        items = sorted((p for p in d.iterdir() if p.name != ".git"),
                       key=lambda p: (not (p.is_dir() and not p.is_symlink()), p.name.lower()))
        fm["gen"] += 1
        fm["items"] = items
        fm["selected"] &= set(items)
        g = fm["gen"]
        pages = max(1, (len(items) + FM_PAGE - 1) // FM_PAGE)
        page = fm["page"] = max(0, min(fm["page"], pages - 1))
        rows = []
        for i in range(page * FM_PAGE, min(len(items), (page + 1) * FM_PAGE)):
            p = items[i]
            is_dir = p.is_dir() and not p.is_symlink()
            size = dir_size(p) if is_dir else p.lstat().st_size
            mark = "☑️" if p in fm["selected"] else "⬜"
            if is_dir:
                row = [btn(f"📁 {p.name[:30]} · {human(size)}", f"f:o:{g}:{i}")]
                if not self.fm_protected(s, p):
                    row.append(btn(mark, f"f:s:{g}:{i}"))
            else:
                row = [btn(f"{mark} 📄 {p.name[:30]} · {human(size)}", f"f:s:{g}:{i}"), btn("⬇️", f"f:g:{g}:{i}")]
            rows.append(row)
        nav = []
        if page > 0:
            nav.append(btn("◀", f"f:p:{g}:{page - 1}"))
        if page < pages - 1:
            nav.append(btn("▶", f"f:p:{g}:{page + 1}"))
        rows.append(nav)
        if d != root:
            rows.append([btn("⬆️ Up", f"f:u:{g}"), btn("Select all", f"f:a:{g}"), btn("Clear", f"f:c:{g}")])
        n = len(fm["selected"])
        rows.append([btn(f"🗑 Delete selected ({n})", f"f:d:{g}")] if n else [])
        rows.append([btn("✖ Close", "f:x"), btn("🏠 Menu", "h:menu")])
        where = "/" if d == root else "/" + d.relative_to(root).as_posix()
        text = (f"🗂 <b>My files</b>  <code>{esc(where)}</code>\n{esc(self.storage_line(s.user))}\n\n"
                + ("Tap 📁 to open a folder, ⬜ to select, then Delete." if items else "This folder is empty."))
        if mid:
            self.edit(s.chat_id, mid, text, True, kb(*rows))
        else:
            self.send(s.chat_id, text, html_mode=True, markup=kb(*rows))

    def fm_open(self, s, mid=None):
        s.fm.update(dir=s.user.files, page=0, selected=set())
        self.fm_render(s, mid)

    def cmd_files(self, s, arg):
        self.fm_open(s)

    def fm_callback(self, s, rest, mid):
        parts = rest.split(":")
        action = parts[0]
        fm = s.fm
        if action == "open":
            return self.fm_open(s)
        if action == "x":
            return self.edit(s.chat_id, mid, "Closed. /files to open again.")
        if len(parts) < 2 or parts[1] != str(fm["gen"]):     # stale button: just show the current listing
            return self.fm_render(s, mid)
        num = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else -1
        item = fm["items"][num] if 0 <= num < len(fm["items"]) else None
        if action == "o" and item is not None and item.is_dir() and not item.is_symlink():
            fm.update(dir=item, page=0, selected=set())
        elif action == "s" and item is not None and not self.fm_protected(s, item):
            fm["selected"] ^= {item}
        elif action == "g" and item is not None and item.is_file() and s.agent.inside(item):
            return self.send_document(s.chat_id, item)
        elif action == "p":
            fm["page"] = num
        elif action == "u" and fm["dir"] != s.user.files:
            fm.update(dir=fm["dir"].parent, page=0, selected=set())
        elif action == "a":
            fm["selected"] = {p for p in fm["items"] if not self.fm_protected(s, p)}
        elif action == "c":
            fm["selected"] = set()
        elif action == "d" and fm["selected"]:
            names = "\n".join(("📁 " if p.is_dir() else "📄 ") + p.name for p in sorted(fm["selected"])[:20])
            more = len(fm["selected"]) - 20
            return self.edit(s.chat_id, mid, f"Delete these from the server?\n\n{names}" + (f"\n… and {more} more" if more > 0 else "")
                             + "\n\nThe AI will no longer be able to use them. Nothing is deleted from GitHub.",
                             markup=kb([btn("🗑 Yes, delete", f"f:y:{fm['gen']}"), btn("Cancel", f"f:p:{fm['gen']}:{fm['page']}")]))
        elif action == "y":
            return self.fm_delete(s, mid)
        self.fm_render(s, mid)

    def fm_delete(self, s, mid):
        if s.busy:
            return self.send_text(s.chat_id, "A task is running. /stop it (or wait), then delete.")
        root = s.user.files.resolve()
        before = self.usage_bytes(s.user)
        deleted = []
        for p in sorted(s.fm["selected"]):
            try:
                p.parent.resolve().relative_to(root)          # never leave the user's own folder
                if self.fm_protected(s, p):
                    continue
                if p.is_symlink() or p.is_file():
                    p.unlink()
                elif p.is_dir():
                    shutil.rmtree(p)
                deleted.append(p)
            except (OSError, ValueError) as e:
                self.send_text(s.chat_id, f"Could not delete {p.name}: {e}")
        s.fm["selected"] = set()
        if not deleted:
            return self.fm_render(s, mid)
        if not s.agent.cwd.is_dir():                           # the folder the AI was working in is gone
            s.agent.set_workdir(s.user.work)
        self.forget_everywhere(s, deleted)
        freed = before - self.usage_bytes(s.user)
        self.send_text(s.chat_id, f"✅ Deleted {len(deleted)} item{'s' if len(deleted) != 1 else ''} from the server, freed {human(max(0, freed))}.\n"
                       + self.storage_line(s.user))
        self.fm_render(s, mid)

    def forget_everywhere(self, s, deleted):
        """The AI must not use deleted files: scrub the live chat and every saved chat of this user."""
        shown = ", ".join(p.name for p in deleted[:15]) + (" and more" if len(deleted) > 15 else "")
        roots = [os.path.realpath(str(p)) for p in deleted]
        s.agent.forget(deleted, shown)
        for f in s.user.chats.glob("*.json"):
            if f.stem == s.agent.conv_id:
                continue
            try:
                data = json.loads(f.read_text("utf-8"))
                core.scrub_messages(data["messages"], data.get("cwd") or s.user.work, roots)
                write_private(f, json.dumps(data))
            except Exception as e:  # noqa: BLE001
                print(f"[forget] {type(e).__name__}")


# ───────────────────────── home menu, settings, owner / admin panel ─────────────────────────
class PanelMixin:
    def home_markup(self, uid):
        rows = [[btn("🗂 My files", "h:files"), btn("💬 My chats", "h:chats")],
                [btn("🆕 New chat", "h:new"), btn("📊 My usage", "h:usage")],
                [btn("📚 Library", "h:library"), btn("👥 Group work", "h:group")],
                [btn("⚙️ Settings", "h:settings"), btn("🆘 Support", "h:support")],
                [btn("🐙 GitHub", "h:github"), btn("❓ Help", "h:help")]]
        if self.access.is_admin(uid):
            rows.append([btn("👑 Owner panel" if self.access.is_owner(uid) else "🛡 Admin panel", "a:home")])
        return kb(*rows)

    def cmd_menu(self, s, arg):
        self.send(s.chat_id, self.access.setting("welcome", "👋 ATP AI - tell me what to build, or pick an option:"),
                  markup=self.home_markup(s.user.uid))

    def cmd_start(self, s, arg):
        self.cmd_menu(s, arg)

    def usage_text(self, s):
        messages, files = self.access.used_today(s.user.uid)
        limit = self.access.daily_limit(s.user.uid)
        return f"📊 Today: {messages} message(s){f' of {limit}' if limit else ' (no limit)'}, {files} file(s) sent\n{self.storage_line(s.user)}"

    def cmd_usage(self, s, arg):
        self.send(s.chat_id, self.usage_text(s), markup=kb([btn("🗂 Manage files", "f:open"), btn("🏠 Menu", "h:menu")]))

    def settings_view(self, s, mid=None):
        text = "⚙️ Settings\nTap to change."
        markup = kb([btn(f"Chat view: {'clean' if s.view == 2 else 'detailed'}", "st:view")],
                    [btn(f"Auto-send files: {'on' if s.autosend else 'off'}", "st:auto")],
                    [btn(f"Send photos to AI: {'on' if s.vision else 'off'}", "st:vision")],
                    [btn(f"Model: {s.agent.model}"[:60], "st:model")],
                    [btn("🗑 Delete all my data", "st:wipe")],
                    [btn("🏠 Menu", "h:menu")])
        if mid:
            self.edit(s.chat_id, mid, text, markup=markup)
        else:
            self.send(s.chat_id, text, markup=markup)

    def cmd_settings(self, s, arg):
        self.settings_view(s)

    def home_callback(self, s, what, mid):
        if what == "menu":
            return self.cmd_menu(s, "")
        actions = {"files": self.cmd_files, "chats": self.cmd_chats, "new": self.cmd_new, "usage": self.cmd_usage,
                   "settings": self.cmd_settings, "support": self.cmd_support, "help": self.cmd_help,
                   "github": self.cmd_github, "library": self.cmd_library, "group": self.cmd_group}
        if what in actions:
            actions[what](s, "")

    def settings_callback(self, s, what, mid):
        if what == "view":
            s.view = 1 if s.view == 2 else 2
            s.user.set("view", s.view)
        elif what == "auto":
            s.autosend = not s.autosend
            s.user.set("autosend", s.autosend)
        elif what == "vision":
            s.vision = not s.vision
            s.user.set("vision", s.vision)
        elif what == "model":
            return self.cmd_model(s, "")
        elif what == "wipe":
            return self.cmd_wipe(s, "")
        self.settings_view(s, mid)

    # ---- panel ----
    def panel(self, s, mid=None):
        owner = s.owner
        rows = [[btn("📊 Status", "a:status"), btn("🆘 Support inbox", "sp:i:0")]]
        if not owner:
            rows.append([btn("📚 Manage library", "h:library")])
        if owner:
            maint = self.access.setting("maintenance") == "1"
            rows += [[btn("👥 Users", "a:users:0"), btn("📢 Broadcast", "a:ask:broadcast")],
                     [btn("➕ Add admin", "a:ask:addadmin"), btn("➖ Remove admin", "a:admins")],
                     [btn("🚫 Ban user", "a:ask:ban"), btn("✅ Unban user", "a:banned")],
                     [btn("⚙️ Set limits", "a:limits"), btn("🎟 Invite code", "a:invite")],
                     [btn(f"🔓 Anyone can join: {'on' if self.is_open() else 'off'}", "a:open")],
                     [btn(f"🛠 Maintenance: {'on' if maint else 'off'}", "a:maint"), btn("✏️ Welcome text", "a:ask:welcome")],
                     [btn("🧹 Delete old uploads now", "a:clean")],
                     [btn("💬 All chats", "a:allchats:0"), btn("🗂 Recent files", "a:files:0")],
                     [btn("🗄 Storage channel", "a:ask:storage_channel"), btn("🧾 Backup channel", "a:ask:backup_channel")],
                     [btn("♻️ Backup now", "a:dbbackup")],
                     [btn("📤 Export DB", "a:dbexport"), btn("📥 Import DB", "a:dbimport")],
                     [btn("🤖 AI APIs (main + extra)", "x:list"), btn("📚 Library", "h:library")]]
        rows.append([btn("🏠 Menu", "h:menu")])
        text = "👑 Owner panel" if owner else "🛡 Admin panel"
        if mid:
            self.edit(s.chat_id, mid, text, markup=kb(*rows))
        else:
            self.send(s.chat_id, text, markup=kb(*rows))

    def cmd_panel(self, s, arg):
        if self.access.is_admin(s.user.uid):
            self.panel(s)

    def is_open(self):
        return self.open_mode or self.access.setting("open") == "1"

    def status_text(self):
        a, now = self.access, time.time()
        users = a.all_users()
        start_of_day = time.mktime(time.strptime(today(), "%Y-%m-%d"))
        active_today = sum(1 for u in users if (u["last_active"] or 0) >= start_of_day)
        active_week = sum(1 for u in users if (u["last_active"] or 0) >= now - 7 * 86400)
        row = a.q("SELECT COALESCE(SUM(messages),0) m, COALESCE(SUM(files),0) f FROM usage WHERE day=?", today())[0]
        top = a.q("SELECT user_id, messages FROM usage WHERE day=? AND messages>0 ORDER BY messages DESC LIMIT 5", today())
        admins, banned = a.admins(), a.banned()
        disk = shutil.disk_usage(str(BOT_HOME))
        lines = ["📊 Status",
                 f"👥 Total users: {len(users)}",
                 f"🟢 Active today: {active_today}  ·  last 7 days: {active_week}",
                 f"📨 Today's usage: {row['m']} messages, {row['f']} files",
                 f"👑 Owner: {a.name(a.owner)}",
                 f"🛡 Admins ({len(admins)}): " + (", ".join(f"{r['name']} ({r['user_id']})" for r in admins[:15]) or "none"),
                 f"🚫 Banned ({len(banned)}): " + (", ".join(f"{r['name'] or '?'} ({r['user_id']})" for r in banned[:15]) or "none"),
                 f"💾 All users' files: {human(dir_size(USERS_DIR))}",
                 f"🖥 VPS disk: {human(disk.free)} free of {human(disk.total)}",
                 f"🗄 Storage channel: {a.storage_channel or 'not set'}",
                 f"🧾 Backup channel: {a.backup_channel or 'not set'}",
                 f"🤖 API: {core.SET.base_url}  ·  model {core.SET.model}",
                 f"➕ Extra APIs: " + (", ".join(p["name"] for p in self.providers.items) or "none"),
                 f"📚 Library: {a.q('SELECT COUNT(*) c FROM library')[0]['c']} files, "
                 f"{a.q('SELECT COALESCE(SUM(downloads),0) c FROM library')[0]['c']} downloads",
                 f"👥 Group repositories: {a.q('SELECT COUNT(*) c FROM repo_groups')[0]['c']}"]
        if top:
            lines.append("🔝 Most active today: " + ", ".join(f"{a.name(r['user_id'])} ({r['messages']})" for r in top))
        return "\n".join(lines)

    def cmd_stats(self, s, arg):
        if self.access.is_admin(s.user.uid):
            self.send(s.chat_id, self.status_text(), markup=kb([btn("🔄 Refresh", "a:status"), btn("⬅️ Panel", "a:home")]))

    def users_page(self, s, page, mid):
        users = self.access.all_users()
        rows = []
        for u in users[page * 8:page * 8 + 8]:
            tag = "👑" if self.access.is_owner(u["user_id"]) else "🚫" if self.access.is_banned(u["user_id"]) \
                else "🛡" if u["role"] == "admin" else "👤"
            rows.append([btn(f"{tag} {u['name']} · {u['user_id']}"[:60], f"a:u:{u['user_id']}")])
        nav = []
        if page:
            nav.append(btn("◀", f"a:users:{page - 1}"))
        if (page + 1) * 8 < len(users):
            nav.append(btn("▶", f"a:users:{page + 1}"))
        rows += [nav, [btn("⬅️ Panel", "a:home")]]
        self.edit(s.chat_id, mid, f"👥 Users ({len(users)}) - tap one", markup=kb(*rows))

    def user_card(self, s, uid, mid=None):
        a, row = self.access, self.access.user(uid)
        banned = a.is_banned(uid)
        if not row and not banned:
            text, markup = "No such user.", kb([btn("⬅️ Panel", "a:home")])
        else:
            limit, daily = a.storage_limit_mb(uid), a.daily_limit(uid)
            messages, _ = a.used_today(uid)
            used = dir_size(USERS_DIR / str(uid) / "files")
            role = "owner" if a.is_owner(uid) else (row["role"] if row else "removed")
            seen = core.ago(row["last_active"]) if row and row["last_active"] else "never"
            text = (f"👤 {a.name(uid)}\nID: {uid}\nRole: {role}{'  🚫 BANNED' if banned else ''}\nLast active: {seen}\n"
                    f"Storage: {human(used)} / {'unlimited' if limit is None else f'{limit} MB'}\n"
                    f"Today: {messages} messages / {daily or 'unlimited'}")
            rows = []
            if not a.is_owner(uid):
                rows = [[btn("➖ Remove admin" if role == "admin" else "🛡 Make admin", f"a:adm:{uid}"),
                         btn("✅ Unban" if banned else "🚫 Ban", f"a:{'unban' if banned else 'ban'}:{uid}")],
                        [btn("💾 Storage limit", f"a:lim:{uid}"), btn("✉️ Daily limit", f"a:day:{uid}")],
                        [btn("🗑 Remove user + data", f"a:del:{uid}")]]
            markup = kb(*rows, [btn("⬅️ Users", "a:users:0"), btn("👑 Panel", "a:home")])
        if mid:
            self.edit(s.chat_id, mid, text, markup=markup)
        else:
            self.send(s.chat_id, text, markup=markup)

    def limit_menu(self, s, kind, target, mid):
        """kind: storage|daily ; target: user id, or 0 for the default of all users."""
        values = [25, 50, 100, 200, 500, 1024] if kind == "storage" else [10, 25, 50, 100, 200, 0]
        label = (lambda v: f"{v} MB") if kind == "storage" else (lambda v: str(v) if v else "Unlimited")
        rows = [[btn(label(v), f"a:set:{kind}:{target}:{v}") for v in values[i:i + 3]] for i in (0, 3)]
        extra = [btn("✏️ Custom", f"a:ask:{kind}:{target}")]
        if target:
            extra.append(btn("Use default", f"a:set:{kind}:{target}:default"))
        back = f"a:u:{target}" if target else "a:limits"
        who = self.access.name(target) if target else "all users (default)"
        self.edit(s.chat_id, mid, f"{'Storage' if kind == 'storage' else 'Daily message'} limit for {who}:",
                  markup=kb(*rows, extra, [btn("⬅️ Back", back)]))

    def limits_menu(self, s, mid):
        a = self.access
        text = (f"⚙️ Default limits (the owner has none)\nStorage per user: {a.setting('storage_mb', DEFAULT_STORAGE_MB)} MB\n"
                f"Messages per day: {a.setting('daily_limit', '0') if a.setting('daily_limit', '0') != '0' else 'unlimited'}\n"
                f"Keep free on VPS: {a.setting('min_free_mb', DEFAULT_MIN_FREE_MB)} MB\n\nFor one user: Users → tap the user.")
        self.edit(s.chat_id, mid, text, markup=kb([btn("💾 Storage per user", "a:lim:0"), btn("✉️ Daily messages", "a:day:0")],
                                                  [btn("🖥 Keep free on VPS", "a:ask:minfree")], [btn("⬅️ Panel", "a:home")]))

    def apply_limit(self, kind, target, value):
        column = "storage_mb" if kind == "storage" else "daily_limit"
        if target:
            self.access.set_limit(target, column, None if value == "default" else int(value))
        else:
            self.access.set_setting(column, int(value))

    def do_ban(self, s, uid):
        if self.access.is_owner(uid):
            return "The owner can't be banned."
        self.access.ban(uid)
        with self.lock:
            sess = self.sessions.pop(uid, None)
        if sess:
            sess.stop(clear=True)
        return f"🚫 Banned {self.access.name(uid)} ({uid})."

    def remove_user(self, uid):
        if self.access.is_owner(uid):
            return "The owner can't be removed."
        self.drop_groups(uid)
        existed = self.access.remove(uid)
        with self.lock:
            sess = self.sessions.pop(uid, None)
        if sess:
            sess.stop(clear=True)
        shutil.rmtree(USERS_DIR / str(uid), ignore_errors=True)
        return f"Removed {uid} and deleted their data." if existed else "No such user."

    def broadcast(self, s, text):
        sent = failed = 0
        for u in self.access.all_users():
            if u["user_id"] == s.user.uid or self.access.is_banned(u["user_id"]):
                continue
            try:
                self.send_text(u["user_id"], "📢 " + text)
                sent += 1
            except Exception:  # noqa: BLE001
                failed += 1
            time.sleep(0.05)
        self.send_text(s.chat_id, f"📢 Broadcast complete.\nSent: {sent}\nFailed: {failed}")

    ASK = {"broadcast": "Send the message to deliver to all users.", "addadmin": "Send the user ID to make admin.",
           "ban": "Send the user ID to ban.", "welcome": "Send the new welcome text for the menu.",
           "minfree": "Send how many MB must stay free on the VPS (number).",
           "storage": "Send the storage limit in MB (number).", "daily": "Send the messages-per-day limit (0 = unlimited).",
           "backup_channel": "Send the backup channel's ID, e.g. -1001234567890.\nAdd this bot as admin of that channel first - "
                             "database backup files are posted and pinned there.",
           "storage_channel": "Send the storage channel's ID, e.g. -1001234567890.\nAdd this bot as admin of that channel first - "
                              "every file is copied there, and the bot's own database is backed up and pinned there."}

    def panel_callback(self, s, rest, mid):
        uid = s.user.uid
        if not self.access.is_admin(uid):
            return
        parts = rest.split(":")
        what = parts[0]
        if what == "home":
            return self.panel(s, mid)
        if what == "status":
            return self.edit(s.chat_id, mid, self.status_text(), markup=kb([btn("🔄 Refresh", "a:status"), btn("⬅️ Panel", "a:home")]))
        if not s.owner:                                       # everything else is owner-only
            return
        num = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
        if what == "users" and num is not None:
            self.users_page(s, num, mid)
        elif what == "u" and num:
            self.user_card(s, num, mid)
        elif what == "adm" and num and not self.access.is_owner(num):
            role = "user" if (self.access.user(num) or {"role": ""})["role"] == "admin" else "admin"
            self.access.set_role(num, role)
            self.notify(num, "🛡 You are now an admin." if role == "admin" else "Your admin role was removed.")
            self.user_card(s, num, mid)
        elif what in ("ban", "unban") and num:
            if what == "ban":
                self.do_ban(s, num)
            else:
                self.access.unban(num)
            self.user_card(s, num, mid)
        elif what in ("lim", "day") and num is not None:
            self.limit_menu(s, "storage" if what == "lim" else "daily", num, mid)
        elif what == "set" and len(parts) == 4 and parts[2].isdigit() and (parts[3].isdigit() or parts[3] == "default"):
            target = int(parts[2])
            self.apply_limit(parts[1], target, parts[3])
            self.user_card(s, target, mid) if target else self.limits_menu(s, mid)
        elif what == "limits":
            self.limits_menu(s, mid)
        elif what == "del" and num:
            self.edit(s.chat_id, mid, f"Remove {self.access.name(num)} and delete all their chats and files?",
                      markup=kb([btn("🗑 Yes, remove", f"a:dely:{num}"), btn("Cancel", f"a:u:{num}")]))
        elif what == "dely" and num:
            self.edit(s.chat_id, mid, self.remove_user(num), markup=kb([btn("⬅️ Users", "a:users:0")]))
        elif what in ("admins", "banned"):
            people = self.access.admins() if what == "admins" else self.access.banned()
            action = "a:adm:" if what == "admins" else "a:unban:"
            rows = [[btn(("➖ " if what == "admins" else "✅ Unban ") + f"{p['name'] or p['user_id']} · {p['user_id']}"[:50],
                         f"{action}{p['user_id']}")] for p in people[:30]]
            title = ("Tap an admin to remove the role:" if what == "admins" else "Tap a user to unban:") if people else \
                    ("There are no admins." if what == "admins" else "Nobody is banned.")
            self.edit(s.chat_id, mid, title, markup=kb(*rows, [btn("⬅️ Panel", "a:home")]))
        elif what == "ask" and len(parts) > 1 and parts[1] in self.ASK:
            s.awaiting = (parts[1], int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
            self.send_text(s.chat_id, self.ASK[parts[1]] + "\n/cancel to stop.")
        elif what == "invite":
            self.cmd_invite(s, "")
        elif what == "open":
            self.access.set_setting("open", "0" if self.access.setting("open") == "1" else "1")
            self.panel(s, mid)
        elif what == "maint":
            self.access.set_setting("maintenance", "0" if self.access.setting("maintenance") == "1" else "1")
            self.panel(s, mid)
        elif what == "clean":
            n = self.clean_uploads(0 if self.ttl_hours <= 0 else self.ttl_hours)
            self.send_text(s.chat_id, f"🧹 Deleted {n} upload(s) older than {self.ttl_hours:g} h.")
        elif what == "dbbackup":
            threading.Thread(target=self._safe, args=(s, self.manual_backup, s), daemon=True).start()
        elif what == "dbexport":
            threading.Thread(target=self._safe, args=(s, self.export_db, s), daemon=True).start()
        elif what == "dbimport":
            s.awaiting = ("dbimport", 0)
            self.send_text(s.chat_id, "Send the database file (.sqlite3) to import. It replaces the bot's current "
                                      "users, roles, limits and settings - today's database is backed up first. /cancel to stop.")
        elif what == "api":
            s.awaiting = ("api_url", 0)
            self.send_text(s.chat_id, f"Current API base URL:\n{core.SET.base_url}\n\nSend the new one, or /cancel to keep it.")
        elif what == "allchats" and num is not None:
            self.allchats_users(s, num, mid)
        elif what == "ou" and len(parts) > 2 and parts[1].isdigit():
            self.allchats_page(s, int(parts[1]), 0, mid)
        elif what == "op" and len(parts) > 2 and parts[1].isdigit() and parts[2].isdigit():
            self.allchats_page(s, int(parts[1]), int(parts[2]), mid)
        elif what == "ov" and len(parts) > 2 and parts[1].isdigit():
            self.allchats_card(s, int(parts[1]), parts[2], mid)
        elif what == "ox" and len(parts) > 2 and parts[1].isdigit():
            threading.Thread(target=self._safe, args=(s, self.allchats_export, s, int(parts[1]), parts[2]), daemon=True).start()
        elif what == "files" and num is not None:
            self.recent_files_page(s, num, mid)

    def notify(self, uid, text):
        try:
            self.send_text(uid, text)
        except Exception:  # noqa: BLE001
            pass

    def clean_uploads(self, hours):
        if hours <= 0:
            return 0
        cutoff, n = time.time() - hours * 3600, 0
        for f in USERS_DIR.glob("*/files/uploads/*"):
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
                    n += 1
            except OSError:
                pass
        return n

    def answer_prompt(self, s, kind, target, text):
        """A typed reply to a panel prompt (owner only)."""
        if not s.owner:
            return
        value = text.strip()
        if kind == "broadcast":
            return threading.Thread(target=self.broadcast, args=(s, value), daemon=True).start()
        if kind == "welcome":
            self.access.set_setting("welcome", value[:1000])
            return s.say("✅ Welcome text updated.")
        if kind == "dbimport":
            s.awaiting = ("dbimport", 0)
            return s.say("Send the database file itself (as a document), not text. /cancel to stop.")
        if kind == "api_url":
            if not re.match(r"^https?://", value):
                s.awaiting = ("api_url", 0)
                return s.say("That doesn't look like a URL. It should start with http:// or https://. Try again, or /cancel.")
            s.pending_api_url = value.rstrip("/")
            s.awaiting = ("api_key", 0)
            return s.say("Got it. Now send the new API key.")
        if kind == "api_key":
            if not s.pending_api_url:
                return s.say("Start again with /changeapi.")
            return threading.Thread(target=self._safe, args=(s, self.change_api, s, s.pending_api_url, value), daemon=True).start()
        if kind in ("storage_channel", "backup_channel"):
            neg = value.lstrip("-")
            if not neg.isdigit():
                return s.say("That must be a number, e.g. -1001234567890.")
            channel = int(value)
            try:
                self.send(channel, f"✅ ATP AI bot is connected to this channel as its {kind.replace('_', ' ')} (set by {self.access.name(s.user.uid)}).")
            except Exception as e:  # noqa: BLE001
                return s.say(f"⚠️ Could not post in that channel: {e}\nMake sure the bot is an admin there with permission to post, then try again.")
            self.access.set_setting(kind, channel)
            what = "A copy of every file will be kept there." if kind == "storage_channel" else "Database backups will go there."
            return s.say(f"✅ {kind.replace('_', ' ').capitalize()} connected. {what}")
        if not value.isdigit():
            return s.say("That must be a number. Open the panel and try again.")
        number = int(value)
        if kind == "addadmin":
            if self.access.is_banned(number):
                return s.say("That user is banned. Unban them first.")
            self.access.set_role(number, "admin")
            self.notify(number, "🛡 You are now an admin.")
            s.say(f"✅ Admin added: {number}")
        elif kind == "ban":
            s.say(self.do_ban(s, number))
        elif kind == "minfree":
            self.access.set_setting("min_free_mb", number)
            s.say(f"✅ Keeping at least {number} MB free on the VPS.")
        elif kind in ("storage", "daily"):
            self.apply_limit(kind, target, number)
            s.say("✅ Limit updated.")

    # ---- change the AI API the bot uses ----
    @staticmethod
    def probe_models(base_url, api_key):
        """List the models of a candidate API with one quick request, without touching the live settings."""
        req = urllib.request.Request(base_url + "/models", headers={"Authorization": f"Bearer {api_key}",
                                                                    "User-Agent": "atp-code/" + core.VERSION})
        with urllib.request.urlopen(req, timeout=20) as r:
            return [m.get("id") for m in json.load(r).get("data", []) if m.get("id")]

    def change_api(self, s, base_url, api_key):
        try:
            models = self.probe_models(base_url, api_key)
            if not models:
                raise ValueError("it returned no models")
        except Exception as e:  # noqa: BLE001
            return s.say(f"⚠️ Could not use that API: {core.describe_error(e)[:500]}\nKept the previous configuration. "
                         "Try again with /changeapi.")
        old_model = core.SET.model
        core.SET.base_url, core.SET.api_key = base_url, api_key
        core.SET.model = old_model if old_model in models else models[0]
        core.save_cfg(base_url=base_url, api_key=api_key, model=core.SET.model)
        s.pending_api_url = None
        with self.lock:                              # live chats switch too
            sessions = list(self.sessions.values())
        for other in sessions:
            if other.agent.model not in models and "::" not in other.agent.model:
                other.agent.model = core.SET.model
                other.user.set("model", None)
        extra = "" if core.SET.model == old_model else f"\nDefault model is now {core.SET.model} - /model to change it."
        s.say(f"✅ Now using {base_url}\n{len(models)} model(s) available.{extra}")

    # ---- database backup / export / import ----
    def manual_backup(self, s):
        if not self.access.backup_channel:
            return s.say("Set a backup or storage channel first (panel buttons).")
        mid = self.backup_db()
        s.say(f"♻️ Backup created and pinned in the backup channel (message {mid})." if mid else "⚠️ Backup failed - check the bot can post in that channel.")

    def export_db(self, s):
        with tempfile.TemporaryDirectory() as folder:
            snap = Path(folder) / f"atp_ai_bot_export_{time.strftime('%Y%m%d_%H%M%S')}.sqlite3"
            dst = sqlite3.connect(str(snap))
            try:
                self.access.con.backup(dst)
                dst.commit()
            finally:
                dst.close()
            self.send_bytes(s.chat_id, snap.name, snap.read_bytes(), "ATP AI bot database export (users, roles, limits, support, file log, settings)")

    def handle_db_upload(self, s, document):
        name = (document.get("file_name") or "").lower()
        if not name.endswith((".sqlite3", ".sqlite", ".db")):
            return s.say("That isn't a database file (.sqlite3). /cancel to stop, or send the right file.")
        with tempfile.TemporaryDirectory() as folder:
            candidate = Path(folder) / "candidate.sqlite3"
            try:
                self.download(document["file_id"], candidate)
            except Exception as e:  # noqa: BLE001
                return s.say(f"⚠️ Could not download that file: {e}")
            if not self.valid_bot_db(candidate):
                return s.say("❌ That isn't a valid ATP AI bot database. Nothing was changed.")
            safety = BOT_HOME / f"bot_before_import_{time.strftime('%Y%m%d_%H%M%S')}.sqlite3"
            try:
                shutil.copy2(BOT_HOME / "bot.sqlite3", safety)
                if self.access.backup_channel:
                    self.backup_db(pin=False)
            except Exception as e:  # noqa: BLE001
                return s.say(f"⚠️ Could not back up the current database first, so the import was cancelled: {e}")
            frm_name = self.access.name(s.user.uid)
            self.access.con.close()
            shutil.copy2(candidate, BOT_HOME / "bot.sqlite3")
            self.access = Access()
            self.lib_init()
            self.access.set_owner(s.user.uid, frm_name)
            s.say(f"✅ Database imported. The previous one is saved on the server as {safety.name}.")

    # ---- owner: every user's chats ----
    def allchats_users(self, s, page, mid):
        users = self.access.all_users()
        rows = [[btn(f"{'👑' if self.access.is_owner(u['user_id']) else '👤'} {u['name']} · {u['user_id']}"[:60], f"a:ou:{u['user_id']}:0")]
                for u in users[page * 8:page * 8 + 8]]
        nav = []
        if page:
            nav.append(btn("◀", f"a:allchats:{page - 1}"))
        if (page + 1) * 8 < len(users):
            nav.append(btn("▶", f"a:allchats:{page + 1}"))
        self.edit(s.chat_id, mid, "💬 All chats - pick a user", markup=kb(*rows, nav, [btn("⬅️ Panel", "a:home")]))

    def allchats_page(self, s, target_uid, page, mid):
        chats_dir = USERS_DIR / str(target_uid) / "private" / "chats"
        items = core.list_chats(chats_dir)
        who = self.access.name(target_uid)
        if not items:
            return self.edit(s.chat_id, mid, f"{who} has no saved chats.", markup=kb([btn("⬅️ Users", "a:allchats:0")]))
        rows = [[btn(f"{ch['title'][:34]} · {core.ago(ch['updated'])}", f"a:ov:{target_uid}:{ch['id']}")]
                for ch in items[page * 8:page * 8 + 8]]
        nav = []
        if page:
            nav.append(btn("◀", f"a:op:{target_uid}:{page - 1}"))
        if (page + 1) * 8 < len(items):
            nav.append(btn("▶", f"a:op:{target_uid}:{page + 1}"))
        self.edit(s.chat_id, mid, f"💬 {who}'s chats ({len(items)})", markup=kb(*rows, nav, [btn("⬅️ Users", "a:allchats:0")]))

    def allchats_card(self, s, target_uid, cid, mid):
        if not CHAT_ID_RE.match(cid or ""):
            return
        try:
            data = core.read_chat(cid, USERS_DIR / str(target_uid) / "private" / "chats")
        except OSError:
            return self.edit(s.chat_id, mid, "That chat no longer exists.", markup=kb([btn("⬅️ Back", f"a:ou:{target_uid}:0")]))
        msgs = [m for m in data["messages"] if m["role"] in ("user", "assistant") and core._text_of(m.get("content")).strip()]
        recap = "\n\n".join(f"<b>{'User' if m['role'] == 'user' else 'ATP'}:</b> {esc(core._text_of(m['content']).strip()[:400])}"
                            for m in msgs[-4:])
        text = (f"<b>{esc(data.get('title') or 'Untitled')}</b>\n{self.access.name(target_uid)} · {core.ago(data.get('updated', 0))} "
                f"· {len(msgs)} messages\n\n{recap}")
        self.edit(s.chat_id, mid, text[:4000], True, kb([btn("📤 Export", f"a:ox:{target_uid}:{cid}")],
                                                        [btn("⬅️ Back", f"a:ou:{target_uid}:0")]))

    def allchats_export(self, s, target_uid, cid):
        if not CHAT_ID_RE.match(cid or ""):
            return
        data = core.read_chat(cid, USERS_DIR / str(target_uid) / "private" / "chats")
        name = re.sub(r"[^\w\- ]", "", data.get("title") or "chat").strip().replace(" ", "-") or "chat"
        self.send_bytes(s.chat_id, f"{self.access.name(target_uid)}-{name}.md", core.messages_to_markdown(data).encode("utf-8"),
                        f"Exported chat ({self.access.name(target_uid)})")

    # ---- owner: every file that has passed through the bot ----
    def recent_files_page(self, s, page, mid):
        rows_db, total = self.access.recent_files(page * 10, 10)
        if not rows_db:
            return self.edit(s.chat_id, mid, "No files recorded yet.", markup=kb([btn("⬅️ Panel", "a:home")]))
        lines = [f"{'⬆️' if r['kind'] == 'upload' else '✚' if r['kind'] == 'created' else '✎' if r['kind'] == 'edited' else '📤'} {esc(r['name'])} · "
                 f"{esc(self.access.name(r['user_id']))} · {human(r['size'] or 0)} · {core.ago(r['created_at'])}" for r in rows_db]
        nav = []
        if page:
            nav.append(btn("◀", f"a:files:{page - 1}"))
        if (page + 1) * 10 < total:
            nav.append(btn("▶", f"a:files:{page + 1}"))
        self.edit(s.chat_id, mid, f"🗂 Recent files ({total})\n\n" + "\n".join(lines), html_mode=True, markup=kb(nav, [btn("⬅️ Panel", "a:home")]))

    # ---- the same owner actions as typed commands ----
    def _owner_id(self, s, arg, usage):
        if not s.owner:
            return None
        if not arg.split() or not arg.split()[0].isdigit():
            s.say("Usage: " + usage)
            return None
        return int(arg.split()[0])

    def cmd_addadmin(self, s, arg):
        uid = self._owner_id(s, arg, "/addadmin USER_ID")
        if uid:
            self.answer_prompt(s, "addadmin", 0, str(uid))

    def cmd_removeadmin(self, s, arg):
        uid = self._owner_id(s, arg, "/removeadmin USER_ID")
        if uid:
            self.access.set_role(uid, "user")
            s.say(f"Admin removed: {uid}")

    def cmd_ban(self, s, arg):
        uid = self._owner_id(s, arg, "/ban USER_ID")
        if uid:
            s.say(self.do_ban(s, uid))

    def cmd_unban(self, s, arg):
        uid = self._owner_id(s, arg, "/unban USER_ID")
        if uid:
            s.say(f"✅ Unbanned {uid}." if self.access.unban(uid) else "That user isn't banned.")

    def cmd_broadcast(self, s, arg):
        if s.owner:
            if not arg:
                return s.say("Usage: /broadcast Your message")
            self.broadcast(s, arg)

    def cmd_setlimit(self, s, arg):
        uid = self._owner_id(s, arg, "/setlimit USER_ID MB   (0 = no storage at all)")
        parts = arg.split()
        if uid and len(parts) > 1 and parts[1].isdigit():
            self.apply_limit("storage", uid, parts[1])
            s.say(f"✅ {uid}: {parts[1]} MB")

    def cmd_users(self, s, arg):
        if s.owner:
            self.send(s.chat_id, f"👥 {len(self.access.all_users())} users", markup=kb([btn("Open user list", "a:users:0")]))

    def cmd_remove(self, s, arg):
        uid = self._owner_id(s, arg, "/remove USER_ID")
        if uid:
            s.say(self.remove_user(uid))

    def cmd_changeapi(self, s, arg):
        if s.owner:
            s.awaiting = ("api_url", 0)
            s.say(f"Current API base URL:\n{core.SET.base_url}\n\nSend the new one, or /cancel to keep it.")

    def cmd_exportdb(self, s, arg):
        if s.owner:
            self.export_db(s)

    def cmd_importdb(self, s, arg):
        if s.owner:
            s.awaiting = ("dbimport", 0)
            s.say("Send the database file (.sqlite3) to import. /cancel to stop.")

    def cmd_allchats(self, s, arg):
        if s.owner:
            self.send(s.chat_id, "💬 All chats", markup=kb([btn("Browse users", "a:allchats:0")]))


# ───────────────────────── support messages ─────────────────────────
class SupportMixin:
    def cmd_support(self, s, arg):
        a = self.access
        targets = [(a.owner, "👑 Owner")] + [(r["user_id"], f"🛡 {r['name']}") for r in a.admins()]
        rows = [[btn(label, f"sp:t:{uid}")] for uid, label in targets if uid and uid != s.user.uid]
        if not rows:
            return s.say("You are the only support contact. Open the inbox from your panel.")
        self.send(s.chat_id, "🆘 Choose who should receive your support message:", markup=kb(*rows, [btn("🏠 Menu", "h:menu")]))

    def support_send(self, s, target, text):
        if not self.access.is_admin(target):
            return s.say("That contact is no longer available. Use /support again.")
        name = self.access.name(s.user.uid)
        cur = self.access.x("INSERT INTO support(sender_id,sender_name,target_id,text,created_at) VALUES(?,?,?,?,?)",
                            s.user.uid, name, target, text[:3000], time.time())
        sid = cur.lastrowid
        try:
            self.send(target, f"🆘 New support message #{sid}\nFrom: {name} (id {s.user.uid})\n\n{text[:3000]}",
                      markup=kb([btn("↩️ Reply", f"sp:r:{sid}"), btn("✅ Close", f"sp:c:{sid}")]))
            s.say("✅ Your support message has been sent.")
        except Exception:  # noqa: BLE001
            s.say("✅ Saved. The contact will see it in their support inbox.")

    def support_reply(self, s, sid, text):
        row = self._ticket(s, sid)
        if not row:
            return s.say("Message not found.")
        self.notify(row["sender_id"], f"💬 Support reply (to #{sid}):\n\n{text}")
        self.access.x("UPDATE support SET status='answered' WHERE id=?", sid)
        s.say("✅ Reply sent.")

    def _ticket(self, s, sid):
        """A ticket is only visible to the admin it was addressed to (and the owner)."""
        rows = self.access.q("SELECT * FROM support WHERE id=?", sid)
        if rows and self.access.is_admin(s.user.uid) and (rows[0]["target_id"] == s.user.uid or s.owner):
            return rows[0]
        return None

    def support_callback(self, s, rest, mid):
        action, _, value = rest.partition(":")
        num = int(value) if value.isdigit() else 0
        if action == "t":
            s.awaiting = ("support", num)
            return s.say("Send your support message as text. /cancel to stop.")
        if not self.access.is_admin(s.user.uid):
            return
        if action == "i":
            where, args = ("", ()) if s.owner else ("WHERE target_id=?", (s.user.uid,))
            total = self.access.q(f"SELECT COUNT(*) c FROM support {where}", *args)[0]["c"]
            items = self.access.q(f"SELECT * FROM support {where} ORDER BY id DESC LIMIT 8 OFFSET ?", *args, num * 8)
            mark = {"open": "🔴", "answered": "💬", "closed": "✅"}
            rows = [[btn(f"{mark.get(r['status'], '')} #{r['id']} · {r['sender_name']}: {r['text'][:25]}", f"sp:v:{r['id']}")] for r in items]
            nav = []
            if num:
                nav.append(btn("◀", f"sp:i:{num - 1}"))
            if (num + 1) * 8 < total:
                nav.append(btn("▶", f"sp:i:{num + 1}"))
            return self.edit(s.chat_id, mid, f"🆘 Support inbox ({total})", markup=kb(*rows, nav, [btn("⬅️ Panel", "a:home")]))
        row = self._ticket(s, num)
        if not row:
            return
        if action == "v":
            self.edit(s.chat_id, mid, f"🆘 #{row['id']} · {row['status']}\nFrom: {row['sender_name']} (id {row['sender_id']})\n"
                      f"{core.ago(row['created_at'])}\n\n{row['text']}",
                      markup=kb([btn("↩️ Reply", f"sp:r:{num}"), btn("✅ Close", f"sp:c:{num}")], [btn("⬅️ Inbox", "sp:i:0")]))
        elif action == "r":
            s.awaiting = ("reply", num)
            s.say(f"Type your reply to {row['sender_name']}. /cancel to stop.")
        elif action == "c":
            self.access.x("UPDATE support SET status='closed' WHERE id=?", num)
            self.edit(s.chat_id, mid, f"✅ Ticket #{num} closed.", markup=kb([btn("⬅️ Inbox", "sp:i:0")]))


# ───────────────────────── extra AI APIs (besides the main one) ─────────────────────────
PROVIDERS_FILE = BOT_HOME / "providers.json"       # holds API keys: kept out of the database and its backups
NON_CHAT = re.compile(r"embed|whisper|tts|transcri|moderation|rerank|image|imagen|veo|dall|audio|realtime|sora|aqa", re.I)
MAX_TEST_MODELS = 60


class Providers:
    def __init__(self):
        self.lock = threading.Lock()
        try:
            self.items = json.loads(PROVIDERS_FILE.read_text("utf-8"))
        except Exception:
            self.items = []

    def save(self):
        private_dir(BOT_HOME)
        write_private(PROVIDERS_FILE, json.dumps(self.items, indent=1))

    def get(self, name):
        return next((p for p in self.items if p["name"].lower() == name.lower()), None)

    def add(self, name, base_url, api_key, models):
        with self.lock:
            self.items = [p for p in self.items if p["name"].lower() != name.lower()]
            self.items.append({"name": name, "base_url": base_url, "api_key": api_key, "models": models})
            self.save()

    def delete(self, name):
        with self.lock:
            self.items = [p for p in self.items if p["name"].lower() != name.lower()]
            self.save()

    def route(self, model):
        name, sep, real = (model or "").partition("::")
        p = self.get(name) if sep else None
        return (p["base_url"], p["api_key"], real) if p else None

    def models(self):
        return [f"{p['name']}::{m}" for p in self.items for m in p["models"]]


def model_label(model):
    return model.replace("::", " › ", 1)


class ApiMixin:
    def model_answers(self, base_url, api_key, model):
        """True if the model really answers a tiny sum (tried twice)."""
        payload = json.dumps({"model": model, "messages": [{"role": "user", "content": "What is 2+3? Reply with the number only."}]}).encode()
        for _attempt in range(2):
            try:
                req = urllib.request.Request(base_url + "/chat/completions", data=payload, headers={
                    "Authorization": f"Bearer {api_key}", "Content-Type": "application/json", "User-Agent": "atp-code/" + core.VERSION})
                with urllib.request.urlopen(req, timeout=40) as r:
                    text = json.load(r)["choices"][0]["message"].get("content") or ""
                if re.search(r"(?<![\d.])5(?!\d)|\bfive\b", text, re.I):
                    return True
            except Exception:  # noqa: BLE001
                time.sleep(1)
        return False

    def working_models(self, base_url, api_key):
        """(models that answered, number tested, number offered)."""
        offered = self.probe_models(base_url, api_key)
        chat_models = [m for m in offered if not NON_CHAT.search(m)][:MAX_TEST_MODELS]
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            passed = list(pool.map(lambda m: self.model_answers(base_url, api_key, m), chat_models))
        return [m for m, ok in zip(chat_models, passed) if ok], len(chat_models), len(offered)

    def add_provider(self, s, name, base_url, api_key):
        s.say(f"⏳ Checking {name}: reading its model list and asking each model a small question...")
        try:
            models, tested, offered = self.working_models(base_url, api_key)
        except Exception as e:  # noqa: BLE001
            return s.say(f"⚠️ Could not read models from that API: {core.describe_error(e)[:400]}")
        if not models:
            return s.say(f"❌ {name} offers {offered} model(s), but none of the {tested} tested answered. Not added.")
        self.providers.add(name, base_url, api_key, models)
        skipped = f" (only the first {MAX_TEST_MODELS} chat models are tested)" if offered > MAX_TEST_MODELS else ""
        s.say(f"✅ {name} added: {len(models)} of {tested} tested models answered{skipped}.\n"
              + "\n".join("• " + m for m in models[:30]) + ("\n…" if len(models) > 30 else "") + "\n\nPick them with /model.")

    def apis_view(self, s, mid=None):
        lines = ["🤖 AI APIs", "", f"⭐ Main (Set main API replaces it)\n{core.SET.base_url}\nDefault model: {core.SET.model}"]
        rows = [[btn("⭐ Set main API", "a:api"), btn("➕ Add extra API", "x:add")]]
        for i, p in enumerate(self.providers.items):
            lines.append(f"\n➕ {p['name']} · {len(p['models'])} working model(s)\n{p['base_url']}")
            rows.append([btn(f"🔁 Re-test {p['name']}"[:30], f"x:test:{i}"), btn(f"🗑 Delete {p['name']}"[:30], f"x:del:{i}")])
        if not self.providers.items:
            lines.append("\nNo extra APIs yet.")
        rows.append([btn("⬅️ Panel", "a:home")])
        text = "\n".join(lines)
        if mid:
            self.edit(s.chat_id, mid, text, markup=kb(*rows))
        else:
            self.send(s.chat_id, text, markup=kb(*rows))

    def cmd_apis(self, s, arg):
        if s.owner:
            self.apis_view(s)

    def api_callback(self, s, rest, mid):
        if not s.owner:
            return
        action, _, value = rest.partition(":")
        item = self.providers.items[int(value)] if value.isdigit() and int(value) < len(self.providers.items) else None
        if action == "add":
            s.awaiting = ("xapi_name", 0)
            s.say("Send a name for the extra API, e.g. Grok or Google.\n/cancel to stop.")
        elif action == "del" and item:
            self.edit(s.chat_id, mid, f"Delete the extra API {item['name']}?",
                      markup=kb([btn("🗑 Yes, delete", f"x:dely:{value}"), btn("Cancel", "x:list")]))
        elif action == "dely" and item:
            self.providers.delete(item["name"])
            self.drop_missing_models()
            self.apis_view(s, mid)
        elif action == "test" and item:
            self.add_provider(s, item["name"], item["base_url"], item["api_key"])
        else:
            self.apis_view(s, mid)

    def api_input(self, s, kind, text):
        if not s.owner:
            return
        if kind == "xapi_name":
            name = text.strip()[:20]
            if not re.fullmatch(r"[\w .\-]{1,20}", name):
                s.awaiting = ("xapi_name", 0)
                return s.say("Use letters, numbers, spaces, dot or dash (max 20). Try again or /cancel.")
            s.pending_xapi = {"name": name}
            s.awaiting = ("xapi_url", 0)
            hint = {"grok": "\nFor Grok (xAI): https://api.x.ai/v1",
                    "google": "\nFor Google Gemini: https://generativelanguage.googleapis.com/v1beta/openai"}.get(name.lower(), "")
            return s.say(f"Now send the API base URL (OpenAI-compatible).{hint}")
        if kind == "xapi_url":
            if not re.match(r"^https?://", text.strip()):
                s.awaiting = ("xapi_url", 0)
                return s.say("That doesn't look like a URL. Try again or /cancel.")
            s.pending_xapi["url"] = text.strip().rstrip("/")
            s.awaiting = ("xapi_key", 0)
            return s.say("Now send its API key. I'll delete your message after reading it.")
        if kind == "xapi_key" and s.pending_xapi.get("url"):
            info, s.pending_xapi = s.pending_xapi, {}
            self.add_provider(s, info["name"], info["url"], text.strip())

    # ---- choosing a model (main + extra) ----
    def available_models(self):
        try:
            main = core.list_models()
        except Exception:  # noqa: BLE001
            main = [core.SET.model]
        return main + self.providers.models()

    def cmd_model(self, s, arg):
        s.models = self.available_models()
        if arg:
            hit = next((m for m in s.models if arg.lower() in (m.lower(), model_label(m).lower())), None)
            if not hit:
                return s.say("No model by that name. Use /model to pick from the list.")
            return self.choose_model(s, hit)
        self.model_page(s, 0)

    def model_page(self, s, page, mid=None):
        per = 20
        rows = [[btn(("● " if m == s.agent.model else "") + model_label(m)[:55], f"m:{page * per + i}")]
                for i, m in enumerate(s.models[page * per:(page + 1) * per])]
        nav = []
        if page:
            nav.append(btn("◀", f"mp:{page - 1}"))
        if (page + 1) * per < len(s.models):
            nav.append(btn("▶", f"mp:{page + 1}"))
        text = f"Choose a model ({len(s.models)} available):"
        if mid:
            self.edit(s.chat_id, mid, text, markup=kb(*rows, nav))
        else:
            self.send(s.chat_id, text, markup=kb(*rows, nav))

    def model_page_callback(self, s, rest, mid):
        if rest.isdigit() and s.models:
            self.model_page(s, int(rest), mid)

    def choose_model(self, s, model):
        s.agent.model = model
        s.user.set("model", model)
        s.say(f"Model: {model_label(model)}")

    def drop_missing_models(self):
        """After an extra API is removed, chats that used it fall back to the default model."""
        with self.lock:
            sessions = list(self.sessions.values())
        for s in sessions:
            if "::" in s.agent.model and not self.providers.route(s.agent.model):
                s.agent.model = core.SET.model
                s.user.set("model", None)


# ───────────────────────── GitHub + group work ─────────────────────────
class GroupMixin:
    def group(self, code):
        rows = self.access.q("SELECT * FROM repo_groups WHERE code=?", code or "")
        return rows[0] if rows else None

    def group_path(self, g):
        return USERS_DIR / str(g["creator"]) / "files" / "repos" / g["dir"]

    def group_problem(self, uid, g):
        """Why `uid` may not use group `g` right now (None = allowed)."""
        if not g:
            return "This group link is no longer valid."
        if self.access.is_banned(uid) or self.access.is_banned(g["creator"]) or not self.access.is_member(g["creator"]):
            return "This group is not available."
        if uid != g["creator"] and not self.access.q("SELECT 1 FROM group_members WHERE code=? AND user_id=?", g["code"], uid):
            return "You are no longer a member of this group."
        if not User(g["creator"]).gh_token():
            return "The group owner has signed out of GitHub."
        if not (self.group_path(g) / ".git").is_dir():
            return "The shared repository was removed."
        return None

    def check_group(self, s):
        """Leave the shared repository if access was withdrawn. Returns False when it was."""
        if not s.group:
            return True
        problem = self.group_problem(s.user.uid, self.group(s.group))
        if problem:
            self.leave_session_group(s)
            s.say(f"👥 {problem} You're back in your own workspace.")
            return False
        return True

    def leave_session_group(self, s):
        s.group = None
        s.agent.extra_roots = []
        s.agent.set_workdir(s.user.work, reset=True)

    def open_group(self, s, code):
        g = self.group(code)
        problem = self.group_problem(s.user.uid, g)
        if problem:
            return s.say("👥 " + problem)
        if s.busy:
            return s.say("A task is running - /stop it first.")
        path = self.group_path(g).resolve()
        s.group = code
        s.agent.extra_roots = [path]
        s.agent.set_workdir(path, reset=True)
        who = "your own" if g["creator"] == s.user.uid else f"{self.access.name(g['creator'])}'s"
        s.say(f"👥 Group work: {who} repository {g['repo']}\nAsk me to change files, then use 🐙 GitHub → Commit / Push / Pull. "
              f"Everyone in the group edits the same copy. /group to leave.")

    def create_group(self, s):
        ctx = self.repo_ctx(s)
        if s.group or not ctx or not self.is_own_repo(s, ctx["root"]):
            return s.say("Open one of YOUR repositories first (🐙 GitHub → My repos), then turn on group work.")
        if not s.user.gh_token():
            return s.say("Sign in to GitHub first.")
        rows = self.access.q("SELECT code FROM repo_groups WHERE creator=? AND dir=?", s.user.uid, ctx["root"].name)
        if rows:
            code = rows[0]["code"]
        else:
            code = "invgroup" + secrets.token_hex(12)
            self.access.x("INSERT INTO repo_groups(code,creator,repo,dir,created_at) VALUES(?,?,?,?,?)",
                          code, s.user.uid, ctx["full"], ctx["root"].name, time.time())
        self.send_link(s, code)

    def send_link(self, s, code):
        g = self.group(code)
        s.say(f"👥 Group work is ON for {g['repo']}.\n\nAnyone who opens this link can use the bot and work in this repository "
              f"with YOUR GitHub access to it (only this repo):\n\nhttps://t.me/{self.username}?start={code}\n\n"
              f"Share it only with people you trust. /group → New link or Stop to take access away.")

    def join_group(self, uid, name, code):
        g = self.group(code)
        if not g or self.access.is_banned(uid):
            return self.send(uid, "This group link is no longer valid.")
        if not self.access.is_member(uid):
            self.access.add(uid, name)
        if uid != g["creator"]:
            self.access.x("INSERT OR IGNORE INTO group_members(code,user_id,joined_at) VALUES(?,?,?)", code, uid, time.time())
            self.notify(g["creator"], f"👥 {name} (id {uid}) joined your group for {g['repo']}.")
        self.open_group(self.session(uid), code)

    def drop_groups(self, uid, memberships=True):
        """Stop every group this user created (and optionally leave the others)."""
        for row in self.access.q("SELECT code FROM repo_groups WHERE creator=?", uid):
            self.access.x("DELETE FROM group_members WHERE code=?", row["code"])
            self.access.x("DELETE FROM repo_groups WHERE code=?", row["code"])
        if memberships:
            self.access.x("DELETE FROM group_members WHERE user_id=?", uid)

    def cmd_group(self, s, arg):
        uid, rows = s.user.uid, []
        for g in self.access.q("SELECT * FROM repo_groups WHERE creator=?", uid):
            rows.append([btn(f"▶ Mine: {g['repo']}"[:40], f"gr:w:{g['code']}")])
            rows.append([btn("🔗 Link", f"gr:l:{g['code']}"), btn("♻️ New link", f"gr:n:{g['code']}"),
                         btn("👤 Members", f"gr:m:{g['code']}"), btn("⛔ Stop", f"gr:x:{g['code']}")])
        for g in self.access.q("SELECT g.* FROM repo_groups g JOIN group_members m USING(code) WHERE m.user_id=?", uid):
            rows.append([btn(f"▶ {self.access.name(g['creator'])}: {g['repo']}"[:40], f"gr:w:{g['code']}"),
                         btn("Leave", f"gr:q:{g['code']}")])
        if s.group:
            rows.append([btn("⏏️ Back to my own workspace", "gr:o:x")])
        rows.append([btn("➕ Group work for the current repo", "gr:c:x"), btn("🏠 Menu", "h:menu")])
        self.send(s.chat_id, "👥 Group work\nShare one of your repositories with a link; everyone who joins works on it together.",
                  markup=kb(*rows))

    def group_callback(self, s, rest, mid):
        action, _, value = rest.partition(":")
        uid = s.user.uid
        if action == "c":
            return self.create_group(s)
        if action == "o":
            if s.busy:
                return s.say("A task is running - /stop it first.")
            self.leave_session_group(s)
            return s.say("⏏️ You're in your own workspace again.")
        if action == "w":
            return self.open_group(s, value)
        if action == "k":                       # remove a member: value = code:user
            code, _, member = value.partition(":")
            g = self.group(code)
            if g and g["creator"] == uid and member.isdigit():
                self.access.x("DELETE FROM group_members WHERE code=? AND user_id=?", code, int(member))
                self.kick_from(code, int(member))
                s.say(f"Removed {self.access.name(int(member))}. Use ♻️ New link too, or they can rejoin with the old one.")
            return
        g = self.group(value)
        if not g:
            return s.say("That group no longer exists.")
        if action == "q" and g["creator"] != uid:
            self.access.x("DELETE FROM group_members WHERE code=? AND user_id=?", value, uid)
            if s.group == value:
                self.leave_session_group(s)
            return s.say("You left the group.")
        if g["creator"] != uid:                  # everything below is for the group's creator only
            return
        if action == "l":
            self.send_link(s, value)
        elif action == "n":
            new = "invgroup" + secrets.token_hex(12)
            self.access.x("UPDATE repo_groups SET code=? WHERE code=?", new, value)
            self.access.x("UPDATE group_members SET code=? WHERE code=?", new, value)
            with self.lock:
                for other in self.sessions.values():
                    if other.group == value:
                        other.group = new
            self.send_link(s, new)
        elif action == "m":
            members = self.access.q("SELECT user_id FROM group_members WHERE code=?", value)
            rows = [[btn(f"➖ {self.access.name(m['user_id'])} · {m['user_id']}"[:50], f"gr:k:{value}:{m['user_id']}")]
                    for m in members[:40]]
            self.send(s.chat_id, "Tap a member to remove:" if members else "Nobody has joined yet.", markup=kb(*rows) if rows else None)
        elif action == "x":
            self.access.x("DELETE FROM group_members WHERE code=?", value)
            self.access.x("DELETE FROM repo_groups WHERE code=?", value)
            with self.lock:
                others = [o for o in self.sessions.values() if o.group == value]
            for other in others:
                other.stop(clear=True)
                other.wait_idle()
                self.leave_session_group(other)
                other.say("👥 The group was stopped. You're back in your own workspace.")
            s.say("⛔ Group work stopped. The link no longer works.")

    def kick_from(self, code, uid):
        with self.lock:
            other = self.sessions.get(uid)
        if other and other.group == code:
            other.stop(clear=True)
            other.wait_idle()
            self.check_group(other)

    # ---- git: only repositories the bot cloned, run so that repo content can't execute anything ----
    def is_own_repo(self, s, root):
        return root.parent == s.user.repos.resolve()

    def repo_ctx(self, s):
        """{root, full, token} for the repository this session is in, or None."""
        cwd = s.agent.cwd.resolve()
        if s.group:
            g = self.group(s.group)
            if self.group_problem(s.user.uid, g):
                return None
            return {"root": self.group_path(g).resolve(), "full": g["repo"], "token": User(g["creator"]).gh_token(),
                    "owner_info": User(g["creator"]).gh_info()}
        try:
            root = s.user.repos.resolve() / cwd.relative_to(s.user.repos.resolve()).parts[0]
        except (ValueError, IndexError):
            if not s.owner:
                return None
            # the owner may also use git in any repository of their own workspace (e.g. made with shell commands)
            root = next((d for d in [cwd, *cwd.parents] if s.agent.inside(d) and (d / ".git").is_dir()), None)
            if root is None:
                return None
            return {"root": root, "full": core.origin_repo(root), "token": s.user.gh_token(), "owner_info": s.user.gh_info()}
        full = (s.user.get("repo_names") or {}).get(root.name) or core.origin_repo(root)
        if not full or not (root / ".git").is_dir():
            return None
        return {"root": root, "full": full, "token": s.user.gh_token(), "owner_info": s.user.gh_info()}

    def safe_git(self, s, ctx, *args):
        info = ctx["owner_info"]
        email = f"{info.get('id', 0)}+{info.get('login', 'bot')}@users.noreply.github.com"
        cmd = ["git", f"--git-dir={ctx['root'] / '.git'}", f"--work-tree={ctx['root']}",
               "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", "-c", "credential.helper=",
               "-c", f"user.name={self.access.name(s.user.uid)}", "-c", f"user.email={email}", *args]
        r = subprocess.run(cmd, cwd=str(ctx["root"]), env=core.isolate_git(core.git_env(ctx["token"])),
                           capture_output=True, text=True, errors="replace", timeout=180)
        return r.returncode, ((r.stdout or "") + (r.stderr or "")).rstrip()

    def _ctx_or_say(self, s):
        if not self.check_group(s):
            return None
        ctx = self.repo_ctx(s)
        if not ctx:
            s.say("Open a repository first: 🐙 GitHub → My repos, or /clone owner/name.")
        return ctx

    def cmd_status(self, s, arg):
        ctx = self._ctx_or_say(s)
        if ctx:
            s.say("<pre>" + esc(self.safe_git(s, ctx, "status", "-sb")[1][:3500]) + "</pre>", html_mode=True)

    def cmd_diff(self, s, arg):
        ctx = self._ctx_or_say(s)
        if ctx:
            opts = ("--no-ext-diff", "--no-textconv")
            out = self.safe_git(s, ctx, "diff", "--stat", *opts)[1] + "\n\n" + self.safe_git(s, ctx, "diff", *opts)[1]
            s.say("<pre>" + esc(out.strip()[:3500] or "No unstaged changes.") + "</pre>", html_mode=True)

    def cmd_commit(self, s, arg):
        ctx = self._ctx_or_say(s)
        if not ctx:
            return
        code, state = self.safe_git(s, ctx, "status", "--porcelain")
        if code or not state:
            return s.say(state[:1000] if code else "Nothing to commit.")
        self.safe_git(s, ctx, "add", "-A")
        if not arg:
            opts = ("--cached", "--no-ext-diff", "--no-textconv")
            diff = self.safe_git(s, ctx, "diff", "--stat", *opts)[1] + "\n\n" + self.safe_git(s, ctx, "diff", *opts)[1]
            try:
                arg = core.chat([{"role": "system", "content": "Write a one-line git commit message (max 70 characters) for this "
                                  "change. Reply with the message only."}, {"role": "user", "content": diff[:6000]}],
                                stream=False, model=s.agent.model)[0].strip().splitlines()[0].strip("\"'")[:100]
            except Exception:  # noqa: BLE001
                arg = ""
        s.say(self.safe_git(s, ctx, "commit", "-m", arg or "Update files")[1][:3500] or "Committed.")

    def cmd_push(self, s, arg):
        ctx = self._ctx_or_say(s)
        if ctx:                                   # always the recorded repository, never a remote from the folder
            code, out = self.safe_git(s, ctx, "push", f"https://github.com/{ctx['full']}.git" if ctx["full"] else "origin", "HEAD")
            s.say(("✅ " if not code else "⚠️ ") + (out[:3500] or "Pushed."))

    def cmd_pull(self, s, arg):
        ctx = self._ctx_or_say(s)
        if ctx:
            branch = self.safe_git(s, ctx, "rev-parse", "--abbrev-ref", "HEAD")[1]
            code, out = self.safe_git(s, ctx, "pull", "--ff-only", "--no-recurse-submodules",
                                      f"https://github.com/{ctx['full']}.git", branch)
            s.say(("✅ " if not code else "⚠️ ") + (out[:3500] or "Up to date."))


# ───────────────────────── file library (the catalogue features of main.py) ─────────────────────────
LIB_DEFAULTS = [("scripts", "📜 Scripts (.lua)", ".lua"), ("apps", "🎮 GG / APK Files", ".apk .apks .xapk .apkm"),
                ("videos", "🎥 Tutorial Videos", ".mp4 .mkv .mov .webm .m4v"), ("json", "📄 JSON Files", ".json")]
LIB_BUILTIN = {k for k, _, _ in LIB_DEFAULTS}


def message_media(msg):
    """(kind, file_id, file_name, size) of a document / video / animation message, else None."""
    for kind in ("animation", "video", "document"):
        item = msg.get(kind)
        if item:
            default = {"video": "video.mp4", "animation": "animation.mp4", "document": "file"}[kind]
            return kind, item["file_id"], item.get("file_name") or default, item.get("file_size") or 0
    return None


class LibraryMixin:
    def lib_init(self):
        for position, (key, label, exts) in enumerate(LIB_DEFAULTS):
            self.access.x("INSERT OR IGNORE INTO categories(key,label,extensions,position) VALUES(?,?,?,?)", key, label, exts, position)

    def lib_categories(self):
        return self.access.q("SELECT * FROM categories ORDER BY position, key")

    def lib_category(self, key):
        rows = self.access.q("SELECT * FROM categories WHERE key=?", key or "")
        return rows[0] if rows else None

    def lib_count(self, key):
        return self.access.q("SELECT COUNT(*) c FROM library WHERE category=?", key)[0]["c"]

    def _show(self, s, mid, text, rows):
        if mid:
            self.edit(s.chat_id, mid, text, markup=kb(*rows))
        else:
            self.send(s.chat_id, text, markup=kb(*rows))

    def lib_home(self, s, mid=None):
        admin = self.access.is_admin(s.user.uid)
        rows = [[btn(f"{c['label']} ({self.lib_count(c['key'])})"[:60], f"lb:c:{c['key']}:0")] for c in self.lib_categories()]
        if admin:
            rows.append([btn("➕ Add category", "lb:newcat"), btn("📦 Bulk upload (auto)", "lb:bulk:auto")])
        rows.append([btn("🏠 Menu", "h:menu")])
        self._show(s, mid, "📚 Library\nChoose a category.", rows)

    def cmd_library(self, s, arg):
        self.lib_home(s)

    def cmd_done(self, s, arg):
        if s.bulk:
            count, s.bulk, s.bulk_count = s.bulk_count, None, 0
            s.say(f"✅ Bulk upload finished: {count} file(s).")
            self.lib_changed()
        else:
            s.say("No bulk upload is running.")

    def lib_category_view(self, s, key, page, mid=None):
        c = self.lib_category(key)
        if not c:
            return self.lib_home(s, mid)
        items = self.access.q("SELECT id,name FROM library WHERE category=? ORDER BY id DESC LIMIT 8 OFFSET ?", key, page * 8)
        total = self.lib_count(key)
        rows = [[btn(r["name"][:60], f"lb:f:{r['id']}")] for r in items]
        nav = []
        if page:
            nav.append(btn("◀", f"lb:c:{key}:{page - 1}"))
        if (page + 1) * 8 < total:
            nav.append(btn("▶", f"lb:c:{key}:{page + 1}"))
        rows.append(nav)
        if self.access.is_admin(s.user.uid):
            rows.append([btn("➕ Upload", f"lb:up:{key}"), btn("📦 Bulk", f"lb:bulk:{key}")])
            if key not in LIB_BUILTIN:
                rows.append([btn("✏️ Rename", f"lb:ren:{key}"), btn("🧩 Types", f"lb:ext:{key}"), btn("🗑 Category", f"lb:delcat:{key}")])
        rows.append([btn("⬅️ Library", "lb:home")])
        self._show(s, mid, f"{c['label']}\n{total} file(s) · types: {c['extensions'] or 'any'}", rows)

    def lib_item(self, ident):
        rows = self.access.q("SELECT * FROM library WHERE id=?", ident)
        return rows[0] if rows else None

    def lib_card(self, s, ident, mid=None):
        r = self.lib_item(ident)
        if not r:
            return self.lib_home(s, mid)
        rows = [[btn("⬇️ Download", f"lb:get:{ident}"), btn("🔗 Share link", f"lb:link:{ident}")]]
        if self.access.is_admin(s.user.uid):
            rows.append([btn("🗑 Delete", f"lb:del:{ident}")])
        rows.append([btn("⬅️ Back", f"lb:c:{r['category']}:0")])
        self._show(s, mid, f"📄 {r['name']}\n{r['description'] or ''}\n\nFile: {r['original_name']} · {human(r['size'] or 0)}"
                           f"\nDownloads: {r['downloads']}", rows)

    def lib_send(self, uid, ident):
        r = self.lib_item(ident)
        if not r:
            return self.send(uid, "That file is no longer available.")
        caption = f"{r['name']}\n{r['description'] or ''}"[:1000]
        channel = self.access.storage_channel
        sent = False
        if channel and r["storage_message_id"]:
            try:
                self.api("copyMessage", chat_id=uid, from_chat_id=channel, message_id=r["storage_message_id"], caption=caption)
                sent = True
            except TgError:
                pass
        if not sent:
            method = {"video": "sendVideo", "animation": "sendAnimation"}.get(r["kind"], "sendDocument")
            self.api(method, chat_id=uid, caption=caption, **{method[4:].lower(): r["file_id"]})
        self.access.x("UPDATE library SET downloads=downloads+1 WHERE id=?", ident)

    def lib_store(self, s, msg, media, key, name, description):
        """Save one file in the catalogue (Telegram keeps the bytes; no VPS disk is used)."""
        kind, file_id, original, size = media
        storage_id, channel = None, self.access.storage_channel
        if channel:
            try:
                copied = self.api("copyMessage", chat_id=channel, from_chat_id=s.chat_id, message_id=msg["message_id"])
                storage_id = copied.get("message_id") if isinstance(copied, dict) else None
            except TgError as e:
                s.say(f"⚠️ Could not copy to the storage channel: {e}")
        cur = self.access.x("INSERT INTO library(name,original_name,category,description,file_id,kind,size,storage_message_id,uploaded_by,uploaded_at) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?)", name[:100], original, key, description[:600], file_id, kind, size,
                            storage_id, s.user.uid, time.time())
        self.access.log_file(s.user.uid, original, f"library/{key}/{original}", "library", size, storage_id)
        return cur.lastrowid

    def lib_type_ok(self, c, filename):
        allowed = c["extensions"].split()
        return not allowed or Path(filename).suffix.lower() in allowed

    def lib_upload(self, s, msg):
        """A file sent by an admin while an upload is in progress."""
        media = message_media(msg)
        if s.bulk:
            ext = Path(media[2]).suffix.lower()
            key = s.bulk if s.bulk != "auto" else next((c["key"] for c in self.lib_categories() if ext in c["extensions"].split()), None)
            c = self.lib_category(key)
            if not c or not self.lib_type_ok(c, media[2]):
                return s.say(f"Skipped {media[2]}: no matching category for that file type.")
            self.lib_store(s, msg, media, key, Path(media[2]).stem, "")
            s.bulk_count += 1
            return s.say(f"✅ Added {media[2]} to {c['label']}. Send more, or /done.")
        key = s.awaiting[1]
        c = self.lib_category(key)
        if not c or not self.lib_type_ok(c, media[2]):
            return s.say(f"That category accepts: {c['extensions'] if c else '?'}. Send another file or /cancel.")
        s.upload = {"msg": msg, "media": media, "key": key}
        s.awaiting = ("lib_name", 0)
        s.say(f"Got {media[2]}. Send a display name for it (or: skip).")

    def lib_changed(self):
        """Like main.py: a fresh database backup after the catalogue changes."""
        if self.access.backup_channel:
            threading.Thread(target=self.backup_db, daemon=True).start()

    def lib_input(self, s, kind, target, text):
        if not self.access.is_admin(s.user.uid):
            return
        skip = text.strip().lower() in ("skip", "/skip")
        if kind == "lib_file":
            s.awaiting = ("lib_file", target)
            return s.say("Send the file itself, or /cancel.")
        if kind == "lib_name" and s.upload:
            s.upload["name"] = Path(s.upload["media"][2]).stem if skip else text.strip()
            s.awaiting = ("lib_desc", 0)
            return s.say("Now send a short description (or: skip).")
        if kind == "lib_desc" and s.upload:
            up, s.upload = s.upload, None
            if not self.lib_category(up["key"]):
                return s.say("That category was deleted.")
            ident = self.lib_store(s, up["msg"], up["media"], up["key"], up["name"], "" if skip else text.strip())
            self.lib_changed()
            return self.lib_card(s, ident)
        if kind in ("lib_newcat", "lib_ren"):
            label = text.strip()[:40]
            if not label or any(c["label"].lower() == label.lower() for c in self.lib_categories()):
                s.awaiting = (kind, target)
                return s.say("Send a unique name, or /cancel.")
            if kind == "lib_ren":
                self.access.x("UPDATE categories SET label=? WHERE key=?", label, target)
                self.lib_changed()
                return self.lib_category_view(s, target, 0)
            s.newcat = label
            s.awaiting = ("lib_types", 0)
            return s.say("Which file types? e.g. .py .txt   (send: any  for every type)")
        if kind in ("lib_types", "lib_ext"):
            raw = text.strip().lower()
            exts = [] if raw in ("any", "all", "*") else ["." + p.lstrip("*.") for p in re.split(r"[\s,]+", raw) if p]
            if raw not in ("any", "all", "*") and (not exts or not all(re.fullmatch(r"\.[a-z0-9_+-]{1,12}", e) for e in exts)):
                s.awaiting = (kind, target)
                return s.say("Send types like .py .txt, or: any")
            if kind == "lib_types":
                key = "u" + secrets.token_hex(3)
                position = self.access.q("SELECT COALESCE(MAX(position),0)+1 p FROM categories")[0]["p"]
                self.access.x("INSERT INTO categories(key,label,extensions,position) VALUES(?,?,?,?)", key, s.newcat, " ".join(exts), position)
            else:
                key = target
                self.access.x("UPDATE categories SET extensions=? WHERE key=?", " ".join(exts), key)
            self.lib_changed()
            return self.lib_category_view(s, key, 0)

    def lib_callback(self, s, rest, mid):
        parts = rest.split(":")
        action, value = parts[0], parts[1] if len(parts) > 1 else ""
        admin = self.access.is_admin(s.user.uid)
        if action == "home":
            return self.lib_home(s, mid)
        if action == "c":
            return self.lib_category_view(s, value, int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0, mid)
        if action == "f" and value.isdigit():
            return self.lib_card(s, int(value), mid)
        if action == "get" and value.isdigit():
            return self.lib_send(s.user.uid, int(value))
        if action == "link" and value.isdigit():
            return s.say(f"🔗 https://t.me/{self.username}?start=file_{value}")
        if not admin:
            return
        if action == "newcat":
            s.awaiting = ("lib_newcat", 0)
            return s.say("Send the name of the new category, e.g. 🐍 Python Scripts\n/cancel to stop.")
        if action == "bulk" and (value == "auto" or self.lib_category(value)):
            s.bulk, s.bulk_count, s.awaiting = value, 0, None
            return s.say("📦 Bulk upload is on. Send the files; /done when finished.")
        c = self.lib_category(value) if action in ("up", "ren", "ext", "delcat", "delcaty") else None
        if action == "up" and c:
            s.awaiting = ("lib_file", value)
            return s.say(f"Send the file for {c['label']} ({c['extensions'] or 'any type'}).\n/cancel to stop.")
        if action in ("ren", "ext") and c and value not in LIB_BUILTIN:
            s.awaiting = ("lib_ren" if action == "ren" else "lib_ext", value)
            return s.say("Send the new name." if action == "ren" else "Send the file types, e.g. .py .txt  (or: any)")
        if action in ("delcat", "delcaty") and c and value not in LIB_BUILTIN:
            if self.lib_count(value):
                return s.say("That category still has files. Delete them first.")
            if action == "delcat":
                return self._show(s, mid, f"Delete the category {c['label']}?",
                                  [[btn("Yes, delete", f"lb:delcaty:{value}"), btn("Cancel", f"lb:c:{value}:0")]])
            self.access.x("DELETE FROM categories WHERE key=?", value)
            self.lib_changed()
            return self.lib_home(s, mid)
        if action in ("del", "dely") and value.isdigit():
            r = self.lib_item(int(value))
            if not r:
                return self.lib_home(s, mid)
            if action == "del":
                return self._show(s, mid, f"Delete “{r['name']}” from the library?",
                                  [[btn("Yes, delete", f"lb:dely:{value}"), btn("Cancel", f"lb:f:{value}")]])
            self.access.x("DELETE FROM library WHERE id=?", int(value))
            self.lib_changed()
            return self.lib_category_view(s, r["category"], 0, mid)


# ───────────────────────── the bot ─────────────────────────
class Bot(ApiMixin, GroupMixin, LibraryMixin, FilesMixin, PanelMixin, SupportMixin):
    def __init__(self, token, open_mode=False):
        self.token, self.open_mode = token, open_mode
        self.access = Access()
        self.providers = Providers()
        core.ROUTER = self.providers.route
        core.GIT_HOME = private_dir(BOT_HOME / "githome")
        self.lib_init()
        self.sessions, self.groups, self.warned, self.counts = {}, {}, set(), {}
        self.pair_code = None
        self.lock = threading.Lock()
        self.ttl_hours = float(os.environ.get("ATP_UPLOAD_TTL_HOURS", core.CFG.get("upload_ttl_hours", 24)))
        self.username = ""

    # ---- Telegram API ----
    def api(self, method, http_timeout=30, **params):
        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(2):
            req = urllib.request.Request(f"{TG_BASE}/bot{self.token}/{method}", data=json.dumps(params).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=http_timeout) as r:
                    data = json.load(r)
            except urllib.error.HTTPError as e:
                try:
                    data = json.loads(e.read().decode())
                except Exception:
                    raise TgError(f"HTTP {e.code}") from None
            if data.get("ok"):
                return data["result"]
            wait = (data.get("parameters") or {}).get("retry_after")
            if wait and attempt == 0:
                time.sleep(min(int(wait), 30))
                continue
            raise TgError(data.get("description", "Telegram error"))

    def send(self, chat, text, html_mode=False, markup=None):
        return self.api("sendMessage", chat_id=chat, text=text, parse_mode="HTML" if html_mode else None,
                        reply_markup=markup, disable_web_page_preview=True)["message_id"]

    def send_text(self, chat, text, **kw):
        text, first = (text or "").strip(), None
        for i in range(0, len(text), 4000):
            mid = self.send(chat, text[i:i + 4000], **kw)
            first = first or mid
        return first

    def edit(self, chat, mid, text, html_mode=False, markup=None):
        try:
            self.api("editMessageText", chat_id=chat, message_id=mid, text=text,
                     parse_mode="HTML" if html_mode else None, reply_markup=markup)
        except TgError as e:
            if "not modified" not in str(e):
                raise

    def _multipart(self, method, fields, filename, data):
        boundary = "----atp" + secrets.token_hex(8)
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
                 for k, v in fields.items() if v]
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="document"; filename="{filename}"\r\n'
                      f'Content-Type: application/octet-stream\r\n\r\n').encode() + data + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(f"{TG_BASE}/bot{self.token}/{method}", data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=120) as r:
            result = json.load(r)
        if not result.get("ok"):
            raise TgError("upload failed")
        return (result.get("result") or {}).get("message_id")

    def send_document(self, chat, path, caption=""):
        return self._multipart("sendDocument", {"chat_id": str(chat), "caption": caption[:1000]}, Path(path).name, Path(path).read_bytes())

    def send_bytes(self, chat, filename, data, caption=""):
        return self._multipart("sendDocument", {"chat_id": str(chat), "caption": caption[:1000]}, filename, data)

    def download(self, file_id, dest):
        info = self.api("getFile", file_id=file_id)
        with urllib.request.urlopen(f"{TG_BASE}/file/bot{self.token}/{info['file_path']}", timeout=120) as r, \
                open(dest, "wb") as f:
            shutil.copyfileobj(r, f)

    # ---- sessions: always looked up by the SENDER's id, never by anything the sender typed ----
    def session(self, uid):
        with self.lock:
            if uid not in self.sessions:
                self.sessions[uid] = Session(self, User(uid))
            return self.sessions[uid]

    def authorize(self, uid, frm):
        if self.access.is_member(uid):
            return True
        if self.is_open() and self.access.owner is not None:
            self.access.add(uid, frm.get("username") or frm.get("first_name") or str(uid))
            return True
        return False

    def blocked(self, uid):
        """Reason this user may not use the bot right now, or None."""
        if self.access.is_banned(uid) and not self.access.is_owner(uid):
            return "🚫 You are banned from this bot."
        if self.access.setting("maintenance") == "1" and not self.access.is_admin(uid):
            return "🛠 The bot is under maintenance. Please try again later."
        return None

    def over_limit(self, s, files=0):
        """Count this request; True if the user's daily limit is used up."""
        limit = self.access.daily_limit(s.user.uid)
        if limit and self.access.used_today(s.user.uid)[0] >= limit:
            s.say(f"⚠️ Daily limit of {limit} messages reached. Try again tomorrow, or ask via /support.")
            return True
        self.access.record(s.user.uid, messages=1, files=files)
        return False

    def janitor(self):
        while self.ttl_hours > 0:
            self.clean_uploads(self.ttl_hours)
            time.sleep(1800)

    # ---- storage channel: a copy of every file, and of the bot's own database ----
    def to_storage(self, data_or_path, filename, caption=""):
        """Copy a file into the storage channel, if one is configured. Returns its message_id, or None."""
        channel = self.access.storage_channel
        if not channel:
            return None
        try:
            data = data_or_path.read_bytes() if isinstance(data_or_path, Path) else data_or_path
            return self.send_bytes(channel, filename, data, caption[:1000])
        except Exception as e:  # noqa: BLE001
            print(f"[storage] could not copy {filename}: {e}")
            return None

    def log_and_store(self, uid, path, kind):
        """Record a file in the database and, if set up, keep a copy of it in the storage channel."""
        try:
            relpath = str(path.relative_to((USERS_DIR / str(uid) / "files").resolve()))
        except ValueError:
            relpath = path.name
        size = path.stat().st_size if path.is_file() else 0
        mid = None
        if size and size <= 45 * 1024 * 1024:
            mid = self.to_storage(path, path.name, f"{kind} by {self.access.name(uid)} (id {uid})\n{relpath}")
        self.access.log_file(uid, path.name, relpath, kind, size, mid)

    def backup_db(self, pin=True):
        """Snapshot the bot's own database (users, roles, limits, support, file log, settings) to the storage channel."""
        channel = self.access.backup_channel
        if not channel:
            return None
        with tempfile.TemporaryDirectory() as folder:
            snap = Path(folder) / f"atp_ai_bot_backup_{time.strftime('%Y%m%d_%H%M%S')}.sqlite3"
            dst = sqlite3.connect(str(snap))
            try:
                self.access.con.backup(dst)
                dst.commit()
            finally:
                dst.close()
            mid = self.send_bytes(channel, snap.name, snap.read_bytes(),
                                  f"ATP AI bot database backup\nCreated: {core.ago(time.time())}")
        if pin and mid:
            try:
                self.api("pinChatMessage", chat_id=channel, message_id=mid, disable_notification=True)
            except Exception as e:  # noqa: BLE001
                print(f"[backup] could not pin: {e}")
        return mid

    @staticmethod
    def valid_bot_db(path):
        try:
            con = sqlite3.connect(str(path))
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            con.close()
            return {"users", "settings"} <= tables
        except sqlite3.Error:
            return False

    def restore_pinned_db(self):
        """On startup, if there is no local database yet, try to recover it from the pinned channel backup."""
        channel = self.access.backup_channel
        if not channel or self.access.all_users():          # only a brand-new database is replaced
            return
        try:
            chat = self.api("getChat", chat_id=channel)
            pinned = (chat or {}).get("pinned_message") or {}
            doc = pinned.get("document") or {}
            name = doc.get("file_name") or ""
            if not (name.startswith("atp_ai_bot_backup_") and name.endswith(".sqlite3")):
                return
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "recovery.sqlite3"
                self.download(doc["file_id"], path)
                if self.valid_bot_db(path):
                    self.access.con.close()
                    shutil.copy2(path, BOT_HOME / "bot.sqlite3")
                    self.access = Access()
                    self.lib_init()
                    print("Recovered the bot database from the pinned storage-channel backup.")
        except Exception as e:  # noqa: BLE001
            print(f"[restore] {e}")

    # ---- update loop ----
    def poll(self):
        offset = 0
        while True:
            try:
                updates = self.api("getUpdates", http_timeout=70, offset=offset, timeout=50,
                                   allowed_updates=["message", "callback_query"])
            except Exception as e:  # noqa: BLE001
                print(f"[poll] {e}")
                time.sleep(3)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    if "message" in u:
                        self.on_message(u["message"])
                    elif "callback_query" in u:
                        self.on_callback(u["callback_query"])
                except Exception as e:  # noqa: BLE001
                    print(f"[update] {type(e).__name__}: {e}")   # never print message contents

    def on_message(self, msg):
        chat, frm = msg["chat"], msg.get("from") or {}
        uid = frm.get("id")
        if chat.get("type") != "private" or not uid:
            return
        text = msg.get("text") or ""
        cmd, arg = "", ""
        if text.startswith("/"):
            cmd, _, arg = text[1:].partition(" ")
            cmd, arg = cmd.split("@")[0].lower(), arg.strip()
        name = frm.get("username") or frm.get("first_name") or str(uid)
        if cmd == "pair":
            return self._pair(uid, name, arg)
        reason = self.blocked(uid)
        if reason:
            return self.notify(uid, reason)
        if cmd == "start" and arg.startswith("invgroup"):
            threading.Thread(target=self.join_group, args=(uid, name, arg), daemon=True).start()
            return
        if cmd == "start" and arg.startswith("file_") and arg[5:].isdigit():
            return self.lib_send(uid, int(arg[5:]))
        if cmd == "join":
            return self._join(uid, name, arg)
        if not self.authorize(uid, frm):
            if uid not in self.warned:
                self.warned.add(uid)
                self.send(uid, "⛔ This bot is private. If you have an invite code, send /join CODE.")
            return
        self.access.touch(uid)
        s = self.session(uid)
        if cmd:
            if cmd in ("invite", "users", "remove", "broadcast", "addadmin", "removeadmin", "ban", "unban", "setlimit",
                       "allchats", "changeapi", "exportdb", "importdb", "apis") and not s.owner:
                return
            if cmd == "skip" and s.awaiting:
                kind, target = s.awaiting
                s.awaiting = None
                return self.lib_input(s, kind, target, "skip")
            if cmd != "cancel":
                s.awaiting = None
            threading.Thread(target=self._command, args=(s, cmd, arg), daemon=True).start()
        elif message_media(msg) and self.access.is_admin(uid) and (s.bulk or (s.awaiting or ("",))[0] == "lib_file"):
            self.lib_upload(s, msg)
        elif s.awaiting and text:
            kind, target = s.awaiting
            s.awaiting = None
            if kind in ("api_key", "xapi_key"):      # don't leave a key sitting in the chat
                try:
                    self.api("deleteMessage", chat_id=uid, message_id=msg.get("message_id"))
                except Exception:  # noqa: BLE001
                    pass
            if kind.startswith("lib_"):
                self.lib_input(s, kind, target, text)
            elif kind.startswith("xapi_"):
                threading.Thread(target=self._safe, args=(s, self.api_input, s, kind, text), daemon=True).start()
            elif kind.startswith("gh_"):
                threading.Thread(target=self._safe, args=(s, self.github_input, s, kind, text.strip()), daemon=True).start()
            elif kind == "rename":
                self._apply_rename(s, target, text)
            elif kind == "support":
                self.support_send(s, target, text)
            elif kind == "reply":
                self.support_reply(s, target, text)
            else:
                self.answer_prompt(s, kind, target, text)
        elif msg.get("document") and s.awaiting == ("dbimport", 0):
            s.awaiting = None
            threading.Thread(target=self._safe, args=(s, self.handle_db_upload, s, msg["document"]), daemon=True).start()
        elif msg.get("document") or msg.get("photo"):
            if not self.over_limit(s, files=1):
                self.on_file_message(s, msg)
        elif text:
            if not self.over_limit(s):
                s.submit(text)
        elif any(k in msg for k in ("voice", "audio", "video", "video_note", "sticker", "animation")):
            s.say("I can read documents and photos (send them with a message). Voice/video aren't supported yet.")

    def _pair(self, uid, name, code):
        if self.access.owner is None and self.pair_code and code == self.pair_code:
            self.access.set_owner(uid, name)
            self.pair_code = None
            self.set_owner_commands()
            self.send(uid, "✅ You are the owner. Send /invite to let others in - each person gets their own private space. /help for commands.")
            print(f"Owner paired: Telegram user {uid}.")
        else:
            self.send(uid, "❌ Wrong or expired pairing code.")

    def _join(self, uid, name, code):
        if self.access.is_member(uid):
            return self.send(uid, "You already have access. /help")
        if code and self.access.use_invite(code):
            self.access.add(uid, name)
            self.send(uid, "✅ Welcome! You have your own private space: nobody else can see your chats or files. /help for commands, /privacy for details.")
            if self.access.owner:
                try:
                    self.send(self.access.owner, f"➕ {name} joined (id {uid}).")
                except Exception:
                    pass
        else:
            self.send(uid, "❌ That invite code is wrong, used or expired.")

    def set_owner_commands(self):
        if self.access.owner:
            try:
                self.api("setMyCommands", scope={"type": "chat", "chat_id": self.access.owner},
                         commands=[{"command": c, "description": d[:250]} for c, d in OWNER_COMMANDS + COMMANDS])
            except Exception:
                pass

    # ---- files ----
    def on_file_message(self, s, msg):
        if msg.get("document"):
            d = msg["document"]
            item = {"id": d["file_id"], "name": d.get("file_name") or "file",
                    "mime": d.get("mime_type") or "application/octet-stream", "size": d.get("file_size") or 0}
        else:
            ph = msg["photo"][-1]
            item = {"id": ph["file_id"], "name": f"photo_{ph['file_unique_id']}.jpg", "mime": "image/jpeg", "size": ph.get("file_size") or 0}
        caption, gid = msg.get("caption") or "", msg.get("media_group_id")
        if not gid:
            threading.Thread(target=self.ingest, args=(s, [item], caption), daemon=True).start()
            return
        key = (s.chat_id, gid)
        with self.lock:
            g = self.groups.setdefault(key, {"files": [], "caption": "", "timer": None})
            g["files"].append(item)
            g["caption"] = g["caption"] or caption
            if g["timer"]:
                g["timer"].cancel()
            g["timer"] = threading.Timer(1.5, self._flush_group, (s, key))
            g["timer"].start()

    def _flush_group(self, s, key):
        with self.lock:
            g = self.groups.pop(key, None)
        if g:
            self.ingest(s, g["files"], g["caption"])

    def ingest(self, s, items, caption):
        saved, images = [], []
        for it in items:
            left = self.space_left(s.user)
            if left is not None and it["size"] >= left:
                self.say_full(s)
                break
            if it["size"] > MAX_DOWNLOAD:
                s.say(f"⚠️ {it['name']} is {human(it['size'])}; Telegram only lets bots download files up to 20 MB.")
                continue
            dest = s.unique_path(it["name"])
            try:
                self.download(it["id"], dest)
            except Exception as e:  # noqa: BLE001
                s.say(f"⚠️ Could not download {it['name']}: {e}")
                continue
            size = dest.stat().st_size
            left = self.space_left(s.user)
            if left is not None and left < 0:          # Telegram did not report the true size
                dest.unlink()
                self.say_full(s)
                break
            saved.append((dest, it["mime"], size))
            self.log_and_store(s.user.uid, dest, "upload")
            if s.vision and it["mime"].startswith("image/") and size <= MAX_VISION:
                images.append((it["mime"], dest.read_bytes()))
        if not saved:
            return
        s.say(f"📎 Saved {len(saved)} file{'s' if len(saved) != 1 else ''} for this chat (deleted when you send /new).")
        listing = "\n".join(f"- {p} ({mime}, {human(size)})" for p, mime, size in saved)
        head = caption.strip() or ("The user sent the file(s) below without a message. Briefly say what each contains "
                                   "and ask what they want to do with it.")
        s.submit(f"{head}\n\n[Attached files - saved for this chat only and deleted when the user starts a new chat:\n{listing}\n"
                 f"Read them with read_file (text, code, csv, json, docx, pptx, xlsx and pdf work)."
                 f"{' Images are also attached directly.' if images else ''}]", images or None)

    # ---- commands ----
    def _command(self, s, cmd, arg):
        try:
            fn = getattr(self, "cmd_" + cmd, None)
            if not fn or cmd.startswith("_"):
                s.say(f"Unknown command /{cmd}. Type / to see the list, or /help.")
            else:
                fn(s, arg)
        except (core.GitHubError, TgError, urllib.error.URLError, PermissionError) as e:
            s.say(f"⚠️ {e}")
        except Exception as e:  # noqa: BLE001
            s.say(f"⚠️ {core.describe_error(e)}")

    def cmd_help(self, s, arg):
        extra = OWNER_COMMANDS if s.owner else OWNER_COMMANDS[:2] if self.access.is_admin(s.user.uid) else []
        lines = "\n".join(f"/{c} - {d}" for c, d in extra + COMMANDS)
        s.say("ATP AI\n\nSend a message and I'll work on it. Send a file (or photo) together with your message and I'll read it. "
              "Messages sent while I'm busy are queued. Your chats are saved and named automatically: /chats to browse them. "
              "Everything is private to you.\n\n" + lines)

    def cmd_privacy(self, s, arg):
        s.say(PRIVACY, html_mode=True)

    def cmd_cancel(self, s, arg):
        s.awaiting, s.bulk, s.upload = None, None, None
        s.say("Cancelled.")

    def cmd_new(self, s, arg):
        n = len(s.list_uploads())
        s.new_chat()
        s.say("🆕 New chat started. The previous one is saved in /chats."
              + (f" Deleted {n} uploaded file{'s' if n != 1 else ''}." if n else ""))

    def cmd_get(self, s, arg):
        if not arg:
            return s.say("Usage: /get name   (a file in your workspace or an uploaded file)")
        for base in (s.agent.cwd, s.user.uploads, s.user.work):
            p = (base / arg).resolve()
            if s.agent.inside(p) and p.is_file() and (s.owner or ".git" not in [x.lower() for x in p.parts]):
                return self.send_document(s.chat_id, p)
        s.say(f"No such file: {arg}")

    def cmd_stop(self, s, arg):
        s.stop(clear=(arg == "all"))
        s.say("■ stopping..." if s.busy else "Nothing is running.")

    def cmd_queue(self, s, arg):
        with s.cv:
            items = [i["text"].splitlines()[0][:80] for i in s.pending]
        s.say("Queue is empty." if not items else "Queued:\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(items, 1)))

    def cmd_btw(self, s, arg):
        if not arg:
            return s.say("Usage: /btw your question  (answered from the conversation; nothing is added to it)")
        s.say("💭 " + (s.agent.btw(arg) or "(no answer)"))

    def cmd_auto(self, s, arg):
        if not s.owner:
            return
        s.agent.auto = not s.agent.auto
        s.say("⚡ Auto-approve ON: I can edit files and run commands without asking." if s.agent.auto else "Auto-approve off.")

    def cmd_undo(self, s, arg):
        s.say(s.agent.undo_last())

    def cmd_autosend(self, s, arg):
        s.autosend = not s.autosend
        s.user.set("autosend", s.autosend)
        s.say("📤 I'll send you the files I create or edit when I finish (not while working inside a cloned repo - use /commit and /push there)."
              if s.autosend else "Automatic file sending is off. Use /get name to fetch a file.")

    def cmd_vision(self, s, arg):
        s.vision = not s.vision
        s.user.set("vision", s.vision)
        s.say(f"Photos are {'sent to the model' if s.vision else 'only saved as files'}.")

    def cmd_ctypes1(self, s, arg):
        s.view = 1
        s.user.set("view", 1)
        s.say("Chat view 1 (detailed): you'll see each tool step the AI takes.")

    def cmd_ctypes2(self, s, arg):
        s.view = 2
        s.user.set("view", 2)
        s.say("Chat view 2 (clean): just the conversation plus one-line info like “✚ Created bot.py”.")

    def cmd_whoami(self, s, arg):
        gh = s.user.gh_info().get("login") or "not signed in (/ghauth)"
        title = s.agent.title or ("(not named yet)" if s.agent.conv_id else "(no messages yet)")
        s.say(f"Role: {'owner' if s.owner else 'member'}\nModel: {s.agent.model}\nChat: {title}\nView: {s.view} ({'clean' if s.view == 2 else 'detailed'})\n"
              f"GitHub: {gh}\nUploads: {len(s.list_uploads())} file(s)")

    def cmd_wipe(self, s, arg):
        kb = {"inline_keyboard": [[{"text": "🗑 Yes, delete everything", "callback_data": "wipe:y"},
                                   {"text": "Cancel", "callback_data": "wipe:n"}]]}
        self.send(s.chat_id, "This permanently deletes ALL your saved chats, uploaded files, workspace, settings and GitHub login. Continue?", markup=kb)

    # ---- browsing your own chats ----
    def cmd_chats(self, s, arg):
        s.chat_query = ""
        s.chat_results = core.list_chats(s.user.chats)
        self._chat_page(s, 0)

    def cmd_search(self, s, arg):
        if not arg:
            return s.say("Usage: /search words")
        q = arg.lower()
        found = []
        for ch in core.list_chats(s.user.chats)[:300]:
            try:
                data = core.read_chat(ch["id"], s.user.chats)
            except Exception:
                continue
            if q in ch["title"].lower() or any(q in core._text_of(m.get("content")).lower()
                                                for m in data["messages"] if m["role"] in ("user", "assistant")):
                found.append(ch)
        s.chat_query, s.chat_results = arg, found
        self._chat_page(s, 0)

    def _chat_page(self, s, page, mid=None):
        per, items = 8, s.chat_results
        head = f"🔎 Chats matching “{esc(s.chat_query)}”" if s.chat_query else "💬 Your chats"
        if not items:
            text = head + "\n\nNothing here yet. Your next message starts a chat and the AI will name it."
            return self.edit(s.chat_id, mid, text, True) if mid else s.say(text, html_mode=True)
        rows = [[{"text": ("▶ " if ch["id"] == s.agent.conv_id else "") + f"{ch['title'][:34]} · {core.ago(ch['updated'])}",
                  "callback_data": f"cv:{ch['id']}"}] for ch in items[page * per:(page + 1) * per]]
        nav = []
        if page > 0:
            nav.append({"text": "◀", "callback_data": f"cl:{page - 1}"})
        if (page + 1) * per < len(items):
            nav.append({"text": "▶", "callback_data": f"cl:{page + 1}"})
        if nav:
            rows.append(nav)
        text = f"{head} ({len(items)})\nTap one to open, rename, export or delete it."
        kb = {"inline_keyboard": rows}
        if mid:
            self.edit(s.chat_id, mid, text, True, kb)
        else:
            self.send(s.chat_id, text, html_mode=True, markup=kb)

    def _chat_card(self, s, cid, mid):
        data = core.read_chat(cid, s.user.chats)
        users = [core._text_of(m["content"]) for m in data["messages"] if m["role"] == "user"]
        first = (users[0] if users else "")[:160].replace("\n", " ")
        text = (f"<b>{esc(data.get('title') or 'Untitled')}</b>\n{core.ago(data.get('updated', 0))} · {len(users)} message{'s' if len(users) != 1 else ''}"
                f" · {esc(data.get('model', ''))}\n\n“{esc(first)}”")
        kb = {"inline_keyboard": [[{"text": "▶ Open", "callback_data": f"co:{cid}"}, {"text": "✏ Rename", "callback_data": f"cr:{cid}"}],
                                  [{"text": "📤 Export", "callback_data": f"cx:{cid}"}, {"text": "🗑 Delete", "callback_data": f"cd:{cid}"}],
                                  [{"text": "◀ Back", "callback_data": "cl:0"}]]}
        self.edit(s.chat_id, mid, text, True, kb)

    def _open_chat(self, s, cid):
        if s.busy:
            return s.say("A task is running - /stop it first, then open the chat.")
        data = core.read_chat(cid, s.user.chats)
        s.agent.load_conv(data)
        if not s.agent.inside(s.agent.cwd):
            s.agent.set_workdir(s.user.work)
        s.awaiting = None
        msgs = [m for m in data["messages"] if m["role"] in ("user", "assistant") and core._text_of(m.get("content")).strip()]
        recap = ""
        for m in msgs[-2:]:
            who = "You" if m["role"] == "user" else "ATP"
            recap += f"\n\n<b>{who}:</b> {esc(core._text_of(m['content']).strip()[:500])}"
        s.say(f"✅ Opened <b>{esc(data.get('title') or 'chat')}</b>. Keep chatting where you left off." + recap, html_mode=True)

    def _apply_rename(self, s, cid, title):
        title = title.strip()[:60]
        if not CHAT_ID_RE.match(cid or "") or not (s.user.chats / f"{cid}.json").exists():
            return s.say("That chat no longer exists.")
        core.rename_chat(cid, title, s.user.chats)
        if cid == s.agent.conv_id:
            s.agent.title = title
        s.say(f"✏ Renamed to “{title}”.")

    def cmd_rename(self, s, arg):
        if not s.agent.conv_id:
            return s.say("Nothing to rename yet - send a message first.")
        if not arg:
            s.awaiting = ("rename", s.agent.conv_id)
            return s.say("Send the new title for this chat (or /cancel).")
        s.agent.save()
        self._apply_rename(s, s.agent.conv_id, arg)

    def _export(self, s, cid):
        data = core.read_chat(cid, s.user.chats)
        name = re.sub(r"[^\w\- ]", "", data.get("title") or "chat").strip().replace(" ", "-") or "chat"
        self.send_bytes(s.chat_id, f"{name}.md", core.messages_to_markdown(data).encode("utf-8"), "Exported chat")

    def cmd_export(self, s, arg):
        if not s.agent.conv_id:
            return s.say("Nothing to export yet - send a message first.")
        s.agent.save()
        self._export(s, s.agent.conv_id)

    # ---- owner tools: access only, never chats ----
    def cmd_invite(self, s, arg):
        code = self.access.new_invite()
        s.say(f"Invite code (one use, valid 24 h):\n<code>{code}</code>\n\nThey open @{self.username} and send:\n<code>/join {code}</code>", html_mode=True)

    # ---- GitHub (each user signs in with their own account) ----
    def cmd_github(self, s, arg):
        login = s.user.gh_info().get("login")
        if login:
            try:
                where = s.agent.cwd.resolve().relative_to(s.user.repos.resolve()).parts[0]
            except (ValueError, IndexError):
                where = "not inside a repository"
            text = f"🐙 GitHub\nSigned in as {login}\nWorking in: {where}"
            rows = [[btn("📚 My repos", "g:repos"), btn("➕ New repo", "g:create")],
                    [btn("📥 Clone", "g:clone"), btn("🍴 Fork", "g:fork")],
                    [btn("📄 Status", "g:status"), btn("🔍 Diff", "g:diff")],
                    [btn("✅ Commit", "g:commit"), btn("⬆️ Push", "g:push"), btn("⬇️ Pull", "g:pull")],
                    [btn("👥 Group work", "g:group")],
                    [btn("Sign out", "g:logout")]]
        else:
            text = "🐙 GitHub\nNot signed in."
            rows = [[btn("🔑 Sign in with a code", "g:auth")]]
            if s.group:        # members of a group can commit and push the shared repository without signing in
                text += f"\nWorking in the shared repository {self.group(s.group)['repo'] if self.group(s.group) else '?'}"
                rows += [[btn("📄 Status", "g:status"), btn("🔍 Diff", "g:diff")],
                         [btn("✅ Commit", "g:commit"), btn("⬆️ Push", "g:push"), btn("⬇️ Pull", "g:pull")]]
        if s.owner:
            rows.append([btn("⚙️ Set OAuth Client ID", "g:client")])
        rows.append([btn("🏠 Menu", "h:menu")])
        self.send(s.chat_id, text, markup=kb(*rows))

    def github_callback(self, s, what, mid):
        actions = {"auth": self.cmd_ghauth, "repos": self.cmd_repos, "status": self.cmd_status, "diff": self.cmd_diff,
                   "commit": self.cmd_commit, "push": self.cmd_push, "logout": self.cmd_ghlogout,
                   "pull": self.cmd_pull, "group": self.cmd_group}
        prompts = {"create": "Send the new repository name (add the word public to make it public).",
                   "clone": "Send the repository to clone as owner/name.",
                   "fork": "Send the repository to fork as owner/name.",
                   "client": "Send the Client ID of your GitHub OAuth app (with Device Flow enabled)."}
        if what in actions:
            actions[what](s, "")
        elif what in prompts and (what != "client" or s.owner):
            s.awaiting = ("gh_" + what, 0)
            s.say(prompts[what] + "\n/cancel to stop.")

    def github_input(self, s, kind, text):
        if kind == "gh_create":
            self.cmd_create(s, text)
        elif kind == "gh_clone":
            self.cmd_clone(s, text)
        elif kind == "gh_fork":
            self.cmd_fork(s, text)
        elif kind == "gh_client" and s.owner:
            core.save_cfg(github_client_id=text)
            s.say("✅ Client ID saved. Users can now sign in with 🐙 GitHub → Sign in.")

    def _gh(self, s):
        if not s.user.gh_token():
            s.say("Sign in to GitHub first: /ghauth")
            return None
        return s.user.gh_token()

    def cmd_ghauth(self, s, arg):
        if arg and s.owner:
            core.save_cfg(github_client_id=arg)   # only the owner may choose which OAuth app is used
        cid = os.environ.get("GITHUB_CLIENT_ID") or core.CFG.get("github_client_id")
        if not cid:
            return s.say(GH_HELP if s.owner else "GitHub sign-in isn't set up yet. Ask the bot owner to enable it.", html_mode=s.owner)

        def on_code(code, uri):
            s.say(f"Open {uri}\nand enter this code:\n<code>{esc(code)}</code>\n\nI'll tell you when it's approved.", html_mode=True)
        info = core.gh_device_login(cid, on_code, open_browser=False, save=False)
        s.user.set("gh", info)
        s.say(f"✅ Signed in to GitHub as {info['login']}. Saved for you only. Try /repos")

    def cmd_ghlogout(self, s, arg):
        s.user.set("gh", None)
        self.drop_groups(s.user.uid, memberships=False)      # your shared repositories stop working
        s.say("GitHub login removed.")

    def cmd_repos(self, s, arg):
        token = self._gh(s)
        if token:
            s.repos = core.gh_list_repos(token)
            self._repo_page(s, 0)

    def _repo_page(self, s, page, mid=None):
        per = 8
        rows = [[{"text": r["full_name"] + (" 🔒" if r["private"] else ""), "callback_data": f"r:{page * per + i}"}]
                for i, r in enumerate(s.repos[page * per:(page + 1) * per])]
        nav = []
        if page > 0:
            nav.append({"text": "◀", "callback_data": f"rp:{page - 1}"})
        if (page + 1) * per < len(s.repos):
            nav.append({"text": "▶", "callback_data": f"rp:{page + 1}"})
        if nav:
            rows.append(nav)
        text = "Pick a repository to work in:" if s.repos else "No repositories found."
        if mid:
            self.edit(s.chat_id, mid, text, markup={"inline_keyboard": rows})
        else:
            self.send(s.chat_id, text, markup={"inline_keyboard": rows})

    def use_repo(self, s, full, upstream=None):
        token = self._gh(s)
        if not token:
            return
        left = self.space_left(s.user)
        if left is not None:
            if not core.REPO_RE.match(full):
                return s.say("Use the form owner/name")
            size = core.gh_api("GET", f"/repos/{full}", token).get("size", 0) * 1024
            if left <= 0 or size >= left:
                s.say(f"This repository is about {human(size)}, more than your free space.")
                return self.say_full(s)
        path = core.gh_clone(full, s.user.repos, token, say=s.say, upstream=upstream, user=s.user.gh_info())
        if left is not None and self.space_left(s.user) < 0:
            shutil.rmtree(path, ignore_errors=True)     # removes only the copy on this server
            return self.say_full(s)
        s.user.set("repo_names", dict(s.user.get("repo_names") or {}, **{path.name: full}))
        s.group, s.agent.extra_roots = None, []
        s.agent.set_workdir(path, reset=True)
        s.say(f"✅ Now working in {full}. New chat started; your previous chat is saved in /chats.")

    def cmd_clone(self, s, arg):
        self.use_repo(s, arg) if arg else s.say("Usage: /clone owner/name")

    def cmd_create(self, s, arg):
        token = self._gh(s)
        if not token:
            return
        parts = arg.split()
        if not parts:
            return s.say("Usage: /create name [public]   (private by default)")
        repo = core.gh_create_repo(token, parts[0], "", private="public" not in parts[1:])
        s.say(f"✅ Created {repo['full_name']}")
        self.use_repo(s, repo["full_name"])

    def cmd_fork(self, s, arg):
        token = self._gh(s)
        if not token:
            return
        if not arg:
            return s.say("Usage: /fork owner/name")
        repo = core.gh_fork(token, arg)
        s.say(f"✅ Forked to {repo['full_name']}")
        self.use_repo(s, repo["full_name"], upstream=arg)

    # ---- inline buttons: the acting session is always the CLICKER'S ----
    def on_callback(self, cq):
        uid, data = (cq.get("from") or {}).get("id"), cq.get("data", "")
        try:
            if not self.access.is_member(uid) or self.blocked(uid):
                return
            msg = cq.get("message") or {}
            if (msg.get("chat") or {}).get("id") != uid:
                return
            s, mid = self.session(uid), msg.get("message_id")
            self.access.touch(uid)
            kind, _, rest = data.partition(":")
            menus = {"f": self.fm_callback, "a": self.panel_callback, "sp": self.support_callback,
                     "h": self.home_callback, "st": self.settings_callback, "g": self.github_callback, "gr": self.group_callback,
                     "lb": self.lib_callback, "x": self.api_callback, "mp": self.model_page_callback}
            if kind in menus:
                threading.Thread(target=self._safe, args=(s, menus[kind], s, rest, mid), daemon=True).start()
            elif kind == "p":
                token, _, ans = rest.partition(":")
                q = s.perms.get(token)
                if q:
                    q.put(ans)
            elif kind == "m" and rest.isdigit() and int(rest) < len(s.models):
                s.agent.model = s.models[int(rest)]
                s.user.set("model", s.agent.model)
                self.edit(uid, mid, f"Model: {model_label(s.agent.model)}")
            elif kind == "cl" and rest.isdigit():
                self._chat_page(s, int(rest), mid)
            elif kind in ("cv", "co", "cr", "cx", "cd", "cdy"):
                cid = rest
                if not CHAT_ID_RE.match(cid) or not (s.user.chats / f"{cid}.json").is_file():
                    return                                  # not one of THIS user's chats: silently ignored
                if kind == "cv":
                    self._chat_card(s, cid, mid)
                elif kind == "co":
                    threading.Thread(target=self._safe, args=(s, self._open_chat, s, cid), daemon=True).start()
                elif kind == "cr":
                    s.awaiting = ("rename", cid)
                    s.say("Send the new title for this chat (or /cancel).")
                elif kind == "cx":
                    threading.Thread(target=self._safe, args=(s, self._export, s, cid), daemon=True).start()
                elif kind == "cd":
                    self.edit(uid, mid, "Delete this chat permanently?", markup={"inline_keyboard": [[
                        {"text": "🗑 Yes, delete", "callback_data": f"cdy:{cid}"}, {"text": "Cancel", "callback_data": f"cv:{cid}"}]]})
                else:
                    core.delete_chat(cid, s.user.chats)
                    if cid == s.agent.conv_id:
                        s.agent.reset()
                    s.chat_results = [c for c in s.chat_results if c["id"] != cid]
                    self.edit(uid, mid, "🗑 Deleted.")
            elif kind == "wipe":
                if rest == "y":
                    s.stop(clear=True)
                    s.wait_idle()
                    self.drop_groups(uid)
                    s.group, s.agent.extra_roots = None, []
                    s.user.wipe()
                    s.agent.reset()
                    s.agent.set_workdir(s.user.work)
                    s.agent.model = core.SET.model
                    self.edit(uid, mid, "🗑 Everything of yours was deleted.")
                else:
                    self.edit(uid, mid, "Cancelled.")
            elif kind == "rp" and rest.isdigit():
                self._repo_page(s, int(rest), mid)
            elif kind == "r" and rest.isdigit() and int(rest) < len(s.repos):
                full = s.repos[int(rest)]["full_name"]
                self.edit(uid, mid, f"Opening {full}...")
                threading.Thread(target=self._safe, args=(s, self.use_repo, s, full), daemon=True).start()
        finally:
            try:
                self.api("answerCallbackQuery", callback_query_id=cq["id"])
            except Exception:
                pass

    def _safe(self, s, fn, *args):
        try:
            fn(*args)
        except Exception as e:  # noqa: BLE001
            s.say(f"⚠️ {e}")


# ───────────────────────── first-run setup ─────────────────────────
PY_REQS = [("pypdf", "pypdf", "reading PDF files")]
IS_TERMUX = "com.termux" in os.environ.get("PREFIX", "")


def ask(prompt, secret=False):
    text = f"{prompt}: "
    return (getpass.getpass(text) if secret else input(text)).strip()


def pip_install(pkg):
    cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--upgrade",
           "--retries", "1", "--timeout", "10", "--target", str(PYLIBS), pkg]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode and "No module named pip" in (r.stderr or ""):
        subprocess.run([sys.executable, "-m", "ensurepip", "--user"], capture_output=True)
        r = subprocess.run(cmd, capture_output=True, text=True)
    err = (r.stderr or r.stdout or "").strip().splitlines()
    return r.returncode == 0, (err[-1] if err else "")


def system_install_cmd(pkg):
    if IS_TERMUX and shutil.which("pkg"):
        return ["pkg", "install", "-y", pkg]
    if os.name == "nt":
        return ["winget", "install", "--id", "Git.Git", "-e", "--source", "winget"] if shutil.which("winget") and pkg == "git" else None
    if sys.platform == "darwin":
        return ["brew", "install", pkg] if shutil.which("brew") else None
    sudo = [] if (hasattr(os, "geteuid") and os.geteuid() == 0) or not shutil.which("sudo") else ["sudo"]
    for tool, args in (("apt-get", ["install", "-y"]), ("dnf", ["install", "-y"]), ("pacman", ["-S", "--noconfirm"]),
                       ("zypper", ["install", "-y"]), ("apk", ["add"])):
        if shutil.which(tool):
            return sudo + [tool] + args + [pkg]
    return None


def ensure_requirements(can_prompt, force=False):
    if os.environ.get("ATP_SKIP_SETUP"):
        return
    if str(PYLIBS) not in sys.path:
        sys.path.insert(0, str(PYLIBS))
    recently_failed = time.time() - core.CFG.get("deps_try", 0) < 86400
    missing = [r for r in PY_REQS if importlib.util.find_spec(r[0]) is None]
    if missing and (force or not recently_failed):
        print("First-run setup: installing " + ", ".join(m[1] for m in missing) + " ...")
        PYLIBS.mkdir(parents=True, exist_ok=True)
        failed = False
        for _mod, pkg, why in missing:
            ok, err = pip_install(pkg)
            importlib.invalidate_caches()
            print(f"  ✔ {pkg} ({why})" if ok else f"  ✖ {pkg} could not be installed ({err[:90]}). {why.capitalize()} will be limited.")
            failed |= not ok
        if failed:
            core.save_cfg(deps_try=time.time())
    if not shutil.which("git") and (force or not core.CFG.get("git_declined")):
        cmd = system_install_cmd("git")
        if not cmd:
            print("git is not installed - GitHub features need it: https://git-scm.com/downloads")
        elif not can_prompt:
            print(f"git is not installed. Install it with: {' '.join(cmd)}")
        elif ask(f"git is not installed (needed for the GitHub commands). Install it with `{' '.join(cmd)}`? [Y/n]").lower() != "n":
            subprocess.run(cmd)
        else:
            core.save_cfg(git_declined=True)


def changed_in_file(value, seen):
    """True when a configuration-area value is filled in and differs from the one applied last time,
    so that changes made later from inside the bot are not undone by every restart."""
    mark = hashlib.sha256(value.encode()).hexdigest() if value else ""
    return (mark, bool(mark) and mark != seen)


def apply_api_config():
    """API URL / key / model and GitHub client id from the configuration area."""
    for name, value, key in (("base_url", API_BASE_URL.strip().rstrip("/"), "base_url"), ("api_key", API_KEY.strip(), "api_key"),
                             ("model", API_MODEL.strip(), "model"), (None, GITHUB_CLIENT_ID.strip(), "github_client_id")):
        mark, changed = changed_in_file(value, core.CFG.get("file_" + key))
        if changed:
            core.save_cfg(**{key: value, "file_" + key: mark})
            if name:
                setattr(core.SET, name, value)


def apply_channel_config(access):
    for key, value in (("storage_channel", str(STORAGE_CHANNEL_ID).strip()), ("backup_channel", str(BACKUP_CHANNEL_ID).strip())):
        if value and not value.lstrip("-").isdigit():
            sys.exit(f"Configuration: {key.upper()}_ID must be a number like -1001234567890, not {value!r}.")
        mark, changed = changed_in_file(value, access.setting("file_" + key))
        if changed:
            access.set_setting(key, value)
            access.set_setting("file_" + key, mark)


def setup_api(tty):
    """API key + model for the bot (shared by all users)."""
    for _ in range(3):
        if not core.SET.api_key:
            if not tty:
                sys.exit("No API key. Set MASB_API_KEY, or run in a terminal to be asked for it.")
            core.SET.api_key = ask("API key (input hidden)", secret=True)
            if not core.SET.api_key:
                continue
            core._new_key = True
        try:
            models = core.list_models()
            break
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                print(f"The API rejected that key (HTTP {e.code}).")
                core.SET.api_key = ""
                continue
            print(f"Could not fetch the model list ({core.http_error_text(e)}).")
            models = []
            break
        except Exception as e:  # noqa: BLE001
            print(f"Could not fetch the model list: {core.describe_error(e)}")
            models = []
            break
    else:
        sys.exit("Too many invalid keys.")
    if not core.SET.model:
        if tty and models:
            for i, m in enumerate(models, 1):
                print(f"  {i:>2}. {m}")
            pick = ask("Model for the bot (number or name)")
            core.SET.model = models[int(pick) - 1] if pick.isdigit() and 1 <= int(pick) <= len(models) else (pick or models[0])
        else:
            core.SET.model = models[0] if models else ""
    if not core.SET.model:
        sys.exit("No model. Set MASB_MODEL.")


def main():
    ap = argparse.ArgumentParser(description="ATP AI - private multi-user Telegram coding assistant")
    ap.add_argument("--token", help="Telegram bot token (or TELEGRAM_BOT_TOKEN)")
    ap.add_argument("--open", action="store_true", help="let anyone who messages the bot in (guests: no shell, own folder only)")
    ap.add_argument("--setup", action="store_true", help="(re)install the requirements and exit")
    args = ap.parse_args()
    tty = sys.stdin.isatty()
    core.log = print
    ensure_requirements(tty, force=args.setup)
    if args.setup:
        return print("Setup done.")
    owner_id = str(OWNER_ID).strip()
    if owner_id:
        if not owner_id.isdigit():
            sys.exit("Configuration: OWNER_ID must be your numeric Telegram ID.")
        os.environ["OWNER_ID"] = owner_id
    apply_api_config()
    try:
        setup_api(tty)
        token = args.token or BOT_TOKEN.strip() or os.environ.get("TELEGRAM_BOT_TOKEN") or core.CFG.get("telegram_token")
        asked = False
        if not token:
            if not tty:
                sys.exit("No bot token. Set TELEGRAM_BOT_TOKEN (create a bot with @BotFather).")
            token, asked = ask("Telegram bot token from @BotFather (hidden)", secret=True), True
        if getattr(core, "_new_key", False) and tty and ask("Save API key and model for next time? [y/N]").lower() == "y":
            core.save_cfg(api_key=core.SET.api_key, base_url=core.SET.base_url, model=core.SET.model)
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nCancelled.")
    bot = Bot(token, open_mode=args.open or os.environ.get("ATP_OPEN") == "1")
    try:
        me = bot.api("getMe")
    except Exception as e:  # noqa: BLE001
        sys.exit(f"Telegram rejected the bot token: {e}")
    if asked and ask("Save the bot token for next time? [y/N]").lower() == "y":
        core.save_cfg(telegram_token=token)
    bot.username = me.get("username", "")
    try:
        bot.api("deleteWebhook")
        bot.api("setMyCommands", commands=[{"command": c, "description": d[:250]} for c, d in COMMANDS])
    except Exception as e:  # noqa: BLE001
        print(f"(could not register the command list: {e})")
    apply_channel_config(bot.access)
    for label, channel in (("Storage", bot.access.storage_channel), ("Backup", bot.access.backup_channel)):
        if channel:
            try:
                bot.api("getChat", chat_id=channel)
            except Exception as e:  # noqa: BLE001
                print(f"WARNING: {label} channel {channel} is not reachable ({e}). Add the bot to it as an admin.")
    bot.restore_pinned_db()
    if bot.access.owner is not None and not bot.access.user(bot.access.owner):
        bot.access.add(bot.access.owner, "owner")
    if bot.access.owner is None:
        bot.pair_code = f"{secrets.randbelow(10 ** 6):06d}"
        print(f"\nNo owner yet. In Telegram open @{bot.username} and send:\n\n    /pair {bot.pair_code}\n")
    else:
        bot.set_owner_commands()
    print(f"ATP AI bot @{bot.username} is running - model {core.SET.model}. Data: {BOT_HOME}"
          f"{' - OPEN MODE: anyone can join' if bot.open_mode else ' - invite-only'}. Ctrl+C to stop.")
    threading.Thread(target=bot.janitor, daemon=True).start()

    def periodic_backup():
        hours = float(os.environ.get("ATP_BACKUP_HOURS", "24") or 24)
        while hours > 0:
            time.sleep(hours * 3600)
            try:
                bot.backup_db()
            except Exception as e:  # noqa: BLE001
                print(f"[backup] {e}")
    threading.Thread(target=periodic_backup, daemon=True).start()

    try:
        bot.poll()
    except KeyboardInterrupt:
        print("\nBye.")


if __name__ == "__main__":
    main()
