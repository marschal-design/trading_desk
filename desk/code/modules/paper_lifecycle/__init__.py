"""paper-lifecycle-manager — auto-spawn/pause/resume per doctrine §17.8.

Per Phase 6c kickoff (2026-05-13), closes MUSTDO #4.

MVP scope:
  ✅ Auto-spawn for unassigned approved strategies (publishes
     strategy.spawn_request with run_tag=auto-paper)
  ⏳ Pause when promoted to demo/live  → MUSTDO carry-over (Phase 7+)
  ⏳ Resume when unassigned from demo  → MUSTDO carry-over (Phase 7+)

The full pause/resume flow needs cross-system state tracking (which
paper instance corresponds to which approved strategy) that's better
done with the registry refactor. Auto-spawn alone is the bigger value.
"""

from .winglet import PaperLifecycleWinglet

__all__ = ["PaperLifecycleWinglet"]
