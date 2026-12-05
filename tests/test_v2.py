import time

import pytest

from screener import config, credits, db, lanes, stages
from screener.collector import TokenCollector
from screener.stream import Tracker
from tests.fakes import MINT, NOW, FakeDex, FakeRpc, FakeRug


# ---- credits ----------------------------------------------------------------------

def test_credit_cap_blocks_before_the_call(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "c.db")
    monkeypatch.setattr(config, "HELIUS_API_KEY", "k")
    monkeypatch.setattr(config, "DAILY_CREDIT_CAP", 250)
    monkeypatch.setattr(credits, "_conn", None)
    with credits.Meter() as m:
        credits.charge("enhanced_tx")
        credits.charge("enhanced_tx")
        credits.charge("rpc")
        with pytest.raises(credits.CreditCapReached):
            credits.charge("enhanced_tx")
    assert m.credits == 201 and credits.used_today() == 201
    monkeypatch.setattr(credits, "_conn", None)


# ---- stream tracker ---------------------------------------------------------------

def create(mint, t=0):
    return {"txType": "create", "mint": mint, "symbol": "X", "traderPublicKey": "dev", "marketCapSol": 30,
            "vSolInBondingCurve": 30}


def trade(mint, buy=True, sol=1.0, trader="t", mcap=300):
    return {"txType": "buy" if buy else "sell", "mint": mint, "solAmount": sol, "traderPublicKey": trader,
            "marketCapSol": mcap, "vSolInBondingCurve": 70, "pool": "pump"}


def test_tracker_drops_dead_launches_and_pregates_live_ones():
    t = Tracker()
    t.trade_feed = True
    t0 = 1_000_000.0
    t.handle(create("dead"), t0)
    t.handle(create("live"), t0)
    for i in range(200):
        t.handle(trade("live", buy=i % 3 != 0, sol=1.0, trader=f"w{i % 80}"), t0 + 60 + i * 5)
    assert t.to_subscribe == ["dead", "live"]
    now = t0 + 20 * 60
    t.prune(now)
    assert "dead" not in t.tokens and "live" in t.tokens and t.to_unsubscribe == ["dead"]
    pre = t.pregate(150.0, config.LANE_A, now)
    assert len(pre) == 1
    st, m = pre[0]
    assert m["trades_1h"] == 200 and m["volume_1h_usd"] == 30_000 and 0.6 < m["buy_share"] < 0.7
    assert m["curve_liquidity_usd"] == 70 * 150


def test_tracker_ignores_confirmations():
    t = Tracker()
    t.handle({"message": "Successfully subscribed"})
    assert not t.tokens


# ---- lane gates -------------------------------------------------------------------

def test_lane_a_uses_curve_liquidity_for_bonding_curve_tokens(monkeypatch):
    monkeypatch.setattr(lanes, "sol_usd", lambda: 150.0)
    monkeypatch.setattr(lanes.dexscreener, "main_pair", lambda mint: {
        "dexId": "pumpfun", "marketCap": 60_000, "volume": {"h1": 25_000}, "txns": {"h1": {"buys": 120, "sells": 80}}})
    sm = {"age_min": 40, "curve_liquidity_usd": 12_000, "mcap_usd": 50_000, "volume_1h_usd": 21_000,
          "trades_1h": 160, "buy_share": 0.6, "migrated": False}
    ok, m, fails = lanes.check_lane_a(sm, "x")
    assert ok, fails
    assert m["liquidity_basis"] == "bonding curve SOL" and m["trades_1h"] == 200
    sm["age_min"] = 5
    ok, _, fails = lanes.check_lane_a(sm, "x")
    assert not ok and fails[0].startswith("age")


def test_surge_ratio_counts_empty_hours_as_zero():
    now = 1_000_000 * 3600 + 1800
    h = int(now // 3600 * 3600)
    candles = [[h, 0, 0, 0, 0, 50_000]] + [[h - 3600 * k, 0, 0, 0, 0, 1_000] for k in range(2, 170, 2)]
    sr = lanes.surge_ratio(candles, now)
    assert sr["avg_hour_7d_usd"] == pytest.approx(84 * 1000 / 168, rel=0.02)
    assert sr["ratio"] == pytest.approx(100, rel=0.05)


def test_lane_b_skips_ohlcv_for_young_tokens():
    calls = []
    c = {"mint": "m", "pool": "p", "created_at": NOW - 2 * 86400, "liquidity_usd": 50_000, "traders_1h": 200}
    ok, m, fails = lanes.check_lane_b(c, ohlcv=lambda p: calls.append(p) or [], now=NOW)
    assert not ok and not calls
    c["created_at"] = NOW - 30 * 86400
    h = int(NOW // 3600 * 3600)
    ok, m, fails = lanes.check_lane_b(c, ohlcv=lambda p: [[h, 0, 0, 0, 0, 30_000], [h - 7200, 0, 0, 0, 0, 16_800]], now=NOW)
    assert ok and m["ratio"] == pytest.approx(300, rel=0.05)


# ---- staged screening -------------------------------------------------------------

def col(**kw):
    return TokenCollector(MINT, rpc=FakeRpc(**kw), dex=FakeDex(), rug=FakeRug(), now=NOW)


def test_stage2_early_exit_skips_holder_checks(tmp_path):
    conn = db.connect(tmp_path / "s.db")
    c = col(mint_authority="Auth")
    res = stages.screen_staged(MINT, "new", {"x": 1}, conn=conn, collector=c)
    assert res["early_exit"] and res["final_verdict"] == "avoid"
    assert "skipped" in res["snapshot"]["views"]["holders"]["error"]
    assert c.rpc.calls == 1  # only the mint account was read
    sid = db.save_screening(conn, res, lane="new")
    row = conn.execute("SELECT lane, stage_reached FROM screenings WHERE id = ?", (sid,)).fetchone()
    assert tuple(row) == ("new", 2)


def test_stage3_skipped_without_budget_and_deployer_history(tmp_path, monkeypatch):
    conn = db.connect(tmp_path / "s.db")
    conn.execute("INSERT INTO launches (mint, creator, created_at, last_trade_at, last_mcap_sol, peak_mcap_sol) "
                 "VALUES ('old1', 'devX', ?, ?, 20, 40)", (time.time() - 7200, time.time() - 7000))
    conn.commit()
    monkeypatch.setattr(config, "HELIUS_API_KEY", "k")
    monkeypatch.setattr(config, "DAILY_CREDIT_CAP", 500)
    monkeypatch.setattr(credits, "used_today", lambda: 0)
    c = col(fresh=False)
    c._cache["rugcheck"] = {"available": True, "creator": None, "lp_locked_pct": 100}
    res = stages.screen_staged(MINT, "new", {}, conn=conn, collector=c, creator="devX")
    assert "credit budget" in res["deep"]["skipped"]
    assert res["snapshot"]["views"]["deployer_history"]["launches_seen"] == 1
    assert res["snapshot"]["views"]["deployer_history"]["died"] == 1


def test_revival_view_added_for_lane_b(tmp_path):
    conn = db.connect(tmp_path / "s.db")
    res = stages.screen_staged(MINT, "revival", {}, conn=conn, collector=col(fresh=False), deep_mode="off",
                               revival_fn=lambda c: {"surge_buyers_1h": 42})
    assert res["snapshot"]["views"]["revival"]["surge_buyers_1h"] == 42


def test_outage_does_not_wipe_followed_tokens():
    t = Tracker()
    t0 = 1_000_000.0
    t.handle(create("a"), t0)
    for i in range(50):
        t.handle(trade("a", trader=f"w{i}"), t0 + 60 + i)
    # PC sleeps for 2 hours; feed resumes.
    t.blind_until = t0 + 2 * 3600
    t.prune(t0 + 2 * 3600 + 60)
    assert "a" in t.tokens


def test_outcome_type_split():
    from screener.pipeline import outcome_type
    assert outcome_type(30_000, 0.0, 250) == "pulled"       # stale price, pool emptied
    assert outcome_type(30_000, 9_000, -85) == "faded"
    assert outcome_type(500, 0, -90) == "invalid"
    assert outcome_type(3_000, 800, -40) == "dead"
    assert outcome_type(None, None, 10) == "alive"


def test_rules_v2_makes_unlocked_lp_critical_and_mutes_noisy_flags():
    from screener import rules
    views = {"market": {"found": True, "dex": "pumpswap", "liquidity_usd": 30_000, "market_cap_usd": 60_000,
                        "pair_age_hours": 0.1},
             "authorities": {"mint_authority_active": False}, "holders": {"top10_wallet_pct": 5, "top1_wallet_pct": 1},
             "fresh_wallets": {}, "rugcheck": {"available": True, "lp_locked_pct": 0}, "deployer": {}}
    assert rules.evaluate(views)["verdict"] == "no_major_red_flags"
    assert rules.evaluate(views, version=2)["verdict"] == "avoid"
    views["market"]["dex"] = "pumpfun"   # bonding curve: no LP to pull
    v2 = rules.evaluate(views, version=2)
    assert v2["verdict"] == "no_major_red_flags" and v2["risk_score"] == 0


def test_lane_a_ignores_junk_dexscreener_pair(monkeypatch):
    monkeypatch.setattr(lanes, "sol_usd", lambda: 150.0)
    monkeypatch.setattr(lanes.dexscreener, "main_pair", lambda mint: {
        "dexId": "pumpswap", "marketCap": 1, "liquidity": {"usd": 2}, "volume": {"h1": 348}, "txns": {"h1": {"buys": 1, "sells": 1}}})
    sm = {"age_min": 40, "curve_liquidity_usd": 12_000, "mcap_usd": 50_000, "volume_1h_usd": 25_000,
          "trades_1h": 200, "buy_share": 0.6, "migrated": False}
    ok, m, fails = lanes.check_lane_a(sm, "x")
    assert ok, fails


def test_no_stream_trades_means_no_drop_and_dex_due():
    t = Tracker()
    t0 = 1_000_000.0
    t.handle(create("a"), t0)
    t.handle({"message": "error: something"}, t0)
    t.prune(t0 + 30 * 60)
    assert "a" in t.tokens and t.stats["other_msgs"] == 1
    due = t.dex_due(t0 + 30 * 60, 15)
    assert [s.mint for s in due] == ["a"]
    t.drop("a")
    assert not t.tokens and t.to_unsubscribe == ["a"]


def test_curve_liquidity_estimated_from_mcap(monkeypatch):
    monkeypatch.setattr(lanes, "sol_usd", lambda: 55.0)
    monkeypatch.setattr(lanes.dexscreener, "main_pair", lambda mint: {
        "dexId": "pumpfun", "marketCap": 20_000, "volume": {"h1": 25_000}, "txns": {"h1": {"buys": 120, "sells": 80}}})
    sm = {"age_min": 30, "curve_liquidity_usd": 1_700, "mcap_usd": 1_600, "migrated": False}
    ok, m, fails = lanes.check_lane_a(sm, "x")
    # 20k/55 = 364 SOL mcap -> vSol ~108 SOL -> ~$5.9k
    assert 5_500 < m["liquidity_usd"] < 6_500 and ok, fails
