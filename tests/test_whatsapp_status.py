import http.client
import json
from unittest.mock import Mock

import pytest

from windows_app import whatsapp_status


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"connected": True, "logged_in": True, "watchdog": {}}, "connected"),
        ({"connected": False, "logged_in": True, "watchdog": {}}, "reconnecting"),
        ({"connected": True, "logged_in": False, "watchdog": {}}, "pairing_required"),
        ({"connected": True, "logged_in": True}, "unavailable"),
    ],
)
def test_status_reads_local_bridge(monkeypatch, data, expected):
    connection = Mock()
    response = connection.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(data).encode()
    factory = Mock(return_value=connection)
    monkeypatch.setattr(http.client, "HTTPConnection", factory)

    assert whatsapp_status.status() == expected
    factory.assert_called_once_with("127.0.0.1", 8081, timeout=1)
    connection.request.assert_called_once_with("GET", "/api/status")
    connection.close.assert_called_once()


def test_status_when_bridge_is_down(monkeypatch):
    connection = Mock()
    connection.request.side_effect = ConnectionRefusedError()
    monkeypatch.setattr(http.client, "HTTPConnection", lambda *a, **kw: connection)

    assert whatsapp_status.status() == "unavailable"
    connection.close.assert_called_once()
