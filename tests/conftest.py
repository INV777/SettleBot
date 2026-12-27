"""Keep the suite runnable when pytest's shared temp folder belongs to another account.

pytest puts tmp_path under <temp>/pytest-of-<user>. A sandbox or service account that ran the tests earlier can leave
that folder unreadable, and then every test using tmp_path fails before it starts. Nothing is deleted or re-permitted
here: the run simply uses a folder of its own beside it. An explicit --basetemp or PYTEST_DEBUG_TEMPROOT still wins.
"""
from __future__ import annotations

import getpass
import os
import tempfile
from pathlib import Path


def pytest_configure(config):
    if config.option.basetemp or os.environ.get("PYTEST_DEBUG_TEMPROOT"):
        return
    try:
        with os.scandir(Path(tempfile.gettempdir()) / f"pytest-of-{getpass.getuser()}") as entries:
            next(entries, None)
    except FileNotFoundError:
        return  # pytest creates it
    except OSError:
        own = Path(tempfile.gettempdir()) / "settlebot-tests"
        own.mkdir(exist_ok=True)
        os.environ["PYTEST_DEBUG_TEMPROOT"] = str(own)
