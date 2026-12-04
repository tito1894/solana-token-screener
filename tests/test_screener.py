from screener import config, db, evaluate, rules
from screener.agent import run_agent
from screener.collector import TokenCollector
from screener.pipeline import screen
from tests.fakes import (DEPLOYER, MINT, NOW, FakeAnthropic, FakeDex, FakeRpc, FakeRug, block, tool_call,
                         verdict)


def collector(**rpc_kw):
    dex_kw = {k: rpc_kw.pop(k) for k in list(rpc_kw) if k == "liquidity"}
    return TokenCollector(MINT, rpc=FakeRpc(**rpc_kw), dex=FakeDex(**dex_kw), rug=FakeRug(), now=NOW)


def test_holders_exclude_pool_and_compute_concentration():
    h = collector().holders()
    assert h["program_owned_pct"] == 40.0
    assert h["top10_wallet_pct"] == 50.0  # 10 wallets x 5%
    assert all(not w["program_owned"] for w in h["top_wallets"])


def test_fresh_wallets_detected_and_old_wallets_not():
    assert collector(fresh=True).fresh_wallets()["fresh_count"] == 10
    assert collector(fresh=False).fresh_wallets()["fresh_count"] == 0


def test_rules_critical_authority_means_avoid():
    c = collector(mint_authority="SomeAuth", fresh=False)
    res = rules.evaluate(c.collect_all()["views"])
    assert res["verdict"] == "avoid" and res["has_critical"]
    assert "MINT_AUTHORITY_ACTIVE" in {f["code"] for f in res["flags"]}


def test_rules_clean_token_with_old_wallets():
    c = collector(fresh=False)
    res = rules.evaluate(c.collect_all()["views"])
    codes = {f["code"] for f in res["flags"]}
    assert "FRESH_WALLETS_HEAVY" not in codes
    assert "TOP10_CONCENTRATION_EXTREME" in codes  # 50% in top 10


def test_deployer_found_via_rugcheck():
    d = collector().deployer()
    assert d["address"] == DEPLOYER and d["deployer_holds_pct"] == 5.0


def test_agent_loop_calls_tools_then_submits():
    client = FakeAnthropic([
        ([block(type="thinking", thinking=""), tool_call("get_token_authorities", "t1"),
          tool_call("get_holder_distribution", "t2")], "tool_use"),
        ([tool_call("submit_verdict", "t3", verdict("avoid", 80))], "tool_use"),
    ])
    out = run_agent(collector(), client=client, model="claude-haiku-5-5")
    assert out["verdict"]["verdict"] == "avoid" and out["tool_calls"] == 2
    # Both tool results go back in ONE user message, and the assistant turn is kept as-is.
    second = client.requests[1]["messages"]
    assert second[-1]["role"] == "user" and len(second[-1]["content"]) == 2
    assert second[-2]["content"][0].type == "thinking"


def test_agent_tool_budget_enforced():
    config.AGENT_MAX_TOOL_CALLS, old = 1, config.AGENT_MAX_TOOL_CALLS
    try:
        client = FakeAnthropic([
            ([tool_call("get_market_data", "a"), tool_call("get_deployer_profile", "b")], "tool_use"),
            ([tool_call("submit_verdict", "c", verdict())], "tool_use"),
        ])
        out = run_agent(collector(), client=client)
        results = client.requests[1]["messages"][-1]["content"]
        assert out["tool_calls"] == 1 and results[1]["is_error"]
    finally:
        config.AGENT_MAX_TOOL_CALLS = old


def test_guardrail_overrides_agent_on_critical_flag():
    client = FakeAnthropic([([tool_call("submit_verdict", "x", verdict("no_major_red_flags", 5))], "tool_use")])
    res = screen(MINT, client=client, collector=collector(freeze_authority="Auth"))
    assert res["agent"]["verdict"]["verdict"] == "no_major_red_flags"
    assert res["final_verdict"] == "avoid" and res["override_note"]


def test_db_roundtrip_and_evaluation(tmp_path):
    conn = db.connect(tmp_path / "t.db")
    for i, (fa, rug) in enumerate([("Auth", True), (None, False), (None, True), ("Auth", False)]):
        res = screen(MINT, use_agent=False, collector=collector(freeze_authority=fa, fresh=False))
        res["snapshot"]["taken_at"] = NOW
        sid = db.save_screening(conn, res)
        db.save_outcome(conn, sid, 6, 0.001, 1000, -90 if rug else 10, rug)
    rows = db.labelled(conn, 6)
    r = evaluate.compare(rows)
    assert r["rules"]["n"] == 4
    assert "precision" in evaluate.format_report(r, 6)


def test_demo_runs_end_to_end(tmp_path, monkeypatch, capsys):
    import cli
    monkeypatch.setattr(config, "ROOT", tmp_path)
    assert cli.main(["demo", "--n", "12"]) == 0
    out = capsys.readouterr().out
    assert "DEMO MODE" in out and "naive_flag_all" in out


def test_discovery_paginates_and_picks_non_sol_side(monkeypatch):
    from screener import pipeline
    from screener.sources import geckoterminal as gt
    sol = "So11111111111111111111111111111111111111112"

    def fake_page_json(url, params=None, **kw):
        p = params["page"]
        return {"data": [{"attributes": {"address": f"pool{p}{i}", "reserve_in_usd": "100" if i % 2 else "9000"},
                          "relationships": {"base_token": {"data": {"id": f"solana_{sol}"}},
                                            "quote_token": {"data": {"id": f"solana_tok{p}_{i}"}}}}
                         for i in range(20)]}
    monkeypatch.setattr(gt, "get_json", fake_page_json)
    mints = pipeline.discover_new_tokens(25, 5_000, verbose=False)
    assert len(mints) == 25 and all(m.startswith("tok") for m in mints)


def test_two_medium_flags_are_at_least_caution():
    views = {"market": {"found": True, "liquidity_usd": 50_000, "market_cap_usd": 500_000, "dex": "raydium"},
             "authorities": {"mint_authority_active": False}, "holders": {"top10_wallet_pct": 10, "top1_wallet_pct": 2},
             "fresh_wallets": {}, "rugcheck": {"available": True, "lp_locked_pct": 0},
             "deployer": {"history_capped": True, "age_days_seen": 1, "tx_count_seen": 100}}
    res = rules.evaluate(views)
    assert {f["code"] for f in res["flags"]} == {"SERIAL_DEPLOYER_PATTERN", "LP_NOT_LOCKED"}
    assert res["verdict"] == "caution"


def test_inspect_list_export(tmp_path, monkeypatch, capsys):
    import cli
    monkeypatch.setattr(config, "ROOT", tmp_path)
    cli.main(["demo", "--n", "5"])
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "data" / "demo.db")
    assert cli.main(["list"]) == 0
    assert cli.main(["inspect", "1"]) == 0
    assert cli.main(["export", "--out", str(tmp_path / "x.csv")]) == 0
    out = capsys.readouterr().out
    assert "HOLDERS" in out and "RULE FLAGS" in out and (tmp_path / "x.csv").exists()
