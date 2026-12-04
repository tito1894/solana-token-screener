"""Offline fakes for the data sources and the Anthropic client."""
from types import SimpleNamespace

from solders.keypair import Keypair

from screener.sources import dexscreener, rugcheck

NOW = 1_764_000_000.0
MINT = str(Keypair().pubkey())
POOL = "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1"  # off-curve (program-derived)
WALLETS = [str(Keypair().pubkey()) for _ in range(12)]
DEPLOYER = WALLETS[0]


class FakeRpc:
    def __init__(self, mint_authority=None, freeze_authority=None, fresh=True):
        self.mint_authority, self.freeze_authority, self.fresh = mint_authority, freeze_authority, fresh
        self.calls = 0

    def get_mint_info(self, mint):
        self.calls += 1
        return {"program": "x", "is_token_2022": False, "mint_authority": self.mint_authority,
                "freeze_authority": self.freeze_authority, "decimals": 6, "supply_raw": 1_000_000_000, "extensions": []}

    def get_largest_token_accounts(self, mint):
        # Pool holds 40%, then 12 wallets with 5% each (60%).
        accts = [{"token_account": "acct_pool", "amount_raw": 400_000_000, "ui_amount": 400}]
        accts += [{"token_account": f"acct_{i}", "amount_raw": 50_000_000, "ui_amount": 50} for i in range(12)]
        return accts

    def get_account_owners(self, accts):
        return {a: (POOL if a == "acct_pool" else WALLETS[int(a.split("_")[1])]) for a in accts}

    def get_signatures(self, address, limit=1000, before=None):
        if self.fresh:
            return [{"signature": f"s{i}", "blockTime": NOW - 3600 * (i + 1)} for i in range(5)]
        return [{"signature": f"s{i}", "blockTime": NOW - 86400 * 200} for i in range(100)]

    def get_transaction(self, sig):
        return {"transaction": {"message": {"accountKeys": [{"pubkey": DEPLOYER}]}}}

    def get_sol_balance(self, address):
        return 1.5


class FakeDex:
    summarize_pair = staticmethod(dexscreener.summarize_pair)

    def __init__(self, liquidity=50_000):
        self.liquidity = liquidity

    def get_pairs(self, mint):
        return [{"chainId": "solana", "dexId": "raydium", "pairAddress": POOL,
                 "baseToken": {"address": mint, "symbol": "TEST", "name": "Test"},
                 "priceUsd": "0.001", "liquidity": {"usd": self.liquidity}, "marketCap": 1_000_000,
                 "txns": {"h1": {"buys": 40, "sells": 30}, "h24": {"buys": 400, "sells": 300}},
                 "volume": {"h24": 200_000}, "priceChange": {"h1": 5, "h24": 50},
                 "pairCreatedAt": (NOW - 7200) * 1000}]


class FakeRug:
    summarize = staticmethod(rugcheck.summarize)

    def get_report(self, mint):
        return {"score_normalised": 10, "rugged": False, "creator": DEPLOYER, "risks": [],
                "markets": [{"lp": {"lpLockedPct": 100}}]}


def block(**kw):
    return SimpleNamespace(**kw)


class FakeAnthropic:
    """Replays a scripted list of responses and records the requests."""
    def __init__(self, script):
        self.script, self.requests = list(script), []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw):
        self.requests.append({**kw, "messages": list(kw["messages"])})
        content, stop = self.script.pop(0)
        return SimpleNamespace(content=content, stop_reason=stop,
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=200))


def tool_call(name, id_, input_=None):
    return block(type="tool_use", name=name, id=id_, input=input_ or {})


def verdict(v="caution", score=40):
    return {"verdict": v, "risk_score": score, "confidence": "medium", "key_reasons": ["r1", "r2"],
            "data_gaps": [], "summary": "s"}
