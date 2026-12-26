"""Comprehensive offline unit tests for t-Ray-dingbot upgrades."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pandas as pd

BOT_DIR = Path(__file__).resolve().parent.parent
if str(BOT_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_DIR))

from coinalyze_scanner import CoinalyzeScanner
from config import BotConfig
from discord_client import DiscordNotifier, get_discord_table
from exchange import Exchange, LONG, SHORT
from misc import Candle, Liquidation, LiquidationSet, PositionToOpen


def make_config(state_dir: Path, **overrides) -> BotConfig:
    defaults = dict(
        dry_run=False,
        exchange_name="blofin",
        exchange_api_key="test-key",
        exchange_secret_key="test-secret",
        exchange_passphrase="test-pass",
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
        limit_chase_timeout_sec=1.2,
        limit_chase_interval_sec=0.05,
        limit_chase_max_slippage_pct=0.20,
        limit_chase_market_fallback=True,
        candle_settle_delay_sec=10,
        state_dir=state_dir,
        coinalyze_api_key="test-coinalyze",
        minimal_nr_of_liquidations=1,
        minimal_liquidation=2000,
        n_minutes_timedelta=5,
        interval="5min",
        liquidation_days=frozenset({0, 1, 2, 3, 4}),
        use_discord=True,
        use_at_everyone=True,
        discord_private_key="fake-token",
        discord_channel_positions_id=101,
        discord_channel_heartbeat_id=102,
        discord_channel_liquidations_id=103,
        discord_channel_trades_id=104,
        discord_channel_waiting_id=105,
    )
    defaults.update(overrides)
    return BotConfig(**defaults)


class FakeAsyncResponse:
    def __init__(self, json_data):
        self._json_data = json_data

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def raise_for_status(self):
        return None

    async def json(self):
        return self._json_data


class FakeAiohttpSession:
    def __init__(self, handler):
        self.handler = handler
        self.closed = False
        self.calls = []

    def get(self, url, params=None):
        self.calls.append((url, params))
        return FakeAsyncResponse(self.handler(url, params))

    async def close(self):
        self.closed = True


class FakeCCXT:
    """In-memory mock matching CCXT BloFin behavior (no fetch_order / edit_order)."""

    def __init__(self):
        self.created_orders = []
        self.canceled_orders = []
        self.open_orders = []
        self.closed_orders = []
        self.tpsl_orders = []
        self.positions = []
        self.tickers = []
        self.balance = {"USDT": {"total": 1000.0}}
        self.create_order_side_effect = None
        self.cancel_order_side_effect = None
        self.balance_side_effect = None
        self.ticker_side_effect = None
        self.ohlcv_rows = []
        self._next_id = 1
        self._ticker_idx = 0

    async def load_markets(self):
        return {
            "BTC/USDT:USDT": {
                "contractSize": 0.001,
                "limits": {"amount": {"min": 0.1}},
                "precision": {"amount": 0.1},
            }
        }

    async def set_leverage(self, symbol, leverage, params=None):
        return {"ok": True}

    async def fetch_ohlcv(self, symbol, timeframe="5m", limit=4):
        return self.ohlcv_rows

    async def fetch_ticker(self, symbol):
        if self.ticker_side_effect:
            return await self.ticker_side_effect(symbol)
        if not self.tickers:
            return {"bid": 100000.0, "ask": 100001.0, "last": 100000.5}
        idx = min(self._ticker_idx, len(self.tickers) - 1)
        self._ticker_idx += 1
        return self.tickers[idx]

    async def fetch_balance(self):
        if self.balance_side_effect:
            raise self.balance_side_effect
        return self.balance

    async def create_order(self, symbol, type, side, amount, price=None, params=None):
        params = params or {}
        if self.create_order_side_effect:
            if isinstance(self.create_order_side_effect, Exception):
                raise self.create_order_side_effect
            res = self.create_order_side_effect(symbol, type, side, amount, price, params)
            if asyncio.iscoroutine(res):
                res = await res
            return res

        oid = str(self._next_id)
        self._next_id += 1
        record = {
            "id": oid,
            "symbol": symbol,
            "type": type,
            "side": side,
            "amount": amount,
            "price": price,
            "params": params,
            "status": "closed" if type == "market" else "open",
            "filled": amount if type == "market" else 0.0,
            "average": price or 100000.0,
        }
        self.created_orders.append(record)
        return record

    async def cancel_order(self, order_id, symbol=None, params=None):
        self.canceled_orders.append(order_id)
        if self.cancel_order_side_effect:
            res = self.cancel_order_side_effect(order_id, symbol, params)
            if asyncio.iscoroutine(res):
                res = await res
            return res
        return {"id": order_id, "status": "canceled"}

    async def fetch_open_orders(self, symbol=None, params=None):
        if params and params.get("tpsl"):
            return list(self.tpsl_orders)
        return list(self.open_orders)

    async def fetch_positions(self, symbols=None):
        return list(self.positions)

    async def fetch_closed_orders(self, symbol=None, limit=30):
        return list(self.closed_orders)

    async def close(self):
        return None


class StrategyAndSizingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_exchange(self, **cfg_overrides):
        cfg = make_config(self.state_dir, **cfg_overrides)
        notifier = DiscordNotifier(cfg)
        liq_set = LiquidationSet(liquidations=[])
        fake = FakeCCXT()
        ex = Exchange(cfg, liq_set, notifier, exchange_client=fake)
        return cfg, notifier, liq_set, fake, ex

    async def test_liquidation_confirmation_expiry_and_smoothing(self):
        cfg, notifier, liq_set, fake, ex = self._make_exchange()
        base_dt = datetime(2026, 3, 2, 10, 0, 0)  # Monday
        liq_ts_ms = int(base_dt.timestamp() * 1000)
        liq_candle = Candle(liq_ts_ms, 100000.0, 100500.0, 99500.0, 100100.0, 10.0)
        liq = Liquidation(
            _id="l-1000",
            amount=5000.0,
            direction=LONG,
            time=int(base_dt.timestamp()),
            nr_of_liquidations=2,
            candle=liq_candle,
            on_liquidation_days=True,
        )
        liq_set.liquidations.append(liq)

        # Fake CSV matching algorithm_input format
        df = pd.DataFrame(
            [
                {
                    "hour": 10,
                    "tp": 7.0,
                    "sl": 1.4,
                    "performance_lvl1": 5.0,
                    "trade_lvl1": True,
                    "performance_lvl2": 4.0,
                    "trade_lvl2": True,
                }
            ]
        )

        # 15m boundary: candle opened at 10:10 closes at 10:15 (still kept, candles_before_confirmation=2)
        confirm_candle = Candle(
            int((base_dt + timedelta(minutes=10)).timestamp() * 1000),
            100200.0,
            100700.0,
            100100.0,
            100600.0,
            10.0,
        )
        eval_now = base_dt + timedelta(minutes=15)
        with patch.object(ex, "get_algorithm_input_file", AsyncMock(return_value=df)):
            await ex.handle_liquidation(liq, confirm_candle, eval_now)

        self.assertEqual(len(liq_set.liquidations), 0)
        self.assertEqual(len(ex.positions_to_open), 1)
        pos = ex.positions_to_open[0]
        self.assertEqual(pos.candles_before_confirmation, 2)
        # Reversed LONG liquidation => SHORT below 0.996, cancel above 1.004
        self.assertEqual(pos.short_below, round(100600.0 * 0.996, 1))
        self.assertEqual(pos.cancel_above, round(100600.0 * 1.004, 1))
        self.assertEqual(pos.short_tp, round(7.0 * 0.9, 2))  # 6.3
        self.assertEqual(pos.short_sl, round(1.4 * 1.1, 2))  # 1.54
        self.assertEqual(pos.short_weight, round(min(4.0 / 5.0, 1.0), 2))  # 0.8

        # 20m boundary: expired and removed
        old_liq = Liquidation(
            _id="s-0900",
            amount=4000.0,
            direction=SHORT,
            time=int(base_dt.timestamp()),
            nr_of_liquidations=2,
            candle=liq_candle,
            on_liquidation_days=True,
        )
        liq_set.liquidations.append(old_liq)
        await ex.handle_liquidation(old_liq, confirm_candle, base_dt + timedelta(minutes=20))
        self.assertEqual(len(liq_set.liquidations), 0)

    async def test_forbidden_candles_and_over_24h_total_seconds_fix(self):
        cfg, notifier, liq_set, fake, ex = self._make_exchange(
            forbidden_nr_of_candles_before_entry=frozenset({1})
        )
        ex._position_size = 5.0
        base_dt = datetime(2026, 3, 2, 10, 0, 0)
        liq_candle = Candle(int(base_dt.timestamp() * 1000), 100000, 100100, 99900, 100050, 1)
        liq = Liquidation(
            _id="s-1000",
            amount=5000.0,
            direction=SHORT,
            time=int(base_dt.timestamp()),
            nr_of_liquidations=1,
            candle=liq_candle,
            on_liquidation_days=True,
        )

        # Case 1: exactly 1 candle before entry => canceled (matches v1)
        p1 = PositionToOpen(
            _id="s-1000",
            liquidation=liq,
            candles_before_confirmation=0,
            long_above=100400.0,
            long_tp=6.3,
            long_sl=1.54,
            long_weight=1.0,
            short_below=None,
            short_tp=None,
            short_sl=None,
            short_weight=None,
            cancel_above=None,
            cancel_below=99600.0,
        )
        ex.positions_to_open.append(p1)
        # first_candle_after_confirmation = 10:05; eval_now = 10:10 => 1 candle
        trigger_candle = Candle(int(base_dt.timestamp() * 1000), 100000, 100600, 99900, 100500, 1)
        await ex.handle_position_to_open(p1, trigger_candle, base_dt + timedelta(minutes=10))
        self.assertEqual(ex.active_entry_count, 0)
        self.assertTrue(any("Forbidden entry candle count (1)" in m for dm in notifier.queue for m in dm.messages))

        # Case 2: 24h + 5m after first_candle_after_confirmation => 289 candles (MUST NOT wrap to 1!)
        p2 = PositionToOpen(
            _id="s-24h",
            liquidation=liq,
            candles_before_confirmation=0,
            long_above=100400.0,
            long_tp=6.3,
            long_sl=1.54,
            long_weight=1.0,
            short_below=None,
            short_tp=None,
            short_sl=None,
            short_weight=None,
            cancel_above=None,
            cancel_below=99600.0,
        )
        ex.positions_to_open.append(p2)
        with patch.object(ex, "_spawn_entry_task") as spawn_mock:
            await ex.handle_position_to_open(
                p2,
                trigger_candle,
                base_dt + timedelta(hours=24, minutes=10),
            )
            spawn_mock.assert_called_once()
            _, kwargs = spawn_mock.call_args
            expected_amt = max(round(5.0 * 1.0 / 1.54, 1), 0.1)
            self.assertEqual(kwargs["amount"], expected_amt)
            self.assertEqual(kwargs["direction"], LONG)

    async def test_position_sizing_fixed_risk_percentage_and_error_retention(self):
        # Fixed risk formula
        _, _, _, fake, ex = self._make_exchange(
            use_fixed_risk=True, fixed_risk_ex_fees=50.0, leverage=10
        )
        fake.tickers = [{"bid": 100000.0, "ask": 100000.0, "last": 100000.0}]
        await ex.set_position_sizes()
        # usdt_size = 50 * (1/10 * 100) = 500; size = round(500 / 100000 * 10 * 1000, 1) = 50.0
        self.assertEqual(ex.position_size, 50.0)

        # Transient ticker error keeps 50.0 instead of overwriting to 0.1
        fake.ticker_side_effect = AsyncMock(side_effect=RuntimeError("VPN drop"))
        await ex.set_position_sizes()
        self.assertEqual(ex.position_size, 50.0)

        # Percentage formula
        _, _, _, fake2, ex2 = self._make_exchange(
            use_fixed_risk=False, position_percentage=1.0, leverage=10
        )
        fake2.balance = {"USDT": {"total": 2000.0}}
        fake2.tickers = [{"bid": 100000.0, "ask": 100000.0, "last": 100000.0}]
        await ex2.set_position_sizes()
        # usdt_size = 2000 / 10 * 1.0 = 200; size = round(200 / 100000 * 10 * 1000, 1) = 20.0
        self.assertEqual(ex2.position_size, 20.0)

        # Transient balance error keeps 20.0
        fake2.balance_side_effect = RuntimeError("timeout")
        await ex2.set_position_sizes()
        self.assertEqual(ex2.position_size, 20.0)

    async def test_state_persistence_round_trip(self):
        cfg, notifier, liq_set, fake, ex = self._make_exchange()
        base_dt = datetime(2026, 3, 2, 12, 0, 0)
        liq_candle = Candle(int(base_dt.timestamp() * 1000), 100, 102, 99, 101, 5.0)
        liq = Liquidation(
            _id="l-1200",
            amount=3500.0,
            direction=LONG,
            time=int(base_dt.timestamp()),
            nr_of_liquidations=3,
            candle=liq_candle,
            on_liquidation_days=True,
        )
        pos = PositionToOpen(
            _id="l-1200",
            liquidation=liq,
            candles_before_confirmation=1,
            long_above=None,
            long_tp=None,
            long_sl=None,
            long_weight=None,
            short_below=99600.0,
            short_tp=6.3,
            short_sl=1.54,
            short_weight=0.8,
            cancel_above=100400.0,
            cancel_below=None,
        )
        liq_set.liquidations.append(liq)
        ex.positions_to_open.append(pos)
        ex._save_state()

        # Reload into fresh Exchange instance
        liq_set2 = LiquidationSet(liquidations=[])
        ex2 = Exchange(cfg, liq_set2, notifier, exchange_client=fake)
        ex2._load_state()
        self.assertEqual(len(liq_set2.liquidations), 1)
        self.assertEqual(liq_set2.liquidations[0]._id, "l-1200")
        self.assertEqual(len(ex2.positions_to_open), 1)
        self.assertEqual(ex2.positions_to_open[0].short_below, 99600.0)


class LimitChaseExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _make_exchange(self, **cfg_overrides):
        cfg = make_config(self.state_dir, **cfg_overrides)
        notifier = DiscordNotifier(cfg)
        liq_set = LiquidationSet(liquidations=[])
        fake = FakeCCXT()
        ex = Exchange(cfg, liq_set, notifier, exchange_client=fake)
        return cfg, notifier, fake, ex

    async def test_immediate_maker_fill_uses_post_only_and_avg_fill_tp(self):
        cfg, notifier, fake, ex = self._make_exchange()
        fake.tickers = [{"bid": 100000.0, "ask": 100001.0, "last": 100000.0}]

        def create_side_effect(symbol, type, side, amount, price, params):
            oid = str(fake._next_id)
            fake._next_id += 1
            rec = {"id": oid, "type": type, "side": side, "amount": amount, "price": price, "params": params}
            fake.created_orders.append(rec)
            if oid == "1":
                # Fill immediately in closed_orders + create TPSL SL coverage
                fake.closed_orders.append(
                    {"id": "1", "status": "closed", "filled": 2.0, "average": 100000.0}
                )
                fake.tpsl_orders.append(
                    {"id": "sl-1", "info": {"positionSide": "long", "size": "2.0"}}
                )
            return rec

        fake.create_order_side_effect = create_side_effect

        with patch("exchange.ORDER_RETRY_DELAY_SEC", 0.01):
            result = await ex._limit_chase_entry(
                setup_id="s-1000",
                direction=LONG,
                amount=2.0,
                stoploss_percentage=1.5,
                takeprofit_percentage=6.0,
            )

        self.assertTrue(result.success)
        self.assertEqual(result.execution_label, "Maker Limit")
        self.assertEqual(result.maker_amount, 2.0)
        self.assertEqual(result.taker_amount, 0.0)

        entry_order = fake.created_orders[0]
        self.assertEqual(entry_order["type"], "limit")
        self.assertEqual(entry_order["params"]["orderType"], "post_only")
        self.assertNotIn("postOnly", entry_order["params"])
        self.assertIn("stopLoss", entry_order["params"])

        tp_order = fake.created_orders[1]
        self.assertEqual(tp_order["type"], "limit")
        self.assertEqual(tp_order["side"], "sell")
        self.assertEqual(tp_order["amount"], 2.0)
        self.assertEqual(tp_order["price"], 106000.0)
        self.assertTrue(tp_order["params"]["reduceOnly"])

        trade_msgs = [dm for dm in notifier.queue if dm.channel_id == cfg.discord_channel_trades_id]
        self.assertEqual(len(trade_msgs), 1)
        self.assertIn("```yaml", trade_msgs[0].messages[0])
        self.assertIn("Maker Limit", trade_msgs[0].messages[0])

    async def test_multi_step_chase_requotes_when_bid_moves_up(self):
        _, _, fake, ex = self._make_exchange(limit_chase_timeout_sec=1.5, limit_chase_interval_sec=0.02)
        # Initial quote 100000, moves to 100020 (within 0.20% slippage cap)
        fake.tickers = [
            {"bid": 100000.0, "ask": 100001.0, "last": 100000.5},  # trigger
            {"bid": 100000.0, "ask": 100001.0, "last": 100000.5},  # place #1 @ 100000
            {"bid": 100020.0, "ask": 100021.0, "last": 100020.5},  # check move -> cancel #1
            {"bid": 100020.0, "ask": 100021.0, "last": 100020.5},  # place #2 @ 100020
        ]

        def create_side_effect(symbol, type, side, amount, price, params):
            oid = str(fake._next_id)
            fake._next_id += 1
            rec = {"id": oid, "type": type, "side": side, "amount": amount, "price": price, "params": params}
            fake.created_orders.append(rec)
            if oid == "1":
                fake.open_orders = [{"id": "1", "filled": 0.0, "average": 0.0, "price": price}]
            elif oid == "2":
                fake.closed_orders.append({"id": "2", "status": "closed", "filled": amount, "average": 100020.0})
                fake.tpsl_orders.append({"id": "sl-2", "info": {"positionSide": "long", "size": str(amount)}})
            return rec

        def cancel_side_effect(order_id, symbol, params):
            fake.open_orders = []
            fake.closed_orders.append({"id": order_id, "status": "canceled", "filled": 0.0, "average": 0.0})

        fake.create_order_side_effect = create_side_effect
        fake.cancel_order_side_effect = cancel_side_effect

        with patch("exchange.POST_CANCEL_SETTLE_SEC", 0.01):
            result = await ex._limit_chase_entry("s-chase", LONG, 1.0, 1.5, 6.0)

        self.assertTrue(result.success)
        self.assertEqual(fake.canceled_orders, ["1"])
        self.assertEqual(fake.created_orders[0]["price"], 100000.0)
        self.assertEqual(fake.created_orders[1]["price"], 100020.0)
        self.assertEqual(result.avg_price, 100020.0)
        self.assertEqual(result.execution_label, "Maker Limit")

    async def test_partial_fill_plus_market_fallback_no_double_sizing_and_backup_sl(self):
        cfg, notifier, fake, ex = self._make_exchange(
            limit_chase_timeout_sec=0.15, limit_chase_interval_sec=0.04
        )
        fake.tickers = [{"bid": 100000.0, "ask": 100010.0, "last": 100005.0}]

        def create_side_effect(symbol, type, side, amount, price, params):
            oid = str(fake._next_id)
            fake._next_id += 1
            rec = {"id": oid, "type": type, "side": side, "amount": amount, "price": price, "params": params}
            fake.created_orders.append(rec)
            if oid == "1":
                fake.open_orders = [{"id": "1", "filled": 0.6, "average": 100000.0, "price": 100000.0}]
            elif params.get("tpsl") and "stopLossPrice" in params:
                fake.tpsl_orders.append(
                    {
                        "id": f"tpsl-{oid}",
                        "info": {
                            "positionSide": params.get("positionSide", "long"),
                            "size": str(amount),
                            "slTriggerPrice": str(params["stopLossPrice"]),
                        },
                    }
                )
            elif type == "market" and "stopLossPrice" not in params:
                # Market fallback must be ONLY 0.4 remaining contracts!
                rec["filled"] = amount
                rec["average"] = 100010.0
                # Simulate NO TPSL created for partial/fallback to verify native TPSL SL kicks in
            return rec

        def cancel_side_effect(order_id, symbol, params):
            fake.open_orders = []
            fake.closed_orders.append({"id": order_id, "status": "canceled", "filled": 0.6, "average": 100000.0})

        fake.create_order_side_effect = create_side_effect
        fake.cancel_order_side_effect = cancel_side_effect

        with patch("exchange.POST_CANCEL_SETTLE_SEC", 0.01), patch(
            "exchange.SL_SETTLE_DELAY_SEC", 0.01
        ), patch("exchange.ORDER_RETRY_DELAY_SEC", 0.01):
            result = await ex._limit_chase_entry("s-part", LONG, 1.0, 1.0, 5.0)

        self.assertTrue(result.success)
        # Verify market fallback ordered ONLY 0.4 remaining
        mkt_orders = [o for o in fake.created_orders if o["type"] == "market" and "stopLossPrice" not in o["params"]]
        self.assertEqual(len(mkt_orders), 1)
        self.assertAlmostEqual(mkt_orders[0]["amount"], 0.4, places=5)

        # Weighted avg fill: 0.6 * 100000 + 0.4 * 100010 = 100004.0
        self.assertEqual(result.avg_price, 100004.0)
        self.assertEqual(result.filled_amount, 1.0)
        self.assertEqual(result.execution_label, "Partial Maker (60%) + Market")

        # Native TPSL SLs cover full 1.0: immediate 0.6 on partial cancel + 0.4 backup
        sl_orders = [o for o in fake.created_orders if "stopLossPrice" in o["params"]]
        self.assertEqual(len(sl_orders), 2)
        for slo in sl_orders:
            self.assertTrue(slo["params"].get("tpsl"))
            self.assertTrue(slo["params"].get("hedged"))
            self.assertEqual(slo["params"].get("positionSide"), "long")
            self.assertTrue(slo["params"].get("reduceOnly"))
        self.assertAlmostEqual(sum(o["amount"] for o in sl_orders), 1.0, places=5)
        self.assertAlmostEqual(sl_orders[0]["amount"], 0.6, places=5)
        self.assertAlmostEqual(sl_orders[1]["amount"], 0.4, places=5)
        self.assertEqual(sl_orders[1]["params"]["stopLossPrice"], round(100004.0 * 0.99, 1))

        # TP placed from actual weighted avg fill price
        tp_orders = [o for o in fake.created_orders if o["params"].get("reduceOnly") and o["type"] == "limit"]
        self.assertEqual(len(tp_orders), 1)
        self.assertEqual(tp_orders[0]["price"], round(100004.0 * 1.05, 1))

    async def test_concurrent_limit_chases_with_partial_fills_get_full_sl_coverage(self):
        _, _, fake, ex = self._make_exchange(
            limit_chase_timeout_sec=0.25, limit_chase_interval_sec=0.04
        )
        fake.tickers = [
            {"bid": 49279.0, "ask": 49280.0, "last": 49279.5},  # s1 trigger
            {"bid": 49279.0, "ask": 49280.0, "last": 49279.5},  # s2 trigger
            {"bid": 49279.0, "ask": 49280.0, "last": 49279.5},  # s1 place 34.1
            {"bid": 49279.0, "ask": 49280.0, "last": 49279.5},  # s2 place 34.1
            {"bid": 49285.0, "ask": 49286.0, "last": 49285.5},  # bid moves -> cancel both
        ]
        # Exact scenario from screenshot: 68.2 total LONG open (34.1 + 34.1)
        fake.positions = [
            {"info": {"positionSide": "long", "positions": "68.2", "averagePrice": "49279.2"}}
        ]
        order_roles = {}

        def create_side_effect(symbol, type, side, amount, price, params):
            oid = str(fake._next_id)
            fake._next_id += 1
            rec = {"id": oid, "type": type, "side": side, "amount": amount, "price": price, "params": params}
            fake.created_orders.append(rec)
            if params.get("tpsl") and "stopLossPrice" in params:
                fake.tpsl_orders.append(
                    {
                        "id": f"tpsl-{oid}",
                        "info": {
                            "positionSide": params["positionSide"],
                            "size": str(amount),
                            "slTriggerPrice": str(params["stopLossPrice"]),
                        },
                    }
                )
            elif params.get("orderType") == "post_only":
                if abs(amount - 34.1) < 0.01:
                    role = "s1_p1" if "s1_p1" not in order_roles.values() else "s2_p1"
                    order_roles[oid] = role
                    partial = 20.5 if role == "s1_p1" else 11.0
                    fake.open_orders.append({"id": oid, "filled": partial, "average": 49279.0, "price": price})
                else:
                    # Final legs fill completely AND attach BloFin TPSL SL
                    fake.closed_orders.append({"id": oid, "status": "closed", "filled": amount, "average": price})
                    fake.tpsl_orders.append(
                        {
                            "id": f"att-{oid}",
                            "info": {
                                "positionSide": "long",
                                "size": str(amount),
                                "slTriggerPrice": str(params["stopLoss"]["triggerPrice"]),
                            },
                        }
                    )
            return rec

        def cancel_side_effect(order_id, symbol, params):
            role = order_roles.get(order_id)
            partial = 20.5 if role == "s1_p1" else 11.0
            fake.open_orders = [o for o in fake.open_orders if o["id"] != order_id]
            fake.closed_orders.append({"id": order_id, "status": "canceled", "filled": partial, "average": 49279.0})

        fake.create_order_side_effect = create_side_effect
        fake.cancel_order_side_effect = cancel_side_effect

        with patch("exchange.POST_CANCEL_SETTLE_SEC", 0.01), patch(
            "exchange.SL_SETTLE_DELAY_SEC", 0.01
        ), patch("exchange.ORDER_RETRY_DELAY_SEC", 0.01):
            r1, r2 = await asyncio.gather(
                ex._limit_chase_entry("s1", LONG, 34.1, 0.9, 2.9),
                ex._limit_chase_entry("s2", LONG, 34.1, 0.9, 2.9),
            )

        self.assertTrue(r1.success and r2.success)
        total_sl = sum(float(o["info"]["size"]) for o in fake.tpsl_orders)
        self.assertAlmostEqual(total_sl, 68.2, places=3)
        native_sls = [o for o in fake.created_orders if "stopLossPrice" in o["params"]]
        self.assertTrue(all(o["params"].get("tpsl") is True for o in native_sls))
        self.assertAlmostEqual(sum(o["amount"] for o in native_sls), 31.5, places=3)

    async def test_concurrent_chases_exchange_truth_catches_dropped_attached_sl(self):
        _, _, fake, ex = self._make_exchange(
            limit_chase_timeout_sec=0.25, limit_chase_interval_sec=0.04
        )
        fake.tickers = [{"bid": 49279.0, "ask": 49280.0, "last": 49279.5}]
        # 68.2 open, only 13.6 + 23.1 = 36.7 attached SLs exist initially
        fake.positions = [
            {"info": {"positionSide": "long", "positions": "68.2", "averagePrice": "49279.2"}}
        ]
        fake.tpsl_orders = [
            {"id": "att-1", "info": {"positionSide": "long", "size": "13.6", "slTriggerPrice": "48848.6"}},
            {"id": "att-2", "info": {"positionSide": "long", "size": "23.1", "slTriggerPrice": "48846.4"}},
        ]

        def create_side_effect(symbol, type, side, amount, price, params):
            oid = str(fake._next_id)
            fake._next_id += 1
            rec = {"id": oid, "type": type, "side": side, "amount": amount, "price": price, "params": params}
            fake.created_orders.append(rec)
            if params.get("tpsl") and "stopLossPrice" in params:
                fake.tpsl_orders.append(
                    {
                        "id": f"tpsl-{oid}",
                        "info": {
                            "positionSide": params["positionSide"],
                            "size": str(amount),
                            "slTriggerPrice": str(params["stopLossPrice"]),
                        },
                    }
                )
            elif params.get("orderType") == "post_only":
                fake.closed_orders.append({"id": oid, "status": "closed", "filled": amount, "average": price})
            return rec

        fake.create_order_side_effect = create_side_effect

        with patch("exchange.SL_SETTLE_DELAY_SEC", 0.01), patch(
            "exchange.ORDER_RETRY_DELAY_SEC", 0.01
        ):
            r1, r2 = await asyncio.gather(
                ex._limit_chase_entry("s1", LONG, 34.1, 0.9, 2.9),
                ex._limit_chase_entry("s2", LONG, 34.1, 0.9, 2.9),
            )

        self.assertTrue(r1.success and r2.success)
        backup_sls = [o for o in fake.created_orders if "stopLossPrice" in o["params"]]
        self.assertEqual(len(backup_sls), 1)
        self.assertTrue(backup_sls[0]["params"].get("tpsl"))
        self.assertAlmostEqual(backup_sls[0]["amount"], 31.5, places=3)
        total_sl = sum(float(o["info"]["size"]) for o in fake.tpsl_orders)
        self.assertAlmostEqual(total_sl, 68.2, places=3)

    async def test_sl_watchdog_detects_and_repairs_unprotected_position(self):
        cfg, notifier, fake, ex = self._make_exchange(
            enable_sl_watchdog=True, sl_watchdog_fallback_pct=1.5
        )
        fake.tickers = [{"bid": 49279.0, "ask": 49280.0, "last": 49279.5}]
        fake.positions = [
            {
                "info": {
                    "positionSide": "long",
                    "positions": "68.2",
                    "averagePrice": "49279.2",
                    "liquidationPrice": "44511.5",
                }
            }
        ]
        fake.tpsl_orders = [
            {"id": "att-1", "info": {"positionSide": "long", "size": "13.6", "slTriggerPrice": "48848.6"}},
            {"id": "att-2", "info": {"positionSide": "long", "size": "23.1", "slTriggerPrice": "48846.4"}},
        ]

        def create_side_effect(symbol, type, side, amount, price, params):
            oid = str(fake._next_id)
            fake._next_id += 1
            rec = {"id": oid, "type": type, "side": side, "amount": amount, "price": price, "params": params}
            fake.created_orders.append(rec)
            if params.get("tpsl") and "stopLossPrice" in params:
                fake.tpsl_orders.append(
                    {
                        "id": f"wd-{oid}",
                        "info": {
                            "positionSide": params["positionSide"],
                            "size": str(amount),
                            "slTriggerPrice": str(params["stopLossPrice"]),
                        },
                    }
                )
            return rec

        fake.create_order_side_effect = create_side_effect

        await ex.get_open_positions()

        wd_sls = [o for o in fake.created_orders if "stopLossPrice" in o["params"]]
        self.assertEqual(len(wd_sls), 1)
        self.assertTrue(wd_sls[0]["params"].get("tpsl"))
        self.assertTrue(wd_sls[0]["params"].get("hedged"))
        self.assertEqual(wd_sls[0]["params"].get("positionSide"), "long")
        self.assertAlmostEqual(wd_sls[0]["amount"], 31.5, places=3)
        self.assertLess(wd_sls[0]["params"]["stopLossPrice"], 49279.0)

        hb_msgs = [m for dm in notifier.queue if dm.channel_id == cfg.discord_channel_heartbeat_id for m in dm.messages]
        self.assertTrue(any("URGENT SL Watchdog" in m for m in hb_msgs))

        # Re-running watchdog once fully covered must NOT place a duplicate SL
        await ex.get_open_positions()
        self.assertEqual(len([o for o in fake.created_orders if "stopLossPrice" in o["params"]]), 1)

    async def test_post_only_rejection_recovers_and_fills(self):
        _, _, fake, ex = self._make_exchange(limit_chase_timeout_sec=2.0, limit_chase_interval_sec=0.02)
        fake.tickers = [{"bid": 100000.0, "ask": 100001.0, "last": 100000.0}]
        attempts = {"n": 0}

        def create_side_effect(symbol, type, side, amount, price, params):
            if params.get("orderType") == "post_only":
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise Exception("post_only order would execute as taker immediately")
                fake.closed_orders.append({"id": "2", "status": "closed", "filled": amount, "average": price})
                fake.tpsl_orders.append({"id": "sl-2", "info": {"positionSide": "long", "size": str(amount)}})
                return {"id": "2"}
            return {"id": "3"}

        fake.create_order_side_effect = create_side_effect
        result = await ex._limit_chase_entry("s-po", LONG, 1.0, 1.0, 3.0)
        self.assertTrue(result.success)
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(result.execution_label, "Maker Limit")

    async def test_slippage_cap_breaks_to_fallback(self):
        _, _, fake, ex = self._make_exchange(
            limit_chase_max_slippage_pct=0.10,
            limit_chase_market_fallback=True,
            limit_chase_timeout_sec=5.0,
        )
        # Trigger bid=100000, next bid=100250 (+0.25% > 0.10% cap)
        fake.tickers = [
            {"bid": 100000.0, "ask": 100001.0, "last": 100000.0},
            {"bid": 100250.0, "ask": 100255.0, "last": 100252.0},
            {"bid": 100250.0, "ask": 100255.0, "last": 100252.0},
        ]
        result = await ex._limit_chase_entry("s-slip", LONG, 1.0, 1.0, 4.0)
        self.assertTrue(result.success)
        self.assertEqual(result.execution_label, "Market Fallback")
        # No post_only order was placed after slippage cap hit
        post_only_orders = [o for o in fake.created_orders if o["params"].get("orderType") == "post_only"]
        self.assertEqual(len(post_only_orders), 0)

    async def test_timeout_without_fallback_posts_no_trade_alert(self):
        cfg, notifier, fake, ex = self._make_exchange(
            limit_chase_timeout_sec=0.12,
            limit_chase_interval_sec=0.05,
            limit_chase_market_fallback=False,
        )
        fake.tickers = [{"bid": 100000.0, "ask": 100001.0, "last": 100000.5}]

        def create_side_effect(symbol, type, side, amount, price, params):
            fake.open_orders = [{"id": "1", "filled": 0.0, "average": 0.0, "price": price}]
            return {"id": "1"}

        def cancel_side_effect(order_id, symbol, params):
            fake.open_orders = []
            fake.closed_orders.append({"id": order_id, "status": "canceled", "filled": 0.0, "average": 0.0})

        fake.create_order_side_effect = create_side_effect
        fake.cancel_order_side_effect = cancel_side_effect

        with patch("exchange.POST_CANCEL_SETTLE_SEC", 0.01):
            result = await ex._limit_chase_entry("s-nofb", LONG, 1.0, 1.0, 4.0)

        self.assertFalse(result.success)
        trade_msgs = [dm for dm in notifier.queue if dm.channel_id == cfg.discord_channel_trades_id]
        waiting_msgs = [dm for dm in notifier.queue if dm.channel_id == cfg.discord_channel_waiting_id]
        self.assertEqual(len(trade_msgs), 0)
        self.assertEqual(len(waiting_msgs), 1)
        self.assertIn("Unfilled / Expired", waiting_msgs[0].messages[0])

    async def test_market_entry_failure_posts_no_fake_trade(self):
        cfg, notifier, fake, ex = self._make_exchange(entry_order_type="market")
        fake.create_order_side_effect = RuntimeError("insufficient margin")
        result = await ex._market_entry("s-fail", SHORT, 1.0, 1.5, 6.0)
        self.assertFalse(result.success)
        trade_msgs = [dm for dm in notifier.queue if dm.channel_id == cfg.discord_channel_trades_id]
        heartbeat_msgs = [dm for dm in notifier.queue if dm.channel_id == cfg.discord_channel_heartbeat_id]
        self.assertEqual(len(trade_msgs), 0)
        self.assertEqual(len(heartbeat_msgs), 1)

    async def test_run_loop_is_non_blocking_during_slow_entry(self):
        _, _, fake, ex = self._make_exchange()
        ex._position_size = 5.0
        base_dt = datetime(2026, 3, 2, 10, 0, 0)
        liq_candle = Candle(int(base_dt.timestamp() * 1000), 100000, 100100, 99900, 100050, 1)
        liq = Liquidation("s-async", 5000.0, SHORT, int(base_dt.timestamp()), 1, liq_candle, True)
        p = PositionToOpen(
            _id="s-async",
            liquidation=liq,
            candles_before_confirmation=0,
            long_above=100400.0,
            long_tp=6.0,
            long_sl=1.5,
            long_weight=1.0,
            short_below=None,
            short_tp=None,
            short_sl=None,
            short_weight=None,
            cancel_above=None,
            cancel_below=99600.0,
        )
        ex.positions_to_open.append(p)

        async def slow_chase(**kwargs):
            await asyncio.sleep(0.5)
            return None

        trigger_candle = Candle(int(base_dt.timestamp() * 1000), 100000, 100600, 99900, 100500, 1)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        with patch.object(ex, "_limit_chase_entry", side_effect=slow_chase):
            await ex.run_loop(trigger_candle, base_dt + timedelta(minutes=20))
            elapsed = loop.time() - t0
            self.assertLess(elapsed, 0.2)
            self.assertEqual(ex.active_entry_count, 1)
            await ex.close()


class ScannerAndDiscordTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    async def test_refresh_symbols_updates_without_stale_cache_and_chunks_over_20(self):
        cfg = make_config(self.state_dir)
        notifier = DiscordNotifier(cfg)
        liq_set = LiquidationSet(liquidations=[])
        scanner = CoinalyzeScanner(cfg, liq_set, notifier)

        first_markets = [{"symbol": f"BTCUSD_{i}.A"} for i in range(1, 3)]
        second_markets = [{"symbol": f"BTCUSD_{i}.A"} for i in range(1, 26)]  # 25 markets -> 2 chunks
        state = {"step": 0}

        def handler(url, params):
            if "future-markets" in url:
                state["step"] += 1
                return first_markets if state["step"] == 1 else second_markets
            # liquidation-history: include exact match and non-matching timestamp
            syms = params["symbols"].split(",")
            return [
                {
                    "symbol": syms[0],
                    "history": [
                        {"t": params["from"] - 300, "l": 99999, "s": 0},  # stale bar, must be ignored
                        {"t": params["from"], "l": 2500, "s": 0},
                    ],
                }
            ]

        fake_session = FakeAiohttpSession(handler)
        scanner._session = fake_session

        await scanner.refresh_symbols()
        self.assertEqual(len(scanner.symbols), 2)

        await scanner.refresh_symbols()
        self.assertEqual(len(scanner.symbols), 25)  # proves @cached_property bug is fixed!

        # Monday 2026-03-02 10:00:00
        candle_dt = datetime(2026, 3, 2, 10, 0, 0)
        candle = Candle(int(candle_dt.timestamp() * 1000), 100, 101, 99, 100.5, 10)
        histories = await scanner.fetch_candle_liquidations(candle)

        liq_calls = [c for c in fake_session.calls if "liquidation-history" in c[0]]
        self.assertEqual(len(liq_calls), 2)  # 20 + 5 chunking
        self.assertEqual(len(liq_calls[0][1]["symbols"].split(",")), 20)
        self.assertEqual(len(liq_calls[1][1]["symbols"].split(",")), 5)
        self.assertEqual(len(histories), 2)

        added = await scanner.handle_liquidation_set(candle, histories)
        self.assertTrue(added)
        self.assertEqual(len(liq_set.liquidations), 1)
        self.assertEqual(liq_set.liquidations[0].amount, 5000.0)
        self.assertEqual(liq_set.liquidations[0].nr_of_liquidations, 2)

    async def test_discord_yaml_order_and_error_throttling(self):
        cfg = make_config(self.state_dir)
        table = get_discord_table({"Setup ID": "l-1000", "Direction": "LONG", "Amount": "$ 5,000"})
        self.assertTrue(table.startswith("```yaml\n"))
        self.assertLess(table.index("Setup ID"), table.index("Direction"))
        self.assertLess(table.index("Direction"), table.index("Amount"))

        notifier = DiscordNotifier(cfg)
        notifier.heartbeat_error("api_err", ["First alert"])
        notifier.heartbeat_error("api_err", ["Suppressed duplicate"])
        self.assertEqual(len(notifier.queue), 1)
        notifier.clear_error("api_err", "BloFin API")
        self.assertEqual(len(notifier.queue), 2)
        self.assertIn("Connection restored: BloFin API", notifier.queue[1].messages[0])


if __name__ == "__main__":
    unittest.main()
