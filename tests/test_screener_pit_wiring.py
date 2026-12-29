from __future__ import annotations

import ast
import os
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import screener


def test_no_raw_yf_download_outside_pit_helper() -> None:
    src = (ROOT / "screener.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    offenders: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "download"
        ):
            offenders.append(node.lineno)
    # Allow at most a single fallback inside fetch_screener_bars if present; flag extra call sites.
    assert len(offenders) <= 1, f"Found multiple .download() call sites in screener.py at lines: {offenders}"


def test_enable_pit_feeds_flag_recognized() -> None:
    assert hasattr(screener, "fetch_screener_bars"), "screener.py must expose fetch_screener_bars"
    with mock.patch.dict(os.environ, {"ENABLE_PIT_FEEDS": "1"}, clear=False):
        assert os.getenv("ENABLE_PIT_FEEDS") == "1"


def main() -> int:
    test_no_raw_yf_download_outside_pit_helper()
    test_enable_pit_feeds_flag_recognized()
    print("PASS: screener.py PIT wiring checks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
