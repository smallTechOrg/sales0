"""The hosted image has no Playwright: everything the hosted scraper0 path imports must load without it.

Regression (SMA-187): the scraper0 step driver imported sales0.scraper.permalink and sales0.scraper.search, which
import Playwright at module level, so every POST /api/scraper0/tick and Runs page step was a 500 in production.
"""

import subprocess
import sys

import pytest

HOSTED_MODULES = [
    "sales0.web.app",
    "sales0.web.routes.scraper0",
    "sales0.services.scraper0_driver",
    "sales0.services.scraper0_status",
    "sales0.services.read_backend",
    "sales0.scraper.scraper0_backend",
    "sales0.scraper.permalink",
    "sales0.scraper.links",
]


@pytest.mark.parametrize("module", HOSTED_MODULES)
def test_imports_without_playwright(module: str) -> None:
    code = (
        "import sys; sys.modules['playwright'] = None; sys.modules['playwright.sync_api'] = None\n"
        f"import importlib; importlib.import_module({module!r})\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
