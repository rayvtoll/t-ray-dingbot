"""Async BloFin exchange client, strategy engine, state persistence, and non-blocking limit chase."""

from __future__ import annotations

import asyncio
import json
import math
import os
import time
from copy import deepcopy
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import ccxt.pro as ccxt
import pandas as pd

from config import BotConfig
from discord_client import DiscordNotifier, get_discord_table
from indicators import compute_weekly_frvp_snapshot
from logger import logger
from misc import (
    Candle,
    EntryExecutionResult,
    Liquidation,
    LiquidationSet,
    PositionToOpen,
)

LONG = "long"
SHORT = "short"

DEFAULT_DRY_RUN_BALANCE_USDT = 1000.0
POST_CANCEL_SETTLE_SEC = 0.5
SL_SETTLE_DELAY_SEC = 1.0
ORDER_RETRY_ATTEMPTS = 3
ORDER_RETRY_DELAY_SEC = 1.5
EPS = 1e-9


def _is_post_only_rejection(exc: Exception) -> bool:
    name = type(exc).__name__.lower()
    msg = str(exc).lower()
    return (
        "immediatelyfillable" in name
        or "postonly" in name
        or "post only" in msg
        or "post_only" in msg
        or "immediately" in msg
        or "would execute as taker" in msg
        or "order would match" in msg
    )


class Exchange:
    """Handles BloFin market data, exact v1 liquidation strategy, state persistence, and order execution."""

    def __init__(
        self,
        cfg: BotConfig,
        liquidation_set: LiquidationSet,
        notifier: DiscordNotifier,
        exchange_client: Optional[ccxt.Exchange] = None,
        data_exchange_client: Optional[ccxt.Exchange] = None,
    ) -> None:
        self.cfg = cfg
        self.liquidation_set = liquidation_set
        self.notifier = notifier

        if exchange_client is not None:
            self.exchange = exchange_client
        else:
            exchange_cls = getattr(ccxt, cfg.exchange_name)
            ccxt_conf: dict = {"enableRateLimit": True}
            if cfg.exchange_api_key and cfg.exchange_secret_key:
                ccxt_conf.update(
                    {
                        "apiKey": cfg.exchange_api_key,
                        "secret": cfg.exchange_secret_key,
                        "password": cfg.exchange_passphrase,
                    }
                )
            self.exchange = exchange_cls(config=ccxt_conf)

        if data_exchange_client is not None:
            self.data_exchange = data_exchange_client
        elif exchange_client is not None:
            # Preserve unit-test mock isolation when only exchange_client is passed
            self.data_exchange = exchange_client
        elif cfg.candle_data_source == "binance":
            self.data_exchange = ccxt.binance(
                {"enableRateLimit": True, "options": {"defaultType": "swap"}}
            )
        else:
            self.data_exchange = self.exchange

        self.contract_size: float = 0.001
        self.min_contracts: float = 0.1
        self.amount_step: float = 0.1

        self.candles_df: pd.DataFrame = pd.DataFrame(
            columns=["open", "high", "low", "close", "volume"]
        )
        self.positions_to_open: List[PositionToOpen] = []
        self.positions: List[dict] = []
        self.market_sl_orders: List[dict] = []
        self.limit_orders: List[dict] = []

        self._position_size: Optional[float] = None
        self._active_entry_tasks: set[asyncio.Task] = set()
        self._active_entry_directions: Dict[str, str] = {}
        self._sl_locks: Dict[str, asyncio.Lock] = {
            LONG: asyncio.Lock(),
            SHORT: asyncio.Lock(),
        }
        self._chasing_directions: Dict[str, int] = {LONG: 0, SHORT: 0}
        self._last_known_sl: Dict[str, float] = {}
        self._last_pos_snapshot: str = ""
        self.last_evaluated_5m_ms: int = 0
        self._last_signal_close: Optional[float] = None

        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_file: Path = self.cfg.state_dir / "bot_state.json"

    # ------------------------------------------------------------------
    # Startup, Persistence & Shutdown
    # ------------------------------------------------------------------

    @property
    def has_active_work(self) -> bool:
        return bool(
            self._active_entry_tasks
            or self.positions_to_open
            or self.positions
            or self.market_sl_orders
            or self.limit_orders
        )

    @property
    def active_entry_count(self) -> int:
        return len(self._active_entry_tasks)

    @property
    def position_size(self) -> float:
        return self._position_size if self._position_size is not None else self.min_contracts

    async def initialize(self) -> None:
        """Load market specs, set leverage (live), restore saved state, and compute initial size."""
        try:
            markets = await self.exchange.load_markets()
            market = (markets or {}).get(self.cfg.ticker, {})
            if market:
                self.contract_size = float(market.get("contractSize") or 0.001)
                limits_amt = market.get("limits", {}).get("amount", {})
                self.min_contracts = float(limits_amt.get("min") or 0.1)
                prec_amt = market.get("precision", {}).get("amount")
                if prec_amt is not None:
                    self.amount_step = (
                        float(prec_amt) if prec_amt < 1 else 10 ** (-int(prec_amt))
                    )
            logger.info(
                f"Loaded {self.cfg.ticker}: contract_size={self.contract_size} BTC, "
                f"min_contracts={self.min_contracts}, amount_step={self.amount_step}"
            )
        except Exception as exc:
            logger.warning(f"Could not load markets for {self.cfg.ticker}: {exc}")

        if not self.cfg.dry_run:
            for direction in (LONG, SHORT):
                await self.set_leverage(
                    symbol=self.cfg.ticker,
                    leverage=self.cfg.leverage,
                    direction=direction,
                )

        self._load_state()
        await self.set_position_sizes()
        if self.cfg.enable_value_sweep:
            await self.warmup_candles(self.cfg.candle_warmup_bars)

    async def prime_last_closed_candle(self) -> Optional[Candle]:
        """Record the newest already-closed 5m candle on startup so mid-bar restarts don't double-run."""
        candle = await self.fetch_latest_closed_candle(strict_expected=False)
        if candle is not None:
            logger.info(
                f"Primed last closed 5m candle ({self._candle_source_label()}): "
                f"{candle.dt_utc.strftime('%Y-%m-%d %H:%M')} UTC (close=$ {candle.close:,.1f})"
            )
        return candle

    async def close(self) -> None:
        """Wait briefly for in-flight entry tasks, persist state, and close CCXT session(s)."""
        if self._active_entry_tasks:
            logger.info(
                f"Waiting up to 5s for {len(self._active_entry_tasks)} active entry task(s)..."
            )
            done, pending = await asyncio.wait(
                self._active_entry_tasks, timeout=5.0
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        self._save_state()
        if self.data_exchange is not self.exchange:
            await self.data_exchange.close()
        await self.exchange.close()

    def _save_state(self) -> None:
        """Atomically persist pending liquidations and waiting setups to disk."""
        payload = {
            "liquidations": [
                liq.to_storage_dict() for liq in self.liquidation_set.liquidations
            ],
            "positions_to_open": [
                pos.to_storage_dict() for pos in self.positions_to_open
            ],
        }
        self.cfg.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_file)

    def _load_state(self) -> None:
        if not self.state_file.exists():
            return
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            loaded_liqs = [
                Liquidation.from_storage_dict(item)
                for item in data.get("liquidations", [])
            ]
            loaded_pos = [
                PositionToOpen.from_storage_dict(item)
                for item in data.get("positions_to_open", [])
            ]
            self.liquidation_set.liquidations[:] = loaded_liqs
            self.positions_to_open = loaded_pos
            if loaded_liqs or loaded_pos:
                logger.info(
                    f"Restored state from disk: {len(loaded_liqs)} liquidation(s), "
                    f"{len(loaded_pos)} waiting setup(s)."
                )
        except Exception as exc:
            logger.error(f"Failed loading persisted state from {self.state_file}: {exc}")

    # ------------------------------------------------------------------
    # Utilities
    # ------------------------------------------------------------------

    @staticmethod
    def _safe_float(value, default: float = 0.0) -> float:
        try:
            if value is None or value == "":
                return default
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _current_5m_open_ms() -> int:
        return (int(time.time()) // 300) * 300 * 1000

    def _round_contracts(self, raw_contracts: float, clamp_min: bool = False) -> float:
        step = self.amount_step if self.amount_step > 0 else 0.1
        rounded = round(round(raw_contracts / step) * step, 6)
        if clamp_min:
            return max(rounded, self.min_contracts)
        return rounded if rounded >= self.min_contracts - EPS else 0.0

    def _format_price(self, price: float) -> str:
        return f"$ {round(price, self.cfg.price_precision):,}"

    def get_sl_and_tp_price(
        self,
        direction: str,
        price: float,
        stoploss_percentage: float,
        takeprofit_percentage: float,
    ) -> Tuple[float, float]:
        """Calculate stop loss and take profit prices from a given entry price."""
        prec = self.cfg.price_precision
        if direction == LONG:
            stoploss_price = round(price * (1.0 - (stoploss_percentage / 100.0)), prec)
            takeprofit_price = round(
                price * (1.0 + (takeprofit_percentage / 100.0)), prec
            )
        else:
            stoploss_price = round(price * (1.0 + (stoploss_percentage / 100.0)), prec)
            takeprofit_price = round(
                price * (1.0 - (takeprofit_percentage / 100.0)), prec
            )
        return stoploss_price, takeprofit_price

    # ------------------------------------------------------------------
    # Exchange Market Data & Account Info
    # ------------------------------------------------------------------

    async def set_leverage(self, symbol: str, leverage: int, direction: str) -> None:
        try:
            res = await self.exchange.set_leverage(
                symbol=symbol,
                leverage=leverage,
                params={"marginMode": "isolated", "positionSide": direction},
            )
            logger.info(f"Leverage set ({direction}={leverage}x): {res}")
        except Exception as exc:
            logger.warning(f"Error setting leverage ({direction}): {exc}")

    def _candle_source_label(self) -> str:
        return "BINANCE" if (self.data_exchange is not self.exchange and self.cfg.candle_data_source == "binance") else self.cfg.exchange_name.upper()

    async def _fetch_warmup_from_client(
        self, client: ccxt.Exchange, target_bars: int, page_limit: int
    ) -> List[list]:
        current_open_ms = self._current_5m_open_ms()
        since_ms = current_open_ms - (target_bars + 20) * 300_000
        rows: Dict[int, list] = {}
        cursor = since_ms
        max_pages = max(10, (target_bars // page_limit) + 5)

        for _ in range(max_pages):
            batch = await client.fetch_ohlcv(
                symbol=self.cfg.ticker,
                timeframe="5m",
                since=cursor,
                limit=page_limit,
            )
            if not batch:
                break
            for item in batch:
                ts_ms = int(item[0])
                if ts_ms < current_open_ms:
                    rows[ts_ms] = item
            last_ts = int(batch[-1][0])
            if last_ts >= current_open_ms - 300_000 or last_ts <= cursor:
                break
            cursor = last_ts + 300_000

        return [rows[k] for k in sorted(rows.keys())[-target_bars:]]

    async def warmup_candles(self, target_bars: Optional[int] = None) -> int:
        """Paginate closed 5m candles from Binance (fallback BloFin) to warm up 7D FRVP + slope."""
        bars = int(target_bars or self.cfg.candle_warmup_bars)
        use_binance = self.data_exchange is not self.exchange and self.cfg.candle_data_source == "binance"
        ordered: List[list] = []
        used_source = self._candle_source_label()

        try:
            ordered = await self._fetch_warmup_from_client(
                self.data_exchange, bars, 1000 if use_binance else 300
            )
            if not ordered:
                raise RuntimeError(f"Empty OHLCV warmup from {used_source}")
        except Exception as exc:
            logger.error(f"OHLCV warmup failed on {used_source}: {exc}")
            if use_binance and self.cfg.candle_fallback_to_blofin:
                logger.warning("Falling back to BloFin 5m OHLCV for warmup...")
                try:
                    ordered = await self._fetch_warmup_from_client(self.exchange, bars, 300)
                    used_source = self.cfg.exchange_name.upper()
                except Exception as fb_exc:
                    logger.error(f"BloFin fallback warmup also failed: {fb_exc}")
                    return len(self.candles_df)
            else:
                return len(self.candles_df)

        if not ordered:
            return len(self.candles_df)

        idx = pd.to_datetime([r[0] for r in ordered], unit="ms", utc=True)
        self.candles_df = pd.DataFrame(
            {
                "open": [float(r[1]) for r in ordered],
                "high": [float(r[2]) for r in ordered],
                "low": [float(r[3]) for r in ordered],
                "close": [float(r[4]) for r in ordered],
                "volume": [float(r[5]) for r in ordered],
            },
            index=idx,
        )
        self._last_signal_close = float(self.candles_df["close"].iloc[-1])
        logger.info(
            f"Warmup complete ({used_source}): {len(self.candles_df):,} closed 5m candles "
            f"({self.candles_df.index[0].strftime('%Y-%m-%d %H:%M')} -> "
            f"{self.candles_df.index[-1].strftime('%Y-%m-%d %H:%M')} UTC)"
        )
        return len(self.candles_df)

    def _append_closed_rows(self, closed: List[list]) -> None:
        if not closed:
            return
        for r in closed:
            ts_utc = pd.Timestamp(int(r[0]), unit="ms", tz="UTC")
            self.candles_df.loc[ts_utc] = [
                float(r[1]),
                float(r[2]),
                float(r[3]),
                float(r[4]),
                float(r[5]),
            ]
        self.candles_df = self.candles_df.sort_index().iloc[-self.cfg.candle_warmup_bars :]

    async def fetch_latest_closed_candle(self, strict_expected: bool = True) -> Optional[Candle]:
        """Fetch recent closed 5m candles from Binance (fallback BloFin) with strict bar timing."""
        use_binance = self.data_exchange is not self.exchange and self.cfg.candle_data_source == "binance"
        used_source = self._candle_source_label()
        batch = None

        try:
            batch = await self.data_exchange.fetch_ohlcv(
                symbol=self.cfg.ticker,
                timeframe="5m",
                limit=4,
            )
            self.notifier.clear_error("signal_ohlcv", f"{used_source} 5m OHLCV feed")
        except Exception as exc:
            logger.error(f"Error fetching 5m OHLCV from {used_source}: {exc}")
            self.notifier.heartbeat_error(
                "signal_ohlcv", [f"Error fetching 5m OHLCV from {used_source}:", str(exc)]
            )
            if use_binance and self.cfg.candle_fallback_to_blofin:
                try:
                    batch = await self.exchange.fetch_ohlcv(
                        symbol=self.cfg.ticker,
                        timeframe="5m",
                        limit=4,
                    )
                    used_source = f"{self.cfg.exchange_name.upper()} (fallback)"
                except Exception as fb_exc:
                    logger.error(f"BloFin fallback 5m OHLCV also failed: {fb_exc}")
                    return None
            else:
                return None

        if not batch:
            return None

        current_open_ms = self._current_5m_open_ms()
        expected_closed_ms = current_open_ms - 300_000
        closed = [r for r in batch if int(r[0]) < current_open_ms]
        if not closed:
            return None

        newest_row = max(closed, key=lambda r: int(r[0]))
        newest_ts = int(newest_row[0])
        if newest_ts <= self.last_evaluated_5m_ms:
            return None
        # If the just-closed bar isn't finalized yet at +10s, let retry loop re-check shortly
        if strict_expected and self.last_evaluated_5m_ms > 0 and newest_ts < expected_closed_ms:
            logger.info(
                f"{used_source} bar {expected_closed_ms} not finalized yet "
                f"(newest={newest_ts}) — waiting for retry."
            )
            return None

        # Auto-heal gaps > 15m so rolling 7D FRVP stays complete
        if (
            self.cfg.enable_value_sweep
            and not self.candles_df.empty
            and (newest_ts - int(self.candles_df.index[-1].timestamp() * 1000)) > 15 * 60 * 1000
        ):
            await self.warmup_candles(self.cfg.candle_warmup_bars)
        else:
            self._append_closed_rows(closed)

        candle = Candle(
            timestamp=newest_ts,
            open=float(newest_row[1]),
            high=float(newest_row[2]),
            low=float(newest_row[3]),
            close=float(newest_row[4]),
            volume=float(newest_row[5]),
        )
        self.last_evaluated_5m_ms = newest_ts
        self._last_signal_close = candle.close
        logger.info(
            f"Closed 5m candle ({used_source}) {candle.dt_utc.strftime('%H:%M')} UTC | "
            f"O={candle.open:.1f} H={candle.high:.1f} L={candle.low:.1f} C={candle.close:.1f}"
        )
        return candle

    async def get_last_candle(self) -> Optional[Candle]:
        """Backwards-compatible alias for fetch_latest_closed_candle."""
        return await self.fetch_latest_closed_candle()

    async def get_bid_ask(self) -> Optional[Tuple[float, float, float]]:
        """Fetch (bid, ask, last) from BloFin ticker in a single call."""
        try:
            ticker_data = await self.exchange.fetch_ticker(symbol=self.cfg.ticker)
            last = self._safe_float(ticker_data.get("last"), 0.0)
            bid = self._safe_float(ticker_data.get("bid"), last)
            ask = self._safe_float(ticker_data.get("ask"), last)
            if last <= 0 and bid > 0 and ask > 0:
                last = 0.5 * (bid + ask)
            if bid <= 0:
                bid = last
            if ask <= 0:
                ask = last
            if bid <= 0 or ask <= 0:
                return None
            return bid, ask, last
        except Exception as exc:
            logger.error(f"Error fetching ticker: {exc}")
            self.notifier.heartbeat_error(
                "blofin_ticker", ["Error fetching ticker from exchange:", str(exc)]
            )
            return None

    async def get_price(self) -> Optional[float]:
        """Get the current last trade price from the exchange ticker."""
        quote = await self.get_bid_ask()
        return quote[2] if quote is not None else None

    async def set_position_sizes(self) -> None:
        """Recalculate base position size using the exact v1 formula.

        On transient errors, preserves the last known good _position_size rather than
        overwriting it with 0.1.
        """
        try:
            price = await self.get_price()
            if price is None or price <= 0:
                raise RuntimeError("Ticker price unavailable")

            if self.cfg.use_fixed_risk:
                usdt_size = (
                    self.cfg.fixed_risk_ex_fees * (1.0 / self.cfg.leverage * 100.0)
                )
            else:
                if (
                    self.cfg.dry_run
                    and (not self.cfg.exchange_api_key or not self.cfg.exchange_secret_key)
                ):
                    total_balance = DEFAULT_DRY_RUN_BALANCE_USDT
                    logger.info(
                        f"[DRY_RUN] Using simulated balance $ {total_balance:,.2f} USDT (no API keys)"
                    )
                else:
                    balance: dict = await self.exchange.fetch_balance()
                    total_balance = self._safe_float(
                        balance.get("USDT", {}).get("total"), 0.0
                    )
                    if total_balance <= 0:
                        raise RuntimeError(f"Invalid USDT balance: {total_balance}")
                usdt_size = (
                    total_balance / self.cfg.leverage * self.cfg.position_percentage
                )

            contracts_per_btc = 1.0 / self.contract_size if self.contract_size > 0 else 1000.0
            new_size = round(
                usdt_size / price * self.cfg.leverage * contracts_per_btc, 1
            )
            if new_size <= 0:
                raise RuntimeError(f"Calculated invalid position size: {new_size}")

            self.notifier.clear_error("blofin_balance", "BloFin balance/sizing API")

            if self._position_size is None:
                self._position_size = new_size
                logger.info(f"Initial position size base: {self._position_size} contract(s)")
            elif new_size != self._position_size:
                logger.info(
                    f"Updated position size base: {self._position_size} -> {new_size} contract(s)"
                )
                self._position_size = new_size

        except Exception as exc:
            logger.error(f"Error setting position size: {exc}")
            self.notifier.heartbeat_error(
                "blofin_balance", ["Error setting position size:", str(exc)]
            )
            if self._position_size is None:
                self._position_size = self.min_contracts
                logger.warning(
                    f"Defaulting uninitialized position size base to {self._position_size}"
                )
            else:
                logger.warning(
                    f"Keeping last known good position size base: {self._position_size}"
                )

    async def get_open_positions(self) -> None:
        """Fetch live BloFin positions/orders and post a clean YAML snapshot only when changed."""
        if self.cfg.dry_run:
            return

        prec = self.cfg.price_precision
        open_pos: List[dict] = []
        open_sl: List[dict] = []
        open_limits: List[dict] = []
        raw_pos_by_dir: Dict[str, Tuple[float, float]] = {}
        raw_sl_by_dir: Dict[str, float] = {}
        had_error = False

        try:
            positions = await self.exchange.fetch_positions(symbols=[self.cfg.ticker])
            for p in positions or []:
                info = p.get("info", {}) or {}
                contracts = abs(
                    self._safe_float(p.get("contracts"), self._safe_float(info.get("positions")))
                )
                if contracts <= 0:
                    continue
                pos_side_raw = str(info.get("positionSide", p.get("side", ""))).upper()
                entry_px = self._safe_float(info.get("averagePrice") or p.get("entryPrice"))
                dir_key = pos_side_raw.lower()
                if dir_key in (LONG, SHORT):
                    prev_c, prev_ep = raw_pos_by_dir.get(dir_key, (0.0, entry_px))
                    new_c = prev_c + contracts
                    avg_ep = ((prev_c * prev_ep) + (contracts * entry_px)) / new_c if new_c > 0 else entry_px
                    raw_pos_by_dir[dir_key] = (new_c, avg_ep)
                open_pos.append(
                    {
                        "Direction": pos_side_raw,
                        "Contracts": round(contracts, 2),
                        "Entry Price": f"$ {round(entry_px, prec):,}",
                        "Liquidation Price": f"$ {round(self._safe_float(info.get('liquidationPrice')), prec):,}",
                    }
                )
        except Exception as exc:
            had_error = True
            logger.error(f"Error fetching positions: {exc}")
            self.notifier.heartbeat_error(
                "blofin_positions",
                ["Error fetching positions from exchange:", str(exc)],
            )

        try:
            tpsl_orders = await self.exchange.fetch_open_orders(
                symbol=self.cfg.ticker, params={"tpsl": True}
            )
            for o in tpsl_orders or []:
                info = o.get("info", {}) or {}
                trigger_val = info.get("slTriggerPrice")
                pos_side_raw = str(info.get("positionSide", "")).upper()
                sl_size = self._safe_float(info.get("size"), self._safe_float(o.get("amount")))
                dir_key = pos_side_raw.lower()
                if dir_key in (LONG, SHORT) and trigger_val:
                    raw_sl_by_dir[dir_key] = raw_sl_by_dir.get(dir_key, 0.0) + sl_size
                open_sl.append(
                    {
                        "Direction": pos_side_raw,
                        "Contracts": round(sl_size, 2),
                        "Trigger Price": (
                            f"$ {round(self._safe_float(trigger_val), prec):,}"
                            if trigger_val
                            else "-"
                        ),
                    }
                )
        except Exception as exc:
            had_error = True
            logger.error(f"Error fetching TPSL orders: {exc}")
            self.notifier.heartbeat_error(
                "blofin_tpsl",
                ["Error fetching stop-loss orders from exchange:", str(exc)],
            )

        try:
            limit_orders = await self.exchange.fetch_open_orders(symbol=self.cfg.ticker)
            for o in limit_orders or []:
                info = o.get("info", {}) or {}
                open_limits.append(
                    {
                        "Side": str(info.get("side", o.get("side", ""))).upper(),
                        "Contracts": round(self._safe_float(o.get("amount")), 2),
                        "Limit Price": f"$ {round(self._safe_float(info.get('price') or o.get('price')), prec):,}",
                    }
                )
        except Exception as exc:
            had_error = True
            logger.error(f"Error fetching open limit orders: {exc}")
            self.notifier.heartbeat_error(
                "blofin_limits",
                ["Error fetching open limit orders from exchange:", str(exc)],
            )

        if had_error:
            return

        self.notifier.clear_error("blofin_positions", "BloFin positions API")
        self.notifier.clear_error("blofin_tpsl", "BloFin stop-loss orders API")
        self.notifier.clear_error("blofin_limits", "BloFin open orders API")

        self.positions = open_pos
        self.market_sl_orders = open_sl
        self.limit_orders = open_limits

        payload = {
            "Open Positions": open_pos if open_pos else "None",
            "Stop-Loss Orders": open_sl if open_sl else "None",
            "Open Limit Orders": open_limits if open_limits else "None",
        }
        snapshot = json.dumps(payload, sort_keys=True)
        if snapshot != self._last_pos_snapshot:
            self._last_pos_snapshot = snapshot
            logger.info(f"Position snapshot updated: {payload}")
            if not (open_pos or open_sl or open_limits):
                self.notifier.positions(["No open positions or orders."])
            else:
                self.notifier.positions([get_discord_table(payload)])

        await self._check_and_repair_unprotected_positions(raw_pos_by_dir, raw_sl_by_dir)

    # ------------------------------------------------------------------
    # Strategy Logic (100% Exact v1 Entry/Exit/Sizing Rules)
    # ------------------------------------------------------------------

    async def get_algorithm_input_file(
        self, strategy_type: str, input_date: date
    ) -> pd.DataFrame:
        """Load the daily CSV algorithm input file (falling back to latest matching file)."""
        target_path = Path(
            f"algorithm_input/algorithm_input-BTCUSDT-{input_date}-{strategy_type}-lvl2.csv"
        )
        try:
            return pd.read_csv(target_path)
        except Exception:
            input_dir = Path("algorithm_input")
            file_names = sorted(
                name
                for name in os.listdir(input_dir)
                if os.path.isfile(input_dir / name)
                and name.startswith("algorithm_input-BTCUSDT-")
                and strategy_type in name
                and name.endswith("lvl2.csv")
            )
            last_file_name = file_names[-1]
            return pd.read_csv(input_dir / last_file_name)

    async def reaction_to_liquidation_is_strong(
        self, liquidation: Liquidation, price: float
    ) -> bool:
        """Check if price broke cleanly past the liquidation candle extreme."""
        return (
            (liquidation.direction == LONG and price > liquidation.candle.high)
            or (liquidation.direction == SHORT and price < liquidation.candle.low)
        )

    async def run_loop(self, last_candle: Candle, eval_now: datetime) -> None:
        """Evaluate waiting setups and pending liquidations against the newly closed candle."""
        for position_to_open in list(self.positions_to_open):
            await self.handle_position_to_open(position_to_open, last_candle, eval_now)

        for liquidation in list(self.liquidation_set.liquidations):
            await self.handle_liquidation(liquidation, last_candle, eval_now)

    def _resolve_value_sweep_sl_pct(
        self,
        input_date: date,
        input_dir: Path = Path("algorithm_input"),
    ) -> Tuple[float, str]:
        """Resolve weekly WF 6m Value Sweep SL CSV with safe fallback to configured fixed SL."""
        fallback = round(self.cfg.value_sweep_sl_pct, 2)
        if self.cfg.value_sweep_sl_mode != "wf_6m":
            return fallback, "fixed"

        chosen: Optional[Path] = None
        exact = input_dir / f"algorithm_input-BTCUSDT-{input_date}-value_sweep-sl.csv"
        if exact.is_file():
            chosen = exact
        elif input_dir.is_dir():
            matches = sorted(
                p
                for p in input_dir.iterdir()
                if p.is_file()
                and p.name.startswith("algorithm_input-BTCUSDT-")
                and p.name.endswith("-value_sweep-sl.csv")
            )
            if matches:
                chosen = matches[-1]

        if chosen is None:
            if not getattr(self, "_warned_missing_vs_sl_csv", False):
                self._warned_missing_vs_sl_csv = True
                logger.warning(
                    f"[VALUE SWEEP] No *-value_sweep-sl.csv found in {input_dir}; "
                    f"falling back to SL={fallback}%."
                )
            return fallback, "fallback"

        try:
            df = pd.read_csv(chosen)
            if df.empty or "sl" not in df.columns:
                raise ValueError("empty CSV or missing 'sl' column")
            val = float(df.iloc[-1]["sl"])
            if not math.isfinite(val) or not (0.4 <= val <= 5.0):
                raise ValueError(f"SL={val!r} out of allowed bounds [0.4, 5.0]")
            return round(val, 2), f"wf_6m:{chosen.name}"
        except Exception as exc:
            logger.warning(
                f"[VALUE SWEEP] Failed reading {chosen} ({exc}); falling back to SL={fallback}%."
            )
            return fallback, "fallback"

    def _compute_value_sweep_tp_pct(self, va_width_pct: float) -> float:
        if self.cfg.value_sweep_tp_mode == "va_width":
            raw = self.cfg.value_sweep_tp_va_mult * va_width_pct
            return round(
                max(self.cfg.value_sweep_tp_min_pct, min(self.cfg.value_sweep_tp_max_pct, raw)),
                2,
            )
        return round(self.cfg.value_sweep_tp_fixed_pct, 2)

    def _has_open_or_active_direction(self, direction: str) -> bool:
        for p in self.positions:
            p_dir = str(p.get("Direction", "")).lower()
            if p_dir == direction:
                return True
        if direction in self._active_entry_directions.values():
            return True
        return False

    def _has_waiting_value_sweep_direction(self, direction: str) -> bool:
        for p in self.positions_to_open:
            if direction == LONG and p.long_above is not None and p.long_strategy == "value_sweep":
                return True
            if direction == SHORT and p.short_below is not None and p.short_strategy == "value_sweep":
                return True
        return False

    def _evaluate_value_sweep_setup(
        self, liquidation: Liquidation, confirm_candle: Candle
    ) -> Optional[Tuple[float, float, float, dict]]:
        """Evaluate strictly causal 7D FRVP Value Sweep setup on a confirmed liquidation."""
        if not self.cfg.enable_value_sweep:
            return None

        liq_dt = datetime.fromtimestamp(liquidation.candle.timestamp / 1000)
        if liq_dt.weekday() not in self.cfg.value_sweep_days:
            return None
        if liquidation.amount < self.cfg.value_sweep_min_liquidation_amount:
            return None

        direction = liquidation.direction
        if self.cfg.value_sweep_no_overlap and (
            self._has_open_or_active_direction(direction)
            or self._has_waiting_value_sweep_direction(direction)
        ):
            logger.info(
                f"[VALUE SWEEP] Skipping {liquidation._id} ({direction}) — overlap guard active."
            )
            return None

        va_bars = self.cfg.value_sweep_va_days * 288
        slope_bars = self.cfg.value_sweep_slope_days * 288
        if self.candles_df.empty or len(self.candles_df) < va_bars + slope_bars:
            return None

        liq_ts_utc = pd.Timestamp(liquidation.candle.timestamp, unit="ms", tz="UTC")
        end_pos = int(self.candles_df.index.searchsorted(liq_ts_utc, side="left"))
        snap = compute_weekly_frvp_snapshot(
            self.candles_df,
            end_pos=end_pos,
            ref_price=liquidation.candle.close,
            va_bars=va_bars,
            slope_bars=slope_bars,
            va_pct=self.cfg.value_sweep_va_pct,
        )
        if snap is None or snap.slope is None:
            return None

        conf_ts_utc = pd.Timestamp(confirm_candle.timestamp, unit="ms", tz="UTC")
        win = self.candles_df[
            (self.candles_df.index >= liq_ts_utc) & (self.candles_df.index <= conf_ts_utc)
        ]
        if not win.empty:
            sw_low = float(win["low"].min())
            sw_high = float(win["high"].max())
        else:
            sw_low = min(liquidation.candle.low, confirm_candle.low)
            sw_high = max(liquidation.candle.high, confirm_candle.high)

        if direction == LONG and not (sw_low < snap.val and snap.slope > 0.0):
            return None
        if direction == SHORT and not (sw_high > snap.vah and snap.slope < 0.0):
            return None

        tp_pct = self._compute_value_sweep_tp_pct(snap.width_pct)
        sl_pct, sl_source = self._resolve_value_sweep_sl_pct(liq_dt.date())
        meta = {
            "val": round(snap.val, 1),
            "vah": round(snap.vah, 1),
            "width_pct": round(snap.width_pct, 2),
            "slope_pct": round(snap.slope * 100.0, 3),
            "sl_source": sl_source,
        }
        logger.info(
            f"[VALUE SWEEP] Armed {direction.upper()} on {liquidation._id}: "
            f"VA=[{meta['val']:,.1f}, {meta['vah']:,.1f}] ({meta['width_pct']:.2f}%) "
            f"slope={meta['slope_pct']:+.3f}% -> TP={tp_pct}% SL={sl_pct}% ({sl_source})"
        )
        return tp_pct, sl_pct, round(self.cfg.value_sweep_weight, 2), meta

    async def handle_liquidation(
        self, liquidation: Liquidation, last_candle: Candle, eval_now: datetime
    ) -> None:
        """Check confirmation or expiry for one liquidation event."""
        eval_now_rounded = eval_now.replace(second=0, microsecond=0)
        liquidation_datetime = datetime.fromtimestamp(
            liquidation.candle.timestamp / 1000
        )

        # Remove liquidations older than 15 minutes (2 candles after liquidation candle)
        if liquidation_datetime < (eval_now_rounded - timedelta(minutes=15)):
            logger.info(f"Removing old liquidation: {liquidation._id}")
            if liquidation in self.liquidation_set.liquidations:
                self.liquidation_set.liquidations.remove(liquidation)
                self._save_state()
            return

        if not await self.reaction_to_liquidation_is_strong(
            liquidation, last_candle.close
        ):
            return

        candles_before_confirmation = (
            int(round((eval_now_rounded - liquidation_datetime).total_seconds() / 300, 0))
            - 1
        )
        if liquidation in self.liquidation_set.liquidations:
            self.liquidation_set.liquidations.remove(liquidation)

        # 1. Existing Reversed strategy (unchanged — only active on liquidation_days)
        reversed_trade = False
        reversed_tp: Optional[float] = None
        reversed_sl: Optional[float] = None
        reversed_weight: Optional[float] = None

        if liquidation.on_liquidation_days:
            reversed_algorithm_input = await self.get_algorithm_input_file(
                strategy_type="reversed", input_date=liquidation_datetime.date()
            )
            for row in reversed_algorithm_input.itertuples():
                if row.hour == liquidation_datetime.hour:
                    reversed_trade = bool(row.trade_lvl2)
                    if reversed_trade:
                        reversed_tp = (
                            row.tp
                            if not self.cfg.smooth_out_setups
                            else round(row.tp * (1.0 - self.cfg.smooth_amount), 2)
                        )
                        reversed_weight = round(min(row.performance_lvl2 / 5.0, 1.0), 2)
                        reversed_sl = (
                            row.sl
                            if not self.cfg.smooth_out_setups
                            else round(row.sl * (1.0 + self.cfg.smooth_amount), 2)
                        )

        # 2. New Value Sweep strategy (7D FRVP sweep + weekly slope — opposite OCO side)
        vs_setup = self._evaluate_value_sweep_setup(liquidation, last_candle)
        vs_trade = vs_setup is not None

        long_above = short_below = None
        long_tp = long_sl = long_weight = None
        short_tp = short_sl = short_weight = None
        long_strategy = short_strategy = "reversed"
        cancel_above = cancel_below = None
        prec = self.cfg.price_precision

        if liquidation.direction == LONG:
            below_price = round(last_candle.close * 0.996, prec)
            above_price = round(last_candle.close * 1.004, prec)
            if reversed_trade:
                short_below = below_price
                short_tp = reversed_tp
                short_sl = reversed_sl
                short_weight = reversed_weight
                short_strategy = "reversed"
            else:
                cancel_below = below_price
            if vs_trade:
                vs_tp, vs_sl, vs_weight, _ = vs_setup
                long_above = above_price
                long_tp = vs_tp
                long_sl = vs_sl
                long_weight = vs_weight
                long_strategy = "value_sweep"
            else:
                cancel_above = above_price

        elif liquidation.direction == SHORT:
            above_price = round(last_candle.close * 1.004, prec)
            below_price = round(last_candle.close * 0.996, prec)
            if reversed_trade:
                long_above = above_price
                long_tp = reversed_tp
                long_sl = reversed_sl
                long_weight = reversed_weight
                long_strategy = "reversed"
            else:
                cancel_above = above_price
            if vs_trade:
                vs_tp, vs_sl, vs_weight, _ = vs_setup
                short_below = below_price
                short_tp = vs_tp
                short_sl = vs_sl
                short_weight = vs_weight
                short_strategy = "value_sweep"
            else:
                cancel_below = below_price

        if cancel_above is not None and cancel_below is not None:
            logger.info(
                f"Both cancel_above and cancel_below set for {liquidation._id} — skipping setup."
            )
            self._save_state()
            return

        position_to_open = PositionToOpen(
            _id=liquidation._id,
            liquidation=liquidation,
            candles_before_confirmation=candles_before_confirmation,
            long_above=long_above,
            short_below=short_below,
            short_tp=short_tp,
            short_sl=short_sl,
            short_weight=short_weight,
            long_tp=long_tp,
            long_sl=long_sl,
            long_weight=long_weight,
            cancel_above=cancel_above,
            cancel_below=cancel_below,
            long_strategy=long_strategy,
            short_strategy=short_strategy,
            created_at_ts=int(eval_now_rounded.timestamp()),
        )
        self.positions_to_open.append(position_to_open)
        self._save_state()

        setup_info = position_to_open.to_discord_dict()
        logger.info(f"New waiting setup: {setup_info}")
        self.notifier.waiting([get_discord_table(setup_info)], mention=True)

    async def handle_position_to_open(
        self,
        position_to_open: PositionToOpen,
        last_candle: Candle,
        eval_now: datetime,
    ) -> None:
        """Evaluate one waiting setup against the newly closed candle."""
        eval_now_rounded = eval_now.replace(second=0, microsecond=0)

        # Expire waiting value_sweep legs after value_sweep_max_wait_hours
        if position_to_open.created_at_ts > 0 and self.cfg.value_sweep_max_wait_hours > 0:
            elapsed_sec = eval_now_rounded.timestamp() - position_to_open.created_at_ts
            if elapsed_sec > self.cfg.value_sweep_max_wait_hours * 3600:
                changed = False
                if position_to_open.long_above is not None and position_to_open.long_strategy == "value_sweep":
                    position_to_open.cancel_above = position_to_open.long_above
                    position_to_open.long_above = None
                    position_to_open.long_tp = position_to_open.long_sl = position_to_open.long_weight = None
                    changed = True
                if position_to_open.short_below is not None and position_to_open.short_strategy == "value_sweep":
                    position_to_open.cancel_below = position_to_open.short_below
                    position_to_open.short_below = None
                    position_to_open.short_tp = position_to_open.short_sl = position_to_open.short_weight = None
                    changed = True
                if changed:
                    if position_to_open.long_above is None and position_to_open.short_below is None:
                        if position_to_open in self.positions_to_open:
                            self.positions_to_open.remove(position_to_open)
                        logger.info(f"[VALUE SWEEP] Expired waiting setup {position_to_open._id}")
                        self._save_state()
                        return
                    logger.info(
                        f"[VALUE SWEEP] Expired value_sweep leg on {position_to_open._id}; keeping reversed leg."
                    )
                    self._save_state()

        long_above = bool(
            position_to_open.long_above is not None
            and last_candle.close > position_to_open.long_above
        )
        short_below = bool(
            position_to_open.short_below is not None
            and last_candle.close < position_to_open.short_below
        )
        cancel_above = bool(
            position_to_open.cancel_above is not None
            and last_candle.close > position_to_open.cancel_above
        )
        cancel_below = bool(
            position_to_open.cancel_below is not None
            and last_candle.close < position_to_open.cancel_below
        )

        if cancel_above or cancel_below:
            if position_to_open in self.positions_to_open:
                self.positions_to_open.remove(position_to_open)
                self._save_state()
            threshold = (
                position_to_open.cancel_above
                if cancel_above
                else position_to_open.cancel_below
            )
            relation = "above" if cancel_above else "below"
            info = {
                "Setup ID": position_to_open._id,
                "Status": "Canceled",
                "Close Price": f"{self._format_price(last_candle.close)} ({relation} {self._format_price(threshold)})",
                "Reason": "Price moved beyond cancel threshold",
            }
            logger.info(f"Setup canceled: {info}")
            self.notifier.waiting([get_discord_table(info)])
            return

        if not long_above and not short_below:
            logger.info(
                f"Setup {position_to_open._id} still waiting (close={self._format_price(last_candle.close)})"
            )
            return

        # Either enter or cancel
        if position_to_open in self.positions_to_open:
            self.positions_to_open.remove(position_to_open)
            self._save_state()

        first_candle_after_confirmation = datetime.fromtimestamp(
            position_to_open.liquidation.time
        ) + (position_to_open.candles_before_confirmation + 1) * timedelta(minutes=5)
        nr_of_candles_before_entry = int(
            round(
                (eval_now_rounded - first_candle_after_confirmation).total_seconds()
                / 300.0
            )
        )
        logger.info(
            f"Setup {position_to_open._id}: nr_of_candles_before_entry={nr_of_candles_before_entry}"
        )

        trigger_price = (
            position_to_open.long_above if long_above else position_to_open.short_below
        )
        relation = "above" if long_above else "below"
        direction = LONG if long_above else SHORT
        strategy_name = (
            position_to_open.long_strategy if long_above else position_to_open.short_strategy
        )

        if (
            strategy_name == "reversed"
            and nr_of_candles_before_entry in self.cfg.forbidden_nr_of_candles_before_entry
        ):
            info = {
                "Setup ID": position_to_open._id,
                "Status": "Canceled",
                "Close Price": f"{self._format_price(last_candle.close)} ({relation} {self._format_price(trigger_price)})",
                "Reason": f"Forbidden entry candle count ({nr_of_candles_before_entry})",
            }
            logger.info(f"Setup canceled: {info}")
            self.notifier.waiting([get_discord_table(info)])
            return

        if (
            strategy_name == "value_sweep"
            and self.cfg.value_sweep_no_overlap
            and self._has_open_or_active_direction(direction)
        ):
            logger.info(
                f"[VALUE SWEEP] Canceling triggered {position_to_open._id} ({direction}) — overlap active."
            )
            return

        weight = (
            position_to_open.long_weight if long_above else position_to_open.short_weight
        )
        stoploss_pct = (
            position_to_open.long_sl if long_above else position_to_open.short_sl
        )
        takeprofit_pct = (
            position_to_open.long_tp if long_above else position_to_open.short_tp
        )

        # Refresh dynamic 7D VA-width TP right before entry for zero-lookahead parity
        if (
            strategy_name == "value_sweep"
            and self.cfg.value_sweep_tp_mode == "va_width"
            and not self.candles_df.empty
        ):
            va_bars = self.cfg.value_sweep_va_days * 288
            fresh_snap = compute_weekly_frvp_snapshot(
                self.candles_df,
                end_pos=len(self.candles_df),
                ref_price=last_candle.close,
                va_bars=va_bars,
                slope_bars=0,
                va_pct=self.cfg.value_sweep_va_pct,
            )
            if fresh_snap is not None:
                takeprofit_pct = self._compute_value_sweep_tp_pct(fresh_snap.width_pct)

        raw_amount = self.position_size * float(weight) / float(stoploss_pct)
        amount = round(raw_amount, 1)
        amount = max(amount, self.min_contracts)

        entering_info = {
            "Setup ID": position_to_open._id,
            "Strategy": strategy_name.replace("_", " ").upper(),
            "Status": f"Entering {direction.upper()}",
            "Close Price": f"{self._format_price(last_candle.close)} ({relation} {self._format_price(trigger_price)})",
            "Target Size": f"{amount:g} contract(s)",
            "Take Profit": f"{float(takeprofit_pct):g}%",
            "Stop Loss": f"{float(stoploss_pct):g}%",
            "Order Mode": (
                "Dry Run"
                if self.cfg.dry_run
                else (
                    "Limit Chase (Post-Only)"
                    if self.cfg.entry_order_type == "limit_chase"
                    else "Market"
                )
            ),
        }
        logger.info(f"Triggering entry: {entering_info}")
        self.notifier.waiting([get_discord_table(entering_info)])

        # Spawn non-blocking background asyncio.Task so the main loop never stalls during limit chase
        self._spawn_entry_task(
            setup_id=position_to_open._id,
            direction=direction,
            amount=amount,
            stoploss_percentage=float(stoploss_pct),
            takeprofit_percentage=float(takeprofit_pct),
            strategy_name=strategy_name,
            signal_close_price=last_candle.close,
        )

    # ------------------------------------------------------------------
    # Non-Blocking Entry Engine (asyncio.Task Limit Chase / Market / Dry-Run)
    # ------------------------------------------------------------------

    def _spawn_entry_task(
        self,
        setup_id: str,
        direction: str,
        amount: float,
        stoploss_percentage: float,
        takeprofit_percentage: float,
        strategy_name: str = "reversed",
        signal_close_price: Optional[float] = None,
    ) -> asyncio.Task:
        task_name = f"entry-{setup_id}-{direction}"
        task = asyncio.create_task(
            self._execute_entry_task(
                setup_id=setup_id,
                direction=direction,
                amount=amount,
                stoploss_percentage=stoploss_percentage,
                takeprofit_percentage=takeprofit_percentage,
                strategy_name=strategy_name,
                signal_close_price=signal_close_price,
            ),
            name=task_name,
        )
        self._active_entry_tasks.add(task)
        self._active_entry_directions[task_name] = direction

        def _cleanup(t: asyncio.Task) -> None:
            self._active_entry_tasks.discard(t)
            self._active_entry_directions.pop(task_name, None)

        task.add_done_callback(_cleanup)
        return task

    async def _check_exchange_basis(
        self, setup_id: str, direction: str, signal_close_price: Optional[float]
    ) -> Tuple[bool, Optional[float]]:
        """Check BloFin mid vs signal exchange (Binance) close; abort if basis exceeds cap."""
        if signal_close_price is None or signal_close_price <= 0:
            return True, None
        quote = await self.get_bid_ask()
        if quote is None:
            return True, None
        bid, ask, _ = quote
        blofin_mid = 0.5 * (bid + ask)
        basis_bps = (blofin_mid - signal_close_price) / signal_close_price * 10_000.0
        logger.info(
            f"[{setup_id}] Exchange basis (BloFin mid vs signal close): {basis_bps:+.1f} bps "
            f"(BloFin={blofin_mid:,.1f}, signal={signal_close_price:,.1f})"
        )
        if (
            not self.cfg.dry_run
            and self.cfg.max_exchange_basis_pct > 0
            and abs(basis_bps) / 100.0 > self.cfg.max_exchange_basis_pct
        ):
            msg = {
                "Setup ID": setup_id,
                "Status": "Aborted (Basis Guard)",
                "Direction": direction.upper(),
                "Basis": f"{basis_bps:+.1f} bps (limit ±{self.cfg.max_exchange_basis_pct * 100:.0f} bps)",
            }
            logger.warning(f"Entry aborted by basis guard: {msg}")
            self.notifier.waiting([get_discord_table(msg)], mention=True)
            return False, round(basis_bps, 1)
        return True, round(basis_bps, 1)

    async def _execute_entry_task(
        self,
        setup_id: str,
        direction: str,
        amount: float,
        stoploss_percentage: float,
        takeprofit_percentage: float,
        strategy_name: str = "reversed",
        signal_close_price: Optional[float] = None,
    ) -> Optional[EntryExecutionResult]:
        try:
            ok, basis_bps = await self._check_exchange_basis(
                setup_id, direction, signal_close_price
            )
            if not ok:
                return None

            if self.cfg.dry_run:
                return await self._dry_run_entry(
                    setup_id=setup_id,
                    direction=direction,
                    amount=amount,
                    stoploss_percentage=stoploss_percentage,
                    takeprofit_percentage=takeprofit_percentage,
                    strategy_name=strategy_name,
                    basis_bps=basis_bps,
                )
            elif self.cfg.entry_order_type == "limit_chase":
                return await self._limit_chase_entry(
                    setup_id=setup_id,
                    direction=direction,
                    amount=amount,
                    stoploss_percentage=stoploss_percentage,
                    takeprofit_percentage=takeprofit_percentage,
                    strategy_name=strategy_name,
                    basis_bps=basis_bps,
                )
            else:
                return await self._market_entry(
                    setup_id=setup_id,
                    direction=direction,
                    amount=amount,
                    stoploss_percentage=stoploss_percentage,
                    takeprofit_percentage=takeprofit_percentage,
                    strategy_name=strategy_name,
                    basis_bps=basis_bps,
                )
        except asyncio.CancelledError:
            logger.warning(f"Entry task for {setup_id} ({direction}) was canceled.")
            raise
        except Exception as exc:
            logger.exception(f"Unexpected error in entry task for {setup_id}: {exc}")
            self.notifier.heartbeat(
                [f"URGENT: Unexpected error executing {setup_id} ({direction}):", str(exc)],
                mention=True,
            )
            return None

    async def _fetch_order_state(
        self, order_id: str
    ) -> Tuple[str, float, float]:
        """Reconcile order state using fetch_open_orders + fetch_closed_orders.

        Note: BloFin does NOT support ccxt.fetch_order().
        Returns (status, filled_amount, avg_price).
        """
        if not order_id:
            return ("unknown", 0.0, 0.0)

        try:
            open_orders = await self.exchange.fetch_open_orders(symbol=self.cfg.ticker)
            for order in open_orders or []:
                if str(order.get("id")) == str(order_id):
                    info = order.get("info", {}) or {}
                    filled = self._safe_float(order.get("filled"), self._safe_float(info.get("filledSize")))
                    avg = self._safe_float(
                        order.get("average"),
                        self._safe_float(info.get("averagePrice"), self._safe_float(order.get("price"))),
                    )
                    return ("open", filled, avg)
        except Exception as exc:
            logger.warning(f"Error checking open orders for {order_id}: {exc}")

        try:
            closed_orders = await self.exchange.fetch_closed_orders(
                symbol=self.cfg.ticker, limit=30
            )
            for order in closed_orders or []:
                if str(order.get("id")) == str(order_id):
                    info = order.get("info", {}) or {}
                    status = str(order.get("status") or info.get("state") or "closed")
                    filled = self._safe_float(order.get("filled"), self._safe_float(info.get("filledSize")))
                    avg = self._safe_float(
                        order.get("average"),
                        self._safe_float(info.get("averagePrice"), self._safe_float(order.get("price"))),
                    )
                    return (status, filled, avg)
        except Exception as exc:
            logger.warning(f"Error checking closed orders for {order_id}: {exc}")

        return ("unknown", 0.0, 0.0)

    def _has_active_entry_in_direction(self, direction: str) -> bool:
        return (
            self._chasing_directions.get(direction, 0) > 0
            or direction in self._active_entry_directions.values()
        )

    async def _get_direction_position_contracts(self, direction: str) -> Optional[float]:
        """Return total live open contracts for `direction`, or None if unavailable."""
        if not hasattr(self.exchange, "fetch_positions"):
            return None
        try:
            positions = await self.exchange.fetch_positions(symbols=[self.cfg.ticker])
            total = 0.0
            for p in positions or []:
                info = p.get("info", {}) or {}
                pos_side = str(info.get("positionSide", p.get("side", ""))).lower()
                if pos_side and pos_side != direction:
                    continue
                contracts = abs(
                    self._safe_float(p.get("contracts"), self._safe_float(info.get("positions")))
                )
                if contracts > 0:
                    total += contracts
            return round(total, 6)
        except Exception as exc:
            logger.warning(f"Error fetching live position size ({direction}): {exc}")
            return None

    async def _get_direction_tpsl_snapshot(self, direction: str) -> Dict[str, float]:
        """Return {order_id: size} for currently open TPSL SL orders matching direction."""
        snapshot: Dict[str, float] = {}
        try:
            tpsl_orders = await self.exchange.fetch_open_orders(
                symbol=self.cfg.ticker, params={"tpsl": True}
            )
            for order in tpsl_orders or []:
                info = order.get("info", {}) or {}
                pos_side = str(info.get("positionSide", "")).lower()
                if pos_side and pos_side != direction:
                    continue
                # Exclude TP-only TPSL orders (keep mocks that omit trigger prices)
                if info.get("tpTriggerPrice") and not info.get("slTriggerPrice"):
                    continue
                oid = str(order.get("id") or info.get("tpslId") or "")
                if not oid:
                    continue
                size = self._safe_float(info.get("size"), self._safe_float(order.get("amount")))
                snapshot[oid] = size
        except Exception as exc:
            logger.warning(f"Error fetching TPSL snapshot ({direction}): {exc}")
        return snapshot

    async def _place_native_tpsl_sl(
        self,
        setup_id: str,
        direction: str,
        amount: float,
        sl_price: float,
        reason: str = "backup",
    ) -> bool:
        """Place a native BloFin TPSL market stop-loss order (visible in Positions & Discord)."""
        sl_amount = self._round_contracts(amount)
        if sl_amount < self.min_contracts - EPS:
            return True

        close_side = "sell" if direction == LONG else "buy"
        last_err: Optional[Exception] = None
        for attempt in range(1, ORDER_RETRY_ATTEMPTS + 1):
            try:
                await self.exchange.create_order(
                    symbol=self.cfg.ticker,
                    type="market",
                    side=close_side,
                    amount=sl_amount,
                    params={
                        "tpsl": True,
                        "hedged": True,
                        "marginMode": "isolated",
                        "positionSide": direction,
                        "reduceOnly": True,
                        "stopLossPrice": sl_price,
                    },
                )
                logger.info(
                    f"[{setup_id}] Native TPSL SL ({reason}) placed for {sl_amount:g} "
                    f"contract(s) ({direction.upper()}) @ {self._format_price(sl_price)}"
                )
                return True
            except Exception as exc:
                last_err = exc
                logger.error(
                    f"[{setup_id}] Native TPSL SL ({reason}) attempt "
                    f"{attempt}/{ORDER_RETRY_ATTEMPTS} failed: {exc}"
                )
                if attempt < ORDER_RETRY_ATTEMPTS:
                    await asyncio.sleep(ORDER_RETRY_DELAY_SEC)

        self.notifier.heartbeat(
            [
                f"URGENT: Failed placing {reason} Stop Loss for {setup_id} ({direction.upper()}) "
                f"size={sl_amount:g} @ {self._format_price(sl_price)}:",
                str(last_err),
            ],
            mention=True,
        )
        return False

    async def _check_and_repair_unprotected_positions(
        self,
        raw_pos_by_dir: Dict[str, Tuple[float, float]],
        raw_sl_by_dir: Dict[str, float],
    ) -> None:
        """60s SL watchdog: detect any uncovered open contracts and place emergency native TPSL SL."""
        if self.cfg.dry_run or not self.cfg.enable_sl_watchdog:
            return

        for direction, (pos_contracts, entry_px) in raw_pos_by_dir.items():
            if pos_contracts < self.min_contracts - EPS:
                continue
            if self._has_active_entry_in_direction(direction):
                continue

            initial_covered = raw_sl_by_dir.get(direction, 0.0)
            initial_gap = self._round_contracts(pos_contracts - initial_covered)
            if initial_gap < self.min_contracts - EPS:
                continue

            async with self._sl_locks[direction]:
                if self._has_active_entry_in_direction(direction):
                    continue

                live_pos = await self._get_direction_position_contracts(direction)
                if live_pos is None:
                    continue
                live_tpsl = await self._get_direction_tpsl_snapshot(direction)
                live_covered = sum(live_tpsl.values())
                live_uncovered = self._round_contracts(live_pos - live_covered)
                if live_uncovered < self.min_contracts - EPS:
                    continue

                quote = await self.get_bid_ask()
                cur_px = (
                    (quote[0] if direction == LONG else quote[1])
                    if quote is not None
                    else entry_px
                )
                if cur_px <= 0:
                    cur_px = entry_px

                candidate = self._last_known_sl.get(direction)
                use_candidate = False
                if candidate is not None and candidate > 0 and cur_px > 0:
                    if direction == LONG and (cur_px * 0.85 <= candidate < cur_px * 0.999):
                        use_candidate = True
                    elif direction == SHORT and (cur_px * 1.001 < candidate <= cur_px * 1.15):
                        use_candidate = True

                if use_candidate and candidate is not None:
                    emergency_sl = round(candidate, self.cfg.price_precision)
                else:
                    pct = self.cfg.sl_watchdog_fallback_pct
                    base_px = entry_px if entry_px > 0 else cur_px
                    if direction == LONG:
                        fb = base_px * (1.0 - pct / 100.0)
                        emergency_sl = round(min(fb, cur_px * 0.997), self.cfg.price_precision)
                    else:
                        fb = base_px * (1.0 + pct / 100.0)
                        emergency_sl = round(max(fb, cur_px * 1.003), self.cfg.price_precision)

                logger.warning(
                    f"[WATCHDOG] Unprotected {direction.upper()} position detected: "
                    f"pos={live_pos:g}, covered={live_covered:g}, uncovered={live_uncovered:g} "
                    f"— placing emergency native TPSL SL @ {self._format_price(emergency_sl)}"
                )
                repaired = await self._place_native_tpsl_sl(
                    setup_id=f"watchdog-{direction}",
                    direction=direction,
                    amount=live_uncovered,
                    sl_price=emergency_sl,
                    reason="watchdog",
                )
                status = (
                    f"Placed emergency SL for {live_uncovered:g} @ {self._format_price(emergency_sl)}"
                    if repaired
                    else f"FAILED placing emergency SL for {live_uncovered:g} @ {self._format_price(emergency_sl)}"
                )
                self.notifier.heartbeat(
                    [
                        f"URGENT SL Watchdog ({direction.upper()}): "
                        f"pos={live_pos:g}, covered={live_covered:g}, uncovered={live_uncovered:g}. {status}."
                    ],
                    mention=True,
                )

    async def _cancel_and_reconcile(
        self, order_id: str, fallback_price: float
    ) -> Tuple[float, float]:
        """Cancel a resting order and return exact (filled_amount, avg_price)."""
        try:
            await self.exchange.cancel_order(order_id, symbol=self.cfg.ticker)
        except Exception as exc:
            logger.info(
                f"Cancel order {order_id} returned notice (may already be filled): {exc}"
            )

        await asyncio.sleep(POST_CANCEL_SETTLE_SEC)
        status, filled, avg = await self._fetch_order_state(order_id)
        if status == "unknown":
            await asyncio.sleep(POST_CANCEL_SETTLE_SEC)
            status, filled, avg = await self._fetch_order_state(order_id)

        if filled > 0 and avg <= 0:
            avg = fallback_price
        return filled, avg

    async def _ensure_sl_coverage(
        self,
        setup_id: str,
        direction: str,
        total_filled: float,
        final_sl: float,
        tpsl_before: Dict[str, float],
        explicit_sl_placed: float = 0.0,
    ) -> bool:
        """Reconcile SL coverage under a per-direction lock using live exchange truth."""
        async with self._sl_locks[direction]:
            if self._chasing_directions.get(direction, 0) > 0:
                logger.info(
                    f"[{setup_id}] Another {direction.upper()} chase is still active; "
                    f"deferring final exchange-truth SL reconciliation."
                )
                return True

            if SL_SETTLE_DELAY_SEC > 0:
                await asyncio.sleep(SL_SETTLE_DELAY_SEC)

            tpsl_after = await self._get_direction_tpsl_snapshot(direction)
            open_pos = await self._get_direction_position_contracts(direction)

            if open_pos is not None and open_pos >= self.min_contracts - EPS:
                total_covered = sum(tpsl_after.values())
                uncovered = self._round_contracts(open_pos - total_covered)
                detail = f"pos={open_pos}, covered={total_covered}"
            else:
                delta_covered = sum(
                    size for oid, size in tpsl_after.items() if oid not in tpsl_before
                )
                effective_covered = max(delta_covered, explicit_sl_placed)
                uncovered = self._round_contracts(total_filled - effective_covered)
                detail = f"filled={total_filled}, covered={effective_covered}"

            if uncovered < self.min_contracts - EPS:
                return True

            logger.warning(
                f"[{setup_id}] SL coverage gap detected: {detail}, "
                f"placing backup native TPSL SL for {uncovered} contract(s) @ {self._format_price(final_sl)}"
            )
            return await self._place_native_tpsl_sl(
                setup_id=setup_id,
                direction=direction,
                amount=uncovered,
                sl_price=final_sl,
                reason="backup",
            )

    async def _place_tp_with_retries(
        self,
        setup_id: str,
        direction: str,
        amount: float,
        takeprofit_price: float,
    ) -> bool:
        """Place a reduce-only limit TP order with up to ORDER_RETRY_ATTEMPTS retries."""
        tp_amount = self._round_contracts(amount)
        if tp_amount < self.min_contracts - EPS:
            return False
        close_side = "buy" if direction == SHORT else "sell"
        last_err: Optional[Exception] = None
        for attempt in range(1, ORDER_RETRY_ATTEMPTS + 1):
            try:
                await self.exchange.create_order(
                    symbol=self.cfg.ticker,
                    type="limit",
                    side=close_side,
                    amount=tp_amount,
                    price=takeprofit_price,
                    params={
                        "marginMode": "isolated",
                        "positionSide": direction,
                        "reduceOnly": True,
                    },
                )
                logger.info(
                    f"[{setup_id}] Placed reduce-only TP limit: {tp_amount:g} contract(s) "
                    f"@ {self._format_price(takeprofit_price)}"
                )
                return True
            except Exception as exc:
                last_err = exc
                logger.error(
                    f"[{setup_id}] TP placement attempt {attempt}/{ORDER_RETRY_ATTEMPTS} failed: {exc}"
                )
                if attempt < ORDER_RETRY_ATTEMPTS:
                    await asyncio.sleep(ORDER_RETRY_DELAY_SEC)

        self.notifier.heartbeat(
            [
                f"URGENT: Failed placing Take Profit for {setup_id} ({direction.upper()}) "
                f"size={tp_amount:g} @ {self._format_price(takeprofit_price)}:",
                str(last_err),
            ],
            mention=True,
        )
        return False

    def _publish_trade_result(self, result: EntryExecutionResult) -> None:
        info = result.to_discord_dict(self.cfg.price_precision)
        logger.info(f"Trade filled: {info}")
        self.notifier.trade([get_discord_table(info)], mention=True)

    async def _limit_chase_entry(
        self,
        setup_id: str,
        direction: str,
        amount: float,
        stoploss_percentage: float,
        takeprofit_percentage: float,
        strategy_name: str = "reversed",
        basis_bps: Optional[float] = None,
    ) -> EntryExecutionResult:
        """Chase a post-only maker limit entry with cancel/reconcile/re-quote and market fallback."""
        loop = asyncio.get_running_loop()
        start_mono = loop.time()
        deadline = start_mono + self.cfg.limit_chase_timeout_sec
        entry_side = "buy" if direction == LONG else "sell"

        tpsl_before = await self._get_direction_tpsl_snapshot(direction)
        initial_quote = await self.get_bid_ask()
        if initial_quote is None:
            self.notifier.heartbeat(
                [f"Error starting limit chase for {setup_id}: ticker unavailable."]
            )
            return EntryExecutionResult(
                setup_id=setup_id,
                direction=direction,
                filled_amount=0.0,
                avg_price=0.0,
                stoploss_price=0.0,
                takeprofit_price=0.0,
                maker_amount=0.0,
                taker_amount=0.0,
                duration_sec=loop.time() - start_mono,
                execution_label="Failed (No Ticker)",
                success=False,
            )

        trigger_price = initial_quote[0] if direction == LONG else initial_quote[1]
        maker_filled = 0.0
        taker_filled = 0.0
        explicit_sl_placed = 0.0
        weighted_price_sum = 0.0
        remaining = round(amount, 6)

        active_order_id: Optional[str] = None
        active_order_price: Optional[float] = None
        slippage_exceeded = False

        logger.info(
            f"[{setup_id}] Starting {direction.upper()} limit chase for {amount:g} contract(s) "
            f"(trigger={self._format_price(trigger_price)}, timeout={self.cfg.limit_chase_timeout_sec:g}s, "
            f"interval={self.cfg.limit_chase_interval_sec:g}s, max_slip={self.cfg.limit_chase_max_slippage_pct:g}%)"
        )

        self._chasing_directions[direction] = self._chasing_directions.get(direction, 0) + 1
        try:
            while remaining >= self.min_contracts - EPS and loop.time() < deadline:
                quote_tuple = await self.get_bid_ask()
                if quote_tuple is None:
                    sleep_for = min(1.0, max(0.0, deadline - loop.time()))
                    if sleep_for > 0:
                        await asyncio.sleep(sleep_for)
                    continue

                quote = round(
                    quote_tuple[0] if direction == LONG else quote_tuple[1],
                    self.cfg.price_precision,
                )
                slippage_pct = abs(quote - trigger_price) / trigger_price * 100.0
                if slippage_pct > self.cfg.limit_chase_max_slippage_pct:
                    logger.warning(
                        f"[{setup_id}] Chase slippage cap hit ({slippage_pct:.3f}% > "
                        f"{self.cfg.limit_chase_max_slippage_pct:g}%) at {self._format_price(quote)}"
                    )
                    slippage_exceeded = True
                    break

                if active_order_id is None:
                    leg_amount = self._round_contracts(remaining)
                    if leg_amount < self.min_contracts - EPS:
                        break
                    leg_sl, _ = self.get_sl_and_tp_price(
                        direction, quote, stoploss_percentage, takeprofit_percentage
                    )
                    try:
                        # CRITICAL for CCXT BloFin: use type="limit" + params["orderType"]="post_only"
                        # (do NOT pass postOnly=True in params, which sets a bogus request["type"] field).
                        order = await self.exchange.create_order(
                            symbol=self.cfg.ticker,
                            type="limit",
                            side=entry_side,
                            amount=leg_amount,
                            price=quote,
                            params={
                                "marginMode": "isolated",
                                "positionSide": direction,
                                "orderType": "post_only",
                                "stopLoss": {
                                    "reduceOnly": True,
                                    "triggerPrice": leg_sl,
                                },
                            },
                        )
                        active_order_id = str(order.get("id", ""))
                        active_order_price = quote
                        logger.info(
                            f"[{setup_id}] Placed post-only {direction.upper()} {active_order_id}: "
                            f"{leg_amount:g} contract(s) @ {self._format_price(quote)} (SL={self._format_price(leg_sl)})"
                        )
                    except Exception as exc:
                        if _is_post_only_rejection(exc):
                            logger.info(
                                f"[{setup_id}] Post-only rejected @ {self._format_price(quote)} "
                                f"(book crossed) — retrying next tick."
                            )
                        else:
                            logger.error(
                                f"[{setup_id}] Post-only placement error: {exc}"
                            )
                        sleep_for = min(1.0, max(0.0, deadline - loop.time()))
                        if sleep_for > 0:
                            await asyncio.sleep(sleep_for)
                        continue

                sleep_for = min(
                    self.cfg.limit_chase_interval_sec, max(0.0, deadline - loop.time())
                )
                if sleep_for > 0:
                    await asyncio.sleep(sleep_for)

                status, filled, avg = await self._fetch_order_state(active_order_id)
                if status != "open":
                    if filled > 0:
                        fill_price = avg if avg > 0 else float(active_order_price or quote)
                        maker_filled = round(maker_filled + filled, 6)
                        weighted_price_sum += filled * fill_price
                        remaining = round(amount - (maker_filled + taker_filled), 6)
                        logger.info(
                            f"[{setup_id}] Post-only order {active_order_id} {status}: "
                            f"filled {filled:g} @ {self._format_price(fill_price)} (remaining={remaining:g})"
                        )
                    else:
                        logger.info(
                            f"[{setup_id}] Post-only order {active_order_id} ended with status={status}, filled=0"
                        )
                    active_order_id = None
                    active_order_price = None
                    if remaining < self.min_contracts - EPS:
                        break
                    continue

                # Still open: check if the best quote moved away from our resting price
                fresh = await self.get_bid_ask()
                if fresh is None:
                    continue
                new_quote = round(
                    fresh[0] if direction == LONG else fresh[1],
                    self.cfg.price_precision,
                )
                price_moved_away = active_order_price is not None and (
                    (direction == LONG and new_quote > active_order_price)
                    or (direction == SHORT and new_quote < active_order_price)
                )
                if price_moved_away:
                    logger.info(
                        f"[{setup_id}] Best {'bid' if direction == LONG else 'ask'} moved "
                        f"{self._format_price(active_order_price)} -> {self._format_price(new_quote)}; canceling to re-quote."
                    )
                    filled_on_cancel, avg_on_cancel = await self._cancel_and_reconcile(
                        active_order_id, float(active_order_price or new_quote)
                    )
                    if filled_on_cancel > 0:
                        maker_filled = round(maker_filled + filled_on_cancel, 6)
                        weighted_price_sum += filled_on_cancel * avg_on_cancel
                        remaining = round(amount - (maker_filled + taker_filled), 6)
                        if filled_on_cancel >= self.min_contracts - EPS:
                            partial_sl, _ = self.get_sl_and_tp_price(
                                direction, avg_on_cancel, stoploss_percentage, takeprofit_percentage
                            )
                            if await self._place_native_tpsl_sl(
                                setup_id=setup_id,
                                direction=direction,
                                amount=filled_on_cancel,
                                sl_price=partial_sl,
                                reason="partial-fill",
                            ):
                                explicit_sl_placed = round(explicit_sl_placed + filled_on_cancel, 6)
                    active_order_id = None
                    active_order_price = None

            # Post-loop cleanup: cancel any still-resting post-only order and reconcile exact fill
            if active_order_id is not None:
                filled_on_cancel, avg_on_cancel = await self._cancel_and_reconcile(
                    active_order_id, float(active_order_price or trigger_price)
                )
                if filled_on_cancel > 0:
                    maker_filled = round(maker_filled + filled_on_cancel, 6)
                    weighted_price_sum += filled_on_cancel * avg_on_cancel
                    remaining = round(amount - (maker_filled + taker_filled), 6)
                    if filled_on_cancel >= self.min_contracts - EPS:
                        partial_sl, _ = self.get_sl_and_tp_price(
                            direction, avg_on_cancel, stoploss_percentage, takeprofit_percentage
                        )
                        if await self._place_native_tpsl_sl(
                            setup_id=setup_id,
                            direction=direction,
                            amount=filled_on_cancel,
                            sl_price=partial_sl,
                            reason="partial-fill",
                        ):
                            explicit_sl_placed = round(explicit_sl_placed + filled_on_cancel, 6)
                active_order_id = None
                active_order_price = None

            # Market fallback for ONLY the remaining unfilled contracts
            if remaining >= self.min_contracts - EPS and self.cfg.limit_chase_market_fallback:
                mkt_amt = self._round_contracts(remaining)
                fresh = await self.get_bid_ask()
                est_price = (
                    (fresh[1] if direction == LONG else fresh[0])
                    if fresh is not None
                    else trigger_price
                )
                mkt_sl, _ = self.get_sl_and_tp_price(
                    direction, est_price, stoploss_percentage, takeprofit_percentage
                )
                reason = "slippage cap" if slippage_exceeded else "timeout"
                logger.info(
                    f"[{setup_id}] Limit chase {reason} — market fallback for remaining "
                    f"{mkt_amt:g} contract(s) (est={self._format_price(est_price)})"
                )
                try:
                    mkt_order = await self.exchange.create_order(
                        symbol=self.cfg.ticker,
                        type="market",
                        side=entry_side,
                        amount=mkt_amt,
                        params={
                            "marginMode": "isolated",
                            "positionSide": direction,
                            "stopLoss": {"reduceOnly": True, "triggerPrice": mkt_sl},
                        },
                    )
                    mkt_id = str(mkt_order.get("id", ""))
                    await asyncio.sleep(1.5)
                    mkt_filled = self._safe_float(mkt_order.get("filled"), 0.0)
                    mkt_avg = self._safe_float(mkt_order.get("average"), 0.0)
                    if mkt_id and (mkt_filled <= 0 or mkt_avg <= 0):
                        _, polled_filled, polled_avg = await self._fetch_order_state(mkt_id)
                        if polled_filled > 0:
                            mkt_filled = polled_filled
                        if polled_avg > 0:
                            mkt_avg = polled_avg
                    if mkt_filled <= 0:
                        mkt_filled = mkt_amt
                    if mkt_avg <= 0:
                        mkt_avg = est_price
                    taker_filled = round(taker_filled + mkt_filled, 6)
                    weighted_price_sum += mkt_filled * mkt_avg
                    remaining = round(amount - (maker_filled + taker_filled), 6)
                except Exception as exc:
                    logger.error(f"[{setup_id}] Market fallback order failed: {exc}")
                    self.notifier.heartbeat(
                        [f"URGENT: Market fallback failed for {setup_id} ({direction.upper()}):", str(exc)],
                        mention=True,
                    )
        finally:
            self._chasing_directions[direction] = max(
                0, self._chasing_directions.get(direction, 0) - 1
            )

        duration_sec = loop.time() - start_mono
        total_filled = round(maker_filled + taker_filled, 6)

        if total_filled < self.min_contracts - EPS:
            reason = (
                f"Slippage cap ({self.cfg.limit_chase_max_slippage_pct:g}%) exceeded"
                if slippage_exceeded
                else f"Timeout ({self.cfg.limit_chase_timeout_sec:g}s) with fallback disabled"
            )
            info = {
                "Setup ID": setup_id,
                "Direction": direction.upper(),
                "Status": "Unfilled / Expired",
                "Reason": reason,
                "Duration": f"{duration_sec:.1f}s",
            }
            logger.info(f"[{setup_id}] Entry unfilled: {info}")
            self.notifier.waiting([get_discord_table(info)])
            return EntryExecutionResult(
                setup_id=setup_id,
                direction=direction,
                filled_amount=0.0,
                avg_price=0.0,
                stoploss_price=0.0,
                takeprofit_price=0.0,
                maker_amount=0.0,
                taker_amount=0.0,
                duration_sec=duration_sec,
                execution_label="Unfilled",
                success=False,
            )

        actual_avg_price = round(
            weighted_price_sum / total_filled, self.cfg.price_precision
        )
        final_sl, final_tp = self.get_sl_and_tp_price(
            direction, actual_avg_price, stoploss_percentage, takeprofit_percentage
        )
        self._last_known_sl[direction] = final_sl

        # Ensure SL covers the exact total filled quantity, then place TP from actual avg fill price
        await self._ensure_sl_coverage(
            setup_id=setup_id,
            direction=direction,
            total_filled=total_filled,
            final_sl=final_sl,
            tpsl_before=tpsl_before,
            explicit_sl_placed=explicit_sl_placed,
        )
        await self._place_tp_with_retries(
            setup_id=setup_id,
            direction=direction,
            amount=total_filled,
            takeprofit_price=final_tp,
        )

        if taker_filled <= EPS:
            execution_label = "Maker Limit"
        elif maker_filled <= EPS:
            execution_label = "Market Fallback"
        else:
            maker_pct = round(maker_filled / total_filled * 100)
            execution_label = f"Partial Maker ({maker_pct}%) + Market"

        result = EntryExecutionResult(
            setup_id=setup_id,
            direction=direction,
            filled_amount=round(total_filled, 1),
            avg_price=actual_avg_price,
            stoploss_price=final_sl,
            takeprofit_price=final_tp,
            maker_amount=round(maker_filled, 1),
            taker_amount=round(taker_filled, 1),
            duration_sec=duration_sec,
            execution_label=execution_label,
            success=True,
            strategy_name=strategy_name,
            basis_bps=basis_bps,
        )
        self._publish_trade_result(result)
        return result

    async def _market_entry(
        self,
        setup_id: str,
        direction: str,
        amount: float,
        stoploss_percentage: float,
        takeprofit_percentage: float,
        strategy_name: str = "reversed",
        basis_bps: Optional[float] = None,
    ) -> EntryExecutionResult:
        """Immediate market entry with SL verification and retried TP from actual avg fill price."""
        loop = asyncio.get_running_loop()
        start_mono = loop.time()
        entry_side = "buy" if direction == LONG else "sell"

        quote = await self.get_bid_ask()
        if quote is None:
            self.notifier.heartbeat(
                [f"Error placing market order for {setup_id}: ticker unavailable."]
            )
            return EntryExecutionResult(
                setup_id=setup_id,
                direction=direction,
                filled_amount=0.0,
                avg_price=0.0,
                stoploss_price=0.0,
                takeprofit_price=0.0,
                maker_amount=0.0,
                taker_amount=0.0,
                duration_sec=loop.time() - start_mono,
                execution_label="Failed (No Ticker)",
                success=False,
            )

        est_price = quote[1] if direction == LONG else quote[0]
        est_sl, _ = self.get_sl_and_tp_price(
            direction, est_price, stoploss_percentage, takeprofit_percentage
        )

        try:
            order = await self.exchange.create_order(
                symbol=self.cfg.ticker,
                type="market",
                side=entry_side,
                amount=amount,
                params={
                    "marginMode": "isolated",
                    "positionSide": direction,
                    "stopLoss": {"reduceOnly": True, "triggerPrice": est_sl},
                },
            )
            order_id = str(order.get("id", ""))
            await asyncio.sleep(2.0)

            filled = self._safe_float(order.get("filled"), 0.0)
            avg_price = self._safe_float(order.get("average"), 0.0)
            if order_id and (filled <= 0 or avg_price <= 0):
                _, polled_filled, polled_avg = await self._fetch_order_state(order_id)
                if polled_filled > 0:
                    filled = polled_filled
                if polled_avg > 0:
                    avg_price = polled_avg
            if filled <= 0:
                filled = amount
            if avg_price <= 0:
                avg_price = est_price

            actual_avg = round(avg_price, self.cfg.price_precision)
            final_sl, final_tp = self.get_sl_and_tp_price(
                direction, actual_avg, stoploss_percentage, takeprofit_percentage
            )
            self._last_known_sl[direction] = final_sl
            await self._place_tp_with_retries(
                setup_id=setup_id,
                direction=direction,
                amount=filled,
                takeprofit_price=final_tp,
            )

            result = EntryExecutionResult(
                setup_id=setup_id,
                direction=direction,
                filled_amount=round(filled, 1),
                avg_price=actual_avg,
                stoploss_price=final_sl,
                takeprofit_price=final_tp,
                maker_amount=0.0,
                taker_amount=round(filled, 1),
                duration_sec=loop.time() - start_mono,
                execution_label="Market",
                success=True,
                strategy_name=strategy_name,
                basis_bps=basis_bps,
            )
            self._publish_trade_result(result)
            return result
        except Exception as exc:
            logger.error(f"[{setup_id}] Market order placement failed: {exc}")
            self.notifier.heartbeat(
                [f"Error placing market order for {setup_id} ({direction.upper()}):", str(exc)],
                mention=True,
            )
            return EntryExecutionResult(
                setup_id=setup_id,
                direction=direction,
                filled_amount=0.0,
                avg_price=0.0,
                stoploss_price=0.0,
                takeprofit_price=0.0,
                maker_amount=0.0,
                taker_amount=0.0,
                duration_sec=loop.time() - start_mono,
                execution_label="Failed",
                success=False,
            )

    async def _dry_run_entry(
        self,
        setup_id: str,
        direction: str,
        amount: float,
        stoploss_percentage: float,
        takeprofit_percentage: float,
        strategy_name: str = "reversed",
        basis_bps: Optional[float] = None,
    ) -> EntryExecutionResult:
        """Paper-trade entry simulator against live ticker feeds (no private orders sent)."""
        loop = asyncio.get_running_loop()
        start_mono = loop.time()
        initial_quote = await self.get_bid_ask()
        if initial_quote is None:
            return EntryExecutionResult(
                setup_id=setup_id,
                direction=direction,
                filled_amount=0.0,
                avg_price=0.0,
                stoploss_price=0.0,
                takeprofit_price=0.0,
                maker_amount=0.0,
                taker_amount=0.0,
                duration_sec=loop.time() - start_mono,
                execution_label="Failed (No Ticker)",
                dry_run=True,
                success=False,
            )

        if self.cfg.entry_order_type == "market":
            avg_price = round(
                initial_quote[1] if direction == LONG else initial_quote[0],
                self.cfg.price_precision,
            )
            sl_p, tp_p = self.get_sl_and_tp_price(
                direction, avg_price, stoploss_percentage, takeprofit_percentage
            )
            result = EntryExecutionResult(
                setup_id=setup_id,
                direction=direction,
                filled_amount=round(amount, 1),
                avg_price=avg_price,
                stoploss_price=sl_p,
                takeprofit_price=tp_p,
                maker_amount=0.0,
                taker_amount=round(amount, 1),
                duration_sec=loop.time() - start_mono,
                execution_label="Market (Simulated)",
                dry_run=True,
                success=True,
                strategy_name=strategy_name,
                basis_bps=basis_bps,
            )
            self._publish_trade_result(result)
            return result

        trigger_price = initial_quote[0] if direction == LONG else initial_quote[1]
        active_quote = round(trigger_price, self.cfg.price_precision)
        deadline = start_mono + self.cfg.limit_chase_timeout_sec
        filled_maker = False
        final_price = active_quote

        while loop.time() < deadline:
            sleep_for = min(
                self.cfg.limit_chase_interval_sec, max(0.0, deadline - loop.time())
            )
            if sleep_for > 0:
                await asyncio.sleep(sleep_for)
            fresh = await self.get_bid_ask()
            if fresh is None:
                continue
            bid, ask, last = fresh
            if (direction == LONG and last <= active_quote) or (
                direction == SHORT and last >= active_quote
            ):
                filled_maker = True
                final_price = active_quote
                break
            new_quote = round(
                bid if direction == LONG else ask, self.cfg.price_precision
            )
            slippage_pct = abs(new_quote - trigger_price) / trigger_price * 100.0
            if slippage_pct > self.cfg.limit_chase_max_slippage_pct:
                final_price = round(
                    ask if direction == LONG else bid, self.cfg.price_precision
                )
                break
            active_quote = new_quote
            final_price = round(
                ask if direction == LONG else bid, self.cfg.price_precision
            )

        duration_sec = loop.time() - start_mono
        if not filled_maker and not self.cfg.limit_chase_market_fallback:
            self.notifier.waiting(
                [
                    get_discord_table(
                        {
                            "Setup ID": setup_id,
                            "Direction": direction.upper(),
                            "Status": "Unfilled / Expired",
                            "Mode": "Dry Run (Paper)",
                            "Duration": f"{duration_sec:.1f}s",
                        }
                    )
                ]
            )
            return EntryExecutionResult(
                setup_id=setup_id,
                direction=direction,
                filled_amount=0.0,
                avg_price=0.0,
                stoploss_price=0.0,
                takeprofit_price=0.0,
                maker_amount=0.0,
                taker_amount=0.0,
                duration_sec=duration_sec,
                execution_label="Unfilled (Simulated)",
                dry_run=True,
                success=False,
            )

        sl_p, tp_p = self.get_sl_and_tp_price(
            direction, final_price, stoploss_percentage, takeprofit_percentage
        )
        result = EntryExecutionResult(
            setup_id=setup_id,
            direction=direction,
            filled_amount=round(amount, 1),
            avg_price=final_price,
            stoploss_price=sl_p,
            takeprofit_price=tp_p,
            maker_amount=round(amount, 1) if filled_maker else 0.0,
            taker_amount=0.0 if filled_maker else round(amount, 1),
            duration_sec=duration_sec,
            execution_label=(
                "Maker Limit (Simulated)"
                if filled_maker
                else "Market Fallback (Simulated)"
            ),
            dry_run=True,
            success=True,
            strategy_name=strategy_name,
            basis_bps=basis_bps,
        )
        self._publish_trade_result(result)
        return result
