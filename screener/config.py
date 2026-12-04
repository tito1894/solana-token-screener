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
