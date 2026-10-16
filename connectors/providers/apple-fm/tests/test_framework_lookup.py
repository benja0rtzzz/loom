"""The default host path: `<App>.app/Frameworks/FoundationModelsC.framework/
FoundationModelsC`, found by walking up from the package to the app bundle."""

from loom_apple_fm._bindings import _default_framework_path


def test_lookup_finds_framework_in_the_app(tmp_path):
    start = tmp_path / "Oka.app" / "python" / "lib" / "loom_apple_fm" / "_bindings.py"
    expected = tmp_path.resolve() / "Oka.app" / "Frameworks" / "FoundationModelsC.framework" / "FoundationModelsC"
    assert _default_framework_path(start) == str(expected)


def test_lookup_outside_an_app_finds_nothing(tmp_path):
    assert _default_framework_path(tmp_path / "lib" / "loom_apple_fm" / "_bindings.py") is None
