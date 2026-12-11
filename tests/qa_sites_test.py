import json
from pathlib import Path

import pytest

from qa.run import load_sites


def test_fixture_allowlist(tmp_path: Path) -> None:
    pages = tmp_path / "pages"
    pages.mkdir()
    (pages / "example.html").write_bytes(b"ok")
    config = tmp_path / "sites.json"
    origin = "http://example.localhost:8010"
    config.write_text(json.dumps([origin]))
    assert load_sites(tmp_path) == {origin: b"ok"}
    for invalid in ([], "*", ["*"], [origin, origin], [origin + "/"],
                    ["https://example.com"], ["http://example.localhost.evil:8010"], [None]):
        config.write_text(json.dumps(invalid))
        with pytest.raises(ValueError):
            load_sites(tmp_path)
