# t-Ray-dingbot

Fully automatic trading bot for (BloFin) Futures using liquidations from Coinalyze, **Binance USDT-M public 5m signal candles** (+10s settle delay + basis guard), and **two complementary strategies**:

1. **`reversed`** *(unchanged)* — breakout setups using weekly `algorithm_input/algorithm_input-BTCUSDT-*-reversed-lvl2.csv`.
2. **`value_sweep`** — zero-lookahead 7D 90% FRVP sweep + 3-day weekly slope reversals (`SL = WF 6m` from `algorithm_input/algorithm_input-BTCUSDT-*-value_sweep-sl.csv` with `1.0%` fallback, toggleable via `VALUE_SWEEP_SL_MODE=fixed`; `TP = 0.75 × 7D VA width` clamped `2%–7%`, toggleable to `fixed` `3.0%`).

See `.env.example` for all `CANDLE_*` and `VALUE_SWEEP_*` configuration options.

For BloFin discount you can use my referral link if you like: TdkPZp

## To get started

    python -m venv venv
    source venv/bin/activate
    pip install --upgrade pip
    pip install -r requirements.txt
    python .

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
