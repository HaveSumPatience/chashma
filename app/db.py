"""SQLite storage. One short-lived connection per call keeps the worker thread safe."""
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone

from .config import DB_PATH, DEFAULT_MONTHLY_BUDGET_INR

SCHEMA = """
CREATE TABLE IF NOT EXISTS skus (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS creators (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    handle TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL DEFAULT '',
    country TEXT NOT NULL DEFAULT '',
    followers INTEGER,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contracts (
    id INTEGER PRIMARY KEY,
    creator_id INTEGER NOT NULL REFERENCES creators(id),
    sku_id INTEGER NOT NULL REFERENCES skus(id),
    title TEXT NOT NULL,
    raw_text TEXT NOT NULL,
    terms_json TEXT,
    status TEXT NOT NULL DEFAULT 'draft',      -- draft | locked
    content_hash TEXT,
    created_at TEXT NOT NULL,
    locked_at TEXT
);
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    contract_id INTEGER NOT NULL REFERENCES contracts(id),
    status TEXT NOT NULL DEFAULT 'awaiting_ok', -- awaiting_ok | confirmed | cancelled
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY,
    contract_id INTEGER NOT NULL REFERENCES contracts(id),
    batch_id INTEGER REFERENCES batches(id),
    filename TEXT NOT NULL,
    stored_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    link TEXT NOT NULL DEFAULT '',
    caption TEXT NOT NULL DEFAULT '',
    duration_s REAL NOT NULL,
    play_path TEXT,         -- browser-friendly copy when the original codec will not play
    status TEXT NOT NULL,   -- awaiting_ok | queued | checking | checked | failed | skipped
    error TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    video_id INTEGER NOT NULL REFERENCES videos(id),
    cache_key TEXT NOT NULL,      -- video sha256 + contract hash
    model TEXT NOT NULL,
    results_json TEXT NOT NULL,
    frames_json TEXT NOT NULL,
    reused INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY,
    video_id INTEGER NOT NULL REFERENCES videos(id),
    decision TEXT NOT NULL,       -- approved | rejected
    overrides_json TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    decided_by TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY,
    video_id INTEGER NOT NULL UNIQUE REFERENCES videos(id),
    minutes INTEGER NOT NULL,      -- started minutes (shown only)
    seconds INTEGER NOT NULL DEFAULT 0, -- what is billed: Stripe sums seconds and rounds the month total up to a minute
    amount_inr REAL NOT NULL,      -- this check's share: seconds x price / 60
    stripe_status TEXT NOT NULL DEFAULT 'pending',
    meter_identifier TEXT,        -- unique per charge, so Stripe drops only true retries
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contract_reads (
    id INTEGER PRIMARY KEY,
    contract_id INTEGER REFERENCES contracts(id),
    title TEXT NOT NULL DEFAULT '',
    amount_inr REAL NOT NULL,      -- flat fee per AI contract read
    stripe_status TEXT NOT NULL DEFAULT 'pending',
    meter_identifier TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payout_links (
    contract_id INTEGER PRIMARY KEY REFERENCES contracts(id),
    token TEXT NOT NULL UNIQUE,   -- unguessable link the creator opens to see what they are owed
    paid_inr INTEGER NOT NULL DEFAULT 0,
    paid_ref TEXT NOT NULL DEFAULT '',
    paid_at TEXT
);
CREATE TABLE IF NOT EXISTS creator_invoices (
    id INTEGER PRIMARY KEY,
    contract_id INTEGER NOT NULL REFERENCES contracts(id),
    stripe_invoice_id TEXT NOT NULL UNIQUE,
    number TEXT,
    total_inr INTEGER NOT NULL,
    video_ids_json TEXT NOT NULL,   -- the approved videos this invoice covers (never invoiced twice)
    hosted_url TEXT,
    pdf_url TEXT,
    status TEXT NOT NULL DEFAULT 'open',  -- open | paid
    paid_ref TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    paid_at TEXT
);
CREATE TABLE IF NOT EXISTS topups (
    session_id TEXT PRIMARY KEY,  -- Stripe Checkout session: each credit purchase is granted once
    amount_inr INTEGER NOT NULL,
    credit_grant_id TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_events (
    id TEXT PRIMARY KEY,          -- Stripe event id: each event is handled once
    type TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init():
    with connect() as c:
        c.execute("PRAGMA journal_mode = WAL")
        c.executescript(SCHEMA)
        crcols = {r[1] for r in c.execute("PRAGMA table_info(creators)")}
        if "stripe_account_id" not in crcols:
            c.execute("ALTER TABLE creators ADD COLUMN stripe_account_id TEXT")  # creator's own Stripe account (Connect)
        cols = {r[1] for r in c.execute("PRAGMA table_info(videos)")}
        if "play_path" not in cols:
            c.execute("ALTER TABLE videos ADD COLUMN play_path TEXT")
        ucols = {r[1] for r in c.execute("PRAGMA table_info(usage)")}
        if "meter_identifier" not in ucols:
            c.execute("ALTER TABLE usage ADD COLUMN meter_identifier TEXT")
        if "seconds" not in ucols:
            c.execute("ALTER TABLE usage ADD COLUMN seconds INTEGER NOT NULL DEFAULT 0")
            c.execute("UPDATE usage SET seconds = minutes * 60")
        c.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES ('monthly_budget_inr', ?)",
            (str(DEFAULT_MONTHLY_BUDGET_INR),),
        )
        c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('alert_after_videos', '4')")
        import secrets
        c.execute("INSERT OR IGNORE INTO settings(key, value) VALUES ('session_secret', ?)", (secrets.token_hex(32),))


def q(sql: str, args=()) -> list[sqlite3.Row]:
    with connect() as c:
        return c.execute(sql, args).fetchall()


def one(sql: str, args=()):
    with connect() as c:
        return c.execute(sql, args).fetchone()


def run(sql: str, args=()) -> int:
    with connect() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid


def setting(key: str, default: str = "") -> str:
    row = one("SELECT value FROM settings WHERE key = ?", (key,))
    return row["value"] if row else default


def set_setting(key: str, value: str):
    run("INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def month_seconds() -> int:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    row = one("SELECT COALESCE(SUM(seconds), 0) AS s FROM usage WHERE substr(created_at, 1, 7) = ?", (month,))
    return int(row["s"])


def month_videos() -> int:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    return int(one("SELECT COUNT(*) AS n FROM usage WHERE substr(created_at, 1, 7) = ?", (month,))["n"])


def month_contract_reads() -> int:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    return int(one("SELECT COUNT(*) AS n FROM contract_reads WHERE substr(created_at, 1, 7) = ?", (month,))["n"])


def month_spend_inr() -> float:
    from .config import CONTRACT_READ_INR, PRICE_PER_MINUTE_INR
    import math
    # Same sum Stripe bills: the month's seconds rounded up to a whole minute once, plus each contract read.
    return float(math.ceil(month_seconds() / 60) * PRICE_PER_MINUTE_INR + month_contract_reads() * CONTRACT_READ_INR)
