"""Core harness — the reasoning seam.

Thin orchestration: move data, the model thinks. Holds the reasoning loop
(`loop.run_cycle`), the command entry point a host or the API calls to run it
now or to hand it records (`commands.Commands`), the terminal-objective lifecycle
(`lifecycle`), a parent's children as processes of their own (`children.Supervisor`,
`runner.Runner`, `compose`), and the context assembler. See DESIGN.md §5, §10.
"""

from .children import Supervision, Supervisor
from .commands import Commands, CommandsUnavailable, CycleCommandResult, CycleRunning, LazyCommands
from .intake import AddRefused, ObservationsResult, RecordOutcome
from .loop import CycleResult, run_cycle

__all__ = [
    "AddRefused", "Commands", "CommandsUnavailable", "CycleCommandResult", "CycleResult",
    "CycleRunning", "LazyCommands", "ObservationsResult", "RecordOutcome", "Supervision",
    "Supervisor", "run_cycle",
]
