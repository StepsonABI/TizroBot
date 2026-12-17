#!/usr/bin/env bash
# TizroBot installer / manager — Ubuntu & Debian (systemd)
# Menu: install, update (with rollback), remove, restart, status, backup,
# restore, change token/admin, logs, start/stop, web panel (subdomain,
# HTTPS, port, username, password), health check.
set -euo pipefail

APP_NAME="tizrobot"
APP_DIR="${TIZROBOT_APP_DIR:-/opt/tizrobot}"
DATA_DIR="${TIZROBOT_DATA_DIR:-/var/lib/tizrobot}"
ENV_DIR="${TIZROBOT_ENV_DIR:-/etc/tizrobot}"
ENV_FILE="${TIZROBOT_ENV_FILE:-$ENV_DIR/tizrobot.env}"
BACKUP_DIR="${TIZROBOT_BACKUP_DIR:-/var/backups/tizrobot}"
SERVICE_FILE="${TIZROBOT_SERVICE_FILE:-/etc/systemd/system/tizrobot.service}"
WEB_SERVICE_FILE="${TIZROBOT_WEB_SERVICE_FILE:-/etc/systemd/system/tizrobot-web.service}"
CLI_BIN="${TIZROBOT_CLI_BIN:-/usr/local/bin/tizrobot}"
SERVICE_USER="${TIZROBOT_SERVICE_USER:-tizrobot}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo "$PWD")"
REPO_URL="${TIZROBOT_REPO:-https://github.com/StepsonABI/TizroBot.git}"
NGINX_AVAILABLE_DIR="${TIZROBOT_NGINX_AVAILABLE_DIR:-/etc/nginx/sites-available}"
NGINX_ENABLED_DIR="${TIZROBOT_NGINX_ENABLED_DIR:-/etc/nginx/sites-enabled}"
NGINX_CONF_DIR="${TIZROBOT_NGINX_CONF_DIR:-/etc/nginx/conf.d}"
NGINX_SITE_NAME="tizrobot.conf"
HEALTH_TIMEOUT="${TIZROBOT_HEALTH_TIMEOUT:-20}"
HEALTH_SETTLE="${TIZROBOT_HEALTH_SETTLE:-2}"
LAST_BACKUP_FILE=""
FETCH_TMP=""
CLI_OK=0
LOCK_FILE="${TIZROBOT_LOCK_FILE:-/run/lock/tizrobot-manager.lock}"
# Test-only escape hatch: the unit tests use a fake layout under /tmp,
# which validate_layout otherwise rejects (PrivateTmp/ProtectHome in the
# units would hide a real install placed there).
ALLOW_TMP_LAYOUT="${TIZROBOT_ALLOW_TMP_LAYOUT:-0}"
# Mount-namespace sandbox for the units: auto (probe), on, or off.
SANDBOX_MODE="${TIZROBOT_SANDBOX:-auto}"
SANDBOX_OK=""
SANDBOX_WARNED=0
# Filled by the wizard / change flows; consumed by apply_webpanel_network.
WEBPANEL_EMAIL_INPUT=""
WEBPANEL_OLD_PORT=""

say() { printf '%s\n' "$*"; }
err() { printf '❌ %s\n' "$*" >&2; }
need_root() {
  if [ "$(id -u)" -ne 0 ]; then
    err "Run as root or with sudo."
    exit 1
  fi
}
confirm() {
  local prompt="$1" ans=""
  read -r -p "$prompt [y/N] " ans || true
  case "$ans" in y|Y|yes|YES) return 0;; *) return 1;; esac
}
# Prompt readers that fail on EOF instead of letting validation loops
# spin forever on a closed stdin (Ctrl-D, non-interactive run). An
# empty line is still a successful read (defaults apply).
read_input() {
  local _var="$1" _prompt="$2" _val=""
  if ! read -r -p "$_prompt" _val && [ -z "$_val" ]; then
    err "Input closed; operation cancelled."
    return 1
  fi
  printf -v "$_var" '%s' "$_val"
}
read_secret() {
  local _var="$1" _prompt="$2" _val=""
  if ! read -r -s -p "$_prompt" _val && [ -z "$_val" ]; then
    echo >&2
    err "Input closed; operation cancelled."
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
      err "Unsafe path for $label: '$path' — operation stopped."
      return 1;;
    /*) return 0;;
    *) err "$label path must be absolute: '$path'"; return 1;;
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
      *) err "Path must be absolute: '$p'"; return 1;;
    esac
    # Paths land unquoted in systemd units (ExecStart, ReadWritePaths,
    # EnvironmentFile): whitespace splits them, % starts a systemd
    # specifier, quotes/backslash start unit-file escaping.
    case "$p" in
      *[[:space:]]*|*%*|*'"'*|*"'"*|*\\*)
        err "Path must not contain spaces, %, or quotes: '$p'"; return 1;;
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
          err "Path $p is not suitable for installation (the service cannot see it with PrivateTmp/ProtectHome)."
          return 1;;
      esac
    done
  fi
  case "$CLI_BIN" in
    /*/tizrobot) ;;
    *) err "The tizrobot command path must be absolute and end with tizrobot: '$CLI_BIN'"; return 1;;
  esac
  case "$ENV_FILE" in
    "$ENV_DIR"/*) ;;
    *) err "The settings file must be inside the settings directory: '$ENV_FILE'"; return 1;;
  esac
  local -a dirs=("$APP_DIR" "$DATA_DIR" "$ENV_DIR" "$BACKUP_DIR")
  local i=0 j=0
  for i in 0 1 2 3; do
    for j in 0 1 2 3; do
      if [ "$i" -lt "$j" ] && paths_overlap "${dirs[$i]}" "${dirs[$j]}"; then
        err "Install paths must not be identical or nested inside each other: ${dirs[$i]} and ${dirs[$j]}"
        return 1
      fi
    done
  done
}
# One manager at a time: a menu update racing a CLI backup/restore can
# swap code or data under the other. Held on fd 9 for the process (or
# menu-action subshell) lifetime; read-only commands skip it.
acquire_lock() {
  [ -n "${TIZROBOT_LOCK_HELD:-}" ] && return 0
  command -v flock >/dev/null 2>&1 || return 0
  mkdir -p "$(dirname "$LOCK_FILE")" 2>/dev/null || return 0
  exec 9>"$LOCK_FILE" || return 0
  if ! flock -n 9; then
    err "Another TizroBot management operation is already running; please wait and try again."
    return 1
  fi
  TIZROBOT_LOCK_HELD=1
  export TIZROBOT_LOCK_HELD
}
run_action() {
  acquire_lock || return 1
  "$@"
}
check_systemd() {
  if ! command -v systemctl >/dev/null 2>&1 || [ ! -d /run/systemd/system ]; then
    err "systemd not found; TizroBot requires an Ubuntu/Debian server with systemd."
    return 1
  fi
}

# ---------------------------------------------------------------- env file
set_env() {
  # set_env KEY VALUE — atomic update/append in ENV_FILE (never sourced).
  local key="$1" value="$2"
  case "$value" in
    *$'\n'*|*$'\r'*) err "The value of $key must not span multiple lines."; return 1;;
  esac
  mkdir -p "$ENV_DIR"; chmod 700 "$ENV_DIR" 2>/dev/null || true
  touch "$ENV_FILE"; chmod 600 "$ENV_FILE"
  TIZROBOT_SETENV_VALUE="$value" python3 - "$ENV_FILE" "$key" <<'PY'
import os, pathlib, sys, tempfile
path, key = pathlib.Path(sys.argv[1]), sys.argv[2]
value = os.environ["TIZROBOT_SETENV_VALUE"]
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
fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tizrobot-env-")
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
    err "Invalid service user: '$SERVICE_USER' (must not be root)."
    return 1
  fi
  mkdir -p "$DATA_DIR"
  if ! id "$SERVICE_USER" >/dev/null 2>&1; then
    useradd --system --no-create-home --home-dir "$DATA_DIR" \
        --shell /usr/sbin/nologin "$SERVICE_USER" 2>/dev/null \
      || useradd --system --no-create-home --home-dir "$DATA_DIR" \
        --shell /sbin/nologin "$SERVICE_USER" \
      || { err "Failed to create system user $SERVICE_USER."; return 1; }
  fi
  if ! getent group "$SERVICE_USER" >/dev/null 2>&1; then
    groupadd --system "$SERVICE_USER" 2>/dev/null \
      || { err "Failed to create system group $SERVICE_USER."; return 1; }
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
  chmod 600 "$BACKUP_DIR"/tizrobot-backup-*.tar.gz \
            "$BACKUP_DIR"/tizrobot-backup-*.tar.gz.sha256 2>/dev/null || true
  [ -f "$SERVICE_FILE" ] && chmod 644 "$SERVICE_FILE"
  [ -f "$WEB_SERVICE_FILE" ] && chmod 644 "$WEB_SERVICE_FILE"
  return 0
}

# ---------------------------------------------------------------- CLI command
# Typing `tizrobot` on the server opens this management menu; subcommands
# (tizrobot update|restart|status|logs|backup|webpanel|uninstall|...) run
# the matching action directly. The wrapper carries a marker line so
# uninstall only ever removes our own file, never a foreign program
# that happens to share the name.
CLI_MARKER="# TizroBot management command (installed by TizroBot install.sh)"
install_cli_command() {
  local dir="" tmp=""
  dir="$(dirname "$CLI_BIN")"
  mkdir -p "$dir" || return 1
  if [ -e "$CLI_BIN" ] && [ ! -L "$CLI_BIN" ] \
      && ! grep -qF "$CLI_MARKER" "$CLI_BIN" 2>/dev/null; then
    err "File $CLI_BIN already exists and does not belong to TizroBot; left it untouched. To manage TizroBot: sudo bash $APP_DIR/install.sh"
    return 1
  fi
  tmp="$dir/.tizrobot-cli.$$"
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
    say "🗑 Removed the tizrobot command from $CLI_BIN."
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
      say "🖥 Operating system: $id $version (supported)";;
    ubuntu:*)
      say "⚠️ Ubuntu $version is untested; tested versions are 20.04, 22.04, and 24.04. Continuing…";;
    "") say "⚠️ Could not detect the operating system; continuing…";;
    *) say "⚠️ $id $version is untested; TizroBot is optimized for Ubuntu/Debian. Continuing…";;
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
      say "📦 Prerequisites are already installed; skipped apt."
    else
      apt_update || { err "apt-get update failed; check your internet connection and repositories."; return 1; }
      apt_install python3 python3-pil fonts-dejavu-core \
        ca-certificates curl git tar hostname mawk \
        || { err "Failed to install prerequisites with apt."; return 1; }
    fi
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y python3 python3-pillow ca-certificates curl git tar \
      || { err "Failed to install prerequisites with dnf."; return 1; }
  elif command -v yum >/dev/null 2>&1; then
    yum install -y python3 python3-pillow ca-certificates curl git tar \
      || { err "Failed to install prerequisites with yum."; return 1; }
  else
    err "No supported package manager found (apt/dnf/yum). Install Python 3.8+ and Pillow manually."
    return 1
  fi
  verify_python
}
verify_python() {
  python3 - <<'PY' || { err "Python 3.8+ with Pillow, sqlite3, and ssl is required (python3-pil / python3-pillow)."; return 1; }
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
    read -r -p "TizroBot GitHub repo URL: " REPO_URL || true
  fi
  case "$REPO_URL" in
    https://*|git@*|ssh://*|/*|./*|../*) ;;
    *) err "Invalid repo URL: $REPO_URL"; return 1;;
  esac
  FETCH_TMP="$(mktemp -d)"
  : > "$FETCH_TMP/.tizrobot-fetch"
  if ! git_noninteractive clone --depth 1 -- "$REPO_URL" "$FETCH_TMP/TizroBot" >&2; then
    rm -rf "$FETCH_TMP"; FETCH_TMP=""
    err "Download from GitHub failed: $REPO_URL"
    return 1
  fi
  echo "$FETCH_TMP/TizroBot"
}
cleanup_fetch_tmp() {
  # cleanup_fetch_tmp SRC — remove SRC's parent only when fetch_source
  # created it (marker present); a user's own ~/TizroBot clone is safe.
  local src="${1:-}" parent=""
  [ -n "$src" ] || return 0
  parent="$(dirname "$src")"
  if [ "$(basename "$src")" = "TizroBot" ] && [ -f "$parent/.tizrobot-fetch" ]; then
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
      err "File $f is missing or empty in the source: $src"
      return 1
    fi
  done
  python3 - "$src/bot.py" "$src/webpanel.py" <<'PY' || { err "The new code has a syntax error; install/update stopped."; return 1; }
import pathlib, sys
for name in sys.argv[1:]:
    compile(pathlib.Path(name).read_text(encoding="utf-8"), name, "exec")
PY
  bash -n "$src/install.sh" || { err "The new install.sh has a syntax error."; return 1; }
  if [ ! -d "$src/vendor/segno" ]; then
    say "⚠️ The vendor/segno directory is missing from the source; QR codes may not work."
  fi
}
copy_app() {
  # Copy code only; never a database, env file or admin list. Files are
  # replaced by rename (new inode), so replacing install.sh while bash is
  # running it — or bot.py while it runs — cannot corrupt the reader.
  local src="$1" f="" tmp=""
  if [ "$(cd "$src" 2>/dev/null && pwd)" = "$(cd "$APP_DIR" 2>/dev/null && pwd)" ]; then
    say "ℹ️ The source is the install directory itself; no copy needed."
    return 0
  fi
  validate_source "$src" || return 1
  mkdir -p "$APP_DIR"
  # Whitelist only: never .env/bot.db/admins.json from a source tree.
  # The .service/README/.env.example copies are reference material in
  # APP_DIR (the live units are generated by write_service).
  for f in bot.py webpanel.py plans.example.json banner.jpg install.sh \
           tizrobot.service tizrobot-web.service README.md .env.example \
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
      say "⚠️ Failed to copy .git; the next update will be done from the files."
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
       --unit="tizrobot-sandbox-probe-$$" \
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
      say "⚠️ The systemd sandbox does not work on this server (containerized server?); services will run without the mount sandbox so the bot can start." >&2
    fi
    printf '# mount sandbox disabled: not supported on this server (226/NAMESPACE)\n'
  fi
}
write_service() {
  # Atomic replace: a truncated unit file (interrupted write) would
  # leave systemd with a broken service. PYTHONUNBUFFERED so print()
  # reaches journalctl immediately instead of sitting in a block
  # buffer; PYTHONDONTWRITEBYTECODE because APP_DIR is read-only
  # under ProtectSystem=strict; LANG for UTF-8 log output.
  local tmp=""
  mkdir -p "$(dirname "$SERVICE_FILE")"
  tmp="$SERVICE_FILE.new.$$"
  cat > "$tmp" <<EOF
[Unit]
Description=TizroBot Telegram VPN sales bot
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
Description=TizroBot web admin panel
After=network-online.target tizrobot.service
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
  say "🩺 Health check: checking $unit …"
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
            say "✅ $unit is healthy (PID $pid)."
            return 0
          fi
          code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 3 \
                  "http://127.0.0.1:$port/login" 2>/dev/null || echo 000)"
          case "$code" in
            200|301|302|303)
              say "✅ $unit is healthy (PID $pid, HTTP $code)."
              return 0;;
          esac
        fi
      fi
    fi
    sleep 1
  done
  err "$unit did not start up healthy. Status and latest logs:"
  systemctl --no-pager --full status "$unit" 2>&1 | head -n 20 || true
  journalctl -u "$unit" -n 30 --no-pager 2>/dev/null || true
  return 1
}
health_check_all() {
  local failed=0 checked=0 port=""
  if [ -f "$SERVICE_FILE" ]; then
    checked=1
    health_check_unit tizrobot || failed=1
  fi
  if [ -f "$WEB_SERVICE_FILE" ]; then
    checked=1
    port="$(get_env WEBPANEL_PORT)"; port="${port:-8765}"
    health_check_unit tizrobot-web "$port" || failed=1
  fi
  if [ "$checked" -eq 0 ]; then
    err "No service is installed."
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
         say "🧱 ufw firewall: opened ports $*.";;
    firewalld) for port in "$@"; do
                 firewall-cmd --permanent --add-port="$port/tcp" >/dev/null 2>&1 || true
               done
               firewall-cmd --reload >/dev/null 2>&1 || true
               say "🧱 firewalld firewall: opened ports $*.";;
    *) say "🧱 No active firewall (ufw/firewalld) found; if you have a cloud firewall, open ports $* there.";;
  esac
}
close_firewall() {
  local tool port=""; tool="$(firewall_tool)"
  case "$tool" in
    ufw) for port in "$@"; do ufw delete allow "$port/tcp" >/dev/null 2>&1 || true; done
         say "🧱 ufw firewall: closed ports $*.";;
    firewalld) for port in "$@"; do
                 firewall-cmd --permanent --remove-port="$port/tcp" >/dev/null 2>&1 || true
               done
               firewall-cmd --reload >/dev/null 2>&1 || true
               say "🧱 firewalld firewall: closed ports $*.";;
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
  say "🌐 Web panel link: $(webpanel_url)"
  say "👤 Web panel username: $user"
  say "🔑 The web panel password is the one you entered during installation."
  if [ "$(get_env WEBPANEL_HTTPS)" = "1" ] && [ -n "$(get_env WEBPANEL_DOMAIN)" ]; then
    say "📱 Store Mini App: https://$(get_env WEBPANEL_DOMAIN)/app"
  fi
  if [ -n "$(get_env ZARINPAL_MERCHANT_ID)" ]; then
    if [ -n "$(get_env PUBLIC_BASE_URL)" ]; then
      say "💳 Zarinpal gateway is active (callback: $(get_env PUBLIC_BASE_URL)/zarinpal/callback)"
    else
      say "⚠️ A Zarinpal merchant ID is set but there is no HTTPS domain; the payment callback will not work."
    fi
  fi
  if [ -z "$(get_env WEBPANEL_DOMAIN)" ]; then
    say "⚠️ Without a domain, the link uses the IP address and port and has no HTTPS; for better security, connect a subdomain from the web panel menu."
  fi
}
render_nginx_site() {
  # render_nginx_site DOMAIN PORT
  cat <<EOF
# TizroBot web panel — managed by install.sh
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
    err "nginx configuration has an error:"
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
  path="$(nginx_site_path)" || { err "nginx configuration directory not found."; return 1; }
  escaped="$(printf '%s' "$domain" | sed 's/\./\\./g')"
  other="$(grep -rl "server_name[^;]*\\b${escaped}\\b" \
      "$NGINX_AVAILABLE_DIR" "$NGINX_CONF_DIR" 2>/dev/null \
      | grep -v "^${path}$" | head -n 1 || true)"
  [ -n "$other" ] && say "⚠️ Domain $domain also appears in another file: $other (this may cause a conflict)"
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
  err "nginx did not start with the new configuration; the previous configuration was restored."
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
      || say "⚠️ The TizroBot site was removed from nginx but reloading nginx failed (does another configuration have an error?)."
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
  say "📦 Installing nginx and certbot for the web panel…"
  if command -v apt-get >/dev/null 2>&1; then
    apt_update || return 1
    apt_install nginx certbot python3-certbot-nginx || return 1
    systemctl enable --now nginx >/dev/null 2>&1 || true
  elif command -v dnf >/dev/null 2>&1; then
    dnf install -y nginx certbot python3-certbot-nginx || dnf install -y nginx certbot
  elif command -v yum >/dev/null 2>&1; then
    yum install -y nginx certbot python3-certbot-nginx || yum install -y nginx certbot
  else
    err "No package manager found to install nginx."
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
    err "certbot is not installed; the web panel will open over HTTP on the domain for now."
    return 1
  fi
  ip="$(public_ip)"
  if ! dns_points_here "$domain" "$ip"; then
    say "⚠️ Domain $domain does not point to the server IP ($ip) yet (check the A record; DNS propagation may take a while)."
    confirm "Try to obtain the certificate anyway?" || {
      set_env WEBPANEL_HTTPS "0"; set_env WEBPANEL_COOKIE_SECURE "0"
      say "ℹ️ The web panel will open at http://$domain for now; once DNS is fixed, try again from the web panel menu."
      return 1
    }
  fi
  say "🔒 Obtaining an HTTPS certificate for $domain from Let's Encrypt…"
  say "   (ports 80 and 443 must be open to the internet)"
  local -a args=(--nginx -d "$domain" --non-interactive --agree-tos --redirect)
  if [ -n "$email" ]; then args+=(--email "$email")
  else args+=(--register-unsafely-without-email); fi
  if certbot "${args[@]}"; then
    set_env WEBPANEL_HTTPS "1"
    set_env WEBPANEL_COOKIE_SECURE "1"
    # Automatic renewal (certbot package usually ships the timer).
    systemctl enable --now certbot.timer >/dev/null 2>&1 || true
    say "✅ HTTPS is active (automatic certificate renewal via certbot.timer)."
    return 0
  fi
  err "Could not obtain the HTTPS certificate (check DNS or the firewall). The web panel will open at http://$domain; try again later from the web panel menu."
  set_env WEBPANEL_HTTPS "0"
  set_env WEBPANEL_COOKIE_SECURE "0"
  return 1
}
ask_web_password() {
  local pw="" pw2="" hash=""
  while true; do
    read_secret pw "Web panel password (at least 8 characters): " || return 1
    read_secret pw2 "Repeat password: " || return 1
    if [ "${#pw}" -lt 8 ]; then err "Password is too short."; continue; fi
    if [ "$pw" != "$pw2" ]; then err "Passwords do not match."; continue; fi
    break
  done
  # Password goes via stdin, never argv; only the PBKDF2 hash is stored.
  hash="$(printf '%s' "$pw" | python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); import webpanel; print(webpanel.hash_password(sys.stdin.read()))' "$APP_DIR")"
  [ -n "$hash" ] || { err "Failed to create the password hash."; return 1; }
  set_env WEBPANEL_PASSWORD_HASH "$hash"
}
ask_webpanel_port() {
  # Echoes a valid, free-enough port. $1 = current port (may be ours).
  local current="${1:-}" port=""
  while true; do
    read_input port "Port [${current:-8765}]: " || return 1
    port="${port:-${current:-8765}}"
    if ! valid_webpanel_port "$port"; then
      err "Port must be a number between 1024 and 65535."
      continue
    fi
    if [ "$port" != "$current" ] && port_in_use "$port"; then
      say "⚠️ Port $port is currently in use by another program." >&2
      confirm "Continue with this port anyway?" || continue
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
  say "🌐 Web panel setup"
  say "1) Web panel subdomain or domain (e.g. panel.example.com)"
  say "   First create a DNS A record for this subdomain pointing to the server IP ($(public_ip))."
  say "   If you do not have a domain, leave it empty; the link will use the IP address and port."
  while true; do
    if [ -n "$current_domain" ]; then
      read_input domain "Subdomain [$current_domain] (enter - to remove the domain): " || return 1
      [ -z "$domain" ] && domain="$current_domain"
      [ "$domain" = "-" ] && domain=""
    else
      read_input domain "Subdomain (optional): " || return 1
    fi
    domain="$(normalize_domain "$domain")"
    [ -z "$domain" ] && break
    valid_domain "$domain" && break
    err "Invalid domain; e.g. panel.example.com"
  done
  say "2) Web panel port on the server"
  port="$(ask_webpanel_port "$(get_env WEBPANEL_PORT)")"
  say "3) Web panel login username"
  while true; do
    read_input user "Username [$(get_env WEBPANEL_USERNAME)]: " || return 1
    user="${user:-$(get_env WEBPANEL_USERNAME)}"; user="${user:-admin}"
    valid_web_username "$user" && break
    err "Username must be 3 to 32 English letters, digits, or ._- characters."
  done
  say "4) Web panel login password"
  if webpanel_configured \
      && ! confirm "Change the web panel password too?"; then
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
      read_input email "Email for the Let's Encrypt HTTPS certificate (optional): " || return 1
      [ -z "$email" ] && break
      valid_email "$email" && break
      err "Invalid email; leave it empty or enter a valid one."
    done
    WEBPANEL_EMAIL_INPUT="$email"
  fi
  set_env WEBPANEL_DOMAIN "$domain"
  set_env WEBPANEL_PORT "$port"
  set_env WEBPANEL_USERNAME "$user"
  say "5) Zarinpal payment gateway (optional)"
  say "   Enter your Zarinpal merchant ID to enable online payments; if you do not have one, leave it empty (you can add it later in the web panel settings)."
  read_input merchant "Zarinpal merchant ID [$(get_env ZARINPAL_MERCHANT_ID)]: " || return 1
  merchant="${merchant:-$(get_env ZARINPAL_MERCHANT_ID)}"
  [ "$merchant" = "-" ] && merchant=""
  set_env ZARINPAL_MERCHANT_ID "$merchant"
}
disable_webpanel_service() {
  # Stop/remove the web unit + nginx site; settings stay for re-enable.
  systemctl stop tizrobot-web 2>/dev/null || true
  systemctl disable tizrobot-web 2>/dev/null || true
  systemctl reset-failed tizrobot-web 2>/dev/null || true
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
    err "The web panel has no password yet; set it up first with web panel option 1."
    return 1
  fi
  ensure_service_user || return 1
  fix_permissions
  domain="$(get_env WEBPANEL_DOMAIN)"
  port="$(get_env WEBPANEL_PORT)"; port="${port:-8765}"
  [ -n "$(get_env WEBPANEL_USERNAME)" ] || set_env WEBPANEL_USERNAME "admin"
  write_web_service
  systemctl enable tizrobot-web >/dev/null 2>&1 \
    || err "Failed to enable the web panel to start automatically at boot (systemctl enable tizrobot-web)."
  if [ -n "$domain" ] && install_nginx_certbot; then
    if [ "$(get_env WEBPANEL_HTTPS)" = "1" ] && ! https_site_valid; then
      # Stale flag from another server / deleted cert: tell the truth
      # (HTTP for now) and let setup_https below re-issue when allowed.
      say "⚠️ The HTTPS certificate for this domain was not found on this server; the web panel will use HTTP temporarily."
      set_env WEBPANEL_HTTPS "0"
      set_env WEBPANEL_COOKIE_SECURE "0"
    fi
    set_env WEBPANEL_HOST "127.0.0.1"
    systemctl restart tizrobot-web || true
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
      err "Failed to create the nginx site; the web panel will open via IP address and port temporarily."
      set_env WEBPANEL_HOST "0.0.0.0"
      set_env WEBPANEL_HTTPS "0"
      set_env WEBPANEL_COOKIE_SECURE "0"
      systemctl restart tizrobot-web || true
      open_firewall "$port"
    fi
  else
    if [ -n "$domain" ]; then
      err "nginx was not installed; the web panel will open via IP address and port."
    fi
    set_env WEBPANEL_HOST "0.0.0.0"
    set_env WEBPANEL_HTTPS "0"
    set_env WEBPANEL_COOKIE_SECURE "0"
    remove_nginx_site
    systemctl restart tizrobot-web || true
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
  if [ -f "$SERVICE_FILE" ] && systemctl is-active --quiet tizrobot 2>/dev/null; then
    systemctl restart tizrobot \
      || err "Failed to restart the bot to apply the web panel/Mini App settings."
  fi
  print_webpanel_access
}
setup_webpanel() {
  if ! webpanel_configured; then
    if confirm "Install the web admin panel too?"; then
      webpanel_wizard
      apply_webpanel_network "$WEBPANEL_EMAIL_INPUT"
    else
      if [ -f "$WEB_SERVICE_FILE" ]; then
        # Leftover unit with no password hash would crash-loop and
        # fail the install health check; remove it, keep settings.
        disable_webpanel_service
      fi
      say "ℹ️ Web panel not installed; you can install it later with management menu option 10."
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
if not any(n.endswith("bot.db") or n.endswith("tizrobot.env") for n in names):
    print("no bot.db or tizrobot.env in archive", file=sys.stderr)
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
    err "Nothing to back up (no data/settings found)."
    return 1
  fi
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  stamp="$(date +%Y%m%d-%H%M%S)"
  file="$BACKUP_DIR/tizrobot-backup-$stamp.tar.gz"
  while [ -e "$file" ]; do
    n=$((n + 1)); file="$BACKUP_DIR/tizrobot-backup-$stamp-$n.tar.gz"
  done
  # Staging holds the DB + token: keep it in the private
  # backup dir (700), not /tmp, in case we are interrupted.
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  staging="$(mktemp -d "$BACKUP_DIR/.tizrobot-staging.XXXXXX")"
  # Mirror the absolute layout inside the archive (var/lib/tizrobot/...,
  # etc/tizrobot/...) so restore knows where everything belongs.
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
        err "Database backup failed; no incomplete backup was created."
        return 1
      fi
    fi
  else
    say "⚠️ Data directory is missing; backing up settings only."
  fi
  if [ -d "$ENV_DIR" ]; then
    mkdir -p "$staging$ENV_DIR"
    cp -a "$ENV_DIR"/. "$staging$ENV_DIR"/ 2>/dev/null || true
  else
    say "⚠️ Settings directory is missing; backing up data only."
  fi
  if ! tar -czf "$file.tmp.$$" -C "$staging" .; then
    rm -rf "$staging" "$file.tmp.$$"
    err "Failed to create the backup file."
    return 1
  fi
  rm -rf "$staging"
  if ! validate_backup_archive "$file.tmp.$$"; then
    rm -f "$file.tmp.$$"
    err "The created backup was not valid and was deleted."
    return 1
  fi
  mv -f "$file.tmp.$$" "$file"
  chmod 600 "$file"
  if command -v sha256sum >/dev/null 2>&1; then
    (cd "$BACKUP_DIR" && sha256sum "$(basename "$file")") > "$file.sha256"
    chmod 600 "$file.sha256"
  fi
  LAST_BACKUP_FILE="$file"
  say "💾 Backup created: $file"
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
    say "ℹ️ Token/numeric admin ID is not configured; the backup was kept on the server only."
    return 0
  fi
  size="$(stat -c%s "$file" 2>/dev/null || echo 0)"
  if [ "$size" -gt 49000000 ]; then
    say "⚠️ The backup is larger than the Telegram bot upload limit (50 MB); it was kept on the server only: $file"
    return 0
  fi
  if TIZROBOT_TG_TOKEN="$token" python3 - "$admin_id" "$file" <<'PYEOF'
import json, os, secrets, sys, urllib.request
from pathlib import Path
token = os.environ["TIZROBOT_TG_TOKEN"]
chat_id, path = sys.argv[1], Path(sys.argv[2])
boundary = "----tizrobot" + secrets.token_hex(8)
body = b""
for name, value in [("chat_id", chat_id),
                    ("caption", f"💾 TizroBot backup — {path.name}")]:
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
    say "📩 Backup sent to the admin on Telegram."
  else
    err "Failed to send the backup to Telegram; the file is on the server: $file"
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
      < <(ls -t "$BACKUP_DIR"/tizrobot-backup-*.tar.gz 2>/dev/null || true)
    if [ "${#backups[@]}" -eq 0 ]; then
      err "No backup found in $BACKUP_DIR."
      read -r -p "Backup file path: " file
    else
      say "Available backups (newest first):"
      local i=0
      for b in "${backups[@]}"; do
        i=$((i + 1)); say "  $i) $b"
      done
      read -r -p "Backup number or file path: " choice
      case "$choice" in
        ''|*[!0-9]*) file="$choice";;
        *) if [ "$choice" -ge 1 ] && [ "$choice" -le "${#backups[@]}" ]; then
             file="${backups[$((choice - 1))]}"
           else
             err "Invalid number."; return 1
           fi;;
      esac
    fi
  fi
  [ -n "$file" ] && [ -f "$file" ] || { err "Backup file not found: $file"; return 1; }
  if [ -f "$file.sha256" ] && command -v sha256sum >/dev/null 2>&1; then
    if ! (cd "$(dirname "$file")" && sha256sum -c "$(basename "$file").sha256" >/dev/null 2>&1); then
      err "Backup checksum is incorrect; the file is corrupted or has been modified. Restore stopped."
      return 1
    fi
    say "✅ Backup checksum is valid."
  fi
  validate_backup_archive "$file" || {
    err "Invalid backup file; restore stopped."
    return 1
  }
  # Staging holds the DB + token: keep it in the private
  # backup dir (700), not /tmp, in case we are interrupted.
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  staging="$(mktemp -d "$BACKUP_DIR/.tizrobot-staging.XXXXXX")"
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
    err "Failed to extract the backup."
    return 1
  fi
  # Locate data/env inside the archive: current layout, the default
  # layout (backups from another server), or a flat archive.
  local cand=""
  for cand in "$staging$DATA_DIR" "$staging/var/lib/tizrobot" "$staging/data"; do
    if [ -f "$cand/bot.db" ] || [ -f "$cand/admins.json" ]; then src_data="$cand"; break; fi
  done
  for cand in "$staging$ENV_DIR" "$staging/etc/tizrobot" "$staging/etc"; do
    if [ -f "$cand/tizrobot.env" ]; then src_env="$cand"; break; fi
  done
  if [ -z "$src_data" ] && [ -f "$staging/bot.db" ]; then src_data="$staging"; fi
  if [ -z "$src_env" ] && [ -f "$staging/tizrobot.env" ]; then src_env="$staging"; fi
  if [ -z "$src_data" ] && [ -z "$src_env" ]; then
    rm -rf "$staging"
    err "Neither a database nor settings were found in the backup; restore stopped."
    return 1
  fi
  [ -z "$src_data" ] && say "⚠️ The backup has no database; restoring settings only."
  [ -z "$src_env" ] && say "⚠️ The backup has no settings; restoring the database only."
  say "♻️ Restoring from: $file"
  confirm "Replace the current database and settings with this backup? (the current state will be backed up first)" \
    || { rm -rf "$staging"; say "Cancelled."; return 0; }
  if [ -d "$DATA_DIR" ] || [ -f "$ENV_FILE" ]; then
    do_backup nosend || { rm -rf "$staging"; err "Pre-restore backup failed; restore stopped."; return 1; }
    pre_backup="$LAST_BACKUP_FILE"
  fi
  ensure_service_user || { rm -rf "$staging"; return 1; }
  systemctl stop tizrobot tizrobot-web 2>/dev/null || true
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
      cp -a "$src_env/tizrobot.env" "$ENV_DIR/"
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
    say "✅ Data and settings restored. The bot is not installed; install it with option 1."
    [ -n "$trash_data" ] && rm -rf "$trash_data"
    [ -n "$trash_env" ] && rm -rf "$trash_env"
    return 0
  fi
  write_service
  systemctl enable tizrobot >/dev/null 2>&1 \
    || err "Failed to enable the bot to start automatically at boot (systemctl enable tizrobot)."
  systemctl restart tizrobot || true
  if webpanel_configured; then
    apply_webpanel_network "" no-https
  elif [ -f "$WEB_SERVICE_FILE" ]; then
    say "ℹ️ The restored settings have no web panel; the web panel service was stopped."
    disable_webpanel_service
  fi
  if health_check_all; then
    [ -n "$trash_data" ] && rm -rf "$trash_data"
    [ -n "$trash_env" ] && rm -rf "$trash_env"
    say "✅ Restore complete and the bot is healthy."
    [ -n "$pre_backup" ] && say "💾 Pre-restore backup: $pre_backup"
    return 0
  fi
  err "The bot did not start up healthy after the restore; rolling back to the previous state…"
  systemctl stop tizrobot tizrobot-web 2>/dev/null || true
  if [ -n "$trash_data" ] && [ -d "$trash_data" ]; then
    rm -rf "$DATA_DIR"; mv "$trash_data" "$DATA_DIR"
  fi
  if [ -n "$trash_env" ] && [ -d "$trash_env" ]; then
    rm -rf "$ENV_DIR"; mv "$trash_env" "$ENV_DIR"
  fi
  fix_permissions
  write_service
  systemctl restart tizrobot || true
  if webpanel_configured; then apply_webpanel_network "" no-https; fi
  if health_check_all; then
    err "Restore failed, but the previous state was restored successfully."
  else
    err "Both the restore and the rollback ran into problems; check the logs (option 8). Pre-restore backup: $pre_backup"
  fi
  return 1
}

# ---------------------------------------------------------------- token/admin
validate_token() {
  # Prints bot username on success. Token via environment, never argv.
  TIZROBOT_TG_TOKEN="$1" python3 - <<'PY'
import json, os, sys, urllib.request
token = os.environ["TIZROBOT_TG_TOKEN"]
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
    read_secret token "Bot token from BotFather: " || return 1
    valid_token_format "$token" && break
    err "Invalid token format (e.g. 123456789:AA…). Please enter it again."
  done
  if bot_user="$(validate_token "$token")"; then
    say "✅ Bot found: @$bot_user" >&2
  else
    err "Token could not be verified; check your internet connection or the token."
    confirm "Continue with this token anyway?" || return 1
    bot_user=""
  fi
  printf '%s\t%s' "$token" "$bot_user"
}
ask_admin() {
  local admin=""
  say "Admin: numeric Telegram ID or username (e.g. 123456789 or @username)" >&2
  while true; do
    read_input admin "Admin: " || return 1
    valid_admin "$admin" && break
    err "Invalid admin; enter a numeric Telegram ID or username."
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
  read_input shop "Shop name [$(get_env SHOP_NAME)]: " || return 1
  shop="${shop:-$(get_env SHOP_NAME)}"; shop="${shop:-TizroBot}"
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
    say "TizroBot is already installed. To update, choose option 2."
    confirm "Reinstall (settings and database will be kept)?" || return 0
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
    say "ℹ️ Previous settings (token/admin) were kept."
    set_env BOT_DB "$DATA_DIR/bot.db"
    set_env ADMINS_FILE "$DATA_DIR/admins.json"
    set_env BOT_LOCK "$DATA_DIR/bot.lock"
  fi
  fix_permissions
  install_cli_command || true
  write_service
  systemctl enable tizrobot >/dev/null 2>&1 \
    || { err "Failed to enable the bot service (systemctl enable tizrobot)."; return 1; }
  setup_webpanel
  systemctl restart tizrobot
  fix_permissions
  if ! health_check_all; then
    err "Installation finished but the bot did not start up healthy; check the log above (token/internet). After fixing the problem, choose option 4 (Restart)."
    return 1
  fi
  say ""
  say "✅ Installation complete and the bot is healthy."
  if [ "$CLI_OK" = "1" ]; then
    say "   From now on, whenever you type this on the server: tizrobot"
    say "   the management menu opens (e.g. tizrobot update, tizrobot status, tizrobot logs, tizrobot backup, tizrobot webpanel)."
  else
    say "   To manage TizroBot: sudo bash $APP_DIR/install.sh"
  fi
  say "   In the bot, open the admin settings and enter your Sanaei panel, card, channel, and support details to start real sales."
  if webpanel_configured; then print_webpanel_access; fi
}

# ---------------------------------------------------------------- update
snapshot_app() {
  local dest="$1" f=""
  mkdir -p "$dest"
  for f in bot.py webpanel.py plans.example.json banner.jpg install.sh \
           tizrobot.service tizrobot-web.service; do
    [ -f "$APP_DIR/$f" ] && cp -f "$APP_DIR/$f" "$dest/$f"
  done
  [ -d "$APP_DIR/vendor" ] && cp -r "$APP_DIR/vendor" "$dest/vendor"
  return 0
}
restore_app_snapshot() {
  local src="$1" f="" tmp=""
  for f in bot.py webpanel.py plans.example.json banner.jpg install.sh \
           tizrobot.service tizrobot-web.service; do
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
    say "ℹ️ The web panel is not configured; the web panel service was stopped."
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
  installed || { err "Not installed yet; choose option 1 first."; return 1; }
  # Repair/refresh base packages too: a new version may need a package
  # the old one did not, and apt is skipped when everything is present.
  install_packages || return 1
  ensure_service_user || return 1
  local staging="" src="" snapshot="" git_ref="" git_head_old=""
  staging="$(mktemp -d)"
  snapshot="$staging/snapshot"
  if [ -d "$APP_DIR/.git" ] && command -v git >/dev/null 2>&1; then
    if [ -n "$(git_app status --porcelain 2>/dev/null)" ]; then
      say "⚠️ There are manual changes in the install directory; the update will overwrite them."
      confirm "Continue?" || { rm -rf "$staging"; return 0; }
    fi
    git_head_old="$(git_app rev-parse HEAD 2>/dev/null || true)"
    if ! git_app fetch --prune origin >&2; then
      if [ -f "$SCRIPT_DIR/bot.py" ] && [ "$SCRIPT_DIR" != "$APP_DIR" ]; then
        say "⚠️ Update from GitHub failed; updating from the files in this directory instead."
        src="$SCRIPT_DIR"
        git_ref=""
      else
        rm -rf "$staging"
        err "Update from GitHub failed; the current version was left untouched."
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
        err "Failed to extract the new version; the current version was left untouched."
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
    err "The new version is not valid; the update was not applied and the current version remains in place."
    return 1
  fi
  if cmp -s "$src/bot.py" "$APP_DIR/bot.py" \
      && cmp -s "$src/webpanel.py" "$APP_DIR/webpanel.py" \
      && cmp -s "$src/install.sh" "$APP_DIR/install.sh"; then
    rm -rf "$staging"; cleanup_fetch_tmp "$src"
    install_cli_command || true
    say "✅ The latest version is already installed; no update needed. Manage with: tizrobot"
    return 0
  fi
  do_backup nosend || {
    rm -rf "$staging"; cleanup_fetch_tmp "$src"
    err "Pre-update backup failed; update stopped."
    return 1
  }
  say "💾 Pre-update backup: $LAST_BACKUP_FILE"
  snapshot_app "$snapshot"
  if ! copy_app "$src"; then
    # A half-copied tree (some files new, some old) must not be left
    # for the next restart: put the snapshot back.
    restore_app_snapshot "$snapshot"
    fix_permissions
    rm -rf "$staging"; cleanup_fetch_tmp "$src"
    err "Failed to copy the new version; the previous version remains in place."
    return 1
  fi
  cleanup_fetch_tmp "$src"
  fix_permissions
  install_cli_command || true
  write_service
  systemctl restart tizrobot || true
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
    say "✅ Updated and the bot is healthy. Settings and database were kept. Manage with: tizrobot"
    return 0
  fi
  err "The new version did not start up healthy; automatic rollback to the previous version…"
  restore_app_snapshot "$snapshot"
  if [ -n "$git_head_old" ]; then
    git_app reset --soft "$git_head_old" >/dev/null 2>&1 || true
  fi
  fix_permissions
  write_service
  systemctl restart tizrobot || true
  apply_or_disable_web
  rm -rf "$staging"
  if health_check_all; then
    err "Update failed, but the previous version was restored successfully and the bot is working."
  else
    err "Both the update and the rollback ran into problems; check the logs (option 8). Pre-update backup: $LAST_BACKUP_FILE"
  fi
  return 1
}

# ---------------------------------------------------------------- remove
do_remove() {
  need_root
  validate_layout || return 1
  any_artifact || { err "No installation found."; return 1; }
  local port=""; port="$(get_env WEBPANEL_PORT)"; port="${port:-8765}"
  confirm "Remove the bot and its service?" || return 0
  systemctl stop tizrobot tizrobot-web 2>/dev/null || true
  systemctl disable tizrobot tizrobot-web 2>/dev/null || true
  systemctl reset-failed tizrobot tizrobot-web 2>/dev/null || true
  remove_nginx_site
  remove_cli_command
  rm -f "$SERVICE_FILE" "$WEB_SERVICE_FILE"
  systemctl daemon-reload 2>/dev/null || true
  # Close only the direct web-panel port we opened; 80/443 may serve
  # other sites on this server, so they are left alone.
  close_firewall "$port"
  safe_dir_guard "$APP_DIR" "APP_DIR" || return 1
  rm -rf "$APP_DIR"
  if confirm "Delete the database and settings (token) too?"; then
    safe_dir_guard "$DATA_DIR" "DATA_DIR" || return 1
    safe_dir_guard "$ENV_DIR" "ENV_DIR" || return 1
    rm -rf "$DATA_DIR" "$ENV_DIR"
    say "🗑 Everything was deleted. Backups remain in $BACKUP_DIR (they contain the token; delete them manually if you no longer need them)."
  else
    say "🗑 Bot removed; the database and settings were kept so the next install can reuse them."
  fi
  say "ℹ️ The system user $SERVICE_USER and the backups were kept."
}

# ---------------------------------------------------------------- run control
do_restart() {
  need_root
  validate_layout || return 1
  check_systemd || return 1
  installed || { err "Not installed yet; choose option 1 first."; return 1; }
  ensure_service_user || return 1
  fix_permissions
  systemctl restart tizrobot || { err "Failed to restart the bot."; return 1; }
  if [ -f "$WEB_SERVICE_FILE" ]; then
    systemctl restart tizrobot-web || err "Failed to restart the web panel."
  fi
  health_check_all && say "🔄 Restarted and healthy."
}
do_start() {
  need_root
  validate_layout || return 1
  check_systemd || return 1
  installed || { err "Not installed yet; choose option 1 first."; return 1; }
  ensure_service_user || return 1
  fix_permissions
  systemctl start tizrobot || { err "Failed to start the bot."; return 1; }
  [ -f "$WEB_SERVICE_FILE" ] && { systemctl start tizrobot-web || true; }
  health_check_all && say "▶️ Started and healthy."
}
do_stop() {
  need_root
  # Only stop units we installed; never a foreign tizrobot.service.
  local -a units=()
  [ -f "$SERVICE_FILE" ] && units+=(tizrobot)
  [ -f "$WEB_SERVICE_FILE" ] && units+=(tizrobot-web)
  if [ "${#units[@]}" -eq 0 ]; then
    err "No service is installed."
    return 1
  fi
  systemctl stop "${units[@]}" 2>/dev/null || true
  say "⏹ Stopped. (This is temporary; it will start automatically after a server restart. For a permanent shutdown, use Remove or disable the web panel.)"
}
do_start_stop() {
  need_root
  say "1) Start the bot and web panel"
  say "2) Stop the bot and web panel"
  local choice=""; read -r -p "Choice: " choice
  case "$choice" in
    1) do_start;;
    2) do_stop;;
    *) err "Invalid choice."; return 1;;
  esac
}
do_status() {
  local unit="" state="" enabled="" pid="" latest=""
  for unit in tizrobot tizrobot-web; do
    if { [ "$unit" = "tizrobot" ] && [ -f "$SERVICE_FILE" ]; } \
        || { [ "$unit" = "tizrobot-web" ] && [ -f "$WEB_SERVICE_FILE" ]; }; then
      # is-active/is-enabled print the state AND exit nonzero when
      # inactive/disabled; `|| echo unknown` appended a second line.
      state="$(systemctl is-active "$unit" 2>/dev/null || true)"
      enabled="$(systemctl is-enabled "$unit" 2>/dev/null || true)"
      pid="$(systemctl show -p MainPID --value "$unit" 2>/dev/null || true)"
      state="${state:-unknown}"; enabled="${enabled:-unknown}"; pid="${pid:-0}"
      say "● $unit: $state (enabled: $enabled, PID: $pid)"
    else
      say "○ $unit: not installed"
    fi
  done
  if webpanel_configured; then
    print_webpanel_access
  else
    say "🌐 Web panel is not installed (menu option 10)."
  fi
  latest="$(ls -t "$BACKUP_DIR"/tizrobot-backup-*.tar.gz 2>/dev/null | head -n 1 || true)"
  if [ -n "$latest" ]; then
    say "💾 Latest backup: $latest"
  else
    say "💾 No backup has been taken yet (menu option 6)."
  fi
  say "🩺 For a full health check: tizrobot health — management menu: tizrobot"
}
do_logs() {
  # do_logs [LINES|-f]
  local arg="${1:-100}"
  local -a units=()
  [ -f "$SERVICE_FILE" ] && units+=(-u tizrobot)
  [ -f "$WEB_SERVICE_FILE" ] && units+=(-u tizrobot-web)
  if [ "${#units[@]}" -eq 0 ]; then
    err "No service is installed."
    return 1
  fi
  case "$arg" in
    -f|--follow) journalctl "${units[@]}" -n 50 -f --no-pager || true;;
    ''|*[!0-9]*) err "The number of log lines must be a number (or -f to follow live)."; return 1;;
    *) journalctl "${units[@]}" -n "$arg" --no-pager || true;;
  esac
}

# ---------------------------------------------------------------- change
do_change_token_admin() {
  need_root
  validate_layout || return 1
  [ -f "$ENV_FILE" ] || { err "Not installed yet."; return 1; }
  say "1) Change token"
  say "2) Change admin"
  say "3) Both"
  local choice=""; read -r -p "Choice: " choice
  case "$choice" in 1|2|3) ;; *) err "Invalid choice; nothing was changed."; return 1;; esac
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
    systemctl restart tizrobot || { err "Failed to restart the bot."; return 1; }
    # The web panel imports bot.py (token/admin) at startup too:
    # without a restart it keeps sending with the old token.
    if [ -f "$WEB_SERVICE_FILE" ]; then
      systemctl restart tizrobot-web || err "Failed to restart the web panel."
    fi
    health_check_all || {
      err "Saved, but the bot did not start up healthy; check the token/internet connection."
      return 1
    }
  fi
  say "✅ Saved and the bot is healthy."
}

# ---------------------------------------------------------------- web panel menu
do_webpanel() {
  need_root
  validate_layout || return 1
  check_systemd || return 1
  installed || { err "Not installed yet; choose option 1 first."; return 1; }
  ensure_service_user || return 1
  say "1) Install/set up the web panel (subdomain, port, username, password)"
  say "2) Disable the web panel"
  say "3) Change web panel password"
  say "4) Change port"
  say "5) Change subdomain/domain"
  say "6) Change username"
  say "7) Web panel status & link"
  say "8) Retry HTTPS"
  local choice=""; read -r -p "Choice: " choice
  case "$choice" in
    1) webpanel_wizard
       apply_webpanel_network "$WEBPANEL_EMAIL_INPUT"
       health_check_unit tizrobot-web "$(get_env WEBPANEL_PORT)" || true;;
    2) local port=""; port="$(get_env WEBPANEL_PORT)"; port="${port:-8765}"
       disable_webpanel_service
       close_firewall "$port"
       say "⏹ Web panel disabled. (Its settings were kept; enable it again with option 1.)";;
    3) ask_web_password
       if [ -f "$WEB_SERVICE_FILE" ]; then
         systemctl restart tizrobot-web || true
         health_check_unit tizrobot-web "$(get_env WEBPANEL_PORT)" || true
       else
         say "ℹ️ The web panel is currently disabled; the new password was saved and will apply when it is enabled."
       fi
       say "✅ Web panel password changed."; print_webpanel_access;;
    4) WEBPANEL_OLD_PORT="$(get_env WEBPANEL_PORT)"
       local port=""
       port="$(ask_webpanel_port "$WEBPANEL_OLD_PORT")"
       set_env WEBPANEL_PORT "$port"
       if webpanel_configured; then
         apply_webpanel_network "" no-https
         health_check_unit tizrobot-web "$port" || true
       else
         say "ℹ️ The web panel is not installed; the port was saved and will apply when it is installed."
       fi
       say "✅ Web panel port: $port";;
    5) local domain="" email="" current=""
       current="$(get_env WEBPANEL_DOMAIN)"
       WEBPANEL_OLD_PORT="$(get_env WEBPANEL_PORT)"
       say "New subdomain (e.g. panel.example.com); its A record must point to the server IP ($(public_ip))."
       say "To remove the domain and go back to IP address and port, enter -."
       while true; do
         read_input domain "Subdomain [$current]: " || return 1
         [ -z "$domain" ] && domain="$current"
         [ "$domain" = "-" ] && domain=""
         domain="$(normalize_domain "$domain")"
         [ -z "$domain" ] && break
         valid_domain "$domain" && break
         err "Invalid domain; e.g. panel.example.com"
       done
       if [ "$domain" != "$current" ]; then
         set_env WEBPANEL_HTTPS "0"
         set_env WEBPANEL_COOKIE_SECURE "0"
       fi
       set_env WEBPANEL_DOMAIN "$domain"
       if [ -n "$domain" ] && [ "$(get_env WEBPANEL_HTTPS)" != "1" ]; then
         while true; do
           read_input email "Email for the HTTPS certificate (optional): " || return 1
           [ -z "$email" ] && break
           valid_email "$email" && break
           err "Invalid email; leave it empty or enter a valid one."
         done
       fi
       webpanel_configured || ask_web_password
       apply_webpanel_network "$email"
       health_check_unit tizrobot-web "$(get_env WEBPANEL_PORT)" || true
       say "✅ Web panel domain set.";;
    6) local user=""
       while true; do
         read_input user "New username [$(get_env WEBPANEL_USERNAME)]: " || return 1
         user="${user:-$(get_env WEBPANEL_USERNAME)}"; user="${user:-admin}"
         valid_web_username "$user" && break
         err "Username must be 3 to 32 English letters, digits, or ._- characters."
       done
       set_env WEBPANEL_USERNAME "$user"
       if [ -f "$WEB_SERVICE_FILE" ]; then
         systemctl restart tizrobot-web || true
         health_check_unit tizrobot-web "$(get_env WEBPANEL_PORT)" || true
       fi
       say "✅ Web panel username: $user"; print_webpanel_access;;
    7) do_status;;
    8) local domain="" email=""
       domain="$(get_env WEBPANEL_DOMAIN)"
       if [ -z "$domain" ]; then
         err "No domain is set; connect a subdomain first with option 5."
         return 1
       fi
       if [ "$(get_env WEBPANEL_HTTPS)" = "1" ] && https_site_valid; then
         say "✅ HTTPS is already active: https://$domain"
         return 0
       fi
       webpanel_configured || ask_web_password
       read_input email "Email for the HTTPS certificate (optional): " || return 1
       if [ -n "$email" ] && ! valid_email "$email"; then
         err "Invalid email."; return 1
       fi
       apply_webpanel_network "$email"
       health_check_unit tizrobot-web "$(get_env WEBPANEL_PORT)" || true;;
    *) err "Invalid choice."; return 1;;
  esac
}

# ---------------------------------------------------------------- menu / CLI
menu() {
  while true; do
    cat <<'EOF'

==============================
       TizroBot Manager
==============================
  1) Install
  2) Update
  3) Remove
  4) Restart
  5) Status
  6) Backup
  7) Change token/admin
  8) Logs
  9) Start/Stop
 10) Web panel
 11) Restore backup
  0) Exit
EOF
    local choice=""
    read -r -p "Choose a number: " choice || exit 0
    # Each action runs in a subshell: a failure (or exit) inside one
    # action reports and returns to the menu instead of killing it,
    # while set -e still applies inside the action itself.
    case "$choice" in
      1) (run_action do_install) || err "Operation failed; see the message above.";;
      2) (run_action do_update) || err "Operation failed; see the message above.";;
      3) (run_action do_remove) || err "Operation failed; see the message above.";;
      4) (run_action do_restart) || err "Operation failed; see the message above.";;
      5) (do_status) || err "Operation failed; see the message above.";;
      6) (run_action do_backup) || err "Operation failed; see the message above.";;
      7) (run_action do_change_token_admin) || err "Operation failed; see the message above.";;
      8) (do_logs) || err "Operation failed; see the message above.";;
      9) (run_action do_start_stop) || err "Operation failed; see the message above.";;
      10) (run_action do_webpanel) || err "Operation failed; see the message above.";;
      11) (run_action do_restore) || err "Operation failed; see the message above.";;
      0) say "Goodbye 👋"; exit 0;;
      *) err "Invalid number.";;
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
    say "Usage: tizrobot [menu|install|update|uninstall|restart|status|backup|restore [FILE]|change|logs [LINES|-f]|webpanel|health|start|stop]"
    say "With no command, the management menu opens.";;
  *) err "Invalid command. See --help."; exit 1;;
esac
fi
