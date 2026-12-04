"""GeckoTerminal public API (no key, ~30 calls/min). Used to find newly created pools."""
from ..http import get_json

BASE = "https://api.geckoterminal.com/api/v2"


def new_pools(pages: int = 1) -> list[dict]:
    out = []
    for page in range(1, pages + 1):
        data = get_json(f"{BASE}/networks/solana/new_pools", params={"page": page})
        for pool in data.get("data", []):
            a = pool.get("attributes", {})
            base_id = (pool.get("relationships", {}).get("base_token", {}).get("data") or {}).get("id", "")
            out.append(
                {
                    "mint": base_id.split("_", 1)[-1],
                    "pool_address": a.get("address"),
                    "name": a.get("name"),
                    "created_at": a.get("pool_created_at"),
                    "liquidity_usd": float(a.get("reserve_in_usd") or 0),
                }
            )
    return out
