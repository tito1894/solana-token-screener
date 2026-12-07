# Solana Token Screener

A screening tool for newly launched Solana tokens. It checks rug-pull and manipulation risk from on-chain and market data, and returns a structured, explainable verdict: **avoid**, **caution** or **no major red flags**. An optional Claude agent layer (tool calling, strict JSON verdicts, rule-based guardrails) is built and tested offline.

The screener is built for retail traders, who see hundreds of new tokens a day and have no fast way to tell a bundled, dev-controlled launch from an ordinary one. It does not predict price. It never says a token is "safe".

## At a glance

| | |
|---|---|
| **Problem** | Most new Solana tokens die within hours, and a large share are rugs (liquidity pulled by the creator). Traders need a fast, explainable first check. |
| **What it does** | Watches every pump.fun launch live, filters to the few with real traction (free), then runs staged on-chain checks within a hard daily API budget, and returns avoid / caution / no major red flags with reasons. |
| **Stack** | Python, Solana RPC + Helius, DexScreener, GeckoTerminal, RugCheck, PumpPortal websocket, SQLite, Streamlit, pytest; Claude API agent with strict tool calling. |
| **Evaluation** | Every verdict is stored with the data it was based on and labelled 6 hours later from fresh data. No retroactive screening, so no lookahead. |
| **Main result so far** | v1 rules had **no edge** (n=162). Splitting the label showed one strong signal: an unlocked LP on a DEX pool. Rules v2 reached 80% precision / 73% recall on "liquidity pulled" (38% base rate) in-sample, and **85% / 72% out of sample** (n=120, a fresh overnight sample). |
| **Cost** | Helius free tier. Each screening is metered and a daily cap is enforced in code. |

**Status.** The pipeline, live watcher, staged checks, deep holder profiling, evaluation and dashboard all run. The published results are from the rule engine. The Claude agent loop is built and tested offline (mocked API, demo mode) but has not yet been run on a live sample, so no accuracy claims are made for it.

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
PumpPortal live feed (every pump.fun launch, free)
   │  traction checked on DexScreener in batches of 30 (free); quiet tokens are dropped
   ▼
Stage 1 (free)   Lane A gate: new launches        Lane B gate: revivals / CTOs
                 age 15 min-24 h, liq >= $5k,     age >= 7 days, last-hour volume >= 5x
                 mcap $10k-3M, 1h vol >= $20k,    7-day hourly average, liq >= $10k,
                 >= 150 trades, buy share 30-85%  >= 50 traders; from GeckoTerminal's busiest
                 (liq estimated from the bonding  pools + our own watchlist of tokens seen
                  curve for un-migrated tokens)
   ▼
Stage 2 (~20-40 credits)   authorities first, early exit if clearly 'avoid'; then holders,
                           fresh wallets, deployer, RugCheck. Lane B adds: did the dev leave,
                           who is buying the surge (~110 credits)
   ▼
Stage 3 (~1,100 credits)   deep holder profiling, only for stage-2 survivors and only within
                           the daily cap; wallet histories cached for 24 h
```

- **Credit meter and hard cap.** Every Helius call is metered before it's made and refused once the daily cap (`DAILY_CREDIT_CAP`, default 25,000) would be passed. `python cli.py credits` shows usage per day and the average cost per screened token, by lane.
- **Why no trade feed.** PumpPortal's per-token trade stream needs a funded key, so trade counts and volume come from DexScreener instead, polled in batches of 30 tokens per request.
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

### First run: 4 Dec 2026, rules only, 6-hour horizon (lane `scan`)

162 new Solana tokens were screened between about 13:45 and 16:00 CET and labelled 6 hours later. "Rugged" means the price fell at least 80% or liquidity dropped under $1k.

| | n | rugged at 6h | 95% CI |
|---|---|---|---|
| All tokens (base rate) | 162 | 66% | 58-73% |
| Verdict **avoid** | 18 | 72% | 49-88% |
| Verdict **caution** | 120 | 62% | 53-70% |
| Verdict **no major red flags** | 24 | **83%** | 64-93% |

| Model | Precision | Recall | Flag rate |
|---|---|---|---|
| Rules, "avoid" only | 72% | 12% | 11% |
| Rules, "avoid" or "caution" | 63% | 81% | 85% |
| Flag everything (baseline) | 66% | 100% | 100% |

**What this shows**
- **The rules found no edge in this sample.** "Avoid" is 6 points above the base rate, which is well inside the noise at n=18. Counting "caution" as a flag does *worse* than flagging everything.
- **Tokens with no red flags rugged more often than average** (83% vs 66%, p of about 0.05 one-sided). This could be chance, but it is the opposite of what the screener is meant to do, so it is treated as a real problem until shown otherwise.
- **Two in three new tokens are dead within 6 hours whatever the checks say.** Most of that is ordinary failure, not a scam. The checks look for manipulation (authorities, concentration, fresh wallets, deployer), and in this sample manipulation signals did not separate the tokens that died from the ones that survived.

**Likely reasons, to test next**
1. **The label mixes rugs with normal deaths.** A -80% move after the hype fades is not the same as a liquidity pull or a dev dump. Next step: separate "rug" (liquidity removed, or dev or insiders sold) from "faded".
2. **No traction filter.** The scan took any new pool with more than $3k liquidity, so most tokens were dead on arrival. Lane A in v2 only screens tokens with real volume and trades, which should change both the base rate and which signals matter.
3. **"Clean" tokens may be cleaner-looking scams.** Organised launches hide supply across aged wallets, so the top-10/fresh-wallet checks miss them. That is what the deep holder profiling (funding links, same-block buys) is for.
4. **Small sample, one afternoon, one horizon.** These numbers are preliminary.

### Follow-up (5 Dec): splitting "rugged", and rules v2

"Rugged" mixed two different things. Labels are now split, from the same stored outcomes:
- **pulled**: pool liquidity went to near zero (under $1k and under 10% of its starting value). The LP was removed, which is the rug the screener targets. Often the last price is stale and even *up*.
- **faded**: price down 80% or more while the pool still has liquidity.
- **dead / alive / invalid** (liquidity already under $1k at screening, so excluded).

On 4 Dec: 59 pulled, 37 faded, 4 dead, 55 alive, 7 invalid.

**Finding:** one signal separates pulls clearly. The LP was **not locked or burned** on a DEX pool for 85% of the tokens it flagged, which then got pulled. This held in both halves of the day separately (first half: precision 85%, recall 63%; second half: 84% and 81%). v1 gave that flag only 10 points, and three other flags fired on most tokens with no signal (VERY_NEW_PAIR on 94%, FRESH_DEPLOYER and SERIAL_DEPLOYER_PATTERN on about a third each).

**Rules v2** (frozen 5 Dec, in `rules.py`): an unlocked LP on a DEX pool is critical, and those three flags score 0. Nothing else changed.

| Target: liquidity pulled (n=155) | Precision | Recall | Flag rate |
|---|---|---|---|
| Base rate | 38% | | |
| Rules v1, "avoid" | 17% | 3% | 8% |
| Rules v2, "avoid" | 80% | 73% | 35% |

**These v2 numbers are in-sample:** v2 was designed after looking at this data, so they're an upper bound. The out-of-sample test is below. Bonding-curve tokens (pump.fun before migration) have no LP to pull, so v2 says nothing about them; dev and insider dumps there need trade-level data.

### Out-of-sample test (from 6 Dec)

Rules v2 are frozen and are now scored only on screenings made after they were written. Because the v2 signal is about DEX pools, the test sample comes from `scan` (new DEX pools), run in rounds through the day, and is labelled 6 hours later with `python cli.py report --since 2026-12-06`.

**Result (6-7 Dec, n=142 screened, 120 scorable): v2 held up out of sample.** 142 new pools were screened overnight from 23:48 to 06:15 CET, in 13 rounds, on pools with at least $5k liquidity. Rules v2 were frozen before any of this data existed. 22 tokens were invalid (liquidity under $1k at screening) and were dropped.

| Target: liquidity pulled | n | Base rate | Precision | Recall | Flag rate |
|---|---|---|---|---|---|
| In-sample, 4 Dec (v2 designed on this) | 155 | 38% | 80% | 73% | 35% |
| **Out-of-sample, 6-7 Dec, all tokens** | 120 | 38% | **85%** (95% CI 70-93%) | **72%** (57-83%) | 32% |
| Out-of-sample, DEX pools only | 89 | 52% | 92% | 72% | 40% |
| Rules v1 on the same out-of-sample data | 120 | 38% | 19% | 17% | 35% |

- **The signal replicated.** Precision and recall on new data match the in-sample numbers, so the 4 Dec result wasn't just overfitting. v1 stays useless.
- **What it means in plain terms:** a new DEX pool whose LP is not locked or burned was pulled within hours about 9 times out of 10. This is close to mechanical, since only an unlocked LP *can* be pulled. The value is that the check is cheap (one RugCheck call), and that in this market almost everyone who can pull does.
- **What it misses:** 13 of 46 pulls (28%) were on pools RugCheck reported as locked, or had no RugCheck data. Bonding-curve tokens (31 here) can't be pulled at all, and v2 says nothing useful about them: 16 of the 31 faded.
- **Caveats.** It's one night, and in a single market regime. Outcomes were checked in one pass, 6 to 12 hours after screening (median 9.5h) rather than at exactly 6h. The run used the public Solana RPC, so holder checks were often rate-limited, but the LP signal comes from RugCheck and isn't affected. The same person designed and tested the rule. A preliminary 4-token run on 6 Dec (all faded, none pulled) is superseded by this one.

**Known weak checks:** the fresh-wallet check almost never fires, and the deployer checks fire on most tokens. Both need fixing before they can carry weight.

**Not changed after seeing these results:** the rules are left as they were. Any recalibration will be tested on a new sample, so it isn't fitted to this one.

## Setup

```bash
git clone <this repo> && cd solana-token-screener
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt   # Windows; macOS/Linux: .venv/bin/python -m pip ...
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

On Windows, if PowerShell blocks venv activation, call `.venv\Scripts\python cli.py ...` instead of `python cli.py ...`.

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
python cli.py evaluate --target pulled --since 2026-12-06   # out-of-sample, "liquidity pulled" label
python cli.py report --since 2026-12-06 # label + evaluate (both labels, per lane), saved to data/
streamlit run app.py                    # dashboard
pytest                                  # offline tests (no keys needed)
```

**Cost:** about 6-10k input tokens per screening on Haiku 5.5, so well under $0.01 a token.

## Limitations

- Only the top 20 token accounts are visible through standard RPC, so concentration is a lower bound.
- The fresh-wallet check reads each wallet's last 100 transactions. Busy wallets are therefore never classed as fresh.
- RugCheck's API is undocumented and can change. The code reads it defensively, and the agent is told to treat it as a second opinion.
- Bonding-curve tokens (pump.fun before migration) have no LP, so the strongest v2 signal can't apply to them. Spotting dev or insider dumps there needs trade-level data.
- Deployer history only covers launches seen since the watcher started.
- Wash trading and coordinated funding between wallets (graph clustering) are not detected yet. That is the next step.

Not financial advice.
