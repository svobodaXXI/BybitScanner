import inspect
import json
from queue import Queue
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import pytest

from tools import windows_vps_manager as gui
from tools.github_status_reporter import BACKEND, TELEGRAM


def worker():
    method, = [
        cls.worker_local_status
        for cls in vars(gui).values()
        if inspect.isclass(cls)
        and cls.__module__ == gui.__name__
        and "worker_local_status" in vars(cls)
    ]
    return method


@pytest.mark.parametrize("telegram_available", [True, False])
def test_independent_telegram_probe(telegram_available):
    backend = f"{BACKEND}/api/health"
    telegram = f"{TELEGRAM}/health"
    calls = []

    def fetch(url):
        calls.append(url)
        if url == telegram and telegram_available:
            return {"ok": True}
        raise URLError(ConnectionRefusedError())

    obj = SimpleNamespace(events=Queue())
    with patch("tools.github_status_reporter._get", side_effect=fetch):
        worker()(obj, True)

    event, payload = obj.events.get_nowait()
    assert event == "local-observed"
    data = json.loads(payload)
    assert calls == [backend, telegram]
    assert data["api_probes"][backend] == "ConnectionRefusedError"
    assert data["api_probes"][telegram] == (
        "RESPONSE_RECEIVED" if telegram_available
        else "ConnectionRefusedError"
    )


@pytest.mark.parametrize("error, expected", [
    (URLError(ConnectionRefusedError()), "ConnectionRefusedError"),
    (URLError(TimeoutError()), "TimeoutError"),
    (ValueError("private-data"), "INVALID_RESPONSE"),
    (HTTPError("http://localhost", 503, "private-data", {}, None), "HTTP_503"),
])
def test_diagnostic_failure_classification(error, expected):
    obj = SimpleNamespace(events=Queue())
    with patch("tools.github_status_reporter._get", side_effect=error):
        worker()(obj, True)

    event, payload = obj.events.get_nowait()
    assert event == "local-observed"
    data = json.loads(payload)
    assert data["api_probes"][f"{BACKEND}/api/health"] == expected
    assert "private-data" not in payload
