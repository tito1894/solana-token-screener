"""Helius credit meter with a hard daily cap. Every Helius call goes through charge()."""
import sqlite3
import threading
from datetime import datetime, timezone

from . import config


class CreditCapReached(RuntimeError):
    pass


_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
_session = {"credits": 0, "calls": 0}


def _db():
    global _conn
    if _conn is None:
        config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(config.DB_PATH, check_same_thread=False)
        _conn.execute("CREATE TABLE IF NOT EXISTS credit_log (day TEXT PRIMARY KEY, credits INTEGER NOT NULL, calls INTEGER NOT NULL)")
    return _conn


def today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def used_today() -> int:
    row = _db().execute("SELECT credits FROM credit_log WHERE day = ?", (today(),)).fetchone()
    return row[0] if row else 0


def charge(kind: str) -> None:
    """Reserve credits for one call, or raise CreditCapReached before the call is made."""
    if not config.HELIUS_API_KEY:
        return  # public endpoints cost nothing
    cost = config.HELIUS_CREDITS[kind]
    with _lock:
        used = used_today()
        if used + cost > config.DAILY_CREDIT_CAP:
            raise CreditCapReached(f"daily Helius cap reached ({used:,}/{config.DAILY_CREDIT_CAP:,} credits)")
        _db().execute(
            "INSERT INTO credit_log VALUES (?, ?, 1) ON CONFLICT(day) DO UPDATE SET credits = credits + ?, calls = calls + 1",
            (today(), cost, cost))
        _db().commit()
        _session["credits"] += cost
        _session["calls"] += 1


def session_credits() -> int:
    return _session["credits"]


class Meter:
    """Measure credits spent inside a block: `with Meter() as m: ...; m.credits`."""
    def __enter__(self):
        self.start = _session["credits"]
        return self

    def __exit__(self, *exc):
        self.credits = _session["credits"] - self.start

    @property
    def so_far(self):
        return _session["credits"] - self.start


def history(days: int = 14) -> list[tuple]:
    return _db().execute("SELECT day, credits, calls FROM credit_log ORDER BY day DESC LIMIT ?", (days,)).fetchall()
