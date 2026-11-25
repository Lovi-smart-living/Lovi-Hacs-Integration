"""Tests for tunnel_heal. The module has no top-level Home Assistant imports, so it is
loaded straight from its file; these tests need no Home Assistant installation."""

import base64
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_SPEC = importlib.util.spec_from_file_location(
    "lovi_tunnel_heal",
    Path(__file__).resolve().parent.parent / "custom_components" / "lovi" / "tunnel_heal.py",
)
th = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = th  # dataclasses needs the module registered
_SPEC.loader.exec_module(th)


def make_token(tunnel="11111111-2222-3333-4444-555555555555", secret="s3cret" * 6):
    raw = json.dumps({"a": "acct123456789", "t": tunnel, "s": secret}).encode()
    return base64.b64encode(raw).decode()


OLD, NEW = make_token("old-tunnel"), make_token("new-tunnel")
CREDS = th.CloudCredentials("https://worker.example/hub/heartbeat", "Bearer " + "x" * 40)


class FakeSupervisor(th.Supervisor):
    def __init__(self, token=OLD, installed=True, fail_apply=False, fail_restart=0):
        self.options = {"tunnel_token": token, "additional_hosts": []}
        self.installed, self.fail_apply, self.fail_restart = installed, fail_apply, fail_restart
        self.applied = []
        self.restarts = 0

    async def async_find_cloudflared(self):
        return ("396f0234_cloudflared", dict(self.options)) if self.installed else None

    async def async_save_options(self, slug, options):
        if self.fail_apply:
            raise RuntimeError("supervisor down")
        self.applied.append((slug, options))
        self.options = options

    async def async_restart(self, slug):
        if self.fail_restart:
            self.fail_restart -= 1
            raise RuntimeError("add-on busy")
        self.restarts += 1


def healer(supervisor, reply, creds=CREDS, clock=None):
    posts = []

    async def load():
        return creds

    async def post(c, payload):
        posts.append(payload)
        return reply() if callable(reply) else reply

    h = th.TunnelHealer(load, supervisor, post, clock or (lambda: 1000.0))
    return h, posts


def test_fingerprint_matches_worker_algorithm():
    # sha256("abc") = ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad
    assert th.token_fingerprint("abc") == "ba7816bf8f01cfea"


def test_token_validation():
    assert th.is_valid_tunnel_token(NEW)
    for bad in [None, "", "short", "not base64 !!!" * 5, base64.b64encode(b"[1,2,3]" * 10).decode(),
                base64.b64encode(json.dumps({"a": "x", "t": "y"}).encode() * 3).decode(), 12345]:
        assert not th.is_valid_tunnel_token(bad)


def test_credentials_parse_and_reject():
    cfg = {"rest_command": {"lovi_heartbeat": {"url": "https://w.example/hub/heartbeat"}}}
    sec = {"lovi_device_secret": "Bearer " + "y" * 40}
    assert th.parse_cloud_credentials(cfg, sec).heartbeat_url == "https://w.example/hub/heartbeat"
    assert th.parse_cloud_credentials({}, sec) is None
    assert th.parse_cloud_credentials(cfg, {}) is None
    assert th.parse_cloud_credentials(cfg, {"lovi_device_secret": "no-bearer"}) is None
    http = {"rest_command": {"lovi_heartbeat": {"url": "http://w.example/hub/heartbeat"}}}
    assert th.parse_cloud_credentials(http, sec) is None
    other = {"rest_command": {"lovi_heartbeat": {"url": "https://evil.example/steal"}}}
    assert th.parse_cloud_credentials(other, sec) is None


@pytest.mark.asyncio
async def test_applies_new_token_and_keeps_other_options():
    sup = FakeSupervisor()
    h, posts = healer(sup, {"ok": True, "tunnel_token": NEW})
    assert await h.async_check() == "applied"
    assert posts == [{"tunnel_token_fp": th.token_fingerprint(OLD)}]
    slug, options = sup.applied[0]
    assert slug == "396f0234_cloudflared"
    assert options == {"tunnel_token": NEW, "additional_hosts": []}


@pytest.mark.asyncio
async def test_in_sync_when_cloud_sends_no_token():
    sup = FakeSupervisor()
    h, _ = healer(sup, {"ok": True})
    assert await h.async_check() == "in_sync"
    assert sup.applied == []


@pytest.mark.asyncio
async def test_rejects_garbage_token():
    sup = FakeSupervisor()
    h, _ = healer(sup, {"ok": True, "tunnel_token": "<script>alert(1)</script>" * 3})
    assert await h.async_check() == "rejected_token"
    assert sup.applied == []


@pytest.mark.asyncio
async def test_same_token_is_not_reapplied():
    sup = FakeSupervisor(token=NEW)
    h, _ = healer(sup, {"ok": True, "tunnel_token": NEW})
    assert await h.async_check() == "in_sync"
    assert sup.applied == []


@pytest.mark.asyncio
async def test_cooldown_stops_restart_loops():
    now = [1000.0]
    sup = FakeSupervisor()
    flip = iter([NEW, make_token("third"), make_token("fourth")])
    h, _ = healer(sup, lambda: {"ok": True, "tunnel_token": next(flip)}, clock=lambda: now[0])
    assert await h.async_check() == "applied"
    now[0] += 60
    assert await h.async_check() == "cooldown"
    assert len(sup.applied) == 1
    now[0] += th.APPLY_COOLDOWN_SECONDS
    assert await h.async_check() == "applied"


@pytest.mark.asyncio
async def test_no_change_when_cloud_unreachable_or_not_provisioned_or_no_addon():
    sup = FakeSupervisor()
    assert await healer(sup, None)[0].async_check() == "request_failed"
    assert await healer(sup, {"ok": True}, creds=None)[0].async_check() == "no_credentials"
    assert await healer(FakeSupervisor(installed=False), {"ok": True})[0].async_check() == "no_addon"
    assert sup.applied == []


@pytest.mark.asyncio
async def test_apply_failure_is_reported_not_raised_and_not_counted_for_cooldown():
    sup = FakeSupervisor(fail_apply=True)
    h, _ = healer(sup, {"ok": True, "tunnel_token": NEW})
    assert await h.async_check() == "apply_failed"
    sup.fail_apply = False
    assert await h.async_check() == "applied"  # retried immediately, no cooldown after a failure


@pytest.mark.asyncio
async def test_empty_addon_token_sends_placeholder_fingerprint():
    sup = FakeSupervisor(token="")
    h, posts = healer(sup, {"ok": True, "tunnel_token": NEW})
    assert await h.async_check() == "applied"
    assert posts == [{"tunnel_token_fp": "0" * 16}]


class _FakeAddons:
    def __init__(self, behaviour):
        self._behaviour = behaviour

    async def addon_info(self, slug):
        result = self._behaviour.get(slug)
        if isinstance(result, Exception):
            raise result
        return result


class _Info:
    def __init__(self, options):
        self.options = options


def _hass_supervisor(behaviour):
    sup = th._HassSupervisor(hass=None)
    sup._client = lambda: type("C", (), {"addons": _FakeAddons(behaviour)})()
    return sup


@pytest.mark.asyncio
async def test_supervisor_reads_options_from_addon_info():
    opts = {"tunnel_token": OLD, "additional_hosts": []}
    sup = _hass_supervisor({"396f0234_cloudflared": _Info(opts)})
    assert await sup.async_find_cloudflared() == ("396f0234_cloudflared", opts)


@pytest.mark.asyncio
async def test_supervisor_treats_empty_or_unreadable_options_as_unknown_not_as_no_token():
    for bad in ({}, None, "oops"):
        sup = _hass_supervisor({"396f0234_cloudflared": _Info(bad)})
        assert await sup.async_find_cloudflared() is None
    sup = _hass_supervisor({"396f0234_cloudflared": RuntimeError("403"), "9074a9fa_cloudflared": RuntimeError("404")})
    assert await sup.async_find_cloudflared() is None


@pytest.mark.asyncio
async def test_supervisor_falls_back_to_second_known_slug():
    opts = {"tunnel_token": OLD}
    sup = _hass_supervisor({"396f0234_cloudflared": RuntimeError("not installed"), "9074a9fa_cloudflared": _Info(opts)})
    assert await sup.async_find_cloudflared() == ("9074a9fa_cloudflared", opts)


@pytest.mark.asyncio
async def test_restart_failure_after_save_is_retried_even_though_options_look_in_sync():
    sup = FakeSupervisor(fail_restart=2)
    h, _ = healer(sup, {"ok": True})  # cloud: in sync once the token is saved
    h._post = None
    replies = iter([{"ok": True, "tunnel_token": NEW}])

    async def post(c, payload):
        return next(replies, {"ok": True})

    h._post = post
    assert await h.async_check() == "restart_failed"   # token saved, restart failed
    assert sup.options["tunnel_token"] == NEW and sup.restarts == 0
    assert await h.async_check() == "restart_failed"   # still busy, retried
    assert await h.async_check() == "restarted"        # retried until it works
    assert sup.restarts == 1
    assert await h.async_check() == "in_sync"          # and then it stops
    assert sup.restarts == 1


@pytest.mark.asyncio
async def test_successful_apply_restarts_exactly_once():
    sup = FakeSupervisor()
    h, _ = healer(sup, {"ok": True, "tunnel_token": NEW})
    assert await h.async_check() == "applied"
    assert sup.restarts == 1
