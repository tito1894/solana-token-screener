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


def discover_new_tokens(limit: int, min_liquidity: float = 5_000) -> list[str]:
    """Recently created Solana pools with some liquidity, de-duplicated by mint."""
    seen, out = set(), []
    for pool in geckoterminal.new_pools(pages=max(1, limit // 15 + 1)):
        mint = pool["mint"]
        if not mint or mint in seen or pool["liquidity_usd"] < min_liquidity:
            continue
        # Skip pools where the "base" is SOL or a stablecoin.
        if mint in ("So11111111111111111111111111111111111111112", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
                    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"):
            continue
        seen.add(mint)
        out.append(mint)
        if len(out) >= limit:
            break
    return out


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
    liq = (p.get("liquidity") or {}).get("usd") or 0.0
    ret = None
    if price is not None and row["price_usd"]:
        ret = 100 * (price / row["price_usd"] - 1)
    rugged = (ret is not None and ret <= -100 * config.RUG_PRICE_DROP) or liq < config.RUG_MIN_LIQUIDITY_USD
    return {"price": price, "liq": liq, "ret": ret, "rugged": bool(rugged)}
