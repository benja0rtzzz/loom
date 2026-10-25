"""A fixture for the files whose tests make an HTTP client of their own: the certificate bundle it loads is one certificate.

An `httpx.Client()` built with no transport of its test's own loads the bundle of certificates (about a hundred and forty
kilobytes) into a TLS context for itself and for each proxy the environment names, three milliseconds each: fourteen
milliseconds a client where a sandbox names proxies. No test here speaks TLS (they reach loopback servers and mock
transports), so the bundle is only parsed. `SSL_CERT_FILE` names a file of the first certificate of the bundle for a file's
tests, and goes back to what it was after them. A file takes this by importing it (`# noqa: F401`), as `parse_cache` is taken.
Not a test module: pytest collects nothing here.
"""

from __future__ import annotations

from pathlib import Path

import certifi
import pytest

_END = "-----END CERTIFICATE-----\n"


def stands_aside(items, module) -> bool:
    """Whether a selected real-model test lives in `module`: a real model's TLS needs the whole bundle."""
    return any(item.get_closest_marker("real_inference") for item in items if item.module is module)


@pytest.fixture(autouse=True, scope="module")
def one_certificate(request, tmp_path_factory):
    if stands_aside(request.session.items, request.module):
        yield
        return
    bundle = Path(certifi.where()).read_text()
    first = bundle[bundle.index("-----BEGIN CERTIFICATE-----"):bundle.index(_END) + len(_END)]
    path = tmp_path_factory.mktemp("one-certificate") / "ca.pem"
    path.write_text(first)
    patch = pytest.MonkeyPatch()
    patch.setenv("SSL_CERT_FILE", str(path))
    yield
    patch.undo()
