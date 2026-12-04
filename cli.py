"""Command-line entry point.

  python cli.py screen <mint>            screen one token (agent + rules)
  python cli.py screen <mint> --no-agent rules only, no API cost
  python cli.py scan --n 20              screen the newest Solana pools and save them
  python cli.py label --horizon 6        record outcomes for screenings older than 6h
  python cli.py evaluate --horizon 6     compare agent vs rules on labelled screenings
"""
import argparse
import json
import sys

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


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Solana token screening agent")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("screen")
    s.add_argument("mint")
    s.add_argument("--no-agent", action="store_true")
    s.add_argument("--json", action="store_true")
    sc = sub.add_parser("scan")
    sc.add_argument("--n", type=int, default=20)
    sc.add_argument("--min-liquidity", type=float, default=5_000)
    sc.add_argument("--no-agent", action="store_true")
    lb = sub.add_parser("label")
    lb.add_argument("--horizon", type=float, default=6)
    ev = sub.add_parser("evaluate")
    ev.add_argument("--horizon", type=float, default=6)
    args = p.parse_args(argv)

    if not config.HELIUS_API_KEY:
        print("Note: HELIUS_API_KEY not set, using the public Solana RPC (slow, rate-limited).", file=sys.stderr)
    conn = db.connect()

    if args.cmd == "screen":
        res = pipeline.screen(args.mint, use_agent=not args.no_agent)
        db.save_screening(conn, res)
        if args.json:
            print(json.dumps({k: res[k] for k in ("mint", "final_verdict", "rules", "agent")}, indent=2, default=str))
        else:
            print_result(res)

    elif args.cmd == "scan":
        mints = pipeline.discover_new_tokens(args.n, args.min_liquidity)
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
            print(f"{i:>3}. {sym:<12} rules={res['rules']['verdict']:<20} agent={agent_v:<20} final={res['final_verdict']}")
        print(f"Done. Agent cost: ${total:.4f}")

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
