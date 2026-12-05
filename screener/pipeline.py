"""Glue: screen one token, scan new pools, label outcomes."""
from . import config, rules
from .agent import AgentError, estimate_cost_usd, run_agent
from .collector import TokenCollector
from .http import HttpError
from .sources import dexscreener, geckoterminal


def screen(mint: str, use_agent: bool = True, client=None, collector: TokenCollector | None = None) -> dict:
    col = collector or TokenCollector(mint)
    agent_out, agent_error = None, None
    if use_agent:
        try:
            agent_out = run_agent(col, client=client)
        except AgentError as e:
            agent_error = str(e)
    # The rules baseline always sees all the data (fetches whatever the agent skipped).
    snap = col.collect_all()
    rules_result = rules.evaluate(snap["views"])

    final, note = rules_result["verdict"], None
    if agent_out:
        final, note = rules.apply_guardrails(agent_out["verdict"]["verdict"], rules_result)
    return {
        "mint": mint,
        "snapshot": snap,
        "rules": rules_result,
        "agent": agent_out,
        "agent_error": agent_error,
        "final_verdict": final,
        "override_note": note,
        "cost_usd": estimate_cost_usd(agent_out["usage"], agent_out["model"]) if agent_out else 0.0,
    }


def discover_new_tokens(limit: int, min_liquidity: float = 5_000, verbose: bool = True,
                        exclude: set | None = None) -> list[str]:
    """Recently created Solana pools with some liquidity, de-duplicated by mint.
    Source 1: GeckoTerminal new pools (up to 10 pages of 20). Source 2: DexScreener's
    latest token profiles, checked for liquidity, if source 1 runs short."""
    seen, out = set(exclude or ()), []
    stats = {"pools_seen": 0, "low_liquidity": 0, "duplicates": 0}
    for page in range(1, 11):
        try:
            pools = geckoterminal.new_pools_page(page)
        except HttpError as e:
            if verbose:
                print(f"  GeckoTerminal page {page} failed: {e}")
            break
        if not pools:
            break
        for pool in pools:
            stats["pools_seen"] += 1
            if pool["mint"] in seen:
                stats["duplicates"] += 1
                continue
            if pool["liquidity_usd"] < min_liquidity:
                stats["low_liquidity"] += 1
                continue
            seen.add(pool["mint"])
            out.append(pool["mint"])
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break
    if len(out) < limit:
        try:
            for mint in dexscreener.latest_token_profiles():
                if len(out) >= limit or mint in seen:
                    continue
                seen.add(mint)
                pair = dexscreener.main_pair(mint)
                if pair and ((pair.get("liquidity") or {}).get("usd") or 0) >= min_liquidity:
                    out.append(mint)
                else:
                    stats["low_liquidity"] += 1
        except HttpError as e:
            if verbose:
                print(f"  DexScreener profiles failed: {e}")
    if verbose:
        print(f"  Discovery: {stats['pools_seen']} new pools seen, {stats['low_liquidity']} skipped for "
              f"liquidity < ${min_liquidity:,.0f}, {stats['duplicates']} duplicates or already screened -> {len(out)} tokens")
    return out


def outcome_type(liq_before, liq_after, ret) -> str:
    """Split 'rugged' into what actually happened.
    pulled: pool liquidity vanished (<$1k and <10% of what it was), whatever the price says:
            the LP was removed, so the last price is stale. This is the rug the screener targets.
    faded:  price down 80%+ while the pool still holds liquidity (normal AMM decline / dump into the pool).
    dead:   no meaningful liquidity left, but it was small to begin with.
    invalid: liquidity at screening was already under $1k (bad data), excluded from scoring."""
    if liq_before is not None and liq_before < 1000:
        return "invalid"
    if liq_after is not None and liq_before and liq_after < config.RUG_MIN_LIQUIDITY_USD and liq_after < 0.1 * liq_before:
        return "pulled"
    if ret is not None and ret <= -100 * config.RUG_PRICE_DROP:
        return "faded"
    if liq_after is not None and liq_after < config.RUG_MIN_LIQUIDITY_USD:
        return "dead"
    return "alive"


def label_outcome(row) -> dict | None:
    """Look up the token now and decide whether it rugged since screening."""
    try:
        pairs = dexscreener.get_pairs(row["mint"])
    except HttpError:
        return None
    base = [p for p in pairs if p.get("baseToken", {}).get("address") == row["mint"]] or pairs
    if not base:
        # Pair delisted or pulled entirely: counts as dead.
        return {"price": None, "liq": 0.0, "ret": -100.0, "rugged": True}
    p = max(base, key=lambda x: (x.get("liquidity") or {}).get("usd") or 0)
    price = float(p["priceUsd"]) if p.get("priceUsd") else None
    liq = (p.get("liquidity") or {}).get("usd")  # None for bonding-curve tokens
    ret = None
    if price is not None and row["price_usd"]:
        ret = 100 * (price / row["price_usd"] - 1)
    rugged = (ret is not None and ret <= -100 * config.RUG_PRICE_DROP) or (liq is not None and liq < config.RUG_MIN_LIQUIDITY_USD)
    return {"price": price, "liq": liq, "ret": ret, "rugged": bool(rugged)}
