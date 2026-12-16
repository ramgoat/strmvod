import sys


def test_plugin_imports_without_django():
    import plugin.plugin as p  # noqa: F401
    assert "django" not in sys.modules
