"""strategy-harness — interfaces + template loader + lifecycle orchestrator.

Exports (interface v2, Phase 6d.3+):
  StrategyBase           — ABC every strategy template subclasses
  AccountHandle          — Protocol for paper/demo/live account execution
  BusAccountHandle       — v2 implementation (publishes signals, caches positions)
  OrderRequest           — strategy → handle order spec
  PendingFill            — returned by place_order / close_position
  FillEvent              — delivered via on_position_update on fill
  CloseEvent             — delivered via on_position_update on close
  RejectedSignal         — delivered via on_position_update on rejection
  PositionUpdateEvent    — union type of the three events above
  PositionInfo           — open position snapshot
  AccountInfo            — account financial snapshot
  TemplateLoader         — loads + validates desk/strategies/<name>/

Phase 6d.7: v1 Fill / Reject types removed. Use PendingFill + Position-
UpdateEvent for the v2 contract.
"""

from .account_handle import (
    AccountHandle,
    AccountInfo,
    CloseEvent,
    ConsultDecision,
    Direction,
    FillEvent,
    ModifyAckEvent,
    NewsEvent,
    OrderModifyAckEvent,
    OrderRequest,
    OrderType,
    PartialCloseEvent,
    PendingFill,
    PositionInfo,
    PositionUpdateEvent,
    RejectedSignal,
)
from .bus_account_handle import BusAccountHandle, GateDecision
from .claude_consult import ClaudeConsultRunner, ConsultConfig
from .instance_spawner import (
    InstanceSpawnError,
    SpawnedInstance,
    allocate_instance_magic,
    compute_instance_id,
    despawn_instance,
    spawn_instance,
    write_overrides,
)
from .loader import (
    DefaultConfigJson,
    LoadedTemplate,
    ModuleJson,
    TemplateLoader,
    TemplateLoaderError,
)
from .orchestrator import LiveInstance, OrchestratorError, StrategyOrchestrator
from .state_io import load_state_with_fallback, save_state_atomic
from .strategy_base import StrategyBase

__all__ = [
    "AccountHandle",
    "AccountInfo",
    "BusAccountHandle",
    "ClaudeConsultRunner",
    "CloseEvent",
    "ConsultConfig",
    "ConsultDecision",
    "DefaultConfigJson",
    "Direction",
    "FillEvent",
    "GateDecision",
    "InstanceSpawnError",
    "LiveInstance",
    "LoadedTemplate",
    "ModifyAckEvent",
    "ModuleJson",
    "NewsEvent",
    "OrchestratorError",
    "OrderModifyAckEvent",
    "OrderRequest",
    "OrderType",
    "PartialCloseEvent",
    "PendingFill",
    "PositionInfo",
    "PositionUpdateEvent",
    "RejectedSignal",
    "SpawnedInstance",
    "StrategyBase",
    "StrategyOrchestrator",
    "TemplateLoader",
    "TemplateLoaderError",
    "allocate_instance_magic",
    "compute_instance_id",
    "despawn_instance",
    "load_state_with_fallback",
    "save_state_atomic",
    "spawn_instance",
    "write_overrides",
]
