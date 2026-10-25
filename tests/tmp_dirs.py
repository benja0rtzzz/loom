"""A fixture for the files with many tests that make a temporary folder: `tmp_path`, named by the test.

Pytest's own `tmp_path` finds its folder's name by looking through every folder the session has made so far
(`make_numbered_dir`), so what it costs grows with the suite: a fifth of a millisecond at the start, two and a half by the
time four thousand folders stand, and the product group makes three thousand. This one names the folder by the test's own
id, which no lookup finds. A file takes it by importing it (`# noqa: F401`), as `parse_cache` is taken, and its tests ask
for `tmp_path` as before. Not a test module: pytest collects nothing here.
"""

from __future__ import annotations

import re
import zlib

import pytest


@pytest.fixture
def tmp_path(request, tmp_path_factory):
    """A folder for this test alone, under the session's base folder, named by the test and a checksum of its whole id."""
    name = re.sub(r"\W", "_", request.node.name)[:30]
    return tmp_path_factory.mktemp(f"{name}_{zlib.crc32(request.node.nodeid.encode()):08x}", numbered=False)
