"""Database layer. Uses Postgres on Render (DATABASE_URL) and SQLite locally."""
import os
import sqlite3
import threading

DATABASE_URL = os.environ.get("DATABASE_URL", "")
IS_PG = DATABASE_URL.startswith("postgres")

if IS_PG:
    import psycopg
    from psycopg.rows import dict_row

_local = threading.local()

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id {PK},
    label TEXT,
    email TEXT NOT NULL,
    imap_host TEXT NOT NULL,
    imap_port INTEGER NOT NULL DEFAULT 993,
    password_enc TEXT NOT NULL,
    folder TEXT NOT NULL DEFAULT 'INBOX',
    last_scan_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id {PK},
    retailer TEXT NOT NULL,
    order_number TEXT NOT NULL,
    order_date TEXT,
    account_email TEXT,
    recipient TEXT,
    subtotal REAL,
    total REAL,
    source TEXT NOT NULL DEFAULT 'email',
    created_at TEXT NOT NULL,
    UNIQUE (retailer, order_number)
);
CREATE TABLE IF NOT EXISTS items (
    id {PK},
    order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    qty INTEGER NOT NULL DEFAULT 1,
    unit_price REAL,
    unit_cost REAL,
    image_url TEXT,
    qty_shipped INTEGER NOT NULL DEFAULT 0,
    qty_delivered INTEGER NOT NULL DEFAULT 0,
    qty_cancelled INTEGER NOT NULL DEFAULT 0,
    qty_stocked INTEGER NOT NULL DEFAULT 0,
    shipped_at TEXT,
    delivered_at TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    id {PK},
    pkey TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    image_url TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lots (
    id {PK},
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    item_id INTEGER REFERENCES items(id) ON DELETE SET NULL,
    qty_in INTEGER NOT NULL,
    qty_remaining INTEGER NOT NULL,
    unit_cost REAL NOT NULL DEFAULT 0,
    retailer TEXT,
    acquired_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sales (
    id {PK},
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    qty INTEGER NOT NULL,
    sale_total REAL NOT NULL,
    cost_total REAL NOT NULL,
    note TEXT,
    sold_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sale_lots (
    id {PK},
    sale_id INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    lot_id INTEGER NOT NULL REFERENCES lots(id) ON DELETE CASCADE,
    qty INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS processed_messages (
    message_key TEXT PRIMARY KEY,
    account_id INTEGER,
    kind TEXT,
    retailer TEXT,
    order_number TEXT,
    subject TEXT,
    processed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS shares (
    id {PK},
    token TEXT NOT NULL UNIQUE,
    label TEXT,
    show_prices INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);
"""


def _connect():
    if IS_PG:
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
    else:
        path = os.environ.get("SQLITE_PATH", os.path.join(os.path.dirname(__file__), "..", "tracker.db"))
        conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
    return conn


def conn():
    c = getattr(_local, "conn", None)
    if c is None or (IS_PG and c.closed):
        c = _connect()
        _local.conn = c
    return c


def _sql(q):
    return q.replace("?", "%s") if IS_PG else q


def _row(r):
    if r is None:
        return None
    return dict(r)


def _reset():
    try:
        _local.conn.close()
    except Exception:
        pass
    _local.conn = None


def _execute(sql, args):
    c = conn()
    try:
        return c.execute(_sql(sql), args)
    except Exception as e:
        # Render can drop idle Postgres connections; reconnect once if nothing is pending.
        if IS_PG and isinstance(e, psycopg.OperationalError):
            _reset()
            return conn().execute(_sql(sql), args)
        raise


def q(sql, args=()):
    """Run a query and return all rows as dicts."""
    c = conn()
    try:
        cur = _execute(sql, args)
        rows = cur.fetchall() if cur.description else []
        return [_row(r) for r in rows]
    except Exception:
        c.rollback()
        raise


def one(sql, args=()):
    rows = q(sql, args)
    return rows[0] if rows else None


def ex(sql, args=()):
    """Execute a statement. If it has RETURNING id, return that id."""
    c = conn()
    try:
        cur = _execute(sql, args)
        if cur.description:
            r = cur.fetchone()
            return _row(r)["id"] if r else None
        return None
    except Exception:
        c.rollback()
        raise


def commit():
    conn().commit()


def rollback():
    try:
        conn().rollback()
    except Exception:
        _reset()


def init():
    pk = "SERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
    schema = SCHEMA.replace("{PK}", pk)
    if IS_PG:
        schema = schema.replace(" REAL", " DOUBLE PRECISION")  # exact-enough money math
    c = conn()
    for stmt in schema.split(";"):
        if stmt.strip():
            c.execute(stmt)
    c.commit()


def kv_get(k, default=None):
    r = one("SELECT v FROM kv WHERE k = ?", (k,))
    return r["v"] if r else default


def kv_set(k, v):
    if IS_PG:
        ex("INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v", (k, v))
    else:
        ex("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (k, v))
