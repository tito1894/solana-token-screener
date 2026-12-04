"""SQLite storage. Plain SQL, so moving to Postgres means changing the connection only."""
import json
import sqlite3
import time
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS screenings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    mint            TEXT NOT NULL,
    symbol          TEXT,
    screened_at     REAL NOT NULL,          -- unix seconds; the decision time
    price_usd       REAL,                   -- price at decision time
    liquidity_usd   REAL,
    rules_verdict   TEXT NOT NULL,
    rules_score     INTEGER NOT NULL,
    agent_verdict   TEXT,                   -- raw model verdict (NULL if agent not run)
    agent_score     INTEGER,
    final_verdict   TEXT NOT NULL,          -- agent verdict after code guardrails, else rules
    override_note   TEXT,
    agent_confidence TEXT,
    agent_summary   TEXT,
    agent_tool_calls INTEGER,
    cost_usd        REAL,
    flags_json      TEXT,
    agent_json      TEXT,
    snapshot_json   TEXT                    -- everything the decision was based on
);
CREATE INDEX IF NOT EXISTS ix_screenings_mint ON screenings(mint);

CREATE TABLE IF NOT EXISTS outcomes (
    screening_id    INTEGER NOT NULL REFERENCES screenings(id),
    horizon_hours   REAL NOT NULL,
    checked_at      REAL NOT NULL,
    price_usd       REAL,
    liquidity_usd   REAL,
    return_pct      REAL,
    rugged          INTEGER NOT NULL,       -- 1 = rugged/dead at horizon
    PRIMARY KEY (screening_id, horizon_hours)
);
"""


def connect(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def save_screening(conn, result: dict) -> int:
    m = result["snapshot"]["views"].get("market", {})
    agent = result.get("agent") or {}
    v = agent.get("verdict") or {}
    cur = conn.execute(
        """INSERT INTO screenings (mint, symbol, screened_at, price_usd, liquidity_usd, rules_verdict, rules_score,
           agent_verdict, agent_score, final_verdict, override_note, agent_confidence, agent_summary,
           agent_tool_calls, cost_usd, flags_json, agent_json, snapshot_json)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            result["mint"], m.get("symbol"), result["snapshot"]["taken_at"], m.get("price_usd"), m.get("liquidity_usd"),
            result["rules"]["verdict"], result["rules"]["risk_score"],
            v.get("verdict"), v.get("risk_score"), result["final_verdict"], result.get("override_note"),
            v.get("confidence"), v.get("summary"), agent.get("tool_calls"), result.get("cost_usd"),
            json.dumps(result["rules"]["flags"]), json.dumps(agent, default=str),
            json.dumps(result["snapshot"], default=str),
        ),
    )
    conn.commit()
    return cur.lastrowid


def pending_outcomes(conn, horizon_hours: float) -> list[sqlite3.Row]:
    cutoff = time.time() - horizon_hours * 3600
    return conn.execute(
        """SELECT s.* FROM screenings s
           WHERE s.screened_at <= ?
             AND NOT EXISTS (SELECT 1 FROM outcomes o WHERE o.screening_id = s.id AND o.horizon_hours = ?)""",
        (cutoff, horizon_hours),
    ).fetchall()


def save_outcome(conn, screening_id: int, horizon: float, price, liq, ret, rugged: bool) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO outcomes VALUES (?,?,?,?,?,?,?)",
        (screening_id, horizon, time.time(), price, liq, ret, int(rugged)),
    )
    conn.commit()


def labelled(conn, horizon_hours: float) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT s.*, o.rugged, o.return_pct, o.liquidity_usd AS liq_after
           FROM screenings s JOIN outcomes o ON o.screening_id = s.id
           WHERE o.horizon_hours = ?""",
        (horizon_hours,),
    ).fetchall()
