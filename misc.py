"""Typed data models for candles, liquidations, setups, execution results, and Discord messages."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

from logger import logger


@dataclass
class Candle:
    """Candle class to hold OHLCV candle data."""

    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    time_frame: str = "5m"

    @property
    def dt_utc(self) -> datetime:
        return datetime.fromtimestamp(self.timestamp / 1000, tz=timezone.utc)

    def to_storage_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> "Candle":
        return cls(**data)


@dataclass
class Liquidation:
    """Liquidation class to hold aggregated liquidation event data."""

    _id: str
    amount: float
    direction: str
    time: int
    nr_of_liquidations: int
    candle: Candle
    on_liquidation_days: bool
    time_frame: str = "5m"

    def to_discord_dict(self) -> dict[str, Any]:
        """Return a clean, human-readable dictionary for Discord YAML output."""
        return {
            "Setup ID": self._id,
            "Direction": self.direction.upper(),
            "Amount": f"$ {round(self.amount, 2):,}",
            "Markets": self.nr_of_liquidations,
            "Active Trading Day": "Yes" if self.on_liquidation_days else "No",
        }

    def to_dict(self) -> dict[str, Any]:
        """Backwards-compatible alias for Discord-ready dictionary."""
        return self.to_discord_dict()

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "_id": self._id,
            "amount": self.amount,
            "direction": self.direction,
            "time": self.time,
            "nr_of_liquidations": self.nr_of_liquidations,
            "candle": self.candle.to_storage_dict(),
            "on_liquidation_days": self.on_liquidation_days,
            "time_frame": self.time_frame,
        }

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> "Liquidation":
        return cls(
            _id=str(data["_id"]),
            amount=float(data["amount"]),
            direction=str(data["direction"]),
            time=int(data["time"]),
            nr_of_liquidations=int(data["nr_of_liquidations"]),
            candle=Candle.from_storage_dict(data["candle"]),
            on_liquidation_days=bool(data["on_liquidation_days"]),
            time_frame=str(data.get("time_frame", "5m")),
        )


@dataclass
class LiquidationSet:
    """LiquidationSet class to hold a set of active liquidations."""

    liquidations: list[Liquidation]

    def total_liquidations(self, direction: str) -> int:
        return sum(
            liquidation.nr_of_liquidations
            for liquidation in self.liquidations
            if liquidation.direction == direction
        )

    def total_amount(self, direction: str) -> float:
        return sum(
            liquidation.amount
            for liquidation in self.liquidations
            if liquidation.direction == direction
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "Liquidations": [
                liquidation.to_discord_dict() for liquidation in self.liquidations
            ]
        }

    def remove_old_liquidations(self, now: datetime) -> None:
        """Remove liquidations older than 10 minutes."""
        try:
            now_rounded = now.replace(second=0, microsecond=0)
            cutoff = (now_rounded - timedelta(minutes=10)).timestamp()
            self.liquidations[:] = [
                liq for liq in self.liquidations if liq.time >= cutoff
            ]
        except Exception as exc:
            logger.error(f"Error removing old liquidations: {exc}")
            self.liquidations.clear()


@dataclass
class PositionToOpen:
    """Pending confirmed setup waiting for its trigger or cancel threshold."""

    _id: str
    liquidation: Liquidation
    candles_before_confirmation: int
    long_above: float | None
    long_tp: float | None
    long_sl: float | None
    long_weight: float | None
    short_below: float | None
    short_tp: float | None
    short_sl: float | None
    short_weight: float | None
    cancel_above: float | None
    cancel_below: float | None
    long_strategy: str = "reversed"
    short_strategy: str = "reversed"
    created_at_ts: int = 0

    def to_discord_dict(self) -> dict[str, Any]:
        """Return a clean, human-readable dictionary for Discord YAML output."""
        message_dict: dict[str, Any] = {
            "Setup ID": self._id,
            "Candles to Confirm": self.candles_before_confirmation,
        }
        if self.long_above is not None:
            message_dict["Long Trigger"] = {
                "Strategy": self.long_strategy.replace("_", " ").upper(),
                "Above": f"$ {self.long_above:,}",
                "Take Profit": f"{self.long_tp}%",
                "Stop Loss": f"{self.long_sl}%",
                "Weight": f"{round((self.long_weight or 0.0) * 100)}%",
            }
        if self.short_below is not None:
            message_dict["Short Trigger"] = {
                "Strategy": self.short_strategy.replace("_", " ").upper(),
                "Below": f"$ {self.short_below:,}",
                "Take Profit": f"{self.short_tp}%",
                "Stop Loss": f"{self.short_sl}%",
                "Weight": f"{round((self.short_weight or 0.0) * 100)}%",
            }
        if self.cancel_below is not None:
            message_dict["Cancel Below"] = f"$ {self.cancel_below:,}"
        if self.cancel_above is not None:
            message_dict["Cancel Above"] = f"$ {self.cancel_above:,}"
        return message_dict

    def init_message_dict(self) -> dict[str, Any]:
        """Backwards-compatible alias for to_discord_dict."""
        return self.to_discord_dict()

    def to_storage_dict(self) -> dict[str, Any]:
        return {
            "_id": self._id,
            "liquidation": self.liquidation.to_storage_dict(),
            "candles_before_confirmation": self.candles_before_confirmation,
            "long_above": self.long_above,
            "long_tp": self.long_tp,
            "long_sl": self.long_sl,
            "long_weight": self.long_weight,
            "short_below": self.short_below,
            "short_tp": self.short_tp,
            "short_sl": self.short_sl,
            "short_weight": self.short_weight,
            "cancel_above": self.cancel_above,
            "cancel_below": self.cancel_below,
            "long_strategy": self.long_strategy,
            "short_strategy": self.short_strategy,
            "created_at_ts": self.created_at_ts,
        }

    @classmethod
    def from_storage_dict(cls, data: dict[str, Any]) -> "PositionToOpen":
        return cls(
            _id=str(data["_id"]),
            liquidation=Liquidation.from_storage_dict(data["liquidation"]),
            candles_before_confirmation=int(data["candles_before_confirmation"]),
            long_above=data.get("long_above"),
            long_tp=data.get("long_tp"),
            long_sl=data.get("long_sl"),
            long_weight=data.get("long_weight"),
            short_below=data.get("short_below"),
            short_tp=data.get("short_tp"),
            short_sl=data.get("short_sl"),
            short_weight=data.get("short_weight"),
            cancel_above=data.get("cancel_above"),
            cancel_below=data.get("cancel_below"),
            long_strategy=str(data.get("long_strategy", "reversed")),
            short_strategy=str(data.get("short_strategy", "reversed")),
            created_at_ts=int(data.get("created_at_ts", 0)),
        )


@dataclass
class EntryExecutionResult:
    """Outcome summary of a limit-chase or market entry execution."""

    setup_id: str
    direction: str
    filled_amount: float
    avg_price: float
    stoploss_price: float
    takeprofit_price: float
    maker_amount: float
    taker_amount: float
    duration_sec: float
    execution_label: str
    dry_run: bool = False
    success: bool = True
    strategy_name: str = "reversed"
    basis_bps: Optional[float] = None

    def to_discord_dict(self, precision: int = 1) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "Setup ID": self.setup_id,
            "Strategy": self.strategy_name.replace("_", " ").upper(),
            "Direction": self.direction.upper(),
            "Size": f"{self.filled_amount:g} contract(s)",
            "Entry Price": f"$ {round(self.avg_price, precision):,}",
            "Stop Loss": f"$ {round(self.stoploss_price, precision):,}",
            "Take Profit": f"$ {round(self.takeprofit_price, precision):,}",
            "Execution": f"{self.execution_label} ({self.duration_sec:.1f}s)",
        }
        if self.basis_bps is not None:
            payload["Basis (BloFin vs Signal)"] = f"{self.basis_bps:+.1f} bps"
        if self.maker_amount > 0 and self.taker_amount > 0:
            payload["Fill Split"] = (
                f"{self.maker_amount:g} maker / {self.taker_amount:g} taker"
            )
        if self.dry_run:
            payload["Mode"] = "Dry Run (Paper)"
        return payload


@dataclass
class DiscordMessage:
    """DiscordMessage class to hold a queued Discord notification."""

    channel_id: int
    messages: List[str]
    at_everyone: bool = False
