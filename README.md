# BTC 24h Scalp Race Bot

[![make.fun · btc-race-24h-20261130-0200](https://make.fun/badge/btc-race-24h-20261130-0200.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![rank](https://make.fun/badge/btc-race-24h-20261130-0200/HasanAsgap/btc-scalp-race-24h-20261130/rank.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![reward](https://make.fun/badge/btc-race-24h-20261130-0200/HasanAsgap/btc-scalp-race-24h-20261130/reward.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)

A BTC scalping bot for make.fun's [btc-race-24h-20261130-0200](https://make.fun/bounty/btc-race-24h-20261130-0200) — race a trading bot live for 24 hours on 1-minute bars.

## Strategy: Two-Tier Barbell

Most 1-minute bars are noise, so the bot stays flat almost all the time and only spends real money on two kinds of trade.

- **Tier 1 (core):** 98% of cash into a genuine multi-bar momentum breakout — a new 25-bar closing high with a rising trend, enough volatility to be real but not so much that the move is already exhausted, plus a directional-efficiency filter that keeps chop out.
- **Tier 2 (probes):** a small fixed $101 trade whose only job is to guarantee a minimum number of filled orders; paced so the quota (3 round-trips) is mathematically complete by bar 236, then switches off forever. Core round-trips count toward the same quota.

## Dev results (24h window, 1,440 bars)

- Net PnL: **+$4.46** (12 trades, win rate 33%, max drawdown ~1.05%)
- Still positive (+$1.86) at 2x fees
- Deterministic: two runs produce byte-identical action logs

## Run

```bash
python3 main.py
```

Stdlib only, no network, no clock. The entrypoint is `main.py`; `vendor/makefun_bars.py` is the kit's bar shim.
