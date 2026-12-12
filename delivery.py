import asyncio
import json
import time
from collections import OrderedDict
from sqlite3 import Row
from string import Template
from typing import Any

from astrbot.api import logger
from astrbot.api.star import ServiceUnavailableError

from .outbox import MAX_AGE, Outbox
from .rules import _AVATAR, JOIN, Message


def _ref_lost(exc: Exception) -> bool:
    return isinstance(exc, ServiceUnavailableError) or getattr(exc, "code", None) in {
        "stale_generation", "stale_owner", "service_stopped"
    }


class Delivery:
    def __init__(self, native: Any, outbox: Outbox) -> None:
        self.native = native
        self.outbox = outbox
        self.groups: OrderedDict[tuple, tuple[float, str]] = OrderedDict()
        self.bot_avatar = ""
    async def _name(self, ref: dict, job: Row, *, group: bool) -> str:
        group_id = job["group_id"]
        key = ref["platform_id"], ref["generation"], group_id
        if group and key in self.groups:
            expires, name = self.groups[key]
            if expires > time.monotonic():
                self.groups.move_to_end(key)
                return name
        joining = job["event"] == JOIN
        fallback = "本群" if group else ("新成员" if joining else "一位成员")
        try:
            async with asyncio.timeout(5):
                if group:
                    info = await self.native.get_group_info(ref, group_id)
                    name = info.get("group_name")
                else:
                    mode = "prefer_cache" if joining else "cache_only"
                    info = await self.native.profiles_get_member(ref, group_id, job["member"], mode=mode)
                    name = info.get("fields", {}).get("nickname", {}).get("value")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("资料缺少名称")
        except Exception as exc:
            if _ref_lost(exc):
                raise
            logger.warning("群通知 %s 资料不可用（%s），使用“%s”", job["op"], type(exc).__name__, fallback)
            return fallback
        if group and len(name) <= 4096:
            self.groups[key] = (time.monotonic() + 300, name)
            if len(self.groups) > 128:
                self.groups.popitem(last=False)
        return name


    async def _avatar(self, ref: dict, job: Row, name: str, size: int) -> str:
        try:
            async with asyncio.timeout(5):
                if name == "member_avatar":
                    return await self.native.avatar_url(ref, job["member"], size)
                if self.bot_avatar:
                    return self.bot_avatar
                info = await self.native.me(ref)
                url = info.get("avatar") if isinstance(info, dict) else None
                if not isinstance(url, str) or not url:
                    raise ValueError("机器人资料缺少头像")
                self.bot_avatar = url
                return url
        except Exception as exc:
            if _ref_lost(exc):
                raise
            logger.warning("群通知 %s 头像不可用（%s）", job["op"], type(exc).__name__)
            return ""
    async def _status(self, ref: dict, op: str) -> str:
        try:
            async with asyncio.timeout(10):
                receipt = await self.native.send_status(ref, op)
            state = receipt["state"]
            if state in ("sent", "rejected", "not_sent"):
                return state
        except Exception as exc:
            if _ref_lost(exc):
                raise
            logger.warning("群通知 %s 无法确认发送状态（%s）", op, type(exc).__name__)
        return "unknown"

    async def process(self, ref: dict, job: Row) -> None:
        op = job["op"]
        if job["state"] == "in_flight":
            outcome = await self._status(ref, op)
        elif job["timestamp"] < time.time() - MAX_AGE:
            await self.outbox.transition(op, "queued", "skipped")
            logger.info("群通知 %s 超出发送时间窗口，已跳过", op)
            return
        else:
            message = Message(**json.loads(job["snapshot"]))
            names = set(Template(message.template).get_identifiers()) | {match[1] or match[3] for match in _AVATAR.finditer(message.template)}
            nickname = await self._name(ref, job, group=False) if "nickname" in names else ""
            group = await self._name(ref, job, group=True) if "group_name" in names else ""
            sizes = {}
            for match in _AVATAR.finditer(message.template):
                name = match[1] or match[3]
                sizes.setdefault(name, int(match[2] or 100) if match[1] else 100)
            member_avatar = await self._avatar(ref, job, "member_avatar", sizes["member_avatar"]) if "member_avatar" in sizes else ""
            bot_avatar = await self._avatar(ref, job, "bot_avatar", sizes.get("bot_avatar", 100)) if "bot_avatar" in sizes else ""
            try:
                body = message.body(member_openid=job["member"], group_openid=job["group_id"], nickname=nickname, group_name=group, member_avatar=member_avatar, bot_avatar=bot_avatar)
            except ValueError as exc:
                await self.outbox.transition(op, "queued", "skipped")
                logger.warning("群通知 %s 渲染无效（%s），已跳过", op, exc)
                return
            if job["timestamp"] < time.time() - MAX_AGE:
                await self.outbox.transition(op, "queued", "skipped")
                logger.info("群通知 %s 超出发送时间窗口，已跳过", op)
                return
            if not await self.outbox.transition(op, "queued", "in_flight"):
                return
            try:
                async with asyncio.timeout(30):
                    result = await self.native.post_group_message(ref, job["group_id"], **body, operation_id=op)
                outcome = "sent" if isinstance(result.get("id"), str) and result["id"] else "unknown"
            except Exception as exc:
                http = getattr(exc, "http_status", None)
                phase = getattr(exc, "phase", None)
                if isinstance(exc, ServiceUnavailableError) or (
                    _ref_lost(exc) and phase == "not_sent" and getattr(exc, "operation_id", None) is None
                ):
                    await self.outbox.transition(op, "in_flight", "queued")
                    raise
                outcome = phase if phase in ("not_sent", "rejected") else "unknown"
                if http == 408 or isinstance(http, int) and http >= 500 or isinstance(exc, TimeoutError):
                    outcome = "unknown"
        await self.outbox.transition(op, "in_flight", outcome)
        if outcome == "sent":
            logger.info("群通知 %s 已发送（平台 %s，群 %s，事件 %s）", op, ref["platform_id"], job["group_id"], job["event"])
        else:
            logger.warning("群通知 %s 发送状态为 %s，不会补发", op, outcome)
