"""Server libraries genuinely absent (ADR 0012 §1): every module outside
`loom.api` imports with fastapi and uvicorn blocked, and `python -m loom.api`
without the server libraries exits with a one-line reason, not a traceback.

Both run in a *fresh subprocess*, never `monkeypatch.setitem(sys.modules,
...)`: fastapi/uvicorn are already imported by the time this suite reaches
this file, so an in-process poison proves nothing about a host where they
were never installed. A `sys.meta_path` finder installed first is the one
way to make `import fastapi`/`uvicorn` fail like a missing package.

`loom.api`'s own submodules are excluded from the "must import cleanly"
walk: `app.py`, `stream.py` and its siblings import `fastapi` at module
scope by design -- that IS the server. Only `__init__.py` (lazy
`create_app`) and `__main__.py` (its own guarded import) are hardened to
survive without them; both get their own assertion below.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

_BLOCK_FASTAPI_AND_UVICORN = textwrap.dedent(
    """\
    import sys

    class _Blocker:
        def find_spec(self, fullname, path, target=None):
            if fullname in ("fastapi", "uvicorn") or fullname.startswith(
                ("fastapi.", "uvicorn.")
            ):
                # `name=` matches real CPython import-failure behavior (a
                # genuinely missing top-level package always sets it) --
                # `loom/api/__main__.py` keys its narrowed catch on it.
                raise ModuleNotFoundError(
                    f"No module named {fullname!r} (blocked for this test)",
                    name=fullname,
                )
            return None

    sys.meta_path.insert(0, _Blocker())
    """
)


def _run(script: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_modules_import_without_fastapi():
    script = _BLOCK_FASTAPI_AND_UVICORN + textwrap.dedent(
        """\
        import importlib
        import pkgutil

        import loom

        mods = [
            m.name
            for m in pkgutil.walk_packages(loom.__path__, prefix="loom.")
            if not (m.name == "loom.api" or m.name.startswith("loom.api."))
        ]
        # A regression in the walk itself (e.g. an empty `loom.__path__`)
        # would make every assertion below vacuously pass -- pin a floor.
        assert len(mods) > 40, (
            f"only found {len(mods)} loom submodules outside loom.api -- "
            "walk_packages is not exercising the real tree"
        )
        failures = []
        for name in ["loom", *mods]:
            try:
                importlib.import_module(name)
            except Exception as e:
                failures.append(f"{name}: {e!r}")
        if failures:
            raise SystemExit("\\n".join(failures))
        """
    )
    result = _run(script)
    assert result.returncode == 0, result.stdout + result.stderr


def test_api_init_lazy_app_needs_fastapi():
    script = _BLOCK_FASTAPI_AND_UVICORN + textwrap.dedent(
        """\
        import loom.api  # must not touch fastapi/uvicorn at import time

        try:
            loom.api.create_app
        except ModuleNotFoundError:
            pass
        else:
            raise SystemExit("create_app should have raised once actually accessed")
        """
    )
    result = _run(script)
    assert result.returncode == 0, result.stdout + result.stderr


def test_unrelated_not_found_not_mislabeled():
    # A bare `except ImportError` in `__main__.py` also
    # swallowed a genuinely broken install (e.g. a `loom.safety` submodule
    # missing) and reported it as "server libraries not installed" -- CLAUDE.md
    # "fail loudly on the interior". Block something `.app` needs that is
    # none of uvicorn/fastapi/starlette; it must surface as itself.
    script = textwrap.dedent(
        """\
        import sys

        class _Blocker:
            def find_spec(self, fullname, path, target=None):
                if fullname == "loom.safety.registry":
                    raise ModuleNotFoundError(
                        "No module named 'loom.safety.registry' (simulated unrelated bug)",
                        name=fullname,
                    )
                return None

        sys.meta_path.insert(0, _Blocker())
        import loom.api.__main__
        """
    )
    result = _run(script)
    assert result.returncode != 0
    assert "Traceback" in result.stderr
    assert "loom.safety.registry" in result.stderr
    assert "server libraries not installed" not in result.stderr


def test_python_m_api_no_traceback():
    script = _BLOCK_FASTAPI_AND_UVICORN + textwrap.dedent(
        """\
        import sys

        sys.argv = ["loom.api", "unused-bundle-path.yaml"]
        from loom.api.__main__ import main

        raise SystemExit(main())
        """
    )
    result = _run(script)
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert result.stdout == ""
    lines = [ln for ln in result.stderr.splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected exactly one stderr line, got:\n{result.stderr}"
    assert "fastapi/uvicorn" in lines[0]
    assert "Traceback" not in result.stderr
