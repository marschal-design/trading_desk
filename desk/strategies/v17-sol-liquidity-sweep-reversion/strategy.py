"""V17 SOL Liquidity Sweep Reversion — literal port of the research implementation (v1.1.0).

Reconciliation surfaced 0% trade-time overlap between an earlier helper-abstracted
port (v1.0.0) and the research baseline. Investigation showed the platform helper
APIs had accumulated subtle semantic divergence from the research's own
implementation, so v1.1.0 replaces them with a literal port: the research's
`extract_signal_for_bar` and its components are carried over verbatim, wrapped in
the StrategyBase v2 interface.

What stays:
  - State machine: idle → sweep_seen → fvg_pending → in_position
  - V17 ship config: htf_bias_mode="allow_flat", loss_cap_r=-1.5,
    skip_hours_utc=[6,12,23]
  - Diagnostic counters (a mirror of the research's _diag) for ongoing reconciliation
  - StrategyBase v2 lifecycle + position event handling
  - module.json: magic=17001, V17 baseline metadata, helper deps reduced

What's literal-ported:
  - LiquiditySweepDetector, HtfBiasFilter, BalanceShiftDetector5M classes
  - detect_fvg_in_window(), precompute_swings(), wilder_atr(),
    passes_chop_exhaustion() functions
  - _step_detect_sweep, _step_check_fvg, _step_check_bs flow
  - Pull-model timing (M5 bar triggers full pipeline scan)
  - setup_trade SL/TP1/TP2 + liquidity lookup logic

What's adapted to platform:
  - On-candle event interface (Bar arrives one-at-a-time, not as full DF)
  - DataFrame mirrors maintained incrementally from M5/H1/H4 events
  - place_order/close_position/modify_position via AccountHandle
  - State serialization for crash recovery (bars stored as JSON-safe list,
    pandas mirrors rebuilt on init)

Helper deps reduced from 8 to 3 (atr_helper, partial_exit_helper,
risk_calculator). The 5 detection helpers (swing_tracker, bos_detector,
fvg_detector, liquidity_sweep_detector, htf_bias_calculator) are NOT used
by this template — the research's own code is used directly.
"""

from __future__ import annotations

import json
from datetime import datetime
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

# Multi-TF rolling buffer caps (JSON-stored as lists; pandas mirrors built on demand).
M5_BUFFER_BARS = 200
H1_BUFFER_BARS = 100
H4_BUFFER_BARS = 80

# ---------------------------------------------------------------------------
# Constants (literal port of the research spec — DO NOT TUNE WITHOUT
# RE-VALIDATION; see docs/BACKTEST_RESULTS.md)
# ---------------------------------------------------------------------------
SWING_N_1H = 2
SWING_N_5M = 2
ATR_PERIOD = 14
HTF_BIAS_EMA_PERIOD = 50

SWEEP_LOOKBACK_BARS_1H = 30
SWEEP_MIN_ATR_FRAC = 0.3
HTF_BIAS_SLOPE_LOOKBACK = 4

FVG_OB_OVERLAP_FRAC = 0.50
FVG_MIN_HEIGHT_ATR_FRAC = 0.5
FVG_WINDOW_AFTER_SWEEP = 8

BS_WINDOW_AFTER_FVG_5M = 144
BS_DISPLACEMENT_MIN_ATR_5M = 1.0
SL_BUFFER_ATR_5M = 0.2

AP1_MIN_BODY_BEYOND_FRAC = 0.50
AP2_MAX_RANGE_VS_ATR = 2.0
AP3_CHOP_STD_RATIO = 0.5
AP3_BREAK_VS_CHOP = 1.5

MIN_TP1_RR = 1.0
COOLDOWN_BARS_5M = 24
TARGET_LOOKBACK_1H = 20
TARGET_LOOKBACK_4H = 50
PARTIAL_FRACTION_TP1 = 0.5
FALLBACK_TP2_RR = 2.5


# ---------------------------------------------------------------------------
# Inline helpers (literal port of the research implementation)
# ---------------------------------------------------------------------------


def wilder_atr(history: pd.DataFrame, period: int = ATR_PERIOD) -> float:
    if len(history) < period:
        return 0.0
    h = history["high"].values
    l = history["low"].values  # noqa: E741
    c = history["close"].values
    pc = np.roll(c, 1)
    pc[0] = c[0]
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    atr = pd.Series(tr).ewm(alpha=1.0 / period, adjust=False).mean()
    return float(atr.iloc[-1])


def precompute_swings(df: pd.DataFrame, n: int = 2) -> tuple[list[dict], list[dict]]:
    """Return (swing_highs, swing_lows) lists with {idx, time, price}.
    Each swing is confirmed (lag n bars right). Literal port from research.
    """
    h = df["high"].values
    l = df["low"].values  # noqa: E741
    ts = df.index
    n_bars = len(df)
    sh, sl = [], []
    for j in range(n, n_bars - n):
        wh = h[j - n: j + n + 1]
        wl = l[j - n: j + n + 1]
        if h[j] == wh.max() and (h[j] > wh[:n].max() or h[j] > wh[n + 1:].max()):
            sh.append({"idx": j, "time": ts[j + n], "price": float(h[j])})
        if l[j] == wl.min() and (l[j] < wl[:n].min() or l[j] < wl[n + 1:].min()):
            sl.append({"idx": j, "time": ts[j + n], "price": float(l[j])})
    return sh, sl


def passes_chop_exhaustion(history: pd.DataFrame) -> bool:
    if len(history) < 9:
        return True
    prior = history.iloc[-9:-1]
    cur = history.iloc[-1]
    prior_ranges = (prior["high"] - prior["low"]).values
    if prior_ranges.mean() == 0:
        return True
    if prior_ranges.std() / prior_ranges.mean() >= AP3_CHOP_STD_RATIO:
        return True
    cur_range = float(cur["high"] - cur["low"])
    return cur_range <= AP3_BREAK_VS_CHOP * float(prior_ranges.mean())


def detect_fvg_in_window(
    df_1h: pd.DataFrame, start_idx: int, end_idx: int,
    expected_direction: str, sweep_zone: tuple[float, float], atr_1h: float,
) -> dict | None:
    """Look for a 3-bar FVG with activation within [start_idx, end_idx] (inclusive)
    matching expected_direction, ≥ FVG_OB_OVERLAP_FRAC inside sweep_zone, and
    ≥ FVG_MIN_HEIGHT_ATR_FRAC × atr_1h height. Literal port from research.
    """
    sweep_low, sweep_high = sweep_zone
    h = df_1h["high"].values
    l = df_1h["low"].values  # noqa: E741
    for i in range(max(1, start_idx), min(len(df_1h) - 1, end_idx + 1)):
        if expected_direction == "long" and l[i + 1] > h[i - 1]:
            zone_low = float(h[i - 1])
            zone_high = float(l[i + 1])
        elif expected_direction == "short" and h[i + 1] < l[i - 1]:
            zone_low = float(h[i + 1])
            zone_high = float(l[i - 1])
        else:
            continue
        fvg_height = zone_high - zone_low
        if fvg_height < FVG_MIN_HEIGHT_ATR_FRAC * atr_1h:
            continue
        overlap_low = max(zone_low, sweep_low)
        overlap_high = min(zone_high, sweep_high)
        overlap = max(0, overlap_high - overlap_low)
        if overlap / fvg_height < FVG_OB_OVERLAP_FRAC:
            continue
        return {
            "zone_low": zone_low, "zone_high": zone_high,
            "activation_idx_1h": i + 1, "activation_time": df_1h.index[i + 1],
            "height": fvg_height,
        }
    return None


# ---------------------------------------------------------------------------
# Inline detection classes (literal port of the research implementation)
# ---------------------------------------------------------------------------


class HtfBiasFilter:
    """4H EMA(50) slope direction. Updated lazily by timestamp lookup."""

    def __init__(self, df_4h: pd.DataFrame, ema_period: int = HTF_BIAS_EMA_PERIOD) -> None:
        self.df = df_4h.copy()
        self.df["ema"] = self.df["close"].ewm(span=ema_period, adjust=False).mean()

    def slope_at(self, as_of_time, lookback: int = HTF_BIAS_SLOPE_LOOKBACK) -> str | None:
        visible = self.df[self.df.index <= as_of_time]
        if len(visible) < lookback + 1:
            return None
        cur = visible["ema"].iloc[-1]
        past = visible["ema"].iloc[-(lookback + 1)]
        if not (np.isfinite(cur) and np.isfinite(past)):
            return None
        diff = (cur - past) / past
        if diff > 0.005:
            return "up"
        if diff < -0.005:
            return "down"
        return "flat"


class LiquiditySweepDetector:
    """Detects wick-beyond-swing + close-back-inside sweep events on 1H."""

    def __init__(self, df_1h: pd.DataFrame, swing_n: int = SWING_N_1H) -> None:
        self.df = df_1h
        self.swing_highs, self.swing_lows = precompute_swings(df_1h, n=swing_n)
        h = df_1h["high"].values
        l = df_1h["low"].values  # noqa: E741
        c = df_1h["close"].values
        pc = np.roll(c, 1)
        pc[0] = c[0]
        tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
        self.atr_series = pd.Series(tr, index=df_1h.index).ewm(
            alpha=1.0 / ATR_PERIOD, adjust=False).mean()

    def detect_at(self, as_of_time) -> dict | None:
        visible = self.df[self.df.index <= as_of_time]
        if len(visible) < SWEEP_LOOKBACK_BARS_1H:
            return None
        cur_bar_idx = len(visible) - 1
        cur_bar_time = visible.index[-1]
        atr = float(self.atr_series.loc[cur_bar_time])
        if not np.isfinite(atr) or atr <= 0:
            return None

        cutoff_idx = cur_bar_idx - SWEEP_LOOKBACK_BARS_1H
        relevant_highs = [
            s for s in self.swing_highs
            if s["time"] <= cur_bar_time and s["idx"] >= cutoff_idx and s["idx"] < cur_bar_idx
        ]
        relevant_lows = [
            s for s in self.swing_lows
            if s["time"] <= cur_bar_time and s["idx"] >= cutoff_idx and s["idx"] < cur_bar_idx
        ]

        # UP sweep check (against most recent swing high)
        for sh in relevant_highs[::-1]:
            sweep_level = sh["price"] + SWEEP_MIN_ATR_FRAC * atr
            cur_high = float(visible["high"].iloc[-1])
            cur_close = float(visible["close"].iloc[-1])
            if cur_high < sweep_level:
                continue
            if cur_close < sh["price"]:
                return {
                    "direction": "up", "swing_level": sh["price"],
                    "wick_extreme": cur_high, "sweep_bar_idx_1h": cur_bar_idx,
                    "sweep_bar_time": cur_bar_time, "atr_1h": atr,
                }
            if cur_bar_idx >= 1:
                prev_high = float(visible["high"].iloc[-2])
                prev_close = float(visible["close"].iloc[-2])
                if prev_high >= sweep_level and prev_close >= sh["price"] and cur_close < sh["price"]:
                    return {
                        "direction": "up", "swing_level": sh["price"],
                        "wick_extreme": prev_high, "sweep_bar_idx_1h": cur_bar_idx - 1,
                        "sweep_bar_time": visible.index[-2], "atr_1h": atr,
                    }
            break

        # DOWN sweep check (against most recent swing low)
        for sl in relevant_lows[::-1]:
            sweep_level = sl["price"] - SWEEP_MIN_ATR_FRAC * atr
            cur_low = float(visible["low"].iloc[-1])
            cur_close = float(visible["close"].iloc[-1])
            if cur_low > sweep_level:
                continue
            if cur_close > sl["price"]:
                return {
                    "direction": "down", "swing_level": sl["price"],
                    "wick_extreme": cur_low, "sweep_bar_idx_1h": cur_bar_idx,
                    "sweep_bar_time": cur_bar_time, "atr_1h": atr,
                }
            if cur_bar_idx >= 1:
                prev_low = float(visible["low"].iloc[-2])
                prev_close = float(visible["close"].iloc[-2])
                if prev_low <= sweep_level and prev_close <= sl["price"] and cur_close > sl["price"]:
                    return {
                        "direction": "down", "swing_level": sl["price"],
                        "wick_extreme": prev_low, "sweep_bar_idx_1h": cur_bar_idx - 1,
                        "sweep_bar_time": visible.index[-2], "atr_1h": atr,
                    }
            break
        return None


class BalanceShiftDetector5M:
    """Incremental 5M swing tracker + BS detection. Literal port from research.

    Maintains _last_swing_high/_last_swing_low incrementally as history grows.
    On each call, updates swings from where we left off, then checks if the
    LATEST bar is a BS in the expected direction.
    """

    def __init__(self) -> None:
        self._last_swing_high: float | None = None
        self._last_swing_low: float | None = None
        self._last_history_len_seen: int = 0

    def reset(self) -> None:
        self._last_swing_high = None
        self._last_swing_low = None
        self._last_history_len_seen = 0

    def update_and_detect_bs(
        self, history_5m: pd.DataFrame, expected_direction: str, atr_5m: float,
    ) -> dict | None:
        n = len(history_5m)
        if n < 2 * SWING_N_5M + 1:
            self._last_history_len_seen = n
            return None
        h = history_5m["high"].values
        l = history_5m["low"].values  # noqa: E741
        start_j = max(SWING_N_5M, self._last_history_len_seen - SWING_N_5M)
        end_j = n - 1 - SWING_N_5M
        for j in range(start_j, end_j + 1):
            wh = h[j - SWING_N_5M: j + SWING_N_5M + 1]
            wl = l[j - SWING_N_5M: j + SWING_N_5M + 1]
            if h[j] == wh.max() and (
                h[j] > wh[:SWING_N_5M].max() or h[j] > wh[SWING_N_5M + 1:].max()
            ):
                self._last_swing_high = float(h[j])
            if l[j] == wl.min() and (
                l[j] < wl[:SWING_N_5M].min() or l[j] < wl[SWING_N_5M + 1:].min()
            ):
                self._last_swing_low = float(l[j])
        self._last_history_len_seen = n

        cur = history_5m.iloc[-1]
        close = float(cur["close"])
        open_ = float(cur["open"])
        body = abs(close - open_)
        cur_range = float(cur["high"] - cur["low"])
        if body == 0 or cur_range == 0:
            return None
        if cur_range < BS_DISPLACEMENT_MIN_ATR_5M * atr_5m:
            return None
        if cur_range > AP2_MAX_RANGE_VS_ATR * atr_5m:
            return None

        if (
            expected_direction == "long"
            and self._last_swing_high is not None
            and close > self._last_swing_high
        ):
            beyond = close - self._last_swing_high
            if beyond >= AP1_MIN_BODY_BEYOND_FRAC * body:
                return {
                    "direction": "long",
                    "displacement_high": float(cur["high"]),
                    "displacement_low": float(cur["low"]),
                    "displacement_close": close,
                    "swing_broken": self._last_swing_high,
                }
        elif (
            expected_direction == "short"
            and self._last_swing_low is not None
            and close < self._last_swing_low
        ):
            beyond = self._last_swing_low - close
            if beyond >= AP1_MIN_BODY_BEYOND_FRAC * body:
                return {
                    "direction": "short",
                    "displacement_high": float(cur["high"]),
                    "displacement_low": float(cur["low"]),
                    "displacement_close": close,
                    "swing_broken": self._last_swing_low,
                }
        return None


# ---------------------------------------------------------------------------
# Strategy class
# ---------------------------------------------------------------------------


class V17SolLiquiditySweepReversion(StrategyBase):
    """V17 SOL Liquidity Sweep Reversion — literal port (v1.1.0).

    Pull-model: M5 bar event triggers full pipeline scan over all TFs.
    HtfBiasFilter, LiquiditySweepDetector, BalanceShiftDetector5M
    instantiated lazily on first M5 candle that has enough H1/H4 context.
    """

    name = "v17-sol-liquidity-sweep-reversion"
    magic_base = 17001
    template_version = "1.1.0"

    # ---------- Lifecycle ----------

    def init(self) -> bool:
        cfg_path = self.instance_path / "config.json"
        if cfg_path.exists():
            self.config = json.loads(cfg_path.read_text(encoding="utf-8"))
        else:
            default_path = Path(__file__).parent / "default_config.json"
            self.config = json.loads(default_path.read_text(encoding="utf-8"))

        self._locked = self.config["bucket_a_locked"]
        self._overrideable = self.config["bucket_b_overrideable"]

        self.state = {
            # State machine
            "phase": "idle",
            "expected_trade_direction": None,
            "sweep_info": None,
            "sweep_zone": None,
            "fvg_info": None,
            "fvg_activation_time_iso": None,
            "fvg_activation_bar_5m_idx": None,
            "last_exit_bar_5m_idx": None,

            # JSON-safe bar buffers (pandas mirrors built lazily on demand)
            "m5_bars": [],
            "h1_bars": [],
            "h4_bars": [],

            # Position tracking (interface v2)
            "pending": False,
            "pending_ticket": None,
            "open_ticket": None,
            "open_direction": None,
            "open_entry_price": None,
            "open_initial_sl": None,
            "open_tp1_price": None,
            "open_tp2_price": None,
            "open_lots": None,
            "open_bars_in_trade_m5": 0,
            "open_entry_bar_5m_idx": None,
            "partial_taken": False,
            "be_moved": False,

            # Observability
            "candles_seen": {"M5": 0, "H1": 0, "H4": 0},
            "last_action": "init",
            "last_close_reason": None,
            "trades_total": 0,
            "wins": 0,
            "losses": 0,

            # Diagnostic counters (research _diag mirror)
            "diag_sweeps_seen": 0,
            "diag_sweeps_invalidated_no_bias": 0,
            "diag_sweeps_invalidated_no_fvg": 0,
            "diag_fvgs_seen": 0,
            "diag_fvgs_invalidated_no_bs": 0,
            "diag_bs_seen": 0,
            "diag_signals_emitted": 0,
            "diag_signals_skipped_cooldown": 0,
            "diag_signals_skipped_chop": 0,

            # Entry staging
            "staged_entry": None,
        }

        self.account: AccountHandle | None = None
        # Components instantiated on first M5 candle that has enough H1/H4 context
        self._sweep_det: LiquiditySweepDetector | None = None
        self._bias: HtfBiasFilter | None = None
        self._bs_det: BalanceShiftDetector5M = BalanceShiftDetector5M()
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
            self.account.close_position(
                self.state["open_ticket"], reason="crisis_kill",
            )
        self.state["open_ticket"] = None
        self.state["open_direction"] = None
        self.state["pending"] = False
        self.state["pending_ticket"] = None
        self._reset_pipeline()
        self.state["last_action"] = "killed"
        return True

    # ---------- Observability ----------

    def heartbeat(self) -> dict[str, Any]:
        return {
            "status": "running",
            "last_action": self.state["last_action"],
            "phase": self.state["phase"],
            "open_positions_count": 1 if self.state.get("open_ticket") else 0,
            "pending_count": 1 if self.state.get("pending_ticket") else 0,
            "candles_seen_m5": self.state["candles_seen"]["M5"],
            "candles_seen_h1": self.state["candles_seen"]["H1"],
            "candles_seen_h4": self.state["candles_seen"]["H4"],
            "trades_total": self.state["trades_total"],
            "wins": self.state["wins"],
            "losses": self.state["losses"],
        }

    def get_state(self) -> dict[str, Any]:
        return dict(self.state)

    def update_config(self, diff: dict[str, Any]) -> bool:
        bucket_a_keys = set(self._locked.keys()) - {"_comment"}
        for key in diff:
            if key in bucket_a_keys:
                return False
        self._overrideable.update(diff)
        self.config["bucket_b_overrideable"] = self._overrideable
        return True

    # ---------- Event handlers ----------

    def on_candle(self, candle: Bar) -> None:
        if self.account is None:
            return
        tf = str(candle.timeframe)
        if tf not in ("M5", "H1", "H4"):
            return
        self.state["candles_seen"][tf] += 1
        bar_dict = self._bar_to_dict(candle)
        if tf == "H4":
            self._append_capped(self.state["h4_bars"], bar_dict, H4_BUFFER_BARS)
            self._bias = None  # invalidate cached HtfBiasFilter; rebuild on next M5
        elif tf == "H1":
            self._append_capped(self.state["h1_bars"], bar_dict, H1_BUFFER_BARS)
            self._sweep_det = None  # invalidate cached detector
        else:  # M5
            self._append_capped(self.state["m5_bars"], bar_dict, M5_BUFFER_BARS)
            self._on_m5(candle)

    def on_position_update(self, event: PositionUpdateEvent) -> None:
        if isinstance(event, FillEvent):
            self._on_fill(event)
        elif isinstance(event, CloseEvent):
            self._on_close(event)
        elif isinstance(event, RejectedSignal):
            self._on_reject(event)

    # ---------- M5 pull-model pipeline (literal port of extract_signal_for_bar) ----------

    def _on_m5(self, candle: Bar) -> None:
        # Position management ALWAYS runs first if open
        if self.state["phase"] == "in_position":
            self.state["open_bars_in_trade_m5"] += 1
            self._manage_open_position(candle)
            return

        # Need enough M5 history before pipeline can fire (research check: n < 50)
        if len(self.state["m5_bars"]) < 50:
            return

        # Pipeline: phase routes to detector step
        cur_time = candle.open_time_utc
        m5_bar_idx = self.state["candles_seen"]["M5"] - 1

        if self.state["phase"] == "idle":
            self._step_detect_sweep(cur_time)
        elif self.state["phase"] == "sweep_seen":
            self._step_check_fvg(cur_time, m5_bar_idx)
        elif self.state["phase"] == "fvg_pending":
            self._step_check_bs(candle, cur_time, m5_bar_idx)

    def _step_detect_sweep(self, cur_time: datetime) -> None:
        """Literal port of research _step_detect_sweep."""
        # Guard: LiquiditySweepDetector needs at least 1 H1 bar to construct
        # (precompute_swings + ATR series). Research had df_1h preloaded; we
        # build incrementally and may have empty buffer at M5 buffer warmup.
        if len(self.state["h1_bars"]) < SWEEP_LOOKBACK_BARS_1H:
            return
        if self._sweep_det is None:
            self._sweep_det = LiquiditySweepDetector(self._df_h1())

        sweep = self._sweep_det.detect_at(cur_time)
        if sweep is None:
            return
        self.state["diag_sweeps_seen"] += 1

        expected_dir = "short" if sweep["direction"] == "up" else "long"
        htf_mode = self._locked["htf_bias_mode"]

        if htf_mode != "disabled":
            if self._bias is None:
                self._bias = HtfBiasFilter(self._df_h4())
            slope = self._bias.slope_at(cur_time)
            if slope is None:
                return
            if htf_mode == "strict":
                if expected_dir == "short" and slope == "up":
                    self.state["diag_sweeps_invalidated_no_bias"] += 1
                    return
                if expected_dir == "long" and slope == "down":
                    self.state["diag_sweeps_invalidated_no_bias"] += 1
                    return
            elif htf_mode == "allow_flat":
                visible = self._bias.df[self._bias.df.index <= cur_time]
                if len(visible) > HTF_BIAS_SLOPE_LOOKBACK:
                    try:
                        cur_ema = visible["ema"].iloc[-1]
                        past_ema = visible["ema"].iloc[-(HTF_BIAS_SLOPE_LOOKBACK + 1)]
                        diff_pct = (cur_ema - past_ema) / past_ema
                        if expected_dir == "short" and diff_pct > 0.015:
                            self.state["diag_sweeps_invalidated_no_bias"] += 1
                            return
                        if expected_dir == "long" and diff_pct < -0.015:
                            self.state["diag_sweeps_invalidated_no_bias"] += 1
                            return
                    except (IndexError, KeyError):
                        return

        # Transition to sweep_seen
        self.state["phase"] = "sweep_seen"
        self.state["expected_trade_direction"] = expected_dir
        # Serialize sweep_info with ISO timestamp (datetime not JSON-safe)
        self.state["sweep_info"] = {
            **sweep,
            "sweep_bar_time": sweep["sweep_bar_time"].isoformat()
            if hasattr(sweep["sweep_bar_time"], "isoformat") else str(sweep["sweep_bar_time"]),
        }
        if sweep["direction"] == "up":
            self.state["sweep_zone"] = (sweep["swing_level"], sweep["wick_extreme"])
        else:
            self.state["sweep_zone"] = (sweep["wick_extreme"], sweep["swing_level"])
        self.state["last_action"] = f"sweep_detected_{sweep['direction']}"

    def _step_check_fvg(self, cur_time: datetime, m5_bar_idx: int) -> None:
        """Literal port of research _step_check_fvg."""
        df_1h = self._df_h1()
        visible_1h = df_1h[df_1h.index <= cur_time]
        if visible_1h.empty:
            return
        cur_1h_idx_visible = len(visible_1h) - 1

        # sweep_bar_idx_1h was recorded against full df at sweep time. For
        # incremental buffer mode: compute bars-since-sweep by timestamp diff.
        sweep_time_iso = self.state["sweep_info"]["sweep_bar_time"]
        sweep_time = (
            datetime.fromisoformat(sweep_time_iso)
            if isinstance(sweep_time_iso, str) else sweep_time_iso
        )
        # Count H1 bars between sweep_time and cur_time (inclusive of sweep bar)
        bars_since_sweep_1h = int((visible_1h.index > sweep_time).sum())

        if bars_since_sweep_1h > FVG_WINDOW_AFTER_SWEEP:
            self.state["diag_sweeps_invalidated_no_fvg"] += 1
            self._reset_pipeline()
            return

        # Find sweep_bar_idx in visible_1h
        sweep_matches = visible_1h.index.get_indexer([pd.Timestamp(sweep_time)])
        if sweep_matches[0] == -1:
            return  # sweep bar not in current visible window
        sweep_idx_visible = int(sweep_matches[0])

        fvg = detect_fvg_in_window(
            visible_1h, sweep_idx_visible, cur_1h_idx_visible,
            expected_direction=self.state["expected_trade_direction"],
            sweep_zone=self.state["sweep_zone"],
            atr_1h=self.state["sweep_info"]["atr_1h"],
        )
        if fvg is None:
            return
        self.state["diag_fvgs_seen"] += 1
        self.state["phase"] = "fvg_pending"
        # Serialize FVG with ISO timestamp
        self.state["fvg_info"] = {
            "zone_low": fvg["zone_low"], "zone_high": fvg["zone_high"],
            "height": fvg["height"],
        }
        self.state["fvg_activation_time_iso"] = (
            fvg["activation_time"].isoformat()
            if hasattr(fvg["activation_time"], "isoformat")
            else str(fvg["activation_time"])
        )
        self.state["fvg_activation_bar_5m_idx"] = m5_bar_idx
        self.state["last_action"] = "fvg_activated"
        # Reset BS detector so it picks up fresh incremental swing tracking
        self._bs_det.reset()

    def _step_check_bs(self, candle: Bar, cur_time: datetime, m5_bar_idx: int) -> None:
        """Literal port of research _step_check_bs."""
        fvg_act_iso = self.state["fvg_activation_time_iso"]
        fvg_act_time = (
            datetime.fromisoformat(fvg_act_iso) if isinstance(fvg_act_iso, str) else fvg_act_iso
        )
        time_since_fvg_min = (cur_time - fvg_act_time).total_seconds() / 60.0
        if time_since_fvg_min > BS_WINDOW_AFTER_FVG_5M * 5:
            self.state["diag_fvgs_invalidated_no_bs"] += 1
            self._reset_pipeline()
            return

        df_5m = self._df_m5()
        atr_5m = wilder_atr(df_5m, ATR_PERIOD)
        if atr_5m <= 0:
            return

        expected_dir = self.state["expected_trade_direction"]
        bs = self._bs_det.update_and_detect_bs(df_5m, expected_dir, atr_5m)
        if bs is None:
            return
        self.state["diag_bs_seen"] += 1

        if not passes_chop_exhaustion(df_5m):
            self.state["diag_signals_skipped_chop"] += 1
            self._reset_pipeline()
            return

        # Cooldown
        last_exit = self.state["last_exit_bar_5m_idx"]
        if last_exit is not None and (m5_bar_idx - last_exit) < COOLDOWN_BARS_5M:
            self.state["diag_signals_skipped_cooldown"] += 1
            self._reset_pipeline()
            return

        # Skip hours UTC
        if cur_time.hour in set(self._locked["skip_hours_utc"]):
            self.state["diag_signals_skipped_chop"] += 1  # research reuses this counter
            self._reset_pipeline()
            return

        # Emit signal → setup trade
        self.state["diag_signals_emitted"] += 1
        self._setup_and_place_trade(candle, bs, atr_5m, expected_dir, m5_bar_idx)

    def _setup_and_place_trade(
        self, candle: Bar, bs: dict, atr_5m: float, direction: str, m5_bar_idx: int,
    ) -> None:
        """Literal port of research setup_trade. Computes SL/TP1/TP2 + places MARKET."""
        entry_price = candle.close  # platform will fill MARKET at next-bar-open

        if direction == "short":
            stop_price = bs["displacement_high"] + self._locked["sl_buffer_atr_5m"] * atr_5m
        else:
            stop_price = bs["displacement_low"] - self._locked["sl_buffer_atr_5m"] * atr_5m

        if direction == "long" and stop_price >= entry_price:
            self._reset_pipeline()
            return
        if direction == "short" and stop_price <= entry_price:
            self._reset_pipeline()
            return
        risk = abs(entry_price - stop_price)
        if risk <= 0:
            self._reset_pipeline()
            return

        # TP1 — nearest 1H liquidity
        tp1 = self._find_nearest_liquidity_1h(direction, entry_price, candle.open_time_utc)
        if tp1 is None:
            tp1 = self._find_nearest_liquidity_5m(direction, entry_price)
        if tp1 is None:
            self._reset_pipeline()
            return
        tp1_rr = abs(tp1 - entry_price) / risk
        if tp1_rr < self._locked["min_tp1_rr"]:
            self._reset_pipeline()
            return

        # TP2 — nearest 4H liquidity, fallback to fixed RR
        tp2 = self._find_nearest_liquidity_4h(direction, entry_price, candle.open_time_utc)
        if tp2 is None:
            tp2 = (
                entry_price + self._locked["fallback_tp2_rr"] * risk
                if direction == "long"
                else entry_price - self._locked["fallback_tp2_rr"] * risk
            )
        if direction == "long" and tp2 <= tp1:
            tp2 = entry_price + self._locked["fallback_tp2_rr"] * risk
        if direction == "short" and tp2 >= tp1:
            tp2 = entry_price - self._locked["fallback_tp2_rr"] * risk

        # Lot sizing — placeholder 0.1; full risk_calculator integration in 7k.7
        lots = 0.1
        order = OrderRequest(
            instrument=candle.symbol,
            direction=Direction.LONG if direction == "long" else Direction.SHORT,
            lots=lots, stop_price=stop_price, target_price=tp2,
        )
        self.state["staged_entry"] = {
            "stop_price": stop_price, "tp1_price": tp1, "tp2_price": tp2,
            "lots": lots, "direction": direction.upper(),
            "entry_bar_5m_idx": m5_bar_idx,
        }
        self.state["pending"] = True
        pending = self.account.place_order(order)
        self.state["pending_ticket"] = pending.ticket_id
        self.state["last_action"] = f"submitted_{direction}_ticket_{pending.ticket_id}"

    def _find_nearest_liquidity_1h(
        self, direction: str, entry_price: float, as_of_time: datetime,
    ) -> float | None:
        df = self._df_h1()
        visible = df[df.index <= as_of_time]
        if len(visible) < self._locked["target_lookback_1h"] + 5:
            return None
        recent = visible.iloc[-self._locked["target_lookback_1h"]:]
        if direction == "long":
            highs = recent["high"].values
            above = [c for c in highs if c > entry_price * 1.0001]
            return float(min(above)) if above else None
        lows = recent["low"].values
        below = [c for c in lows if c < entry_price * 0.9999]
        return float(max(below)) if below else None

    def _find_nearest_liquidity_4h(
        self, direction: str, entry_price: float, as_of_time: datetime,
    ) -> float | None:
        df = self._df_h4()
        visible = df[df.index <= as_of_time]
        if len(visible) < self._locked["target_lookback_4h"] + 5:
            return None
        recent = visible.iloc[-self._locked["target_lookback_4h"]:]
        if direction == "long":
            highs = recent["high"].values
            above = [c for c in highs if c > entry_price * 1.0001]
            return float(min(above)) if above else None
        lows = recent["low"].values
        below = [c for c in lows if c < entry_price * 0.9999]
        return float(max(below)) if below else None

    def _find_nearest_liquidity_5m(
        self, direction: str, entry_price: float,
    ) -> float | None:
        df = self._df_m5()
        if len(df) < 50:
            return None
        recent = df.iloc[-50:]
        if direction == "long":
            highs = recent["high"].values
            above = [c for c in highs if c > entry_price * 1.0005]
            return float(min(above)) if above else None
        lows = recent["low"].values
        below = [c for c in lows if c < entry_price * 0.9995]
        return float(max(below)) if below else None

    # ---------- Position management ----------

    def _manage_open_position(self, candle: Bar) -> None:
        if self.state["open_ticket"] is None:
            return
        direction = self.state["open_direction"].lower()
        entry_price = self.state["open_entry_price"]
        tp1_price = self.state["open_tp1_price"]

        # Partial at TP1
        if not self.state["partial_taken"]:
            hit_tp1 = (
                (direction == "long" and candle.close >= tp1_price)
                or (direction == "short" and candle.close <= tp1_price)
            )
            if hit_tp1:
                self.account.close_position(
                    self.state["open_ticket"],
                    reason="partial_tp1", fraction=self._locked["partial_fraction_tp1"],
                )
                self.account.modify_position(
                    self.state["open_ticket"],
                    stop_price=entry_price, reason="be_move",
                )
                self.state["partial_taken"] = True
                self.state["be_moved"] = True
                self.state["last_action"] = "partial_tp1_done"
                return

        # Time stop
        if self.state["open_bars_in_trade_m5"] >= self._locked["cooldown_bars_5m"]:
            self.account.close_position(
                self.state["open_ticket"], reason="time_stop", fraction=1.0,
            )
            self.state["last_action"] = "time_stop_close"

    # ---------- Position event handlers ----------

    def _on_fill(self, event: FillEvent) -> None:
        staged = self.state.get("staged_entry")
        if staged is None:
            return
        if (
            self.state.get("pending_ticket") == event.ticket_id
            or self.state.get("pending")
        ):
            self.state["open_ticket"] = event.ticket_id
            self.state["open_direction"] = staged["direction"]
            self.state["open_entry_price"] = event.fill_price
            self.state["open_initial_sl"] = staged["stop_price"]
            self.state["open_tp1_price"] = staged["tp1_price"]
            self.state["open_tp2_price"] = staged["tp2_price"]
            self.state["open_lots"] = staged["lots"]
            self.state["open_bars_in_trade_m5"] = 0
            self.state["open_entry_bar_5m_idx"] = staged.get("entry_bar_5m_idx")
            self.state["partial_taken"] = False
            self.state["be_moved"] = False
            self.state["pending"] = False
            self.state["pending_ticket"] = None
            self.state["staged_entry"] = None
            self.state["phase"] = "in_position"
            self.state["last_action"] = f"filled_ticket_{event.ticket_id}"

    def _on_close(self, event: CloseEvent) -> None:
        if self.state.get("open_ticket") != event.ticket_id:
            return
        entry_price = self.state.get("open_entry_price")
        direction = self.state.get("open_direction", "LONG")
        realized_r = None
        if entry_price is not None and self.state.get("open_initial_sl") is not None:
            sl_dist = abs(entry_price - self.state["open_initial_sl"])
            if sl_dist > 0:
                price_delta = (
                    event.exit_price - entry_price if direction == "LONG"
                    else entry_price - event.exit_price
                )
                realized_r = price_delta / sl_dist

        is_loss = realized_r is not None and realized_r < 0
        self.state["trades_total"] += 1
        if is_loss:
            self.state["losses"] += 1
        else:
            self.state["wins"] += 1
        # Set cooldown anchor (research uses _last_exit_bar_idx)
        self.state["last_exit_bar_5m_idx"] = self.state["candles_seen"]["M5"] - 1

        self.state["last_close_reason"] = event.exit_reason
        r_str = f"_r{realized_r:.2f}" if realized_r is not None else ""
        self.state["last_action"] = f"closed_{event.exit_reason}{r_str}"

        # Clear position state, return to idle, reset pipeline
        self.state["open_ticket"] = None
        self.state["open_direction"] = None
        self.state["open_entry_price"] = None
        self.state["open_initial_sl"] = None
        self.state["open_tp1_price"] = None
        self.state["open_tp2_price"] = None
        self.state["open_lots"] = None
        self.state["open_bars_in_trade_m5"] = 0
        self.state["open_entry_bar_5m_idx"] = None
        self.state["partial_taken"] = False
        self.state["be_moved"] = False
        self._reset_pipeline()

    def _on_reject(self, event: RejectedSignal) -> None:
        if (
            self.state.get("pending_ticket") == event.ticket_id
            or self.state.get("pending")
        ):
            self.state["pending"] = False
            self.state["pending_ticket"] = None
            self.state["staged_entry"] = None
            self._reset_pipeline()
            self.state["last_action"] = f"rejected_{event.reason}"

    # ---------- Internal utilities ----------

    def _reset_pipeline(self) -> None:
        """Reset state machine to idle (preserves position fields + counters)."""
        self.state["phase"] = "idle"
        self.state["expected_trade_direction"] = None
        self.state["sweep_info"] = None
        self.state["sweep_zone"] = None
        self.state["fvg_info"] = None
        self.state["fvg_activation_time_iso"] = None
        self.state["fvg_activation_bar_5m_idx"] = None
        self._bs_det.reset()

    @staticmethod
    def _bar_to_dict(bar: Bar) -> dict[str, Any]:
        return {
            "symbol": bar.symbol, "timeframe": str(bar.timeframe),
            "open_time_utc": bar.open_time_utc.isoformat(),
            "open": bar.open, "high": bar.high, "low": bar.low,
            "close": bar.close, "volume": bar.volume, "source": bar.source,
        }

    @staticmethod
    def _append_capped(buf: list[dict[str, Any]], item: dict[str, Any], cap: int) -> None:
        buf.append(item)
        if len(buf) > cap:
            del buf[: len(buf) - cap]

    # ---------- pandas DataFrame builders (from JSON-safe bar lists) ----------

    def _df_m5(self) -> pd.DataFrame:
        return self._build_df(self.state["m5_bars"])

    def _df_h1(self) -> pd.DataFrame:
        return self._build_df(self.state["h1_bars"])

    def _df_h4(self) -> pd.DataFrame:
        return self._build_df(self.state["h4_bars"])

    @staticmethod
    def _build_df(bars: list[dict[str, Any]]) -> pd.DataFrame:
        if not bars:
            return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])
        df = pd.DataFrame(bars)
        df["open_time_utc"] = pd.to_datetime(df["open_time_utc"], utc=True)
        df = df.set_index("open_time_utc")
        return df[["open", "high", "low", "close", "volume"]]
