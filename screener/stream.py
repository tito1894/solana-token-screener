"""Live pump.fun launch feed from PumpPortal's free websocket (wss://pumpportal.fun/api/data).

We see every launch, follow each one's trades for its first minutes, and keep following only
tokens that show traction. That keeps the subscription small and costs nothing: no Helius
credits are spent until a token passes the free gate."""
import time
from collections import deque
from dataclasses import dataclass, field

PUMPPORTAL_WS = "wss://pumpportal.fun/api/data"

# Early-traction filter applied while a token is young (all from the free stream).
TRIAL_MINUTES = 15            # follow every launch's trades for this long
TRIAL_MIN_TRADES = 40         # ...and keep it only if it gets this many trades
MAX_TRACKED = 3000            # hard cap on subscribed tokens
DROP_IDLE_MINUTES = 45        # stop following a token with no trades for this long


@dataclass
class TokenState:
    mint: str
    symbol: str
    creator: str
    created_at: float
    trades: deque = field(default_factory=deque)  # (ts, is_buy, sol, trader)
    total_trades: int = 0
    total_volume_sol: float = 0.0
    last_trade_at: float = 0.0
    mcap_sol: float = 0.0
    peak_mcap_sol: float = 0.0
    curve_sol: float = 0.0
    migrated: bool = False
    gated: bool = False
    last_dex_check: float = 0.0

    def window(self, now: float, seconds: float = 3600) -> dict:
        while self.trades and self.trades[0][0] < now - 3600:
            self.trades.popleft()
        recent = [t for t in self.trades if t[0] >= now - seconds]
        buys = sum(1 for t in recent if t[1])
        vol = sum(t[2] for t in recent)
        return {
            "trades": len(recent), "buys": buys, "sells": len(recent) - buys,
            "volume_sol": vol, "traders": len({t[3] for t in recent}),
            "buy_share": buys / len(recent) if recent else None,
        }


class Tracker:
    def __init__(self):
        self.tokens: dict[str, TokenState] = {}
        self.stats = {"launches_seen": 0, "dropped": 0, "trades_seen": 0, "migrations_seen": 0, "other_msgs": 0}
        self.other_samples: list[str] = []  # first few non-trade messages (subscription replies, errors)
        self.to_subscribe: list[str] = []
        self.to_unsubscribe: list[str] = []
        self.dirty: set[str] = set()  # tokens whose DB row needs updating
        self.blind_until = 0.0
        self.trade_feed = False       # PumpPortal trade data needs a funded API key; DexScreener is used instead        # end of the last feed outage / machine sleep

    def handle(self, msg: dict, now: float | None = None) -> None:
        now = now or time.time()
        tx = msg.get("txType")
        mint = msg.get("mint")
        if not mint or not tx:
            self.stats["other_msgs"] += 1
            if len(self.other_samples) < 5:
                self.other_samples.append(str(msg)[:200])
            return  # subscription confirmations and errors
        if tx == "create":
            self.stats["launches_seen"] += 1
            if len(self.tokens) >= MAX_TRACKED:
                return
            st = TokenState(mint, (msg.get("symbol") or "")[:20], msg.get("traderPublicKey") or "", now)
            st.mcap_sol = st.peak_mcap_sol = float(msg.get("marketCapSol") or 0)
            st.curve_sol = float(msg.get("vSolInBondingCurve") or 0)
            self.tokens[mint] = st
            if self.trade_feed:
                self.to_subscribe.append(mint)
            self.dirty.add(mint)
        elif tx in ("buy", "sell"):
            st = self.tokens.get(mint)
            if not st:
                return
            self.stats["trades_seen"] += 1
            sol = float(msg.get("solAmount") or 0)
            st.trades.append((now, tx == "buy", sol, msg.get("traderPublicKey")))
            st.total_trades += 1
            st.total_volume_sol += sol
            st.last_trade_at = now
            if msg.get("marketCapSol"):
                st.mcap_sol = float(msg["marketCapSol"])
                st.peak_mcap_sol = max(st.peak_mcap_sol, st.mcap_sol)
            if msg.get("vSolInBondingCurve") is not None:
                st.curve_sol = float(msg["vSolInBondingCurve"])
            if msg.get("pool") and msg["pool"] != "pump":
                st.migrated = True
            self.dirty.add(mint)
        elif tx == "migrate":
            self.stats["migrations_seen"] += 1
            if mint in self.tokens:
                self.tokens[mint].migrated = True
                self.dirty.add(mint)

    def prune(self, now: float | None = None) -> None:
        """Drop launches that never got traction, went idle, or aged out of Lane A."""
        now = now or time.time()
        for mint, st in list(self.tokens.items()):
            age_min = (now - st.created_at) / 60
            # Don't blame a token for silence while we weren't listening (disconnect or PC asleep).
            idle_min = (now - max(st.last_trade_at or st.created_at, self.blind_until)) / 60
            if st.created_at < self.blind_until and st.total_trades < TRIAL_MIN_TRADES and now - self.blind_until < TRIAL_MINUTES * 60:
                continue  # its trial overlapped the outage: give it a fresh window
            # If the feed isn't delivering trades at all, traction is judged from DexScreener instead
            # (see dex_due / drop_quiet), so don't drop tokens for stream silence.
            stream_trades = self.stats["trades_seen"] > 0
            no_traction = stream_trades and age_min >= TRIAL_MINUTES and st.total_trades < TRIAL_MIN_TRADES
            if not stream_trades:
                idle_min = 0
            if st.migrated and age_min < 24 * 60:
                continue  # migrated tokens are re-checked on DexScreener, not dropped for stream silence
            if no_traction or idle_min >= DROP_IDLE_MINUTES or age_min >= 24 * 60:
                del self.tokens[mint]
                self.to_unsubscribe.append(mint)
                self.stats["dropped"] += 1

    def dex_due(self, now: float, min_age_min: float, every_s: float = 600) -> list["TokenState"]:
        """Tokens old enough for a DexScreener traction check, not checked in the last `every_s`."""
        return [st for st in self.tokens.values()
                if not st.gated and (now - st.created_at) / 60 >= min_age_min and now - st.last_dex_check >= every_s]

    def drop(self, mint: str) -> None:
        if mint in self.tokens:
            del self.tokens[mint]
            self.to_unsubscribe.append(mint)
            self.stats["dropped"] += 1

    def pregate(self, sol_usd: float, gate: dict, now: float | None = None) -> list[tuple[TokenState, dict]]:
        """Lane A checks we can do from the stream alone (free). Survivors get a DexScreener check."""
        now = now or time.time()
        out = []
        for st in self.tokens.values():
            if st.gated:
                continue
            age_min = (now - st.created_at) / 60
            if age_min < gate["min_age_min"]:
                continue
            w = st.window(now)
            m = {
                "age_min": round(age_min, 1),
                "volume_1h_usd": w["volume_sol"] * sol_usd,
                "trades_1h": w["trades"],
                "traders_1h": w["traders"],
                "buy_share": w["buy_share"],
                "mcap_usd": st.mcap_sol * sol_usd,
                "curve_liquidity_usd": st.curve_sol * sol_usd,
                "migrated": st.migrated,
            }
            if st.migrated and st.total_trades >= TRIAL_MIN_TRADES and now - st.last_dex_check >= 600:
                # After migration, trades move to an AMM the stream may not cover: check DexScreener instead.
                st.last_dex_check = now
                out.append((st, m))
            elif (m["volume_1h_usd"] >= gate["min_volume_1h_usd"] and m["trades_1h"] >= gate["min_trades_1h"]
                    and m["buy_share"] is not None and gate["min_buy_share"] <= m["buy_share"] <= gate["max_buy_share"]
                    and m["mcap_usd"] >= gate["min_mcap_usd"] * 0.8):
                out.append((st, m))
        return out
