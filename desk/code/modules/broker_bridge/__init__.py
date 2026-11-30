"""broker_bridge — live/demo execution layer (Phase 9.E).

The demo/live counterpart of the paper-trader. Where PaperTraderWinglet simulates
fills next-bar-open, the broker bridge sends real orders to a broker (MT5) and
relays the broker's fills/closes back over the same bus topics, so everything
downstream (orchestrator routing, strategy on_position_update, journals) is
identical to the paper path.

Layering:
  BrokerClient (seam)   — narrow protocol over a broker connection:
                          connect / order_send / modify / close / cancel /
                          positions_get / account_info. Two impls:
                          MockBrokerClient (deterministic, CI) + Mt5BrokerClient
                          (real MetaTrader5 SDK — Phase 9.E step 7).
  LiveAccountHandle     — implements the strategy-facing AccountHandle Protocol
                          by talking ONLY to a BrokerClient (step 2).
  BrokerBridgeWinglet   — bus winglet that drives LiveAccountHandle from
                          strategy.signal.* and publishes trade_opened/closed/...
                          (step 3).

Per PHASE9_EXECUTION_RUNTIME.md §5 (9.E).
"""

from .account_state_publisher import BrokerAccountStateWinglet
from .alert_monitor import (
    Alert,
    AlertMonitorWinglet,
    DrawdownEvaluator,
    MonthlyREvaluator,
)
from .arming import ArmingDecision, ArmingDenyReason, ExecutionArmingGate
from .broker_client import (
    BrokerAccountInfo,
    BrokerClient,
    BrokerError,
    BrokerOrderResult,
    BrokerPosition,
    MockBrokerClient,
    OrderSide,
)
from .execution_supervisor import (
    ExecutionHandle,
    ExecutionLauncher,
    ExecutionSupervisor,
)
from .journal_writer import JournalWriter
from .launchers import (
    FakeExecutionHandle,
    FakeExecutionLauncher,
    SubprocessExecutionLauncher,
)
from .mt5_broker_client import Mt5BrokerClient
from .reconcile_consumer import ReconcileConsumer, ReconcileFinding
from .winglet import BrokerBridgeWinglet

__all__ = [
    "Alert",
    "AlertMonitorWinglet",
    "ArmingDecision",
    "ArmingDenyReason",
    "BrokerAccountInfo",
    "BrokerAccountStateWinglet",
    "DrawdownEvaluator",
    "MonthlyREvaluator",
    "BrokerBridgeWinglet",
    "BrokerClient",
    "BrokerError",
    "BrokerOrderResult",
    "BrokerPosition",
    "ExecutionArmingGate",
    "ExecutionHandle",
    "ExecutionLauncher",
    "ExecutionSupervisor",
    "FakeExecutionHandle",
    "FakeExecutionLauncher",
    "JournalWriter",
    "MockBrokerClient",
    "Mt5BrokerClient",
    "OrderSide",
    "ReconcileConsumer",
    "ReconcileFinding",
    "SubprocessExecutionLauncher",
]
