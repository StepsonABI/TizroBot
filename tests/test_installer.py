import os
import sqlite3
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# A fake installed layout in a temp dir plus stubbed systemctl/journalctl,
# so lifecycle functions can run without root or a real systemd.
LAYOUT = """
source ./install.sh
APP_DIR="{tmp}/opt/v2shop"
DATA_DIR="{tmp}/var/lib/v2shop"
ENV_DIR="{tmp}/etc/v2shop"
ENV_FILE="$ENV_DIR/v2shop.env"
BACKUP_DIR="{tmp}/var/backups/v2shop"
SERVICE_FILE="{tmp}/systemd/v2shop.service"
WEB_SERVICE_FILE="{tmp}/systemd/v2shop-web.service"
NGINX_AVAILABLE_DIR="{tmp}/nginx/sites-available"
NGINX_ENABLED_DIR="{tmp}/nginx/sites-enabled"
NGINX_CONF_DIR="{tmp}/nginx/conf.d"
CLI_BIN="{tmp}/usr/local/bin/v2shop"
SERVICE_USER="$(id -un)"
ALLOW_TMP_LAYOUT=1
SANDBOX_MODE=on
HEALTH_TIMEOUT=3
HEALTH_SETTLE=0
LOG="{tmp}/calls.log"
need_root() {{ return 0; }}
ensure_service_user() {{ return 0; }}
check_systemd() {{ return 0; }}
install_packages() {{ return 0; }}
journalctl() {{ echo "journalctl $*" >> "$LOG"; echo "fake log line"; }}
systemctl() {{
  echo "systemctl $*" >> "$LOG"
  case "$1" in
    is-active) return 0;;
    is-enabled) echo enabled;;
    show) case "$3" in NRestarts) echo 0;; *) echo 123;; esac;;
    *) return 0;;
  esac
}}
ufw() {{
  echo "ufw $*" >> "$LOG"
  if [ "$1" = "status" ]; then echo "Status: active"; fi
  return 0
}}
firewall-cmd() {{ return 1; }}
mkdir -p "$APP_DIR" "$DATA_DIR" "$ENV_DIR" "$BACKUP_DIR" \\
         "$(dirname "$SERVICE_FILE")" "$NGINX_AVAILABLE_DIR" \\
         "$NGINX_ENABLED_DIR" "$NGINX_CONF_DIR"
"""


def make_app(app_dir: Path, marker="OLD"):
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "bot.py").write_text(f"# {marker}\nVALUE = 1\n", encoding="utf-8")
    (app_dir / "webpanel.py").write_text(f"# {marker}\nVALUE = 1\n", encoding="utf-8")
    (app_dir / "install.sh").write_text("#!/usr/bin/env bash\ntrue\n", encoding="utf-8")
    vendor = app_dir / "vendor" / "segno"
    vendor.mkdir(parents=True, exist_ok=True)
    (vendor / "__init__.py").write_text("", encoding="utf-8")


def make_db(data_dir: Path, value="original"):
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "bot.db")
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES (?)", (value,))
    conn.commit()
    conn.close()


def read_db(data_dir: Path):
    conn = sqlite3.connect(data_dir / "bot.db")
    try:
        return conn.execute("SELECT v FROM t").fetchone()[0]
    finally:
        conn.close()


class InstallerTests(unittest.TestCase):
    def run_bash(self, script, env_extra=None):
        env = dict(os.environ)
        env.update(env_extra or {})
        return subprocess.run(
            ["bash", "-c", script], cwd=ROOT, env=env,
            capture_output=True, text=True, timeout=120)

    # ---------------------------------------------------------- validators
    def test_validators_and_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "v2shop.env"
            env_file.write_text(
                "WEBPANEL_DOMAIN=panel.example.com\nWEBPANEL_PORT=8765\n"
                "WEBPANEL_HOST=127.0.0.1\nWEBPANEL_HTTPS=1\n"
                "WEBPANEL_USERNAME=admin\n", encoding="utf-8")
            result = self.run_bash(
                f'''
                source ./install.sh
                ENV_FILE="{env_file}"
                valid_domain panel.example.com && echo DOMAIN_OK
                valid_domain "bad domain" || echo DOMAIN_BAD_OK
                [ "$(normalize_domain https://Panel.Example.com/path)" = "panel.example.com" ] && echo NORM_OK
                valid_port 8765 && echo PORT_OK
                valid_port 99999 || echo PORT_BAD_OK
                valid_webpanel_port 8765 && echo WPORT_OK
                valid_webpanel_port 80 || echo WPORT_LOW_OK
                valid_web_username admin_1 && echo USER_OK
                valid_web_username "a b" || echo USER_BAD_OK
                valid_token_format "123456789:AAEabcdefghijklmnopqrstuvwxyz0123" && echo TOKEN_OK
                valid_token_format "not-a-token" || echo TOKEN_BAD_OK
                valid_admin 123456789 && echo ADMIN_ID_OK
                valid_admin @some_user && echo ADMIN_USER_OK
                valid_admin "bad admin!" || echo ADMIN_BAD_OK
                valid_email a@b.co && echo EMAIL_OK
                valid_email nope || echo EMAIL_BAD_OK
                safe_dir_guard /opt/v2shop APP && echo SAFE_OK
                safe_dir_guard / APP || echo SAFE_ROOT_OK
                safe_dir_guard /etc APP || echo SAFE_ETC_OK
                safe_dir_guard relative/path APP || echo SAFE_REL_OK
                echo "URL=$(webpanel_url)"
                set_env WEBPANEL_HTTPS 0
                echo "URL2=$(webpanel_url)"
                set_env WEBPANEL_DOMAIN ""
                public_ip() {{ echo 203.0.113.7; }}
                echo "URL3=$(webpanel_url)"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            for marker in ["DOMAIN_OK", "DOMAIN_BAD_OK", "NORM_OK", "PORT_OK",
                           "PORT_BAD_OK", "WPORT_OK", "WPORT_LOW_OK",
                           "USER_OK", "USER_BAD_OK", "TOKEN_OK",
                           "TOKEN_BAD_OK", "ADMIN_ID_OK", "ADMIN_USER_OK",
                           "ADMIN_BAD_OK", "EMAIL_OK", "EMAIL_BAD_OK",
                           "SAFE_OK", "SAFE_ROOT_OK", "SAFE_ETC_OK",
                           "SAFE_REL_OK",
                           "URL=https://panel.example.com",
                           "URL2=http://panel.example.com",
                           "URL3=http://203.0.113.7:8765"]:
                self.assertIn(marker, result.stdout)

    def test_set_env_atomic_perms_and_newline_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                set_env BOT_TOKEN "123:secret"
                set_env SHOP_NAME "My Shop"
                set_env BOT_TOKEN "456:secret2"
                echo "TOKEN=$(get_env BOT_TOKEN)"
                echo "SHOP=$(get_env SHOP_NAME)"
                grep -c '^BOT_TOKEN=' "$ENV_FILE"
                stat -c '%a' "$ENV_FILE"
                stat -c '%a' "$ENV_DIR"
                set_env BAD "$(printf 'a\\nb')" || echo NEWLINE_REJECTED
                ls -a "$ENV_DIR"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("TOKEN=456:secret2", result.stdout)
            self.assertIn("SHOP=My Shop", result.stdout)
            self.assertIn("\n1\n", result.stdout)  # no duplicate keys
            self.assertIn("\n600\n", result.stdout)
            self.assertIn("\n700\n", result.stdout)
            self.assertIn("NEWLINE_REJECTED", result.stdout)
            self.assertNotIn(".v2shop-env-", result.stdout)

    # ---------------------------------------------------------- nginx
    def test_nginx_site_render_and_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                f'''
                source ./install.sh
                NGINX_AVAILABLE_DIR="{tmp}/nginx/sites-available"
                NGINX_ENABLED_DIR="{tmp}/nginx/sites-enabled"
                NGINX_CONF_DIR="{tmp}/nginx/conf.d"
                mkdir -p "$NGINX_AVAILABLE_DIR" "$NGINX_ENABLED_DIR" "$NGINX_CONF_DIR"
                ENV_FILE="{tmp}/v2shop.env"; : > "$ENV_FILE"
                reload_nginx() {{ return 0; }}
                write_nginx_site panel.example.com 8765
                cat "$NGINX_AVAILABLE_DIR/v2shop.conf"
                test -L "$NGINX_ENABLED_DIR/v2shop.conf" && echo LINK_OK
                remove_nginx_site
                test ! -e "$NGINX_AVAILABLE_DIR/v2shop.conf" && echo REMOVED_OK
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("server_name panel.example.com;", result.stdout)
            self.assertIn("proxy_pass http://127.0.0.1:8765;", result.stdout)
            self.assertIn("LINK_OK", result.stdout)
            self.assertIn("REMOVED_OK", result.stdout)

    def test_nginx_conf_d_layout_and_rollback_on_bad_reload(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                f'''
                source ./install.sh
                NGINX_AVAILABLE_DIR="{tmp}/nginx/sites-available"
                NGINX_ENABLED_DIR="{tmp}/nginx/sites-enabled"
                NGINX_CONF_DIR="{tmp}/nginx/conf.d"
                mkdir -p "$NGINX_CONF_DIR"
                ENV_FILE="{tmp}/v2shop.env"; : > "$ENV_FILE"
                echo "nginx_site_path=$(nginx_site_path)"
                reload_nginx() {{ return 0; }}
                write_nginx_site panel.example.com 8765
                grep -q 'server_name panel.example.com' "$NGINX_CONF_DIR/v2shop.conf" && echo CONFD_OK
                # A reload failure must restore the previous site, not
                # leave a broken one enabled.
                reload_nginx() {{ return 1; }}
                write_nginx_site other.example.com 9000 || echo WRITE_FAILED_OK
                grep -q 'server_name panel.example.com' "$NGINX_CONF_DIR/v2shop.conf" && echo ROLLED_BACK_OK
                ls "$NGINX_CONF_DIR"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"nginx_site_path={tmp}/nginx/conf.d/v2shop.conf",
                          result.stdout)
            for marker in ["CONFD_OK", "WRITE_FAILED_OK", "ROLLED_BACK_OK"]:
                self.assertIn(marker, result.stdout)
            self.assertNotIn(".bak.", result.stdout)

    # ---------------------------------------------------------- wizard
    def test_wizard_collects_domain_port_user_password(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "v2shop.env"
            env_file.write_text("", encoding="utf-8")
            result = self.run_bash(
                f"""
                source ./install.sh
                ENV_DIR="{tmp}"
                ENV_FILE="{env_file}"
                APP_DIR="$PWD"
                public_ip() {{ echo 203.0.113.7; }}
                webpanel_wizard <<'EOF'
panel.example.com
9000
boss
secret-pass
secret-pass
admin@example.com
merchant-123
EOF
                echo "DOMAIN=$(get_env WEBPANEL_DOMAIN)"
                echo "PORT=$(get_env WEBPANEL_PORT)"
                echo "USER=$(get_env WEBPANEL_USERNAME)"
                echo "EMAIL=$WEBPANEL_EMAIL_INPUT"
                echo "MERCHANT=$(get_env ZARINPAL_MERCHANT_ID)"
                grep -q '^WEBPANEL_PASSWORD_HASH=pbkdf2_sha256' "$ENV_FILE" && echo HASH_OK
                """)
            self.assertEqual(result.returncode, 0, result.stderr)
            for marker in ["DOMAIN=panel.example.com", "PORT=9000",
                           "USER=boss", "EMAIL=admin@example.com",
                           "MERCHANT=merchant-123", "HASH_OK"]:
                self.assertIn(marker, result.stdout)
            self.assertNotIn("secret-pass", env_file.read_text(encoding="utf-8"))

    def test_wizard_prompts_present(self):
        text = (ROOT / "install.sh").read_text(encoding="utf-8")
        for marker in ["زیردامنه", "پورت وب‌پنل", "نام کاربری ورود",
                       "رمز ورود", "certbot", "لینک وب‌پنل",
                       "تغییر زیردامنه", "تغییر نام کاربری", "زرین‌پال",
                       "مینی‌اپ", "بازیابی بکاپ", "بازگردانی خودکار",
                       "بررسی سلامت", "تلاش دوباره برای HTTPS"]:
            self.assertIn(marker, text)

    # ---------------------------------------------------------- firewall
    def test_firewall_open_and_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                open_firewall 80 443
                close_firewall 8765
                cat "$LOG"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ufw allow 80/tcp", result.stdout)
            self.assertIn("ufw allow 443/tcp", result.stdout)
            self.assertIn("ufw delete allow 8765/tcp", result.stdout)

    # ---------------------------------------------------------- backup/restore
    def test_backup_and_restore_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "opt/v2shop"
            data = Path(tmp) / "var/lib/v2shop"
            env_dir = Path(tmp) / "etc/v2shop"
            make_app(app)
            make_db(data, "original")
            env_dir.mkdir(parents=True)
            (env_dir / "v2shop.env").write_text(
                "BOT_TOKEN=123:secret\nSHOP_NAME=Original\n", encoding="utf-8")
            (Path(tmp) / "systemd").mkdir(parents=True)
            (Path(tmp) / "systemd/v2shop.service").write_text("x", encoding="utf-8")
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                do_backup nosend
                echo "BACKUP=$LAST_BACKUP_FILE"
                test -f "$LAST_BACKUP_FILE.sha256" && echo CHECKSUM_OK
                stat -c '%a' "$LAST_BACKUP_FILE"
                stat -c '%a' "$BACKUP_DIR"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("CHECKSUM_OK", result.stdout)
            self.assertIn("\n600\n", result.stdout)
            self.assertIn("\n700\n", result.stdout)
            backup = next(Path(tmp).glob("var/backups/v2shop/*.tar.gz"))
            # Mutate live state, then restore over it.
            conn = sqlite3.connect(data / "bot.db")
            conn.execute("UPDATE t SET v='changed'")
            conn.commit()
            conn.close()
            (env_dir / "v2shop.env").write_text(
                "BOT_TOKEN=999:other\nSHOP_NAME=Changed\n", encoding="utf-8")
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + f'''
                do_restore "{backup}" <<'EOF'
y
EOF
                echo "RESTORED_RC=$?"
                stat -c '%a' "$DATA_DIR"
                stat -c '%a' "$ENV_FILE"
                ls "$BACKUP_DIR"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("RESTORED_RC=0", result.stdout)
            self.assertEqual(read_db(data), "original")
            self.assertIn("SHOP_NAME=Original",
                          (env_dir / "v2shop.env").read_text(encoding="utf-8"))
            self.assertIn("\n700\n", result.stdout)
            self.assertIn("\n600\n", result.stdout)
            # A pre-restore backup of the changed state was kept.
            backups = list(Path(tmp).glob("var/backups/v2shop/*.tar.gz"))
            self.assertGreaterEqual(len(backups), 2)

    def test_restore_rejects_traversal_and_bad_checksum(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "var/lib/v2shop"
            make_db(data, "keepme")
            evil = Path(tmp) / "evil.tar.gz"
            payload = Path(tmp) / "payload.txt"
            payload.write_text("pwned", encoding="utf-8")
            with tarfile.open(evil, "w:gz") as tf:
                tf.add(payload, arcname="../evil.txt")
                tf.add(data / "bot.db", arcname="var/lib/v2shop/bot.db")
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + f'''
                set +e
                do_restore "{evil}" <<'EOF'
y
EOF
                echo "RC=$?"
                ''')
            self.assertIn("RC=1", result.stdout)
            self.assertFalse((Path(tmp) / "evil.txt").exists())
            self.assertEqual(read_db(data), "keepme")

            good = Path(tmp) / "good.tar.gz"
            with tarfile.open(good, "w:gz") as tf:
                tf.add(data / "bot.db", arcname="var/lib/v2shop/bot.db")
            Path(str(good) + ".sha256").write_text(
                "0" * 64 + "  good.tar.gz\n", encoding="utf-8")
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + f'''
                set +e
                do_restore "{good}" <<'EOF'
y
EOF
                echo "RC=$?"
                ''')
            self.assertIn("RC=1", result.stdout)
            self.assertEqual(read_db(data), "keepme")

    # ---------------------------------------------------------- update
    def _update_layout(self, tmp, broken_health=False):
        app = Path(tmp) / "opt/v2shop"
        data = Path(tmp) / "var/lib/v2shop"
        env_dir = Path(tmp) / "etc/v2shop"
        src = Path(tmp) / "src"
        make_app(app, "OLD")
        make_app(src, "BROKEN_HEALTH" if broken_health else "NEW")
        make_db(data)
        env_dir.mkdir(parents=True, exist_ok=True)
        (env_dir / "v2shop.env").write_text("BOT_TOKEN=123:secret\n",
                                            encoding="utf-8")
        (Path(tmp) / "systemd").mkdir(parents=True, exist_ok=True)
        (Path(tmp) / "systemd/v2shop.service").write_text("x", encoding="utf-8")
        return app, src

    def test_update_success_keeps_data_and_backs_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, src = self._update_layout(tmp)
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + f'''
                SCRIPT_DIR="{src}"
                do_update
                echo "RC=$?"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("RC=0", result.stdout)
            self.assertIn("NEW", (app / "bot.py").read_text(encoding="utf-8"))
            self.assertEqual(read_db(Path(tmp) / "var/lib/v2shop"), "original")
            self.assertTrue(list(Path(tmp).glob("var/backups/v2shop/*.tar.gz")))

    def test_update_rolls_back_when_new_code_unhealthy(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, src = self._update_layout(tmp, broken_health=True)
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + f'''
                SCRIPT_DIR="{src}"
                systemctl() {{
                  echo "systemctl $*" >> "$LOG"
                  case "$1" in
                    is-active)
                      grep -q BROKEN_HEALTH "$APP_DIR/bot.py" && return 3
                      return 0;;
                    is-enabled) echo enabled;;
                    show) case "$3" in NRestarts) echo 0;; *) echo 123;; esac;;
                    *) return 0;;
                  esac
                }}
                set +e
                do_update
                echo "RC=$?"
                ''')
            self.assertIn("RC=1", result.stdout)
            # Previous code is back and the vendor tree survived.
            self.assertIn("OLD", (app / "bot.py").read_text(encoding="utf-8"))
            self.assertTrue((app / "vendor/segno/__init__.py").exists())

    def test_update_rejects_broken_source_before_touching_live(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, src = self._update_layout(tmp)
            (src / "bot.py").write_text("def broken(:\n", encoding="utf-8")
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + f'''
                SCRIPT_DIR="{src}"
                set +e
                do_update
                echo "RC=$?"
                ''')
            self.assertIn("RC=1", result.stdout)
            self.assertIn("OLD", (app / "bot.py").read_text(encoding="utf-8"))

    def test_copy_app_same_directory_is_noop(self):
        # Regression: updating from a git checkout in APP_DIR used to
        # cp files onto themselves and rm -rf the live vendor tree.
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "opt/v2shop"
            make_app(app)
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                copy_app "$APP_DIR"
                test -f "$APP_DIR/vendor/segno/__init__.py" && echo VENDOR_OK
                test -f "$APP_DIR/bot.py" && echo BOT_OK
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("VENDOR_OK", result.stdout)
            self.assertIn("BOT_OK", result.stdout)

    # ---------------------------------------------------------- lifecycle
    def test_start_stop_restart_cover_both_services(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                : > "$SERVICE_FILE"; : > "$WEB_SERVICE_FILE"
                : > "$APP_DIR/bot.py"
                printf 'WEBPANEL_PORT=8765\\n' > "$ENV_FILE"
                curl() { printf '200'; }
                do_start
                do_restart
                do_stop
                cat "$LOG"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            for marker in ["systemctl start v2shop",
                           "systemctl start v2shop-web",
                           "systemctl restart v2shop",
                           "systemctl restart v2shop-web",
                           "systemctl stop v2shop v2shop-web"]:
                self.assertIn(marker, result.stdout)

    def test_health_check_detects_dead_service(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                : > "$SERVICE_FILE"
                systemctl() {
                  case "$1" in
                    is-active) return 3;;
                    show) echo 0;;
                    *) return 0;;
                  esac
                }
                set +e
                health_check_all
                echo "RC=$?"
                ''')
            self.assertIn("RC=1", result.stdout)
            self.assertIn("fake log line", result.stdout)

    def test_remove_partial_install_keeps_data_and_closes_port(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "opt/v2shop"
            data = Path(tmp) / "var/lib/v2shop"
            make_app(app)
            make_db(data)
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                printf 'WEBPANEL_PORT=9001\\n' > "$ENV_FILE"
                # No service file: a broken/partial install must still
                # be removable.
                do_remove <<'EOF'
y
n
EOF
                echo "RC=$?"
                test ! -e "$APP_DIR" && echo APP_GONE
                test -f "$DATA_DIR/bot.db" && echo DATA_KEPT
                cat "$LOG"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("APP_GONE", result.stdout)
            self.assertIn("DATA_KEPT", result.stdout)
            self.assertIn("ufw delete allow 9001/tcp", result.stdout)

    def test_cli_command_install_and_remove(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "opt/v2shop"
            make_app(app)
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                install_cli_command
                test -x "$CLI_BIN" && echo CLI_EXEC_OK
                grep -qF "$APP_DIR/install.sh" "$CLI_BIN" && echo CLI_TARGET_OK
                stat -c '%a' "$CLI_BIN"
                # Idempotent: installing again replaces our own wrapper.
                install_cli_command && echo CLI_AGAIN_OK
                remove_cli_command
                test ! -e "$CLI_BIN" && echo CLI_REMOVED_OK
                # A foreign program with the same name is never touched.
                mkdir -p "$(dirname "$CLI_BIN")"
                printf '#!/bin/sh\\necho foreign\\n' > "$CLI_BIN"
                chmod 755 "$CLI_BIN"
                install_cli_command || echo CLI_FOREIGN_REFUSED
                grep -q foreign "$CLI_BIN" && echo CLI_FOREIGN_KEPT
                remove_cli_command
                test -e "$CLI_BIN" && echo CLI_FOREIGN_STILL_KEPT
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            for marker in ["CLI_EXEC_OK", "CLI_TARGET_OK", "\n755\n",
                           "CLI_AGAIN_OK", "CLI_REMOVED_OK",
                           "CLI_FOREIGN_REFUSED", "CLI_FOREIGN_KEPT",
                           "CLI_FOREIGN_STILL_KEPT"]:
                self.assertIn(marker, result.stdout)

    def test_update_installs_cli_and_remove_deletes_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            app, src = self._update_layout(tmp)
            cli = Path(tmp) / "usr/local/bin/v2shop"
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + f'''
                SCRIPT_DIR="{src}"
                do_update
                test -x "$CLI_BIN" && echo CLI_AFTER_UPDATE
                do_remove <<'EOF'
y
n
EOF
                test ! -e "$CLI_BIN" && echo CLI_AFTER_REMOVE_GONE
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("CLI_AFTER_UPDATE", result.stdout)
            self.assertIn("CLI_AFTER_REMOVE_GONE", result.stdout)
            self.assertFalse(cli.exists())

    def test_cli_subcommands_documented(self):
        text = (ROOT / "install.sh").read_text(encoding="utf-8")
        for marker in ["/usr/local/bin/v2shop", "install_cli_command",
                       "remove_cli_command", "Usage: v2shop",
                       "update|uninstall|restart|status|backup",
                       "logs [LINES|-f]|webpanel"]:
            self.assertIn(marker, text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for marker in ["v2shop update", "v2shop webpanel",
                       "v2shop uninstall", "/usr/local/bin/v2shop"]:
            self.assertIn(marker, readme)

    def test_change_token_admin_invalid_choice_changes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                printf 'BOT_TOKEN=123:secret\\n' > "$ENV_FILE"
                set +e
                do_change_token_admin <<'EOF'
9
EOF
                echo "RC=$?"
                grep -c restart "$LOG" || echo NO_RESTART
                ''')
            self.assertIn("RC=1", result.stdout)
            self.assertIn("NO_RESTART", result.stdout)

    def test_change_admin_validates_and_restarts(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "opt/v2shop"
            make_app(app)
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                : > "$SERVICE_FILE"; : > "$WEB_SERVICE_FILE"
                printf 'BOT_TOKEN=123:secret\\nADMIN_USERNAME=old_admin\\nWEBPANEL_PORT=8765\\n' > "$ENV_FILE"
                curl() { printf '200'; }
                do_change_token_admin <<'EOF'
2
bad admin!
123456789
EOF
                echo "ADMIN_ID=$(get_env ADMIN_ID)"
                echo "ADMIN_USERNAME=$(get_env ADMIN_USERNAME)"
                cat "$LOG"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("ADMIN_ID=123456789", result.stdout)
            self.assertIn("ADMIN_USERNAME=\n", result.stdout)
            self.assertIn("systemctl restart v2shop", result.stdout)
            # Web panel imports bot.py: it must restart on token/admin
            # change too, or it keeps sending with the old token.
            self.assertIn("systemctl restart v2shop-web", result.stdout)

    def test_logs_argument_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                : > "$SERVICE_FILE"
                do_logs 25
                set +e
                do_logs abc
                echo "RC=$?"
                cat "$LOG"
                ''')
            self.assertIn("journalctl -u v2shop -n 25", result.stdout)
            self.assertIn("RC=1", result.stdout)

    def test_fix_permissions_hardens_data_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "var/lib/v2shop"
            make_db(data)
            os.chmod(data, 0o755)
            os.chmod(data / "bot.db", 0o644)
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                printf 'BOT_TOKEN=123:secret\\n' > "$ENV_FILE"
                chmod 644 "$ENV_FILE"
                make_app() { :; }
                mkdir -p "$APP_DIR/vendor/segno"
                : > "$APP_DIR/bot.py"; : > "$APP_DIR/install.sh"
                fix_permissions
                stat -c '%a' "$DATA_DIR"
                stat -c '%a' "$DATA_DIR/bot.db"
                stat -c '%a' "$ENV_DIR"
                stat -c '%a' "$ENV_FILE"
                stat -c '%a' "$BACKUP_DIR"
                stat -c '%a' "$APP_DIR/install.sh"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            modes = [ln for ln in result.stdout.splitlines()
                     if ln.strip() in ("600", "700", "755")]
            self.assertEqual(modes, ["700", "600", "700", "600", "700", "755"])

    # ---------------------------------------------------------- audit fixes
    def test_status_inactive_not_duplicated(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                : > "$SERVICE_FILE"
                systemctl() {
                  case "$1" in
                    is-active) echo inactive; return 3;;
                    is-enabled) echo disabled; return 1;;
                    show) echo 0;;
                    *) return 0;;
                  esac
                }
                do_status
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("v2shop: inactive (enabled: disabled, PID: 0)",
                          result.stdout)
            self.assertNotIn("unknown", result.stdout)

    def test_prompt_eof_aborts_instead_of_looping(self):
        result = self.run_bash(
            '''
            source ./install.sh
            set +e
            ask_token </dev/null
            echo "TOKEN_RC=$?"
            ask_admin </dev/null
            echo "ADMIN_RC=$?"
            ask_web_password </dev/null
            echo "PW_RC=$?"
            ''')
        self.assertIn("TOKEN_RC=1", result.stdout)
        self.assertIn("ADMIN_RC=1", result.stdout)
        self.assertIn("PW_RC=1", result.stdout)

    def test_set_env_quotes_shop_name_with_spaces(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                set_env SHOP_NAME 'My "Cool" Shop #1'
                echo "SHOP=$(get_env SHOP_NAME)"
                grep '^SHOP_NAME=' "$ENV_FILE"
                set_env BOT_TOKEN "123:secret"
                grep '^BOT_TOKEN=' "$ENV_FILE"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('SHOP=My "Cool" Shop #1', result.stdout)
            self.assertIn('SHOP_NAME="My \\"Cool\\" Shop #1"', result.stdout)
            self.assertIn("BOT_TOKEN=123:secret", result.stdout)

    def test_validate_layout_rejects_tmp_nested_and_spaces(self):
        result = self.run_bash(
            '''
            source ./install.sh
            ALLOW_TMP_LAYOUT=0
            APP_DIR=/tmp/v2shop DATA_DIR=/var/lib/v2shop
            ENV_DIR=/etc/v2shop ENV_FILE=/etc/v2shop/v2shop.env
            BACKUP_DIR=/var/backups/v2shop
            validate_layout || echo TMP_REJECTED
            APP_DIR=/opt/v2shop DATA_DIR=/opt/v2shop/data
            validate_layout || echo NESTED_REJECTED
            DATA_DIR=/var/lib/v2shop APP_DIR="/opt/my shop"
            validate_layout || echo SPACE_REJECTED
            APP_DIR=/opt/v2shop
            validate_layout && echo DEFAULT_OK
            ''')
        self.assertEqual(result.returncode, 0, result.stderr)
        for marker in ["TMP_REJECTED", "NESTED_REJECTED",
                       "SPACE_REJECTED", "DEFAULT_OK"]:
            self.assertIn(marker, result.stdout)

    def test_ensure_service_user_group_and_root_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                f'''
                source ./install.sh
                DATA_DIR="{tmp}/data"
                SERVICE_USER=v2shop
                id() {{ return 0; }}
                getent() {{ return 2; }}
                groupadd() {{ echo "groupadd $*"; }}
                ensure_service_user && echo ENSURE_OK
                SERVICE_USER=root
                ensure_service_user || echo ROOT_REFUSED
                ''')
            self.assertIn("groupadd --system v2shop", result.stdout)
            self.assertIn("ENSURE_OK", result.stdout)
            self.assertIn("ROOT_REFUSED", result.stdout)

    def test_cleanup_fetch_tmp_marker_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / "tmp.abc" / "V2Shop"
            clone.mkdir(parents=True)
            (clone.parent / ".v2shop-fetch").write_text("", encoding="utf-8")
            mine = Path(tmp) / "home" / "V2Shop"
            mine.mkdir(parents=True)
            result = self.run_bash(
                f'''
                source ./install.sh
                cleanup_fetch_tmp "{clone}"
                cleanup_fetch_tmp "{mine}"
                echo DONE
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(clone.parent.exists())
            self.assertTrue(mine.exists())

    def test_backup_archive_rejects_setuid(self):
        with tempfile.TemporaryDirectory() as tmp:
            evil = Path(tmp) / "evil.tar.gz"
            with tarfile.open(evil, "w:gz") as tf:
                info = tarfile.TarInfo("var/lib/v2shop/bot.db")
                data = b"x"
                info.size = len(data)
                info.mode = 0o4755
                import io
                tf.addfile(info, io.BytesIO(data))
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + f'''
                set +e
                validate_backup_archive "{evil}"
                echo "RC=$?"
                ''')
            self.assertIn("RC=1", result.stdout)

    def test_apply_webpanel_downgrades_stale_https_and_restarts_bot(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / "opt/v2shop"
            make_app(app)
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                : > "$SERVICE_FILE"
                printf 'WEBPANEL_PASSWORD_HASH=pbkdf2_sha256$1$a$b\\nWEBPANEL_DOMAIN=panel.example.com\\nWEBPANEL_PORT=8765\\nWEBPANEL_HTTPS=1\\nWEBPANEL_COOKIE_SECURE=1\\nPUBLIC_BASE_URL=https://panel.example.com\\n' > "$ENV_FILE"
                install_nginx_certbot() { return 0; }
                write_nginx_site() { echo "WRITE_SITE_HTTPS=$(get_env WEBPANEL_HTTPS)"; return 0; }
                apply_webpanel_network "" no-https
                echo "HTTPS=$(get_env WEBPANEL_HTTPS)"
                echo "COOKIE=$(get_env WEBPANEL_COOKIE_SECURE)"
                echo "BASE=[$(get_env PUBLIC_BASE_URL)]"
                cat "$LOG"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("WRITE_SITE_HTTPS=0", result.stdout)
            self.assertIn("HTTPS=0", result.stdout)
            self.assertIn("COOKIE=0", result.stdout)
            self.assertIn("BASE=[]", result.stdout)
            # Bot restarted so Mini App/Zarinpal env is re-read.
            self.assertIn("systemctl restart v2shop", result.stdout)
            self.assertIn("systemctl restart v2shop-web", result.stdout)

    def test_https_site_valid_and_certbot_plugin(self):
        with tempfile.TemporaryDirectory() as tmp:
            cert = Path(tmp) / "fullchain.pem"
            cert.write_text("x", encoding="utf-8")
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + f'''
                printf 'server {{ listen 443 ssl; ssl_certificate {cert}; }}\\n' \\
                  > "$NGINX_AVAILABLE_DIR/v2shop.conf"
                https_site_valid && echo HTTPS_VALID
                rm "{cert}"
                https_site_valid || echo HTTPS_INVALID_OK
                certbot() {{ echo "* nginx"; echo "Description: nginx plugin"; }}
                certbot_nginx_plugin_present && echo PLUGIN_OK
                certbot() {{ echo "* standalone"; }}
                certbot_nginx_plugin_present || echo PLUGIN_MISSING_OK
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            for marker in ["HTTPS_VALID", "HTTPS_INVALID_OK",
                           "PLUGIN_OK", "PLUGIN_MISSING_OK"]:
                self.assertIn(marker, result.stdout)

    def test_manager_lock_blocks_second_holder(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                f'''
                source ./install.sh
                LOCK_FILE="{tmp}/manager.lock"
                acquire_lock && echo LOCK1_OK
                ( V2SHOP_LOCK_HELD=""; acquire_lock ) || echo LOCK2_BLOCKED
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("LOCK1_OK", result.stdout)
            self.assertIn("LOCK2_BLOCKED", result.stdout)

    def test_generated_units_unbuffered_and_atomic(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                write_service
                write_web_service
                cat "$SERVICE_FILE" "$WEB_SERVICE_FILE"
                ls "$(dirname "$SERVICE_FILE")"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count("PYTHONUNBUFFERED=1"), 2)
            self.assertEqual(result.stdout.count("LANG=C.UTF-8"), 2)
            self.assertNotIn(".new.", result.stdout)
            for name in ("v2shop.service", "v2shop-web.service"):
                text = (ROOT / name).read_text(encoding="utf-8")
                self.assertIn("PYTHONUNBUFFERED=1", text)
            self.assertIn("ProtectSystem=strict", result.stdout)

    def test_units_without_mount_sandbox_when_unsupported(self):
        # Containerised VPS (locked mounts) fail 226/NAMESPACE with
        # the mount sandbox; units must then omit it but keep the
        # non-mount hardening.
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                SANDBOX_MODE=off
                write_service
                write_web_service
                cat "$SERVICE_FILE" "$WEB_SERVICE_FILE"
                ''')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("ProtectSystem=strict", result.stdout)
            self.assertNotIn("PrivateTmp=true", result.stdout)
            self.assertNotIn("ReadWritePaths=", result.stdout)
            self.assertEqual(result.stdout.count("NoNewPrivileges=true"), 2)
            self.assertEqual(result.stdout.count("CapabilityBoundingSet="), 2)

    def test_restart_requires_installed(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = self.run_bash(
                LAYOUT.format(tmp=tmp) + '''
                set +e
                do_restart
                echo "RC=$?"
                cat "$LOG" 2>/dev/null || echo NO_CALLS
                ''')
            self.assertIn("RC=1", result.stdout)
            self.assertNotIn("systemctl restart", result.stdout)

    def test_audit_fix_markers(self):
        text = (ROOT / "install.sh").read_text(encoding="utf-8")
        for marker in ["safe.directory=$APP_DIR", "GIT_TERMINAL_PROMPT=0",
                       "StrictHostKeyChecking=accept-new",
                       "reset --hard", "cleanup_fetch_tmp",
                       "https_site_valid", "certbot_nginx_plugin_present",
                       "acquire_lock", "read_secret", "ALLOW_TMP_LAYOUT",
                       "ca-certificates.crt", "import PIL, sqlite3, ssl",
                       "LC_ALL=C ufw status",
                       "set_env BOT_DB \"$DATA_DIR/bot.db\""]:
            self.assertIn(marker, text)

    def test_ubuntu_optimization_markers(self):
        text = (ROOT / "install.sh").read_text(encoding="utf-8")
        for marker in ["ubuntu:20.04|ubuntu:22.04|ubuntu:24.04",
                       "DPkg::Lock::Timeout", "NEEDRESTART_MODE=a",
                       "fonts-dejavu-core", "base_packages_present",
                       "systemctl enable --now nginx",
                       "version_info >= (3, 8)"]:
            self.assertIn(marker, text)
        bot = (ROOT / "bot.py").read_text(encoding="utf-8")
        self.assertIn("_center_text", bot)  # old-Pillow QR fallback
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("20.04", readme)

    def test_readme_documents_restore_health_rollback(self):
        text = (ROOT / "README.md").read_text(encoding="utf-8")
        for marker in ["بازیابی", "restore", "health",
                       "بازگردانی خودکار", "فایروال", "۱۰۲۴"]:
            self.assertIn(marker, text)


if __name__ == "__main__":
    unittest.main()
