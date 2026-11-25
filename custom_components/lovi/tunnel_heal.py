"""Keep the hub's Cloudflare tunnel token in sync with the Lovi cloud.

If a hub's Cloudflare tunnel is deleted and rebuilt, the cloud holds the new
token and the hub keeps running the old, dead one. Every few minutes this
module tells the cloud which token the cloudflared add-on is running (as a
short fingerprint). When the cloud answers with a different, valid token it
writes it into the add-on's options and restarts only that add-on.

The check works over the hub's outbound internet connection, so it still
works when the tunnel itself is down.

Safety rules:
  * only ever acts on a token the cloud sent over HTTPS with the hub's device secret
  * the token must decode to the Cloudflare token structure ({"a","t","s"})
  * at most one change per cooldown window, so a bad answer cannot cause a restart loop
  * a token is never logged, only its fingerprint
  * any failure is logged and swallowed; it can never break the integration
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Awaitable, Callable

_LOGGER = logging.getLogger(__name__)

# cloudflared add-on slugs seen on Lovi hubs (see Orbit-Setup/ansible-provision.yml).
CLOUDFLARED_SLUGS = ("396f0234_cloudflared", "9074a9fa_cloudflared")
TOKEN_OPTION = "tunnel_token"

CHECK_INTERVAL = timedelta(minutes=2)
FIRST_CHECK_DELAY_SECONDS = 90
APPLY_COOLDOWN_SECONDS = 600
REQUEST_TIMEOUT_SECONDS = 15
# Sent when the add-on has no token at all; matches no real fingerprint.
EMPTY_FINGERPRINT = "0" * 16


def token_fingerprint(token: str) -> str:
    """First 16 hex chars of SHA-256. Must match tokenFingerprint() in the worker."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def is_valid_tunnel_token(token: Any) -> bool:
    """A Cloudflare tunnel token is base64 of JSON with account, tunnel id and secret."""
    if not isinstance(token, str) or not 40 <= len(token) <= 2048:
        return False
    try:
        padded = token + "=" * (-len(token) % 4)
        data = json.loads(base64.b64decode(padded, validate=True))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    return all(isinstance(data.get(k), str) and data[k] for k in ("a", "t", "s"))


@dataclass(frozen=True)
class CloudCredentials:
    heartbeat_url: str
    authorization: str  # full header value, "Bearer <device secret>"


def parse_cloud_credentials(configuration: Any, secrets: Any) -> CloudCredentials | None:
    """Read the heartbeat URL and device secret the provisioning playbook wrote.

    The hub's configuration.yaml has rest_command.lovi_heartbeat.url and
    secrets.yaml has lovi_device_secret: "Bearer <secret>".
    """
    try:
        url = configuration["rest_command"]["lovi_heartbeat"]["url"]
        auth = secrets["lovi_device_secret"]
    except (KeyError, TypeError):
        return None
    if not isinstance(url, str) or not url.startswith("https://") or not url.endswith("/hub/heartbeat"):
        return None
    if not isinstance(auth, str) or not auth.startswith("Bearer ") or len(auth) < 20:
        return None
    return CloudCredentials(url, auth)


class Supervisor:
    """What the healer needs from Home Assistant's Supervisor."""

    async def async_find_cloudflared(self) -> tuple[str, dict[str, Any]] | None:
        """Return (slug, current options) of the installed cloudflared add-on."""
        raise NotImplementedError

    async def async_save_options(self, slug: str, options: dict[str, Any]) -> None:
        """Save the add-on's options (does not restart it)."""
        raise NotImplementedError

    async def async_restart(self, slug: str) -> None:
        """Restart only that add-on."""
        raise NotImplementedError


CredentialsLoader = Callable[[], Awaitable["CloudCredentials | None"]]
HeartbeatPost = Callable[[CloudCredentials, dict[str, Any]], Awaitable["dict[str, Any] | None"]]


class TunnelHealer:
    """One health check; call async_check() on a timer."""

    def __init__(
        self,
        load_credentials: CredentialsLoader,
        supervisor: Supervisor,
        post_heartbeat: HeartbeatPost,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._load_credentials = load_credentials
        self._supervisor = supervisor
        self._post = post_heartbeat
        self._clock = clock
        self._last_applied: float | None = None
        # Set when a new token was saved but the restart failed: cloudflared is
        # still running the old token even though its saved options look right.
        self._restart_pending: str | None = None

    async def async_check(self) -> str:
        """Returns what happened: no_credentials, no_addon, request_failed, in_sync,
        rejected_token, cooldown, applied, apply_failed, restarted or restart_failed."""
        creds = await self._load_credentials()
        if creds is None:
            return "no_credentials"

        found = await self._supervisor.async_find_cloudflared()
        if found is None:
            return "no_addon"
        slug, options = found

        if self._restart_pending == slug:
            try:
                await self._supervisor.async_restart(slug)
            except Exception as err:  # noqa: BLE001
                _LOGGER.error("Could not restart the cloudflared add-on (will retry): %s", err)
                return "restart_failed"
            self._restart_pending = None
            _LOGGER.warning("cloudflared restarted to pick up the updated tunnel token")
            return "restarted"

        current = options.get(TOKEN_OPTION)
        current = current if isinstance(current, str) else ""
        fingerprint = token_fingerprint(current) if current else EMPTY_FINGERPRINT

        reply = await self._post(creds, {"tunnel_token_fp": fingerprint})
        if reply is None:
            return "request_failed"

        new_token = reply.get("tunnel_token")
        if not new_token:
            return "in_sync"
        if not is_valid_tunnel_token(new_token):
            _LOGGER.warning("Cloud sent a tunnel token that is not valid; ignoring it")
            return "rejected_token"
        if new_token == current:
            return "in_sync"

        now = self._clock()
        if self._last_applied is not None and now - self._last_applied < APPLY_COOLDOWN_SECONDS:
            return "cooldown"

        try:
            await self._supervisor.async_save_options(slug, {**options, TOKEN_OPTION: new_token})
        except Exception as err:  # noqa: BLE001 - must never break the integration
            _LOGGER.error("Could not update the cloudflared add-on: %s", err)
            return "apply_failed"

        self._last_applied = now
        try:
            await self._supervisor.async_restart(slug)
        except Exception as err:  # noqa: BLE001
            self._restart_pending = slug
            _LOGGER.error("Saved the new tunnel token but could not restart cloudflared (will retry): %s", err)
            return "restart_failed"
        _LOGGER.warning(
            "Remote-access tunnel token updated from the Lovi cloud (was %s, now %s); cloudflared restarted",
            fingerprint,
            token_fingerprint(new_token),
        )
        return "applied"


# --------------------------------------------------------------------------
# Home Assistant wiring. Kept separate so the logic above is testable without HA.
# --------------------------------------------------------------------------


class _HassSupervisor(Supervisor):
    def __init__(self, hass: Any) -> None:
        self._hass = hass

    def _client(self) -> Any:
        try:
            from homeassistant.components.hassio import get_supervisor_client
        except ImportError:  # older cores keep it in the handler module
            from homeassistant.components.hassio.handler import get_supervisor_client
        return get_supervisor_client(self._hass)

    async def async_find_cloudflared(self) -> tuple[str, dict[str, Any]] | None:
        client = self._client()
        for slug in CLOUDFLARED_SLUGS:
            try:
                info = await client.addons.addon_info(slug)
            except Exception:  # noqa: BLE001 - not installed under this slug
                continue
            options = getattr(info, "options", None)
            # An add-on that is installed always has some options. Empty or missing
            # means "could not read them", which must never look like "no token set".
            if isinstance(options, dict) and options:
                return slug, dict(options)
        return None

    async def async_save_options(self, slug: str, options: dict[str, Any]) -> None:
        from aiohasupervisor.models import AddonsOptions

        await self._client().addons.set_addon_options(slug, AddonsOptions(config=options))

    async def async_restart(self, slug: str) -> None:
        await self._client().addons.restart_addon(slug)


def async_start(hass: Any) -> Callable[[], None]:
    """Start the periodic check. Returns a function that stops it."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    from homeassistant.helpers.event import async_call_later, async_track_time_interval
    from homeassistant.util.yaml import load_yaml

    async def load_credentials() -> CloudCredentials | None:
        def _read() -> CloudCredentials | None:
            from pathlib import Path

            from homeassistant.util.yaml.loader import Secrets

            try:
                # configuration.yaml uses !secret tags, so it must be loaded
                # with a secrets handler or HA refuses to read it.
                configuration = load_yaml(
                    hass.config.path("configuration.yaml"), Secrets(Path(hass.config.config_dir))
                )
                secrets = load_yaml(hass.config.path("secrets.yaml"))
            except Exception as err:  # noqa: BLE001 - hub not provisioned the usual way
                _LOGGER.warning("Tunnel token check disabled: could not read hub configuration (%s)", err)
                return None
            return parse_cloud_credentials(configuration, secrets)

        return await hass.async_add_executor_job(_read)

    async def post_heartbeat(creds: CloudCredentials, payload: dict[str, Any]) -> dict[str, Any] | None:
        import aiohttp

        session = async_get_clientsession(hass)
        try:
            async with session.post(
                creds.heartbeat_url,
                json=payload,
                headers={"Authorization": creds.authorization},
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
            ) as resp:
                if resp.status != 200:
                    return None
                data = await resp.json(content_type=None)
        except Exception:  # noqa: BLE001 - offline or cloud unreachable
            return None
        return data if isinstance(data, dict) else None

    healer = TunnelHealer(load_credentials, _HassSupervisor(hass), post_heartbeat)

    async def _tick(_now: Any = None) -> None:
        try:
            result = await healer.async_check()
            log = _LOGGER.debug if result == "in_sync" else _LOGGER.info
            log("Tunnel token check: %s", result)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Tunnel token check failed")

    cancel_first = async_call_later(hass, FIRST_CHECK_DELAY_SECONDS, _tick)
    cancel_timer = async_track_time_interval(hass, _tick, CHECK_INTERVAL)

    def _stop() -> None:
        cancel_first()
        cancel_timer()

    return _stop
