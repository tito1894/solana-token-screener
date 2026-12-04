"""Staged screening for the watch pipeline, cheapest checks first.

Stage 1 (free): lane gate, done before this module is called.
Stage 2 (cheap, ~20-40 Helius credits): authorities first, with an early exit if the token is
         clearly 'avoid'; then holders, fresh wallets, deployer, RugCheck. Lane B adds revival
         checks (did the dev leave, who is buying the surge: ~110 credits).
Stage 3 (expensive, ~1,100+ credits): deep holder profiling, only for stage-2 survivors and
         only if today's credit budget allows. Wallet histories are cached for 24h.

The rule engine is the same one used everywhere, so verdicts stay comparable."""
import json
import time

from . import config, credits, deep, rules
from .collector import TokenCollector
from .credits import CreditCapReached, Meter
from .http import HttpError
from .sources import helius

DEEP_CREDIT_ESTIMATE = 11 * 100  # 10 wallets + deployer, 1 page each


def deployer_history(conn, creator: str | None) -> dict:
    """Prior launches by this wallet among the launches we've seen on the live feed (free)."""
    if not creator or conn is None:
        return {"known": False}
    now = time.time()
    rows = conn.execute("SELECT * FROM launches WHERE creator = ?", (creator,)).fetchall()
    died = [r for r in rows if (r["last_mcap_sol"] or 0) < 35 and now - (r["last_trade_at"] or r["created_at"]) > 3600
            and now - r["created_at"] > 3600]
    return {
        "known": True,
        "launches_seen": len(rows),
        "died": len(died),
        "best_peak_mcap_sol": max([r["peak_mcap_sol"] or 0 for r in rows] or [0]),
        "note": "counted from launches seen since the watcher started, not the wallet's full history",
    }


def revival_checks(col: TokenCollector, hist_fn=helius.address_transactions) -> dict:
    """Did the original dev leave or dump, and who is buying the surge?"""
    out = {}
    dep = col.deployer()
    if dep.get("address"):
        sigs = col.rpc.get_signatures(dep["address"], limit=1)
        last = sigs[0].get("blockTime") if sigs else None
        out["dev_holds_pct"] = dep.get("deployer_holds_pct")
        out["dev_last_active_days"] = round((col.now - last) / 86400, 1) if last else None
        out["dev_left"] = bool(out["dev_last_active_days"] is not None and out["dev_last_active_days"] > 3
                               and (dep.get("deployer_holds_pct") or 0) < 1)
    txs = hist_fn(col.mint, limit=100)
    buys = {}
    for tx in txs:
        if (tx.get("timestamp") or 0) < col.now - 3600:
            continue
        trader = tx.get("feePayer")
        if trader and deep.token_delta(tx, trader, col.mint) > 0:
            sol = -deep.sol_delta(tx, trader)
            if sol > 0:
                buys[trader] = buys.get(trader, 0) + sol
    total = sum(buys.values())
    top = sorted(buys.items(), key=lambda kv: -kv[1])[:10]
    fresh = 0
    for wallet, _ in top:
        sigs = col.rpc.get_signatures(wallet, limit=100)
        times = [s["blockTime"] for s in sigs if s.get("blockTime")]
        if len(sigs) < config.FRESH_WALLET_MAX_TXS and times and col.now - min(times) < config.FRESH_WALLET_MAX_AGE_DAYS * 86400:
            fresh += 1
    holders = {w["owner"] for w in col.holders().get("top_wallets", [])}
    out.update({
        "surge_buyers_1h": len(buys),
        "surge_buy_sol_1h": round(total, 2),
        "top5_buyer_share": round(sum(v for _, v in top[:5]) / total, 2) if total else None,
        "top_buyers_fresh": f"{fresh}/{len(top)}",
        "top_buyers_in_top10_holders": sum(1 for w, _ in top if w in holders),
        "note": "based on the last 100 transactions on the token",
    })
    return out


class CachedHistory:
    """Wallet history with a 24h cache in SQLite, so re-checks don't spend credits twice."""
    def __init__(self, conn):
        self.conn = conn
        self.hits = 0

    def __call__(self, address: str, max_pages: int = 1):
        row = self.conn.execute("SELECT * FROM wallet_cache WHERE address = ? AND pages >= ? ORDER BY fetched_at DESC LIMIT 1",
                                (address, max_pages)).fetchone()
        if row and time.time() - row["fetched_at"] < config.WALLET_CACHE_HOURS * 3600:
            self.hits += 1
            return json.loads(row["txs_json"]), bool(row["complete"])
        txs, complete = helius.wallet_history(address, max_pages=max_pages)
        self.conn.execute("INSERT OR REPLACE INTO wallet_cache VALUES (?,?,?,?,?)",
                          (address, max_pages, time.time(), json.dumps(txs), int(complete)))
        self.conn.commit()
        return txs, complete


def screen_staged(mint: str, lane: str, gate: dict, conn=None, creator: str | None = None, deep_mode: str = "auto",
                  collector: TokenCollector | None = None, revival_fn=revival_checks, deep_hist=None) -> dict:
    col = collector or TokenCollector(mint)
    stage = 2
    with Meter() as meter:
        col.market()  # free
        auth = col.authorities()
        early_exit = bool(auth.get("mint_authority_active") or auth.get("freeze_authority_active"))
        if early_exit:
            for key in ("holders", "fresh_wallets", "deployer"):
                col._cache[key] = {"error": "skipped: early exit on an active mint/freeze authority"}
            col.rugcheck()  # free
        else:
            col.collect_all()
            if lane == "revival":
                try:
                    col._cache["revival"] = revival_fn(col)
                except (HttpError, CreditCapReached) as e:
                    col._cache["revival"] = {"error": str(e)}
        dep_addr = creator or (col._cache.get("deployer") or {}).get("address")  # stream creator is authoritative
        col._cache["deployer_history"] = deployer_history(conn, dep_addr)
        snap = col.snapshot()
        rules_result = rules.evaluate(snap["views"])

        deep_report = None
        budget_left = config.DAILY_CREDIT_CAP - credits.used_today()
        if (deep_mode == "always" or (deep_mode == "auto" and rules_result["verdict"] != "avoid")) and not early_exit:
            if not config.HELIUS_API_KEY:
                deep_report = {"skipped": "no Helius key"}
            elif budget_left < DEEP_CREDIT_ESTIMATE + 200:
                deep_report = {"skipped": f"credit budget ({budget_left:,} left today)"}
            else:
                try:
                    deep_report = deep.analyze(mint, max_pages=config.DEEP_PAGES_AUTO, collector=col,
                                               hist=deep_hist or CachedHistory(conn), progress=lambda *_: None)
                    stage = 3
                except (HttpError, CreditCapReached) as e:
                    deep_report = {"skipped": str(e)}
        snap = col.snapshot()
    return {
        "mint": mint, "snapshot": snap, "rules": rules_result, "agent": None, "agent_error": None,
        "final_verdict": rules_result["verdict"], "override_note": None, "cost_usd": 0.0,
        "credits_used": meter.credits, "stage_reached": stage, "early_exit": early_exit,
        "gate": gate, "deep": deep_report, "lane": lane,
    }
