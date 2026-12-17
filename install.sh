#!/usr/bin/env bash
# NexusShop installer / manager — Ubuntu & Debian (systemd)
# Menu: install, update (with rollback), remove, restart, status, backup,
# restore, change token/admin, logs, start/stop, web panel (subdomain,
# HTTPS, port, username, password), health check.
set -euo pipefail

APP_NAME="nexusshop"
APP_DIR="${NEXUSSHOP_APP_DIR:-/opt/nexusshop}"
DATA_DIR="${NEXUSSHOP_DATA_DIR:-/var/lib/nexusshop}"
ENV_DIR="${NEXUSSHOP_ENV_DIR:-/etc/nexusshop}"
ENV_FILE="${NEXUSSHOP_ENV_FILE:-$ENV_DIR/nexusshop.env}"
BACKUP_DIR="${NEXUSSHOP_BACKUP_DIR:-/var/backups/nexusshop}"
SERVICE_FILE="${NEXUSSHOP_SERVICE_FILE:-/etc/systemd/system/nexusshop.service}"
WEB_SERVICE_FILE="${NEXUSSHOP_WEB_SERVICE_FILE:-/etc/systemd/system/nexusshop-web.service}"
CLI_BIN="${NEXUSSHOP_CLI_BIN:-/usr/local/bin/nexusshop}"
SERVICE_USER="${NEXUSSHOP_SERVICE_USER:-nexusshop}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo "$PWD")"
REPO_URL="${NEXUSSHOP_REPO:-}"
NGINX_AVAILABLE_DIR="${NEXUSSHOP_NGINX_AVAILABLE_DIR:-/etc/nginx/sites-available}"
NGINX_ENABLED_DIR="${NEXUSSHOP_NGINX_ENABLED_DIR:-/etc/nginx/sites-enabled}"
NGINX_CONF_DIR="${NEXUSSHOP_NGINX_CONF_DIR:-/etc/nginx/conf.d}"
NGINX_SITE_NAME="nexusshop.conf"
HEALTH_TIMEOUT="${NEXUSSHOP_HEALTH_TIMEOUT:-20}"
HEALTH_SETTLE="${NEXUSSHOP_HEALTH_SETTLE:-2}"
LAST_BACKUP_FILE=""
FETCH_TMP=""
CLI_OK=0
LOCK_FILE="${NEXUSSHOP_LOCK_FILE:-/run/lock/nexusshop-manager.lock}"
# Test-only escape hatch: the unit tests use a fake layout under /tmp,
# which validate_layout otherwise rejects (PrivateTmp/ProtectHome in the
# units would hide a real install placed there).
ALLOW_TMP_LAYOUT="${NEXUSSHOP_ALLOW_TMP_LAYOUT:-0}"
# Mount-namespace sandbox for the units: auto (probe), on, or off.
SANDBOX_MODE="${NEXUSSHOP_SANDBOX:-auto}"
SANDBOX_OK=""
SANDBOX_WARNED=0
# Filled by the wizard / change flows; consumed by apply_webpanel_network.
WEBPANEL_EMAIL_INPUT=""
WEBPANEL_OLD_PORT=""

say() { printf '%s\n' "$*"; }
err() { printf '❌ %s\n' "$*" >&2; }
need_root() {
  if [ "$(id -u)" -ne 0 ]; then
    err "این اسکریپت باید با root یا sudo اجرا شود / Run as root or with sudo."
    exit 1
  fi
}
confirm() {
  local prompt="$1" ans=""
  read -r -p "$prompt [y/N] " ans || true
  case "$ans" in y|Y|yes|YES|بله) return 0;; *) return 1;; esac
}
# Prompt readers that fail on EOF instead of letting validation loops
# spin forever on a closed stdin (Ctrl-D, non-interactive run). An
# empty line is still a successful read (defaults apply).
read_input() {
  local _var="$1" _prompt="$2" _val=""
  if ! read -r -p "$_prompt" _val && [ -z "$_val" ]; then
    err "ورودی بسته شد؛ عملیات لغو شد."
    return 1
  fi
  printf -v "$_var" '%s' "$_val"
}
read_secret() {
  local _var="$1" _prompt="$2" _val=""
  if ! read -r -s -p "$_prompt" _val && [ -z "$_val" ]; then
    echo >&2
    err "ورودی بسته شد؛ عملیات لغو شد."
    return 1
  fi
  echo >&2
  printf -v "$_var" '%s' "$_val"
}
installed() { [ -f "$SERVICE_FILE" ] && [ -f "$APP_DIR/bot.py" ]; }
any_artifact() {
  [ -f "$SERVICE_FILE" ] || [ -f "$WEB_SERVICE_FILE" ] \
    || [ -f "$APP_DIR/bot.py" ] || [ -f "$ENV_FILE" ] || [ -d "$DATA_DIR" ]
}
webpanel_configured() {
  [ -f "$ENV_FILE" ] && grep -q '^WEBPANEL_PASSWORD_HASH=.' "$ENV_FILE" 2>/dev/null
}

# Refuse to rm -rf / swap anything that is not a plausible app directory.
safe_dir_guard() {
  local path="$1" label="${2:-path}"
  case "$path" in
    ""|"/"|"/bin"|"/boot"|"/dev"|"/etc"|"/home"|"/lib"|"/lib64"|"/opt"|\
    "/proc"|"/root"|"/run"|"/sbin"|"/sys"|"/tmp"|"/usr"|"/var"|*..*)
      err "مسیر ناامن برای $label: '$path' — عملیات متوقف شد."
      return 1;;
    /*) return 0;;
    *) err "مسیر $label باید مطلق باشد: '$path'"; return 1;;
  esac
}
paths_overlap() {
  # True when $1 == $2 or one is nested inside the other. Nesting the
  # layout dirs breaks remove (rm -rf APP would take DATA with it),
  # backup (BACKUP inside DATA backs itself up, growing every time)
  # and permissions (fix_permissions would fight itself).
  case "$1/" in "$2/"*) return 0;; esac
  case "$2/" in "$1/"*) return 0;; esac
  return 1
}
validate_layout() {
  local p=""
  # Strip trailing slashes so prefix checks and unit paths stay clean.
  APP_DIR="${APP_DIR%/}"; DATA_DIR="${DATA_DIR%/}"
  ENV_DIR="${ENV_DIR%/}"; BACKUP_DIR="${BACKUP_DIR%/}"
  for p in "$APP_DIR" "$DATA_DIR" "$ENV_DIR" "$BACKUP_DIR" \
           "$SERVICE_FILE" "$WEB_SERVICE_FILE" "$CLI_BIN" "$ENV_FILE"; do
    case "$p" in
      /*) ;;
      *) err "مسیر باید مطلق باشد: '$p'"; return 1;;
    esac
    # Paths land unquoted in systemd units (ExecStart, ReadWritePaths,
    # EnvironmentFile): whitespace splits them, % starts a systemd
    # specifier, quotes/backslash start unit-file escaping.
    case "$p" in
      *[[:space:]]*|*%*|*'"'*|*"'"*|*\\*)
        err "مسیر نباید فاصله یا % یا کوتیشن داشته باشد: '$p'"; return 1;;
    esac
  done
  safe_dir_guard "$APP_DIR" "APP_DIR" || return 1
  safe_dir_guard "$DATA_DIR" "DATA_DIR" || return 1
  safe_dir_guard "$ENV_DIR" "ENV_DIR" || return 1
  safe_dir_guard "$BACKUP_DIR" "BACKUP_DIR" || return 1
  if [ "$ALLOW_TMP_LAYOUT" != "1" ]; then
    # The units use PrivateTmp + ProtectHome: an install under /tmp,
    # /home or /root would be invisible to the service (and /tmp is
    # wiped on reboot), so the bot would crash-loop on a missing DB.
    for p in "$APP_DIR" "$DATA_DIR" "$ENV_DIR" "$BACKUP_DIR"; do
      case "$p" in
        /tmp/*|/var/tmp/*|/home/*|/root/*|/run/*|/dev/*|/proc/*|/sys/*)
          err "مسیر $p برای نصب مناسب نیست (سرویس با PrivateTmp/ProtectHome آن را نمی‌بیند)."
          return 1;;
      esac
    done
  fi
  case "$CLI_BIN" in
    /*/nexusshop) ;;
    *) err "مسیر دستور nexusshop باید مطلق و به nexusshop ختم شود: '$CLI_BIN'"; return 1;;
  esac
  case "$ENV_FILE" in
    "$ENV_DIR"/*) ;;
    *) err "فایل تنظیمات باید داخل پوشه تنظیمات باشد: '$ENV_FILE'"; return 1;;
  esac
  local -a dirs=("$APP_DIR" "$DATA_DIR" "$ENV_DIR" "$BACKUP_DIR")
  local i=0 j=0
  for i in 0 1 2 3; do
    for j in 0 1 2 3; do
      if [ "$i" -lt "$j" ] && paths_overlap "${dirs[$i]}" "${dirs[$j]}"; then
        err "مسیرهای نصب نباید یکی یا داخل هم باشند: ${dirs[$i]} و ${dirs[$j]}"
        return 1
      fi
    done
  done
}
# One manager at a time: a menu update racing a CLI backup/restore can
# swap code or data under the other. Held on fd 9 for the process (or
# menu-action subshell) lifetime; read-only commands skip it.
acquire_lock() {
  [ -n "${NEXUSSHOP_LOCK_HELD:-}" ] && return 0
  command -v flock >/dev/null 2>&1 || return 0
  mkdir -p "$(dirname "$LOCK_FILE")" 2>/dev/null || return 0
  exec 9>"$LOCK_FILE" || return 0
  if ! flock -n 9; then
    err "یک عملیات مدیریت NexusShop دیگر در حال اجراست؛ صبر کنید و دوباره تلاش کنید."
    return 1
  fi
  NEXUSSHOP_LOCK_HELD=1
  export NEXUSSHOP_LOCK_HELD
}
run_action() {
  acquire_lock || return 1
  "$@"
}
check_systemd() {
  if ! command -v systemctl >/dev/null 2>&1 || [ ! -d /run/systemd/system ]; then
    err "systemd پیدا نشد؛ NexusShop به سرور اوبونتو/دبیان با systemd نیاز دارد."
    return 1
  fi
}

# ---------------------------------------------------------------- env file
set_env() {
  # set_env KEY VALUE — atomic update/append in ENV_FILE (never sourced).
  local key="$1" value="$2"
  case "$value" in
    *$'\n'*|*$'\r'*) err "مقدار $key نباید چندخطی باشد."; return 1;;
  esac
  mkdir -p "$ENV_DIR"; chmod 700 "$ENV_DIR" 2>/dev/null || true
  touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
  NEXUSSHOP_SETENV_VALUE="$value" python3 - "$ENV_FILE" "$key" <<'PY'
import os, pathlib, sys, tempfile
path, key = pathlib.Path(sys.argv[1]), sys.argv[2]
value = os.environ["NEXUSSHOP_SETENV_VALUE"]
# systemd's EnvironmentFile parser trims unquoted values and treats a
# leading quote as quoting; quote values that need it (shop names with
# spaces/quotes) so the service sees exactly what was typed. Plain
# values (token, hash, domain) stay unquoted and greppable.
if value != value.strip() or any(c in value for c in ' \t"\'#\\'):
    value = '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
out, done = [], False
for line in lines:
    if line.startswith(key + "="):
        if not done:
            out.append(f"{key}={value}"); done = True
    else:
        out.append(line)
if not done:
    out.append(f"{key}={value}")
fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".nexusshop-env-")
try:
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
except BaseException:
    try: os.unlink(tmp)
    except OSError: pass
    raise
PY
  chmod 600 "$ENV_FILE"
}
get_env() {
  [ -f "$ENV_FILE" ] || return 0
  local value=""
  value="$(sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1)"
  case "$value" in
    \"*\")
      # Undo set_env's systemd-style quoting.
      printf '%s' "$value" | python3 -c '
import ast, sys
raw = sys.stdin.read().strip()
try:
    sys.stdout.write(ast.literal_eval(raw))
except Exception:
    sys.stdout.write(raw[1:-1])
' 2>/dev/null || printf '%s' "$value";;
    *) printf '%s' "$value";;
  esac
}

# ---------------------------------------------------------------- validators
valid_domain() {
  [[ "$1" =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]]
}
normalize_domain() {
  local d="$1"
  d="$(printf '%s' "$d" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
  d="${d#http://}"; d="${d#https://}"; d="${d%%/*}"; d="${d%%:*}"; d="${d%.}"
  printf '%s' "$d"
}
valid_port() {
  [[ "$1" =~ ^[0-9]+$ ]] && [ "$((10#$1))" -ge 1 ] && [ "$((10#$1))" -le 65535 ]
}
# The web panel runs as a non-root service user, so it cannot bind <1024.
valid_webpanel_port() {
  valid_port "$1" && [ "$((10#$1))" -ge 1024 ]
}
valid_web_username() {
  [[ "$1" =~ ^[A-Za-z0-9_.-]{3,32}$ ]]
}
valid_token_format() {
  [[ "$1" =~ ^[0-9]{5,}:[A-Za-z0-9_-]{30,}$ ]]
}
valid_admin() {
  # Numeric Telegram ID, or username (with or without @).
  [[ "$1" =~ ^[0-9]{5,}$ ]] || [[ "$1" =~ ^@?[A-Za-z][A-Za-z0-9_]{4,31}$ ]]
}
valid_email() {
  [[ "$1" =~ ^[^@[:space:]]+@[^@[:space:]]+\.[^@[:space:]]+$ ]]
}
port_in_use() {
  python3 - "$1" <<'PY'
import socket, sys
s = socket.socket()
s.settimeout(1)
raise SystemExit(0 if s.connect_ex(("127.0.0.1", int(sys.argv[1]))) == 0 else 1)
PY
}
public_ip() {
  local ip="" url=""
  for url in "https://api.ipify.org" "https://ifconfig.me/ip"; do
    ip="$(curl -fsS --max-time 5 "$url" 2>/dev/null | tr -d '[:space:]' || true)"
    if [[ "$ip" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then printf '%s' "$ip"; return; fi
  done
  ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
  printf '%s' "${ip:-SERVER_IP}"
}

# ---------------------------------------------------------------- permissions
ensure_service_user() {
  # The units name User=$SERVICE_USER and Group=$SERVICE_USER: both
  # must exist or systemd refuses to start (217/USER, 216/GROUP).
  # Called on install, update, restore and web-panel setup so a
  # deleted user/group (or a restore onto a fresh server) self-heals
  # instead of crash-looping.
  if [ "$SERVICE_USER" = "root" ] \
      || ! [[ "$SERVICE_USER" =~ ^[a-z_][a-z0-9_-]*$ ]]; then
    err "کاربر سرویس معتبر نیست: '$SERVICE_USER' (نباید root باشد)."
    return 1
  fi
  mkdir -p "$DATA_DIR"
  if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --no-create-home --home-dir "$DATA_DIR" \
        --shell /usr/sbin/nologin "$SERVICE_USER" 2>/dev/null \
      || useradd --system --no-create-home --home-dir "$DATA_DIR" \
        --shell /sbin/nologin "$SERVICE_USER" \
      || { err "ساخت کاربر سیستمی $SERVICE_USER ناموفق بود."; return 1; }
  fi
  if ! getent group "$SERVICE_USER" >/dev/null 2>&1; then
    groupadd --system "$SERVICE_USER" 2>/dev/null \
      || { err "ساخت گروه سیستمی $SERVICE_USER ناموفق بود."; return 1; }
  fi
}
fix_permissions() {
  # Code: root-owned, world-readable. Data/env/backups: private.
  # The env file is read by systemd (as root) before dropping privileges,
  # so 600 root:root still works for the service user.
  mkdir -p "$APP_DIR" "$DATA_DIR" "$ENV_DIR" "$BACKUP_DIR"
  if [ "$(id -u)" -eq 0 ]; then
    chown -R root:root "$APP_DIR"
    if id "$SERVICE_USER" >/dev/null 2>&1; then
      chown -R "$SERVICE_USER" "$DATA_DIR"
    fi
    # Recursive: a restored env dir can carry foreign owners/modes
    # from the archive (old Python tarfile without data filter).
    chown -R root:root "$ENV_DIR" 2>/dev/null || true
    chown root:root "$BACKUP_DIR" 2>/dev/null || true
    [ -f "$ENV_FILE" ] && chown root:root "$ENV_FILE"
  fi
  chmod 755 "$APP_DIR"
  find "$APP_DIR" -maxdepth 1 -type f -exec chmod 644 {} + 2>/dev/null || true
  [ -f "$APP_DIR/install.sh" ] && chmod 755 "$APP_DIR/install.sh"
  if [ -d "$APP_DIR/vendor" ]; then
    find "$APP_DIR/vendor" -type d -exec chmod 755 {} + 2>/dev/null || true
    find "$APP_DIR/vendor" -type f -exec chmod 644 {} + 2>/dev/null || true
  fi
  # A copied .git can contain a credentialed remote URL: root-only.
  [ -d "$APP_DIR/.git" ] && chmod 700 "$APP_DIR/.git"
  chmod 700 "$DATA_DIR" "$ENV_DIR" "$BACKUP_DIR"
  find "$DATA_DIR" -type d -exec chmod 700 {} + 2>/dev/null || true
  find "$DATA_DIR" -type f -exec chmod 600 {} + 2>/dev/null || true
  find "$ENV_DIR" -type d -exec chmod 700 {} + 2>/dev/null || true
  find "$ENV_DIR" -type f -exec chmod 600 {} + 2>/dev/null || true
  [ -f "$ENV_FILE" ] && chmod 600 "$ENV_FILE"
  chmod 600 "$BACKUP_DIR"/nexusshop-backup-*.tar.gz \
            "$BACKUP_DIR"/nexusshop-backup-*.tar.gz.sha256 2>/dev/null || true
  [ -f "$SERVICE_FILE" ] && chmod 644 "$SERVICE_FILE"
  [ -f "$WEB_SERVICE_FILE" ] && chmod 644 "$WEB_SERVICE_FILE"
  return 0
}

# ---------------------------------------------------------------- CLI command
# Typing `nexusshop` on the server opens this management menu; subcommands
# (nexusshop update|restart|status|logs|backup|webpanel|uninstall|...) run
# the matching action directly. The wrapper carries a marker line so
# uninstall only ever removes our own file, never a foreign program
# that happens to share the name.
CLI_MARKER="# NexusShop management command (installed by NexusShop install.sh)"
install_cli_command() {
  local dir="" tmp=""
  dir="$(dirname "$CLI_BIN")"
  mkdir -p "$dir" || return 1
  if [ -e "$CLI_BIN" ] && [ ! -L "$CLI_BIN" ] \
      && ! grep -qF "$CLI_MARKER" "$CLI_BIN" 2>/dev/null; then
    err "فایل $CLI_BIN از قبل هست و مال NexusShop نیست؛ دستش نزدم. برای مدیریت: sudo bash $APP_DIR/install.sh"
    return 1
  fi
  tmp="$dir/.nexusshop-cli.$$"
  {
    printf '#!/usr/bin/env bash\n'
    printf '%s\n' "$CLI_MARKER"
    printf 'if [ "$(id -u)" -ne 0 ] && command -v sudo >/dev/null 2>&1; then\n'
    printf '  case "${1:-menu}" in -h|--help|help) ;; *) exec sudo bash %q "$@";; esac\n' "$APP_DIR/install.sh"
    printf 'fi\n'
    printf 'exec bash %q "$@"\n' "$APP_DIR/install.sh"
  } > "$tmp" || { rm -f "$tmp"; return 1; }
  chmod 755 "$tmp"
  mv -f "$tmp" "$CLI_BIN" || { rm -f "$tmp"; return 1; }
  CLI_OK=1
}
remove_cli_command() {
  if [ -f "$CLI_BIN" ] && grep -qF "$CLI_MARKER" "$CLI_BIN" 2>/dev/null; then
    rm -f "$CLI_BIN"
    say "🗑 دستور nexusshop از $CLI_BIN حذف شد."
  elif [ -L "$CLI_BIN" ] && [ "$(readlink "$CLI_BIN" 2>/dev/null)" = "$APP_DIR/install.sh" ]; then
    rm -f "$CLI_BIN"
  fi
  return 0
}

# ---------------------------------------------------------------- packages
detect_os() {
  # Ubuntu 20.04/22.04/24.04 and Debian are the tested targets.
  local id="" version=""
  if [ -r /etc/os-release ]; then
    id="$(sed -n 's/^ID=//p' /etc/os-release | tr -d '"')"
    version="$(sed -n 's/^VERSION_ID=//p' /etc/os-release | tr -d '"')"
  fi
  case "$id:$version" in
    ubuntu:20.04|ubuntu:22.04|ubuntu:24.04|debian:*)
      say "🖥 سیستم‌عامل: $id $version (پشتیبانی‌شده)";;
    ubuntu:*)
      say "⚠️ اوبونتو $version تست نشده؛ نسخه‌های تست‌شده 20.04 و 22.04 و 24.04 هستند. ادامه می‌دهم…";;
    "") say "⚠️ سیستم‌عامل مشخص نشد؛ ادامه می‌دهم…";;
    *) say "⚠️ $id $version تست نشده؛ NexusShop برای اوبونتو/دبیان بهینه شده. ادامه می‌دهم…";;
  esac
}
apt_install() {
  # Non-interactive, wait for the dpkg lock (unattended-upgrades on a
  # fresh Ubuntu often holds it), never prompt for service restarts.
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
    apt-get -o DPkg::Lock::Timeout=180 install -y "$@"
}
apt_update() {
  DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
    apt-get -o DPkg::Lock::Timeout=180 update -y
}
base_packages_present() {
  # Everything the installer/bot actually execs or imports. Missing
  # sqlite3/ssl/ca-certificates (minimal images) used to slip past
  # this check, skip apt, then fail verify_python or every Telegram
  # HTTPS call with no way for the installer to repair it.
  command -v python3 >/dev/null 2>&1 && command -v curl >/dev/null 2>&1 \
    && command -v git >/dev/null 2>&1 && command -v tar >/dev/null 2>&1 \
    && command -v hostname >/dev/null 2>&1 \
    && command -v awk >/dev/null 2>&1 \
    && [ -f /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf ] \
    && [ -f /usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf ] \
    && [ -f /etc/ssl/certs/ca-certificates.crt ] \
    && python3 -c 'import PIL, sqlite3, ssl' >/dev/null 2>&1
}
install_packages() {
  detect_os
  if command -v apt-get >/dev/null 2>&1; then
    if base_packages_present; then
      say "📦 پیش‌نیازها از قبل نصب‌اند؛ apt رد شد."
    else
      apt_update || { err "apt-get update ناموفق بود؛ اینترنت/مخازن را چک کنید."; return 1; }
      apt_install python3 python3-pil fonts-dejavu-core \
        ca-certificates curl git tar hostname mawk \
        || { err "نصب پیش‌نیازها با apt ناموفق بود."; return 1; }
    fi
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y python3 python3-pillow ca-certificates curl git tar \
      || { err "نصب پیش‌نیازها با dnf ناموفق بود."; return 1; }
  elif command -v yum >/dev/null 2>&1; then
    yum install -y python3 python3-pillow ca-certificates curl git tar \
      || { err "نصب پیش‌نیازها با yum ناموفق بود."; return 1; }
  else
    err "مدیر بسته پشتیبانی‌شده پیدا نشد (apt/dnf/yum). Python 3.8+ و Pillow را دستی نصب کنید."
    return 1
  fi
  verify_python
}
verify_python() {
  python3 - <<'PY' || { err "Python 3.8+ با Pillow و sqlite3 و ssl لازم است (python3-pil / python3-pillow)."; return 1; }
import sqlite3, ssl, sys  # noqa: F401
# Ubuntu 20.04 ships Python 3.8; the code is kept 3.8-compatible.
assert sys.version_info >= (3, 8), sys.version
import PIL  # noqa: F401
PY
}

# ---------------------------------------------------------------- source
# git must never block on a credential/host-key prompt (fresh Ubuntu
# root has no known_hosts entry for github.com): fail fast instead.
git_noninteractive() {
  GIT_TERMINAL_PROMPT=0 \
  GIT_SSH_COMMAND="ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new" \
    git "$@"
}
fetch_source() {
  # Echoes a directory containing bot.py. Callers capture stdout with
  # $(...), so a FETCH_TMP set here would die with the subshell: the
  # clone dir carries a marker file and cleanup_fetch_tmp removes it
  # by path. (The old code leaked the clone — .git/config included,
  # credentialed remote URL and all — into /tmp on every install.)
  if [ -f "$SCRIPT_DIR/bot.py" ] && [ "$SCRIPT_DIR" != "$APP_DIR" ]; then
    echo "$SCRIPT_DIR"; return 0
  fi
  if [ -z "$REPO_URL" ]; then
    read -r -p "آدرس گیت‌هاب NexusShop / GitHub repo URL: " REPO_URL || true
  fi
  case "$REPO_URL" in
    https://*|git@*|ssh://*|/*|./*|../*) ;;
    *) err "آدرس ریپو معتبر نیست: $REPO_URL"; return 1;;
  esac
  FETCH_TMP="$(mktemp -d)"
  : > "$FETCH_TMP/.nexusshop-fetch"
  if ! git_noninteractive clone --depth 1 -- "$REPO_URL" "$FETCH_TMP/NexusShop" >&2; then
    rm -rf "$FETCH_TMP"; FETCH_TMP=""
    err "دانلود از گیت‌هاب ناموفق بود: $REPO_URL"
    return 1
  fi
  echo "$FETCH_TMP/NexusShop"
}
cleanup_fetch_tmp() {
  # cleanup_fetch_tmp SRC — remove SRC's parent only when fetch_source
  # created it (marker present); a user's own ~/NexusShop clone is safe.
  local src="${1:-}" parent=""
  [ -n "$src" ] || return 0
  parent="$(dirname "$src")"
  if [ "$(basename "$src")" = "NexusShop" ] && [ -f "$parent/.nexusshop-fetch" ]; then
    rm -rf "$parent"
  fi
  FETCH_TMP=""
  return 0
}
validate_source() {
  # A source tree must be complete and syntactically valid before it is
  # allowed anywhere near the live install.
  local src="$1" f=""
  for f in bot.py webpanel.py install.sh; do
    if [ ! -s "$src/$f" ]; then
      err "فایل $f در منبع پیدا نشد یا خالی است: $src"
      return 1
    fi
  done
  python3 - "$src/bot.py" "$src/webpanel.py" <<'PY' || { err "کد جدید خطای نحوی دارد؛ نصب/آپدیت متوقف شد."; return 1; }
import pathlib, sys
for name in sys.argv[1:]:
    compile(pathlib.Path(name).read_text(encoding="utf-8"), name, "exec")
PY
  bash -n "$src/install.sh" || { err "install.sh جدید خطای نحوی دارد."; return 1; }
  if [ ! -d "$src/vendor/segno" ]; then
    say "⚠️ پوشه vendor/segno در منبع نیست؛ QR ممکن است کار نکند."
  fi
}
copy_app() {
  # Copy code only; never a database, env file or admin list. Files are
  # replaced by rename (new inode), so replacing install.sh while bash is
  # running it — or bot.py while it runs — cannot corrupt the reader.
  local src="$1" f="" tmp=""
  if [ "$(cd "$src" 2>/dev/null && pwd)" = "$(cd "$APP_DIR" 2>/dev/null && pwd)" ]; then
    say "ℹ️ منبع همان پوشه نصب است؛ کپی لازم نیست."
    return 0
  fi
  validate_source "$src" || return 1
  mkdir -p "$APP_DIR"
  # Whitelist only: never .env/bot.db/admins.json from a source tree.
  # The .service/README/.env.example copies are reference material in
  # APP_DIR (the live units are generated by write_service).
  for f in bot.py webpanel.py plans.example.json banner.jpg install.sh \
           nexusshop.service nexusshop-web.service README.md .env.example \
           requirements.txt; do
    [ -f "$src/$f" ] || continue
    tmp="$APP_DIR/.$f.new.$$"
    cp -f "$src/$f" "$tmp"
    chmod 644 "$tmp"; [ "$f" = "install.sh" ] && chmod 755 "$tmp"
    mv -f "$tmp" "$APP_DIR/$f"
  done
  if [ -d "$src/vendor" ]; then
    rm -rf "$APP_DIR/.vendor.new.$$" "$APP_DIR/.vendor.old.$$"
    cp -r "$src/vendor" "$APP_DIR/.vendor.new.$$"
    [ -d "$APP_DIR/vendor" ] && mv "$APP_DIR/vendor" "$APP_DIR/.vendor.old.$$"
    mv "$APP_DIR/.vendor.new.$$" "$APP_DIR/vendor"
    rm -rf "$APP_DIR/.vendor.old.$$"
  fi
  if [ -d "$src/.git" ]; then
    rm -rf "$APP_DIR/.git.new.$$" "$APP_DIR/.git.old.$$"
    if cp -r "$src/.git" "$APP_DIR/.git.new.$$" 2>/dev/null; then
      [ -d "$APP_DIR/.git" ] && mv "$APP_DIR/.git" "$APP_DIR/.git.old.$$"
      mv "$APP_DIR/.git.new.$$" "$APP_DIR/.git"
      rm -rf "$APP_DIR/.git.old.$$"
      chmod 700 "$APP_DIR/.git"
    else
      rm -rf "$APP_DIR/.git.new.$$"
      say "⚠️ کپی .git ناموفق بود؛ آپدیت بعدی از روی فایل‌ها انجام می‌شود."
    fi
  fi
}

# ---------------------------------------------------------------- services
sandbox_supported() {
  # The mount-namespace sandbox (PrivateTmp/PrivateDevices/
  # ProtectSystem/ProtectHome/ReadWritePaths) fails with
  # 226/NAMESPACE on containerised servers (LXC/OpenVZ-style VPS with
  # locked mounts) even though systemd itself runs fine there — the
  # bot then crash-loops and install reports failure. Probe once with
  # a throwaway transient unit carrying the same directives; when the
  # probe fails, units are written without the mount sandbox (the
  # service user, NoNewPrivileges, empty CapabilityBoundingSet and
  # UMask still apply).
  case "$SANDBOX_MODE" in
    on) return 0;;
    off) return 1;;
  esac
  if [ -n "$SANDBOX_OK" ]; then
    [ "$SANDBOX_OK" = "1" ]
    return
  fi
  SANDBOX_OK=0
  command -v systemd-run >/dev/null 2>&1 || return 1
  mkdir -p "$DATA_DIR" 2>/dev/null || true
  if systemd-run --quiet --wait --collect \
       --unit="nexusshop-sandbox-probe-$$" \
       -p PrivateTmp=true -p PrivateDevices=true \
       -p ProtectSystem=strict -p ProtectHome=true \
       -p "ReadWritePaths=$DATA_DIR" \
       /bin/true >/dev/null 2>&1; then
    SANDBOX_OK=1
    return 0
  fi
  return 1
}
sandbox_lines() {
  if sandbox_supported; then
    printf 'PrivateTmp=true\nPrivateDevices=true\nProtectSystem=strict\nProtectHome=true\nReadWritePaths=%s\n' "$DATA_DIR"
  else
    if [ "$SANDBOX_WARNED" != "1" ]; then
      SANDBOX_WARNED=1
      say "⚠️ سندباکس systemd روی این سرور کار نمی‌کند (سرور کانتینری؟)؛ سرویس‌ها بدون سندباکس mount اجرا می‌شوند تا ربات بالا بیاید." >&2
    fi
    printf '# mount sandbox disabled: not supported on this server (226/NAMESPACE)\n'
  fi
}
write_service() {
  # Atomic replace: a truncated unit file (interrupted write) would
  # leave systemd with a broken service. PYTHONUNBUFFERED so print()
  # reaches journalctl immediately instead of sitting in a block
  # buffer; PYTHONDONTWRITEBYTECODE because APP_DIR is read-only
  # under ProtectSystem=strict; LANG for Persian log output.
  local tmp=""
  mkdir -p "$(dirname "$SERVICE_FILE")"
  tmp="$SERVICE_FILE.new.$$"
  cat > "$tmp" <<EOF
[Unit]
Description=NexusShop Telegram VPN sales bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
Environment=PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 LANG=C.UTF-8
ExecStart=/usr/bin/python3 $APP_DIR/bot.py
Restart=always
RestartSec=5
TimeoutStopSec=20
LimitNOFILE=65536
UMask=0077
NoNewPrivileges=true
CapabilityBoundingSet=
$(sandbox_lines)

[Install]
WantedBy=multi-user.target
EOF
  chmod 644 "$tmp"
  mv -f "$tmp" "$SERVICE_FILE"
  systemctl daemon-reload
}
write_web_service() {
  local tmp=""
  mkdir -p "$(dirname "$WEB_SERVICE_FILE")"
  tmp="$WEB_SERVICE_FILE.new.$$"
  cat > "$tmp" <<EOF
[Unit]
Description=NexusShop web admin panel
After=network-online.target nexusshop.service
Wants=network-online.target

[Service]
Type=simple
User=$SERVICE_USER
Group=$SERVICE_USER
WorkingDirectory=$APP_DIR
EnvironmentFile=$ENV_FILE
Environment=PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 LANG=C.UTF-8
ExecStart=/usr/bin/python3 $APP_DIR/webpanel.py
Restart=always
RestartSec=5
TimeoutStopSec=20
LimitNOFILE=65536
UMask=0077
NoNewPrivileges=true
CapabilityBoundingSet=
$(sandbox_lines)

[Install]
WantedBy=multi-user.target
EOF
  chmod 644 "$tmp"
  mv -f "$tmp" "$WEB_SERVICE_FILE"
  systemctl daemon-reload
}

# ---------------------------------------------------------------- health
health_check_unit() {
  # health_check_unit UNIT [HTTP_PORT] — active, stable PID, no restart
  # loop, and (for the web panel) answering HTTP on loopback.
  local unit="$1" port="${2:-}" deadline=$((SECONDS + HEALTH_TIMEOUT))
  local pid="" pid2="" restarts="" restarts2="" code=""
  say "🩺 بررسی سلامت $unit …"
  while [ "$SECONDS" -lt "$deadline" ]; do
    if systemctl is-active --quiet "$unit" 2>/dev/null; then
      pid="$(systemctl show -p MainPID --value "$unit" 2>/dev/null || echo 0)"
      restarts="$(systemctl show -p NRestarts --value "$unit" 2>/dev/null || echo 0)"
      if [ -n "$pid" ] && [ "$pid" != "0" ]; then
        sleep "$HEALTH_SETTLE"
        pid2="$(systemctl show -p MainPID --value "$unit" 2>/dev/null || echo 0)"
        restarts2="$(systemctl show -p NRestarts --value "$unit" 2>/dev/null || echo 0)"
        if systemctl is-active --quiet "$unit" 2>/dev/null \
            && [ "$pid2" = "$pid" ] && [ "$restarts2" = "$restarts" ]; then
          if [ -z "$port" ]; then
            say "✅ $unit سالم است (PID $pid)."
            return 0
          fi
          code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 \
                  "http://127.0.0.1:$port/login" 2>/dev/null || echo 000)"
          case "$code" in
            200|301|302|303)
              say "✅ $unit سالم است (PID $pid، HTTP $code)."
              return 0;;
          esac
        fi
      fi
    fi
    sleep 1
  done
  err "$unit سالم بالا نیامد. وضعیت و آخرین لاگ‌ها:"
  systemctl --no-pager --full status "$unit" 2>&1 | head -n 20 || true
  journalctl -u "$unit" -n 30 --no-pager 2>/dev/null || true
  return 1
}
health_check_all() {
  local failed=0 checked=0 port=""
  if [ -f "$SERVICE_FILE" ]; then
    checked=1
    health_check_unit nexusshop || failed=1
  fi
  if [ -f "$WEB_SERVICE_FILE" ]; then
    checked=1
    port="$(get_env WEBPANEL_PORT)"; port="${port:-8765}"
    health_check_unit nexusshop-web "$port" || failed=1
  fi
  if [ "$checked" -eq 0 ]; then
    err "هیچ سرویسی نصب نیست."
    return 1
  fi
  [ "$failed" -eq 0 ]
}
do_health() { health_check_all; }

# ---------------------------------------------------------------- firewall
# Best effort: ufw / firewalld when active. Cloud firewalls (provider
# panel) are outside the server and must be opened there too.
firewall_tool() {
  # LC_ALL=C: ufw localizes "Status: active" on some Ubuntu locales.
  if command -v ufw >/dev/null 2>&1 \
      && LC_ALL=C ufw status 2>/dev/null | grep -qi '^Status: active'; then
    echo ufw; return 0
  fi
  if command -v firewall-cmd >/dev/null 2>&1 \
      && firewall-cmd --state >/dev/null 2>&1; then
    echo firewalld; return 0
  fi
  echo none
}
open_firewall() {
  local tool port=""; tool="$(firewall_tool)"
  case "$tool" in
    ufw) for port in "$@"; do ufw allow "$port/tcp" >/dev/null 2>&1 || true; done
         say "🧱 فایروال ufw: پورت‌های $* باز شدند.";;
    firewalld) for port in "$@"; do
                 firewall-cmd --permanent --add-port="$port/tcp" >/dev/null 2>&1 || true
               done
               firewall-cmd --reload >/dev/null 2>&1 || true
               say "🧱 فایروال firewalld: پورت‌های $* باز شدند.";;
    *) say "🧱 فایروال فعالی (ufw/firewalld) پیدا نشد؛ اگر فایروال ابری دارید پورت‌های $* را آنجا باز کنید.";;
  esac
}
close_firewall() {
  local tool port=""; tool="$(firewall_tool)"
  case "$tool" in
    ufw) for port in "$@"; do ufw delete allow "$port/tcp" >/dev/null 2>&1 || true; done
         say "🧱 فایروال ufw: پورت‌های $* بسته شدند.";;
    firewalld) for port in "$@"; do
                 firewall-cmd --permanent --remove-port="$port/tcp" >/dev/null 2>&1 || true
               done
               firewall-cmd --reload >/dev/null 2>&1 || true
               say "🧱 فایروال firewalld: پورت‌های $* بسته شدند.";;
    *) : ;;  # nothing was opened by us through a local firewall
  esac
}

# ---------------------------------------------------------------- web panel
webpanel_url() {
  local domain port
  domain="$(get_env WEBPANEL_DOMAIN)"; port="$(get_env WEBPANEL_PORT)"; port="${port:-8765}"
  if [ -n "$domain" ]; then
    if [ "$(get_env WEBPANEL_HTTPS)" = "1" ]; then printf 'https://%s' "$domain"
    elif [ "$(get_env WEBPANEL_HOST)" = "0.0.0.0" ]; then printf 'http://%s:%s' "$domain" "$port"
    else printf 'http://%s' "$domain"; fi
  else
    printf 'http://%s:%s' "$(public_ip)" "$port"
  fi
}
print_webpanel_access() {
  local user; user="$(get_env WEBPANEL_USERNAME)"; user="${user:-admin}"
  say "🌐 لینک وب‌پنل / Web panel: $(webpanel_url)"
  say "👤 نام کاربری وب‌پنل / Username: $user"
  say "🔑 رمز وب‌پنل همان رمزی است که در نصب وارد کردید."
  if [ "$(get_env WEBPANEL_HTTPS)" = "1" ] && [ -n "$(get_env WEBPANEL_DOMAIN)" ]; then
    say "📱 مینی‌اپ فروشگاه / Mini App: https://$(get_env WEBPANEL_DOMAIN)/app"
  fi
  if [ -n "$(get_env ZARINPAL_MERCHANT_ID)" ]; then
    if [ -n "$(get_env PUBLIC_BASE_URL)" ]; then
      say "💳 درگاه زرین‌پال فعال است (کال‌بک: $(get_env PUBLIC_BASE_URL)/zarinpal/callback)"
    else
      say "⚠️ مرچنت زرین‌پال هست ولی دامنه HTTPS نیست؛ کال‌بک پرداخت کار نمی‌کند."
    fi
  fi
  if [ -z "$(get_env WEBPANEL_DOMAIN)" ]; then
    say "⚠️ بدون دامنه، لینک با آی‌پی و پورت است و HTTPS ندارد؛ برای امنیت بیشتر از منوی وب‌پنل یک زیردامنه وصل کنید."
  fi
}
render_nginx_site() {
  # render_nginx_site DOMAIN PORT
  cat <<EOF
# NexusShop web panel — managed by install.sh
server {
    listen 80;
    listen [::]:80;
    server_name $1;

    client_max_body_size 26m;

    location / {
        proxy_pass http://127.0.0.1:$2;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
EOF
}
nginx_site_path() {
  # Debian/Ubuntu layout only counts when nginx actually includes
  # sites-enabled; RHEL-style installs use conf.d. Creating a
  # sites-available dir on RHEL would produce a site nginx never loads.
  if [ -d "$NGINX_AVAILABLE_DIR" ] || [ -d "$NGINX_ENABLED_DIR" ]; then
    printf '%s/%s' "$NGINX_AVAILABLE_DIR" "$NGINX_SITE_NAME"
  elif [ -d "$NGINX_CONF_DIR" ]; then
    printf '%s/%s' "$NGINX_CONF_DIR" "$NGINX_SITE_NAME"
  else
    return 1
  fi
}
reload_nginx() {
  command -v nginx >/dev/null 2>&1 || return 1
  if ! nginx -t >/dev/null 2>&1; then
    err "تنظیمات nginx خطا دارد:"
    nginx -t || true
    return 1
  fi
  systemctl reload nginx 2>/dev/null || systemctl restart nginx 2>/dev/null \
    || nginx -s reload 2>/dev/null
}
write_nginx_site() {
  # write_nginx_site DOMAIN PORT — plain HTTP site; certbot adds HTTPS.
  # On any failure the previous site (if any) is put back, so a broken
  # config is never left enabled to break the next nginx restart.
  local domain="$1" port="$2" path="" backup="" other="" escaped="" tmp=""
  path="$(nginx_site_path)" || { err "پوشه تنظیمات nginx پیدا نشد."; return 1; }
  escaped="$(printf '%s' "$domain" | sed 's/\./\\./g')"
  other="$(grep -rl "server_name[^;]*\\b${escaped}\\b" \
      "$NGINX_AVAILABLE_DIR" "$NGINX_CONF_DIR" 2>/dev/null \
      | grep -v "^${path}$" | head -n 1 || true)"
  [ -n "$other" ] && say "⚠️ دامنه $domain در فایل دیگری هم هست: $other (ممکن است تداخل شود)"
  mkdir -p "$(dirname "$path")"
  if [ -f "$path" ]; then
    backup="$path.bak.$$"
    cp -f "$path" "$backup"
  fi
  tmp="$path.new.$$"
  if [ "$(get_env WEBPANEL_HTTPS)" = "1" ] && [ -f "$path" ] \
      && grep -q 'listen 443' "$path"; then
    # Keep certbot's HTTPS block; only move the upstream port.
    python3 - "$path" "$tmp" "$port" <<'PY'
import pathlib, re, sys
src, dst, port = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
text = src.read_text(encoding="utf-8")
text = re.sub(r"proxy_pass http://127\.0\.0\.1:\d+;",
              f"proxy_pass http://127.0.0.1:{port};", text)
dst.write_text(text, encoding="utf-8")
PY
  else
    render_nginx_site "$domain" "$port" > "$tmp"
  fi
  chmod 644 "$tmp"
  mv -f "$tmp" "$path"
  if [ "$path" = "$NGINX_AVAILABLE_DIR/$NGINX_SITE_NAME" ]; then
    mkdir -p "$NGINX_ENABLED_DIR"
    ln -sfn "$path" "$NGINX_ENABLED_DIR/$NGINX_SITE_NAME"
  fi
  if reload_nginx; then
    [ -n "$backup" ] && rm -f "$backup"
    return 0
  fi
  err "nginx با تنظیمات جدید بالا نیامد؛ تنظیمات قبلی برگردانده شد."
  if [ -n "$backup" ]; then
    mv -f "$backup" "$path"
  else
    rm -f "$path" "$NGINX_ENABLED_DIR/$NGINX_SITE_NAME"
  fi
  reload_nginx >/dev/null 2>&1 || true
  return 1
}
remove_nginx_site() {
  rm -f "$NGINX_AVAILABLE_DIR/$NGINX_SITE_NAME" \
        "$NGINX_ENABLED_DIR/$NGINX_SITE_NAME" \
        "$NGINX_CONF_DIR/$NGINX_SITE_NAME" \
        "$NGINX_AVAILABLE_DIR/$NGINX_SITE_NAME".bak.* \
        "$NGINX_CONF_DIR/$NGINX_SITE_NAME".bak.* 2>/dev/null || true
  if command -v nginx >/dev/null 2>&1; then
    reload_nginx >/dev/null 2>&1 \
      || say "⚠️ سایت NexusShop از nginx حذف شد ولی reload nginx ناموفق بود (تنظیمات دیگری خطا دارد؟)."
  fi
  return 0
}
certbot_nginx_plugin_present() {
  # certbot alone is not enough: --nginx needs the plugin package,
  # which a pre-existing certbot install may not have.
  command -v certbot >/dev/null 2>&1 \
    && certbot plugins 2>/dev/null | grep -qw nginx
}
https_site_valid() {
  # True only when the enabled nginx site really serves 443 with a
  # certificate file that exists on this server. Guards against a
  # stale WEBPANEL_HTTPS=1 restored from another server (no cert
  # here): without this, apply would print an https:// link, set a
  # Secure cookie and PUBLIC_BASE_URL, and skip certbot forever.
  local path="" cert=""
  path="$(nginx_site_path 2>/dev/null)" || return 1
  [ -f "$path" ] || return 1
  grep -q 'listen 443' "$path" || return 1
  cert="$(sed -n 's/.*[[:space:]]ssl_certificate[[:space:]]\+\([^;]*\);.*/\1/p' \
          "$path" | head -n 1)"
  [ -n "$cert" ] && [ -f "$cert" ]
}
install_nginx_certbot() {
  if command -v nginx >/dev/null 2>&1 && certbot_nginx_plugin_present; then
    return 0
  fi
  say "📦 نصب nginx و certbot برای وب‌پنل…"
  if command -v apt-get >/dev/null 2>&1; then
    apt_update || return 1
    apt_install nginx certbot python3-certbot-nginx || return 1
    systemctl enable --now nginx >/dev/null 2>&1 || true
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y nginx certbot python3-certbot-nginx || dnf install -y nginx certbot
  elif command -v yum >/dev/null 2>&1; then
    yum install -y nginx certbot python3-certbot-nginx || yum install -y nginx certbot
  else
    err "مدیر بسته برای نصب nginx پیدا نشد."
    return 1
  fi
}
dns_points_here() {
  # 0 = domain resolves to this server, 1 = resolves elsewhere / not at all
  local domain="$1" ip="$2" resolved=""
  resolved="$(python3 - "$domain" <<'PY' 2>/dev/null || true
import socket, sys
try:
    print(" ".join(sorted({a[4][0] for a in socket.getaddrinfo(sys.argv[1], 80, socket.AF_INET)})))
except Exception:
    print("")
PY
)"
  case " $resolved " in *" $ip "*) return 0;; *) return 1;; esac
}
setup_https() {
  # setup_https DOMAIN EMAIL — Let's Encrypt via certbot; best effort.
  local domain="$1" email="$2" ip=""
  if ! command -v certbot >/dev/null 2>&1; then
    err "certbot نصب نیست؛ وب‌پنل فعلاً با HTTP روی دامنه باز می‌شود."
    return 1
  fi
  ip="$(public_ip)"
  if ! dns_points_here "$domain" "$ip"; then
    say "⚠️ دامنه $domain هنوز به آی‌پی سرور ($ip) اشاره نمی‌کند (رکورد A را چک کنید؛ پخش DNS ممکن است طول بکشد)."
    confirm "با این حال برای گرفتن گواهی تلاش کنم؟ / Try anyway?" || {
      set_env WEBPANEL_HTTPS "0"; set_env WEBPANEL_COOKIE_SECURE "0"
      say "ℹ️ وب‌پنل فعلاً با http://$domain باز می‌شود؛ بعد از درست شدن DNS از منوی وب‌پنل دوباره تلاش کنید."
      return 1
    }
  fi
  say "🔒 گرفتن گواهی HTTPS برای $domain از Let's Encrypt…"
  say "   (پورت‌های ۸۰ و ۴۴۳ باید از اینترنت باز باشند)"
  local -a args=(--nginx -d "$domain" --non-interactive --agree-tos --redirect)
  if [ -n "$email" ]; then args+=(--email "$email")
  else args+=(--register-unsafely-without-email); fi
  if certbot "${args[@]}"; then
    set_env WEBPANEL_HTTPS "1"
    set_env WEBPANEL_COOKIE_SECURE "1"
    # Automatic renewal (certbot package usually ships the timer).
    systemctl enable --now certbot.timer >/dev/null 2>&1 || true
    say "✅ HTTPS فعال شد (تمدید خودکار گواهی با certbot.timer)."
    return 0
  fi
  err "گواهی HTTPS گرفته نشد (DNS یا فایروال را چک کنید). وب‌پنل با http://$domain باز می‌شود؛ بعداً از منوی وب‌پنل دوباره تلاش کنید."
  set_env WEBPANEL_HTTPS "0"
  set_env WEBPANEL_COOKIE_SECURE "0"
  return 1
}
ask_web_password() {
  local pw="" pw2="" hash=""
  while true; do
    read_secret pw "رمز وب‌پنل (حداقل ۸ حرف) / Web panel password: " || return 1
    read_secret pw2 "تکرار رمز / Repeat password: " || return 1
    if [ "${#pw}" -lt 8 ]; then err "رمز کوتاه است."; continue; fi
    if [ "$pw" != "$pw2" ]; then err "رمزها یکی نیستند."; continue; fi
    break
  done
  # Password goes via stdin, never argv; only the PBKDF2 hash is stored.
  hash="$(printf '%s' "$pw" | python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import webpanel; print(webpanel.hash_password(sys.stdin.read()))' "$APP_DIR")"
  [ -n "$hash" ] || { err "ساخت هش رمز ناموفق بود."; return 1; }
  set_env WEBPANEL_PASSWORD_HASH "$hash"
}
ask_webpanel_port() {
  # Echoes a valid, free-enough port. $1 = current port (may be ours).
  local current="${1:-}" port=""
  while true; do
    read_input port "پورت / Port [${current:-8765}]: " || return 1
    port="${port:-${current:-8765}}"
    if ! valid_webpanel_port "$port"; then
      err "پورت باید عددی بین ۱۰۲۴ تا ۶۵۵۳۵ باشد."
      continue
    fi
    if [ "$port" != "$current" ] && port_in_use "$port"; then
      say "⚠️ پورت $port الان توسط برنامه دیگری استفاده می‌شود." >&2
      confirm "با همین پورت ادامه بدهم؟ / Continue anyway?" || continue
    fi
    printf '%s' "$port"
    return 0
  done
}
webpanel_wizard() {
  # Full web panel setup steps: subdomain, port, username, password.
  local domain="" port="" user="" email="" current_domain="" merchant=""
  current_domain="$(get_env WEBPANEL_DOMAIN)"
  WEBPANEL_OLD_PORT="$(get_env WEBPANEL_PORT)"
  say ""
  say "🌐 تنظیم وب‌پنل مدیریت / Web panel setup"
  say "۱) زیردامنه یا دامنه وب‌پنل (مثلاً panel.example.com)"
  say "   قبلش در DNS یک رکورد A برای همین زیردامنه بسازید که به آی‌پی سرور ($(public_ip)) اشاره کند."
  say "   اگر دامنه ندارید خالی بگذارید؛ لینک با آی‌پی و پورت داده می‌شود."
  while true; do
    if [ -n "$current_domain" ]; then
      read_input domain "زیردامنه / Subdomain [$current_domain] (برای حذف دامنه: -) : " || return 1
      [ -z "$domain" ] && domain="$current_domain"
      [ "$domain" = "-" ] && domain=""
    else
      read_input domain "زیردامنه / Subdomain (اختیاری): " || return 1
    fi
    domain="$(normalize_domain "$domain")"
    [ -z "$domain" ] && break
    valid_domain "$domain" && break
    err "دامنه معتبر نیست؛ مثلاً panel.example.com"
  done
  say "۲) پورت وب‌پنل روی سرور"
  port="$(ask_webpanel_port "$(get_env WEBPANEL_PORT)")"
  say "۳) نام کاربری ورود به وب‌پنل"
  while true; do
    read_input user "نام کاربری / Username [$(get_env WEBPANEL_USERNAME)]: " || return 1
    user="${user:-$(get_env WEBPANEL_USERNAME)}"; user="${user:-admin}"
    valid_web_username "$user" && break
    err "نام کاربری باید ۳ تا ۳۲ حرف انگلیسی/عدد/._- باشد."
  done
  say "۴) رمز ورود به وب‌پنل"
  if webpanel_configured \
      && ! confirm "رمز وب‌پنل هم عوض شود؟ / Change password too?"; then
    :
  else
    ask_web_password
  fi
  WEBPANEL_EMAIL_INPUT=""
  if [ -n "$domain" ] && [ "$domain" != "$current_domain" ]; then
    set_env WEBPANEL_HTTPS "0"
    set_env WEBPANEL_COOKIE_SECURE "0"
  fi
  if [ -n "$domain" ] && [ "$(get_env WEBPANEL_HTTPS)" != "1" ]; then
    while true; do
      read_input email "ایمیل برای گواهی HTTPS (اختیاری) / Email for Let's Encrypt: " || return 1
      [ -z "$email" ] && break
      valid_email "$email" && break
      err "ایمیل معتبر نیست؛ خالی بگذارید یا درست وارد کنید."
    done
    WEBPANEL_EMAIL_INPUT="$email"
  fi
  set_env WEBPANEL_DOMAIN "$domain"
  set_env WEBPANEL_PORT "$port"
  set_env WEBPANEL_USERNAME "$user"
  say "۵) درگاه پرداخت زرین‌پال (اختیاری)"
  say "   مرچنت‌آیدی زرین‌پال را وارد کنید تا پرداخت آنلاین فعال شود؛ اگر ندارید خالی بگذارید (بعداً از تنظیمات وب‌پنل هم می‌شود)."
  read_input merchant "مرچنت زرین‌پال / Zarinpal merchant ID [$(get_env ZARINPAL_MERCHANT_ID)]: " || return 1
  merchant="${merchant:-$(get_env ZARINPAL_MERCHANT_ID)}"
  [ "$merchant" = "-" ] && merchant=""
  set_env ZARINPAL_MERCHANT_ID "$merchant"
}
disable_webpanel_service() {
  # Stop/remove the web unit + nginx site; settings stay for re-enable.
  systemctl stop nexusshop-web 2>/dev/null || true
  systemctl disable nexusshop-web 2>/dev/null || true
  systemctl reset-failed nexusshop-web 2>/dev/null || true
  rm -f "$WEB_SERVICE_FILE"
  systemctl daemon-reload 2>/dev/null || true
  remove_nginx_site
}
apply_webpanel_network() {
  # Bind, nginx, HTTPS, firewall and service restart from saved settings.
  # $1 = email for Let's Encrypt, $2 = "no-https" to skip certbot.
  local email="${1:-}" domain="" port=""
  if ! webpanel_configured; then
    # Starting the unit without a password hash crash-loops it
    # (webpanel.py exits 2); never apply an unconfigured panel.
    err "وب‌پنل هنوز رمز ندارد؛ اول با گزینه ۱ وب‌پنل تنظیمش کنید."
    return 1
  fi
  ensure_service_user || return 1
  fix_permissions
  domain="$(get_env WEBPANEL_DOMAIN)"
  port="$(get_env WEBPANEL_PORT)"; port="${port:-8765}"
  [ -n "$(get_env WEBPANEL_USERNAME)" ] || set_env WEBPANEL_USERNAME "admin"
  write_web_service
  systemctl enable nexusshop-web >/dev/null 2>&1 \
    || err "فعال‌سازی خودکار وب‌پنل هنگام بوت ناموفق بود (systemctl enable nexusshop-web)."
  if [ -n "$domain" ] && install_nginx_certbot; then
    if [ "$(get_env WEBPANEL_HTTPS)" = "1" ] && ! https_site_valid; then
      # Stale flag from another server / deleted cert: tell the truth
      # (HTTP for now) and let setup_https below re-issue when allowed.
      say "⚠️ گواهی HTTPS این دامنه روی این سرور پیدا نشد؛ وب‌پنل موقتاً HTTP می‌شود."
      set_env WEBPANEL_HTTPS "0"
      set_env WEBPANEL_COOKIE_SECURE "0"
    fi
    set_env WEBPANEL_HOST "127.0.0.1"
    systemctl restart nexusshop-web || true
    open_firewall 80 443
    if write_nginx_site "$domain" "$port"; then
      if [ "$(get_env WEBPANEL_HTTPS)" != "1" ] && [ "${2:-}" != "no-https" ]; then
        setup_https "$domain" "$email" || true
      fi
      # Panel is loopback-only behind nginx now: its own port and any
      # previous direct-access port must not stay open in the firewall.
      close_firewall "$port"
      if [ -n "$WEBPANEL_OLD_PORT" ] && [ "$WEBPANEL_OLD_PORT" != "$port" ]; then
        close_firewall "$WEBPANEL_OLD_PORT"
      fi
    else
      err "سایت nginx ساخته نشد؛ وب‌پنل موقتاً با آی‌پی و پورت باز می‌شود."
      set_env WEBPANEL_HOST "0.0.0.0"
      set_env WEBPANEL_HTTPS "0"
      set_env WEBPANEL_COOKIE_SECURE "0"
      systemctl restart nexusshop-web || true
      open_firewall "$port"
    fi
  else
    if [ -n "$domain" ]; then
      err "nginx نصب نشد؛ وب‌پنل با آی‌پی و پورت باز می‌شود."
    fi
    set_env WEBPANEL_HOST "0.0.0.0"
    set_env WEBPANEL_HTTPS "0"
    set_env WEBPANEL_COOKIE_SECURE "0"
    remove_nginx_site
    systemctl restart nexusshop-web || true
    open_firewall "$port"
    if [ -n "$WEBPANEL_OLD_PORT" ] && [ "$WEBPANEL_OLD_PORT" != "$port" ]; then
      close_firewall "$WEBPANEL_OLD_PORT"
    fi
  fi
  WEBPANEL_OLD_PORT=""
  # Mini App + Zarinpal callback need the public HTTPS base URL; without
  # HTTPS it must be empty, never a stale previous domain.
  if [ -n "$domain" ] && [ "$(get_env WEBPANEL_HTTPS)" = "1" ]; then
    set_env PUBLIC_BASE_URL "https://$domain"
  else
    set_env PUBLIC_BASE_URL ""
  fi
  # The bot reads PUBLIC_BASE_URL / ZARINPAL_MERCHANT_ID from its
  # environment at startup (Mini App button, online payment): without
  # a restart it keeps the old values until someone restarts it.
  # Only when it is currently running — never start a stopped bot.
  if [ -f "$SERVICE_FILE" ] && systemctl is-active --quiet nexusshop 2>/dev/null; then
    systemctl restart nexusshop \
      || err "ری‌استارت ربات برای اعمال تنظیمات وب‌پنل/مینی‌اپ ناموفق بود."
  fi
  print_webpanel_access
}
setup_webpanel() {
  if ! webpanel_configured; then
    if confirm "وب‌پنل مدیریت هم نصب شود؟ / Install web admin panel?"; then
      webpanel_wizard
      apply_webpanel_network "$WEBPANEL_EMAIL_INPUT"
    else
      if [ -f "$WEB_SERVICE_FILE" ]; then
        # Leftover unit with no password hash would crash-loop and
        # fail the install health check; remove it, keep settings.
        disable_webpanel_service
      fi
      say "ℹ️ وب‌پنل نصب نشد؛ بعداً از منوی مدیریت گزینه ۱۰ می‌شود نصبش کرد."
    fi
    return 0
  fi
  # Already configured: make sure service + nginx match saved settings.
  apply_webpanel_network "" no-https
}

# ---------------------------------------------------------------- backup
validate_backup_archive() {
  # Reject absolute paths, .. traversal, links and device entries before
  # anything is extracted (a backup file may come from anywhere).
  python3 - "$1" <<'PY'
import sys, tarfile
path = sys.argv[1]
try:
    tf = tarfile.open(path, "r:*")
    members = tf.getmembers()
except Exception as exc:
    print(f"archive unreadable: {exc}", file=sys.stderr)
    raise SystemExit(1)
if not members:
    print("archive is empty", file=sys.stderr)
    raise SystemExit(1)
# Decompression-bomb / disk-fill guard: a shop backup is a SQLite DB
# plus a small env file, never thousands of files or many GiB.
if len(members) > 10000 or sum(m.size for m in members) > 4 * 1024 ** 3:
    print("archive too large", file=sys.stderr)
    raise SystemExit(1)
names = []
for m in members:
    name = m.name
    while name.startswith("./"):
        name = name[2:]
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if name.startswith("/") or ".." in parts:
        print(f"unsafe path in archive: {m.name}", file=sys.stderr)
        raise SystemExit(1)
    if m.issym() or m.islnk() or m.isdev() or m.isfifo():
        print(f"link/device entry in archive: {m.name}", file=sys.stderr)
        raise SystemExit(1)
    if m.mode & 0o7000:  # setuid/setgid/sticky: never in a real backup
        print(f"special mode bits in archive: {m.name}", file=sys.stderr)
        raise SystemExit(1)
    names.append("/".join(parts))
if not any(n.endswith("bot.db") or n.endswith("nexusshop.env") for n in names):
    print("no bot.db or nexusshop.env in archive", file=sys.stderr)
    raise SystemExit(1)
PY
}
do_backup() {
  # do_backup [send|nosend] — data + settings archive with a consistent
  # SQLite snapshot (backup API, not a live file copy) and a checksum.
  need_root
  validate_layout || return 1
  local send="${1:-send}" staging="" stamp="" file="" n=0
  if [ ! -d "$DATA_DIR" ] && [ ! -f "$ENV_FILE" ]; then
    err "چیزی برای بکاپ نیست (داده/تنظیماتی پیدا نشد)."
    return 1
  fi
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  stamp="$(date +%Y%m%d-%H%M%S)"
  file="$BACKUP_DIR/nexusshop-backup-$stamp.tar.gz"
  while [ -e "$file" ]; do
    n=$((n + 1)); file="$BACKUP_DIR/nexusshop-backup-$stamp-$n.tar.gz"
  done
  # Staging holds the DB + token: keep it in the private
  # backup dir (700), not /tmp, in case we are interrupted.
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  staging="$(mktemp -d "$BACKUP_DIR/.nexusshop-staging.XXXXXX")"
  # Mirror the absolute layout inside the archive (var/lib/nexusshop/...,
  # etc/nexusshop/...) so restore knows where everything belongs.
  if [ -d "$DATA_DIR" ]; then
    mkdir -p "$staging$DATA_DIR"
    cp -a "$DATA_DIR"/. "$staging$DATA_DIR"/ 2>/dev/null || true
    rm -f "$staging$DATA_DIR/bot.lock"
    if [ -f "$DATA_DIR/bot.db" ]; then
      rm -f "$staging$DATA_DIR/bot.db" "$staging$DATA_DIR/bot.db-wal" \
            "$staging$DATA_DIR/bot.db-shm"
      if ! python3 - "$DATA_DIR/bot.db" "$staging$DATA_DIR/bot.db" <<'PY'
import sqlite3, sys
src = sqlite3.connect(f"file:{sys.argv[1]}?mode=ro", uri=True, timeout=30)
dst = sqlite3.connect(sys.argv[2])
with dst:
    src.backup(dst)
dst.close(); src.close()
PY
      then
        rm -rf "$staging"
        err "بکاپ دیتابیس ناموفق بود؛ بکاپ ناقص ساخته نشد."
        return 1
      fi
    fi
  else
    say "⚠️ پوشه داده نیست؛ فقط تنظیمات بکاپ می‌شود."
  fi
  if [ -d "$ENV_DIR" ]; then
    mkdir -p "$staging$ENV_DIR"
    cp -a "$ENV_DIR"/. "$staging$ENV_DIR"/ 2>/dev/null || true
  else
    say "⚠️ پوشه تنظیمات نیست؛ فقط داده بکاپ می‌شود."
  fi
  if ! tar -czf "$file.tmp.$$" -C "$staging" .; then
    rm -rf "$staging" "$file.tmp.$$"
    err "ساخت فایل بکاپ ناموفق بود."
    return 1
  fi
  rm -rf "$staging"
  if ! validate_backup_archive "$file.tmp.$$"; then
    rm -f "$file.tmp.$$"
    err "بکاپ ساخته‌شده سالم نبود و حذف شد."
    return 1
  fi
  mv -f "$file.tmp.$$" "$file"
  chmod 600 "$file"
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$BACKUP_DIR" && sha256sum "$(basename "$file")") > "$file.sha256"
    chmod 600 "$file.sha256"
  fi
  LAST_BACKUP_FILE="$file"
  say "💾 بکاپ ساخته شد: $file"
  if [ "$send" = "send" ]; then
    send_backup_to_admin "$file"
  fi
}
send_backup_to_admin() {
  # Send the backup archive to the admin in Telegram when token + numeric
  # admin ID are configured (ADMIN_ID, or a claimed ID in admins.json).
  # The token travels via the environment, never argv (visible in ps).
  local file="$1" token admin_id size=""
  token="$(get_env BOT_TOKEN)"
  admin_id="$(get_env ADMIN_ID)"
  if [ -z "$admin_id" ] && [ -f "$DATA_DIR/admins.json" ]; then
    admin_id="$(python3 - "$DATA_DIR/admins.json" <<'PYEOF'
import json, sys
try:
    data = json.loads(open(sys.argv[1], encoding="utf-8").read())
    print(data[0] if isinstance(data, list) and data else "")
except Exception:
    print("")
PYEOF
)"
  fi
  if [ -z "$token" ] || [ -z "$admin_id" ]; then
    say "ℹ️ توکن/آی‌دی عددی ادمین تنظیم نیست؛ بکاپ فقط روی سرور ماند."
    return 0
  fi
  size="$(stat -c%s "$file" 2>/dev/null || echo 0)"
  if [ "$size" -gt 49000000 ]; then
    say "⚠️ بکاپ بزرگ‌تر از سقف ارسال ربات تلگرام (۵۰ مگابایت) است؛ فقط روی سرور ماند: $file"
    return 0
  fi
  if NEXUSSHOP_TG_TOKEN="$token" python3 - "$admin_id" "$file" <<'PYEOF'
import json, os, secrets, sys, urllib.request
from pathlib import Path
token = os.environ["NEXUSSHOP_TG_TOKEN"]
chat_id, path = sys.argv[1], Path(sys.argv[2])
boundary = "----nexusshop" + secrets.token_hex(8)
body = b""
for name, value in [("chat_id", chat_id),
                    ("caption", f"💾 بکاپ NexusShop — {path.name}")]:
    body += (f"--{boundary}\r\nContent-Disposition: form-data; "
             f'name="{name}"\r\n\r\n{value}\r\n').encode()
body += (f"--{boundary}\r\nContent-Disposition: form-data; "
         f'name="document"; filename="{path.name}"\r\n'
         "Content-Type: application/gzip\r\n\r\n").encode()
body += path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
req = urllib.request.Request(
    f"https://api.telegram.org/bot{token}/sendDocument", data=body,
    method="POST",
    headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
with urllib.request.urlopen(req, timeout=120) as resp:
    result = json.loads(resp.read().decode())
raise SystemExit(0 if result.get("ok") else 1)
PYEOF
  then
    say "📩 بکاپ در تلگرام برای ادمین فرستاده شد."
  else
    err "ارسال بکاپ به تلگرام ناموفق بود؛ فایل روی سرور هست: $file"
  fi
  return 0
}

# ---------------------------------------------------------------- restore
do_restore() {
  # do_restore [FILE] — verify, snapshot current state, swap data/env,
  # restart, health-check, and roll back automatically on failure.
  need_root
  validate_layout || return 1
  local file="${1:-}" choice="" staging="" src_data="" src_env=""
  local trash_data="" trash_env="" pre_backup=""
  if [ -z "$file" ]; then
    local -a backups=()
    local b=""
    while IFS= read -r b; do backups+=("$b"); done \
      < <(ls -t "$BACKUP_DIR"/nexusshop-backup-*.tar.gz 2>/dev/null || true)
    if [ "${#backups[@]}" -eq 0 ]; then
      err "بکاپی در $BACKUP_DIR پیدا نشد."
      read -r -p "مسیر فایل بکاپ / Backup file path: " file
    else
      say "بکاپ‌های موجود (جدیدترین اول):"
      local i=0
      for b in "${backups[@]}"; do
        i=$((i + 1)); say "  $i) $b"
      done
      read -r -p "شماره یا مسیر فایل بکاپ / Number or path: " choice
      case "$choice" in
        ''|*[!0-9]*) file="$choice";;
        *) if [ "$choice" -ge 1 ] && [ "$choice" -le "${#backups[@]}" ]; then
             file="${backups[$((choice - 1))]}"
           else
             err "شماره نامعتبر است."; return 1
           fi;;
      esac
    fi
  fi
  [ -n "$file" ] && [ -f "$file" ] || { err "فایل بکاپ پیدا نشد: $file"; return 1; }
  if [ -f "$file.sha256" ] && command -v sha256sum >/dev/null 2>&1; then
    if ! (cd "$(dirname "$file")" && sha256sum -c "$(basename "$file").sha256" >/dev/null 2>&1); then
      err "چک‌سام بکاپ درست نیست؛ فایل خراب یا دست‌خورده است. بازیابی متوقف شد."
      return 1
    fi
    say "✅ چک‌سام بکاپ سالم است."
  fi
  validate_backup_archive "$file" || {
    err "فایل بکاپ معتبر نیست؛ بازیابی متوقف شد."
    return 1
  }
  # Staging holds the DB + token: keep it in the private
  # backup dir (700), not /tmp, in case we are interrupted.
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  staging="$(mktemp -d "$BACKUP_DIR/.nexusshop-staging.XXXXXX")"
  if ! python3 - "$file" "$staging" <<'PY'
import sys, tarfile
tf = tarfile.open(sys.argv[1], "r:*")
try:
    tf.extractall(sys.argv[2], filter="data")
except TypeError:  # very old Python without extraction filters
    tf.extractall(sys.argv[2])
PY
  then
    rm -rf "$staging"
    err "باز کردن بکاپ ناموفق بود."
    return 1
  fi
  # Locate data/env inside the archive: current layout, the default
  # layout (backups from another server), or a flat archive.
  local cand=""
  for cand in "$staging$DATA_DIR" "$staging/var/lib/nexusshop" "$staging/data"; do
    if [ -f "$cand/bot.db" ] || [ -f "$cand/admins.json" ]; then src_data="$cand"; break; fi
  done
  for cand in "$staging$ENV_DIR" "$staging/etc/nexusshop" "$staging/etc"; do
    if [ -f "$cand/nexusshop.env" ]; then src_env="$cand"; break; fi
  done
  if [ -z "$src_data" ] && [ -f "$staging/bot.db" ]; then src_data="$staging"; fi
  if [ -z "$src_env" ] && [ -f "$staging/nexusshop.env" ]; then src_env="$staging"; fi
  if [ -z "$src_data" ] && [ -z "$src_env" ]; then
    rm -rf "$staging"
    err "داخل بکاپ نه دیتابیس پیدا شد نه تنظیمات؛ بازیابی متوقف شد."
    return 1
  fi
  [ -z "$src_data" ] && say "⚠️ بکاپ دیتابیس ندارد؛ فقط تنظیمات بازیابی می‌شود."
  [ -z "$src_env" ] && say "⚠️ بکاپ تنظیمات ندارد؛ فقط دیتابیس بازیابی می‌شود."
  say "♻️ بازیابی از: $file"
  confirm "دیتابیس و تنظیمات فعلی با این بکاپ جایگزین شود؟ (قبلش از وضعیت فعلی بکاپ گرفته می‌شود) / Restore?" \
    || { rm -rf "$staging"; say "لغو شد."; return 0; }
  if [ -d "$DATA_DIR" ] || [ -f "$ENV_FILE" ]; then
    do_backup nosend || { rm -rf "$staging"; err "بکاپ قبل از بازیابی ناموفق بود؛ بازیابی متوقف شد."; return 1; }
    pre_backup="$LAST_BACKUP_FILE"
  fi
  ensure_service_user || { rm -rf "$staging"; return 1; }
  systemctl stop nexusshop nexusshop-web 2>/dev/null || true
  # Swap directories, keeping the old ones aside until health passes.
  if [ -n "$src_data" ]; then
    trash_data="$DATA_DIR.pre-restore.$$"
    rm -rf "$trash_data"
    [ -d "$DATA_DIR" ] && mv "$DATA_DIR" "$trash_data"
    mkdir -p "$(dirname "$DATA_DIR")"
    if [ "$src_data" = "$staging" ]; then
      mkdir -p "$DATA_DIR"
      cp -a "$src_data/bot.db" "$DATA_DIR/" 2>/dev/null || true
      cp -a "$src_data/admins.json" "$DATA_DIR/" 2>/dev/null || true
    else
      mv "$src_data" "$DATA_DIR"
    fi
    rm -f "$DATA_DIR/bot.lock" "$DATA_DIR/bot.db-wal" "$DATA_DIR/bot.db-shm"
  fi
  if [ -n "$src_env" ]; then
    trash_env="$ENV_DIR.pre-restore.$$"
    rm -rf "$trash_env"
    [ -d "$ENV_DIR" ] && mv "$ENV_DIR" "$trash_env"
    mkdir -p "$(dirname "$ENV_DIR")"
    if [ "$src_env" = "$staging" ]; then
      mkdir -p "$ENV_DIR"
      cp -a "$src_env/nexusshop.env" "$ENV_DIR/"
    else
      mv "$src_env" "$ENV_DIR"
    fi
  fi
  rm -rf "$staging"
  if [ -f "$ENV_FILE" ]; then
    # A backup from another server/layout carries that machine's
    # BOT_DB/ADMINS_FILE/BOT_LOCK paths; under ProtectSystem=strict
    # the bot cannot write there and crash-loops. Point them here.
    set_env BOT_DB "$DATA_DIR/bot.db"
    set_env ADMINS_FILE "$DATA_DIR/admins.json"
    set_env BOT_LOCK "$DATA_DIR/bot.lock"
  fi
  fix_permissions
  if [ ! -f "$APP_DIR/bot.py" ]; then
    say "✅ داده و تنظیمات بازیابی شد. ربات نصب نیست؛ با گزینه ۱ نصبش کنید."
    [ -n "$trash_data" ] && rm -rf "$trash_data"
    [ -n "$trash_env" ] && rm -rf "$trash_env"
    return 0
  fi
  write_service
  systemctl enable nexusshop >/dev/null 2>&1 \
    || err "فعال‌سازی خودکار ربات هنگام بوت ناموفق بود (systemctl enable nexusshop)."
  systemctl restart nexusshop || true
  if webpanel_configured; then
    apply_webpanel_network "" no-https
  elif [ -f "$WEB_SERVICE_FILE" ]; then
    say "ℹ️ در تنظیمات بازیابی‌شده وب‌پنل نیست؛ سرویس وب‌پنل خاموش شد."
    disable_webpanel_service
  fi
  if health_check_all; then
    [ -n "$trash_data" ] && rm -rf "$trash_data"
    [ -n "$trash_env" ] && rm -rf "$trash_env"
    say "✅ بازیابی تمام شد و ربات سالم است."
    [ -n "$pre_backup" ] && say "💾 بکاپ وضعیت قبل از بازیابی: $pre_backup"
    return 0
  fi
  err "بعد از بازیابی ربات سالم بالا نیامد؛ وضعیت قبلی برگردانده می‌شود…"
  systemctl stop nexusshop nexusshop-web 2>/dev/null || true
  if [ -n "$trash_data" ] && [ -d "$trash_data" ]; then
    rm -rf "$DATA_DIR"; mv "$trash_data" "$DATA_DIR"
  fi
  if [ -n "$trash_env" ] && [ -d "$trash_env" ]; then
    rm -rf "$ENV_DIR"; mv "$trash_env" "$ENV_DIR"
  fi
  fix_permissions
  write_service
  systemctl restart nexusshop || true
  if webpanel_configured; then apply_webpanel_network "" no-https; fi
  if health_check_all; then
    err "بازیابی ناموفق بود ولی وضعیت قبلی سالم برگشت."
  else
    err "بازیابی و برگرداندن هر دو مشکل دارند؛ لاگ‌ها را ببینید (گزینه ۸). بکاپ قبل از بازیابی: $pre_backup"
  fi
  return 1
}

# ---------------------------------------------------------------- token/admin
validate_token() {
  # Prints bot username on success. Token via environment, never argv.
  NEXUSSHOP_TG_TOKEN="$1" python3 - <<'PY'
import json, os, sys, urllib.request
token = os.environ["NEXUSSHOP_TG_TOKEN"]
try:
    with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=20) as r:
        data = json.loads(r.read().decode())
    if data.get("ok"):
        print(data["result"].get("username", ""))
        raise SystemExit(0)
except Exception as exc:
    print(exc, file=sys.stderr)
raise SystemExit(1)
PY
}
ask_token() {
  # Echoes "token<TAB>bot_username" on stdout; prompts go to stderr.
  local token="" bot_user=""
  while true; do
    read_secret token "توکن ربات از BotFather / Bot token: " || return 1
    valid_token_format "$token" && break
    err "فرمت توکن درست نیست (مثلاً 123456789:AA…). دوباره وارد کنید."
  done
  if bot_user="$(validate_token "$token")"; then
    say "✅ ربات پیدا شد: @$bot_user" >&2
  else
    err "توکن تأیید نشد؛ اینترنت یا توکن را چک کنید."
    confirm "با همین توکن ادامه بدهم؟ / Continue anyway?" || return 1
    bot_user=""
  fi
  printf '%s\t%s' "$token" "$bot_user"
}
ask_admin() {
  local admin=""
  say "ادمین: آی‌دی عددی تلگرام یا یوزرنیم (مثلاً 123456789 یا @username)" >&2
  while true; do
    read_input admin "ادمین / Admin: " || return 1
    valid_admin "$admin" && break
    err "ادمین معتبر نیست؛ آی‌دی عددی یا یوزرنیم تلگرام وارد کنید."
  done
  printf '%s' "$admin"
}
save_admin() {
  case "$1" in
    @*|[A-Za-z]*) set_env ADMIN_USERNAME "${1#@}"; set_env ADMIN_ID "";;
    *) set_env ADMIN_ID "$1"; set_env ADMIN_USERNAME "";;
  esac
  set_env ADMIN_IDS ""
  set_env ADMIN_USERNAMES ""
}
ask_token_admin() {
  # Merges into any existing env file; never truncates web panel or
  # other settings that are already there.
  local pair="" token="" bot_user="" admin="" shop=""
  pair="$(ask_token)" || return 1
  token="${pair%%$'\t'*}"; bot_user="${pair##*$'\t'}"
  admin="$(ask_admin)"
  read_input shop "اسم فروشگاه / Shop name [$(get_env SHOP_NAME)]: " || return 1
  shop="${shop:-$(get_env SHOP_NAME)}"; shop="${shop:-NexusShop}"
  mkdir -p "$ENV_DIR" "$DATA_DIR"
  touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
  set_env BOT_TOKEN "$token"
  save_admin "$admin"
  set_env SHOP_NAME "$shop"
  set_env BOT_USERNAME "$bot_user"
  set_env BOT_DB "$DATA_DIR/bot.db"
  set_env ADMINS_FILE "$DATA_DIR/admins.json"
  set_env BOT_LOCK "$DATA_DIR/bot.lock"
}

# ---------------------------------------------------------------- install
do_install() {
  need_root
  validate_layout || return 1
  check_systemd || return 1
  if installed; then
    say "NexusShop قبلاً نصب شده است. برای به‌روزرسانی گزینه ۲ را بزنید."
    confirm "نصب دوباره (تنظیمات و دیتابیس حفظ می‌شود)؟ / Reinstall?" || return 0
  fi
  install_packages || return 1
  ensure_service_user || return 1
  local src=""
  src="$(fetch_source)" || return 1
  validate_source "$src" || { cleanup_fetch_tmp "$src"; return 1; }
  copy_app "$src" || { cleanup_fetch_tmp "$src"; return 1; }
  cleanup_fetch_tmp "$src"
  mkdir -p "$DATA_DIR" "$ENV_DIR" "$BACKUP_DIR"
  if [ ! -f "$ENV_FILE" ] || ! grep -q '^BOT_TOKEN=.' "$ENV_FILE"; then
    ask_token_admin || return 1
  else
    say "ℹ️ تنظیمات قبلی (توکن/ادمین) حفظ شد."
    set_env BOT_DB "$DATA_DIR/bot.db"
    set_env ADMINS_FILE "$DATA_DIR/admins.json"
    set_env BOT_LOCK "$DATA_DIR/bot.lock"
  fi
  fix_permissions
  install_cli_command || true
  write_service
  systemctl enable nexusshop >/dev/null 2>&1 \
    || { err "فعال‌سازی سرویس ربات ناموفق بود (systemctl enable nexusshop)."; return 1; }
  setup_webpanel
  systemctl restart nexusshop
  fix_permissions
  if ! health_check_all; then
    err "نصب انجام شد ولی ربات سالم بالا نیامد؛ لاگ بالا را چک کنید (توکن/اینترنت). بعد از رفع مشکل گزینه ۴ (ری‌استارت) را بزنید."
    return 1
  fi
  say ""
  say "✅ نصب تمام شد و ربات سالم است."
  if [ "$CLI_OK" = "1" ]; then
    say "   از این به بعد هر وقت روی سرور بنویسید: nexusshop"
    say "   منوی مدیریت باز می‌شود (مثلاً: nexusshop update ،nexusshop status ،nexusshop logs ،nexusshop backup ،nexusshop webpanel)."
  else
    say "   برای مدیریت: sudo bash $APP_DIR/install.sh"
  fi
  say "   در ربات «⚙️ تنظیمات مدیریت» را بزنید و پنل سنایی، کارت، کانال و پشتیبانی را وارد کنید تا فروش واقعی شروع شود."
  if webpanel_configured; then print_webpanel_access; fi
}

# ---------------------------------------------------------------- update
snapshot_app() {
  local dest="$1" f=""
  mkdir -p "$dest"
  for f in bot.py webpanel.py plans.example.json banner.jpg install.sh \
           nexusshop.service nexusshop-web.service; do
    [ -f "$APP_DIR/$f" ] && cp -f "$APP_DIR/$f" "$dest/$f"
  done
  [ -d "$APP_DIR/vendor" ] && cp -r "$APP_DIR/vendor" "$dest/vendor"
  return 0
}
restore_app_snapshot() {
  local src="$1" f="" tmp=""
  for f in bot.py webpanel.py plans.example.json banner.jpg install.sh \
           nexusshop.service nexusshop-web.service; do
    if [ -f "$src/$f" ]; then
      tmp="$APP_DIR/.$f.rollback.$$"
      cp -f "$src/$f" "$tmp"
      chmod 644 "$tmp"; [ "$f" = "install.sh" ] && chmod 755 "$tmp"
      mv -f "$tmp" "$APP_DIR/$f"
    fi
  done
  if [ -d "$src/vendor" ]; then
    rm -rf "$APP_DIR/.vendor.rollback.$$"
    cp -r "$src/vendor" "$APP_DIR/.vendor.rollback.$$"
    rm -rf "$APP_DIR/vendor"
    mv "$APP_DIR/.vendor.rollback.$$" "$APP_DIR/vendor"
  fi
}
git_app() {
  # -c safe.directory: APP_DIR may be owned by the user who cloned it
  # while the installer runs as root; git >= 2.35.2 (Ubuntu 22.04+)
  # otherwise refuses with "detected dubious ownership" and every
  # update fails as if GitHub were unreachable.
  git_noninteractive -c "safe.directory=$APP_DIR" -C "$APP_DIR" "$@"
}
apply_or_disable_web() {
  if webpanel_configured; then
    apply_webpanel_network "" no-https
  elif [ -f "$WEB_SERVICE_FILE" ]; then
    # Unit without a password hash crash-loops; remove, keep settings.
    say "ℹ️ وب‌پنل تنظیم نیست؛ سرویس وب‌پنل خاموش شد."
    disable_webpanel_service
  fi
}
do_update() {
  # Stage + validate the new code first, back up, swap, health-check,
  # and roll back to the previous code automatically on any failure.
  # Settings and database are never touched by an update.
  need_root
  validate_layout || return 1
  check_systemd || return 1
  installed || { err "هنوز نصب نشده است؛ اول گزینه ۱."; return 1; }
  # Repair/refresh base packages too: a new version may need a package
  # the old one did not, and apt is skipped when everything is present.
  install_packages || return 1
  ensure_service_user || return 1
  local staging="" src="" snapshot="" git_ref="" git_head_old=""
  staging="$(mktemp -d)"
  snapshot="$staging/snapshot"
  if [ -d "$APP_DIR/.git" ] && command -v git >/dev/null 2>&1; then
    if [ -n "$(git_app status --porcelain 2>/dev/null)" ]; then
      say "⚠️ در پوشه نصب تغییر دستی هست؛ آپدیت آن‌ها را بازنویسی می‌کند."
      confirm "ادامه بدهم؟ / Continue?" || { rm -rf "$staging"; return 0; }
    fi
    git_head_old="$(git_app rev-parse HEAD 2>/dev/null || true)"
    if ! git_app fetch --prune origin >&2; then
      if [ -f "$SCRIPT_DIR/bot.py" ] && [ "$SCRIPT_DIR" != "$APP_DIR" ]; then
        say "⚠️ آپدیت از گیت‌هاب ناموفق بود؛ از فایل‌های همین پوشه آپدیت می‌کنم."
        src="$SCRIPT_DIR"
        git_ref=""
      else
        rm -rf "$staging"
        err "آپدیت از گیت‌هاب ناموفق بود؛ نسخه فعلی دست‌نخورده ماند."
        return 1
      fi
    fi
    if [ -z "$src" ]; then
      local branch=""
      branch="$(git_app rev-parse --abbrev-ref HEAD 2>/dev/null || echo HEAD)"
      if [ "$branch" != "HEAD" ] \
          && git_app rev-parse --verify "origin/$branch" >/dev/null 2>&1; then
        git_ref="origin/$branch"
      else
        git_ref="origin/HEAD"
      fi
      mkdir -p "$staging/src"
      if ! git_app archive "$git_ref" | tar -x -C "$staging/src"; then
        rm -rf "$staging"
        err "استخراج نسخه جدید ناموفق بود؛ نسخه فعلی دست‌نخورده ماند."
        return 1
      fi
      src="$staging/src"
    fi
  elif [ -f "$SCRIPT_DIR/bot.py" ] && [ "$SCRIPT_DIR" != "$APP_DIR" ]; then
    src="$SCRIPT_DIR"
  else
    src="$(fetch_source)" || { rm -rf "$staging"; return 1; }
  fi
  if ! validate_source "$src"; then
    rm -rf "$staging"; cleanup_fetch_tmp "$src"
    err "نسخه جدید سالم نیست؛ آپدیت انجام نشد و نسخه فعلی سر جایش است."
    return 1
  fi
  if cmp -s "$src/bot.py" "$APP_DIR/bot.py" \
      && cmp -s "$src/webpanel.py" "$APP_DIR/webpanel.py" \
      && cmp -s "$src/install.sh" "$APP_DIR/install.sh"; then
    rm -rf "$staging"; cleanup_fetch_tmp "$src"
    install_cli_command || true
    say "✅ همین حالا آخرین نسخه نصب است؛ آپدیتی لازم نیست. مدیریت: nexusshop"
    return 0
  fi
  do_backup nosend || {
    rm -rf "$staging"; cleanup_fetch_tmp "$src"
    err "بکاپ قبل از آپدیت ناموفق بود؛ آپدیت متوقف شد."
    return 1
  }
  say "💾 بکاپ قبل از آپدیت: $LAST_BACKUP_FILE"
  snapshot_app "$snapshot"
  if ! copy_app "$src"; then
    # A half-copied tree (some files new, some old) must not be left
    # for the next restart: put the snapshot back.
    restore_app_snapshot "$snapshot"
    fix_permissions
    rm -rf "$staging"; cleanup_fetch_tmp "$src"
    err "کپی نسخه جدید ناموفق بود؛ نسخه قبلی سر جایش ماند."
    return 1
  fi
  cleanup_fetch_tmp "$src"
  fix_permissions
  install_cli_command || true
  write_service
  systemctl restart nexusshop || true
  apply_or_disable_web
  if health_check_all; then
    if [ -n "$git_ref" ]; then
      # Sync the whole worktree/index to the new ref. reset --soft
      # left every non-copied tracked file (README, tests, units)
      # showing as modified, so the next update warned about manual
      # changes and, non-interactively, silently did nothing.
      git_app reset --hard "$git_ref" >/dev/null 2>&1 || true
      fix_permissions
    fi
    rm -rf "$staging"
    say "✅ آپدیت شد و ربات سالم است. تنظیمات و دیتابیس حفظ شد. مدیریت: nexusshop"
    return 0
  fi
  err "نسخه جدید سالم بالا نیامد؛ بازگردانی خودکار به نسخه قبلی…"
  restore_app_snapshot "$snapshot"
  if [ -n "$git_head_old" ]; then
    git_app reset --soft "$git_head_old" >/dev/null 2>&1 || true
  fi
  fix_permissions
  write_service
  systemctl restart nexusshop || true
  apply_or_disable_web
  rm -rf "$staging"
  if health_check_all; then
    err "آپدیت ناموفق بود ولی نسخه قبلی سالم برگشت و ربات کار می‌کند."
  else
    err "آپدیت و بازگردانی هر دو مشکل دارند؛ لاگ‌ها را ببینید (گزینه ۸). بکاپ قبل از آپدیت: $LAST_BACKUP_FILE"
  fi
  return 1
}

# ---------------------------------------------------------------- remove
do_remove() {
  need_root
  validate_layout || return 1
  any_artifact || { err "نصبی پیدا نشد."; return 1; }
  local port=""; port="$(get_env WEBPANEL_PORT)"; port="${port:-8765}"
  confirm "ربات و سرویس حذف شود؟ / Remove NexusShop?" || return 0
  systemctl stop nexusshop nexusshop-web 2>/dev/null || true
  systemctl disable nexusshop nexusshop-web 2>/dev/null || true
  systemctl reset-failed nexusshop nexusshop-web 2>/dev/null || true
  remove_nginx_site
  remove_cli_command
  rm -f "$SERVICE_FILE" "$WEB_SERVICE_FILE"
  systemctl daemon-reload 2>/dev/null || true
  # Close only the direct web-panel port we opened; 80/443 may serve
  # other sites on this server, so they are left alone.
  close_firewall "$port"
  safe_dir_guard "$APP_DIR" "APP_DIR" || return 1
  rm -rf "$APP_DIR"
  if confirm "دیتابیس و تنظیمات (توکن) هم حذف شود؟ / Delete data and settings too?"; then
    safe_dir_guard "$DATA_DIR" "DATA_DIR" || return 1
    safe_dir_guard "$ENV_DIR" "ENV_DIR" || return 1
    rm -rf "$DATA_DIR" "$ENV_DIR"
    say "🗑 همه‌چیز حذف شد. بکاپ‌ها در $BACKUP_DIR ماندند (حاوی توکن‌اند؛ دستی پاکشان کنید اگر لازم نیست)."
  else
    say "🗑 ربات حذف شد؛ دیتابیس و تنظیمات نگه داشته شد تا نصب بعدی همان‌ها را بردارد."
  fi
  say "ℹ️ کاربر سیستمی $SERVICE_USER و بکاپ‌ها نگه داشته شدند."
}

# ---------------------------------------------------------------- run control
do_restart() {
  need_root
  validate_layout || return 1
  check_systemd || return 1
  installed || { err "هنوز نصب نشده است؛ اول گزینه ۱."; return 1; }
  ensure_service_user || return 1
  fix_permissions
  systemctl restart nexusshop || { err "ری‌استارت ربات ناموفق بود."; return 1; }
  if [ -f "$WEB_SERVICE_FILE" ]; then
    systemctl restart nexusshop-web || err "ری‌استارت وب‌پنل ناموفق بود."
  fi
  health_check_all && say "🔄 ری‌استارت شد و سالم است."
}
do_start() {
  need_root
  validate_layout || return 1
  check_systemd || return 1
  installed || { err "هنوز نصب نشده است؛ اول گزینه ۱."; return 1; }
  ensure_service_user || return 1
  fix_permissions
  systemctl start nexusshop || { err "روشن کردن ربات ناموفق بود."; return 1; }
  [ -f "$WEB_SERVICE_FILE" ] && { systemctl start nexusshop-web || true; }
  health_check_all && say "▶️ روشن شد و سالم است."
}
do_stop() {
  need_root
  # Only stop units we installed; never a foreign nexusshop.service.
  local -a units=()
  [ -f "$SERVICE_FILE" ] && units+=(nexusshop)
  [ -f "$WEB_SERVICE_FILE" ] && units+=(nexusshop-web)
  if [ "${#units[@]}" -eq 0 ]; then
    err "سرویسی نصب نیست."
    return 1
  fi
  systemctl stop "${units[@]}" 2>/dev/null || true
  say "⏹ خاموش شد. (موقتی است؛ بعد از ری‌استارت سرور خودکار روشن می‌شود. برای خاموشی دائمی از حذف/غیرفعال‌کردن وب‌پنل استفاده کنید.)"
}
do_start_stop() {
  need_root
  say "۱) روشن کردن ربات و وب‌پنل / Start"
  say "۲) خاموش کردن ربات و وب‌پنل / Stop"
  local choice=""; read -r -p "انتخاب / Choice: " choice
  case "$choice" in
    1) do_start;;
    2) do_stop;;
    *) err "انتخاب نامعتبر."; return 1;;
  esac
}
do_status() {
  local unit="" state="" enabled="" pid="" latest=""
  for unit in nexusshop nexusshop-web; do
    if { [ "$unit" = "nexusshop" ] && [ -f "$SERVICE_FILE" ]; } \
        || { [ "$unit" = "nexusshop-web" ] && [ -f "$WEB_SERVICE_FILE" ]; }; then
      # is-active/is-enabled print the state AND exit nonzero when
      # inactive/disabled; `|| echo unknown` appended a second line.
      state="$(systemctl is-active "$unit" 2>/dev/null || true)"
      enabled="$(systemctl is-enabled "$unit" 2>/dev/null || true)"
      pid="$(systemctl show -p MainPID --value "$unit" 2>/dev/null || true)"
      state="${state:-unknown}"; enabled="${enabled:-unknown}"; pid="${pid:-0}"
      say "● $unit: $state (enabled: $enabled, PID: $pid)"
    else
      say "○ $unit: نصب نیست"
    fi
  done
  if webpanel_configured; then
    print_webpanel_access
  else
    say "🌐 وب‌پنل نصب نیست (گزینه ۱۰ منو)."
  fi
  latest="$(ls -t "$BACKUP_DIR"/nexusshop-backup-*.tar.gz 2>/dev/null | head -n 1 || true)"
  if [ -n "$latest" ]; then
    say "💾 آخرین بکاپ: $latest"
  else
    say "💾 هنوز بکاپی گرفته نشده (گزینه ۶ منو)."
  fi
  say "🩺 برای بررسی کامل سلامت: nexusshop health — منوی مدیریت: nexusshop"
}
do_logs() {
  # do_logs [LINES|-f]
  local arg="${1:-100}"
  local -a units=()
  [ -f "$SERVICE_FILE" ] && units+=(-u nexusshop)
  [ -f "$WEB_SERVICE_FILE" ] && units+=(-u nexusshop-web)
  if [ "${#units[@]}" -eq 0 ]; then
    err "سرویسی نصب نیست."
    return 1
  fi
  case "$arg" in
    -f|--follow) journalctl "${units[@]}" -n 50 -f --no-pager || true;;
    ''|*[!0-9]*) err "تعداد خط لاگ باید عدد باشد (یا -f برای دنبال‌کردن زنده)."; return 1;;
    *) journalctl "${units[@]}" -n "$arg" --no-pager || true;;
  esac
}

# ---------------------------------------------------------------- change
do_change_token_admin() {
  need_root
  validate_layout || return 1
  [ -f "$ENV_FILE" ] || { err "هنوز نصب نشده است."; return 1; }
  say "۱) تغییر توکن / Change token"
  say "۲) تغییر ادمین / Change admin"
  say "۳) هر دو / Both"
  local choice=""; read -r -p "انتخاب / Choice: " choice
  case "$choice" in 1|2|3) ;; *) err "انتخاب نامعتبر؛ چیزی عوض نشد."; return 1;; esac
  local pair="" token="" bot_user="" admin=""
  if [ "$choice" = "1" ] || [ "$choice" = "3" ]; then
    pair="$(ask_token)" || return 1
    token="${pair%%$'\t'*}"; bot_user="${pair##*$'\t'}"
    set_env BOT_TOKEN "$token"
    # Clear a stale username when the new token could not be verified.
    set_env BOT_USERNAME "$bot_user"
  fi
  if [ "$choice" = "2" ] || [ "$choice" = "3" ]; then
    admin="$(ask_admin)"
    save_admin "$admin"
    rm -f "$DATA_DIR/admins.json"
  fi
  if installed; then
    check_systemd || return 1
    ensure_service_user || return 1
  fi
  fix_permissions
  if installed; then
    systemctl restart nexusshop || { err "ری‌استارت ربات ناموفق بود."; return 1; }
    # The web panel imports bot.py (token/admin) at startup too:
    # without a restart it keeps sending with the old token.
    if [ -f "$WEB_SERVICE_FILE" ]; then
      systemctl restart nexusshop-web || err "ری‌استارت وب‌پنل ناموفق بود."
    fi
    health_check_all || {
      err "ذخیره شد ولی ربات سالم بالا نیامد؛ توکن/اینترنت را چک کنید."
      return 1
    }
  fi
  say "✅ ذخیره شد و ربات سالم است."
}

# ---------------------------------------------------------------- web panel menu
do_webpanel() {
  need_root
  validate_layout || return 1
  check_systemd || return 1
  installed || { err "هنوز نصب نشده است؛ اول گزینه ۱."; return 1; }
  ensure_service_user || return 1
  say "۱) نصب/تنظیم وب‌پنل (زیردامنه، پورت، نام کاربری، رمز) / Setup"
  say "۲) خاموش کردن وب‌پنل / Disable"
  say "۳) تغییر رمز وب‌پنل / Change password"
  say "۴) تغییر پورت / Change port"
  say "۵) تغییر زیردامنه/دامنه / Change subdomain"
  say "۶) تغییر نام کاربری / Change username"
  say "۷) وضعیت و لینک وب‌پنل / Status & link"
  say "۸) تلاش دوباره برای HTTPS / Retry HTTPS"
  local choice=""; read -r -p "انتخاب / Choice: " choice
  case "$choice" in
    1) webpanel_wizard
       apply_webpanel_network "$WEBPANEL_EMAIL_INPUT"
       health_check_unit nexusshop-web "$(get_env WEBPANEL_PORT)" || true;;
    2) local port=""; port="$(get_env WEBPANEL_PORT)"; port="${port:-8765}"
       disable_webpanel_service
       close_firewall "$port"
       say "⏹ وب‌پنل خاموش شد. (تنظیماتش نگه داشته شد؛ با گزینه ۱ دوباره روشن می‌شود.)";;
    3) ask_web_password
       if [ -f "$WEB_SERVICE_FILE" ]; then
         systemctl restart nexusshop-web || true
         health_check_unit nexusshop-web "$(get_env WEBPANEL_PORT)" || true
       else
         say "ℹ️ وب‌پنل الان خاموش است؛ رمز جدید ذخیره شد و موقع روشن‌کردن اعمال می‌شود."
       fi
       say "✅ رمز وب‌پنل عوض شد."; print_webpanel_access;;
    4) WEBPANEL_OLD_PORT="$(get_env WEBPANEL_PORT)"
       local port=""
       port="$(ask_webpanel_port "$WEBPANEL_OLD_PORT")"
       set_env WEBPANEL_PORT "$port"
       if webpanel_configured; then
         apply_webpanel_network "" no-https
         health_check_unit nexusshop-web "$port" || true
       else
         say "ℹ️ وب‌پنل نصب نیست؛ پورت ذخیره شد و موقع نصب اعمال می‌شود."
       fi
       say "✅ پورت وب‌پنل: $port";;
    5) local domain="" email="" current=""
       current="$(get_env WEBPANEL_DOMAIN)"
       WEBPANEL_OLD_PORT="$(get_env WEBPANEL_PORT)"
       say "زیردامنه جدید (مثلاً panel.example.com)؛ رکورد A آن باید به آی‌پی سرور ($(public_ip)) اشاره کند."
       say "برای حذف دامنه و برگشت به آی‌پی و پورت، - بزنید."
       while true; do
         read_input domain "زیردامنه / Subdomain [$current]: " || return 1
         [ -z "$domain" ] && domain="$current"
         [ "$domain" = "-" ] && domain=""
         domain="$(normalize_domain "$domain")"
         [ -z "$domain" ] && break
         valid_domain "$domain" && break
         err "دامنه معتبر نیست؛ مثلاً panel.example.com"
       done
       if [ "$domain" != "$current" ]; then
         set_env WEBPANEL_HTTPS "0"
         set_env WEBPANEL_COOKIE_SECURE "0"
       fi
       set_env WEBPANEL_DOMAIN "$domain"
       if [ -n "$domain" ] && [ "$(get_env WEBPANEL_HTTPS)" != "1" ]; then
         while true; do
           read_input email "ایمیل برای گواهی HTTPS (اختیاری) / Email: " || return 1
           [ -z "$email" ] && break
           valid_email "$email" && break
           err "ایمیل معتبر نیست؛ خالی بگذارید یا درست وارد کنید."
         done
       fi
       webpanel_configured || ask_web_password
       apply_webpanel_network "$email"
       health_check_unit nexusshop-web "$(get_env WEBPANEL_PORT)" || true
       say "✅ دامنه وب‌پنل تنظیم شد.";;
    6) local user=""
       while true; do
         read_input user "نام کاربری جدید / New username [$(get_env WEBPANEL_USERNAME)]: " || return 1
         user="${user:-$(get_env WEBPANEL_USERNAME)}"; user="${user:-admin}"
         valid_web_username "$user" && break
         err "نام کاربری باید ۳ تا ۳۲ حرف انگلیسی/عدد/._- باشد."
       done
       set_env WEBPANEL_USERNAME "$user"
       if [ -f "$WEB_SERVICE_FILE" ]; then
         systemctl restart nexusshop-web || true
         health_check_unit nexusshop-web "$(get_env WEBPANEL_PORT)" || true
       fi
       say "✅ نام کاربری وب‌پنل: $user"; print_webpanel_access;;
    7) do_status;;
    8) local domain="" email=""
       domain="$(get_env WEBPANEL_DOMAIN)"
       if [ -z "$domain" ]; then
         err "دامنه‌ای تنظیم نیست؛ اول با گزینه ۵ زیردامنه وصل کنید."
         return 1
       fi
       if [ "$(get_env WEBPANEL_HTTPS)" = "1" ] && https_site_valid; then
         say "✅ HTTPS همین حالا فعال است: https://$domain"
         return 0
       fi
       webpanel_configured || ask_web_password
       read_input email "ایمیل برای گواهی HTTPS (اختیاری) / Email: " || return 1
       if [ -n "$email" ] && ! valid_email "$email"; then
         err "ایمیل معتبر نیست."; return 1
       fi
       apply_webpanel_network "$email"
       health_check_unit nexusshop-web "$(get_env WEBPANEL_PORT)" || true;;
    *) err "انتخاب نامعتبر."; return 1;;
  esac
}

# ---------------------------------------------------------------- menu / CLI
menu() {
  while true; do
    cat <<'EOF'

==============================
      NexusShop Manager
==============================
  1) نصب ربات        Install
  2) آپدیت           Update
  3) حذف             Remove
  4) ری‌استارت       Restart
  5) وضعیت           Status
  6) بکاپ            Backup
  7) تغییر توکن/ادمین Change token/admin
  8) لاگ خطاها       Logs
  9) روشن/خاموش      Start/Stop
 10) وب‌پنل مدیریت   Web panel
 11) بازیابی بکاپ    Restore
  0) خروج            Exit
EOF
    local choice=""
    read -r -p "یک شماره انتخاب کنید / Choose: " choice || exit 0
    # Each action runs in a subshell: a failure (or exit) inside one
    # action reports and returns to the menu instead of killing it,
    # while set -e still applies inside the action itself.
    case "$choice" in
      1) (run_action do_install) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      2) (run_action do_update) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      3) (run_action do_remove) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      4) (run_action do_restart) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      5) (do_status) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      6) (run_action do_backup) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      7) (run_action do_change_token_admin) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      8) (do_logs) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      9) (run_action do_start_stop) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      10) (run_action do_webpanel) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      11) (run_action do_restore) || err "عملیات ناموفق بود؛ پیام بالا را ببینید.";;
      0) say "خداحافظ 👋"; exit 0;;
      *) err "شماره نامعتبر است.";;
    esac
  done
}

if [ -z "${BASH_SOURCE[0]:-}" ] || [ "${BASH_SOURCE[0]}" = "$0" ]; then
case "${1:-menu}" in
  install|update|remove|uninstall|restart|backup|restore|change|webpanel|start|stop)
    acquire_lock || exit 1;;
esac
case "${1:-menu}" in
  menu) menu;;
  install) do_install;;
  update) do_update;;
  remove|uninstall) do_remove;;
  restart) do_restart;;
  status) do_status;;
  backup) do_backup;;
  restore) do_restore "${2:-}";;
  change) do_change_token_admin;;
  logs) do_logs "${2:-100}";;
  webpanel) do_webpanel;;
  health) do_health;;
  start) do_start;;
  stop) do_stop;;
  -h|--help|help)
    say "Usage: nexusshop [menu|install|update|uninstall|restart|status|backup|restore [FILE]|change|logs [LINES|-f]|webpanel|health|start|stop]"
    say "بدون دستور، منوی مدیریت باز می‌شود. / With no command, the management menu opens.";;
  *) err "دستور نامعتبر. --help را ببینید."; exit 1;;
esac
fi
