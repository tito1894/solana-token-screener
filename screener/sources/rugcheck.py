"""RugCheck public report (used as a second opinion and for the creator address).
The response shape is not formally documented, so every field is read defensively."""
from ..http import get_json, HttpError

BASE = "https://api.rugcheck.xyz/v1"


def get_report(mint: str) -> dict | None:
    try:
        return get_json(f"{BASE}/tokens/{mint}/report", retries=1)
    except HttpError:
        return None


def summarize(report: dict | None) -> dict:
    if not report:
        return {"available": False}
    risks = report.get("risks") or []
    return {
        "available": True,
        "score_normalised": report.get("score_normalised"),
        "rugged": report.get("rugged"),
        "creator": report.get("creator"),
        "risks": [
            {"name": r.get("name"), "level": r.get("level"), "value": r.get("value")} for r in risks
        ][:10],
        "insiders_detected": report.get("graphInsidersDetected"),
        "lp_locked_pct": max(
            [((m.get("lp") or {}).get("lpLockedPct") or 0) for m in (report.get("markets") or [])] or [0]
        ),
        "total_market_liquidity": report.get("totalMarketLiquidity"),
        "creator_balance": report.get("creatorBalance"),
    }
