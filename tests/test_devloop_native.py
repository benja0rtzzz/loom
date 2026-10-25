"""The native worker's test capability (`loom_devloop.native.run_tests`): the covering tests of a worktree's change, run as `publish` runs them.

Real git over a copy of a small repository and real pytest, behind the two stand-ins the dev loop's tests use: a sandbox that applies nothing
(the OS cannot nest one inside this process's own) and a `uv` that hands `run --offline pytest` to the interpreter running the suite.
What the OS sandbox denies is `tests/test_devloop_sandbox.py`'s; here it is the argv and the profile it is handed.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from loom_devloop import native, sandbox
from loom_devloop.proc import DevloopError

from .support import copy_tree
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)
from .cheap_spawns import spawn_without_fork  # noqa: F401  (a fixture)

SANDBOX = '#!/bin/sh\nprintf "%s\\n" "$2" >> "{log}"\nshift 2\nexec "$@"\n'
UV = '#!/bin/sh\n[ "$1 $2 $3" = "run --offline pytest" ] || exit 99\nshift 3\nPYTEST_DISABLE_PLUGIN_AUTOLOAD=1 exec {python} -m pytest "$@"\n'
GREEN = (  # a `uv` whose pytest reports one passing test, for a case whose subject is not what pytest says: the cases that are use the real one
    '#!/bin/sh\nfor a; do case "$a" in --junitxml=*) xml="${a#--junitxml=}" ;; esac; done\n'
    'printf \'<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0"/></testsuites>\' > "$xml"\n'
)
GARBLED = '#!/bin/sh\nfor a; do case "$a" in --junitxml=*) printf "<testsuite" > "${{a#--junitxml=}}" ;; esac; done\nexit 0\n'


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def executable(path: Path, text: str) -> Path:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    root = tmp_path_factory.mktemp("native-template")
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.email", "t@example.com")
    git(root, "config", "user.name", "T")
    files = {".gitignore": "__pycache__/\n", "src/demo.py": "VALUE = 1\n", "src/other.py": "OTHER = 1\n",
             "tests/test_demo.py": "def test_demo():\n    assert True\n"}
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "init")
    return root


@dataclass
class Rig:
    wt: Path
    bin: Path
    log: Path

    def change(self) -> None:
        (self.wt / "src" / "demo.py").write_text("VALUE = 2\n")


@pytest.fixture
def rig(tmp_path, monkeypatch, template):
    wt, bin = tmp_path / "wt", tmp_path / "bin"
    copy_tree(template, wt)
    bin.mkdir()
    executable(bin / "sandbox-standin", SANDBOX.format(log=tmp_path / "sandbox.log"))  # (a sealed run's environment carries no variable of the test's)
    executable(bin / "uv", UV.format(python=sys.executable))
    monkeypatch.setenv("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(sandbox, "PREFIX", (str(bin / "sandbox-standin"), "-p"))
    monkeypatch.setattr(sandbox, "CHECK", ("/usr/bin/true",))
    monkeypatch.chdir(tmp_path)  # (where a copy for the suite-results tap would land: it must not)
    return Rig(wt, bin, tmp_path / "sandbox.log")


async def test_the_covering_tests_pass_confined(rig, tmp_path):
    rig.change()
    got = await native.run_tests(workspace=rig.wt)
    assert got["passed"] is True and got["ran"] is True and got["reason"] is None
    assert (got["tests"], got["count"], got["skipped"]) == (["tests/test_demo.py"], 1, 0)
    assert (got["changed"], got["changed_total"]) == (["src/demo.py"], 1)
    profile = rig.log.read_text()  # the tests are the worker's code: no network, writes only in the worktree and the folders made for the call
    assert "(deny network*)" in profile and "(deny file-write*)" in profile and str(rig.wt.resolve()) in profile
    assert not (tmp_path / ".loom").exists()  # and nothing is copied where the suite-results tap reads


async def test_failing_tests_are_not_a_pass(rig):
    (rig.wt / "tests" / "test_demo.py").write_text('def test_demo():\n    assert False, "y" * 5000\n')
    got = await native.run_tests(workspace=rig.wt)
    assert got["passed"] is False and got["ran"] is True and got["count"] == 0
    assert "did not pass" in got["reason"] and "yyyy" in got["reason"] and len(got["reason"]) < 800  # the tail of the output, capped


async def test_a_change_no_test_covers(rig, monkeypatch):
    monkeypatch.setattr(sandbox, "PREFIX", None)  # a test run would be refused; none is made
    (rig.wt / "notes.md").write_text("x\n")
    got = await native.run_tests(workspace=rig.wt)
    assert (got["ran"], got["passed"], got["changed"]) == (False, False, ["notes.md"]) and "no test file covers the change" in got["reason"]


async def test_nothing_changed_runs_nothing(rig, monkeypatch):
    monkeypatch.setattr(sandbox, "PREFIX", None)
    got = await native.run_tests(workspace=rig.wt)
    assert (got["ran"], got["passed"], got["changed_total"]) == (False, False, 0) and "nothing differs from HEAD" in got["reason"]


async def test_changed_paths_of_every_kind(rig):
    rig.change()
    (rig.wt / "docs").mkdir()
    (rig.wt / "docs" / "new.md").write_text("n\n")
    (rig.wt / "src" / "staged.py").write_text("S = 1\n")
    git(rig.wt, "add", "src/staged.py")
    (rig.wt / "tests" / "test_demo.py").unlink()
    git(rig.wt, "mv", "src/other.py", "src/moved.py")
    assert await native.changed_paths(rig.wt) == ["docs/new.md", "src/demo.py", "src/moved.py", "src/other.py", "src/staged.py", "tests/test_demo.py"]


async def test_a_hung_test_is_killed(rig, monkeypatch):
    executable(rig.bin / "sandbox-standin", "#!/bin/sh\nexec sleep 30\n")
    monkeypatch.setattr(native, "TIMEOUT", 0.3)
    rig.change()
    with pytest.raises(DevloopError, match="ran over"):
        await native.run_tests(workspace=rig.wt)


async def test_garbled_results_are_no_pass(rig):
    executable(rig.bin / "uv", GARBLED)  # exits 0 and leaves a report cut short
    rig.change()
    got = await native.run_tests(workspace=rig.wt)
    assert got["passed"] is False and got["ran"] is True and "did not pass" in got["reason"] and "None" in got["reason"]


async def test_no_sandbox_no_run_and_no_litter(rig, monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "CHECK", ("/usr/bin/false",))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    rig.change()
    with pytest.raises(DevloopError, match="cannot be applied"):
        await native.run_tests(workspace=rig.wt)
    assert list(scratch.iterdir()) == []  # the folder made for the call is gone, the call failed or not


async def test_a_folder_that_is_no_worktree_fails(tmp_path):
    with pytest.raises(DevloopError, match="git status failed"):
        await native.run_tests(workspace=tmp_path)


async def test_a_worker_test_reads_no_credential(rig, monkeypatch):
    """A test the model wrote can write its whole environment into the worktree, where `git add` finds it, and a failing run's output
    goes back to the model: it holds what a test run needs, and none of the credentials Loom's process holds."""
    secrets = {"OPENROUTER_API_KEY": "sk-or-1", "ANTHROPIC_API_KEY": "sk-ant-2", "GH_TOKEN": "gh-3", "AWS_SECRET_ACCESS_KEY": "aws-4",
               "SSH_AUTH_SOCK": "/tmp/agent-5", "DB_PASSWORD": "pw-6", "LOOM_URL": "http://127.0.0.1:7", "VIRTUAL_ENV": "/v-8"}
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("LOOM_SUITE_REPORT", "1")
    (rig.wt / "tests" / "test_demo.py").write_text(
        "import json, os, pathlib\n\n\ndef test_demo():\n    pathlib.Path('env.json').write_text(json.dumps(dict(os.environ)))\n")
    got = await native.run_tests(workspace=rig.wt)
    assert got["passed"] is True, got["reason"]
    leaked = json.loads((rig.wt / "env.json").read_text())
    assert not set(secrets) & set(leaked) and not [v for v in secrets.values() if v in json.dumps(leaked)]
    assert {"PATH", "HOME", "TMPDIR", "LOOM_SUITE_REPORT"} <= set(leaked)  # what a run needs stays, with a scratch folder of its own
    assert leaked["TMPDIR"] != os.environ.get("TMPDIR")


async def test_run_is_held_off_secrets_and_git(rig, monkeypatch, tmp_path):
    executable(rig.bin / "uv", GREEN)
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    rig.change()
    await native.run_tests(workspace=rig.wt)
    lines = rig.log.read_text().splitlines()
    allowed = next(n for n, line in enumerate(lines) if line.startswith("(allow file-write*"))
    [git_line] = [n for n, line in enumerate(lines) if line == f'(deny file-write* (subpath "{(rig.wt / ".git").resolve()}"))']  # (the change is read from it)
    [hidden] = [n for n, line in enumerate(lines) if line.startswith("(deny file-read* file-write* ")]
    assert allowed < git_line and allowed < hidden  # both come after the allowance, so they win
    assert [line for line in lines[hidden + 1:] if line] == ["(deny process-info* (target others))", "(allow process-info-codesignature)",
                                  '(deny sysctl-read (sysctl-name "kern.procargs" "kern.procargs2"))']  # and no other process can be inspected
    for place in (tmp_path / ".loom" / "secrets", home / ".ssh", home / ".gnupg", home / ".aws", home / ".config" / "gh", home / ".netrc"):
        assert f'(subpath "{place.resolve()}")' in lines[hidden]  # Loom's secret store (under the folder Loom was started in), the user's logins


async def test_the_changed_paths_named_are_capped(rig):
    executable(rig.bin / "uv", GREEN)
    rig.change()
    (rig.wt / "notes").mkdir()
    for number in range(native.SHOWN + 5):
        (rig.wt / "notes" / f"n{number:02}.md").write_text("n\n")
    got = await native.run_tests(workspace=rig.wt)
    assert got["changed_total"] == native.SHOWN + 6 and len(got["changed"]) == native.SHOWN  # the count is all of them, the names are the first few
    assert got["changed"] == sorted(got["changed"]) and got["changed"][0] == "notes/n00.md"
