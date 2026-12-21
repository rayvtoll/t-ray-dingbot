"""Async Coinalyze scanner for 5m aggregated BTC futures liquidations."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

import aiohttp

from config import BotConfig
from discord_client import DiscordNotifier, get_discord_table
from logger import logger
from misc import Candle, Liquidation, LiquidationSet

COINALYZE_LIQUIDATION_URL = "https://api.coinalyze.net/v1/liquidation-history"
FUTURE_MARKETS_URL = "https://api.coinalyze.net/v1/future-markets"
PER_MARKET_MIN_LIQ = 100.0
SYMBOL_CHUNK_SIZE = 20


class CoinalyzeScanner:
    """Fetches and aggregates 5m BTC futures liquidations across all Coinalyze BTCUSD* markets."""

    def __init__(
        self,
        cfg: BotConfig,
        liquidation_set: LiquidationSet,
        notifier: DiscordNotifier,
    ) -> None:
        self.cfg = cfg
        self.liquidation_set = liquidation_set
        self.notifier = notifier
        self._symbols: List[str] = []
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def symbols(self) -> List[str]:
        """Return current BTCUSD* futures symbols (never stale-cached)."""
        return list(self._symbols)

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=15)
            self._session = aiohttp.ClientSession(
                headers={"api_key": self.cfg.coinalyze_api_key},
                timeout=timeout,
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def refresh_symbols(self) -> List[str]:
        """Discover all BTCUSD* futures markets on Coinalyze."""
        if not self.cfg.coinalyze_api_key:
            logger.warning(
                "COINALYZE_SECRET_API_KEY is empty — liquidation scans will return empty."
            )
            return list(self._symbols)

        try:
            session = await self._get_session()
            async with session.get(FUTURE_MARKETS_URL) as resp:
                resp.raise_for_status()
                data = await resp.json()
            found = sorted(
                {
                    sym
                    for market in data or []
                    if (sym := str(market.get("symbol", "")).upper()).startswith(
                        "BTCUSD"
                    )
                }
            )
            if found:
                self._symbols = found
                logger.info(
                    f"Coinalyze BTC markets refreshed ({len(found)}): {', '.join(found)}"
                )
                self.notifier.clear_error("coinalyze_markets", "Coinalyze markets API")
        except Exception as exc:
            logger.error(f"Failed refreshing Coinalyze markets: {exc}")
            self.notifier.heartbeat_error(
                "coinalyze_markets", ["Error refreshing Coinalyze markets:", str(exc)]
            )
        return list(self._symbols)

    async def set_symbols(self) -> List[str]:
        """Backwards-compatible alias for refresh_symbols."""
        return await self.refresh_symbols()

    async def fetch_candle_liquidations(self, candle: Candle) -> List[dict]:
        """Fetch per-market liquidation histories aligned to the exact closed candle bar."""
        if not self._symbols or not self.cfg.coinalyze_api_key:
            return []

        bar_start_sec = candle.timestamp // 1000
        bar_end_sec = bar_start_sec + max(1, int(self.cfg.n_minutes_timedelta)) * 60
        chunks = [
            self._symbols[i : i + SYMBOL_CHUNK_SIZE]
            for i in range(0, len(self._symbols), SYMBOL_CHUNK_SIZE)
        ]

        histories: List[dict] = []
        try:
            session = await self._get_session()
            for chunk in chunks:
                params = {
                    "symbols": ",".join(chunk),
                    "from": bar_start_sec,
                    "to": bar_end_sec,
                    "interval": self.cfg.interval,
                }
                async with session.get(
                    COINALYZE_LIQUIDATION_URL, params=params
                ) as resp:
                    resp.raise_for_status()
                    payload = await resp.json()

                for item in payload or []:
                    for hist in item.get("history") or []:
                        if int(hist.get("t", -1)) == bar_start_sec:
                            histories.append(hist)

            if histories:
                logger.info(f"COINALYZE ({len(histories)} mkts): {histories}")
            self.notifier.clear_error("coinalyze_liq", "Coinalyze liquidations API")
        except Exception as exc:
            logger.error(f"Error fetching Coinalyze liquidations: {exc}")
            self.notifier.heartbeat_error(
                "coinalyze_liq",
                ["Error fetching liquidations from Coinalyze:", str(exc)],
            )
            return []

        return histories

    async def handle_liquidation_set(self, candle: Candle, histories: List[dict]) -> bool:
        """Aggregate liquidation histories and append qualifying events (exact v1 rules).

        Returns:
            bool: True if at least one liquidation was added to liquidation_set.
        """
        total_long = 0.0
        total_short = 0.0
        bar_start_sec = candle.timestamp // 1000
        l_time = int(histories[0].get("t", bar_start_sec)) if histories else bar_start_sec
        nr_of_liquidations = 0

        for history in histories:
            long_val = float(history.get("l") or 0.0)
            total_long += long_val
            if long_val > PER_MARKET_MIN_LIQ:
                nr_of_liquidations += 1

            short_val = float(history.get("s") or 0.0)
            total_short += short_val
            if short_val > PER_MARKET_MIN_LIQ:
                nr_of_liquidations += 1

        candle_dt = datetime.fromtimestamp(candle.timestamp / 1000)
        on_liq_day = candle_dt.weekday() in self.cfg.liquidation_days
        on_vs_day = self.cfg.enable_value_sweep and (
            candle_dt.weekday() in self.cfg.value_sweep_days
        )
        track_long = on_liq_day or (
            on_vs_day and total_long >= self.cfg.value_sweep_min_liquidation_amount
        )
        track_short = on_liq_day or (
            on_vs_day and total_short >= self.cfg.value_sweep_min_liquidation_amount
        )
        hhmm = candle_dt.strftime("%H%M")

        discord_liquidations: List[Liquidation] = []
        added_to_set = False

        if (
            total_long > self.cfg.minimal_liquidation
            and nr_of_liquidations >= self.cfg.minimal_nr_of_liquidations
        ):
            long_liq = Liquidation(
                _id=f"l-{hhmm}",
                amount=total_long,
                direction="long",
                time=l_time,
                nr_of_liquidations=nr_of_liquidations,
                candle=candle,
                on_liquidation_days=on_liq_day,
            )
            if track_long:
                self.liquidation_set.liquidations.insert(0, long_liq)
                added_to_set = True
            discord_liquidations.append(long_liq)

        if (
            total_short > self.cfg.minimal_liquidation
            and nr_of_liquidations >= self.cfg.minimal_nr_of_liquidations
        ):
            short_liq = Liquidation(
                _id=f"s-{hhmm}",
                amount=total_short,
                direction="short",
                time=l_time,
                nr_of_liquidations=nr_of_liquidations,
                candle=candle,
                on_liquidation_days=on_liq_day,
            )
            if track_short:
                self.liquidation_set.liquidations.insert(0, short_liq)
                added_to_set = True
            discord_liquidations.append(short_liq)

        if discord_liquidations:
            logger.info(
                f"Detected {len(discord_liquidations)} liquidation event(s) on {hhmm} "
                f"(LONG=${total_long:,.0f}, SHORT=${total_short:,.0f}, mkts={nr_of_liquidations})"
            )
            self.notifier.liquidation(
                [
                    get_discord_table(liq.to_discord_dict())
                    for liq in discord_liquidations
                ]
            )

        return added_to_set
