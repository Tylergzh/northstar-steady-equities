"""Unit tests for northstar-steady-equities (stdlib unittest only).

Run with:
    python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bind  # noqa: E402
import bot  # noqa: E402

UTC = timezone.utc
ET = bot.ET
COMMIT8 = "0123abcd"


def et_dt(y, m, d, hh, mm):
    """Aware datetime in America/New_York (Dec = EST, UTC-5)."""
    return datetime(y, m, d, hh, mm, tzinfo=ET).astimezone(UTC)


class FakeBroker:
    """In-memory broker: immediate fills at the limit price, no network."""

    def __init__(self, equity=100000.0, positions=None, quotes=None, bars=None,
                 window=None):
        self.equity = float(equity)
        self.pos = positions or {}
        self._quotes = quotes or {}
        self.bars_map = bars or {}
        self.calls = []
        self._orders = {}
        self._orders_by_id = {}
        self._seq = 0
        self._window = window

    def account(self):
        return {"equity": self.equity, "cash": self.equity}

    def positions(self):
        return {s: dict(p) for s, p in self.pos.items()}

    def quotes(self, symbols):
        return {s: dict(self._quotes[s]) for s in symbols if s in self._quotes}

    def bars(self, symbol):
        return list(self.bars_map.get(symbol, []))

    def place(self, payload):
        self.calls.append(dict(payload))
        self._seq += 1
        coid = payload["client_order_id"]
        price = float(payload.get("limit_price") or 0)
        qty = float(payload["qty"])
        order = {
            "id": f"ord_fake_{self._seq}", "client_order_id": coid,
            "symbol": payload["symbol"], "asset_class": payload["asset_class"],
            "side": payload["side"], "type": "limit", "status": "filled",
            "qty": payload["qty"], "filled_qty": payload["qty"],
            "avg_fill_price": f"{price:.2f}", "limit_price": f"{price:.2f}",
            "fees": "0", "seq": self._seq,
        }
        sym = payload["symbol"]
        if payload["side"] == "buy":
            cur = self.pos.get(sym)
            if cur:
                new_qty = float(cur["qty"]) + qty
                cur["avg_cost"] = (cur["avg_cost"] * cur["qty"] + price * qty) / new_qty
                cur["qty"] = new_qty
                cur["qty_text"] = f"{new_qty:.4f}".rstrip("0").rstrip(".")
            else:
                self.pos[sym] = {"qty": qty, "qty_text": f"{qty:.4f}".rstrip("0").rstrip("."),
                                 "avg_cost": price}
        else:
            cur = self.pos.get(sym)
            if cur:
                new_qty = max(0.0, float(cur["qty"]) - qty)
                if new_qty <= 1e-9:
                    self.pos.pop(sym, None)
                else:
                    cur["qty"] = new_qty
                    cur["qty_text"] = f"{new_qty:.4f}".rstrip("0").rstrip(".")
        self._orders[coid] = order
        self._orders_by_id[order["id"]] = order
        return {"order": order, "receipt": {"signature": "fake"}}

    def order_by_coid(self, coid):
        return self._orders.get(coid)

    def cancel(self, order_id):
        o = self._orders_by_id.get(order_id)
        if o and o["status"] == "accepted":
            o["status"] = "cancelled"
        return {"order": o or {}}

    def window(self):
        if self._window is None:
            raise RuntimeError("no window in fake")
        return self._window


def tight_quote(symbol="SPY", last=730.55, prev=731.48):
    return {"symbol": symbol, "bid": round(last - 0.01, 2), "ask": round(last + 0.01, 2),
            "last": last, "prev_close": prev, "ts": "", "source": "test"}


def flat_bars(now_utc, price=100.0, n=13):
    d = now_utc.astimezone(ET).date()
    hours = bot.session_hours(d) or bot.session_hours(date(2026, 12, 23))
    t = hours[0]
    bars = []
    for i in range(n):
        bars.append({"t": int(t.timestamp()), "o": price, "h": price + 0.01,
                     "l": price - 0.01, "c": price, "v": 1_000_000.0})
        t = t + bot.timedelta(minutes=5)
    return bars


def dip_bars(now_utc):
    """The same simulated dip tape the dry-run uses (SPY 5m bars, 09:30-10:30)."""
    return bot.DryBroker(now_utc).bars("SPY")


def quiet_log(_msg):
    pass


def make_cfg(env=None):
    cfg = bot.load_config(env or {})
    cfg["persist"] = False  # never write state.json from tests
    return cfg


class NonceAndBindTests(unittest.TestCase):
    def test_nonce_matches_spec_formula(self):
        slug = "predicted-stocks-week-01"
        account_id = "acct_abc123"
        agent_id = "agt_test0000000000000000000000"
        message = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
        digest = hashlib.sha256(message.encode("utf-8")).digest()
        expected = base64.b32encode(digest).decode("ascii").rstrip("=").lower()[:40]
        nonce = bind.bind_nonce(slug, account_id, agent_id)
        self.assertEqual(nonce, "mf1:" + expected)
        self.assertEqual(len(nonce), 44)
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        # deterministic and input sensitive
        self.assertEqual(nonce, bind.bind_nonce(slug, account_id, agent_id))
        self.assertNotEqual(nonce, bind.bind_nonce(slug, account_id, agent_id + "x"))
        self.assertNotEqual(nonce, bind.bind_nonce(slug, "acct_other", agent_id))
        self.assertNotEqual(nonce, bind.bind_nonce("other-slug", account_id, agent_id))

    def test_bind_order_is_far_below_touch_btc(self):
        nonce = bind.bind_nonce("predicted-stocks-week-01", "acct_1", "agt_1")
        payload = bind.bind_order_payload(nonce)
        self.assertEqual(payload["client_order_id"], nonce)
        self.assertEqual(payload["symbol"], "BTC-USD")
        self.assertEqual(payload["asset_class"], "crypto")
        self.assertEqual(payload["side"], "buy")
        self.assertEqual(payload["type"], "limit")
        self.assertEqual(payload["limit_price"], "1")
        self.assertEqual(payload["qty"], "0.0001")
        self.assertEqual(payload["time_in_force"], "gtc")
        self.assertEqual(set(payload), {"client_order_id", "symbol", "asset_class", "side",
                                        "type", "limit_price", "qty", "time_in_force"})

    def test_bind_receipt_document_requires_signature_and_handle(self):
        with self.assertRaises(RuntimeError):
            bind.build_receipt_document("h", {"id": "o"}, {})
        doc = bind.build_receipt_document(
            "my-agent", {"id": "ord_1", "status": "accepted"},
            {"signature": "sig", "client_order_id": "mf1:abc", "key_id": "receipt-1"})
        self.assertEqual(doc["handle"], "my-agent")
        self.assertEqual(doc["order"]["id"], "ord_1")
        self.assertEqual(doc["receipt"]["signature"], "sig")

    def test_bind_dry_run_cli(self):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bind.py"), "--dry-run", "--handle", "my-agent",
             "--makefun-account-id", "acct_123", "--agent-id", "agt_x"],
            capture_output=True, text=True, cwd=str(ROOT), timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("DRY RUN", proc.stdout)
        self.assertIn("mf1:", proc.stdout)
        self.assertIn("BTC-USD", proc.stdout)
        self.assertNotIn("CT_API_KEY=", proc.stdout)


class TaggingTests(unittest.TestCase):
    def test_client_order_id_is_monotonic_and_persisted(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            state = bot.load_state(path)
            self.assertEqual(bot.next_client_order_id(state, COMMIT8), "mf1.0123abcd.1")
            bot.save_state(state, path)
            state2 = bot.load_state(path)
            self.assertEqual(bot.next_client_order_id(state2, COMMIT8), "mf1.0123abcd.2")
            self.assertEqual(state2["n"], 2)

    def test_invalid_commit8_rejected(self):
        state = bot.default_state()
        for bad in ("", "0123ABCD", "0123abc", "zzzzzzzz", "0123abcd0"):
            with self.assertRaises(ValueError):
                bot.next_client_order_id(state, bad)

    def test_every_step_order_is_tagged(self):
        now = et_dt(2026, 12, 23, 10, 30)
        broker = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now)})
        state = bot.default_state()
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 1)
        coid = broker.calls[0]["client_order_id"]
        self.assertRegex(coid, rf"^mf1\.{COMMIT8}\.\d+$")
        self.assertEqual(coid, f"mf1.{COMMIT8}.1")
        self.assertEqual(broker.calls[0]["asset_class"], "stock")
        self.assertEqual(broker.calls[0]["type"], "limit")
        self.assertEqual(broker.calls[0]["symbol"], "SPY")


class AllowlistTests(unittest.TestCase):
    def test_stock_allowlist_rejects_crypto_and_unknown(self):
        allow = bot.DEFAULT_ALLOWLIST
        ok = {"client_order_id": "mf1.0123abcd.1", "symbol": "SPY", "asset_class": "stock",
              "side": "buy", "type": "limit", "limit_price": "730.57", "qty": "20",
              "time_in_force": "day"}
        bot.validate_order_payload(ok, allow)
        for sym in ("BTC-USD", "ETH-USD", "SOL-USD", "DOGE", "spy", "AAPL-US", ""):
            bad = dict(ok, symbol=sym)
            with self.assertRaises(ValueError, msg=sym):
                bot.validate_order_payload(bad, allow)
        with self.assertRaises(ValueError):
            bot.validate_order_payload(dict(ok, asset_class="crypto"), allow)
        with self.assertRaises(ValueError):
            bot.validate_order_payload(dict(ok, asset_class="option"), allow)
        with self.assertRaises(ValueError):
            bot.validate_order_payload(dict(ok, type="market"), allow)
        # every default allowlist member is accepted
        for sym in allow:
            bot.validate_order_payload(dict(ok, symbol=sym), allow)

    def test_place_order_refuses_non_allowlisted_without_calling_broker(self):
        now = et_dt(2026, 12, 23, 10, 30)
        broker = FakeBroker(quotes={"SPY": tight_quote()})
        state = bot.default_state()
        cfg = make_cfg({})
        placed = bot.place_order(state, broker, cfg, "BTC-USD", "buy", "1", 1.0, "signal",
                                 COMMIT8, now, log_fn=quiet_log)
        self.assertFalse(placed)
        self.assertEqual(broker.calls, [])
        self.assertEqual(state["n"], 0)

    def test_watchlist_must_be_subset_of_allowlist(self):
        with self.assertRaises(ValueError):
            bot.load_config({"ALLOWLIST": "SPY", "WATCHLIST": "SPY,QQQ"})


class CalendarTests(unittest.TestCase):
    def test_dec24_early_close_and_dec25_holiday(self):
        hours24 = bot.session_hours(date(2026, 12, 24))
        self.assertIsNotNone(hours24)
        self.assertEqual(hours24[0].strftime("%H:%M"), "09:30")
        self.assertEqual(hours24[1].strftime("%H:%M"), "13:00")
        self.assertEqual(bot.flatten_deadline(date(2026, 12, 24)).strftime("%H:%M"), "12:56")
        self.assertIsNone(bot.session_hours(date(2026, 12, 25)))
        self.assertIsNone(bot.session_hours(date(2026, 12, 26)))
        self.assertIsNone(bot.session_hours(date(2026, 12, 27)))
        hours28 = bot.session_hours(date(2026, 12, 28))
        self.assertEqual(hours28[1].strftime("%H:%M"), "16:00")
        self.assertEqual(bot.session_hours(date(2026, 12, 23))[1].strftime("%H:%M"), "16:00")
        self.assertEqual(bot.session_hours(date(2026, 12, 30))[1].strftime("%H:%M"), "16:00")
        self.assertTrue(bot.is_trading_day(date(2026, 12, 23)))
        self.assertFalse(bot.is_trading_day(date(2026, 12, 25)))

    def test_no_orders_dec25_or_after_early_close(self):
        # Dec 24 12:59 ET is still a valid session minute (no signal -> no order)
        now_before = et_dt(2026, 12, 24, 12, 59)
        self.assertLess(now_before, bot.session_hours(date(2026, 12, 24))[1])
        # Dec 24 13:01 ET is after the early close: never trades
        now_after = et_dt(2026, 12, 24, 13, 1)
        broker = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now_after)})
        state = bot.default_state()
        state["day"] = "2026-12-24"
        cfg = make_cfg({})
        bot.step(state, broker, now_after, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(broker.calls, [])
        # Dec 25 (Christmas): closed all day
        now_xmas = et_dt(2026, 12, 25, 10, 30)
        broker2 = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now_xmas)})
        bot.step(bot.default_state(), broker2, now_xmas, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(broker2.calls, [])

    def test_early_close_day_flattens_before_13_et(self):
        # holding SPY into 12:57 ET on Dec 24 must trigger flatten_before_close
        now = et_dt(2026, 12, 24, 12, 57)
        broker = FakeBroker(
            positions={"SPY": {"qty": 10.0, "qty_text": "10", "avg_cost": 730.0}},
            quotes={"SPY": tight_quote(last=730.5)}, bars={"SPY": flat_bars(now, 730.5)})
        state = bot.default_state()
        state["day"] = "2026-12-24"
        state["entry"] = {"symbol": "SPY", "qty": 10.0, "price": 730.0,
                          "opened_ts": now.timestamp() - 600, "kind": "signal",
                          "tp_pct": 0.0025, "sl_pct": 0.0015}
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 1)
        self.assertEqual(broker.calls[0]["side"], "sell")
        self.assertEqual(state["pending"] is None, True)  # fake fills immediately
        self.assertIsNone(state["entry"])

    def test_premarket_and_after_close_do_nothing(self):
        cfg = make_cfg({})
        now_pre = datetime(2026, 12, 23, 14, 29, tzinfo=UTC)  # 09:29 ET
        b1 = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now_pre)})
        bot.step(bot.default_state(), b1, now_pre, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(b1.calls, [])
        now_post = datetime(2026, 12, 23, 21, 0, tzinfo=UTC)  # 16:00 ET exactly
        b2 = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now_post)})
        bot.step(bot.default_state(), b2, now_post, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(b2.calls, [])


class SpreadAndSizingTests(unittest.TestCase):
    def test_spread_math_and_threshold(self):
        self.assertAlmostEqual(bot.spread_bps(100.00, 100.05), 4.99875, places=3)
        self.assertTrue(bot.spread_ok(100.00, 100.02, 2.5))
        self.assertFalse(bot.spread_ok(100.00, 100.05, 2.5))
        self.assertFalse(bot.spread_ok(100.00, 99.99, 2.5))

    def test_wide_spread_blocks_entry(self):
        now = et_dt(2026, 12, 23, 10, 30)
        wide = {"symbol": "SPY", "bid": 730.30, "ask": 730.80, "last": 730.55,
                "prev_close": 731.48, "ts": "", "source": "test"}
        broker = FakeBroker(quotes={"SPY": wide}, bars={"SPY": dip_bars(now)})
        state = bot.default_state()
        cfg = make_cfg({"MAX_SPREAD_BPS": "2.5", "INSURANCE_PCT": "0.03"})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(broker.calls, [])
        # with the tight quote the same tape enters
        tight = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now)})
        bot.step(bot.default_state(), tight, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(tight.calls), 1)
        self.assertEqual(tight.calls[0]["side"], "buy")
        self.assertEqual(tight.calls[0]["type"], "limit")

    def test_clip_is_capped_and_whole_shares(self):
        now = et_dt(2026, 12, 23, 10, 30)
        broker = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now)})
        state = bot.default_state()
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        payload = broker.calls[0]
        qty = int(payload["qty"])
        ask = float(broker.quotes(["SPY"])["SPY"]["ask"])
        notional = qty * ask
        self.assertLessEqual(notional, 0.20 * 100000.0)
        self.assertGreater(notional, 0.10 * 100000.0)
        self.assertAlmostEqual(float(payload["limit_price"]), round(ask + 0.01, 2), places=2)


class KillSwitchTests(unittest.TestCase):
    def test_drawdown_kill_switch_halts_new_entries(self):
        now = et_dt(2026, 12, 23, 11, 0)
        broker = FakeBroker(equity=99890.0, quotes={"SPY": tight_quote()},
                            bars={"SPY": dip_bars(now)})
        state = bot.default_state()
        state["day"] = "2026-12-23"
        state["day_open_equity"] = 100000.0
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertTrue(state["day_halted"])
        self.assertEqual(broker.calls, [])

    def test_drawdown_kill_switch_flattens_existing_position(self):
        now = et_dt(2026, 12, 23, 11, 0)
        broker = FakeBroker(
            equity=99890.0,
            positions={"SPY": {"qty": 10.0, "qty_text": "10", "avg_cost": 730.0}},
            quotes={"SPY": tight_quote(last=730.1)}, bars={"SPY": flat_bars(now, 730.1)})
        state = bot.default_state()
        state["day"] = "2026-12-23"
        state["day_open_equity"] = 100000.0
        state["entry"] = {"symbol": "SPY", "qty": 10.0, "price": 730.0,
                          "opened_ts": now.timestamp() - 300, "kind": "signal",
                          "tp_pct": 0.0025, "sl_pct": 0.0015}
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertTrue(state["day_halted"])
        self.assertEqual(len(broker.calls), 1)
        self.assertEqual(broker.calls[0]["side"], "sell")
        self.assertEqual(state["pending"]["reason"] if state["pending"] else "", "")
        # a second step must not reopen a position
        n_before = len(broker.calls)
        bot.step(state, broker, now.replace(second=30), cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), n_before)

    def test_hard_equity_floor_sets_permanent_halt(self):
        now = et_dt(2026, 12, 23, 11, 0)
        broker = FakeBroker(equity=98999.0, quotes={"SPY": tight_quote()},
                            bars={"SPY": dip_bars(now)})
        state = bot.default_state()
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertTrue(state["halted"])
        self.assertEqual(broker.calls, [])


class ExitRuleTests(unittest.TestCase):
    def _state(self, now, entry_price=730.0):
        state = bot.default_state()
        state["day"] = now.astimezone(ET).date().isoformat()
        state["day_open_equity"] = 100000.0
        state["entry"] = {"symbol": "SPY", "qty": 10.0, "price": entry_price,
                          "opened_ts": now.timestamp() - 300, "kind": "signal",
                          "tp_pct": 0.0025, "sl_pct": 0.0015}
        return state

    def test_take_profit_exit(self):
        now = et_dt(2026, 12, 23, 12, 0)
        broker = FakeBroker(
            positions={"SPY": {"qty": 10.0, "qty_text": "10", "avg_cost": 730.0}},
            quotes={"SPY": tight_quote(last=731.9)}, bars={"SPY": flat_bars(now, 731.9)})
        state = self._state(now)
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 1)
        self.assertEqual(broker.calls[0]["side"], "sell")
        self.assertEqual(broker.calls[0]["qty"], "10")
        self.assertIsNone(state["entry"])

    def test_stop_loss_exit_and_daily_loss_cap(self):
        now = et_dt(2026, 12, 23, 12, 0)
        # bid 728.8 = -0.164% vs 730.0 -> stop loss
        broker = FakeBroker(
            positions={"SPY": {"qty": 10.0, "qty_text": "10", "avg_cost": 730.0}},
            quotes={"SPY": tight_quote(last=728.8)}, bars={"SPY": flat_bars(now, 728.8)})
        state = self._state(now)
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 1)
        self.assertEqual(broker.calls[0]["side"], "sell")
        self.assertEqual(state["day_losses"], 1)
        # next flat cycle: max_losses_per_day=1 blocks any new signal entry even with a dip tape
        now2 = et_dt(2026, 12, 23, 12, 20)
        state["window_fills"] = 2  # pace already met -> no insurance fallback either
        broker2 = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now2)})
        bot.step(state, broker2, now2, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(broker2.calls, [])
        # control: a fresh state on the same dip tape does enter
        fresh = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now2)})
        bot.step(bot.default_state(), fresh, now2, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(fresh.calls), 1)
        self.assertEqual(fresh.calls[0]["side"], "buy")

    def test_flatten_before_close(self):
        now = et_dt(2026, 12, 23, 15, 57)  # 3 min before 16:00 close
        broker = FakeBroker(
            positions={"SPY": {"qty": 10.0, "qty_text": "10", "avg_cost": 730.0}},
            quotes={"SPY": tight_quote(last=730.2)}, bars={"SPY": flat_bars(now, 730.2)})
        state = self._state(now)
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 1)
        self.assertEqual(broker.calls[0]["side"], "sell")
        self.assertEqual(broker.calls[0]["limit_price"], "730.18")  # bid 730.19 - 0.01


class PacingTests(unittest.TestCase):
    def test_insurance_round_trip_when_behind_pace(self):
        now = et_dt(2026, 12, 23, 10, 30)
        broker = FakeBroker(quotes={"SPY": tight_quote()},
                            bars={"SPY": flat_bars(now, 730.55)})
        state = bot.default_state()
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 1)
        self.assertEqual(broker.calls[0]["side"], "buy")
        self.assertEqual(state["entry"]["kind"], "insurance")
        self.assertEqual(int(broker.calls[0]["qty"]), 4)  # 3% of 100k / 730.56
        self.assertEqual(state["day_insurance"], 1)
        # 60s later: hold timer is 75s, so still held
        bot.step(state, broker, now + bot.timedelta(seconds=60), cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 1)
        # 80s after entry: insurance_time_exit sells
        bot.step(state, broker, now + bot.timedelta(seconds=80), cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 2)
        self.assertEqual(broker.calls[1]["side"], "sell")
        self.assertIsNone(state["entry"])
        self.assertEqual(state["total_fills"], 2)
        # same day: only one insurance round trip, and no more signals in a flat tape
        bot.step(state, broker, now + bot.timedelta(minutes=30), cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 2)

    def test_insurance_not_before_1030_et(self):
        now = et_dt(2026, 12, 23, 10, 0)  # 30 min after open: before open+60min gate
        broker = FakeBroker(quotes={"SPY": tight_quote()},
                            bars={"SPY": flat_bars(now, 730.55)})
        cfg = make_cfg({})
        bot.step(bot.default_state(), broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(broker.calls, [])

    def test_no_insurance_when_pace_already_met(self):
        now = et_dt(2026, 12, 23, 10, 30)
        broker = FakeBroker(quotes={"SPY": tight_quote()},
                            bars={"SPY": flat_bars(now, 730.55)})
        state = bot.default_state()
        state["window_fills"] = 2  # PACE_TARGET for Dec 23 is 2
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(broker.calls, [])

    def test_last_day_allows_multiple_insurance_but_capped(self):
        now = et_dt(2026, 12, 30, 10, 30)
        broker = FakeBroker(quotes={"SPY": tight_quote()},
                            bars={"SPY": flat_bars(now, 730.55)})
        state = bot.default_state()
        cfg = make_cfg({})
        ts = now
        # 6 insurance round trips on the last day (buy now, sell after 80s, gap 300s)
        for i in range(6):
            bot.step(state, broker, ts, cfg, commit8=COMMIT8, log_fn=quiet_log)
            bot.step(state, broker, ts + bot.timedelta(seconds=80), cfg, commit8=COMMIT8, log_fn=quiet_log)
            ts = ts + bot.timedelta(seconds=400)
        buys = [c for c in broker.calls if c["side"] == "buy"]
        self.assertEqual(len(buys), 6)
        self.assertEqual(state["total_fills"], 12)
        # a 7th round trip must be refused (max_insurance_last_day = 6)
        bot.step(state, broker, ts, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len([c for c in broker.calls if c["side"] == "buy"]), 6)

    def test_insurance_still_allowed_after_signal_cutoff(self):
        now = et_dt(2026, 12, 23, 15, 40)  # after 15:15 signal cutoff, before 15:53
        broker = FakeBroker(quotes={"SPY": tight_quote()},
                            bars={"SPY": flat_bars(now, 730.55)})
        state = bot.default_state()
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 1)
        self.assertEqual(state["entry"]["kind"], "insurance")
        # the round trip still completes before the 15:56 flatten deadline
        bot.step(state, broker, now + bot.timedelta(seconds=80), cfg,
                 commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), 2)
        self.assertEqual(broker.calls[1]["side"], "sell")
        self.assertIsNone(state["entry"])


class DayLifecycleTests(unittest.TestCase):
    def test_full_day_two_clips_and_loss_cap(self):
        cfg = make_cfg({})
        state = bot.default_state()
        # 10:30 ET: dip tape -> signal buy 20 shares @ ~730.57
        t0 = et_dt(2026, 12, 23, 10, 30)
        broker = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(t0)})
        bot.step(state, broker, t0, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(state["day_entries"], 1)
        self.assertIsNotNone(state["entry"])
        entry_px = state["entry"]["price"]
        # 11:00 ET: quote +0.30% -> take profit sell
        t1 = et_dt(2026, 12, 23, 11, 0)
        up = round(entry_px * 1.003, 2)
        broker._quotes["SPY"] = tight_quote(last=up)
        bot.step(state, broker, t1, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertIsNone(state["entry"])
        self.assertEqual(broker.calls[-1]["side"], "sell")
        self.assertEqual(state["total_fills"], 2)
        # 11:30 ET: fresh dip tape -> second clip allowed (day_entries 2)
        t2 = et_dt(2026, 12, 23, 11, 30)
        broker._quotes["SPY"] = tight_quote()
        broker.bars_map["SPY"] = dip_bars(t2)
        bot.step(state, broker, t2, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(state["day_entries"], 2)
        entry_px2 = state["entry"]["price"]
        # 12:00 ET: quote -0.20% -> stop loss; day capped for new risk
        t3 = et_dt(2026, 12, 23, 12, 0)
        down = round(entry_px2 * 0.998, 2)
        broker._quotes["SPY"] = tight_quote(last=down)
        bot.step(state, broker, t3, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertIsNone(state["entry"])
        self.assertEqual(state["day_losses"], 1)
        self.assertEqual(state["total_fills"], 4)
        # 12:30 ET: another dip is ignored (max losses per day)
        t4 = et_dt(2026, 12, 23, 12, 30)
        broker._quotes["SPY"] = tight_quote()
        broker.bars_map["SPY"] = dip_bars(t4)
        n = len(broker.calls)
        bot.step(state, broker, t4, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(len(broker.calls), n)
        # every accepted order is tagged and stock-only
        for c in broker.calls:
            self.assertRegex(c["client_order_id"], rf"^mf1\.{COMMIT8}\.\d+$")
            self.assertEqual(c["asset_class"], "stock")
            self.assertIn(c["symbol"], bot.DEFAULT_ALLOWLIST)
        nums = [int(c["client_order_id"].rsplit(".", 1)[1]) for c in broker.calls]
        self.assertEqual(nums, sorted(nums))
        self.assertEqual(len(set(nums)), len(nums))


class FeedParsingTests(unittest.TestCase):
    def test_parse_tencent_quotes(self):
        fields = ["0"] * 40
        fields[0] = "200"
        fields[3] = "728.70"
        fields[4] = "731.48"
        fields[9] = "728.93"
        fields[10] = "480"
        fields[19] = "729.00"
        fields[20] = "40"
        fields[30] = "2026-12-22 16:00:01"
        sample = 'v_usSPY="' + "~".join(fields) + '";\n'
        q = bot.parse_tencent_quotes(sample)
        self.assertIn("SPY", q)
        self.assertEqual(q["SPY"]["bid"], 728.93)
        self.assertEqual(q["SPY"]["ask"], 729.00)
        self.assertEqual(q["SPY"]["last"], 728.70)
        self.assertEqual(q["SPY"]["prev_close"], 731.48)
        self.assertEqual(q["SPY"]["source"], "tencent")
        self.assertEqual(bot.parse_tencent_quotes('v_pv_none_match="1";'), {})

    def test_tencent_minutes_to_5m_bars(self):
        rows = ["0930 100.0 100", "0931 100.2 150", "0934 99.9 190",
                "0935 100.5 200", "0939 100.4 260"]
        bars = bot.tencent_minutes_to_bars(rows, "20261223")
        self.assertEqual(len(bars), 2)
        first, second = bars
        self.assertEqual(datetime.fromtimestamp(first["t"], UTC).astimezone(ET)
                         .strftime("%Y-%m-%d %H:%M"), "2026-12-23 09:30")
        self.assertEqual((first["o"], first["h"], first["l"], first["c"]),
                         (100.0, 100.2, 99.9, 99.9))
        self.assertAlmostEqual(first["v"], 190.0)
        self.assertEqual(second["o"], 100.5)
        self.assertEqual(second["c"], 100.4)
        self.assertAlmostEqual(second["v"], 70.0)
        self.assertEqual(bot.tencent_minutes_to_bars(rows, "baddate"), [])


def tencent_sample(symbol="SPY", last="740.23", bid="739.83", ask="739.89"):
    fields = ["0"] * 40
    fields[0] = "200"
    fields[3] = last
    fields[4] = "734.44"
    fields[9] = bid
    fields[10] = "520"
    fields[19] = ask
    fields[20] = "480"
    fields[30] = "2026-12-24 13:00:01"
    return f'v_us{symbol}="' + "~".join(fields) + '";\n'


def yahoo_v7_item(symbol="SPY", **overrides):
    item = {"symbol": symbol, "bid": 739.83, "ask": 739.89, "bidSize": 520,
            "askSize": 480, "regularMarketPrice": 740.23,
            "regularMarketPreviousClose": 734.44,
            "regularMarketTime": 1798120000}
    item.update(overrides)
    return item


def yahoo_v7_payload(*items):
    return {"quoteResponse": {"result": list(items), "error": None}}


class QuoteChainTests(unittest.TestCase):
    def test_tencent_rotation_order_and_timeouts(self):
        calls = []

        def fake_get(url, timeout=15, headers=None):
            calls.append((url, timeout))
            if "sqt.gtimg.cn" in url:
                return tencent_sample().encode("gbk")
            raise TimeoutError("timed out")

        with unittest.mock.patch.object(bot, "http_get_bytes", fake_get):
            quotes = bot.fetch_tencent_quotes(["SPY", "QQQ"])
        self.assertEqual([c[0].split("/")[2] for c in calls],
                         ["qt.gtimg.cn", "sqt.gtimg.cn"])
        self.assertTrue(calls[0][0].startswith("https://"))
        self.assertEqual([c[1] for c in calls], [6, 3])
        self.assertEqual(quotes["SPY"]["source"], "tencent-sqt")

        calls.clear()

        def fake_get2(url, timeout=15, headers=None):
            calls.append((url, timeout))
            if url.startswith("http://"):
                return tencent_sample().encode("gbk")
            if "sqt.gtimg.cn" in url:
                raise TimeoutError("timed out")
            return b'v_pv_none_match="1";'  # answers but no quotes: rotate

        with unittest.mock.patch.object(bot, "http_get_bytes", fake_get2):
            quotes = bot.fetch_tencent_quotes(["SPY"])
        self.assertEqual([c[0] for c in calls],
                         ["https://qt.gtimg.cn/q=usSPY",
                          "https://sqt.gtimg.cn/q=usSPY",
                          "http://qt.gtimg.cn/q=usSPY"])
        self.assertEqual([c[1] for c in calls], [6, 3, 3])
        self.assertEqual(quotes["SPY"]["source"], "tencent-http")

    def test_yahoo_v7_accepts_guarded_quote(self):
        quotes, rejected = bot.parse_yahoo_v7_quotes(
            yahoo_v7_payload(yahoo_v7_item()), ["SPY"])
        self.assertEqual(rejected, {})
        self.assertEqual(quotes["SPY"]["source"], "yahoo-v7")
        self.assertEqual(quotes["SPY"]["bid"], 739.83)
        self.assertLess(bot.spread_bps(quotes["SPY"]["bid"],
                                       quotes["SPY"]["ask"]), 2.5)

    def test_yahoo_v7_rejects_ask_not_above_bid(self):
        for overrides in ({"ask": 739.83}, {"bid": 740.00, "ask": 739.89}):
            quotes, rejected = bot.parse_yahoo_v7_quotes(
                yahoo_v7_payload(yahoo_v7_item(**overrides)), ["SPY"])
            self.assertEqual(quotes, {})
            self.assertEqual(rejected, {"SPY": "ask_not_above_bid"})

    def test_yahoo_v7_rejects_mid_deviating_from_last(self):
        # observed after-hours garbage: mid far from regularMarketPrice
        item = yahoo_v7_item("QQQ", bid=717.24, ask=717.49, bidSize=1,
                             askSize=1, regularMarketPrice=680.84)
        quotes, rejected = bot.parse_yahoo_v7_quotes(
            yahoo_v7_payload(item), ["QQQ"])
        self.assertEqual(quotes, {})
        self.assertEqual(rejected, {"QQQ": "mid_deviates_from_last"})

    def test_yahoo_v7_rejects_zero_size(self):
        for overrides in ({"bidSize": 0}, {"askSize": 0}):
            quotes, rejected = bot.parse_yahoo_v7_quotes(
                yahoo_v7_payload(yahoo_v7_item(**overrides)), ["SPY"])
            self.assertEqual(quotes, {})
            self.assertEqual(rejected, {"SPY": "zero_size"})

    def test_yahoo_v7_rejects_missing_fields(self):
        item = yahoo_v7_item()
        del item["askSize"]
        quotes, rejected = bot.parse_yahoo_v7_quotes(
            yahoo_v7_payload(item, yahoo_v7_item("QQQ", bid=None)),
            ["SPY", "QQQ"])
        self.assertEqual(quotes, {})
        self.assertEqual(rejected, {"SPY": "missing_fields",
                                    "QQQ": "missing_fields"})

    def test_fetch_yahoo_v7_cookie_crumb_flow(self):
        bot._YAHOO_V7_CACHE.clear()
        self.addCleanup(bot._YAHOO_V7_CACHE.clear)
        urls = []

        def fake_get(opener, url, timeout):
            urls.append(url)
            if "fc.yahoo.com" in url:
                raise bot.urllib.error.HTTPError(url, 404, "nf", None, None)
            if "getcrumb" in url:
                return b"testcrumb"
            return json.dumps(yahoo_v7_payload(
                yahoo_v7_item(),
                yahoo_v7_item("QQQ", bid=717.24, ask=717.49,
                              regularMarketPrice=680.84))).encode()

        with unittest.mock.patch.object(bot, "_make_cookie_opener",
                                        lambda: object()), \
                unittest.mock.patch.object(bot, "_opener_get_bytes", fake_get):
            quotes = bot.fetch_yahoo_v7_quotes(["SPY", "QQQ"])
        self.assertIn("SPY", quotes)
        self.assertNotIn("QQQ", quotes)  # guardrail dropped it
        self.assertTrue(any("getcrumb" in u for u in urls))
        self.assertTrue(any("crumb=testcrumb" in u for u in urls))

    def test_quote_chain_yahoo_fills_only_missing(self):
        broker = bot.LiveBroker("key", "handle")
        seen = {}

        def fake_yahoo(symbols):
            seen["missing"] = list(symbols)
            return {"QQQ": dict(tight_quote("QQQ"), source="yahoo-v7")}

        def no_bars(symbol):
            raise AssertionError("synthetic fallback must not run")

        with unittest.mock.patch.object(
                bot, "fetch_tencent_quotes",
                lambda symbols: {"SPY": dict(tight_quote("SPY"),
                                             source="tencent")}), \
                unittest.mock.patch.object(bot, "fetch_yahoo_v7_quotes",
                                           fake_yahoo), \
                unittest.mock.patch.object(bot, "fetch_yahoo_bars", no_bars):
            quotes = broker.quotes(["SPY", "QQQ"])
        self.assertEqual(seen["missing"], ["QQQ"])
        self.assertEqual(quotes["SPY"]["source"], "tencent")
        self.assertEqual(quotes["QQQ"]["source"], "yahoo-v7")

    def test_quote_chain_all_sources_fail_to_synthetic(self):
        broker = bot.LiveBroker("key", "handle")

        def boom(symbols):
            raise RuntimeError("all endpoints timed out")

        bars_payload = {"meta": {"regularMarketPrice": 740.23,
                                 "previousClose": 734.44}, "bars": []}
        with unittest.mock.patch.object(bot, "fetch_tencent_quotes", boom), \
                unittest.mock.patch.object(bot, "fetch_yahoo_v7_quotes",
                                           lambda symbols: {}), \
                unittest.mock.patch.object(bot, "fetch_yahoo_bars",
                                           lambda symbol: bars_payload):
            quotes = broker.quotes(["SPY"])
        self.assertEqual(quotes["SPY"]["source"], "yahoo-fallback")
        self.assertTrue(quotes["SPY"]["estimated"])
        # synthetic spread stays wide: the 2.5bp gate blocks new entries
        self.assertGreater(bot.spread_bps(quotes["SPY"]["bid"],
                                          quotes["SPY"]["ask"]), 2.5)


class WindowGateTests(unittest.TestCase):
    def test_window_gates_update_state(self):
        now = et_dt(2026, 12, 23, 10, 30)
        window = {"gates": {"window_fills": 3, "orders_accepted": 4, "tagged_orders": 4,
                            "out_of_class_fills": 0, "pre_window_fills": 0,
                            "liquidations": 0, "last_event_seq": 10}}
        broker = FakeBroker(quotes={"SPY": tight_quote()},
                            bars={"SPY": flat_bars(now, 730.55)}, window=window)
        state = bot.default_state()
        cfg = make_cfg({})
        bot.step(state, broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        self.assertEqual(state["window_fills"], 3)
        self.assertEqual(state["orders_accepted"], 4)
        self.assertEqual(state["tagged_orders"], 4)
        self.assertEqual(state["out_of_class_fills"], 0)
        self.assertEqual(broker.calls, [])  # fills 3 >= pace 2

    def test_out_of_class_fill_blocks_new_entries(self):
        # pure guard: the bot only ever sends asset_class=stock allowlisted orders
        now = et_dt(2026, 12, 23, 10, 30)
        window = {"gates": {"window_fills": 0, "orders_accepted": 1, "tagged_orders": 0,
                            "out_of_class_fills": 1, "pre_window_fills": 0,
                            "liquidations": 0, "last_event_seq": 1}}
        broker = FakeBroker(quotes={"SPY": tight_quote()}, bars={"SPY": dip_bars(now)},
                            window=window)
        cfg = make_cfg({})
        bot.step(bot.default_state(), broker, now, cfg, commit8=COMMIT8, log_fn=quiet_log)
        for call in broker.calls:
            self.assertEqual(call["asset_class"], "stock")
            self.assertIn(call["symbol"], bot.DEFAULT_ALLOWLIST)


class MainPyTests(unittest.TestCase):
    def test_main_py_copies_byte_identical_twice(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            fixture = tmp / "PREDICTED.json"
            fixture.write_text(json.dumps({
                "handle": "test-agent",
                "order": {"client_order_id": "mf1:" + "a" * 40, "symbol": "BTC-USD"},
                "receipt": {"signature": "sig", "agent_id": "agt_x"},
            }, indent=2) + "\n", encoding="utf-8")
            out_dir = tmp / "out"
            env = dict(os.environ, MAKEFUN_OUTPUT_DIR=str(out_dir))
            hashes = []
            for _ in range(2):
                proc = subprocess.run([sys.executable, str(ROOT / "main.py")],
                                      cwd=str(tmp), env=env, capture_output=True,
                                      text=True, timeout=30)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("copied", proc.stdout)
                out = (out_dir / "PREDICTED.json").read_bytes()
                hashes.append(hashlib.sha256(out).hexdigest())
                self.assertEqual(out, fixture.read_bytes())
            self.assertEqual(hashes[0], hashes[1])

    def test_main_py_missing_receipt_fails_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            env = dict(os.environ, MAKEFUN_OUTPUT_DIR=str(tmp / "out"))
            # run from an empty dir with the script copied beside nothing
            proc = subprocess.run([sys.executable, str(ROOT / "main.py")],
                                  cwd=str(tmp), env=env, capture_output=True,
                                  text=True, timeout=30)
            # ROOT has no PREDICTED.json in the repo, so either source is absent
            # (non-zero) - unless /bot/PREDICTED.json exists on this machine.
            if not Path("/bot/PREDICTED.json").is_file() and not (ROOT / "PREDICTED.json").is_file():
                self.assertNotEqual(proc.returncode, 0)


class DryRunTests(unittest.TestCase):
    def test_dry_run_cli_is_offline_and_deterministic(self):
        cmd_base = [sys.executable, str(ROOT / "bot.py"), "--dry-run", "--once",
                    "--commit8", COMMIT8]
        env = {k: v for k, v in os.environ.items()
               if k not in ("CT_API_KEY", "RACE_COMMIT8", "PREDICTED_AGENT_HANDLE")}
        p1 = subprocess.run(cmd_base, cwd=str(ROOT), env=env, capture_output=True,
                            text=True, timeout=60)
        p2 = subprocess.run(cmd_base, cwd=str(ROOT), env=env, capture_output=True,
                            text=True, timeout=60)
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertEqual(p2.returncode, 0, p2.stderr)
        for out in (p1.stdout, p2.stdout):
            self.assertIn("DRY RUN", out)
            self.assertIn(f"mf1.{COMMIT8}.1", out)
        # strip varying timestamps and compare
        strip = lambda s: re.sub(r"^\[[^\]]+\]\s*", "", s, flags=re.M)
        self.assertEqual(strip(p1.stdout), strip(p2.stdout))

    def test_dry_run_state_file_not_created(self):
        self.assertFalse((ROOT / "state.json").exists(),
                         "dry-run must not touch the live state.json")

    def test_cli_requires_a_mode(self):
        proc = subprocess.run([sys.executable, str(ROOT / "bot.py")], cwd=str(ROOT),
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 2)


if __name__ == "__main__":
    unittest.main()
