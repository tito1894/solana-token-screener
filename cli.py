"""Command-line entry point.

  python cli.py screen <mint>            screen one token (agent + rules)
  python cli.py screen <mint> --no-agent rules only, no API cost
  python cli.py scan --n 20              screen the newest Solana pools and save them
  python cli.py scan --repeat 6 --every 20   six rounds, 20 minutes apart (skips tokens already screened)
  python cli.py label --horizon 6        record outcomes for screenings older than 6h
  python cli.py evaluate --horizon 6     compare agent vs rules on labelled screenings
"""
import argparse
import json
import sys
import time

from screener import config, db, evaluate, pipeline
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
            print(f"{i:>3}. {mint}  ERROR {e}")
            continue
        db.save_screening(conn, res)
        total += res["cost_usd"]
        sym = res["snapshot"]["views"].get("market", {}).get("symbol") or "?"
        agent_v = res["agent"]["verdict"]["verdict"] if res.get("agent") else "-"
        print(f"{i:>3}. {sym[:12]:<12} rules={res['rules']['verdict']:<19} score={res['rules']['risk_score']:<4}"
              f"agent={agent_v:<19} final={res['final_verdict']}")
        codes = [f["code"] for f in res["rules"]["flags"]]
        print(f"       flags: {', '.join(codes) or 'none'}")
        if res["snapshot"]["errors"]:
            print(f"       data errors: {'; '.join(f'{k}: {v[:80]}' for k, v in res['snapshot']['errors'].items())}")
    n_total = conn.execute("SELECT COUNT(*) FROM screenings").fetchone()[0]
    print(f"Done. Agent cost: ${total:.4f}. Total screenings in database: {n_total}")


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
    dm = sub.add_parser("demo", help="no keys, no network: simulated tokens and outcomes")
    dm.add_argument("--n", type=int, default=40)
    dm.add_argument("--seed", type=int, default=7)
    args = p.parse_args(argv)

    if args.cmd == "demo":
        return run_demo(args.n, args.seed)

    if not config.HELIUS_API_KEY:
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

    elif args.cmd == "scan":
        for rnd in range(1, args.repeat + 1):
            if args.repeat > 1:
                print(f"\n=== Round {rnd}/{args.repeat} ({time.strftime('%H:%M')}) ===")
            already = {r[0] for r in conn.execute("SELECT DISTINCT mint FROM screenings")}
            run_scan(conn, args, already)
            if rnd < args.repeat:
                print(f"Next round in {args.every:g} minutes (Ctrl+C to stop).")
                time.sleep(args.every * 60)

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

    elif args.cmd == "evaluate":
        rows = db.labelled(conn, args.horizon)
        if not rows:
            print("No labelled screenings yet. Run `scan`, wait, then `label`.")
            return 1
        print(evaluate.format_report(evaluate.compare(rows), args.horizon))
    return 0


if __name__ == "__main__":
    sys.exit(main())
