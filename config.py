"""Centralized, typed configuration loaded from .env via python-decouple.

100% backwards-compatible with every existing t-ray-dingbot .env variable.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from decouple import Csv, config


DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True)
class BotConfig:
    # Execution mode (default False to preserve live behavior for existing .env files)
    dry_run: bool

    # Exchange (BloFin)
    exchange_name: str
    exchange_api_key: str
    exchange_secret_key: str
    exchange_passphrase: str
    ticker: str
    price_precision: int
    leverage: int

    # Sizing & strategy
    use_fixed_risk: bool
    fixed_risk_ex_fees: float
    position_percentage: float
    smooth_out_setups: bool
    smooth_amount: float
    forbidden_nr_of_candles_before_entry: frozenset[int]

    # Entry execution
    entry_order_type: str  # "limit_chase" | "market"
    limit_chase_timeout_sec: float
    limit_chase_interval_sec: float
    limit_chase_max_slippage_pct: float  # percentage, e.g. 0.20 = 0.20%
    limit_chase_market_fallback: bool

    # Scheduling & persistence
    candle_settle_delay_sec: int
    state_dir: Path

    # Coinalyze
    coinalyze_api_key: str
    minimal_nr_of_liquidations: int
    minimal_liquidation: int
    n_minutes_timedelta: int
    interval: str
    liquidation_days: frozenset[int]

    # Discord
    use_discord: bool = False
    use_at_everyone: bool = False
    discord_private_key: str = ""
    discord_channel_positions_id: int = 0
    discord_channel_heartbeat_id: int = 0
    discord_channel_liquidations_id: int = 0
    discord_channel_trades_id: int = 0
    discord_channel_waiting_id: int = 0

    def summary_dict(self) -> dict:
        active_days = [
            DAY_NAMES[d] for d in sorted(self.liquidation_days) if 0 <= d <= 6
        ]
        summary: dict = {
            "Mode": "Dry Run (Paper)" if self.dry_run else "Live (Real Orders)",
            "Exchange": self.exchange_name,
            "Market": self.ticker,
            "Leverage": f"{self.leverage}x",
            "Entry Order Type": (
                "Limit Chase (Post-Only)"
                if self.entry_order_type == "limit_chase"
                else "Market"
            ),
        }
        if self.entry_order_type == "limit_chase":
            summary["Limit Chase Timeout"] = f"{self.limit_chase_timeout_sec:g}s"
            summary["Limit Chase Interval"] = f"{self.limit_chase_interval_sec:g}s"
            summary["Max Chase Slippage"] = f"{self.limit_chase_max_slippage_pct:g}%"
            summary["Market Fallback"] = (
                "Enabled" if self.limit_chase_market_fallback else "Disabled"
            )

        summary["Position Sizing"] = (
            f"$ {self.fixed_risk_ex_fees:g} Fixed Risk (ex fees)"
            if self.use_fixed_risk
            else f"{self.position_percentage:g}x Balance Fraction"
        )
        summary["Smooth Setups"] = (
            f"Yes ({self.smooth_amount * 100:g}%)" if self.smooth_out_setups else "No"
        )
        summary["Min Liquidation"] = f"$ {self.minimal_liquidation:,}"
        summary["Min Liquidation Markets"] = self.minimal_nr_of_liquidations
        summary["Interval"] = self.interval
        summary["Active Days"] = ", ".join(active_days) if active_days else "None"
        summary["Forbidden Entry Candles"] = (
            sorted(self.forbidden_nr_of_candles_before_entry)
            if self.forbidden_nr_of_candles_before_entry
            else "None"
        )
        summary["Candle Settle Delay"] = f"+{self.candle_settle_delay_sec}s"
        return summary


def load_config() -> BotConfig:
    use_discord = config("USE_DISCORD", cast=bool, default=False)
    entry_order_type = str(
        config("ENTRY_ORDER_TYPE", default="limit_chase")
    ).strip().lower()
    if entry_order_type not in ("limit_chase", "market"):
        raise ValueError(
            f"Invalid ENTRY_ORDER_TYPE={entry_order_type!r}; expected 'limit_chase' or 'market'."
        )

    return BotConfig(
        dry_run=config("DRY_RUN", cast=bool, default=False),
        exchange_name=config("EXCHANGE_NAME", default="blofin"),
        exchange_api_key=config("EXCHANGE_API_KEY", default=""),
        exchange_secret_key=config("EXCHANGE_SECRET_KEY", default=""),
        exchange_passphrase=config("EXCHANGE_PASSPHRASE", default=""),
        ticker=config("TICKER", default="BTC/USDT:USDT"),
        price_precision=config("EXCHANGE_PRICE_PRECISION", cast=int, default=1),
        leverage=config("LEVERAGE", cast=int, default=10),
        use_fixed_risk=config("USE_FIXED_RISK", cast=bool, default=False),
        fixed_risk_ex_fees=config("FIXED_RISK_EX_FEES", cast=float, default=50.0),
        position_percentage=config("POSITION_PERCENTAGE", cast=float, default=1.0),
        smooth_out_setups=config("SMOOTH_OUT_SETUPS", cast=bool, default=True),
        smooth_amount=config("SMOOTH_AMOUNT", cast=float, default=0.1),
        forbidden_nr_of_candles_before_entry=frozenset(
            config("FORBIDDEN_NR_OF_CANDLES_BEFORE_ENTRY", cast=Csv(int), default="1")
        ),
        entry_order_type=entry_order_type,
        limit_chase_timeout_sec=config(
            "LIMIT_CHASE_TIMEOUT_SEC", cast=float, default=40.0
        ),
        limit_chase_interval_sec=config(
            "LIMIT_CHASE_INTERVAL_SEC", cast=float, default=4.0
        ),
        limit_chase_max_slippage_pct=config(
            "LIMIT_CHASE_MAX_SLIPPAGE_PCT", cast=float, default=0.20
        ),
        limit_chase_market_fallback=config(
            "LIMIT_CHASE_MARKET_FALLBACK", cast=bool, default=True
        ),
        candle_settle_delay_sec=config(
            "CANDLE_SETTLE_DELAY_SEC", cast=int, default=10
        ),
        state_dir=Path(config("STATE_DIR", default="state")),
        coinalyze_api_key=config("COINALYZE_SECRET_API_KEY", default=""),
        minimal_nr_of_liquidations=config(
            "MINIMAL_NR_OF_LIQUIDATIONS", cast=int, default=1
        ),
        minimal_liquidation=config("MINIMAL_LIQUIDATION", cast=int, default=2000),
        n_minutes_timedelta=config("N_MINUTES_TIMEDELTA", cast=int, default=5),
        interval=config("INTERVAL", default="5min"),
        liquidation_days=frozenset(
            config("LIQUIDATION_DAYS", cast=Csv(int), default="0,1,2,3,4")
        ),
        use_discord=use_discord,
        use_at_everyone=config("USE_AT_EVERYONE", cast=bool, default=False),
        discord_private_key=(
            config("DISCORD_PRIVATE_KEY", default="") if use_discord else ""
        ),
        discord_channel_positions_id=(
            config("DISCORD_CHANNEL_POSITIONS_ID", cast=int, default=0)
            if use_discord
            else 0
        ),
        discord_channel_heartbeat_id=(
            config("DISCORD_CHANNEL_HEARTBEAT_ID", cast=int, default=0)
            if use_discord
            else 0
        ),
        discord_channel_liquidations_id=(
            config("DISCORD_CHANNEL_LIQUIDATIONS_ID", cast=int, default=0)
            if use_discord
            else 0
        ),
        discord_channel_trades_id=(
            config("DISCORD_CHANNEL_TRADES_ID", cast=int, default=0)
            if use_discord
            else 0
        ),
        discord_channel_waiting_id=(
            config("DISCORD_CHANNEL_WAITING_ID", cast=int, default=0)
            if use_discord
            else 0
        ),
    )
