"""The part of the Supervisor that manages add-ons."""

from __future__ import annotations

from typing import Any

from aiohttp import web

ORIGINAL = "local_brunata_fetcher"
FORK = "1a2b3c4d_brunata_fetcher"
MOSQUITTO = "core_mosquitto"


class FakeSupervisor:
    """Add-ons with their state. Every request that changes something is recorded."""

    def __init__(self) -> None:
        """Start without the add-ons that are replaced."""
        self.addons: dict[str, dict[str, str]] = {}
        self.install(MOSQUITTO, "started", "auto")
        self.changes: list[tuple[str, str]] = []
        # Paths that answer with an error
        self.broken: set[str] = set()

    def install(self, slug: str, state: str, boot: str) -> None:
        """Install an add-on or change it."""
        self.addons[slug] = {"state": state, "boot": boot}

    def app(self) -> web.Application:
        """Return the web application."""
        app = web.Application()
        app.add_routes(
            [
                web.get("/addons", self._list),
                web.get("/addons/{slug}/info", self._info),
                web.post("/addons/{slug}/options", self._options),
                web.post("/addons/{slug}/stop", self._stop),
            ]
        )
        return app

    def _answer(self, request: web.Request, data: Any = None) -> web.Response:
        if request.path in self.broken:
            return web.json_response(
                {"result": "error", "message": "Unknown error, see logs"}, status=500
            )
        return web.json_response({"result": "ok", "data": data or {}})

    async def _list(self, request: web.Request) -> web.Response:
        return self._answer(
            request,
            {"addons": [_short(slug, **self.addons[slug]) for slug in self.addons]},
        )

    async def _info(self, request: web.Request) -> web.Response:
        slug = request.match_info["slug"]
        return self._answer(request, _info(slug, **self.addons[slug]))

    async def _options(self, request: web.Request) -> web.Response:
        slug = request.match_info["slug"]
        options = await request.json()
        answer = self._answer(request)
        if answer.status == 200:
            assert list(options) == ["boot"]
            self.addons[slug] |= options
            self.changes.append((slug, f"boot {options['boot']}"))
        return answer

    async def _stop(self, request: web.Request) -> web.Response:
        slug = request.match_info["slug"]
        answer = self._answer(request)
        if answer.status == 200:
            self.addons[slug]["state"] = "stopped"
            self.changes.append((slug, "stop"))
        return answer


def _short(slug: str, state: str, boot: str) -> dict[str, Any]:
    """Return an entry of the list, which does not contain ``boot``."""
    return {
        "advanced": False,
        "available": True,
        "build": True,
        "description": "Test",
        "detached": False,
        "homeassistant": None,
        "icon": False,
        "logo": False,
        "name": "Brunata Fetcher",
        "repository": slug.partition("_")[0],
        "slug": slug,
        "stage": "stable",
        "state": state,
        "system_managed": False,
        "update_available": False,
        "url": None,
        "version": "0.2.2",
        "version_latest": "0.2.2",
    }


def _info(slug: str, state: str, boot: str) -> dict[str, Any]:
    """Return the details of an add-on."""
    return _short(slug, state, boot) | {
        "apparmor": "default",
        "arch": ["amd64"],
        "audio": False,
        "audio_input": None,
        "audio_output": None,
        "auth_api": False,
        "auto_update": False,
        "boot": boot,
        "boot_config": "auto",
        "changelog": True,
        "devices": [],
        "devicetree": False,
        "discovery": [],
        "dns": [],
        "docker_api": False,
        "documentation": True,
        "full_access": False,
        "gpio": False,
        "hassio_api": False,
        "hassio_role": "default",
        "homeassistant_api": False,
        "host_dbus": False,
        "host_ipc": False,
        "host_network": False,
        "host_pid": False,
        "host_uts": False,
        "hostname": slug.replace("_", "-"),
        "ingress": False,
        "ingress_entry": None,
        "ingress_panel": None,
        "ingress_port": None,
        "ingress_url": None,
        "ip_address": "172.30.33.2",
        "kernel_modules": False,
        "log_format": "journal",
        "long_description": None,
        "machine": [],
        "network": None,
        "network_description": None,
        "options": {},
        "privileged": [],
        "protected": True,
        "rating": 6,
        "schema": [],
        "services": ["mqtt:need"],
        "signed": False,
        "startup": "application",
        "stdin": False,
        "system_managed_config_entry": None,
        "translations": {},
        "uart": False,
        "udev": False,
        "usb": False,
        "video": False,
        "watchdog": False,
        "webui": None,
    }
