"""MT5 startup-config generator — programmatic AutoTrading enable (MUSTDO #8).

CONFIRMED EMPIRICALLY (9.G, 2026-06-01): `mt5.order_send()` is blocked with
`retcode=10027 "AutoTrading disabled by client"` when the terminal's AutoTrading
toolbar is off. So before a terminal can place orders unattended, AutoTrading must be
enabled. The earlier "set experts.allowed in common.ini" idea was WRONG (no such key in
this build). The correct mechanism is MetaTrader5's **startup config**: launch the
terminal with `/config:<file>` where the file's `[Common]` section sets `ExpertsEnable=1`
(+ related expert permissions). MT5 reads this AT STARTUP and turns AutoTrading on.

This module only GENERATES the config file (pure I/O, UTF-16LE to match MT5). The launch
side (passing `/config:`) lives in the spawner. Whether MT5 build N actually honours
`ExpertsEnable` is verified live per terminal — see desk-cli `autotrading` / the 9.G test.

MT5 ini files are UTF-16LE with a BOM; we write that encoding so MT5 parses them.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class StartupConfig:
    """The expert-permission knobs we set in a launch-time MT5 config.

    Defaults = "let algos trade, no DLL/import surprises". Login is optional: if set,
    MT5 also logs the account in at startup (otherwise it uses the saved session).
    """

    experts_enable: bool = True  # the AutoTrading master switch
    experts_dll_import: bool = False  # DLL imports — keep OFF (we don't use them)
    login: int | None = None
    password: str | None = None
    server: str | None = None

    def to_ini_text(self) -> str:
        """Render the startup config MT5 reads via /config:<file>. Keys are MT5's names.

        - [Common]  : Login/Password/Server → auto-login at startup.
        - [StartUp] : AllowLiveTrading=1 is the AutoTrading master switch for MT5's
                      startup config (9.G finding: `[Common] ExpertsEnable` alone did NOT
                      flip the toolbar on build 5660; AllowLiveTrading in [StartUp] is the
                      documented key). ExpertsEnable/DllImport kept too — harmless, and
                      covers builds that read them.
        """
        common = ["[Common]"]
        if self.login is not None:
            common.append(f"Login={self.login}")
        if self.password is not None:
            common.append(f"Password={self.password}")
        if self.server is not None:
            common.append(f"Server={self.server}")
        startup = [
            "[StartUp]",
            f"AllowLiveTrading={1 if self.experts_enable else 0}",
            f"ExpertsEnable={1 if self.experts_enable else 0}",
            f"ExpertsDllImport={1 if self.experts_dll_import else 0}",
        ]
        return "\r\n".join(common + startup) + "\r\n"


def write_startup_config(path: str | Path, config: StartupConfig) -> Path:
    """Write a launch-time MT5 startup config to `path` (UTF-16LE w/ BOM).

    Returns the path. Overwrites any existing file. The caller passes this path to
    the terminal as `/config:<path>` at spawn. Contains a password only if `config`
    carries one — callers should write it under a protected dir + delete after launch
    (the spawner does this; do NOT commit such a file).
    """
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    # utf-16 (Python adds the BOM) — MT5's ini encoding.
    p.write_text(config.to_ini_text(), encoding="utf-16")
    return p
