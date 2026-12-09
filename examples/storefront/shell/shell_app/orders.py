"""The shell owns committed orders across checkout releases."""

import json
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path

from fastapi import HTTPException


class OrderStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id INTEGER PRIMARY KEY,
                    request_key TEXT UNIQUE NOT NULL,
                    cart TEXT NOT NULL,
                    receipt TEXT NOT NULL
                )
            """)

    def place(self, key: str, cart: dict, price: Callable[[], dict]) -> dict:
        encoded = json.dumps(cart, sort_keys=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            def read():
                return db.execute("SELECT id, cart, receipt FROM orders WHERE request_key = ?", (key,)).fetchone()

            row = read()
            if row is None:
                receipt = json.dumps(price())
                db.execute(
                    "INSERT INTO orders (request_key, cart, receipt) VALUES (?, ?, ?) "
                    "ON CONFLICT(request_key) DO NOTHING", (key, encoded, receipt),
                )
                row = read()
            order_id, original_cart, original_receipt = row
            if original_cart != encoded:
                raise HTTPException(status_code=409, detail="Idempotency key already belongs to a different cart")
            return {"order_id": order_id, **json.loads(original_receipt)}
