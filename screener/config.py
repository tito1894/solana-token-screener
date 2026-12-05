"""Settings loaded from environment variables (and a local .env file)."""
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

HELIUS_API_KEY = os.getenv("HELIUS_API_KEY", "").strip()
RPC_URL = os.getenv("SOLANA_RPC_URL") or (
    f"https://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}"
    if HELIUS_API_KEY
    else "https://api.mainnet-beta.solana.com"
)
MODEL = os.getenv("SCREENER_MODEL", "claude-haiku-5-5")
DB_PATH = Path(os.getenv("SCREENER_DB", str(ROOT / "data" / "screener.db")))

# Agent limits: hard caps so a bug can't run up a bill.
AGENT_MAX_TOOL_CALLS = int(os.getenv("AGENT_MAX_TOOL_CALLS", "6"))
AGENT_MAX_TURNS = 8

# Rule thresholds (tune here, not in the code).
FRESH_WALLET_MAX_AGE_DAYS = 3
FRESH_WALLET_MAX_TXS = 30
TOP_HOLDERS_CHECKED = 10
MIN_LIQUIDITY_USD = 10_000

# Outcome labelling: a token counts as "rugged" at the horizon if its price fell
# at least this much from the snapshot price, or its liquidity is nearly gone.
RUG_PRICE_DROP = 0.80
RUG_MIN_LIQUIDITY_USD = 1_000

# ---- Helius credit control ------------------------------------------------------
# Credits charged per call. Defaults follow Helius' published pricing as we understood it
# (standard RPC = 1, Enhanced Transactions = 100). Check your Helius dashboard and adjust.
HELIUS_CREDITS = {"rpc": int(os.getenv("CREDITS_RPC", "1")), "enhanced_tx": int(os.getenv("CREDITS_ENHANCED", "100"))}
# Hard stop: no Helius call is made once today's usage would pass this. The free plan is
# about 1M credits a month, so ~25k a day leaves headroom.
DAILY_CREDIT_CAP = int(os.getenv("DAILY_CREDIT_CAP", "25000"))

# ---- Lane A: new launches (starting gate; all configurable) -------------------------
LANE_A = {
    "min_age_min": 15, "max_age_h": 24,
    # Bonding-curve tokens: SOL in the curve, in USD. pump.fun graduates at roughly 85 SOL raised,
    # so $10k liquidity / $30k mcap (the 4 Dec values) excluded almost every un-migrated token.
    "min_liquidity_usd": 5_000,
    "min_mcap_usd": 10_000, "max_mcap_usd": 3_000_000,
    "min_volume_1h_usd": 20_000, "min_trades_1h": 150,
    "min_buy_share": 0.30, "max_buy_share": 0.85,
}

# ---- Lane B: revivals / community takeovers ---------------------------------------
LANE_B = {
    "min_age_days": 7,
    "min_surge_ratio": 5.0,             # last-hour volume vs 7-day average hourly volume
    "min_liquidity_usd": 10_000,
    "min_traders_1h": 50,               # distinct buyers + sellers in the last hour
}

# ---- Stage 3 (deep holder profiling) ---------------------------------------------
DEEP_PAGES_AUTO = 1                     # pages of 100 txs per wallet when run automatically
WALLET_CACHE_HOURS = 24
