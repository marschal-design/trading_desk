"""Tests for the ExecutionArmingGate (Phase 9.E step 2)."""

from __future__ import annotations

from modules.broker_bridge import ArmingDenyReason, ExecutionArmingGate


def _gate() -> ExecutionArmingGate:
    return ExecutionArmingGate(account_id="ic_demo_5")


class TestFailsClosed:
    def test_unknown_instance_denied(self) -> None:
        d = _gate().check(instance_id="x.18001.ic_demo_5.v10", magic=18001001)
        assert d.allowed is False
        assert d.reason == ArmingDenyReason.NOT_ARMED.value

    def test_disarmed_instance_denied(self) -> None:
        g = _gate()
        g.arm(instance_id="i", account_id="ic_demo_5", account_type="demo", magic=18001001)
        g.disarm("i")
        d = g.check(instance_id="i", magic=18001001)
        assert d.allowed is False
        assert d.reason == ArmingDenyReason.DISARMED.value

    def test_magic_mismatch_denied(self) -> None:
        g = _gate()
        g.arm(instance_id="i", account_id="ic_demo_5", account_type="demo", magic=18001001)
        d = g.check(instance_id="i", magic=999999)  # spoofed / wrong tag
        assert d.allowed is False
        assert d.reason == ArmingDenyReason.MAGIC_MISMATCH.value


class TestCrossAccountIsolation:
    def test_arm_for_other_account_is_noop(self) -> None:
        g = _gate()  # bridge for ic_demo_5
        g.arm(instance_id="i", account_id="ic_demo_6", account_type="demo", magic=1)
        # nothing was registered → still denied
        assert g.check(instance_id="i", magic=1).reason == ArmingDenyReason.NOT_ARMED.value


class TestArmedAllows:
    def test_armed_correct_magic_allows(self) -> None:
        g = _gate()
        g.arm(instance_id="i", account_id="ic_demo_5", account_type="demo", magic=18001001)
        d = g.check(instance_id="i", magic=18001001)
        assert d.allowed is True
        assert d.reason == "armed"

    def test_rearm_after_disarm(self) -> None:
        g = _gate()
        g.arm(instance_id="i", account_id="ic_demo_5", account_type="demo", magic=18001001)
        g.disarm("i")
        assert g.check(instance_id="i", magic=18001001).allowed is False
        g.arm(instance_id="i", account_id="ic_demo_5", account_type="demo", magic=18001001)
        assert g.check(instance_id="i", magic=18001001).allowed is True

    def test_remove_forgets_instance(self) -> None:
        g = _gate()
        g.arm(instance_id="i", account_id="ic_demo_5", account_type="demo", magic=18001001)
        g.remove("i")
        assert g.check(instance_id="i", magic=18001001).reason == ArmingDenyReason.NOT_ARMED.value
        assert g.is_armed("i") is False

    def test_magic_for(self) -> None:
        g = _gate()
        g.arm(instance_id="i", account_id="ic_demo_5", account_type="demo", magic=18001001)
        assert g.magic_for("i") == 18001001
        assert g.magic_for("nope") is None
