"""Command-line entry point.

  python cli.py screen <mint>            screen one token (agent + rules)
  python cli.py screen <mint> --no-agent rules only, no API cost
  python cli.py scan --n 20              screen the newest Solana pools and save them
  python cli.py scan --repeat 6 --every 20   six rounds, 20 minutes apart (skips tokens already screened)
  python cli.py list                     table of stored screenings with key numbers
  python cli.py inspect <id|mint>        full detail: market, contract, holders, deployer, flags, links
  python cli.py export                   all screenings to data/screenings.csv (open in Excel)
  python cli.py watch                    live feed: new launches (Lane A) + revivals (Lane B), staged, credit-capped
  python cli.py revivals                 one Lane B pass now
  python cli.py credits                  Helius credits per day and per lane
  python cli.py coverage                 launches seen vs gated vs screened
  python cli.py deep <mint>              profile top-10 holders: insider links, snipers, clusters, PnL
  python cli.py label --horizon 6        record outcomes for screenings older than 6h
  python cli.py evaluate --horizon 6     compare agent vs rules on labelled screenings
  python cli.py report --since 2026-12-06   label + evaluate in one go, saved to data/report_<date>.md
"""
import argparse
import json
import sys
import time

from screener import config, db, evaluate, pipeline, report
from screener.collector import utc


def print_result(res: dict) -> None:
    m = res["snapshot"]["views"].get("market", {})
    print(f"\n{m.get('symbol') or '?'}  {res['mint']}  ({utc(res['snapshot']['taken_at'])})")
    print(f"FINAL VERDICT: {res['final_verdict'].upper()}")
    if res.get("override_note"):
        print(f"  ({res['override_note']})")
    print(f"\nRules baseline: {res['rules']['verdict']}  score {res['rules']['risk_score']}/100")
    for f in res["rules"]["flags"]:
        print(f"  [{f['severity']:<8}] {f['detail']}")
    if res["rules"]["missing_data"]:
        print(f"  missing data: {', '.join(res['rules']['missing_data'])}")
    if res.get("agent"):
        v = res["agent"]["verdict"]
        print(f"\nAgent ({res['agent']['model']}, {res['agent']['tool_calls']} tool calls, ${res['cost_usd']:.4f}):")
        print(f"  {v['verdict']}  score {v['risk_score']}/100  confidence {v['confidence']}")
        for r in v["key_reasons"]:
            print(f"  - {r}")
        if v["data_gaps"]:
            print(f"  gaps: {'; '.join(v['data_gaps'])}")
        print(f"  {v['summary']}")
        print(f"  tools used: {', '.join(t['tool'] for t in res['agent']['trace'])}")
    elif res.get("agent_error"):
        print(f"\nAgent failed: {res['agent_error']}")
    print("\nNot financial advice. 'No major red flags' does not mean safe.")


def run_scan(conn, args, already: set) -> None:
    print("Finding new tokens...")
    mints = pipeline.discover_new_tokens(args.n, args.min_liquidity, exclude=already)
    print(f"Screening {len(mints)} new tokens...")
    total = 0.0
    for i, mint in enumerate(mints, 1):
        try:
            res = pipeline.screen(mint, use_agent=not args.no_agent)
        except Exception as e:  # keep the batch going; one bad token shouldn't stop it
            if type(e).__name__ == "CreditCapReached":
                print(f"Stopping: {e}")
                break
            print(f"{i:>3}. {mint}  ERROR {e}")
            continue
        db.save_screening(conn, res)
        total += res["cost_usd"]
        sym = res["snapshot"]["views"].get("market", {}).get("symbol") or "?"
        agent_v = res["agent"]["verdict"]["verdict"] if res.get("agent") else "-"
        print(f"{i:>3}. {sym[:12]:<12} rules={res['rules']['verdict']:<19} score={res['rules']['risk_score']:<4}"
              f"agent={agent_v:<19} final={res['final_verdict']}")
        k = report.key_metrics(res["snapshot"]["views"])
        fmt = lambda x, suf="": "n/a" if x is None else f"{x:,.0f}{suf}" if isinstance(x, (int, float)) else f"{x}{suf}"
        print(f"       liq ${fmt(k['liquidity_usd'])}  mcap ${fmt(k['market_cap_usd'])}  age {fmt(k['pair_age_hours'], 'h')}  "
              f"top10 {fmt(k['top10_wallet_pct'], '%')}  fresh {fmt(k['fresh_wallet_pct'], '%')}  "
              f"dev {fmt(k['deployer_holds_pct'], '%')}  b/s {k['buy_sell_ratio_24h'] or 'n/a'}  "
              f"mint {k['mint_authority'] or 'n/a'}  freeze {k['freeze_authority'] or 'n/a'}")
        codes = [f["code"] for f in res["rules"]["flags"]]
        print(f"       flags: {', '.join(codes) or 'none'}")
        print(f"       https://dexscreener.com/solana/{mint}")
        if res["snapshot"]["errors"]:
            print(f"       data errors: {'; '.join(f'{k}: {v[:80]}' for k, v in res['snapshot']['errors'].items())}")
    n_total = conn.execute("SELECT COUNT(*) FROM screenings").fetchone()[0]
    print(f"Done. Agent cost: ${total:.4f}. Total screenings in database: {n_total}")


def since_filter(rows, since: str | None):
    if not since:
        return rows
    import datetime as _dt
    cut = _dt.datetime.fromisoformat(since).replace(tzinfo=_dt.timezone.utc).timestamp()
    return [r for r in rows if r["screened_at"] >= cut]


def run_report(conn, horizon: float, since: str | None) -> int:
    """One command for the out-of-sample test: label what's due, evaluate, save the text."""
    rows = since_filter(db.pending_outcomes(conn, horizon), since)  # never label old screenings late
    print(f"Labelling {len(rows)} screenings at {horizon:g}h...")
    for row in rows:
        out = pipeline.label_outcome(row)
        if out is not None:
            db.save_outcome(conn, row["id"], horizon, out["price"], out["liq"], out["ret"], out["rugged"])
    lines = [f"# Screener report: {horizon:g}h horizon, screenings since {since or 'the start'} (UTC)",
             f"Generated {time.strftime('%Y-%m-%d %H:%M')} local time.", ""]
    found = False
    n_all = len(since_filter(db.labelled(conn, horizon), since))
    for lane in (None, "scan", "new", "revival"):
        lrows = since_filter(db.labelled(conn, horizon, lane), since)
        if not lrows or (lane and len(lrows) == n_all):
            continue  # skip empty lanes, and a lane that is the whole sample (already shown as 'all')
        found = True
        lines += [f"## Lane: {lane or 'all'} (n={len(lrows)})", f"Outcome types: {evaluate.outcome_counts(lrows)}", ""]
        for target in ("pulled", "rugged"):
            lines += [f"### Target: {target}", "```", evaluate.format_report(evaluate.compare(lrows, target), horizon), "```", ""]
    if not found:
        print("No labelled screenings in that window yet. Screenings need to be at least "
              f"{horizon:g}h old before they can be labelled.")
        return 1
    text = "\n".join(lines)
    out = config.ROOT / "data" / f"report_{since or 'all'}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text)
    print(f"\nSaved to {out}")
    return 0


def run_demo(n: int, seed: int) -> int:
    import random
    from collections import Counter

    from screener import demo
    from screener.collector import TokenCollector

    print("=" * 78)
    print("DEMO MODE: simulated tokens, simulated outcomes, offline stand-in instead of Claude.")
    print("It shows the pipeline working end to end. The numbers are NOT real accuracy results.")
    print("=" * 78)
    path = config.ROOT / "data" / "demo.db"
    path.unlink(missing_ok=True)
    conn = db.connect(path)
    rng = random.Random(seed + 1)
    tokens = demo.make_universe(n, seed)
    print(f"\n{'#':>3} {'symbol':<7}{'archetype (hidden)':<20}{'rules':<20}{'agent':<20}{'final':<20}{'outcome'}")
    for t in tokens:
        col = TokenCollector(t["mint"], rpc=demo.SimRpc(t), dex=demo.SimDex(t), rug=demo.SimRug(t), now=demo.NOW)
        res = pipeline.screen(t["mint"], client=demo.OfflineAgentClient(), collector=col)
        res["agent"]["model"] = "offline-stand-in"
        sid = db.save_screening(conn, res)
        out = demo.simulate_outcome(t, rng)
        db.save_outcome(conn, sid, 6, out["price"], out["liq"], out["ret"], out["rugged"])
        print(f"{t['i'] + 1:>3} {t['symbol']:<7}{t['archetype']:<20}{res['rules']['verdict']:<20}"
              f"{res['agent']['verdict']['verdict']:<20}{res['final_verdict']:<20}"
              f"{'RUGGED' if out['rugged'] else 'alive'} {out['ret']:+.0f}%")
    print(f"\nArchetype mix: {dict(Counter(t['archetype'] for t in tokens))}")
    print()
    print(evaluate.format_report(evaluate.compare(db.labelled(conn, 6)), 6))
    print(f"\nSaved to {path}. View it with: SCREENER_DB={path} streamlit run app.py")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Solana token screening agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("screen")
    s.add_argument("mint")
    s.add_argument("--no-agent", action="store_true")
    s.add_argument("--json", action="store_true")
    sc = sub.add_parser("scan")
    sc.add_argument("--n", type=int, default=20)
    sc.add_argument("--min-liquidity", type=float, default=3_000)
    sc.add_argument("--no-agent", action="store_true")
    sc.add_argument("--repeat", type=int, default=1, help="number of scan rounds")
    sc.add_argument("--every", type=float, default=20, help="minutes between rounds")
    lb = sub.add_parser("label")
    lb.add_argument("--horizon", type=float, default=6)
    ev = sub.add_parser("evaluate")
    ev.add_argument("--horizon", type=float, default=6)
    ev.add_argument("--lane", choices=["scan", "new", "revival"], help="evaluate one lane only (default: all)")
    ev.add_argument("--target", choices=["rugged", "pulled", "dead_any"], default="rugged",
                    help="pulled = liquidity removed (the rug the screener targets); rugged = the original label")
    ev.add_argument("--since", help="only screenings on/after this date, e.g. 2026-12-05 (for out-of-sample tests)")
    rp = sub.add_parser("report", help="label due screenings, then evaluate (pulled + rugged, per lane) and save a report")
    rp.add_argument("--horizon", type=float, default=6)
    rp.add_argument("--since", help="only screenings on/after this date (UTC), e.g. 2026-12-06")
    wt = sub.add_parser("watch", help="live feed -> free gates -> staged screening (Ctrl+C to stop)")
    wt.add_argument("--lanes", default="new,revival", help="new, revival, or both (default)")
    wt.add_argument("--deep", choices=["auto", "off", "always"], default="auto",
                    help="auto: deep holder profiling only for tokens that aren't 'avoid' and only within the credit cap")
    rv = sub.add_parser("revivals", help="one Lane B pass now: find surging old tokens and screen them")
    rv.add_argument("--deep", choices=["auto", "off", "always"], default="off")
    sub.add_parser("credits", help="Helius credits used per day and the cap")
    cv = sub.add_parser("coverage", help="launches seen vs gated vs screened")
    cv.add_argument("--hours", type=float, default=24)
    dp = sub.add_parser("deep", help="profile the top-10 holders: type, insider links, entry, PnL (needs Helius key)")
    dp.add_argument("mint")
    dp.add_argument("--pages", type=int, default=3, help="pages of 100 transactions read per wallet")
    ins = sub.add_parser("inspect", help="full detail for a stored screening")
    ins.add_argument("target", help="mint address, or screening id from `list`")
    ls = sub.add_parser("list", help="table of stored screenings with key numbers")
    ls.add_argument("--limit", type=int, default=50)
    ls.add_argument("--verdict", choices=["avoid", "caution", "no_major_red_flags"])
    ex = sub.add_parser("export", help="write all screenings with key numbers to a CSV")
    ex.add_argument("--out", default="data/screenings.csv")
    dm = sub.add_parser("demo", help="no keys, no network: simulated tokens and outcomes")
    dm.add_argument("--n", type=int, default=40)
    dm.add_argument("--seed", type=int, default=7)
    args = p.parse_args(argv)

    if args.cmd == "demo":
        return run_demo(args.n, args.seed)

    if not config.HELIUS_API_KEY and args.cmd in ("screen", "scan"):
        print("Note: HELIUS_API_KEY not set, using the public Solana RPC. It rate-limits the holder checks,\n"
              "      so expect INSUFFICIENT_DATA flags. A free key from helius.dev fixes this.", file=sys.stderr)
    conn = db.connect()

    if args.cmd == "screen":
        res = pipeline.screen(args.mint, use_agent=not args.no_agent)
        db.save_screening(conn, res)
        if args.json:
            print(json.dumps({k: res[k] for k in ("mint", "final_verdict", "rules", "agent")}, indent=2, default=str))
        else:
            print_result(res)
            row = conn.execute("SELECT * FROM screenings WHERE mint = ? ORDER BY id DESC LIMIT 1", (args.mint,)).fetchone()
            print(report.format_detail(row))

    elif args.cmd == "scan":
        for rnd in range(1, args.repeat + 1):
            if args.repeat > 1:
                print(f"\n=== Round {rnd}/{args.repeat} ({time.strftime('%H:%M')}) ===")
            already = {r[0] for r in conn.execute("SELECT DISTINCT mint FROM screenings")}
            run_scan(conn, args, already)
            if rnd < args.repeat:
                print(f"Next round in {args.every:g} minutes (Ctrl+C to stop).")
                time.sleep(args.every * 60)

    elif args.cmd == "watch":
        import asyncio
        from screener import watch
        if not config.HELIUS_API_KEY:
            print("watch needs HELIUS_API_KEY in .env (free at helius.dev).")
            return 1
        print("Watching. Ctrl+C to stop; everything is saved as it goes.")
        try:
            asyncio.run(watch.run(deep_mode=args.deep, lanes_on=set(args.lanes.split(","))))
        except KeyboardInterrupt:
            print("\nStopped.")

    elif args.cmd == "revivals":
        from screener import watch
        w = watch.Worker(deep_mode=args.deep, lanes_on={"revival"})
        print("Looking for revivals (tokens >= 7 days old with a volume surge)...")
        w.scan_revivals()
        c = w.counts["revival"]
        print(f"Candidates {c['candidates']}, gate-checked {c['gate_checked']}, passed {c['gated']}, screened {c['screened']}.")

    elif args.cmd == "credits":
        from screener import credits
        print(f"Daily cap: {config.DAILY_CREDIT_CAP:,} credits (set DAILY_CREDIT_CAP in .env to change)")
        print(f"Costs used: RPC call = {config.HELIUS_CREDITS['rpc']}, enhanced transactions page = "
              f"{config.HELIUS_CREDITS['enhanced_tx']}. Check these against your Helius dashboard.")
        for day, cr, calls in credits.history():
            print(f"  {day}  {cr:>8,} credits  {calls:>6,} calls")
        rows = conn.execute("SELECT lane, COUNT(*), AVG(credits_used), SUM(credits_used) FROM screenings "
                            "WHERE credits_used IS NOT NULL GROUP BY lane").fetchall()
        for lane, n, avg, tot in rows:
            print(f"  lane {lane:<8} {n} screenings, avg {avg:,.0f} credits/token, total {tot:,}")

    elif args.cmd == "coverage":
        since = time.time() - args.hours * 3600
        for lane in ("new", "revival"):
            r = conn.execute("SELECT * FROM coverage WHERE lane = ? AND at >= ? ORDER BY at DESC LIMIT 1", (lane, since)).fetchone()
            if r:
                print(f"{lane:<8} seen {r['seen'] or 0:,}  gated {r['gated']}  screened {r['screened']}  deep {r['deep']}  "
                      f"(latest report {time.strftime('%H:%M', time.localtime(r['at']))}, counts since watcher start)")
        n = conn.execute("SELECT COUNT(*), SUM(gate_passed_at IS NOT NULL), SUM(migrated) FROM launches WHERE created_at >= ?",
                         (since,)).fetchone()
        print(f"Launches stored (last {args.hours:g}h): {n[0] or 0:,}, passed Lane A gate: {n[1] or 0}, migrated: {n[2] or 0}")

    elif args.cmd == "deep":
        from screener import deep
        if not config.HELIUS_API_KEY:
            print("Deep analysis needs HELIUS_API_KEY in .env (free at helius.dev).")
            return 1
        print(f"Analysing top holders of {args.mint} ({args.pages * 100} txs per wallet, takes about a minute)...")
        from screener import credits, stages
        with credits.Meter() as meter:
            rep = deep.analyze(args.mint, max_pages=args.pages, hist=stages.CachedHistory(conn))
        print(f"Helius credits used: {meter.credits:,} (today: {credits.used_today():,}/{config.DAILY_CREDIT_CAP:,})")
        conn.execute("INSERT INTO deep_reports VALUES (?,?,?,?)", (args.mint, time.time(), meter.credits, json.dumps(rep, default=str)))
        conn.commit()
        out_dir = config.ROOT / "data" / "deep"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{args.mint}.json").write_text(json.dumps(rep, indent=2, default=str))
        print(deep.format_deep(rep))
        print(f"Saved raw results to data/deep/{args.mint}.json")

    elif args.cmd == "inspect":
        t = args.target
        row = (conn.execute("SELECT * FROM screenings WHERE id = ?", (int(t),)).fetchone() if t.isdigit()
               else conn.execute("SELECT * FROM screenings WHERE mint = ? ORDER BY screened_at DESC LIMIT 1", (t,)).fetchone())
        if not row:
            print("Not found. Use `python cli.py list` to see ids, or `screen <mint>` first.")
            return 1
        print(report.format_detail(row))
        outs = conn.execute("SELECT * FROM outcomes WHERE screening_id = ? ORDER BY horizon_hours", (row["id"],)).fetchall()
        for o in outs:
            ret = "n/a" if o["return_pct"] is None else f"{o['return_pct']:+.0f}%"
            print(f"OUTCOME at {o['horizon_hours']:g}h: {'RUGGED' if o['rugged'] else 'alive'}, return {ret}, "
                  f"liquidity ${o['liquidity_usd'] or 0:,.0f}")

    elif args.cmd in ("list", "export"):
        import pandas as pd
        q, params = "SELECT * FROM screenings", []
        if args.cmd == "list" and args.verdict:
            q, params = q + " WHERE final_verdict = ?", [args.verdict]
        q += " ORDER BY screened_at DESC"
        if args.cmd == "list":
            q += f" LIMIT {int(args.limit)}"
        df = pd.DataFrame([report.summary_row(r) for r in conn.execute(q, params).fetchall()])
        if df.empty:
            print("No screenings yet.")
            return 1
        if args.cmd == "export":
            df.to_csv(args.out, index=False)
            print(f"Wrote {len(df)} rows to {args.out}")
        else:
            with pd.option_context("display.max_rows", None, "display.width", 200, "display.float_format", "{:,.1f}".format):
                print(df.drop(columns=["mint"]).to_string(index=False))
            print("\nDetail for one token: python cli.py inspect <id>")

    elif args.cmd == "label":
        rows = db.pending_outcomes(conn, args.horizon)
        print(f"{len(rows)} screenings to label at {args.horizon:g}h")
        for row in rows:
            out = pipeline.label_outcome(row)
            if out is None:
                continue
            db.save_outcome(conn, row["id"], args.horizon, out["price"], out["liq"], out["ret"], out["rugged"])
            ret = "n/a" if out["ret"] is None else f"{out['ret']:+.0f}%"
            print(f"  {row['symbol'] or row['mint'][:8]:<12} {'RUGGED' if out['rugged'] else 'alive':<7} return {ret}")

    elif args.cmd == "report":
        return run_report(conn, args.horizon, args.since)

    elif args.cmd == "evaluate":
        rows = since_filter(db.labelled(conn, args.horizon, args.lane), args.since)
        if args.since:
            print(f"Screenings since {args.since} (UTC)")
        if rows:
            print(f"Outcome types: {evaluate.outcome_counts(rows)}")
        if args.lane:
            print(f"Lane: {args.lane}")
        if not rows:
            print("No labelled screenings yet. Run `scan`, wait, then `label`.")
            return 1
        print(evaluate.format_report(evaluate.compare(rows, args.target), args.horizon))
    return 0


if __name__ == "__main__":
    sys.exit(main())
