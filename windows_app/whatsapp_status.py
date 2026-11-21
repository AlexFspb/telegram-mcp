"""Read the status of the separate WhatsApp bridge on this computer."""

import http.client
import json

DEFAULT_PORT = 8081


def status(port: int = DEFAULT_PORT) -> str:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", "/api/status")
        response = connection.getresponse()
        if response.status != 200:
            return "unavailable"
        data = json.loads(response.read(16_384))
    except (OSError, http.client.HTTPException, ValueError):
        return "unavailable"
    finally:
        connection.close()

    if not isinstance(data, dict) or not isinstance(data.get("watchdog"), dict):
        return "unavailable"
    connected = data.get("connected")
    logged_in = data.get("logged_in")
    if not isinstance(connected, bool) or not isinstance(logged_in, bool):
        return "unavailable"
    if not logged_in:
        return "pairing_required"
    return "connected" if connected else "reconnecting"
