"""The screening agent: Claude investigates a token with tool calls, then submits
a structured verdict. Data fetching and hard risk rules stay in code; the model
decides what to look at and how to weigh it, and explains its reasoning."""
import json

import anthropic

from . import config
from .collector import TokenCollector

SYSTEM = """You are a risk analyst screening newly launched Solana tokens for retail traders.
Your job is to judge rug-pull and manipulation risk, not price upside.

Work like this:
1. Use the data tools to investigate. Start with whatever you think is most informative;
   you have a limited tool budget, so skip a tool if earlier results already settle the verdict.
2. When you have enough, call submit_verdict exactly once.

Verdicts:
- "avoid": clear signs the token can be rugged or is being manipulated.
- "caution": meaningful risk factors, or important data is missing.
- "no_major_red_flags": the checks you ran found nothing serious. This is never a statement
  that the token is safe, and your summary must not call it safe.

Be specific: cite numbers from the tool results in key_reasons. If a tool returns an error,
treat that data as unknown and say so in data_gaps rather than guessing."""

_EMPTY = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}

DATA_TOOLS = {
    "get_market_data": ("market", "DEX market data for the token's main pair: price, liquidity, market cap, volume, "
                        "buy/sell counts, pair age, number of pairs, whether socials are listed."),
    "get_token_authorities": ("authorities", "On-chain mint account: whether mint and freeze authority are still active, "
                              "token program, risky Token-2022 extensions."),
    "get_holder_distribution": ("holders", "Top holders' share of supply, excluding program-owned accounts such as pools "
                                "and bonding curves."),
    "get_fresh_wallet_analysis": ("fresh_wallets", "For the top 10 holder wallets: how many are fresh (few transactions, "
                                  "created in the last few days) and how much supply they hold. Bundled or sniped "
                                  "launches show up here."),
    "get_deployer_profile": ("deployer", "The wallet that created the token: its age, activity, SOL balance and how much "
                             "of the supply it still holds."),
    "get_rugcheck_report": ("rugcheck", "Third-party RugCheck summary: its risk list, normalised score, LP locked share, "
                            "insider detection. Use as a second opinion, not ground truth."),
}

SUBMIT_TOOL = {
    "name": "submit_verdict",
    "description": "Submit the final screening verdict. Call exactly once, at the end.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["avoid", "caution", "no_major_red_flags"]},
            "risk_score": {"type": "integer", "description": "0 (no risk found) to 100 (near-certain rug)."},
            "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
            "key_reasons": {"type": "array", "items": {"type": "string"}, "description": "2-5 reasons with numbers."},
            "data_gaps": {"type": "array", "items": {"type": "string"}},
            "summary": {"type": "string", "description": "Two plain-language sentences for a trader."},
        },
        "required": ["verdict", "risk_score", "confidence", "key_reasons", "data_gaps", "summary"],
        "additionalProperties": False,
    },
}


def tool_definitions() -> list[dict]:
    tools = [
        {"name": name, "description": desc, "strict": True, "input_schema": _EMPTY}
        for name, (_, desc) in DATA_TOOLS.items()
    ]
    return tools + [SUBMIT_TOOL]


class AgentError(RuntimeError):
    pass


def run_agent(collector: TokenCollector, client: anthropic.Anthropic | None = None, model: str | None = None) -> dict:
    client = client or anthropic.Anthropic()
    model = model or config.MODEL
    messages = [{
        "role": "user",
        "content": f"Screen this Solana token. Mint address: {collector.mint}\n"
                   f"You can make at most {config.AGENT_MAX_TOOL_CALLS} data tool calls.",
    }]
    trace, calls_used = [], 0
    usage = {"input_tokens": 0, "output_tokens": 0}

    for _turn in range(config.AGENT_MAX_TURNS):
        response = client.messages.create(
            model=model,
            max_tokens=4000,
            system=SYSTEM,
            tools=tool_definitions(),
            output_config={"effort": "low"},
            messages=messages,
        )
        usage["input_tokens"] += response.usage.input_tokens
        usage["output_tokens"] += response.usage.output_tokens

        if response.stop_reason == "refusal":
            raise AgentError("model declined to answer")
        # Keep the assistant turn exactly as returned (thinking blocks included).
        messages.append({"role": "assistant", "content": response.content})
        tool_uses = [b for b in response.content if b.type == "tool_use"]

        submit = next((b for b in tool_uses if b.name == "submit_verdict"), None)
        if submit:
            v = dict(submit.input)
            v["risk_score"] = max(0, min(100, int(v.get("risk_score", 0))))
            return {"verdict": v, "trace": trace, "tool_calls": calls_used, "usage": usage, "model": model}

        if not tool_uses:
            messages.append({"role": "user", "content": "Call submit_verdict now with your final verdict."})
            continue

        results = []
        for b in tool_uses:
            if b.name not in DATA_TOOLS:
                content, is_error = f"Unknown tool {b.name}", True
            elif calls_used >= config.AGENT_MAX_TOOL_CALLS:
                content, is_error = "Tool budget used up. Call submit_verdict with what you have.", True
            else:
                calls_used += 1
                view = getattr(collector, DATA_TOOLS[b.name][0])()
                content, is_error = json.dumps(view, default=str), "error" in view
                trace.append({"tool": b.name, "result_preview": content[:300]})
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": content, "is_error": is_error})
        messages.append({"role": "user", "content": results})

    raise AgentError("agent did not submit a verdict within the turn limit")


def estimate_cost_usd(usage: dict, model: str) -> float:
    # $ per million tokens (input, output); prompts under 100K tokens.
    prices = {"claude-haiku-5-5": (0.10, 0.50), "claude-sonnet-5-5": (2.0, 10.0), "claude-opus-5-5": (4.0, 20.0)}
    pin, pout = prices.get(model, (0, 0))
    return usage["input_tokens"] / 1e6 * pin + usage["output_tokens"] / 1e6 * pout
