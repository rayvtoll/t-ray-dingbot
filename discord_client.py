"""Discord notification client with YAML tables, error deduplication, and outage circuit breaker."""

from __future__ import annotations

import threading
import time
from copy import deepcopy
from typing import Dict, List

import discord
import yaml

from config import BotConfig
from logger import logger
from misc import DiscordMessage

DEFAULT_ERROR_COOLDOWN_SEC = 1200.0  # Max 1 Discord alert per 20 min per error type
DISCORD_OUTAGE_BACKOFF_SEC = 300.0   # Pause Discord reconnects for 5 min after network failure
MIN_FLUSH_INTERVAL_SEC = 3.0
MAX_QUEUE_SIZE = 20


def get_discord_table(obj: dict) -> str:
    """Format a dictionary as a clean Discord YAML code block preserving key order."""
    return f"```yaml\n{yaml.dump(obj, default_flow_style=False, sort_keys=False)}```"


class DiscordNotifier:
    def __init__(self, cfg: BotConfig) -> None:
        self.cfg = cfg
        self.queue: List[DiscordMessage] = []
        self._error_last_sent: Dict[str, float] = {}
        self._active_errors: set[str] = set()
        self._paused_until: float = 0.0
        self._last_flush_ts: float = 0.0
        self._sending_lock = threading.Lock()

    def enqueue(
        self, channel_id: int, messages: List[str], at_everyone: bool = False
    ) -> None:
        if not self.cfg.use_discord or not channel_id:
            return
        if len(self.queue) >= MAX_QUEUE_SIZE:
            self.queue.pop(0)
        self.queue.append(
            DiscordMessage(
                channel_id=channel_id, messages=messages, at_everyone=at_everyone
            )
        )

    def heartbeat(self, messages: List[str], mention: bool = False) -> None:
        self.enqueue(
            self.cfg.discord_channel_heartbeat_id,
            messages,
            at_everyone=mention and self.cfg.use_at_everyone,
        )

    def heartbeat_error(
        self,
        error_key: str,
        messages: List[str],
        cooldown_sec: float = DEFAULT_ERROR_COOLDOWN_SEC,
    ) -> None:
        """Throttle repeated error alerts so an outage does not spam Discord."""
        now = time.time()
        last = self._error_last_sent.get(error_key, 0.0)
        self._active_errors.add(error_key)
        if now - last < cooldown_sec:
            return
        self._error_last_sent[error_key] = now
        self.heartbeat(messages)

    def clear_error(self, error_key: str, label: str = "") -> None:
        """Clear an error state when connectivity recovers and notify once."""
        if error_key not in self._active_errors:
            return
        self._active_errors.discard(error_key)
        self._error_last_sent.pop(error_key, None)
        if label:
            self.heartbeat([f"Connection restored: {label}"])

    def liquidation(self, messages: List[str]) -> None:
        self.enqueue(self.cfg.discord_channel_liquidations_id, messages)

    def waiting(self, messages: List[str], mention: bool = False) -> None:
        self.enqueue(
            self.cfg.discord_channel_waiting_id,
            messages,
            at_everyone=mention and self.cfg.use_at_everyone,
        )

    def trade(self, messages: List[str], mention: bool = True) -> None:
        self.enqueue(
            self.cfg.discord_channel_trades_id,
            messages,
            at_everyone=mention and self.cfg.use_at_everyone,
        )

    def positions(self, messages: List[str]) -> None:
        self.enqueue(self.cfg.discord_channel_positions_id, messages)

    def flush_async(self) -> None:
        """Dispatch queued messages in a single background thread with outage backoff."""
        if not self.cfg.use_discord or not self.queue:
            return
        now = time.time()
        if now < self._paused_until:
            return
        if now - self._last_flush_ts < MIN_FLUSH_INTERVAL_SEC:
            return
        if not self._sending_lock.acquire(blocking=False):
            return

        self._last_flush_ts = now
        batch = deepcopy(self.queue)
        self.queue.clear()
        threading.Thread(
            target=self._send_batch,
            args=(batch,),
            daemon=True,
        ).start()

    def _send_batch(self, message_queue: List[DiscordMessage]) -> None:
        try:
            if not self.cfg.discord_private_key:
                return

            intents = discord.Intents.default()
            intents.messages = True
            client = discord.Client(intents=intents)

            @client.event
            async def on_ready():
                try:
                    for dm in message_queue:
                        channel = client.get_channel(dm.channel_id)
                        if channel is None:
                            logger.warning(f"Discord channel {dm.channel_id} not found")
                            continue
                        if dm.at_everyone:
                            await channel.send("@everyone")
                        for msg in dm.messages:
                            await channel.send(msg)
                except Exception as exc:
                    logger.error(f"Failed posting to Discord: {exc}")
                finally:
                    await client.close()

            try:
                client.run(token=self.cfg.discord_private_key, log_handler=None)
            except Exception as exc:
                self._paused_until = time.time() + DISCORD_OUTAGE_BACKOFF_SEC
                logger.error(
                    f"Discord unreachable (pausing Discord flushes for "
                    f"{int(DISCORD_OUTAGE_BACKOFF_SEC // 60)}m): {exc}"
                )
        finally:
            self._sending_lock.release()
