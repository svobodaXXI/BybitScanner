import pytest

from terminal.runtime import paper_http_server as server


KEY = "BYBITSCANNER_PAPER_FLOW_ONLY_CAPACITY"


@pytest.mark.parametrize("raw,enabled,expected", [
    (None, True, 8),
    ("1", True, 1),
    ("16", True, 16),
    ("32", True, 32),
    ("32", False, 1),
    ("invalid", False, 1),
])
def test_paper_flow_capacity(monkeypatch, raw, enabled, expected):
    if raw is None:
        monkeypatch.delenv(KEY, raising=False)
    else:
        monkeypatch.setenv(KEY, raw)
    hub = server._paper_flow_hub(object(), enabled=enabled)
    assert hub.flow_only_capacity == expected


@pytest.mark.parametrize("raw", ["", "0", "-1", "33", "1.5", "invalid"])
def test_paper_flow_capacity_rejects_invalid(monkeypatch, raw):
    monkeypatch.setenv(KEY, raw)
    with pytest.raises(ValueError, match=KEY):
        server._paper_flow_hub(object(), enabled=True)
