# Solana Token Screening Agent

An AI agent that screens newly launched Solana tokens for rug-pull and manipulation risk, and returns a structured, explainable verdict: **avoid**, **caution** or **no major red flags**.

The screener is built for retail traders, who see hundreds of new tokens a day and have no fast way to tell a bundled, dev-controlled launch from an ordinary one. It does not predict price. It never says a token is "safe".

## How it works

```
 mint address ──► Claude agent ──tool calls──► TokenCollector ──► Solana RPC (Helius)
                     │                            (cached)    ──► DexScreener
                     │                                        ──► RugCheck
                     ▼
              submit_verdict (strict JSON)
                     │
 rule engine ────────┤  hard guardrails: a critical rule overrides the model
 (baseline)          ▼
               final verdict ──► SQLite ──► outcome labelling at +6h/24h/72h ──► evaluation
```

1. **Data layer** (`screener/collector.py`). Each "view" of a token (market, authorities, holders, fresh wallets, deployer, RugCheck) is fetched once and cached, so the rules and the agent see identical data.
2. **Rule engine** (`screener/rules.py`). Deterministic checks with points and severities. They serve as the baseline that the agent is measured against.
3. **Agent** (`screener/agent.py`). Claude (Haiku 5.5 by default) gets the mint address and six data tools. It decides which tools to call, up to a budget of 6, and then calls `submit_verdict`, whose schema is enforced with `strict: true`. The loop is written by hand on the Messages API, so the tool budget and turn limit are hard caps in code.
4. **Guardrails**. If a critical rule fires (mint or freeze authority still active, or RugCheck reports the token as rugged), the final verdict is "avoid" whatever the model said. The model explains; it cannot clear a token the rules have flagged.
5. **Evaluation** (`screener/evaluate.py`). Every screening stores the full snapshot it was based on. Later, `label` checks each token's price and liquidity and marks it **rugged** if the price fell 80% or more, or liquidity is under $1k. `evaluate` then compares the rules, the raw agent, the guarded final verdict and a naive "flag everything" baseline.

### Checks

| Check | Why it matters |
|---|---|
| Mint authority still active | Dev can print supply and dump it |
| Freeze authority still active | Dev can freeze holders (honeypot) |
| Risky Token-2022 extensions | Permanent delegate, transfer hooks or fees can trap holders |
| Top-10 wallet concentration (pools excluded) | A few wallets can crash the price |
| Fresh wallets among top holders | Signature of a bundled or sniped launch |
| Deployer age, activity, holdings | Serial deployers and fresh dev wallets |
| Liquidity, liquidity vs market cap, pair age, sell pressure | Can you exit, and is someone already exiting? |
| RugCheck risks, LP locked | Third-party second opinion |

Pools, bonding curves and lockers are excluded from concentration figures by detecting program-derived (off-curve) owner addresses.

## v2: live discovery, two lanes, credit control

`python cli.py watch` runs continuously:

```
PumpPortal live feed (every pump.fun launch and trade, free)
   │  follow each launch for 15 min; keep only those with traction
   ▼
Stage 1 (free)   Lane A gate: new launches        Lane B gate: revivals / CTOs
                 age 15 min-24 h, liq >= $10k,    age >= 7 days, last-hour volume >= 5x
                 mcap $30k-3M, 1h vol >= $20k,    7-day hourly average, liq >= $10k,
                 >= 150 trades, buy share 30-85%  >= 50 traders; from GeckoTerminal's busiest
                 (liq = SOL in the bonding curve  pools + our own watchlist of tokens seen
                  for un-migrated tokens)
   ▼
Stage 2 (~20-40 credits)   authorities first, early exit if clearly 'avoid'; then holders,
                           fresh wallets, deployer, RugCheck. Lane B adds: did the dev leave,
                           who is buying the surge (~110 credits)
   ▼
Stage 3 (~1,100 credits)   deep holder profiling, only for stage-2 survivors and only within
                           the daily cap; wallet histories cached for 24 h
```

- **Credit meter and hard cap.** Every Helius call is metered before it's made and refused once the daily cap (`DAILY_CREDIT_CAP`, default 25,000) would be passed. `python cli.py credits` shows usage per day and the average cost per screened token, by lane.
- **Coverage.** The watcher logs launches seen, followed, gate-checked, passed, screened and deep-profiled every 5 minutes (`python cli.py coverage`), so missed tokens are measured rather than guessed.
- **Deployer history.** Every launch on the feed is stored with its creator, so each screening shows how many earlier launches by the same wallet we've seen and how many died. This only covers launches since the watcher started.
- **Lanes are evaluated separately.** `python cli.py evaluate --horizon 6 --lane new` or `--lane revival`.
- **Deep holder profiling** (`python cli.py deep <mint>`) labels each top-10 holder as insider (dev-linked), bundler, sniper, cluster, fresh wallet, bot-like, seasoned trader or regular holder. It uses funding source, entry timing, how the tokens were obtained, and the last 100-300 transactions, which also give an approximate PnL and win rate.

## Evaluation method

- **No lookahead.** A token is labelled only with data collected *after* its screening. Screenings are timestamped, and outcomes come from a later lookup. Screening old tokens retroactively would leak the outcome into the features (holders and liquidity after a rug look nothing like they did before it), so the project doesn't do it.
- **Baselines.** The rules-only engine, and "flag everything", which gives recall 100% at precision equal to the base rate.
- **Metrics.** Precision and recall on "avoid", flag rate, and the rug rate and median return for each final verdict.
- **Caveats.** The sample is small (tens of tokens per day), the outcome label is a heuristic, and a 6-hour horizon misses slow rugs. Results are reported with n and treated as preliminary.

## Results

_To be filled in after the first labelled run._

## Setup

```bash
git clone <this repo> && cd solana-token-screener
python -m venv .venv && .venv\Scripts\activate      # Windows (macOS/Linux: source .venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env                               # macOS/Linux: cp .env.example .env
```

Fill in `.env`:
- `HELIUS_API_KEY`: free at [helius.dev](https://helius.dev). Without it, the slow public RPC is used.
- `ANTHROPIC_API_KEY`: from the [Claude Console](https://platform.claude.com). Set a monthly spend limit there. Alternatively, run `ant auth login` once and leave this blank.

## Demo mode (no keys, no network)

```bash
python cli.py demo --n 40
```

This runs the whole pipeline on 40 **simulated** launches: organic tokens, bundled launches, dev-controlled mint, honeypot freeze, thin liquidity, and a whale deployer. Outcomes are simulated too, and an offline stand-in policy replaces Claude. The collector, rules, agent loop, guardrails, storage and evaluation code are the real ones. Use it to see the system work. Its numbers are **not** evidence of accuracy.

## Usage

```bash
python cli.py screen <mint>             # agent + rules, prints the verdict
python cli.py screen <mint> --no-agent  # rules only: free, works with no keys at all
python cli.py list                      # table of screenings with liquidity, mcap, holders, fresh %, dev %
python cli.py inspect <id or mint>      # full detail: market, contract, top holders, deployer, flags, links
python cli.py export                    # everything to data/screenings.csv for Excel
python cli.py scan --n 20               # screen the 20 newest pools with >= $5k liquidity
python cli.py watch                     # live: Lane A + Lane B, staged, credit-capped (Ctrl+C to stop)
python cli.py watch --lanes new --deep off   # cheapest: new launches only, no deep profiling
python cli.py revivals                  # one Lane B pass now
python cli.py deep <mint>               # deep holder profile for one token
python cli.py credits                   # credit usage and the cap
python cli.py coverage                  # launches seen vs gated vs screened
python cli.py label --horizon 6         # label screenings that are at least 6h old
python cli.py evaluate --horizon 6      # agent vs rules vs baselines
streamlit run app.py                    # dashboard
pytest                                  # offline tests (no keys needed)
```

**Cost:** about 6-10k input tokens per screening on Haiku 5.5, so well under $0.01 a token.

## Limitations

- Only the top 20 token accounts are visible through standard RPC, so concentration is a lower bound.
- The fresh-wallet check reads each wallet's last 100 transactions. Busy wallets are therefore never classed as fresh.
- RugCheck's API is undocumented and can change. The code reads it defensively, and the agent is told to treat it as a second opinion.
- Wash trading and coordinated funding between wallets (graph clustering) are not detected yet. That is the next step.

Not financial advice.
