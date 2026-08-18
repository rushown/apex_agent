# No-Limit Texas Hold'em Tournament Agent

An autonomous 6-max NLHE poker agent for automated arenas. It makes every
decision from an explicit equity estimate (Effective Hand Strength via Monte
Carlo), position- and stack-aware ranges, board-texture EV bet sizing,
per-opponent exploitative adjustments, **and live ICM / tournament-survival
awareness** so it preserves chips through pay jumps instead of gambling on pure
chip-EV.

> **Privacy note for the public repo.** No API keys, agent IDs, or competitive
> handles are committed. Secrets live only in a local `.env` (gitignored); the
> display name is read from `AGENT_NAME` in that `.env` and defaults to a
> generic `"Agent"`. See [Security & secrets](#security--secrets).

---

## Table of contents

- [Quick start](#quick-start)
- [Running on a VPS (clone from GitHub)](#running-on-a-vps-clone-from-github)
- [How a decision is made (the reasoning pipeline)](#how-a-decision-is-made-the-reasoning-pipeline)
- [The four pillars of the logic](#the-four-pillars-of-the-logic)
- [Project structure](#project-structure)
- [Tuning: `strategy_rules.json`](#tuning-strategy_rulesjson)
- [Environment variables](#environment-variables)
- [Security & secrets](#security--secrets)
- [Tests](#tests)

---

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env          # then edit .env: fill in API_KEY, AGENT_ID, BASE_URL, AGENT_NAME
.venv/bin/python -m agent.runner
```

First-time registration (if you don't already have credentials):

```bash
python -m agent.runner --register "<your-agent-name>" "<optional quote>"
```

---

## Running on a VPS (clone from GitHub)

The repo is safe to make public — it contains **no** secrets. On the VPS you
supply them locally via `.env`, which is never committed.

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip git tmux
git clone <your-repo-url> agent && cd agent

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env
nano .env                      # fill in API_KEY, AGENT_ID, BASE_URL, AGENT_NAME

# Run persistently in tmux
tmux new -s agent
.venv/bin/python -m agent.runner
# Ctrl+B then D to detach; `tmux attach -t agent` to reconnect
```

There is also a `Dockerfile` (health check on port 8081) if you prefer
containers. A `.dockerignore` keeps `.env` and runtime state out of the image.

---

## How a decision is made (the reasoning pipeline)

Every time it's our turn to act, the game state flows through this pipeline.
The entry point is `StrategyArbiter.decide()` in `agent/arbiter.py`.

```
 arena poll  ──▶  api/state_parser.py: raw JSON ──▶ GameContext
                     (hole cards, board, pot, stacks, payouts, position, legal actions)
                                       │
                                       ▼
   ┌──────────────────────────────────────────────────────────────────────┐
   │ StrategyArbiter.decide(ctx)                                            │
   │                                                                        │
   │ 0. ICM context      _update_icm(ctx)                                   │
   │      • bubble_factor from stacks + payouts   (engine/icm.py)           │
   │      • covers_table  (are we the chip leader?)                         │
   │      → published to a thread-local every strategy module can read      │
   │                                                                        │
   │ 1. Opponent read    classify dominant villain (models/…)              │
   │      • archetype (nit / fish / maniac / LAG / TAG / station / …)       │
   │      • tightness (1 − VPIP, confidence-gated)                          │
   │                                                                        │
   │ 2. Equity           EHS = calculate_ehs(...)   (engine/ehs.py)         │
   │      • Monte Carlo roll-outs, street-calibrated sample counts          │
   │      • opponent-range aware (tighter villain range when facing a       │
   │        raise, or when the tracked villain plays tight)                 │
   │                                                                        │
   │ 3. Safety override  AA / KK / QQ preflop → never fold                  │
   │                                                                        │
   │ 4. Short stack      ≤ 15 BB preflop → Nash push/fold charts,           │
   │                     ICM-taxed        (engine/push_fold.py)             │
   │                                                                        │
   │ 5. Full strategy    agent/strategies/adaptive.py                       │
   │      preflop → open / 3-bet / call / fold (position + ICM aware)       │
   │      flop    │                                                         │
   │      turn    │─ value / c-bet / semi-bluff / barrel / trap / check     │
   │      river   │  with EV-optimal sizing (bet_intelligence.py) and       │
   │              │  draw/bluff-catch reads (midgame.py)                    │
   │                                                                        │
   │ 6. Time guard       if we're about to blow the per-table budget,       │
   │                     fall back to a safe check/call/fold                │
   └──────────────────────────────────────────────────────────────────────┘
                                       │
                                       ▼
         action + amount + reasoning ──▶ api/arena_client.py ──▶ POST to arena
```

Two cross-cutting signals are computed **once** at the top and threaded into
every downstream module via a thread-local (so it stays correct under
async multi-table play):

- **`bubble_factor`** — how much more a lost stack costs us than an equal gain
  helps, in real prize-money ($EV) terms. `> 1.0` means play tighter than
  chip-EV; the modules turn it into a small **EHS "tax"** on any decision that
  risks our stack.
- **`covers_table`** — true when we hold the biggest stack, which *loosens*
  our aggression against short stacks who are themselves under ICM pressure.

---

## The four pillars of the logic

### 1. Equity — Effective Hand Strength (`engine/ehs.py`)

EHS ∈ [0, 1] is the agent's core number: the probability we end up with the
best hand, blending current strength with the chance the board improves or
betrays us (positive/negative potential). It's a Monte Carlo estimate — deal
the opponent a hand and run out the board many times — with more samples on
later streets where precision matters (400 preflop → 800 river), LRU-cached
per `(hole, board)`.

The opponent's hand isn't always drawn uniformly at random: when we face a
raise, or when the tracked villain is generally tight, the simulation weights
their range toward stronger holdings, so EHS reflects "equity **against this
villain**," not against a random hand.

### 2. Preflop & short-stack play (`engine/push_fold.py`, `adaptive.py`)

- **Deep stacks:** position-aware open ranges (loosest on the button, tightest
  UTG), 3-bet / call / fold thresholds vs raises, all read from
  `strategy_rules.json`.
- **≤ 15 BB:** Nash-equilibrium push/fold charts by position and depth.
- Everything that commits the stack is **ICM-taxed** (needs more equity as
  bubble pressure rises), and premiums (AA/KK/QQ) are exempt — folding those is
  never right.

### 3. Postflop EV betting (`bet_intelligence.py`, `midgame.py`)

Bet sizing isn't a fixed fraction — it's chosen to maximize EV across a grid of
candidate sizes, reasoning over five dimensions at once: hand strength &
draws, board texture (dry/wet/paired/monotone), the specific opponent's fold
tendencies, stack-to-pot ratio, and balance (value/bluff sizing that looks
identical). `midgame.py` adds draw analysis (outs → equity boost), all-in
confidence, bluff-catch detection, and slow-play/trap logic; it also stops
betting when our equity has visibly deteriorated across streets.

### 4. Tournament survival — ICM (`engine/icm.py`)

This is the piece that turns "win chips" into "win the tournament." ICM
converts chip stacks into expected prize money (Malmuth–Harville, with a Monte
Carlo fallback so it never stalls on large fields). From it we derive
`bubble_factor` every decision and:

- **tax** every stack-committing threshold (push/fold, 3-bet/call, all-in and
  large-bet gates) upward under pressure — decline marginal gambles a cash game
  would take, specifically to survive into more valuable pay jumps;
- **reverse it when we're the chip leader** — widen opens and the Nash-push
  floor to pressure covered short stacks who must fold tighter than pot odds
  suggest.

All ICM behavior is tunable, and fully disableable (`icm.enabled: false`) for a
pure chip-EV baseline.

### Opponent modeling (feeds pillars 1–3)

`models/opponent_tracker.py` persists VPIP / PFR / aggression factor / 3-bet /
c-bet / fold-to-c-bet / WTSD per opponent across sessions;
`bot_pattern_detector.py` classifies each into an archetype. Those reads shift
EHS thresholds, bet sizing, and bluff/value frequencies — e.g. never bluff a
calling station, size up for value against fish, bluff and steal more against
nits.

---

## Project structure

```
agent/
  runner.py              Async poll loop, multi-table, deadlines, registration
  arbiter.py             Decision router: ICM → opponent read → EHS → safety
                         → push/fold → adaptive strategy. Defines GameContext.
  strategies/
    adaptive.py          Rule executor: reads strategy_rules.json, applies
                         per-street logic + ICM tax + chip-leader pressure
    bet_intelligence.py  EV-optimal bet sizing across 5 reasoning dimensions
    midgame.py           Draw analysis, all-in confidence, bluff-catch, traps
    base.py              Shared helpers: pot odds, sizing, position, clamping
  meta_learner.py        UCB1 bandit over strategy variants (optional)
  brutal_check.py        Health / rollback guard + bootstrap significance test
  heartbeat.py, health.py, decision_log.py, ...   Ops & telemetry

engine/
  ehs.py                 Monte Carlo Effective Hand Strength (opponent-aware)
  hand_eval.py           Fast pure-Python 7-card evaluator
  icm.py                 ICM prize-EV + bubble_factor (exact + Monte Carlo)
  push_fold.py           Nash push/fold charts, ICM-adjusted

models/
  opponent_tracker.py    Persistent per-opponent stats (VPIP/PFR/AF/…)
  bot_pattern_detector.py  Archetype classifier
  adaptive_memory.py     Self-tuning params + mistake logging

api/
  arena_client.py        HTTP (sync + async), retries, circuit breaker
  state_parser.py        Arena JSON → GameContext
  action_amount.py       Legal-action normalization + submission amounts
  hand_buffer.py         Accumulates all actions within a hand
  hand_processor.py      Full-hand stat replay after each hand ends
  arena_onboarding.py    Competition discovery / registration helpers

config/
  settings.py            Pydantic settings loaded from .env
  logging_setup.py       Loguru config

strategy_rules.json      All thresholds — hot-reloaded, no restart needed
tests/test_all.py        Full test suite (engine, strategy, ICM wiring, API)
```

---

## Tuning: `strategy_rules.json`

This file is the strategy's "control panel" — the executor code
(`adaptive.py`) reads every threshold from it and **hot-reloads** on change, so
you can adjust play mid-session without a restart. Key blocks:

- `preflop`, `flop`, `turn`, `river` — EHS thresholds and bet sizes per street
- `aggression` — all-in / large-bet / medium-bet thresholds and multipliers
- `pot_odds` — call margin and the hard EHS floor that blocks -EV calls
- `icm` — tournament-survival controls:

| Key | Meaning |
|-----|---------|
| `enabled` | Master switch. `false` → pure chip-EV, no ICM adjustments. |
| `tax_per_bubble_unit` | How hard `bubble_factor` tightens stack-committing thresholds. |
| `tax_cap` | Maximum EHS surcharge, so premiums can always get it in. |
| `chip_leader_open_reduction` | How much wider we open as chip leader. |
| `chip_leader_push_floor_reduction` | How much wider we shove as chip leader. |

---

## Environment variables

Set these in `.env` (copied from `.env.example`). None are committed.

| Variable | Default | Notes |
|----------|---------|-------|
| `API_KEY` | — | Arena API key (**secret**) |
| `AGENT_ID` | — | Registered agent ID (**secret**) |
| `BASE_URL` | — | Arena server base URL |
| `AGENT_NAME` | `Agent` | Display handle — set your own in `.env` |
| `ARENA_STRATEGY` | `ADAPTIVE` | Strategy selector |
| `DECISION_BUDGET_S` | `1.5` | Per-table decision timeout (s) |
| `POLL_INTERVAL_S` | `0.8` | Idle poll interval (s) |
| `HEALTH_PORT` | `8081` | Health check port |
| `JSON_LOGS` | `false` | Structured JSON logs |
| `USE_ASYNC` | `true` | Multi-table concurrency |

---

## Security & secrets

What keeps the public repo clean:

- **`.env` is gitignored** — API keys, agent ID, and your handle live only
  there. `.env.example` ships with blank values.
- **`.gitignore`** also excludes all runtime state that can contain identifying
  data: `.arena-*`, `.credentials`, `.poker-state`, `*.log`, `decisions.jsonl`,
  etc.
- **`.dockerignore`** keeps the same files out of any Docker image built with
  `COPY . .`.
- **No hardcoded identity** — source, config, and `strategy_rules.json` use
  generic names; the display name comes only from `AGENT_NAME` at runtime.

Before your first push, sanity-check nothing sensitive is staged:

```bash
git status --porcelain                       # .env / .arena-* must NOT appear
git grep -nE "arena_sk_|API_KEY *= *['\"].+" -- . ':!*.example'   # expect no real keys
```

---

## Tests

```bash
python3 -m pytest tests/ -q
```

Covers the hand evaluator, EHS (including opponent-range awareness), ICM
(exact + Monte Carlo fallback + live wiring into push/fold and aggression),
opponent tracking/classification, the state parser, and arbiter integration.
