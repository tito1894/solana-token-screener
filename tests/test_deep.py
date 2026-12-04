from screener import deep
from screener.collector import TokenCollector
from tests.fakes import DEPLOYER, MINT, NOW, WALLETS, FakeDex, FakeRpc, FakeRug

WSOL = deep.WSOL
FUNDER = "FunderWallet111"


def swap(wallet, mint, tok, sol, ts, slot, source="PUMP_FUN"):
    """wallet gets +tok of mint and sol change (negative = spent)."""
    tt = [{"mint": mint, "tokenAmount": abs(tok),
           "toUserAccount": wallet if tok > 0 else "pool", "fromUserAccount": "pool" if tok > 0 else wallet}]
    return {"type": "SWAP", "source": source, "timestamp": ts, "slot": slot, "signature": f"sig{ts}{wallet[:3]}",
            "tokenTransfers": tt, "accountData": [{"account": wallet, "nativeBalanceChange": int(sol * 1e9)}]}


def fund(wallet, frm, sol, ts):
    return {"type": "TRANSFER", "timestamp": ts, "slot": 1, "signature": f"f{ts}{wallet[:3]}",
            "nativeTransfers": [{"fromUserAccount": frm, "toUserAccount": wallet, "amount": int(sol * 1e9)}],
            "tokenTransfers": [], "accountData": [{"account": wallet, "nativeBalanceChange": int(sol * 1e9)}]}


def transfer_in(wallet, frm, mint, tok, ts):
    return {"type": "TRANSFER", "timestamp": ts, "slot": 5, "signature": f"t{ts}{wallet[:3]}",
            "tokenTransfers": [{"mint": mint, "tokenAmount": tok, "toUserAccount": wallet, "fromUserAccount": frm}],
            "accountData": [{"account": wallet, "nativeBalanceChange": 0}]}


LAUNCH = NOW - 7200


def make_hist():
    h = {}
    # Wallets 1-3 (holders #2-#4): funded by the same funder, bought in the same slot at launch -> bundle/cluster.
    for w in WALLETS[1:4]:
        h[w] = [swap(w, MINT, 1000, -1.0, LAUNCH + 2, 777), fund(w, FUNDER, 2.0, LAUNCH - 600)]
    # Wallet 4: received tokens from the deployer -> insider.
    h[WALLETS[4]] = [transfer_in(WALLETS[4], DEPLOYER, MINT, 5000, LAUNCH + 100), fund(WALLETS[4], "x", 1, LAUNCH - 99)]
    # Wallet 5: seasoned trader with closed winners and losers (history longer than window -> 100 txs page).
    txs = []
    for k in range(20):
        m = f"OtherMint{k}"
        txs.append(swap(WALLETS[5], m, -100, 2.0 if k % 2 else 0.5, NOW - 86400 * 30 + k * 100 + 50, 10))
        txs.append(swap(WALLETS[5], m, 100, -1.0, NOW - 86400 * 30 + k * 100, 9))
    txs = sorted(txs, key=lambda t: -t["timestamp"])
    txs.insert(0, swap(WALLETS[5], MINT, 1000, -0.5, LAUNCH + 3600, 900))
    h[WALLETS[5]] = txs
    h[DEPLOYER] = [fund(DEPLOYER, FUNDER, 5, LAUNCH - 3600)]
    return h


HIST = make_hist()


def fake_hist(address, max_pages=3):
    txs = HIST.get(address, [])
    return txs, address != WALLETS[5]  # wallet 5's history is "longer than the window"


class Dex:
    def main_pair(self, mint):
        return {"quoteToken": {"address": WSOL}, "priceNative": "0.00001"}


def test_deep_classifies_insiders_bundles_and_traders():
    col = TokenCollector(MINT, rpc=FakeRpc(fresh=False), dex=FakeDex(), rug=FakeRug(), now=NOW)
    col.rpc.get_signatures = lambda a, limit=1000, before=None: [{"signature": "first", "blockTime": LAUNCH}]
    rep = deep.analyze(MINT, collector=col, hist=fake_hist, dex=Dex(), progress=lambda *_: None)
    by = {w["owner"]: w for w in rep["wallets"]}
    assert by[DEPLOYER]["type"] == "insider (dev-linked)"
    for w in WALLETS[1:4]:
        assert by[w]["dev_linked"]  # funded by the deployer's funder
        assert "bundler" in by[w]["tags"] and "sniper" in by[w]["tags"] and "cluster" in by[w]["tags"]
    assert by[WALLETS[4]]["entry"]["how"] == "transferred in" and by[WALLETS[4]]["dev_linked"]
    trader = by[WALLETS[5]]
    assert "seasoned trader" in trader["tags"]
    assert trader["record"]["closed_positions"] == 20 and trader["record"]["win_rate"] == 0.5
    assert abs(trader["record"]["realized_pnl_sol"] - 5.0) < 1e-6  # 10 x +1.0, 10 x -0.5
    assert trader["position"]["sol_spent"] == 0.5 and trader["position"]["pnl_sol"] is not None
    assert rep["summary"]["insider_pct"] >= 20
    text = deep.format_deep(rep)
    assert "Cluster" in text and "TYPE: INSIDER" in text
