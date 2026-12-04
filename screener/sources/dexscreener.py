"""DexScreener public API (no key). Docs: https://docs.dexscreener.com/api/reference"""
from ..http import get_json

BASE = "https://api.dexscreener.com"


def get_pairs(mint: str) -> list[dict]:
    data = get_json(f"{BASE}/latest/dex/tokens/{mint}")
    pairs = data.get("pairs") or []
    return [p for p in pairs if p.get("chainId") == "solana"]


def main_pair(mint: str) -> dict | None:
    """The deepest-liquidity pair where this token is the base token."""
    pairs = [p for p in get_pairs(mint) if p.get("baseToken", {}).get("address") == mint] or get_pairs(mint)
    if not pairs:
        return None
    return max(pairs, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0)


def summarize_pair(p: dict | None, all_pairs: list[dict] | None = None) -> dict:
    if not p:
        return {"found": False}
    tx24 = (p.get("txns") or {}).get("h24") or {}
    tx1 = (p.get("txns") or {}).get("h1") or {}
    return {
        "found": True,
        "name": p.get("baseToken", {}).get("name"),
        "symbol": p.get("baseToken", {}).get("symbol"),
        "dex": p.get("dexId"),
        "pair_address": p.get("pairAddress"),
        "price_usd": float(p["priceUsd"]) if p.get("priceUsd") else None,
        "liquidity_usd": (p.get("liquidity") or {}).get("usd"),
        "market_cap_usd": p.get("marketCap") or p.get("fdv"),
        "fdv_usd": p.get("fdv"),
        "volume_24h_usd": (p.get("volume") or {}).get("h24"),
        "price_change_1h_pct": (p.get("priceChange") or {}).get("h1"),
        "price_change_24h_pct": (p.get("priceChange") or {}).get("h24"),
        "buys_24h": tx24.get("buys"),
        "sells_24h": tx24.get("sells"),
        "buys_1h": tx1.get("buys"),
        "sells_1h": tx1.get("sells"),
        "pair_created_at_ms": p.get("pairCreatedAt"),
        "n_pairs": len(all_pairs) if all_pairs is not None else None,
        "pair_addresses": [x.get("pairAddress") for x in (all_pairs or [])],
        "has_socials": bool((p.get("info") or {}).get("socials") or (p.get("info") or {}).get("websites")),
    }


def latest_token_profiles() -> list[str]:
    """Tokens that recently got a DexScreener profile (usually fresh launches)."""
    data = get_json(f"{BASE}/token-profiles/latest/v1")
    items = data if isinstance(data, list) else data.get("data", [])
    return [t.get("tokenAddress") for t in items if t.get("chainId") == "solana" and t.get("tokenAddress")]
