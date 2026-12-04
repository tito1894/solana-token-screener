"""Detailed, human-readable views of a stored screening. Presentation only:
everything here is read from the saved snapshot, so it never changes a verdict."""
import json

from .collector import utc


def links(mint: str, pair: str | None = None) -> dict:
    return {
        "DexScreener": f"https://dexscreener.com/solana/{pair or mint}",
        "Solscan": f"https://solscan.io/token/{mint}",
        "RugCheck": f"https://rugcheck.xyz/tokens/{mint}",
    }


def key_metrics(views: dict) -> dict:
    """One flat row of the numbers a trader looks at first."""
    m, a, h = views.get("market", {}), views.get("authorities", {}), views.get("holders", {})
    f, d, r = views.get("fresh_wallets", {}), views.get("deployer", {}), views.get("rugcheck", {})
    b, s = m.get("buys_24h"), m.get("sells_24h")
    return {
        "liquidity_usd": m.get("liquidity_usd"),
        "market_cap_usd": m.get("market_cap_usd"),
        "liq_to_mcap_pct": round(100 * m["liquidity_usd"] / m["market_cap_usd"], 1)
        if m.get("liquidity_usd") and m.get("market_cap_usd") else None,
        "volume_24h_usd": m.get("volume_24h_usd"),
        "pair_age_hours": m.get("pair_age_hours"),
        "price_change_1h_pct": m.get("price_change_1h_pct"),
        "buy_sell_ratio_24h": round(b / s, 2) if b and s else None,
        "mint_authority": "ACTIVE" if a.get("mint_authority_active") else ("revoked" if a else None),
        "freeze_authority": "ACTIVE" if a.get("freeze_authority_active") else ("revoked" if a else None),
        "top1_wallet_pct": h.get("top1_wallet_pct"),
        "top10_wallet_pct": h.get("top10_wallet_pct"),
        "pools_pct": h.get("program_owned_pct"),
        "fresh_wallets": f"{f['fresh_count']}/{f['checked']}" if "checked" in f else None,
        "fresh_wallet_pct": f.get("fresh_pct_of_supply"),
        "deployer_holds_pct": d.get("deployer_holds_pct"),
        "deployer_age_days": d.get("age_days_seen"),
        "deployer_txs_seen": (f"{d['tx_count_seen']}+" if d.get("history_capped") else d.get("tx_count_seen")) if d else None,
        "lp_locked_pct": r.get("lp_locked_pct"),
        "rugcheck_score": r.get("score_normalised"),
        "has_socials": m.get("has_socials"),
    }


def _money(x):
    return "n/a" if x is None else f"${x:,.0f}"


def _v(x, suffix=""):
    return "n/a" if x is None else f"{x}{suffix}"


def format_detail(row) -> str:
    """Full text report for one stored screening (a sqlite3.Row from the screenings table)."""
    snap = json.loads(row["snapshot_json"])
    views = snap["views"]
    m, h, f, d = views.get("market", {}), views.get("holders", {}), views.get("fresh_wallets", {}), views.get("deployer", {})
    k = key_metrics(views)
    flags = json.loads(row["flags_json"] or "[]")
    agent = json.loads(row["agent_json"] or "{}") or {}
    out = []
    w = out.append
    w("=" * 78)
    w(f"{m.get('symbol') or '?'}  ({m.get('name') or ''})   screened {utc(row['screened_at'])}")
    w(f"Mint: {row['mint']}")
    for name, url in links(row["mint"], m.get("pair_address")).items():
        w(f"  {name:<12}{url}")
    w("-" * 78)
    w(f"FINAL VERDICT: {row['final_verdict'].upper()}    rules: {row['rules_verdict']} ({row['rules_score']}/100)"
      + (f"    agent: {row['agent_verdict']} ({row['agent_score']}/100)" if row["agent_verdict"] else ""))
    if row["override_note"]:
        w(f"  {row['override_note']}")

    w("\nMARKET")
    w(f"  Liquidity {_money(k['liquidity_usd'])}   Market cap {_money(k['market_cap_usd'])}   "
      f"Liq/MCap {_v(k['liq_to_mcap_pct'], '%')}   24h volume {_money(k['volume_24h_usd'])}")
    w(f"  Pair age {_v(k['pair_age_hours'], 'h')}   DEX {m.get('dex') or 'n/a'}   pairs {_v(m.get('n_pairs'))}   "
      f"1h change {_v(k['price_change_1h_pct'], '%')}   socials listed: {_v(k['has_socials'])}")
    w(f"  24h buys/sells {_v(m.get('buys_24h'))}/{_v(m.get('sells_24h'))} (ratio {_v(k['buy_sell_ratio_24h'])})   "
      f"1h buys/sells {_v(m.get('buys_1h'))}/{_v(m.get('sells_1h'))}")

    w("\nCONTRACT")
    w(f"  Mint authority {_v(k['mint_authority'])}   Freeze authority {_v(k['freeze_authority'])}   "
      f"LP locked/burned {_v(k['lp_locked_pct'], '%')}   RugCheck score {_v(k['rugcheck_score'])}")

    w("\nHOLDERS (wallets only; pools and bonding curves excluded)")
    w(f"  Top 1 {_v(k['top1_wallet_pct'], '%')}   Top 10 {_v(k['top10_wallet_pct'], '%')}   "
      f"held by pools/programs {_v(k['pools_pct'], '%')}")
    fresh_map = {x["owner"]: x for x in f.get("wallets", [])}
    for i, wlt in enumerate(h.get("top_wallets", []), 1):
        fw = fresh_map.get(wlt["owner"], {})
        tag = "FRESH" if fw.get("fresh") else ""
        age = fw.get("age_days_seen")
        txs = f"{fw.get('tx_count_seen')}{'+' if fw.get('history_capped') else ''}" if fw else "?"
        dep = " (deployer)" if wlt["owner"] == d.get("address") else ""
        w(f"  {i:>2}. {wlt['owner'][:6]}…{wlt['owner'][-4:]}  {wlt['pct']:>6.2f}%  txs {txs:<5} "
          f"age {_v(age, 'd'):<8} {tag}{dep}")
    if "checked" in f:
        w(f"  Fresh wallets: {f['fresh_count']} of {f['checked']} hold {f['fresh_pct_of_supply']}%  ({f['definition']})")

    w("\nDEPLOYER")
    if "error" in d or not d:
        w(f"  {d.get('error', 'not checked')}")
    else:
        w(f"  {d['address']}  age {_v(d.get('age_days_seen'), 'd')}  txs {k['deployer_txs_seen']}  "
          f"SOL {_v(d.get('sol_balance'))}  holds {_v(d.get('deployer_holds_pct'), '%')}")
        w("  (Previous launches by this wallet are not tracked yet.)")

    w("\nRULE FLAGS")
    if not flags:
        w("  none")
    for fl in flags:
        w(f"  [{fl['severity']:<8}] +{fl['points']:<3} {fl['code']}: {fl['detail']}")

    v = agent.get("verdict") if isinstance(agent, dict) else None
    if v:
        w(f"\nAGENT ({agent.get('model')}, {agent.get('tool_calls')} tool calls, confidence {v.get('confidence')})")
        w(f"  {v.get('summary')}")
        for r in v.get("key_reasons", []):
            w(f"  - {r}")
        w(f"  tools used: {', '.join(t['tool'] for t in agent.get('trace', []))}")

    if snap.get("errors"):
        w("\nDATA ERRORS")
        for key, err in snap["errors"].items():
            w(f"  {key}: {err[:120]}")
    w("=" * 78)
    return "\n".join(out)


def summary_row(row) -> dict:
    views = json.loads(row["snapshot_json"])["views"]
    k = key_metrics(views)
    r1 = lambda x: None if x is None else round(x, 1)
    r0 = lambda x: None if x is None else round(x)
    return {
        "id": row["id"], "time_utc": utc(row["screened_at"])[11:16], "symbol": (row["symbol"] or "?")[:10],
        "final": row["final_verdict"], "rules": row["rules_verdict"], "rules_score": row["rules_score"],
        "agent": row["agent_verdict"] or "-",
        "liq": r0(k["liquidity_usd"]), "mcap": r0(k["market_cap_usd"]), "age_h": r1(k["pair_age_hours"]),
        "top10%": r1(k["top10_wallet_pct"]), "fresh%": r1(k["fresh_wallet_pct"]), "dev%": r1(k["deployer_holds_pct"]),
        "b/s": k["buy_sell_ratio_24h"], "mint": row["mint"],
    }
