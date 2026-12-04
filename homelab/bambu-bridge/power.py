"""Printer power through a Home Assistant switch (smart plug).

Environment:
    HA_URL              Home Assistant base URL, e.g. http://192.168.0.111:8123
    HA_TOKEN            long-lived access token
    HA_PRINTER_SWITCH   entity id of the plug, e.g. switch.printer_plug

Uses only the standard library so the image needs no new dependency.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request

from control import ControlError

_LOGGER = logging.getLogger("bambu_bridge")


class HomeAssistantPower:
    def __init__(self, url: str, token: str, entity: str, timeout: float = 5.0) -> None:
        self._url = (url or "").rstrip("/")
        self._token = token or ""
        self._entity = entity or ""
        self._timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self._url and self._token and "." in self._entity)

    def _request(self, method: str, path: str, body: dict | None = None) -> dict | list:
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(
            f"{self._url}{path}",
            data=data,
            method=method,
            headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:  # noqa: S310 - URL is admin config
                raw = response.read()
        except urllib.error.HTTPError as error:
            raise ControlError(502, f"home assistant answered {error.code}") from error
        except (urllib.error.URLError, TimeoutError, OSError) as error:
            raise ControlError(502, "home assistant is unreachable") from error
        return json.loads(raw or b"{}")

    def state(self) -> str | None:
        """``"on"``, ``"off"``, or ``None`` when unknown/unconfigured."""
        if not self.configured:
            return None
        try:
            payload = self._request("GET", f"/api/states/{self._entity}")
        except ControlError as error:
            _LOGGER.warning("power state failed: %s", error.message)
            return None
        value = payload.get("state") if isinstance(payload, dict) else None
        return value if value in {"on", "off"} else None

    def set(self, on: bool) -> None:
        if not self.configured:
            raise ControlError(404, "printer power is not configured")
        domain = self._entity.split(".", 1)[0]
        service = "turn_on" if on else "turn_off"
        self._request("POST", f"/api/services/{domain}/{service}", {"entity_id": self._entity})
