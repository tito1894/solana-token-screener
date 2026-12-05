"""Compare the agent, the rules baseline and the guarded final verdict against outcomes.

"Positive" = flagged as avoid. We care most about recall on rugs (missed rugs are
the costly error) and about precision (a screener that flags everything is useless)."""


def _metrics(pred_avoid: list[bool], rugged: list[bool]) -> dict:
    tp = sum(p and r for p, r in zip(pred_avoid, rugged))
    fp = sum(p and not r for p, r in zip(pred_avoid, rugged))
    fn = sum((not p) and r for p, r in zip(pred_avoid, rugged))
    tn = sum((not p) and (not r) for p, r in zip(pred_avoid, rugged))
    n = len(rugged)
    return {
        "n": n,
        "precision": tp / (tp + fp) if tp + fp else None,
        "recall": tp / (tp + fn) if tp + fn else None,
        "accuracy": (tp + tn) / n if n else None,
        "flag_rate": (tp + fp) / n if n else None,
        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
    }


def _target(r, target: str) -> bool:
    if target == "rugged":
        return bool(r["rugged"])
    from .pipeline import outcome_type
    t = outcome_type(r["liquidity_usd"], r["liq_after"], r["return_pct"])
    return t == "pulled" if target == "pulled" else t in ("pulled", "faded", "dead")


def outcome_counts(rows) -> dict:
    from collections import Counter
    from .pipeline import outcome_type
    return dict(Counter(outcome_type(r["liquidity_usd"], r["liq_after"], r["return_pct"]) for r in rows))


def compare(rows, target: str = "rugged") -> dict:
    import json
    from . import rules
    from .pipeline import outcome_type
    if target != "rugged":
        rows = [r for r in rows if outcome_type(r["liquidity_usd"], r["liq_after"], r["return_pct"]) != "invalid"]
    rugged = [_target(r, target) for r in rows]
    v2 = [rules.evaluate(json.loads(r["snapshot_json"])["views"], version=2)["verdict"] for r in rows]
    out = {
        "target": target,
        "base_rate_rugged": sum(rugged) / len(rugged) if rugged else None,
        "rules": _metrics([r["rules_verdict"] == "avoid" for r in rows], rugged),
        "rules_v2": _metrics([v == "avoid" for v in v2], rugged),
        "final": _metrics([r["final_verdict"] == "avoid" for r in rows], rugged),
        "naive_flag_all": _metrics([True] * len(rows), rugged),
        # Looser reading: anything not cleared (avoid or caution) counts as a flag.
        "rules_any_flag": _metrics([r["rules_verdict"] != "no_major_red_flags" for r in rows], rugged),
        "final_any_flag": _metrics([r["final_verdict"] != "no_major_red_flags" for r in rows], rugged),
    }
    with_agent = [r for r in rows if r["agent_verdict"]]
    if with_agent:
        out["agent_raw"] = _metrics([r["agent_verdict"] == "avoid" for r in with_agent], [_target(r, target) for r in with_agent])
    # Mean forward return by final verdict: does "no_major_red_flags" actually do better?
    by_verdict = {}
    for v in ("avoid", "caution", "no_major_red_flags"):
        rets = [r["return_pct"] for r in rows if r["final_verdict"] == v and r["return_pct"] is not None]
        rug = [y for r, y in zip(rows, rugged) if r["final_verdict"] == v]
        by_verdict[v] = {
            "n": len(rug),
            "rug_rate": sum(rug) / len(rug) if rug else None,
            "median_return_pct": sorted(rets)[len(rets) // 2] if rets else None,
        }
    out["by_final_verdict"] = by_verdict
    return out


def format_report(res: dict, horizon: float) -> str:
    def pct(x):
        return "n/a" if x is None else f"{100 * x:.0f}%"

    tname = {"rugged": "rugged (any -80% or liquidity < $1k)", "pulled": "liquidity pulled",
             "dead_any": "pulled, faded or dead"}[res.get("target", "rugged")]
    lines = [f"Evaluation at {horizon:g}h horizon. Target: {tname}. Base rate: {pct(res['base_rate_rugged'])}", ""]
    lines.append("Positive = verdict 'avoid' (the *_any_flag rows count 'caution' too).")
    lines.append(f"{'model':<16}{'n':>5}{'precision':>11}{'recall':>9}{'flag rate':>11}{'accuracy':>10}")
    for name in ("rules", "rules_v2", "agent_raw", "final", "rules_any_flag", "final_any_flag", "naive_flag_all"):
        m = res.get(name)
        if m:
            lines.append(f"{name:<16}{m['n']:>5}{pct(m['precision']):>11}{pct(m['recall']):>9}{pct(m['flag_rate']):>11}{pct(m['accuracy']):>10}")
    lines += ["", "By final verdict:"]
    for v, s in res["by_final_verdict"].items():
        med = "n/a" if s["median_return_pct"] is None else f"{s['median_return_pct']:+.0f}%"
        lines.append(f"  {v:<20} n={s['n']:<4} rug rate={pct(s['rug_rate']):<6} median return={med}")
    n = res["rules"]["n"]
    if n < 100:
        lines += ["", f"Small sample (n={n}): treat these numbers as preliminary."]
    return "\n".join(lines)
