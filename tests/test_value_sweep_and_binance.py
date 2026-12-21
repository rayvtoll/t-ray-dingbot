"""Offline unit tests for Binance candle feed, basis guard, FRVP indicators, and Value Sweep."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np
import pandas as pd

BOT_DIR = Path(__file__).resolve().parent.parent
if str(BOT_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_DIR))

from coinalyze_scanner import CoinalyzeScanner
from config import BotConfig
from discord_client import DiscordNotifier
from exchange import Exchange, LONG, SHORT
from indicators import compute_weekly_frvp_snapshot
from misc import Candle, Liquidation, LiquidationSet, PositionToOpen


def _make_config(state_dir: Path, **overrides) -> BotConfig:
    defaults = dict(
        dry_run=False,
        exchange_name="blofin",
        exchange_api_key="k",
        exchange_secret_key="s",
        exchange_passphrase="p",
        ticker="BTC/USDT:USDT",
        price_precision=1,
        leverage=10,
        use_fixed_risk=True,
        fixed_risk_ex_fees=50.0,
        position_percentage=1.0,
        smooth_out_setups=True,
        smooth_amount=0.1,
        forbidden_nr_of_candles_before_entry=frozenset({1}),
        entry_order_type="limit_chase",
        limit_chase_timeout_sec=1.0,
        limit_chase_interval_sec=0.05,
        limit_chase_max_slippage_pct=0.20,
        limit_chase_market_fallback=True,
        candle_settle_delay_sec=10,
        state_dir=state_dir,
        coinalyze_api_key="cz",
        minimal_nr_of_liquidations=1,
        minimal_liquidation=2000,
        n_minutes_timedelta=5,
        interval="5min",
        liquidation_days=frozenset({0, 1, 2, 3, 4}),
        use_discord=True,
        use_at_everyone=False,
        discord_private_key="tok",
        discord_channel_positions_id=1,
        discord_channel_heartbeat_id=2,
        discord_channel_liquidations_id=3,
        discord_channel_trades_id=4,
        discord_channel_waiting_id=5,
        candle_data_source="binance",
        candle_fallback_to_blofin=True,
        candle_warmup_bars=3000,
        max_exchange_basis_pct=0.35,
        enable_value_sweep=True,
        value_sweep_days=frozenset({0, 1, 2, 3, 4, 5, 6}),
        value_sweep_min_liquidation_amount=10000.0,
        value_sweep_sl_mode="wf_6m",
        value_sweep_sl_pct=1.0,
        value_sweep_tp_mode="va_width",
        value_sweep_tp_fixed_pct=3.0,
        value_sweep_tp_va_mult=0.75,
        value_sweep_tp_min_pct=2.0,
        value_sweep_tp_max_pct=7.0,
        value_sweep_va_days=7,
        value_sweep_va_pct=0.90,
        value_sweep_slope_days=3,
        value_sweep_weight=1.0,
        value_sweep_max_wait_hours=12,
        value_sweep_no_overlap=True,
    )
    defaults.update(overrides)
    return BotConfig(**defaults)


def _build_uptrend_df(n_bars: int = 3000, start_price: float = 95_000.0) -> pd.DataFrame:
    """Build a smoothly rising 5m UTC DataFrame (positive 3d weekly VA slope)."""
    base_dt = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    times = [base_dt + timedelta(minutes=5 * i) for i in range(n_bars)]
    prices = np.linspace(start_price, start_price + 6_000.0, n_bars)
    return pd.DataFrame(
        {
            "open": prices,
            "high": prices * 1.003,
            "low": prices * 0.997,
            "close": prices * 1.001,
            "volume": np.full(n_bars, 100.0),
        },
        index=pd.DatetimeIndex(times),
    )


class _FakeClient:
    def __init__(self, rows=None, error=None, bid=100_000.0, ask=100_002.0):
        self.rows = rows or []
        self.error = error
        self.bid = bid
        self.ask = ask
        self.calls = []
        self.closed = False

    async def fetch_ohlcv(self, symbol, timeframe="5m", since=None, limit=4):
        self.calls.append((symbol, timeframe, since, limit))
        if self.error:
            raise self.error
        if since is not None:
            filtered = [r for r in self.rows if r[0] >= since]
            return filtered[:limit]
        return self.rows[-limit:]

    async def fetch_ticker(self, symbol):
        return {"bid": self.bid, "ask": self.ask, "last": 0.5 * (self.bid + self.ask)}

    async def close(self):
        self.closed = True


class FRVPIndicatorTests(unittest.TestCase):
    def test_weekly_frvp_strict_zero_lookahead(self):
        df = _build_uptrend_df(3000)
        end_pos = 2900
        ref_px = float(df["close"].iloc[end_pos])
        s1 = compute_weekly_frvp_snapshot(df, end_pos=end_pos, ref_price=ref_px)
        self.assertIsNotNone(s1)
        self.assertGreater(s1.slope, 0.0)

        # Corrupt bar at end_pos and every later bar — snapshot MUST remain identical
        df2 = df.copy()
        df2.iloc[end_pos:, df2.columns.get_loc("high")] = 500_000.0
        df2.iloc[end_pos:, df2.columns.get_loc("low")] = 1_000.0
        df2.iloc[end_pos:, df2.columns.get_loc("volume")] = 999_999.0
        s2 = compute_weekly_frvp_snapshot(df2, end_pos=end_pos, ref_price=ref_px)
        self.assertEqual(s1, s2)


class BinanceFeedAndValueSweepTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    async def test_binance_warmup_pagination_and_fallback(self):
        cfg = _make_config(self.state_dir, candle_warmup_bars=1200)
        notifier = DiscordNotifier(cfg)
        liq_set = LiquidationSet(liquidations=[])

        now_open_ms = (int(datetime.now(tz=timezone.utc).timestamp()) // 300) * 300 * 1000
        rows = [
            [now_open_ms - (1250 - i) * 300_000, 100.0, 101.0, 99.0, 100.5, 10.0]
            for i in range(1250)
        ]
        binance_mock = _FakeClient(rows=rows)
        blofin_mock = _FakeClient(rows=rows)
        ex = Exchange(
            cfg,
            liq_set,
            notifier,
            exchange_client=blofin_mock,
            data_exchange_client=binance_mock,
        )

        loaded = await ex.warmup_candles(1200)
        self.assertEqual(loaded, 1200)
        # 1200 bars with limit=1000 requires 2 Binance calls, 0 BloFin calls
        self.assertGreaterEqual(len(binance_mock.calls), 2)
        self.assertEqual(len(blofin_mock.calls), 0)

        # Fallback to BloFin when Binance fails
        binance_mock.error = RuntimeError("HTTP 451")
        loaded_fb = await ex.warmup_candles(300)
        self.assertEqual(loaded_fb, 300)
        self.assertGreaterEqual(len(blofin_mock.calls), 1)
        await ex.close()
        self.assertTrue(binance_mock.closed)
        self.assertTrue(blofin_mock.closed)

    async def test_strict_closed_bar_retries_when_lagging(self):
        cfg = _make_config(self.state_dir)
        notifier = DiscordNotifier(cfg)
        liq_set = LiquidationSet(liquidations=[])
        now_open_ms = (int(datetime.now(tz=timezone.utc).timestamp()) // 300) * 300 * 1000
        stale_closed_ms = now_open_ms - 600_000
        expected_closed_ms = now_open_ms - 300_000

        binance_mock = _FakeClient(
            rows=[[stale_closed_ms, 100.0, 101.0, 99.0, 100.5, 10.0]]
        )
        ex = Exchange(
            cfg,
            liq_set,
            notifier,
            exchange_client=_FakeClient(),
            data_exchange_client=binance_mock,
        )
        ex.last_evaluated_5m_ms = stale_closed_ms - 300_000
        # Should return None when expected_closed_ms is not finalized yet
        self.assertIsNone(await ex.fetch_latest_closed_candle(strict_expected=True))

        # Once expected bar arrives, returns immediately
        binance_mock.rows.append([expected_closed_ms, 100.5, 102.0, 100.0, 101.5, 15.0])
        c = await ex.fetch_latest_closed_candle(strict_expected=True)
        self.assertIsNotNone(c)
        self.assertEqual(c.timestamp, expected_closed_ms)

    async def test_basis_guard_allows_tight_and_aborts_wide(self):
        cfg = _make_config(self.state_dir, max_exchange_basis_pct=0.35)
        notifier = DiscordNotifier(cfg)
        liq_set = LiquidationSet(liquidations=[])
        blofin = _FakeClient(bid=100_100.0, ask=100_102.0)  # +0.10% (+10 bps) vs 100_000
        ex = Exchange(cfg, liq_set, notifier, exchange_client=blofin)

        ok, bps = await ex._check_exchange_basis("l-1", LONG, 100_000.0)
        self.assertTrue(ok)
        self.assertAlmostEqual(bps, 10.1, delta=0.5)

        # Wide dislocation (+0.50% > 0.35%) must abort and notify waiting channel
        blofin.bid, blofin.ask = 100_499.0, 100_501.0
        ok2, bps2 = await ex._check_exchange_basis("l-2", LONG, 100_000.0)
        self.assertFalse(ok2)
        self.assertGreater(abs(bps2), 35.0)
        self.assertTrue(any("Basis Guard" in m for dm in notifier.queue for m in dm.messages))

    async def test_value_sweep_long_oco_with_reversed_weekend_and_expiry(self):
        cfg = _make_config(self.state_dir, value_sweep_tp_mode="va_width")
        notifier = DiscordNotifier(cfg)
        liq_set = LiquidationSet(liquidations=[])
        ex = Exchange(cfg, liq_set, notifier, exchange_client=_FakeClient())
        ex._position_size = 10.0

        df = _build_uptrend_df(3000, start_price=95_000.0)
        ex.candles_df = df

        # Compute causal FRVP before bar 2990 so we force a clean sweep below 7D VAL
        snap = compute_weekly_frvp_snapshot(df, end_pos=2990, ref_price=float(df["close"].iloc[2990]))
        self.assertGreater(snap.slope, 0.0)
        liq_ts_ms = int(df.index[2990].timestamp() * 1000)
        conf_ts_ms = int(df.index[2991].timestamp() * 1000)
        liq_low = snap.val - 200.0  # sweeps cleanly below 7D VAL
        liq_high = snap.val + 100.0
        df.iloc[2990, df.columns.get_loc("low")] = liq_low
        df.iloc[2990, df.columns.get_loc("high")] = liq_high

        liq_candle = Candle(liq_ts_ms, liq_low + 50.0, liq_high, liq_low, liq_low + 100.0, 50.0)
        conf_candle = Candle(conf_ts_ms, liq_high - 20.0, liq_high + 150.0, liq_high - 40.0, liq_high + 120.0, 50.0)
        liq = Liquidation("l-1000", 12000.0, LONG, liq_ts_ms // 1000, 2, liq_candle, on_liquidation_days=True)
        liq_set.liquidations.append(liq)

        rev_df = pd.DataFrame(
            [{"hour": datetime.fromtimestamp(liq_ts_ms / 1000).hour, "tp": 6.0, "sl": 1.2, "performance_lvl1": 4.0, "trade_lvl1": True, "performance_lvl2": 5.0, "trade_lvl2": True}]
        )
        eval_now = datetime.fromtimestamp(conf_ts_ms / 1000) + timedelta(minutes=5)
        with patch.object(ex, "get_algorithm_input_file", AsyncMock(return_value=rev_df)):
            await ex.handle_liquidation(liq, conf_candle, eval_now)

        self.assertEqual(len(ex.positions_to_open), 1)
        pos = ex.positions_to_open[0]
        # Mutually exclusive OCO: Value Sweep armed LONG above, Reversed armed SHORT below!
        self.assertIsNotNone(pos.long_above)
        self.assertEqual(pos.long_strategy, "value_sweep")
        self.assertEqual(pos.long_sl, 1.0)
        self.assertTrue(2.0 <= pos.long_tp <= 7.0)
        self.assertIsNotNone(pos.short_below)
        self.assertEqual(pos.short_strategy, "reversed")
        self.assertIsNone(pos.cancel_above)
        self.assertIsNone(pos.cancel_below)

        # After >12h, only value_sweep leg expires while reversed leg stays waiting!
        quiet_candle = Candle(conf_ts_ms + 300_000, liq_high, liq_high + 10.0, liq_high - 10.0, liq_high, 10.0)
        await ex.handle_position_to_open(pos, quiet_candle, eval_now + timedelta(hours=13))
        self.assertEqual(len(ex.positions_to_open), 1)
        self.assertIsNone(pos.long_above)
        self.assertIsNotNone(pos.cancel_above)
        self.assertIsNotNone(pos.short_below)

        # Sub-threshold liquidation (< $10,000) must NOT arm Value Sweep (only Reversed arms)
        ex.positions_to_open.clear()
        small_liq = Liquidation("l-1001", 5000.0, LONG, liq_ts_ms // 1000, 2, liq_candle, on_liquidation_days=True)
        liq_set.liquidations.append(small_liq)
        with patch.object(ex, "get_algorithm_input_file", AsyncMock(return_value=rev_df)):
            await ex.handle_liquidation(small_liq, conf_candle, eval_now)
        self.assertEqual(len(ex.positions_to_open), 1)
        small_pos = ex.positions_to_open[0]
        self.assertIsNone(small_pos.long_above)
        self.assertIsNotNone(small_pos.short_below)
        self.assertEqual(small_pos.short_strategy, "reversed")

        # Weekend scanner skips < $10,000 and keeps >= $10,000 when Value Sweep is enabled
        scanner = CoinalyzeScanner(cfg, liq_set, notifier)
        sat_ts = int(datetime(2026, 12, 19, 12, 0).timestamp() * 1000)  # Saturday
        sat_candle = Candle(sat_ts, 100, 101, 99, 100, 10)
        added_small = await scanner.handle_liquidation_set(sat_candle, [{"t": sat_ts // 1000, "l": 3500, "s": 0}])
        self.assertFalse(added_small)
        added_big = await scanner.handle_liquidation_set(sat_candle, [{"t": sat_ts // 1000, "l": 12000, "s": 0}])
        self.assertTrue(added_big)
        self.assertFalse(liq_set.liquidations[0].on_liquidation_days)

    async def test_value_sweep_wf_6m_sl_csv_resolution_and_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            in_dir = Path(tmp)
            cfg = _make_config(self.state_dir, value_sweep_sl_mode="wf_6m", value_sweep_sl_pct=1.0)
            ex = Exchange(cfg, LiquidationSet(liquidations=[]), DiscordNotifier(cfg), exchange_client=_FakeClient())

            # Empty directory -> safe fallback to 1.0%
            sl_fb, src_fb = ex._resolve_value_sweep_sl_pct(date(2026, 12, 21), input_dir=in_dir)
            self.assertEqual(sl_fb, 1.0)
            self.assertEqual(src_fb, "fallback")

            # Earlier week CSV exists -> latest fallback
            f_old = in_dir / "algorithm_input-BTCUSDT-2026-12-14-value_sweep-sl.csv"
            f_old.write_text(
                "input_date,sl,score_6m,trades_6m,win_rate_6m,lookback_days,min_liq\n"
                "2026-12-14,1.2,5.0,15,40.0,180,10000.0\n",
                encoding="utf-8",
            )
            sl_old, src_old = ex._resolve_value_sweep_sl_pct(date(2026, 12, 21), input_dir=in_dir)
            self.assertEqual(sl_old, 1.2)
            self.assertIn("2026-12-14-value_sweep-sl.csv", src_old)

            # Exact date CSV wins
            f_exact = in_dir / "algorithm_input-BTCUSDT-2026-12-21-value_sweep-sl.csv"
            f_exact.write_text(
                "input_date,sl,score_6m,trades_6m,win_rate_6m,lookback_days,min_liq\n"
                "2026-12-21,1.5,9.24,18,33.3,180,10000.0\n",
                encoding="utf-8",
            )
            sl_ex, src_ex = ex._resolve_value_sweep_sl_pct(date(2026, 12, 21), input_dir=in_dir)
            self.assertEqual(sl_ex, 1.5)
            self.assertIn("2026-12-21-value_sweep-sl.csv", src_ex)

            # Out-of-bounds SL falls back safely
            f_bad = in_dir / "algorithm_input-BTCUSDT-2026-12-28-value_sweep-sl.csv"
            f_bad.write_text("input_date,sl\n2026-12-28,99.0\n", encoding="utf-8")
            sl_bad, src_bad = ex._resolve_value_sweep_sl_pct(date(2026, 12, 28), input_dir=in_dir)
            self.assertEqual(sl_bad, 1.0)
            self.assertEqual(src_bad, "fallback")

            # Fixed mode ignores CSV
            cfg_fix = _make_config(self.state_dir, value_sweep_sl_mode="fixed", value_sweep_sl_pct=1.0)
            ex_fix = Exchange(cfg_fix, LiquidationSet(liquidations=[]), DiscordNotifier(cfg_fix), exchange_client=_FakeClient())
            sl_fx, src_fx = ex_fix._resolve_value_sweep_sl_pct(date(2026, 12, 21), input_dir=in_dir)
            self.assertEqual(sl_fx, 1.0)
            self.assertEqual(src_fx, "fixed")

    async def test_legacy_bot_state_json_backwards_compatible(self):
        cfg = _make_config(self.state_dir)
        legacy_payload = {
            "liquidations": [],
            "positions_to_open": [
                {
                    "_id": "l-old",
                    "liquidation": {
                        "_id": "l-old",
                        "amount": 5000.0,
                        "direction": "long",
                        "time": 1772442000,
                        "nr_of_liquidations": 1,
                        "candle": {"timestamp": 1772442000000, "open": 100, "high": 101, "low": 99, "close": 100, "volume": 10},
                        "on_liquidation_days": True,
                    },
                    "candles_before_confirmation": 1,
                    "long_above": None, "long_tp": None, "long_sl": None, "long_weight": None,
                    "short_below": 99.0, "short_tp": 5.0, "short_sl": 1.0, "short_weight": 0.8,
                    "cancel_above": 101.0, "cancel_below": None,
                }
            ],
        }
        (self.state_dir / "bot_state.json").write_text(json.dumps(legacy_payload), encoding="utf-8")
        ex = Exchange(cfg, LiquidationSet([]), DiscordNotifier(cfg), exchange_client=_FakeClient())
        ex._load_state()
        self.assertEqual(len(ex.positions_to_open), 1)
        self.assertEqual(ex.positions_to_open[0].short_strategy, "reversed")
        self.assertEqual(ex.positions_to_open[0].created_at_ts, 0)


if __name__ == "__main__":
    unittest.main()
