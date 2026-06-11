"""Shared pytest configuration.

Each test module sets os.environ before importing the app so that
pydantic-settings picks up the right DATABASE_URL / STORAGE_DIR / etc.
The problem is that Python caches modules: once app.config is imported,
get_settings() is frozen via @lru_cache and app.db has a live engine
pointing at whatever DB was configured first.

This conftest runs after each test *file* and purges every app.* module
from sys.modules so the next file gets a clean import with its own env.
"""

import sys


def pytest_runtest_teardown(item, nextitem):
    # When the last test in a file finishes and the next test belongs to
    # a different file, wipe all app modules so the next file reimports them.
    if nextitem is None:
        return
    current_file = item.fspath
    next_file = nextitem.fspath
    if current_file != next_file:
        _purge_app_modules()


def _purge_app_modules():
    to_delete = [key for key in sys.modules if key == "app" or key.startswith("app.")]
    for key in to_delete:
        del sys.modules[key]
