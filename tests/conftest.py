"""Shared pytest configuration.

Problem: test_api.py and test_smoke.py both set os.environ before importing
the app, but Python caches modules. When pytest collects both files in one
process, app.config.settings is frozen after the first import.

Fix: purge all app.* modules from sys.modules at the start of each test file
so every file gets a fresh import with its own environment variables.
"""

import sys

_current_file = None


def pytest_runtest_setup(item):
    global _current_file
    this_file = str(item.fspath)
    if _current_file is None:
        _current_file = this_file
    elif _current_file != this_file:
        _current_file = this_file
        _purge_app_modules()


def _purge_app_modules():
    to_delete = [k for k in sys.modules if k == "app" or k.startswith("app.")]
    for k in to_delete:
        del sys.modules[k]
