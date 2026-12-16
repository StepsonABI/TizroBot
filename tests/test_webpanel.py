import http.client
import os
import sys
import tempfile
import threading
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("ADMIN_ID", "1")
import bot  # noqa: E402
import webpanel  # noqa: E402


class WebPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        bot.DB_PATH = Path(cls.tmp) / "test.db"
        conn = bot.db()
        bot.get_plans(conn)
        conn.execute(
            "INSERT INTO users(telegram_id,username,first_name,balance,created_at) "
            "VALUES(42,'ali','Ali',1000,?)", (1700000000,))
        conn.execute(
            "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,created_at,updated_at) "
            "VALUES(42,'wallet',50000,'pending_approval','wallet_charge',?,?)",
            (1700000000, 1700000000))
        conn.commit()
        conn.close()
        webpanel.PASSWORD_HASH = webpanel.hash_password("secret-pass", iterations=1000)
        webpanel.USERNAME = "admin"
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), webpanel.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        # Never hit Telegram in tests.
        bot.send = lambda *a, **k: True

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def request(self, method, path, body=None, cookie=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path,
                     urllib.parse.urlencode(body or {}), headers)
        resp = conn.getresponse()
        data = resp.read().decode()
        conn.close()
        return resp.status, dict(resp.getheaders()), data

    def login(self):
        status, headers, _ = self.request(
            "POST", "/login", {"username": "admin", "password": "secret-pass"})
        self.assertEqual(status, 303)
        return headers["Set-Cookie"].split(";")[0]

    def csrf(self, cookie):
        _, _, body = self.request("GET", "/settings", cookie=cookie)
        marker = 'name="csrf" value="'
        return body.split(marker)[1].split('"')[0]

    def test_password_hash(self):
        stored = webpanel.hash_password("abc12345", iterations=1000)
        self.assertTrue(webpanel.verify_password("abc12345", stored))
        self.assertFalse(webpanel.verify_password("wrong", stored))
        self.assertNotIn("abc12345", stored)

    def test_login_required_and_wrong_password(self):
        status, headers, _ = self.request("GET", "/")
        self.assertEqual((status, headers["Location"]), (303, "/login"))
        status, headers, _ = self.request(
            "POST", "/login", {"username": "admin", "password": "nope"})
        self.assertIn("err=1", headers["Location"])
        # Right password but wrong username is also rejected.
        status, headers, _ = self.request(
            "POST", "/login", {"username": "root", "password": "secret-pass"})
        self.assertIn("err=1", headers["Location"])
        # Login page asks for both fields.
        status, _, body = self.request("GET", "/login")
        self.assertIn('name="username"', body)
        self.assertIn('name="password"', body)

    def test_pages_and_csrf(self):
        cookie = self.login()
        for path in ["/", "/customers", "/customer?id=42", "/orders", "/plans",
                     "/panels", "/codes", "/tickets", "/broadcast", "/settings",
                     "/system"]:
            status, _, body = self.request("GET", path, cookie=cookie)
            self.assertEqual(status, 200, path)
            self.assertIn("V2Shop", body)
        # POST without CSRF is rejected.
        status, _, _ = self.request(
            "POST", "/customer/balance", {"id": "42", "amount": "5"}, cookie)
        self.assertEqual(status, 403)

    def test_actions(self):
        cookie = self.login()
        csrf = self.csrf(cookie)
        # Balance + approve wallet charge + plan + code + settings.
        self.request("POST", "/customer/balance",
                     {"csrf": csrf, "id": "42", "amount": "2000"}, cookie)
        self.request("POST", "/order/approve", {"csrf": csrf, "id": "1"}, cookie)
        self.request("POST", "/plan/save",
                     {"csrf": csrf, "id": "px", "title": "تست", "gb": "10",
                      "days": "30", "price": "50000", "category": "عمومی",
                      "panel_id": "0"}, cookie)
        self.request("POST", "/code/add",
                     {"csrf": csrf, "kind": "discount", "code": "OFF10",
                      "value": "10", "max_uses": "5"}, cookie)
        self.request("POST", "/settings/save",
                     {"csrf": csrf, "shop_name": "MyShop", "_toggles": "1"},
                     cookie)
        conn = bot.db()
        try:
            self.assertEqual(conn.execute(
                "SELECT balance FROM users WHERE telegram_id=42").fetchone()[0],
                1000 + 2000 + 50000)
            self.assertEqual(conn.execute(
                "SELECT status FROM orders WHERE id=1").fetchone()[0], "delivered")
            self.assertIn("px", bot.get_plans(conn))
            self.assertEqual(conn.execute(
                "SELECT percent FROM discounts WHERE code='OFF10'").fetchone()[0], 10)
            self.assertEqual(bot.get_setting(conn, "shop_name"), "MyShop")
            self.assertNotIn("demo_mode", bot.SETTING_DEFAULTS)
        finally:
            conn.close()


    # ------------------------------------------------ public mini app
    def _set(self, **settings):
        conn = bot.db()
        try:
            for key, value in settings.items():
                bot.set_setting(conn, key, value)
        finally:
            conn.close()

    def test_app_public_and_plans_api(self):
        import json
        self._set(miniapp_enabled="1", shop_name="TestShop",
                  bot_username="testshop_bot")
        conn = bot.db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO plans(id,title,gb,days,price,category) "
                "VALUES('pub1','پلن عمومی',30,30,99000,'عمومی')")
            conn.execute(
                "INSERT OR REPLACE INTO plans(id,title,gb,days,price,category) "
                "VALUES('hidden1','سفارشی',10,30,1000,'دلخواه')")
            conn.execute(
                "INSERT OR REPLACE INTO plans(id,title,gb,days,price,category) "
                "VALUES('hidden2','اضافه',10,30,1000,'حجم اضافه')")
            conn.commit()
        finally:
            conn.close()
        # Public: no cookie needed.
        status, _, body = self.request("GET", "/app")
        self.assertEqual(status, 200)
        self.assertIn("https://telegram.org/js/telegram-web-app.js", body)
        self.assertIn("/app/api/plans", body)
        self.assertIn("sendData", body)
        self.assertIn("buy_", body)
        for payload in ('data-payload="trial"', 'data-payload="wallet"',
                        'data-payload="support"', 'data-payload="my"'):
            self.assertIn(payload, body)
        status, headers, body = self.request("GET", "/app/api/plans")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers["Content-Type"])
        data = json.loads(body)
        self.assertEqual(data["shop_name"], "TestShop")
        self.assertEqual(data["bot_username"], "testshop_bot")
        self.assertNotIn("demo", data)
        ids = [p["id"] for p in data["plans"]]
        self.assertIn("pub1", ids)
        self.assertNotIn("hidden1", ids)
        self.assertNotIn("hidden2", ids)
        pub = [p for p in data["plans"] if p["id"] == "pub1"][0]
        self.assertEqual((pub["gb"], pub["days"], pub["price"]), (30, 30, 99000))

    def test_app_disabled(self):
        self._set(miniapp_enabled="0")
        try:
            status, _, body = self.request("GET", "/app")
            self.assertEqual(status, 404)
            self.assertIn("غیرفعال", body)
            status, _, _ = self.request("GET", "/app/api/plans")
            self.assertEqual(status, 404)
        finally:
            self._set(miniapp_enabled="1")

    # ------------------------------------------------ zarinpal callback
    def _make_order(self, authority, amount=70000, status="awaiting_receipt"):
        conn = bot.db()
        try:
            webpanel.ensure_payment_columns(conn)
            conn.execute(
                "INSERT OR IGNORE INTO users(telegram_id,username,first_name,"
                "balance,created_at) VALUES(1001,'buyer','Buyer',0,1700000000)")
            conn.execute("UPDATE users SET balance=0 WHERE telegram_id=1001")
            cur = conn.execute(
                "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
                "payment_authority,created_at,updated_at) "
                "VALUES(1001,'wallet',?,?,'wallet_charge',?,1700000000,1700000000)",
                (amount, status, authority))
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def _order_row(self, order_id):
        conn = bot.db()
        try:
            row = conn.execute("SELECT * FROM orders WHERE id=?",
                               (order_id,)).fetchone()
            balance = conn.execute(
                "SELECT balance FROM users WHERE telegram_id=1001").fetchone()[0]
            return row, balance
        finally:
            conn.close()

    def test_zarinpal_callback_nok_no_deliver(self):
        order_id = self._make_order("AUTH-NOK-1")
        calls = []
        original = webpanel.zarinpal_verify
        webpanel.zarinpal_verify = lambda *a: calls.append(a) or {"data": {"code": 100}}
        try:
            status, _, body = self.request(
                "GET", "/zarinpal/callback?Authority=AUTH-NOK-1&Status=NOK")
        finally:
            webpanel.zarinpal_verify = original
        self.assertEqual(status, 200)
        self.assertIn("پرداخت انجام نشد", body)
        self.assertEqual(calls, [])  # never verified
        row, balance = self._order_row(order_id)
        self.assertEqual(row["status"], "awaiting_receipt")
        self.assertEqual(balance, 0)

    def test_zarinpal_callback_ok_delivers_and_idempotent(self):
        self._set(zarinpal_merchant_id="merchant-123", zarinpal_enabled="1",
                  bot_username="testshop_bot")
        order_id = self._make_order("AUTH-OK-1", amount=70000)
        calls = []

        def fake_verify(merchant_id, amount, authority):
            calls.append((merchant_id, amount, authority))
            return {"data": {"code": 100, "ref_id": 123456}}

        original = webpanel.zarinpal_verify
        webpanel.zarinpal_verify = fake_verify
        try:
            # A bogus amount in the query must be ignored.
            status, _, body = self.request(
                "GET", "/zarinpal/callback?Authority=AUTH-OK-1&Status=OK&amount=1")
            self.assertEqual(status, 200)
            self.assertIn("پرداخت موفق", body)
            self.assertIn("123456", body)
            self.assertEqual(calls, [("merchant-123", 70000, "AUTH-OK-1")])
            row, balance = self._order_row(order_id)
            self.assertEqual(row["status"], "delivered")
            self.assertEqual(row["payment_ref"], "123456")
            self.assertEqual(balance, 70000)
            # Replay: success again, but no re-verify and no double credit.
            status, _, body = self.request(
                "GET", "/zarinpal/callback?Authority=AUTH-OK-1&Status=OK")
            self.assertEqual(status, 200)
            self.assertIn("پرداخت موفق", body)
            self.assertEqual(len(calls), 1)
            row, balance = self._order_row(order_id)
            self.assertEqual(balance, 70000)
        finally:
            webpanel.zarinpal_verify = original

    def test_zarinpal_callback_unknown_authority(self):
        status, _, body = self.request(
            "GET", "/zarinpal/callback?Authority=NOPE-404&Status=OK")
        self.assertEqual(status, 404)
        self.assertIn("پیدا نشد", body)

    def test_settings_new_fields(self):
        cookie = self.login()
        _, _, body = self.request("GET", "/settings", cookie=cookie)
        for name in ("zarinpal_merchant_id", "zarinpal_enabled",
                     "public_base_url", "miniapp_enabled",
                     "renewal_reminders_enabled", "default_language"):
            self.assertIn(f'name="{name}"', body)
        csrf = self.csrf(cookie)
        self.request("POST", "/settings/save",
                     {"csrf": csrf,
                      "zarinpal_merchant_id": "12345678-1234-1234-1234-123456789abc",
                      "zarinpal_enabled": "1",
                      "public_base_url": "https://shop.example.com/",
                      "miniapp_enabled": "1",
                      "renewal_reminders_enabled": "1",
                      "default_language": "en"}, cookie)
        conn = bot.db()
        try:
            self.assertEqual(bot.get_setting(conn, "zarinpal_merchant_id"),
                             "12345678-1234-1234-1234-123456789abc")
            self.assertEqual(bot.get_setting(conn, "zarinpal_enabled"), "1")
            self.assertEqual(bot.get_setting(conn, "public_base_url"),
                             "https://shop.example.com")
            self.assertEqual(bot.get_setting(conn, "miniapp_enabled"), "1")
            self.assertEqual(bot.get_setting(conn, "renewal_reminders_enabled"), "1")
            self.assertEqual(bot.get_setting(conn, "default_language"), "en")
        finally:
            conn.close()
            self._set(default_language="fa")

    # ------------------------------------------------ advanced webpanel
    def request_raw(self, method, path, body=b"", cookie=None,
                    content_type="application/x-www-form-urlencoded",
                    extra_headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {"Content-Type": content_type}
        if cookie:
            headers["Cookie"] = cookie
        headers.update(extra_headers or {})
        conn.request(method, path, body, headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, dict(resp.getheaders()), data

    def post(self, cookie, path, fields):
        fields = {"csrf": self.csrf(cookie), **fields}
        return self.request("POST", path, fields, cookie)

    def db_one(self, sql, args=()):
        conn = bot.db()
        try:
            return conn.execute(sql, args).fetchone()
        finally:
            conn.close()

    def test_system_page_headers_and_logout_csrf(self):
        cookie = self.login()
        status, headers, body = self.request("GET", "/system", cookie=cookie)
        self.assertEqual(status, 200)
        for text in ("سلامت", "دانلود بکاپ", "بازگردانی بکاپ", "لاگ وب‌پنل"):
            self.assertIn(text, body)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        # Logout is a POST like any other: CSRF required.
        status, _, _ = self.request("POST", "/logout", {}, cookie)
        self.assertEqual(status, 403)
        status, headers, _ = self.post(cookie, "/logout", {})
        self.assertEqual((status, headers["Location"]), (303, "/login"))
        status, headers, _ = self.request("GET", "/", cookie=cookie)
        self.assertEqual(headers["Location"], "/login")

    def test_healthz_method_limits_and_non_ascii_login(self):
        status, _, body = self.request("GET", "/healthz")
        self.assertEqual((status, body), (200, '{"ok":true}'))
        status, _, _ = self.request_raw("PUT", "/")
        self.assertEqual(status, 405)
        cookie = self.login()
        status, _, _ = self.request_raw(
            "POST", "/customer/balance", b"x" * (webpanel.MAX_FORM_BYTES + 1),
            cookie=cookie)
        self.assertEqual(status, 413)
        # Non-ASCII username must be a clean rejection, not a 500.
        status, headers, _ = self.request(
            "POST", "/login", {"username": "مدیر", "password": "secret-pass"})
        self.assertEqual(status, 303)
        self.assertIn("err=1", headers["Location"])
        with webpanel.LOCK:
            webpanel.LOGIN_FAILS.clear()
        self.assertFalse(webpanel.verify_password(
            "x", "pbkdf2_sha256$999999999$00$00"))

    def test_session_idle_expiry(self):
        cookie = self.login()
        token = cookie.split("=", 1)[1]
        with webpanel.LOCK:
            webpanel.SESSIONS[token]["last_seen"] -= webpanel.SESSION_IDLE_TTL + 10
        status, headers, _ = self.request("GET", "/", cookie=cookie)
        self.assertEqual(headers["Location"], "/login")

    def test_dashboard_excludes_wallet_charges_from_sales(self):
        conn = bot.db()
        try:
            now = 2000000000
            conn.execute(
                "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
                "created_at,updated_at) VALUES(42,'wallet',987654321,"
                "'delivered','wallet_charge',?,?)", (now, now))
            conn.commit()
            body = webpanel.dashboard(conn)
        finally:
            conn.close()
        # Recent-orders table legitimately shows the amount; sales cards
        # (everything before the 14-day chart) must not include it.
        self.assertNotIn("987,654,321", body.split("فروش ۱۴ روز")[0])

    def test_customers_search_wildcards_are_literal(self):
        cookie = self.login()
        status, _, body = self.request("GET", "/customers?q=%25", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("مشتری‌ای پیدا نشد", body)

    def test_settings_defaults_validation_crypto_and_report_group(self):
        cookie = self.login()
        # No saved row -> bot defaults are ON and must render checked.
        conn = bot.db()
        try:
            conn.execute(
                "DELETE FROM settings WHERE key IN ('trial_enabled',"
                "'wallet_enabled','zarinpal_enabled','miniapp_enabled')")
            conn.commit()
        finally:
            conn.close()
        self._set(maintenance="0")
        _, _, body = self.request("GET", "/settings", cookie=cookie)
        for name in ("trial_enabled", "wallet_enabled", "zarinpal_enabled",
                     "miniapp_enabled"):
            self.assertIn(f'name="{name}" value="1" style="width:auto" checked', body)
        self.assertIn('name="crypto_ton"', body)
        self.assertIn('name="crypto_usdt_trc20"', body)
        # Invalid values reject the whole save (shop name unchanged).
        before = self.db_one("SELECT value FROM settings WHERE key='shop_name'")
        _, headers, _ = self.post(cookie, "/settings/save", {
            "shop_name": "ShouldNotSave", "card_number": "123",
            "stars_rate": "4427", "trial_gb": "0.5", "trial_days": "1",
            "price_per_gb": "5000", "referral_percent": "10",
            "reseller_percent": "20", "min_charge": "10000"})
        self.assertIn("err=1", headers["Location"])
        self.assertEqual(
            self.db_one("SELECT value FROM settings WHERE key='shop_name'"), before)
        # Valid crypto/stars/zarinpal save.
        _, headers, _ = self.post(cookie, "/settings/save", {
            "shop_name": "TestShop", "card_number": "6037991234567890",
            "stars_rate": "5000", "trial_gb": "1", "trial_days": "2",
            "price_per_gb": "6000", "referral_percent": "10",
            "reseller_percent": "20", "min_charge": "10000",
            "crypto_ton": "UQTestWalletAddress",
            "crypto_usdt_trc20": "TTestWalletAddress",
            "zarinpal_merchant_id": "12345678-1234-1234-1234-123456789abc",
            "zarinpal_enabled": "1", "miniapp_enabled": "1",
            "trial_enabled": "1", "wallet_enabled": "1",
            "referral_enabled": "1", "support_enabled": "1",
            "renewal_reminders_enabled": "1"})
        self.assertNotIn("err=1", headers["Location"])
        conn = bot.db()
        try:
            self.assertEqual(bot.crypto_addr(conn, "ton"), "UQTestWalletAddress")
            self.assertEqual(bot.crypto_addr(conn, "usdt_trc20"),
                             "TTestWalletAddress")
            self.assertEqual(bot.get_setting(conn, "crypto_wallet"), "")
            self.assertEqual(bot.get_setting(conn, "stars_rate"), "5000")
        finally:
            conn.close()
        # Report group test + disconnect.
        self._set(report_chat_id="-100123", report_topic_daily="7")
        calls = []
        original = bot.report_event
        bot.report_event = lambda conn, text, category=None: calls.append(category)
        try:
            self.post(cookie, "/settings/report-test", {})
        finally:
            bot.report_event = original
        self.assertEqual(calls, ["daily"])
        self.post(cookie, "/settings/report-disconnect", {})
        conn = bot.db()
        try:
            self.assertEqual(bot.get_setting(conn, "report_chat_id"), "")
            self.assertEqual(bot.get_setting(conn, "report_topic_daily"), "")
        finally:
            conn.close()

    def test_panels_crud_edit_test_and_delete_guards(self):
        cookie = self.login()
        _, headers, _ = self.post(cookie, "/panel/add", {
            "name": "PanelA", "url": "https://panel.example.com:2053/base",
            "username": "admin", "password": "panel-secret",
            "inbound_id": "2", "extra_inbounds": "13,15,13",
            "config_host": "vpn.example.com", "sub_base": "https://vpn.example.com/sub"})
        self.assertNotIn("err=1", headers["Location"])
        row = self.db_one("SELECT * FROM panels WHERE name='PanelA'")
        panel_id = row["id"]
        self.assertEqual(row["extra_inbounds"], "13,15")
        # Panels page must render with a panel present (stats regression).
        status, _, body = self.request("GET", "/panels", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("PanelA", body)
        self.assertNotIn("panel-secret", body)
        # Edit with blank password keeps the old one.
        self.post(cookie, "/panel/edit", {
            "id": str(panel_id), "name": "PanelA2",
            "url": "https://panel.example.com:2053/base", "username": "root",
            "password": "", "inbound_id": "3", "extra_inbounds": "",
            "config_host": "", "sub_base": ""})
        row = self.db_one("SELECT * FROM panels WHERE id=?", (panel_id,))
        self.assertEqual((row["name"], row["username"], row["password"],
                          row["inbound_id"]),
                         ("PanelA2", "root", "panel-secret", 3))
        # Invalid URL rejected.
        _, headers, _ = self.post(cookie, "/panel/add", {
            "name": "Bad", "url": "javascript:alert(1)", "username": "a",
            "password": "x", "inbound_id": "1"})
        self.assertIn("err=1", headers["Location"])
        # Connection test uses bot.Panel.
        class FakePanel:
            def __init__(self, conn, pid=None):
                self.panel_id = pid
                self.configured = True
                self.name = "PanelA2"
                self.inbound_id = 3

            def get_inbound(self):
                return {"remark": "main", "protocol": "vless", "port": 443}
        original = bot.Panel
        bot.Panel = FakePanel
        try:
            _, headers, _ = self.post(cookie, "/panel/test",
                                      {"id": str(panel_id)})
        finally:
            bot.Panel = original
        self.assertNotIn("err=1", headers["Location"])
        # Delete is blocked while a plan references the panel.
        self.post(cookie, "/plan/save", {
            "id": "panelplan", "title": "P", "gb": "10", "days": "30",
            "price": "1000", "category": "عمومی", "panel_id": str(panel_id)})
        _, headers, _ = self.post(cookie, "/panel/delete",
                                  {"id": str(panel_id)})
        self.assertIn("err=1", headers["Location"])
        self.post(cookie, "/plan/delete", {"id": "panelplan"})
        self.post(cookie, "/panel/delete", {"id": str(panel_id)})
        self.assertIsNone(self.db_one("SELECT * FROM panels WHERE id=?",
                                      (panel_id,)))

    def _make_service(self, uid=42, client_email="svc1@example", **kw):
        conn = bot.db()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO users(telegram_id,username,first_name,"
                "balance,created_at) VALUES(?,'u','U',0,1700000000)", (uid,))
            cur = conn.execute(
                "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
                "client_email,expires_at,created_at,updated_at) "
                "VALUES(?,'pub1',1000,'delivered','purchase',?,?,1700000000,"
                "1700000000)", (uid, client_email, kw.get("expires_at", 2000000000)))
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def test_service_suspend_adjust_delete(self):
        order_id = self._make_service()
        calls = []

        class FakePanel:
            configured = True

            def set_enabled(self, email, enabled):
                calls.append(("enabled", email, enabled))
                return True

            def extend_client(self, email, gb, expires, enable=True):
                calls.append(("extend", email, gb, expires, enable))
                return True

            def delete_client(self, email):
                calls.append(("delete", email))
                return True
        original = bot.get_panel_for_order
        bot.get_panel_for_order = lambda conn, order: FakePanel()
        cookie = self.login()
        try:
            self.post(cookie, "/service/suspend",
                      {"id": str(order_id), "back": "/orders"})
            self.assertEqual(self.db_one(
                "SELECT suspended FROM orders WHERE id=?", (order_id,))[0], 1)
            before = self.db_one(
                "SELECT expires_at FROM orders WHERE id=?", (order_id,))[0]
            self.post(cookie, "/service/adjust",
                      {"id": str(order_id), "gb": "5", "days": "10",
                       "back": "/orders"})
            after = self.db_one(
                "SELECT expires_at FROM orders WHERE id=?", (order_id,))[0]
            self.assertEqual(after - before, 10 * 86400)
            self.post(cookie, "/service/delete",
                      {"id": str(order_id), "back": "/orders"})
            self.assertEqual(self.db_one(
                "SELECT status FROM orders WHERE id=?", (order_id,))[0],
                "deleted")
        finally:
            bot.get_panel_for_order = original
        self.assertEqual([c[0] for c in calls],
                         ["enabled", "extend", "enabled", "delete"])
        # Volume adjust on a stock service (no panel client) is refused.
        stock_id = self._make_service(client_email="")
        _, headers, _ = self.post(cookie, "/service/adjust",
                                  {"id": str(stock_id), "gb": "5", "days": ""})
        self.assertIn("err=1", headers["Location"])

    def test_customer_points_trial_manual_and_delete(self):
        conn = bot.db()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO users(telegram_id,username,first_name,"
                "balance,points,trial_used,created_at) "
                "VALUES(777,'del','Del',0,5,1,1700000000)")
            conn.commit()
        finally:
            conn.close()
        cookie = self.login()
        self.post(cookie, "/customer/points", {"id": "777", "amount": "10"})
        self.post(cookie, "/customer/trial-reset", {"id": "777"})
        row = self.db_one("SELECT points,trial_used FROM users WHERE telegram_id=777")
        self.assertEqual(tuple(row), (15, 0))
        # Manual service delivers through the real panel path (mocked here).
        self._set(panel_url="https://panel.example.com", panel_username="u",
                  panel_password="p", panel_inbound_id="2")
        original_deliver = bot.deliver
        def fake_deliver(conn, order, plan):
            conn.execute("UPDATE orders SET status='delivered' WHERE id=?",
                         (order["id"],))
            conn.commit()
        bot.deliver = fake_deliver
        try:
            _, headers, _ = self.post(cookie, "/customer/manual",
                                      {"id": "777", "gb": "10", "days": "30",
                                       "name": "manual1"})
        finally:
            bot.deliver = original_deliver
        self.assertNotIn("err=1", headers["Location"])
        # Active service blocks customer deletion.
        _, headers, _ = self.post(cookie, "/customer/delete",
                                  {"id": "777", "confirm_id": "777"})
        self.assertIn("err=1", headers["Location"])
        order_id = self.db_one(
            "SELECT id FROM orders WHERE telegram_id=777 AND kind='manual'")[0]
        self.post(cookie, "/service/delete",
                  {"id": str(order_id), "back": "/customer?id=777"})
        _, headers, _ = self.post(cookie, "/customer/delete",
                                  {"id": "777", "confirm_id": "999"})
        self.assertIn("err=1", headers["Location"])
        self.post(cookie, "/customer/delete",
                  {"id": "777", "confirm_id": "777"})
        self.assertIsNone(self.db_one(
            "SELECT * FROM users WHERE telegram_id=777"))
        self.assertEqual(self.db_one(
            "SELECT telegram_id FROM orders WHERE id=?", (order_id,))[0], 0)

    def test_orders_search_receipt_and_reject(self):
        conn = bot.db()
        try:
            cur = conn.execute(
                "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
                "receipt_file_id,created_at,updated_at) VALUES(42,'pub1',1000,"
                "'pending_approval','purchase','receipt-file-1',1700000000,"
                "1700000000)")
            conn.commit()
            order_id = cur.lastrowid
        finally:
            conn.close()
        cookie = self.login()
        status, _, body = self.request(
            "GET", f"/orders?q={order_id}&status=pending_approval", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn(f"#{order_id}", body)
        calls = []
        original_tg, original_admin = bot.tg, bot.ADMIN_ID
        bot.tg = lambda method, **kw: calls.append((method, kw))
        bot.ADMIN_ID = 999
        try:
            self.post(cookie, "/order/receipt", {"id": str(order_id)})
        finally:
            bot.tg, bot.ADMIN_ID = original_tg, original_admin
        self.assertEqual(calls[0][0], "sendPhoto")
        self.assertEqual(calls[0][1]["photo"], "receipt-file-1")
        self.post(cookie, "/order/reject", {"id": str(order_id)})
        self.assertEqual(self.db_one(
            "SELECT status FROM orders WHERE id=?", (order_id,))[0], "rejected")

    def test_plan_stock_and_code_edit_reset(self):
        cookie = self.login()
        self.post(cookie, "/plan/save", {
            "id": "stockplan", "title": "S", "gb": "10", "days": "30",
            "price": "1000", "category": "عمومی", "panel_id": "0"})
        # Re-adding an existing id without the edit marker is refused.
        _, headers, _ = self.post(cookie, "/plan/save", {
            "id": "stockplan", "title": "S2", "gb": "10", "days": "30",
            "price": "1000", "category": "عمومی", "panel_id": "0"})
        self.assertIn("err=1", headers["Location"])
        self.post(cookie, "/plan/stock-add",
                  {"id": "stockplan", "configs": "vless://a\nvless://a\nvless://b"})
        self.assertEqual(self.db_one(
            "SELECT COUNT(*) FROM manual_stock WHERE plan_id='stockplan' "
            "AND used=0")[0], 2)
        self.post(cookie, "/plan/stock-clear", {"id": "stockplan"})
        self.assertEqual(self.db_one(
            "SELECT COUNT(*) FROM manual_stock WHERE plan_id='stockplan' "
            "AND used=0")[0], 0)
        # Codes: duplicate refused, edit/reset/toggle/delete work.
        self.post(cookie, "/code/add", {"kind": "gift", "code": "GIFTX",
                                        "value": "5000", "max_uses": "0"})
        _, headers, _ = self.post(cookie, "/code/add",
                                  {"kind": "gift", "code": "GIFTX",
                                   "value": "1", "max_uses": "1"})
        self.assertIn("err=1", headers["Location"])
        conn = bot.db()
        try:
            conn.execute("UPDATE gift_codes SET used=3 WHERE code='GIFTX'")
            conn.commit()
        finally:
            conn.close()
        self.post(cookie, "/code/edit", {"kind": "gift", "code": "GIFTX",
                                         "value": "7000", "max_uses": "2"})
        self.post(cookie, "/code/reset", {"kind": "gift", "code": "GIFTX"})
        row = self.db_one(
            "SELECT amount,max_uses,used FROM gift_codes WHERE code='GIFTX'")
        self.assertEqual(tuple(row), (7000, 2, 0))
        self.post(cookie, "/code/delete", {"kind": "gift", "code": "GIFTX"})
        self.assertIsNone(self.db_one(
            "SELECT * FROM gift_codes WHERE code='GIFTX'"))

    def test_tickets_and_broadcast_audience(self):
        conn = bot.db()
        try:
            cur = conn.execute(
                "INSERT INTO tickets(telegram_id,text,status,created_at) "
                "VALUES(42,'help me','open',1700000000)")
            conn.execute(
                "INSERT OR REPLACE INTO users(telegram_id,username,first_name,"
                "balance,is_reseller,created_at) "
                "VALUES(888,'res','Res',0,1,1700000000)")
            conn.commit()
            ticket_id = cur.lastrowid
        finally:
            conn.close()
        cookie = self.login()
        sent = []
        original = bot.send
        bot.send = lambda uid, text, *a, **k: sent.append((uid, text)) or True
        try:
            self.post(cookie, "/ticket/reply",
                      {"id": str(ticket_id), "text": "fixed"})
            self.assertEqual(self.db_one(
                "SELECT status FROM tickets WHERE id=?", (ticket_id,))[0],
                "answered")
            self.post(cookie, "/ticket/toggle", {"id": str(ticket_id)})
            self.assertEqual(self.db_one(
                "SELECT status FROM tickets WHERE id=?", (ticket_id,))[0], "open")
            self.post(cookie, "/broadcast/send",
                      {"text": "hello resellers", "audience": "reseller"})
            for _ in range(100):
                with webpanel.LOCK:
                    if not webpanel.BROADCAST["running"]:
                        break
                threading.Event().wait(0.05)
        finally:
            bot.send = original
        self.assertIn((42, "💬 پاسخ پشتیبانی:\nfixed"), sent)
        self.assertIn((888, "hello resellers"), sent)
        self.assertNotIn(42, [uid for uid, text in sent
                              if text == "hello resellers"])
        with webpanel.LOCK:
            self.assertFalse(webpanel.BROADCAST["running"])
            self.assertGreaterEqual(webpanel.BROADCAST["sent"], 1)
        _, headers, _ = self.post(cookie, "/broadcast/cancel", {})
        self.assertIn("err=1", headers["Location"])  # nothing running
        self.post(cookie, "/ticket/delete", {"id": str(ticket_id)})
        self.assertIsNone(self.db_one(
            "SELECT * FROM tickets WHERE id=?", (ticket_id,)))

    def test_miniapp_maintenance_and_toggles(self):
        import json
        self._set(miniapp_enabled="1", maintenance="1", trial_enabled="0",
                  wallet_enabled="0", support_enabled="0",
                  channel_username="mychannel", support_username="mysupport")
        try:
            status, _, body = self.request("GET", "/app/api/plans")
            data = json.loads(body)
            self.assertIs(data["maintenance"], True)
            self.assertIs(data["trial_enabled"], False)
            self.assertIs(data["wallet_enabled"], False)
            self.assertEqual(data["channel_username"], "mychannel")
            status, _, body = self.request("GET", "/app")
            self.assertIn('id="maintenance"', body)
        finally:
            self._set(maintenance="0", trial_enabled="1", wallet_enabled="1",
                      support_enabled="1")

    def _multipart(self, fields, filename, data):
        boundary = "----v2shop-test-boundary"
        chunks = []
        for name, value in fields.items():
            chunks.append(
                f"--{boundary}\r\nContent-Disposition: form-data; "
                f'name="{name}"\r\n\r\n{value}\r\n'.encode())
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="backup"; filename="{filename}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n".encode()
            + data + b"\r\n")
        chunks.append(f"--{boundary}--\r\n".encode())
        return b"".join(chunks), f"multipart/form-data; boundary={boundary}"

    def test_zz_backup_download_and_restore_safely(self):
        import glob
        import sqlite3 as _sqlite3
        cookie = self.login()
        self._set(panel_cookie_1="secret-cookie", shop_name="BackupShop")
        status, headers, data = self.request_raw(
            "POST", "/system/backup",
            urllib.parse.urlencode({"csrf": self.csrf(cookie)}).encode(),
            cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("attachment", headers["Content-Disposition"])
        self.assertTrue(data.startswith(b"SQLite format 3\x00"))
        # Panel session cookie is stripped from the backup.
        tmp_file = Path(self.tmp) / "downloaded.db"
        tmp_file.write_bytes(data)
        check = _sqlite3.connect(tmp_file)
        try:
            self.assertIsNone(check.execute(
                "SELECT value FROM settings WHERE key='panel_cookie_1'"
            ).fetchone())
            self.assertIsNotNone(check.execute(
                "SELECT * FROM users WHERE telegram_id=42").fetchone())
        finally:
            check.close()
        # Change live data, then restore the backup over it.
        self._set(shop_name="ChangedShop")
        body, ctype = self._multipart(
            {"csrf": self.csrf(cookie), "password": "wrong"},
            "../../evil.db", data)
        _, headers, _ = self.request_raw("POST", "/system/restore", body,
                                         cookie=cookie, content_type=ctype)
        self.assertIn("err=1", headers["Location"])
        conn = bot.db()
        try:
            self.assertEqual(bot.get_setting(conn, "shop_name"), "ChangedShop")
        finally:
            conn.close()
        body, ctype = self._multipart(
            {"csrf": self.csrf(cookie), "password": "secret-pass"},
            "../../evil.db", data)
        _, headers, _ = self.request_raw("POST", "/system/restore", body,
                                         cookie=cookie, content_type=ctype)
        self.assertNotIn("err=1", headers["Location"])
        # Restore rotates the session: old cookie is dead, new one issued.
        self.assertIn("Set-Cookie", headers)
        new_cookie = headers["Set-Cookie"].split(";")[0]
        self.assertNotEqual(new_cookie, cookie)
        status, headers2, _ = self.request("GET", "/", cookie=cookie)
        self.assertEqual(headers2["Location"], "/login")
        cookie = new_cookie
        conn = bot.db()
        try:
            self.assertEqual(bot.get_setting(conn, "shop_name"), "BackupShop")
        finally:
            conn.close()
        self.assertTrue(glob.glob(str(Path(self.tmp) / "*.pre-restore-*")))
        # Garbage and trigger-carrying uploads are rejected, data untouched.
        for payload in (b"not a database",):
            body, ctype = self._multipart(
                {"csrf": self.csrf(cookie), "password": "secret-pass"},
                "x.db", payload)
            _, headers, _ = self.request_raw("POST", "/system/restore", body,
                                             cookie=cookie, content_type=ctype)
            self.assertIn("err=1", headers["Location"])
        evil = Path(self.tmp) / "evil.db"
        evil_conn = _sqlite3.connect(evil)
        try:
            evil_conn.executescript(
                "CREATE TABLE users(telegram_id INTEGER);"
                "CREATE TABLE orders(id INTEGER,telegram_id INTEGER,"
                "plan_id TEXT,amount INTEGER,status TEXT);"
                "CREATE TABLE settings(key TEXT,value TEXT);"
                "CREATE TABLE plans(id TEXT,title TEXT,gb REAL,days INTEGER,"
                "price INTEGER);"
                "CREATE TRIGGER boom AFTER INSERT ON users BEGIN "
                "SELECT 1; END;")
            evil_conn.commit()
        finally:
            evil_conn.close()
        body, ctype = self._multipart(
            {"csrf": self.csrf(cookie), "password": "secret-pass"},
            "evil.db", evil.read_bytes())
        _, headers, _ = self.request_raw("POST", "/system/restore", body,
                                         cookie=cookie, content_type=ctype)
        self.assertIn("err=1", headers["Location"])
        conn = bot.db()
        try:
            self.assertEqual(bot.get_setting(conn, "shop_name"), "BackupShop")
        finally:
            conn.close()

    # ------------------------------------------------ audit regressions
    # Named test_zzz_* so they run after the restore test above; each
    # sets up (and cleans up) its own rows/settings.
    def test_zzz_blank_settings_fields_clear_and_required_rejected(self):
        cookie = self.login()
        self._set(crypto_ton="UQWallet", card_number="6037991234567890",
                  public_base_url="https://shop.example.com")
        _, headers, _ = self.post(cookie, "/settings/save", {
            "crypto_ton": "", "card_number": "", "public_base_url": ""})
        self.assertNotIn("err=1", headers["Location"])
        conn = bot.db()
        try:
            self.assertEqual(bot.crypto_addr(conn, "ton"), "")
            self.assertEqual(bot.get_setting(conn, "card_number"), "")
            self.assertEqual(bot.get_setting(conn, "public_base_url"), "")
        finally:
            conn.close()
        # A blank required numeric must reject, not silently keep the old.
        _, headers, _ = self.post(cookie, "/settings/save",
                                  {"trial_gb": "", "shop_name": "Nope"})
        self.assertIn("err=1", headers["Location"])
        self.assertNotEqual(
            self.db_one("SELECT value FROM settings WHERE key='shop_name'")[0],
            "Nope")
        # Userinfo / bad port in the public URL are rejected.
        for bad in ("https://user:pass@shop.example.com",
                    "https://shop.example.com:99999"):
            with self.assertRaises(ValueError):
                webpanel.Handler._settings_form_values(
                    {"public_base_url": bad})

    def test_zzz_csp_nonce_and_data_confirm(self):
        cookie = self.login()
        _, headers, body = self.request("GET", "/plans", cookie=cookie)
        self.assertNotIn("onsubmit", body)
        self.assertIn("data-confirm=", body)
        csp = headers["Content-Security-Policy"]
        self.assertIn("script-src 'nonce-", csp)
        nonce = csp.split("script-src 'nonce-")[1].split("'")[0]
        self.assertIn(f'<script nonce="{nonce}">', body)
        self.assertNotIn(webpanel.CSP_NONCE_PLACEHOLDER, body)
        # Mini App inline script is nonce-authorized, not unsafe-inline.
        self._set(miniapp_enabled="1")
        _, headers, body = self.request("GET", "/app")
        self.assertNotIn("unsafe-inline' https://telegram.org",
                         headers["Content-Security-Policy"])
        self.assertIn("script-src 'nonce-", headers["Content-Security-Policy"])
        self.assertNotIn(webpanel.CSP_NONCE_PLACEHOLDER, body)

    def test_zzz_ban_reseller_toggles_and_admin_guard(self):
        cookie = self.login()
        conn = bot.db()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO users(telegram_id,balance,created_at,"
                "banned,is_reseller) VALUES(990010,0,1700000000,2,2)")
            conn.execute("UPDATE users SET banned=2,is_reseller=2 "
                         "WHERE telegram_id=990010")
            conn.execute(
                "INSERT OR IGNORE INTO users(telegram_id,balance,created_at) "
                "VALUES(1,0,1700000000)")  # ADMIN_ID=1 in tests
            conn.commit()
        finally:
            conn.close()
        # Legacy banned=2 unbans to 0 (was: SQL syntax error, then 2/-1).
        _, headers, _ = self.post(cookie, "/customer/ban", {"id": "990010"})
        self.assertNotIn("err=1", headers["Location"])
        self.assertEqual(self.db_one(
            "SELECT banned FROM users WHERE telegram_id=990010")[0], 0)
        self.post(cookie, "/customer/reseller", {"id": "990010"})
        self.assertEqual(self.db_one(
            "SELECT is_reseller FROM users WHERE telegram_id=990010")[0], 0)
        _, headers, _ = self.post(cookie, "/customer/ban", {"id": "1"})
        self.assertIn("err=1", headers["Location"])
        _, headers, _ = self.post(cookie, "/customer/delete",
                                  {"id": "1", "confirm_id": "1"})
        self.assertIn("err=1", headers["Location"])
        self.assertIsNotNone(self.db_one(
            "SELECT 1 FROM users WHERE telegram_id=1"))

    def test_zzz_back_url_and_rate_limit_bounds(self):
        handler = webpanel.Handler.__new__(webpanel.Handler)
        handler.headers = {}
        self.assertEqual(handler.back_url({"back": "/\\evil.com"}), "/")
        self.assertEqual(handler.back_url({"back": "//evil.com"}), "/")
        self.assertEqual(handler.back_url({"back": "/customers?q=x"}),
                         "/customers?q=x")
        quoted = handler.back_url({"back": "/مشتری"})
        quoted.encode("latin-1")  # must be header-safe
        self.assertTrue(quoted.startswith("/%"))
        # Over-limit hits are not recorded (list cannot grow with attack).
        handler.client_ip = lambda: "203.0.113.9"
        webpanel.PUBLIC_HITS.pop(("t", "203.0.113.9"), None)
        results = [handler.rate_limited("t", 3) for _ in range(10)]
        self.assertEqual(results, [False, False, False] + [True] * 7)
        self.assertEqual(len(webpanel.PUBLIC_HITS[("t", "203.0.113.9")]), 3)
        # PBKDF2 in-flight cap.
        ip = "203.0.113.10"
        self.assertTrue(all(webpanel.password_inflight_acquire(ip)
                            for _ in range(3)))
        self.assertFalse(webpanel.password_inflight_acquire(ip))
        for _ in range(3):
            webpanel.password_inflight_release(ip)
        self.assertNotIn(ip, webpanel.PASSWORD_INFLIGHT)

    def test_zzz_service_adjust_unlimited_and_delete_delivering(self):
        order_id = self._make_service(uid=990011, client_email="unl@example",
                                      expires_at=None)
        calls = []

        class FakePanel:
            configured = True

            def extend_client(self, email, gb, expires, enable=True):
                calls.append((email, gb, expires))

            def set_enabled(self, email, enabled):
                calls.append((email, enabled))
        original = bot.get_panel_for_order
        bot.get_panel_for_order = lambda conn, order: FakePanel()
        conn = bot.db()
        try:
            # Volume-only adjust keeps NULL expiry; panel gets 0=unlimited.
            webpanel.adjust_service(conn, order_id, 5, 0)
            self.assertEqual(calls[-1], ("unl@example", 5, 0))
            row = conn.execute("SELECT expires_at FROM orders WHERE id=?",
                               (order_id,)).fetchone()
            self.assertIsNone(row[0])
            # Suspend with legacy suspended=2 normalizes instead of
            # flipping the panel and then failing the DB update.
            conn.execute("UPDATE orders SET suspended=2 WHERE id=?",
                         (order_id,))
            conn.commit()
            webpanel.suspend_service(conn, order_id)
            self.assertEqual(conn.execute(
                "SELECT suspended FROM orders WHERE id=?",
                (order_id,)).fetchone()[0], 0)
            conn.execute("UPDATE orders SET status='delivering' WHERE id=?",
                         (order_id,))
            conn.commit()
            with self.assertRaises(ValueError):
                webpanel.delete_service(conn, order_id)
        finally:
            bot.get_panel_for_order = original
            conn.execute("DELETE FROM orders WHERE id=?", (order_id,))
            conn.commit()
            conn.close()

    def test_zzz_broadcast_audience_excludes_wallet_only(self):
        conn = bot.db()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO users(telegram_id,balance,created_at) "
                "VALUES(990012,0,1700000000)")
            conn.execute(
                "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
                "created_at,updated_at) VALUES(990012,'wallet',1000,"
                "'delivered','wallet_charge',1700000000,1700000000)")
            conn.commit()
            self.assertNotIn(990012, webpanel.broadcast_ids(conn, "active"))
            self.assertIn(990012, webpanel.broadcast_ids(conn, "no_service"))
            self.assertEqual(webpanel.broadcast_count(conn, "all"),
                             len(webpanel.broadcast_ids(conn, "all")))
        finally:
            conn.execute("DELETE FROM orders WHERE telegram_id=990012")
            conn.execute("DELETE FROM users WHERE telegram_id=990012")
            conn.commit()
            conn.close()
        # A DB failure at broadcast start must not wedge running=True.
        original_db = bot.db
        bot.db = lambda: (_ for _ in ()).throw(RuntimeError("db down"))
        webpanel.BROADCAST["running"] = True
        try:
            webpanel.run_broadcast("hi", "all")
        finally:
            bot.db = original_db
        self.assertFalse(webpanel.BROADCAST["running"])

    def test_zzz_stock_used_config_not_resold_and_reserved_plan(self):
        cookie = self.login()
        self.post(cookie, "/plan/save", {
            "id": "stockplan", "title": "S", "gb": "10", "days": "30",
            "price": "1000", "category": "عمومی", "panel_id": "0"})
        conn = bot.db()
        try:
            conn.execute(
                "INSERT INTO manual_stock(plan_id,config,used) "
                "VALUES('stockplan','vless://used',1)")
            conn.commit()
        finally:
            conn.close()
        _, headers, _ = self.post(cookie, "/plan/stock-add", {
            "id": "stockplan", "configs": "vless://used\nvless://fresh"})
        self.assertNotIn("err=1", headers["Location"])
        self.assertEqual(self.db_one(
            "SELECT COUNT(*) FROM manual_stock WHERE plan_id='stockplan' "
            "AND used=0")[0], 1)
        _, headers, _ = self.post(cookie, "/plan/save", {
            "id": "trial", "title": "T", "gb": "1", "days": "1",
            "price": "0", "category": "عمومی", "panel_id": "0"})
        self.assertIn("err=1", headers["Location"])
        self.post(cookie, "/plan/delete", {"id": "stockplan"})

    def test_zzz_panel_delete_legacy_service_guard(self):
        cookie = self.login()
        self.post(cookie, "/panel/add", {
            "name": "LegacyPanel", "url": "https://panel.example.com:2053",
            "username": "a", "password": "x", "inbound_id": "2"})
        panel_id = self.db_one(
            "SELECT id FROM panels WHERE name='LegacyPanel'")[0]
        self._set(default_panel_id=str(panel_id))
        order_id = self._make_service(uid=990013,
                                      client_email="legacy@example")
        try:
            _, headers, _ = self.post(cookie, "/panel/delete",
                                      {"id": str(panel_id)})
            self.assertIn("err=1", headers["Location"])  # panel_id=0 service
            conn = bot.db()
            try:
                conn.execute("DELETE FROM orders WHERE id=?", (order_id,))
                conn.commit()
            finally:
                conn.close()
            _, headers, _ = self.post(cookie, "/panel/delete",
                                      {"id": str(panel_id)})
            self.assertNotIn("err=1", headers["Location"])
        finally:
            self._set(default_panel_id="")
            conn = bot.db()
            try:
                conn.execute("DELETE FROM orders WHERE id=?", (order_id,))
                conn.execute("DELETE FROM panels WHERE id=?", (panel_id,))
                conn.commit()
            finally:
                conn.close()

    def test_zzz_miniapp_payload_filters_and_placeholder(self):
        import json
        conn = bot.db()
        try:
            conn.execute(
                "INSERT INTO panels(name,url,username,password,inbound_id,"
                "active) VALUES('OffPanel','https://p.example.com','a','x',"
                "2,0)")
            off_id = conn.execute(
                "SELECT id FROM panels WHERE name='OffPanel'").fetchone()[0]
            for pid, panel_id in (("trial", 0), ("bad id!", 0),
                                  ("pinnedoff", off_id), ("okplan", 0)):
                conn.execute(
                    "INSERT OR REPLACE INTO plans(id,title,gb,days,price,"
                    "category,panel_id) VALUES(?,?,10,30,1000,'عمومی',?)",
                    (pid, pid, panel_id))
            conn.commit()
            ids = [p["id"] for p in
                   webpanel.public_plans_payload(conn)["plans"]]
            self.assertIn("okplan", ids)
            for hidden in ("trial", "bad id!", "pinnedoff"):
                self.assertNotIn(hidden, ids)
        finally:
            conn.execute("DELETE FROM plans WHERE id IN "
                         "('trial','bad id!','pinnedoff','okplan')")
            conn.execute("DELETE FROM panels WHERE name='OffPanel'")
            conn.commit()
            conn.close()
        # Shop name containing a placeholder literal stays literal and
        # the inline CONFIG JSON still parses.
        self._set(miniapp_enabled="1", shop_name="__CONFIG_JSON__")
        try:
            _, _, body = self.request("GET", "/app")
            self.assertIn("<title>__CONFIG_JSON__</title>", body)
            config = body.split("const CONFIG = ")[1].split(";")[0]
            self.assertEqual(json.loads(config)["shop_name"],
                             "__CONFIG_JSON__")
        finally:
            self._set(shop_name="BackupShop")
        # /app is rate limited.
        import time as _time
        webpanel.PUBLIC_HITS[("app", "127.0.0.1")] = [_time.time()] * 120
        try:
            status, _, _ = self.request("GET", "/app")
            self.assertEqual(status, 429)
        finally:
            webpanel.PUBLIC_HITS.pop(("app", "127.0.0.1"), None)

    def test_zzz_zarinpal_malformed_amount_and_verify_shape(self):
        conn = bot.db()
        try:
            webpanel.ensure_payment_columns(conn)
            cur = conn.execute(
                "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
                "payment_authority,created_at,updated_at) VALUES(990014,"
                "'wallet','not-a-number','awaiting_receipt','wallet_charge',"
                "'AUTH-BAD-AMOUNT',1700000000,1700000000)")
            conn.commit()
            order_id = cur.lastrowid
            self._set(zarinpal_merchant_id="12345678-1234-1234-1234-"
                      "123456789abc")
            status, _ = webpanel.zarinpal_callback(
                conn, {"Authority": ["AUTH-BAD-AMOUNT"], "Status": ["OK"]})
            self.assertEqual(status, 200)  # failure page, not a 500
            conn.execute("UPDATE orders SET amount=5000 WHERE id=?",
                         (order_id,))
            conn.commit()
            original = webpanel.zarinpal_verify
            webpanel.zarinpal_verify = lambda *a: ["not", "a", "dict"]
            try:
                status, _ = webpanel.zarinpal_callback(
                    conn, {"Authority": ["AUTH-BAD-AMOUNT"],
                           "Status": ["OK"]})
            finally:
                webpanel.zarinpal_verify = original
            self.assertEqual(status, 200)
            self.assertEqual(conn.execute(
                "SELECT status FROM orders WHERE id=?",
                (order_id,)).fetchone()[0], "awaiting_receipt")
        finally:
            conn.execute("DELETE FROM orders WHERE telegram_id=990014")
            conn.commit()
            conn.close()

    def test_zzz_restore_rejects_typed_garbage(self):
        import sqlite3 as _sqlite3
        evil = Path(self.tmp) / "typed-evil.db"
        evil_conn = _sqlite3.connect(evil)
        try:
            evil_conn.executescript(
                "CREATE TABLE users(telegram_id INTEGER PRIMARY KEY);"
                "CREATE TABLE orders(id INTEGER PRIMARY KEY,"
                "telegram_id INTEGER,plan_id TEXT,amount INTEGER,"
                "status TEXT);"
                "CREATE TABLE settings(key TEXT PRIMARY KEY,value TEXT);"
                "CREATE TABLE plans(id TEXT PRIMARY KEY,title TEXT,"
                "gb REAL,days INTEGER,price INTEGER);"
                "CREATE TABLE discounts(code TEXT PRIMARY KEY,"
                "percent INTEGER,max_uses INTEGER,used INTEGER,"
                "active INTEGER);"
                "INSERT INTO discounts VALUES('EVIL','x<script>',0,0,1);")
            evil_conn.commit()
        finally:
            evil_conn.close()
        conn = bot.db()
        try:
            with self.assertRaises(ValueError):
                webpanel.restore_backup(conn, evil.read_bytes())
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM discounts WHERE code='EVIL'").fetchone())
        finally:
            conn.close()

    def test_zzz_code_autogen_collision_retry(self):
        cookie = self.login()
        conn = bot.db()
        try:
            conn.execute(
                "INSERT OR IGNORE INTO discounts(code,percent,max_uses,used,"
                "active) VALUES('V2AAAAAAAA',10,0,0,1)")
            conn.commit()
        finally:
            conn.close()
        values = iter(["aaaaaaaa", "bbbbbbbb"])
        original = webpanel.secrets.token_hex
        webpanel.secrets.token_hex = lambda n: next(values)
        try:
            _, headers, _ = self.post(cookie, "/code/add", {
                "kind": "discount", "code": "", "value": "5",
                "max_uses": "0"})
        finally:
            webpanel.secrets.token_hex = original
        self.assertNotIn("err=1", headers["Location"])
        self.assertIsNotNone(self.db_one(
            "SELECT 1 FROM discounts WHERE code='V2BBBBBBBB'"))


if __name__ == "__main__":
    unittest.main()
