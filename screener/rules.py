"""Deterministic risk rules. This is the baseline the agent is measured against,
and its hard flags act as guardrails on the agent's verdict."""
from dataclasses import dataclass, asdict

from . import config

VERDICTS = ("avoid", "caution", "no_major_red_flags")


@dataclass
class Flag:
    code: str
    severity: str  # "critical" | "high" | "medium" | "low"
    points: int
    detail: str


# Rules v2 (frozen 2026-12-05, chosen from the 4 Dec sample only; tested on later samples).
# Changes vs v1: an unlocked LP on a DEX pool is critical (it matched 85% of liquidity pulls in
# both halves of the 4 Dec sample); three flags that fired on most tokens without separating
# outcomes score 0 (VERY_NEW_PAIR, FRESH_DEPLOYER, SERIAL_DEPLOYER_PATTERN).
V2_ZERO = {"VERY_NEW_PAIR", "FRESH_DEPLOYER", "SERIAL_DEPLOYER_PATTERN"}
BONDING_CURVE_DEXES = (None, "pumpfun", "meteoradbc")


def evaluate(snap_views: dict, version: int = 1) -> dict:
    """snap_views: the 'views' dict from TokenCollector.snapshot()."""
    m = snap_views.get("market", {})
    a = snap_views.get("authorities", {})
    h = snap_views.get("holders", {})
    f = snap_views.get("fresh_wallets", {})
    r = snap_views.get("rugcheck", {})
    d = snap_views.get("deployer", {})
    flags: list[Flag] = []

    def add(code, sev, pts, detail):
        flags.append(Flag(code, sev, pts, detail))

    # Authorities: the dev can still print or freeze.
    if a.get("mint_authority_active"):
        add("MINT_AUTHORITY_ACTIVE", "critical", 35, "Mint authority not revoked: supply can be inflated.")
    if a.get("freeze_authority_active"):
        add("FREEZE_AUTHORITY_ACTIVE", "critical", 35, "Freeze authority not revoked: holders can be frozen (honeypot risk).")
    if a.get("risky_extensions"):
        add("RISKY_TOKEN2022_EXTENSIONS", "high", 25, f"Token-2022 extensions: {', '.join(a['risky_extensions'])}.")

    # Holder concentration (wallets only, pools excluded).
    top10 = h.get("top10_wallet_pct")
    if top10 is not None and "error" not in h:
        if top10 >= 50:
            add("TOP10_CONCENTRATION_EXTREME", "high", 25, f"Top 10 wallets hold {top10:.1f}% of supply.")
        elif top10 >= 30:
            add("TOP10_CONCENTRATION_HIGH", "medium", 12, f"Top 10 wallets hold {top10:.1f}% of supply.")
        if (h.get("top1_wallet_pct") or 0) >= 10:
            add("SINGLE_WHALE", "medium", 10, f"One wallet holds {h['top1_wallet_pct']:.1f}% of supply.")

    # Fresh wallets among top holders: classic bundled/sniped launch pattern.
    fresh_pct = f.get("fresh_pct_of_supply")
    if fresh_pct is not None and "error" not in f:
        if fresh_pct >= 15:
            add("FRESH_WALLETS_HEAVY", "high", 20, f"{f['fresh_count']} fresh wallets hold {fresh_pct:.1f}% of supply.")
        elif f.get("fresh_count", 0) >= 3:
            add("FRESH_WALLETS_PRESENT", "medium", 8, f"{f['fresh_count']} of the top holders are fresh wallets.")

    # Liquidity and market structure.
    if m.get("found") is False:
        add("NO_DEX_PAIR", "high", 20, "No DEX pair found: cannot exit.")
    elif "error" not in m:
        liq = m.get("liquidity_usd") or 0
        mcap = m.get("market_cap_usd") or 0
        if liq < config.MIN_LIQUIDITY_USD:
            add("LOW_LIQUIDITY", "high", 15, f"Liquidity only ${liq:,.0f}.")
        if mcap and liq and liq / mcap < 0.03:
            add("THIN_LIQUIDITY_VS_MCAP", "medium", 8, f"Liquidity is {100 * liq / mcap:.1f}% of market cap.")
        if (m.get("pair_age_hours") or 1e9) < 1:
            add("VERY_NEW_PAIR", "low", 5, f"Pair is {m['pair_age_hours'] * 60:.0f} minutes old.")
        b, s = m.get("buys_1h") or 0, m.get("sells_1h") or 0
        if b + s >= 50 and s > 2 * b:
            add("SELL_PRESSURE", "medium", 8, f"Last hour: {s} sells vs {b} buys.")

    # Deployer.
    if "error" not in d and d:
        if (d.get("deployer_holds_pct") or 0) >= 5:
            add("DEPLOYER_HOLDS_SUPPLY", "medium", 10, f"Deployer still holds {d['deployer_holds_pct']:.1f}%.")
        if d.get("tx_count_seen") is not None and not d.get("history_capped") and (d.get("age_days_seen") or 0) < 1:
            add("FRESH_DEPLOYER", "medium", 10, "Deployer wallet is less than a day old.")
        if d.get("history_capped") and (d.get("age_days_seen") or 99) < 2:
            add("SERIAL_DEPLOYER_PATTERN", "medium", 12, "Deployer made 100+ transactions in under 2 days.")

    # Second opinion.
    if r.get("rugged"):
        add("RUGCHECK_RUGGED", "critical", 50, "RugCheck marks this token as rugged.")
    elif version >= 2 and r.get("available") and (r.get("lp_locked_pct") or 0) < 50 and m.get("dex") not in BONDING_CURVE_DEXES:
        add("LP_NOT_LOCKED", "critical", 50, f"Only {r.get('lp_locked_pct') or 0:.0f}% of LP locked or burned: liquidity can be pulled.")
    elif version < 2 and r.get("available") and r.get("lp_locked_pct", 0) < 50 and m.get("dex") not in (None, "pumpfun"):
        add("LP_NOT_LOCKED", "medium", 10, f"Only {r.get('lp_locked_pct', 0):.0f}% of LP locked or burned.")

    # Missing core data is a risk in itself: say so explicitly instead of silently skipping.
    missing_core = [k for k in ("authorities", "holders", "market") if "error" in (snap_views.get(k) or {"error": 1})]
    if missing_core:
        add("INSUFFICIENT_DATA", "medium", 20, f"Could not fetch: {', '.join(missing_core)}. Verdict is incomplete.")

    if version >= 2:
        flags = [Flag(fl.code, "info", 0, fl.detail) if fl.code in V2_ZERO else fl for fl in flags]
    score = min(100, sum(fl.points for fl in flags))
    has_critical = any(fl.severity == "critical" for fl in flags)
    if has_critical or score >= 50:
        verdict = "avoid"
    elif score >= 20 or sum(fl.severity in ("medium", "high") for fl in flags) >= 2:  # 'info' flags don't count
        # Two independent medium-or-worse warnings are never "no major red flags".
        verdict = "caution"
    else:
        verdict = "no_major_red_flags"
    missing = [k for k, v in snap_views.items() if isinstance(v, dict) and "error" in v]
    return {
        "verdict": verdict,
        "risk_score": score,
        "flags": [asdict(fl) for fl in flags],
        "has_critical": has_critical,
        "missing_data": missing,
    }


def apply_guardrails(agent_verdict: str, rules_result: dict) -> tuple[str, str | None]:
    """Hard flags in code override the model: it may never clear a token with a critical flag."""
    if rules_result["has_critical"] and agent_verdict != "avoid":
        return "avoid", "Overridden to 'avoid' because a critical rule fired."
    return agent_verdict, None
