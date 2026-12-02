"""`python -m loom.secrets set|list|delete` — the operator's way to store a secret
in the same file store the API and bundles resolve from (ADR 0008).

The value comes from standard input only and never appears in stdout or stderr:
each test that feeds a canary checks both streams for it.
"""

from __future__ import annotations

import io
import sys

import pytest

from loom.secrets import FileSecretBackend, SecretResolutionError
from loom.secrets.__main__ import main
from loom.secrets.file_backend import _parse_ref

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

CANARY = "CANARY-7f3a9c-do-not-echo"


@pytest.fixture
def cwd(tmp_path, monkeypatch):  # noqa: F811
    """The default store is ./.loom/secrets: run each test in its own folder."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _stdin(monkeypatch, text):
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def test_set_then_resolve(cwd, monkeypatch, capsys):
    _stdin(monkeypatch, "s3cr3t-value\n")
    assert main(["set", "vault://gmail/oauth"]) == 0
    assert FileSecretBackend().resolve("vault://gmail/oauth") == "s3cr3t-value"
    out = capsys.readouterr()
    assert "vault://gmail/oauth" in out.out
    assert "s3cr3t-value" not in out.out + out.err


def test_set_strips_one_trailing_newline(cwd, monkeypatch):
    _stdin(monkeypatch, "two-newlines\n\n")
    assert main(["set", "vault://gmail/oauth"]) == 0
    assert (cwd / ".loom" / "secrets" / "gmail" / "oauth").read_text(encoding="utf-8") == "two-newlines\n"


def test_set_keeps_input_without_newline(cwd, monkeypatch):
    _stdin(monkeypatch, "no-newline")
    assert main(["set", "vault://gmail/oauth"]) == 0
    assert FileSecretBackend().resolve("vault://gmail/oauth") == "no-newline"


@pytest.mark.parametrize("text", ["", "\n"])
def test_set_empty_input_refused(cwd, monkeypatch, capsys, text):
    _stdin(monkeypatch, text)
    assert main(["set", "vault://gmail/oauth"]) != 0
    assert not (cwd / ".loom" / "secrets" / "gmail" / "oauth").exists()
    assert "empty" in capsys.readouterr().err


@pytest.mark.parametrize(
    "ref",
    ["gmail/oauth", "vault://gmail", "vault://gmail/a/b", "vault://../etc/passwd", "vault://gmail/.."],
)
def test_set_malformed_ref_refused(cwd, monkeypatch, capsys, ref):
    _stdin(monkeypatch, CANARY + "\n")
    assert main(["set", ref]) != 0
    assert not (cwd / ".loom").exists()
    err = capsys.readouterr()
    assert "malformed secret_ref" in err.err
    assert CANARY not in err.out + err.err


def test_ref_with_trailing_newline_refused(cwd, monkeypatch, capsys):
    """Regression: `_REF_RE` ended in `$`, which matches before a trailing newline, so
    `vault://gmail/oauth\\n` parsed as `gmail/oauth` and was stored there. Without the
    fullmatch this test fails: the ref would be accepted and the file written."""
    with pytest.raises(SecretResolutionError, match="malformed secret_ref"):
        _parse_ref("vault://gmail/oauth\n")
    _stdin(monkeypatch, CANARY + "\n")
    assert main(["set", "vault://gmail/oauth\n"]) != 0
    assert not (cwd / ".loom").exists()


def test_set_value_argument_not_echoed(cwd, monkeypatch, capsys):
    _stdin(monkeypatch, "")
    assert main(["set", "vault://gmail/oauth", CANARY]) != 0
    assert not (cwd / ".loom").exists()
    err = capsys.readouterr()
    assert CANARY not in err.out + err.err


def test_set_unwritable_store_not_echoed(cwd, monkeypatch, capsys):
    (cwd / ".loom").mkdir()
    (cwd / ".loom" / "secrets").write_text("a file, not a folder", encoding="utf-8")
    _stdin(monkeypatch, CANARY + "\n")
    assert main(["set", "vault://gmail/oauth"]) != 0
    err = capsys.readouterr()
    assert err.err and CANARY not in err.out + err.err


def test_list_shows_names_not_values(cwd, monkeypatch, capsys):
    _stdin(monkeypatch, CANARY + "\n")
    main(["set", "vault://gmail/oauth"])
    _stdin(monkeypatch, "other-" + CANARY + "\n")
    main(["set", "vault://gmail/api-key"])
    capsys.readouterr()
    assert main(["list", "gmail"]) == 0
    out = capsys.readouterr()
    assert out.out.splitlines() == ["api-key", "oauth"]
    assert CANARY not in out.out + out.err


def test_list_unused_namespace_is_empty(cwd, capsys):
    assert main(["list", "nothing-here"]) == 0
    assert capsys.readouterr().out == ""


def test_list_malformed_namespace_refused(cwd, capsys):
    assert main(["list", "../etc"]) != 0
    assert "malformed secret namespace" in capsys.readouterr().err


def test_delete_removes_the_secret(cwd, monkeypatch, capsys):
    _stdin(monkeypatch, CANARY + "\n")
    main(["set", "vault://gmail/oauth"])
    capsys.readouterr()
    assert main(["delete", "vault://gmail/oauth"]) == 0
    out = capsys.readouterr()
    assert CANARY not in out.out + out.err
    with pytest.raises(SecretResolutionError, match="no secret stored"):
        FileSecretBackend().resolve("vault://gmail/oauth")


def test_delete_missing_secret_refused(cwd, capsys):
    assert main(["delete", "vault://gmail/oauth"]) != 0
    assert "no secret stored" in capsys.readouterr().err


def test_delete_malformed_ref_refused(cwd, capsys):
    assert main(["delete", "gmail/oauth"]) != 0
    assert "malformed secret_ref" in capsys.readouterr().err


def test_unknown_command_is_usage_error(cwd, capsys):
    assert main(["frobnicate", "vault://gmail/oauth"]) != 0
    assert "usage" in capsys.readouterr().err


def test_value_never_echoed_on_any_path(cwd, monkeypatch, capsys):
    """Every command's stdout and stderr, across success and refusal, lack the canary."""
    seen = []
    _stdin(monkeypatch, CANARY + "\n")
    seen.append(main(["set", "vault://gmail/oauth"]))
    _stdin(monkeypatch, CANARY + "\n")
    seen.append(main(["set", "not-a-ref"]))
    seen.append(main(["list", "gmail"]))
    seen.append(main(["delete", "vault://gmail/oauth"]))
    seen.append(main(["delete", "vault://gmail/oauth"]))
    out = capsys.readouterr()
    assert seen[0] == 0 and seen[1] != 0
    assert CANARY not in out.out + out.err
