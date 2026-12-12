"""Regression coverage for recovered member notices and generation isolation."""

import asyncio
import hashlib
import json
import time

import pytest
from conftest import (
    APPID,
    ENV,
    GEN1,
    GEN2,
    GROUP,
    MEMBER,
    OLD_GEN,
    OUTBOX,
    PLATFORM,
    RULES,
)

pytestmark = pytest.mark.asyncio


def operation_id(event_id, *, appid=APPID, env=ENV):
    key = json.dumps([appid, env, event_id], separators=(",", ":"))
    return "hello-bye-" + hashlib.sha256(key.encode()).hexdigest()


async def test_recovered_current_generation_is_sent_by_worker(harness):
    h = harness
    h.events.receive(
        PLATFORM, "recovered-current", received_generation=GEN1, transport="websocket"
    )
    h.events.start_instance(PLATFORM, GEN1)
    await h.events.drain(PLATFORM)
    await h.wait_idle()

    rows = await h.rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["state"] == "sent"
    assert row["generation"] == GEN1
    assert row["op"] == operation_id("recovered-current")
    assert (row["appid"], row["environment"]) == (APPID, ENV)
    assert h.plugin._subs[PLATFORM].bot == (APPID, ENV)

    assert len(h.native.wire_calls) == 1
    call = h.native.wire_calls[0]
    assert call["operation_id"] == row["op"]
    assert call["ref"] == {
        "platform_id": PLATFORM,
        "generation": GEN1,
        "owner_token": h.events.token,
    }
    assert "新同学" in call["markdown"]["content"]
    assert "测试群" in call["markdown"]["content"]
    assert h.native.member_calls == [(GROUP, MEMBER, "prefer_cache")]
    assert h.native.group_calls == [GROUP]


@pytest.mark.parametrize(
    ("received_generation", "transport", "timestamp_offset"),
    [
        (OLD_GEN, "websocket", 0),
        (None, None, 0),
        (GEN1, "websocket", -OUTBOX.MAX_AGE - 1),
    ],
    ids=["old-generation", "unconfirmed-generation", "expired-window"],
)
async def test_unsendable_recovered_events_are_skipped_not_queued(
    harness, received_generation, transport, timestamp_offset
):
    h = harness
    h.events.receive(
        PLATFORM,
        "unsendable-recovered",
        received_generation=received_generation,
        transport=transport,
        timestamp=int(time.time()) + timestamp_offset,
    )
    h.events.start_instance(PLATFORM, GEN1)
    await h.events.drain(PLATFORM)
    await h.plugin._outbox.maintain()
    await h.wait_idle()

    rows = await h.rows()
    assert len(rows) == 1
    assert rows[0]["state"] == "skipped"
    assert h.native.wire_calls == []
    confirmed = received_generation == GEN1 and transport is not None
    assert (h.plugin._subs[PLATFORM].bot == (APPID, ENV)) is confirmed
    assert await h.outbox.next_job(PLATFORM, GEN1, None) is None

    await h.outbox.maintain()
    assert (await h.rows())[0]["state"] == "skipped"


async def test_live_event_sets_bot_and_sends_and_stale_live_is_ignored(harness):
    h = harness
    h.events.start_instance(PLATFORM, GEN1)
    h.events.receive(PLATFORM, "stale-live", received_generation=OLD_GEN)
    h.events.receive(PLATFORM, "live-join", received_generation=GEN1)
    await h.events.drain(PLATFORM)
    await h.wait_idle()

    assert h.plugin._subs[PLATFORM].bot == (APPID, ENV)
    rows = await h.rows()
    assert [r["op"] for r in rows] == [operation_id("live-join")]
    assert rows[0]["state"] == "sent"
    assert len(h.native.wire_calls) == 1

    # A recovered replay of the already-sent event ID must deduplicate without resending.
    h.events.receive(PLATFORM, "live-join", received_generation=GEN1)
    h.events.start_instance(PLATFORM, GEN1)
    await h.events.drain(PLATFORM)
    await h.wait_idle()
    assert len(await h.rows()) == 1
    assert len(h.native.wire_calls) == 1


@pytest.mark.parametrize("outcome", ["timeout", "5xx", "empty", "rejected"])
async def test_uncertain_or_rejected_send_is_never_replayed(harness, outcome):
    h = harness
    h.native.outcome = outcome
    h.events.start_instance(PLATFORM, GEN1)
    h.events.receive(PLATFORM, f"send-{outcome}")
    await h.events.drain(PLATFORM)
    await h.wait_idle()

    expected = "rejected" if outcome == "rejected" else "unknown"
    rows = await h.rows()
    assert len(rows) == 1 and rows[0]["state"] == expected
    assert len(h.native.wire_calls) == 1

    # Worker retries, maintenance, and duplicate live/recovered notices must not replay.
    h.native.outcome = "sent"
    h.plugin._wake.set()
    await asyncio.sleep(0.05)
    h.events.receive(PLATFORM, f"send-{outcome}")
    h.events.start_instance(PLATFORM, GEN1)
    await h.events.drain(PLATFORM)
    await h.outbox.maintain()
    await h.wait_idle()

    assert (await h.rows())[0]["state"] == expected
    assert len(h.native.wire_calls) == 1


async def test_in_flight_crash_recovers_via_status_only_without_replay(harness):
    h = harness
    h.events.start_instance(PLATFORM, GEN1)
    message = RULES.Message("text", "欢迎 $nickname", True)
    notice = OUTBOX.Notice(
        PLATFORM,
        GEN1,
        APPID,
        ENV,
        "crashed-op",
        RULES.JOIN,
        GROUP,
        MEMBER,
        int(time.time()),
    )
    assert await h.outbox.enqueue(notice, message, confirmed=True) == "queued"
    row = await h.outbox.next_job(PLATFORM, GEN1, None)
    assert await h.outbox.transition(row["op"], "queued", "in_flight")

    await h.wait_idle()
    rows = await h.rows()
    assert rows[0]["state"] == "unknown"
    assert h.native.wire_calls == []
    assert h.native.status_calls == [(GEN1, notice.operation_id)]

    h.plugin._wake.set()
    await asyncio.sleep(0.05)
    assert (await h.rows())[0]["state"] == "unknown"
    assert h.native.wire_calls == []


async def test_multiple_recovered_events_keep_deterministic_operation_ids(harness):
    h = harness
    expected = []
    for index in range(8):
        event_id = f"join-{index}"
        expected.append((operation_id(event_id), RULES.JOIN))
        h.events.receive(PLATFORM, event_id, event=RULES.JOIN, member=f"member-{index}")
    for index in range(2):
        event_id = f"leave-{index}"
        expected.append((operation_id(event_id), RULES.LEAVE))
        h.events.receive(
            PLATFORM, event_id, event=RULES.LEAVE, member=f"member-{index}"
        )
    h.events.start_instance(PLATFORM, GEN1)
    await h.events.drain(PLATFORM)
    await h.wait_idle()

    rows = await h.rows()
    assert [(r["op"], r["event"]) for r in rows] == expected
    assert all(r["state"] == "sent" for r in rows)
    assert [c["operation_id"] for c in h.native.wire_calls] == [
        op for op, _ in expected
    ]
    assert len({c["operation_id"] for c in h.native.wire_calls}) == 10


async def test_platform_reload_isolates_old_queued_and_checks_old_in_flight(harness):
    h = harness
    h.events.start_instance(PLATFORM, GEN1)
    message = RULES.Message("text", "欢迎", True)
    now = int(time.time())
    old_queued = OUTBOX.Notice(
        PLATFORM, GEN1, APPID, ENV, "old-queued", RULES.JOIN, GROUP, MEMBER, now - 5
    )
    old_inflight = OUTBOX.Notice(
        PLATFORM, GEN1, APPID, ENV, "old-inflight", RULES.JOIN, GROUP, MEMBER, now
    )
    assert await h.outbox.enqueue(old_queued, message, confirmed=True) == "queued"
    assert await h.outbox.enqueue(old_inflight, message, confirmed=True) == "queued"
    inflight_row = await h.outbox.next_job(PLATFORM, GEN1, None)
    assert inflight_row["op"] == old_queued.operation_id
    assert await h.outbox.transition(old_queued.operation_id, "queued", "in_flight")

    # Platform reloads to GEN2; a live GEN2 event binds the same bot.
    h.events.start_instance(PLATFORM, GEN2)
    h.events.receive(PLATFORM, "gen2-live", received_generation=GEN2)
    for _ in range(200):
        sub = h.plugin._subs.get(PLATFORM)
        if sub and sub.generation == GEN2 and sub.bot == (APPID, ENV):
            break
        await asyncio.sleep(0.01)
    await h.events.drain(PLATFORM)
    for _ in range(200):
        rows = {r["op"]: r for r in await h.rows()}
        if (
            rows[old_queued.operation_id]["state"] == "unknown"
            and rows[operation_id("gen2-live")]["state"] == "sent"
        ):
            break
        await asyncio.sleep(0.01)

    # Old queued work is never sent by GEN2; old in-flight work is only status-checked.
    assert rows[old_inflight.operation_id]["state"] == "queued"
    assert rows[old_queued.operation_id]["state"] == "unknown"
    assert h.native.status_calls == [(GEN2, old_queued.operation_id)]
    assert [c["operation_id"] for c in h.native.wire_calls] == [
        operation_id("gen2-live")
    ]
    assert await h.outbox.next_job(PLATFORM, GEN2, (APPID, ENV)) is None

    # Once the leftover GEN1 queued timestamp leaves the 10-minute window, maintenance skips it.
    await h.outbox.db.execute(
        "UPDATE outbox SET timestamp=? WHERE op=?",
        (now - OUTBOX.MAX_AGE - 1, old_inflight.operation_id),
    )
    await h.outbox.maintain()
    rows = {r["op"]: r for r in await h.rows()}
    assert rows[old_inflight.operation_id]["state"] == "skipped"


async def test_unattributed_legacy_queued_row_is_skipped_by_maintenance(harness):
    h = harness
    message = RULES.Message("text", "欢迎", True)
    legacy = OUTBOX.Notice(
        PLATFORM,
        "",
        APPID,
        ENV,
        "legacy-blank-gen",
        RULES.JOIN,
        GROUP,
        MEMBER,
        int(time.time()),
    )
    assert await h.outbox.enqueue(legacy, message, confirmed=False) == "skipped"
    await h.outbox.db.execute(
        "UPDATE outbox SET state='queued' WHERE op=?", (legacy.operation_id,)
    )

    h.events.start_instance(PLATFORM, GEN1)
    await h.outbox.maintain()
    assert (await h.rows())[0]["state"] == "skipped"
    assert await h.outbox.next_job(PLATFORM, GEN1, (APPID, ENV)) is None
    assert h.native.wire_calls == []


async def test_recovered_event_respects_session_attribution_rules_and_event_id(harness):
    h = harness
    h.plugin.context._config["platform_settings"]["unique_session"] = True
    h.events.start_instance(PLATFORM, GEN1)
    h.events.receive(PLATFORM, "no-observation", received_generation=GEN1)
    await h.events.drain(PLATFORM)
    await h.wait_idle()
    assert await h.rows() == []

    umo = f"{PLATFORM}:GroupMessage:{GROUP}"
    assert await h.outbox.observe_group(PLATFORM, umo, GROUP)
    h.events.receive(PLATFORM, "observed", received_generation=GEN1)
    h.events.receive(PLATFORM, None, received_generation=GEN1)
    h.events.receive(
        PLATFORM, "other-group", group="group-other", received_generation=GEN1
    )
    await h.events.drain(PLATFORM)
    await h.wait_idle()

    rows = await h.rows()
    assert [r["op"] for r in rows] == [operation_id("observed")]
    assert rows[0]["state"] == "sent"
    assert len(h.native.wire_calls) == 1
