"""Personal price notifications. Standard library only; no orders or exchange keys."""
import asyncio
import json
import logging
import os
import random
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from market import FeedError, SYMBOLS, fetch_price, price_value
from storage import Store

HELP = (
    "Криптоуведомления: Bybit Spot, цены в USDT. Это не торговля и не совет купить или продать.\n\n"
    "/prices — цены BTC, ETH, SOL\n"
    "/alert BTC выше 100000 — сообщить при цене от 100000 USDT\n"
    "/alert ETH ниже 2500 — сообщить при цене до 2500 USDT\n"
    "/alerts — ваши правила (до трёх)\n"
    "/remove 1 — удалить правило №1\n"
    "/pause и /resume — приостановить и продолжить\n"
    "/test — тестовое сообщение\n"
    "/status — состояние\n\n"
    "Проверяем примерно раз в минуту. Краткое касание между проверками можно пропустить. "
    "Правило одноразовое; время пересечения не известно, показываем время проверки."
)
MENU = {"keyboard": [[{"text": "Цены"}, {"text": "Уведомления"}], [{"text": "Статус"}, {"text": "Помощь"}]], "resize_keyboard": True}


class TelegramError(Exception):
    def __init__(self, code=0, retry_after=60):
        super().__init__("Ошибка доставки Telegram")
        self.code, self.retry_after = code, retry_after


class Telegram:
    def __init__(self, token):
        self.url = f"https://api.telegram.org/bot{token}/"

    def call(self, method, **body):
        request = urllib.request.Request(self.url + method, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=35) as response:
                data = json.loads(response.read(2_000_000))
        except urllib.error.HTTPError as error:
            try:
                data = json.loads(error.read(65536))
            except (ValueError, OSError):
                data = {}
            raise TelegramError(error.code, data.get("parameters", {}).get("retry_after", 60)) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            # Never log request URLs: they contain BOT_TOKEN.
            raise TelegramError() from None
        if not data.get("ok"):
            raise TelegramError(data.get("error_code", 0), data.get("parameters", {}).get("retry_after", 60))
        return data["result"]

    async def send(self, chat_id, text):
        return await asyncio.to_thread(self.call, "sendMessage", chat_id=int(chat_id), text=text, reply_markup=MENU)


def utc(stamp):
    return datetime.fromtimestamp(float(stamp), timezone.utc).strftime("%d.%m %H:%M UTC")


def authorized(store, message):
    return message.get("chat", {}).get("type") == "private" and str(message.get("from", {}).get("id", "")) == store.get("owner", "unclaimed")

def bind_owner(store, raw):
    if not raw:
        return
    if not raw.isascii() or not raw.isdigit() or not 0 < int(raw) <= 2**53 - 1:
        raise RuntimeError("OWNER_ID должен быть положительным Telegram ID.")
    if not store.claim(int(raw)):
        raise RuntimeError("OWNER_ID не совпадает с сохранённым владельцем. Данные не изменены.")


def reply(store, message, update_id, now):
    text = message.get("text", "").strip()
    parts = text.split()
    command = parts[0].split("@")[0] if parts else ""
    if message.get("chat", {}).get("type") != "private":
        return None
    if command == "/start":
        sender = message.get("from", {}).get("id")
        if sender is None or not store.claim(sender):
            return "Это личный бот другого владельца."
        logging.info("milestone=owner_started")
        return "Вы владелец. Начните с /prices, затем задайте правило /alert.\n\n" + HELP
    if not authorized(store, message):
        return "Это личный бот. Настройки доступны только владельцу."
    if command in ("/help", "Помощь"):
        return HELP
    if command in ("/prices", "Цены"):
        lines = ["Bybit Spot · USDT"]
        for symbol in SYMBOLS:
            try:
                value = store.quote(symbol, now)
                row = store.db.execute("SELECT checked FROM quotes WHERE symbol=?", (symbol,)).fetchone()
                lines.append(f"{symbol}: {value:f} · проверка {utc(row[0])}")
            except ValueError:
                lines.append(f"{symbol}: свежих данных пока нет")
        return "\n".join(lines)
    if command == "/alert":
        if len(parts) != 4:
            return "Например: /alert BTC выше 100000\nМонеты: BTC, ETH, SOL. До трёх правил; цены в USDT."
        direction = {"выше": "above", "ниже": "below", "above": "above", "below": "below"}.get(parts[2].lower(), "")
        try:
            rule_id = store.add(parts[1].upper(), direction, price_value(parts[3]), update_id, now)
        except ValueError as error:
            return str(error)
        logging.info("milestone=alert_configured")
        return f"Правило №{rule_id}: {parts[1].upper()} {parts[2]} {parts[3]} USDT. Проверка раз в минуту, одно уведомление.\n/alerts — список; /test — проверить доставку."
    if command in ("/alerts", "Уведомления"):
        rows = store.rules()
        return "\n".join(f"№{r['id']}: {r['symbol']} {'выше' if r['direction'] == 'above' else 'ниже'} {r['target']} USDT" + (" · ждёт доставки" if r["state"] == "pending" else "") for r in rows) or "Правил пока нет. Например: /alert BTC выше 100000"
    if command == "/remove":
        if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or len(parts[1]) > 12:
            return "Например: /remove 1. Номера — в /alerts."
        return "Правило удалено." if store.remove(int(parts[1])) else "Такого активного правила нет."
    if command in ("/pause", "/resume"):
        store.put("paused", "1" if command == "/pause" else "0")
        return "Уведомления на паузе." if command == "/pause" else "Уведомления включены. При следующей проверке оценим текущую цену, не историю за время паузы."
    if command == "/test":
        logging.info("milestone=test_requested")
        return "Тест: сообщения доходят в этот чат. Это проверка доставки, не срабатывание ценового правила."
    if command in ("/status", "Статус"):
        expired = store.db.execute("SELECT count(*) FROM alerts WHERE state='expired'").fetchone()[0]
        return (
            f"Bybit Spot · BTC/ETH/SOL · USDT\nПроверка раз в минуту\n"
            f"Режим: {'пауза' if store.get('paused') == '1' else 'включён'}\n"
            f"Правил: {len(store.rules())}/3\n"
            f"Источник: {store.get('feed_status', 'ожидаем первую проверку')}\n"
            f"Недоставленных истёкших уведомлений: {expired}\n"
            f"Последняя доставка: {store.get('last_delivery', 'ещё не было')}"
        )
    return "Команды и примеры — /help."


async def poll(telegram, store):
    while True:
        try:
            updates = await asyncio.to_thread(telegram.call, "getUpdates", offset=int(store.get("offset", "0")), timeout=25, allowed_updates=["message"])
            for update in updates:
                message = update.get("message", {})
                answer = reply(store, message, update["update_id"], time.time())
                if answer:
                    try:
                        await telegram.send(message["chat"]["id"], answer)
                        if message.get("text", "").split("@")[0].strip() == "/test" and authorized(store, message):
                            store.put("last_delivery", "тест принят Telegram · " + utc(time.time()))
                            logging.info("milestone=test_delivered")
                    except TelegramError as error:
                        logging.warning("command_reply_failed code=%s", error.code)
                store.put("offset", update["update_id"] + 1)
        except TelegramError as error:
            if error.code in (401, 409):
                raise RuntimeError(f"Telegram polling stopped: {error.code}") from None
            logging.warning("polling_unavailable code=%s", error.code)
            await asyncio.sleep(max(5, min(600, error.retry_after)))


async def deliver(telegram, store):
    for row in store.pending(time.time()):
        text = (
            f"Правило №{row['id']}: {row['symbol']} {'выше' if row['direction'] == 'above' else 'ниже'} "
            f"{row['target']} USDT.\nЦена при проверке: {row['actual']} USDT.\n"
            f"Bybit Spot · {utc(row['triggered'])}\n"
            "Порог выполнен при проверке; точное время пересечения неизвестно. Правило завершено."
        )
        try:
            await telegram.send(store.get("owner"), text)
            store.sent(row["id"])
            logging.info("milestone=alert_delivered")
        except TelegramError as error:
            delay = max(error.retry_after, min(600, 30 * 2 ** min(row["attempts"], 4)))
            store.failed(row["id"], time.time(), delay, permanent=error.code in (400, 403))
            logging.warning("alert_delivery_failed code=%s", error.code)


async def monitor(telegram, store):
    await asyncio.sleep(random.uniform(0, 10))
    while True:
        now = time.time()
        if store.get("owner") and store.get("paused") != "1" and now >= float(store.get("feed_retry_at", "0")):
            try:
                # Fetch all before updating state: partial failure never looks like a full refresh.
                prices = {}
                for symbol in SYMBOLS:
                    prices[symbol] = await asyncio.to_thread(fetch_price, symbol)
                    await asyncio.sleep(random.uniform(0.2, 0.8))
                for symbol, value in prices.items():
                    store.sample(symbol, value, time.time())
                store.put("feed_status", "проверено " + utc(time.time()))
                store.put("feed_failures", 0)
            except FeedError as error:
                failures = int(store.get("feed_failures", "0")) + 1
                store.put("feed_failures", failures)
                store.put("feed_retry_at", time.time() + max(error.cooldown, min(600, 60 * 2 ** min(failures - 1, 3))))
                store.put("feed_status", str(error))
                logging.warning("market_unavailable cooldown=%s", error.cooldown)
        if store.get("paused") != "1" and store.get("owner"):
            await deliver(telegram, store)
        store.prune()
        await asyncio.sleep(60 + random.uniform(0, 5))


async def main():
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Задайте BOT_TOKEN в переменных окружения.")
    store = Store(Path(os.environ.get("DATA_DIR", "/data")) / "prices.db")
    bind_owner(store, os.environ.get("OWNER_ID", ""))
    telegram = Telegram(token)
    tasks = [asyncio.create_task(poll(telegram, store)), asyncio.create_task(monitor(telegram, store))]
    try:
        # A dead background loop must fail visibly, never leave a silently inert bot.
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        store.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
