"""Guard for the front-page README.

The README explains the idea and the stack; commands live in
`docs/instructions/`, which it links once. These pin that split and that
every repo-relative link on the page and in the instructions resolves.
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
README = REPO_ROOT / "README.md"
INSTRUCTIONS = REPO_ROOT / "docs" / "instructions"

_LINK = re.compile(r"\]\(([^)\s]+)\)")


def _relative_links(doc: Path) -> list[str]:
    return [t for t in _LINK.findall(doc.read_text()) if not re.match(r"[a-z]+:", t)]


def test_readme_carries_no_commands() -> None:
    text = README.read_text()
    assert "```" not in text, "README has a code block; commands belong in docs/instructions/"
    for command in ("uv ", "python -m", "curl ", "bash "):
        assert command not in text, f"README names a command ({command.strip()!r})"


def test_readme_links_the_instructions_once() -> None:
    targets = [t for t in _relative_links(README) if t.startswith("docs/instructions")]
    assert targets == ["docs/instructions/README.md"]


def test_relative_links_resolve() -> None:
    for doc in (README, *sorted(INSTRUCTIONS.glob("*.md"))):
        for target in _relative_links(doc):
            path = target.split("#", 1)[0]
            if path:
                assert (doc.parent / path).exists(), f"{doc.name} links missing {target!r}"
