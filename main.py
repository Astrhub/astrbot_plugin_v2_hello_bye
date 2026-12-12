import asyncio
import secrets
from contextlib import suppress
from dataclasses import dataclass
from sqlite3 import Error as SQLiteError

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import (
    Context,
    ServiceRequirement,
    Star,
    StarTools,
    requires_services,
)

from .delivery import Delivery
from .outbox import Notice, Outbox
from .rules import JOIN, LEAVE, group_session, identifier, load_rules
from .service_protocol import MemberNotices

NAME = "astrbot_plugin_v2_hello_bye"
PROVIDER = "astrhub/astrbot_plugin_qq_official_v2adapter"
INTERVAL = 5


class V2GroupChat(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        if event.get_platform_name() not in ("qq_official_v2", "qq_official_v2_webhook"):
            return False
        # QQ channels also produce host GroupMessage events.
        raw = event.message_obj.raw_message
        return isinstance(raw, dict) and raw.get("t") in ("GROUP_MESSAGE_CREATE", "GROUP_AT_MESSAGE_CREATE")


@dataclass
class Subscription:
    generation: str
    subscription_id: str
    gaps: int
    bot: tuple[str, str] | None = None


@requires_services([
    ServiceRequirement("native", PROVIDER, "qq-native"),
    ServiceRequirement("events", PROVIDER, "qq-events"),
])
class HelloBye(Star):
    def __init__(self, context: Context, config: AstrBotConfig) -> None:
        super().__init__(context)
        self.rules = load_rules(config)
        self.enabled = config["enabled"]
        self._closed = False
        self._challenge: str | None = None
        self._token: str | None = None
        self._subs: dict[str, Subscription] = {}
        self._tasks: list[asyncio.Task] = []
        self._wake = asyncio.Event()
        self._lifecycle = asyncio.Lock()
        self._admission = asyncio.Lock()
        self._outbox: Outbox | None = None
        self._observation_failed = False

    async def initialize(self) -> None:
        if not self.enabled:
            logger.info("QQ 群迎新送别未启用（enabled=false），跳过服务绑定")
            return
        self.context.service.provide((MemberNotices, self))
        self.context.service.attach(self)

    async def on_services_ready(self) -> None:
        async with self._lifecycle:
            if self._closed or self._tasks:
                return
            directory = await asyncio.to_thread(StarTools.get_data_dir, NAME)
            self._outbox = await Outbox.open(directory / "outbox.sqlite3")
            delivery = Delivery(self.native, self._outbox)
            self._tasks = [
                asyncio.create_task(self._watch(), name="hello-bye-subscriptions"),
                asyncio.create_task(self._send(delivery), name="hello-bye-outbox"),
            ]
            logger.info("QQ 群迎新送别已就绪，已配置平台数：%d", len(self.rules.platforms))

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    @filter.custom_filter(V2GroupChat)
    async def observe_group(self, event: AstrMessageEvent) -> None:
        umo, platform, group = event.unified_msg_origin, event.session.platform_id, event.get_group_id()
        session = group_session(umo)
        if session is None or session.platform_id != platform or not identifier(group) or group == "*":
            return
        async with self._admission:
            if self._outbox is None or self._closed:
                return
            try:
                if not await self._outbox.observe_group(platform, umo, group):
                    logger.warning("群会话归属表已满，未记录新的会话")
            except SQLiteError as exc:
                self._observation_failed = True
                logger.error("群会话归属写入失败（%s），暂停独立会话匹配，请检查数据库并重载插件", type(exc).__name__)

    async def accept_binding(self, challenge: str, token: str) -> bool:
        if not self._challenge or challenge != self._challenge or not identifier(token):
            return False
        self._challenge, self._token = None, token
        return True

    async def _bind(self) -> None:
        self._challenge = secrets.token_urlsafe(32)
        try:
            if await self.events.bind(f"astrhub/{NAME}", "member-notices", self._challenge) and self._token:
                return
            raise RuntimeError("QQ 事件服务未确认绑定")
        except BaseException:
            self._token = None
            raise
        finally:
            self._challenge = None

    async def _watch(self) -> None:
        while True:
            try:
                if not self._token:
                    await self._bind()
                await self._outbox.maintain()
                wanted = self.rules.platforms | await self._outbox.platforms()
                live = {r["platform_id"]: r for r in await self.native.list_instances()}
                for p, sub in list(self._subs.items()):
                    if live.get(p, {}).get("generation") != sub.generation:
                        del self._subs[p]
                for p in live.keys() & (wanted | self._subs.keys()):
                    try:
                        await self._subscribe(live[p], p in wanted)
                    except Exception as exc:
                        logger.warning("平台 %s 群通知订阅更新失败（%s），稍后重试", p, type(exc).__name__)
                self._wake.set()
            except Exception as exc:
                logger.error("群通知无法同步平台或队列（%s），稍后重试", type(exc).__name__)
            await asyncio.sleep(INTERVAL)

    async def _subscribe(self, ref: dict, wanted: bool) -> None:
        p = ref["platform_id"]
        owned = {**ref, "owner_token": self._token}
        sub = self._subs.get(p)
        gaps = (await self.events.diagnostics(owned))["gaps"]
        if sub and wanted and sub.gaps == gaps:
            return
        if sub:
            await self.events.unsubscribe(owned, sub.subscription_id)
            del self._subs[p]
            if wanted:
                logger.warning("平台 %s 的 QQ 事件队列出现缺口，正在重新订阅；缺失通知不会回放", p)
            else:
                logger.info("平台 %s 已取消群成员事件订阅", p)
        if wanted:
            sid = await self.events.subscribe(owned, [JOIN, LEAVE], include_recovered=True)
            self._subs[p] = Subscription(ref["generation"], sid, gaps, sub.bot if sub else None)
            logger.info("平台 %s 已订阅群成员事件", p)

    async def on_event(self, notice: dict) -> None:
        ref = notice.get("ref") if isinstance(notice, dict) else None
        if not self._token or not isinstance(ref, dict) or self._token != ref.get("owner_token"):
            return
        platform = ref.get("platform_id")
        sub = self._subs.get(platform)
        if not sub or sub.generation != ref.get("generation") or sub.subscription_id != notice.get("subscription_id"):
            return
        payload, ctx = notice["payload"], notice["context"]
        event, event_id, data = payload.get("t"), payload.get("id"), payload.get("d")
        generation, appid, env = ctx.get("generation"), ctx.get("appid"), ctx.get("environment")
        if (
            notice.get("schema_valid") is not True
            or event not in (JOIN, LEAVE)
            or not isinstance(data, dict)
            or ctx.get("platform_id") != platform
            or not all(map(identifier, (generation, appid, env, event_id)))
            or notice.get("key") != [appid, env, event_id]
        ):
            return
        group, member, timestamp = data.get("group_openid"), data.get("member_openid"), data.get("timestamp")
        if not identifier(group) or not identifier(member) or type(timestamp) is not int or not 0 <= timestamp < 2**63:
            return
        recovered = ctx.get("recovered")
        if recovered is False and generation == sub.generation:
            confirmed = True
        elif recovered is True:
            # Legacy inbox rows lack both transport and received_generation, so CoreConsumer's
            # fallback to the live generation only proves ownership when a transport was recorded.
            confirmed = generation == sub.generation and ctx.get("transport") in ("websocket", "webhook")
        else:
            return
        if confirmed:
            sub.bot = (appid, env)
            self._wake.set()
        async with self._admission:
            if self._outbox is None or self._subs.get(platform) is not sub:
                return
            observed = None
            if self.context.get_config()["platform_settings"]["unique_session"]:
                if self._observation_failed:
                    return
                observed = await self._outbox.observed_groups(platform, self.rules.selections(platform))
            message = self.rules.message_for(platform, group, event, observed)
            if message is None:
                return
            n = Notice(platform, generation, appid, env, event_id, event, group, member, timestamp)
            try:
                state = await self._outbox.enqueue(n, message, confirmed=confirmed)
            except Exception as exc:
                logger.error("群通知 %s 未能入库（%s）", n.operation_id, type(exc).__name__)
                raise
        if state == "skipped":
            reason = "超出发送时间窗口" if confirmed else "无法确认当前代次归属"
            logger.info("群通知 %s %s，已跳过", n.operation_id, reason)
        self._wake.set()

    async def _send(self, delivery: Delivery) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            for p, sub in list(self._subs.items()):
                job = None
                try:
                    job = await self._outbox.next_job(p, sub.generation, sub.bot)
                    if job and self._subs.get(p) is sub:
                        ref = {"platform_id": p, "generation": sub.generation, "owner_token": self._token}
                        await delivery.process(ref, job)
                        self._wake.set()
                except Exception as exc:
                    op = job["op"] if job is not None else "-"
                    logger.error("平台 %s 群通知 %s 队列处理失败（%s），保留记录", p, op, type(exc).__name__)

    async def on_services_lost(self) -> None:
        async with self._lifecycle:
            active = bool(self._tasks or self._subs or self._outbox is not None)
            token, self._token, self._challenge = self._token, None, None
            for task in self._tasks:
                task.cancel()
            for task in self._tasks:
                with suppress(asyncio.CancelledError):
                    await task
            self._tasks.clear()
            events = getattr(self, "events", None)
            for p, sub in self._subs.items():
                if events and token:
                    ref = {"platform_id": p, "generation": sub.generation, "owner_token": token}
                    try:
                        await events.unsubscribe(ref, sub.subscription_id)
                    except Exception as exc:
                        logger.warning("平台 %s 群通知订阅未能主动关闭（%s）", p, type(exc).__name__)
            self._subs.clear()
            async with self._admission:
                if self._outbox is not None:
                    await self._outbox.close()
                    self._outbox = None
            if active:
                logger.info("QQ 群迎新送别已停止事件监听")

    async def terminate(self) -> None:
        self._closed = True
        await self.on_services_lost()
