"""Translation files: hassfest rejects HTML, so no string may contain angle brackets."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

_DIR = Path(__file__).parent.parent / "custom_components" / "iwfcam"
_FILES = [_DIR / "strings.json", *sorted((_DIR / "translations").glob("*.json"))]


def _strings(node):
    """Yield every string value of a nested JSON structure."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)


@pytest.mark.parametrize("path", _FILES, ids=lambda p: p.name)
def test_no_html_in_strings(path: Path) -> None:
    bad = [s for s in _strings(json.loads(path.read_text(encoding="utf-8"))) if "<" in s or ">" in s]
    assert not bad
