"""Solana JSON-RPC calls (Helius endpoint when HELIUS_API_KEY is set)."""
from .. import config, credits
from ..http import post_json, HttpError

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"


def rpc(method: str, params: list):
    if "helius" in config.RPC_URL:
        credits.charge("rpc")
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    data = post_json(config.RPC_URL, body)
    if "error" in data:
        raise HttpError(f"RPC {method}: {data['error']}")
    return data["result"]


def get_mint_info(mint: str) -> dict | None:
    res = rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    value = res.get("value") if res else None
    if not value:
        return None
    parsed = value.get("data", {}).get("parsed", {})
    info = parsed.get("info", {})
    return {
        "program": value.get("owner"),
        "is_token_2022": value.get("owner") == TOKEN_2022_PROGRAM,
        "mint_authority": info.get("mintAuthority"),
        "freeze_authority": info.get("freezeAuthority"),
        "decimals": info.get("decimals"),
        "supply_raw": int(info.get("supply", 0)),
        "extensions": [e.get("extension") for e in info.get("extensions", []) or []],
    }


def get_largest_token_accounts(mint: str) -> list[dict]:
    """Top 20 token accounts by balance (Solana RPC limit)."""
    res = rpc("getTokenLargestAccounts", [mint, {"commitment": "confirmed"}])
    return [
        {"token_account": a["address"], "amount_raw": int(a["amount"]), "ui_amount": a.get("uiAmount") or 0}
        for a in res.get("value", [])
    ]


def get_account_owners(token_accounts: list[str]) -> dict[str, str]:
    """Map token account -> wallet that owns it."""
    out = {}
    for i in range(0, len(token_accounts), 100):
        chunk = token_accounts[i : i + 100]
        res = rpc("getMultipleAccounts", [chunk, {"encoding": "jsonParsed"}])
        for addr, acct in zip(chunk, res.get("value", [])):
            if acct:
                out[addr] = acct.get("data", {}).get("parsed", {}).get("info", {}).get("owner")
    return out


def get_signatures(address: str, limit: int = 1000, before: str | None = None) -> list[dict]:
    opts = {"limit": limit}
    if before:
        opts["before"] = before
    return rpc("getSignaturesForAddress", [address, opts]) or []


def get_transaction(signature: str) -> dict | None:
    return rpc("getTransaction", [signature, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0}])


def get_sol_balance(address: str) -> float:
    res = rpc("getBalance", [address])
    return (res.get("value", 0) if isinstance(res, dict) else res) / 1e9
