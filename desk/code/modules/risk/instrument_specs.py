"""Broker instrument specs — the deterministic spec table behind risk-based sizing.

The brain sizes orders centrally (gatekeeper doctrine) but has NO MT5 connection, so it must
size from a STATIC, AUDITABLE table rather than a live query. This module loads
`desk/config/instrument_specs.json` (populated/verified from MT5 by
`scripts/discover_instrument_specs.py`) and exposes the specs the sizing math needs.

The sizing math (`_shared/risk_calculator.compute_lots_for_risk`) works in "pips". We map:
    pip       := trade_tick_size   (smallest price increment)
    pip_value := trade_tick_value  (USD per tick per 1.0 lot)
so for any instrument:
    loss_usd(lots, price_move) = lots * (price_move / tick_size) * tick_value
and therefore:
    sl_pips = |entry - stop| / tick_size      (the caller computes this)
    lots    = risk_usd / (sl_pips * tick_value)
This is broker-exact for FX / metals / crypto CFDs alike.

Gatekeeper stance: an UNKNOWN instrument is an ERROR (UnknownInstrumentError), never a guess —
the sizing layer must fail CLOSED rather than size a trade on assumed specs.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_log = logging.getLogger(__name__)

# desk/code/modules/risk/instrument_specs.py -> repo root is parents[4]; desk/ is parents[3].
_DESK_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SPECS_PATH = _DESK_ROOT / "config" / "instrument_specs.json"


class UnknownInstrumentError(KeyError):
    """No spec for a (broker, instrument) — the sizing layer must fail closed."""


@dataclass(frozen=True)
class InstrumentSpec:
    """One broker instrument's sizing-relevant contract spec."""

    broker: str
    instrument: str
    tick_size: float  # smallest price increment (the "pip" unit)
    tick_value: float  # USD per tick per 1.0 lot (the "pip value")
    contract_size: float  # units per 1.0 lot (e.g. 1.0 = 1 BTC/lot on IC crypto CFD)
    volume_min: float  # broker-minimum tradable lots
    volume_max: float  # broker-maximum tradable lots
    volume_step: float  # lot increment

    def loss_usd(self, *, price_move: float, lots: float) -> float:
        """USD P/L magnitude for `lots` over an adverse `price_move` (broker-exact)."""
        return abs(price_move) / self.tick_size * self.tick_value * lots


def _normalize_broker(broker: str) -> str:
    """Tolerate 'ic_markets' vs 'icmarkets' vs 'IC Markets' — match on alnum-lowercase."""
    return "".join(ch for ch in broker.lower() if ch.isalnum())


class InstrumentSpecProvider:
    """Loads the static spec table and resolves specs by (broker, instrument).

    Lookups are normalized on the broker key so 'ic_markets' and 'icmarkets' both resolve.
    The instrument is matched on the canonical symbol exactly (e.g. 'BTCUSD').
    """

    def __init__(self, specs_path: Path | None = None) -> None:
        self._path = Path(specs_path) if specs_path is not None else DEFAULT_SPECS_PATH
        # {normalized_broker: {instrument: InstrumentSpec}}
        self._by_broker: dict[str, dict[str, InstrumentSpec]] = {}
        self._loaded = False

    @classmethod
    def from_dict(cls, data: dict, *, source: str = "<dict>") -> InstrumentSpecProvider:
        """Build directly from an in-memory dict (tests/fixtures)."""
        p = cls.__new__(cls)
        p._path = Path(source)
        p._by_broker = {}
        p._ingest(data)
        p._loaded = True
        return p

    def _ingest(self, data: dict) -> None:
        for broker, instruments in data.items():
            nb = _normalize_broker(broker)
            bucket = self._by_broker.setdefault(nb, {})
            for instrument, spec in instruments.items():
                bucket[instrument] = InstrumentSpec(
                    broker=broker,
                    instrument=instrument,
                    tick_size=float(spec["tick_size"]),
                    tick_value=float(spec["tick_value"]),
                    contract_size=float(spec["contract_size"]),
                    volume_min=float(spec["volume_min"]),
                    volume_max=float(spec["volume_max"]),
                    volume_step=float(spec["volume_step"]),
                )

    def load(self) -> None:
        if not self._path.is_file():
            _log.warning("instrument_specs file not found at %s — no specs loaded", self._path)
            self._by_broker = {}
            self._loaded = True
            return
        data = json.loads(self._path.read_text(encoding="utf-8"))
        self._by_broker = {}
        self._ingest(data)
        self._loaded = True
        n = sum(len(v) for v in self._by_broker.values())
        _log.info("InstrumentSpecProvider loaded %d spec(s) from %s", n, self._path)

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.load()

    def get(self, broker: str, instrument: str) -> InstrumentSpec | None:
        self._ensure_loaded()
        return self._by_broker.get(_normalize_broker(broker), {}).get(instrument)

    def require(self, broker: str, instrument: str) -> InstrumentSpec:
        """Spec or fail closed — the sizing layer must never guess specs."""
        spec = self.get(broker, instrument)
        if spec is None:
            raise UnknownInstrumentError(
                f"no instrument spec for ({broker!r}, {instrument!r}) in {self._path} — "
                "run scripts.discover_instrument_specs to populate it"
            )
        return spec

    # ---- adapters for _shared/risk_calculator ----

    def pip_value_fn(self) -> Callable[[str, str], float]:
        """Resolver for compute_lots_for_risk(pip_value_fn=...): returns tick_value/lot."""
        return lambda broker, instrument: self.require(broker, instrument).tick_value

    def sl_pips(self, *, broker: str, instrument: str, entry: float, stop: float) -> float:
        """Convert an entry↔stop price distance into 'pips' (tick_size units)."""
        return abs(entry - stop) / self.require(broker, instrument).tick_size
