"""Isolated fixtures modeling the QQ V2 adapter service boundary."""

import asyncio
import atexit
import importlib
import importlib.util
import os
import secrets
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path

import pytest
import pytest_asyncio

# Keep AstrBot runtime files out of the repository before importing astrbot.
_TEST_ROOT = tempfile.mkdtemp(prefix="hello-bye-pytest-")
os.environ["ASTRBOT_ROOT"] = _TEST_ROOT
atexit.register(shutil.rmtree, _TEST_ROOT, ignore_errors=True)

# Load the checkout as a package so relative plugin imports work in any directory.
_ROOT = Path(__file__).resolve().parents[1]
_PKG = "astrbot_plugin_v2_hello_bye"
if _PKG not in sys.modules:
    _spec = importlib.util.spec_from_loader(_PKG, loader=None, is_package=True)
    _module = importlib.util.module_from_spec(_spec)
    _module.__path__ = [str(_ROOT)]
    sys.modules[_PKG] = _module

from astrbot.api import AstrBotConfig  # noqa: E402
from astrbot.api.star import Context  # noqa: E402

PLUGIN = importlib.import_module(f"{_PKG}.main")
OUTBOX = importlib.import_module(f"{_PKG}.outbox")
RULES = importlib.import_module(f"{_PKG}.rules")

PLATFORM = "qq_v2"
APPID = "test-appid"
ENV = "production"
GROUP = "group-openid-1"
MEMBER = "member-openid-1"
GEN1 = "1" * 32
GEN2 = "2" * 32
OLD_GEN = "0" * 32


class FakeQQError(Exception):
    def __init__(
        self,
        code,
        message="",
        *,
        status=500,
        http_status=None,
        phase=None,
        operation_id=None,
    ):
        super().__init__(message or code)
        self.code = code
        self.status = status
        self.http_status = http_status
        self.phase = phase
        self.operation_id = operation_id


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    def denied(self, address):
        raise AssertionError(f"Tests must not open network connections: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)


@pytest.fixture
def plugin_config():
    return {
        "enabled": True,
        "group_list_mode": "whitelist",
        "group_umos": [],
        "rules": [
            {
                "__template_key": "group",
                "group_umo": f"{PLATFORM}:GroupMessage:{GROUP}",
                "join_enabled": True,
                "join_format": "markdown",
                "join_template": "欢迎 $at $nickname 加入 **$group_name**！",
                "leave_enabled": True,
                "leave_format": "text",
                "leave_template": "$nickname 离开了$group_name。",
                "strict_images": True,
            }
        ],
    }


class FakeNative:
    """QQNative double enforcing instance generations and the parent operation ledger."""

    def __init__(self):
        self.instances = {}
        self.ledger = {}
        self.wire_calls = []
        self.member_calls = []
        self.group_calls = []
        self.status_calls = []
        self.outcome = "sent"

    def set_instance(self, platform, generation, *, appid=APPID, env=ENV):
        self.instances[platform] = {
            "platform_id": platform,
            "generation": generation,
            "appid": appid,
            "env": env,
        }

    def _resolve(self, ref):
        inst = self.instances.get(ref.get("platform_id"))
        if inst is None or inst["generation"] != ref.get("generation"):
            raise FakeQQError("stale_generation", status=409, phase="not_sent")
        return inst

    async def list_instances(self):
        return [
            {"platform_id": p, "generation": inst["generation"]}
            for p, inst in sorted(self.instances.items())
        ]

    async def profiles_get_member(
        self, ref, group_id, member_id, *, mode="prefer_cache"
    ):
        self._resolve(ref)
        self.member_calls.append((group_id, member_id, mode))
        return {"fields": {"nickname": {"value": "新同学"}}}

    async def get_group_info(self, ref, group_id):
        self._resolve(ref)
        self.group_calls.append(group_id)
        return {
            "group_openid": group_id,
            "group_name": "测试群",
            "group_member_num": 10,
        }

    async def post_group_message(
        self,
        ref,
        group_openid,
        *,
        msg_type,
        content=None,
        markdown=None,
        operation_id=None,
    ):
        inst = self._resolve(ref)
        binding = (group_openid, msg_type, content, markdown)
        key = (inst["appid"], inst["env"], operation_id)
        existing = self.ledger.get(key)
        if existing is not None:
            if existing["binding"] != binding:
                raise FakeQQError(
                    "operation_conflict", status=409, operation_id=operation_id
                )
            if existing["state"] == "succeeded":
                return existing["result"]
            phase = (
                "result_unknown"
                if existing["state"] in ("unknown", "in_flight")
                else "not_sent"
            )
            raise FakeQQError(
                "operation_already_attempted",
                status=409,
                phase=phase,
                operation_id=operation_id,
            )

        self.ledger[key] = {"binding": binding, "state": "in_flight", "result": None}
        self.wire_calls.append(
            {
                "ref": dict(ref),
                "group_id": group_openid,
                "operation_id": operation_id,
                "msg_type": msg_type,
                "content": content,
                "markdown": markdown,
            }
        )
        if self.outcome == "sent":
            result = {"id": f"msg-{len(self.wire_calls)}"}
            self.ledger[key].update(state="succeeded", result=result)
            return result
        if self.outcome == "empty":
            self.ledger[key]["state"] = "unknown"
            return {"id": ""}
        if self.outcome == "timeout":
            self.ledger[key]["state"] = "unknown"
            raise TimeoutError("simulated send timeout")
        if self.outcome == "5xx":
            self.ledger[key]["state"] = "unknown"
            raise FakeQQError(
                "qq_api_error",
                status=500,
                http_status=500,
                phase="result_unknown",
                operation_id=operation_id,
            )
        if self.outcome == "rejected":
            self.ledger[key]["state"] = "rejected"
            raise FakeQQError(
                "qq_api_error",
                status=400,
                http_status=400,
                phase="rejected",
                operation_id=operation_id,
            )
        raise AssertionError(f"Unknown outcome {self.outcome!r}")

    async def send_status(self, ref, operation_id):
        inst = self._resolve(ref)
        self.status_calls.append((inst["generation"], operation_id))
        row = self.ledger.get((inst["appid"], inst["env"], operation_id))
        if row is None or row["state"] == "in_flight":
            raise FakeQQError("operation_not_found", status=404)
        return {
            "op_id": operation_id,
            "scene": "group",
            "target": "",
            "source": None,
            "state": row["state"],
            "seq": None,
            "result": row["result"],
            "error": None,
        }


class FakeEvents:
    """QQEvents double replaying inbox rows with CoreConsumer's recovery attribution."""

    def __init__(self, native, plugin):
        self.native = native
        self.plugin = plugin
        self.token = None
        self.inbox = []
        self.consumers = {}
        self.subscriptions = {}
        self.gaps = 0

    async def bind(self, plugin_id, service_id, challenge):
        token = secrets.token_urlsafe(24)
        if not await self.plugin.accept_binding(challenge, token):
            return False
        self.token = token
        return True

    async def diagnostics(self, ref):
        return {
            "subscriptions": len(self.subscriptions),
            "gaps": self.gaps,
            "failures": 0,
        }

    async def subscribe(
        self, ref, names, *, capacity=64, timeout=5, include_recovered=False
    ):
        sid = secrets.token_urlsafe(12)
        self.subscriptions[sid] = {
            "platform_id": ref["platform_id"],
            "generation": ref["generation"],
            "names": set(names),
            "include_recovered": include_recovered,
        }
        return sid

    async def unsubscribe(self, ref, subscription_id):
        entry = self.subscriptions.get(subscription_id)
        if entry is None or entry["generation"] != ref["generation"]:
            return False
        del self.subscriptions[subscription_id]
        return True

    def receive(
        self,
        platform,
        event_id,
        *,
        event=RULES.JOIN,
        group=GROUP,
        member=MEMBER,
        timestamp=None,
        received_generation=GEN1,
        transport="websocket",
    ):
        now = time.time()
        payload = {
            "op": 0,
            "t": event,
            "s": len(self.inbox) + 1,
            "d": {
                "group_openid": group,
                "member_openid": member,
                "timestamp": int(now) if timestamp is None else timestamp,
            },
        }
        if event_id is not None:
            payload["id"] = event_id
        self.inbox.append(
            {
                "receipt": len(self.inbox) + 1,
                "platform_id": platform,
                "payload": payload,
                "received_at": now,
                "received_generation": received_generation,
                "transport": transport,
                "core_done": False,
            }
        )

    def start_instance(self, platform, generation, *, appid=APPID, env=ENV):
        self.native.set_instance(platform, generation, appid=appid, env=env)
        self.consumers[platform] = {
            "generation": generation,
            "appid": appid,
            "env": env,
            "recovered_through": len(self.inbox),
        }

    async def step(self, platform):
        consumer = self.consumers[platform]
        row = next(
            (
                r
                for r in self.inbox
                if r["platform_id"] == platform and not r["core_done"]
            ),
            None,
        )
        if row is None:
            return False
        row["core_done"] = True
        payload = row["payload"]
        event_id = payload.get("id")
        generation = row["received_generation"] or consumer["generation"]
        recovered = row["receipt"] <= consumer["recovered_through"]
        appid, env = consumer["appid"], consumer["env"]
        transport = row["transport"]
        context = {
            "platform_id": platform,
            "appid": appid,
            "environment": env,
            "generation": generation,
            "transport": transport,
            "shard": [0, 1] if transport == "websocket" else None,
            "session_id": "session-1" if transport == "websocket" else None,
            "received_at": row["received_at"],
            "receipt": row["receipt"],
            "recovered": recovered,
            "core_state": "pending",
            "host_state": "not_applicable",
        }
        key = (
            [appid, env, event_id]
            if event_id
            else [appid, env, platform, generation, row["receipt"]]
        )
        required = ("timestamp", "group_openid", "member_openid")
        schema_valid = all(k in payload["d"] for k in required) and bool(event_id)
        for sid, sub in list(self.subscriptions.items()):
            if (
                sub["platform_id"] != platform
                or sub["generation"] != consumer["generation"]
            ):
                continue
            if (
                payload["t"] not in sub["names"]
                or recovered
                and not sub["include_recovered"]
            ):
                continue
            notice = {
                "subscription_id": sid,
                "ref": {
                    "platform_id": platform,
                    "generation": consumer["generation"],
                    "owner_token": self.token,
                },
                "payload": payload,
                "context": context,
                "key": key,
                "known": True,
                "intent": 1 << 24,
                "diagnostic": None,
                "schema_valid": schema_valid,
                "schema_missing": [k for k in required if k not in payload["d"]],
                "schema_invalid": [],
            }
            await self.plugin.on_event(notice)
        return True

    async def drain(self, platform):
        while await self.step(platform):
            pass


class Harness:
    def __init__(self, plugin, native, events, outbox):
        self.plugin = plugin
        self.native = native
        self.events = events
        self.outbox = outbox

    async def rows(self):
        return await self.outbox.db.execute_fetchall(
            "SELECT * FROM outbox ORDER BY rowid"
        )

    async def wait_idle(self):
        for _ in range(200):
            if not self.plugin._wake.is_set():
                pending = await self.outbox.db.execute_fetchall(
                    "SELECT 1 FROM outbox WHERE state IN ('queued','in_flight')"
                )
                if not pending:
                    return
            await asyncio.sleep(0.01)
        raise AssertionError("Outbox worker did not drain in time")


@pytest_asyncio.fixture
async def harness(tmp_path, monkeypatch, plugin_config):
    monkeypatch.setenv("ASTRBOT_ROOT", str(tmp_path))
    monkeypatch.setattr(PLUGIN, "INTERVAL", 0.02)
    host_config = AstrBotConfig(config_path=str(tmp_path / "cmd_config.json"))
    context = Context(asyncio.Queue(), host_config, *([None] * 9))
    plugin = PLUGIN.HelloBye(context, plugin_config)
    native = FakeNative()
    events = FakeEvents(native, plugin)
    events.start_instance(PLATFORM, GEN1)
    plugin.native = native
    plugin.events = events
    await plugin.on_services_ready()
    outbox = plugin._outbox
    try:
        for _ in range(200):
            if events.token and events.subscriptions:
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("Plugin did not bind and subscribe")
        yield Harness(plugin, native, events, outbox)
    finally:
        await plugin.terminate()
