import sqlite3
import os
import time
PATH = os.getenv("DB_PATH", "/tmp/shop.db")
DELAY = float(os.getenv("DB_DELAY_SECOND", "0.3"))

def _connect():
    conn = sqlite3.connect(PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init():
    conn = _connect()
    with conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS products (id INTEGER PRIMARY KEY, name TEXT, price REAL)"
        )
        conn.executemany(
            "INSERT OR IGNORE INTO products VALUES (?, ?, ?)",
            [(i, f"Product {i}", i*10.0) for i in range(1,101)],
        )
    conn.close()

def get_product(product_id: int):
    time.sleep(DELAY)
    conn = _connect()
    row = conn.execute("SELECT * FROM products WHERE id = ?", (product_id,)).fetchone()
    conn.close()
    return dict(row) if row else None

def set_price(product_id: int, price: float) -> bool:
    conn = _connect()
    with conn:
        changed = conn.execute(
            "UPDATE products SET price = ? WHERE id = ?", (price, product_id)
        ).rowcount
    conn.close()
    return changed > 0