"""The v0 secrets resolver — ``FileSecretBackend`` and
``write_ephemeral_auth_config`` in isolation. The end-to-end "reaches a
launched adapter" DoD and the non-leakage canary regression live in
``test_singer_launcher.py`` alongside the rest of ``SingerAdapter``'s
subprocess-launch coverage, not restated here.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from loom.contracts import AuthSpec, AuthType
from loom.secrets import (
    DEFAULT_SECRETS_DIR,
    FileSecretBackend,
    SecretResolutionError,
    write_ephemeral_auth_config,
)
from loom.secrets.file_backend import _parse_ref

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)

# --- ref parsing ---------------------------------------------------------------


def test_parse_ref_accepts_namespace_name():
    assert _parse_ref("vault://gmail/oauth") == ("gmail", "oauth")
    assert _parse_ref("vault://slack/webhook-token") == ("slack", "webhook-token")


@pytest.mark.parametrize(
    "ref",
    [
        "vault://unused",  # no '/name' segment (the AuthSpec reverse-direction test's ref)
        "vault://gmail/",  # empty name
        "vault:///oauth",  # empty namespace
        "vault://gmail/oauth/extra",  # too many segments
        "http://gmail/oauth",  # wrong scheme
        "vault://../etc/passwd",  # '.' has no spelling in the charset -- rejected, not sanitized
        "vault://gmail/..",
        "not-a-ref-at-all",
    ],
)
def test_parse_ref_rejects_malformed(ref):
    with pytest.raises(SecretResolutionError, match="malformed secret_ref"):
        _parse_ref(ref)


# --- FileSecretBackend: put/resolve round trip + permissions -------------------


def test_put_then_resolve_round_trips(tmp_path):
    backend = FileSecretBackend(base_dir=tmp_path)
    backend.put("vault://gmail/oauth", "s3cr3t-value")
    assert backend.resolve("vault://gmail/oauth") == "s3cr3t-value"


def test_put_raw_resolve_strips_newline(tmp_path):
    backend = FileSecretBackend(base_dir=tmp_path)
    path = tmp_path / "gmail" / "oauth"
    path.parent.mkdir(parents=True)
    path.write_text("value-with-newline\n", encoding="utf-8")
    assert backend.resolve("vault://gmail/oauth") == "value-with-newline"


def test_put_sets_0600_file_0700_dir(tmp_path):
    backend = FileSecretBackend(base_dir=tmp_path)
    backend.put("vault://gmail/oauth", "s3cr3t-value")

    file_path = tmp_path / "gmail" / "oauth"
    dir_path = tmp_path / "gmail"
    file_mode = stat.S_IMODE(file_path.stat().st_mode)
    dir_mode = stat.S_IMODE(dir_path.stat().st_mode)
    assert file_mode == 0o600, oct(file_mode)
    assert dir_mode == 0o700, oct(dir_mode)


def test_resolve_missing_ref_no_leak(tmp_path):
    backend = FileSecretBackend(base_dir=tmp_path)
    with pytest.raises(SecretResolutionError, match="no secret stored at 'vault://gmail/oauth'"):
        backend.resolve("vault://gmail/oauth")


def test_default_base_dir_loom_namespace():
    assert DEFAULT_SECRETS_DIR == Path(".loom") / "secrets"


# --- write_ephemeral_auth_config: the injection helper --------------------------


def test_ephemeral_config_none_auth():
    assert write_ephemeral_auth_config(AuthSpec(type=AuthType.none)) is None


def test_ephemeral_config_verbatim_0600(tmp_path):
    backend = FileSecretBackend(base_dir=tmp_path)
    # Deliberately nested JSON -- exactly the shape env-var delivery cannot
    # carry (singer-sdk flattens it). The resolver stays agnostic to
    # this shape: it writes whatever string material the backend hands back.
    material = '{"oauth_credentials": {"client_id": "x", "refresh_token": "y"}, "user_id": "me"}'
    backend.put("vault://gmail/oauth", material)
    auth = AuthSpec(type=AuthType.api_token, secret_ref="vault://gmail/oauth")

    path = write_ephemeral_auth_config(auth, backend=backend)

    try:
        assert path is not None
        assert path.read_text(encoding="utf-8") == material
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        path.unlink(missing_ok=True)


def test_ephemeral_config_resolve_failure(tmp_path):
    backend = FileSecretBackend(base_dir=tmp_path)
    auth = AuthSpec(type=AuthType.api_token, secret_ref="vault://slack/webhook-token")

    before = set(tmp_path.iterdir())
    with pytest.raises(SecretResolutionError, match="no secret stored at"):
        write_ephemeral_auth_config(auth, backend=backend)
    # Resolution failed before any temp file was created -- nothing to clean up.
    assert set(tmp_path.iterdir()) == before


def test_ephemeral_config_default_backend(
    tmp_path, monkeypatch
):
    # No backend supplied -> the module default (FileSecretBackend() against the
    # process cwd's .loom/secrets); chdir to an empty tmp_path so this can't
    # accidentally resolve against a real dev store left on disk.
    monkeypatch.chdir(tmp_path)
    auth = AuthSpec(type=AuthType.api_token, secret_ref="vault://svc/creds")
    with pytest.raises(SecretResolutionError, match="no secret stored at"):
        write_ephemeral_auth_config(auth)
