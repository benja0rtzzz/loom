"""Tool primitives — small deterministic building blocks, not domain logic.

Not core (no orchestration), not bundle semantics. Two reasons a module lands
here: shared by more than one in-repo caller (``codex_cli``, the subprocess
wrapper the inference transport (:mod:`loom.inference.codex`) and, later, the
M2 ``codex-chat-scrape`` adapter both use — ``claude_cli`` mirrors that same
primitive/transport split for :mod:`loom.inference.claude`, its own single
caller today); or a coded capability handler a bundle names by dotted path
(``files``, resolved at `Registry` build time via `Capability.handler` — see
`src/loom/safety/registry.py`), which has exactly one caller by design but
still isn't domain logic.
"""

from .claude_cli import ClaudeCliError, ClaudeCliNotFound, ClaudeCliTimeout, ClaudeResult, run_claude
from .codex_cli import CodexCliError, CodexCliNotFound, CodexCliTimeout, CodexResult, run_codex
from .files import FileAlreadyExists, FileToolError, PathEscapesDirectory, write_text_file

__all__ = [
    "ClaudeCliError",
    "ClaudeCliNotFound",
    "ClaudeCliTimeout",
    "ClaudeResult",
    "run_claude",
    "CodexCliError",
    "CodexCliNotFound",
    "CodexCliTimeout",
    "CodexResult",
    "run_codex",
    "FileAlreadyExists",
    "FileToolError",
    "PathEscapesDirectory",
    "write_text_file",
]
