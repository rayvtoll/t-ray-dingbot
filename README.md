# t-Ray-dingbot

Fully automatic trading bot for (BloFin) Futures using liquidations from Coinalyze, **Binance USDT-M public 5m signal candles** (+10s settle delay + basis guard), and **two complementary strategies**:

1. **`reversed`** *(unchanged)* — breakout setups using weekly `algorithm_input/algorithm_input-BTCUSDT-*-reversed-lvl2.csv`.
2. **`value_sweep`** — zero-lookahead 7D 90% FRVP sweep + 3-day weekly slope reversals (`SL = WF 6m` from `algorithm_input/algorithm_input-BTCUSDT-*-value_sweep-sl.csv` with `1.0%` fallback, toggleable via `VALUE_SWEEP_SL_MODE=fixed`; `TP = 0.75 × 7D VA width` clamped `2%–7%`, toggleable to `fixed` `3.0%`).

See `.env.example` for all `CANDLE_*` and `VALUE_SWEEP_*` configuration options.

For BloFin discount you can use my referral link if you like: TdkPZp

## To get started

### macOS Local Dev & Upgrading

Requires [`uv`](https://docs.astral.sh/uv/) (`brew install uv`).

```bash
# Install exact dependencies from cross-platform uv.lock
uv sync

# Run bot or tests
uv run python .
uv run python -m unittest discover -s tests -v

# Upgrade dependencies, regenerate uv.lock, sync & test
uv lock --upgrade && uv sync
uv run python -m unittest discover -s tests -v
# Then: git add pyproject.toml uv.lock && git commit && git push
```

### Linux Production Laptop Setup & Deploy

```bash
# One-time: install uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# First install / every deploy
git pull && uv sync --frozen

# Run (either command works — systemd/cron can keep using .venv/bin/python)
uv run python .
# or: .venv/bin/python .
```

## Variables

Have the following variables in your .env file

    COINALYZE_SECRET_API_KEY=
    POSITION_PERCENTAGE=
    EXCHANGE_NAME=
    EXCHANGE_API_KEY=
    EXCHANGE_SECRET_KEY=

If you want to use a discord bot you must add the following variables:

    USE_DISCORD=true
    DISCORD_PRIVATE_KEY=
    DISCORD_CHANNEL_POSITIONS_ID=
    DISCORD_CHANNEL_HEARTBEAT_ID=
    DISCORD_CHANNEL_LIQUIDATIONS_ID=
    DISCORD_CHANNEL_WATING_ID=
    DISCORD_CHANNEL_TRADES_ID=
