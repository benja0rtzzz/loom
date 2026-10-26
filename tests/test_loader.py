"""Tests for bundle loading, schema version validation, and config parsing."""

from pathlib import Path

import pytest

from loom.config import load_bundle
from loom.errors import BundleInvalid

from .tmp_dirs import tmp_path  # noqa: F401  (a fixture)


class TestSchemaVersionCheck:
    """Tests for schema_version validation per ADR 0002."""

    _YAML = """
name: test-agent
schema_version: {version}
goal:
  objectives:
    stay_on: "true"
behavior:
  directive: Test agent
inference:
  provider: native
  model: echo
  endpoint: http://127.0.0.1:8080/v1
"""

    def test_schema_version_v1_loads_green(self, tmp_path: Path) -> None:
        """A bundle with schema_version: v1 loads successfully."""
        bundle_yaml = tmp_path / "test.yaml"
        bundle_yaml.write_text(self._YAML.format(version="v1"))
        bundle = load_bundle(bundle_yaml)
        assert bundle.schema_version == "v1"
        assert bundle.name == "test-agent"

    # ADR 0002's Verify line names the two refusals below, so each keeps its own name.
    def _refusal(self, tmp_path: Path, version: str) -> str:
        bundle_yaml = tmp_path / "test.yaml"
        bundle_yaml.write_text(self._YAML.format(version=version))
        with pytest.raises(BundleInvalid) as exc_info:
            load_bundle(bundle_yaml)
        return str(exc_info.value)

    def test_schema_version_newer_than_v1_fails(self, tmp_path: Path) -> None:
        """A bundle with schema_version: v2 (newer than runtime) is rejected."""
        error_msg = self._refusal(tmp_path, "v2")
        for needle in ("v2", "v1", "ADR 0002", "Upgrade Loom"):
            assert needle in error_msg

    def test_schema_version_unrecognized_fails(self, tmp_path: Path) -> None:
        """A bundle with unrecognized schema_version format is rejected."""
        error_msg = self._refusal(tmp_path, "invalid")
        for needle in ("unrecognized", "invalid", "ADR 0002"):
            assert needle in error_msg

    def test_all_example_bundles_still_load(self) -> None:
        """Every example bundle (with schema_version: v1) loads without error."""
        from .test_examples import EXAMPLES  # tracked bundles only

        example_bundles = EXAMPLES

        assert len(example_bundles) > 0, "No example bundles found"

        for bundle_path in example_bundles:
            # Should not raise; the check passes and validation succeeds
            bundle = load_bundle(bundle_path)
            assert bundle.schema_version == "v1"
