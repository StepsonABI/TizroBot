import base64
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("ADMIN_ID", "1")
import bot


class LinkTests(unittest.TestCase):
    def test_vless_reality_link(self):
        inbound = {
            "protocol": "vless", "port": 443,
            "streamSettings": json.dumps({
                "network": "tcp", "security": "reality",
                "realitySettings": {
                    "shortIds": ["ab12"],
                    "settings": {"publicKey": "PUBKEY", "fingerprint": "chrome",
                                 "serverName": "www.example.com"},
                },
            }),
        }
        client = {"id": "11111111-2222-3333-4444-555555555555", "password": "x"}
        link = bot.build_config_link(inbound, client, "vpn.example.com", "u1-1")
        self.assertTrue(link.startswith("vless://11111111-"))
        self.assertIn("@vpn.example.com:443?", link)
        self.assertIn("pbk=PUBKEY", link)
        self.assertIn("sid=ab12", link)
        self.assertIn("flow=xtls-rprx-vision", link)

    def test_vmess_ws_link(self):
        inbound = {
            "protocol": "vmess", "port": 8080,
            "streamSettings": json.dumps({
                "network": "ws", "security": "none",
                "wsSettings": {"path": "/ws", "headers": {"Host": "cdn.example.com"}},
            }),
        }
        client = {"id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "password": "x"}
        link = bot.build_config_link(inbound, client, "1.2.3.4", "u2-1")
        cfg = json.loads(base64.b64decode(link[len("vmess://"):]))
        self.assertEqual(cfg["add"], "1.2.3.4")
        self.assertEqual(cfg["path"], "/ws")
        self.assertEqual(cfg["host"], "cdn.example.com")

    def test_plans_load(self):
        self.assertTrue(bot.PLANS)
        for plan in bot.PLANS.values():
            self.assertGreater(plan["price"], 0)
            self.assertGreater(plan["gb"], 0)


if __name__ == "__main__":
    unittest.main()


class AdminSettingsTests(unittest.TestCase):
    def test_parse_plan_input(self):
        plan = bot.parse_plan_input("پلن ماهانه | 50 | 30 | 149,000")
        self.assertEqual(plan["gb"], 50)
        self.assertEqual(plan["days"], 30)
        self.assertEqual(plan["price"], 149000)
        with self.assertRaises(ValueError):
            bot.parse_plan_input("bad")

    def test_settings_and_plans_roundtrip(self):
        import tempfile
        from pathlib import Path
        old = bot.DB_PATH
        try:
            bot.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"
            conn = bot.db()
            bot.set_setting(conn, "card_number", "0000000000000000")
            self.assertEqual(bot.get_setting(conn, "card_number"), "0000000000000000")
            plans = bot.get_plans(conn)
            self.assertTrue(plans)
            conn.execute("UPDATE plans SET gb=75, days=45 WHERE id=?",
                         (next(iter(plans)),))
            conn.commit()
            updated = bot.get_plans(conn)
            self.assertIn(75, [p["gb"] for p in updated.values()])
        finally:
            bot.DB_PATH = old


class ReportGroupTests(unittest.TestCase):
    def test_setup_creates_11_topics_and_routes_reports(self):
        import tempfile
        old_db, old_tg = bot.DB_PATH, bot.tg
        calls = []
        try:
            bot.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"
            conn = bot.db()
            counter = iter(range(100, 200))
            def fake_tg(method, **kw):
                calls.append((method, kw))
                if method == "createForumTopic":
                    return {"message_thread_id": next(counter)}
                return {"ok": True}
            bot.tg = fake_tg
            created, existing, failed = bot.setup_report_group(conn, -100123)
            self.assertEqual(len(created), 11)
            self.assertEqual(existing, [])
            self.assertEqual(failed, [])
            self.assertEqual(bot.get_setting(conn, "report_chat_id"), "-100123")
            # second run reuses topics, creates nothing new
            created2, existing2, failed2 = bot.setup_report_group(conn, -100123)
            self.assertEqual((len(created2), len(existing2), failed2), (0, 11, []))
            # reports route to their topic thread
            calls.clear()
            bot.report_event(conn, "فروش", category="sales")
            self.assertEqual(calls[0][0], "sendMessage")
            self.assertEqual(calls[0][1]["chat_id"], -100123)
            self.assertEqual(calls[0][1]["message_thread_id"],
                             int(bot.get_setting(conn, "report_topic_sales")))
            # disconnect clears everything
            bot.clear_report_group(conn)
            self.assertEqual(bot.get_setting(conn, "report_chat_id"), "")
            self.assertEqual(bot.get_setting(conn, "report_topic_sales"), "")
        finally:
            bot.DB_PATH, bot.tg = old_db, old_tg


class GlassButtonTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.old_db, self.old_tg = bot.DB_PATH, bot.tg
        bot.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"
        self.conn = bot.db()
        self.calls = []
        def fake_tg(method, **kw):
            self.calls.append((method, kw))
            return {"ok": True}
        bot.tg = fake_tg

    def tearDown(self):
        bot.DB_PATH, bot.tg = self.old_db, self.old_tg

    def markups(self):
        return [kw.get("reply_markup") for _, kw in self.calls
                if kw.get("reply_markup")]

    def test_send_uses_inline_not_reply_keyboard(self):
        bot.send(5, "hi", [[bot.btn("⬅️ بازگشت", "home")]])
        markup = self.markups()[-1]
        self.assertIn("inline_keyboard", markup)
        self.assertNotIn("keyboard", markup)
        self.assertEqual(
            markup["inline_keyboard"][0][0]["callback_data"], "home")
        # typed label from an old reply keyboard still maps
        row = self.conn.execute(
            "SELECT options FROM menu_state WHERE telegram_id=5").fetchone()
        self.assertEqual(json.loads(row["options"])["⬅️ بازگشت"], "home")

    def test_main_menu_glass_and_clears_old_keyboard_once(self):
        bot.main_menu(self.conn, 7, 7)
        markups = self.markups()
        self.assertEqual(markups[0], {"remove_keyboard": True})
        self.assertIn("inline_keyboard", markups[1])
        labels = [b["text"] for r in markups[1]["inline_keyboard"] for b in r]
        self.assertIn("💳 خرید سرویس جدید", labels)
        self.calls.clear()
        bot.main_menu(self.conn, 7, 7)
        self.assertNotIn({"remove_keyboard": True}, self.markups())

    def test_callback_flow_buy_and_back_are_inline(self):
        user = {"id": 9, "first_name": "t"}
        bot.handle_callback(self.conn, {
            "id": "1", "from": user,
            "message": {"chat": {"id": 9}}, "data": "buy"})
        markups = [m for m in self.markups() if "inline_keyboard" in m]
        self.assertTrue(markups)
        datas = [b.get("callback_data") for r in markups[-1]["inline_keyboard"]
                 for b in r]
        self.assertIn("home", datas)  # inline back button
        for m in self.markups():
            self.assertNotIn("keyboard", m)


class BilingualMiniAppZarinpalTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        import time
        self.time = time
        self.old_db, self.old_tg = bot.DB_PATH, bot.tg
        bot.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"
        self.conn = bot.db()
        self.calls = []

        def fake_tg(method, **kw):
            self.calls.append((method, kw))
            return {"ok": True}

        bot.tg = fake_tg
        self.user = {"id": 42, "first_name": "t", "username": "tester"}
        bot.remember_user(self.conn, self.user)
        self.calls.clear()

    def tearDown(self):
        bot.DB_PATH, bot.tg = self.old_db, self.old_tg

    # -- helpers ---------------------------------------------------------
    def markups(self):
        return [kw["reply_markup"] for _, kw in self.calls
                if kw.get("reply_markup", {}).get("inline_keyboard")]

    def buttons(self, markup=None):
        markup = markup or self.markups()[-1]
        return [b for row in markup["inline_keyboard"] for b in row]

    def labels(self, markup=None):
        return [b["text"] for b in self.buttons(markup)]

    def callbacks(self, markup=None):
        return [b.get("callback_data") for b in self.buttons(markup)]

    def texts(self):
        return [kw.get("text", "") for _, kw in self.calls]

    def callback(self, data, user=None):
        user = user or self.user
        bot.handle_callback(self.conn, {
            "id": "cb", "from": user,
            "message": {"chat": {"id": user["id"]}}, "data": data})

    def message(self, text, user=None, **extra):
        user = user or self.user
        msg = {"from": user, "chat": {"id": user["id"], "type": "private"},
               "text": text}
        msg.update(extra)
        bot.handle_message(self.conn, msg)

    def make_order(self, amount=99000):
        plan_id = next(iter(bot.get_plans(self.conn)))
        now = int(self.time.time())
        cur = self.conn.execute(
            "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
            "created_at,updated_at) VALUES(?,?,?,'checkout','purchase',?,?)",
            (self.user["id"], plan_id, amount, now, now))
        self.conn.commit()
        return self.conn.execute("SELECT * FROM orders WHERE id=?",
                                 (cur.lastrowid,)).fetchone()

    # -- tests -----------------------------------------------------------
    def test_lang_toggle_persists_and_menu_english(self):
        bot.main_menu(self.conn, 42, 42)
        self.assertIn("💳 خرید سرویس جدید", self.labels())
        self.assertIn("🌐 English", self.labels())
        self.assertEqual(bot.user_lang(self.conn, 42), "fa")

        self.calls.clear()
        self.callback("lang_toggle")
        row = self.conn.execute(
            "SELECT lang FROM users WHERE telegram_id=42").fetchone()
        self.assertEqual(row["lang"], "en")
        self.assertEqual(bot.user_lang(self.conn, 42), "en")
        self.assertIn("💳 Buy a new service", self.labels())
        self.assertIn("💎 My services", self.labels())
        self.assertIn("🌐 فارسی", self.labels())
        # callbacks unchanged by language
        self.assertIn("buy", self.callbacks())
        self.assertIn("lang_toggle", self.callbacks())
        self.assertTrue(any("Welcome to" in t for t in self.texts()))

        self.calls.clear()
        self.callback("lang_toggle")
        self.assertEqual(bot.user_lang(self.conn, 42), "fa")
        self.assertIn("💳 خرید سرویس جدید", self.labels())

    def test_gift_code_prompt_has_cancel_button(self):
        self.conn.execute(
            "INSERT INTO gift_codes(code,amount,max_uses,used,active) "
            "VALUES('GIFT50',50000,10,0,1)")
        self.conn.commit()
        self.callback("gift_redeem")
        self.assertIn("❌ لغو", self.labels())
        self.assertIn("gift_cancel", self.callbacks())
        self.assertIn("⬅️ بازگشت", self.labels())
        row = self.conn.execute(
            "SELECT action FROM admin_state WHERE telegram_id=42").fetchone()
        self.assertEqual(row["action"], "gift_redeem")

        self.calls.clear()
        self.callback("gift_cancel")
        row = self.conn.execute(
            "SELECT action FROM admin_state WHERE telegram_id=42").fetchone()
        self.assertTrue(row is None or row["action"] is None)
        self.assertTrue(any("ثبت کد هدیه لغو شد" in t for t in self.texts()))
        self.assertIn("💳 خرید سرویس جدید", self.labels())
        gift = self.conn.execute(
            "SELECT used FROM gift_codes WHERE code='GIFT50'").fetchone()
        self.assertEqual(gift["used"], 0)

    def test_miniapp_button_only_with_https_base(self):
        bot.main_menu(self.conn, 42, 42)
        self.assertFalse(any("web_app" in b for b in self.buttons()))

        bot.set_setting(self.conn, "public_base_url",
                        "https://panel.example.com/")
        self.calls.clear()
        bot.main_menu(self.conn, 42, 42)
        web = [b for b in self.buttons() if "web_app" in b]
        self.assertEqual(len(web), 1)
        self.assertEqual(web[0]["text"], "📱 مینی‌اپ فروشگاه")
        self.assertEqual(web[0]["web_app"],
                         {"url": "https://panel.example.com/app"})

        bot.set_setting(self.conn, "public_base_url",
                        "http://panel.example.com")
        self.calls.clear()
        bot.main_menu(self.conn, 42, 42)
        self.assertFalse(any("web_app" in b for b in self.buttons()))

        bot.set_setting(self.conn, "public_base_url",
                        "https://panel.example.com")
        bot.set_setting(self.conn, "miniapp_enabled", "0")
        self.calls.clear()
        bot.main_menu(self.conn, 42, 42)
        self.assertFalse(any("web_app" in b for b in self.buttons()))

    def test_start_payload_buy_creates_order_and_ref_still_works(self):
        bot.set_setting(self.conn, "card_number", "6037991234567890")
        plan_id = next(iter(bot.get_plans(self.conn)))
        self.message(f"/start buy_{plan_id}")
        order = self.conn.execute(
            "SELECT * FROM orders WHERE telegram_id=42").fetchone()
        self.assertIsNotNone(order)
        self.assertEqual(order["plan_id"], plan_id)
        self.assertEqual(order["status"], "checkout")
        self.assertIn(f"pay_card:{order['id']}", self.callbacks())

        other = {"id": 43, "first_name": "o"}
        self.calls.clear()
        self.message("/start ref_42", user=other)
        row = self.conn.execute(
            "SELECT referred_by FROM users WHERE telegram_id=43").fetchone()
        self.assertEqual(row["referred_by"], 42)

        # web_app_data buy routes the same way
        self.calls.clear()
        self.message("", web_app_data={
            "data": json.dumps({"action": "buy", "plan_id": plan_id})})
        count = self.conn.execute(
            "SELECT COUNT(*) c FROM orders WHERE telegram_id=42"
        ).fetchone()["c"]
        self.assertEqual(count, 2)

    def test_zarinpal_button_visibility_and_request_stores_authority(self):
        order = self.make_order()
        bot.show_checkout(self.conn, 42, order)
        self.assertNotIn(f"pay_zarinpal:{order['id']}", self.callbacks())

        bot.set_setting(self.conn, "zarinpal_merchant_id", "merchant-123")
        bot.set_setting(self.conn, "public_base_url",
                        "https://panel.example.com/")
        self.calls.clear()
        bot.show_checkout(self.conn, 42, order)
        self.assertIn("💳 پرداخت آنلاین (زرین‌پال)", self.labels())
        self.assertIn(f"pay_zarinpal:{order['id']}", self.callbacks())

        seen = {}

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({"data": {
                    "code": 100, "authority": "A0000000000000000000000000001"
                }}).encode()

        def fake_urlopen(req, timeout=None):
            seen["url"] = req.full_url
            seen["payload"] = json.loads(req.data.decode())
            seen["timeout"] = timeout
            return FakeResponse()

        original = bot.urllib.request.urlopen
        bot.urllib.request.urlopen = fake_urlopen
        try:
            self.calls.clear()
            self.callback(f"pay_zarinpal:{order['id']}")
        finally:
            bot.urllib.request.urlopen = original

        self.assertEqual(
            seen["url"],
            "https://payment.zarinpal.com/pg/v4/payment/request.json")
        self.assertEqual(seen["payload"]["merchant_id"], "merchant-123")
        self.assertEqual(seen["payload"]["amount"], 99000)
        self.assertEqual(seen["payload"]["currency"], "IRT")
        self.assertEqual(seen["payload"]["callback_url"],
                         "https://panel.example.com/zarinpal/callback")
        self.assertEqual(seen["payload"]["metadata"],
                         {"order_id": order["id"]})
        fresh = self.conn.execute("SELECT * FROM orders WHERE id=?",
                                  (order["id"],)).fetchone()
        self.assertEqual(fresh["payment_authority"],
                         "A0000000000000000000000000001")
        urls = [b.get("url") for b in self.buttons()]
        self.assertIn(
            "https://payment.zarinpal.com/pg/StartPay/"
            "A0000000000000000000000000001", urls)

    def test_renewal_reminders_disabled_and_second_reminder(self):
        now = int(self.time.time())

        def delivered(warned, expires_at):
            cur = self.conn.execute(
                "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
                "expires_at,warned,created_at,updated_at) "
                "VALUES(42,'p1',1000,'delivered','purchase',?,?,?,?)",
                (expires_at, warned, now, now))
            self.conn.commit()
            return cur.lastrowid

        first = delivered(0, now + 2 * 86400)     # <=3 days: 1st reminder
        second = delivered(1, now + 12 * 3600)    # <=1 day: 2nd reminder
        not_yet = delivered(1, now + 2 * 86400)   # warned=1 but >1 day left

        bot.set_setting(self.conn, "renewal_reminders_enabled", "0")
        bot.set_state(self.conn, "last_warn_check", 0)
        self.calls.clear()
        bot.expiry_warnings(self.conn)
        self.assertEqual(self.calls, [])
        warned = {r["id"]: r["warned"] for r in self.conn.execute(
            "SELECT id,warned FROM orders")}
        self.assertEqual(warned[first], 0)
        self.assertEqual(warned[second], 1)

        bot.set_setting(self.conn, "renewal_reminders_enabled", "1")
        bot.set_state(self.conn, "last_warn_check", 0)
        self.calls.clear()
        bot.expiry_warnings(self.conn)
        warned = {r["id"]: r["warned"] for r in self.conn.execute(
            "SELECT id,warned FROM orders")}
        self.assertEqual(warned[first], 1)
        self.assertEqual(warned[second], 2)
        self.assertEqual(warned[not_yet], 1)
        sent = self.texts()
        first_text = [t for t in sent if f"#{first}" in t]
        second_text = [t for t in sent if f"#{second}" in t]
        self.assertTrue(first_text and "کد تخفیف" in first_text[0])
        self.assertTrue(second_text)
        self.assertNotIn("کد تخفیف", second_text[0])


class AuditFixTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        import time
        self.time = time
        self.old_db, self.old_tg = bot.DB_PATH, bot.tg
        bot.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"
        self.conn = bot.db()
        self.calls = []
        bot._RATE_HITS.clear()

        def fake_tg(method, **kw):
            self.calls.append((method, kw))
            return {"ok": True}

        bot.tg = fake_tg
        self.user = {"id": 5001, "first_name": "t", "username": "tester"}
        bot.remember_user(self.conn, self.user)
        self.calls.clear()

    def tearDown(self):
        bot.DB_PATH, bot.tg = self.old_db, self.old_tg
        bot._RATE_HITS.clear()

    def add_user(self, uid, **fields):
        bot.remember_user(self.conn, {"id": uid, "first_name": "u"})
        for key, value in fields.items():
            self.conn.execute(f"UPDATE users SET {key}=? WHERE telegram_id=?",
                              (value, uid))
        self.conn.commit()
        self.calls.clear()

    def make_order(self, uid=5001, amount=100000, status="checkout",
                   kind="purchase", created=None):
        plan_id = next(iter(bot.get_plans(self.conn)))
        now = created or int(self.time.time())
        cur = self.conn.execute(
            "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (uid, plan_id, amount, status, kind, now, now))
        self.conn.commit()
        return self.conn.execute("SELECT * FROM orders WHERE id=?",
                                 (cur.lastrowid,)).fetchone()

    def callback(self, data, user=None):
        user = user or self.user
        bot.handle_callback(self.conn, {
            "id": "cb", "from": user,
            "message": {"chat": {"id": user["id"]}}, "data": data})

    def labels(self):
        out = []
        for _, kw in self.calls:
            markup = kw.get("reply_markup") or {}
            for row in markup.get("inline_keyboard", []):
                out.extend(b["text"] for b in row)
        return out

    def texts(self):
        return [kw.get("text", "") for _, kw in self.calls]

    # settings / rate limits / stars math
    def test_setting_clear_overrides_env_default(self):
        old = bot.SETTING_DEFAULTS.get("card_number", "")
        bot.SETTING_DEFAULTS["card_number"] = "1111222233334444"
        try:
            self.assertEqual(bot.get_setting(self.conn, "card_number"),
                             "1111222233334444")
            bot.set_setting(self.conn, "card_number", "")
            self.assertEqual(bot.get_setting(self.conn, "card_number"), "")
        finally:
            bot.SETTING_DEFAULTS["card_number"] = old

    def test_rate_limited_sliding_window(self):
        self.assertFalse(bot.rate_limited(5001, "x", 2, 60))
        self.assertFalse(bot.rate_limited(5001, "x", 2, 60))
        self.assertTrue(bot.rate_limited(5001, "x", 2, 60))
        self.assertFalse(bot.rate_limited(5002, "x", 2, 60))

    def test_expected_stars_ceiling(self):
        bot.set_setting(self.conn, "stars_rate", "1000000")
        self.assertEqual(bot.expected_stars(self.conn, 1000000), 1)
        self.assertEqual(bot.expected_stars(self.conn, 1000001), 2)
        self.assertEqual(bot.expected_stars(self.conn, 0), 0)

    # payments
    def test_checkout_hides_unconfigured_methods(self):
        bot.set_setting(self.conn, "card_number", "")
        bot.set_setting(self.conn, "crypto_wallet", "")
        bot.set_setting(self.conn, "wallet_enabled", "0")
        order = self.make_order()
        bot.show_checkout(self.conn, 5001, order)
        labels = self.labels()
        self.assertFalse(any("کارت‌به‌کارت" in x for x in labels))
        self.assertFalse(any("کیف پول" in x for x in labels))
        self.assertFalse(any("ارز دیجیتال" in x for x in labels))
        self.assertTrue(any("استارز" in x for x in labels))

    def test_quantity_has_no_bulk_discount(self):
        order = self.make_order()
        for qty in (2, 3, 5):
            self.conn.execute("UPDATE orders SET quantity=? WHERE id=?",
                              (qty, order["id"]))
            self.conn.commit()
            fresh = self.conn.execute("SELECT * FROM orders WHERE id=?",
                                      (order["id"],)).fetchone()
            self.assertEqual(bot.recalc_order_amount(self.conn, fresh)["amount"],
                             99000 * qty)

    def test_pay_wallet_negative_amount_never_credits(self):
        self.conn.execute("UPDATE users SET balance=1000 WHERE telegram_id=5001")
        self.conn.commit()
        order = self.make_order(amount=-5000)
        self.callback(f"pay_wallet:{order['id']}")
        balance = bot.user_row(self.conn, 5001)["balance"]
        self.assertEqual(balance, 1000)

    def test_recalc_discount_over_100_clamped(self):
        self.conn.execute(
            "INSERT INTO discounts(code,percent,max_uses,used,active) "
            "VALUES('BIG',150,0,0,1)")
        order = self.make_order()
        self.conn.execute("UPDATE orders SET discount_code='BIG' WHERE id=?",
                          (order["id"],))
        self.conn.commit()
        fresh = bot.recalc_order_amount(
            self.conn, self.conn.execute("SELECT * FROM orders WHERE id=?",
                                         (order["id"],)).fetchone())
        self.assertGreaterEqual(fresh["amount"], 0)

    def test_zarinpal_requires_https_and_payable_order(self):
        bot.set_setting(self.conn, "zarinpal_merchant_id", "m-1")
        bot.set_setting(self.conn, "public_base_url", "http://shop.example.com")
        self.assertFalse(bot.zarinpal_configured(self.conn))
        bot.set_setting(self.conn, "public_base_url", "https://shop.example.com")
        self.assertTrue(bot.zarinpal_configured(self.conn))
        delivered = self.make_order(status="delivered")
        authority, error = bot.zarinpal_request(self.conn, delivered)
        self.assertIsNone(authority)
        self.assertIn("not payable", error)

    def test_crypto_unknown_key_and_stars_without_charge_id(self):
        bot.set_setting(self.conn, "crypto_wallet", "TXYZ")
        self.assertEqual(bot.crypto_addr(self.conn, "usdt_trc20"), "TXYZ")
        self.assertEqual(bot.crypto_addr(self.conn, "made_up_coin"), "")
        bot.handle_message(self.conn, {
            "from": self.user, "chat": {"id": 5001, "type": "private"},
            "successful_payment": {
                "currency": "XTR", "total_amount": 999,
                "invoice_payload": "wallet:5001:50000"}})
        self.assertEqual(bot.user_row(self.conn, 5001)["balance"] or 0, 0)

    # referral / loyalty / wheel / discounts
    def test_referral_and_points_idempotent_reseller_excluded(self):
        self.add_user(6001)
        self.add_user(6002, referred_by=6001)
        order = self.make_order(uid=6002, status="delivered")
        bot.credit_referral(self.conn, order)
        bot.credit_referral(self.conn, order)
        bot.credit_points(self.conn, order)
        bot.credit_points(self.conn, order)
        self.assertEqual(bot.user_row(self.conn, 6001)["balance"], 10000)
        self.assertEqual(bot.user_row(self.conn, 6001)["referral_earned"], 10000)
        self.assertEqual(bot.user_row(self.conn, 6002)["points"], 10)
        self.add_user(6003, referred_by=6001, is_reseller=1)
        order2 = self.make_order(uid=6003, status="delivered")
        bot.credit_referral(self.conn, order2)
        self.assertEqual(bot.user_row(self.conn, 6001)["balance"], 10000)

    def test_referral_registration_requires_real_referrer(self):
        other = {"id": 5002, "first_name": "o"}
        bot.handle_message(self.conn, {
            "from": other, "chat": {"id": 5002, "type": "private"},
            "text": "/start ref_999999"})
        self.assertIsNone(bot.user_row(self.conn, 5002)["referred_by"])

    def test_discount_owner_bound(self):
        self.conn.execute(
            "INSERT INTO discounts(code,percent,max_uses,used,active,owner_id) "
            "VALUES('OWN10',10,1,0,1,9999)")
        self.conn.commit()
        order = self.make_order()
        bot.handle_user_input(self.conn, 5001, self.user,
                              f"discount:{order['id']}", "OWN10")
        row = self.conn.execute("SELECT * FROM orders WHERE id=?",
                                (order["id"],)).fetchone()
        self.assertIsNone(row["discount_code"])
        self.conn.execute("UPDATE discounts SET owner_id=5001 WHERE code='OWN10'")
        self.conn.commit()
        bot.handle_user_input(self.conn, 5001, self.user,
                              f"discount:{order['id']}", "OWN10")
        row = self.conn.execute("SELECT * FROM orders WHERE id=?",
                                (order["id"],)).fetchone()
        self.assertEqual(row["discount_code"], "OWN10")
        self.assertLess(row["amount"], 100000)

    def test_wheel_once_per_day(self):
        self.callback("wheel")
        row = dict(bot.user_row(self.conn, 5001))
        snapshot = (row["balance"], row["points"],
                    self.conn.execute("SELECT COUNT(*) c FROM discounts").fetchone()["c"])
        self.calls.clear()
        self.callback("wheel")
        row = dict(bot.user_row(self.conn, 5001))
        self.assertEqual(snapshot, (row["balance"], row["points"],
                         self.conn.execute(
                             "SELECT COUNT(*) c FROM discounts").fetchone()["c"]))
        self.assertTrue(any("امروز" in t for t in self.texts()))

    # support / reseller
    def test_support_ticket_report_group_only_and_cap(self):
        bot.set_setting(self.conn, "report_chat_id", "-100123")
        bot.set_setting(self.conn, "report_topic_support", "77")
        bot.handle_user_input(self.conn, 5001, self.user, "support", "مشکل دارم")
        group = [kw for _, kw in self.calls if kw.get("chat_id") == -100123]
        admin = [kw for _, kw in self.calls if kw.get("chat_id") == bot.ADMIN_ID]
        self.assertEqual(len(group), 1)
        self.assertEqual(group[0]["message_thread_id"], 77)
        self.assertEqual(admin, [])
        now = int(self.time.time())
        for _ in range(5):
            self.conn.execute(
                "INSERT INTO tickets(telegram_id,text,created_at) VALUES(5001,'x',?)",
                (now,))
        self.conn.commit()
        before = self.conn.execute("SELECT COUNT(*) c FROM tickets").fetchone()["c"]
        bot.handle_user_input(self.conn, 5001, self.user, "support", "باز هم")
        after = self.conn.execute("SELECT COUNT(*) c FROM tickets").fetchone()["c"]
        self.assertEqual(before, after)

    def test_reseller_request_deduped(self):
        self.callback("reseller_request")
        self.callback("reseller_request")
        notices = [t for t in self.texts() if "درخواست فعال‌سازی نمایندگی" in t]
        self.assertEqual(len(notices), 1)

    # multi-panel
    def test_deleted_panel_no_legacy_fallback(self):
        bot.set_setting(self.conn, "panel_url", "https://legacy.example.com")
        bot.set_setting(self.conn, "panel_username", "admin")
        bot.set_setting(self.conn, "panel_password", "secret")
        bot.set_setting(self.conn, "panel_inbound_id", "2")
        panel = bot.Panel(self.conn, 999999)
        self.assertTrue(panel.explicit_missing)
        self.assertEqual(panel.base, "")
        self.assertFalse(panel.configured)
        with self.assertRaises(RuntimeError):
            panel.login()
        cur = self.conn.execute(
            "INSERT INTO panels(name,url,username,password,inbound_id,active) "
            "VALUES('p','https://x.example.com','a','b',1,0)")
        self.conn.commit()
        self.assertFalse(bot.plan_panel_available(
            self.conn, {"panel_id": cur.lastrowid}))
        self.conn.execute("UPDATE panels SET active=1 WHERE id=?",
                          (cur.lastrowid,))
        self.conn.commit()
        self.assertTrue(bot.plan_panel_available(
            self.conn, {"panel_id": cur.lastrowid}))

    # reports / backup / restore / stale orders
    def test_report_thread_corrupt_and_fallback(self):
        bot.set_setting(self.conn, "report_chat_id", "-100123")
        bot.set_setting(self.conn, "report_topic_sales", "abc")
        self.assertIsNone(bot.report_thread(self.conn, "sales"))
        bot.set_setting(self.conn, "report_topic_sales", "55")
        calls = []

        def flaky(method, **kw):
            calls.append((method, kw))
            if kw.get("message_thread_id"):
                raise RuntimeError("topic deleted")
            return {"ok": True}

        bot.tg = flaky
        bot.report_event(self.conn, "فروش", category="sales")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("message_thread_id", calls[1][1])

    def test_backup_restore_roundtrip_and_invalid(self):
        import sqlite3
        import tempfile
        self.add_user(7777)
        backup = Path(tempfile.mkdtemp()) / "backup.db"
        dest = sqlite3.connect(backup)
        self.conn.backup(dest)
        dest.close()
        self.conn.execute("DELETE FROM users WHERE telegram_id=7777")
        self.conn.commit()
        bot.set_state(self.conn, "offset", 9999)
        counts = bot.restore_db_backup(self.conn, backup)
        self.assertGreaterEqual(counts["users"], 2)
        self.assertIsNotNone(bot.user_row(self.conn, 7777))
        self.assertEqual(bot.get_state(self.conn, "offset"), "9999")
        bad = backup.with_name("bad.db")
        bad.write_text("not a database")
        with self.assertRaises(ValueError):
            bot.restore_db_backup(self.conn, bad)
        self.assertIsNotNone(bot.user_row(self.conn, 7777))

    def test_expire_stale_orders_and_open_cap(self):
        now = int(self.time.time())
        old = self.make_order(created=now - 49 * 3600)
        fresh = self.make_order(created=now)
        bot.set_state(self.conn, "last_stale_expire", 0)
        self.assertEqual(bot.expire_stale_orders(self.conn), 1)
        status = {r["id"]: r["status"] for r in
                  self.conn.execute("SELECT id,status FROM orders")}
        self.assertEqual(status[old["id"]], "cancelled")
        self.assertEqual(status[fresh["id"]], "checkout")
        for _ in range(19):
            self.make_order(created=now)
        self.assertTrue(bot.too_many_open_orders(self.conn, 5001))

    # bilingual / glass
    def test_bilingual_referral_faq_and_glass_memory(self):
        self.conn.execute("UPDATE users SET lang='en' WHERE telegram_id=5001")
        self.conn.commit()
        bot.referral_menu(self.conn, 5001, 5001)
        self.assertTrue(any("Invited:" in t for t in self.texts()))
        self.calls.clear()
        self.callback("faq:connect")
        self.assertTrue(any("To connect" in t for t in self.texts()))
        self.conn.execute("UPDATE users SET lang='fa' WHERE telegram_id=5001")
        self.conn.commit()
        bot.wallet_menu(self.conn, 5001, 5001)
        row = self.conn.execute(
            "SELECT options FROM menu_state WHERE telegram_id=5001").fetchone()
        mapping = json.loads(row["options"])
        self.assertEqual(mapping["⬅️ بازگشت"], "home")


class DeepAuditTests(unittest.TestCase):
    """Regression tests for the 2026-12-16 deep audit of bot.py."""

    def setUp(self):
        import tempfile
        import time
        self.time = time
        self.old_db, self.old_tg = bot.DB_PATH, bot.tg
        self.old_admins = set(bot.ADMIN_IDS)
        bot.DB_PATH = Path(tempfile.mkdtemp()) / "test.db"
        self.conn = bot.db()
        self.calls = []
        bot._RATE_HITS.clear()

        def fake_tg(method, **kw):
            self.calls.append((method, kw))
            if method == "getChatMember":
                return {"status": "restricted", "is_member": True}
            return {"ok": True}

        bot.tg = fake_tg
        self.user = {"id": 5001, "first_name": "t", "username": "tester"}
        bot.remember_user(self.conn, self.user)
        self.calls.clear()

    def tearDown(self):
        bot.DB_PATH, bot.tg = self.old_db, self.old_tg
        bot.ADMIN_IDS.clear()
        bot.ADMIN_IDS.update(self.old_admins)
        bot._RATE_HITS.clear()

    def texts(self):
        return [kw.get("text", "") for _, kw in self.calls]

    def make_order(self, uid=5001, amount=100000, status="checkout",
                   kind="purchase", **fields):
        plan_id = next(iter(bot.get_plans(self.conn)))
        now = int(self.time.time())
        cur = self.conn.execute(
            "INSERT INTO orders(telegram_id,plan_id,amount,status,kind,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (uid, plan_id, amount, status, kind, now, now))
        for key, value in fields.items():
            self.conn.execute(f"UPDATE orders SET {key}=? WHERE id=?",
                              (value, cur.lastrowid))
        self.conn.commit()
        return self.conn.execute("SELECT * FROM orders WHERE id=?",
                                 (cur.lastrowid,)).fetchone()

    def message(self, text=None, user=None, **extra):
        user = user or self.user
        msg = {"from": user, "chat": {"id": user["id"], "type": "private"}}
        if text is not None:
            msg["text"] = text
        msg.update(extra)
        bot.handle_message(self.conn, msg)

    def callback(self, data, user=None, chat_id=None):
        user = user or self.user
        bot.handle_callback(self.conn, {
            "id": "cb", "from": user,
            "message": {"chat": {"id": chat_id or user["id"]}}, "data": data})

    def test_crypto_deleted_address_does_not_revive(self):
        bot.set_setting(self.conn, "crypto_wallet", "LEGACYADDR")
        self.assertEqual(bot.crypto_addr(self.conn, "usdt_trc20"), "LEGACYADDR")
        bot.set_setting(self.conn, "crypto_usdt_trc20", "")
        self.assertEqual(bot.crypto_addr(self.conn, "usdt_trc20"), "")

    def test_channel_gate_restricted_member_passes(self):
        bot.set_setting(self.conn, "channel_username", "mychannel")
        self.assertTrue(bot.channel_gate(self.conn, 5001, 5001))

    def test_card_number_persian_digits_stored_ascii(self):
        bot.handle_admin_input(self.conn, 9001, 9001, "card_number",
                               "۶۰۳۷۹۹۱۲۳۴۵۶۷۸۹۰")
        self.assertEqual(bot.get_setting(self.conn, "card_number"),
                         "6037991234567890")

    def test_discount_readd_clears_owner(self):
        self.conn.execute(
            "INSERT INTO discounts(code,percent,max_uses,used,active,owner_id) "
            "VALUES('RENEWX',10,1,0,1,5001)")
        self.conn.commit()
        bot.handle_admin_input(self.conn, 9001, 9001, "discount_add",
                               "RENEWX | 20 | 5")
        row = self.conn.execute(
            "SELECT owner_id,percent FROM discounts WHERE code='RENEWX'").fetchone()
        self.assertIsNone(row["owner_id"])
        self.assertEqual(row["percent"], 20)

    def test_rename_missing_service_no_false_success(self):
        bot.handle_user_input(self.conn, 5001, self.user, "rename:999", "اسم جدید")
        self.assertFalse(any("تغییر کرد ✅" in t for t in self.texts()))

    def test_config_name_does_not_leak_other_checkout(self):
        bot.remember_user(self.conn, {"id": 6002, "first_name": "o"})
        order = self.make_order(uid=6002, discount_code="SECRET10")
        bot.handle_user_input(self.conn, 5001, self.user,
                              f"config_name:{order['id']}", "اسم")
        self.assertFalse(any("SECRET10" in t for t in self.texts()))
        self.assertFalse(any(f"سفارش #{order['id']}" in t for t in self.texts()))

    def test_stars_wallet_replay_credits_once(self):
        bot.set_setting(self.conn, "stars_rate", "1000")
        payment = {"currency": "XTR", "total_amount": 10,
                   "invoice_payload": "wallet:5001:10000",
                   "telegram_payment_charge_id": "CH_WALLET_1"}
        self.message(successful_payment=payment)
        self.message(successful_payment=payment)
        self.assertEqual(bot.user_row(self.conn, 5001)["balance"], 10000)

    def test_stars_order_replay_never_refunds_delivered(self):
        order = self.make_order(status="delivered", payment_ref="stars:CH_ORD_1")
        payment = {"currency": "XTR", "total_amount": 23,
                   "invoice_payload": f"order:{order['id']}",
                   "telegram_payment_charge_id": "CH_ORD_1"}
        self.message(successful_payment=payment)
        self.assertFalse(any(m == "refundStarPayment" for m, _ in self.calls))

    def test_reject_gateway_paid_order_blocked(self):
        bot.ADMIN_IDS.add(9001)
        order = self.make_order(status="pending_approval", payment_ref="987654")
        self.callback(f"reject:{order['id']}",
                      user={"id": 9001, "first_name": "a"})
        status = self.conn.execute("SELECT status FROM orders WHERE id=?",
                                   (order["id"],)).fetchone()["status"]
        self.assertEqual(status, "pending_approval")

    def test_manual_stock_service_cannot_renew_or_topup(self):
        order = self.make_order(status="delivered", client_email="",
                                expires_at=int(self.time.time()) + 86400)
        self.callback(f"renew:{order['id']}")
        self.assertTrue(any("پیدا نشد" in t for t in self.texts()))
        self.calls.clear()
        bot.set_setting(self.conn, "price_per_gb", "5000")
        before = self.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        self.callback(f"topupgb:{order['id']}:10")
        after = self.conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        self.assertEqual(before, after)

    def test_plain_text_after_home_is_not_a_receipt(self):
        order = self.make_order(status="awaiting_receipt")
        self.conn.execute(
            "INSERT INTO menu_state(telegram_id,options,updated_at) VALUES(?,?,?)",
            (5001, json.dumps({"⬅️ بازگشت": "home"}), int(self.time.time())))
        self.conn.commit()
        self.message("سلام")
        status = self.conn.execute("SELECT status FROM orders WHERE id=?",
                                   (order["id"],)).fetchone()["status"]
        self.assertEqual(status, "awaiting_receipt")
        # On the payment screen the same text IS the receipt note.
        self.conn.execute(
            "UPDATE menu_state SET options=? WHERE telegram_id=5001",
            (json.dumps({"❌ لغو سفارش": f"cancel_order:{order['id']}"}),))
        self.conn.commit()
        self.message("پرداخت کردم")
        status = self.conn.execute("SELECT status FROM orders WHERE id=?",
                                   (order["id"],)).fetchone()["status"]
        self.assertEqual(status, "pending_approval")

    def test_stamp_receipt_label_survives_full_caption(self):
        cb = {"message": {"message_id": 7, "caption": "x" * 1000}}
        self.assertTrue(bot.stamp_receipt(cb, -100, "✅ تأیید و تحویل شد"))
        caption = self.calls[-1][1]["caption"]
        self.assertLessEqual(len(caption), 1000)
        self.assertTrue(caption.endswith("✅ تأیید و تحویل شد"))

    def test_config_link_reality_servernames_xhttp_ipv6(self):
        inbound = {"protocol": "vless", "port": 443,
                   "streamSettings": json.dumps({
                       "network": "tcp", "security": "reality",
                       "realitySettings": {
                           "serverNames": ["www.example.com"],
                           "shortIds": ["", "ab12"],
                           "settings": {"publicKey": "PUB"}}})}
        client = {"id": "11111111-2222-3333-4444-555555555555", "password": "x"}
        link = bot.build_config_link(inbound, client, "2001:db8::1", "u 1")
        self.assertIn("@[2001:db8::1]:443", link)
        self.assertIn("sni=www.example.com", link)
        self.assertIn("sid=ab12", link)
        inbound2 = {"protocol": "vless", "port": 8443,
                    "streamSettings": json.dumps({
                        "network": "xhttp", "security": "tls",
                        "xhttpSettings": {"path": "/xh", "host": "cdn.example.com",
                                          "mode": "auto"},
                        "tlsSettings": {"serverName": "cdn.example.com"}})}
        link2 = bot.build_config_link(inbound2, client, "vpn.example.com", "u2")
        self.assertIn("path=%2Fxh", link2)
        self.assertIn("host=cdn.example.com", link2)
        self.assertIn("mode=auto", link2)

    def test_extend_client_searches_extra_inbound_keeps_unlimited(self):
        panel = bot.Panel.__new__(bot.Panel)
        panel.inbound_id, panel.extra_inbound_ids = 1, [2]
        client = {"id": "uuid-1", "email": "svc", "totalGB": 0,
                  "expiryTime": 0, "enable": True}

        def fake_get_inbound(target=None):
            clients = [client] if target == 2 else []
            return {"settings": json.dumps({"clients": clients})}

        captured = {}

        def fake_request(method, path, payload=None):
            captured["path"], captured["payload"] = path, payload
            return {"success": True}

        panel.get_inbound, panel._request = fake_get_inbound, fake_request
        panel.login = lambda: None
        self.assertTrue(panel.extend_client(
            "svc", 50, int(self.time.time()) + 86400, inbound_id=1))
        self.assertEqual(captured["payload"]["totalGB"], 0)

    def test_add_client_deleted_extra_inbound_still_delivers(self):
        panel = bot.Panel.__new__(bot.Panel)
        panel.base = "https://vpn.example.com"
        panel.config_host, panel.sub_base = "vpn.example.com", ""
        panel.inbound_id, panel.extra_inbound_ids = 1, [99]
        panel.limit_ip, panel.shop_name = 0, "V2Shop"
        panel.login = lambda: None

        def fake_get_inbound(target=None):
            if target == 99:
                raise RuntimeError("inbound gone")
            return {"protocol": "vless", "port": 443, "remark": "main",
                    "streamSettings": json.dumps(
                        {"network": "tcp", "security": "none"})}

        captured = {}

        def fake_request(method, path, payload=None):
            captured["payload"] = payload
            return {"success": True}

        panel.get_inbound, panel._request = fake_get_inbound, fake_request
        link, sub = panel.add_client("svc", 10, 30, 5001)
        self.assertTrue(link.startswith("vless://"))
        self.assertEqual(captured["payload"]["inboundIds"], [1])

    def test_corrupt_periodic_state_does_not_crash(self):
        bot.set_state(self.conn, "last_stale_expire", "junk")
        self.assertIsInstance(bot.expire_stale_orders(self.conn), int)
        bot.set_state(self.conn, "last_cleanup", "junk")
        bot.cleanup_expired(self.conn)  # must not raise

    def test_long_welcome_text_main_menu_ok(self):
        bot.set_setting(self.conn, "welcome_text", "x" * 6000)
        bot.main_menu(self.conn, 5001, 5001)
        self.assertTrue(all(len(t) <= 4096 for t in self.texts()))

    def test_group_callback_cannot_open_admin_screen(self):
        bot.ADMIN_IDS.add(9001)
        self.callback("admin", user={"id": 9001, "first_name": "a"},
                      chat_id=-100123)
        self.assertFalse(any("تنظیمات مدیریت" in t for t in self.texts()))

    def test_wallet_transfer_respects_disabled_wallet(self):
        bot.set_setting(self.conn, "wallet_enabled", "0")
        self.conn.execute("UPDATE users SET balance=100000 WHERE telegram_id=5001")
        bot.remember_user(self.conn, {"id": 6002, "first_name": "o"})
        self.conn.commit()
        bot.handle_user_input(self.conn, 5001, self.user,
                              "wallet_transfer", "6002 50000")
        self.assertEqual(bot.user_row(self.conn, 5001)["balance"], 100000)

    def test_custom_service_plan_ids_unique(self):
        bot.set_setting(self.conn, "price_per_gb", "5000")
        bot.handle_user_input(self.conn, 5001, self.user,
                              "custom_service", "سرویس من | 50 | 30 | 2")
        bot.handle_user_input(self.conn, 5001, self.user,
                              "custom_service", "سرویس من | 50 | 30 | 2")
        plan_ids = [r[0] for r in self.conn.execute(
            "SELECT plan_id FROM orders WHERE plan_id LIKE 'custom_%'")]
        self.assertEqual(len(plan_ids), 2)
        self.assertNotEqual(plan_ids[0], plan_ids[1])

    def test_report_event_returns_false_on_failure(self):
        bot.set_setting(self.conn, "report_chat_id", "-100123")
        bot.tg = lambda method, **kw: (_ for _ in ()).throw(RuntimeError("down"))
        self.assertFalse(bot.report_event(self.conn, "x", category="daily"))

    def test_restore_rejects_wrong_columns(self):
        import sqlite3
        import tempfile
        bad = Path(tempfile.mkdtemp()) / "bad.db"
        src = sqlite3.connect(bad)
        src.executescript(
            "CREATE TABLE users(x); CREATE TABLE orders(x);"
            "CREATE TABLE settings(x); CREATE TABLE plans(x);"
            "CREATE TABLE state(x);")
        src.commit()
        src.close()
        with self.assertRaises(ValueError):
            bot.restore_db_backup(self.conn, bad)
        self.assertIsNotNone(bot.user_row(self.conn, 5001))

    def test_send_long_chunks_within_limit(self):
        bot.send_long(5001, "\n".join("vless://" + "a" * 300 for _ in range(20)))
        self.assertGreater(len(self.calls), 1)
        self.assertTrue(all(len(t) <= 4096 for t in self.texts()))


class Python38CompatTests(unittest.TestCase):
    def test_no_same_quote_inside_fstring(self):
        # Ubuntu 20.04 ships Python 3.8, where reusing the f-string's
        # quote character inside a replacement field is a SyntaxError
        # (only relaxed in 3.12). The installer compiles bot.py with
        # the server python3, so this broke install on 20.04 entirely.
        import re
        root = Path(__file__).resolve().parents[1]
        for name in ("bot.py", "webpanel.py"):
            src = (root / name).read_text(encoding="utf-8")
            self.assertIsNone(re.search(r'f"[^"\n]*\{[^}\n]*"', src),
                              f"{name}: double quote inside f\"...\"")
            self.assertIsNone(re.search(r"f'[^'\n]*\{[^}\n]*'", src),
                              f"{name}: single quote inside f'...'")
