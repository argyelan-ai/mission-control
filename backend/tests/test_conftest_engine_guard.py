"""The conftest guard restores lazily imported module engines."""
import sys
import types

import pytest

from tests.conftest import test_engine


@pytest.fixture(scope="module")
def engine_guard_probe():
    name = "app._conftest_engine_guard_probe"
    yield name
    try:
        module = sys.modules.get(name)
        assert module is not None
        import app.database

        assert module.engine is app.database.engine, (
            "a module first imported during the test kept test_engine; the "
            "autouse conftest guard did not restore it to app.database.engine"
        )
    finally:
        sys.modules.pop(name, None)


def test_lazily_imported_module_engine_is_restored(engine_guard_probe, monkeypatch):
    monkeypatch.setattr("app.database.engine", test_engine)
    module = types.ModuleType(engine_guard_probe)
    module.engine = test_engine
    sys.modules[engine_guard_probe] = module
