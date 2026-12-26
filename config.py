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

    # Signal candle feed (Binance USDT-M public klines -> BloFin execution)
    candle_data_source: str = "binance"  # "binance" | "blofin"
    candle_fallback_to_blofin: bool = True
    candle_warmup_bars: int = 3000
    max_exchange_basis_pct: float = 0.35

    # Value Sweep strategy (7D 90% FRVP sweep + weekly slope + fixed SL + va_width TP)
    enable_value_sweep: bool = True
    value_sweep_days: frozenset[int] = frozenset({0, 1, 2, 3, 4, 5, 6})
    value_sweep_min_liquidation_amount: float = 10000.0
    value_sweep_sl_mode: str = "wf_6m"  # "wf_6m" | "fixed"
    value_sweep_sl_pct: float = 1.0
    value_sweep_tp_mode: str = "va_width"  # "va_width" | "fixed"
    value_sweep_tp_fixed_pct: float = 3.0
    value_sweep_tp_va_mult: float = 0.75
    value_sweep_tp_min_pct: float = 2.0
    value_sweep_tp_max_pct: float = 7.0
    value_sweep_va_days: int = 7
    value_sweep_va_pct: float = 0.90
    value_sweep_slope_days: int = 3
    value_sweep_weight: float = 1.0
    value_sweep_max_wait_hours: int = 12
    value_sweep_no_overlap: bool = True

    # SL Watchdog (60s exchange-truth reconciliation + emergency native TPSL SL)
    enable_sl_watchdog: bool = True
    sl_watchdog_fallback_pct: float = 1.5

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
        summary["Candle Source"] = (
            f"{self.candle_data_source.upper()}"
            + (" (fallback: BloFin)" if self.candle_data_source == "binance" and self.candle_fallback_to_blofin else "")
        )
        summary["Max Basis Guard"] = f"{self.max_exchange_basis_pct:g}%"
        if self.enable_value_sweep:
            tp_desc = (
                f"{self.value_sweep_tp_va_mult:g}x {self.value_sweep_va_days}D VA "
                f"({self.value_sweep_tp_min_pct:g}-{self.value_sweep_tp_max_pct:g}%)"
                if self.value_sweep_tp_mode == "va_width"
                else f"{self.value_sweep_tp_fixed_pct:g}% fixed"
            )
            sl_desc = (
                f"WF 6m (fallback {self.value_sweep_sl_pct:g}%)"
                if self.value_sweep_sl_mode == "wf_6m"
                else f"{self.value_sweep_sl_pct:g}% fixed"
            )
            summary["Value Sweep"] = (
                f"ON (SL={sl_desc}, TP={tp_desc}, "
                f"minLiq=${self.value_sweep_min_liquidation_amount:,.0f}, weight={self.value_sweep_weight:g})"
            )
        else:
            summary["Value Sweep"] = "OFF"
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
    candle_data_source = str(
        config("CANDLE_DATA_SOURCE", default="binance")
    ).strip().lower()
    if candle_data_source not in ("binance", "blofin"):
        raise ValueError(
            f"Invalid CANDLE_DATA_SOURCE={candle_data_source!r}; expected 'binance' or 'blofin'."
        )
    value_sweep_sl_mode = str(
        config("VALUE_SWEEP_SL_MODE", default="wf_6m")
    ).strip().lower()
    if value_sweep_sl_mode not in ("wf_6m", "fixed"):
        raise ValueError(
            f"Invalid VALUE_SWEEP_SL_MODE={value_sweep_sl_mode!r}; expected 'wf_6m' or 'fixed'."
        )
    value_sweep_tp_mode = str(
        config("VALUE_SWEEP_TP_MODE", default="va_width")
    ).strip().lower()
    if value_sweep_tp_mode not in ("va_width", "fixed"):
        raise ValueError(
            f"Invalid VALUE_SWEEP_TP_MODE={value_sweep_tp_mode!r}; expected 'va_width' or 'fixed'."
        )

    vs_min_liq_raw = config("VALUE_SWEEP_MIN_LIQUIDATION_AMOUNT", default=None)
    if vs_min_liq_raw is None:
        vs_min_liq_raw = config("VALUE_SWEEP_MIN_LIQ", default="10000.0")
    value_sweep_min_liquidation_amount = float(vs_min_liq_raw)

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
        enable_sl_watchdog=config("ENABLE_SL_WATCHDOG", cast=bool, default=True),
        sl_watchdog_fallback_pct=config(
            "SL_WATCHDOG_FALLBACK_PCT", cast=float, default=1.5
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
        candle_data_source=candle_data_source,
        candle_fallback_to_blofin=config("CANDLE_FALLBACK_TO_BLOFIN", cast=bool, default=True),
        candle_warmup_bars=config("CANDLE_WARMUP_BARS", cast=int, default=3000),
        max_exchange_basis_pct=config("MAX_EXCHANGE_BASIS_PCT", cast=float, default=0.35),
        enable_value_sweep=config("ENABLE_VALUE_SWEEP", cast=bool, default=True),
        value_sweep_days=frozenset(
            config("VALUE_SWEEP_DAYS", cast=Csv(int), default="0,1,2,3,4,5,6")
        ),
        value_sweep_min_liquidation_amount=value_sweep_min_liquidation_amount,
        value_sweep_sl_mode=value_sweep_sl_mode,
        value_sweep_sl_pct=config("VALUE_SWEEP_SL_PCT", cast=float, default=1.0),
        value_sweep_tp_mode=value_sweep_tp_mode,
        value_sweep_tp_fixed_pct=config("VALUE_SWEEP_TP_FIXED_PCT", cast=float, default=3.0),
        value_sweep_tp_va_mult=config("VALUE_SWEEP_TP_VA_MULT", cast=float, default=0.75),
        value_sweep_tp_min_pct=config("VALUE_SWEEP_TP_MIN_PCT", cast=float, default=2.0),
        value_sweep_tp_max_pct=config("VALUE_SWEEP_TP_MAX_PCT", cast=float, default=7.0),
        value_sweep_va_days=config("VALUE_SWEEP_VA_DAYS", cast=int, default=7),
        value_sweep_va_pct=config("VALUE_SWEEP_VA_PCT", cast=float, default=0.90),
        value_sweep_slope_days=config("VALUE_SWEEP_SLOPE_DAYS", cast=int, default=3),
        value_sweep_weight=config("VALUE_SWEEP_WEIGHT", cast=float, default=1.0),
        value_sweep_max_wait_hours=config("VALUE_SWEEP_MAX_WAIT_HOURS", cast=int, default=12),
        value_sweep_no_overlap=config("VALUE_SWEEP_NO_OVERLAP", cast=bool, default=True),
    )
