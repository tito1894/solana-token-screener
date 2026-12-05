"""Free gates (stage 1) for the two lanes. No Helius credits are spent here.

Lane A, new launches: stream metrics from PumpPortal, confirmed with DexScreener.
Lane B, revivals/CTOs: tokens at least 7 days old whose last-hour volume is a multiple of
their 7-day average hourly volume. Candidates come from GeckoTerminal's busiest pools and
from our own watchlist (every token we've seen before), re-checked cheaply."""
import time
from datetime import datetime

from . import config
from .http import HttpError, get_json
from .sources import dexscreener

GT = "https://api.geckoterminal.com/api/v2"
WSOL = "So11111111111111111111111111111111111111112"
QUOTES = {WSOL, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}

_sol_price = {"usd": None, "at": 0.0}


def sol_usd() -> float:
    """SOL price from DexScreener's deepest SOL/USDC pair, refreshed every 10 minutes."""
    if _sol_price["usd"] and time.time() - _sol_price["at"] < 600:
        return _sol_price["usd"]
    prices = {}
    try:
        pairs = [p for p in dexscreener.get_pairs(WSOL)
                 if p.get("baseToken", {}).get("address") == WSOL and p.get("quoteToken", {}).get("symbol") in ("USDC", "USDT")]
        best = max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)
        prices["dexscreener"] = float(best["priceUsd"])
    except (HttpError, ValueError, KeyError):
        pass
    try:
        data = get_json(f"{GT}/simple/networks/solana/token_price/{WSOL}")
        prices["geckoterminal"] = float(data["data"]["attributes"]["token_prices"][WSOL])
    except (HttpError, ValueError, KeyError, TypeError):
        pass
    if prices:
        vals = sorted(prices.values())
        _sol_price.update(usd=vals[len(vals) // 2] if len(vals) > 1 else vals[0], at=time.time(), sources=prices,
                          disagree=len(vals) > 1 and vals[-1] / vals[0] > 1.05)
    elif not _sol_price["usd"]:
        _sol_price.update(usd=150.0, sources={"fallback": 150.0})  # so gating still works; reported at startup
    return _sol_price["usd"]


def sol_price_sources() -> dict:
    return {"sources": _sol_price.get("sources", {}), "disagree": _sol_price.get("disagree", False)}


def _pair_metrics(pair: dict | None) -> dict:
    if not pair:
        return {}
    h1 = (pair.get("txns") or {}).get("h1") or {}
    b, s = h1.get("buys") or 0, h1.get("sells") or 0
    return {
        "dex": pair.get("dexId"),
        "liquidity_usd": (pair.get("liquidity") or {}).get("usd"),
        "mcap_usd": pair.get("marketCap") or pair.get("fdv"),
        "volume_1h_usd": (pair.get("volume") or {}).get("h1"),
        "volume_24h_usd": (pair.get("volume") or {}).get("h24"),
        "trades_1h": b + s,
        "buy_share": b / (b + s) if b + s else None,
        "pair_created_at": (pair.get("pairCreatedAt") or 0) / 1000 or None,
        "pair_address": pair.get("pairAddress"),
    }


def check_lane_a(stream_metrics: dict, mint: str, gate: dict | None = None) -> tuple[bool, dict, list[str]]:
    """Final Lane A gate. DexScreener numbers win where it has them; the stream fills gaps
    (e.g. bonding-curve tokens, where 'liquidity' is the SOL in the curve)."""
    gate = gate or config.LANE_A
    try:
        pm = _pair_metrics(dexscreener.main_pair(mint))
    except HttpError:
        pm = {}
    m = dict(stream_metrics)
    # DexScreener sometimes returns a junk pair for brand-new tokens (mcap $1, liquidity $2).
    # Only trust it when its numbers look real; otherwise keep the stream's.
    pm_ok = (pm.get("mcap_usd") or 0) >= 1_000
    if pm_ok:
        for k in ("mcap_usd", "volume_1h_usd", "trades_1h", "buy_share"):
            if pm.get(k) is not None and pm.get(k) != 0:
                m[k] = pm[k]
    on_curve = (not pm_ok) or (pm.get("dex") in (None, "pumpfun") and not stream_metrics.get("migrated"))
    if on_curve:
        # Without the paid trade feed, the curve's SOL is only known at creation (~30 SOL), so
        # estimate it from market cap: on pump.fun's constant-product curve
        # mcap_sol = vSol^2 / (30 * 1.073e9) * 1e9  =>  vSol = sqrt(mcap_sol * 32.19).
        sol = sol_usd()
        est = (max(m.get("mcap_usd") or 0, 0) / sol * 32.19) ** 0.5 * sol if sol else 0
        m["liquidity_usd"] = max(stream_metrics.get("curve_liquidity_usd") or 0, est)
    else:
        m["liquidity_usd"] = pm.get("liquidity_usd")
    m["liquidity_basis"] = "bonding curve SOL" if on_curve else "DEX pool"
    m["dex"] = pm.get("dex")

    fails = []
    age_h = m.get("age_min", 0) / 60
    if m.get("age_min", 0) < gate["min_age_min"] or age_h > gate["max_age_h"]:
        fails.append(f"age {m.get('age_min')} min")
    if (m.get("liquidity_usd") or 0) < gate["min_liquidity_usd"]:
        fails.append(f"liquidity ${m.get('liquidity_usd') or 0:,.0f}")
    if not gate["min_mcap_usd"] <= (m.get("mcap_usd") or 0) <= gate["max_mcap_usd"]:
        fails.append(f"mcap ${m.get('mcap_usd') or 0:,.0f}")
    if (m.get("volume_1h_usd") or 0) < gate["min_volume_1h_usd"]:
        fails.append(f"1h volume ${m.get('volume_1h_usd') or 0:,.0f}")
    if (m.get("trades_1h") or 0) < gate["min_trades_1h"]:
        fails.append(f"1h trades {m.get('trades_1h')}")
    bs = m.get("buy_share")
    if bs is None or not gate["min_buy_share"] <= bs <= gate["max_buy_share"]:
        fails.append(f"buy share {bs if bs is None else round(bs, 2)}")
    return not fails, m, fails


# ---- Lane B -------------------------------------------------------------------------

def surge_ratio(ohlcv_newest_first: list[list], now: float | None = None) -> dict:
    """Last-hour volume vs the average hourly volume over the previous 7 days.
    Empty hours are missing from OHLCV data, so the average divides by 168, not by candle count."""
    now = now or time.time()
    if not ohlcv_newest_first:
        return {"ratio": None}
    hour_now = int(now // 3600 * 3600)
    by_hour = {int(c[0]): float(c[5] or 0) for c in ohlcv_newest_first}
    last = max(by_hour.get(hour_now, 0.0), by_hour.get(hour_now - 3600, 0.0))
    base = sum(v for ts, v in by_hour.items() if hour_now - 3600 * 169 <= ts < hour_now - 3600)
    avg = base / 168
    return {"last_hour_usd": round(last), "avg_hour_7d_usd": round(avg, 1),
            "ratio": round(last / avg, 1) if avg > 0 else (float("inf") if last > 0 else None)}


def ohlcv_hourly(pool: str) -> list[list]:
    data = get_json(f"{GT}/networks/solana/pools/{pool}/ohlcv/hour", params={"aggregate": 1, "limit": 200})
    return ((data.get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []


def _gt_pool(pool: dict) -> dict | None:
    a, rel = pool.get("attributes", {}), pool.get("relationships", {})
    ids = [((rel.get(k) or {}).get("data") or {}).get("id", "").split("_", 1)[-1] for k in ("base_token", "quote_token")]
    mint = ids[1] if ids[0] in QUOTES and ids[1] not in QUOTES else ids[0]
    if not mint or mint in QUOTES:
        return None
    tx1 = (a.get("transactions") or {}).get("h1") or {}
    created = a.get("pool_created_at")
    try:
        created_ts = datetime.fromisoformat(created.replace("Z", "+00:00")).timestamp() if created else None
    except ValueError:
        created_ts = None
    return {
        "mint": mint, "pool": a.get("address"), "name": a.get("name"),
        "created_at": created_ts,
        "liquidity_usd": float(a.get("reserve_in_usd") or 0),
        "volume_1h_usd": float((a.get("volume_usd") or {}).get("h1") or 0),
        "traders_1h": (tx1.get("buyers") or 0) + (tx1.get("sellers") or 0),
        "trades_1h": (tx1.get("buys") or 0) + (tx1.get("sells") or 0),
    }


def revival_candidates_from_gt(pages: int = 2) -> list[dict]:
    out = []
    endpoints = [(f"{GT}/networks/solana/trending_pools", {"duration": "1h"})]
    endpoints += [(f"{GT}/networks/solana/pools", {"sort": "h24_volume_usd_desc", "page": p}) for p in range(1, pages + 1)]
    for url, params in endpoints:
        try:
            data = get_json(url, params=params)
        except HttpError:
            continue
        for pool in data.get("data", []):
            p = _gt_pool(pool)
            if p:
                out.append(p)
    return out


def revival_candidates_from_watchlist(mints: list[str]) -> list[dict]:
    """Our own watchlist: DexScreener batch lookup (30 tokens per call, free)."""
    out = []
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            data = get_json(f"https://api.dexscreener.com/tokens/v1/solana/{','.join(chunk)}")
        except HttpError:
            continue
        pairs = data if isinstance(data, list) else data.get("pairs") or []
        best = {}
        for p in pairs:
            mint = (p.get("baseToken") or {}).get("address")
            if mint and ((p.get("liquidity") or {}).get("usd") or 0) >= ((best.get(mint, {}).get("liquidity") or {}).get("usd") or 0):
                best[mint] = p
        for mint, p in best.items():
            pm = _pair_metrics(p)
            h1 = (p.get("txns") or {}).get("h1") or {}
            out.append({"mint": mint, "pool": pm["pair_address"], "name": (p.get("baseToken") or {}).get("symbol"),
                        "created_at": pm["pair_created_at"], "liquidity_usd": pm["liquidity_usd"] or 0,
                        "volume_1h_usd": pm["volume_1h_usd"] or 0, "volume_24h_usd": pm["volume_24h_usd"] or 0,
                        "traders_1h": None, "trades_1h": (h1.get("buys") or 0) + (h1.get("sells") or 0)})
    return out


def check_lane_b(c: dict, gate: dict | None = None, ohlcv=ohlcv_hourly, now: float | None = None) -> tuple[bool, dict, list[str]]:
    gate = gate or config.LANE_B
    now = now or time.time()
    m = dict(c)
    fails = []
    age_days = (now - c["created_at"]) / 86400 if c.get("created_at") else None
    m["age_days"] = round(age_days, 1) if age_days is not None else None
    if age_days is None or age_days < gate["min_age_days"]:
        fails.append(f"age {m['age_days']} days")
    if (c.get("liquidity_usd") or 0) < gate["min_liquidity_usd"]:
        fails.append(f"liquidity ${c.get('liquidity_usd') or 0:,.0f}")
    activity = c.get("traders_1h") if c.get("traders_1h") is not None else c.get("trades_1h", 0) / 2
    if (activity or 0) < gate["min_traders_1h"]:
        fails.append(f"traders 1h {activity}")
    if fails:
        return False, m, fails  # don't spend an OHLCV call on a token that already failed
    try:
        sr = surge_ratio(ohlcv(c["pool"]), now)
    except HttpError as e:
        return False, m, [f"OHLCV unavailable: {e}"]
    m.update(sr)
    if sr["ratio"] is None or sr["ratio"] < gate["min_surge_ratio"]:
        fails.append(f"surge ratio {sr['ratio']}")
    return not fails, m, fails


def dex_batch(mints: list[str]) -> dict[str, dict]:
    """DexScreener metrics for up to 30 mints per call (free). Missing mints have no pair yet."""
    out = {}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        try:
            data = get_json(f"https://api.dexscreener.com/tokens/v1/solana/{','.join(chunk)}")
        except HttpError:
            continue
        pairs = data if isinstance(data, list) else data.get("pairs") or []
        for p in pairs:
            mint = (p.get("baseToken") or {}).get("address")
            if not mint:
                continue
            vol = (p.get("volume") or {}).get("h1") or 0
            if mint not in out or vol > (out[mint].get("volume_1h_usd") or 0):
                out[mint] = _pair_metrics(p)
    return out
