"""Discover + persist broker instrument specs (tick size/value, volume bounds).

The platform sizes by risk CENTRALLY (gatekeeper doctrine, Phase 10 / MUSTDO #15): the
brain has no MT5 connection, so it sizes from a STATIC, AUDITABLE spec table rather than a
live query. This script is the population/verification mechanism — it probes MT5 (read-only)
for each symbol and writes desk/config/instrument_specs.json. Re-run to refresh/audit.

The sizing math (compute_lots_for_risk) works in "pips": we map pip := trade_tick_size and
pip_value := trade_tick_value (USD per tick per 1.0 lot). So
    loss_usd(lots, price_move) = lots * (price_move / tick_size) * tick_value
which is broker-exact for CFDs/crypto/FX alike.

Usage:
  python -m scripts.discover_instrument_specs --account ic_demo_1 BTCUSD ETHUSD SOLUSD XRPUSD
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent))

from modules.terminal_manager.terminal_paths import exe_for  # noqa: E402

REPO_ROOT = _HERE.parent.parent.parent
SPECS_PATH = REPO_ROOT / "desk" / "config" / "instrument_specs.json"
DEFAULT_SYMBOLS = ["BTCUSD", "ETHUSD", "SOLUSD", "XRPUSD"]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="discover_instrument_specs", description=__doc__)
    p.add_argument("symbols", nargs="*", default=DEFAULT_SYMBOLS, help="canonical symbols")
    p.add_argument("--account", default="ic_demo_1", help="MT5 account/terminal to probe")
    p.add_argument("--broker", default="ic_markets", help="broker key for the specs map")
    p.add_argument("--out", type=Path, default=SPECS_PATH)
    args = p.parse_args(argv)
    symbols = args.symbols or DEFAULT_SYMBOLS

    import MetaTrader5 as mt5  # noqa: N813

    path = exe_for(args.account)
    print(f"[probe] attaching read-only to {args.account} ({path})")
    if not mt5.initialize(path=path):
        print(f"[probe] initialize failed: {mt5.last_error()}")
        return 1
    discovered: dict[str, dict] = {}
    try:
        for sym in symbols:
            with_sel = mt5.symbol_select(sym, True)
            info = mt5.symbol_info(sym)
            if info is None:
                print(f"  {sym}: NOT FOUND (select={with_sel})")
                continue
            spec = {
                "tick_size": float(info.trade_tick_size),
                "tick_value": float(info.trade_tick_value),
                "contract_size": float(info.trade_contract_size),
                "volume_min": float(info.volume_min),
                "volume_max": float(info.volume_max),
                "volume_step": float(info.volume_step),
                "digits": int(info.digits),
            }
            discovered[sym] = spec
            print(f"  {sym}: {spec}")
    finally:
        mt5.shutdown()

    if not discovered:
        print("[probe] nothing discovered — not writing")
        return 1

    # Merge into existing file (keyed by broker → canonical), preserving other brokers/symbols.
    args.out.parent.mkdir(parents=True, exist_ok=True)
    existing: dict = {}
    if args.out.is_file():
        existing = json.loads(args.out.read_text(encoding="utf-8"))
    existing.setdefault(args.broker, {}).update(discovered)
    args.out.write_text(json.dumps(existing, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"[probe] wrote {len(discovered)} spec(s) for broker={args.broker} -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
