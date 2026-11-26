import asyncio
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from main import Telegram, TelegramError, bind_owner, deliver, reply
from market import FeedError, fetch_price, parse_quote, price_value
from storage import Store


def message(text, user=1, private=True):
    return {"text": text, "from": {"id": user}, "chat": {"id": user, "type": "private" if private else "group"}}


class PriceTests(unittest.TestCase):
    def test_decimal_validation(self):
        self.assertEqual(price_value("2500,50"), Decimal("2500.50"))
        for raw in ["NaN", "Infinity", "-1", "0", "1e50", "0.000000001", "abc", "1" * 100]:
            with self.assertRaises(ValueError):
                price_value(raw)

    def test_response_validation(self):
        data = {"retCode": 0, "time": 1000000, "result": {"list": [{"symbol": "BTCUSDT", "lastPrice": "100"}]}}
        self.assertEqual(parse_quote(data, "BTC", 1000), Decimal("100"))
        for payload in [None, {}, {"retCode": 10006}, {**data, "time": 0}, {**data, "result": {"list": []}}]:
            with self.assertRaises(FeedError):
                parse_quote(payload, "BTC", 1000)

    def test_public_request_does_not_accept_user_urls_or_redirects(self):
        with self.assertRaises(ValueError):
            fetch_price("https://example.com")
        data = b'{"retCode":0,"time":1000000,"result":{"list":[{"symbol":"BTCUSDT","lastPrice":"100"}]}}'
        response = MagicMock()
        response.__enter__.return_value.read.return_value = data
        opener = MagicMock()
        opener.open.return_value = response
        with patch("market.urllib.request.build_opener", return_value=opener), patch("market.time.time", return_value=1000):
            self.assertEqual(fetch_price("BTC"), Decimal("100"))
        request = opener.open.call_args.args[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, "https://api.bybit.com/v5/market/tickers?category=spot&symbol=BTCUSDT")
        self.assertNotIn("Authorization", request.headers)

    def test_telegram_requires_successful_response(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok":false,"error_code":429,"parameters":{"retry_after":90}}'
        with patch("main.urllib.request.urlopen", return_value=response):
            with self.assertRaises(TelegramError) as caught:
                Telegram("test-only").call("sendMessage", chat_id=1, text="test")
        self.assertEqual(caught.exception.retry_after, 90)
        self.assertNotIn("test-only", str(caught.exception))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "prices.db"
        self.store = Store(self.path)
        self.store.claim(1)
        self.store.sample("BTC", Decimal("100"), 1000)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_owner_and_private_only(self):
        self.assertIsNone(reply(self.store, message("/start", 2, False), 1, 1000))
        self.assertIn("личный бот", reply(self.store, message("/start", 2), 2, 1000))
        self.assertIn("владельцу", reply(self.store, message("/alerts", 2), 3, 1000))
        self.assertEqual(self.store.get("owner"), "1")

    def test_first_private_claim(self):
        other = Store(Path(self.tmp.name) / "other.db")
        try:
            reply(other, message("/start", 2, False), 1, 1000)
            self.assertEqual(other.get("owner"), "")
            reply(other, message("/start", 3), 2, 1000)
            self.assertEqual(other.get("owner"), "3")
        finally:
            other.close()

    def test_owner_can_be_bound_before_first_start(self):
        fresh = Store(Path(self.tmp.name) / "bound.db")
        try:
            bind_owner(fresh, "1")
            self.assertIn("другого владельца", reply(fresh, message("/start", 2), 1, 1000))
            self.assertIn("Вы владелец", reply(fresh, message("/start", 1), 2, 1000))
            self.assertEqual(fresh.get("owner"), "1")
        finally:
            fresh.close()
        bind_owner(self.store, "1")
        with self.assertRaises(RuntimeError):
            bind_owner(self.store, "2")
        for raw in ["0", "-1", "abc", "9" * 30]:
            with self.assertRaises(RuntimeError):
                bind_owner(self.store, raw)
        self.assertEqual(self.store.get("owner"), "1")

    def test_alert_is_one_shot_and_persistent(self):
        rule = self.store.add("BTC", "above", "110", 1, 1000)
        self.assertEqual(self.store.add("BTC", "above", "110", 1, 1000), rule)
        self.store.sample("BTC", Decimal("110"), 1060)
        self.store.sample("BTC", Decimal("120"), 1120)
        self.assertEqual(len(self.store.pending(1120)), 1)
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get("owner"), "1")
        self.assertEqual(self.store.pending(1120)[0]["actual"], "110")
        self.store.sent(rule)
        self.assertEqual(len(self.store.pending(1120)), 0)

    def test_validation_and_cap(self):
        for symbol, direction, target in [("BAD", "above", "100"), ("BTC", "oops", "100"), ("BTC", "above", "90")]:
            with self.assertRaises(ValueError):
                self.store.add(symbol, direction, target, 1, 1000)
        for index in range(3):
            self.store.add("BTC", "above", str(110 + index), index + 10, 1000)
        with self.assertRaises(ValueError):
            self.store.add("BTC", "above", "200", 20, 1000)
        self.assertTrue(self.store.remove(1))
        self.store.add("BTC", "above", "200", 20, 1000)
        with self.assertRaises(ValueError):
            self.store.add("BTC", "above", "300", 30, 1400)

    def test_delivery_failure_retry_and_expiry(self):
        rule = self.store.add("BTC", "above", "110", 1, 1000)
        self.store.sample("BTC", Decimal("110"), 1060)
        self.store.failed(rule, 1060, 60)
        self.assertEqual(len(self.store.pending(1061)), 0)
        self.assertEqual(len(self.store.pending(1120)), 1)
        self.assertEqual(len(self.store.pending(2000)), 0)
        self.assertIn("истёкших уведомлений: 1", reply(self.store, message("/status"), 2, 2000))

    def test_below_equal_and_stale_baseline(self):
        rule = self.store.add("BTC", "below", "90", 1, 1000)
        self.store.sample("BTC", Decimal("95"), 1060)
        self.assertEqual(len(self.store.pending(1060)), 0)
        self.store.sample("BTC", Decimal("90"), 1120)
        self.assertEqual(self.store.pending(1120)[0]["id"], rule)
        with self.assertRaises(ValueError):
            self.store.add("BTC", "above", "150", 3, 1400)

    def test_pause_cooldown_and_history_survive_restart(self):
        self.store.put("paused", "1")
        self.store.put("feed_retry_at", "5000")
        for number in range(120):
            rule = self.store.add("BTC", "above", "110", number, 1000)
            self.store.remove(rule)
        self.store.close()
        self.store = Store(self.path)
        self.assertEqual(self.store.get("paused"), "1")
        self.assertEqual(self.store.get("feed_retry_at"), "5000")
        self.assertLessEqual(self.store.db.execute("SELECT count(*) FROM alerts").fetchone()[0], 100)

    def test_commands(self):
        self.assertIn("Правило №", reply(self.store, message("/alert BTC выше 110"), 1, 1000))
        self.assertIn("№1", reply(self.store, message("/alerts"), 2, 1000))
        self.assertIn("паузе", reply(self.store, message("/pause"), 3, 1000))
        self.assertEqual(self.store.get("paused"), "1")
        reply(self.store, message("/resume"), 4, 1000)
        self.assertEqual(self.store.get("paused"), "0")
        self.assertIn("удалено", reply(self.store, message("/remove 1"), 5, 1000))
        self.assertIn("Тест", reply(self.store, message("/test"), 6, 1000))


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_send_is_not_marked_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "prices.db")
            try:
                import time
                now = time.time()
                store.claim(1)
                store.sample("BTC", Decimal("100"), now)
                rule = store.add("BTC", "above", "110", 1, now)
                store.sample("BTC", Decimal("120"), now)
                telegram = AsyncMock()
                telegram.send.side_effect = TelegramError(429, 60)
                await deliver(telegram, store)
                self.assertEqual(store.rules()[0]["state"], "pending")
                store.db.execute("UPDATE alerts SET retry_at=0 WHERE id=?", (rule,))
                store.db.commit()
                telegram.send.side_effect = None
                await deliver(telegram, store)
                self.assertEqual(len(store.rules()), 0)
                await deliver(telegram, store)
                self.assertEqual(telegram.send.await_count, 2)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
