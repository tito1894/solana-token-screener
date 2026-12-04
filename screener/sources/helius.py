"""Helius Enhanced Transactions API: parsed transaction history for a wallet.
Docs: https://www.helius.dev/docs/api-reference/enhanced-transactions
Each call returns up to 100 parsed transactions, newest first."""
from .. import config, credits
from ..http import HttpError, get_json

BASES = ["https://api-mainnet.helius-rpc.com/v0", "https://api.helius.xyz/v0"]
_working_base: list[str] = []


def address_transactions(address: str, before: str | None = None, limit: int = 100) -> list[dict]:
    if not config.HELIUS_API_KEY:
        raise HttpError("HELIUS_API_KEY is required for deep holder analysis")
    credits.charge("enhanced_tx")
    params = {"api-key": config.HELIUS_API_KEY, "limit": limit}
    if before:
        params["before"] = before
    bases = _working_base or BASES
    last = None
    for base in bases:
        try:
            data = get_json(f"{base}/addresses/{address}/transactions", params=params, retries=3)
            if not _working_base:
                _working_base.append(base)
            return data if isinstance(data, list) else []
        except HttpError as e:
            last = e
    raise last


def wallet_history(address: str, max_pages: int = 3) -> tuple[list[dict], bool]:
    """Up to max_pages*100 most recent transactions. Returns (txs newest-first, reached_start)."""
    txs, before = [], None
    for _ in range(max_pages):
        page = address_transactions(address, before=before)
        txs.extend(page)
        if len(page) < 100:
            return txs, True
        before = page[-1].get("signature")
    return txs, False
