"""GeckoTerminal public API (no key, ~30 calls/min). Used to find newly created pools."""
from ..http import get_json

BASE = "https://api.geckoterminal.com/api/v2"
QUOTE_MINTS = {
    "So11111111111111111111111111111111111111112",   # wrapped SOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}


def _mint(rel: dict, key: str) -> str:
    return ((rel.get(key) or {}).get("data") or {}).get("id", "").split("_", 1)[-1]


def new_pools_page(page: int) -> list[dict]:
    data = get_json(f"{BASE}/networks/solana/new_pools", params={"page": page})
    out = []
    for pool in data.get("data", []):
        a, rel = pool.get("attributes", {}), pool.get("relationships", {})
        base, quote = _mint(rel, "base_token"), _mint(rel, "quote_token")
        # The new token is whichever side isn't SOL or a stablecoin.
        mint = quote if base in QUOTE_MINTS and quote not in QUOTE_MINTS else base
        if not mint or mint in QUOTE_MINTS:
            continue
        out.append({
            "mint": mint,
            "pool_address": a.get("address"),
            "name": a.get("name"),
            "created_at": a.get("pool_created_at"),
            "liquidity_usd": float(a.get("reserve_in_usd") or 0),
        })
    return out
