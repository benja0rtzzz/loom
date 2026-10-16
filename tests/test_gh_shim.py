"""No test reaches the real tracker (`gh_shim`, tests/conftest.py).

The doors (scripts/tracker.sh, pr-open.sh, pr-land.sh) are tested against a stub handed
in through `GH`. These cases pin what stands behind that: a bare `gh` is the shim, a
call to it is logged and refused, and the environment carries nothing a real `gh`
could write with. The teardown that fails a test which called it is the conftest's;
proving it bites takes a test that fails, so it is shown with a throwaway one.
"""
from __future__ import annotations

import os
import shutil
import subprocess


def test_bare_gh_is_the_refusing_shim(gh_shim):
    found = shutil.which("gh")
    assert found is not None and found.startswith(str(gh_shim.log.parent))
    result = subprocess.run(["gh", "issue", "list"], capture_output=True, text=True)
    assert result.returncode == 97
    assert "reached the real tracker" in result.stderr
    assert gh_shim.calls() == ["gh issue list"]
    gh_shim.clear()  # the call was this test's point, not a leak


def test_a_call_survives_a_swallowed_failure(gh_shim):
    subprocess.run(["gh", "pr", "merge", "7"], capture_output=True)  # the exit is ignored
    assert gh_shim.calls() == ["gh pr merge 7"], "the log still names it, so teardown fails"
    gh_shim.clear()


def test_a_stub_through_gh_is_untouched(gh_shim, tmp_path):
    stub = tmp_path / "gh-stub"
    stub.write_text("#!/bin/sh\necho stubbed\n")
    stub.chmod(0o755)
    result = subprocess.run([str(stub), "issue", "list"], capture_output=True, text=True)
    assert result.stdout == "stubbed\n"
    assert gh_shim.calls() == []


def test_no_inherited_gh_path_or_token():
    assert "GH" not in os.environ
    assert os.environ["GH_TOKEN"] == os.environ["GITHUB_TOKEN"] == "loom-tests-hold-no-token"
