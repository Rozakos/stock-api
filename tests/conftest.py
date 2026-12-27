import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture(autouse=True)
def icon_state(tmp_path, monkeypatch):
    """Every test starts with empty icon folders and queues, so a developer's
    data/ folder never leaks in."""
    import main

    monkeypatch.setattr(main, "ICON_DIR", tmp_path / "icons")
    monkeypatch.setattr(main, "LOGO_CACHE_DIR", tmp_path / "logos")
    monkeypatch.setattr(main, "_names", {})
    monkeypatch.setattr(main, "_catalog_state", None)
    monkeypatch.setattr(main, "_counts", None)
    monkeypatch.setattr(main, "_wanted", main.OrderedDict())
    monkeypatch.setattr(main, "_fill_queue", [])
    monkeypatch.setattr(main, "_fill_state", {"next": 0.0, "rebuild": 0.0, "names": None})
    monkeypatch.setattr(main, "_backoff", {})
    monkeypatch.setattr(main, "_failures", {})
    main._rendered.clear()
    main._versions.clear()
