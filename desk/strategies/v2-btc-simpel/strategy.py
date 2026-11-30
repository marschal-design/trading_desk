"""V2 BTC Simpel — BOS + Fib + OB mother strategy. A literal port of the research
implementation (mother strategy, swing/BOS precompute, day classifier).

ONE template, N instances (Model B): V10/V10c5/V11/V12/V13/V15/VHTF are config
overrides (entry_fib / ob_mode / atr_pct_min / fib0_confirm_candles / htf), NOT
separate templates. default_config = V10 (PRIMARY anchor).

What's literal-ported:
  - IncrementalSwingBos: bar-at-a-time port of precompute_swings_bos (verified
    bit-exact vs batch across 70k bars; type/idx/level/impulse_start). The
    full-history precompute → incremental conversion (the #1 port risk) lives here.
  - extract_signal_for_bar: armed-setup state machine, BOS follow-through,
    fib_0 + fib0-confirmation, OB detection (with_ob / bos_only_wider_sl /
    bos_plus_volume_cluster), entry/SL/TP, day classifier, ATR filter.
  - setup_trade: SL = strategic (OB-anchored, known at signal time); TP =
    fill-anchored (research recomputes from entry_bar.open). We replicate by
    modifying TP on FillEvent.

What's adapted to platform:
  - on_candle event interface (M15 primary + D1 for classifier + H1 for VHTF).
  - Engine.update() runs EVERY M15 bar (mirrors the research's always-available
    full-history precompute); pipeline runs ONLY when flat (the research skip is
    likewise explicit).
  - BOS follow-through window CLAMPED to closed bars (defensive; benign for the
    confirmation counts this template uses).
  - VHTF: consumes the last CLOSED 1H bar (fixes the research's floor("1h")
    forming-bar lookahead).
  - long_only baked into the strategy (the research applies it post-hoc; see
    docs/BACKTEST_RESULTS.md for the divergence note).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from modules.candle_importer.models import Bar
from modules.strategy_harness import (
    AccountHandle,
    Direction,
    OrderRequest,
    StrategyBase,
)
from modules.strategy_harness.account_handle import (
    CloseEvent,
    FillEvent,
    PositionUpdateEvent,
    RejectedSignal,
)

# Rolling buffer cap (M15). Must cover [latest_bos_idx - ob_search_lookback, T].
# Generous; reconciliation asserts no truncation of needed reads.
M15_BUFFER_BARS = 600
D1_BUFFER_BARS = 60
H1_BUFFER_BARS = 200


# ---------------------------------------------------------------------------
# Incremental swing/BOS engine (verified bit-exact vs precompute_swings_bos)
# ---------------------------------------------------------------------------
class IncrementalSwingBos:
    """Bar-at-a-time port of precompute_swings_bos. update() once per closed bar."""

    def __init__(self, swing_length: int = 7) -> None:
        self.sl = swing_length
        self._h: list[float] = []
        self._l: list[float] = []
        self._c: list[float] = []
        self.confirmed_highs: list[tuple[int, float]] = []
        self.confirmed_lows: list[tuple[int, float]] = []
        self.active_highs: list[tuple[int, float]] = []
        self.active_lows: list[tuple[int, float]] = []
        self.prev_breakout_dir = 0
        self.cur_bos_type: str | None = None
        self.cur_bos_idx = -1
        self.cur_bos_level = float("nan")
        self.cur_bos_impulse_idx = -1
        self.cur_bos_impulse_price = float("nan")

    def _is_swing_high(self, i: int) -> bool:
        hi = self._h[i]
        return all(
            self._h[i - j] <= hi and self._h[i + j] <= hi
            for j in range(1, self.sl + 1)
        )

    def _is_swing_low(self, i: int) -> bool:
        lo = self._l[i]
        return all(
            self._l[i - j] >= lo and self._l[i + j] >= lo
            for j in range(1, self.sl + 1)
        )

    def update(self, high: float, low: float, close: float) -> None:
        self._h.append(high)
        self._l.append(low)
        self._c.append(close)
        T = len(self._c) - 1
        sl = self.sl

        i = T - sl
        if i >= sl:
            if self._is_swing_high(i):
                price = self._h[i]
                self.confirmed_highs.append((i, price))
                if not any(self._c[k] > price for k in range(i + 1, T)):
                    self.active_highs.append((i, price))
            if self._is_swing_low(i):
                price = self._l[i]
                self.confirmed_lows.append((i, price))
                if not any(self._c[k] < price for k in range(i + 1, T)):
                    self.active_lows.append((i, price))

        new_bos = None
        for swh_idx, swh_price in list(self.active_highs):
            if swh_idx < T and close > swh_price:
                cands = [(li, lp) for li, lp in self.confirmed_lows if swh_idx <= li < T]
                imp_idx, imp_price = min(cands, key=lambda x: x[1]) if cands else (-1, float("nan"))
                new_bos = ("bullish", T, swh_price, imp_idx, imp_price)
                self.active_highs.remove((swh_idx, swh_price))
                self.prev_breakout_dir = 1
                break
        if new_bos is None:
            for swl_idx, swl_price in list(self.active_lows):
                if swl_idx < T and close < swl_price:
                    cands = [(hi, hp) for hi, hp in self.confirmed_highs if swl_idx <= hi < T]
                    imp_idx, imp_price = max(cands, key=lambda x: x[1]) if cands else (-1, float("nan"))
                    new_bos = ("bearish", T, swl_price, imp_idx, imp_price)
                    self.active_lows.remove((swl_idx, swl_price))
                    self.prev_breakout_dir = -1
                    break
        if new_bos is not None:
            (self.cur_bos_type, self.cur_bos_idx, self.cur_bos_level,
             self.cur_bos_impulse_idx, self.cur_bos_impulse_price) = new_bos

    def trim(self, keep_from_idx: int) -> None:
        """Drop confirmed/active swings with idx < keep_from_idx to bound memory.
        Safe: the strategy never references swings older than the current BOS's
        impulse, and active swings older than keep_from are already broken or
        beyond any reachable BOS lookback. Bar arrays NOT trimmed here (engine
        only needs last 2*sl+1; caller manages via cap)."""
        # No-op for reconciliation (full retention). Live tuning hook.


# ---------------------------------------------------------------------------
# Day classifier (literal port of day_classifier.py — causally clean)
# ---------------------------------------------------------------------------
def _daily_atr_ref(daily_df: pd.DataFrame, current_time: pd.Timestamp, period: int) -> float:
    if daily_df.empty:
        return 0.0
    cutoff = current_time.floor("D")
    past = daily_df[daily_df.index < cutoff]
    if len(past) < period:
        return 0.0
    h = past["high"].values
    l = past["low"].values  # noqa: E741
    c = past["close"].values
    pc = np.roll(c, 1)
    pc[0] = c[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    return float(pd.Series(tr).ewm(alpha=1 / period, adjust=False).mean().iloc[-1])


def classify_day_so_far(intraday: pd.DataFrame, current_time: pd.Timestamp,
                        daily_df: pd.DataFrame, atr_period: int,
                        chop_range_mult: float, chop_body_ratio: float,
                        directional_body_ratio: float) -> str:
    day_start = current_time.floor("D")
    today = intraday[(intraday.index >= day_start) & (intraday.index < current_time)]
    if len(today) < 2:
        return "unknown"
    range_so_far = float(today["high"].max() - today["low"].min())
    if range_so_far <= 0:
        return "unknown"
    first_open = float(today["open"].iloc[0])
    last_close = float(today["close"].iloc[-1])
    body_ratio = abs(last_close - first_open) / range_so_far
    atr_ref = _daily_atr_ref(daily_df, current_time, atr_period)
    if atr_ref > 0 and range_so_far < chop_range_mult * atr_ref:
        return "chop"
    if body_ratio < chop_body_ratio:
        return "chop"
    if body_ratio > directional_body_ratio:
        if last_close > first_open:
            return "bull-day"
        if last_close < first_open:
            return "bear-day"
    return "mixed"


def regime_filter(direction: str, day_label: str) -> bool:
    if day_label == "chop":
        return False
    return not (
        (day_label == "bull-day" and direction == "short")
        or (day_label == "bear-day" and direction == "long")
    )


# ---------------------------------------------------------------------------
# Strategy
# ---------------------------------------------------------------------------
class V2BtcSimpel(StrategyBase):
    name = "v2-btc-simpel"
    magic_base = 18001
    template_version = "1.0.0"

    # ---------- Lifecycle ----------
    def init(self) -> bool:
        cfg_path = self.instance_path / "config.json"
        if cfg_path.exists():
            self.config = json.loads(cfg_path.read_text(encoding="utf-8"))
        else:
            default_path = Path(__file__).parent / "default_config.json"
            self.config = json.loads(default_path.read_text(encoding="utf-8"))
        self._a = self.config["bucket_a_locked"]
        self._b = self.config["bucket_b_overrideable"]

        self._engine = IncrementalSwingBos(swing_length=int(self._a["swing_length"]))
        self._htf_engine = (
            IncrementalSwingBos(swing_length=int(self._a["htf_swing_length"]))
            if self._b.get("htf") else None
        )

        # Absolute-indexed M15 arrays + offset (offset = abs idx of element 0)
        self._o: list[float] = []
        self._h: list[float] = []
        self._l: list[float] = []
        self._c: list[float] = []
        self._t: list[pd.Timestamp] = []
        self._offset = 0
        self._total_m15 = 0

        # HTF (1H) closed-bar tracking for VHTF: list of (close_time, bos_type)
        self._h1_bos_by_close: list[tuple[pd.Timestamp, str | None]] = []

        # Daily buffer (for classifier)
        self._daily: list[dict[str, Any]] = []

        self.state = {
            "phase": "idle",
            "armed_setup": None,
            "last_signal_time_iso": None,
            "last_emitted_bos_idx": -1,
            # position
            "pending": False,
            "pending_ticket": None,
            "open_ticket": None,
            "open_direction": None,
            "open_entry": None,
            "open_risk": None,
            "partial_taken": False,
            "staged": None,
            # observability
            "candles_seen": {"M15": 0, "H1": 0, "D1": 0},
            "last_action": "init",
            "trades_total": 0,
            "wins": 0,
            "losses": 0,
            # diag (mirror research _diag)
            "diag_signals_emitted": 0,
            "diag_armed_created": 0,
            "diag_no_ob_in_zone": 0,
            "diag_regime_skip": 0,
            "diag_bos_followthrough_fail": 0,
            "diag_fib0_not_confirmed": 0,
        }
        self.account = None
        return True

    def start(self, account_handle: AccountHandle) -> bool:
        self.account = account_handle
        self.state["last_action"] = "started"
        return True

    def stop(self) -> bool:
        self.state["last_action"] = "stopped"
        return True

    def kill(self) -> bool:
        if self.account is not None and self.state.get("open_ticket") is not None:
            self.account.close_position(self.state["open_ticket"], reason="crisis_kill")
        self.state["open_ticket"] = None
        self.state["pending"] = False
        self.state["pending_ticket"] = None
        self.state["phase"] = "idle"
        self.state["armed_setup"] = None
        self.state["last_action"] = "killed"
        return True

    def heartbeat(self) -> dict[str, Any]:
        return {
            "status": "running",
            "last_action": self.state["last_action"],
            "phase": self.state["phase"],
            "open_positions_count": 1 if self.state.get("open_ticket") else 0,
            "trades_total": self.state["trades_total"],
            "wins": self.state["wins"],
            "losses": self.state["losses"],
        }

    def get_state(self) -> dict[str, Any]:
        return dict(self.state)

    def update_config(self, diff: dict[str, Any]) -> bool:
        locked = set(self._a.keys()) - {"_comment"}
        for key in diff:
            if key in locked:
                return False
        self._b.update(diff)
        self.config["bucket_b_overrideable"] = self._b
        return True

    # ---------- Event dispatch ----------
    def on_candle(self, candle: Bar) -> None:
        if self.account is None:
            return
        tf = str(candle.timeframe)
        if tf == "D1":
            self.state["candles_seen"]["D1"] += 1
            self._daily.append({
                "t": pd.Timestamp(candle.open_time_utc),
                "open": candle.open, "high": candle.high,
                "low": candle.low, "close": candle.close,
            })
            if len(self._daily) > D1_BUFFER_BARS:
                del self._daily[: len(self._daily) - D1_BUFFER_BARS]
        elif tf == "H1":
            self.state["candles_seen"]["H1"] += 1
            if self._htf_engine is not None:
                self._htf_engine.update(candle.high, candle.low, candle.close)
                close_time = pd.Timestamp(candle.open_time_utc) + pd.Timedelta("1h")
                self._h1_bos_by_close.append((close_time, self._htf_engine.cur_bos_type))
                if len(self._h1_bos_by_close) > H1_BUFFER_BARS:
                    del self._h1_bos_by_close[: len(self._h1_bos_by_close) - H1_BUFFER_BARS]
        elif tf == "M15":
            self._on_m15(candle)

    def on_position_update(self, event: PositionUpdateEvent) -> None:
        if isinstance(event, FillEvent):
            self._on_fill(event)
        elif isinstance(event, CloseEvent):
            self._on_close(event)
        elif isinstance(event, RejectedSignal):
            self._on_reject(event)

    # ---------- M15 pipeline ----------
    def _on_m15(self, candle: Bar) -> None:
        self.state["candles_seen"]["M15"] += 1
        # Append to capped absolute-indexed buffer
        self._o.append(candle.open)
        self._h.append(candle.high)
        self._l.append(candle.low)
        self._c.append(candle.close)
        self._t.append(pd.Timestamp(candle.open_time_utc))
        self._total_m15 += 1
        if len(self._c) > M15_BUFFER_BARS:
            drop = len(self._c) - M15_BUFFER_BARS
            for arr in (self._o, self._h, self._l, self._c, self._t):
                del arr[:drop]
            self._offset += drop

        # Engine advances on EVERY bar (mirrors always-available precompute)
        self._engine.update(candle.high, candle.low, candle.close)

        # In a position → engine handles exits + partial-TP (registered at fill).
        # Research skips the pipeline here (no new signals while a position open).
        if self.state.get("open_ticket") is not None:
            return
        if self.state["pending"]:
            return
        if self._total_m15 < 50:
            return

        sig = self._extract_signal(candle)
        if sig is not None:
            self._place_from_signal(candle, sig)

    # absolute-index array helpers
    def _ai(self, a: int) -> int:
        pos = a - self._offset
        if pos < 0:
            raise IndexError(f"buffer truncated: need abs idx {a}, offset {self._offset}")
        return pos

    def _extract_signal(self, candle: Bar) -> dict | None:
        """Faithful port of V2MotherStrategy.extract_signal_for_bar. Mutates
        armed/last-emitted/last-signal state; returns metadata dict on emit."""
        eng = self._engine
        T = self._total_m15 - 1
        last_ts = self._t[-1]
        a = self._a

        # STEP 1: armed setup
        armed = self.state["armed_setup"]
        if armed is not None:
            if T - armed["armed_at_idx"] > a["max_armed_bars"] or (eng.cur_bos_idx != armed["bos_idx"] and eng.cur_bos_type is not None):
                self.state["armed_setup"] = None
            else:
                touched = (
                    (armed["direction"] == "long" and self._l[self._ai(T)] <= armed["entry_price"])
                    or (armed["direction"] == "short" and self._h[self._ai(T)] >= armed["entry_price"])
                )
                if touched:
                    self.state["last_signal_time_iso"] = last_ts.isoformat()
                    self.state["diag_signals_emitted"] += 1
                    self.state["armed_setup"] = None
                    return armed["metadata"]

        # STEP 2: time filter
        if last_ts.hour in set(a["skip_hours_utc"]):
            return None
        lst = self.state["last_signal_time_iso"]
        if lst is not None:
            bars_since = int((last_ts - pd.Timestamp(lst)).total_seconds() / 60 / 15)
            if bars_since < a["min_bars_between_signals"]:
                return None

        # STEP 3: detect new setup
        bos_type = eng.cur_bos_type
        if bos_type is None:
            return None
        bos_idx = eng.cur_bos_idx
        if bos_idx == self.state["last_emitted_bos_idx"]:
            return None
        impulse_start_price = eng.cur_bos_impulse_price
        if np.isnan(impulse_start_price):
            return None
        bos_level = eng.cur_bos_level

        ft = self._followthrough(bos_type, bos_idx, bos_level, impulse_start_price, T)
        if ft < a["bos_followthrough_min"]:
            self.state["diag_bos_followthrough_fail"] += 1
            return None

        fib_0, range_size = self._impulse_extreme(T, bos_type, bos_idx, impulse_start_price)
        if np.isnan(fib_0) or range_size <= 0:
            return None
        if not self._fib0_confirmed(T, bos_type, bos_idx):
            self.state["diag_fib0_not_confirmed"] += 1
            return None

        fib_1 = impulse_start_price
        entry_fib = float(self._b["entry_fib"])
        zw = a["zone_width"]
        if bos_type == "bullish":
            ez_top = fib_0 - range_size * max(0.0, entry_fib - zw)
            ez_bot = fib_0 - range_size * (entry_fib + zw)
        else:
            ez_bot = fib_0 + range_size * max(0.0, entry_fib - zw)
            ez_top = fib_0 + range_size * (entry_fib + zw)

        ob = self._find_ob(T, bos_type, bos_idx, fib_0, fib_1, range_size, ez_top, ez_bot, entry_fib)
        if ob is None:
            return None

        rr = a["rr_target"]
        ob_body = abs(ob["body_high"] - ob["body_low"])
        buf = max(ob_body * 0.05, range_size * 0.002, ob.get("high", 0) * a["sl_buffer_pct"])
        if bos_type == "bullish":
            direction = "long"
            entry_price = ob["body_high"] + buf
            sl_price = ob["low"] - buf
            risk = entry_price - sl_price
            if risk <= 0:
                return None
            tp_price = entry_price + rr * risk
        else:
            direction = "short"
            entry_price = ob["body_low"] - buf
            sl_price = ob["high"] + buf
            risk = sl_price - entry_price
            if risk <= 0:
                return None
            tp_price = entry_price - rr * risk

        # long_only (baked in; research applies post-hoc — see BACKTEST_RESULTS)
        if self._b.get("long_only") and direction == "short":
            return None

        # day filter
        if self._b["day_filter"] == "regime_assisted" and self._daily:
            label = classify_day_so_far(
                self._intraday_df(), last_ts, self._daily_df(),
                int(a["day_atr_period"]), a["day_chop_range_mult"],
                a["day_chop_body_ratio"], a["day_directional_body_ratio"],
            )
            if not regime_filter(direction, label):
                self.state["diag_regime_skip"] += 1
                return None

        # ATR filter (setup-level one-shot)
        atr_min = float(self._b["atr_pct_min"])
        if atr_min > 0.0 and T >= 13:
            s, e = self._ai(T - 13), self._ai(T) + 1
            h = np.array(self._h[s:e])
            low = np.array(self._l[s:e])
            c = np.array(self._c[s:e])
            pc = np.roll(c, 1)
            pc[0] = c[0]
            tr = np.maximum(h - low, np.maximum(np.abs(h - pc), np.abs(low - pc)))
            cur_price = self._c[self._ai(T)]
            if cur_price > 0 and float(np.mean(tr)) / cur_price < atr_min:
                self.state["last_emitted_bos_idx"] = bos_idx
                return None

        # STEP 4: arm or immediate-touch emit
        metadata = {
            "entry_price_strategic": entry_price, "sl_price_strategic": sl_price,
            "tp_price_strategic": tp_price, "direction": direction, "rr_target": rr,
        }
        self.state["last_emitted_bos_idx"] = bos_idx
        cur_low = self._l[self._ai(T)]
        cur_high = self._h[self._ai(T)]
        immediate = (
            (direction == "long" and cur_low <= entry_price)
            or (direction == "short" and cur_high >= entry_price)
        )
        if immediate:
            self.state["last_signal_time_iso"] = last_ts.isoformat()
            self.state["diag_signals_emitted"] += 1
            return metadata

        self.state["armed_setup"] = {
            "direction": direction, "entry_price": entry_price,
            "bos_idx": bos_idx, "armed_at_idx": T, "metadata": metadata,
        }
        self.state["diag_armed_created"] += 1
        return None

    # ---------- detection helpers (port from mother_strategy) ----------
    def _followthrough(self, bos_type: str, bos_idx: int, bos_level: float,
                       impulse_start: float, T: int) -> float:
        impulse_size = abs(bos_level - impulse_start)
        if impulse_size <= 0:
            return 0.0
        end = min(bos_idx + 4, T + 1)  # CLAMP to closed bars (audit #8)
        if end <= bos_idx:
            return 0.0
        s, e = self._ai(bos_idx), self._ai(end)
        if bos_type == "bullish":
            beyond = float(np.max(self._h[s:e])) - bos_level
        else:
            beyond = bos_level - float(np.min(self._l[s:e]))
        return max(0.0, beyond) / impulse_size

    def _impulse_extreme(self, T: int, bos_type: str, bos_idx: int,
                         impulse_start: float) -> tuple[float, float]:
        s, e = self._ai(bos_idx), self._ai(T) + 1
        if bos_type == "bullish":
            fib_0 = float(np.max(self._h[s:e]))
            if fib_0 <= impulse_start:
                return float("nan"), 0.0
            return fib_0, fib_0 - impulse_start
        fib_0 = float(np.min(self._l[s:e]))
        if fib_0 >= impulse_start:
            return float("nan"), 0.0
        return fib_0, impulse_start - fib_0

    def _fib0_confirmed(self, T: int, bos_type: str, bos_idx: int) -> bool:
        conf = int(self._b["fib0_confirm_candles"])
        cs, ce = bos_idx + 1, T + 1
        if ce - cs < conf:
            return False
        if bos_type == "bullish":
            arr = self._h
            peak_idx, peak = cs, self._h[self._ai(cs)]
            for i in range(cs, ce):
                if arr[self._ai(i)] > peak:
                    peak, peak_idx = arr[self._ai(i)], i
            return sum(1 for i in range(peak_idx + 1, ce) if arr[self._ai(i)] < peak) >= conf
        arr = self._l
        tr_idx, tr = cs, self._l[self._ai(cs)]
        for i in range(cs, ce):
            if arr[self._ai(i)] < tr:
                tr, tr_idx = arr[self._ai(i)], i
        return sum(1 for i in range(tr_idx + 1, ce) if arr[self._ai(i)] > tr) >= conf

    def _find_ob(self, T: int, bos_type: str, bos_idx: int, fib_0: float, fib_1: float,
                 range_size: float, ez_top: float, ez_bot: float, entry_fib: float) -> dict | None:
        mode = self._b["ob_mode"]
        if mode == "bos_only_wider_sl":
            wider = float(self._b["wider_sl_pct"])
            if wider <= 0:
                return None
            if bos_type == "bullish":
                ep = fib_0 - range_size * entry_fib
                sl = ep * (1.0 - wider)
                return {"type": "synthetic_wider", "high": ep, "low": sl,
                        "body_high": ep, "body_low": ep, "shrunk": False, "idx": bos_idx}
            ep = fib_0 + range_size * entry_fib
            sl = ep * (1.0 + wider)
            return {"type": "synthetic_wider", "high": sl, "low": ep,
                    "body_high": ep, "body_low": ep, "shrunk": False, "idx": bos_idx}
        if mode == "bos_only_no_ob":
            ep = fib_0 - range_size * entry_fib if bos_type == "bullish" else fib_0 + range_size * entry_fib
            return {"type": "synthetic", "high": ep, "low": ep,
                    "body_high": ep, "body_low": ep, "shrunk": False, "idx": bos_idx}
        if mode == "bos_plus_volume_cluster":
            return None  # volume cluster needs volume buffer; not used by shipped configs
        # default with_ob
        return self._find_best_ob_in_zone(T, bos_type, bos_idx, fib_0, fib_1,
                                          range_size, ez_top, ez_bot, entry_fib)

    def _find_best_ob_in_zone(self, T, bos_type, bos_idx, fib_0, fib_1, range_size,
                              ez_top, ez_bot, entry_fib) -> dict | None:
        search_start = max(1, bos_idx - int(self._a["ob_search_lookback"]))
        ref_price = (fib_0 + fib_1) / 2
        min_body = ref_price * 0.001
        H, L, O, C = self._h, self._l, self._o, self._c  # noqa: E741

        cands = []
        for i in range(search_start, bos_idx):
            ip = self._ai(i)
            po, pc2, ph, pl = O[ip - 1], C[ip - 1], H[ip - 1], L[ip - 1]
            co, cc, ch = O[ip], C[ip], H[ip]
            if bos_type == "bullish":
                if po > pc2 and co < cc and ch > ph:
                    if (po - pc2) < min_body:
                        continue
                    if ph >= ez_bot and pl <= ez_top:
                        cands.append({"type": "demand", "idx": i - 1, "high": ph, "low": pl,
                                      "body_high": po, "body_low": pc2})
            else:
                cl = L[ip]
                if po < pc2 and co > cc and cl < pl:
                    if (pc2 - po) < min_body:
                        continue
                    if pl <= ez_top and ph >= ez_bot:
                        cands.append({"type": "supply", "idx": i - 1, "high": ph, "low": pl,
                                      "body_high": pc2, "body_low": po})
        if not cands:
            return None

        valid = []
        for ob in cands:
            scan_start = max(ob["idx"] + 1, bos_idx + 1)
            mitig = shrunk = False
            ob_hi, ob_lo = ob["high"], ob["low"]
            for k in range(scan_start, T + 1):
                kp = self._ai(k)
                if ob["type"] == "demand":
                    if L[kp] < ob_hi:
                        if L[kp] > ob_lo:
                            ob_hi = L[kp]
                            shrunk = True
                        else:
                            mitig = True
                            break
                elif H[kp] > ob_lo:
                    if H[kp] < ob_hi:
                        ob_lo = H[kp]
                        shrunk = True
                    else:
                        mitig = True
                        break
            if not mitig:
                ob["shrunk"] = shrunk
                ob["high"] = ob_hi
                ob["low"] = ob_lo
                valid.append(ob)
        if not valid:
            return None
        untouched = [ob for ob in valid if not ob["shrunk"]]
        pool = untouched if untouched else valid
        if bos_type == "bullish":
            ideal = fib_0 - range_size * entry_fib
            pool.sort(key=lambda ob: abs(ob["high"] - ideal))
        else:
            ideal = fib_0 + range_size * entry_fib
            pool.sort(key=lambda ob: abs(ob["low"] - ideal))
        return pool[0]

    # ---------- df builders for classifier ----------
    def _intraday_df(self) -> pd.DataFrame:
        df = pd.DataFrame({"open": self._o, "high": self._h, "low": self._l,
                           "close": self._c}, index=pd.DatetimeIndex(self._t))
        return df

    def _daily_df(self) -> pd.DataFrame:
        if not self._daily:
            return pd.DataFrame(columns=["open", "high", "low", "close"])
        df = pd.DataFrame(self._daily).set_index("t")
        return df[["open", "high", "low", "close"]]

    # ---------- VHTF 1H confluence (closed-bar; audit #9 fix) ----------
    def _htf_allows(self, direction: str, last_ts: pd.Timestamp) -> bool:
        if self._htf_engine is None or not self._h1_bos_by_close:
            return True
        # last 1H bar CLOSED by this M15 bar's close (open + 15min)
        m15_close = last_ts + pd.Timedelta("15min")
        htf_bos = None
        for close_time, bos in self._h1_bos_by_close:
            if close_time <= m15_close:
                htf_bos = bos
            else:
                break
        if htf_bos is None:
            return True
        bos_type = "bullish" if direction == "long" else "bearish"
        return not (
            (bos_type == "bullish" and htf_bos == "bearish")
            or (bos_type == "bearish" and htf_bos == "bullish")
        )

    # ---------- order placement ----------
    def _place_from_signal(self, candle: Bar, meta: dict) -> None:
        direction = meta["direction"]
        if not self._htf_allows(direction, self._t[-1]):
            return
        sl = meta["sl_price_strategic"]
        tp_provisional = meta["tp_price_strategic"]
        order = OrderRequest(
            instrument=candle.symbol,
            direction=Direction.LONG if direction == "long" else Direction.SHORT,
            lots=float(self._b.get("lots", 1.0)), stop_price=float(sl), target_price=float(tp_provisional),
            max_bars_in_trade=int(self._a["max_bars_in_trade"]),
            # Phase 10 (#15): reference entry so the platform RiskGovernor can size
            # from risk% × balance ÷ |entry − stop| before the market fill is known.
            est_entry_price=float(meta["entry_price_strategic"]),
        )
        self.state["staged"] = {"direction": direction, "sl": float(sl), "rr": meta["rr_target"]}
        self.state["pending"] = True
        pending = self.account.place_order(order)
        self.state["pending_ticket"] = pending.ticket_id
        self.state["last_action"] = f"submitted_{direction}_{pending.ticket_id}"

    # ---------- position events ----------
    def _on_fill(self, event: FillEvent) -> None:
        staged = self.state.get("staged")
        if staged is None:
            return
        bps = float(self._a["entry_bps"])
        rr = staged["rr"]
        direction = staged["direction"]
        wider = float(self._b["wider_sl_pct"])
        is_wider = self._b["ob_mode"] == "bos_only_wider_sl" and wider > 0

        if direction == "long":
            est_entry = event.fill_price * (1 + bps)
            # SL: wider_sl mode = anchored to ACTUAL fill (the B5 FIX); else strategic.
            sl = est_entry * (1 - wider) if is_wider else staged["sl"]
            risk = est_entry - sl
            tp = est_entry + rr * risk
        else:
            est_entry = event.fill_price * (1 - bps)
            sl = est_entry * (1 + wider) if is_wider else staged["sl"]
            risk = sl - est_entry
            tp = est_entry - rr * risk

        # Gap-past-SL rejection (with_ob only; literal port of setup_trade's
        # `if sl >= est_entry: return None`). wider_sl SL is always on the safe
        # side of the fill so it never trips. Research skips at fill time; we
        # placed MARKET at signal so close now (live-correct: already offside).
        if not is_wider and (
            (direction == "long" and sl >= est_entry)
            or (direction == "short" and sl <= est_entry)
        ):
            self.account.close_position(event.ticket_id, reason="gap_past_sl")
            self.state["pending"] = False
            self.state["pending_ticket"] = None
            self.state["staged"] = None
            self.state["phase"] = "idle"
            self.state["last_action"] = "gap_past_sl_reject"
            return

        # Fill-anchored SL (wider mode) + TP. Plus register engine-native partial-TP
        # (filled intrabar at exact price BEFORE SL/TP, then SL→BE — mirrors research
        # _check_exit ordering; see replay_strategy partial handling). For partial_at_rr=0
        # (V10-V13) no partial is registered → engine does plain SL/TP/time-stop.
        partial_at_rr = float(self._b["partial_at_rr"])
        if partial_at_rr > 0:
            partial_price = (
                est_entry + partial_at_rr * risk if direction == "long"
                else est_entry - partial_at_rr * risk
            )
            self.account.modify_position(
                event.ticket_id, stop_price=float(sl), target_price=float(tp),
                partial_tp_price=float(partial_price),
                partial_tp_fraction=float(self._b["partial_fraction"]),
                move_sl_to_be_after_partial=bool(self._b["move_sl_to_be"]),
                reason="fill_anchor",
            )
        else:
            self.account.modify_position(
                event.ticket_id, stop_price=float(sl), target_price=float(tp),
                reason="fill_anchor",
            )
        self.state["open_ticket"] = event.ticket_id
        self.state["open_direction"] = direction
        self.state["open_entry"] = est_entry
        self.state["open_risk"] = risk
        self.state["partial_taken"] = False
        self.state["pending"] = False
        self.state["pending_ticket"] = None
        self.state["staged"] = None
        self.state["phase"] = "in_position"
        self.state["last_action"] = f"filled_{event.ticket_id}"

    def _on_close(self, event: CloseEvent) -> None:
        if self.state.get("open_ticket") != event.ticket_id:
            return
        self.state["trades_total"] += 1
        if event.r_multiple is not None and event.r_multiple < 0:
            self.state["losses"] += 1
        else:
            self.state["wins"] += 1
        self.state["open_ticket"] = None
        self.state["open_direction"] = None
        self.state["open_entry"] = None
        self.state["open_risk"] = None
        self.state["partial_taken"] = False
        self.state["phase"] = "idle"
        self.state["last_action"] = f"closed_{event.exit_reason}"

    def _on_reject(self, event: RejectedSignal) -> None:
        if self.state.get("pending_ticket") == event.ticket_id or self.state.get("pending"):
            self.state["pending"] = False
            self.state["pending_ticket"] = None
            self.state["staged"] = None
            self.state["last_action"] = f"rejected_{event.reason}"
