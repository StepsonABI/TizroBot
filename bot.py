#!/usr/bin/env python3
import html
"""NexusShop — Telegram VPN sales bot (long polling) for a Sanaei / 3x-ui panel.

Stdlib only. Secrets come from environment variables, never from chat:
  BOT_TOKEN,
  PANEL_URL, PANEL_USERNAME, PANEL_PASSWORD  (or PANEL_API_TOKEN),
  PANEL_INBOUND_ID, CONFIG_HOST, SUB_BASE_URL,
  CARD_NUMBER, CARD_HOLDER, SUPPORT_USERNAME, SHOP_NAME
Plans are read from plans.json next to this file (see plans.example.json).
"""
import base64
import http.cookiejar
import json, pathlib
import os
import re
import secrets
import sqlite3
import fcntl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
import io
sys.path.insert(0, str(Path(__file__).parent / 'vendor'))

BASE = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("BOT_DB", BASE / "bot.db"))
GB = 1024 ** 3


def env(name, default=""):
    return os.environ.get(name, default).strip()


BOT_TOKEN = env("BOT_TOKEN")
# Admins: numeric IDs from ADMIN_ID/ADMIN_IDS and/or usernames from
# ADMIN_USERNAME/ADMIN_USERNAMES (claimed on first message, persisted).
def _parse_ids(raw):
    out=set()
    for part in re.split(r"[ ,;]+", raw or ""):
        try:
            if part: out.add(int(part))
        except ValueError: pass
    return out
def _parse_usernames(raw):
    return {p.strip().lstrip("@").lower() for p in re.split(r"[ ,;]+", raw or "") if p.strip()}
ADMIN_USERNAMES = _parse_usernames(env("ADMIN_USERNAME") + " " + env("ADMIN_USERNAMES"))
ADMINS_FILE = Path(os.environ.get("ADMINS_FILE", BASE / "admins.json"))
def _load_admin_ids():
    ids=_parse_ids(env("ADMIN_ID") + " " + env("ADMIN_IDS"))
    try:
        data=json.loads(ADMINS_FILE.read_text(encoding="utf-8"))
        for v in data if isinstance(data,list) else []:
            try: ids.add(int(v))
            except Exception: pass
    except Exception: pass
    return ids
ADMIN_IDS = _load_admin_ids()
ADMIN_ID = next(iter(sorted(ADMIN_IDS)), 0)
def register_admin(user):
    global ADMIN_ID
    if not isinstance(user,dict): return
    uid=user.get("id"); uname=(user.get("username") or "").lower()
    if uid and uname in ADMIN_USERNAMES:
        if not ADMIN_ID: ADMIN_ID=uid
        if uid not in ADMIN_IDS:
            ADMIN_IDS.add(uid)
            try:
                ADMINS_FILE.parent.mkdir(parents=True,exist_ok=True)
                tmp=ADMINS_FILE.with_name(f"admins.json.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(sorted(ADMIN_IDS)),encoding="utf-8")
                tmp.replace(ADMINS_FILE)
            except Exception: pass
def is_admin(user_id):
    return user_id in ADMIN_IDS
def notify_admin(text, rows=None):
    if ADMIN_ID:
        send(ADMIN_ID, text, rows)
SHOP_NAME = env("SHOP_NAME", "NexusShop")
CARD_NUMBER = env("CARD_NUMBER")
CARD_HOLDER = env("CARD_HOLDER")
SUPPORT_USERNAME = env("SUPPORT_USERNAME").lstrip("@")
def _env_float(name, default):
    try:
        value = float(env(name, str(default)))
    except ValueError:
        return default
    return value if value == value and abs(value) != float("inf") else default


def _env_int(name, default):
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


TRIAL_GB = _env_float("TRIAL_GB", 0.5)
TRIAL_DAYS = _env_int("TRIAL_DAYS", 1)
# Command menu shown beside the message box (exact labels requested).
BOT_COMMANDS = [
    {"command": "start", "description": "شروع"},
    {"command": "buy", "description": "خرید اشتراک 🔐"},
    {"command": "services", "description": "سرویس های من 🛍"},
    {"command": "free", "description": "اکانت تست 🔑"},
    {"command": "wallet", "description": "کیف پول + شارژ 🏦"},
    {"command": "help", "description": "آموزش 📚"},
    {"command": "support", "description": "پشتیبانی ☎️"},
]
# Slash commands route to the same existing flows as the menu buttons.
SLASH_COMMAND_ROUTES = {
    "/buy": "buy",
    "/services": "my",
    "/free": "trial",
    "/wallet": "wallet",
    "/help": "tutorial",
    "/support": "support",
}


def load_plans():
    # A corrupt plans.json must not crash the bot at import time: the
    # admin can still fix plans from inside the bot / web panel.
    path = BASE / "plans.json"
    if not path.exists():
        path = BASE / "plans.example.json"
    try:
        plans = json.loads(path.read_text(encoding="utf-8"))
        out = {}
        for plan in plans:
            if not isinstance(plan, dict) or plan.get("id") is None:
                continue
            try:
                float(plan["gb"]); int(plan["days"]); int(plan["price"])
                str(plan["title"])
            except (KeyError, TypeError, ValueError):
                continue
            out[str(plan["id"])] = plan
        return out
    except Exception:
        return {}


PLANS = load_plans()


# ---------------------------------------------------------------- database
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS users(
            telegram_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
            trial_used INTEGER DEFAULT 0, created_at INTEGER);
        CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER,
            plan_id TEXT, amount INTEGER, status TEXT,
            receipt_file_id TEXT, config_link TEXT, sub_link TEXT,
            client_email TEXT, created_at INTEGER, updated_at INTEGER);
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS plans(
            id TEXT PRIMARY KEY, title TEXT, gb REAL, days INTEGER, price INTEGER);
        CREATE TABLE IF NOT EXISTS admin_state(
            telegram_id INTEGER PRIMARY KEY, action TEXT);
        CREATE TABLE IF NOT EXISTS discounts(
            code TEXT PRIMARY KEY, percent INTEGER, max_uses INTEGER DEFAULT 0,
            used INTEGER DEFAULT 0, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS gift_codes(
            code TEXT PRIMARY KEY, amount INTEGER, max_uses INTEGER DEFAULT 1,
            used INTEGER DEFAULT 0, active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS manual_stock(
            id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT, config TEXT,
            used INTEGER DEFAULT 0, order_id INTEGER);
        CREATE TABLE IF NOT EXISTS menu_state(
            telegram_id INTEGER PRIMARY KEY, options TEXT, updated_at INTEGER);
        CREATE TABLE IF NOT EXISTS panels(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, url TEXT,
            username TEXT, password TEXT, inbound_id INTEGER,
            extra_inbounds TEXT DEFAULT '', config_host TEXT DEFAULT '',
            sub_base TEXT DEFAULT '', active INTEGER DEFAULT 1);
        CREATE TABLE IF NOT EXISTS tickets(
            id INTEGER PRIMARY KEY AUTOINCREMENT, telegram_id INTEGER,
            text TEXT, status TEXT DEFAULT 'open', created_at INTEGER);
        """
    )
    for table, column, decl in [
        ("users", "balance", "INTEGER DEFAULT 0"),
        ("users", "banned", "INTEGER DEFAULT 0"),
        ("users", "referred_by", "INTEGER"),
        ("orders", "kind", "TEXT DEFAULT 'purchase'"),
        ("orders", "discount_code", "TEXT"),
        ("orders", "expires_at", "INTEGER"),
        ("orders", "warned", "INTEGER DEFAULT 0"),
        ("orders", "warned_vol", "INTEGER DEFAULT 0"),
        ("users", "phone", "TEXT DEFAULT ''"),
        ("plans", "inbound_id", "INTEGER"),
        ("plans", "category", "TEXT DEFAULT 'عمومی'"),
        ("users", "is_reseller", "INTEGER DEFAULT 0"),
        ("users", "referral_earned", "INTEGER DEFAULT 0"),
        ("users", "points", "INTEGER DEFAULT 0"),
        ("users", "last_wheel", "TEXT DEFAULT ''"),
        ("users", "phone", "TEXT"),
        ("orders", "quantity", "INTEGER DEFAULT 1"),
        ("orders", "renew_of", "INTEGER"),
        ("orders", "service_name", "TEXT"),
        ("orders", "daily_limit", "REAL DEFAULT 0"),
        ("orders", "suspended", "INTEGER DEFAULT 0"),
        ("orders", "gift_to", "INTEGER"),
        ("plans", "panel_id", "INTEGER DEFAULT 0"),
        ("orders", "panel_id", "INTEGER DEFAULT 0"),
        ("users", "lang", "TEXT DEFAULT ''"),
        ("orders", "payment_authority", "TEXT"),
        ("orders", "payment_ref", "TEXT"),
        ("orders", "referral_credited", "INTEGER DEFAULT 0"),
        ("orders", "points_credited", "INTEGER DEFAULT 0"),
        ("discounts", "owner_id", "INTEGER"),
    ]:
        cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    # Indexes after the column migrations above: idx_orders_status_expires
    # references expires_at, which older databases gain only there.
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_orders_user_status
            ON orders(telegram_id, status);
        CREATE INDEX IF NOT EXISTS idx_orders_status_expires
            ON orders(status, expires_at);
        CREATE INDEX IF NOT EXISTS idx_users_referred_by
            ON users(referred_by);
        CREATE INDEX IF NOT EXISTS idx_manual_stock_plan_used
            ON manual_stock(plan_id, used);
        CREATE INDEX IF NOT EXISTS idx_tickets_user_created
            ON tickets(telegram_id, created_at);
        """
    )
    # Migrate the legacy single-panel settings into the panels table once.
    try:
        if conn.execute("SELECT COUNT(*) FROM panels").fetchone()[0]:
            set_setting(conn, "panels_migrated", "1")
        elif not get_setting(conn, "panels_migrated"):
            url = get_setting(conn, "panel_url")
            if url:
                try:
                    inbound = int(get_setting(conn, "panel_inbound_id") or 0)
                except ValueError:
                    inbound = 0
                conn.execute(
                    "INSERT INTO panels(name,url,username,password,inbound_id,"
                    "extra_inbounds,config_host,sub_base,active) VALUES(?,?,?,?,?,?,?,?,1)",
                    ("پنل اصلی", url, get_setting(conn, "panel_username"),
                     get_setting(conn, "panel_password"), inbound,
                     get_setting(conn, "extra_inbound_ids"),
                     get_setting(conn, "config_host"),
                     get_setting(conn, "sub_base_url")))
                set_setting(conn, "panels_migrated", "1")
    except Exception:
        pass
    conn.commit()
    return conn


def get_state(conn, key, default=None):
    row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_state(conn, key, value):
    conn.execute(
        "INSERT INTO state(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )
    conn.commit()


def _state_int(conn, key, default=0):
    """State value as int; a corrupt/legacy value must never crash the
    polling loop (it would block every update forever)."""
    try:
        return int(get_state(conn, key, str(default)) or default)
    except (TypeError, ValueError):
        return default


_DIGIT_MAP = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _ascii_digits(text):
    """Persian/Arabic digits -> ASCII (card numbers, phone numbers)."""
    return str(text or "").translate(_DIGIT_MAP)


SETTING_DEFAULTS = {
    "shop_name": SHOP_NAME,
    "card_number": CARD_NUMBER,
    "card_holder": CARD_HOLDER,
    "support_username": SUPPORT_USERNAME,
    "channel_username": env("CHANNEL_USERNAME").lstrip("@"),
    "panel_url": env("PANEL_URL"),
    "panel_username": env("PANEL_USERNAME"),
    "panel_password": env("PANEL_PASSWORD"),
    "panel_api_token": env("PANEL_API_TOKEN"),
    "panel_inbound_id": env("PANEL_INBOUND_ID"),
    "extra_inbound_ids": "",
    "limit_ip": "0",
    "report_chat_id": "",
    "config_host": env("CONFIG_HOST"),
    "sub_base_url": env("SUB_BASE_URL"),
    "trial_gb": str(TRIAL_GB),
    "trial_days": str(TRIAL_DAYS),
    "referral_percent": env("REFERRAL_PERCENT", "10"),
    "bot_username": env("BOT_USERNAME"),
    "reseller_percent": env("RESELLER_PERCENT", "20"),
    "crypto_wallet": env("CRYPTO_WALLET", ""),
    "crypto_network": env("CRYPTO_NETWORK", "USDT (TRC20)"),
    "maintenance": "0", "trial_enabled": "1", "wallet_enabled": "1",
    "referral_enabled": "1", "support_enabled": "1",
    "welcome_text": "", "rules_text": "", "min_charge": "10000", "price_per_gb": "5000", "stars_rate": "4427",
    "zarinpal_merchant_id": env("ZARINPAL_MERCHANT_ID"),
    "zarinpal_enabled": "1",
    "public_base_url": env("PUBLIC_BASE_URL").rstrip("/"),
    "miniapp_enabled": "1",
    "renewal_reminders_enabled": "1",
    "default_language": (env("DEFAULT_LANGUAGE", "fa") or "fa").lower(),
}


def get_setting(conn, key):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    if row is not None:
        # An explicit row wins even when empty: admin "حذف" must clear a
        # value that originally came from the environment, not revive it.
        return row["value"] or ""
    return SETTING_DEFAULTS.get(key, "")


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()


def setting_on(conn, key):
    return get_setting(conn, key) not in ("0", "", "false", "False")



# Sliding-window rate limits, keyed by (bucket, user). In-memory is
# enough: one polling process (bot.lock) handles every update.
_RATE_HITS = {}


def rate_limited(user_id, bucket, limit, window):
    """True when this hit exceeds limit/window (and is not recorded)."""
    if not user_id or limit <= 0:
        return False
    now = time.monotonic()
    key = (bucket, user_id)
    hits = [t for t in _RATE_HITS.get(key, []) if now - t < window]
    if len(hits) >= limit:
        _RATE_HITS[key] = hits
        return True
    hits.append(now)
    _RATE_HITS[key] = hits
    if len(_RATE_HITS) > 10000:  # bound memory under user-id churn
        for stale in [k for k, v in _RATE_HITS.items()
                      if not v or now - v[-1] >= window]:
            del _RATE_HITS[stale]
    return False


def too_many_open_orders(conn, user_id, limit=20):
    row = conn.execute(
        "SELECT COUNT(*) c FROM orders WHERE telegram_id=? AND status IN "
        "('checkout','awaiting_receipt')", (user_id,)).fetchone()
    return bool(row and row["c"] >= limit)


# ---------------------------------------------------------------- i18n / web
STRINGS = {
    "fa": {
        "admin": "⚙️ تنظیمات مدیریت", "buy": "💳 خرید سرویس جدید",
        "my": "💎 سرویس‌های من", "trial": "🪄 تست رایگان",
        "wallet": "👝 کیف‌پول", "gift": "🎁 ثبت کد هدیه",
        "wheel": "🎡 گردونه شانس", "referral": "🤑 کسب درآمد",
        "support": "💬 پشتیبانی", "tutorial": "📘 مرکز آموزش",
        "lang_toggle": "🌐 English", "miniapp": "📱 مینی‌اپ فروشگاه",
        "back": "⬅️ بازگشت", "home": "🏠 منوی اصلی", "cancel": "❌ لغو",
        "choose_plan": "پلن موردنظر را انتخاب کنید:",
        "plan_unavailable": "این پلن دیگر موجود نیست.",
    },
    "en": {
        "admin": "⚙️ Admin settings", "buy": "💳 Buy a new service",
        "my": "💎 My services", "trial": "🪄 Free trial",
        "wallet": "👝 Wallet", "gift": "🎁 Redeem gift code",
        "wheel": "🎡 Wheel of luck", "referral": "🤑 Earn money",
        "support": "💬 Support", "tutorial": "📘 Tutorial center",
        "lang_toggle": "🌐 فارسی", "miniapp": "📱 Store Mini App",
        "back": "⬅️ Back", "home": "🏠 Main menu", "cancel": "❌ Cancel",
        "choose_plan": "Choose a plan:",
        "plan_unavailable": "This plan is no longer available.",
    },
}


def _norm_lang(value):
    return "en" if str(value or "").strip().lower().startswith("en") else "fa"


def user_lang(conn, user_id=None):
    """users.lang if set, otherwise the default_language setting."""
    if conn is not None and user_id:
        try:
            row = conn.execute("SELECT lang FROM users WHERE telegram_id=?",
                               (user_id,)).fetchone()
            if row is not None and row["lang"]:
                return _norm_lang(row["lang"])
        except Exception:
            pass
    if conn is not None:
        return _norm_lang(get_setting(conn, "default_language") or "fa")
    return _norm_lang(SETTING_DEFAULTS.get("default_language") or "fa")


def tr(conn, user_id, key):
    return STRINGS[user_lang(conn, user_id)][key]


def public_base_url(conn):
    return (get_setting(conn, "public_base_url") or "").strip().rstrip("/")


def miniapp_url(conn):
    base = public_base_url(conn)
    if setting_on(conn, "miniapp_enabled") and base.startswith("https://"):
        return base + "/app"
    return ""


def zarinpal_configured(conn):
    return bool(setting_on(conn, "zarinpal_enabled")
                and get_setting(conn, "zarinpal_merchant_id").strip()
                and public_base_url(conn).startswith("https://"))


def zarinpal_request(conn, order):
    """Ask Zarinpal for a payment authority. Returns (authority, error)."""
    merchant = get_setting(conn, "zarinpal_merchant_id").strip()
    base = public_base_url(conn)
    try:
        amount = int(order["amount"] or 0)
    except (TypeError, ValueError):
        amount = 0
    if not zarinpal_configured(conn):
        return None, "zarinpal is not configured"
    if amount <= 0 or amount > 10**12:
        return None, "amount must be positive"
    try:
        status = order["status"]
    except Exception:
        status = None
    if status not in (None, "checkout", "awaiting_receipt"):
        return None, "order is not payable"
    shop = get_setting(conn, "shop_name") or SHOP_NAME
    payload = {
        "merchant_id": merchant,
        "amount": amount,
        "currency": "IRT",
        "callback_url": base + "/zarinpal/callback",
        "description": f"سفارش #{order['id']} - {shop}",
        "metadata": {"order_id": order["id"]},
    }
    req = urllib.request.Request(
        "https://payment.zarinpal.com/pg/v4/payment/request.json",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            out = json.loads(resp.read().decode())
    except Exception as exc:
        return None, str(exc) or "zarinpal request failed"
    data = out.get("data") or {}
    if data.get("code") == 100 and data.get("authority"):
        authority = str(data["authority"])
        conn.execute("UPDATE orders SET payment_authority=?, updated_at=? "
                     "WHERE id=?", (authority, int(time.time()), order["id"]))
        conn.commit()
        return authority, None
    errors = out.get("errors") or {}
    if isinstance(errors, dict):
        message = errors.get("message") or data.get("message") or ""
    else:
        message = str(errors)
    return None, message or f"zarinpal error: {data.get('code')}"


def get_plans(conn):
    rows = conn.execute("SELECT * FROM plans ORDER BY price").fetchall()
    if not rows and not get_setting(conn, "plans_seeded"):
        for pid, plan in PLANS.items():
            conn.execute(
                "INSERT OR IGNORE INTO plans(id,title,gb,days,price) VALUES(?,?,?,?,?)",
                (pid, plan["title"], plan["gb"], plan["days"], plan["price"]),
            )
        set_setting(conn, "plans_seeded", "1")
        conn.commit()
        rows = conn.execute("SELECT * FROM plans ORDER BY price").fetchall()
    return {
        r["id"]: {"id": r["id"], "title": r["title"], "gb": r["gb"],
                  "days": r["days"], "price": r["price"],
                  "inbound_id": r["inbound_id"], "category": r["category"] or "عمومی",
                  "panel_id": (r["panel_id"] or 0) if "panel_id" in r.keys() else 0}
        for r in rows
    }


def parse_plan_input(text):
    """'عنوان | حجم گیگ | روز | قیمت تومان' -> dict"""
    parts = [x.strip() for x in text.replace("،", "|").split("|")]
    if len(parts) not in (4, 5, 6, 7):
        raise ValueError("format")
    title, gb, days, price = parts[:4]
    inbound_id = int(parts[4]) if len(parts) >= 5 and parts[4] else None
    category = parts[5] if len(parts) >= 6 and parts[5] else None
    panel_id = int(parts[6]) if len(parts) == 7 and parts[6] else None
    gb = float(gb)
    days = int(days)
    price = int(price.replace(",", "").replace("٬", ""))
    import math as _math
    if (not title or len(title) > 80
            or (category and len(category) > 40)
            or not _math.isfinite(gb) or gb <= 0 or gb > 100000
            or days <= 0 or days > 36500 or price < 0 or price > 10**12
            or (inbound_id is not None and inbound_id <= 0)
            or (panel_id is not None and panel_id < 0)):
        raise ValueError("values")
    return {"title": title, "gb": gb, "days": days, "price": price, "inbound_id": inbound_id, "category": category, "panel_id": panel_id}


# ---------------------------------------------------------------- telegram
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def tg(method, **params):
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")
    data = json.dumps(params).encode()
    headers = {"Content-Type": "application/json"}
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    opener = urllib.request.build_opener(_NoRedirect())
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with opener.open(req, timeout=70) as resp:
            out = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            out = json.loads(body)
        except json.JSONDecodeError:
            out = {"ok": False, "error_code": exc.code, "description": body}
    if not out.get("ok"):
        raise RuntimeError(f"Telegram {method} failed: {out}")
    return out["result"]


def keyboard(rows):
    return {"inline_keyboard": rows}


def btn(text, data, style=None):
    if style is None and data:
        key = data.split(":", 1)[0]
        if key == "adm" and any(x in data for x in ("del", "sub", "ban")):
            style = "danger"
        elif key in ("cancel_order", "gift_cancel", "delete_service", "reject", "ban"):
            style = "danger"
        elif key in ("buy", "pay_card", "pay_wallet", "pay_stars", "pay_zarinpal", "approve",
                     "renew", "renewplan", "trial", "wallet_card",
                     "wallet_stars", "reseller_on", "topup", "topupgb", "pay_crypto", "qty",
                     "wallet_charge", "reseller_request"):
            style = "success"
        elif key in ("my", "wallet", "support", "tutorial", "referral",
                     "gift_redeem", "admin", "wheel", "service", "usage", "plan",
                     "category", "discount", "config_name", "home", "adm", "gift_service",
                     "gift_to", "rename", "suspend", "reset_config", "points_convert", "server_status",
                     "ticket_reply", "referral_banner",
                     "wallet_crypto", "crypto", "paycrypto", "faq", "tutorial_list",
                     "lang_toggle"):
            style = "primary"
    item = {"text": text, "callback_data": data}
    if style:
        item["style"] = style
    return item


def _remember_menu(chat_id, rows):
    """Keep label->callback mapping so typed labels / old reply keyboards
    from before the glass-button switch still navigate correctly."""
    mapping = {}
    for row in rows or []:
        for item in row:
            label = item["text"]
            cb = item.get("callback_data") or ""
            if label in mapping and mapping[label] != cb:
                suffix = cb.rsplit(":", 1)[-1] if ":" in cb else str(len(mapping) + 1)
                label = f"{label} #{suffix}"
                while label in mapping and mapping[label] != cb:
                    label += "\u200c"
            if item.get("callback_data"):
                mapping[label] = item["callback_data"]
            elif item.get("url"):
                mapping[label] = "url:" + item["url"]
    if not mapping or not (isinstance(chat_id, int) and chat_id > 0):
        return
    try:
        # Lightweight connect: db() re-runs the whole schema migration,
        # and this runs on every message with buttons.
        conn = sqlite3.connect(DB_PATH, timeout=5)
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "INSERT INTO menu_state(telegram_id,options,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET options=excluded.options, "
            "updated_at=excluded.updated_at",
            (chat_id, json.dumps(mapping), int(time.time())))
        conn.commit()
        conn.close()
    except Exception:
        pass


def send(chat_id, text, rows=None, parse_mode=None):
    """Glass (inline) buttons under the message; no reply keyboard."""
    params = {"chat_id": chat_id, "text": text}
    if parse_mode:
        params["parse_mode"] = parse_mode
    if rows:
        _remember_menu(chat_id, rows)
        params["reply_markup"] = keyboard(rows)
    return tg("sendMessage", **params)


def send_long(chat_id, text, rows=None, parse_mode=None):
    """Send text that may exceed Telegram's 4096-char limit, split on
    line boundaries (bulk orders: up to 20 config links in one go)."""
    text = str(text)
    if len(text) <= 4096:
        return send(chat_id, text, rows, parse_mode=parse_mode)
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > 4000:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:4000])
            line = line[4000:]
        if len(current) + len(line) + 1 > 4000:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    result = None
    for index, chunk in enumerate(chunks):
        result = send(chat_id, chunk,
                      rows if index == len(chunks) - 1 else None,
                      parse_mode=parse_mode)
    return result


def send_inline(chat_id, text, rows, thread_id=None):
    """Glass buttons under the message (same as send)."""
    if rows and isinstance(chat_id, int) and chat_id > 0:
        _remember_menu(chat_id, rows)
    params = {"chat_id": chat_id, "text": text, "reply_markup": keyboard(rows)}
    if thread_id:
        params["message_thread_id"] = int(thread_id)
    return tg("sendMessage", **params)


def send_document(chat_id, path, caption="", thread_id=None):
    boundary = "----muse" + secrets.token_hex(8)
    data = Path(path).read_bytes()
    body = b""
    fields = [("chat_id", str(chat_id)), ("caption", caption)]
    if thread_id:
        fields.append(("message_thread_id", str(thread_id)))
    for name, value in fields:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="{name}"\r\n\r\n{value}\r\n').encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; "
             f'name="document"; filename="{Path(path).name}"\r\n'
             "Content-Type: application/octet-stream\r\n\r\n").encode()
    body += data + f"\r\n--{boundary}--\r\n".encode()
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument"
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        result = json.loads(response.read().decode())
    if not result.get("ok"):
        raise RuntimeError(result.get("description") or "sendDocument failed")
    return result["result"]


def send_photo_bytes(chat_id, data, caption="", rows=None, parse_mode=None):
    boundary = "----muse" + secrets.token_hex(8)
    body = b""
    fields = [("chat_id", str(chat_id)), ("caption", caption)]
    if parse_mode:
        fields.append(("parse_mode", parse_mode))
    if rows:
        _remember_menu(chat_id, rows)
        fields.append(("reply_markup", json.dumps(keyboard(rows))))
    for name, value in fields:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="{name}"\r\n\r\n{value}\r\n').encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; "
             'name="photo"; filename="qr.png"\r\n'
             "Content-Type: image/png\r\n\r\n").encode()
    body += data + f"\r\n--{boundary}--\r\n".encode()
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendPhoto"
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(request, timeout=60) as response:
        result = json.loads(response.read().decode())
    if not result.get("ok"):
        raise RuntimeError(result.get("description") or "sendPhoto failed")
    return result["result"]


def _center_text(draw, xy, text, font, fill):
    try:  # anchor= needs Pillow >= 8 (Ubuntu 22.04+)
        draw.text(xy, text, font=font, fill=fill, anchor="ma")
    except TypeError:
        width = draw.textsize(text, font=font)[0]
        draw.text((xy[0] - width // 2, xy[1]), text, font=font, fill=fill)


def branded_qr(qr_png, title):
    from PIL import Image, ImageDraw, ImageFont
    qr = Image.open(io.BytesIO(qr_png)).convert("RGB")
    qr = qr.resize((560, 560), Image.NEAREST)
    card = Image.new("RGB", (720, 900), (7, 17, 38))
    draw = ImageDraw.Draw(card)
    for y in range(900):
        draw.line([(0, y), (720, y)], fill=(7, 17 + y // 18, 38 + y // 9))
    try:
        font_big = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 54)
        font_small = ImageFont.truetype(
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 30)
    except Exception:
        font_big = font_small = ImageFont.load_default()
    _center_text(draw, (360, 55), SHOP_NAME, font_big, (56, 189, 248))
    try:  # Pillow >= 8.2 (Ubuntu 22.04+); 20.04 ships Pillow 7
        draw.rounded_rectangle([60, 150, 660, 750], radius=36,
                               fill=(255, 255, 255))
    except AttributeError:
        draw.rectangle([60, 150, 660, 750], fill=(255, 255, 255))
    card.paste(qr, (80, 170))
    _center_text(draw, (360, 785), title[:28], font_small, (226, 232, 240))
    _center_text(draw, (360, 835), SHOP_NAME, font_small, (125, 211, 252))
    out = io.BytesIO()
    card.save(out, kind="PNG") if False else card.save(out, format="PNG")
    return out.getvalue()


def send_qr(chat_id, data, caption="", rows=None, parse_mode=None, title=None):
    try:
        import segno
        buffer = io.BytesIO()
        segno.make(data, error="m").save(buffer, kind="png", scale=10, border=2)
        png = buffer.getvalue()
        if title:
            try:
                png = branded_qr(png, title)
            except Exception as exc:
                print(f"branded QR failed: {exc}")
        return send_photo_bytes(chat_id, png, caption, rows, parse_mode)
    except Exception as exc:
        print(f"QR send failed: {exc}")
        return None


REPORT_TOPICS = {
    "sales": "💰 گزارش فروش",
    "trial": "🎁 تست رایگان",
    "users": "👥 کاربر جدید",
    "payments": "🧾 پرداخت‌ها",
    "support": "💬 پشتیبانی",
    "reseller": "💼 نمایندگی",
    "errors": "🚨 خطاها و سلامت پنل",
    "daily": "📊 گزارش روزانه",
    "backup": "💾 بکاپ",
    "manual": "🛠 سرویس دستی",
    "cleanup": "🧹 پاکسازی منقضی‌ها",
}


def report_thread(conn, category):
    if not category:
        return None
    try:
        value = int(get_setting(conn, f"report_topic_{category}") or 0)
    except (TypeError, ValueError):
        return None
    return value or None


def report_event(conn, text, rows=None, category=None):
    """Send to the report group. Returns True only if it landed, so
    callers (support tickets, reseller requests) can fall back to the
    admin DM instead of telling the user it was delivered."""
    chat = get_setting(conn, "report_chat_id")
    if not chat:
        return False
    text = str(text)[:4096]
    thread = report_thread(conn, category)
    try:
        chat_id = int(chat)
    except (TypeError, ValueError):
        return False
    try:
        if rows:
            send_inline(chat_id, text, rows, thread_id=thread)
        elif thread:
            tg("sendMessage", chat_id=chat_id, text=text,
               message_thread_id=thread)
        else:
            send(chat_id, text)
        return True
    except Exception as exc:
        # Topic deleted / bot lost topic rights: the report still belongs
        # in the group, so retry once without the thread instead of
        # dropping it (receipts keep their own fallback in handle_message).
        if thread:
            try:
                if rows:
                    send_inline(chat_id, text, rows)
                else:
                    send(chat_id, text)
                return True
            except Exception:
                pass
        print(f"report send failed: {exc}")
        return False


def setup_report_group(conn, chat_id):
    """Register a forum group and create any missing report topics."""
    if get_setting(conn, "report_chat_id") != str(chat_id):
        for key in REPORT_TOPICS:
            set_setting(conn, f"report_topic_{key}", "")
    set_setting(conn, "report_chat_id", str(chat_id))
    created, existing, failed = [], [], []
    for key, title in REPORT_TOPICS.items():
        if get_setting(conn, f"report_topic_{key}"):
            existing.append(title)
            continue
        try:
            topic = tg("createForumTopic", chat_id=chat_id, name=title)
            set_setting(conn, f"report_topic_{key}",
                        str(topic["message_thread_id"]))
            created.append(title)
        except Exception:
            failed.append(title)
    return created, existing, failed


def clear_report_group(conn):
    set_setting(conn, "report_chat_id", "")
    for key in REPORT_TOPICS:
        set_setting(conn, f"report_topic_{key}", "")


def daily_report(conn):
    now = int(time.time()) + 3 * 3600 + 1800  # Tehran
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    hour = int(time.strftime("%H", time.gmtime(now)))
    if hour < 23 or get_state(conn, "last_daily_report", "") == day:
        return
    set_state(conn, "last_daily_report", day)
    start = int(time.time()) - 86400
    sales = conn.execute(
        "SELECT COUNT(*) c, COALESCE(SUM(amount),0) s FROM orders "
        "WHERE status='delivered' AND amount>0 AND updated_at>=? "
        "AND kind IN ('purchase','renewal')", (start,)).fetchone()
    trials = conn.execute(
        "SELECT COUNT(*) c FROM orders WHERE plan_id='trial' AND updated_at>=?",
        (start,)).fetchone()["c"]
    users = conn.execute("SELECT COUNT(*) c FROM users WHERE created_at>=?",
                         (start,)).fetchone()["c"]
    text = (f"📊 گزارش روزانه {SHOP_NAME}\n"
            f"💰 فروش: {sales['c']} سفارش — {sales['s']:,} تومان\n"
            f"🎁 تست رایگان: {trials}\n"
            f"👥 کاربر جدید: {users}")
    chat = get_setting(conn, "report_chat_id")
    try:
        if chat:
            report_event(conn, text, category="daily")
        else:
            notify_admin(text)
    except Exception as exc:
        print(f"daily report failed: {exc}")


def send_db_backup(conn, chat_id, caption, thread_id=None):
    """Send a consistent DB copy (raw bot.db alone misses uncheckpointed WAL)."""
    import tempfile
    stamp = time.strftime("%Y%m%d-%H%M", time.gmtime(time.time() + 3 * 3600 + 1800))
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"nexusshop-backup-{stamp}.db"
        dest = sqlite3.connect(path)
        try:
            conn.backup(dest)
        finally:
            dest.close()
        send_document(chat_id, path, str(caption)[:1024], thread_id=thread_id)


def restore_db_backup(conn, path):
    """Replace the live DB with a validated backup file.

    Returns {table: row_count}. Raises ValueError for anything that is
    not a healthy NexusShop database; the live DB is untouched then. The
    polling offset is kept at its newest value so restoring an old
    backup cannot replay already-processed updates (double payments).
    """
    path = Path(path)
    if not path.is_file() or path.stat().st_size > 50 * 1024 * 1024:
        raise ValueError("backup file missing or larger than 50 MB")
    with open(path, "rb") as fh:
        if fh.read(16) != b"SQLite format 3\x00":
            raise ValueError("not a SQLite database")
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if src.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("backup failed integrity check")
        tables = {r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"users", "orders", "settings", "plans", "state"}
        if not required.issubset(tables):
            raise ValueError("backup is not a NexusShop database")
        # A file with the right table names but wrong columns would
        # replace the live DB and then crash every handler; migrations
        # only add columns, they cannot repair a missing core column.
        core_columns = {
            "users": {"telegram_id"},
            "orders": {"id", "telegram_id", "plan_id", "amount", "status"},
            "settings": {"key", "value"},
            "plans": {"id", "title", "gb", "days", "price"},
            "state": {"key", "value"},
        }
        for table, columns in core_columns.items():
            present = {r[1] for r in src.execute(f"PRAGMA table_info({table})")}
            if not columns.issubset(present):
                raise ValueError("backup is not a NexusShop database")
        counts = {t: src.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in sorted(required)}
        try:
            offset = _state_int(conn, "offset")
        except (TypeError, ValueError):
            offset = 0
        conn.commit()
        src.backup(conn)
    finally:
        src.close()
    conn.commit()
    # Re-run schema creation/migrations on the restored file so an older
    # backup gains any newer columns before the bot keeps using it.
    fresh = db()
    fresh.close()
    try:
        restored_offset = _state_int(conn, "offset")
    except (TypeError, ValueError):
        restored_offset = 0
    if offset > restored_offset:
        set_state(conn, "offset", offset)
    return counts


def download_telegram_file(file_id, dest):
    """Download a bot file (<=20 MB Telegram limit) to dest."""
    info = tg("getFile", file_id=file_id)
    file_path = (info or {}).get("file_path") or ""
    if not file_path or ".." in file_path.split("/"):
        raise ValueError("invalid telegram file path")
    if (info.get("file_size") or 0) > 20 * 1024 * 1024:
        raise ValueError("file larger than 20 MB")
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is not set")
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    with urllib.request.urlopen(url, timeout=60) as resp:
        data = resp.read(20 * 1024 * 1024 + 1)
    if len(data) > 20 * 1024 * 1024:
        raise ValueError("file larger than 20 MB")
    Path(dest).write_bytes(data)
    return dest


def nightly_backup(conn):
    now = int(time.time()) + 3 * 3600 + 1800
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    hour = int(time.strftime("%H", time.gmtime(now)))
    group = get_setting(conn, "report_chat_id")
    if hour < 23 or not (ADMIN_ID or group) or get_state(conn, "last_backup", "") == day:
        return
    set_state(conn, "last_backup", day)
    caption = f"💾 بکاپ دیتابیس {SHOP_NAME} — {day}"
    try:
        if ADMIN_ID:
            send_db_backup(conn, ADMIN_ID, caption)
        if group:
            # Backup topic gets its own copy; a group failure must not
            # hide that the admin copy already went out (and vice versa).
            try:
                send_db_backup(conn, int(group), caption,
                               thread_id=report_thread(conn, "backup"))
            except Exception as exc:
                print(f"backup to report group failed: {exc}")
    except Exception as exc:
        print(f"backup failed: {exc}")


def expire_stale_orders(conn, max_age=48 * 3600):
    """Cancel abandoned checkout/awaiting-receipt orders (hourly).

    Without this a stale checkout reserves a limited discount code
    forever and a receipt can be submitted months after the price or
    card changed. Returns how many orders were cancelled.
    """
    now = int(time.time())
    last = _state_int(conn, "last_stale_expire")
    if now - last < 3600:
        return 0
    set_state(conn, "last_stale_expire", now)
    cur = conn.execute(
        "UPDATE orders SET status='cancelled', updated_at=? WHERE status IN "
        "('checkout','awaiting_receipt') AND created_at<?",
        (now, now - max_age))
    conn.commit()
    return cur.rowcount


def panel_health(conn):
    now = int(time.time())
    last = _state_int(conn, "last_health_check")
    if now - last < 600:
        return
    set_state(conn, "last_health_check", now)
    panels = list_panels(conn)
    targets = [Panel(conn, r["id"]) for r in panels if r["active"]]
    if not panels:
        targets = [Panel(conn)]
    for panel in targets:
        if not panel.configured:
            continue
        key = f"panel_down_{panel.panel_id}"
        # The legacy shared "panel_down" flag only counts when there is
        # a single panel; with several panels it made a healthy panel
        # announce a fake "connection restored" (false alarm).
        was_down = get_state(conn, key, "0") == "1" or (
            len(targets) == 1 and get_state(conn, "panel_down", "0") == "1")
        try:
            try:
                panel.get_inbound()
            except Exception:
                time.sleep(5)
                Panel(conn, panel.panel_id or None).get_inbound()
            if was_down:
                set_state(conn, key, "0")
                set_state(conn, "panel_down", "0")
                report_event(conn, f"✅ اتصال {panel.name} برگشت.", category="errors")
                notify_admin(f"✅ اتصال {panel.name} برگشت.")
        except Exception as exc:
            if not was_down:
                set_state(conn, key, "1")
                report_event(conn, f"🚨 {panel.name} قطع شد!\n{exc}", category="errors")
                notify_admin(f"🚨 {panel.name} قطع شد!\n{exc}")

def cleanup_expired(conn):
    now = int(time.time())
    last = _state_int(conn, "last_cleanup")
    if now - last < 86400:
        return
    set_state(conn, "last_cleanup", now)
    rows = conn.execute(
        "SELECT * FROM orders WHERE status='delivered' AND expires_at IS NOT NULL "
        "AND expires_at < ?", (now - 3 * 86400,)).fetchall()
    for order in rows:
        if order["client_email"]:
            try:
                panel = get_panel_for_order(conn, order)
                if panel.explicit_missing:
                    pass  # panel gone; only the local row can be expired
                elif not panel.delete_client(order["client_email"]):
                    print("cleanup delete not confirmed")
                    continue
            except Exception as exc:
                print(f"cleanup delete failed: {exc}")
                continue
        conn.execute("UPDATE orders SET status='expired', updated_at=? WHERE id=?",
                     (now, order["id"]))
        conn.commit()
        report_event(conn, f"🧹 سرویس منقضی #{order['id']} از پنل پاک شد.\n"
                           f"کاربر: {order['telegram_id']}", category="cleanup")


def clear_reply_keyboard(conn, chat_id, user_id):
    """Remove the old bottom reply keyboard once per user (glass switch).
    A separate message is required: one message carries one reply_markup."""
    key = f"glass_kb_cleared:{user_id or chat_id}"
    try:
        if get_state(conn, key, "") == "1":
            return
    except Exception:
        return
    try:
        tg("sendMessage", chat_id=chat_id, text="👇",
           reply_markup={"remove_keyboard": True})
        set_state(conn, key, "1")
    except Exception:
        pass


def main_menu(conn, chat_id, user_id=None, banner=False):
    lang = user_lang(conn, user_id)
    s = STRINGS[lang]
    rows = []
    if is_admin(user_id):
        rows.append([btn(s["admin"], "admin")])
    rows += [
        [btn(s["buy"], "buy", "success")],
        [btn(s["my"], "my"), btn(s["trial"], "trial", "primary"),
         btn(s["wallet"], "wallet")],
        [btn(s["gift"], "gift_redeem")],
        [btn(s["wheel"], "wheel"), btn(s["referral"], "referral")],
        [btn(s["support"], "support"),
         btn(s["tutorial"], "tutorial")],
    ]
    app_url = miniapp_url(conn)
    if app_url:
        rows.append([{"text": s["miniapp"], "web_app": {"url": app_url}}])
    rows.append([btn(s["lang_toggle"], "lang_toggle")])
    clear_reply_keyboard(conn, chat_id, user_id)
    shop = get_setting(conn, "shop_name") or SHOP_NAME
    if lang == "en":
        default_welcome = (f"Hi there! 👋\nWelcome to {shop}. "
                           "Stay connected to the internet anytime, anywhere!\n"
                           "Choose an option:")
    else:
        default_welcome = f"سلام رفیق! 👋\nبه {shop} خوش اومدی. می‌تونی همیشه و هر موقعیتی به اینترنت وصل شی!\nیکی از گزینه‌ها رو انتخاب کن:"
    # Telegram rejects messages over 4096 chars; an over-long welcome
    # text (e.g. pasted via web panel) must not break the main menu.
    welcome = (get_setting(conn, "welcome_text") or default_welcome)[:4096]
    if banner:
        try:
            send_photo_bytes(chat_id, Path(__file__).with_name("banner.jpg").read_bytes(),
                             welcome, rows)
            return
        except Exception:
            pass
    send(chat_id, welcome, rows)

def plan_text(plan, lang="fa"):
    if lang == "en":
        return f"{plan['title']} — {plan['gb']} GB / {plan['days']} days — {plan['price']:,} Toman"
    return f"{plan['title']} — {plan['gb']} گیگ / {plan['days']} روز — {plan['price']:,} تومان"


# ---------------------------------------------------------------- 3x-ui panel
class Panel:
    def __init__(self, conn=None, panel_id=None):
        def val(key):
            return get_setting(conn, key) if conn is not None else SETTING_DEFAULTS.get(key, "")
        self.conn = conn
        self.explicit_missing = False
        self.active = 1
        self.blocked = False
        self.panel_id = 0
        self.name = "پنل اصلی"
        row = None
        if conn is not None:
            try:
                if panel_id:
                    row = conn.execute("SELECT * FROM panels WHERE id=?",
                                       (int(panel_id),)).fetchone()
                    if row is None:
                        self.explicit_missing = True
                if row is None and not self.explicit_missing:
                    # Default panel (plan panel_id=0) wins over first active.
                    try:
                        did = int(get_setting(conn, "default_panel_id") or 0)
                    except (TypeError, ValueError):
                        did = 0
                    if did:
                        row = conn.execute(
                            "SELECT * FROM panels WHERE id=? AND active=1",
                            (did,)).fetchone()
                if row is None and not self.explicit_missing:
                    row = conn.execute(
                        "SELECT * FROM panels WHERE active=1 ORDER BY id LIMIT 1").fetchone()
            except Exception:
                row = None
        if row is not None:
            self.active = row["active"]
            self.panel_id = row["id"]
            self.name = row["name"] or f"پنل {row['id']}"
            self.base = (row["url"] or "").rstrip("/")
            self.username = row["username"] or ""
            self.password = row["password"] or ""
            # Legacy API token only belongs to the legacy/main panel URL.
            self.api_token = val("panel_api_token") if self.base == val("panel_url").rstrip("/") else ""
            try:
                self.inbound_id = int(row["inbound_id"] or 0)
            except (TypeError, ValueError):
                self.inbound_id = 0
            extra = row["extra_inbounds"] or ""
            # Global config_host/sub_base belong to the legacy main
            # panel only; another panel with those fields cleared must
            # not silently inherit the main panel's host/sub domain
            # (customers would get configs pointing at the wrong server).
            _legacy = self.base == val("panel_url").rstrip("/")
            self.config_host = row["config_host"] or (
                val("config_host") if _legacy else "")
            self.sub_base = (row["sub_base"] or (
                val("sub_base_url") if _legacy else "")).rstrip("/")
        elif self.explicit_missing:
            # A deleted panel's orders/plans must never silently operate
            # on the legacy/main panel credentials.
            self.base = ""
            self.username = ""
            self.password = ""
            self.api_token = ""
            self.inbound_id = 0
            extra = ""
            self.config_host = ""
            self.sub_base = ""
        else:
            self.base = val("panel_url").rstrip("/")
            self.username = val("panel_username")
            self.password = val("panel_password")
            self.api_token = val("panel_api_token")
            try:
                self.inbound_id = int(val("panel_inbound_id") or 0)
            except ValueError:
                self.inbound_id = 0
            extra = val("extra_inbound_ids")
            self.config_host = val("config_host")
            self.sub_base = val("sub_base_url").rstrip("/")
        self.extra_inbound_ids = []
        for part in (extra or "").replace("،", ",").split(","):
            part = part.strip()
            if part.isdigit():
                self.extra_inbound_ids.append(int(part))
        try:
            self.limit_ip = int(val("limit_ip") or 0)
        except (TypeError, ValueError):
            self.limit_ip = 0
        self.shop_name = val("shop_name") or SHOP_NAME
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self.logged_in = False
        saved = ""
        if conn is not None:
            saved = val(f"panel_cookie_{self.panel_id}") if self.panel_id else ""
            if not saved and self.base == val("panel_url").rstrip("/"):
                saved = val("panel_cookie")
        if saved and self.base:
            try:
                import urllib.parse as _up
                host = _up.urlparse(self.base).hostname or ""
                for pair in saved.split(";"):
                    if "=" in pair:
                        name, value = pair.strip().split("=", 1)
                        self.jar.set_cookie(http.cookiejar.Cookie(
                            0, name, value, None, False, host, True, False,
                            "/", True, True, None, False, None, None, {}))
                self.logged_in = True
            except Exception:
                pass

    @property
    def configured(self):
        return bool(not self.explicit_missing and not self.blocked and self.base
                    and self.inbound_id
                    and (self.api_token or (self.username and self.password)))

    def _request(self, method, path, payload=None, _auth_retried=False):
        if self.explicit_missing or self.blocked or not self.base:
            raise RuntimeError(f"panel {self.name} is not available")
        headers = {"Content-Type": "application/json"}
        if method == "POST" and not self.api_token and self.logged_in:
            try:
                req = urllib.request.Request(self.base + "/csrf-token", method="GET")
                with self.opener.open(req, timeout=30) as resp:
                    out = json.loads(resp.read().decode())
                csrf = out.get("obj") or out.get("token") or ""
                if csrf:
                    headers["X-CSRF-Token"] = csrf
            except Exception:
                pass
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        data = json.dumps(payload).encode() if payload is not None else None
        # Creating a client is not idempotent: if the panel processed
        # the POST but the response was lost (502/timeout), a blind
        # retry creates a duplicate/orphan client. Only retry reads
        # and idempotent writes (update/delete/login).
        retryable = method == "GET" or any(
            k in path for k in ("update", "del", "login", "csrf"))
        attempts = 3 if retryable else 1
        last = None
        for attempt in range(attempts):
            try:
                req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
                with self.opener.open(req, timeout=30) as resp:
                    out = json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                last = exc
                if exc.code in (401, 403) and not self.api_token \
                        and not _auth_retried and path not in ("/login", "/csrf-token"):
                    # Saved session cookie expired: log in again once
                    # instead of failing every delete/traffic/add call
                    # until some get_inbound happens to refresh it.
                    self.logged_in = False
                    self.login()
                    return self._request(method, path, payload,
                                         _auth_retried=True)
                if exc.code not in (429, 502, 503):
                    raise
            except Exception as exc:
                last = exc
            else:
                if (isinstance(out, dict) and out.get("success") is False
                        and not self.api_token and not _auth_retried
                        and path not in ("/login", "/csrf-token")
                        and any(k in str(out.get("msg") or "").lower()
                                for k in ("unauthor", "not logged",
                                          "login required", "session"))):
                    self.logged_in = False
                    self.login()
                    return self._request(method, path, payload,
                                         _auth_retried=True)
                return out
            if attempt + 1 < attempts:
                time.sleep(2 + attempt * 2)
        raise last

    def login(self):
        if self.explicit_missing or self.blocked or not self.base:
            raise RuntimeError(f"panel {self.name} is not available")
        if self.api_token or self.logged_in:
            return
        csrf = ""
        try:
            out = self._request("GET", "/csrf-token")
            csrf = out.get("obj") or out.get("token") or ""
        except Exception:
            pass
        headers = {"Content-Type": "application/json"}
        if csrf:
            headers["X-CSRF-Token"] = csrf
        data = json.dumps({"username": self.username, "password": self.password}).encode()
        last = None
        out = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(self.base + "/login", data=data, headers=headers, method="POST")
                with self.opener.open(req, timeout=30) as resp:
                    out = json.loads(resp.read().decode())
                break
            except Exception as exc:
                last = exc
                time.sleep(2 + attempt * 2)
        if out is None:
            raise last
        if not out.get("success", True):
            raise RuntimeError(f"Panel login failed: {out.get('msg')}")
        self.logged_in = True
        if self.conn is not None:
            try:
                cookie = "; ".join(f"{c.name}={c.value}" for c in self.jar)
                if cookie:
                    set_setting(self.conn, f"panel_cookie_{self.panel_id}" if self.panel_id else "panel_cookie", cookie)
            except Exception:
                pass

    def get_inbound(self, inbound_id=None):
        self.login()
        try:
            out = self._request("GET", f"/panel/api/inbounds/get/{inbound_id or self.inbound_id}")
        except Exception:
            self.logged_in = False
            self.login()
            out = self._request("GET", f"/panel/api/inbounds/get/{inbound_id or self.inbound_id}")
        if not out.get("success", True):
            raise RuntimeError(f"Panel get inbound failed: {out.get('msg')}")
        return out["obj"]

    def add_client(self, email, total_gb, days, telegram_id, inbound_id=None, name=None):
        self.login()
        client_id = str(uuid.uuid4())
        sub_id = secrets.token_hex(8)
        expiry_ms = int((time.time() + days * 86400) * 1000)
        client = {
            "id": client_id,
            "password": secrets.token_urlsafe(12),
            "email": email,
            "limitIp": self.limit_ip,
            "totalGB": int(total_gb * GB),
            "expiryTime": expiry_ms,
            "enable": True,
            "tgId": int(telegram_id or 0),
            "subId": sub_id,
            "comment": self.shop_name,
            "reset": 0,
        }
        target = inbound_id or self.inbound_id
        targets = [target] + [i for i in self.extra_inbound_ids if i != target]
        # Fetch inbounds and build the config links BEFORE creating the
        # client: a deleted extra inbound must not fail a paid order,
        # and a client must never be created when nothing deliverable
        # (no config link and no subscription link) can be produced.
        host = self.config_host or urllib.parse.urlparse(self.base).hostname or ""
        inbounds, links = {}, []
        for target_id in targets:
            try:
                ib = self.get_inbound(target_id)
            except Exception:
                if target_id == target:
                    raise
                continue
            inbounds[target_id] = ib
            try:
                remark = ib.get("remark") or email
                if name:
                    remark = f"{name} | {remark}"
                links.append(build_config_link(ib, client, host, remark))
            except Exception:
                pass
        targets = [t for t in targets if t in inbounds]
        sub_link = f"{self.sub_base}/{sub_id}" if self.sub_base else ""
        if not links and not sub_link:
            raise RuntimeError("could not build a config link for this panel")
        try:
            out = self._request("POST", "/panel/api/clients/add",
                                {"client": client, "inboundIds": targets})
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            out = self._request("POST", "/panel/api/inbounds/addClient",
                                {"id": target,
                                 "settings": json.dumps({"clients": [client]})})
        if not out.get("success", True):
            raise RuntimeError(f"Panel addClient failed: {out.get('msg')}")
        return "\n".join(links), sub_link

    def extend_client(self, email, add_gb, expires_at, inbound_id=None, enable=True):
        # The client may live on an extra inbound, or the plan's inbound
        # may have changed since purchase: search every inbound, like
        # set_enabled does, instead of failing a paid renewal.
        search = []
        for target in [inbound_id or self.inbound_id, self.inbound_id,
                       *self.extra_inbound_ids]:
            if target and target not in search:
                search.append(target)
        client, found_inbound = None, None
        for target in search:
            try:
                inbound = self.get_inbound(target)
            except Exception:
                continue
            settings = _loads(inbound.get("settings"))
            client = next((c for c in settings.get("clients") or []
                           if c.get("email") == email), None)
            if client:
                found_inbound = target
                break
        if not client:
            raise RuntimeError("client not found in panel")
        # totalGB=0 means unlimited in 3x-ui; adding volume must not
        # turn an unlimited client into a capped one.
        if client.get("totalGB"):
            client["totalGB"] = max(
                0, int((client.get("totalGB") or 0) + add_gb * GB))
        client["expiryTime"] = int(expires_at * 1000)
        client["enable"] = bool(enable)
        try:
            out = self._request("POST",
                                f"/panel/api/clients/update/{urllib.parse.quote(email, safe='')}",
                                client)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            payload = {"id": found_inbound or inbound_id or self.inbound_id,
                       "settings": json.dumps({"clients": [client]})}
            out = self._request("POST",
                                f"/panel/api/inbounds/updateClient/{client['id']}", payload)
        if not out.get("success", True):
            raise RuntimeError(out.get("msg") or "panel rejected renewal")
        return True

    def set_enabled(self, email, enabled):
        self.login()
        client, found_inbound = None, None
        for target in [self.inbound_id] + self.extra_inbound_ids:
            try:
                ib = self.get_inbound(target)
            except Exception:
                continue
            settings = _loads(ib.get("settings"))
            client = next((c for c in settings.get("clients") or []
                           if c.get("email") == email), None)
            if client:
                found_inbound = target
                break
        if not client:
            raise RuntimeError("client not found in panel")
        client["enable"] = bool(enabled)
        try:
            out = self._request("POST",
                                f"/panel/api/clients/update/{urllib.parse.quote(email, safe='')}",
                                client)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            payload = {"id": found_inbound or self.inbound_id,
                       "settings": json.dumps({"clients": [client]})}
            out = self._request("POST",
                                f"/panel/api/inbounds/updateClient/{client['id']}", payload)
        if not out.get("success", True):
            raise RuntimeError(out.get("msg") or "panel rejected update")
        return True

    def delete_client(self, email):
        self.login()
        quoted = urllib.parse.quote(email, safe="")
        try:
            out = self._request("POST", f"/panel/api/clients/del/{quoted}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            # Older panels have no clients/del route; try the legacy
            # per-inbound delete-by-email route before giving up
            # (returning False left expired clients on the panel and
            # blocked cleanup/delete forever).
            for target in [self.inbound_id] + self.extra_inbound_ids:
                try:
                    out = self._request(
                        "POST",
                        f"/panel/api/inbounds/delClientByEmail/{target}/{quoted}")
                except urllib.error.HTTPError as legacy_exc:
                    if legacy_exc.code == 404:
                        continue
                    raise
                if out.get("success", True):
                    return True
            return False
        return bool(out.get("success", True))

    def client_traffic(self, email):
        self.login()
        try:
            out = self._request("GET", f"/panel/api/clients/traffic/{urllib.parse.quote(email, safe='')}")
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            out = self._request("GET", f"/panel/api/inbounds/getClientTraffics/{urllib.parse.quote(email, safe='')}")
        if not out.get("success", True):
            raise RuntimeError(out.get("msg") or "traffic lookup failed")
        return out.get("obj") or {}



def list_panels(conn):
    try:
        return conn.execute("SELECT * FROM panels ORDER BY id").fetchall()
    except Exception:
        return []


def default_panel_id(conn):
    try:
        return int(get_setting(conn, "default_panel_id") or 0)
    except (TypeError, ValueError):
        return 0


def panel_stats(conn, panel_id):
    now = int(time.time())
    # Legacy orders (panel_id=0) belong to the default/first panel.
    effective = default_panel_id(conn)
    if not effective:
        row = conn.execute(
            "SELECT id FROM panels WHERE active=1 ORDER BY id LIMIT 1").fetchone()
        effective = row["id"] if row else 0
    legacy = " OR panel_id=0" if panel_id == effective else ""
    delivered = conn.execute(
        f"SELECT COUNT(*) FROM orders WHERE (panel_id=?{legacy}) "
        "AND status='delivered'", (panel_id,)).fetchone()[0]
    active_services = conn.execute(
        f"SELECT COUNT(*) FROM orders WHERE (panel_id=?{legacy}) "
        "AND status='delivered' AND (expires_at IS NULL OR expires_at>?)",
        (panel_id, now)).fetchone()[0]
    return active_services, delivered


def get_panel_for_plan(conn, plan):
    pid = 0
    if plan:
        try:
            pid = int(plan.get("panel_id") or 0)
        except (TypeError, ValueError, AttributeError):
            pid = 0
    panel = Panel(conn, pid or None)
    if pid and not panel.active:
        panel.blocked = True
    return panel


def get_panel_for_order(conn, order):
    pid = 0
    if order is not None:
        try:
            pid = int(order["panel_id"] or 0)
        except Exception:
            pid = 0
    return Panel(conn, pid or None)


def plan_panel_available(conn, plan):
    """False when the plan is pinned to a deleted/inactive panel."""
    if not plan:
        return False
    try:
        pid = int(plan.get("panel_id") or 0)
    except (TypeError, ValueError, AttributeError):
        pid = 0
    if not pid:
        return True
    row = conn.execute("SELECT active FROM panels WHERE id=?",
                       (pid,)).fetchone()
    return bool(row and row["active"])


def _loads(value):
    if isinstance(value, str):
        try:
            return json.loads(value or "{}")
        except json.JSONDecodeError:
            return {}
    return value or {}


def _header_value(headers, name):
    for key, value in (headers or {}).items():
        if str(key).lower() == name.lower():
            return value
    return ""


def build_config_link(inbound, client, host, remark):
    protocol = (inbound.get("protocol") or "vless").lower()
    port = inbound.get("port")
    stream = _loads(inbound.get("streamSettings"))
    network = stream.get("network", "tcp")
    security = stream.get("security", "none")
    name = urllib.parse.quote(remark, safe="")
    # IPv6 literals need brackets in a URI authority.
    uri_host = f"[{host}]" if ":" in str(host) and not str(host).startswith("[") else host

    if protocol == "vmess":
        ws = stream.get("wsSettings") or {}
        httpupgrade = stream.get("httpupgradeSettings") or {}
        xhttp = stream.get("xhttpSettings") or stream.get("splithttpSettings") or {}
        transport = ws or httpupgrade or xhttp
        tls = stream.get("tlsSettings") or {}
        cfg = {
            "v": "2", "ps": remark, "add": host, "port": str(port),
            "id": client["id"], "aid": "0", "scy": "auto",
            "net": network, "type": "none",
            "host": _header_value(ws.get("headers"), "Host")
                    or transport.get("host", ""),
            "path": transport.get("path", ""),
            "tls": "tls" if security == "tls" else "",
            "sni": tls.get("serverName", ""),
        }
        return "vmess://" + base64.b64encode(json.dumps(cfg).encode()).decode()

    if protocol == "shadowsocks":
        settings = _loads(inbound.get("settings"))
        method = settings.get("method") or "chacha20-ietf-poly1305"
        userinfo = base64.urlsafe_b64encode(
            f"{method}:{client['password']}".encode()).decode().rstrip("=")
        return f"ss://{userinfo}@{uri_host}:{port}#{name}"
    credential = client["password"] if protocol == "trojan" else client["id"]
    credential = urllib.parse.quote(str(credential), safe="")
    params = {"type": network, "security": security}
    if protocol == "vless":
        params["encryption"] = "none"
    if network == "ws":
        ws = stream.get("wsSettings") or {}
        if ws.get("path"):
            params["path"] = ws["path"]
        host_header = _header_value(ws.get("headers"), "Host")
        if host_header:
            params["host"] = host_header
    if network in ("httpupgrade", "xhttp", "splithttp"):
        transport = (stream.get("httpupgradeSettings")
                     or stream.get("xhttpSettings")
                     or stream.get("splithttpSettings") or {})
        if transport.get("path"):
            params["path"] = transport["path"]
        if transport.get("host"):
            params["host"] = transport["host"]
        if network in ("xhttp", "splithttp") and transport.get("mode"):
            params["mode"] = transport["mode"]
    if network == "tcp":
        tcp = stream.get("tcpSettings") or {}
        header = tcp.get("header") or {}
        if header.get("type") == "http":
            params["headerType"] = "http"
            request = header.get("request") or {}
            paths = request.get("path") or []
            if paths:
                params["path"] = paths[0]
            host_header = _header_value(request.get("headers"), "Host")
            if isinstance(host_header, list):
                host_header = host_header[0] if host_header else ""
            if host_header:
                params["host"] = host_header
    if network == "grpc":
        grpc = stream.get("grpcSettings") or {}
        if grpc.get("serviceName"):
            params["serviceName"] = grpc["serviceName"]
        if grpc.get("authority"):
            params["authority"] = grpc["authority"]
    if security == "tls":
        tls = stream.get("tlsSettings") or {}
        if tls.get("serverName"):
            params["sni"] = tls["serverName"]
        fingerprint = tls.get("fingerprint") or (tls.get("settings") or {}).get("fingerprint")
        if fingerprint:
            params["fp"] = fingerprint
        alpn = tls.get("alpn") or []
        if alpn:
            params["alpn"] = ",".join(alpn)
    if security == "reality":
        reality = stream.get("realitySettings") or {}
        settings = reality.get("settings") or {}
        if settings.get("publicKey"):
            params["pbk"] = settings["publicKey"]
        if settings.get("fingerprint"):
            params["fp"] = settings["fingerprint"]
        # Newer panels keep the SNI list in serverNames and may leave
        # settings.serverName empty; without sni the link won't connect.
        server_name = settings.get("serverName") or next(
            (x for x in (reality.get("serverNames") or []) if x), "")
        if server_name:
            params["sni"] = server_name
        short_id = next((x for x in (reality.get("shortIds") or []) if x), "")
        if short_id:
            params["sid"] = short_id
        if reality.get("spiderX"):
            params["spx"] = reality["spiderX"]
        if network == "tcp":
            params["flow"] = "xtls-rprx-vision"
    query = urllib.parse.urlencode(params)
    return f"{protocol}://{credential}@{uri_host}:{port}?{query}#{name}"


# ---------------------------------------------------------------- bot logic
def remember_user(conn, user):
    existed = conn.execute("SELECT 1 FROM users WHERE telegram_id=?",
                           (user["id"],)).fetchone()
    conn.execute(
        "INSERT INTO users(telegram_id,username,first_name,created_at) VALUES(?,?,?,?) "
        "ON CONFLICT(telegram_id) DO UPDATE SET username=excluded.username, first_name=excluded.first_name",
        (user["id"], user.get("username") or "", user.get("first_name") or "", int(time.time())),
    )
    conn.commit()
    if not existed and not is_admin(user["id"]):
        report_event(conn, f"👥 کاربر جدید\n{user.get('first_name','')} "
                           f"(@{user.get('username','')}) [{user['id']}]",
                     category="users")


def _consume_discount(conn, order):
    if order["discount_code"]:
        conn.execute(
            "UPDATE discounts SET used=used+1 WHERE code=? AND active=1 "
            "AND (max_uses=0 OR used<max_uses)", (order["discount_code"],))


def exact_service_name(raw):
    """The name exactly as typed (outer whitespace trimmed, control chars
    become spaces). Persian, inner spaces and symbols are preserved: this
    string is used verbatim as the Sanaei panel client email."""
    name = "".join(" " if ord(c) < 32 or ord(c) == 127 else c
                   for c in (raw or ""))
    return name.strip()[:60].strip()


def _name_rejected(exc):
    msg = str(exc).lower()
    return any(k in msg for k in (
        "duplicate", "already exist", "already in use", "invalid email",
        "invalid name", "email already", "تکراری", "قبلاً وجود", "قبلا وجود"))


def _add_client_exact(conn, panel, order, plan, index, taken):
    """Create one panel client whose email is the exact service name.

    Only a real collision (same name already delivered on this panel, or
    the panel itself rejecting it as duplicate/invalid) moves to
    ``name-2``, ``name-3`` ...; if the panel rejects the characters
    outright, fall back to a sanitised form, then ``nexusshop-<order>``, so a
    paid order still delivers instead of failing on the name."""
    exact = exact_service_name(order["service_name"]) or f"nexusshop-{order['id']}"
    bases = [exact]
    sanitised = "".join(c for c in exact if c.isalnum() or c in "-_")[:60]
    if sanitised and sanitised != exact:
        bases.append(sanitised)
    fallback = f"nexusshop-{order['id']}"
    if fallback not in bases:
        bases.append(fallback)
    last_exc = None
    for base in bases:
        # Bulk unit 1 keeps the exact name; unit k starts at name-k.
        n = index + 1
        tried = 0
        while tried < 25:
            email = base if n == 1 else f"{base}-{n}"
            n += 1
            if email in taken:
                continue
            tried += 1
            try:
                link, sub = panel.add_client(
                    email, plan["gb"], plan["days"], order["telegram_id"],
                    inbound_id=plan.get("inbound_id"),
                    name=exact_service_name(order["service_name"]) or None)
            except Exception as exc:
                if not _name_rejected(exc):
                    raise
                last_exc = exc
                taken.add(email)
                if "invalid" in str(exc).lower():
                    break  # characters rejected; suffixing cannot help
                continue
            taken.add(email)
            return email, link, sub
    raise last_exc or RuntimeError("could not create panel client")


def deliver(conn, order, plan):
    # Re-read: the caller's row may be stale (already delivered, renamed,
    # or cancelled while a payment was in flight).
    fresh = conn.execute("SELECT * FROM orders WHERE id=?",
                         (order["id"],)).fetchone()
    if not fresh:
        raise ValueError("order not found")
    if fresh["status"] == "delivered":
        return
    cur = conn.execute(
        "UPDATE orders SET status='delivering', updated_at=? WHERE id=? "
        "AND (status IN ('approved','pending_approval') "
        "OR (status='delivering' AND updated_at<?))",
        (int(time.time()), order["id"], int(time.time()) - 300))
    conn.commit()
    if cur.rowcount == 0:
        row = conn.execute("SELECT status FROM orders WHERE id=?",
                           (order["id"],)).fetchone()
        if row and row["status"] in ("delivered", "delivering"):
            return  # another process is delivering / already delivered it
        raise ValueError(f"order not deliverable: {row['status'] if row else '?'}")
    try:
        _deliver_inner(conn, fresh, plan)
    except Exception:
        conn.rollback()  # un-mark manual stock / discount from a failed run
        row = conn.execute("SELECT status FROM orders WHERE id=?",
                           (order["id"],)).fetchone()
        if row and row["status"] == "delivering":
            restore = fresh["status"] if fresh["status"] in (
                "approved", "pending_approval") else "approved"
            conn.execute("UPDATE orders SET status=? WHERE id=?",
                         (restore, order["id"]))
            conn.commit()
        raise


def _deliver_inner(conn, order, plan):
    if order["status"] == "delivered":
        return
    if not plan:
        raise ValueError("plan missing")
    quantity = max(1, min(20, int(order["quantity"] or 1)))
    # Renewal: extend the original subscription.
    if order["kind"] == "renewal" and order["renew_of"]:
        original = conn.execute(
            "SELECT * FROM orders WHERE id=? AND telegram_id=? AND status='delivered'",
            (order["renew_of"], order["telegram_id"])).fetchone()
        if not original or not original["client_email"]:
            raise ValueError("original service missing")
        if not plan["days"] and (original["expires_at"] or 0) <= int(time.time()):
            # Volume top-up paid before expiry but approved after it:
            # extending to "now" would burn the payment for nothing.
            raise ValueError("service already expired; renew first")
        base = max(int(time.time()), (original["expires_at"] or 0) if original else 0)
        expires_at = base + plan["days"] * 86400
        if original and original["client_email"]:
            get_panel_for_order(conn, original).extend_client(
                original["client_email"], plan["gb"], expires_at,
                inbound_id=plan.get("inbound_id"),
                enable=not original["suspended"])
        if original:
            conn.execute("UPDATE orders SET expires_at=?, warned=0, warned_vol=0 WHERE id=?",
                         (expires_at, original["id"]))
        conn.execute(
            "UPDATE orders SET status='delivered', expires_at=?, panel_id=?, updated_at=? WHERE id=?",
            (expires_at, (original["panel_id"] or 0) if original else 0, int(time.time()), order["id"]))
        _consume_discount(conn, order)
        conn.commit()
        credit_referral(conn, order)
        credit_points(conn, order)
        try:
            send(order["telegram_id"],
                 f"✅ اشتراک شما تمدید شد؛ {plan['gb']} گیگ و {plan['days']} روز اضافه شد.\n"
                 "حجم باقی‌مانده قبلی‌ات هم سر جاش مونده و نسوخته ♻️")
            main_menu(conn, order["telegram_id"], order["telegram_id"])
        except Exception:
            pass
        return
    # Manual stock configs (inventory sale) take priority when available.
    panel = get_panel_for_plan(conn, plan)
    stock = conn.execute(
        "SELECT * FROM manual_stock WHERE plan_id=? AND used=0 ORDER BY id LIMIT ?",
        (order["plan_id"], quantity)).fetchall()
    links, subs, emails = [], [], []
    sub_link, email = "", ""
    expires_at = int(time.time() + plan["days"] * 86400)
    try:
        if len(stock) < quantity and not panel.configured:
            raise RuntimeError("panel is not configured")
        if len(stock) >= quantity:
            for item in stock:
                cur = conn.execute(
                    "UPDATE manual_stock SET used=1, order_id=? "
                    "WHERE id=? AND used=0", (order["id"], item["id"]))
                if cur.rowcount == 0:
                    raise RuntimeError("manual stock was just taken")
                links.append(item["config"])
        else:
            # Names already live on this panel (legacy panel_id=0 rows
            # belong to the default panel) cannot be reused verbatim.
            if panel.panel_id:
                taken = {r[0] for r in conn.execute(
                    "SELECT client_email FROM orders WHERE status='delivered' "
                    "AND client_email IS NOT NULL AND client_email!='' "
                    "AND panel_id IN (?,0)", (panel.panel_id,))}
            else:
                taken = {r[0] for r in conn.execute(
                    "SELECT client_email FROM orders WHERE status='delivered' "
                    "AND client_email IS NOT NULL AND client_email!=''")}
            for index in range(quantity):
                email, link, sub = _add_client_exact(
                    conn, panel, order, plan, index, taken)
                links.append(link)
                emails.append(email)
                subs.append(sub or "")
            sub_link = subs[0] if subs else ""
            email = emails[0] if emails else ""
        conn.execute(
            "UPDATE orders SET status='delivered', config_link=?, sub_link=?, client_email=?, expires_at=?, panel_id=?, updated_at=? WHERE id=?",
            ("\n".join(links), sub_link, email, expires_at,
             panel.panel_id, int(time.time()), order["id"]),
        )
        _consume_discount(conn, order)
        # Extra bulk units get their own delivered order rows so each client
        # stays tracked (usage/suspend/delete/expiry) in «سرویس‌های من».
        for i, extra_email in enumerate(emails[1:], start=1):
            conn.execute(
                "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,service_name,"
                "config_link,sub_link,client_email,expires_at,panel_id,created_at,updated_at,"
                "warned,warned_vol) "
                "VALUES(?,?,0,'delivered','purchase',?,?,?,?,?,?,?,2,1)",
                (order["gift_to"] or order["telegram_id"], order["plan_id"],
                 order["service_name"], links[i] if i < len(links) else "",
                 subs[i] if i < len(subs) else "", extra_email, expires_at,
                 panel.panel_id, int(time.time()), int(time.time())))
        conn.commit()
    except Exception:
        # A failure part-way through a bulk order must not leave free
        # orphan clients on the panel (the caller refunds / retries),
        # nor consume manual stock for a delivery that never happened.
        for created in emails:
            try:
                panel.delete_client(created)
            except Exception:
                pass
        conn.rollback()
        raise
    subs = [x for x in subs if x]
    credit_referral(conn, order)
    credit_points(conn, order)
    buyer_id = order["telegram_id"]
    if order["gift_to"]:
        conn.execute("UPDATE orders SET telegram_id=?, gift_to=NULL WHERE id=?",
                     (order["gift_to"], order["id"]))
        conn.commit()
        order = conn.execute("SELECT * FROM orders WHERE id=?", (order["id"],)).fetchone()
        try:
            send(buyer_id, "🎁 پرداخت انجام شد و سرویس برای دوستت ارسال شد.")
        except Exception:
            pass
    name = order["service_name"] or f"سرویس #{order['id']}"
    try:
        if subs:
            all_subs = "\n".join(
                f"<code>{html.escape(x)}</code>" for x in subs)
            caption = (f"✅ <b>اشتراک شما فعال شد</b>\n━━━━━━━━━━━━━━\n"
                       f"💎 {html.escape(name)}\n📦 {plan['gb']:g} گیگ — {plan['days']} روز\n"
                       f"━━━━━━━━━━━━━━\n🔗 <b>لینک اشتراک</b> 👇 روش بزن تا کپی بشه\n"
                       f"{all_subs}")
            if len(caption) > 1000:
                send(order["telegram_id"], caption, parse_mode="HTML")
                send_qr(order["telegram_id"], subs[0],
                        "📷 کیو آر کد لینک اشتراک", title=name)
            elif not send_qr(order["telegram_id"], subs[0], caption,
                             parse_mode="HTML", title=name):
                send(order["telegram_id"], caption, parse_mode="HTML")
        else:
            send_long(order["telegram_id"],
                      "✅ اشتراک شما فعال شد.\n\nکانفیگ:\n" + "\n\n".join(links))
    except Exception:
        pass  # provisioned already; a notify failure must not refund/retry
    if order["plan_id"] == "trial":
        report_event(conn, f"🎁 تست رایگان فعال شد\nکاربر: {order['telegram_id']}", category="trial")
    elif order["amount"]:
        report_event(conn, f"💰 فروش جدید #{order['id']}\n"
                           f"کاربر: {order['telegram_id']}\nمبلغ: {order['amount']:,} تومان",
                     category="sales")
    try:
        main_menu(conn, order["telegram_id"], order["telegram_id"])
    except Exception:
        pass


# ---------------------------------------------------------------- shop features
def user_row(conn, telegram_id):
    return conn.execute("SELECT * FROM users WHERE telegram_id=?", (telegram_id,)).fetchone()


def is_banned(conn, telegram_id):
    row = user_row(conn, telegram_id)
    return bool(row and row["banned"] and not is_admin(telegram_id))


def credit_referral(conn, order):
    """Pay the inviter's commission once per order, ever.

    Idempotent via orders.referral_credited: approve/stars/wallet
    paths and deliver() may all reach here for the same order.
    Reseller purchases earn no commission (as the referral menu says),
    and a disabled referral program pays nothing.
    """
    if not setting_on(conn, "referral_enabled"):
        return
    if not order["amount"] or order["amount"] <= 0:
        return
    if order["kind"] in ("wallet_charge", "trial", "manual"):
        return  # commission is on purchases, not on wallet top-ups
    try:
        percent = float(get_setting(conn, "referral_percent") or 0)
    except ValueError:
        percent = 0
    percent = min(100, max(0, percent))
    if percent <= 0:
        return
    buyer = user_row(conn, order["telegram_id"])
    if not buyer or not buyer["referred_by"] or buyer["is_reseller"]:
        return
    referrer_id = buyer["referred_by"]
    if referrer_id == order["telegram_id"]:
        return
    referrer = user_row(conn, referrer_id)
    if not referrer or referrer["banned"]:
        return
    commission = int(order["amount"] * percent / 100)
    if commission <= 0:
        return
    cur = conn.execute(
        "UPDATE orders SET referral_credited=1 WHERE id=? "
        "AND COALESCE(referral_credited,0)=0", (order["id"],))
    if cur.rowcount == 0:
        conn.rollback()
        return  # already credited for this order
    conn.execute("UPDATE users SET balance=balance+?, "
                 "referral_earned=COALESCE(referral_earned,0)+? WHERE telegram_id=?",
                 (commission, commission, referrer_id))
    conn.commit()
    try:
        send(referrer_id,
             f"🎁 پورسانت دعوت: {commission:,} تومان به کیف پولت اضافه شد.")
    except Exception:
        pass


def credit_points(conn, order):
    """Loyalty points (1 per 10,000 Toman), once per paid order."""
    if not order["amount"] or order["amount"] <= 0:
        return
    if order["kind"] in ("wallet_charge", "trial", "manual"):
        return
    points = int(order["amount"]) // 10000
    if points <= 0:
        return
    cur = conn.execute(
        "UPDATE orders SET points_credited=1 WHERE id=? "
        "AND COALESCE(points_credited,0)=0", (order["id"],))
    if cur.rowcount == 0:
        conn.rollback()
        return
    conn.execute("UPDATE users SET points=COALESCE(points,0)+? "
                 "WHERE telegram_id=?", (points, order["telegram_id"]))
    conn.commit()


def effective_price(conn, telegram_id, plan):
    row = user_row(conn, telegram_id)
    price = max(0, int(plan["price"] or 0))
    if row and row["is_reseller"]:
        try:
            percent = float(get_setting(conn, "reseller_percent") or 0)
        except ValueError:
            percent = 0
        percent = min(100, max(0, percent))
        price = int(price * (100 - percent) / 100)
    return max(0, price)


def recalc_order_amount(conn, order):
    plan = get_plans(conn).get(order["plan_id"])
    if not plan:
        return order
    qty = max(1, min(20, int(order["quantity"] or 1)))
    amount = effective_price(conn, order["telegram_id"], plan) * qty
    if order["discount_code"]:
        discount = conn.execute("SELECT * FROM discounts WHERE code=? AND active=1",
                                (order["discount_code"],)).fetchone()
        if discount:
            percent = min(100, max(0, int(discount["percent"] or 0)))
            amount = int(amount * (100 - percent) / 100)
        else:
            # Code deleted/deactivated after it was applied: do not
            # keep showing it at checkout while charging full price.
            conn.execute("UPDATE orders SET discount_code=NULL WHERE id=?",
                         (order["id"],))
    amount = max(0, amount)
    conn.execute("UPDATE orders SET amount=? WHERE id=?", (amount, order["id"]))
    conn.commit()
    return conn.execute("SELECT * FROM orders WHERE id=?", (order["id"],)).fetchone()


def checkout_text(conn, order, plan):
    balance = (user_row(conn, order["telegram_id"]) or {"balance": 0})["balance"] or 0
    lang = user_lang(conn, order["telegram_id"])
    if lang == "en":
        text = (f"🧾 Order #{order['id']}\n{plan_text(plan, lang)}\n"
                f"Quantity: {order['quantity'] or 1}\n"
                f"Amount due: {order['amount']:,} Toman\n"
                f"Wallet balance: {balance:,} Toman")
        if order["discount_code"]:
            text += f"\nDiscount code: {order['discount_code']}"
        return text
    text = (f"🧾 سفارش #{order['id']}\n{plan_text(plan)}\n"
            f"تعداد: {order['quantity'] or 1}\n"
            f"مبلغ قابل پرداخت: {order['amount']:,} تومان\n"
            f"موجودی کیف پول: {balance:,} تومان")
    if order["discount_code"]:
        text += f"\nکد تخفیف: {order['discount_code']}"
    return text


def show_checkout(conn, chat_id, order):
    plan = get_plans(conn).get(order["plan_id"])
    lang = user_lang(conn, order["telegram_id"])
    en = lang == "en"
    if not plan:
        # Plan was deleted after the order was created; checkout_text
        # would crash on the missing plan fields.
        send(chat_id, STRINGS[lang]["plan_unavailable"])
        main_menu(conn, chat_id, order["telegram_id"])
        return
    amount = max(0, order["amount"] or 0)
    methods = []
    if amount > 0 and get_setting(conn, "card_number"):
        methods.append(btn("💳 Card-to-card payment" if en else "💳 پرداخت کارت‌به‌کارت",
                           f"pay_card:{order['id']}"))
    if amount == 0 or setting_on(conn, "wallet_enabled"):
        methods.append(btn("👛 Pay with wallet" if en else "👛 پرداخت با کیف پول",
                           f"pay_wallet:{order['id']}"))
    methods.append(btn("🏷 Discount code" if en else "🏷 کد تخفیف",
                       f"discount:{order['id']}"))
    if amount > 0 and expected_stars(conn, amount):
        methods.append(btn("⭐ Pay with Stars" if en else "⭐ پرداخت با استارز",
                           f"pay_stars:{order['id']}"))
    if amount > 0 and any(crypto_addr(conn, k) for k, _ in CRYPTOS):
        methods.append(btn("₿ Pay with crypto" if en else "₿ پرداخت با ارز دیجیتال",
                           f"pay_crypto:{order['id']}"))
    rows = [methods[i:i + 2] for i in range(0, len(methods), 2)]
    if zarinpal_configured(conn) and (order["amount"] or 0) > 0:
        rows.append([btn("💳 Online payment (Zarinpal)" if en
                         else "💳 پرداخت آنلاین (زرین‌پال)",
                         f"pay_zarinpal:{order['id']}")])
    rows += [
        *([] if order["kind"] == "renewal" else [
            [btn(f"🔢 Quantity: {order['quantity'] or 1}"
                 if en else
                 f"🔢 تعداد: {order['quantity'] or 1}",
                 f"qty:{order['id']}")],
            [btn(("🎁 Gift to a friend" if en else "🎁 هدیه به دوست")
                 + (f": {order['gift_to']}" if order["gift_to"] else ""),
                 f"gift_to:{order['id']}")]]),
        [btn(("✏️ Config name: " if en else "✏️ اسم کانفیگ: ")
             + (order["service_name"] or ("default" if en else "پیش‌فرض")),
             f"config_name:{order['id']}")],
        [btn("❌ Cancel order" if en else "❌ لغو سفارش",
             f"cancel_order:{order['id']}")],
    ]
    send(chat_id, checkout_text(conn, order, plan), rows)


def card_instructions(conn, chat_id, order, title):
    en = user_lang(conn, order["telegram_id"]) == "en"
    rows = ([[btn("❌ Cancel order" if en else "❌ لغو سفارش",
                  f"cancel_order:{order['id']}")],
             [btn(STRINGS["en" if en else "fa"]["back"], "home")]]
            if order["kind"] == "wallet_charge" else None)
    title_en = {"سفارش": "Order", "شارژ کیف پول": "Wallet top-up"}.get(title, title)
    card = get_setting(conn, "card_number")
    holder = get_setting(conn, "card_holder")
    import html as _h
    if not card:
        send(chat_id,
             "💳 Card payment is not set up yet; please contact support."
             if en else
             "💳 شماره کارت هنوز تنظیم نشده است؛ با پشتیبانی هماهنگ کنید.", rows)
        return
    if en:
        holder_text = f"\nCard holder: {holder}" if holder else ""
        send(chat_id,
             f"🧾 {_h.escape(str(title_en))} #{order['id']}\n"
             f"Transfer {order['amount']:,} Toman to this card:\n"
             f"<code>{_h.escape(str(card))}</code>{_h.escape(holder_text)}\n"
             "👆 Tap the card number to copy it.\n\n"
             "Then send the receipt photo here.", rows, parse_mode="HTML")
        return
    holder_text = f"\nبه نام: {holder}" if holder else ""
    send(chat_id,
         f"🧾 {_h.escape(str(title))} #{order['id']}\nمبلغ {order['amount']:,} تومان را به این کارت واریز کنید:\n"
         f"<code>{_h.escape(str(card))}</code>{_h.escape(holder_text)}\n"
         "👆 روی شماره کارت بزنید تا کپی شود.\n\nسپس عکس رسید را همین‌جا ارسال کنید.",
         rows, parse_mode="HTML")


def expected_stars(conn, amount_toman):
    try:
        rate = float(get_setting(conn, "stars_rate") or 0)
    except (TypeError, ValueError):
        rate = 0
    if rate <= 0 or amount_toman <= 0:
        return 0
    import math as _math
    return max(1, _math.ceil(amount_toman / rate))


def refund_stars(user_id, charge_id):
    if not charge_id:
        return False
    try:
        tg("refundStarPayment", user_id=user_id,
           telegram_payment_charge_id=charge_id)
        return True
    except Exception as exc:
        print(f"stars refund failed: {exc}")
        return False


def send_stars_invoice(chat_id, amount_toman, payload, title):
    conn = db()
    try:
        stars = expected_stars(conn, amount_toman)
    finally:
        conn.close()
    if not stars or amount_toman > 10**12:
        send(chat_id, "پرداخت استارز فعلاً فعال نیست.")
        return None
    title = str(title)[:32]
    try:
        return tg("sendInvoice", chat_id=chat_id, title=title,
                  description=f"پرداخت {amount_toman:,} تومان با {stars} استارز تلگرام"[:255],
                  payload=payload, currency="XTR",
                  prices=[{"label": title, "amount": stars}])
    except Exception as exc:
        print(f"stars invoice failed: {exc}")
        try:
            send(chat_id, "پرداخت استارز فعلاً ممکن نیست؛ روش دیگری را انتخاب کنید.")
        except Exception:
            pass
        return None


def wallet_menu(conn, chat_id, user_id):
    row = dict(user_row(conn, user_id) or {})
    balance = row.get("balance") or 0
    points = row.get("points") or 0
    if user_lang(conn, user_id) == "en":
        send_inline(chat_id,
             f"👝 Wallet\n━━━━━━━━━━━━━━\n💰 Balance: {balance:,} Toman\n🏆 Loyalty points: {points} (100 points = 10,000 Toman)\n➖➖➖➖➖➖\n"
             "🫱 Choose a top-up method below 🫲",
             [[btn("⭐ Stars (no fee)", "wallet_stars", "primary"),
               btn("₿ Crypto (no fee)", "wallet_crypto")],
              [btn("💳 Card-to-card", "wallet_charge", "primary"),
               btn("🏆 Convert points to balance", "points_convert")],
              [btn("💼 Activate reseller", "reseller_request")],
              [btn(STRINGS["en"]["back"], "home")]])
        return
    send_inline(chat_id,
         f"👝 کیف‌پول\n━━━━━━━━━━━━━━\n💰 موجودی: {balance:,} تومان\n🏆 امتیاز وفاداری: {points} (هر ۱۰۰ امتیاز = ۱۰,۰۰۰ تومان)\n➖➖➖➖➖➖\n"
         "🫱 برای شارژ حساب یکی از گزینه‌های زیر رو انتخاب کنید 🫲",
         [[btn("⭐ استارز (بدون کارمزد)", "wallet_stars", "primary"),
           btn("₿ ارز دیجیتال (بدون کارمزد)", "wallet_crypto")],
          [btn("💳 کارت به کارت", "wallet_charge", "primary"),
           btn("🏆 تبدیل امتیاز به موجودی", "points_convert")],
          [btn("💼 فعال‌سازی نمایندگی", "reseller_request")],
          [btn(STRINGS["fa"]["back"], "home")]])

def referral_menu(conn, chat_id, user_id):
    bot_username = get_setting(conn, "bot_username").lstrip("@")
    invited = conn.execute("SELECT COUNT(*) c FROM users WHERE referred_by=?",
                           (user_id,)).fetchone()["c"]
    percent = get_setting(conn, "referral_percent") or "10"
    row = dict(user_row(conn, user_id) or {})
    earned = row.get("referral_earned") or 0
    balance = row.get("balance") or 0
    withdrawable = min(earned, balance)
    try:
        rate = float(get_setting(conn, "stars_rate") or 4427)
    except ValueError:
        rate = 4427
    if rate <= 0 or rate != rate or rate == float("inf"):
        rate = 4427
    stars = int(withdrawable // rate) if rate else 0
    remaining = max(0, int(50 * rate) - withdrawable)
    en = user_lang(conn, user_id) == "en"
    if bot_username:
        link = f"t.me/{bot_username}?start=ref_{user_id}"
    elif en:
        link = "Invite link activates once the bot username is set"
    else:
        link = "لینک دعوت بعد از تنظیم یوزرنیم ربات فعال می‌شود"
    if en:
        send_inline(chat_id,
             f"🔳 Bot link:\n{link}\n\n"
             f"👥 Invited: {invited}\n"
             f"💰 Total earned: {earned:,} Toman\n"
             f"💳 Withdrawable: {withdrawable:,} Toman\n"
             f"⭐ About {stars} Stars (1 Star ≈ {int(rate):,} Toman)\n"
             f"⏳ {remaining:,} Toman left to the minimum withdrawal (50 ⭐)\n\n"
             "📜 Terms\n"
             f"• When someone who joined directly with your link buys with "
             f"real money, {percent}% lands in your wallet (one level only).\n"
             "• Reseller purchases do not count.\n"
             "• No reward for free trials or wallet top-ups.\n"
             "• From 50 ⭐ up, earnings can be withdrawn as Telegram Stars "
             "at the current rate while they sit in your wallet.\n"
             "• The program may stop; money already earned stays in your wallet.",
             [[btn("📩 Invite banner", "referral_banner")],
              [btn(STRINGS["en"]["back"], "home")]])
        return
    send_inline(chat_id,
         f"🔳 لینک ربات:\n{link}\n\n"
         f"👥 دعوت‌شده‌ها: {invited} نفر\n"
         f"💰 کل درآمد: {earned:,} تومان\n"
         f"💳 قابل برداشت: {withdrawable:,} تومان\n"
         f"⭐ حدود {stars} استارز (هر استارز ≈ {int(rate):,} تومان)\n"
         f"⏳ {remaining:,} تومان دیگه تا حداقل برداشت (۵۰ ⭐) مونده\n\n"
         "📜 شرایط\n"
         f"• هر وقت کسی که مستقیم با لینک تو اومده با پول واقعی خرید کنه، "
         f"{percent} درصدش به کیف‌پولت میاد (فقط یک سطح).\n"
         "• پرداخت نماینده‌ها حساب نمیشه.\n"
         "• برای تست رایگان و شارژ کیف پول پاداشی نیست.\n"
         "• پول زیرمجموعه‌گیری تا وقتی توی کیف‌پولته، از ۵۰ ⭐ به بالا با قیمت روز "
         "به استارز تلگرام برداشت میشه.\n"
         "• برنامه ممکنه متوقف بشه؛ پولی که گرفتی توی کیف‌پولت می‌مونه.",
         [[btn("📩 بنر دعوت", "referral_banner")],
          [btn(STRINGS["fa"]["back"], "home")]])


def expiry_warnings(conn):
    if not setting_on(conn, "renewal_reminders_enabled"):
        return
    now = int(time.time())
    last = _state_int(conn, "last_warn_check")
    if now - last < 3600:
        return
    set_state(conn, "last_warn_check", now)
    # warned: 0 -> first reminder at <=3 days (with discount code),
    #         1 -> second reminder at <=1 day, 2 -> done.
    rows = conn.execute(
        "SELECT * FROM orders WHERE status='delivered' AND expires_at IS NOT NULL "
        "AND kind NOT IN ('renewal','wallet_charge') "
        "AND warned<2 AND expires_at < ?", (now + 3 * 86400,)).fetchall()
    for order in rows:
        try:
            warned = int(order["warned"] or 0)
            if warned == 1 and order["expires_at"] > now + 86400:
                continue  # second reminder only inside the last day
            stage = warned + 1
            if order["expires_at"] <= now:
                text = f"⏰ اشتراک سفارش #{order['id']} تمام شد."
            else:
                days = max(1, (order["expires_at"] - now) // 86400)
                text = f"⏰ اشتراک سفارش #{order['id']} حدود {days} روز دیگر تمام می‌شود."
            code = None
            if warned == 0:
                # Regenerate on collision: telling the user a code that
                # belongs to someone else (owner-bound) is a dead code.
                for _ in range(5):
                    code = "RENEW" + secrets.token_hex(4).upper()
                    cur = conn.execute(
                        "INSERT INTO discounts(code,percent,max_uses,used,active,owner_id) "
                        "VALUES(?,10,1,0,1,?) ON CONFLICT(code) DO NOTHING",
                        (code, order["telegram_id"]))
                    if cur.rowcount:
                        break
                    code = None
                conn.commit()
                if code:
                    text += f"\n🎁 برای تمدید کد تخفیف ۱۰٪ داری: {code}"
            try:
                send(order["telegram_id"], text,
                     [[btn(f"🔁 تمدید #{order['id']}", f"renew:{order['id']}")],
                      [btn("⬅️ بازگشت", "home")]])
            except Exception:
                # Warning never arrived: remove the unseen code so a
                # retry does not leave a pile of valid codes behind.
                if code:
                    conn.execute("DELETE FROM discounts WHERE code=? AND used=0",
                                 (code,))
                    conn.commit()
                raise
            conn.execute("UPDATE orders SET warned=? WHERE id=?",
                         (stage, order["id"]))
            conn.commit()
        except Exception:
            pass
    rows = conn.execute(
        "SELECT * FROM orders WHERE status='delivered' AND warned_vol=0 "
        "AND kind NOT IN ('renewal','wallet_charge') AND expires_at>? "
        "AND client_email IS NOT NULL AND client_email!=''", (now,)).fetchall()
    for order in rows:
        try:
            traffic = get_panel_for_order(conn, order).client_traffic(order["client_email"]) or {}
        except Exception:
            continue
        total = traffic.get("total") or 0
        used = (traffic.get("up") or 0) + (traffic.get("down") or 0)
        if total and total - used < max(total * 0.1, GB):
            conn.execute("UPDATE orders SET warned_vol=1 WHERE id=?", (order["id"],))
            conn.commit()
            try:
                send(order["telegram_id"],
                     f"📊 حجم سفارش #{order['id']} رو به اتمام است؛ "
                     f"حدود {(total-used)/GB:.1f} گیگ باقی مانده.",
                     [[btn(f"🔁 تمدید #{order['id']}", f"renew:{order['id']}")],
                      [btn("⬅️ بازگشت", "home")]])
            except Exception:
                pass


# ---------------------------------------------------------------- admin panel
ADMIN_PROMPTS = {
    "card_number": "شماره کارت ۱۶ رقمی را بفرست:",
    "card_holder": "نام صاحب کارت را بفرست:",
    "shop_name": "اسم فروشگاه را بفرست:",
    "support_username": "یوزرنیم پشتیبانی را بفرست (مثلاً @support):",
    "channel_username": "یوزرنیم کانال را بفرست (مثلاً @mychannel).\nبات باید در کانال ادمین باشد تا عضویت مشتری‌ها بررسی شود. برای حذف کانال بنویس: حذف",
    "panel_url": "آدرس پنل سنایی را کامل بفرست، مثلاً:\nhttps://panel.example.com:2053/basepath",
    "panel_username": "یوزرنیم پنل سنایی را بفرست:",
    "panel_password": "رمز پنل سنایی را بفرست.\n⚠️ بعد از ارسال، پیامت را از چت حذف کن.",
    "panel_api_token": "توکن API پنل را بفرست (اگر رمز پنل را دادی، این لازم نیست). برای حذف بنویس: حذف",
    "panel_inbound_id": "شماره اینباند پنل را بفرست (مثلاً 1):",
    "config_host": "دامنه یا IP داخل کانفیگ مشتری را بفرست (مثلاً vpn.example.com):",
    "sub_base_url": "آدرس پایه لینک اشتراک را بفرست، مثلاً:\nhttps://vpn.example.com:2096/sub\nبرای حذف بنویس: حذف",
    "trial": "حجم و زمان اکانت تست را این‌طور بفرست:\nحجم گیگ | روز\nمثلاً: 0.5 | 1",
    "plan_add": "پلن جدید را این‌طور بفرست:\nعنوان | حجم گیگ | روز | قیمت تومان | شماره اینباند (اختیاری)\nمثلاً: پلن ماهانه | 50 | 30 | 149000",
    "referral_percent": "درصد پورسانت دعوت را بفرست (مثلاً 10):",
    "extra_inbound_ids": "شماره اینباندهای اضافه ساب را با کاما بفرست تا کانفیگ همه‌شان توی یک لینک ساب بیاید:\nمثلاً: 13,15,16\nبرای حذف همه بنویس: حذف",
    "discount_add": "کد تخفیف را این‌طور بفرست:\nکد | درصد | حداکثر استفاده (0 یعنی نامحدود)\nمثلاً: OFF10 | 10 | 100",
    "user_manage": "آیدی عددی کاربر را بفرست تا اطلاعاتش را ببینی.\nبرای تغییر موجودی این‌طور بفرست: آیدی | مبلغ (منفی یعنی کم کردن)",
    "manual_service": "ساخت سرویس دستی برای مشتری:\nآیدی عددی مشتری | حجم گیگ | روز\nمثلاً: 123456789 | 50 | 30",
    "broadcast": "متن پیام همگانی را بفرست تا برای همه کاربران ارسال شود:",
    "ban": "آیدی عددی کاربر را بفرست تا مسدود یا آزاد شود:",
    "reseller_percent": "درصد تخفیف نماینده را بفرست (مثلاً 20):",
    "price_per_gb": "قیمت هر گیگ (حجم اضافه و سرویس دلخواه) را به تومان بفرست (مثلاً 5000):",
    "order_search": "شماره سفارش یا آیدی عددی مشتری را بفرست:",
    "crypto_wallet": "آدرس کیف پول ارز دیجیتال را بفرست (مثلاً آدرس USDT):\nبرای حذف بنویس: حذف",
    "crypto_network": "نام ارز و شبکه را بفرست، مثلاً:\nUSDT (TRC20)",
    "stars_rate": "نرخ هر استارز به تومان را بفرست، مثلاً: 4427",
    "reseller": "آیدی عددی کاربر را بفرست تا نماینده شود یا نمایندگی‌اش برداشته شود:",
    "add_balance": "این‌طور بفرست:\nآیدی کاربر | مبلغ تومان\nمثلاً: 123456789 | 100000",
    "gift_add": "کد هدیه را این‌طور بفرست:\nکد | مبلغ تومان | حداکثر استفاده\nمثلاً: GIFT50 | 50000 | 10",
    "manual_stock": "خط اول آیدی پلن و خط‌های بعد هر کدام یک کانفیگ دستی:\nplan1\nvless://...\nvless://...",
    "user_info": "آیدی عددی کاربر را بفرست:",
    "welcome_text": "متن خوش‌آمدگویی منوی اصلی را بفرست:",
    "rules_text": "متن قوانین خرید را بفرست:",
    "min_charge": "حداقل مبلغ شارژ کیف پول را به تومان بفرست:",
    "panel_add": "پنل جدید را این‌طور بفرست:\nنام | آدرس پنل | یوزرنیم | رمز | اینباند | اینباندهای اضافی (اختیاری، مثل 13,15)\nمثلاً: پنل آلمان | https://panel.example.com:2053/base | admin | رمز | 2 | 13,15\n⚠️ بعد از ارسال، پیامت را از چت حذف کن.",
    "zarinpal_merchant_id": "مرچنت‌آیدی زرین‌پال را بفرست.\nبرای حذف بنویس: حذف",
    "public_base_url": "آدرس عمومی (HTTPS) را بفرست، مثلاً:\nhttps://panel.example.com\nبدون اسلش آخر؛ مینی‌اپ روی /app و کال‌بک زرین‌پال روی /zarinpal/callback همین آدرس است.\nبرای حذف بنویس: حذف",
}


CRYPTOS = [
    ("usdt_trc20", "🔴 USDT (TRC20) - تتر"),
    ("usdt_bep20", "🟡 USDT (BEP20) - تتر"),
    ("usdt_polygon", "🟣 USDT (Polygon) - تتر"),
    ("trx", "🔴 TRX - ترون"), ("doge", "🟡 DOGE - دوج‌کوین"),
    ("ltc", "🔵 LTC - لایت‌کوین"),
    ("sol", "⚫ SOL - سولانا"), ("xrp", "⚫ XRP - ریپل"),
    ("bnb", "🟡 BNB (BEP20) - بایننس‌کوین"),
    ("ton", "💎 Gram (TON) - گرام (تون)"),
]


def crypto_addr(conn, key):
    if key not in dict(CRYPTOS):
        return ""
    value = get_setting(conn, f"crypto_{key}")
    if not value and key == "usdt_trc20":
        # Legacy fallback only when the per-coin setting was never
        # written; an explicit empty row means the admin deleted the
        # address and it must not revive from the legacy wallet.
        row = conn.execute("SELECT value FROM settings WHERE key=?",
                           (f"crypto_{key}",)).fetchone()
        if row is None:
            value = get_setting(conn, "crypto_wallet")
    return value


def masked(value):
    return "تنظیم شده ✅" if value else "تنظیم نشده ❌"


def admin_menu(conn, chat_id):
    panel = Panel(conn)
    channel = get_setting(conn, "channel_username")
    card = get_setting(conn, "card_number")
    text = (
        "⚙️ تنظیمات مدیریت\n━━━━━━━━━━━━━━\n"
        f"🏪 فروشگاه: {get_setting(conn, 'shop_name')}\n"
        f"💳 شماره کارت: {card or 'تنظیم نشده ❌'}\n"
        f"👤 صاحب کارت: {get_setting(conn, 'card_holder') or '—'}\n"
        f"📣 کانال: {'@' + channel.lstrip('@') if channel else 'تنظیم نشده ❌'}\n"
        f"💬 پشتیبانی: {get_setting(conn, 'support_username') or '—'}\n"
        f"🖥 پنل سنایی: {'متصل‌پذیر ✅' if panel.configured else 'ناقص ❌'}"
        f" (اینباند {panel.inbound_id or '—'}) — {len(list_panels(conn))} پنل\n"
        f"🎁 اکانت تست: {get_setting(conn, 'trial_gb')} گیگ / {get_setting(conn, 'trial_days')} روز\n"
        f"₿ ارز دیجیتال: {masked(any(crypto_addr(conn, k) for k, _ in CRYPTOS))}"
        f" ({get_setting(conn, 'crypto_network')})\n"
        f"⭐ نرخ استارز: {get_setting(conn, 'stars_rate')} تومان\n"
        f"💳 زرین‌پال: {masked(get_setting(conn, 'zarinpal_merchant_id'))}"
        f" ({'روشن' if setting_on(conn, 'zarinpal_enabled') else 'خاموش'})\n"
        f"🌐 آدرس عمومی: {public_base_url(conn) or 'تنظیم نشده ❌'}\n"
        f"📱 مینی‌اپ: {'روشن' if setting_on(conn, 'miniapp_enabled') else 'خاموش'}"
        f" | ⏰ یادآوری تمدید: {'روشن' if setting_on(conn, 'renewal_reminders_enabled') else 'خاموش'}\n"
        f"👥 گروه گزارش: {'متصل ✅' if get_setting(conn, 'report_chat_id') else 'متصل نیست ❌'}"
    )
    rows = [
        [btn("💳 شماره کارت", "adm:card_number"), btn("👤 صاحب کارت", "adm:card_holder")],
        [btn("📣 اتصال کانال", "adm:channel_username"), btn("💬 پشتیبانی", "adm:support_username")],
        [btn("🖥 پنل‌ها", "adm:panels")],
        [btn("🧪 تست اتصال پنل", "adm:test_panel"), btn("🎁 حجم/زمان تست", "adm:trial")],
        [btn("📦 مدیریت پلن‌ها (حجم و زمان)", "adm:plans")],
        [btn("🏪 اسم فروشگاه", "adm:shop_name")],
        [btn("📊 آمار فروش", "adm:stats"), btn("🧾 سفارش‌های در انتظار", "adm:pending")],
        [btn("🏷 کدهای تخفیف", "adm:discounts"), btn("🎁 کدهای هدیه", "adm:gifts")],
        [btn("🌐 وضعیت سرورها", "server_status")],
        [btn("₿ آدرس‌های ارز دیجیتال", "adm:cryptos"),
         btn("🌐 شبکه ارز دیجیتال", "adm:crypto_network")],
        [btn("⭐ نرخ استارز", "adm:stars_rate"),
         btn("🎁 پورسانت دعوت", "adm:referral_percent")],
        [btn("📢 پیام همگانی", "adm:broadcast"), btn("🚫 مسدود/آزاد کردن کاربر", "adm:ban")],
        [btn("👤 مدیریت کاربر", "adm:user_manage"), btn("🛠 ساخت سرویس دستی", "adm:manual_service")],
        [btn("👥 لیست مشتری‌ها", "adm:customers"), btn("🔍 جستجوی سفارش", "adm:order_search")],
        [btn("💼 درصد نمایندگی", "adm:reseller_percent"), btn("💰 قیمت هر گیگ", "adm:price_per_gb")],
        [btn("💾 بکاپ دیتابیس", "adm:backup"),
         btn("♻️ بازیابی بکاپ", "adm:restore", "danger")],
        [btn("👥 گروه گزارش و تاپیک‌ها", "adm:report_group")],
        [btn("💳 مرچنت زرین‌پال", "adm:zarinpal_merchant_id"),
         btn("🌐 آدرس عمومی", "adm:public_base_url")],
        [btn("💳 زرین‌پال: خاموش کن" if setting_on(conn, "zarinpal_enabled")
             else "💳 زرین‌پال: روشن کن", "adm:toggle_zarinpal"),
         btn("📱 مینی‌اپ: خاموش کن" if setting_on(conn, "miniapp_enabled")
             else "📱 مینی‌اپ: روشن کن", "adm:toggle_miniapp")],
        [btn("⏰ یادآوری تمدید: خاموش کن"
             if setting_on(conn, "renewal_reminders_enabled")
             else "⏰ یادآوری تمدید: روشن کن", "adm:toggle_reminders")],
        [btn("⬅️ بازگشت به منو", "home")],
    ]
    send(chat_id, text, rows)


def report_group_menu(conn, chat_id):
    group = get_setting(conn, "report_chat_id")
    ready = [title for key, title in REPORT_TOPICS.items()
             if get_setting(conn, f"report_topic_{key}")]
    if group:
        status = f"✅ گروه گزارش متصل است ({len(ready)}/{len(REPORT_TOPICS)} تاپیک آماده)"
    else:
        status = "❌ هنوز گروه گزارشی متصل نشده است."
    text = (
        "👥 گروه گزارش و تاپیک‌ها\n━━━━━━━━━━━━━━\n"
        f"{status}\n\n"
        "📖 راهنمای اتصال قدم‌به‌قدم:\n"
        "۱. توی تلگرام یک گروه جدید بساز (مثلاً «گزارش‌های فروشگاه»).\n"
        "۲. همین ربات را به گروه اضافه کن.\n"
        "۳. روی اسم گروه بزن ← «ویرایش» ← «موضوع‌ها» (Topics) را روشن کن.\n"
        "۴. ربات را ادمین گروه کن و حتماً دسترسی «مدیریت موضوع‌ها» "
        "(Manage Topics) را بهش بده.\n"
        "۵. خودت (ادمین ربات) داخل همان گروه این دستور را بفرست:\n/setreport\n"
        "۶. ربات خودش هر ۱۱ تاپیک را می‌سازد و پیام «✅ گروه گزارش ثبت شد» "
        "می‌فرستد؛ یعنی تمام شد.\n\n"
        "⚠️ اگر تاپیک‌ها ساخته نشدند: موضوع‌ها را روشن کن، دسترسی مدیریت "
        "موضوع‌ها را به ربات بده و دوباره داخل گروه /setreport بزن؛ "
        "تاپیک‌های قبلی دوباره ساخته نمی‌شوند.\n"
        "برای تست، بعد از اتصال دکمه «🧪 ارسال گزارش تستی» زیر همین پیام را بزن.\n\n"
        "هر گزارش به تاپیک خودش می‌رود (رسید پرداخت‌ها فقط در «🧾 پرداخت‌ها»):\n"
        + "\n".join(REPORT_TOPICS.values())
    )
    rows = []
    if group:
        rows.append([btn("🧪 ارسال گزارش تستی", "adm:report_test", "success")])
        rows.append([btn("🔌 قطع اتصال گروه", "adm:report_disconnect", "danger")])
    rows.append([btn("⬅️ بازگشت", "admin")])
    send(chat_id, text, rows)


def admin_plans_menu(conn, chat_id):
    plans = get_plans(conn)
    rows = []
    panel_names = {r["id"]: r["name"] for r in list_panels(conn)}
    ordered = sorted(plans.items(), key=lambda kv: kv[1].get("category")
                     in ("سرویس دلخواه", "حجم اضافه"))
    for pid, plan in ordered[:45]:
        suffix = f" 🖥{panel_names[plan['panel_id']]}" if plan.get("panel_id") in panel_names else ""
        rows.append([btn(f"✏️ {plan_text(plan)}{suffix}", f"adm:plan_edit:{pid}"),
                     btn("🗑 حذف", f"adm:plan_del:{pid}")])
    rows.append([btn("➕ افزودن پلن", "adm:plan_add")])
    rows.append([btn("⬅️ بازگشت", "admin")])
    send(chat_id, "📦 پلن‌ها\n━━━━━━━━━━━━━━\nبرای ویرایش حجم، زمان و قیمت روی پلن بزن:", rows)


def set_admin_action(conn, telegram_id, action):
    if action:
        conn.execute(
            "INSERT INTO admin_state(telegram_id,action) VALUES(?,?) "
            "ON CONFLICT(telegram_id) DO UPDATE SET action=excluded.action",
            (telegram_id, action))
    else:
        conn.execute("DELETE FROM admin_state WHERE telegram_id=?", (telegram_id,))
    conn.commit()


def get_admin_action(conn, telegram_id):
    row = conn.execute("SELECT action FROM admin_state WHERE telegram_id=?",
                       (telegram_id,)).fetchone()
    return row["action"] if row else None


def is_back_text(text):
    # Exact button labels only: a substring match hijacked short support
    # tickets / config names that merely contain «بازگشت».
    return text in ("لغو", "بازگشت", "⬅️ بازگشت", "بازگشت ➡️",
                    "⬅️ بازگشت به منو", "بازگشت به منو",
                    "⬅️ بازگشت به کاربر", "بازگشت به کاربر")


def show_admin_service(conn, chat_id, order_id):
    o = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not o:
        send(chat_id, "سرویس پیدا نشد.", [[btn("⬅️ بازگشت", "admin")]])
        return
    left = max(0, (o["expires_at"] or 0) - int(time.time())) // 86400
    lines = [f"💎 سرویس #{o['id']}", "━━━━━━━━━━━━━━",
             f"👤 مشتری: {o['telegram_id']}",
             f"📦 پلن: {o['plan_id']}",
             f"⏳ {left} روز مانده",
             f"وضعیت: {'⏸ تعلیق‌شده' if o['suspended'] else '✅ فعال'}"]
    rows = [
        [btn("▶️ فعال‌سازی" if o['suspended'] else "⏸ تعلیق سرویس", f"adm:usvc_suspend:{o['id']}"),
         btn("🗑 حذف سرویس", f"adm:usvc_del:{o['id']}", "danger")],
        [btn("➕ حجم اضافه", f"adm:usvc_gb:{o['id']}", "success"),
         btn("➖ کاهش حجم", f"adm:usvc_gb_sub:{o['id']}", "danger")],
        [btn("➕ روز اضافه", f"adm:usvc_days:{o['id']}", "success"),
         btn("➖ کاهش روز", f"adm:usvc_days_sub:{o['id']}", "danger")],
        [btn("⬅️ بازگشت به کاربر", f"adm:uview:{o['telegram_id']}")],
    ]
    send(chat_id, "\n".join(lines), rows)


def show_user_admin(conn, chat_id, target):
    row = user_row(conn, target)
    if not row:
        send(chat_id, "این کاربر پیدا نشد؛ اول باید ربات را استارت زده باشد.",
             [[btn("⬅️ بازگشت", "admin")]])
        return
    services = conn.execute(
        "SELECT id,plan_id,expires_at FROM orders WHERE telegram_id=? "
        "AND status='delivered' ORDER BY id", (target,)).fetchall()
    lines = ["👤 مشخصات کاربر", "━━━━━━━━━━━━━━",
             f"🧑 نام: {row['first_name'] or '-'}",
             f"🔗 یوزرنیم: @{row['username']}" if row['username'] else "🔗 یوزرنیم: ندارد",
             f"🆔 آیدی: {target}", "━━━━━━━━━━━━━━",
             f"💰 موجودی: {row['balance'] or 0:,} تومان",
             f"🏆 امتیاز: {dict(row).get('points') or 0}",
             f"🎁 تست رایگان: {'استفاده کرده ✅' if row['trial_used'] else 'استفاده نکرده'}",
             f"💼 نماینده: {'بله ✅' if row['is_reseller'] else 'نه'}",
             f"🚫 مسدود: {'بله ❌' if row['banned'] else 'نه ✅'}",
             "━━━━━━━━━━━━━━",
             f"💎 سرویس‌های فعال: {len(services)}"]
    for sv in services:
        left = max(0, (sv["expires_at"] or 0) - int(time.time())) // 86400
        lines.append(f"• 💎 سفارش #{sv['id']} — ⏳ {left} روز مانده")
    if services:
        lines.append("برای افزایش/کاهش حجم و زمان، روی دکمه سرویس بزن 👇")
    rows = []
    for sv in services:
        left = max(0, (sv["expires_at"] or 0) - int(time.time())) // 86400
        rows.append([btn(f"💎 سرویس #{sv['id']} — {left} روز مانده", f"adm:usvc:{sv['id']}")])
    rows += [
        [btn("➕ افزایش موجودی", f"adm:ubal_add:{target}", "success"),
         btn("➖ کاهش موجودی", f"adm:ubal_sub:{target}", "danger")],
        [btn("▶️ آزاد کردن کاربر" if row['banned'] else "⏸ تعلیق کاربر", f"adm:uban:{target}"),
         btn("💼 حذف نمایندگی" if row['is_reseller'] else "💼 فعال‌سازی نمایندگی", f"adm:ureseller:{target}")],
        [btn("🛠 ساخت سرویس دستی", f"adm:umanual:{target}"),
         btn("✉️ پیام به کاربر", f"adm:umsg:{target}")],
        [btn("🎁 ریست تست رایگان", f"adm:utrial:{target}")],
        [btn("⬅️ بازگشت", "admin")],
    ]
    send(chat_id, "\n".join(lines), rows)


def handle_admin_input(conn, chat_id, user_id, action, text):
    """Returns True if the input was consumed."""
    if is_back_text(text):
        set_admin_action(conn, user_id, None)
        if isinstance(action, str) and action.startswith("panel_"):
            show_panels_admin(conn, chat_id)
        else:
            admin_menu(conn, chat_id)
        return True
    if action == "restore_backup":
        send(chat_id, "♻️ فایل بکاپ (.db) را ارسال کن، یا دکمه بازگشت را بزن.",
             [[btn("⬅️ بازگشت", "admin")]])
        return True
    try:
        if action == "card_number":
            # Persian/Arabic digits pass isdigit() but banking apps
            # cannot copy them as a card number; store ASCII only.
            digits = "".join(ch for ch in _ascii_digits(text) if ch.isdigit())
            if len(digits) != 16:
                send(chat_id, "شماره کارت باید ۱۶ رقم باشد. دوباره بفرست یا دکمه بازگشت رو بزن:")
                return True
            set_setting(conn, "card_number", digits)
        elif action == "panel_inbound_id":
            if int(text) <= 0:
                raise ValueError
            set_setting(conn, "panel_inbound_id", str(int(text)))
        elif action == "trial":
            gb, days = [x.strip() for x in text.split("|")]
            import math as _math
            if not _math.isfinite(float(gb)) or not (0 < float(gb) <= 1000) or not (0 < int(days) <= 365):
                raise ValueError
            set_setting(conn, "trial_gb", gb)
            set_setting(conn, "trial_days", days)
        elif action == "plan_add":
            plan = parse_plan_input(text)
            if plan.get("panel_id") and not conn.execute(
                    "SELECT id FROM panels WHERE id=?", (plan["panel_id"],)).fetchone():
                raise ValueError("panel not found")
            pid = "p" + secrets.token_hex(3)
            conn.execute("INSERT INTO plans(id,title,gb,days,price,inbound_id,category,panel_id) VALUES(?,?,?,?,?,?,?,?)",
                         (pid, plan["title"], plan["gb"], plan["days"], plan["price"], plan.get("inbound_id"), plan.get("category") or "عمومی", plan.get("panel_id") or 0))
            conn.commit()
        elif action.startswith("plan_edit:"):
            pid = action.split(":", 1)[1]
            plan = parse_plan_input(text)
            existing = get_plans(conn).get(pid)
            if not existing:
                send(chat_id, "این پلن پیدا نشد.")
                return True
            if plan.get("panel_id") and not conn.execute(
                    "SELECT id FROM panels WHERE id=?", (plan["panel_id"],)).fetchone():
                raise ValueError("panel not found")
            conn.execute("UPDATE plans SET title=?,gb=?,days=?,price=?,inbound_id=?,category=?,panel_id=? WHERE id=?",
                         (plan["title"], plan["gb"], plan["days"], plan["price"],
                          plan.get("inbound_id") if plan.get("inbound_id") is not None else existing.get("inbound_id"),
                          plan.get("category") or existing.get("category") or "عمومی",
                          plan.get("panel_id") if plan.get("panel_id") is not None else existing.get("panel_id") or 0,
                          pid))
            conn.commit()
        elif action == "discount_add":
            code, percent, max_uses = [x.strip() for x in text.split("|")]
            # Callback data is capped at 64 bytes; a long non-ASCII
            # code would break the admin discounts keyboard entirely.
            if (not code or len(code.encode()) > 40
                    or not (0 < int(percent) <= 100) or int(max_uses) < 0):
                raise ValueError
            conn.execute(
                "INSERT INTO discounts(code,percent,max_uses,used,active) VALUES(?,?,?,0,1) "
                "ON CONFLICT(code) DO UPDATE SET percent=excluded.percent, "
                "max_uses=excluded.max_uses, active=1, owner_id=NULL",
                (code.upper(), int(percent), int(max_uses)))
            conn.commit()
        elif action == "user_manage":
            parts = [x.strip() for x in text.split("|")]
            target = int(parts[0])
            row = user_row(conn, target)
            if not row:
                send(chat_id, "این کاربر پیدا نشد؛ اول باید ربات را استارت زده باشد. دوباره بفرست یا دکمه بازگشت رو بزن:")
                return True
            else:
                if len(parts) > 1:
                    amount = int(parts[1])
                    conn.execute("UPDATE users SET balance=MAX(0,balance+?) WHERE telegram_id=?",
                                 (amount, target))
                    conn.commit()
                    row = user_row(conn, target)
                    try:
                        send(target, f"👛 موجودی کیف پولت {amount:+,} تومان تغییر کرد. "
                                     f"موجودی فعلی: {row['balance']:,} تومان")
                    except Exception:
                        pass
                show_user_admin(conn, chat_id, target)
        elif action.startswith(("ubal_add:", "ubal_sub:")):
            target = int(action.split(":", 1)[1])
            amount = abs(int(text.strip()))
            if not amount:
                raise ValueError
            if action.startswith("ubal_sub:"):
                amount = -amount
            conn.execute("UPDATE users SET balance=MAX(0,balance+?) WHERE telegram_id=?", (amount, target))
            conn.commit()
            row = user_row(conn, target)
            try:
                send(target, f"💰 موجودی کیف پولت {amount:+,} تومان تغییر کرد. موجودی فعلی: {row['balance']:,} تومان")
            except Exception:
                pass
            show_user_admin(conn, chat_id, target)
        elif action.startswith("umanual:"):
            target = int(action.split(":", 1)[1])
            _parts = [x.strip() for x in text.split("|", 2)]
            gb, days = _parts[:2]
            svc_name = exact_service_name(_parts[2]) if len(_parts) > 2 else ""
            if not (0 < float(gb) <= 100000) or not (0 < int(days) <= 36500):
                raise ValueError
            now = int(time.time())
            cur = conn.execute("INSERT INTO orders(telegram_id,plan_id,amount,status,kind,service_name,created_at,updated_at) "
                               "VALUES(?,'manual',0,'approved','manual',?,?,?)",
                               (target, svc_name or None, now, now))
            conn.commit()
            order = conn.execute("SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone()
            try:
                deliver(conn, order, {"gb": float(gb), "days": int(days), "title": "سرویس دستی"})
                send(chat_id, f"✅ سرویس {gb} گیگ / {days} روز برای کاربر ساخته و ارسال شد.")
            except Exception as exc:
                conn.execute("UPDATE orders SET status='cancelled' WHERE id=? AND status!='delivered'",
                             (cur.lastrowid,))
                conn.commit()
                send(chat_id, f"❌ ساخت سرویس ناموفق بود: {exc}")
            show_user_admin(conn, chat_id, target)
        elif action.startswith("umsg:"):
            target = int(action.split(":", 1)[1])
            try:
                send(target, f"📩 پیام مدیریت {SHOP_NAME}:\n\n{text}")
                send(chat_id, "پیام ارسال شد ✅")
            except Exception as exc:
                send(chat_id, f"❌ ارسال ناموفق بود: {exc}")
            show_user_admin(conn, chat_id, target)
        elif action.startswith(("usvc_gb:", "usvc_gb_sub:", "usvc_days:", "usvc_days_sub:")):
            parts = action.split(":")
            oid = int(parts[1])
            back_user = len(parts) > 2 and parts[2] == "u"
            o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            value = abs(float(text.strip()))
            import math as _math
            if (not o or o["status"] != "delivered" or not _math.isfinite(value)
                    or value <= 0 or value > 36500
                    or ("days" in parts[0] and value != int(value))):
                raise ValueError
            reduce = "_sub" in parts[0]
            try:
                if "gb" in parts[0]:
                    delta = -value if reduce else value
                    if o["client_email"]:
                        panel = get_panel_for_order(conn, o)
                        panel.extend_client(o["client_email"], delta,
                                            o["expires_at"] or int(time.time()),
                                            enable=not o["suspended"])
                        if o["suspended"]:
                            panel.set_enabled(o["client_email"], False)
                    conn.execute("UPDATE orders SET warned_vol=0 WHERE id=?", (oid,))
                    conn.commit()
                    send(chat_id, f"✅ {value:g} گیگ {'از سرویس کم' if reduce else 'به سرویس اضافه'} شد.")
                else:
                    if reduce:
                        new_exp = (o["expires_at"] or int(time.time())) - int(value) * 86400
                    else:
                        new_exp = max(o["expires_at"] or int(time.time()), int(time.time())) + int(value) * 86400
                    if o["client_email"]:
                        panel = get_panel_for_order(conn, o)
                        panel.extend_client(o["client_email"], 0, new_exp,
                                            enable=not o["suspended"])
                        if o["suspended"]:
                            panel.set_enabled(o["client_email"], False)
                    conn.execute("UPDATE orders SET expires_at=?, warned=0 WHERE id=?", (new_exp, oid))
                    conn.commit()
                    send(chat_id, f"✅ {int(value)} روز {'از سرویس کم' if reduce else 'به سرویس اضافه'} شد.")
            except Exception as exc:
                send(chat_id, f"❌ ناموفق بود: {exc}")
            if back_user:
                show_user_admin(conn, chat_id, o["telegram_id"])
            else:
                show_admin_service(conn, chat_id, oid)
        elif action.startswith("panel_edit:"):
            pid = int(action.split(":", 1)[1])
            row = conn.execute("SELECT * FROM panels WHERE id=?", (pid,)).fetchone()
            if not row:
                send(chat_id, "این پنل پیدا نشد.")
                show_panels_admin(conn, chat_id)
                return True
            parts = [x.strip() for x in text.split("|")]
            while len(parts) < 5:
                parts.append("")
            name = parts[0] or row["name"]
            inbound = int(parts[1]) if parts[1] else row["inbound_id"]
            if not inbound or inbound <= 0:
                raise ValueError
            def _keep(v, current):
                # Empty/missing keeps existing; explicit حذف clears.
                return current if not v else ("" if v == "حذف" else v)
            _extra = _keep(parts[2], row["extra_inbounds"])
            if _extra and not all(x.strip().isdigit() and int(x) > 0
                                  for x in _extra.replace("،", ",").split(",")):
                raise ValueError
            conn.execute(
                "UPDATE panels SET name=?,inbound_id=?,extra_inbounds=?,"
                "config_host=?,sub_base=? WHERE id=?",
                (name, inbound, _extra,
                 _keep(parts[3], row["config_host"]),
                 _keep(parts[4], row["sub_base"]).rstrip("/"), pid))
            conn.commit()
            set_admin_action(conn, user_id, None)
            send(chat_id, f"✏️ پنل «{name}» ویرایش شد ✅")
            show_panels_admin(conn, chat_id)
            return True
        elif action.startswith("panel_user:"):
            pid = int(action.split(":", 1)[1])
            row = conn.execute("SELECT * FROM panels WHERE id=?", (pid,)).fetchone()
            if not row or not text.strip():
                send(chat_id, "یوزرنیم خالیه؛ دوباره بفرست یا دکمه بازگشت رو بزن:")
                return True
            conn.execute("UPDATE panels SET username=? WHERE id=?", (text.strip(), pid))
            conn.commit()
            set_setting(conn, f"panel_cookie_{pid}", "")
            set_admin_action(conn, user_id, None)
            send(chat_id, f"👤 یوزرنیم پنل «{row['name']}» عوض شد ✅")
            show_panels_admin(conn, chat_id)
            return True
        elif action.startswith("panel_pass:"):
            pid = int(action.split(":", 1)[1])
            row = conn.execute("SELECT * FROM panels WHERE id=?", (pid,)).fetchone()
            if not row or not text.strip():
                send(chat_id, "رمز خالیه؛ دوباره بفرست یا دکمه بازگشت رو بزن:")
                return True
            conn.execute("UPDATE panels SET password=? WHERE id=?",
                         (text.strip(), pid))
            conn.commit()
            set_setting(conn, f"panel_cookie_{pid}", "")
            set_admin_action(conn, user_id, None)
            send(chat_id, f"🔑 رمز پنل «{row['name']}» عوض شد ✅\n"
                          "⚠️ پیام رمز رو از چت حذف کن.")
            show_panels_admin(conn, chat_id)
            return True
        elif action == "panel_add":
            parts = [x.strip() for x in text.split("|")]
            if (len(parts) not in (5, 6) or not parts[0] or len(parts[0]) > 60
                    or len(parts[2]) > 200 or len(parts[3]) > 200
                    or not parts[1].startswith(("http://", "https://"))
                    or not urllib.parse.urlparse(parts[1]).hostname
                    or any(ch.isspace() for ch in parts[1])
                    or int(parts[4]) <= 0
                    or (len(parts) == 6 and parts[5] and not all(
                        x.strip().isdigit() and int(x) > 0
                        for x in parts[5].replace("،", ",").split(",")))):
                raise ValueError("panel format")
            conn.execute(
                "INSERT INTO panels(name,url,username,password,inbound_id,extra_inbounds,config_host,sub_base,active) "
                "VALUES(?,?,?,?,?,?,?,?,1)",
                (parts[0], parts[1].rstrip("/"), parts[2], parts[3], int(parts[4]),
                 parts[5] if len(parts) == 6 else "",
                 get_setting(conn, "config_host"), get_setting(conn, "sub_base_url")))
            conn.commit()
            set_admin_action(conn, user_id, None)
            send(chat_id, "🖥 پنل اضافه شد ✅\n⚠️ پیام رمز رو از چت حذف کن.")
            show_panels_admin(conn, chat_id)
            return True
        elif action == "manual_service":
            parts = [x.strip() for x in text.split("|", 3)]
            target, gb, days = parts[:3]
            svc_name = exact_service_name(parts[3]) if len(parts) > 3 else ""
            target = int(target)
            if not (0 < float(gb) <= 100000) or not (0 < int(days) <= 36500):
                raise ValueError
            if not user_row(conn, target):
                send(chat_id, "این کاربر پیدا نشد؛ اول باید ربات را استارت زده باشد. دوباره بفرست یا دکمه بازگشت رو بزن:")
                return True
            else:
                now = int(time.time())
                cur = conn.execute(
                    "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,service_name,created_at,updated_at) "
                    "VALUES(?,'manual',0,'approved','manual',?,?,?)",
                    (target, svc_name or None, now, now))
                conn.commit()
                order = conn.execute("SELECT * FROM orders WHERE id=?",
                                     (cur.lastrowid,)).fetchone()
                try:
                    deliver(conn, order, {"gb": float(gb), "days": int(days),
                                          "title": "سرویس دستی"})
                    send(chat_id, f"✅ سرویس {gb} گیگ / {days} روز برای کاربر {target} ساخته و ارسال شد.")
                    report_event(conn, f"🛠 سرویس دستی ساخته شد\nکاربر: {target}\n{gb} گیگ / {days} روز", category="manual")
                except Exception as exc:
                    conn.execute("UPDATE orders SET status='cancelled' WHERE id=? AND status!='delivered'",
                                 (cur.lastrowid,))
                    conn.commit()
                    send(chat_id, f"❌ ساخت سرویس ناموفق بود: {exc}")
                    set_admin_action(conn, user_id, None)
                    admin_menu(conn, chat_id)
                    return True
        elif action == "broadcast":
            if len(text) > 4096:
                send(chat_id, "پیام همگانی خیلی طولانیه (حداکثر ۴۰۹۶ حرف). کوتاه‌ترش کن یا دکمه بازگشت رو بزن:")
                return True
            users = conn.execute(
                "SELECT telegram_id FROM users WHERE COALESCE(banned,0)=0").fetchall()
            sent = 0
            for u in users:
                try:
                    send(u["telegram_id"], text)
                    sent += 1
                    time.sleep(0.05)
                except Exception:
                    pass
            set_admin_action(conn, user_id, None)
            send(chat_id, f"پیام همگانی برای {sent} کاربر ارسال شد ✅")
            admin_menu(conn, chat_id)
            return True
        elif action == "ban":
            target = int(text)
            row = user_row(conn, target)
            if not row:
                send(chat_id, "این کاربر پیدا نشد. دوباره بفرست یا دکمه بازگشت رو بزن:")
                return True
            else:
                new_value = 0 if row["banned"] else 1
                conn.execute("UPDATE users SET banned=? WHERE telegram_id=?", (new_value, target))
                conn.commit()
                send(chat_id, "کاربر آزاد شد ✅" if new_value == 0 else "کاربر مسدود شد 🚫")
        elif action == "reseller":
            target = int(text)
            row = user_row(conn, target)
            if not row:
                send(chat_id, "این کاربر پیدا نشد. دوباره بفرست یا دکمه بازگشت رو بزن:")
                return True
            else:
                new_value = 0 if row["is_reseller"] else 1
                conn.execute("UPDATE users SET is_reseller=? WHERE telegram_id=?", (new_value, target))
                conn.commit()
                send(chat_id, "نمایندگی فعال شد 🤝" if new_value else "نمایندگی برداشته شد.")
        elif action == "add_balance":
            target, amount = [x.strip() for x in text.split("|")]
            if not user_row(conn, int(target)):
                send(chat_id, "این کاربر پیدا نشد.")
                return True
            conn.execute("UPDATE users SET balance=MAX(0,balance+?) WHERE telegram_id=?",
                         (int(amount), int(target)))
            conn.commit()
            send(chat_id, "موجودی کاربر افزایش یافت ✅")
            try:
                send(int(target), f"👛 {int(amount):,} تومان به کیف پولت اضافه شد.")
            except Exception:
                pass
        elif action == "gift_add":
            code, amount, max_uses = [x.strip() for x in text.split("|")]
            if (not code or len(code.encode()) > 40
                    or int(amount) <= 0 or int(max_uses) < 0):
                raise ValueError
            conn.execute(
                "INSERT INTO gift_codes(code,amount,max_uses,used,active) VALUES(?,?,?,0,1) "
                "ON CONFLICT(code) DO UPDATE SET amount=excluded.amount, "
                "max_uses=excluded.max_uses, active=1",
                (code.upper(), int(amount), int(max_uses)))
            conn.commit()
        elif action == "manual_stock":
            lines = [x.strip() for x in text.splitlines() if x.strip()]
            plan_id, configs = lines[0], lines[1:]
            if plan_id not in get_plans(conn) or not configs:
                send(chat_id, "آیدی پلن یا کانفیگ‌ها درست نیست. دوباره بفرست یا دکمه بازگشت رو بزن:")
                return True
            else:
                conn.executemany("INSERT INTO manual_stock(plan_id,config) VALUES(?,?)",
                                 [(plan_id, c) for c in configs])
                conn.commit()
                send(chat_id, f"{len(configs)} کانفیگ به انبار پلن {plan_id} اضافه شد 📦")
        elif action == "user_info":
            row = user_row(conn, int(text))
            if not row:
                send(chat_id, "این کاربر پیدا نشد. دوباره بفرست یا دکمه بازگشت رو بزن:")
                return True
            else:
                orders = conn.execute(
                    "SELECT COUNT(*) c FROM orders WHERE telegram_id=? AND status='delivered'",
                    (row["telegram_id"],)).fetchone()["c"]
                send(chat_id,
                     f"👤 {row['first_name']} (@{row['username']}) [{row['telegram_id']}]\n"
                     f"موجودی: {row['balance'] or 0:,} تومان\nسفارش تحویل‌شده: {orders}\n"
                     f"💼 نماینده: {'بله' if row['is_reseller'] else 'خیر'} | "
                     f"مسدود: {'بله' if row['banned'] else 'خیر'}")
        elif action.startswith("ticket_reply:"):
            if len(text) > 4000:
                send(chat_id, "پاسخ خیلی طولانیه؛ زیر ۴۰۰۰ حرف بفرست:")
                return True
            ticket_id = int(action.split(":", 1)[1])
            ticket = conn.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
            if not ticket:
                send(chat_id, "این تیکت پیدا نشد.")
                set_admin_action(conn, user_id, None)
                admin_menu(conn, chat_id)
                return True
            try:
                send(ticket["telegram_id"], f"💬 پاسخ پشتیبانی:\n{text}")
            except Exception as exc:
                send(chat_id, f"❌ ارسال پاسخ ناموفق بود: {exc}")
                set_admin_action(conn, user_id, None)
                admin_menu(conn, chat_id)
                return True
            conn.execute("UPDATE tickets SET status='answered' WHERE id=?", (ticket_id,))
            conn.commit()
        elif action == "order_search":
            set_admin_action(conn, user_id, None)
            try:
                num = int(text.strip())
            except ValueError:
                send(chat_id, "فقط عدد بفرست.", [[btn("⬅️ بازگشت", "admin")]])
                return True
            rows = conn.execute("SELECT * FROM orders WHERE id=? OR telegram_id=? ORDER BY id DESC LIMIT 10",
                                (num, num)).fetchall()
            if not rows:
                send(chat_id, "چیزی پیدا نشد.", [[btn("⬅️ بازگشت", "admin")]])
            else:
                lines = ["🔍 نتیجه جستجو:"]
                for o in rows:
                    lines.append(f"• سفارش #{o['id']} | مشتری {o['telegram_id']} | {o['status']} | "
                                 f"{o['amount'] or 0:,} تومان | {o['service_name'] or o['plan_id']}")
                send(chat_id, "\n".join(lines), [[btn("⬅️ بازگشت", "admin")]])
        elif action in ADMIN_PROMPTS or action.startswith("crypto_"):
            value = "" if text == "حذف" else text
            _numeric = {"stars_rate": (0, 10**9, True), "price_per_gb": (0, 10**9, False),
                        "min_charge": (0, 10**12, False),
                        "referral_percent": (0, 100, False),
                        "reseller_percent": (0, 100, False)}
            if action in _numeric and value:
                lo, hi, strict = _numeric[action]
                num = float(value)
                import math as _math
                if not _math.isfinite(num) or num > hi or (num <= lo if strict else num < lo):
                    raise ValueError
            if action == "min_charge" and value:
                value = str(int(value))
            if action in ("channel_username", "support_username"):
                value = value.lstrip("@")
                if value and not re.fullmatch(r"[A-Za-z0-9_]{3,64}", value):
                    raise ValueError
            if action in ("welcome_text", "rules_text") and len(value) > 3500:
                raise ValueError
            if action == "shop_name" and len(value) > 60:
                raise ValueError
            if action == "panel_url" and value and (
                    not value.startswith(("http://", "https://"))
                    or not urllib.parse.urlparse(value).hostname
                    or any(ch.isspace() for ch in value)):
                raise ValueError
            if action.startswith("crypto_") and action != "crypto_network" \
                    and value and (
                    len(value) > 200 or any(ch.isspace() for ch in value)):
                raise ValueError
            if action == "public_base_url":
                value = value.strip().rstrip("/")
                if value and not value.startswith(("http://", "https://")):
                    raise ValueError
            if action == "zarinpal_merchant_id":
                value = value.strip()
            set_setting(conn, action, value)
        else:
            return False
    except (ValueError, IndexError, OverflowError):
        send(chat_id, "فرمت درست نیست. دوباره بفرست یا دکمه بازگشت رو بزن:")
        return True
    set_admin_action(conn, user_id, None)
    if action not in ("user_manage", "order_search") and not action.startswith(("ubal_", "umanual:", "umsg:", "usvc_")):
        send(chat_id, "ذخیره شد ✅")
    if action.startswith("crypto_"):
        handle_admin_callback(conn, chat_id, user_id, "adm:cryptos")
    elif action == "discount_add":
        handle_admin_callback(conn, chat_id, user_id, "adm:discounts")
    elif action == "gift_add":
        handle_admin_callback(conn, chat_id, user_id, "adm:gifts")
    elif action.startswith("plan_"):
        admin_plans_menu(conn, chat_id)
    elif action in ("user_manage", "order_search") or action.startswith(("ubal_", "umanual:", "umsg:", "usvc_")):
        pass
    else:
        admin_menu(conn, chat_id)
    return True



def show_panels_admin(conn, chat_id):
    import urllib.parse as _up
    panels = list_panels(conn)
    default_id = default_panel_id(conn)
    lines = ["🖥 پنل‌های سنایی", "━━━━━━━━━━━━━━"]
    rows = []
    if not panels:
        lines.append("پنلی ثبت نشده؛ تنظیمات تکی پنل در منوی مدیریت فعاله.")
    for r in panels:
        host = _up.urlparse(r["url"] or "").netloc or (r["url"] or "-")
        active_services, delivered = panel_stats(conn, r["id"])
        star = " ⭐ پیش‌فرض" if r["id"] == default_id else ""
        lines.append(f"{'✅' if r['active'] else '⏸'} <b>#{r['id']} {html.escape(r['name'] or '')}</b>{star}")
        lines.append(f"🌐 آدرس: {html.escape(host)}")
        lines.append(f"👤 یوزرنیم: {html.escape(r['username'] or '-')}")
        lines.append(f"🔑 رمز: {'•' * 8 if r['password'] else '-'}")
        lines.append(f"🔢 اینباند اصلی: {r['inbound_id']}"
                     + (f" | اینباندهای ساب: {html.escape(str(r['extra_inbounds']))}" if r["extra_inbounds"] else ""))
        if r["config_host"]:
            lines.append(f"🌍 دامنه کانفیگ: {html.escape(r['config_host'])}")
        lines.append(f"💎 {active_services} سرویس فعال | ✅ {delivered} تحویل‌شده")
        lines.append("━━━━━━━━━━━━━━")
        rows.append([btn(f"🧪 تست {r['name']}", f"adm:panel_test:{r['id']}"),
                     btn(f"✏️ ویرایش {r['name']}", f"adm:panel_edit:{r['id']}")])
        rows.append([btn("👤 تغییر یوزرنیم", f"adm:panel_user:{r['id']}"),
                     btn("🔑 تغییر رمز", f"adm:panel_pass:{r['id']}")])
        rows.append([btn("⏸ غیرفعال کردن" if r["active"] else "▶️ فعال کردن", f"adm:panel_toggle:{r['id']}"),
                     btn("⭐ پیش‌فرضه" if r["id"] == default_id else "⭐ پیش‌فرض کن",
                         f"adm:panel_default:{r['id']}")])
        rows.append([btn(f"🗑 حذف {r['name']}", f"adm:panel_del:{r['id']}", "danger")])
    lines.append("━━━━━━━━━━━━━━")
    lines.append("⭐ پنل پیش‌فرض برای پلن‌هایی که شماره پنلشون ۰ هست استفاده می‌شه.")
    lines.append("برای وصل کردن پلن به پنل خاص، موقع ساخت/ویرایش پلن شماره پنل رو آخر فرمت بزن.")
    rows.append([btn("➕ افزودن پنل", "adm:panel_add", "success")])
    rows.append([btn("⬅️ بازگشت", "admin")])
    send_long(chat_id, "\n".join(lines), rows, parse_mode="HTML")


def handle_admin_callback(conn, chat_id, user_id, data):
    if data == "admin":
        admin_menu(conn, chat_id)
    elif data == "adm:plans":
        admin_plans_menu(conn, chat_id)
    elif data == "adm:panels":
        show_panels_admin(conn, chat_id)
    elif data.startswith("adm:panel_test:"):
        pid = int(data.rsplit(":", 1)[1])
        panel = Panel(conn, pid)
        if panel.panel_id != pid or not panel.configured:
            send(chat_id, "⚠️ اطلاعات این پنل کامل نیست.")
            show_panels_admin(conn, chat_id)
            return
        try:
            inbound = panel.get_inbound()
            send(chat_id, f"✅ اتصال {panel.name} موفق بود.\n"
                          f"اینباند {panel.inbound_id}: {inbound.get('remark','')} "
                          f"({inbound.get('protocol','')} پورت {inbound.get('port','')})")
        except Exception as exc:
            send(chat_id, f"❌ اتصال {panel.name} ناموفق بود:\n{exc}")
        show_panels_admin(conn, chat_id)
    elif data.startswith("adm:panel_toggle:"):
        pid = int(data.rsplit(":", 1)[1])
        conn.execute("UPDATE panels SET active=1-active WHERE id=?", (pid,))
        conn.commit()
        row = conn.execute("SELECT active FROM panels WHERE id=?", (pid,)).fetchone()
        if row and not row["active"] and default_panel_id(conn) == pid:
            set_setting(conn, "default_panel_id", "")
        show_panels_admin(conn, chat_id)
    elif data.startswith("adm:panel_edit:"):
        pid = int(data.rsplit(":", 1)[1])
        row = conn.execute("SELECT * FROM panels WHERE id=?", (pid,)).fetchone()
        if not row:
            send(chat_id, "این پنل پیدا نشد.")
            show_panels_admin(conn, chat_id)
            return
        set_admin_action(conn, user_id, f"panel_edit:{pid}")
        send(chat_id,
             f"✏️ ویرایش پنل #{pid}\n"
             f"فعلی: {row['name']} | {row['inbound_id']} | "
             f"{row['extra_inbounds'] or '-'} | {row['config_host'] or '-'} | "
             f"{row['sub_base'] or '-'}\n\n"
             "مقدار جدید را این‌طور بفرست:\n"
             "نام | اینباند | اینباندهای اضافی | دامنه کانفیگ | لینک ساب\n"
             "برای خالی کردن هر بخش بنویس: حذف\n"
             "آدرس، یوزرنیم و رمز پنل دست نمی‌خوره.",
             [[btn("⬅️ بازگشت", "adm:panels")]])
    elif data.startswith("adm:panel_user:"):
        pid = int(data.rsplit(":", 1)[1])
        row = conn.execute("SELECT * FROM panels WHERE id=?", (pid,)).fetchone()
        if not row:
            send(chat_id, "این پنل پیدا نشد.")
            show_panels_admin(conn, chat_id)
            return
        set_admin_action(conn, user_id, f"panel_user:{pid}")
        send(chat_id,
             f"👤 یوزرنیم جدید پنل «{row['name']}» را بفرست:\nیوزرنیم فعلی: {row['username'] or '-'}",
             [[btn("⬅️ بازگشت", "adm:panels")]])
    elif data.startswith("adm:panel_pass:"):
        pid = int(data.rsplit(":", 1)[1])
        row = conn.execute("SELECT * FROM panels WHERE id=?", (pid,)).fetchone()
        if not row:
            send(chat_id, "این پنل پیدا نشد.")
            show_panels_admin(conn, chat_id)
            return
        set_admin_action(conn, user_id, f"panel_pass:{pid}")
        send(chat_id,
             f"🔑 رمز جدید پنل «{row['name']}» را بفرست:\n"
             "⚠️ بعد از ارسال، پیام رمز رو از چت حذف کن.",
             [[btn("⬅️ بازگشت", "adm:panels")]])
    elif data.startswith("adm:panel_default:"):
        pid = int(data.rsplit(":", 1)[1])
        row = conn.execute("SELECT * FROM panels WHERE id=?", (pid,)).fetchone()
        if row and not row["active"]:
            send(chat_id, "⚠️ پنل غیرفعال نمی‌تونه پیش‌فرض بشه؛ اول فعالش کن.")
        elif row:
            set_setting(conn, "default_panel_id", str(pid))
            send(chat_id, f"⭐ پنل «{row['name']}» پیش‌فرض شد.")
        show_panels_admin(conn, chat_id)
    elif data.startswith("adm:panel_del:"):
        pid = int(data.rsplit(":", 1)[1])
        services = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE panel_id=? AND status='delivered'",
            (pid,)).fetchone()[0]
        cur = conn.execute("DELETE FROM panels WHERE id=?", (pid,))
        conn.commit()
        if default_panel_id(conn) == pid:
            set_setting(conn, "default_panel_id", "")
        send(chat_id, ("🗑 پنل حذف شد." + (f"\n⚠️ {services} سرویس روی این پنل بود؛ مدیریت اون‌ها دیگه از ربات ممکن نیست." if services else ""))
             if cur.rowcount else "این پنل پیدا نشد.")
        show_panels_admin(conn, chat_id)
    elif data in ("adm:toggle_zarinpal", "adm:toggle_miniapp",
                  "adm:toggle_reminders"):
        key = {"adm:toggle_zarinpal": "zarinpal_enabled",
               "adm:toggle_miniapp": "miniapp_enabled",
               "adm:toggle_reminders": "renewal_reminders_enabled"}[data]
        set_setting(conn, key, "0" if setting_on(conn, key) else "1")
        admin_menu(conn, chat_id)
    elif data == "adm:test_panel":
        panel = Panel(conn)
        if not panel.configured:
            send(chat_id, "⚠️ اطلاعات پنل کامل نیست: آدرس پنل، یوزرنیم و رمز (یا توکن API) و شماره اینباند لازم است.")
            return
        try:
            inbound = panel.get_inbound()
            settings = _loads(inbound.get("settings"))
            clients = settings.get("clients") or []
            send(chat_id,
                 "✅ اتصال به پنل موفق بود.\n"
                 f"اینباند {panel.inbound_id}: {inbound.get('remark','')} "
                 f"({inbound.get('protocol','')} روی پورت {inbound.get('port','')})\n"
                 f"تعداد کلاینت‌های فعلی: {len(clients)}")
        except Exception as exc:
            send(chat_id, f"❌ اتصال به پنل ناموفق بود:\n{exc}")
    elif data.startswith("adm:plan_del:"):
        pid = data[len("adm:plan_del:"):]
        open_orders = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE plan_id=? AND status IN "
            "('checkout','awaiting_receipt','pending_approval','approved','delivering')",
            (pid,)).fetchone()[0]
        if open_orders:
            send(chat_id, f"⚠️ {open_orders} سفارش باز روی این پلن هست؛ اول اون‌ها رو تعیین تکلیف کن.")
            admin_plans_menu(conn, chat_id)
            return
        cur = conn.execute("DELETE FROM plans WHERE id=?", (pid,))
        conn.commit()
        send(chat_id, "پلن حذف شد 🗑" if cur.rowcount else "این پلن پیدا نشد.")
        admin_plans_menu(conn, chat_id)
    elif data.startswith("adm:plan_edit:"):
        pid = data[len("adm:plan_edit:"):]
        plan = get_plans(conn).get(pid)
        if not plan:
            send(chat_id, "این پلن پیدا نشد.")
            return
        set_admin_action(conn, user_id, f"plan_edit:{pid}")
        send(chat_id,
             f"پلن فعلی: {plan_text(plan)}\n\n"
             "مقدار جدید را این‌طور بفرست:\nعنوان | حجم گیگ | روز | قیمت تومان",
             [[btn("⬅️ بازگشت", "adm:plans")]])
    elif data.startswith("adm:toggle:"):
        key = data.rsplit(":", 1)[1]
        if key in ("maintenance", "trial_enabled", "wallet_enabled",
                   "referral_enabled", "support_enabled"):
            current = get_setting(conn, key)
            set_setting(conn, key, "0" if current == "1" else "1")
            send(chat_id, "تنظیمات ذخیره شد ✅")
            admin_menu(conn, chat_id)
    elif data == "adm:report_group":
        report_group_menu(conn, chat_id)
    elif data == "adm:report_test":
        if get_setting(conn, "report_chat_id"):
            report_event(conn, "🧪 گزارش تستی NexusShop — اتصال گروه گزارش سالم است ✅",
                         category="daily")
            send(chat_id, "گزارش تستی به تاپیک «📊 گزارش روزانه» فرستاده شد ✅",
                 [[btn("⬅️ بازگشت", "adm:report_group")]])
        else:
            report_group_menu(conn, chat_id)
    elif data == "adm:report_disconnect":
        clear_report_group(conn)
        send(chat_id, "اتصال گروه گزارش قطع شد. برای اتصال دوباره داخل گروه /setreport بزن.",
             [[btn("⬅️ بازگشت", "adm:report_group")]])
    elif data == "adm:report":
        now = int(time.time())
        lines = ["📈 گزارش فروش"]
        for label, seconds in (("امروز", 86400), ("۷ روز اخیر", 7 * 86400),
                               ("۳۰ روز اخیر", 30 * 86400)):
            row = conn.execute(
                "SELECT COUNT(*) c, COALESCE(SUM(amount),0) total FROM orders "
                "WHERE status='delivered' AND kind IN ('purchase','renewal') AND updated_at>=?",
                (now - seconds,)).fetchone()
            lines.append(f"{label}: {row['c']} سفارش — {row['total']:,} تومان")
        send(chat_id, "\n".join(lines))
    elif data == "adm:top":
        rows = conn.execute(
            "SELECT telegram_id, COUNT(*) c, SUM(amount) total FROM orders "
            "WHERE status='delivered' AND kind IN ('purchase','renewal') "
            "GROUP BY telegram_id ORDER BY total DESC LIMIT 10").fetchall()
        if not rows:
            send(chat_id, "هنوز فروشی ثبت نشده.")
        else:
            send(chat_id, "🏆 مشتریان برتر\n━━━━━━━━━━━━━━\n" + "\n".join(
                f"{i}. {r['telegram_id']} — {r['c']} سفارش — {r['total']:,} تومان"
                for i, r in enumerate(rows, 1)))
    elif data == "adm:backup":
        try:
            send_db_backup(conn, chat_id, "💾 بکاپ دیتابیس بات فروش")
            report_event(conn, "💾 بکاپ دیتابیس توسط مدیریت گرفته شد.",
                         category="backup")
        except Exception as exc:
            send(chat_id, f"ارسال بکاپ ناموفق بود: {exc}")
    elif data == "adm:restore":
        set_admin_action(conn, user_id, "restore_backup")
        send(chat_id,
             "♻️ فایل بکاپ دیتابیس (.db) را همین‌جا ارسال کن.\n"
             "⚠️ بازیابی، دیتابیس فعلی را کامل جایگزین می‌کند؛ قبلش از "
             "«💾 بکاپ دیتابیس» یک بکاپ تازه بگیر.\n"
             "برای انصراف دکمه بازگشت را بزن.",
             [[btn("⬅️ بازگشت", "admin")]])
    elif data == "adm:stats":
        users = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        delivered = conn.execute(
            "SELECT COUNT(*) c, COALESCE(SUM(amount),0) total FROM orders "
            "WHERE status='delivered' AND kind IN ('purchase','renewal')").fetchone()
        pending = conn.execute(
            "SELECT COUNT(*) c FROM orders WHERE status IN ('pending_approval','approved')").fetchone()["c"]
        send(chat_id,
             f"📊 آمار فروش\nکاربران: {users}\nسفارش‌های تحویل‌شده: {delivered['c']}\n"
             f"درآمد: {delivered['total']:,} تومان\nدر انتظار تأیید: {pending}")
    elif data == "adm:pending":
        rows = conn.execute(
            "SELECT * FROM orders WHERE status IN ('pending_approval','approved') ORDER BY id LIMIT 20").fetchall()
        if not rows:
            send(chat_id, "سفارش در انتظاری نیست ✅", [[btn("⬅️ بازگشت", "admin")]])
        for order in rows:
            send_inline(chat_id,
                 f"🧾 سفارش #{order['id']} — {order['kind']} — {order['amount'] or 0:,} تومان\n"
                 f"کاربر: {order['telegram_id']}",
                 [[btn("✅ تأیید", f"approve:{order['id']}"),
                   btn("❌ رد", f"reject:{order['id']}")]])
    elif data == "adm:gifts":
        rows = conn.execute("SELECT * FROM gift_codes ORDER BY code").fetchall()
        buttons = [[btn(f"🗑 {r['code']} — {r['amount']:,} تومان ({r['used']}/{r['max_uses'] or '∞'})",
                         f"adm:gift_del:{r['code']}")] for r in rows[:90]]
        buttons.append([btn("➕ ساخت کد هدیه", "adm:gift_add")])
        buttons.append([btn("⬅️ بازگشت", "admin")])
        send(chat_id, "🎁 کدهای هدیه\n━━━━━━━━━━━━━━\nبرای حذف روی کد بزن:", buttons)
    elif data.startswith("adm:gift_del:"):
        code = data[len("adm:gift_del:"):]
        cur = conn.execute("DELETE FROM gift_codes WHERE code=?", (code,))
        conn.commit()
        send(chat_id, "کد هدیه حذف شد 🗑" if cur.rowcount else "این کد پیدا نشد.")
        handle_admin_callback(conn, chat_id, user_id, "adm:gifts")
    elif data == "adm:discounts":
        rows = conn.execute("SELECT * FROM discounts ORDER BY code").fetchall()
        buttons = [[btn(f"🗑 {r['code']} — {r['percent']}٪ ({r['used']}/{r['max_uses'] or '∞'})",
                         f"adm:discount_del:{r['code']}")] for r in rows[:90]]
        buttons.append([btn("➕ افزودن کد تخفیف", "adm:discount_add")])
        buttons.append([btn("⬅️ بازگشت", "admin")])
        send(chat_id, "🏷 کدهای تخفیف\n━━━━━━━━━━━━━━\nبرای حذف روی کد بزن:", buttons)
    elif data.startswith("adm:discount_del:"):
        code = data[len("adm:discount_del:"):]
        cur = conn.execute("DELETE FROM discounts WHERE code=?", (code,))
        conn.commit()
        send(chat_id, "کد تخفیف حذف شد 🗑" if cur.rowcount else "این کد پیدا نشد.")
        handle_admin_callback(conn, chat_id, user_id, "adm:discounts")
    elif data.startswith(("adm:ubal_add:", "adm:ubal_sub:", "adm:umanual:", "adm:umsg:")):
        action = data[4:]
        set_admin_action(conn, user_id, action)
        prompts = {"ubal_add": "مبلغ افزایش موجودی را به تومان بفرست:",
                   "ubal_sub": "مبلغ کاهش موجودی را به تومان بفرست:",
                   "umanual": "حجم و روز را این‌طور بفرست: حجم گیگ | روز\nمثلاً: 50 | 30",
                   "umsg": "متن پیام برای کاربر را بفرست:"}
        send(chat_id, prompts[action.split(":")[0]],
             [[btn("⬅️ بازگشت", f"adm:uview:{action.split(':', 1)[1]}")]])
    elif data.startswith("adm:uban:"):
        target = int(data.rsplit(":", 1)[1])
        conn.execute("UPDATE users SET banned=1-banned WHERE telegram_id=?", (target,))
        conn.commit()
        show_user_admin(conn, chat_id, target)
    elif data.startswith("adm:ureseller:"):
        target = int(data.rsplit(":", 1)[1])
        conn.execute("UPDATE users SET is_reseller=1-is_reseller WHERE telegram_id=?", (target,))
        conn.commit()
        show_user_admin(conn, chat_id, target)
    elif data.startswith("adm:utrial:"):
        target = int(data.rsplit(":", 1)[1])
        conn.execute("UPDATE users SET trial_used=0 WHERE telegram_id=?", (target,))
        conn.commit()
        show_user_admin(conn, chat_id, target)
    elif data.startswith("adm:uview:"):
        show_user_admin(conn, chat_id, int(data.rsplit(":", 1)[1]))
    elif data.startswith("adm:usvc:"):
        show_admin_service(conn, chat_id, int(data.rsplit(":", 1)[1]))
    elif data.startswith("adm:usvc_suspend:"):
        oid = int(data.rsplit(":", 1)[1])
        o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not o or o["status"] != "delivered":
            send(chat_id, "این سرویس فعال نیست.")
            show_admin_service(conn, chat_id, oid)
            return
        try:
            if o["client_email"]:
                get_panel_for_order(conn, o).set_enabled(o["client_email"], bool(o["suspended"]))
            conn.execute("UPDATE orders SET suspended=1-suspended WHERE id=?", (oid,))
            conn.commit()
        except Exception as exc:
            send(chat_id, f"❌ ناموفق بود: {exc}")
        show_admin_service(conn, chat_id, oid)
    elif data.startswith("adm:usvc_del:"):
        oid = int(data.rsplit(":", 1)[1])
        o = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
        if not o or o["status"] == "deleted":
            send(chat_id, "این سرویس پیدا نشد.")
            show_admin_service(conn, chat_id, oid)
            return
        try:
            if o["client_email"]:
                if not get_panel_for_order(conn, o).delete_client(o["client_email"]):
                    raise RuntimeError("پنل حذف را تأیید نکرد")
            conn.execute("UPDATE orders SET status='deleted' WHERE id=?", (oid,))
            conn.commit()
            send(chat_id, "سرویس حذف شد 🗑")
            show_user_admin(conn, chat_id, o["telegram_id"])
        except Exception as exc:
            send(chat_id, f"❌ حذف ناموفق بود: {exc}")
            show_admin_service(conn, chat_id, oid)
    elif data.startswith(("adm:usvc_gb:", "adm:usvc_gb_sub:", "adm:usvc_days:", "adm:usvc_days_sub:")):
        action = data[4:]
        set_admin_action(conn, user_id, action)
        verb = "کم کنم" if "_sub" in action else "اضافه کنم"
        send(chat_id, f"چند گیگ {verb}؟" if "gb" in action else f"چند روز {verb}؟",
             [[btn("⬅️ بازگشت", f"adm:usvc:{action.split(':', 1)[1]}")]])
    elif data == "adm:customers":
        rows = conn.execute(
            "SELECT u.telegram_id,u.first_name,u.username,u.balance,u.is_reseller,"
            "(SELECT COUNT(*) FROM orders o WHERE o.telegram_id=u.telegram_id AND o.status='delivered') services "
            "FROM users u ORDER BY u.created_at DESC LIMIT 30").fetchall()
        lines = ["👥 مشتری‌ها (آخرین ۳۰ نفر)"]
        for i, r in enumerate(rows, 1):
            lines.append("━━━━━━━━━━━━━━")
            lines.append(f"{i}. 👤 {r['first_name'] or '-'}")
            if r['username']:
                lines.append(f"🔗 @{r['username']}")
            lines.append(f"🆔 آیدی: {r['telegram_id']}")
            lines.append(f"💰 موجودی: {r['balance'] or 0:,} تومان")
            lines.append(f"💎 سرویس فعال: {r['services']}"
                         + ("  |  💼 نماینده" if r['is_reseller'] else ""))
        send_long(chat_id, "\n".join(lines), [[btn("⬅️ بازگشت", "admin")]])
    elif data == "adm:cryptos":
        rows = [[btn(f"{label} {'✅' if crypto_addr(conn, key) else '❌'}",
                     f"adm:crypto_{key}")] for key, label in CRYPTOS]
        rows.append([btn("⬅️ بازگشت", "admin")])
        send(chat_id, "₿ آدرس هر ارز را جدا وارد کن:\nروی هر ارز بزن و آدرس کیف پولش را بفرست. برای حذف بنویس: حذف", rows)
    elif data.startswith("adm:"):
        action = data[4:]
        if action.startswith("crypto_") and action not in ADMIN_PROMPTS:
            key = action[7:]
            label = dict(CRYPTOS).get(key, key)
            set_admin_action(conn, user_id, action)
            current = crypto_addr(conn, key)
            send(chat_id, f"آدرس کیف پول {label} را بفرست:" +
                 (f"\nمقدار فعلی: {current}" if current else "") +
                 "\nبرای حذف بنویس: حذف", [[btn("⬅️ بازگشت", "adm:cryptos")]])
            return
        if action in ADMIN_PROMPTS:
            set_admin_action(conn, user_id, action)
            current = get_setting(conn, action) if action in SETTING_DEFAULTS else ""
            hint = ""
            if current and action not in ("panel_password", "panel_api_token",
                                          "zarinpal_merchant_id"):
                hint = f"\nمقدار فعلی: {current}"
            back = {"discount_add": "adm:discounts", "gift_add": "adm:gifts",
                    "plan_add": "adm:plans", "panel_add": "adm:panels"}.get(action, "admin")
            send(chat_id, ADMIN_PROMPTS[action] + hint,
                 [[btn("⬅️ بازگشت", back)]])


def channel_gate(conn, chat_id, user_id):
    """True if the user may continue (no channel set, or already a member)."""
    channel = get_setting(conn, "channel_username").lstrip("@")
    if not channel or is_admin(user_id):
        return True
    try:
        member = tg("getChatMember", chat_id=f"@{channel}", user_id=user_id)
        if member.get("status") in ("member", "administrator", "creator"):
            return True
        # A restricted member is still a member; without this they are
        # locked out forever behind a join button they cannot use.
        if member.get("status") == "restricted" and member.get("is_member"):
            return True
    except Exception:
        return True  # bot is not channel admin yet; do not lock customers out
    try:
        tg("sendMessage", chat_id=chat_id, text="📣",
           reply_markup={"remove_keyboard": True})
        set_state(conn, f"glass_kb_cleared:{user_id}", "1")
    except Exception:
        pass
    send_inline(chat_id,
         "برای ادامه اول عضو کانال ما شو 📣\n"
         f"🔹 @{channel}",
         [[{"text": "📣 عضویت در کانال", "url": f"https://t.me/{channel}"}],
          [btn("✅ عضو شدم", "home", "success")]])
    return False


def handle_user_input(conn, chat_id, user, action, text):
    user_id = user["id"]
    if text == "لغو":
        set_admin_action(conn, user_id, None)
        main_menu(conn, chat_id, user_id)
        return True
    if action.startswith("gift_to:"):
        oid = int(action.split(":", 1)[1])
        try:
            recipient = int(text.strip())
        except ValueError:
            send(chat_id, "فقط آیدی عددی بفرست:")
            return True
        if recipient == user_id:
            send(chat_id, "هدیه به خودت ممکن نیست؛ آیدی دوستت رو بفرست:")
            return True
        if not user_row(conn, recipient) or is_banned(conn, recipient):
            send(chat_id, "این کاربر هنوز ربات رو استارت نکرده. اول بگو ربات رو استارت کنه، بعد دوباره بفرست.")
            return True
        set_admin_action(conn, user_id, None)
        order = conn.execute("SELECT * FROM orders WHERE id=? AND telegram_id=?",
                             (oid, user_id)).fetchone()
        if order and order["status"] == "checkout" and order["kind"] != "renewal":
            conn.execute("UPDATE orders SET gift_to=? WHERE id=? AND telegram_id=?",
                         (recipient, oid, user_id))
            conn.commit()
            send(chat_id, "🎁 گیرنده هدیه ثبت شد. بعد از پرداخت، سرویس مستقیم برای دوستت می‌ره.")
            # Re-fetch: the pre-update row still has gift_to=NULL, so the
            # checkout button would not show the recipient just entered.
            show_checkout(conn, chat_id, conn.execute(
                "SELECT * FROM orders WHERE id=?", (oid,)).fetchone())
        elif order and order["status"] == "delivered":
            cur = conn.execute(
                "UPDATE orders SET telegram_id=?, gift_to=NULL WHERE id=? AND telegram_id=?",
                (recipient, oid, user_id))
            conn.commit()
            if cur.rowcount == 0:
                send(chat_id, "این سرویس دیگر مال تو نیست.")
                main_menu(conn, chat_id, user_id)
                return True
            send(recipient, f"🎁 یه سرویس {SHOP_NAME} بهت هدیه داده شد! از «سرویس‌های من» ببینش.")
            send(chat_id, "🎁 سرویس به دوستت منتقل شد.")
            main_menu(conn, chat_id, user_id)
        else:
            send(chat_id, "این سفارش برای هدیه دادن فعال نیست.")
            main_menu(conn, chat_id, user_id)
        return True
    if action.startswith("discount:"):
        order_id = int(action.split(":", 1)[1])
        order = conn.execute("SELECT * FROM orders WHERE id=? AND telegram_id=?",
                             (order_id, user_id)).fetchone()
        code = text.strip().upper()
        if rate_limited(user_id, "discount_try", 10, 3600):
            set_admin_action(conn, user_id, None)
            send(chat_id, "تلاش‌های زیادی انجام شد؛ یک ساعت دیگر دوباره امتحان کن.")
            main_menu(conn, chat_id, user_id)
            return True
        discount = conn.execute(
            "SELECT * FROM discounts WHERE code=? AND active=1 "
            "AND (owner_id IS NULL OR owner_id=?)", (code, user_id)).fetchone()
        set_admin_action(conn, user_id, None)
        if not order or order["status"] != "checkout":
            send(chat_id, "این سفارش دیگر فعال نیست.")
            main_menu(conn, chat_id, user_id)
            return True
        reserved = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE discount_code=? AND id!=? "
            "AND status IN ('checkout','awaiting_receipt','pending_approval',"
            "'approved','delivering')", (code, order_id)).fetchone()[0]
        if not discount or (discount["max_uses"]
                            and discount["used"] + reserved >= discount["max_uses"]):
            send(chat_id, "کد تخفیف معتبر نیست ❌")
            show_checkout(conn, chat_id, order)
            return True
        conn.execute("UPDATE orders SET discount_code=? WHERE id=?", (code, order_id))
        conn.commit()
        send(chat_id, f"کد تخفیف {discount['percent']}٪ اعمال شد ✅")
        show_checkout(conn, chat_id, recalc_order_amount(conn, conn.execute(
            "SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()))
        return True
    if action == "wallet_amount" or action.startswith("wallet_crypto_amount"):
        try:
            amount = int(text.replace(",", "").replace("٬", ""))
            min_charge = int(get_setting(conn, "min_charge") or 0)
            if amount < min_charge:
                send(chat_id, f"حداقل شارژ کیف پول {min_charge:,} تومان است. مبلغ دیگری بفرست یا دکمه بازگشت رو بزن:")
                return True
            if amount <= 0 or amount > 10**12:
                raise ValueError
        except ValueError:
            send(chat_id, "مبلغ را به تومان و فقط عدد بفرست، یا دکمه بازگشت رو بزن:")
            return True
        if action == "wallet_amount" and not get_setting(conn, "card_number"):
            set_admin_action(conn, user_id, None)
            send(chat_id, "💳 شماره کارت هنوز تنظیم نشده است؛ با پشتیبانی هماهنگ کنید.")
            wallet_menu(conn, chat_id, user_id)
            return True
        if too_many_open_orders(conn, user_id):
            set_admin_action(conn, user_id, None)
            send(chat_id, "سفارش باز زیادی داری؛ اول آن‌ها را لغو یا کامل کن.")
            main_menu(conn, chat_id, user_id)
            return True
        set_admin_action(conn, user_id, None)
        now = int(time.time())
        cur = conn.execute(
            "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,created_at,updated_at) "
            "VALUES(?,'wallet',?,'awaiting_receipt','wallet_charge',?,?)",
            (user_id, amount, now, now))
        conn.commit()
        order = conn.execute("SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone()
        if action.startswith("wallet_crypto_amount"):
            key = action.split(":", 1)[1] if ":" in action else "usdt_trc20"
            wallet_addr = crypto_addr(conn, key)
            label = dict(CRYPTOS).get(key, key)
            if not wallet_addr:
                conn.execute("UPDATE orders SET status='cancelled' WHERE id=?", (order["id"],))
                conn.commit()
                send(chat_id, "آدرس ارز دیجیتال هنوز توسط مدیریت تنظیم نشده است.")
                main_menu(conn, chat_id, user_id)
                return True
            send(chat_id,
                 f"₿ شارژ کیف پول با ارز دیجیتال\nمبلغ: {amount:,} تومان\n\n"
                 f"به این آدرس {label} واریز کن:\n{wallet_addr}\n\n"
                 "سپس عکس یا هش تراکنش را همین‌جا ارسال کن.",
                 [[btn("❌ لغو سفارش", f"cancel_order:{order['id']}")],
                  [btn("⬅️ بازگشت", "home")]])
        else:
            card_instructions(conn, chat_id, order, "شارژ کیف پول")
        return True
    if action.startswith("qty:"):
        order_id = int(action.split(":", 1)[1])
        try:
            quantity = int(text)
            if not 1 <= quantity <= 20:
                raise ValueError
        except ValueError:
            send(chat_id, "تعداد را بین ۱ تا ۲۰ بفرست، یا دکمه بازگشت رو بزن:")
            return True
        set_admin_action(conn, user_id, None)
        cur = conn.execute(
            "UPDATE orders SET quantity=? WHERE id=? AND telegram_id=? "
            "AND status='checkout' AND kind!='renewal'",
            (quantity, order_id, user_id))
        conn.commit()
        if cur.rowcount == 0:
            send(chat_id, "این سفارش دیگر قابل تغییر نیست.")
            main_menu(conn, chat_id, user_id)
            return True
        order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        show_checkout(conn, chat_id, recalc_order_amount(conn, order))
        return True
    if action == "gift_redeem":
        if rate_limited(user_id, "gift_try", 10, 3600):
            set_admin_action(conn, user_id, None)
            send(chat_id, "تلاش‌های زیادی انجام شد؛ یک ساعت دیگر دوباره امتحان کن.")
            main_menu(conn, chat_id, user_id)
            return True
        code = text.strip().upper()
        gift = conn.execute("SELECT * FROM gift_codes WHERE code=? AND active=1",
                            (code,)).fetchone()
        set_admin_action(conn, user_id, None)
        if not gift or (gift["max_uses"] and gift["used"] >= gift["max_uses"]):
            send(chat_id, "کد هدیه معتبر نیست ❌")
            main_menu(conn, chat_id, user_id)
            return True
        cur = conn.execute(
            "UPDATE gift_codes SET used=used+1 WHERE code=? AND active=1 "
            "AND (max_uses=0 OR used<max_uses)", (code,))
        if cur.rowcount == 0:
            conn.rollback()
            send(chat_id, "کد هدیه معتبر نیست ❌")
            main_menu(conn, chat_id, user_id)
            return True
        conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?",
                     (gift["amount"], user_id))
        conn.commit()
        send(chat_id, f"🎟 {gift['amount']:,} تومان به کیف پولت اضافه شد.")
        main_menu(conn, chat_id, user_id)
        wallet_menu(conn, chat_id, user_id)
        return True
    if action == "wallet_transfer":
        if not setting_on(conn, "wallet_enabled"):
            set_admin_action(conn, user_id, None)
            send(chat_id, "کیف پول موقتاً غیرفعال است.")
            main_menu(conn, chat_id, user_id)
            return True
        try:
            target_text, amount_text = text.replace("|", " ").split()
            target, amount = int(target_text), int(amount_text)
            if amount <= 0 or amount > 10**12 or target == user_id:
                raise ValueError
        except ValueError:
            send(chat_id, "این‌طور بفرست: آیدی کاربر مبلغ\nمثلاً: 123456789 50000")
            return True
        if not user_row(conn, target) or is_banned(conn, target):
            send(chat_id, "موجودی کافی نیست یا کاربر مقصد پیدا نشد.")
            return True
        set_admin_action(conn, user_id, None)
        cur = conn.execute(
            "UPDATE users SET balance=balance-? WHERE telegram_id=? AND balance>=?",
            (amount, user_id, amount))
        if cur.rowcount == 0:
            conn.rollback()
            send(chat_id, "موجودی کافی نیست یا کاربر مقصد پیدا نشد.")
            return True
        conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?", (amount, target))
        conn.commit()
        send(chat_id, f"✅ {amount:,} تومان منتقل شد.")
        try:
            send(target, f"👛 {amount:,} تومان به کیف پولت منتقل شد.")
        except Exception:
            pass
        return True
    if action == "custom_service":
        parts = [x.strip() for x in text.split("|")]
        try:
            name, gb, days = exact_service_name(parts[0]), float(parts[1]), int(parts[2])
            daily = float(parts[3]) if len(parts) > 3 else 0
            import math as _math
            if (not name or not _math.isfinite(gb) or not 1 <= gb <= 500
                    or not 1 <= days <= 365 or not _math.isfinite(daily)
                    or daily < 0):
                raise ValueError
        except (ValueError, IndexError):
            send(chat_id, "این‌طور بفرست:\nنام سرویس | حجم گیگ | روز | محدودیت روزانه گیگ\nمثلاً: سرویس من | 50 | 30 | 2")
            return True
        try:
            per_gb = float(get_setting(conn, "price_per_gb") or 0)
        except ValueError:
            per_gb = 0
        if per_gb <= 0:
            send(chat_id, "سرویس دلخواه فعلاً فعال نیست؛ با پشتیبانی هماهنگ کنید.")
            set_admin_action(conn, user_id, None)
            main_menu(conn, chat_id, user_id)
            return True
        if too_many_open_orders(conn, user_id):
            set_admin_action(conn, user_id, None)
            send(chat_id, "سفارش باز زیادی داری؛ اول آن‌ها را لغو یا کامل کن.")
            main_menu(conn, chat_id, user_id)
            return True
        set_admin_action(conn, user_id, None)
        import math as _math2
        price = max(1, _math2.ceil(gb * per_gb))
        # Timestamp-only ids collide when two custom orders land in the
        # same second (PK conflict crashed the update with no reply).
        plan_id = f"custom_{user_id}_{secrets.token_hex(4)}"
        conn.execute(
            "INSERT INTO plans(id,title,gb,days,price,category) VALUES(?,?,?,?,?,'سرویس دلخواه')",
            (plan_id, name, gb, days, price))
        now = int(time.time())
        cur = conn.execute(
            "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,service_name,daily_limit,created_at,updated_at) "
            "VALUES(?,?,?,'checkout','purchase',?,?,?,?)",
            (user_id, plan_id, price, name, daily, now, now))
        conn.commit()
        show_checkout(conn, chat_id, conn.execute(
            "SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone())
        return True
    if action.startswith("config_name:"):
        order_id = int(action.split(":", 1)[1])
        set_admin_action(conn, user_id, None)
        name = exact_service_name(text)
        cur = conn.execute("UPDATE orders SET service_name=? WHERE id=? AND telegram_id=? AND status='checkout'",
                     (name or None, order_id, user_id))
        conn.commit()
        if cur.rowcount and name:
            send(chat_id, f"✏️ اسم کانفیگ «{name}» ثبت شد ✅")
        elif cur.rowcount:
            send(chat_id, "✏️ اسم کانفیگ پاک شد؛ اسم پیش‌فرض استفاده می‌شه.")
        else:
            send(chat_id, "این سفارش دیگر فعال نیست؛ اسم ثبت نشد.")
        order = conn.execute(
            "SELECT * FROM orders WHERE id=? AND telegram_id=?",
            (order_id, user_id)).fetchone()
        if order and order["status"] == "checkout":
            show_checkout(conn, chat_id, order)
        else:
            main_menu(conn, chat_id, user_id)
        return True
    if action.startswith("rename:"):
        order_id = int(action.split(":", 1)[1])
        new_name = exact_service_name(text)
        if not new_name:
            send(chat_id, "نام خالیه؛ یک نام بفرست یا دکمه بازگشت رو بزن:")
            return True
        set_admin_action(conn, user_id, None)
        row = conn.execute(
            "SELECT config_link FROM orders WHERE id=? AND telegram_id=? "
            "AND status='delivered'", (order_id, user_id)).fetchone()
        if not row:
            send(chat_id, "این سرویس پیدا نشد؛ نام تغییر نکرد.")
            show_my(conn, chat_id, user_id)
            return True
        new_link = row["config_link"]
        if new_link:
            lines = []
            for line in new_link.splitlines():
                if line.startswith("vmess://"):
                    # The remark lives inside the base64 payload; a
                    # "#name" fragment would corrupt the link.
                    lines.append(line)
                    continue
                base, _, frag = line.partition("#")
                old = urllib.parse.unquote(frag)
                loc = old.split(" | ", 1)[1] if " | " in old else old
                lines.append(base + "#" + urllib.parse.quote(f"{new_name} | {loc}"))
            new_link = "\n".join(lines)
        conn.execute("UPDATE orders SET service_name=?, config_link=? WHERE id=? AND telegram_id=? AND status='delivered'",
                     (new_name, new_link, order_id, user_id))
        conn.commit()
        send(chat_id, "نام سرویس تغییر کرد ✅")
        show_my(conn, chat_id, user_id)
        return True
    if action == "wallet_stars_amount":
        try:
            amount = int(text.replace(",", "").replace("٬", ""))
            min_charge = int(get_setting(conn, "min_charge") or 0)
            if amount < min_charge:
                send(chat_id, f"حداقل شارژ کیف پول {min_charge:,} تومان است. مبلغ دیگری بفرست یا دکمه بازگشت رو بزن:")
                return True
            if amount <= 0 or amount > 10**12:
                raise ValueError
        except ValueError:
            send(chat_id, "مبلغ شارژ را به تومان عددی بفرست، یا دکمه بازگشت رو بزن:")
            return True
        set_admin_action(conn, user_id, None)
        send_stars_invoice(chat_id, amount, f"wallet:{user_id}:{amount}",
                           "شارژ کیف پول")
        return True
    if action == "support":
        en = user_lang(conn, user_id) == "en"
        if len(text) > 3500:
            send(chat_id,
                 "Message is too long; please keep it under 3500 characters:"
                 if en else
                 "پیامت خیلی طولانیه؛ زیر ۳۵۰۰ حرف بفرست:")
            return True  # prompt stays armed
        recent = conn.execute(
            "SELECT COUNT(*) c FROM tickets WHERE telegram_id=? "
            "AND created_at>?", (user_id, int(time.time()) - 3600)).fetchone()["c"]
        if recent >= 5 and not is_admin(user_id):
            set_admin_action(conn, user_id, None)
            send(chat_id,
                 "Too many support tickets in the last hour; please wait."
                 if en else
                 "در یک ساعت گذشته تیکت زیادی فرستادی؛ کمی صبر کن.")
            main_menu(conn, chat_id, user_id)
            return True
        set_admin_action(conn, user_id, None)
        cur = conn.execute(
            "INSERT INTO tickets(telegram_id,text,created_at) VALUES(?,?,?)",
            (user_id, text, int(time.time())))
        conn.commit()
        ticket_text = (
            f"💬 تیکت پشتیبانی #{cur.lastrowid}\n"
            f"کاربر: {user.get('first_name','')} (@{user.get('username','-')}) [{user_id}]\n\n{text}")
        rows = [[btn("✉️ پاسخ", f"ticket_reply:{cur.lastrowid}")]]
        delivered = False
        if get_setting(conn, "report_chat_id"):
            delivered = report_event(conn, ticket_text, rows, category="support")
        if not delivered and ADMIN_ID:
            try:
                notify_admin(ticket_text, rows)
                delivered = True
            except Exception:
                delivered = False
        if delivered:
            send(chat_id, "Your message was sent to support ✅" if en
                 else "پیام شما برای پشتیبانی ارسال شد ✅")
        else:
            send(chat_id,
                 "Your ticket was saved, but support is not configured yet."
                 if en else
                 "تیکت شما ثبت شد، ولی پشتیبانی هنوز توسط مدیریت تنظیم نشده است.")
        main_menu(conn, chat_id, user_id)
        return True
    return False


class StopBot(Exception):
    pass


def create_checkout_order(conn, chat_id, user, plan_id):
    """Create a checkout order for a plan (deep link / Mini App buy)."""
    if not channel_gate(conn, chat_id, user["id"]):
        return True
    plan = get_plans(conn).get(str(plan_id))
    if not plan or plan.get("category") in ("سرویس دلخواه", "حجم اضافه") \
            or not plan_panel_available(conn, plan):
        send(chat_id, STRINGS[user_lang(conn, user["id"])]["plan_unavailable"])
        main_menu(conn, chat_id, user["id"])
        return True
    if too_many_open_orders(conn, user["id"]):
        send(chat_id, "سفارش باز زیادی داری؛ اول آن‌ها را لغو یا کامل کن.")
        main_menu(conn, chat_id, user["id"])
        return True
    now = int(time.time())
    cur = conn.execute(
        "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,created_at,updated_at) "
        "VALUES(?,?,?,'checkout','purchase',?,?)",
        (user["id"], str(plan_id), effective_price(conn, user["id"], plan),
         now, now))
    conn.commit()
    order = conn.execute("SELECT * FROM orders WHERE id=?",
                         (cur.lastrowid,)).fetchone()
    show_checkout(conn, chat_id, order)
    return True


def route_start_payload(conn, chat_id, user, payload):
    """Handle /start <payload> and Mini App actions. True if handled.

    buy_<plan_id> opens checkout for that plan; trial/wallet/support/my/
    home (and buy) route to the existing flows. ref_<id> is handled by
    the caller before this and is not consumed here."""
    payload = str(payload or "").strip()
    if not payload or payload.startswith("ref_"):
        return False
    if payload.startswith("buy_"):
        return create_checkout_order(conn, chat_id, user, payload[4:])
    routes = {"buy": "buy", "trial": "trial", "wallet": "wallet",
              "support": "support", "my": "my", "home": "home"}
    if payload in routes:
        handle_callback(conn, {"id": "text-menu", "from": user,
                               "message": {"chat": {"id": chat_id}},
                               "data": routes[payload]})
        return True
    return False


def handle_web_app_data(conn, chat_id, user, raw):
    """Mini App sendData payload: JSON {action, plan_id}."""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        data = None
    if not isinstance(data, dict):
        main_menu(conn, chat_id, user["id"])
        return True
    action = str(data.get("action") or "").strip()
    plan_id = data.get("plan_id")
    if action == "buy" and plan_id:
        return create_checkout_order(conn, chat_id, user, plan_id)
    if action.startswith("buy_"):
        return create_checkout_order(conn, chat_id, user, action[4:])
    if route_start_payload(conn, chat_id, user, action):
        return True
    main_menu(conn, chat_id, user["id"])
    return True


def handle_message(conn, msg):
    user = msg.get("from") or {}
    if not user.get("id") or not (msg.get("chat") or {}).get("id"):
        return
    register_admin(user)
    chat_id = msg["chat"]["id"]
    if msg["chat"].get("type") != "private":
        text_g = (msg.get("text") or "").strip()
        if is_admin(user.get("id")) and text_g.split("@")[0] in (
                "/setreport", "ثبت گروه گزارش"):
            created, existing, failed = setup_report_group(conn, chat_id)
            if failed:
                send(chat_id, "⚠️ گروه گزارش ثبت شد، ولی تاپیک‌ها ساخته نشدند.\n"
                              "۱. روی اسم گروه بزن ← «ویرایش» ← «موضوع‌ها» (Topics) رو روشن کن.\n"
                              "۲. ربات رو ادمین گروه کن و دسترسی «مدیریت موضوع‌ها» رو بده.\n"
                              "۳. بعد دوباره همین‌جا بزن: /setreport")
            else:
                send(chat_id, "✅ گروه گزارش ثبت شد و هر ۱۱ تاپیک آماده است:\n"
                              + "\n".join(REPORT_TOPICS.values())
                              + "\n\nاز این به بعد هر گزارش توی تاپیک خودش میاد. "
                                "برای تست، توی ربات از «⚙️ تنظیمات مدیریت» ← "
                                "«👥 گروه گزارش و تاپیک‌ها» دکمه «🧪 ارسال گزارش تستی» رو بزن.")
        return
    remember_user(conn, user)
    if (not is_admin(user["id"]) and not msg.get("successful_payment")
            and rate_limited(user["id"], "message", 30, 60)):
        return  # flood: drop silently, replying would amplify it
    if is_banned(conn, user["id"]) and not msg.get("successful_payment"):
        send(chat_id, "دسترسی شما مسدود شده است.")
        return
    if not msg.get("successful_payment") and not channel_gate(conn, chat_id, user["id"]):
        return
    if (is_admin(user["id"]) and msg.get("document")
            and get_admin_action(conn, user["id"]) == "restore_backup"):
        set_admin_action(conn, user["id"], None)
        import tempfile
        try:
            with tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / "restore.db"
                download_telegram_file(msg["document"].get("file_id", ""), dest)
                counts = restore_db_backup(conn, dest)
            report_event(conn, "♻️ دیتابیس از بکاپ بازیابی شد.", category="backup")
            send(chat_id,
                 "♻️ بازیابی انجام شد ✅\n"
                 + "\n".join(f"• {k}: {v}" for k, v in counts.items()),
                 [[btn("⬅️ بازگشت", "admin")]])
        except Exception as exc:
            send(chat_id, f"♻️ بازیابی ناموفق بود؛ دیتابیس فعلی دست نخورده است:\n{exc}",
                 [[btn("⬅️ بازگشت", "admin")]])
        return
    contact = msg.get("contact")
    if contact and contact.get("user_id") == user.get("id"):
        phone = "".join(ch for ch in _ascii_digits(contact.get("phone_number", ""))
                        if ch.isdigit())
        action = get_admin_action(conn, user["id"])
        dup = conn.execute(
            "SELECT telegram_id FROM users WHERE phone=? AND trial_used=1 AND telegram_id!=?",
            (phone, user["id"])).fetchone()
        conn.execute("UPDATE users SET phone=? WHERE telegram_id=?", (phone, user["id"]))
        conn.commit()
        if action == "trial_phone":
            set_admin_action(conn, user["id"], None)
            if get_setting(conn, "maintenance") == "1" and not is_admin(user["id"]):
                # Contact handling runs before the maintenance gate;
                # sharing a number must not bypass it into a trial.
                send(chat_id, "🔧 فروشگاه موقتاً در حال تعمیرات است؛ کمی بعد دوباره سر بزن.")
                return
            if dup:
                send(chat_id, "با این شماره قبلاً تست رایگان گرفته شده است.")
                main_menu(conn, chat_id, user["id"])
            else:
                do_trial(conn, chat_id, user)
            return
        # Sharing a contact outside the trial flow used to fall through
        # to main_menu while any awaiting input state stayed armed, so
        # the next text was silently consumed by the old prompt.
        if not action:
            main_menu(conn, chat_id, user["id"])
        return
    payment = msg.get("successful_payment")
    if payment:
        payload = payment.get("invoice_payload", "")
        charge_id = payment.get("telegram_payment_charge_id", "")
        total = payment.get("total_amount") or 0
        valid = (payment.get("currency") == "XTR" and bool(charge_id)
                 and not is_banned(conn, user["id"]))
        if charge_id and get_state(conn, f"stars_charge:{charge_id}"):
            return  # replay of an already-processed payment
        handled = False
        try:
            if valid and payload.startswith("wallet:"):
                _, uid, amount = payload.split(":")
                uid, amount = int(uid), int(amount)
                if (uid == user["id"] and 0 < amount <= 10**12
                        and total == expected_stars(conn, amount)):
                    # Marker + credit in ONE transaction: a crash or a
                    # redelivered update can never credit twice.
                    cur = conn.execute(
                        "INSERT INTO state(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO NOTHING",
                        (f"stars_charge:{charge_id}", "1"))
                    if cur.rowcount == 0:
                        conn.rollback()
                        return
                    conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?",
                                 (amount, uid))
                    conn.commit()
                    handled = True
                    try:
                        send(chat_id, f"⭐ کیف پول {amount:,} تومان با استارز شارژ شد.")
                    except Exception:
                        pass
            elif valid and payload.startswith("order:"):
                order = conn.execute("SELECT * FROM orders WHERE id=?",
                                     (int(payload.split(":", 1)[1]),)).fetchone()
                plan = get_plans(conn).get(order["plan_id"]) if order else None
                if order and order["payment_ref"] == f"stars:{charge_id}":
                    # This exact charge already paid for the order
                    # (crash/redelivery after approval): never refund
                    # a delivered/approved service.
                    handled = True
                    set_state(conn, f"stars_charge:{charge_id}", "1")
                elif (order and plan and order["telegram_id"] == user["id"]
                        and order["status"] == "checkout"
                        and (order["amount"] or 0) > 0
                        and total == expected_stars(conn, order["amount"])):
                    cur = conn.execute(
                        "INSERT INTO state(key,value) VALUES(?,?) "
                        "ON CONFLICT(key) DO NOTHING",
                        (f"stars_charge:{charge_id}", "1"))
                    if cur.rowcount == 0:
                        conn.rollback()
                        return
                    conn.execute(
                        "UPDATE orders SET status='approved', payment_ref=?, "
                        "updated_at=? WHERE id=?",
                        (f"stars:{charge_id}", int(time.time()), order["id"]))
                    conn.commit()
                    handled = True
                    try:
                        deliver(conn, order, plan)
                    except Exception as exc:
                        # Paid but not provisioned: keep 'approved' so admin
                        # can retry from pending list; never silently drop.
                        try:
                            send(chat_id, "⭐ پرداخت انجام شد ولی ساخت کانفیگ ناموفق بود؛ مدیریت پیگیری می‌کند.")
                        except Exception:
                            pass
                        if ADMIN_ID:
                            notify_admin(f"⚠️ سفارش استارز #{order['id']} پرداخت شد ولی تحویل نشد: {exc}\nاز «سفارش‌های در انتظار» دوباره تأییدش کن.")
        except (ValueError, IndexError, TypeError):
            conn.rollback()
            handled = False
        if not handled:
            refunded = refund_stars(user["id"], charge_id)
            if charge_id:
                set_state(conn, f"stars_charge:{charge_id}",
                          "refunded" if refunded else "refund_failed")
            try:
                send(chat_id, "⭐ پرداخت استارز معتبر نبود و مبلغ برگشت خورد."
                     if refunded else
                     "⭐ پرداخت استارز معتبر نبود؛ برگشت مبلغ ناموفق بود، با پشتیبانی در تماس باشید.")
            except Exception:
                pass
        return
    text = (msg.get("text") or "").strip()
    if is_banned(conn, user["id"]):
        send(chat_id, "دسترسی شما مسدود شده است.")
        return
    if get_setting(conn, "maintenance") == "1" and not is_admin(user["id"]):
        send(chat_id, "🔧 فروشگاه موقتاً در حال تعمیرات است؛ کمی بعد دوباره سر بزن.")
        return
    web_app_data = msg.get("web_app_data")
    if web_app_data:
        set_admin_action(conn, user["id"], None)
        raw = (web_app_data.get("data") if isinstance(web_app_data, dict)
               else web_app_data)
        handle_web_app_data(conn, chat_id, user, raw)
        return
    if text.startswith("/start ref_"):
        try:
            referrer = int(text.split("ref_", 1)[1].split()[0])
            row = user_row(conn, user["id"])
            bought = conn.execute(
                "SELECT 1 FROM orders WHERE telegram_id=? "
                "AND status='delivered' AND amount>0 LIMIT 1",
                (user["id"],)).fetchone()
            if (referrer != user["id"] and row and not row["referred_by"]
                    and not bought and user_row(conn, referrer)
                    and not is_banned(conn, referrer)):
                conn.execute("UPDATE users SET referred_by=? WHERE telegram_id=?",
                             (referrer, user["id"]))
                conn.commit()
        except (ValueError, IndexError):
            pass
    # Menu slash commands are navigation: never consume one as prompt or
    # receipt input, even while another input step is armed.
    slash = text.split(maxsplit=1)[0].split("@", 1)[0].lower() if text else ""
    if slash == "/start" or slash in SLASH_COMMAND_ROUTES:
        set_admin_action(conn, user["id"], None)
        if slash == "/start":
            parts = text.split(maxsplit=1)
            payload = parts[1].split()[0] if len(parts) > 1 else ""
            if payload and route_start_payload(conn, chat_id, user, payload):
                return
            main_menu(conn, chat_id, user["id"])
        else:
            handle_callback(conn, {
                "id": "text-menu", "from": user,
                "message": {"chat": {"id": chat_id}},
                "data": SLASH_COMMAND_ROUTES[slash]})
        return
    if is_back_text(text):
        row = conn.execute("SELECT options FROM menu_state WHERE telegram_id=?",
                           (user["id"],)).fetchone()
        destination = None
        mapping = {}
        if row:
            try:
                mapping = json.loads(row["options"])
            except (ValueError, TypeError):
                mapping = {}
            if isinstance(mapping, dict):
                destination = mapping.get(text)
        # Backing out of a payment keyboard (it carries cancel_order:<id>)
        # abandons that receipt wait; otherwise the next free text/photo
        # would silently be submitted as the payment receipt. Back from
        # unrelated screens leaves a background receipt wait untouched.
        if isinstance(mapping, dict):
            for value in mapping.values():
                if isinstance(value, str) and value.startswith("cancel_order:"):
                    try:
                        conn.execute(
                            "UPDATE orders SET status='cancelled', updated_at=? "
                            "WHERE id=? AND telegram_id=? AND status='awaiting_receipt'",
                            (int(time.time()), int(value.split(":", 1)[1]), user["id"]))
                        conn.commit()
                    except ValueError:
                        pass
        awaiting_row = conn.execute(
            "SELECT action FROM admin_state WHERE telegram_id=?",
            (user["id"],)).fetchone()
        set_admin_action(conn, user["id"], None)
        if destination and destination not in ("admin", "home"):
            handle_callback(conn, {"id": "text-menu", "from": user,
                                   "message": {"chat": {"id": chat_id}},
                                   "data": destination})
        elif destination == "admin" or (
                destination != "home" and is_admin(user["id"]) and awaiting_row
                and awaiting_row["action"] not in
                ("gift_redeem", "support", "custom_service", "wallet_amount",
                 "wallet_stars_amount", "wallet_crypto_amount", "wallet_transfer")):
            admin_menu(conn, chat_id)
        else:
            main_menu(conn, chat_id, user["id"])
        return
    # Main-menu text routes: new emoji-first labels, old emoji-last
    # labels (keyboards cached from before the rename) and plain words.
    commands = {
        "خرید": "buy", "خرید اشتراک": "buy", "خرید سرویس جدید": "buy",
        "خرید سرویس جدید 💳": "buy", "تست رایگان": "trial",
        "تست رایگان 🪄": "trial", "سرویس‌های من": "my",
        "سرویس‌های من 💎": "my", "سرویس های من": "my",
        "کیف‌پول": "wallet", "کیف‌پول 👝": "wallet",
        "ثبت کد هدیه": "gift_redeem", "ثبت کد هدیه 🎁": "gift_redeem",
        "کسب درآمد": "referral", "کسب درآمد 🤑": "referral",
        "مرکز آموزش": "tutorial", "مرکز آموزش 📘": "tutorial", "کیف پول": "wallet",
        "مدیریت": "admin", "تنظیمات مدیریت": "admin", "پشتیبانی": "support",
        "پشتیبانی 💬": "support", "تنظیمات مدیریت ⚙️": "admin",
        "اشتراک‌های من": "my", "حساب من": "account", "قوانین": "rules",
        "قوانین خرید": "rules", "دعوت دوستان": "referral", "اکانت تست": "trial",
        "منو": "home", "خانه": "home", "بازگشت": "home",
        "بازگشت ➡️": "home", "⬅️ بازگشت": "home",
        "💳 خرید سرویس جدید": "buy", "🪄 تست رایگان": "trial",
        "💎 سرویس‌های من": "my", "👝 کیف‌پول": "wallet",
        "🎁 ثبت کد هدیه": "gift_redeem", "🤑 کسب درآمد": "referral",
        "📘 مرکز آموزش": "tutorial", "💬 پشتیبانی": "support",
        "🎡 گردونه شانس": "wheel", "گردونه شانس 🎡": "wheel",
        "گردونه شانس": "wheel",
        "🌐 English": "lang_toggle", "🌐 فارسی": "lang_toggle",
        "💳 Buy a new service": "buy", "💎 My services": "my",
        "🪄 Free trial": "trial", "👝 Wallet": "wallet",
        "💬 Support": "support", "📘 Tutorial center": "tutorial",
    }
    awaiting = conn.execute("SELECT action FROM admin_state WHERE telegram_id=?",
                            (user["id"],)).fetchone()
    if awaiting and text:
        action = awaiting["action"] or ""
        user_action = action in (
            "gift_redeem", "support", "custom_service", "wallet_amount",
            "wallet_stars_amount", "wallet_transfer", "trial_phone") or \
            action.startswith(("gift_to:", "discount:", "qty:", "config_name:",
                               "rename:", "wallet_crypto_amount"))
        # Admin prompts consume input verbatim (e.g. broadcast text that
        # happens to equal a button label must be broadcast, not
        # navigate away and silently drop the broadcast).
        if user_action or not is_admin(user["id"]):
            row = conn.execute("SELECT options FROM menu_state WHERE telegram_id=?",
                               (user["id"],)).fetchone()
            mapping = {}
            if row:
                try:
                    mapping = json.loads(row["options"])
                except (ValueError, TypeError):
                    mapping = {}
            if isinstance(mapping, dict) and text in mapping:
                set_admin_action(conn, user["id"], None)
                handle_callback(conn, {"id": "text-menu", "from": user,
                                       "message": {"chat": {"id": chat_id}},
                                       "data": mapping[text]})
                return
        # Escape hatch: an exact main-menu label or a slash command
        # while a customer prompt is armed is navigation, not prompt
        # input (it used to become a support ticket / gift code / amount
        # error and trap the user in the prompt).
        if user_action and (text in commands or text.startswith("/")):
            set_admin_action(conn, user["id"], None)
            awaiting = None
    if awaiting and text:
        if handle_user_input(conn, chat_id, user, awaiting["action"], text):
            return
    if is_admin(user.get("id")):
        row = conn.execute("SELECT action FROM admin_state WHERE telegram_id=?",
                           (user["id"],)).fetchone()
        if row and text and handle_admin_input(conn, chat_id, user["id"], row["action"], text):
            return
    if is_admin(user.get("id")) and text in ("قطع کن", "توقف", "/stop"):
        send(chat_id, "بات فروش خاموش شد.")
        raise StopBot()
    if text == "⚙️ تنظیمات مدیریت" and is_admin(user.get("id")):
        admin_menu(conn, chat_id)
        return
    if text == "📦 اشتراک‌های من":
        show_my(conn, chat_id, user["id"])
        return
    if text == "🛒 خرید اشتراک":
        if channel_gate(conn, chat_id, user["id"]):
            lang = user_lang(conn, user["id"])
            rows = [[btn(plan_text(p, lang), f"plan:{pid}")] for pid, p in list(get_plans(conn).items())[:90] if p.get("category") not in ("سرویس دلخواه", "حجم اضافه") and plan_panel_available(conn, p)]
            rows.append([btn(STRINGS[lang]["back"], "home")])
            send(chat_id, STRINGS[lang]["choose_plan"], rows)
        return

    # Text-only menu: reply with the option number, or type a command word.
    normalized = text.translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
    menu_data = commands.get(text)
    if menu_data is None:
        row = conn.execute("SELECT options FROM menu_state WHERE telegram_id=?",
                           (user["id"],)).fetchone()
        if row:
            try:
                mapping = json.loads(row["options"])
            except (ValueError, TypeError):
                mapping = {}
            if isinstance(mapping, dict) and text in mapping:
                menu_data = mapping[text]
    if menu_data and menu_data.startswith("url:"):
        send(chat_id, menu_data[4:])
        return
    if menu_data is None and normalized.isdigit():
        row = conn.execute("SELECT options FROM menu_state WHERE telegram_id=?",
                           (user["id"],)).fetchone()
        if row:
            options = json.loads(row["options"])
            index = int(normalized) - 1
            if isinstance(options, list) and 0 <= index < len(options):
                menu_data = options[index]
    if menu_data:
        handle_callback(conn, {
            "id": "text-menu", "from": user,
            "message": {"chat": {"id": chat_id}}, "data": menu_data})
        return

    # Awaiting a payment receipt?
    if text and is_back_text(text):
        conn.execute("UPDATE orders SET status='cancelled' WHERE telegram_id=? AND status='awaiting_receipt'",
                     (user["id"],))
        conn.commit()
        main_menu(conn, chat_id, user["id"])
        return
    pending = conn.execute(
        "SELECT * FROM orders WHERE telegram_id=? AND status='awaiting_receipt' ORDER BY id DESC LIMIT 1",
        (user["id"],),
    ).fetchone()
    text_is_receipt = False
    if pending and text and not text.startswith("/"):
        row = conn.execute("SELECT options FROM menu_state WHERE telegram_id=?",
                           (user["id"],)).fetchone()
        mapping = {}
        if row:
            try:
                mapping = json.loads(row["options"])
            except (ValueError, TypeError):
                mapping = {}
        on_payment_screen = isinstance(mapping, dict) and (
            f"cancel_order:{pending['id']}" in mapping.values())
        looks_like_hash = len(text) >= 20 and " " not in text
        text_is_receipt = on_payment_screen or looks_like_hash
    # A slash command is navigation, never a receipt ("/start" used to be
    # submitted as receipt text while a payment was awaiting one).
    if pending and (msg.get("photo") or msg.get("document")
                    or text_is_receipt):
        file_id = (msg["photo"][-1]["file_id"] if msg.get("photo")
                   else (msg.get("document") or {}).get("file_id", ""))
        text = text or (msg.get("caption") or "").strip()
        conn.execute(
            "UPDATE orders SET status='pending_approval', receipt_file_id=?, updated_at=? WHERE id=?",
            (file_id, int(time.time()), pending["id"]),
        )
        conn.commit()
        plan = get_plans(conn).get(pending["plan_id"], {})
        kind_text = "شارژ کیف پول" if pending["kind"] == "wallet_charge" else "خرید اشتراک"
        caption = (
            f"🧾 {kind_text} #{pending['id']}\nکاربر: {user.get('first_name','')} "
            f"(@{user.get('username','-')}) [{user['id']}]\n"
            f"پلن: {plan_text(plan) if plan else pending['plan_id']}\n"
            f"مبلغ: {pending['amount']:,} تومان"
        )
        if text:
            caption += f"\nتوضیح مشتری: {text}"
        rows = [[btn("✅ تأیید و تحویل", f"approve:{pending['id']}"),
                 btn("❌ رد", f"reject:{pending['id']}")]]
        caption = caption[:1000]
        group = get_setting(conn, "report_chat_id")
        forwarded = False
        if group:
            try:
                thread = report_thread(conn, "payments")
                if file_id and msg.get("photo"):
                    kw = {"chat_id": int(group), "photo": file_id, "caption": caption,
                          "reply_markup": keyboard(rows)}
                    if thread:
                        kw["message_thread_id"] = thread
                    tg("sendPhoto", **kw)
                elif file_id:
                    kw = {"chat_id": int(group), "document": file_id, "caption": caption,
                          "reply_markup": keyboard(rows)}
                    if thread:
                        kw["message_thread_id"] = thread
                    tg("sendDocument", **kw)
                else:
                    thread = report_thread(conn, "payments")
                    if thread:
                        tg("sendMessage", chat_id=int(group), text=caption,
                           message_thread_id=thread, reply_markup=keyboard(rows))
                    else:
                        send_inline(int(group), caption, rows)
                forwarded = True
            except Exception as exc:
                print(f"receipt forward to group failed: {exc}")
        if not forwarded and ADMIN_ID:
            try:
                if file_id and msg.get("photo"):
                    tg("sendPhoto", chat_id=ADMIN_ID, photo=file_id, caption=caption,
                       reply_markup=keyboard(rows))
                elif file_id:
                    tg("sendDocument", chat_id=ADMIN_ID, document=file_id, caption=caption,
                       reply_markup=keyboard(rows))
                else:
                    notify_admin(caption, rows)
            except Exception as exc:
                print(f"receipt forward to admin failed: {exc}")
        send(chat_id, "رسید شما دریافت شد ✅\nبعد از بررسی و تأیید، کانفیگ همین‌جا ارسال می‌شود.")
        return

    if text.startswith("/admin") and is_admin(user.get("id")):
        set_admin_action(conn, user["id"], None)
        admin_menu(conn, chat_id)
    elif text.startswith("/start") or text == "منو":
        set_admin_action(conn, user["id"], None)
        main_menu(conn, chat_id, user["id"])
    elif text.startswith("/my"):
        set_admin_action(conn, user["id"], None)
        show_my(conn, chat_id, user["id"])
    else:
        # Sticker/empty/photo-without-receipt while a prompt was armed
        # used to show the menu but keep the prompt armed, so the next
        # text was silently consumed by the old prompt.
        set_admin_action(conn, user["id"], None)
        main_menu(conn, chat_id, user["id"])


def show_my(conn, chat_id, telegram_id):
    rows = conn.execute(
        "SELECT * FROM orders WHERE telegram_id=? AND status='delivered' AND kind NOT IN ('renewal','wallet_charge') ORDER BY id DESC LIMIT 20",
        (telegram_id,),
    ).fetchall()
    en = user_lang(conn, telegram_id) == "en"
    if not rows:
        channel = get_setting(conn, "channel_username").lstrip("@")
        text = "You have no active services" if en else "شما هیچ سرویس فعالی ندارید"
        if channel:
            text += f"\n🔹 @{channel}"
        send(chat_id, text, [[btn(STRINGS["en" if en else "fa"]["home"], "home")]])
        return
    buttons = []
    for order in rows:
        plan = get_plans(conn).get(order["plan_id"], {})
        label = f"💎 {'Service' if en else 'سرویس'} #{order['id']}"
        if order["service_name"]:
            label += f" — {order['service_name']}"
        if order["expires_at"]:
            days_left = max(0, (order["expires_at"] - int(time.time())) // 86400)
            label += f" ({days_left} {'days' if en else 'روز'})"
        buttons.append([btn(label, f"service:{order['id']}")])
    buttons.append([btn(STRINGS["en" if en else "fa"]["back"], "home")])
    send(chat_id,
         "💎 Your services:\nTap a service to see its config 👇" if en
         else "💎 سرویس‌های شما:\nبرای دیدن کانفیگ هر سرویس، روی دکمه خودش بزن 👇",
         buttons)


def show_service(conn, chat_id, telegram_id, order_id):
    order = conn.execute(
        "SELECT * FROM orders WHERE id=? AND telegram_id=? AND status='delivered'",
        (order_id, telegram_id)).fetchone()
    if not order:
        send(chat_id, "این سرویس پیدا نشد.")
        show_my(conn, chat_id, telegram_id)
        return
    plan = get_plans(conn).get(order["plan_id"], {})
    buyer_id = order["telegram_id"]
    if order["gift_to"]:
        conn.execute("UPDATE orders SET telegram_id=?, gift_to=NULL WHERE id=?",
                     (order["gift_to"], order["id"]))
        conn.commit()
        order = conn.execute("SELECT * FROM orders WHERE id=?", (order["id"],)).fetchone()
        try:
            send(buyer_id, "🎁 پرداخت انجام شد و سرویس برای دوستت ارسال شد.")
        except Exception:
            pass
    name = order["service_name"] or f"سرویس #{order['id']}"
    lines = [f"💎 <b>{html.escape(name)}</b>", "━━━━━━━━━━━━━━"]
    if plan:
        lines.append(f"📦 پلن: <b>{plan['gb']:g} گیگ — {plan['days']} روز</b>")
    if order["expires_at"]:
        days_left = max(0, (order["expires_at"] - int(time.time())) // 86400)
        lines.append(f"⏳ <b>{days_left} روز</b> تا پایان سرویس")
    lines.append("وضعیت: " + ("⏸ تعلیق‌شده" if order["suspended"] else "✅ فعال"))
    if order["client_email"]:
        try:
            traffic = get_panel_for_order(conn, order).client_traffic(order["client_email"]) or {}
            total = traffic.get("total") or 0
            used = (traffic.get("up") or 0) + (traffic.get("down") or 0)
            if total:
                remain = max(0, total - used)
                filled = int(10 * remain / total)
                bar = "🟩" * filled + "⬜" * (10 - filled)
                lines.append(f"📊 حجم باقی‌مانده: <b>{remain/GB:.1f} گیگ</b> از {total/GB:.0f} گیگ\n{bar}")
        except Exception:
            pass
    if order["sub_link"]:
        lines += ["━━━━━━━━━━━━━━", "🔗 <b>لینک اشتراک</b> 👇 روش بزن تا کپی بشه",
                  f"<code>{html.escape(order['sub_link'])}</code>"]
    if order["client_email"]:
        buttons = [[btn("📊 حجم باقی‌مانده", f"usage:{order['id']}", "primary"),
                    btn("🔁 تمدید سرویس", f"renew:{order['id']}", "success")],
                   [btn("✏️ تغییر نام", f"rename:{order['id']}"),
                    btn("⏸ تعلیق سرویس" if not order["suspended"] else "▶️ فعال‌سازی سرویس",
                        f"suspend:{order['id']}")],
                   [btn("➕ خرید حجم اضافه", f"topup:{order['id']}", "success"),
                    btn("🔄 تغییر کانفیگ", f"reset_config:{order['id']}")],
                   [btn("🎁 هدیه این سرویس به دوست", f"gift_service:{order['id']}"),
                    btn("🗑 حذف سرویس", f"delete_service:{order['id']}", "danger")],
                   [btn("⬅️ بازگشت", "my")]]
    else:
        # Manual-stock config: no panel client exists, so renew /
        # top-up / suspend / reset cannot work. Offering them let the
        # customer pay for a renewal that could never be delivered,
        # and "suspend" only flipped a local flag while the config
        # kept working.
        buttons = [[btn("✏️ تغییر نام", f"rename:{order['id']}"),
                    btn("🎁 هدیه این سرویس به دوست", f"gift_service:{order['id']}")],
                   [btn("🗑 حذف سرویس", f"delete_service:{order['id']}", "danger")],
                   [btn("⬅️ بازگشت", "my")]]
    if order["sub_link"] and send_qr(chat_id, order["sub_link"],
                                    "\n".join(lines), buttons, "HTML",
                                    title=name):
        return
    send(chat_id, "\n".join(lines), buttons, parse_mode="HTML")


def do_trial(conn, chat_id, user):
    if not setting_on(conn, "trial_enabled"):
        send(chat_id, "اکانت تست موقتاً غیرفعال است.")
        return
    row = user_row(conn, user["id"])
    if row and row["phone"]:
        dup = conn.execute(
            "SELECT telegram_id FROM users WHERE phone=? AND trial_used=1 AND telegram_id!=?",
            (row["phone"], user["id"])).fetchone()
        if dup and not is_admin(user["id"]):
            send(chat_id, "با این شماره قبلاً تست رایگان گرفته شده است.")
            main_menu(conn, chat_id, user["id"])
            return
    if is_admin(user["id"]):
        conn.execute("UPDATE users SET trial_used=1 WHERE telegram_id=?", (user["id"],))
        conn.commit()
    else:
        cur = conn.execute(
            "UPDATE users SET trial_used=1 WHERE telegram_id=? AND trial_used=0",
            (user["id"],))
        conn.commit()
        if cur.rowcount == 0:
            send(chat_id, "اکانت تست قبلاً برای شما فعال شده است.")
            return
    now = int(time.time())
    cur = conn.execute(
        "INSERT INTO orders(telegram_id,plan_id,amount,status,created_at,updated_at) "
        "VALUES(?,'trial',0,'approved',?,?)", (user["id"], now, now))
    conn.commit()
    order = conn.execute("SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone()
    try:
        trial_gb = float(get_setting(conn, "trial_gb") or TRIAL_GB)
        trial_days = int(float(get_setting(conn, "trial_days") or TRIAL_DAYS))
    except (TypeError, ValueError):
        trial_gb, trial_days = TRIAL_GB, TRIAL_DAYS
    if not (0 < trial_gb <= 1000):
        trial_gb = TRIAL_GB if 0 < TRIAL_GB <= 1000 else 0.5
    if not (0 < trial_days <= 365):
        trial_days = TRIAL_DAYS if 0 < TRIAL_DAYS <= 365 else 1
    try:
        deliver(conn, order, {"gb": trial_gb, "days": trial_days})
    except Exception as exc:
        conn.execute("UPDATE orders SET status='cancelled' WHERE id=? AND status!='delivered'",
                     (order["id"],))
        if not is_admin(user["id"]):
            conn.execute("UPDATE users SET trial_used=0 WHERE telegram_id=?", (user["id"],))
        conn.commit()
        send(chat_id, "ساخت اکانت تست ناموفق بود؛ لطفاً بعداً تلاش کنید.")
        if ADMIN_ID:
            notify_admin(f"⚠️ خطای اکانت تست کاربر {user['id']}: {exc}")
            report_event(conn, f"⚠️ خطای اکانت تست کاربر {user['id']}: {exc}", category="errors")


def stamp_receipt(cb, chat_id, label):
    """Write the decision on the receipt message itself and drop its buttons.

    Returns True when the edit landed, so callers can skip the duplicate
    separate message; False means the caller should announce it normally.
    """
    msg = cb.get("message") or {}
    mid = msg.get("message_id")
    if not mid:
        return False
    base = msg.get("caption") or msg.get("text") or ""
    if label in base:
        return True
    empty = {"inline_keyboard": []}
    try:
        if msg.get("caption") is not None:
            # Truncate the base, not the label: a full-length caption
            # used to slice the decision stamp itself off.
            caption = base[:1000 - len(label) - 2] + "\n\n" + label
            tg("editMessageCaption", chat_id=chat_id, message_id=mid,
               caption=caption, reply_markup=empty)
        else:
            tg("editMessageText", chat_id=chat_id, message_id=mid,
               text=base[:4096 - len(label) - 2] + "\n\n" + label,
               reply_markup=empty)
        return True
    except Exception:
        return False


def handle_callback(conn, cb):
    user = cb.get("from") or {}
    if not user.get("id") or not ((cb.get("message") or {}).get("chat") or {}).get("id"):
        return
    register_admin(user)
    chat_id = cb["message"]["chat"]["id"]
    data = cb.get("data") or ""
    if cb.get("id") != "text-menu":
        try:
            tg("answerCallbackQuery", callback_query_id=cb["id"])
        except Exception:
            pass
    remember_user(conn, user)
    if (not is_admin(user["id"])
            and rate_limited(user["id"], "callback", 60, 60)):
        return
    if is_banned(conn, user["id"]):
        send(chat_id, "دسترسی شما مسدود شده است.")
        return
    if chat_id < 0 and not data.startswith(
            ("approve:", "reject:", "ticket_reply:", "reseller_on:")):
        # In a group only report actions work; shop/admin screens in a
        # group would expose e.g. the card number to every member.
        return
    if chat_id > 0 and not channel_gate(conn, chat_id, user["id"]):
        return
    if get_setting(conn, "maintenance") == "1" and not is_admin(user["id"]):
        send(chat_id, "🔧 فروشگاه موقتاً در حال تعمیرات است؛ کمی بعد دوباره سر بزن.")
        return
    # Stale buttons/menu_state from older bot versions can carry ids that
    # no longer parse; answer with the menu instead of crashing silently.
    _id_prefixes = ("service:", "suspend:", "rename:", "delete_service:",
                    "reset_config:", "config_name:", "renew:", "topup:",
                    "gift_to:", "gift_service:", "qr:", "usage:",
                    "ticket_reply:", "reseller_on:", "approve:", "reject:",
                    "pay_card:", "pay_wallet:", "pay_stars:", "pay_crypto:",
                    "pay_zarinpal:",
                    "discount:", "cancel_order:", "qty:", "renewplan:",
                    "topupgb:", "paycrypto:", "checkout:")
    if data.startswith(_id_prefixes):
        try:
            int(data.split(":", 2)[1])
        except (ValueError, IndexError):
            main_menu(conn, chat_id, user["id"])
            return
    if data == "home":
        set_admin_action(conn, user["id"], None)
        main_menu(conn, chat_id, user["id"])
        return
    if data == "gift_cancel":
        set_admin_action(conn, user["id"], None)
        if user_lang(conn, user["id"]) == "en":
            send(chat_id, "Gift code entry cancelled.")
        else:
            send(chat_id, "ثبت کد هدیه لغو شد.")
        main_menu(conn, chat_id, user["id"])
        return
    if data == "lang_toggle":
        new_lang = "fa" if user_lang(conn, user["id"]) == "en" else "en"
        conn.execute("UPDATE users SET lang=? WHERE telegram_id=?",
                     (new_lang, user["id"]))
        conn.commit()
        main_menu(conn, chat_id, user["id"])
        return
    if data == "rules":
        send(chat_id, (get_setting(conn, "rules_text") or "قوانین خرید هنوز تنظیم نشده است.")[:4096],
             [[btn("⬅️ بازگشت", "home")]])
        return
    if data == "custom_service":
        if not channel_gate(conn, chat_id, user["id"]):
            return
        set_admin_action(conn, user["id"], "custom_service")
        send(chat_id, "سرویس دلخواه را این‌طور بفرست:\nنام سرویس | حجم گیگ | روز | محدودیت روزانه گیگ\nمثلاً: سرویس من | 50 | 30 | 2")
        return
    if data in ("wallet_stars", "wallet_crypto", "wallet_charge",
                "points_convert") or data.startswith("crypto:"):
        if not setting_on(conn, "wallet_enabled"):
            send(chat_id, "کیف پول موقتاً غیرفعال است.")
            return
    if data == "wallet_stars":
        set_admin_action(conn, user["id"], "wallet_stars_amount")
        send(chat_id, "مبلغ شارژ با استارز را به تومان بفرست:", [[btn("⬅️ بازگشت", "home")]])
        return
    if data.startswith("service:"):
        show_service(conn, chat_id, user["id"], int(data.split(":", 1)[1]))
        return
    if data.startswith(("suspend:", "rename:", "delete_service:")):
        action, oid = data.split(":", 1)
        order = conn.execute("SELECT * FROM orders WHERE id=? AND telegram_id=?",
                             (int(oid), user["id"])).fetchone()
        if not order or order["status"] != "delivered":
            send(chat_id, "این سرویس پیدا نشد.")
            main_menu(conn, chat_id, user["id"])
            return
        if action == "rename":
            set_admin_action(conn, user["id"], f"rename:{oid}")
            send(chat_id, "نام جدید سرویس را بفرست:", [[btn("⬅️ بازگشت", "home")]])
        elif action == "delete_service":
            if order["client_email"]:
                try:
                    if not get_panel_for_order(conn, order).delete_client(order["client_email"]):
                        raise RuntimeError("پنل حذف را تأیید نکرد")
                except Exception as exc:
                    send(chat_id, f"حذف از پنل ناموفق بود، سرویس حذف نشد: {exc}")
                    show_my(conn, chat_id, user["id"])
                    return
            conn.execute("UPDATE orders SET status='deleted', updated_at=? WHERE id=?",
                         (int(time.time()), order["id"]))
            conn.commit()
            send(chat_id, "سرویس حذف شد 🗑")
            main_menu(conn, chat_id, user["id"])
        else:
            new_value = 0 if order["suspended"] else 1
            if order["client_email"]:
                try:
                    get_panel_for_order(conn, order).set_enabled(order["client_email"], not new_value)
                except Exception as exc:
                    send(chat_id, f"تعلیق در پنل ناموفق بود: {exc}")
                    return
            conn.execute("UPDATE orders SET suspended=? WHERE id=?", (new_value, order["id"]))
            conn.commit()
            send(chat_id, "سرویس تعلیق شد ⏸" if new_value else "سرویس فعال شد ▶️")
            show_service(conn, chat_id, user["id"], order["id"])
        return
    if data.startswith("reset_config:"):
        oid = int(data.split(":", 1)[1])
        order = conn.execute(
            "SELECT * FROM orders WHERE id=? AND telegram_id=? AND status='delivered'",
            (oid, user["id"])).fetchone()
        if not order or not order["client_email"]:
            send(chat_id, "تغییر کانفیگ برای این سرویس ممکن نیست.")
            main_menu(conn, chat_id, user["id"])
            return
        if order["suspended"] or (order["expires_at"] and order["expires_at"] <= int(time.time())):
            send(chat_id, "سرویس تعلیق‌شده یا منقضی قابل تغییر کانفیگ نیست.")
            main_menu(conn, chat_id, user["id"])
            return
        panel = get_panel_for_order(conn, order)
        try:
            traffic = panel.client_traffic(order["client_email"]) or {}
            total = traffic.get("total") or 0
            used = (traffic.get("up") or 0) + (traffic.get("down") or 0)
            if total and used >= total:
                send(chat_id, "حجم سرویس تمام شده؛ اول حجم اضافه یا تمدید بخر.")
                main_menu(conn, chat_id, user["id"])
                return
            # total=0 is unlimited in 3x-ui; resetting must not cap
            # the new client at 1 GB. add_client total_gb=0 keeps it
            # unlimited (totalGB=0).
            gb_left = (total - used) / GB if total else 0
            remaining = (order["expires_at"] or int(time.time())) - int(time.time())
            days_left = max(1, -(-remaining // 86400))
            email = f"nexusshop-{oid}-r{secrets.token_hex(2)}"
            plan = get_plans(conn).get(order["plan_id"], {})
            link, sub = panel.add_client(email, gb_left, int(days_left), user["id"],
                                         inbound_id=plan.get("inbound_id"),
                                         name=order["service_name"])
            if not panel.delete_client(order["client_email"]):
                try:
                    panel.delete_client(email)
                except Exception:
                    pass
                raise RuntimeError("حذف کانفیگ قبلی از پنل ناموفق بود")
            conn.execute("UPDATE orders SET client_email=?, config_link=?, sub_link=?, "
                         "warned=0, warned_vol=0 WHERE id=?", (email, link, sub, oid))
            conn.commit()
            send(chat_id, "🔄 کانفیگ جدید ساخته شد و قبلی باطل شد."
                          + (f"\n\n🔗 لینک اشتراک:\n{sub}" if sub else f"\n\n{link}"))
            if sub:
                send_qr(chat_id, sub, "📷 کیو آر کد لینک اشتراک")
            main_menu(conn, chat_id, user["id"])
        except Exception as exc:
            send(chat_id, f"تغییر کانفیگ ناموفق بود: {exc}")
            main_menu(conn, chat_id, user["id"])
        return
    if data.startswith("config_name:"):
        oid = int(data.split(":", 1)[1])
        # Still tappable on the checkout keyboard while awaiting a
        # receipt; revert so the name actually saves (input handler
        # only updates checkout orders).
        conn.execute("UPDATE orders SET status='checkout', updated_at=? "
                     "WHERE id=? AND telegram_id=? AND status='awaiting_receipt'",
                     (int(time.time()), oid, user["id"]))
        conn.commit()
        set_admin_action(conn, user["id"], f"config_name:{oid}")
        send(chat_id, "✏️ اسم دلخواه کانفیگت رو بفرست:\nمثلاً: کانفیگ علی",
             [[btn("⬅️ بازگشت", "home")]])
        return
    if data.startswith("faq:"):
        if user_lang(conn, user["id"]) == "en":
            answers_en = {
                "connect": "📱 To connect: copy the subscription link or config into v2rayNG (Android) or Streisand (iPhone) and tap connect. See the tutorial center too.",
                "volume": "📊 Check remaining volume from “My services” with the usage button.",
                "renew": "🔁 Renew from “My services”; volume and time are added to the same service and your config does not change.",
                "slow": "🐌 If it is slow: try another config/location from the subscription link, update the app, and reconnect once. If it persists, message support here.",
            }
            send_inline(chat_id, answers_en.get(
                data[4:], "Write your question here and support will answer."),
                [[btn("💬 Message support", "support")],
                 [btn(STRINGS["en"]["back"], "home")]])
            return
        answers = {
            "connect": "📱 برای اتصال: لینک اشتراک یا کانفیگ رو کپی کن، توی برنامه v2rayNG (اندروید) یا Streisand (آیفون) واردش کن و دکمه اتصال رو بزن. از «مرکز آموزش» هم می‌تونی راهنما ببینی.",
            "volume": "📊 حجم باقی‌مانده رو از «سرویس‌های من» با دکمه «حجم باقی‌مانده» می‌تونی ببینی.",
            "renew": "🔁 برای تمدید از «سرویس‌های من» دکمه «تمدید» رو بزن؛ حجم و زمان به همون سرویس اضافه می‌شه و کانفیگت عوض نمی‌شه.",
            "slow": "🐌 اگه سرعت کمه: اول از لینک اشتراک کانفیگ دیگه‌ای (لوکیشن دیگه) رو امتحان کن، برنامه رو به‌روز کن و یک بار قطع و وصل شو. اگه درست نشد همین‌جا پیام بده.",
        }
        send_inline(chat_id, answers.get(data[4:], "سؤالت رو همین‌جا بنویس تا پشتیبانی جواب بده."),
                    [[btn("💬 پیام به پشتیبانی", "support")]])
        return
    if data == "account":
        row = user_row(conn, user["id"])
        orders = conn.execute(
            "SELECT COUNT(*) c FROM orders WHERE telegram_id=? AND status='delivered'",
            (user["id"],)).fetchone()["c"]
        invited = conn.execute("SELECT COUNT(*) c FROM users WHERE referred_by=?",
                               (user["id"],)).fetchone()["c"]
        send(chat_id,
             f"👤 حساب من\n━━━━━━━━━━━━━━\n🆔 آیدی: {user['id']}\n"
             f"💰 موجودی کیف پول: {row['balance'] or 0:,} تومان\n"
             f"💎 اشتراک‌های تحویل‌شده: {orders}\n👥 دعوت‌شده‌ها: {invited}\n"
             f"💼 نماینده: {'بله 🤝' if row['is_reseller'] else 'خیر'}",
             [[btn("⬅️ بازگشت", "home")]])
        return
    if data == "tutorial":
        shop = get_setting(conn, "shop_name") or SHOP_NAME
        if user_lang(conn, user["id"]) == "en":
            send_inline(chat_id,
                 "⁉️ Which part of the bot do you have a question about?\n"
                 "You can find everything here 👇",
                 [[btn(f"📘 {shop} tutorial center", "tutorial_list")],
                  [btn(STRINGS["en"]["back"], "home")]])
            return
        send_inline(chat_id,
             "⁉️ تو کدوم بخش از کارکرد ربات برات سوال یا مشکل پیش اومده؟\n"
             "دنبال هرچی میگردی اینجا پیداش میکنی 👇",
             [[btn(f"📘 مرکز آموزش {shop}", "tutorial_list")]])
        return
    if data == "tutorial_list":
        if user_lang(conn, user["id"]) == "en":
            send_inline(chat_id,
                 "📘 Tutorial center\n━━━━━━━━━━━━━━\n"
                 "1. Pick a location and plan from “Buy a new service”.\n"
                 "2. Pay; your config and subscription link are sent automatically.\n"
                 "3. Copy the config into your app (e.g. v2rayNG or Streisand).\n"
                 "4. Manage remaining volume and renewals from “My services”.\n\n"
                 "If you get stuck, message support.",
                 [[btn("💬 Support", "support")],
                  [btn(STRINGS["en"]["back"], "home")]])
            return
        send_inline(chat_id,
             "📘 مرکز آموزش\n━━━━━━━━━━━━━━\n"
             "۱. از «خرید سرویس جدید» لوکیشن و پلن رو انتخاب کن.\n"
             "۲. پرداخت رو انجام بده؛ کانفیگ و لینک اشتراک خودکار برات ارسال می‌شه.\n"
             "۳. کانفیگ رو کپی کن و داخل اپلیکیشنت (مثل v2rayNG یا Streisand) وارد کن.\n"
             "۴. از «سرویس‌های من» حجم باقی‌مانده و تمدید رو مدیریت کن.\n\n"
             "اگه جایی گیر کردی، از بخش پشتیبانی پیام بده.",
             [[btn("💬 پشتیبانی", "support")]])
        return
    if data == "gift_redeem":
        set_admin_action(conn, user["id"], "gift_redeem")
        channel = get_setting(conn, "channel_username").lstrip("@")
        lang = user_lang(conn, user["id"])
        if lang == "en":
            text = ("💰 Enter your gift code\n"
                    "Tap «Cancel» if you came here by mistake 🫱")
        else:
            text = ("💰 کد هدیه خودتونو وارد کنید\n"
                    "اگه اشتباه اومدید اینجا روی دکمه «لغو» کلیک کنید 🫱")
        if channel:
            text += f"\n🔹 @{channel}"
        send(chat_id, text, [[btn(STRINGS[lang]["cancel"], "gift_cancel")],
                             [btn(STRINGS[lang]["back"], "home")]])
        return
    if data == "wallet_transfer":
        set_admin_action(conn, user["id"], "wallet_transfer")
        send(chat_id, "آیدی کاربر و مبلغ را بفرست:\n123456789 50000", [[btn("⬅️ بازگشت", "home")]])
        return
    if data.startswith("renew:"):
        original_id = int(data.split(":", 1)[1])
        original = conn.execute(
            "SELECT id FROM orders WHERE id=? AND telegram_id=? AND status='delivered' "
            "AND kind NOT IN ('renewal','wallet_charge') "
            "AND client_email IS NOT NULL AND client_email!=''",
            (original_id, user["id"])).fetchone()
        if not original:
            send(chat_id, "این سرویس برای تمدید پیدا نشد.")
            return
        rows = [[btn(plan_text(p), f"renewplan:{original_id}:{pid}")]
                for pid, p in list(get_plans(conn).items())[:90]
                if p.get("category") not in ("سرویس دلخواه", "حجم اضافه")
                and plan_panel_available(conn, p)]
        rows.append([btn("⬅️ بازگشت", "my")])
        send(chat_id, "پلن تمدید را انتخاب کن:", rows)
        return
    if data.startswith("renewplan:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            main_menu(conn, chat_id, user["id"])
            return
        _, original_id, plan_id = parts
        plan = get_plans(conn).get(plan_id)
        original = conn.execute(
            "SELECT id FROM orders WHERE id=? AND telegram_id=? AND status='delivered' "
            "AND kind NOT IN ('renewal','wallet_charge') "
            "AND client_email IS NOT NULL AND client_email!=''",
            (int(original_id), user["id"])).fetchone()
        if (not plan or plan.get("category") in ("سرویس دلخواه", "حجم اضافه")
                or not plan_panel_available(conn, plan) or not original):
            send(chat_id, "این پلن یا سرویس دیگر موجود نیست.")
            return
        if too_many_open_orders(conn, user["id"]):
            send(chat_id, "سفارش باز زیادی داری؛ اول آن‌ها را لغو یا کامل کن.")
            main_menu(conn, chat_id, user["id"])
            return
        now = int(time.time())
        cur = conn.execute(
            "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,renew_of,created_at,updated_at) "
            "VALUES(?,?,?,'checkout','renewal',?,?,?)",
            (user["id"], plan_id, effective_price(conn, user["id"], plan),
             int(original_id), now, now))
        conn.commit()
        show_checkout(conn, chat_id, conn.execute(
            "SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone())
        return
    if data == "wallet":
        if not setting_on(conn, "wallet_enabled"):
            send(chat_id, "کیف پول موقتاً غیرفعال است.")
            return
        wallet_menu(conn, chat_id, user["id"])
        return
    if data == "wallet_crypto":
        rows = [[btn(label, f"crypto:{key}", "primary" if key == "ton" else None)]
                for key, label in CRYPTOS if crypto_addr(conn, key)]
        if not rows:
            send(chat_id, "پرداخت ارز دیجیتال هنوز توسط مدیریت فعال نشده است.\nاول از تنظیمات مدیریت، آدرس ارزها رو وارد کن.")
            wallet_menu(conn, chat_id, user["id"])
            return
        channel = get_setting(conn, "channel_username").lstrip("@")
        text = ("₿ شارژ حساب با رمز ارز\nرمز ارز مورد نظر را انتخاب کنید:\n\n"
                "❗ هنگام واریز به شبکه رمز ارز دقت کنید، امکان لغو یا بازگشت وجه تراکنش وجود ندارد.")
        if channel:
            text += f"\n🔹 @{channel}"
        rows.append([btn("⬅️ بازگشت", "wallet")])
        send_inline(chat_id, text, rows)
        return
    if data.startswith("crypto:"):
        key = data.split(":", 1)[1]
        if key not in dict(CRYPTOS) or not crypto_addr(conn, key):
            send(chat_id, "این ارز دیجیتال فعال نیست.")
            wallet_menu(conn, chat_id, user["id"])
            return
        set_admin_action(conn, user["id"], f"wallet_crypto_amount:{key}")
        send(chat_id, "مبلغ شارژ با ارز دیجیتال را به تومان بفرست:", [[btn("⬅️ بازگشت", "home")]])
        return
    if data == "reseller_request":
        row = dict(user_row(conn, user["id"]) or {})
        if row.get("is_reseller"):
            send(chat_id, "نمایندگی شما فعال است ✅", [[btn("🏠 منوی اصلی", "home")]])
            return
        last = _state_int(conn, f"reseller_req:{user['id']}")
        if int(time.time()) - last < 86400:
            send(chat_id, "درخواست نمایندگی شما قبلاً ثبت شده و در حال بررسی است.",
                 [[btn("🏠 منوی اصلی", "home")]])
            return
        set_state(conn, f"reseller_req:{user['id']}", int(time.time()))
        text = (f"💼 درخواست فعال‌سازی نمایندگی\nکاربر: {user.get('first_name','')} "
                f"(@{user.get('username') or '-'} — {user['id']})")
        rows = [[btn("✅ فعال کن", f"reseller_on:{user['id']}")]]
        delivered = False
        if get_setting(conn, "report_chat_id"):
            delivered = report_event(conn, text, rows, category="reseller")
        if not delivered and ADMIN_ID:
            try:
                notify_admin(text, rows)
                delivered = True
            except Exception:
                pass
        if not delivered:
            # Nobody saw the request; do not block a retry for 24h.
            set_state(conn, f"reseller_req:{user['id']}", 0)
        send(chat_id, "درخواست نمایندگی شما ثبت شد؛ بعد از بررسی مدیریت فعال می‌شود.",
             [[btn("🏠 منوی اصلی", "home")]])
        return
    if data.startswith("reseller_on:") and is_admin(user["id"]):
        target = int(data.split(":", 1)[1])
        conn.execute("UPDATE users SET is_reseller=1 WHERE telegram_id=?", (target,))
        conn.commit()
        set_state(conn, f"reseller_req:{target}", 0)
        send(chat_id, "نمایندگی کاربر فعال شد ✅")
        try:
            send(target, "💼 نمایندگی شما فعال شد؛ از این به بعد قیمت نمایندگی برایتان حساب می‌شود.")
        except Exception:
            pass
        return
    if data == "wallet_charge":
        set_admin_action(conn, user["id"], "wallet_amount")
        send(chat_id, "مبلغ شارژ کیف پول را به تومان بفرست:", [[btn("⬅️ بازگشت", "home")]])
        return
    if data == "referral_banner":
        bot_username = get_setting(conn, "bot_username").lstrip("@")
        if not bot_username:
            send(chat_id, "لینک دعوت بعد از تنظیم یوزرنیم ربات فعال می‌شود.",
                 [[btn("⬅️ بازگشت", "referral")]])
            return
        shop = get_setting(conn, "shop_name") or SHOP_NAME
        send(chat_id,
             f"🚀 با {shop} همیشه و هر موقعیتی به اینترنت وصل شو!\n"
             "خرید سرویس، تست رایگان و پشتیبانی داخل ربات:\n"
             f"https://t.me/{bot_username}?start=ref_{user['id']}")
        return
    if data == "referral":
        if not setting_on(conn, "referral_enabled"):
            send(chat_id, "دعوت دوستان موقتاً غیرفعال است.")
            return
        referral_menu(conn, chat_id, user["id"])
        return
    if data == "support":
        if not setting_on(conn, "support_enabled"):
            send(chat_id, "پشتیبانی موقتاً غیرفعال است.")
            return
        set_admin_action(conn, user["id"], "support")
        channel = get_setting(conn, "channel_username").lstrip("@")
        if user_lang(conn, user["id"]) == "en":
            text = ("💬 Support\n━━━━━━━━━━━━━━\nWelcome to support ☺️\n\n"
                    "Please check the tutorial center first — your answer "
                    "may already be there.\n\n"
                    "Send your problem or question in one detailed message "
                    "and give us a little time; we resolve everything "
                    "within 24 hours at most ☺️\n\n"
                    "Tapped support by mistake? Use Back to return to the "
                    "main menu 🫱")
            if channel:
                text += f"\n🔹 @{channel}"
            send(chat_id, text, [[btn(STRINGS["en"]["back"], "home")]])
            send_inline(chat_id, "❓ Frequently asked questions:", [
                [btn("❓ How do I connect?", "faq:connect"),
                 btn("❓ How much volume is left?", "faq:volume")],
                [btn("❓ How do I renew?", "faq:renew"),
                 btn("❓ Speed is low, what now?", "faq:slow")]])
            return
        text = ("💬 پشتیبانی\n━━━━━━━━━━━━━━\nبه پشتیبانی خوش اومدی ☺️\n\n"
                "قبل از اینکه سوال بپرسی، حتمن به «مرکز آموزش» یه سر بزن. "
                "ممکنه جواب سوالتو اونجا پیدا کنی.\n\n"
                "مشکل یا سوال خودتو در قالب یک پیام، بدون سلام و احوال‌پرسی و با "
                "جزئیات کامل ارسال کن و کمی به ما مهلت بده تا بررسی کنیم، بعضی وقتا "
                "ممکنه یکم دیر جواب بدیم ولی نگران نباش، هر مشکلی پیش بیاد نهایتاً "
                "طی ۲۴ ساعت حلش میکنیم ☺️\n\n"
                "اگه دستت خورده رو پشتیبانی با دکمه «بازگشت» میتونی به منوی اصلی برگردی 🫱")
        if channel:
            text += f"\n🔹 @{channel}"
        send(chat_id, text, [[btn("⬅️ بازگشت", "home")]])
        send_inline(chat_id, "❓ سؤال‌های پرتکرار:", [
            [btn("❓ چطور وصل شم؟", "faq:connect"), btn("❓ حجمم چقدر مونده؟", "faq:volume")],
            [btn("❓ چطور تمدید کنم؟", "faq:renew"), btn("❓ سرعت کمه، چیکار کنم؟", "faq:slow")]])
        return
    if data.startswith("ticket_reply:"):
        if not is_admin(user["id"]):
            send(chat_id, "دسترسی ندارید.")
            return
        set_admin_action(conn, user["id"], data)
        send(chat_id, "پاسخ پشتیبانی را بفرست:", [[btn("⬅️ بازگشت", "home")]])
        return
    if data.startswith("qr:"):
        order = conn.execute(
            "SELECT * FROM orders WHERE id=? AND telegram_id=?",
            (int(data.split(":", 1)[1]), user["id"])).fetchone()
        if order and order["sub_link"]:
            send_qr(chat_id, order["sub_link"], "📷 کیو آر کد لینک اشتراک")
        else:
            send(chat_id, "لینک اشتراکی برای این سرویس پیدا نشد.")
        return
    if data.startswith("usage:"):
        order = conn.execute("SELECT * FROM orders WHERE id=? AND telegram_id=?",
                             (int(data.split(":", 1)[1]), user["id"])).fetchone()
        if not order or not order["client_email"]:
            send(chat_id, "اطلاعات مصرف برای این سفارش موجود نیست.")
            return
        try:
            traffic = get_panel_for_order(conn, order).client_traffic(order["client_email"])
            used = (traffic.get("up") or 0) + (traffic.get("down") or 0)
            total = traffic.get("total") or 0
            remaining = max(0, total - used) if total else 0
            send(chat_id,
                 f"📊 مصرف سفارش #{order['id']}\n"
                 f"مصرف‌شده: {used / GB:.2f} گیگ\n"
                 f"باقی‌مانده: {remaining / GB:.2f} گیگ از {total / GB:.2f} گیگ")
        except Exception as exc:
            send(chat_id, f"دریافت اطلاعات مصرف ناموفق بود: {exc}")
        return
    if data == "wheel":
        import datetime as _dt, random as _random
        today = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=3, minutes=30))).strftime("%Y-%m-%d")
        en = user_lang(conn, user["id"]) == "en"
        cur = conn.execute(
            "UPDATE users SET last_wheel=? WHERE telegram_id=? "
            "AND COALESCE(last_wheel,'')!=?", (today, user["id"], today))
        if cur.rowcount == 0:
            conn.rollback()
            send(chat_id,
                 "🎡 You already spun today; come back tomorrow!" if en
                 else "🎡 امروز گردونه رو چرخوندی؛ فردا دوباره بیا!",
                 [[btn(STRINGS["en" if en else "fa"]["back"], "home")]])
            return
        prize = _random.choices(
            ["nothing", "balance5", "balance10", "points20", "discount10", "balance20"],
            weights=[40, 25, 15, 10, 7, 3])[0]
        if prize == "nothing":
            text = ("🎡 The wheel spun... nothing this time 😅 Try again tomorrow!"
                    if en else
                    "🎡 گردونه چرخید... این بار پوچ بود 😅 فردا دوباره شانس داری!")
        elif prize.startswith("balance"):
            amount = int(prize[7:]) * 1000
            conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?", (amount, user["id"]))
            text = (f"🎉 Congrats! You won {amount:,} Toman wallet balance!" if en
                    else f"🎉 تبریک! {amount:,} تومان موجودی کیف‌پول بردی!")
        elif prize == "points20":
            conn.execute("UPDATE users SET points=COALESCE(points,0)+20 WHERE telegram_id=?", (user["id"],))
            text = ("🎉 Congrats! You won 20 loyalty points!" if en
                    else "🎉 تبریک! ۲۰ امتیاز وفاداری بردی!")
        else:
            code = None
            for _ in range(5):
                candidate = "WHEEL" + secrets.token_hex(4).upper()
                cur = conn.execute(
                    "INSERT INTO discounts(code,percent,max_uses,used,active,owner_id) "
                    "VALUES(?,10,1,0,1,?) ON CONFLICT(code) DO NOTHING",
                    (candidate, user["id"]))
                if cur.rowcount:
                    code = candidate
                    break
            text = (f"🎉 Congrats! You won a 10% discount code:\n{code}" if en
                    else f"🎉 تبریک! کد تخفیف ۱۰٪ بردی:\n{code}") if code else \
                   ("🎡 The wheel spun... nothing this time 😅" if en
                    else "🎡 گردونه چرخید... این بار پوچ بود 😅")
        conn.commit()
        send(chat_id, text, [[btn(STRINGS["en" if en else "fa"]["back"], "home")]])
        return
    if data == "points_convert":
        row = dict(user_row(conn, user["id"]) or {})
        points = row.get("points") or 0
        if points < 100:
            send(chat_id, f"🏆 امتیازت {points} تاست؛ برای تبدیل حداقل ۱۰۰ امتیاز لازمه.")
        else:
            chunks = points // 100
            cur = conn.execute(
                "UPDATE users SET points=points-?, balance=balance+? WHERE telegram_id=? AND points>=?",
                (chunks * 100, chunks * 10000, user["id"], chunks * 100))
            conn.commit()
            if cur.rowcount == 0:
                send(chat_id, "امتیاز کافی نیست.")
                wallet_menu(conn, chat_id, user["id"])
                return
            send(chat_id, f"🏆 {chunks*100} امتیاز تبدیل شد و {chunks*10000:,} تومان به کیف‌پولت اضافه شد ✅")
        wallet_menu(conn, chat_id, user["id"])
        return
    if data == "server_status":
        if not is_admin(user["id"]):
            send(chat_id, "دسترسی ندارید.")
            return
        import socket as _socket
        lines = ["🌐 وضعیت سرورها:"]
        panels = list_panels(conn)
        targets = [Panel(conn, r["id"]) for r in panels if r["active"]]
        if not panels:
            targets = [Panel(conn)]
        for panel in targets:
            lines.append(f"🖥 {panel.name}")
            host = panel.config_host or get_setting(conn, "config_host")
            for iid in [panel.inbound_id] + panel.extra_inbound_ids:
                try:
                    inbound = panel.get_inbound(iid)
                    start = time.time()
                    with _socket.create_connection((host, int(inbound["port"])), timeout=4):
                        pass
                    ms = int((time.time() - start) * 1000)
                    lines.append(f"🟢 {inbound.get('remark') or iid} — آنلاین ({ms}ms)")
                except Exception:
                    lines.append(f"🔴 اینباند {iid} — در دسترس نیست")
        send(chat_id, "\n".join(lines), [[btn("⬅️ بازگشت", "admin")]])
        return
    if data.startswith("topup:"):
        oid = int(data.split(":", 1)[1])
        try:
            price = int(float(get_setting(conn, "price_per_gb") or 0))
        except ValueError:
            price = 0
        if price <= 0:
            send(chat_id, "خرید حجم اضافه فعلاً فعال نیست؛ با پشتیبانی هماهنگ کنید.")
            return
        rows = [[btn(f"➕ {gb} گیگ — {gb*price:,} تومان", f"topupgb:{oid}:{gb}")]
                for gb in (10, 20, 50, 100)]
        rows.append([btn("⬅️ بازگشت", f"service:{oid}")])
        send_inline(chat_id, "➕ چقدر حجم اضافه می‌خوای؟\nبه همون سرویس فعلیت اضافه می‌شه.", rows)
        return
    if data.startswith("topupgb:"):
        try:
            _, oid, gb = data.split(":")
            gb = int(gb)
        except (ValueError, IndexError):
            main_menu(conn, chat_id, user["id"])
            return
        if gb not in (10, 20, 50, 100):
            send(chat_id, "حجم انتخابی معتبر نیست.")
            return
        original = conn.execute(
            "SELECT * FROM orders WHERE id=? AND telegram_id=? AND status='delivered' "
            "AND kind NOT IN ('renewal','wallet_charge') "
            "AND client_email IS NOT NULL AND client_email!=''",
            (int(oid), user["id"])).fetchone()
        if not original or (original["expires_at"] and original["expires_at"] <= int(time.time())):
            send(chat_id, "این سرویس منقضی شده؛ اول تمدیدش کن.")
            return
        if too_many_open_orders(conn, user["id"]):
            send(chat_id, "سفارش باز زیادی داری؛ اول آن‌ها را لغو یا کامل کن.")
            main_menu(conn, chat_id, user["id"])
            return
        try:
            price = int(float(get_setting(conn, "price_per_gb") or 0))
        except ValueError:
            price = 0
        if price <= 0:
            send(chat_id, "خرید حجم اضافه فعلاً فعال نیست؛ با پشتیبانی هماهنگ کنید.")
            return
        pid = f"topup{gb}"
        conn.execute("INSERT INTO plans(id,title,gb,days,price,category) VALUES(?,?,?,0,?,'حجم اضافه') "
                     "ON CONFLICT(id) DO UPDATE SET price=excluded.price, "
                     "gb=excluded.gb, days=0, title=excluded.title, "
                     "category='حجم اضافه'",
                     (pid, f"حجم اضافه {gb} گیگ", gb, gb * price))
        cur = conn.execute("INSERT INTO orders(telegram_id,plan_id,amount,status,kind,renew_of,created_at,updated_at) "
                           "VALUES(?,?,?,'checkout','renewal',?,?,?)",
                           (user["id"], pid, gb * price, int(oid), int(time.time()), int(time.time())))
        conn.commit()
        show_checkout(conn, chat_id, conn.execute("SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone())
        return
    if data.startswith(("gift_to:", "gift_service:")):
        oid = data.split(":", 1)[1]
        conn.execute("UPDATE orders SET status='checkout', updated_at=? "
                     "WHERE id=? AND telegram_id=? AND status='awaiting_receipt' "
                     "AND kind!='wallet_charge'",
                     (int(time.time()), int(oid), user["id"]))
        conn.commit()
        set_admin_action(conn, user["id"], f"gift_to:{oid}")
        send(chat_id, "🎁 آیدی عددی دوستت رو بفرست (باید قبلاً ربات رو استارت کرده باشه):",
             [[btn("⬅️ بازگشت", "home")]])
        return
    if data.startswith("checkout:"):
        oid = int(data.split(":", 1)[1])
        order = conn.execute("SELECT * FROM orders WHERE id=? AND telegram_id=?",
                             (oid, user["id"])).fetchone()
        if order and order["status"] in ("checkout", "awaiting_receipt"):
            if order["status"] == "awaiting_receipt":
                conn.execute("UPDATE orders SET status='checkout', updated_at=? WHERE id=?",
                             (int(time.time()), oid))
                conn.commit()
                order = conn.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()
            show_checkout(conn, chat_id, order)
        else:
            send(chat_id, "این سفارش دیگر فعال نیست.")
            main_menu(conn, chat_id, user["id"])
        return
    if data.startswith("paycrypto:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            main_menu(conn, chat_id, user["id"])
            return
        _, oid, key = parts
        order = conn.execute("SELECT * FROM orders WHERE id=? AND telegram_id=?",
                             (int(oid), user["id"])).fetchone()
        wallet = crypto_addr(conn, key)
        # awaiting_receipt too: the crypto list is inline, so its buttons
        # stay tappable after one was chosen (switching coin/address).
        # No new keyboard here, so the checkout glass buttons stay usable
        # for switching payment method or cancelling.
        if order and wallet and order["status"] in ("checkout", "awaiting_receipt"):
            conn.execute("UPDATE orders SET status='awaiting_receipt', updated_at=? WHERE id=?",
                         (int(time.time()), order["id"]))
            conn.commit()
            label = dict(CRYPTOS).get(key, key)
            send(chat_id, f"🪙 مبلغ معادل {order['amount']:,} تومان را به این آدرس {label} بفرست:\n{wallet}\n\nسپس عکس یا هش تراکنش را همین‌جا ارسال کن.")
        else:
            send(chat_id, "این سفارش یا آدرس ارز دیگر فعال نیست.")
            main_menu(conn, chat_id, user["id"])
        return
    if data.startswith(("pay_card:", "pay_wallet:", "discount:", "cancel_order:", "qty:", "pay_crypto:", "pay_stars:", "pay_zarinpal:")):
        action, oid = data.split(":", 1)
        order = conn.execute("SELECT * FROM orders WHERE id=? AND telegram_id=?",
                             (int(oid), user["id"])).fetchone()
        if not order or order["status"] not in ("checkout", "awaiting_receipt"):
            send(chat_id, "این سفارش دیگر فعال نیست.")
            main_menu(conn, chat_id, user["id"])
            return
        if order["status"] == "awaiting_receipt" and action != "cancel_order":
            # The checkout keyboard is still visible after choosing card/
            # crypto; tapping another method (or discount/qty) switches
            # back to checkout instead of dead-ending, and cancelling an
            # awaiting-receipt order must actually cancel it.
            conn.execute("UPDATE orders SET status='checkout', updated_at=? WHERE id=?",
                         (int(time.time()), order["id"]))
            conn.commit()
            order = conn.execute("SELECT * FROM orders WHERE id=?",
                                 (order["id"],)).fetchone()
        if action == "cancel_order":
            conn.execute("UPDATE orders SET status='cancelled', updated_at=? WHERE id=?",
                         (int(time.time()), order["id"]))
            conn.commit()
            send(chat_id, "سفارش لغو شد.")
            main_menu(conn, chat_id, user["id"])
        elif action == "discount":
            set_admin_action(conn, user["id"], f"discount:{order['id']}")
            send(chat_id, "کد تخفیف را بفرست:", [[btn("⬅️ بازگشت", "home")]])
        elif action == "pay_stars" and (order["amount"] or 0) > 0:
            send_stars_invoice(chat_id, order["amount"], f"order:{order['id']}",
                               "خرید اشتراک")
        elif action == "qty":
            set_admin_action(conn, user["id"], f"qty:{order['id']}")
            send(chat_id, "تعداد کانفیگ را بفرست (۱ تا ۲۰):", [[btn("⬅️ بازگشت", "home")]])
        elif action == "pay_crypto":
            rows = [[btn(label, f"paycrypto:{order['id']}:{key}")]
                    for key, label in CRYPTOS if crypto_addr(conn, key)]
            if not rows:
                send(chat_id, "پرداخت ارز دیجیتال هنوز توسط مدیریت فعال نشده است.")
                show_checkout(conn, chat_id, order)
                return
            rows.append([btn("⬅️ بازگشت", "home")])
            send_inline(chat_id, "₿ رمز ارز مورد نظر را انتخاب کنید:\n❗ هنگام واریز به شبکه رمز ارز دقت کنید.", rows)
        elif action == "pay_zarinpal":
            en = user_lang(conn, user["id"]) == "en"
            authority, error = zarinpal_request(conn, order)
            if error or not authority:
                send(chat_id,
                     "💳 Online payment could not be started; please try "
                     "another payment method." if en else
                     "💳 پرداخت آنلاین شروع نشد؛ لطفاً روش پرداخت دیگری را انتخاب کنید.")
                fresh = conn.execute("SELECT * FROM orders WHERE id=?",
                                     (order["id"],)).fetchone()
                if fresh and fresh["status"] == "checkout":
                    show_checkout(conn, chat_id, fresh)
                else:
                    main_menu(conn, chat_id, user["id"])
            else:
                send(chat_id,
                     (f"💳 Online payment for order #{order['id']} — "
                      f"{order['amount']:,} Toman\n"
                      "Tap the button below to pay on Zarinpal; after "
                      "payment you will be returned to the shop.") if en else
                     (f"💳 پرداخت آنلاین سفارش #{order['id']} — "
                      f"{order['amount']:,} تومان\n"
                      "برای پرداخت روی دکمه زیر بزنید؛ بعد از پرداخت به فروشگاه برمی‌گردید."),
                     [[{"text": "💳 Pay on Zarinpal" if en else "💳 پرداخت در زرین‌پال",
                        "url": f"https://payment.zarinpal.com/pg/StartPay/{authority}"}],
                      [btn("🧾 Back to checkout" if en else "🧾 بازگشت به پرداخت",
                           f"checkout:{order['id']}")]])
        elif action == "pay_card":
            if not get_setting(conn, "card_number"):
                send(chat_id, "💳 شماره کارت هنوز تنظیم نشده است؛ روش دیگری را انتخاب کنید.")
                show_checkout(conn, chat_id, order)
                return
            conn.execute("UPDATE orders SET status='awaiting_receipt', updated_at=? WHERE id=?",
                         (int(time.time()), order["id"]))
            conn.commit()
            card_instructions(conn, chat_id, order, "سفارش")
        elif action in ("pay_wallet", "pay_stars"):  # pay_stars here = free order
            amount = max(0, order["amount"] or 0)
            if amount > 0 and not setting_on(conn, "wallet_enabled"):
                send(chat_id, "کیف پول موقتاً غیرفعال است.")
                show_checkout(conn, chat_id, order)
                return
            balance = (user_row(conn, user["id"]) or {"balance": 0})["balance"] or 0
            if balance < amount:
                # Keep a way back to this checkout: this keyboard replaces
                # the checkout one, so without it the order was orphaned.
                send(chat_id, f"موجودی کیف پول کافی نیست. موجودی: {balance:,} تومان",
                     [[btn("➕ شارژ کیف پول", "wallet_charge")],
                      [btn("🧾 بازگشت به پرداخت", f"checkout:{order['id']}")]])
                return
            panel = get_panel_for_plan(conn, get_plans(conn).get(order["plan_id"]))
            stock = conn.execute(
                "SELECT COUNT(*) c FROM manual_stock WHERE plan_id=? AND used=0",
                (order["plan_id"],)).fetchone()["c"]
            if order["kind"] != "renewal" and stock < (order["quantity"] or 1) \
                    and not panel.configured:
                send(chat_id, "پنل هنوز تنظیم نشده است؛ با پشتیبانی هماهنگ کنید.")
                return
            cur = conn.execute(
                "UPDATE users SET balance=balance-? WHERE telegram_id=? AND balance>=?",
                (amount, user["id"], amount))
            if cur.rowcount == 0:
                conn.rollback()
                send(chat_id, "موجودی کیف پول کافی نیست.")
                return
            cur = conn.execute(
                "UPDATE orders SET status='approved', updated_at=? WHERE id=? AND status='checkout'",
                (int(time.time()), order["id"]))
            if cur.rowcount == 0:
                conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?",
                             (amount, user["id"]))
                conn.commit()
                send(chat_id, "این سفارش دیگر فعال نیست.")
                return
            conn.commit()
            plan = get_plans(conn).get(order["plan_id"])
            try:
                deliver(conn, order, plan)
            except Exception as exc:
                conn.rollback()
                row = conn.execute("SELECT status FROM orders WHERE id=?",
                                   (order["id"],)).fetchone()
                if row and row["status"] == "delivered":
                    send(chat_id, "✅ اشتراک شما فعال شد.")
                else:
                    conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?",
                                 (amount, user["id"]))
                    conn.execute("UPDATE orders SET status='checkout', updated_at=? "
                                 "WHERE id=? AND status!='delivered'",
                                 (int(time.time()), order["id"]))
                    conn.commit()
                    send(chat_id, f"ساخت کانفیگ ناموفق بود و مبلغ به کیف پول برگشت: {exc}")
        return

    if data == "admin" or data.startswith("adm:"):
        if not is_admin(user["id"]):
            send(chat_id, "دسترسی ندارید.")
            return
        try:
            handle_admin_callback(conn, chat_id, user["id"], data)
        except (ValueError, IndexError):
            # Stale button from an older version with a malformed id.
            admin_menu(conn, chat_id)
    elif data == "buy":
        if not channel_gate(conn, chat_id, user["id"]):
            return
        lang = user_lang(conn, user["id"])
        rows = [[btn(plan_text(p, lang), f"plan:{pid}")] for pid, p in list(get_plans(conn).items())[:90] if p.get("category") not in ("سرویس دلخواه", "حجم اضافه") and plan_panel_available(conn, p)]
        rows.append([btn(STRINGS[lang]["back"], "home")])
        send(chat_id, STRINGS[lang]["choose_plan"], rows)
    elif data == "home":
        main_menu(conn, chat_id, user["id"])
    elif data == "my":
        show_my(conn, chat_id, user["id"])
    elif data.startswith("plan:"):
        if not channel_gate(conn, chat_id, user["id"]):
            return
        plan_id = data.split(":", 1)[1]
        plan = get_plans(conn).get(plan_id)
        if (not plan or plan.get("category") in ("سرویس دلخواه", "حجم اضافه")
                or not plan_panel_available(conn, plan)):
            send(chat_id, "این پلن دیگر موجود نیست.")
            return
        if too_many_open_orders(conn, user["id"]):
            send(chat_id, "سفارش باز زیادی داری؛ اول آن‌ها را لغو یا کامل کن.")
            main_menu(conn, chat_id, user["id"])
            return
        now = int(time.time())
        cur = conn.execute(
            "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,created_at,updated_at) "
            "VALUES(?,?,?,'checkout','purchase',?,?)",
            (user["id"], plan_id, effective_price(conn, user["id"], plan), now, now),
        )
        conn.commit()
        order = conn.execute("SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone()
        show_checkout(conn, chat_id, order)
    elif data == "trial":
        if not setting_on(conn, "trial_enabled"):
            send(chat_id, "اکانت تست موقتاً غیرفعال است.")
            return
        if not channel_gate(conn, chat_id, user["id"]):
            return
        row = conn.execute("SELECT trial_used, phone FROM users WHERE telegram_id=?",
                           (user["id"],)).fetchone()
        if row and row["trial_used"]:
            send(chat_id, "اکانت تست قبلاً برای شما فعال شده است.")
            return
        if not Panel(conn).configured:
            send(chat_id, "اکانت تست فعلاً فعال نیست. لطفاً بعداً تلاش کنید.")
            return
        if not is_admin(user["id"]) and not (row and row["phone"]):
            set_admin_action(conn, user["id"], "trial_phone")
            # request_contact only exists on reply keyboards; this is the
            # single exception to glass buttons. Next main menu clears it.
            set_state(conn, f"glass_kb_cleared:{user['id']}", "0")
            tg("sendMessage", chat_id=chat_id,
               text="📱 برای فعال‌سازی تست رایگان، شماره موبایلت رو با دکمه زیر به اشتراک بذار:",
               reply_markup={"keyboard": [[{"text": "📱 اشتراک‌گذاری شماره موبایل",
                                            "request_contact": True}],
                                          [{"text": "⬅️ بازگشت"}]],
                             "resize_keyboard": True, "is_persistent": False})
            return
        do_trial(conn, chat_id, user)
    elif data.startswith(("approve:", "reject:")):
        if not is_admin(user["id"]):
            send(chat_id, "دسترسی ندارید.")
            return
        action, order_id = data.split(":", 1)
        order = conn.execute("SELECT * FROM orders WHERE id=?", (int(order_id),)).fetchone()
        if not order or order["status"] not in ("pending_approval", "approved"):
            send(chat_id, "این سفارش قبلاً بررسی شده است.")
            return
        if action == "reject":
            payment_ref = order["payment_ref"] or ""
            if payment_ref and not payment_ref.startswith("stars:"):
                # Paid through the online gateway and delivery failed:
                # rejecting would keep the money with no service and
                # no refund path. Admin must retry approval instead.
                send(chat_id, f"⚠️ سفارش #{order['id']} از درگاه آنلاین پرداخت شده "
                              f"(کد پیگیری {payment_ref})؛ رد کردنش ممکن نیست. "
                              "مشکل تحویل را رفع کن و دوباره تأییدش کن.")
                return
            cur = conn.execute(
                "UPDATE orders SET status='rejected', updated_at=? WHERE id=? AND status IN ('pending_approval','approved')",
                (int(time.time()), order["id"]))
            conn.commit()
            if cur.rowcount == 0:
                send(chat_id, "این سفارش قبلاً بررسی شده است.")
                return
            if payment_ref.startswith("stars:"):
                # Stars-paid but undeliverable: rejecting must refund.
                refund_stars(order["telegram_id"], payment_ref[6:])
            try:
                send(order["telegram_id"], f"❌ پرداخت سفارش #{order['id']} تأیید نشد. برای پیگیری با پشتیبانی در تماس باشید.")
                main_menu(conn, order["telegram_id"], order["telegram_id"])
            except Exception:
                pass
            if not stamp_receipt(cb, chat_id, "❌ رد شد"):
                send(chat_id, f"سفارش #{order['id']} رد شد.")
            return
        if order["kind"] == "wallet_charge":
            if not order["amount"] or order["amount"] <= 0:
                send(chat_id, f"⚠️ مبلغ شارژ سفارش #{order['id']} معتبر نیست؛ تأیید ممکن نیست.")
                return
            if not user_row(conn, order["telegram_id"]):
                send(chat_id, f"⚠️ مشتری سفارش #{order['id']} پیدا نشد؛ تأیید ممکن نیست.")
                return
            cur = conn.execute(
                "UPDATE orders SET status='delivered', updated_at=? WHERE id=? AND status IN ('pending_approval','approved')",
                (int(time.time()), order["id"]))
            if cur.rowcount == 0:
                conn.rollback()
                send(chat_id, "این سفارش قبلاً بررسی شده است.")
                return
            conn.execute("UPDATE users SET balance=balance+? WHERE telegram_id=?",
                         (order["amount"], order["telegram_id"]))
            conn.commit()
            balance = (user_row(conn, order["telegram_id"]) or {"balance": 0})["balance"] or 0
            try:
                send(order["telegram_id"],
                     f"✅ کیف پول شما {order['amount'] or 0:,} تومان شارژ شد. موجودی: {balance:,} تومان")
                main_menu(conn, order["telegram_id"], order["telegram_id"])
            except Exception:
                pass
            if not stamp_receipt(cb, chat_id, "✅ تأیید شد"):
                send(chat_id, f"✅ شارژ کیف پول #{order['id']} تأیید شد.")
            return
        if not get_plans(conn).get(order["plan_id"]):
            send(chat_id, f"⚠️ پلن سفارش #{order['id']} پیدا نشد؛ تأیید ممکن نیست.")
            return
        stock = conn.execute(
            "SELECT COUNT(*) c FROM manual_stock WHERE plan_id=? AND used=0",
            (order["plan_id"],)).fetchone()["c"]
        if order["kind"] != "renewal" and stock < (order["quantity"] or 1) \
                and not get_panel_for_plan(conn, get_plans(conn).get(order["plan_id"])).configured:
            send(chat_id, "⚠️ پنل سنایی هنوز تنظیم نشده؛ سفارش تأیید نشد تا کانفیگ ساخته شود.")
            return
        conn.execute("UPDATE orders SET status='approved', updated_at=? WHERE id=?",
                     (int(time.time()), order["id"]))
        conn.commit()
        plan = get_plans(conn).get(order["plan_id"])
        try:
            deliver(conn, order, plan)
            if not stamp_receipt(cb, chat_id, "✅ تأیید و تحویل شد"):
                send(chat_id, f"✅ سفارش #{order['id']} تأیید و کانفیگ ارسال شد.")
        except Exception as exc:
            conn.rollback()
            conn.execute("UPDATE orders SET status='pending_approval', updated_at=? "
                         "WHERE id=? AND status IN ('approved','delivering')",
                         (int(time.time()), order["id"]))
            conn.commit()
            send(chat_id, f"⚠️ ساخت کانفیگ سفارش #{order['id']} ناموفق بود: {exc}")
    else:
        # Unknown/stale callback data (old buttons from previous bot
        # versions): show the menu instead of leaving a dead button.
        main_menu(conn, chat_id, user["id"])


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="VPN sales bot (polling)")
    parser.add_argument("--run-seconds", type=int, default=0,
                        help="stop after this many seconds (0 = run forever)")
    args = parser.parse_args(argv)
    lock_file = open(os.environ.get("BOT_LOCK", str(Path(__file__).with_name("bot.lock"))), "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another bot instance is already running; exiting")
        return 0
    if not BOT_TOKEN:
        print("BOT_TOKEN is not set", file=sys.stderr)
        return 2
    if not ADMIN_ID:
        print("admin not configured yet; set ADMIN_ID or ADMIN_USERNAME")
    conn = db()
    try:
        tg("setMyCommands", commands=BOT_COMMANDS)
    except Exception as exc:
        print(f"setMyCommands failed: {exc}", file=sys.stderr)
    offset = _state_int(conn, "offset")
    deadline = time.time() + args.run_seconds if args.run_seconds else None
    print(f"sales bot polling started; panel configured: {Panel(conn).configured}")
    while True:
        if deadline and time.time() >= deadline:
            print("run budget elapsed; stopping")
            return 0
        try:
            poll_timeout = 50
            if deadline:
                poll_timeout = max(1, min(50, int(deadline - time.time())))
            # Each periodic task isolated: one failing task (corrupt
            # state, locked DB, panel error) must not block polling
            # and swallow every customer update in a retry loop.
            for _task in (expiry_warnings, daily_report, nightly_backup,
                          panel_health, cleanup_expired, expire_stale_orders):
                try:
                    _task(conn)
                except Exception as exc:
                    print(f"periodic {_task.__name__} failed: {exc}",
                          file=sys.stderr)
                    try:
                        conn.rollback()
                    except Exception:
                        pass
            updates = tg("getUpdates", offset=offset, timeout=poll_timeout,
                         allowed_updates=["message", "callback_query", "pre_checkout_query"])
            for update in updates:
                try:
                    if "message" in update:
                        handle_message(conn, update["message"])
                    elif "callback_query" in update:
                        handle_callback(conn, update["callback_query"])
                    elif "pre_checkout_query" in update:
                        q = update["pre_checkout_query"]
                        ok, err = False, "این پرداخت دیگر معتبر نیست."
                        try:
                            payload = q.get("invoice_payload", "")
                            uid = (q.get("from") or {}).get("id")
                            if q.get("currency") == "XTR" and not is_banned(conn, uid):
                                if payload.startswith("wallet:"):
                                    _, wuid, amount = payload.split(":")
                                    ok = (int(wuid) == uid
                                          and 0 < int(amount) <= 10**12
                                          and q.get("total_amount") == expected_stars(conn, int(amount)))
                                elif payload.startswith("order:"):
                                    order = conn.execute(
                                        "SELECT * FROM orders WHERE id=?",
                                        (int(payload.split(":", 1)[1]),)).fetchone()
                                    ok = bool(order and order["telegram_id"] == uid
                                              and order["status"] == "checkout"
                                              and (order["amount"] or 0) > 0
                                              and get_plans(conn).get(order["plan_id"])
                                              and q.get("total_amount") == expected_stars(conn, order["amount"]))
                        except (ValueError, IndexError, TypeError):
                            ok = False
                        try:
                            if ok:
                                tg("answerPreCheckoutQuery", pre_checkout_query_id=q["id"], ok=True)
                            else:
                                tg("answerPreCheckoutQuery", pre_checkout_query_id=q["id"],
                                   ok=False, error_message=err)
                        except Exception as exc:
                            print(f"pre-checkout error: {exc}", file=sys.stderr)
                except StopBot:
                    offset = update["update_id"] + 1
                    set_state(conn, "offset", offset)
                    print("STOP_REQUESTED")
                    return 0
                except Exception as exc:
                    print(f"update error: {exc}", file=sys.stderr)
                offset = update["update_id"] + 1
                set_state(conn, "offset", offset)
        except Exception as exc:
            print(f"polling error: {exc}", file=sys.stderr)
            time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main())
