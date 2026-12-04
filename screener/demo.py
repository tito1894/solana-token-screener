"""Demo mode: the full pipeline on SIMULATED tokens, with no API keys and no network.

What is real here: the collector, rule engine, agent loop (messages, tool budget,
guardrails), storage, labelling and evaluation code.
What is simulated: the on-chain/market data, the outcomes, and the model. An offline
stand-in policy replaces Claude, so the agent's numbers say nothing about Claude's
real accuracy. Demo results show the system works end to end; they are not results.
"""
import json
import random
from types import SimpleNamespace

from solders.keypair import Keypair

from .sources import dexscreener, rugcheck

NOW = 1_764_840_000.0  # fixed clock so runs are reproducible

# Archetypes of new-token launches, with the chance each one "rugs" within the horizon.
ARCHETYPES = {
    "organic":      {"weight": 30, "rug_p": 0.12},
    "bundled":      {"weight": 20, "rug_p": 0.65},  # fresh wallets hold a big chunk
    "dev_mint":     {"weight": 10, "rug_p": 0.80},  # mint authority not revoked
    "honeypot":     {"weight": 8,  "rug_p": 0.90},  # freeze authority active
    "thin_liq":     {"weight": 17, "rug_p": 0.45},  # tiny liquidity vs market cap
    "whale_dev":    {"weight": 15, "rug_p": 0.55},  # deployer kept a large stake
}


def _addr(rng: random.Random) -> str:
    return str(Keypair.from_seed(bytes(rng.getrandbits(8) for _ in range(32))).pubkey())


def make_token(rng: random.Random, archetype: str, i: int) -> dict:
    mint, pool, deployer = _addr(rng), "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1", _addr(rng)
    wallets = [_addr(rng) for _ in range(15)]
    supply = 1_000_000_000_000
    pool_share = rng.uniform(0.15, 0.35)
    # Holder shares (fraction of supply) for 15 wallets, decreasing.
    base = sorted((rng.uniform(0.002, 0.03) for _ in range(15)), reverse=True)
    fresh = set()
    dep_share = rng.uniform(0, 0.02)
    if archetype == "bundled":
        k = rng.randint(4, 8)
        for j in range(k):
            base[j] = rng.uniform(0.03, 0.06)
            fresh.add(j)
    if archetype == "whale_dev":
        dep_share = rng.uniform(0.08, 0.2)
    if archetype == "organic" and rng.random() < 0.25:
        fresh.update(rng.sample(range(10), 2))  # some noise: a couple of fresh buyers
    holders = [(pool, pool_share), (deployer, dep_share)] + list(zip(wallets, base))
    holders.sort(key=lambda x: -x[1])
    holders = holders[:20]

    mcap = rng.uniform(50_000, 3_000_000)
    liq_ratio = rng.uniform(0.01, 0.025) if archetype == "thin_liq" else rng.uniform(0.05, 0.2)
    liq = mcap * liq_ratio
    buys = rng.randint(50, 900)
    sell_bias = rng.uniform(0.6, 1.4) if archetype in ("organic", "thin_liq") else rng.uniform(0.8, 2.6)
    sells = int(buys * sell_bias)
    sym = "".join(rng.choice("ABCDEFGHIJKLMNOPRSTUVWXYZ") for _ in range(rng.randint(3, 5)))
    fresh_owners = {wallets[j] for j in fresh}
    return {
        "i": i, "archetype": archetype, "mint": mint, "symbol": sym, "pool": pool, "deployer": deployer,
        "supply": supply, "holders": holders, "fresh_owners": fresh_owners,
        "mint_authority": deployer if archetype == "dev_mint" else None,
        "freeze_authority": deployer if archetype == "honeypot" else None,
        "price": rng.uniform(1e-6, 1e-3), "liq": liq, "mcap": mcap,
        "buys_1h": buys // 6, "sells_1h": sells // 6, "buys_24h": buys, "sells_24h": sells,
        "age_h": rng.uniform(0.5, 30),
        "dep_fresh": archetype in ("bundled", "dev_mint", "honeypot") and rng.random() < 0.7,
        "lp_locked": 100 if archetype == "organic" else rng.choice([0, 0, 50, 100]),
    }


def make_universe(n: int, seed: int = 7) -> list[dict]:
    rng = random.Random(seed)
    names, weights = zip(*[(k, v["weight"]) for k, v in ARCHETYPES.items()])
    return [make_token(rng, rng.choices(names, weights)[0], i) for i in range(n)]


def simulate_outcome(token: dict, rng: random.Random) -> dict:
    rugged = rng.random() < ARCHETYPES[token["archetype"]]["rug_p"]
    ret = rng.uniform(-99, -82) if rugged else rng.uniform(-70, 400)
    return {"rugged": rugged, "ret": ret, "price": token["price"] * (1 + ret / 100),
            "liq": rng.uniform(0, 800) if rugged else token["liq"] * rng.uniform(0.6, 2.0)}


# ---- simulated data sources (same interface as screener.sources.*) ------------

class SimRpc:
    def __init__(self, t: dict):
        self.t = t

    def get_mint_info(self, mint):
        return {"program": "x", "is_token_2022": False, "mint_authority": self.t["mint_authority"],
                "freeze_authority": self.t["freeze_authority"], "decimals": 6,
                "supply_raw": self.t["supply"], "extensions": []}

    def get_largest_token_accounts(self, mint):
        return [{"token_account": f"ta_{owner}", "amount_raw": int(share * self.t["supply"]), "ui_amount": 0}
                for owner, share in self.t["holders"]]

    def get_account_owners(self, accts):
        return {a: a[3:] for a in accts}

    def get_signatures(self, address, limit=1000, before=None):
        if address == self.t["deployer"]:
            fresh = self.t["dep_fresh"]
        else:
            fresh = address in self.t["fresh_owners"]
        if fresh:
            return [{"signature": f"s{k}", "blockTime": NOW - 3600 * (k + 1)} for k in range(6)]
        return [{"signature": f"s{k}", "blockTime": NOW - 86400 * (30 + k)} for k in range(100)]

    def get_transaction(self, sig):
        return {"transaction": {"message": {"accountKeys": [{"pubkey": self.t["deployer"]}]}}}

    def get_sol_balance(self, address):
        return 2.0


class SimDex:
    summarize_pair = staticmethod(dexscreener.summarize_pair)

    def __init__(self, t: dict):
        self.t = t

    def get_pairs(self, mint):
        t = self.t
        return [{"chainId": "solana", "dexId": "raydium", "pairAddress": t["pool"],
                 "baseToken": {"address": mint, "symbol": t["symbol"], "name": t["symbol"]},
                 "priceUsd": str(t["price"]), "liquidity": {"usd": t["liq"]}, "marketCap": t["mcap"],
                 "txns": {"h1": {"buys": t["buys_1h"], "sells": t["sells_1h"]},
                          "h24": {"buys": t["buys_24h"], "sells": t["sells_24h"]}},
                 "volume": {"h24": t["liq"] * 3}, "priceChange": {"h1": 0, "h24": 0},
                 "pairCreatedAt": (NOW - t["age_h"] * 3600) * 1000}]


class SimRug:
    summarize = staticmethod(rugcheck.summarize)

    def __init__(self, t: dict):
        self.t = t

    def get_report(self, mint):
        return {"rugged": False, "creator": self.t["deployer"], "risks": [],
                "markets": [{"lp": {"lpLockedPct": self.t["lp_locked"]}}]}


# ---- offline stand-in for Claude ---------------------------------------------

class OfflineAgentClient:
    """Mimics anthropic.Anthropic().messages.create so the real agent loop runs.
    Policy: check authorities and holders first; stop early if authority is active;
    otherwise look at fresh wallets and market data, then score with fixed weights."""

    def __init__(self):
        self.messages = SimpleNamespace(create=self._create)
        self._n = 0

    def _reply(self, blocks, stop="tool_use"):
        return SimpleNamespace(content=blocks, stop_reason=stop,
                               usage=SimpleNamespace(input_tokens=0, output_tokens=0))

    def _call(self, name):
        self._n += 1
        return SimpleNamespace(type="tool_use", name=name, id=f"demo_{self._n}", input={})

    def _create(self, **kw):
        msgs = kw["messages"]
        seen = {}
        for m in msgs:
            if m["role"] == "assistant":
                for b in m["content"]:
                    if getattr(b, "type", "") == "tool_use":
                        seen[b.id] = b.name
        results = {}
        for m in msgs:
            if m["role"] == "user" and isinstance(m["content"], list):
                for r in m["content"]:
                    if r.get("type") == "tool_result" and not r.get("is_error"):
                        results[seen[r["tool_use_id"]]] = json.loads(r["content"])
        if not results:
            return self._reply([self._call("get_token_authorities"), self._call("get_holder_distribution")])
        auth = results.get("get_token_authorities", {})
        if (auth.get("mint_authority_active") or auth.get("freeze_authority_active")) or "get_market_data" in results:
            return self._reply([self._submit(results)])
        return self._reply([self._call("get_fresh_wallet_analysis"), self._call("get_market_data")])

    def _submit(self, res):
        a, h = res.get("get_token_authorities", {}), res.get("get_holder_distribution", {})
        f, m = res.get("get_fresh_wallet_analysis", {}), res.get("get_market_data", {})
        score, reasons = 0, []
        if a.get("mint_authority_active"):
            score += 60; reasons.append("Mint authority is still active.")
        if a.get("freeze_authority_active"):
            score += 70; reasons.append("Freeze authority is still active.")
        top10 = h.get("top10_wallet_pct", 0)
        if top10 > 35:
            score += 20; reasons.append(f"Top 10 wallets hold {top10:.1f}%.")
        fp = f.get("fresh_pct_of_supply", 0)
        if fp > 12:
            score += 35; reasons.append(f"Fresh wallets hold {fp:.1f}% of supply.")
        liq, mcap = m.get("liquidity_usd") or 0, m.get("market_cap_usd") or 1
        if mcap and liq / mcap < 0.03:
            score += 20; reasons.append(f"Liquidity is only {100 * liq / mcap:.1f}% of market cap.")
        if (m.get("sells_24h") or 0) > 1.8 * (m.get("buys_24h") or 1):
            score += 10; reasons.append("Sells far outnumber buys over 24h.")
        score = min(score, 100)
        verdict = "avoid" if score >= 50 else "caution" if score >= 20 else "no_major_red_flags"
        inp = {"verdict": verdict, "risk_score": score, "confidence": "medium",
               "key_reasons": reasons or ["No rule-level risk found in the checks run."],
               "data_gaps": ["Deployer history not checked."],
               "summary": "[offline stand-in, not Claude] " + (reasons[0] if reasons else "Nothing serious found in the checks run.")}
        return SimpleNamespace(type="tool_use", name="submit_verdict", id=f"demo_{self._n + 1}", input=inp)
