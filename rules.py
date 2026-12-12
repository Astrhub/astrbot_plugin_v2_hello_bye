import html
import re
from dataclasses import dataclass
from string import Template
from urllib.parse import urlsplit

from astrbot.api import logger
from astrbot.api.platform import MessageSession, MessageType

JOIN = "GROUP_MEMBER_ADD"
LEAVE = "GROUP_MEMBER_REMOVE"
ID_LIMIT = 512
VARIABLES = {"at", "nickname", "group_name", "member_openid", "group_openid", "member_avatar", "bot_avatar"}
AVATAR_SIZES = (0, 100, 140, 640)
_AVATAR = re.compile(r"\$\{(member_avatar|bot_avatar)(?::(0|100|140|640))?\}|\$(member_avatar|bot_avatar)\b")
_IMAGE = re.compile(r"!\[[^\[\]\r\n]*\]\(([^\s()<>\\]+)\)")
_RAW_TAG = re.compile(r"<\s*(?:/?\s*[a-z!@#]|\$)|@everyone\b|\[CQ:at\b", re.I)
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+.!|~=-])")


def identifier(value: object, limit: int = ID_LIMIT) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() and value == value.strip()


def _check_image(url: str) -> None:
    if re.fullmatch(r"qqbot-media://image/v1/[A-Za-z0-9._~=-]+", url):
        return
    parts = urlsplit(url)
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.port == 0
    ):
        raise ValueError("图片 URL 无效")


def _check_size(content: str) -> None:
    if not content.strip() or len(content) > 4096 or len(content.encode()) > 16384:
        raise ValueError("消息必须非空，且不超过 4096 字符和 16 KiB")


@dataclass(frozen=True)
class Message:
    format: str
    template: str
    strict_images: bool

    def validate(self, event: str) -> None:
        if self.format not in ("text", "markdown"):
            raise ValueError("消息格式必须是 text 或 markdown")
        if not isinstance(self.template, str):
            raise ValueError("消息模板必须是字符串")
        if len(self.template) > 32768 or any(not c.isprintable() and c not in "\n\r\t" for c in self.template):
            raise ValueError("模板过长或含控制字符")
        source = _AVATAR.sub(lambda m: "$" + (m[1] or m[3]), self.template)
        template = Template(source)
        names = set(template.get_identifiers())
        if not template.is_valid() or names - VARIABLES:
            raise ValueError("未知或残缺的模板变量；字面美元符请写 $$")
        if "at" in names and (event != JOIN or self.format != "markdown"):
            raise ValueError("$at 只适用于入群 Markdown")
        if _RAW_TAG.search(html.unescape(self.template)):
            raise ValueError("模板不能直接写 QQ 标签、HTML 或全体提及")
        for start in re.finditer(r"!\[", self.template):
            image = _IMAGE.match(self.template, start.start())
            if self.format != "markdown" or image is None:
                raise ValueError("图片须使用 Markdown 内联图片语法")
            try:
                _check_image(image[1])
            except ValueError:
                raise ValueError("图片地址无效，请使用无凭据和变量的 HTTP(S) URL 或素材引用") from None
        if self.format == "markdown":
            for destination in re.finditer(r"\]\(([^()\n]*)", self.template):
                if Template(destination[1]).get_identifiers():
                    raise ValueError("链接地址不能包含模板变量")
        _check_size(template.substitute(dict.fromkeys(VARIABLES, "x")))
        for match in _AVATAR.finditer(self.template):
            if self.format != "markdown":
                raise ValueError("头像变量只适用于 Markdown")
    def body(self, *, member_openid: str, group_openid: str, nickname: str, group_name: str,
             member_avatar: str = "", bot_avatar: str = "") -> dict:
        def literal(value: str) -> str:
            text = " ".join(value.split())
            if len(text) > 4096 or any(ord(c) < 32 for c in text):
                raise ValueError("动态字段过长或含控制字符")
            text = html.escape(text, quote=False).replace("@", "＠")
            return _MD_SPECIAL.sub(r"\\1", text) if self.format == "markdown" else text

        def avatar(url: str, size: int) -> str:
            _check_image(url)
            return f"![头像 #{size}px #{size}px]({url})"

        avatars = {"member_avatar": member_avatar, "bot_avatar": bot_avatar}
        pieces, cursor = [], 0
        for match in _AVATAR.finditer(self.template):
            name, size = (match[1], int(match[2] or 100)) if match[1] else (match[3], 100)
            url = avatars[name]
            if not url:
                if self.strict_images:
                    raise ValueError("头像地址不可用")
                value = ""
            else:
                value = avatar(url, size)
            pieces.append(self.template[cursor:match.start()])
            pieces.append(value)
            cursor = match.end()
        source = "".join(pieces) + self.template[cursor:]
        template = Template(source)
        values = {"at": "\0", "member_openid": literal(member_openid), "group_openid": literal(group_openid),
                  "nickname": literal(nickname), "group_name": literal(group_name)}
        tag = f'<qqbot-at-user id="{html.escape(member_openid, quote=True)}" />'
        size = len(source)
        for match in template.pattern.finditer(source):
            name = match["named"] or match["braced"]
            value = tag if name == "at" else values.get(name, "$")
            size += len(value) - len(match[0])
        if size > 4096:
            raise ValueError("渲染后的消息超过 4096 字符")
        text = template.substitute(values)
        if _RAW_TAG.search(text):
            raise ValueError("渲染产生了额外标签或提及")
        text = text.replace("\0", tag)
        _check_size(text)
        if self.format == "text":
            return {"msg_type": 0, "content": text}
        return {"msg_type": 2, "markdown": {"content": text, "force_verify_image_resource": self.strict_images}}

def _flag(config: dict, key: str) -> bool:
    value = config.get(key)
    if type(value) is not bool:
        raise ValueError(f"{key} 必须是布尔值")
    return value


def group_session(umo: object) -> MessageSession | None:
    if not isinstance(umo, str) or len(umo) > 3 * ID_LIMIT + len(":GroupMessage:_"):
        return None
    try:
        session = MessageSession.from_str(umo)
    except ValueError:
        return None
    platform, sid = session.platform_id, session.session_id
    if session.message_type != MessageType.GROUP_MESSAGE or not identifier(platform) or platform == "*" or "!" in platform:
        return None
    if not identifier(sid, 2 * ID_LIMIT + 1) or sid == "*":
        return None
    # An overlength session is only possible with a separator within reach of both opaque IDs.
    if len(sid) > ID_LIMIT and "_" not in sid[len(sid) - ID_LIMIT - 1:ID_LIMIT + 1]:
        return None
    return session


@dataclass(frozen=True)
class GroupRule:
    group_umo: MessageSession
    join: Message | None
    leave: Message | None


def _listed_session_matches(sid: str, group: str) -> bool:
    if sid == group:
        return True
    member = sid.removesuffix("_" + group)
    return member != sid and member != "*" and identifier(member)


@dataclass(frozen=True)
class GroupList:
    mode: str
    sessions: dict[str, set[str]]

    def allows(self, platform: str, group: str, other_groups: set[str]) -> bool:
        listed = any(
            _listed_session_matches(sid, group) and not any(_listed_session_matches(sid, other) for other in other_groups)
            for sid in self.sessions.get(platform, ())
        )
        return listed if self.mode == "whitelist" else not listed


def _load_group_list(config: dict) -> GroupList | None:
    mode = config.get("group_list_mode", "whitelist")
    if mode not in ("whitelist", "blacklist"):
        raise ValueError("group_list_mode 必须是 whitelist 或 blacklist")
    umos = config.get("group_umos", [])
    if not isinstance(umos, list) or len(umos) > 256:
        raise ValueError("group_umos 必须是列表，且不超过 256 项")
    if not umos:
        return None

    listed: dict[str, set[str]] = {}
    for i, umo in enumerate(umos, 1):
        if not isinstance(umo, str):
            raise ValueError(f"group_umos 第 {i} 项必须是字符串")
        session = group_session(umo)
        if session:
            listed.setdefault(session.platform_id, set()).add(session.session_id)
    return GroupList(mode, listed)


@dataclass(frozen=True)
class Rules:
    by_platform: dict[str, list[GroupRule]]
    group_list: GroupList | None

    @property
    def platforms(self) -> set[str]:
        return {p for p, rows in self.by_platform.items() if any(r.join or r.leave for r in rows)}

    def selections(self, platform: str) -> set[str]:
        return {str(row.group_umo) for row in self.by_platform.get(platform, ())}

    def message_for(self, platform: str, group: str, event: str, observed: dict[str, str] | None) -> Message | None:
        if event not in (JOIN, LEAVE) or group == "*":
            return None
        message = None
        other_groups = set()
        for row in self.by_platform.get(platform, ()):
            session = row.group_umo
            # None selects ordinary sessions; an empty index in isolated mode must match nothing.
            target = session.session_id if observed is None else observed.get(str(session))
            if target != group:
                if self.group_list and identifier(target):
                    other_groups.add(target)
                continue
            candidate = row.join if event == JOIN else row.leave
            if candidate is None:
                continue
            if message is not None:
                logger.warning("平台 %s 群 %s 的 %s 事件匹配多条规则，已跳过", platform, group, event)
                return None
            message = candidate
        if message and self.group_list and not self.group_list.allows(platform, group, other_groups):
            return None
        return message


def _load_rule(row: object, index: int, enabled: bool) -> GroupRule | None:
    if not isinstance(row, dict) or row.get("__template_key", "group") != "group":
        raise ValueError("群规则类型无效")
    session = group_session(row.get("group_umo"))
    if session is None:
        return None
    strict_images = _flag(row, "strict_images")

    messages: dict[str, Message | None] = {}
    errors = []
    for prefix, event, label in (("join", JOIN, "入群"), ("leave", LEAVE, "退群")):
        try:
            message = Message(row.get(prefix + "_format"), row.get(prefix + "_template"), strict_images)
            message.validate(event)
            messages[event] = message if _flag(row, prefix + "_enabled") and enabled else None
        except ValueError as exc:
            errors.append(f"{label}模板：{exc}")

    if errors and not any(messages.values()):
        raise ValueError("；".join(errors))
    for error in errors:
        logger.warning("第 %d 条群规则：已跳过%s", index, error)
    return GroupRule(session, messages.get(JOIN), messages.get(LEAVE))


def load_rules(config: dict) -> Rules:
    enabled = _flag(config, "enabled")
    rows = config.get("rules")
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError("群规则必须是列表，且不超过 256 条")
    rules: dict[str, list[GroupRule]] = {}
    for i, row in enumerate(rows, 1):
        try:
            rule = _load_rule(row, i, enabled)
        except ValueError as exc:
            logger.warning("第 %d 条群规则：%s，已跳过整条规则", i, exc)
            continue
        if rule is not None:
            rules.setdefault(rule.group_umo.platform_id, []).append(rule)
    return Rules(rules, _load_group_list(config))
