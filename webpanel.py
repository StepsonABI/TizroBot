#!/usr/bin/env python3
"""NexusShop web admin panel (stdlib only).

Security model:
- Login needs a username (WEBPANEL_USERNAME, default "admin") and a
  password. The password is never stored: WEBPANEL_PASSWORD_HASH holds a
  PBKDF2-HMAC-SHA256 hash (generate: python3 webpanel.py --hash-password).
- Binds to 127.0.0.1 by default (WEBPANEL_HOST / WEBPANEL_PORT). The
  installer puts it behind nginx + Let's Encrypt when a domain is given,
  or binds 0.0.0.0 for direct IP:port access when it is not.
- HttpOnly + SameSite=Strict session cookie (absolute + idle expiry),
  per-session CSRF token on every POST (logout and restore included),
  proxy-aware login/public rate limiting (in-flight PBKDF2 attempts count
  too, so a parallel burst cannot outrun the fail limit), security
  headers with a per-response CSP nonce (admin confirm dialogs are
  data-confirm forms bound by that one script; inline handlers would be
  blocked by the CSP), no external assets on admin pages.
- Backup download is a consistent SQLite copy (panel session cookies are
  stripped). Restore validates the upload (size, SQLite header,
  integrity, required schema, no triggers/views) and imports only known
  tables in one transaction, after writing a pre-restore backup next to
  the live DB; the live bot offset is preserved so updates are not
  replayed. Restore also needs the web-panel password again.
"""
import argparse
import collections
import hashlib
import hmac
import html
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot  # noqa: E402  (same DB schema / delivery logic as the bot)

HOST = os.environ.get("WEBPANEL_HOST", "127.0.0.1").strip() or "127.0.0.1"
try:
    PORT = int(os.environ.get("WEBPANEL_PORT", "8765"))
except ValueError:
    PORT = 8765
PASSWORD_HASH = os.environ.get("WEBPANEL_PASSWORD_HASH", "").strip()
USERNAME = os.environ.get("WEBPANEL_USERNAME", "admin").strip() or "admin"
SESSION_TTL = 12 * 3600
SESSION_IDLE_TTL = 2 * 3600
SESSIONS = {}          # token -> {"csrf", "expires", "last_seen"}
LOGIN_FAILS = {}       # ip -> [timestamps]; "__global__" caps distributed tries
PUBLIC_HITS = {}       # (bucket, ip) -> [timestamps]
# PBKDF2 verifications in flight (login + restore password). Counting only
# completed failures lets a parallel burst guess far past the fail limit
# (and burn CPU) before any failure is recorded.
PASSWORD_INFLIGHT = {}  # ip -> count; "__global__" caps total CPU burn
_LAST_PRUNE = [0.0]     # throttles O(n) rate-limit dict pruning
LOCK = threading.Lock()
ZARINPAL_LOCK = threading.Lock()  # serializes callbacks so delivery is idempotent
BROADCAST = {"running": False, "sent": 0, "failed": 0, "total": 0,
             "cancel": False, "audience": "", "started_at": 0, "finished_at": 0}
STARTED_AT = int(time.time())
TEHRAN = timezone(timedelta(hours=3, minutes=30))  # Iran: fixed +03:30
MAX_FORM_BYTES = 256_000  # manual-stock add: 100 lines x 2000 chars + overhead
# install.sh's nginx site caps bodies at 10m; larger DBs need that raised.
MAX_RESTORE_BYTES = 25 * 1024 * 1024
LOG_RING = collections.deque(maxlen=300)


def log_event(level, message):
    """In-memory audit/health log for /system. Never pass secrets here."""
    text = re.sub(r"\s+", " ", str(message))[:300]
    with LOCK:
        LOG_RING.append((int(time.time()), str(level)[:12], text))


# ------------------------------------------------------------------ password
def hash_password(password, iterations=600_000):
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${digest.hex()}"


def valid_password_hash(stored):
    """True if WEBPANEL_PASSWORD_HASH is a well-formed hash we can verify."""
    try:
        scheme, iterations, salt_hex, digest_hex = (stored or "").split("$")
        return (scheme == "pbkdf2_sha256"
                and 1_000 <= int(iterations) <= 2_000_000
                and 16 <= len(bytes.fromhex(salt_hex)) <= 64
                and len(bytes.fromhex(digest_hex)) == 32)
    except Exception:
        return False


def verify_password(password, stored):
    try:
        if not password or len(password) > 256 \
                or not valid_password_hash(stored):
            return False
        _scheme, iterations, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode(), bytes.fromhex(salt_hex),
            int(iterations))
        return hmac.compare_digest(digest.hex(), digest_hex.lower())
    except Exception:
        return False


def password_inflight_acquire(ip):
    """Reserve a PBKDF2 slot; False when too many verifications run at once."""
    with LOCK:
        if PASSWORD_INFLIGHT.get(ip, 0) >= 3 \
                or PASSWORD_INFLIGHT.get("__global__", 0) >= 8:
            return False
        PASSWORD_INFLIGHT[ip] = PASSWORD_INFLIGHT.get(ip, 0) + 1
        PASSWORD_INFLIGHT["__global__"] = \
            PASSWORD_INFLIGHT.get("__global__", 0) + 1
        return True


def password_inflight_release(ip):
    with LOCK:
        for key in (ip, "__global__"):
            if PASSWORD_INFLIGHT.get(key, 0) <= 1:
                PASSWORD_INFLIGHT.pop(key, None)
            else:
                PASSWORD_INFLIGHT[key] -= 1


# ------------------------------------------------------------------- helpers
def esc(value):
    return html.escape("" if value is None else str(value), quote=True)


def money(value):
    try:
        return f"{int(value or 0):,}"
    except (TypeError, ValueError):
        return "۰"


def fa_date(ts):
    if not ts:
        return "—"
    try:
        return datetime.fromtimestamp(int(ts), TEHRAN).strftime("%Y/%m/%d %H:%M")
    except Exception:
        return "—"


_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def norm_num(value):
    """Accept Persian/Arabic digits and thousand separators in admin forms."""
    return (str(value or "").translate(_DIGITS)
            .replace(",", "").replace("٬", "").replace(" ", "").strip())


def parse_int(form, key, lo=None, hi=None, label="عدد"):
    try:
        value = int(norm_num(form.get(key)))
    except (TypeError, ValueError):
        raise ValueError(f"{label} باید عدد صحیح باشد.")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise ValueError(f"{label} خارج از محدوده مجاز است.")
    return value


def parse_float(form, key, lo=None, hi=None, label="عدد"):
    try:
        value = float(norm_num(form.get(key)).replace("٫", "."))
    except (TypeError, ValueError):
        raise ValueError(f"{label} باید عدد باشد.")
    if not math.isfinite(value) or (lo is not None and value < lo) \
            or (hi is not None and value > hi):
        raise ValueError(f"{label} خارج از محدوده مجاز است.")
    return value


def form_id(form, key="id"):
    return parse_int(form, key, 1, 10**18, "شناسه")


def like_pattern(search):
    escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def page_params(query, per_page=50):
    try:
        page_no = max(1, min(100_000, int((query.get("page") or ["1"])[0])))
    except (TypeError, ValueError):
        page_no = 1
    return page_no, per_page, (page_no - 1) * per_page


def pager(path, query, page_no, total, per_page):
    pages = max(1, math.ceil(total / per_page))
    if pages <= 1:
        return f'<p class="muted">{total} مورد</p>'
    keep = {k: v[0] for k, v in query.items() if k not in ("page", "flash", "err")}

    def link(target, label):
        qs = urllib.parse.urlencode({**keep, "page": target})
        return f'<a class="btn gray" href="{path}?{esc(qs)}">{label}</a> '

    out = f'<p class="muted">{total} مورد — صفحه {page_no} از {pages}</p><p>'
    if page_no > 1:
        out += link(page_no - 1, "⬅️ قبلی")
    if page_no < pages:
        out += link(page_no + 1, "بعدی ➡️")
    return out + "</p>"


def row_get(row, key, default=None):
    try:
        return row[key] if key in row.keys() else default
    except Exception:
        return default


STATUS_FA = {
    "checkout": "در حال خرید", "awaiting_receipt": "منتظر رسید",
    "pending_approval": "منتظر تأیید", "approved": "تأییدشده",
    "delivering": "در حال تحویل", "delivered": "تحویل‌شده",
    "rejected": "ردشده", "cancelled": "لغوشده", "expired": "منقضی",
    "deleted": "حذف‌شده", "open": "باز", "answered": "پاسخ‌داده‌شده",
}

CSS = """
*{box-sizing:border-box}body{margin:0;font-family:Tahoma,system-ui,sans-serif;
background:#0b1020;color:#e8ecf8;direction:rtl}
a{color:#7dd3fc;text-decoration:none}a:hover{text-decoration:underline}
.layout{display:flex;min-height:100vh}
aside{width:210px;background:#111830;padding:20px 14px;position:sticky;top:0;height:100vh}
aside h1{font-size:20px;margin:0 6px 18px}aside a{display:block;padding:10px 12px;
border-radius:10px;color:#cbd5f5;margin:2px 0}aside a:hover,aside a.on{background:#1d2a52;color:#fff;text-decoration:none}
main{flex:1;padding:24px;max-width:1200px;margin:auto;width:100%}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:14px}
.card,.panel{background:#141d3d;border:1px solid #243163;border-radius:16px;padding:18px}
.card b{font-size:24px;display:block;margin-top:6px}.card span{color:#9fb0dd;font-size:13px}
.panel{margin-top:18px;overflow-x:auto}table{width:100%;border-collapse:collapse;font-size:14px}
th,td{padding:9px 8px;border-bottom:1px solid #243163;text-align:right;vertical-align:top}
th{color:#9fb0dd;font-weight:normal}
input,select,textarea{background:#0b1020;border:1px solid #2c3c75;color:#fff;
border-radius:10px;padding:9px 11px;font-family:inherit;width:100%}
label{font-size:13px;color:#9fb0dd;display:block;margin:10px 0 4px}
button,.btn{background:#2563eb;color:#fff;border:0;border-radius:10px;padding:9px 16px;
cursor:pointer;font-family:inherit;display:inline-block;font-size:14px}
button.red{background:#b91c1c}button.green{background:#15803d}button.gray{background:#334155}
button:hover,.btn:hover{filter:brightness(1.15);text-decoration:none}
form.inline{display:inline}form.inline button{padding:5px 10px;font-size:13px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media(max-width:800px){aside{width:64px}aside a{font-size:0;text-align:center}
aside a::first-letter{font-size:18px}aside h1{font-size:0}.grid2{grid-template-columns:1fr}}
.flash{background:#14532d;border-radius:12px;padding:12px 16px;margin-bottom:16px}
.flash.err{background:#7f1d1d}.badge{background:#1d2a52;border-radius:20px;padding:2px 10px;font-size:12px}
.login{max-width:380px;margin:12vh auto}.muted{color:#9fb0dd;font-size:13px}
.bars{display:flex;align-items:flex-end;gap:6px;height:140px;margin-top:12px}
.bar{flex:1;background:linear-gradient(#38bdf8,#2563eb);border-radius:6px 6px 0 0;min-height:3px}
.barwrap{flex:1;text-align:center;font-size:10px;color:#9fb0dd}
details{margin:6px 0}summary{cursor:pointer;color:#7dd3fc}
.warn{background:#713f12;border-radius:12px;padding:12px 16px;margin-bottom:16px}
code{background:#0b1020;padding:2px 6px;border-radius:6px;direction:ltr;display:inline-block}
pre{white-space:pre-wrap;word-break:break-word;font-size:12px;direction:ltr;text-align:left}
.svc{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-top:6px}
.svc input{width:90px;padding:6px 8px}.svc button{padding:6px 10px;font-size:13px}
"""

NAV = [("/", "📊 داشبورد"), ("/customers", "👥 مشتری‌ها"), ("/orders", "🧾 سفارش‌ها"),
       ("/plans", "📦 پلن‌ها"), ("/panels", "🖥 پنل‌ها"), ("/codes", "🎟 کدها"),
       ("/tickets", "🎫 تیکت‌ها"), ("/broadcast", "📣 پیام همگانی"),
       ("/settings", "⚙️ تنظیمات"), ("/system", "🩺 سلامت و بکاپ")]


# Inline onsubmit="return confirm(...)" handlers are blocked by the admin
# CSP (default-src 'none'), which silently skipped every delete/broadcast/
# restore confirmation. Forms carry data-confirm instead and this single
# nonce-authorized script binds them; respond() fills in the nonce.
CSP_NONCE_PLACEHOLDER = "__NEXUSSHOP_CSP_NONCE__"
CONFIRM_SCRIPT = f"""<script nonce="{CSP_NONCE_PLACEHOLDER}">
document.querySelectorAll("form[data-confirm]").forEach(function (f) {{
  f.addEventListener("submit", function (e) {{
    if (!confirm(f.dataset.confirm)) e.preventDefault();
  }});
}});
</script>"""


def page(title, body, path="/", flash="", error=False, session=None):
    nav = "".join(
        f'<a href="{href}" class="{"on" if href == path else ""}">{label}</a>'
        for href, label in NAV)
    flash_html = f'<div class="flash{" err" if error else ""}">{esc(flash)}</div>' if flash else ""
    logout_csrf = csrf_input(session) if session else ""
    return f"""<!DOCTYPE html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" href="data:,">
<title>{esc(title)} | NexusShop</title><style>{CSS}</style></head><body>
<div class="layout"><aside><h1>🛡 NexusShop</h1>{nav}
<form method="post" action="/logout" style="margin-top:18px">{logout_csrf}
<button class="gray" style="width:100%">🚪 خروج</button></form></aside>
<main>{flash_html}<h2>{esc(title)}</h2>{body}</main></div>
{CONFIRM_SCRIPT}</body></html>"""


def csrf_input(session):
    return f'<input type="hidden" name="csrf" value="{esc(session["csrf"])}">'


def any_panel_configured(conn):
    """True if delivery could work: any active panel, or the legacy one.

    Checking only the default panel warned even when every plan was pinned
    to a healthy non-default panel (and stayed silent in the reverse case
    is impossible to fully judge here, so this is a floor, not a proof).
    """
    panels = [p for p in bot.list_panels(conn) if p["active"]]
    if not panels:
        return bot.Panel(conn).configured
    return any(bot.Panel(conn, p["id"]).configured for p in panels)


# --------------------------------------------------------------------- pages


def dashboard(conn):
    now = int(time.time())
    tehran_now = datetime.fromtimestamp(now, TEHRAN)
    day_start = int(tehran_now.replace(hour=0, minute=0, second=0,
                                       microsecond=0).timestamp())
    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0] or 0  # noqa: E731
    # Sales = purchases/renewals only; wallet charges would double-count.
    sales = ("FROM orders WHERE status='delivered' "
             "AND COALESCE(kind,'purchase') IN ('purchase','renewal')")
    stats = [
        ("مشتری‌ها", q("SELECT COUNT(*) FROM users")),
        ("مشتری جدید امروز", q("SELECT COUNT(*) FROM users WHERE created_at>=?", day_start)),
        ("فروش امروز (تومان)", money(q(
            f"SELECT COALESCE(SUM(amount),0) {sales} AND updated_at>=?", day_start))),
        ("فروش ۳۰ روز (تومان)", money(q(
            f"SELECT COALESCE(SUM(amount),0) {sales} AND updated_at>=?", now - 30 * 86400))),
        ("فروش کل (تومان)", money(q(f"SELECT COALESCE(SUM(amount),0) {sales}"))),
        ("سرویس فعال", q(
            "SELECT COUNT(*) FROM orders WHERE status='delivered' "
            "AND COALESCE(kind,'purchase') NOT IN ('wallet_charge','renewal') "
            "AND COALESCE(suspended,0)=0 "
            "AND (expires_at IS NULL OR expires_at>?)", now)),
        ("تعلیق‌شده", q(
            "SELECT COUNT(*) FROM orders WHERE status='delivered' AND COALESCE(suspended,0)=1")),
        ("انقضا تا ۳ روز", q(
            "SELECT COUNT(*) FROM orders WHERE status='delivered' "
            "AND COALESCE(kind,'purchase') NOT IN ('wallet_charge','renewal') "
            "AND COALESCE(suspended,0)=0 "
            "AND expires_at>? AND expires_at<=?", now, now + 3 * 86400)),
        ("منتظر تأیید", q("SELECT COUNT(*) FROM orders WHERE status IN ('pending_approval','approved')")),
        ("موجودی کیف‌پول‌ها", money(q("SELECT COALESCE(SUM(balance),0) FROM users"))),
        ("تیکت باز", q("SELECT COUNT(*) FROM tickets WHERE status='open'")),
        ("پنل فعال", f"{q('SELECT COUNT(*) FROM panels WHERE active=1')} / "
                      f"{q('SELECT COUNT(*) FROM panels')}"),
        ("تعمیرات", "روشن ⚠️" if bot.get_setting(conn, "maintenance") == "1" else "خاموش ✅"),
    ]
    cards = "".join(f'<div class="card"><span>{label}</span><b>{value}</b></div>'
                    for label, value in stats)
    warnings = ""
    if not any_panel_configured(conn):
        warnings += ('<div class="warn">⚠️ پنل سنایی کامل تنظیم نشده؛ تحویل سفارش '
                     'واقعی ناموفق می‌شود. از «🖥 پنل‌ها» بررسی کنید.</div>')
    if bot.get_setting(conn, "maintenance") == "1":
        warnings += '<div class="warn">⚠️ حالت تعمیرات روشن است؛ مشتری‌ها به ربات دسترسی ندارند.</div>'
    days = []
    for i in range(13, -1, -1):
        start = day_start - i * 86400
        total = q(f"SELECT COALESCE(SUM(amount),0) {sales} "
                  "AND updated_at>=? AND updated_at<?", start, start + 86400)
        days.append((datetime.fromtimestamp(start, TEHRAN).strftime("%m/%d"), total))
    peak = max([t for _, t in days] + [1])
    bars = "".join(
        f'<div class="barwrap"><div class="bars" style="height:110px">'
        f'<div class="bar" style="height:{max(3, int(total / peak * 100))}%" '
        f'title="{money(total)} تومان"></div></div>{label}</div>'
        for label, total in days)
    recent = conn.execute(
        "SELECT o.*, u.username FROM orders o LEFT JOIN users u "
        "ON u.telegram_id=o.telegram_id ORDER BY o.id DESC LIMIT 10").fetchall()
    rows = "".join(
        f"<tr><td>#{r['id']}</td><td>{esc(r['username'] or r['telegram_id'])}</td>"
        f"<td>{esc(r['service_name'] or r['plan_id'])}</td><td>{money(r['amount'])}</td>"
        f"<td><span class='badge'>{esc(STATUS_FA.get(r['status'], r['status']))}</span></td>"
        f"<td>{fa_date(r['created_at'])}</td></tr>" for r in recent)
    top = conn.execute(
        "SELECT plan_id, COUNT(*) c, COALESCE(SUM(amount),0) total FROM orders "
        "WHERE status='delivered' AND COALESCE(kind,'purchase') IN ('purchase','renewal') "
        "GROUP BY plan_id ORDER BY total DESC LIMIT 5").fetchall()
    top_rows = "".join(
        f"<tr><td>{esc(r['plan_id'])}</td><td>{r['c']}</td><td>{money(r['total'])}</td></tr>"
        for r in top)
    return (f'{warnings}<div class="cards">{cards}</div>'
            f'<div class="panel"><h3>فروش ۱۴ روز اخیر (به وقت تهران)</h3>'
            f'<div style="display:flex;gap:6px">{bars}</div></div>'
            f'<div class="grid2"><div class="panel"><h3>آخرین سفارش‌ها</h3><table>'
            f"<tr><th>#</th><th>مشتری</th><th>پلن</th><th>مبلغ</th><th>وضعیت</th><th>تاریخ</th></tr>"
            f"{rows or '<tr><td colspan=6>سفارشی نیست</td></tr>'}</table></div>"
            f'<div class="panel"><h3>پرفروش‌ترین پلن‌ها</h3><table>'
            f"<tr><th>پلن</th><th>تعداد</th><th>فروش تومان</th></tr>"
            f"{top_rows or '<tr><td colspan=3>فروشی نیست</td></tr>'}</table></div></div>")

def service_actions_html(session, order, back):
    """Suspend/delete/adjust controls for a delivered service order."""
    if order["status"] != "delivered" or (row_get(order, "kind") or "purchase") \
            in ("wallet_charge", "renewal"):
        return ""
    csrf = csrf_input(session)
    suspended = bool(row_get(order, "suspended"))
    return f"""<div class="svc">
<form method="post" action="/service/suspend" class="inline">{csrf}
<input type="hidden" name="id" value="{order['id']}">
<input type="hidden" name="back" value="{esc(back)}">
<button class="gray">{'▶️ فعال‌سازی' if suspended else '⏸ تعلیق'}</button></form>
<form method="post" action="/service/adjust" class="svc">{csrf}
<input type="hidden" name="id" value="{order['id']}">
<input type="hidden" name="back" value="{esc(back)}">
<input name="gb" type="number" step="any" placeholder="± گیگ" title="حجم اضافه/کم (گیگ)">
<input name="days" type="number" placeholder="± روز" title="روز اضافه/کم">
<button>اعمال حجم/روز</button></form>
<form method="post" action="/service/delete" class="inline"
data-confirm="این سرویس از پنل و فروشگاه حذف شود؟">{csrf}
<input type="hidden" name="id" value="{order['id']}">
<input type="hidden" name="back" value="{esc(back)}">
<button class="red">🗑 حذف سرویس</button></form></div>"""


def customers_page(conn, query):
    search = (query.get("q") or [""])[0].strip()[:100]
    only = (query.get("only") or [""])[0]
    where, args = [], []
    if search:
        where.append("(CAST(u.telegram_id AS TEXT) LIKE ? ESCAPE '\\' "
                     "OR u.username LIKE ? ESCAPE '\\' "
                     "OR u.first_name LIKE ? ESCAPE '\\')")
        args += [like_pattern(search)] * 3
    if only == "banned":
        where.append("COALESCE(u.banned,0)=1")
    elif only == "reseller":
        where.append("COALESCE(u.is_reseller,0)=1")
    elif only == "active":
        # Wallet charges are 'delivered' with no expiry; they are not services.
        where.append("EXISTS(SELECT 1 FROM orders o WHERE o.telegram_id=u.telegram_id "
                     "AND o.status='delivered' "
                     "AND COALESCE(o.kind,'purchase') NOT IN ('wallet_charge','renewal') "
                     "AND (o.expires_at IS NULL OR o.expires_at>?))")
        args.append(int(time.time()))
    clause = ("WHERE " + " AND ".join(where) + " ") if where else ""
    total = conn.execute(f"SELECT COUNT(*) FROM users u {clause}", args).fetchone()[0]
    page_no, per_page, offset = page_params(query)
    sql = ("SELECT u.*, (SELECT COUNT(*) FROM orders o WHERE o.telegram_id=u.telegram_id "
           "AND o.status='delivered' AND COALESCE(o.kind,'purchase') "
           "NOT IN ('wallet_charge','renewal')) services, "
           "(SELECT COALESCE(SUM(amount),0) FROM orders o "
           "WHERE o.telegram_id=u.telegram_id AND o.status='delivered' "
           "AND COALESCE(o.kind,'purchase') IN ('purchase','renewal')) spent FROM users u ")
    rows_data = conn.execute(
        sql + clause + "ORDER BY u.created_at DESC, u.telegram_id DESC LIMIT ? OFFSET ?",
        [*args, per_page, offset]).fetchall()
    rows = "".join(
        f"<tr><td><a href='/customer?id={r['telegram_id']}'>{r['telegram_id']}</a></td>"
        f"<td>{esc(r['first_name'] or '')} {('@' + esc(r['username'])) if r['username'] else ''}</td>"
        f"<td>{money(r['balance'])}</td><td>{r['services']}</td><td>{money(r['spent'])}</td>"
        f"<td>{'🚫 بن' if r['banned'] else '✅'}{' 💼' if row_get(r, 'is_reseller') else ''}</td>"
        f"<td>{fa_date(r['created_at'])}</td></tr>"
        for r in rows_data)
    options = "".join(
        f'<option value="{key}"{" selected" if key == only else ""}>{label}</option>'
        for key, label in [("", "همه"), ("active", "دارای سرویس فعال"),
                           ("reseller", "نماینده‌ها"), ("banned", "بن‌شده‌ها")])
    return (f'<form method="get"><input name="q" value="{esc(search)}" '
            f'placeholder="جستجو: آی‌دی، یوزرنیم یا اسم…" style="max-width:320px"> '
            f'<select name="only" style="max-width:190px">{options}</select> '
            f'<button>جستجو</button></form>'
            f'<div class="panel"><table><tr><th>آی‌دی</th><th>نام</th><th>موجودی</th>'
            f"<th>سرویس</th><th>خرید کل</th><th>وضعیت</th><th>عضویت</th></tr>"
            f"{rows or '<tr><td colspan=7>مشتری‌ای پیدا نشد</td></tr>'}</table>"
            f"{pager('/customers', query, page_no, total, per_page)}</div>")


def customer_page(conn, session, query):
    try:
        uid = int(norm_num((query.get("id") or ["0"])[0]))
    except ValueError:
        uid = 0
    user = conn.execute("SELECT * FROM users WHERE telegram_id=?", (uid,)).fetchone()
    if not user:
        return "<p>مشتری پیدا نشد.</p>"
    orders = conn.execute(
        "SELECT * FROM orders WHERE telegram_id=? ORDER BY id DESC LIMIT 100", (uid,)).fetchall()
    back = f"/customer?id={uid}"
    order_rows = ""
    for r in orders:
        state = esc(STATUS_FA.get(r["status"], r["status"]))
        if r["status"] == "delivered" and row_get(r, "suspended"):
            state += " ⏸ تعلیق‌شده"
        order_rows += (
            f"<tr><td>#{r['id']}</td><td>{esc(r['service_name'] or r['plan_id'])}"
            f"<br><span class='muted'>{esc(row_get(r, 'kind') or 'purchase')}</span>"
            f"{service_actions_html(session, r, back)}</td>"
            f"<td>{money(r['amount'])}</td><td>{state}</td>"
            f"<td>{fa_date(r['expires_at'])}</td></tr>")
    csrf = csrf_input(session)
    ban_label = "رفع بن" if user["banned"] else "بن کردن"
    return f"""
<div class="panel"><p><b>{esc(user['first_name'] or '')}</b>
{('@' + esc(user['username'])) if user['username'] else ''} — آی‌دی {uid}<br>
<span class="muted">موجودی: {money(user['balance'])} تومان | امتیاز: {esc(row_get(user, 'points') or 0)} |
نماینده: {'بله' if row_get(user, 'is_reseller') else 'نه'} |
تست رایگان: {'استفاده کرده' if row_get(user, 'trial_used') else 'استفاده نکرده'} |
عضویت: {fa_date(user['created_at'])}</span></p>
<div class="grid2">
<form method="post" action="/customer/balance">{csrf}
<input type="hidden" name="id" value="{uid}">
<label>تغییر موجودی (تومان، منفی = کم کردن)</label>
<input name="amount" type="number" required placeholder="مثلاً 50000 یا -20000">
<p><button class="green">اعمال موجودی</button></p></form>
<form method="post" action="/customer/message">{csrf}
<input type="hidden" name="id" value="{uid}">
<label>ارسال پیام در تلگرام</label><input name="text" required maxlength="1000">
<p><button>ارسال پیام</button></p></form>
<form method="post" action="/customer/points">{csrf}
<input type="hidden" name="id" value="{uid}">
<label>تغییر امتیاز (منفی = کم کردن)</label>
<input name="amount" type="number" required>
<p><button>اعمال امتیاز</button></p></form>
<form method="post" action="/customer/manual">{csrf}
<input type="hidden" name="id" value="{uid}">
<label>ساخت سرویس دستی: حجم (گیگ) | روز | نام (اختیاری)</label>
<div class="svc"><input name="gb" type="number" step="any" required placeholder="گیگ">
<input name="days" type="number" required placeholder="روز">
<input name="name" maxlength="60" placeholder="نام سرویس" style="width:160px">
<button class="green">🛠 ساخت سرویس</button></div></form></div>
<form method="post" action="/customer/ban" class="inline">{csrf}
<input type="hidden" name="id" value="{uid}">
<button class="red">{ban_label}</button></form>
<form method="post" action="/customer/reseller" class="inline">{csrf}
<input type="hidden" name="id" value="{uid}">
<button class="gray">{'لغو نمایندگی' if row_get(user, 'is_reseller') else 'نماینده کردن'}</button></form>
<form method="post" action="/customer/trial-reset" class="inline">{csrf}
<input type="hidden" name="id" value="{uid}">
<button class="gray">🎁 ریست تست رایگان</button></form>
<details><summary>🗑 حذف مشتری</summary>
<p class="muted">فقط وقتی سرویس فعال/سفارش در انتظاری ندارد. سابقه فروش (مبلغ‌ها) بدون آی‌دی مشتری می‌ماند.</p>
<form method="post" action="/customer/delete"
data-confirm="مشتری حذف شود؟">{csrf}
<input type="hidden" name="id" value="{uid}">
<label>برای تأیید، آی‌دی مشتری را بنویسید</label>
<input name="confirm_id" required dir="ltr" style="max-width:220px">
<p><button class="red">حذف مشتری</button></p></form></details>
</div>
<div class="panel"><h3>سفارش‌ها و سرویس‌ها</h3><table>
<tr><th>#</th><th>سرویس/پلن</th><th>مبلغ</th><th>وضعیت</th><th>انقضا</th></tr>
{order_rows or '<tr><td colspan=5>ندارد</td></tr>'}</table></div>"""

def orders_page(conn, session, query):
    status = (query.get("status") or [""])[0]
    if status not in STATUS_FA or status in ("open", "answered"):
        status = ""
    search = (query.get("q") or [""])[0].strip()[:100]
    where, args = [], []
    if status:
        where.append("o.status=?")
        args.append(status)
    if search:
        where.append("(CAST(o.id AS TEXT) LIKE ? ESCAPE '\\' "
                     "OR CAST(o.telegram_id AS TEXT) LIKE ? ESCAPE '\\' "
                     "OR u.username LIKE ? ESCAPE '\\' "
                     "OR o.service_name LIKE ? ESCAPE '\\' "
                     "OR o.plan_id LIKE ? ESCAPE '\\')")
        args += [like_pattern(search)] * 5
    clause = ("WHERE " + " AND ".join(where) + " ") if where else ""
    total = conn.execute(
        f"SELECT COUNT(*) FROM orders o LEFT JOIN users u "
        f"ON u.telegram_id=o.telegram_id {clause}", args).fetchone()[0]
    page_no, per_page, offset = page_params(query)
    rows_data = conn.execute(
        "SELECT o.*, u.username FROM orders o LEFT JOIN users u "
        "ON u.telegram_id=o.telegram_id " + clause +
        "ORDER BY o.id DESC LIMIT ? OFFSET ?",
        [*args, per_page, offset]).fetchall()
    csrf = csrf_input(session)
    rows = ""
    for r in rows_data:
        actions = ""
        if r["status"] in ("pending_approval", "approved"):
            actions += (f'<form method="post" action="/order/approve" class="inline">{csrf}'
                        f'<input type="hidden" name="id" value="{r["id"]}">'
                        f'<button class="green">✅ تأیید و تحویل</button></form> '
                        f'<form method="post" action="/order/reject" class="inline" '
                        f'data-confirm="سفارش رد شود؟ اگر آنلاین پرداخت شده، '
                        f'بازگشت پول خودکار نیست.">{csrf}'
                        f'<input type="hidden" name="id" value="{r["id"]}">'
                        f'<button class="red">❌ رد</button></form> ')
        if row_get(r, "receipt_file_id"):
            actions += (f'<form method="post" action="/order/receipt" class="inline">{csrf}'
                        f'<input type="hidden" name="id" value="{r["id"]}">'
                        f'<button class="gray">🧾 رسید به تلگرام ادمین</button></form> ')
        if r["status"] != "deleted":
            actions += (f'<form method="post" action="/order/delete" class="inline" '
                        f'data-confirm="سفارش حذف شود؟ سرویس تحویل‌شده از پنل هم حذف می‌شود.">{csrf}'
                        f'<input type="hidden" name="id" value="{r["id"]}">'
                        f'<button class="gray">حذف</button></form>')
        actions += service_actions_html(session, r, "/orders")
        ref = row_get(r, "payment_ref")
        rows += (f"<tr><td>#{r['id']}</td>"
                 f"<td><a href='/customer?id={r['telegram_id']}'>{esc(r['username'] or r['telegram_id'])}</a></td>"
                 f"<td>{esc(r['service_name'] or r['plan_id'])}<br><span class='muted'>"
                 f"{esc(row_get(r, 'kind') or 'purchase')}"
                 f"{(' | پیگیری: ' + esc(ref)) if ref else ''}"
                 f"{' | ⏸ تعلیق‌شده' if row_get(r, 'suspended') else ''}</span></td>"
                 f"<td>{money(r['amount'])}</td>"
                 f"<td><span class='badge'>{esc(STATUS_FA.get(r['status'], r['status']))}</span></td>"
                 f"<td>{fa_date(r['created_at'])}<br><span class='muted'>انقضا: "
                 f"{fa_date(r['expires_at'])}</span></td><td>{actions}</td></tr>")
    options = "".join(
        f'<option value="{key}"{" selected" if key == status else ""}>{label}</option>'
        for key, label in STATUS_FA.items() if key not in ("open", "answered"))
    return (f'<form method="get"><input name="q" value="{esc(search)}" '
            f'placeholder="جستجو: شماره سفارش، مشتری، پلن…" style="max-width:300px"> '
            f'<select name="status" style="max-width:200px">'
            f'<option value="">همه وضعیت‌ها</option>{options}</select> '
            f"<button>فیلتر</button></form>"
            f'<div class="panel"><table><tr><th>#</th><th>مشتری</th><th>پلن</th><th>مبلغ</th>'
            f"<th>وضعیت</th><th>تاریخ</th><th>عملیات</th></tr>"
            f"{rows or '<tr><td colspan=7>سفارشی نیست</td></tr>'}</table>"
            f"{pager('/orders', query, page_no, total, per_page)}</div>")

def plans_page(conn, session):
    plans = bot.get_plans(conn)
    panels = bot.list_panels(conn)
    csrf = csrf_input(session)

    def panel_select(current):
        opts = f'<option value="0"{" selected" if not current else ""}>پیش‌فرض</option>'
        for p in panels:
            opts += (f'<option value="{p["id"]}"'
                     f'{" selected" if current == p["id"] else ""}>'
                     f'#{p["id"]} {esc(p["name"])}{"" if p["active"] else " (غیرفعال)"}</option>')
        return f'<select name="panel_id" style="width:150px">{opts}</select>'

    rows = ""
    for plan in sorted(plans.values(),
                       key=lambda p: (p.get("price") or 0, str(p.get("id")))):
        stock = conn.execute(
            "SELECT COUNT(*) FROM manual_stock WHERE plan_id=? AND used=0",
            (plan["id"],)).fetchone()[0]
        sold = conn.execute(
            "SELECT COUNT(*) FROM orders WHERE plan_id=? AND status='delivered'",
            (plan["id"],)).fetchone()[0]
        rows += f"""<tr><form method="post" action="/plan/save">{csrf}
<input type="hidden" name="existing" value="1">
<td><input name="id" value="{esc(plan['id'])}" readonly style="width:100px" dir="ltr">
<br><span class="muted">{sold} فروش | انبار دستی: {stock}</span></td>
<td><input name="title" value="{esc(plan['title'])}" maxlength="80"></td>
<td><input name="gb" type="number" step="any" value="{esc(plan['gb'])}" style="width:80px"></td>
<td><input name="days" type="number" value="{esc(plan['days'])}" style="width:80px"></td>
<td><input name="price" type="number" value="{esc(plan['price'])}" style="width:110px"></td>
<td><input name="category" value="{esc(plan['category'])}" style="width:110px" maxlength="40"></td>
<td>{panel_select(plan.get('panel_id') or 0)}
<input name="inbound_id" type="number" value="{esc(plan.get('inbound_id') or '')}"
placeholder="اینباند خاص" style="width:110px;margin-top:4px"></td>
<td><button>ذخیره</button></form>
<form method="post" action="/plan/delete" class="inline"
data-confirm="پلن حذف شود؟">{csrf}
<input type="hidden" name="id" value="{esc(plan['id'])}">
<button class="red">حذف</button></form>
<details><summary>انبار دستی</summary>
<form method="post" action="/plan/stock-add">{csrf}
<input type="hidden" name="id" value="{esc(plan['id'])}">
<textarea name="configs" rows="3" placeholder="هر خط یک کانفیگ دستی"></textarea>
<button>افزودن به انبار</button></form>
<form method="post" action="/plan/stock-clear" class="inline"
data-confirm="کانفیگ‌های استفاده‌نشده این پلن پاک شود؟">{csrf}
<input type="hidden" name="id" value="{esc(plan['id'])}">
<button class="gray">پاک‌کردن انبار استفاده‌نشده</button></form></details></td></tr>"""
    return f"""<div class="panel"><table><tr><th>شناسه</th><th>عنوان</th><th>گیگ</th>
<th>روز</th><th>قیمت تومان</th><th>دسته</th><th>پنل / اینباند خاص</th><th></th></tr>
{rows or '<tr><td colspan=8>پلنی نیست</td></tr>'}</table>
<p class="muted">دسته‌های «سرویس دلخواه» و «حجم اضافه» در فروشگاه/مینی‌اپ نمایش داده نمی‌شوند.
انبار دستی: اگر برای پلن کانفیگ دستی باشد، هنگام تحویل به‌جای ساخت روی پنل از انبار داده می‌شود.</p></div>
<div class="panel"><h3>پلن جدید</h3><form method="post" action="/plan/save">{csrf}
<div class="grid2">
<div><label>شناسه (انگلیسی)</label><input name="id" required pattern="[A-Za-z0-9_-]{{1,40}}" dir="ltr"></div>
<div><label>عنوان</label><input name="title" required maxlength="80"></div>
<div><label>حجم (گیگ)</label><input name="gb" type="number" step="any" required></div>
<div><label>مدت (روز)</label><input name="days" type="number" required></div>
<div><label>قیمت (تومان)</label><input name="price" type="number" required></div>
<div><label>دسته</label><input name="category" value="عمومی" maxlength="40"></div>
<div><label>پنل</label>{panel_select(0)}</div>
<div><label>اینباند خاص (خالی = اینباند پنل)</label><input name="inbound_id" type="number"></div>
</div><p><button class="green">افزودن پلن</button></p></form></div>"""

def panels_page(conn, session):
    panels = bot.list_panels(conn)
    default_id = bot.default_panel_id(conn)
    csrf = csrf_input(session)
    rows = ""
    for p in panels:
        active_services, delivered = bot.panel_stats(conn, p["id"])
        is_default = p["id"] == default_id
        rows += f"""<tr><td>#{p['id']}{' ⭐' if is_default else ''}</td><td>{esc(p['name'])}</td>
<td dir="ltr">{esc(p['url'])}</td><td dir="ltr">{esc(p['username'])}</td>
<td>{esc(p['inbound_id'] or '—')}{(' +' + esc(p['extra_inbounds'])) if p['extra_inbounds'] else ''}</td>
<td>{active_services} فعال / {delivered} تحویل</td>
<td>{'✅ فعال' if p['active'] else '⏸ غیرفعال'}{' ⭐ پیش‌فرض' if is_default else ''}</td>
<td><form method="post" action="/panel/test" class="inline">{csrf}
<input type="hidden" name="id" value="{p['id']}">
<button class="green">🧪 تست اتصال</button></form>
<form method="post" action="/panel/toggle" class="inline">{csrf}
<input type="hidden" name="id" value="{p['id']}">
<button class="gray">{'غیرفعال کن' if p['active'] else 'فعال کن'}</button></form>
<form method="post" action="/panel/default" class="inline">{csrf}
<input type="hidden" name="id" value="{p['id']}">
<button>پیش‌فرض کن</button></form>
<form method="post" action="/panel/delete" class="inline"
data-confirm="پنل حذف شود؟">{csrf}
<input type="hidden" name="id" value="{p['id']}">
<button class="red">حذف</button></form>
<details><summary>✏️ ویرایش پنل</summary>
<form method="post" action="/panel/edit">{csrf}
<input type="hidden" name="id" value="{p['id']}">
<label>نام</label><input name="name" value="{esc(p['name'])}" required maxlength="60">
<label>آدرس پنل</label><input name="url" value="{esc(p['url'])}" required dir="ltr">
<label>یوزرنیم</label><input name="username" value="{esc(p['username'])}" required dir="ltr">
<label>رمز عبور (خالی = بدون تغییر)</label>
<input name="password" type="password" dir="ltr" autocomplete="new-password">
<label>اینباند اصلی</label><input name="inbound_id" type="number" value="{esc(p['inbound_id'] or '')}" required>
<label>اینباندهای اضافی (با ویرگول)</label>
<input name="extra_inbounds" value="{esc(p['extra_inbounds'] or '')}" dir="ltr">
<label>دامنه کانفیگ</label><input name="config_host" value="{esc(p['config_host'] or '')}" dir="ltr">
<label>لینک پایه اشتراک</label><input name="sub_base" value="{esc(p['sub_base'] or '')}" dir="ltr">
<p><button>ذخیره ویرایش</button></p></form></details></td></tr>"""
    return f"""<p class="muted">رمز پنل‌ها در وب‌پنل نمایش داده نمی‌شود؛ در ویرایش، خالی‌گذاشتن رمز یعنی همان رمز قبلی می‌ماند.
پلن‌هایی که شماره پنلشان ۰ است روی پنل ⭐ پیش‌فرض (یا اولین پنل فعال) ساخته می‌شوند.</p>
<div class="panel"><table><tr><th>#</th><th>نام</th><th>آدرس</th><th>یوزرنیم</th>
<th>اینباند</th><th>سرویس‌ها</th><th>وضعیت</th><th>عملیات</th></tr>
{rows or '<tr><td colspan=8>پنلی ثبت نشده؛ از فرم پایین یا داخل ربات اضافه کنید</td></tr>'}</table></div>
<div class="panel"><h3>افزودن پنل سنایی</h3>
<form method="post" action="/panel/add">{csrf}<div class="grid2">
<div><label>نام</label><input name="name" required maxlength="60"></div>
<div><label>آدرس پنل</label><input name="url" required dir="ltr" placeholder="https://panel.example.com:2053/path"></div>
<div><label>یوزرنیم</label><input name="username" required dir="ltr"></div>
<div><label>رمز عبور</label><input name="password" type="password" required dir="ltr" autocomplete="new-password"></div>
<div><label>اینباند اصلی</label><input name="inbound_id" type="number" required></div>
<div><label>اینباندهای اضافی (با ویرگول)</label><input name="extra_inbounds" dir="ltr"></div>
<div><label>دامنه کانفیگ</label><input name="config_host" dir="ltr"></div>
<div><label>لینک پایه اشتراک</label><input name="sub_base" dir="ltr"></div>
</div><p><button class="green">افزودن پنل</button></p></form></div>"""

def codes_page(conn, session):
    csrf = csrf_input(session)
    discounts = conn.execute("SELECT * FROM discounts ORDER BY code").fetchall()
    gifts = conn.execute("SELECT * FROM gift_codes ORDER BY code").fetchall()

    def code_rows(rows, kind, value_label):
        out = ""
        for r in rows:
            raw_value = r["percent"] if kind == "discount" else r["amount"]
            value = esc(raw_value) if kind == "discount" else money(raw_value)
            out += f"""<tr><td dir="ltr">{esc(r['code'])}</td><td>{value} {value_label}</td>
<td>{esc(r['used'] or 0)}/{esc(r['max_uses'] or '∞')}</td><td>{'✅' if r['active'] else '⏸'}</td>
<td><form method="post" action="/code/toggle" class="inline">{csrf}
<input type="hidden" name="kind" value="{kind}">
<input type="hidden" name="code" value="{esc(r['code'])}">
<button class="gray">{'غیرفعال' if r['active'] else 'فعال'}</button></form>
<form method="post" action="/code/reset" class="inline"
data-confirm="شمارنده استفاده این کد صفر شود؟">{csrf}
<input type="hidden" name="kind" value="{kind}">
<input type="hidden" name="code" value="{esc(r['code'])}">
<button class="gray">ریست استفاده</button></form>
<form method="post" action="/code/delete" class="inline"
data-confirm="کد حذف شود؟">{csrf}
<input type="hidden" name="kind" value="{kind}">
<input type="hidden" name="code" value="{esc(r['code'])}">
<button class="red">حذف</button></form>
<details><summary>✏️ ویرایش</summary>
<form method="post" action="/code/edit">{csrf}
<input type="hidden" name="kind" value="{kind}">
<input type="hidden" name="code" value="{esc(r['code'])}">
<label>{'درصد' if kind == 'discount' else 'مبلغ تومان'}</label>
<input name="value" type="number" value="{esc(raw_value)}" required>
<label>حداکثر استفاده (۰ = نامحدود)</label>
<input name="max_uses" type="number" value="{esc(r['max_uses'] or 0)}">
<p><button>ذخیره</button></p></form></details></td></tr>"""
        return out or '<tr><td colspan=5>کدی نیست</td></tr>'

    return f"""<div class="grid2">
<div class="panel"><h3>کدهای تخفیف</h3><table>
<tr><th>کد</th><th>درصد</th><th>استفاده</th><th>وضعیت</th><th></th></tr>
{code_rows(discounts, 'discount', '٪')}</table>
<form method="post" action="/code/add">{csrf}
<input type="hidden" name="kind" value="discount">
<label>کد</label><input name="code" dir="ltr" maxlength="40">
<label>درصد تخفیف</label><input name="value" type="number" min="1" max="100" required>
<label>حداکثر استفاده (۰ = نامحدود)</label><input name="max_uses" type="number" value="0" min="0">
<p><button class="green">ساخت کد تخفیف</button></p></form></div>
<div class="panel"><h3>کدهای هدیه (شارژ کیف‌پول)</h3><table>
<tr><th>کد</th><th>مبلغ</th><th>استفاده</th><th>وضعیت</th><th></th></tr>
{code_rows(gifts, 'gift', 'تومان')}</table>
<form method="post" action="/code/add">{csrf}
<input type="hidden" name="kind" value="gift">
<label>کد</label><input name="code" dir="ltr" maxlength="40">
<label>مبلغ (تومان)</label><input name="value" type="number" min="1" required>
<label>حداکثر استفاده (۰ = نامحدود)</label><input name="max_uses" type="number" value="1" min="0">
<p><button class="green">ساخت کد هدیه</button></p></form></div></div>
<p class="muted">اگر کد را خالی بگذارید، خودکار ساخته می‌شود.</p>"""

def tickets_page(conn, session, query=None):
    query = query or {}
    csrf = csrf_input(session)
    status = (query.get("status") or [""])[0]
    if status not in ("open", "answered"):
        status = ""
    search = (query.get("q") or [""])[0].strip()[:100]
    where, args = [], []
    if status:
        where.append("t.status=?")
        args.append(status)
    if search:
        where.append("(t.text LIKE ? ESCAPE '\\' OR u.username LIKE ? ESCAPE '\\' "
                     "OR CAST(t.telegram_id AS TEXT) LIKE ? ESCAPE '\\')")
        args += [like_pattern(search)] * 3
    clause = ("WHERE " + " AND ".join(where) + " ") if where else ""
    total = conn.execute(
        f"SELECT COUNT(*) FROM tickets t LEFT JOIN users u "
        f"ON u.telegram_id=t.telegram_id {clause}", args).fetchone()[0]
    page_no, per_page, offset = page_params(query)
    rows_data = conn.execute(
        "SELECT t.*, u.username FROM tickets t LEFT JOIN users u "
        "ON u.telegram_id=t.telegram_id " + clause +
        "ORDER BY t.id DESC LIMIT ? OFFSET ?", [*args, per_page, offset]).fetchall()
    rows = ""
    for r in rows_data:
        close_label = "باز کردن" if r["status"] == "answered" else "بستن تیکت"
        rows += f"""<tr><td>#{r['id']}</td>
<td><a href="/customer?id={r['telegram_id']}">{esc(r['username'] or r['telegram_id'])}</a></td>
<td>{esc(r['text'])}</td><td>{esc(STATUS_FA.get(r['status'], r['status']))}</td>
<td>{fa_date(r['created_at'])}</td>
<td><form method="post" action="/ticket/reply">{csrf}
<input type="hidden" name="id" value="{r['id']}">
<input name="text" placeholder="پاسخ…" required maxlength="1000">
<button>ارسال پاسخ</button></form>
<form method="post" action="/ticket/toggle" class="inline">{csrf}
<input type="hidden" name="id" value="{r['id']}">
<button class="gray">{close_label}</button></form>
<form method="post" action="/ticket/delete" class="inline"
data-confirm="تیکت حذف شود؟">{csrf}
<input type="hidden" name="id" value="{r['id']}">
<button class="red">حذف</button></form></td></tr>"""
    options = "".join(
        f'<option value="{key}"{" selected" if key == status else ""}>{label}</option>'
        for key, label in [("", "همه"), ("open", "باز"), ("answered", "پاسخ‌داده‌شده")])
    return (f'<form method="get"><input name="q" value="{esc(search)}" '
            f'placeholder="جستجو در متن/مشتری…" style="max-width:300px"> '
            f'<select name="status" style="max-width:190px">{options}</select> '
            f'<button>فیلتر</button></form>'
            f'<div class="panel"><table><tr><th>#</th><th>مشتری</th><th>متن</th>'
            f"<th>وضعیت</th><th>تاریخ</th><th>پاسخ</th></tr>"
            f"{rows or '<tr><td colspan=6>تیکتی نیست</td></tr>'}</table>"
            f"{pager('/tickets', query, page_no, total, per_page)}</div>")

BROADCAST_AUDIENCES = {
    "all": ("همه مشتری‌ها (به‌جز بن‌شده‌ها)",
            "SELECT telegram_id FROM users WHERE COALESCE(banned,0)=0"),
    # Wallet charges are 'delivered' with NULL expiry; without the kind
    # filter every wallet top-up counted as an active service forever.
    "active": ("دارای سرویس فعال",
               "SELECT DISTINCT u.telegram_id FROM users u JOIN orders o "
               "ON o.telegram_id=u.telegram_id WHERE COALESCE(u.banned,0)=0 "
               "AND o.status='delivered' "
               "AND COALESCE(o.kind,'purchase') NOT IN ('wallet_charge','renewal') "
               "AND (o.expires_at IS NULL OR o.expires_at>?)"),
    "reseller": ("فقط نماینده‌ها",
                 "SELECT telegram_id FROM users WHERE COALESCE(banned,0)=0 "
                 "AND COALESCE(is_reseller,0)=1"),
    "no_service": ("بدون سرویس فعال",
                   "SELECT telegram_id FROM users u WHERE COALESCE(banned,0)=0 "
                   "AND NOT EXISTS(SELECT 1 FROM orders o "
                   "WHERE o.telegram_id=u.telegram_id AND o.status='delivered' "
                   "AND COALESCE(o.kind,'purchase') "
                   "NOT IN ('wallet_charge','renewal') "
                   "AND (o.expires_at IS NULL OR o.expires_at>?))"),
}


def broadcast_ids(conn, audience):
    label_sql = BROADCAST_AUDIENCES.get(audience)
    if not label_sql:
        raise ValueError("گیرنده‌های پیام همگانی معتبر نیست.")
    sql = label_sql[1]
    args = (int(time.time()),) if "?" in sql else ()
    return [r[0] for r in conn.execute(sql, args)]


def broadcast_count(conn, audience):
    label_sql = BROADCAST_AUDIENCES.get(audience)
    if not label_sql:
        raise ValueError("گیرنده‌های پیام همگانی معتبر نیست.")
    sql = label_sql[1]
    args = (int(time.time()),) if "?" in sql else ()
    return conn.execute(f"SELECT COUNT(*) FROM ({sql})", args).fetchone()[0]


def broadcast_page(conn, session):
    csrf = csrf_input(session)
    with LOCK:
        state = dict(BROADCAST)
    status = ""
    if state["running"]:
        status = (f'<div class="flash">در حال ارسال به «{esc(state["audience"])}»… '
                  f'{state["sent"]} موفق از {state["total"]} '
                  f'(ناموفق: {state["failed"]}) — شروع: {fa_date(state["started_at"])}</div>'
                  f'<form method="post" action="/broadcast/cancel">{csrf}'
                  f'<button class="red">⏹ توقف ارسال</button></form>')
    elif state["total"]:
        status = (f'<div class="flash">آخرین ارسال به «{esc(state["audience"])}»: '
                  f'{state["sent"]} موفق، {state["failed"]} ناموفق از {state["total"]}'
                  f'{" (متوقف شد)" if state["cancel"] else ""} — '
                  f'پایان: {fa_date(state["finished_at"])}</div>')
    options = ""
    for key, (label, _sql) in BROADCAST_AUDIENCES.items():
        count = broadcast_count(conn, key)
        options += f'<option value="{key}">{label} ({count} نفر)</option>'
    return f"""{status}<div class="panel">
<form method="post" action="/broadcast/send"
data-confirm="پیام برای گیرنده‌های انتخاب‌شده فرستاده شود؟">{csrf}
<label>گیرنده‌ها</label><select name="audience">{options}</select>
<label>متن پیام</label><textarea name="text" rows="6" maxlength="3500" required></textarea>
<p><button class="green">📣 ارسال همگانی</button></p></form>
<p class="muted">ارسال با فاصله انجام می‌شود تا به محدودیت تلگرام نخورد؛ پیشرفت همین‌جا دیده می‌شود و قابل توقف است.</p></div>"""

SETTING_FIELDS = [
    ("shop_name", "اسم فروشگاه"), ("card_number", "شماره کارت (۱۶ رقم)"),
    ("card_holder", "اسم صاحب کارت"), ("channel_username", "کانال (بدون @)"),
    ("support_username", "پشتیبانی (بدون @)"), ("bot_username", "یوزرنیم ربات (بدون @)"),
    ("trial_gb", "حجم تست (گیگ)"), ("trial_days", "مدت تست (روز)"),
    ("price_per_gb", "قیمت هر گیگ سفارشی (تومان)"),
    ("stars_rate", "نرخ هر استارز (تومان)"),
    ("referral_percent", "درصد دعوت"), ("reseller_percent", "درصد نمایندگی"),
    ("min_charge", "حداقل شارژ کیف‌پول (تومان)"),
    ("crypto_network", "شبکه/توضیح ارز دیجیتال"),
    ("zarinpal_merchant_id", "مرچنت آی‌دی زرین‌پال"),
    ("public_base_url", "آدرس عمومی پنل/مینی‌اپ (HTTPS)"),
]
SETTING_TEXTAREAS = [("welcome_text", "متن خوش‌آمد"), ("rules_text", "متن قوانین")]
SETTING_TOGGLES = [
    ("maintenance", "حالت تعمیرات"),
    ("trial_enabled", "اکانت تست"), ("wallet_enabled", "کیف‌پول"),
    ("referral_enabled", "دعوت از دوستان"), ("support_enabled", "پشتیبانی"),
    ("zarinpal_enabled", "پرداخت آنلاین زرین‌پال"),
    ("miniapp_enabled", "مینی‌اپ فروشگاهی"),
    ("renewal_reminders_enabled", "یادآوری تمدید سرویس"),
]
SETTING_LTR_FIELDS = {"zarinpal_merchant_id", "public_base_url", "bot_username",
                      "channel_username", "support_username", "card_number"}


def setting_toggle_on(conn, key):
    """Match bot semantics exactly, including env/DB defaults.

    maintenance is on only for "1"; every other toggle uses
    bot.setting_on (anything but "0"), and get_setting already applies
    SETTING_DEFAULTS when no row is saved. The old page showed default-on
    features unchecked, so saving settings silently turned them off.
    """
    if key == "maintenance":
        return bot.get_setting(conn, key) == "1"
    return bot.setting_on(conn, key)


def crypto_setting_key(coin_key):
    return f"crypto_{coin_key}"


def settings_page(conn, session):
    csrf = csrf_input(session)
    fields = ""
    for key, label in SETTING_FIELDS:
        direction = ' dir="ltr"' if key in SETTING_LTR_FIELDS else ""
        placeholder = (' placeholder="https://example.com"' if key == "public_base_url"
                       else "")
        fields += (f'<div><label>{label}</label>'
                   f'<input name="{key}" value="{esc(bot.get_setting(conn, key))}"'
                   f'{direction}{placeholder}></div>')
    for key, label in SETTING_TEXTAREAS:
        fields += (f'<div><label>{label}</label>'
                   f'<textarea name="{key}" rows="3" maxlength="2000">'
                   f'{esc(bot.get_setting(conn, key))}</textarea></div>')
    language = bot.get_setting(conn, "default_language") or "fa"
    fields += ('<div><label>زبان پیش‌فرض</label>'
               '<select name="default_language">'
               f'<option value="fa"{" selected" if language == "fa" else ""}>فارسی</option>'
               f'<option value="en"{" selected" if language == "en" else ""}>English</option>'
               '</select></div>')
    crypto_fields = ""
    for coin_key, label in bot.CRYPTOS:
        # bot.crypto_addr falls back to legacy crypto_wallet for USDT-TRC20.
        value = bot.crypto_addr(conn, coin_key)
        crypto_fields += (
            f'<div><label>{esc(label)}</label>'
            f'<input name="{crypto_setting_key(coin_key)}" value="{esc(value)}" '
            f'dir="ltr" maxlength="200" placeholder="آدرس کیف‌پول (خالی = غیرفعال)"></div>')
    toggles = ""
    for key, label in SETTING_TOGGLES:
        checked = " checked" if setting_toggle_on(conn, key) else ""
        toggles += (f'<label style="color:#e8ecf8"><input type="checkbox" name="{key}" '
                    f'value="1" style="width:auto"{checked}> {label}</label>')
    try:
        stars_rate = float(bot.get_setting(conn, "stars_rate") or 0)
    except ValueError:
        stars_rate = 0
    stars_example = (f"مثلاً ۹۹٬۰۰۰ تومان ≈ {math.ceil(99000 / stars_rate)} استارز"
                     if stars_rate > 0 else "نرخ استارز معتبر نیست؛ پرداخت استارز کار نمی‌کند")
    base = bot.public_base_url(conn)
    zarinpal_status = ("✅ آماده" if bot.zarinpal_configured(conn) else
                       "❌ ناقص (مرچنت + آدرس عمومی HTTPS + روشن‌بودن زرین‌پال لازم است)")
    miniapp_status = ("✅ آماده" if bot.miniapp_url(conn) else
                      "❌ ناقص (مینی‌اپ روشن + آدرس عمومی HTTPS لازم است)")
    group = bot.get_setting(conn, "report_chat_id")
    topic_rows = "".join(
        f"<tr><td>{esc(title)}</td><td>"
        f"{'✅' if bot.get_setting(conn, f'report_topic_{key}') else '❌ ساخته نشده'}</td></tr>"
        for key, title in bot.REPORT_TOPICS.items())
    ready = sum(1 for key in bot.REPORT_TOPICS
                if bot.get_setting(conn, f"report_topic_{key}"))
    group_status = (f"✅ متصل ({ready}/{len(bot.REPORT_TOPICS)} تاپیک آماده)"
                    if group else "❌ متصل نیست")
    group_actions = ""
    if group:
        group_actions = f"""
<form method="post" action="/settings/report-test" class="inline">{csrf}
<button>🧪 ارسال گزارش تستی</button></form>
<form method="post" action="/settings/report-disconnect" class="inline"
data-confirm="اتصال گروه گزارش قطع شود؟">{csrf}
<button class="red">🔌 قطع اتصال گروه</button></form>"""
    return f"""<div class="panel"><form method="post" action="/settings/save">
{csrf}<input type="hidden" name="_toggles" value="1"><div class="grid2">{fields}</div>
<h3>₿ آدرس‌های ارز دیجیتال</h3>
<p class="muted">برای هر ارز جداگانه؛ خالی = آن ارز در پرداخت نمایش داده نمی‌شود.</p>
<div class="grid2">{crypto_fields}</div>
<h3>امکانات</h3>{toggles}
<p class="muted">⭐ {esc(stars_example)}</p>
<p><button class="green">ذخیره تنظیمات</button></p></form>
</div>
<div class="panel"><h3>🌐 مینی‌اپ و زرین‌پال</h3>
<p>مینی‌اپ: <b>{miniapp_status}</b>
{f' — <code>{esc(base)}/app</code>' if base else ''}<br>
زرین‌پال: <b>{zarinpal_status}</b>
{f' — کال‌بک: <code>{esc(base)}/zarinpal/callback</code>' if base else ''}</p></div>
<div class="panel"><h3>👥 گروه گزارش و تاپیک‌ها</h3>
<p>وضعیت: <b>{group_status}</b></p>{group_actions}
<p class="muted">ربات را به یک گروه اضافه کنید، «موضوع‌ها» (Topics) را در تنظیمات گروه روشن کنید، ربات را ادمین گروه با دسترسی مدیریت موضوع‌ها کنید، بعد داخل همان گروه دستور <code>/setreport</code> را بفرستید. ربات خودش ۱۱ تاپیک جدا می‌سازد و هر گزارش (فروش، پرداخت، پشتیبانی و…) به تاپیک خودش می‌رود. اگر تاپیکی پاک شد، دوباره <code>/setreport</code> بزنید.</p>
<table><tr><th>تاپیک</th><th>وضعیت</th></tr>{topic_rows}</table></div>"""

def system_page(conn, session):
    csrf = csrf_input(session)
    db_path = Path(bot.DB_PATH)
    try:
        size = db_path.stat().st_size
    except OSError:
        size = 0
    try:
        free = shutil.disk_usage(db_path.parent).free
    except OSError:
        free = 0
    try:
        integrity = conn.execute("PRAGMA quick_check(1)").fetchone()[0]
    except Exception as exc:
        integrity = f"خطا: {exc}"
    journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
    counts = {}
    for table in ("users", "orders", "plans", "panels", "tickets"):
        try:
            counts[table] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        except Exception:
            counts[table] = "؟"
    panels = bot.list_panels(conn)
    panel_rows = ""
    for p in panels:
        down = bot.get_state(conn, f"panel_down_{p['id']}", "0") == "1"
        panel_rows += (
            f"<tr><td>#{p['id']} {esc(p['name'])}</td>"
            f"<td>{'✅ فعال' if p['active'] else '⏸ غیرفعال'}</td>"
            f"<td>{'🚨 آخرین بررسی: قطع' if down else '✅ قطعی ثبت نشده'}</td>"
            f'<td><form method="post" action="/panel/test" class="inline">{csrf}'
            f'<input type="hidden" name="id" value="{p["id"]}">'
            f'<button>🧪 تست اتصال</button></form></td></tr>')
    if not panels:
        configured = bot.Panel(conn).configured
        down = bot.get_state(conn, "panel_down", "0") == "1"
        panel_rows = (f"<tr><td>پنل تکی (تنظیمات قدیمی)</td>"
                      f"<td>{'✅ کامل' if configured else '❌ ناقص'}</td>"
                      f"<td>{'🚨 آخرین بررسی: قطع' if down else '✅ قطعی ثبت نشده'}</td>"
                      f"<td></td></tr>")
    with LOCK:
        sessions = len(SESSIONS)
        broadcast = dict(BROADCAST)
        logs = list(LOG_RING)[-100:]
    log_lines = "\n".join(
        f"{fa_date(ts)} [{level}] {text}" for ts, level, text in reversed(logs))
    checks = [
        ("دیتابیس", f"{integrity} | {size / 1024:.0f} KB | journal={journal}"),
        ("مسیر دیتابیس", str(db_path)),
        ("فضای آزاد دیسک", f"{free / 1024 ** 3:.1f} GB"),
        ("رکوردها", " | ".join(f"{k}: {v}" for k, v in counts.items())),
        ("تعمیرات",
         "روشن ⚠️" if bot.get_setting(conn, 'maintenance') == '1' else "خاموش"),
        ("مینی‌اپ / زرین‌پال",
         f"{'✅' if bot.miniapp_url(conn) else '❌ ناقص'} / "
         f"{'✅' if bot.zarinpal_configured(conn) else '❌ ناقص'}"),
        ("گروه گزارش", "✅ متصل" if bot.get_setting(conn, "report_chat_id") else "❌ متصل نیست"),
        ("آخرین بکاپ شبانه", bot.get_state(conn, "last_backup", "") or "—"),
        ("نشست‌های فعال وب‌پنل", str(sessions)),
        ("پیام همگانی", "در حال ارسال…" if broadcast["running"] else "—"),
        ("بالا بودن وب‌پنل از", fa_date(STARTED_AT)),
    ]
    check_rows = "".join(f"<tr><td>{label}</td><td>{esc(value)}</td></tr>"
                         for label, value in checks)
    return f"""<div class="panel"><h3>🩺 سلامت</h3>
<table>{check_rows}</table>
<h3>پنل‌های سنایی</h3><table><tr><th>پنل</th><th>وضعیت</th><th>آخرین بررسی ربات</th><th></th></tr>
{panel_rows}</table>
<p class="muted">تست اتصال واقعی به پنل وصل می‌شود و ممکن است چند ثانیه طول بکشد.</p></div>
<div class="panel"><h3>💾 بکاپ دیتابیس</h3>
<p class="muted">فایل بکاپ شامل مشتری‌ها، سفارش‌ها، تنظیمات و <b>رمز پنل‌های سنایی</b> است؛
جای امن نگهش دارید. کوکی نشست پنل‌ها از بکاپ حذف می‌شود. توکن ربات و رمز وب‌پنل داخل دیتابیس نیستند.</p>
<form method="post" action="/system/backup">{csrf}
<button class="green">⬇️ دانلود بکاپ</button></form></div>
<div class="panel"><h3>♻️ بازگردانی بکاپ</h3>
<div class="warn">⚠️ بازگردانی، داده‌های فعلی فروشگاه را با بکاپ جایگزین می‌کند.
قبلش خودکار یک بکاپ از وضعیت فعلی کنار دیتابیس ذخیره می‌شود و نشست‌های دیگر وب‌پنل بسته می‌شوند.
فقط فایل <code>.db</code> بکاپ همین فروشگاه (حداکثر {MAX_RESTORE_BYTES // 1024 // 1024} مگابایت) پذیرفته می‌شود؛
فایل نامعتبر/دستکاری‌شده رد می‌شود و چیزی تغییر نمی‌کند.</div>
<form method="post" action="/system/restore" enctype="multipart/form-data"
data-confirm="داده‌های فعلی با این بکاپ جایگزین شود؟">{csrf}
<label>فایل بکاپ (.db)</label>
<input name="backup" type="file" accept=".db,.sqlite,.sqlite3" required>
<label>رمز وب‌پنل (برای تأیید)</label>
<input name="password" type="password" required autocomplete="current-password">
<p><button class="red">♻️ بازگردانی بکاپ</button></p></form></div>
<div class="panel"><h3>🧾 لاگ وب‌پنل</h3>
<p class="muted">رویدادهای همین اجرای وب‌پنل (ورود، عملیات، خطا)؛ با ری‌استارت پاک می‌شود و رمز/توکن در آن نوشته نمی‌شود.</p>
<pre>{esc(log_lines) or 'هنوز رویدادی ثبت نشده.'}</pre></div>"""

# ------------------------------------------------------- public mini app
HIDDEN_PLAN_CATEGORIES = ("دلخواه", "حجم اضافه")


def miniapp_enabled(conn):
    # Match bot.setting_on: no saved row = default on, explicit 0/"" = off.
    return bot.setting_on(conn, "miniapp_enabled")


def _valid_username(value):
    value = (value or "").strip().lstrip("@")
    return value if re.fullmatch(r"[A-Za-z0-9_]{5,64}", value or "") else ""


RESERVED_PLAN_IDS = ("trial", "manual", "wallet")


def public_plans_payload(conn):
    plans = []
    for plan in sorted(bot.get_plans(conn).values(),
                       key=lambda p: (p.get("price") or 0, str(p.get("id")))):
        if len(plans) >= 500:  # bound the public payload / render cost
            break
        plan_id = str(plan.get("id") or "")
        # Buying falls back to a t.me ?start=buy_<id> deep link whenever
        # sendData is unavailable (inline-button launch), and Telegram
        # start params only allow [A-Za-z0-9_-] (max 64 chars). A plan
        # whose id cannot survive that link would show but never sell.
        if plan_id in RESERVED_PLAN_IDS \
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", plan_id):
            continue
        category = str(plan.get("category") or "")
        if any(hidden in category for hidden in HIDDEN_PLAN_CATEGORIES):
            continue
        if not bot.plan_panel_available(conn, plan):
            continue  # pinned to a deleted/inactive panel: bot refuses it
        try:
            gb = float(plan.get("gb"))
            days = int(plan.get("days"))
            price = int(plan.get("price"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(gb) or gb <= 0 or days <= 0 or price < 0:
            continue
        plans.append({
            "id": plan_id,
            "title": str(plan.get("title") or plan_id)[:200],
            "gb": int(gb) if gb == int(gb) else gb, "days": days,
            "price": price, "category": category[:100],
        })
    return {
        "shop_name": str(bot.get_setting(conn, "shop_name") or "NexusShop")[:200],
        "maintenance": bot.get_setting(conn, "maintenance") == "1",
        "trial_enabled": bool(bot.setting_on(conn, "trial_enabled")),
        "wallet_enabled": bool(bot.setting_on(conn, "wallet_enabled")),
        "support_enabled": bool(bot.setting_on(conn, "support_enabled")),
        "bot_username": _valid_username(bot.get_setting(conn, "bot_username")),
        "channel_username": _valid_username(bot.get_setting(conn, "channel_username")),
        "support_username": _valid_username(bot.get_setting(conn, "support_username")),
        "plans": plans,
    }

def safe_json_for_html(value):
    """JSON that cannot break out of an inline <script> block."""
    return (json.dumps(value, ensure_ascii=False)
            .replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


APP_HTML = """<!DOCTYPE html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__SHOP_NAME__</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
*{box-sizing:border-box}body{margin:0;font-family:Tahoma,system-ui,sans-serif;
background:linear-gradient(160deg,#0b1020,#171233 60%,#0b1020);color:#eef1ff;
min-height:100vh;padding:20px 16px 32px}
.wrap{max-width:560px;margin:auto}h1{font-size:24px;text-align:center;margin:8px 0 4px}
.sub{text-align:center;color:#a5b4e8;font-size:13px;margin-bottom:18px}
.banner{background:#7f1d1d;border-radius:12px;padding:10px 14px;text-align:center;
font-size:13px;margin-bottom:14px}
.quick{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-bottom:20px}
.quick button,.buy{background:#1d2a52;color:#fff;border:1px solid #2c3c75;
border-radius:14px;padding:13px 10px;font-family:inherit;font-size:15px;cursor:pointer}
.quick button:active,.buy:active{filter:brightness(1.3)}
.card{background:rgba(20,29,61,.92);border:1px solid #2c3c75;border-radius:18px;
padding:18px;margin-bottom:14px;box-shadow:0 8px 24px rgba(0,0,0,.35)}
.card h2{font-size:18px;margin:0 0 8px}.meta{color:#a5b4e8;font-size:14px}
.price{font-size:20px;font-weight:bold;margin:12px 0}
.buy{width:100%;background:linear-gradient(90deg,#2563eb,#7c3aed);border:0;
font-weight:bold}
.empty{text-align:center;color:#a5b4e8;padding:28px 0}
</style></head><body><div class="wrap">
<h1 id="shop">__SHOP_NAME__</h1>
<div class="sub">خرید اشتراک، سریع و بدون دردسر 🚀</div>
<div class="banner" id="maintenance" hidden>🛠 فروشگاه موقتاً در حال تعمیرات است؛ کمی بعد دوباره سر بزنید.</div>
<div class="quick">
<button data-payload="trial" data-action="trial" id="btn-trial">🎁 اکانت تست</button>
<button data-payload="my" data-action="my">📦 سرویس‌های من</button>
<button data-payload="wallet" data-action="wallet" id="btn-wallet">👛 کیف پول</button>
<button data-payload="support" data-action="support" id="btn-support">🛎 پشتیبانی</button>
</div>
<div id="plans"><div class="empty">در حال بارگذاری پلن‌ها…</div></div>
<div class="sub" id="links" style="margin-top:18px"></div>
</div>
<script nonce="__NEXUSSHOP_CSP_NONCE__">
const CONFIG = __CONFIG_JSON__;
let botUsername = CONFIG.bot_username || "";
const tg = (window.Telegram && window.Telegram.WebApp) || null;
if (tg) { try { tg.ready(); tg.expand(); } catch (e) {} }
function go(payload, data) {
  // sendData only works when the Mini App was opened from a reply-keyboard
  // button. Inline web_app launches carry a query_id and cannot sendData,
  // and outside Telegram initData is empty; in both cases fall back to a
  // deep link carrying the same payload as ?start=...
  const canSendData = tg && tg.initData && typeof tg.sendData === "function" &&
    !(tg.initDataUnsafe && tg.initDataUnsafe.query_id);
  if (canSendData) {
    try { tg.sendData(JSON.stringify(data)); tg.close(); return; } catch (e) {}
  }
  if (botUsername) {
    location.href = "https://t.me/" + encodeURIComponent(botUsername) +
      "?start=" + encodeURIComponent(payload);
    return;
  }
  // No sendData and no bot username configured: say so instead of
  // leaving a dead button.
  const msg = "یوزرنیم ربات در تنظیمات فروشگاه ثبت نشده؛ این دکمه فعلاً کار نمی‌کند.";
  if (tg && tg.showAlert) { try { tg.showAlert(msg); return; } catch (e) {} }
  alert(msg);
}
document.querySelectorAll(".quick button").forEach(function (btn) {
  btn.addEventListener("click", function () {
    go(btn.dataset.payload, {action: btn.dataset.action});
  });
});
function fmt(n) { return Number(n || 0).toLocaleString("fa-IR"); }
function render(data) {
  botUsername = data.bot_username || botUsername;
  document.getElementById("shop").textContent = data.shop_name || CONFIG.shop_name;
  document.title = data.shop_name || CONFIG.shop_name;
  document.getElementById("maintenance").hidden = !data.maintenance;
  document.getElementById("btn-trial").hidden = data.trial_enabled === false;
  document.getElementById("btn-wallet").hidden = data.wallet_enabled === false;
  document.getElementById("btn-support").hidden = data.support_enabled === false;
  const links = document.getElementById("links"); links.textContent = "";
  [["channel_username", "📣 کانال"], ["support_username", "🛎 پشتیبانی"]].forEach(function (pair) {
    if (!data[pair[0]]) return;
    const a = document.createElement("a");
    a.href = "https://t.me/" + encodeURIComponent(data[pair[0]]);
    a.textContent = pair[1] + " @" + data[pair[0]];
    a.style.cssText = "color:#7dd3fc;margin:0 8px"; links.appendChild(a);
  });
  const box = document.getElementById("plans");
  box.textContent = "";
  if (data.maintenance) {
    const empty = document.createElement("div");
    empty.className = "empty"; empty.textContent = "فروش موقتاً متوقف است.";
    box.appendChild(empty); return;
  }
  if (!data.plans || !data.plans.length) {
    const empty = document.createElement("div");
    empty.className = "empty"; empty.textContent = "فعلاً پلنی برای فروش نیست.";
    box.appendChild(empty); return;
  }
  data.plans.forEach(function (plan) {
    const card = document.createElement("div"); card.className = "card";
    const title = document.createElement("h2"); title.textContent = plan.title;
    const meta = document.createElement("div"); meta.className = "meta";
    meta.textContent = fmt(plan.gb) + " گیگابایت • " + fmt(plan.days) + " روز" +
      (plan.category ? " • " + plan.category : "");
    const price = document.createElement("div"); price.className = "price";
    price.textContent = fmt(plan.price) + " تومان";
    const buy = document.createElement("button"); buy.className = "buy";
    buy.textContent = "🛒 خرید این پلن";
    buy.addEventListener("click", function () {
      go("buy_" + plan.id, {action: "buy", plan_id: plan.id});
    });
    card.append(title, meta, price, buy); box.appendChild(card);
  });
}
fetch("/app/api/plans").then(function (r) {
  if (!r.ok) throw new Error(r.status);
  return r.json();
}).then(render).catch(function () {
  document.getElementById("plans").innerHTML =
    '<div class="empty">بارگذاری پلن‌ها نشد؛ دوباره تلاش کنید.</div>';
});
</script></body></html>"""


def app_page(conn):
    payload = public_plans_payload(conn)
    config = {"shop_name": payload["shop_name"],
              "bot_username": payload["bot_username"]}
    values = {"__SHOP_NAME__": esc(payload["shop_name"]),
              "__CONFIG_JSON__": safe_json_for_html(config)}
    # Single pass: a shop name containing a placeholder literal must not
    # be re-substituted (it could corrupt the inline CONFIG script).
    return re.sub(r"__SHOP_NAME__|__CONFIG_JSON__",
                  lambda match: values[match.group(0)], APP_HTML)


def simple_page(title, body):
    return f"""<!DOCTYPE html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{esc(title)}</title><style>{CSS}</style></head><body>
<div class="login"><div class="panel" style="text-align:center">
<h2>{esc(title)}</h2>{body}</div></div></body></html>"""


def bot_link_html(conn):
    username = _valid_username(bot.get_setting(conn, "bot_username"))
    if username:
        return (f'<p><a class="btn" href="https://t.me/{esc(username)}">'
                f'بازگشت به ربات 🤖</a></p>')
    return ""


# ------------------------------------------------------------- zarinpal
def ensure_payment_columns(conn):
    """webpanel may run before the bot's own migration adds these columns."""
    cols = [r[1] for r in conn.execute("PRAGMA table_info(orders)")]
    for column in ("payment_authority", "payment_ref"):
        if column not in cols:
            conn.execute(f"ALTER TABLE orders ADD COLUMN {column} TEXT")
    conn.commit()


def zarinpal_verify(merchant_id, amount, authority):
    """Verify a payment with Zarinpal; returns the parsed JSON dict.

    Monkeypatched in tests. Amount always comes from the stored order,
    never from the callback query string.
    """
    payload = json.dumps({"merchant_id": merchant_id, "amount": int(amount),
                          "authority": authority}).encode("utf-8")
    request = urllib.request.Request(
        "https://payment.zarinpal.com/pg/v4/payment/verify.json",
        data=payload, method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read(65_536).decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read(65_536).decode("utf-8", "replace"))
        except Exception:
            return {"data": {"code": 0}}
    except Exception:
        return {"data": {"code": 0}}


# Statuses a paid order may be in when the callback arrives. Anything else
# (cancelled/rejected/deleted/expired/delivering) is never delivered here.
ZARINPAL_PAYABLE_STATUSES = ("checkout", "awaiting_receipt",
                             "pending_approval", "approved")


def zarinpal_callback(conn, query):
    """Returns (http_status, html). Caller serializes with ZARINPAL_LOCK."""
    ensure_payment_columns(conn)
    authority = (query.get("Authority") or [""])[0].strip()
    status_param = (query.get("Status") or [""])[0].strip()
    failure = lambda text: simple_page(  # noqa: E731
        "پرداخت انجام نشد ❌", f"<p>{esc(text)}</p>{bot_link_html(conn)}")
    if not authority or len(authority) > 128:
        return 404, failure("اطلاعات پرداخت پیدا نشد.")
    order = conn.execute(
        "SELECT * FROM orders WHERE payment_authority=? ORDER BY id DESC",
        (authority,)).fetchone()
    if not order:
        return 404, failure("این پرداخت پیدا نشد؛ اگر مبلغی از حسابتان کم شده، "
                            "به پشتیبانی پیام بدهید.")
    if order["status"] == "delivered":
        # Idempotent replay: already delivered, never re-verify/re-deliver.
        ref = order["payment_ref"] or ""
        ref_html = (f'<p>کد پیگیری: <b dir="ltr">{esc(ref)}</b></p>' if ref else "")
        return 200, simple_page(
            "پرداخت موفق ✅",
            f"<p>سفارش #{order['id']} قبلاً تحویل شده است.</p>{ref_html}"
            f"{bot_link_html(conn)}")
    if status_param != "OK":
        return 200, failure("پرداخت لغو شد یا ناموفق بود؛ مبلغی از سفارش شما "
                            "ثبت نشد. می‌توانید دوباره از داخل ربات تلاش کنید.")
    if order["status"] not in ZARINPAL_PAYABLE_STATUSES:
        return 200, failure("این سفارش دیگر قابل تحویل نیست؛ برای پیگیری با "
                            "پشتیبانی در تماس باشید.")
    merchant_id = (bot.get_setting(conn, "zarinpal_merchant_id") or "").strip()
    if not merchant_id:
        return 200, failure("درگاه پرداخت تنظیم نشده است؛ با پشتیبانی در تماس باشید.")
    try:
        amount = int(order["amount"])
    except (TypeError, ValueError):
        amount = 0
    if amount <= 0:
        log_event("error", f"zarinpal order #{order['id']} has non-positive amount")
        return 200, failure("مبلغ این سفارش معتبر نیست؛ با پشتیبانی در تماس باشید.")
    result = zarinpal_verify(merchant_id, amount, authority)
    data = result.get("data") if isinstance(result, dict) else None
    if not isinstance(data, dict):
        data = {}
    try:
        code = int(data.get("code") or 0)
    except (TypeError, ValueError):
        code = 0
    if code not in (100, 101):
        return 200, failure("تأیید پرداخت از طرف درگاه انجام نشد؛ اگر مبلغی کم "
                            "شده، معمولاً ظرف ۷۲ ساعت برمی‌گردد.")
    ref_id = str(data.get("ref_id") or "")[:64]
    # Store the reference and move checkout/awaiting orders into the state
    # approve_order accepts, before delivering.
    conn.execute(
        "UPDATE orders SET payment_ref=?, "
        "status=CASE WHEN status IN ('checkout','awaiting_receipt') "
        "THEN 'pending_approval' ELSE status END, updated_at=? WHERE id=?",
        (ref_id, int(time.time()), order["id"]))
    conn.commit()
    try:
        approve_order(conn, order["id"])
    except Exception as exc:
        log_event("error", f"zarinpal paid order #{order['id']} delivery failed: {exc}")
        # Money is verified; keep the order approvable for the admin instead
        # of telling the customer to pay again.
        return 200, simple_page(
            "پرداخت موفق ✅",
            f"<p>پرداخت سفارش #{order['id']} تأیید شد و تحویل آن در حال انجام "
            f"است؛ اگر تا چند دقیقه چیزی در ربات نیامد، به پشتیبانی پیام بدهید.</p>"
            f'<p>کد پیگیری: <b dir="ltr">{esc(ref_id)}</b></p>{bot_link_html(conn)}')
    return 200, simple_page(
        "پرداخت موفق ✅",
        f"<p>سفارش #{order['id']} تحویل شد؛ جزئیات را در ربات ببینید 🎉</p>"
        f'<p>کد پیگیری: <b dir="ltr">{esc(ref_id)}</b></p>{bot_link_html(conn)}')


# ------------------------------------------------------------------- actions
def approve_order(conn, order_id):
    order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order or order["status"] not in ("pending_approval", "approved"):
        raise ValueError("این سفارش قبلاً بررسی شده است.")
    # Corrupt/restored rows must not mint a service for nobody or at a
    # negative price; a 0 amount is a legitimate free plan.
    try:
        amount = int(order["amount"])
        telegram_id = int(order["telegram_id"])
    except (TypeError, ValueError):
        raise ValueError("اطلاعات این سفارش معتبر نیست.")
    if amount < 0 or telegram_id <= 0:
        raise ValueError("اطلاعات این سفارش معتبر نیست.")
    now = int(time.time())
    if order["kind"] == "wallet_charge":
        if not order["amount"] or int(order["amount"]) <= 0:
            raise ValueError("مبلغ شارژ معتبر نیست.")
        if not conn.execute("SELECT 1 FROM users WHERE telegram_id=?",
                            (order["telegram_id"],)).fetchone():
            raise ValueError("مشتری این سفارش پیدا نشد.")
        cur = conn.execute(
            "UPDATE orders SET status='delivered', updated_at=? WHERE id=? "
            "AND status IN ('pending_approval','approved')", (now, order_id))
        if not cur.rowcount:
            conn.rollback()
            raise ValueError("این سفارش قبلاً بررسی شده است.")
        conn.execute("UPDATE users SET balance=COALESCE(balance,0)+? WHERE telegram_id=?",
                     (order["amount"], order["telegram_id"]))
        conn.commit()
        try:
            bot.send(order["telegram_id"],
                     f"✅ کیف پول شما {order['amount'] or 0:,} تومان شارژ شد.")
        except Exception:
            pass
        return "شارژ کیف‌پول تأیید شد ✅"
    plan = bot.get_plans(conn).get(order["plan_id"])
    if not plan:
        raise ValueError("پلن این سفارش پیدا نشد؛ اول پلن را دوباره بسازید یا سفارش را رد کنید.")
    try:
        plan_gb, plan_days = float(plan["gb"]), int(plan["days"])
    except (TypeError, ValueError):
        plan_gb, plan_days = 0, -1
    # days=0 is a legitimate volume top-up (renewal); gb must be positive.
    if not math.isfinite(plan_gb) or plan_gb <= 0 or plan_days < 0:
        raise ValueError("حجم/مدت پلن این سفارش معتبر نیست؛ اول پلن را اصلاح کنید.")
    stock = conn.execute("SELECT COUNT(*) FROM manual_stock WHERE plan_id=? AND used=0",
                         (order["plan_id"],)).fetchone()[0]
    if stock < (order["quantity"] or 1) \
            and order["kind"] != "renewal" \
            and not bot.get_panel_for_plan(conn, plan).configured:
        raise ValueError("پنل سنایی این پلن کامل تنظیم نشده؛ سفارش تأیید نشد.")
    bot.deliver(conn, order, plan)
    return "سفارش تأیید و تحویل شد ✅"


def _service_order(conn, order_id):
    order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order or order["status"] != "delivered" \
            or (row_get(order, "kind") or "purchase") in ("wallet_charge", "renewal"):
        raise ValueError("این سرویس فعال پیدا نشد.")
    return order


def _panel_for_service(conn, order):
    """Panel object if this service has a panel client, else None.

    Raises when a client exists but its panel is gone/unconfigured, so the
    DB is never marked changed while the real client is untouched.
    """
    if not row_get(order, "client_email"):
        return None
    panel = bot.get_panel_for_order(conn, order)
    if not panel.configured:
        raise ValueError("پنل این سرویس پیدا/تنظیم نشده؛ اول پنل را در «🖥 پنل‌ها» درست کنید.")
    return panel


def suspend_service(conn, order_id):
    order = _service_order(conn, order_id)
    suspended = bool(row_get(order, "suspended"))
    panel = _panel_for_service(conn, order)
    if panel is not None:
        panel.set_enabled(order["client_email"], suspended)  # toggle
    # No updated_at bump: sales stats read it as the delivery date.
    # The predicate normalizes legacy values (suspended=2 counts as on);
    # matching only 0/1 would flip the panel then fail the DB update.
    cur = conn.execute(
        "UPDATE orders SET suspended=? WHERE id=? "
        "AND (COALESCE(suspended,0)!=0)=?",
        (0 if suspended else 1, order_id, 1 if suspended else 0))
    if not cur.rowcount:
        conn.rollback()
        raise ValueError("وضعیت سرویس هم‌زمان تغییر کرده؛ صفحه را تازه کنید.")
    conn.commit()
    return "سرویس فعال شد ▶️" if suspended else "سرویس تعلیق شد ⏸"


def delete_service(conn, order_id):
    order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not order or order["status"] == "deleted":
        raise ValueError("این سفارش پیدا نشد.")
    if order["status"] == "delivering":
        # The bot is mid-delivery; deleting now would be overwritten by
        # its final status update and orphan the panel client.
        raise ValueError("این سفارش در حال تحویل است؛ چند لحظه بعد دوباره تلاش کنید.")
    if row_get(order, "client_email") and order["status"] == "delivered":
        panel = _panel_for_service(conn, order)
        if panel is not None and not panel.delete_client(order["client_email"]):
            raise ValueError("پنل حذف سرویس را تأیید نکرد؛ سفارش حذف نشد.")
    cur = conn.execute(
        "UPDATE orders SET status='deleted', suspended=0 "
        "WHERE id=? AND status NOT IN ('deleted','delivering')", (order_id,))
    if not cur.rowcount:
        conn.rollback()
        raise ValueError("این سفارش قبلاً حذف شده است.")
    conn.commit()
    return "سرویس/سفارش حذف شد 🗑"


def adjust_service(conn, order_id, gb_delta, days_delta):
    if gb_delta == 0 and days_delta == 0:
        raise ValueError("حجم یا روز را وارد کنید (مثلاً 10 یا -5).")
    if not math.isfinite(gb_delta) or abs(gb_delta) > 100_000 \
            or abs(days_delta) > 36_500:
        raise ValueError("مقدار تغییر حجم/روز خارج از محدوده است.")
    order = _service_order(conn, order_id)
    panel = _panel_for_service(conn, order)
    if gb_delta and panel is None:
        raise ValueError("تغییر حجم فقط برای سرویسی ممکن است که روی پنل ساخته شده "
                         "(این سرویس دستی است)؛ تغییر روز ممکن است.")
    now = int(time.time())
    expires = row_get(order, "expires_at")
    if days_delta == 0:
        # Volume-only adjust must keep an unlimited (NULL) expiry unlimited;
        # substituting "now" here used to kill such a service on the spot.
        new_expires = expires
    elif days_delta > 0:
        new_expires = max(expires or now, now) + days_delta * 86400
    else:
        new_expires = (expires or now) + days_delta * 86400
    if panel is not None:
        # 3x-ui expiryTime=0 means unlimited.
        panel.extend_client(order["client_email"], gb_delta,
                            new_expires or 0,
                            enable=not row_get(order, "suspended"))
        if row_get(order, "suspended"):
            panel.set_enabled(order["client_email"], False)
    conn.execute(
        "UPDATE orders SET expires_at=?, warned=0, warned_vol=0 WHERE id=?",
        (new_expires, order_id))
    conn.commit()
    parts = []
    if gb_delta:
        parts.append(f"{gb_delta:g} گیگ")
    if days_delta:
        parts.append(f"{days_delta} روز")
    return "تغییر سرویس اعمال شد: " + "، ".join(parts) + " ✅"


def create_manual_service(conn, uid, gb, days, name):
    if not conn.execute("SELECT 1 FROM users WHERE telegram_id=?", (uid,)).fetchone():
        raise ValueError("مشتری پیدا نشد.")
    if not bot.Panel(conn).configured:
        raise ValueError("پنل سنایی تنظیم نشده؛ سرویس دستی ساخته نشد.")
    now = int(time.time())
    cur = conn.execute(
        "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,service_name,"
        "created_at,updated_at) VALUES(?,'manual',0,'approved','manual',?,?,?)",
        (uid, name or None, now, now))
    conn.commit()
    order = conn.execute("SELECT * FROM orders WHERE id=?", (cur.lastrowid,)).fetchone()
    try:
        bot.deliver(conn, order, {"gb": gb, "days": days, "title": "سرویس دستی"})
    except Exception:
        conn.rollback()
        conn.execute(
            "UPDATE orders SET status='cancelled', updated_at=? "
            "WHERE id=? AND status!='delivered'", (int(time.time()), order["id"]))
        conn.commit()
        raise
    return "سرویس دستی ساخته و برای مشتری ارسال شد ✅"


def run_broadcast(text, audience="all"):
    conn = None
    try:
        conn = bot.db()
        ids = broadcast_ids(conn, audience)
        with LOCK:
            BROADCAST.update(total=len(ids))
        for uid in ids:
            with LOCK:
                if BROADCAST["cancel"]:
                    break
            try:
                bot.send(uid, text)
                with LOCK:
                    BROADCAST["sent"] += 1
            except Exception:
                with LOCK:
                    BROADCAST["failed"] += 1
            time.sleep(0.05)  # stay under Telegram rate limits
    except Exception as exc:
        log_event("error", f"broadcast failed: {exc}")
    finally:
        with LOCK:
            BROADCAST.update(running=False, finished_at=int(time.time()))
            state = dict(BROADCAST)
        log_event("info", f"broadcast done sent={state['sent']} "
                          f"failed={state['failed']} total={state['total']}")
        if conn is not None:
            conn.close()

# ------------------------------------------------------------ backup/restore
RESTORE_TABLES = ("users", "orders", "settings", "state", "plans", "panels",
                  "discounts", "gift_codes", "manual_stock", "tickets",
                  "admin_state", "menu_state")
RESTORE_REQUIRED = {
    "users": {"telegram_id"}, "orders": {"id", "telegram_id", "plan_id",
    "amount", "status"}, "settings": {"key", "value"},
    "plans": {"id", "title", "gb", "days", "price"},
}


def make_backup_bytes(conn):
    """Consistent DB copy with panel session cookies stripped."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "backup.db"
        dest = sqlite3.connect(path)
        try:
            conn.backup(dest)
            dest.execute(
                "DELETE FROM settings WHERE key='panel_cookie' "
                "OR key LIKE 'panel_cookie_%'")
            dest.commit()
            dest.execute("VACUUM")
        finally:
            dest.close()
        return path.read_bytes()


def _validate_restore_db(path):
    """Open an uploaded DB read-only and check it is a sane NexusShop backup."""
    with open(path, "rb") as fh:
        if fh.read(16) != b"SQLite format 3\x00":
            raise ValueError("فایل انتخاب‌شده دیتابیس SQLite معتبر نیست.")
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    src = sqlite3.connect(uri, uri=True)
    try:
        src.execute("PRAGMA query_only=ON")
        integrity = src.execute("PRAGMA integrity_check(1)").fetchone()[0]
        if integrity != "ok":
            raise ValueError("بکاپ خراب است (integrity_check ناموفق).")
        objects = src.execute(
            "SELECT type, name FROM sqlite_master "
            "WHERE type IN ('trigger','view') AND name NOT LIKE 'sqlite_%'").fetchall()
        if objects:
            raise ValueError("بکاپ شامل trigger/view است و برای امنیت رد شد.")
        tables = {r[0] for r in src.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table, required in RESTORE_REQUIRED.items():
            if table not in tables:
                raise ValueError(f"بکاپ ناقص است: جدول {table} نیست.")
            cols = {r[1] for r in src.execute(f"PRAGMA table_info({table})")}
            if not required <= cols:
                raise ValueError(f"بکاپ ناقص است: ستون‌های جدول {table} کامل نیست.")
        total_rows = 0
        for table in RESTORE_TABLES:
            if table in tables:
                total_rows += src.execute(
                    f"SELECT COUNT(*) FROM {_qident(table)}").fetchone()[0]
        if total_rows > 5_000_000:
            raise ValueError("بکاپ بیش از حد بزرگ است.")
        order_cols = {r[1] for r in src.execute("PRAGMA table_info(orders)")}
        if "payment_authority" in order_cols:
            # One authority must map to one order; duplicates would let a
            # callback deliver whichever row happens to sort last.
            dup = src.execute(
                "SELECT COUNT(*) FROM (SELECT payment_authority FROM orders "
                "WHERE payment_authority IS NOT NULL AND payment_authority!='' "
                "GROUP BY payment_authority HAVING COUNT(*)>1)").fetchone()[0]
            if dup:
                raise ValueError("بکاپ معتبر نیست: شناسه پرداخت تکراری دارد.")
        return tables
    finally:
        src.close()


def _qident(name):
    return '"' + str(name).replace('"', '""') + '"'


def _restore_value(value, decl_type, table, column):
    """Reject values SQLite type affinity would smuggle past the schema.

    A crafted backup can store TEXT in an INTEGER column (or BLOBs /
    infinities anywhere); imported as-is those crash the bot or break
    out of admin HTML. Numeric strings are coerced, the rest rejected
    (the import transaction rolls back, so nothing changes).
    """
    if value is None:
        return None
    if isinstance(value, bytes):
        raise ValueError(f"بکاپ معتبر نیست: مقدار باینری در {table}.{column}.")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"بکاپ معتبر نیست: عدد نامعتبر در {table}.{column}.")
    decl = (decl_type or "").upper()
    if "INT" in decl:
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value == int(value) \
                and abs(value) < 2**63:
            return int(value)
        text = str(value).strip()
        if re.fullmatch(r"[+-]?\d{1,19}", text):
            number = int(text)
            if -(2**63) <= number < 2**63:
                return number
        raise ValueError(f"بکاپ معتبر نیست: مقدار غیرعددی در {table}.{column}.")
    if any(token in decl for token in ("REAL", "FLOA", "DOUB", "NUMERIC",
                                       "DECIMAL")):
        if isinstance(value, (int, float)):
            return value
        try:
            number = float(str(value).strip())
        except ValueError:
            number = math.nan
        if math.isfinite(number):
            return number
        raise ValueError(f"بکاپ معتبر نیست: مقدار غیرعددی در {table}.{column}.")
    return value


def restore_backup(conn, data):
    """Replace shop data with an uploaded backup, safely.

    Only known tables are imported (in one transaction, so a bad file
    changes nothing) into the live schema; triggers/views/unknown tables
    in the upload never reach the live DB. A pre-restore copy is written
    next to the DB first. The live Telegram update offset is kept (max)
    so old updates are not replayed, and panel session cookies from the
    backup are dropped so panels log in fresh.
    """
    if not data or len(data) > MAX_RESTORE_BYTES:
        raise ValueError("حجم فایل بکاپ معتبر نیست.")
    with tempfile.TemporaryDirectory() as tmp:
        upload = Path(tmp) / "upload.db"
        upload.write_bytes(data)
        tables = _validate_restore_db(upload)
        db_path = Path(bot.DB_PATH)
        stamp = datetime.fromtimestamp(time.time(), TEHRAN).strftime("%Y%m%d-%H%M%S")
        # Unique name (two restores in one second must not overwrite the
        # first pre-restore copy) created 0600 from the start: it holds
        # panel passwords, so no world-readable window.
        pre_path = db_path.with_name(
            f"{db_path.name}.pre-restore-{stamp}-{secrets.token_hex(3)}")
        os.close(os.open(pre_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        pre = sqlite3.connect(pre_path)
        try:
            conn.backup(pre)
        finally:
            pre.close()
        try:
            live_offset = int(bot.get_state(conn, "offset", "0") or 0)
        except (TypeError, ValueError):
            live_offset = 0
        uri = upload.resolve().as_uri() + "?mode=ro"
        src = sqlite3.connect(uri, uri=True)
        src.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for table in RESTORE_TABLES:
                    live_info = conn.execute(
                        f"PRAGMA table_info({_qident(table)})").fetchall()
                    live_cols = [r[1] for r in live_info]
                    live_types = {r[1]: r[2] for r in live_info}
                    if not live_cols:
                        continue
                    if table not in tables and table not in RESTORE_REQUIRED:
                        continue  # older backup: keep live optional data
                    conn.execute(f"DELETE FROM {_qident(table)}")
                    if table not in tables or table in ("admin_state", "menu_state"):
                        continue  # transient UI state is cleared, not restored
                    src_cols = [r[1] for r in src.execute(
                        f"PRAGMA table_info({_qident(table)})")]
                    cols = [c for c in live_cols if c in src_cols]
                    if not cols:
                        continue
                    placeholders = ",".join("?" * len(cols))
                    col_sql = ",".join(_qident(c) for c in cols)
                    sql = (f"INSERT INTO {_qident(table)}({col_sql}) "
                           f"VALUES({placeholders})")
                    batch = []
                    for row in src.execute(
                            f"SELECT {col_sql} FROM {_qident(table)}"):
                        batch.append(tuple(
                            _restore_value(value, live_types[column],
                                           table, column)
                            for column, value in zip(cols, row)))
                        if len(batch) >= 1000:
                            conn.executemany(sql, batch)
                            batch = []
                    if batch:
                        conn.executemany(sql, batch)
                conn.execute(
                    "DELETE FROM settings WHERE key='panel_cookie' "
                    "OR key LIKE 'panel_cookie_%'")
                if live_offset:
                    row = conn.execute(
                        "SELECT value FROM state WHERE key='offset'").fetchone()
                    try:
                        restored_offset = int(row[0]) if row else 0
                    except (TypeError, ValueError):
                        restored_offset = 0
                    if live_offset > restored_offset:
                        conn.execute(
                            "INSERT INTO state(key,value) VALUES('offset',?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (str(live_offset),))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        finally:
            src.close()
    # Re-run bot migrations so an older backup gains newer columns/tables.
    migrated = bot.db()
    migrated.close()
    try:
        copies = sorted(
            Path(bot.DB_PATH).parent.glob(
                f"{Path(bot.DB_PATH).name}.pre-restore-*"),
            key=lambda item: item.stat().st_mtime, reverse=True)
        for stale in copies[5:]:
            stale.unlink()
    except OSError:
        pass
    return pre_path.name


def parse_multipart(body, content_type):
    """Minimal multipart/form-data parser. Returns (fields, files).

    files maps field name -> bytes. Filename is ignored entirely, so a
    crafted name can never influence a path on disk.
    """
    match = re.search(r"boundary=([^;]+)", content_type or "")
    if not match:
        raise ValueError("فرم آپلود معتبر نیست.")
    boundary = match.group(1).strip().strip('"').encode()
    if not boundary or len(boundary) > 200:
        raise ValueError("فرم آپلود معتبر نیست.")
    fields, files = {}, {}
    parts = body.split(b"--" + boundary)
    if len(parts) > 32:  # the real form has 3 parts; bound the parse work
        raise ValueError("فرم آپلود معتبر نیست.")
    for part in parts:
        if part in (b"", b"--", b"--\r\n", b"\r\n"):
            continue
        if part.startswith(b"\r\n"):
            part = part[2:]
        if part.endswith(b"\r\n"):
            part = part[:-2]
        if part.endswith(b"--"):
            part = part[:-2]
            if part.endswith(b"\r\n"):
                part = part[:-2]
        header_blob, sep, payload = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        headers = header_blob.decode("utf-8", "replace")
        name_match = re.search(r'name="([^"]+)"', headers)
        if not name_match:
            continue
        name = name_match.group(1)
        if 'filename="' in headers:
            files[name] = payload
        else:
            fields[name] = payload.decode("utf-8", "replace")
    return fields, files

# -------------------------------------------------------------------- server
class Handler(BaseHTTPRequestHandler):
    server_version = "NexusShop"
    sys_version = ""
    timeout = 300

    def log_message(self, *args):
        pass

    # -- plumbing
    def client_ip(self):
        """Real client IP. X-Real-IP is trusted only from a loopback
        reverse proxy (the installer's nginx); a direct attacker cannot
        spoof it to evade the login rate limit, and behind nginx the
        limit is per-client instead of locking out everyone at once."""
        remote = self.client_address[0] if self.client_address else ""
        if self._from_loopback(remote):
            real = (self.headers.get("X-Real-IP") or "").strip()
            try:
                # Canonical form, so equivalent spellings of one address
                # (0:0::1 vs ::1) share a rate-limit bucket.
                return str(ipaddress.ip_address(real))
            except ValueError:
                pass
        return remote or "unknown"

    @staticmethod
    def _from_loopback(remote):
        try:
            return ipaddress.ip_address(remote).is_loopback
        except ValueError:
            return False

    def is_https(self):
        if os.environ.get("WEBPANEL_COOKIE_SECURE") == "1":
            return True
        remote = self.client_address[0] if self.client_address else ""
        proto = (self.headers.get("X-Forwarded-Proto") or "") \
            .split(",")[0].strip().lower()
        return self._from_loopback(remote) and proto == "https"

    def respond(self, body, status=200, headers=None,
                content_type="text/html; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(status)
        # Callers may override a default header, or drop it with value None
        # (the public Mini App must be frameable by Telegram and load its JS).
        all_headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(data)),
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
            "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
            "Content-Security-Policy": (
                "default-src 'none'; style-src 'unsafe-inline'; "
                f"script-src 'nonce-{CSP_NONCE_PLACEHOLDER}'; img-src data:; "
                "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"),
        }
        if self.is_https():
            all_headers["Strict-Transport-Security"] = "max-age=31536000"
        all_headers.update(headers or {})
        # Fill the per-response CSP nonce into the page and its header.
        # Only for HTML: a backup download must never be rewritten.
        if content_type.startswith("text/html") and \
                CSP_NONCE_PLACEHOLDER.encode() in data:
            nonce = secrets.token_urlsafe(18)
            data = data.replace(CSP_NONCE_PLACEHOLDER.encode(),
                                nonce.encode())
            all_headers = {
                key: (value.replace(CSP_NONCE_PLACEHOLDER, nonce)
                      if isinstance(value, str) else value)
                for key, value in all_headers.items()}
            all_headers["Content-Length"] = str(len(data))
        for key, value in all_headers.items():
            if value is not None:
                self.send_header(key, value)
        self.end_headers()
        if getattr(self, "command", "") != "HEAD":
            self.wfile.write(data)

    def redirect(self, location, flash="", error=False, headers=None):
        if not location.startswith("/") or location.startswith(("//", "/\\")) \
                or any(ord(ch) < 0x20 or ch == " " for ch in location):
            location = "/"
        if flash:
            location += ("&" if "?" in location else "?") + urllib.parse.urlencode(
                {"flash": str(flash)[:500], **({"err": "1"} if error else {})})
        self.respond("", 303, {"Location": location, **(headers or {})})

    def back_url(self, form=None):
        """Safe same-site return path from a form field or the Referer."""
        for candidate in ((form or {}).get("back"), self.headers.get("Referer")):
            if not candidate:
                continue
            parsed = urllib.parse.urlparse(candidate)
            if parsed.netloc and parsed.netloc != self.headers.get("Host"):
                continue
            # "/\evil.com" is an open redirect (browsers treat \ as /);
            # controls/space would break or split the Location header.
            if parsed.path.startswith("/") \
                    and not parsed.path.startswith(("//", "/\\")) \
                    and "\\" not in parsed.path \
                    and not any(ord(ch) <= 0x20 for ch in parsed.path):
                keep = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query)
                        if k not in ("flash", "err")]
                qs = urllib.parse.urlencode(keep)
                # Quote non-ASCII so send_header's latin-1 encoding holds.
                path = urllib.parse.quote(
                    parsed.path, safe="/%:@!$&'()*+,;=~-._")
                return path + (f"?{qs}" if qs else "")
        return "/"

    def session(self):
        try:
            jar = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        except Exception:
            return None, None
        morsel = jar.get("nexusshop_session")
        if not morsel:
            return None, None
        now = time.time()
        with LOCK:
            # Prune expired/idle sessions so the dict cannot grow unbounded.
            for token in [t for t, d in SESSIONS.items()
                          if d["expires"] <= now
                          or now - d.get("last_seen", now) > SESSION_IDLE_TTL]:
                SESSIONS.pop(token, None)
            data = SESSIONS.get(morsel.value)
            if data and data["expires"] > now \
                    and now - data.get("last_seen", now) <= SESSION_IDLE_TTL:
                if now - data.get("last_seen", 0) > 60:
                    data["last_seen"] = now
                return morsel.value, data
            SESSIONS.pop(morsel.value, None)
        return None, None

    def read_body(self, limit):
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length)
        except (TypeError, ValueError):
            raise ValueError("درخواست معتبر نیست.")
        if length < 0 or length > limit:
            raise OverflowError("حجم درخواست بیش از حد مجاز است.")
        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            raise ValueError("درخواست ناقص رسید.")
        return body

    def form(self, limit=MAX_FORM_BYTES):
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if content_type and content_type != "application/x-www-form-urlencoded":
            raise ValueError("فرم معتبر نیست.")
        raw = self.read_body(limit).decode("utf-8", "replace")
        # keep_blank_values: without it, clearing a settings field (crypto
        # address, card, merchant, base URL...) silently kept the old value.
        parsed = urllib.parse.parse_qs(raw, keep_blank_values=True,
                                       max_num_fields=200)
        return {k: v[0] for k, v in parsed.items()}

    def rate_limited(self, bucket, limit, window=60):
        key = (bucket, self.client_ip())
        now = time.time()
        with LOCK:
            hits = [t for t in PUBLIC_HITS.get(key, []) if now - t < window]
            if len(hits) >= limit:
                # Do not record over-limit hits: the list (and the O(n)
                # prune above) would grow with the attack itself.
                PUBLIC_HITS[key] = hits
                return True
            hits.append(now)
            PUBLIC_HITS[key] = hits
            if len(PUBLIC_HITS) > 10_000 and now - _LAST_PRUNE[0] > 10:
                _LAST_PRUNE[0] = now
                for old in [k for k, v in PUBLIC_HITS.items()
                            if not v or now - v[-1] >= 900]:
                    PUBLIC_HITS.pop(old, None)
        return False

    @staticmethod
    def csrf_ok(form, session):
        return hmac.compare_digest(
            str(form.get("csrf", "")).encode(), str(session["csrf"]).encode())

    # -- GET
    def do_GET(self):
        try:
            self._get()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log_event("error", f"GET {urllib.parse.urlparse(self.path).path}: {exc}")
            try:
                self.respond(page("خطا", "<p>خطای داخلی رخ داد؛ دوباره تلاش کنید.</p>"), 500)
            except Exception:
                pass

    def do_HEAD(self):
        self.do_GET()

    def _method_not_allowed(self):
        self.respond(page("خطا", "<p>این روش مجاز نیست.</p>"), 405,
                     {"Allow": "GET, HEAD, POST"})

    do_PUT = _method_not_allowed
    do_DELETE = _method_not_allowed
    do_PATCH = _method_not_allowed
    do_OPTIONS = _method_not_allowed

    def _get(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/") or "/"
        query = urllib.parse.parse_qs(parsed.query)
        flash = (query.get("flash") or [""])[0][:500]
        error = (query.get("err") or [""])[0] == "1"
        if path == "/login":
            return self.login_page(flash, error)
        if path in ("/app", "/app/api/plans", "/zarinpal/callback", "/healthz"):
            return self.public_page(path, query)
        _, session = self.session()
        if not session:
            return self.redirect("/login")
        conn = bot.db()
        try:
            pages = {
                "/": ("📊 داشبورد", lambda: dashboard(conn)),
                "/customers": ("👥 مشتری‌ها", lambda: customers_page(conn, query)),
                "/customer": ("👤 مشتری", lambda: customer_page(conn, session, query)),
                "/orders": ("🧾 سفارش‌ها", lambda: orders_page(conn, session, query)),
                "/plans": ("📦 پلن‌ها", lambda: plans_page(conn, session)),
                "/panels": ("🖥 پنل‌ها", lambda: panels_page(conn, session)),
                "/codes": ("🎟 کدهای تخفیف و هدیه", lambda: codes_page(conn, session)),
                "/tickets": ("🎫 تیکت‌ها", lambda: tickets_page(conn, session, query)),
                "/broadcast": ("📣 پیام همگانی", lambda: broadcast_page(conn, session)),
                "/settings": ("⚙️ تنظیمات", lambda: settings_page(conn, session)),
                "/system": ("🩺 سلامت و بکاپ", lambda: system_page(conn, session)),
            }
            if path not in pages:
                return self.respond(
                    page("پیدا نشد", "<p>این صفحه وجود ندارد.</p>", path,
                         session=session), 404)
            title, render = pages[path]
            nav_path = "/customers" if path == "/customer" else path
            self.respond(page(title, render(), nav_path, flash, error,
                              session=session))
        finally:
            conn.close()

    def login_page(self, flash="", error=False):
        if not valid_password_hash(PASSWORD_HASH):
            body = ("<p>⚠️ رمز وب‌پنل تنظیم نشده است. روی سرور اجرا کنید:<br>"
                    "<code>python3 webpanel.py --hash-password</code><br>"
                    "و خروجی را در <code>WEBPANEL_PASSWORD_HASH</code> بگذارید.</p>")
        else:
            body = """<form method="post" action="/login">
<label>نام کاربری</label>
<input name="username" required autofocus autocomplete="username" dir="ltr" maxlength="64">
<label>رمز ورود وب‌پنل</label>
<input name="password" type="password" required autocomplete="current-password" maxlength="256">
<p><button style="width:100%">ورود</button></p></form>"""
        flash_html = f'<div class="flash{" err" if error else ""}">{esc(flash)}</div>' if flash else ""
        self.respond(f"""<!DOCTYPE html><html lang="fa" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ورود | NexusShop</title><style>{CSS}</style></head><body>
<div class="login"><div class="panel"><h2>🛡 وب‌پنل NexusShop</h2>{flash_html}{body}
</div></div></body></html>""")

    def public_page(self, path, query):
        """No-login routes: Mini App, Zarinpal callback, health probe."""
        if path == "/healthz":
            if self.rate_limited("healthz", 120):
                return self.respond('{"ok":false}', 429,
                                    content_type="application/json")
            try:
                uri = Path(bot.DB_PATH).resolve().as_uri() + "?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=5)
                try:
                    conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
                finally:
                    conn.close()
                return self.respond('{"ok":true}', content_type="application/json")
            except Exception:
                return self.respond('{"ok":false}', 503,
                                    content_type="application/json")
        # /app itself was unlimited while every hit opens the DB (bot.db()
        # runs migrations + a commit), a cheap lock-contention lever.
        if path == "/app" and self.rate_limited("app", 120):
            return self.respond(simple_page(
                "تلاش زیاد", "<p>کمی بعد دوباره تلاش کنید.</p>"), 429)
        if path == "/app/api/plans" and self.rate_limited("app_api", 240):
            return self.respond(json.dumps({"error": "rate_limited"}), 429,
                                content_type="application/json; charset=utf-8")
        if path == "/zarinpal/callback" and self.rate_limited("zarinpal", 60):
            return self.respond(simple_page(
                "تلاش زیاد", "<p>کمی بعد دوباره تلاش کنید.</p>"), 429)
        conn = bot.db()
        try:
            if path == "/zarinpal/callback":
                with ZARINPAL_LOCK:
                    status, body = zarinpal_callback(conn, query)
                return self.respond(body, status)
            if not miniapp_enabled(conn):
                if path == "/app/api/plans":
                    return self.respond(
                        json.dumps({"error": "miniapp_disabled"},
                                   ensure_ascii=False),
                        404, content_type="application/json; charset=utf-8")
                return self.respond(simple_page(
                    "مینی‌اپ غیرفعال است", "<p>این بخش فعلاً در دسترس نیست.</p>"), 404)
            if path == "/app/api/plans":
                return self.respond(
                    json.dumps(public_plans_payload(conn), ensure_ascii=False),
                    content_type="application/json; charset=utf-8")
            return self.respond(app_page(conn), headers={
                "X-Frame-Options": None,
                "Content-Security-Policy": (
                    "default-src 'none'; style-src 'unsafe-inline'; "
                    "script-src 'nonce-__NEXUSSHOP_CSP_NONCE__' https://telegram.org; "
                    "connect-src 'self'; img-src data:; base-uri 'none'; "
                    "form-action 'none'; frame-ancestors https://web.telegram.org "
                    "https://*.telegram.org"),
            })
        finally:
            conn.close()

    # -- POST
    def do_POST(self):
        try:
            self._post()
        except OverflowError as exc:
            try:
                self.respond(page("خطا", f"<p>{esc(exc)}</p>"), 413)
            except Exception:
                pass
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log_event("error", f"POST {urllib.parse.urlparse(self.path).path}: {exc}")
            try:
                self.respond(page("خطا", "<p>خطای داخلی رخ داد؛ دوباره تلاش کنید.</p>"), 500)
            except Exception:
                pass

    def _post(self):
        path = urllib.parse.urlparse(self.path).path
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/") or "/"
        token, session = self.session()
        if path == "/system/restore":
            if not session:
                return self.redirect("/login")
            return self.do_restore(token, session)
        if path == "/login":
            # Reject limited IPs before reading/parsing the body, and cap
            # the login form far below the general form limit.
            if self.login_limited(self.client_ip()):
                return self.redirect("/login", "تلاش زیاد؛ ۱۵ دقیقه صبر کنید.",
                                     error=True)
            return self.do_login(self.form(limit=4096))
        form = self.form()
        if not session:
            return self.redirect("/login")
        if not self.csrf_ok(form, session):
            log_event("warn", f"CSRF rejected POST {path} from {self.client_ip()}")
            return self.respond(
                page("خطا", "<p>توکن امنیتی نامعتبر است؛ صفحه را تازه کنید.</p>",
                     session=session), 403)
        if path == "/logout":
            with LOCK:
                SESSIONS.pop(token, None)
            secure = "; Secure" if self.is_https() else ""
            return self.respond("", 303, {
                "Location": "/login",
                "Set-Cookie": ("nexusshop_session=; Path=/; Max-Age=0; HttpOnly; "
                               f"SameSite=Strict{secure}")})
        conn = bot.db()
        try:
            if path == "/system/backup":
                data = make_backup_bytes(conn)
                stamp = datetime.fromtimestamp(
                    time.time(), TEHRAN).strftime("%Y%m%d-%H%M%S")
                log_event("info", f"backup downloaded by {self.client_ip()}")
                return self.respond(data, headers={
                    "Content-Disposition":
                        f'attachment; filename="nexusshop-backup-{stamp}.db"',
                }, content_type="application/octet-stream")
            message, back = self.action(conn, path, form)
            log_event("info", f"action {path} by {self.client_ip()}")
            self.redirect(back, message)
        except Exception as exc:
            conn.rollback()
            log_event("warn", f"action {path} failed: {exc}")
            self.redirect(self.back_url(form), str(exc) or "خطا", error=True)
        finally:
            conn.close()

    def do_restore(self, token, session):
        content_type = self.headers.get("Content-Type") or ""
        if not content_type.startswith("multipart/form-data"):
            return self.respond(page("خطا", "<p>فرم آپلود معتبر نیست.</p>",
                                     session=session), 400)
        try:
            body = self.read_body(MAX_RESTORE_BYTES + 1024 * 1024)
            form, files = parse_multipart(body, content_type)
        except OverflowError as exc:
            return self.respond(page("خطا", f"<p>{esc(exc)}</p>",
                                     session=session), 413)
        except ValueError as exc:
            return self.redirect("/system", str(exc), error=True)
        if not self.csrf_ok(form, session):
            log_event("warn", f"CSRF rejected restore from {self.client_ip()}")
            return self.respond(
                page("خطا", "<p>توکن امنیتی نامعتبر است؛ صفحه را تازه کنید.</p>",
                     session=session), 403)
        ip = self.client_ip()
        with LOCK:
            recent_fails = [t for t in PUBLIC_HITS.get(
                ("restore_fail", ip), []) if time.time() - t < 900]
            inflight = PASSWORD_INFLIGHT.get(ip, 0)
        if len(recent_fails) + inflight >= 10:
            return self.redirect("/system", "تلاش زیاد؛ ۱۵ دقیقه صبر کنید.",
                                 error=True)
        if not password_inflight_acquire(ip):
            return self.redirect("/system", "تلاش زیاد؛ کمی صبر کنید.",
                                 error=True)
        try:
            password_ok = verify_password(form.get("password", ""),
                                          PASSWORD_HASH)
        finally:
            password_inflight_release(ip)
        if not password_ok:
            self.rate_limited("restore_fail", 10, window=900)
            log_event("warn", f"restore password rejected from {self.client_ip()}")
            return self.redirect("/system", "رمز وب‌پنل اشتباه است؛ بازگردانی انجام نشد.",
                                 error=True)
        data = files.get("backup") or b""
        conn = bot.db()
        try:
            with LOCK:
                if BROADCAST["running"]:
                    BROADCAST["cancel"] = True
            pre_name = restore_backup(conn, data)
        except Exception as exc:
            conn.rollback()
            log_event("error", f"restore failed: {exc}")
            return self.redirect("/system", f"بازگردانی انجام نشد: {exc}", error=True)
        finally:
            conn.close()
        # Rotate this session too: the shop's data just changed wholesale,
        # so pre-restore tokens/CSRF values should not survive it.
        new_token = secrets.token_urlsafe(32)
        now = time.time()
        with LOCK:
            SESSIONS.clear()
            SESSIONS[new_token] = {"csrf": secrets.token_urlsafe(24),
                                   "expires": now + SESSION_TTL,
                                   "last_seen": now}
        log_event("info", f"backup restored by {self.client_ip()} "
                          f"(pre-restore copy: {pre_name})")
        secure = "; Secure" if self.is_https() else ""
        return self.redirect(
            "/system",
            f"بکاپ بازگردانی شد ✅ بکاپ وضعیت قبلی: {pre_name}",
            headers={"Set-Cookie": (
                f"nexusshop_session={new_token}; Path=/; "
                f"Max-Age={SESSION_TTL}; HttpOnly; SameSite=Strict{secure}")})

    @staticmethod
    def login_limited(ip):
        now = time.time()
        with LOCK:
            for key in (ip, "__global__"):
                LOGIN_FAILS[key] = [t for t in LOGIN_FAILS.get(key, [])
                                    if now - t < 900]
            if len(LOGIN_FAILS) > 10_000 and now - _LAST_PRUNE[0] > 10:
                _LAST_PRUNE[0] = now
                for old in [k for k, v in LOGIN_FAILS.items()
                            if not [t for t in v if now - t < 900]]:
                    LOGIN_FAILS.pop(old, None)
            return len(LOGIN_FAILS.get(ip, [])) >= 10 or \
                len(LOGIN_FAILS.get("__global__", [])) >= 100

    def do_login(self, form):
        ip = self.client_ip()
        now = time.time()
        if self.login_limited(ip):
            log_event("warn", f"login rate-limited for {ip}")
            return self.redirect("/login", "تلاش زیاد؛ ۱۵ دقیقه صبر کنید.", error=True)
        if not password_inflight_acquire(ip):
            log_event("warn", f"login concurrency-limited for {ip}")
            return self.redirect("/login", "تلاش زیاد؛ کمی صبر کنید.", error=True)
        try:
            username_ok = hmac.compare_digest(
                form.get("username", "").strip().encode(), USERNAME.encode())
            # Always run PBKDF2 (even for a wrong username): no timing oracle.
            password_ok = verify_password(form.get("password", ""),
                                          PASSWORD_HASH)
        finally:
            password_inflight_release(ip)
        if not username_ok or not password_ok:
            with LOCK:
                LOGIN_FAILS.setdefault(ip, []).append(now)
                LOGIN_FAILS.setdefault("__global__", []).append(now)
            log_event("warn", f"login failed from {ip}")
            time.sleep(1)
            return self.redirect("/login", "نام کاربری یا رمز اشتباه است.", error=True)
        token = secrets.token_urlsafe(32)
        with LOCK:
            SESSIONS[token] = {"csrf": secrets.token_urlsafe(24),
                               "expires": now + SESSION_TTL, "last_seen": now}
            LOGIN_FAILS.pop(ip, None)
        log_event("info", f"login ok from {ip}")
        secure = "; Secure" if self.is_https() else ""
        self.respond("", 303, {
            "Location": "/",
            "Set-Cookie": (f"nexusshop_session={token}; Path=/; Max-Age={SESSION_TTL}; "
                           f"HttpOnly; SameSite=Strict{secure}")})

    def action(self, conn, path, form):
        now = int(time.time())
        # ---------------------------------------------------------- customer
        if path in ("/customer/balance", "/customer/points"):
            uid = form_id(form)
            amount = parse_int(form, "amount", -10**12, 10**12, "مبلغ")
            if not amount:
                raise ValueError("مبلغ صفر است.")
            column = "balance" if path.endswith("balance") else "points"
            before_row = conn.execute(
                f"SELECT COALESCE({column},0) FROM users WHERE telegram_id=?",
                (uid,)).fetchone()
            if not before_row:
                raise ValueError("مشتری پیدا نشد.")
            conn.execute(
                f"UPDATE users SET {column}=MAX(0, COALESCE({column},0)+?) "
                "WHERE telegram_id=?", (amount, uid))
            conn.commit()
            if column == "balance":
                actual = max(0, before_row[0] + amount) - before_row[0]
                try:
                    bot.send(uid, f"💰 موجودی کیف‌پول شما {actual:+,} تومان تغییر کرد.")
                except Exception:
                    pass
            return "به‌روز شد ✅", f"/customer?id={uid}"
        if path in ("/customer/ban", "/customer/reseller", "/customer/trial-reset"):
            uid = form_id(form)
            if path == "/customer/ban" and bot.is_admin(uid):
                raise ValueError("ادمین ربات را نمی‌شود بن کرد.")
            column = {"/customer/ban": "banned",
                      "/customer/reseller": "is_reseller"}.get(path, "")
            if path == "/customer/trial-reset":
                cur = conn.execute(
                    "UPDATE users SET trial_used=0 WHERE telegram_id=?", (uid,))
                message = "تست رایگان ریست شد 🎁"
            else:
                # CASE normalizes legacy values (banned=2 must unban to 0,
                # not oscillate 2 -> -1 -> 2 under 1-COALESCE(col,0)).
                cur = conn.execute(
                    f"UPDATE users SET {column}=CASE "
                    f"WHEN COALESCE({column},0)=0 THEN 1 ELSE 0 END "
                    "WHERE telegram_id=?", (uid,))
                message = "وضعیت مشتری تغییر کرد ✅"
            if not cur.rowcount:
                conn.rollback()
                raise ValueError("مشتری پیدا نشد.")
            conn.commit()
            return message, f"/customer?id={uid}"
        if path == "/customer/message":
            uid = form_id(form)
            text = (form.get("text") or "").strip()
            if not text:
                raise ValueError("متن پیام خالی است.")
            if not conn.execute("SELECT 1 FROM users WHERE telegram_id=?",
                                (uid,)).fetchone():
                raise ValueError("مشتری پیدا نشد.")
            bot.send(uid, text[:1000])
            return "پیام فرستاده شد ✅", f"/customer?id={uid}"
        if path == "/customer/manual":
            uid = form_id(form)
            gb = parse_float(form, "gb", 0.001, 100_000, "حجم")
            days = parse_int(form, "days", 1, 36_500, "مدت")
            name = (form.get("name") or "").strip()[:60]
            return create_manual_service(conn, uid, gb, days, name), \
                f"/customer?id={uid}"
        if path == "/customer/delete":
            uid = form_id(form)
            if bot.is_admin(uid):
                raise ValueError("ادمین ربات را نمی‌شود حذف کرد.")
            if norm_num(form.get("confirm_id")) != str(uid):
                raise ValueError("برای حذف، آی‌دی مشتری را درست بنویسید.")
            if not conn.execute("SELECT 1 FROM users WHERE telegram_id=?",
                                (uid,)).fetchone():
                raise ValueError("مشتری پیدا نشد.")
            blockers = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE telegram_id=? AND "
                "(status IN ('checkout','awaiting_receipt','pending_approval',"
                "'approved','delivering') OR (status='delivered' "
                "AND COALESCE(kind,'purchase') NOT IN ('wallet_charge','renewal') "
                "AND (expires_at IS NULL OR expires_at>?)))", (uid, now)).fetchone()[0]
            if blockers:
                raise ValueError("مشتری سرویس فعال یا سفارش در انتظار دارد؛ "
                                 "اول آن‌ها را حذف/بررسی کنید.")
            conn.execute("DELETE FROM tickets WHERE telegram_id=?", (uid,))
            conn.execute("DELETE FROM admin_state WHERE telegram_id=?", (uid,))
            conn.execute("DELETE FROM menu_state WHERE telegram_id=?", (uid,))
            conn.execute("DELETE FROM state WHERE key IN (?,?)",
                         (f"reseller_req:{uid}", f"glass_kb_cleared:{uid}"))
            conn.execute("UPDATE users SET referred_by=NULL WHERE referred_by=?",
                         (uid,))
            conn.execute("UPDATE orders SET gift_to=NULL WHERE gift_to=?", (uid,))
            conn.execute(
                "UPDATE discounts SET owner_id=NULL WHERE owner_id=?", (uid,))
            conn.execute("UPDATE orders SET telegram_id=0 WHERE telegram_id=?", (uid,))
            conn.execute("DELETE FROM users WHERE telegram_id=?", (uid,))
            conn.commit()
            return "مشتری حذف شد 🗑", "/customers"
        # ----------------------------------------------------------- service
        if path == "/service/suspend":
            return suspend_service(conn, form_id(form)), self.back_url(form)
        if path == "/service/delete":
            return delete_service(conn, form_id(form)), self.back_url(form)
        if path == "/service/adjust":
            gb = parse_float(form, "gb", -100_000, 100_000, "حجم") \
                if norm_num(form.get("gb")) else 0
            days = parse_int(form, "days", -36_500, 36_500, "روز") \
                if norm_num(form.get("days")) else 0
            return adjust_service(conn, form_id(form), gb, days), self.back_url(form)
        # ------------------------------------------------------------- order
        if path == "/order/approve":
            return approve_order(conn, form_id(form)), "/orders"
        if path == "/order/reject":
            order_id = form_id(form)
            order = conn.execute("SELECT * FROM orders WHERE id=?",
                                 (order_id,)).fetchone()
            cur = conn.execute(
                "UPDATE orders SET status='rejected', updated_at=? WHERE id=? "
                "AND status IN ('pending_approval','approved')", (now, order_id))
            if not cur.rowcount:
                conn.rollback()
                raise ValueError("این سفارش قبلاً بررسی شده است.")
            conn.commit()
            try:
                bot.send(order["telegram_id"],
                         f"❌ پرداخت سفارش #{order_id} تأیید نشد. برای پیگیری با پشتیبانی در تماس باشید.")
            except Exception:
                pass
            return "سفارش رد شد ❌", "/orders"
        if path == "/order/delete":
            return delete_service(conn, form_id(form)), "/orders"
        if path == "/order/receipt":
            order = conn.execute("SELECT * FROM orders WHERE id=?",
                                 (form_id(form),)).fetchone()
            if not order or not row_get(order, "receipt_file_id"):
                raise ValueError("رسیدی برای این سفارش ثبت نشده.")
            if not getattr(bot, "ADMIN_ID", 0):
                raise ValueError("آی‌دی عددی ادمین ربات تنظیم نشده.")
            bot.tg("sendPhoto", chat_id=bot.ADMIN_ID,
                   photo=order["receipt_file_id"],
                   caption=f"🧾 رسید سفارش #{order['id']} — مشتری {order['telegram_id']}")
            return "رسید به تلگرام ادمین فرستاده شد 🧾", "/orders"
        # -------------------------------------------------------------- plan
        if path == "/plan/save":
            plan_id = (form.get("id") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", plan_id):
                raise ValueError("شناسه پلن باید انگلیسی/عدد و حداکثر ۴۰ حرف باشد.")
            if plan_id in RESERVED_PLAN_IDS:
                # trial/manual/wallet are internal order plan_ids in the bot.
                raise ValueError("این شناسه برای سیستم رزرو شده؛ شناسه دیگری انتخاب کنید.")
            title = (form.get("title") or "").strip()
            if not title or len(title) > 80:
                raise ValueError("عنوان پلن معتبر نیست.")
            gb = parse_float(form, "gb", 0.001, 100_000, "حجم")
            days = parse_int(form, "days", 0, 36_500, "مدت")
            price = parse_int(form, "price", 0, 10**12, "قیمت")
            category = (form.get("category") or "عمومی").strip()[:40] or "عمومی"
            if days == 0 and "حجم اضافه" not in category:
                raise ValueError("مدت پلن باید حداقل ۱ روز باشد.")
            panel_id = parse_int(form, "panel_id", 0, 10**9, "شماره پنل") \
                if norm_num(form.get("panel_id")) else 0
            if panel_id and not conn.execute(
                    "SELECT 1 FROM panels WHERE id=?", (panel_id,)).fetchone():
                raise ValueError("پنل انتخاب‌شده پیدا نشد.")
            inbound_id = parse_int(form, "inbound_id", 1, 10**9, "اینباند") \
                if norm_num(form.get("inbound_id")) else None
            exists = conn.execute("SELECT 1 FROM plans WHERE id=?",
                                  (plan_id,)).fetchone()
            if exists and form.get("existing") != "1":
                raise ValueError("پلنی با این شناسه هست؛ از ردیف خودش ویرایشش کنید.")
            if not exists and form.get("existing") == "1":
                raise ValueError("این پلن پیدا نشد.")
            conn.execute(
                "INSERT INTO plans(id,title,gb,days,price,category,panel_id,inbound_id) "
                "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "title=excluded.title, gb=excluded.gb, days=excluded.days, "
                "price=excluded.price, category=excluded.category, "
                "panel_id=excluded.panel_id, inbound_id=excluded.inbound_id",
                (plan_id, title, gb, days, price, category, panel_id, inbound_id))
            conn.commit()
            return "پلن ذخیره شد ✅", "/plans"
        if path == "/plan/delete":
            plan_id = (form.get("id") or "").strip()
            pending = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE plan_id=? AND status IN "
                "('checkout','awaiting_receipt','pending_approval','approved',"
                "'delivering')", (plan_id,)).fetchone()[0]
            if pending:
                raise ValueError(f"{pending} سفارش در انتظار با این پلن هست؛ "
                                 "اول آن‌ها را بررسی کنید.")
            cur = conn.execute("DELETE FROM plans WHERE id=?", (plan_id,))
            if not cur.rowcount:
                conn.rollback()
                raise ValueError("پلن پیدا نشد.")
            conn.execute("DELETE FROM manual_stock WHERE plan_id=? AND used=0",
                         (plan_id,))
            conn.commit()
            return "پلن حذف شد 🗑", "/plans"
        if path in ("/plan/stock-add", "/plan/stock-clear"):
            plan_id = (form.get("id") or "").strip()
            if plan_id not in bot.get_plans(conn):
                raise ValueError("پلن پیدا نشد.")
            if path.endswith("clear"):
                cur = conn.execute(
                    "DELETE FROM manual_stock WHERE plan_id=? AND used=0", (plan_id,))
                conn.commit()
                return f"{cur.rowcount} کانفیگ دستی پاک شد 🗑", "/plans"
            lines = [line.strip() for line in
                     (form.get("configs") or "").splitlines() if line.strip()]
            if not lines or len(lines) > 100 or any(len(x) > 2000 for x in lines):
                raise ValueError("کانفیگ‌ها معتبر نیستند (۱ تا ۱۰۰ خط).")
            # Dedupe against used stock too: re-adding a config that was
            # already delivered would sell the same config to two customers.
            existing = {r[0] for r in conn.execute(
                "SELECT config FROM manual_stock WHERE plan_id=?",
                (plan_id,))}
            fresh = [x for x in dict.fromkeys(lines) if x not in existing]
            conn.executemany(
                "INSERT INTO manual_stock(plan_id,config) VALUES(?,?)",
                [(plan_id, config) for config in fresh])
            conn.commit()
            return f"{len(fresh)} کانفیگ به انبار دستی اضافه شد 📦", "/plans"
        # ------------------------------------------------------------- panel
        if path in ("/panel/add", "/panel/edit"):
            values = self._panel_form_values(form, conn)
            if path == "/panel/add":
                if not values["password"]:
                    raise ValueError("رمز پنل را وارد کنید.")
                cur = conn.execute(
                    "INSERT INTO panels(name,url,username,password,inbound_id,"
                    "extra_inbounds,config_host,sub_base,active) "
                    "VALUES(?,?,?,?,?,?,?,?,1)",
                    (values["name"], values["url"], values["username"],
                     values["password"], values["inbound_id"],
                     values["extra_inbounds"], values["config_host"],
                     values["sub_base"]))
                conn.commit()
                if not bot.default_panel_id(conn):
                    bot.set_setting(conn, "default_panel_id", str(cur.lastrowid))
                return "پنل اضافه شد ✅", "/panels"
            panel_id = form_id(form)
            row = conn.execute("SELECT * FROM panels WHERE id=?",
                               (panel_id,)).fetchone()
            if not row:
                raise ValueError("پنل پیدا نشد.")
            conn.execute(
                "UPDATE panels SET name=?,url=?,username=?,password=?,"
                "inbound_id=?,extra_inbounds=?,config_host=?,sub_base=? WHERE id=?",
                (values["name"], values["url"], values["username"],
                 values["password"] or row["password"], values["inbound_id"],
                 values["extra_inbounds"], values["config_host"],
                 values["sub_base"], panel_id))
            conn.commit()
            # Credentials/address may have changed: drop the cached login.
            bot.set_setting(conn, f"panel_cookie_{panel_id}", "")
            return "پنل ویرایش شد ✅", "/panels"
        if path == "/panel/test":
            panel_id = form_id(form)
            panel = bot.Panel(conn, panel_id)
            if panel.panel_id != panel_id:
                raise ValueError("پنل پیدا نشد.")
            if not panel.configured:
                raise ValueError("اطلاعات این پنل کامل نیست (آدرس/یوزرنیم/رمز/اینباند).")
            inbound = panel.get_inbound()
            return (f"✅ اتصال «{panel.name}» موفق بود — اینباند {panel.inbound_id}: "
                    f"{inbound.get('remark', '')} ({inbound.get('protocol', '')} "
                    f"پورت {inbound.get('port', '')})"), "/panels"
        if path == "/panel/toggle":
            cur = conn.execute(
                "UPDATE panels SET active=CASE WHEN COALESCE(active,0)=0 "
                "THEN 1 ELSE 0 END WHERE id=?",
                (form_id(form),))
            if not cur.rowcount:
                conn.rollback()
                raise ValueError("پنل پیدا نشد.")
            conn.commit()
            return "وضعیت پنل تغییر کرد ✅", "/panels"
        if path == "/panel/default":
            panel_id = form_id(form)
            row = conn.execute("SELECT active FROM panels WHERE id=?",
                               (panel_id,)).fetchone()
            if not row:
                raise ValueError("پنل پیدا نشد.")
            if not row["active"]:
                raise ValueError("پنل غیرفعال نمی‌تواند پیش‌فرض شود؛ اول فعالش کنید.")
            bot.set_setting(conn, "default_panel_id", str(panel_id))
            return "پنل پیش‌فرض تنظیم شد ⭐", "/panels"
        if path == "/panel/delete":
            panel_id = form_id(form)
            if not conn.execute("SELECT 1 FROM panels WHERE id=?",
                                (panel_id,)).fetchone():
                raise ValueError("پنل پیدا نشد.")
            plans = conn.execute(
                "SELECT COUNT(*) FROM plans WHERE panel_id=?", (panel_id,)).fetchone()[0]
            # Legacy services have panel_id=0 and belong to the effective
            # default panel; deleting it would strand them on whatever
            # panel becomes default next. Only rows with a panel client
            # count (wallet charges are 'delivered' too, with no client).
            effective = bot.default_panel_id(conn)
            if not effective:
                row = conn.execute(
                    "SELECT id FROM panels WHERE active=1 ORDER BY id LIMIT 1"
                ).fetchone()
                effective = row[0] if row else 0
            legacy = " OR panel_id=0" if panel_id == effective else ""
            services = conn.execute(
                "SELECT COUNT(*) FROM orders WHERE status='delivered' "
                "AND client_email IS NOT NULL AND client_email!='' "
                f"AND (panel_id=?{legacy})", (panel_id,)).fetchone()[0]
            if plans or services:
                raise ValueError(
                    f"این پنل {plans} پلن و {services} سرویس تحویل‌شده دارد؛ "
                    "اول پلن‌ها را به پنل دیگری وصل کنید.")
            conn.execute("DELETE FROM panels WHERE id=?", (panel_id,))
            conn.commit()
            if bot.default_panel_id(conn) == panel_id:
                bot.set_setting(conn, "default_panel_id", "")
            bot.set_setting(conn, f"panel_cookie_{panel_id}", "")
            return "پنل حذف شد 🗑", "/panels"
        # -------------------------------------------------------------- code
        if path in ("/code/add", "/code/edit", "/code/toggle",
                    "/code/delete", "/code/reset"):
            kind = form.get("kind")
            if kind not in ("discount", "gift"):
                raise ValueError("نوع کد معتبر نیست.")
            table = "discounts" if kind == "discount" else "gift_codes"
            code = (form.get("code") or "").strip().upper()
            if path == "/code/add" and not code:
                for _attempt in range(10):  # retry on the rare collision
                    code = "V2" + secrets.token_hex(4).upper()
                    if not conn.execute(
                            f"SELECT 1 FROM {table} WHERE code=?",
                            (code,)).fetchone():
                        break
            if not re.fullmatch(r"[A-Z0-9_-]{3,40}", code or ""):
                raise ValueError("کد باید انگلیسی/عدد و ۳ تا ۴۰ حرف باشد.")
            if path in ("/code/add", "/code/edit"):
                value = parse_int(form, "value", 1, 10**12, "مقدار کد")
                if kind == "discount" and value > 100:
                    raise ValueError("درصد تخفیف باید بین ۱ تا ۱۰۰ باشد.")
                max_uses = parse_int(form, "max_uses", 0, 10**9,
                                     "حداکثر استفاده") \
                    if norm_num(form.get("max_uses")) else 0
                column = "percent" if kind == "discount" else "amount"
                if path == "/code/add":
                    if conn.execute(f"SELECT 1 FROM {table} WHERE code=?",
                                    (code,)).fetchone():
                        raise ValueError("این کد قبلاً ساخته شده است.")
                    conn.execute(
                        f"INSERT INTO {table}(code,{column},max_uses,used,active) "
                        "VALUES(?,?,?,0,1)", (code, value, max_uses))
                    message = f"کد ساخته شد: {code} ✅"
                else:
                    cur = conn.execute(
                        f"UPDATE {table} SET {column}=?, max_uses=? WHERE code=?",
                        (value, max_uses, code))
                    if not cur.rowcount:
                        conn.rollback()
                        raise ValueError("کد پیدا نشد.")
                    message = "کد ویرایش شد ✅"
                conn.commit()
                return message, "/codes"
            if path == "/code/toggle":
                sql = (f"UPDATE {table} SET active=CASE "
                       "WHEN COALESCE(active,0)=0 THEN 1 ELSE 0 END "
                       "WHERE code=?")
            elif path == "/code/reset":
                sql = f"UPDATE {table} SET used=0 WHERE code=?"
            else:
                sql = f"DELETE FROM {table} WHERE code=?"
            cur = conn.execute(sql, (code,))
            if not cur.rowcount:
                conn.rollback()
                raise ValueError("کد پیدا نشد.")
            conn.commit()
            return "انجام شد ✅", "/codes"
        # ------------------------------------------------------------ ticket
        if path == "/ticket/reply":
            ticket = conn.execute("SELECT * FROM tickets WHERE id=?",
                                  (form_id(form),)).fetchone()
            if not ticket:
                raise ValueError("تیکت پیدا نشد.")
            text = (form.get("text") or "").strip()
            if not text:
                raise ValueError("متن پاسخ خالی است.")
            bot.send(ticket["telegram_id"], f"💬 پاسخ پشتیبانی:\n{text[:1000]}")
            conn.execute("UPDATE tickets SET status='answered' WHERE id=?",
                         (ticket["id"],))
            conn.commit()
            return "پاسخ فرستاده شد ✅", "/tickets"
        if path in ("/ticket/toggle", "/ticket/delete"):
            ticket_id = form_id(form)
            if path.endswith("delete"):
                cur = conn.execute("DELETE FROM tickets WHERE id=?", (ticket_id,))
                message = "تیکت حذف شد 🗑"
            else:
                cur = conn.execute(
                    "UPDATE tickets SET status=CASE WHEN status='answered' "
                    "THEN 'open' ELSE 'answered' END WHERE id=?", (ticket_id,))
                message = "وضعیت تیکت تغییر کرد ✅"
            if not cur.rowcount:
                conn.rollback()
                raise ValueError("تیکت پیدا نشد.")
            conn.commit()
            return message, "/tickets"
        # --------------------------------------------------------- broadcast
        if path == "/broadcast/send":
            text = (form.get("text") or "").strip()
            if not text or len(text) > 3500:
                raise ValueError("متن پیام همگانی معتبر نیست.")
            audience = form.get("audience") or "all"
            if audience not in BROADCAST_AUDIENCES:
                raise ValueError("گیرنده‌های پیام همگانی معتبر نیست.")
            with LOCK:
                if BROADCAST["running"]:
                    raise ValueError("یک ارسال همگانی در حال انجام است.")
                BROADCAST.update(running=True, sent=0, failed=0, total=0,
                                 cancel=False,
                                 audience=BROADCAST_AUDIENCES[audience][0],
                                 started_at=now, finished_at=0)
            try:
                threading.Thread(target=run_broadcast, args=(text, audience),
                                 daemon=True).start()
            except Exception:
                with LOCK:
                    BROADCAST["running"] = False
                raise
            return "ارسال همگانی شروع شد 📣", "/broadcast"
        if path == "/broadcast/cancel":
            with LOCK:
                if not BROADCAST["running"]:
                    raise ValueError("ارسال همگانی در حال انجام نیست.")
                BROADCAST["cancel"] = True
            return "توقف ارسال درخواست شد ⏹", "/broadcast"
        # ---------------------------------------------------------- settings
        if path == "/settings/save":
            values = self._settings_form_values(form)
            # One transaction: bot.set_setting commits per key, so a crash
            # mid-save would leave a half-applied settings mix.
            for key, value in values.items():
                conn.execute(
                    "INSERT INTO settings(key,value) VALUES(?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value))
            conn.commit()
            return "تنظیمات ذخیره شد ✅", "/settings"
        if path == "/settings/report-test":
            if not bot.get_setting(conn, "report_chat_id"):
                raise ValueError("گروه گزارش متصل نیست.")
            bot.report_event(
                conn, "🧪 گزارش تستی NexusShop — اتصال گروه گزارش سالم است ✅",
                category="daily")
            # report_event swallows Telegram failures, so do not claim
            # delivery; tell the admin where to look.
            return ("گزارش تستی ارسال شد؛ تاپیک «📊 گزارش روزانه» گروه را "
                    "بررسی کنید ✅", "/settings")
        if path == "/settings/report-disconnect":
            bot.clear_report_group(conn)
            return "اتصال گروه گزارش قطع شد 🔌", "/settings"
        raise ValueError("عملیات نامعتبر.")

    @staticmethod
    def _url_ok(value, parsed):
        """http/https URL with a real host/port and no embedded secrets.

        Userinfo in a stored URL leaks into customer-facing links
        (sub_base, public_base_url) and breaks panel path joining when a
        query/fragment is present; an out-of-range port only fails later.
        """
        if any(ord(ch) <= 0x20 for ch in value):
            return False
        if parsed.scheme not in ("http", "https") or not parsed.hostname \
                or parsed.username or parsed.password \
                or parsed.query or parsed.fragment:
            return False
        try:
            parsed.port
        except ValueError:
            return False
        return True

    @staticmethod
    def _panel_form_values(form, conn):
        name = (form.get("name") or "").strip()
        url = (form.get("url") or "").strip().rstrip("/")
        username = (form.get("username") or "").strip()
        parsed = urllib.parse.urlparse(url)
        if not name or len(name) > 60:
            raise ValueError("نام پنل معتبر نیست.")
        if not Handler._url_ok(url, parsed):
            raise ValueError("آدرس پنل باید http/https معتبر باشد.")
        if not username or len(username) > 100:
            raise ValueError("یوزرنیم پنل معتبر نیست.")
        if len(form.get("password") or "") > 1000:
            raise ValueError("رمز پنل بیش از حد طولانی است.")
        inbound_id = parse_int(form, "inbound_id", 1, 10**9, "اینباند اصلی")
        extra_raw = (form.get("extra_inbounds") or "").replace("،", ",")
        extras = []
        for part in extra_raw.split(","):
            part = norm_num(part)
            if not part:
                continue
            if not part.isdigit() or len(part) > 10 \
                    or not 1 <= int(part) <= 10**9:
                raise ValueError("اینباندهای اضافی باید عدد باشند.")
            if int(part) != inbound_id and int(part) not in extras:
                extras.append(int(part))
        if len(extras) > 20:  # delivery queries every extra inbound
            raise ValueError("اینباند اضافی بیش از ۲۰ تا نمی‌شود.")
        config_host = (form.get("config_host") or "").strip()
        if config_host and not re.fullmatch(
                r"[A-Za-z0-9_.-]{1,253}", config_host):
            raise ValueError("دامنه کانفیگ معتبر نیست.")
        sub_base = (form.get("sub_base") or "").strip().rstrip("/")
        if sub_base and not Handler._url_ok(
                sub_base, urllib.parse.urlparse(sub_base)):
            raise ValueError("لینک پایه اشتراک باید http/https معتبر باشد.")
        return {"name": name, "url": url, "username": username,
                "password": form.get("password") or "",
                "inbound_id": inbound_id,
                "extra_inbounds": ",".join(str(x) for x in extras),
                "config_host": config_host, "sub_base": sub_base}

    @staticmethod
    def _settings_form_values(form):
        """Validate everything before writing anything (no partial saves)."""
        values = {}
        numeric = {  # key: (min, max, is_float, required)
            "trial_gb": (0.001, 1000, True, True),
            "trial_days": (1, 365, False, True),
            "price_per_gb": (0, 10**9, False, True),
            "stars_rate": (0.001, 10**9, True, True),
            "referral_percent": (0, 100, False, True),
            "reseller_percent": (0, 100, False, True),
            "min_charge": (0, 10**12, False, True),
        }
        for key, _label in SETTING_FIELDS + SETTING_TEXTAREAS:
            if key not in form:
                continue
            value = form[key].strip()
            if key in numeric:
                lo, hi, is_float, required = numeric[key]
                if not value and required:
                    raise ValueError(f"«{key}» نمی‌تواند خالی باشد.")
                if value:
                    parsed = parse_float(form, key, lo, hi, key) if is_float \
                        else parse_int(form, key, int(lo), int(hi), key)
                    value = f"{parsed:g}" if is_float else str(parsed)
            elif key == "shop_name":
                if not value or len(value) > 80:
                    raise ValueError("اسم فروشگاه معتبر نیست.")
            elif key == "card_number":
                value = norm_num(value).replace("-", "")
                if value and not re.fullmatch(r"\d{16}", value):
                    raise ValueError("شماره کارت باید ۱۶ رقم باشد.")
            elif key in ("channel_username", "support_username", "bot_username"):
                value = value.lstrip("@")
                if value and not _valid_username(value):
                    raise ValueError("یوزرنیم تلگرام معتبر نیست.")
            elif key == "public_base_url":
                value = value.rstrip("/")
                if value:
                    parsed = urllib.parse.urlparse(value)
                    local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
                    try:
                        parsed.port
                        port_ok = True
                    except ValueError:
                        port_ok = False
                    # No userinfo: this URL is handed to every customer as
                    # the Mini App button, credentials included.
                    if not parsed.hostname or not port_ok \
                            or parsed.username or parsed.password \
                            or any(ord(ch) <= 0x20 for ch in value) \
                            or parsed.path not in ("", "/") \
                            or parsed.query or parsed.fragment \
                            or not (parsed.scheme == "https"
                                    or (local and parsed.scheme == "http")):
                        raise ValueError(
                            "آدرس عمومی باید دامنه HTTPS بدون مسیر باشد "
                            "(مثل https://panel.example.com).")
            elif key == "zarinpal_merchant_id":
                if value and not re.fullmatch(r"[A-Za-z0-9-]{10,64}", value):
                    raise ValueError("مرچنت آی‌دی زرین‌پال معتبر نیست.")
            elif key in ("welcome_text", "rules_text"):
                if len(value) > 2000:
                    raise ValueError("متن بیش از حد طولانی است.")
            elif len(value) > 200:
                raise ValueError("مقدار تنظیم بیش از حد طولانی است.")
            values[key] = value
        for coin_key, _label in bot.CRYPTOS:
            key = crypto_setting_key(coin_key)
            if key in form:
                value = form[key].strip()
                if len(value) > 200 or any(ch.isspace() for ch in value):
                    raise ValueError("آدرس کیف‌پول ارز دیجیتال معتبر نیست.")
                values[key] = value
        if crypto_setting_key("usdt_trc20") in values:
            # The per-coin field now owns USDT-TRC20; clear the legacy
            # fallback so clearing the field really disables it.
            values["crypto_wallet"] = ""
        for key, _label in SETTING_TOGGLES:
            if key in form:
                values[key] = "1" if form.get(key) == "1" else "0"
            elif "_toggles" in form:
                values[key] = "0"  # unchecked checkbox in the real form
        if form.get("default_language") in ("fa", "en"):
            values["default_language"] = form["default_language"]
        return values

def main(argv=None):
    parser = argparse.ArgumentParser(description="NexusShop web admin panel")
    parser.add_argument("--hash-password", action="store_true",
                        help="prompt for a password and print its hash for the env file")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=PORT)
    args = parser.parse_args(argv)
    if args.hash_password:
        import getpass
        username = input("نام کاربری وب‌پنل / Web panel username [admin]: ").strip() or "admin"
        if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", username):
            print("نام کاربری باید ۳ تا ۳۲ حرف انگلیسی/عدد باشد.", file=sys.stderr)
            return 2
        password = getpass.getpass("رمز وب‌پنل / Web panel password: ")
        if not 8 <= len(password) <= 256:
            print("رمز باید ۸ تا ۲۵۶ حرف باشد.", file=sys.stderr)
            return 2
        if password != getpass.getpass("تکرار رمز / Repeat: "):
            print("رمزها یکی نیستند.", file=sys.stderr)
            return 2
        print("WEBPANEL_USERNAME=" + username)
        print("WEBPANEL_PASSWORD_HASH=" + hash_password(password))
        return 0
    if not valid_password_hash(PASSWORD_HASH):
        print("WEBPANEL_PASSWORD_HASH is not set or malformed; "
              "run: python3 webpanel.py --hash-password", file=sys.stderr)
        return 2
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,32}", USERNAME):
        print("WEBPANEL_USERNAME is invalid (3-32 chars: letters/digits/_.-)",
              file=sys.stderr)
        return 2
    if not 1 <= args.port <= 65535:
        print("WEBPANEL_PORT is invalid", file=sys.stderr)
        return 2
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    log_event("info", f"webpanel started on {args.host}:{args.port}")
    print(f"NexusShop web panel: http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
