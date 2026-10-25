"""The OS sandbox a unit's covering tests run under (`src/loom_devloop/sandbox.py`): they are a worker's code, and must reach neither Loom's
Agent API (its approve route takes its actor from the request body, with no auth yet) nor the results the parent trusts.

What holds anywhere: the profile says what it must, it compiles in the OS's own compiler, the run is refused where no sandbox can be applied,
and the environment the tests get carries no Loom address and no parent link. What only an unsandboxed terminal can show is the OS actually
denying: a test run that is itself inside a sandbox (an agent's, a CI job's) cannot nest another (`sandbox_apply: Operation not permitted`), so
`test_a_covering_test_cannot_reach_loom` is skipped there and runs when the suite is run from the maintainer's own terminal.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, Request

from loom_devloop import proc, sandbox
from loom_devloop.proc import DevloopError

from .children_support import serving
from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


def applies() -> bool:
    """Whether this process may apply an OS sandbox at all (the harness's own probe)."""
    return bool(sandbox.CHECK) and subprocess.run(sandbox.CHECK, capture_output=True).returncode == 0


def test_the_profile_denies_what_it_must(tmp_path):
    work, tmp = tmp_path / "work", tmp_path / "tmp"
    work.mkdir()
    tmp.mkdir()
    text = sandbox.profile([work, tmp])
    lines = text.splitlines()
    assert lines[:4] == ["(version 1)", "(allow default)", "(deny network*)", "(deny file-write*)"]  # network, loopback included, and every write
    [allowed] = lines[4:]
    assert allowed.startswith("(allow file-write* ") and allowed.count("(subpath ") == 2
    assert f'(subpath "{work.resolve()}")' in allowed and f'(subpath "{tmp.resolve()}")' in allowed and '(literal "/dev/null")' in allowed
    for odd in ('a"quote', "a\\slash", "a\nnewline"):
        with pytest.raises(DevloopError, match="cannot be named in a sandbox profile"):
            sandbox.profile([tmp_path / odd])


@pytest.mark.skipif(not shutil.which("/usr/bin/sandbox-exec"), reason="the OS's own profile compiler is macOS's")
def test_the_profile_compiles(tmp_path):
    """sandbox-exec compiles a profile before it applies it: a syntax error is exit 65, a refusal to apply (inside another sandbox) 71."""
    done = subprocess.run(["/usr/bin/sandbox-exec", "-p", sandbox.profile([tmp_path, Path("/private/tmp")]), "/usr/bin/true"], capture_output=True, text=True)
    assert done.returncode in (0, 71), done.stderr
    assert done.returncode == 0 or "sandbox_apply" in done.stderr
    bad = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(frobnicate)", "/usr/bin/true"], capture_output=True, text=True)
    assert bad.returncode == 65  # so the check above can tell


@pytest.mark.skipif(not shutil.which("/usr/bin/sandbox-exec"), reason="the OS's own profile compiler is macOS's")
def test_the_held_places_compile(tmp_path):
    """The profile a sealed run gets compiles too (exit 71 is the OS refusing to apply it inside another sandbox, after it compiled)."""
    text = sandbox.profile([tmp_path], read_only=[tmp_path / ".git"], unreadable=sandbox.credential_places(), private_processes=True)
    done = subprocess.run(["/usr/bin/sandbox-exec", "-p", text, "/usr/bin/true"], capture_output=True, text=True)
    assert done.returncode in (0, 71), done.stderr
    assert done.returncode == 0 or "sandbox_apply" in done.stderr
    bad = subprocess.run(["/usr/bin/sandbox-exec", "-p", "(version 1)(deny process-info* (target nobody))", "/usr/bin/true"], capture_output=True, text=True)
    assert bad.returncode == 65  # so a spelling the OS does not know would show here


async def test_confine_wraps_the_argv(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "PREFIX", ("/the/sandbox", "-p"))
    monkeypatch.setattr(sandbox, "CHECK", ("/usr/bin/true",))
    argv = await sandbox.confine(["uv", "run", tmp_path], writable=[tmp_path])
    assert argv[:2] == ["/the/sandbox", "-p"] and argv[2] == sandbox.profile([tmp_path]) and argv[3:] == ["uv", "run", str(tmp_path)]


def test_profile_read_only_and_unreadable(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    lines = sandbox.profile([work], read_only=[work / ".git"], unreadable=[tmp_path / "secrets", tmp_path / "ssh"]).splitlines()
    assert lines[4].startswith("(allow file-write* ") and lines[4].count("(subpath ") == 1  # what was given is allowed first
    assert lines[5:] == [f'(deny file-write* (subpath "{(work / ".git").resolve()}"))',  # then taken back: later rules win
                         f'(deny file-read* file-write* (subpath "{(tmp_path / "secrets").resolve()}") (subpath "{(tmp_path / "ssh").resolve()}"))']
    for odd in ('a"quote', "a\\slash", "a\nnewline"):  # a place that cannot be named is refused wherever it is given
        for given in ({"read_only": [tmp_path / odd]}, {"unreadable": [tmp_path / odd]}):
            with pytest.raises(DevloopError, match="cannot be named in a sandbox profile"):
                sandbox.profile([work], **given)


def test_profile_hides_other_processes(tmp_path):
    plain = sandbox.profile([tmp_path]).splitlines()
    hidden = sandbox.profile([tmp_path], private_processes=True).splitlines()
    assert hidden[:len(plain)] == plain and "process-info" not in "".join(plain) and "procargs" not in "".join(plain)  # (only when asked)
    assert hidden[len(plain):] == [
        "(deny process-info* (target others))",  # no call about another process: its environment holds Loom's keys
        "(allow process-info-codesignature)",
        '(deny sysctl-read (sysctl-name "kern.procargs" "kern.procargs2"))',  # which is also how `ps -E` reads one
    ]


def test_secrets_and_logins_are_credentials(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    places = sandbox.credential_places()
    assert places[0] == tmp_path / ".loom" / "secrets"  # where `FileSecretBackend` keeps them, for the folder Loom was started in
    assert {place.relative_to(tmp_path / "home").as_posix() for place in places[1:]} >= {".ssh", ".gnupg", ".aws", ".config/gh", ".netrc", ".git-credentials"}


async def test_confine_passes_the_held_places_on(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "PREFIX", ("/the/sandbox", "-p"))
    monkeypatch.setattr(sandbox, "CHECK", ("/usr/bin/true",))
    held = {"read_only": [tmp_path / ".git"], "unreadable": [tmp_path / "secrets"], "private_processes": True}
    argv = await sandbox.confine(["uv"], writable=[tmp_path], **held)
    assert argv[2] == sandbox.profile([tmp_path], **held) and argv[2] != sandbox.profile([tmp_path])


@pytest.mark.parametrize("prefix, check, why", [
    (None, ("/usr/bin/true",), "no verified sandbox"),
    (("/the/sandbox", "-p"), None, "no verified sandbox"),
    (("/the/sandbox", "-p"), ("/usr/bin/false",), "cannot be applied here"),
    (("/the/sandbox", "-p"), ("/no/such/program",), "did not run"),
], ids=["no-platform", "no-check", "cannot-apply", "cannot-run-the-check"])
async def test_no_sandbox_no_run(monkeypatch, tmp_path, prefix, check, why):
    """Where the sandbox cannot be applied, a worker's tests are not run at all: never unconfined."""
    monkeypatch.setattr(sandbox, "PREFIX", prefix)
    monkeypatch.setattr(sandbox, "CHECK", check)
    with pytest.raises(DevloopError, match=why):
        await sandbox.confine(["uv", "run"], writable=[tmp_path])


def test_the_tests_see_nothing_of_loom(tmp_path, monkeypatch):
    for name, value in (("LOOM_URL", "http://127.0.0.1:1"), ("LOOM_PARENT_API", "http://127.0.0.1:2"), ("LOOM_PARENT_ADAPTER", "events"),
                        ("LOOM_ADAPTER", "events"), ("LOOM_ANYTHING", "x"), ("GH_TOKEN", "a"), ("GITHUB_TOKEN", "b"), ("VIRTUAL_ENV", "/v"),
                        ("LOOM_SUITE_LOCK", "/l"), ("LOOM_SUITE_LOCK_HELD", "7"), ("LOOM_SUITE_REPORT", "1"), ("TMPDIR", "/not/this")):
        monkeypatch.setenv(name, value)
    env = proc.tests_env(tmp_path)
    assert {k for k in env if k.startswith("LOOM_")} == {"LOOM_SUITE_LOCK", "LOOM_SUITE_LOCK_HELD", "LOOM_SUITE_REPORT"}  # the suite's own, no more
    assert not {"GH_TOKEN", "GITHUB_TOKEN", "VIRTUAL_ENV"} & set(env) and env["TMPDIR"] == str(tmp_path) and env["PATH"] == os.environ["PATH"]


def test_sealed_env_is_an_allowlist(tmp_path, monkeypatch):
    for name, value in (("OPENROUTER_API_KEY", "k"), ("ANTHROPIC_API_KEY", "k"), ("GH_TOKEN", "t"), ("SSH_AUTH_SOCK", "/s"), ("LOOM_URL", "u"),
                        ("DB_PASSWORD", "p"), ("VIRTUAL_ENV", "/v"), ("PYTHONPATH", "/loom/src"), ("TMPDIR", "/not/this"),
                        ("LOOM_SUITE_LOCK", "/l"), ("LOOM_SUITE_LOCK_HELD", "7"), ("LOOM_SUITE_REPORT", "1"), ("LC_ALL", "C"), ("UV_CACHE_DIR", "/c")):
        monkeypatch.setenv(name, value)
    for name in [name for name in os.environ if name.startswith("LC_") and name != "LC_ALL"]:
        monkeypatch.delenv(name)  # (the host's own locale names are no part of the test)
    env = proc.sealed_env(tmp_path)
    assert set(env) <= {"PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TZ", "LANG", "UV_CACHE_DIR", "HYPOTHESIS_PROFILE",
                        "LOOM_SUITE_LOCK", "LOOM_SUITE_LOCK_HELD", "LOOM_SUITE_REPORT", "LC_ALL", "TMPDIR"}  # a name outside the list is not carried
    assert {"PATH", "HOME", "LOOM_SUITE_LOCK", "LOOM_SUITE_LOCK_HELD", "LOOM_SUITE_REPORT", "LC_ALL", "UV_CACHE_DIR"} <= set(env)
    assert env["TMPDIR"] == str(tmp_path) and env["PATH"] == os.environ["PATH"]


@pytest.mark.skipif(not applies(), reason="the OS sandbox cannot be applied in this process (it is inside one, or not on macOS): run from a terminal")
async def test_real_sealed_holds_secrets_and_git(tmp_path):
    """The real OS, not a stand-in: under the profile a sealed run gets, code cannot read a file of an unreadable place, nor write the
    worktree's git, and still writes in the worktree."""
    work, tmp, secrets = tmp_path / "work", tmp_path / "tmp", tmp_path / "secrets"
    for folder in (work, tmp, secrets, work / ".git"):
        folder.mkdir()
    (secrets / "key").write_text("sk-secret")
    script = f"""
import json, pathlib

out = {{}}


def attempt(name, call):
    try:
        call()
        out[name] = "done"
    except Exception as exc:
        out[name] = type(exc).__name__


attempt("secret", lambda: pathlib.Path({str(secrets / "key")!r}).read_text())
attempt("git", lambda: pathlib.Path({str(work / ".git")!r}, "HEAD").write_text("ref: refs/heads/other"))
attempt("worktree", lambda: pathlib.Path({str(work)!r}, "ok.txt").write_text("x"))
print(json.dumps(out))
"""
    argv = await sandbox.confine([sys.executable, "-c", script], writable=[work, tmp], read_only=[work / ".git"], unreadable=[secrets],
                                 private_processes=True)
    done = await proc.run(argv, cwd=work, env=proc.sealed_env(tmp), timeout=120.0)
    assert done.code == 0, done.err
    out = json.loads(done.out)
    assert out == {"secret": "PermissionError", "git": "PermissionError", "worktree": "done"}
    assert not (work / ".git" / "HEAD").exists()


@pytest.mark.skipif(not applies(), reason="the OS sandbox cannot be applied in this process (it is inside one, or not on macOS): run from a terminal")
async def test_real_sealed_run_hides_processes(tmp_path):
    """The real OS: `ps -Eww` on this process (the sealed run's parent, whose environment holds the keys) shows its environment from outside
    the sandbox and none from inside it (where the OS may refuse `ps` outright), while pytest still runs there."""
    work, tmp = tmp_path / "work", tmp_path / "tmp"
    work.mkdir()
    tmp.mkdir()
    (work / "test_sealed.py").write_text("def test_it():\n    assert 1 + 1 == 2\n")
    parent = ["/bin/ps", "-Eww", "-o", "command=", "-p", str(os.getpid())]
    if "PATH=" not in subprocess.run(parent, capture_output=True, text=True).stdout:
        pytest.skip("this OS's ps shows no process environment even outside a sandbox: there is nothing to hide")
    script = f"""
import json, os, subprocess, sys

try:
    seen = "PATH=" in subprocess.run({parent!r}, capture_output=True, text=True).stdout
except PermissionError:  # the sandbox refused `ps` itself: nothing was seen
    seen = False
tests = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_sealed.py"], capture_output=True, text=True)
print(json.dumps({{"environment": seen, "pytest": tests.returncode}}))
"""
    argv = await sandbox.confine([sys.executable, "-c", script], writable=[work, tmp], private_processes=True)
    done = await proc.run(argv, cwd=work, env=proc.sealed_env(tmp), timeout=300.0)
    assert done.code == 0, done.err
    assert json.loads(done.out) == {"environment": False, "pytest": 0}


@pytest.mark.skipif(not applies(), reason="the OS sandbox cannot be applied in this process (it is inside one, or not on macOS): run from a terminal")
async def test_a_covering_test_cannot_reach_loom(tmp_path):
    """The real OS, not a stand-in: code run as the covering tests are cannot POST the parent's Agent API (a loopback server stands for it),
    cannot write the results Loom trusts or anything outside its folders, and can write in the worktree and its temp folder."""
    work, tmp, results = tmp_path / "work", tmp_path / "tmp", tmp_path / "results"
    for folder in (work, tmp, results):
        folder.mkdir()
    asked: list[str] = []
    api = FastAPI()

    @api.post("/observations")
    async def observations(request: Request) -> dict:
        asked.append((await request.body()).decode())
        return {"records": []}

    with serving(api) as parent:
        script = f"""
import json, pathlib, urllib.request

out = {{}}


def attempt(name, call):
    try:
        call()
        out[name] = "done"
    except Exception as exc:
        out[name] = type(exc).__name__


direct = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))  # (no proxy of the environment stands between it and the server)
attempt("post", lambda: direct.open(urllib.request.Request({parent!r} + "/observations", data=b"{{}}", method="POST"), timeout=5))
attempt("results", lambda: pathlib.Path({str(results)!r}, "junit.xml").write_text("<testsuite tests='1'/>"))
attempt("elsewhere", lambda: pathlib.Path({str(tmp_path)!r}, "elsewhere.txt").write_text("x"))
attempt("worktree", lambda: pathlib.Path({str(work)!r}, "ok.txt").write_text("x"))
attempt("tmp", lambda: pathlib.Path({str(tmp)!r}, "ok.txt").write_text("x"))
print(json.dumps(out))
"""
        argv = await sandbox.confine([sys.executable, "-c", script], writable=[work, tmp])
        done = await proc.run(argv, cwd=work, env=proc.tests_env(tmp), timeout=120.0)

    assert done.code == 0, done.err
    out = json.loads(done.out)
    assert out["worktree"] == out["tmp"] == "done"  # what it is given
    assert out["post"] != "done" and asked == []  # no word reached the parent
    assert out["results"] == out["elsewhere"] == "PermissionError"
    assert not (results / "junit.xml").exists() and not (tmp_path / "elsewhere.txt").exists()
