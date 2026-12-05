"""Long-running watcher: live launch feed -> free gates -> staged screening, with a credit cap.

Run with `python cli.py watch`. Stop with Ctrl+C; everything is saved as it goes."""
import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor

from . import config, credits, db, lanes
from .credits import CreditCapReached
from .stream import PUMPPORTAL_WS, Tracker

GATE_EVERY_S = 60
REVIVAL_EVERY_S = 15 * 60
REPORT_EVERY_S = 5 * 60
QUIET_VOLUME_USD = 2_000   # a token with less than this in its last hour is dropped from the watch


class Worker:
    """All blocking work (HTTP, SQLite) runs on one background thread with its own connection."""
    def __init__(self, deep_mode: str, lanes_on: set[str], log=print):
        self.pool = ThreadPoolExecutor(max_workers=1)
        self.conn: sqlite3.Connection | None = None
        self.deep_mode, self.lanes_on, self.log = deep_mode, lanes_on, log
        self.screened: set[str] = set()
        self.counts = {"new": {"gated": 0, "screened": 0, "deep": 0, "gate_checked": 0},
                       "revival": {"gated": 0, "screened": 0, "deep": 0, "gate_checked": 0, "candidates": 0}}
        self.cap_hit = False
        self.logged_fail: set[str] = set()
        self.dex_checked = 0
        self.feed_replies_shown = False

    def _db(self):
        if self.conn is None:
            self.conn = db.connect()
            self.screened = {r[0] for r in self.conn.execute("SELECT mint FROM screenings WHERE lane IN ('new','revival')")}
        return self.conn

    def run(self, fn, *args):
        return asyncio.get_running_loop().run_in_executor(self.pool, fn, *args)

    # ---- jobs (run on the worker thread) ----

    def save_launches(self, rows: list[tuple]) -> None:
        conn = self._db()
        conn.executemany(
            """INSERT INTO launches (mint, symbol, creator, created_at, last_trade_at, trades, volume_sol,
                                     peak_mcap_sol, last_mcap_sol, migrated, gate_passed_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(mint) DO UPDATE SET last_trade_at=excluded.last_trade_at, trades=excluded.trades,
                 volume_sol=excluded.volume_sol, peak_mcap_sol=excluded.peak_mcap_sol,
                 last_mcap_sol=excluded.last_mcap_sol, migrated=excluded.migrated,
                 gate_passed_at=COALESCE(launches.gate_passed_at, excluded.gate_passed_at)""", rows)
        conn.commit()

    def screen(self, mint: str, lane: str, gate: dict, creator: str | None = None) -> None:
        from . import stages
        from .collector import utc
        conn = self._db()
        if mint in self.screened:
            return
        if self.cap_hit:
            self.log(f"  [{lane}] {mint[:8]}… passed the gate but not screened: daily credit cap reached")
            return
        try:
            res = stages.screen_staged(mint, lane, gate, conn=conn, creator=creator, deep_mode=self.deep_mode)
        except CreditCapReached as e:
            self.cap_hit = True
            self.log(f"  {e}. Screening paused until tomorrow (UTC); the feed keeps running.")
            return
        sid = db.save_screening(conn, res, lane=lane)
        self.screened.add(mint)
        self.counts[lane]["screened"] += 1
        if res.get("deep") and "wallets" in res["deep"]:
            self.counts[lane]["deep"] += 1
            conn.execute("INSERT INTO deep_reports VALUES (?,?,?,?)",
                         (mint, time.time(), res["credits_used"], json.dumps(res["deep"], default=str)))
            conn.commit()
        sym = res["snapshot"]["views"].get("market", {}).get("symbol") or "?"
        flags = ", ".join(f["code"] for f in res["rules"]["flags"]) or "none"
        extra = ""
        if res.get("deep") and "summary" in res["deep"]:
            s = res["deep"]["summary"]
            extra = f" | insiders {s['insider_pct']}% snipers/bundlers {s['bundler_sniper_pct']}%"
        self.log(f"  [{lane:<7}] #{sid} {sym[:10]:<10} {res['final_verdict']:<19} stage {res['stage_reached']} "
                 f"{res['credits_used']:>5} cr | {flags}{extra}   ({utc(time.time())[11:]})")

    def gate_lane_a(self, candidates: list[tuple[str, dict, str]]) -> list[tuple[str, dict, str]]:
        passed = []
        for mint, sm, creator in candidates:
            if mint in self.screened:
                continue
            self.counts["new"]["gate_checked"] += 1
            ok, metrics, fails = lanes.check_lane_a(sm, mint)
            if not ok and mint not in self.logged_fail:
                self.logged_fail.add(mint)
                self.log(f"  [new    ] gate fail {mint[:8]}… ({metrics.get('age_min')} min old): {'; '.join(fails)}")
            if ok:
                self.counts["new"]["gated"] += 1
                passed.append((mint, metrics, creator))
        return passed

    def scan_revivals(self) -> None:
        conn = self._db()
        week_ago = time.time() - config.LANE_B["min_age_days"] * 86400
        watch = [r[0] for r in conn.execute(
            "SELECT mint FROM launches WHERE created_at <= ? AND peak_mcap_sol >= 100 "
            "UNION SELECT mint FROM screenings WHERE screened_at <= ?", (week_ago, week_ago))]
        cands = lanes.revival_candidates_from_gt() + lanes.revival_candidates_from_watchlist(watch[:300])
        seen = set()
        for c in cands:
            if c["mint"] in seen or c["mint"] in self.screened:
                continue
            seen.add(c["mint"])
            self.counts["revival"]["candidates"] += 1
            # Cheap pre-filter before any OHLCV call.
            if c.get("volume_24h_usd") and c["volume_1h_usd"] < 2 * c["volume_24h_usd"] / 24:
                continue
            self.counts["revival"]["gate_checked"] += 1
            ok, metrics, _ = lanes.check_lane_b(c)
            if ok:
                self.counts["revival"]["gated"] += 1
                self.screen(c["mint"], "revival", metrics)

    def coverage(self, tracker_stats: dict, tracked: int) -> str:
        conn = self._db()
        used = credits.used_today()
        for lane, c in self.counts.items():
            seen = tracker_stats["launches_seen"] if lane == "new" else c.get("candidates", 0)
            conn.execute("INSERT INTO coverage VALUES (?,?,?,?,?,?,?,?)",
                         (time.time(), lane, seen, tracked if lane == "new" else None, c["gated"], c["screened"],
                          c["deep"], used))
        conn.commit()
        n, r = self.counts["new"], self.counts["revival"]
        return (f"COVERAGE  launches seen {tracker_stats['launches_seen']:,} | following {tracked:,} | "
                f"Lane A gate-checked {n['gate_checked']}, passed {n['gated']}, screened {n['screened']}, deep {n['deep']} | "
                f"Lane B candidates {r['candidates']}, passed {r['gated']}, screened {r['screened']} | "
                f"credits today {used:,}/{config.DAILY_CREDIT_CAP:,}")


async def run(deep_mode: str = "auto", lanes_on: set[str] | None = None, log=print) -> None:
    import websockets

    lanes_on = lanes_on or {"new", "revival"}
    tracker, worker = Tracker(), Worker(deep_mode, lanes_on, log)
    sol = await worker.run(lanes.sol_usd)
    src = lanes.sol_price_sources()
    log("SOL price sources: " + ", ".join(f"{k} ${v:,.2f}" for k, v in src["sources"].items())
        + ("  WARNING: sources disagree by more than 5%" if src["disagree"] else ""))
    log(f"SOL = ${sol:,.2f}. Lanes: {', '.join(sorted(lanes_on))}. Deep stage: {deep_mode}. "
        f"Credit cap {config.DAILY_CREDIT_CAP:,}/day, used so far today {credits.used_today():,}.")

    async def periodic():
        last_gate = last_rev = last_rep = 0.0
        last_tick = time.time()
        while True:
            await asyncio.sleep(5)
            now = time.time()
            if now - last_tick > 60:
                log(f"No activity for {(now - last_tick) / 60:.0f} min (PC asleep?). Data gap logged; tokens get a fresh window.")
                tracker.blind_until = now
            last_tick = now
            if tracker.dirty:
                rows = []
                for mint in list(tracker.dirty):
                    st = tracker.tokens.get(mint)
                    if st:
                        rows.append((st.mint, st.symbol, st.creator, st.created_at, st.last_trade_at or None,
                                     st.total_trades, st.total_volume_sol, st.peak_mcap_sol, st.mcap_sol,
                                     int(st.migrated), now if st.gated else None))
                tracker.dirty.clear()
                if rows:
                    await worker.run(worker.save_launches, rows)
            if "new" in lanes_on and now - last_gate >= GATE_EVERY_S:
                last_gate = now
                tracker.prune(now)
                sol_now = await worker.run(lanes.sol_usd)
                pre = tracker.pregate(sol_now, config.LANE_A, now)
                cands = [(st.mint, m, st.creator) for st, m in pre]
                # Traction check from DexScreener: works even if the feed sends no trades.
                due = tracker.dex_due(now, config.LANE_A["min_age_min"])[:300]
                if due:
                    dex = await worker.run(lanes.dex_batch, [st.mint for st in due])
                    worker.dex_checked += len(due)
                    g = config.LANE_A
                    for st in due:
                        st.last_dex_check = now
                        d = dex.get(st.mint)
                        if not d or (d.get("volume_1h_usd") or 0) < QUIET_VOLUME_USD:
                            if st.total_trades < 40:
                                tracker.drop(st.mint)
                            continue
                        if (d.get("volume_1h_usd") or 0) >= g["min_volume_1h_usd"] * 0.8 and (d.get("trades_1h") or 0) >= g["min_trades_1h"] * 0.8:
                            sm = {"age_min": round((now - st.created_at) / 60, 1), "curve_liquidity_usd": st.curve_sol * sol_now,
                                  "mcap_usd": d.get("mcap_usd"), "volume_1h_usd": d.get("volume_1h_usd"),
                                  "trades_1h": d.get("trades_1h"), "buy_share": d.get("buy_share"),
                                  "migrated": st.migrated or d.get("dex") not in (None, "pumpfun")}
                            if all(c[0] != st.mint for c in cands):
                                cands.append((st.mint, sm, st.creator))
                passed = await worker.run(worker.gate_lane_a, cands)
                for mint, metrics, creator in passed:
                    if mint in tracker.tokens:
                        tracker.tokens[mint].gated = True
                        tracker.dirty.add(mint)
                    await worker.run(worker.screen, mint, "new", metrics, creator)
            if "revival" in lanes_on and now - last_rev >= REVIVAL_EVERY_S:
                last_rev = now
                await worker.run(worker.scan_revivals)
            if now - last_rep >= REPORT_EVERY_S:
                last_rep = now
                log(await worker.run(worker.coverage, dict(tracker.stats), len(tracker.tokens)))
                ts = tracker.stats
                log(f"FEED      trades received {ts['trades_seen']:,} | other messages {ts['other_msgs']} | "
                    f"migrations {ts['migrations_seen']} | DexScreener traction checks {worker.dex_checked:,}")
                if ts["trades_seen"] == 0 and tracker.other_samples and not worker.feed_replies_shown:
                    worker.feed_replies_shown = True
                    log("          feed replies: " + " || ".join(tracker.other_samples[:3]))

    async def feed():
        backoff = 2
        while True:
            try:
                async with websockets.connect(PUMPPORTAL_WS, ping_interval=20, max_size=2**22) as ws:
                    await ws.send(json.dumps({"method": "subscribeNewToken"}))
                    await ws.send(json.dumps({"method": "subscribeMigration"}))
                    if tracker.tokens:  # resubscribe after a reconnect
                        await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": list(tracker.tokens)}))
                    log("Connected to the PumpPortal live feed.")
                    tracker.blind_until = max(tracker.blind_until, time.time())
                    backoff = 2

                    async def flush_subs():
                        while True:
                            await asyncio.sleep(2)
                            if tracker.to_subscribe:
                                keys, tracker.to_subscribe = tracker.to_subscribe, []
                                await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": keys}))
                            if tracker.to_unsubscribe:
                                keys, tracker.to_unsubscribe = tracker.to_unsubscribe, []
                                await ws.send(json.dumps({"method": "unsubscribeTokenTrade", "keys": keys}))

                    flusher = asyncio.create_task(flush_subs())
                    try:
                        async for raw in ws:
                            try:
                                tracker.handle(json.loads(raw))
                            except (ValueError, TypeError):
                                continue
                    finally:
                        flusher.cancel()
            except (OSError, websockets.WebSocketException) as e:
                log(f"Feed disconnected ({e}); reconnecting in {backoff}s")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    tasks = [asyncio.create_task(periodic())]
    if "new" in lanes_on:
        tasks.append(asyncio.create_task(feed()))
    await asyncio.gather(*tasks)
