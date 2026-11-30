"""The execution process refuses to run without a gate secret (audit C3).

An execution process that cannot verify a gate ticket must not place real orders.
The brain always passes the secret it minted with; this test pins the fail-closed
default and the explicit escape hatch.
"""

from __future__ import annotations

import pytest

from scripts import execution_runner


def test_it_refuses_to_start_without_a_gate_secret(monkeypatch, capsys) -> None:
    monkeypatch.delenv("DESK_GATE_SECRET", raising=False)

    with pytest.raises(SystemExit) as excinfo:
        execution_runner.main(["--account", "ic_demo_5", "--mock"])

    assert excinfo.value.code == 2
    assert "DESK_GATE_SECRET" in capsys.readouterr().err


def test_the_escape_hatch_runs_but_warns(monkeypatch, capsys) -> None:
    monkeypatch.delenv("DESK_GATE_SECRET", raising=False)
    started: dict = {}

    async def _fake_main(account_id: str, bus_url: str, *, use_mock: bool, gate_secret):
        started.update(account=account_id, secret=gate_secret, mock=use_mock)

    monkeypatch.setattr(execution_runner, "_main", _fake_main)
    execution_runner.main(["--account", "ic_demo_5", "--mock", "--allow-unverified-signals"])

    assert started == {"account": "ic_demo_5", "secret": None, "mock": True}
    assert "DISABLED" in capsys.readouterr().err


def test_the_secret_is_handed_to_the_bridge(monkeypatch) -> None:
    monkeypatch.setenv("DESK_GATE_SECRET", "boot-secret")
    started: dict = {}

    async def _fake_main(account_id: str, bus_url: str, *, use_mock: bool, gate_secret):
        started.update(account=account_id, secret=gate_secret)

    monkeypatch.setattr(execution_runner, "_main", _fake_main)
    execution_runner.main(["--account", "ic_demo_5", "--mock"])

    assert started["secret"] == "boot-secret"
