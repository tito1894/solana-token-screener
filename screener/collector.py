"""Collects and caches everything we know about one token at one point in time.

Each public method is one "view" of the token. The rule engine calls all of them;
the agent calls them as tools and only sees what it asks for. Results are cached,
so a view is fetched once per screening no matter who asks for it.
"""
import time
from datetime import datetime, timezone

from solders.pubkey import Pubkey

from . import config
from .http import HttpError
from .sources import dexscreener, rugcheck, solana_rpc


def _is_pda(address: str) -> bool:
    """Program-derived addresses (pools, bonding curves, lockers) are off the ed25519 curve."""
    try:
        return not Pubkey.from_string(address).is_on_curve()
    except Exception:
        return False


class TokenCollector:
    def __init__(self, mint: str, rpc=solana_rpc, dex=dexscreener, rug=rugcheck, now: float | None = None):
        self.mint = mint
        self.rpc, self.dex, self.rug = rpc, dex, rug
        self.now = now or time.time()
        self._cache: dict[str, dict] = {}
        self.errors: dict[str, str] = {}

    def _cached(self, key, fn):
        if key not in self._cache:
            try:
                self._cache[key] = fn()
            except HttpError as e:
                self.errors[key] = str(e)
                self._cache[key] = {"error": f"data unavailable: {e}"}
        return self._cache[key]

    def snapshot(self) -> dict:
        """Everything fetched so far, for storage."""
        return {"mint": self.mint, "taken_at": self.now, "views": self._cache, "errors": self.errors}

    # ---- views -------------------------------------------------------------

    def market(self) -> dict:
        def fetch():
            pairs = self.dex.get_pairs(self.mint)
            base = [p for p in pairs if p.get("baseToken", {}).get("address") == self.mint] or pairs
            main = max(base, key=lambda p: (p.get("liquidity") or {}).get("usd") or 0) if base else None
            out = self.dex.summarize_pair(main, pairs)
            if out.get("pair_created_at_ms"):
                out["pair_age_hours"] = round((self.now * 1000 - out["pair_created_at_ms"]) / 3.6e6, 2)
            return out

        return self._cached("market", fetch)

    def authorities(self) -> dict:
        def fetch():
            info = self.rpc.get_mint_info(self.mint)
            if not info:
                return {"error": "mint account not found"}
            ext = info.get("extensions") or []
            return {
                "mint_authority_active": info["mint_authority"] is not None,
                "freeze_authority_active": info["freeze_authority"] is not None,
                "mint_authority": info["mint_authority"],
                "freeze_authority": info["freeze_authority"],
                "token_program": "token-2022" if info["is_token_2022"] else "spl-token",
                "risky_extensions": [e for e in ext if e in ("permanentDelegate", "transferHook", "transferFeeConfig", "nonTransferable")],
                "decimals": info["decimals"],
                "supply_raw": info["supply_raw"],
            }

        return self._cached("authorities", fetch)

    def holders(self) -> dict:
        def fetch():
            auth = self.authorities()
            supply = auth.get("supply_raw") or 0
            accounts = self.rpc.get_largest_token_accounts(self.mint)
            owners = self.rpc.get_account_owners([a["token_account"] for a in accounts])
            pair_addrs = set(self.market().get("pair_addresses") or [])
            rows = []
            for a in accounts:
                owner = owners.get(a["token_account"])
                pct = 100 * a["amount_raw"] / supply if supply else 0
                is_pool = owner in pair_addrs or (owner is not None and _is_pda(owner))
                rows.append({"owner": owner, "pct": round(pct, 3), "program_owned": is_pool})
            wallets = [r for r in rows if not r["program_owned"]]
            top = wallets[: config.TOP_HOLDERS_CHECKED]
            return {
                "top10_wallet_pct": round(sum(r["pct"] for r in top), 2),
                "top1_wallet_pct": top[0]["pct"] if top else 0,
                "program_owned_pct": round(sum(r["pct"] for r in rows if r["program_owned"]), 2),
                "top_wallets": top,
                "note": "Program-owned accounts (pools, bonding curves, lockers) are excluded from wallet concentration.",
            }

        return self._cached("holders", fetch)

    def _wallet_profile(self, address: str) -> dict:
        sigs = self.rpc.get_signatures(address, limit=100)
        times = [s["blockTime"] for s in sigs if s.get("blockTime")]
        oldest = min(times) if times else None
        age_days = (self.now - oldest) / 86400 if oldest else None
        # With 100 signatures returned, the wallet may be older than what we see.
        capped = len(sigs) >= 100
        return {"tx_count_seen": len(sigs), "history_capped": capped, "age_days_seen": round(age_days, 2) if age_days is not None else None}

    def fresh_wallets(self) -> dict:
        def fetch():
            top = self.holders().get("top_wallets") or []
            fresh, details = [], []
            for w in top:
                if not w["owner"]:
                    continue
                prof = self._wallet_profile(w["owner"])
                is_fresh = (
                    not prof["history_capped"]
                    and prof["tx_count_seen"] <= config.FRESH_WALLET_MAX_TXS
                    and prof["age_days_seen"] is not None
                    and prof["age_days_seen"] <= config.FRESH_WALLET_MAX_AGE_DAYS
                )
                details.append({"owner": w["owner"], "pct": w["pct"], "fresh": is_fresh, **prof})
                if is_fresh:
                    fresh.append(w)
            return {
                "checked": len(details),
                "fresh_count": len(fresh),
                "fresh_pct_of_supply": round(sum(w["pct"] for w in fresh), 2),
                "definition": f"<= {config.FRESH_WALLET_MAX_TXS} txs and first seen <= {config.FRESH_WALLET_MAX_AGE_DAYS} days ago",
                "wallets": details,
            }

        return self._cached("fresh_wallets", fetch)

    def rugcheck(self) -> dict:
        return self._cached("rugcheck", lambda: self.rug.summarize(self.rug.get_report(self.mint)))

    def _find_deployer(self) -> str | None:
        creator = self.rugcheck().get("creator")
        if creator:
            return creator
        # Fallback: fee payer of the oldest transaction touching the mint (up to 5 pages back).
        before, oldest = None, None
        for _ in range(5):
            page = self.rpc.get_signatures(self.mint, limit=1000, before=before)
            if not page:
                break
            oldest = page[-1]["signature"]
            if len(page) < 1000:
                break
            before = oldest
        if not oldest:
            return None
        tx = self.rpc.get_transaction(oldest) or {}
        keys = (tx.get("transaction") or {}).get("message", {}).get("accountKeys") or []
        if keys:
            k = keys[0]
            return k.get("pubkey") if isinstance(k, dict) else k
        return None

    def deployer(self) -> dict:
        def fetch():
            dep = self._find_deployer()
            if not dep:
                return {"error": "deployer not found"}
            prof = self._wallet_profile(dep)
            holders = self.holders().get("top_wallets") or []
            held = next((h["pct"] for h in holders if h["owner"] == dep), 0)
            return {
                "address": dep,
                "sol_balance": round(self.rpc.get_sol_balance(dep), 3),
                "deployer_holds_pct": held,
                **prof,
            }

        return self._cached("deployer", fetch)

    def collect_all(self) -> dict:
        for view in (self.market, self.authorities, self.holders, self.fresh_wallets, self.rugcheck, self.deployer):
            view()
        return self.snapshot()


def utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
