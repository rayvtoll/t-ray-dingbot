"""Async entrypoint for t-Ray-dingbot with slot-based 5m scheduling and graceful shutdown."""

from __future__ import annotations

import asyncio
import signal
import time
from datetime import datetime, timedelta
from typing import List
from zoneinfo import ZoneInfo

from coinalyze_scanner import CoinalyzeScanner
from config import load_config
from discord_client import DiscordNotifier, get_discord_table
from exchange import Exchange
from logger import logger
from misc import Liquidation, LiquidationSet

AMSTERDAM_TZ = ZoneInfo("Europe/Amsterdam")

# 5m scheduling: run ONCE at +CANDLE_SETTLE_DELAY_SEC past each 5m close (default +10s),
# with at most 2 backoff retries (+15s, +30s) if an API/network hiccup occurs.
RETRY_OFFSETS_SEC = (0, 15, 30)
POS_SNAPSHOT_FLAT_SEC = 300.0    # Every 5m when flat
POS_SNAPSHOT_ACTIVE_SEC = 60.0   # Every 60s when positions/setups/chases are active
POS_SIZE_REFRESH_SEC = 300.0     # Every 5m


async def main() -> None:
    cfg = load_config()
    notifier = DiscordNotifier(cfg)
    liquidations: List[Liquidation] = []
    liquidation_set = LiquidationSet(liquidations=liquidations)
    scanner = CoinalyzeScanner(cfg, liquidation_set, notifier)
    exchange = Exchange(cfg, liquidation_set, notifier)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    logger.info("Starting / Restarting t-Ray-dingbot...")
    logger.info(f"Configuration: {cfg.summary_dict()}")
    if cfg.dry_run:
        logger.warning(
            "DRY_RUN=true — paper trading against live BloFin + Coinalyze feeds (no real orders)."
        )

    try:
        await scanner.refresh_symbols()
        await exchange.initialize()
        primed_candle = await exchange.prime_last_closed_candle()

        startup_info = cfg.summary_dict()
        startup_info["Coinalyze Markets"] = len(scanner.symbols)
        startup_info["Warmed Candles"] = len(exchange.candles_df)
        startup_info["Initial Position Size"] = f"{exchange.position_size:g} contract(s) base"
        startup_info["Restored Liquidations"] = len(liquidation_set.liquidations)
        startup_info["Restored Setups"] = len(exchange.positions_to_open)
        logger.info(
            "BTC markets scanned (%d): %s",
            len(scanner.symbols),
            ", ".join(scanner.symbols),
        )
        notifier.heartbeat(
            [f"Starting / Restarting t-Ray-dingbot:\n{get_discord_table(startup_info)}"]
        )
        notifier.flush_async()

        current_slot = int(time.time()) // 300
        slot_done = primed_candle is not None
        slot_attempts = 0
        next_attempt_ts = current_slot * 300 + cfg.candle_settle_delay_sec

        last_pos_check = 0.0
        last_size_refresh = loop.time()
        last_heartbeat_hour = -1

        while not stop_event.is_set():
            now_epoch = time.time()
            now_ams = datetime.now(AMSTERDAM_TZ)
            now_mono = loop.time()

            # 1. Once-per-5m-slot scheduling at +10s with max 2 backoff retries
            slot = int(now_epoch) // 300
            if slot != current_slot:
                current_slot = slot
                slot_done = False
                slot_attempts = 0
                next_attempt_ts = slot * 300 + cfg.candle_settle_delay_sec

            if not slot_done and now_epoch >= next_attempt_ts:
                slot_attempts += 1
                last_candle = await exchange.fetch_latest_closed_candle()
                if last_candle is not None:
                    slot_done = True
                    # Exact close timestamp of the evaluated 5m candle (immune to retry delays)
                    eval_now = datetime.fromtimestamp(
                        last_candle.timestamp / 1000
                    ) + timedelta(minutes=5)

                    # Evaluate waiting setups & pending liquidations (spawns non-blocking entry tasks)
                    await exchange.run_loop(last_candle, eval_now)

                    # Scan fresh Coinalyze liquidations for the same closed 5m bar
                    histories = await scanner.fetch_candle_liquidations(last_candle)
                    added = await scanner.handle_liquidation_set(last_candle, histories)
                    if added:
                        exchange._save_state()

                    if liquidation_set.liquidations:
                        logger.info(
                            f"Pending liquidations ({len(liquidation_set.liquidations)}): "
                            f"{[liq._id for liq in liquidation_set.liquidations]}"
                        )
                elif slot_attempts < len(RETRY_OFFSETS_SEC):
                    delay = RETRY_OFFSETS_SEC[slot_attempts]
                    next_attempt_ts = now_epoch + delay
                    logger.info(
                        f"5m bar not ready/failed (attempt {slot_attempts}/{len(RETRY_OFFSETS_SEC)}) "
                        f"— retrying in {delay}s"
                    )
                else:
                    slot_done = True
                    logger.warning(
                        f"Skipping remaining retries for 5m slot {slot} until next 5m close."
                    )

            # 2. Position snapshot sync: every 5m when flat, every 60s when active
            pos_interval = (
                POS_SNAPSHOT_ACTIVE_SEC
                if exchange.has_active_work
                else POS_SNAPSHOT_FLAT_SEC
            )
            if now_mono - last_pos_check >= pos_interval:
                last_pos_check = now_mono
                await exchange.get_open_positions()

            # 3. Position size refresh: every 5m (keeps last good size on transient errors)
            if now_mono - last_size_refresh >= POS_SIZE_REFRESH_SEC:
                last_size_refresh = now_mono
                await exchange.set_position_sizes()

            # 4. 12h Heartbeat (08:01 & 20:01 Europe/Amsterdam) + Coinalyze market refresh
            if (
                now_ams.hour in (8, 20)
                and now_ams.minute == 1
                and now_ams.hour != last_heartbeat_hour
            ):
                last_heartbeat_hour = now_ams.hour
                await scanner.refresh_symbols()
                heartbeat_status = {
                    "Status": "Healthy",
                    "Mode": "Dry Run (Paper)" if cfg.dry_run else "Live",
                    "Candle Source": exchange._candle_source_label(),
                    "Warmed Candles": len(exchange.candles_df),
                    "Coinalyze Markets": len(scanner.symbols),
                    "Pending Liquidations": len(liquidation_set.liquidations),
                    "Waiting Setups": len(exchange.positions_to_open),
                    "Active Chases": exchange.active_entry_count,
                    "Position Size Base": f"{exchange.position_size:g} contract(s)",
                }
                notifier.heartbeat(
                    [f"12h Heartbeat:\n{get_discord_table(heartbeat_status)}"]
                )

            # 5. Flush Discord queue (respects rate limit, lock & outage circuit breaker)
            notifier.flush_async()

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                pass
    finally:
        logger.info("Shutting down t-Ray-dingbot cleanly...")
        await scanner.close()
        await exchange.close()


if __name__ == "__main__":
    asyncio.run(main())
