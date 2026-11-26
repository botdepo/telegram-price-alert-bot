"""Small persistent state. All calls run on the asyncio main thread."""
import sqlite3
from decimal import Decimal
from pathlib import Path

from market import SYMBOLS, price_value


class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS quotes (symbol TEXT PRIMARY KEY, price TEXT NOT NULL, checked REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, command_id INTEGER UNIQUE,
                symbol TEXT NOT NULL, direction TEXT NOT NULL, target TEXT NOT NULL,
                state TEXT NOT NULL DEFAULT 'active', triggered REAL, actual TEXT,
                retry_at REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0
            );
        """)

    def get(self, key, default=""):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def put(self, key, value):
        with self.db:
            self.db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    def claim(self, user_id):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO settings VALUES ('owner',?)", (str(user_id),))
        return self.get("owner") == str(user_id)

    def quote(self, symbol, now):
        row = self.db.execute("SELECT * FROM quotes WHERE symbol=?", (symbol,)).fetchone()
        if not row or not 0 <= now - row["checked"] <= 180:
            raise ValueError("Свежей цены пока нет. Подождите минуту и проверьте /status.")
        return Decimal(row["price"])

    def rules(self):
        return self.db.execute("SELECT * FROM alerts WHERE state IN ('active','pending') ORDER BY id").fetchall()

    def add(self, symbol, direction, target, command_id, now):
        if symbol not in SYMBOLS or direction not in ("above", "below"):
            raise ValueError("Например: /alert BTC выше 100000. Монеты: BTC, ETH, SOL.")
        target = price_value(str(target))
        existing = self.db.execute("SELECT id FROM alerts WHERE command_id=?", (command_id,)).fetchone()
        if existing:
            return existing[0]
        if len(self.rules()) >= 3:
            raise ValueError("Можно до трёх правил. Удалите лишнее: /remove номер.")
        current = self.quote(symbol, now)
        if (direction == "above" and current >= target) or (direction == "below" and current <= target):
            raise ValueError("Этот порог уже выполнен. Выберите другую цену; /test проверит доставку.")
        with self.db:
            row = self.db.execute("INSERT INTO alerts(command_id,symbol,direction,target) VALUES (?,?,?,?)", (command_id, symbol, direction, str(target)))
        return row.lastrowid

    def sample(self, symbol, value, now):
        value = price_value(str(value))
        with self.db:
            self.db.execute("INSERT INTO quotes VALUES (?,?,?) ON CONFLICT(symbol) DO UPDATE SET price=excluded.price,checked=excluded.checked", (symbol, str(value), now))
            for row in self.rules():
                if row["symbol"] != symbol or row["state"] != "active":
                    continue
                target = Decimal(row["target"])
                if (row["direction"] == "above" and value >= target) or (row["direction"] == "below" and value <= target):
                    self.db.execute("UPDATE alerts SET state='pending',actual=?,triggered=? WHERE id=? AND state='active'", (str(value), now, row["id"]))

    def pending(self, now):
        with self.db:
            self.db.execute("UPDATE alerts SET state='expired' WHERE state='pending' AND triggered < ?", (now - 900,))
        return self.db.execute("SELECT * FROM alerts WHERE state='pending' AND retry_at <= ? ORDER BY id", (now,)).fetchall()

    def sent(self, rule_id):
        with self.db:
            self.db.execute("UPDATE alerts SET state='sent' WHERE id=?", (rule_id,))
        self.put("last_delivery", "ok")
        self.prune()

    def failed(self, rule_id, now, delay, permanent=False):
        with self.db:
            self.db.execute("UPDATE alerts SET state=?,attempts=attempts+1,retry_at=? WHERE id=?", ("failed" if permanent else "pending", now + delay, rule_id))
        self.put("last_delivery", "Не доставлено. /test — проверить, не заблокирован ли бот.")

    def remove(self, rule_id):
        with self.db:
            changed = self.db.execute("UPDATE alerts SET state='removed' WHERE id=? AND state IN ('active','pending')", (rule_id,)).rowcount
        self.prune()
        return bool(changed)

    def prune(self):
        with self.db:
            self.db.execute("DELETE FROM alerts WHERE state NOT IN ('active','pending') AND id NOT IN (SELECT id FROM alerts ORDER BY id DESC LIMIT 100)")

    def close(self):
        self.db.close()
