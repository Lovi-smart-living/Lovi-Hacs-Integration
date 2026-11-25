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
    def __init__(self, token=OLD, installed=True, fail_apply=False):
        self.options = {"tunnel_token": token, "additional_hosts": []}
        self.installed, self.fail_apply = installed, fail_apply
        self.applied = []

    async def async_find_cloudflared(self):
        return ("396f0234_cloudflared", dict(self.options)) if self.installed else None

    async def async_apply_options(self, slug, options):
        if self.fail_apply:
            raise RuntimeError("supervisor down")
        self.applied.append((slug, options))
        self.options = options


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
