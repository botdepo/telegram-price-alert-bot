"""Public Bybit Spot prices; no private endpoints, credentials or trading."""
import json
import time
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation

SYMBOLS = ("BTC", "ETH", "SOL")


class FeedError(Exception):
    def __init__(self, message, cooldown=60):
        super().__init__(message)
        self.cooldown = cooldown


def price_value(raw):
    if not isinstance(raw, str) or len(raw) > 28:
        raise ValueError("Укажите положительную цену, например 95000 или 2500,50.")
    try:
        value = Decimal(raw.replace(",", "."))
    except InvalidOperation:
        raise ValueError("Цена должна быть числом.") from None
    if not value.is_finite() or value <= 0 or value > Decimal("1e12") or value.as_tuple().exponent < -8:
        raise ValueError("Цена: больше нуля, до 1 трлн USDT, не более 8 знаков после запятой.")
    return value


def parse_quote(data, symbol, now):
    if not isinstance(data, dict) or data.get("retCode") != 0:
        code = data.get("retCode") if isinstance(data, dict) else None
        raise FeedError("Биржа ограничила запросы." if code == 10006 else "Биржа вернула ошибку.", 600 if code == 10006 else 60)
    try:
        stamp = int(data["time"]) / 1000
        rows = data["result"]["list"]
        if abs(now - stamp) > 180 or len(rows) != 1 or rows[0]["symbol"] != symbol + "USDT":
            raise ValueError()
        return price_value(rows[0]["lastPrice"])
    except (KeyError, TypeError, ValueError, OverflowError):
        raise FeedError("Биржа вернула неполные или устаревшие данные.") from None


def fetch_price(symbol):
    if symbol not in SYMBOLS:
        raise ValueError("Поддерживаются BTC, ETH и SOL.")
    url = "https://api.bybit.com/v5/market/tickers?category=spot&symbol=" + symbol + "USDT"
    request = urllib.request.Request(url, headers={"User-Agent": "botdepo-price-alerts/1"})
    try:
        # Refuse redirects rather than silently changing the market-data source.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        with urllib.request.build_opener(NoRedirect).open(request, timeout=10) as response:
            raw = response.read(65537)
        if len(raw) > 65536:
            raise FeedError("Ответ биржи слишком большой.")
        return parse_quote(json.loads(raw), symbol, time.time())
    except urllib.error.HTTPError as error:
        if error.code in (403, 451):
            raise FeedError("Доступ к бирже ограничен. Проверьте доступность и регион; обход блокировки не выполняется.", 600) from None
        if error.code == 429:
            raise FeedError("Лимит запросов биржи. Повторим не раньше чем через 10 минут.", 600) from None
        raise FeedError("Биржа временно недоступна.") from None
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, UnicodeError):
        raise FeedError("Не удалось получить цену. Попробуем позже.") from None
