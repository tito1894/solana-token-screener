"""Deep holder profiling for one token (on demand; not used by the rules or the evaluation).

For each of the top-10 holder wallets, from its parsed Helius transaction history:
  - funding source: who sent its first SOL (deployer? same funder as other holders?)
  - entry: when it got this token relative to launch, and how (bought vs transferred in)
  - position on this token: SOL spent, SOL received, current value, approximate PnL
  - trading record in the history window: tokens traded, closed positions, win rate, realized PnL
  - a type label: insider (dev-linked), bundler, sniper, cluster, fresh wallet, bot, seasoned trader, regular

Limits, stated in the output: only the last N*100 transactions are read, PnL counts SOL-quoted
swaps only (not USDC), and "insider" is an inference from on-chain links, not proof.
"""
import time
from collections import defaultdict

from . import config
from .collector import TokenCollector
from .http import HttpError
from .sources import dexscreener, helius

WSOL = "So11111111111111111111111111111111111111112"
STABLES = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
MIN_FUNDING_SOL = 0.01
SNIPE_WINDOW_S = 30
SEASONED_MIN_TOKENS = 15


def sol_delta(tx: dict, wallet: str) -> float:
    """Net SOL change for the wallet in this tx (native + wrapped SOL), in SOL."""
    native = None
    for acct in tx.get("accountData") or []:
        if acct.get("account") == wallet:
            native = (acct.get("nativeBalanceChange") or 0) / 1e9
            break
    if native is None:
        native = sum((t.get("amount") or 0) for t in tx.get("nativeTransfers") or [] if t.get("toUserAccount") == wallet)
        native -= sum((t.get("amount") or 0) for t in tx.get("nativeTransfers") or [] if t.get("fromUserAccount") == wallet)
        native /= 1e9
    wsol = token_delta(tx, wallet, WSOL)
    return native + wsol


def token_delta(tx: dict, wallet: str, mint: str) -> float:
    d = 0.0
    for t in tx.get("tokenTransfers") or []:
        if t.get("mint") != mint:
            continue
        amt = float(t.get("tokenAmount") or 0)
        if t.get("toUserAccount") == wallet:
            d += amt
        if t.get("fromUserAccount") == wallet:
            d -= amt
    return d


def mints_touched(tx: dict, wallet: str) -> set[str]:
    return {
        t["mint"] for t in tx.get("tokenTransfers") or []
        if t.get("mint") and t["mint"] != WSOL and wallet in (t.get("toUserAccount"), t.get("fromUserAccount"))
    }


def trading_record(txs: list[dict], wallet: str) -> dict:
    """Per-token SOL flows from swaps, then realized PnL over closed positions."""
    pos = defaultdict(lambda: {"spent": 0.0, "received": 0.0, "bought": 0.0, "sold": 0.0, "first_ts": None})
    for tx in txs:
        mints = mints_touched(tx, wallet)
        if len(mints) != 1 or mints & STABLES:
            continue  # multi-token or stablecoin-quoted: can't attribute SOL cleanly
        mint = next(iter(mints))
        tok, sol = token_delta(tx, wallet, mint), sol_delta(tx, wallet)
        p = pos[mint]
        ts = tx.get("timestamp")
        if ts and (p["first_ts"] is None or ts < p["first_ts"]):
            p["first_ts"] = ts
        if tok > 0 and sol < 0:
            p["bought"] += tok
            p["spent"] += -sol
        elif tok < 0 and sol > 0:
            p["sold"] += -tok
            p["received"] += sol
    closed = {m: p for m, p in pos.items() if p["bought"] > 0 and p["sold"] >= 0.9 * p["bought"]}
    pnls = [p["received"] - p["spent"] for p in closed.values()]
    return {
        "positions": dict(pos),
        "tokens_traded": sum(1 for p in pos.values() if p["bought"] > 0),
        "closed_positions": len(closed),
        "win_rate": sum(x > 0 for x in pnls) / len(pnls) if pnls else None,
        "realized_pnl_sol": round(sum(pnls), 3) if pnls else 0.0,
    }


def funding_source(txs_newest_first: list[dict], wallet: str, reached_start: bool) -> dict:
    if not reached_start:
        return {"funder": None, "note": "history longer than the window; funder unknown"}
    for tx in reversed(txs_newest_first):  # oldest first
        for t in tx.get("nativeTransfers") or []:
            if t.get("toUserAccount") == wallet and (t.get("amount") or 0) / 1e9 >= MIN_FUNDING_SOL:
                return {"funder": t.get("fromUserAccount"), "amount_sol": round(t["amount"] / 1e9, 3),
                        "timestamp": tx.get("timestamp")}
    return {"funder": None, "note": "no SOL funding transfer found"}


def token_entry(txs: list[dict], wallet: str, mint: str) -> dict | None:
    """First time the wallet received this token, and whether it bought or was sent it."""
    for tx in reversed(txs):
        d = token_delta(tx, wallet, mint)
        if d > 0:
            sol = sol_delta(tx, wallet)
            senders = {t.get("fromUserAccount") for t in tx.get("tokenTransfers") or []
                       if t.get("mint") == mint and t.get("toUserAccount") == wallet}
            return {"timestamp": tx.get("timestamp"), "slot": tx.get("slot"), "amount": d,
                    "how": "bought" if sol < 0 or tx.get("type") == "SWAP" else "transferred in",
                    "sol_spent": round(-sol, 4) if sol < 0 else 0.0,
                    "from": next(iter(senders - {None}), None), "source": tx.get("source")}
    return None


def launch_time(col: TokenCollector) -> float | None:
    """Oldest transaction on the mint (up to 5 pages back), else DEX pair creation."""
    try:
        before, oldest = None, None
        for _ in range(5):
            page = col.rpc.get_signatures(col.mint, limit=1000, before=before)
            if not page:
                break
            oldest = page[-1]
            if len(page) < 1000:
                return oldest.get("blockTime")
            before = oldest["signature"]
    except HttpError:
        pass
    created = col.market().get("pair_created_at_ms")
    return created / 1000 if created else None


def classify(w: dict) -> tuple[str, list[str]]:
    tags = []
    if w.get("dev_linked"):
        tags.append("insider (dev-linked)")
    if w.get("same_block_bundle"):
        tags.append("bundler")
    if w.get("sniper"):
        tags.append("sniper")
    if w.get("shared_funder_with"):
        tags.append("cluster")
    if w.get("fresh"):
        tags.append("fresh wallet")
    if w.get("bot_like"):
        tags.append("bot-like")
    if (w.get("record") or {}).get("tokens_traded", 0) >= SEASONED_MIN_TOKENS:
        tags.append("seasoned trader")
    return (tags[0] if tags else "regular holder"), tags


def analyze(mint: str, max_pages: int = 3, collector: TokenCollector | None = None, hist=helius.wallet_history,
            dex=dexscreener, progress=print) -> dict:
    col = collector or TokenCollector(mint)
    market, holders, deployer = col.market(), col.holders(), col.deployer()
    if "error" in holders:
        raise HttpError(f"holder data unavailable: {holders['error']}")
    dep = deployer.get("address")
    launch = launch_time(col)
    decimals = col.authorities().get("decimals") or 0
    supply = (col.authorities().get("supply_raw") or 0) / 10 ** decimals if decimals is not None else 0

    price_sol = None
    try:
        pair = dex.main_pair(mint)
        if pair and (pair.get("quoteToken") or {}).get("address") == WSOL and pair.get("priceNative"):
            price_sol = float(pair["priceNative"])
    except HttpError:
        pass

    wallets = []
    for i, h in enumerate(holders.get("top_wallets", []), 1):
        owner = h["owner"]
        progress(f"  [{i}/{len(holders['top_wallets'])}] reading history of {owner[:6]}…{owner[-4:]}")
        w = {"rank": i, "owner": owner, "pct": h["pct"], "is_deployer": owner == dep}
        try:
            txs, complete = hist(owner, max_pages=max_pages)
        except HttpError as e:
            w["error"] = str(e)
            wallets.append(w)
            continue
        times = [t["timestamp"] for t in txs if t.get("timestamp")]
        w["txs_read"] = len(txs)
        w["history_complete"] = complete
        w["age_days"] = round((col.now - min(times)) / 86400, 2) if times and complete else None
        span_days = (max(times) - min(times)) / 86400 if len(times) > 1 else None
        w["bot_like"] = bool(not complete and span_days is not None and span_days < 1)
        w["fresh"] = bool(complete and len(txs) <= config.FRESH_WALLET_MAX_TXS and (w["age_days"] or 99) <= config.FRESH_WALLET_MAX_AGE_DAYS)
        w["funding"] = funding_source(txs, owner, complete)
        w["entry"] = token_entry(txs, owner, mint)
        w["record"] = trading_record(txs, owner)
        this = w["record"]["positions"].get(mint, {"spent": 0.0, "received": 0.0})
        held_tokens = supply * h["pct"] / 100
        value = held_tokens * price_sol if price_sol is not None else None
        w["position"] = {
            "sol_spent": round(this["spent"], 4), "sol_received": round(this["received"], 4),
            "holding_value_sol": round(value, 4) if value is not None else None,
            "pnl_sol": round(value + this["received"] - this["spent"], 4) if value is not None and this["spent"] else None,
        }
        w["record"].pop("positions")
        e = w["entry"]
        w["sniper"] = bool(e and launch and e["timestamp"] and e["timestamp"] - launch <= SNIPE_WINDOW_S and e["how"] == "bought")
        w["entry_seconds_after_launch"] = (e["timestamp"] - launch) if e and launch and e.get("timestamp") else None
        wallets.append(w)

    # Cross-wallet links.
    by_funder = defaultdict(list)
    for w in wallets:
        f = (w.get("funding") or {}).get("funder")
        if f:
            by_funder[f].append(w["rank"])
    dep_funder = None
    if dep:
        try:
            dtx, dcomplete = hist(dep, max_pages=1)
            dep_funder = funding_source(dtx, dep, dcomplete).get("funder")
        except HttpError:
            pass
    by_slot = defaultdict(list)
    for w in wallets:
        e = w.get("entry")
        if e and e.get("slot") and e["how"] == "bought":
            by_slot[e["slot"]].append(w["rank"])
    for w in wallets:
        f = (w.get("funding") or {}).get("funder")
        e = w.get("entry") or {}
        w["shared_funder_with"] = [r for r in by_funder.get(f, []) if r != w["rank"]] if f else []
        w["dev_linked"] = bool(
            w.get("is_deployer")
            or (dep and f == dep)
            or (dep_funder and f == dep_funder)
            or (dep and e.get("how") == "transferred in" and e.get("from") == dep)
        )
        w["same_block_bundle"] = bool(e.get("slot") and len(by_slot.get(e["slot"], [])) >= 3)
        w["type"], w["tags"] = classify(w)

    def share(pred):
        return round(sum(w["pct"] for w in wallets if pred(w)), 2)

    summary = {
        "insider_pct": share(lambda w: w.get("dev_linked")),
        "bundler_sniper_pct": share(lambda w: w.get("same_block_bundle") or w.get("sniper")),
        "cluster_pct": share(lambda w: w.get("shared_funder_with")),
        "seasoned_pct": share(lambda w: "seasoned trader" in w.get("tags", [])),
        "clusters": {f: ranks for f, ranks in by_funder.items() if len(ranks) >= 2},
        "deployer": dep, "deployer_funder": dep_funder,
        "launch_time": launch, "price_sol": price_sol, "pages_per_wallet": max_pages,
    }
    return {"mint": mint, "symbol": market.get("symbol"), "analyzed_at": time.time(), "wallets": wallets, "summary": summary}


def _short(a):
    return f"{a[:6]}…{a[-4:]}" if a else "n/a"


def format_deep(rep: dict) -> str:
    s = rep["summary"]
    out = ["=" * 78, f"DEEP HOLDER ANALYSIS  {rep['symbol'] or '?'}  {rep['mint']}", "=" * 78]
    out.append(f"Likely insiders (dev-linked): {s['insider_pct']}% of supply   "
               f"Snipers/bundlers: {s['bundler_sniper_pct']}%   Shared-funder clusters: {s['cluster_pct']}%   "
               f"Seasoned traders: {s['seasoned_pct']}%")
    out.append(f"Deployer {_short(s['deployer'])} funded by {_short(s['deployer_funder'])}")
    for funder, ranks in s["clusters"].items():
        tag = " (= deployer)" if funder == s["deployer"] else " (= deployer's funder)" if funder == s["deployer_funder"] else ""
        out.append(f"Cluster: holders #{', #'.join(map(str, ranks))} were all funded by {_short(funder)}{tag}")
    out.append("")
    for w in rep["wallets"]:
        out.append(f"#{w['rank']:<2} {_short(w['owner'])}  {w['pct']:.2f}%   TYPE: {w.get('type', 'n/a').upper()}"
                   + (f"   tags: {', '.join(w['tags'])}" if w.get("tags") and len(w["tags"]) > 1 else ""))
        if w.get("error"):
            out.append(f"     error: {w['error'][:100]}")
            continue
        f = w.get("funding") or {}
        fund = f"funded by {_short(f['funder'])} ({f['amount_sol']} SOL)" if f.get("funder") else (f.get("note") or "")
        age = f"{w['age_days']}d old" if w.get("age_days") is not None else "older than window"
        out.append(f"     wallet: {age}, {w['txs_read']}{'' if w['history_complete'] else '+'} txs, {fund}")
        e = w.get("entry")
        if e:
            after = w.get("entry_seconds_after_launch")
            when = "n/a" if after is None else f"{after:.0f}s" if after < 3600 else f"{after / 3600:.1f}h"
            src = f" from {_short(e['from'])}" if e["how"] == "transferred in" else f" for {e['sol_spent']} SOL via {e.get('source') or '?'}"
            out.append(f"     entry: {e['how']}{src}, {when} after launch")
        else:
            out.append("     entry: not in the history window")
        p = w["position"]
        pnl = "n/a" if p["pnl_sol"] is None else f"{p['pnl_sol']:+.3f} SOL"
        out.append(f"     this token: spent {p['sol_spent']} SOL, sold for {p['sol_received']} SOL, "
                   f"holding worth {p['holding_value_sol'] if p['holding_value_sol'] is not None else 'n/a'} SOL, PnL {pnl}")
        r = w["record"]
        wr = "n/a" if r["win_rate"] is None else f"{100 * r['win_rate']:.0f}%"
        out.append(f"     track record (window): {r['tokens_traded']} tokens bought, {r['closed_positions']} closed, "
                   f"win rate {wr}, realized PnL {r['realized_pnl_sol']:+.2f} SOL")
    out += ["", f"Limits: last {s['pages_per_wallet'] * 100} txs per wallet; PnL counts SOL-quoted swaps only and is "
            "approximate; 'insider' means on-chain links to the deployer, not proof.", "=" * 78]
    return "\n".join(out)
