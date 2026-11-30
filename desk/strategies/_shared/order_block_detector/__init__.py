"""order_block_detector — ICT order block detection.

An "order block" is the last opposite-color candle before a strong move
in the new direction. Bullish OB = last red candle before a strong rally
(institutional buying zone). Bearish OB = last green candle before a
strong selloff.

Public API:
  - detect_order_blocks(bars, min_displacement_atr=1.0) -> list[OrderBlock]
  - OrderBlock dataclass (direction, zone_low, zone_high, bar_index, height)

Pure function. "Strong move" = subsequent bar's range >= min_displacement_atr
× ATR at that point. Caller provides ATR via separate parameter (computed
upstream from atr_helper).
"""

from __future__ import annotations

__version__ = "1.0.0"

from .core import OrderBlock, detect_order_blocks

__all__ = ["OrderBlock", "detect_order_blocks"]
