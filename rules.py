import html
import ipaddress
import re
from dataclasses import dataclass
from string import Template
from urllib.parse import urlsplit

JOIN = "GROUP_MEMBER_ADD"
LEAVE = "GROUP_MEMBER_REMOVE"
VARIABLES = {"at", "nickname", "group_name", "member_openid", "group_openid"}
_IMAGE = re.compile(r"!\[[^\[\]\r\n]*\]\(([^\s()<>\\]+)\)")
_RAW_TAG = re.compile(r"<\s*(?:/?\s*[a-z!@#]|\$)|@everyone\b|\[CQ:at\b", re.I)
_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+.!|~=-])")


def identifier(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 512 and value.isprintable() and value == value.strip()


def _check_image(url: str) -> None:
    if re.fullmatch(r"qqbot-media://image/v1/[A-Za-z0-9._~=-]+", url):
        return
    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in {"https", "http"} or not host or parts.username is not None or "$" in url:
        raise ValueError("图片需要固定的公网 HTTP(S) URL 或 qqbot-media://image/v1/ 引用")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if (not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]*", host)
                or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))):
            raise ValueError("图片需要公网主机名") from None
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("图片不能使用非公网 IP")
    if parts.port == 0:
        raise ValueError("图片 URL 端口无效")


def _check_size(content: str) -> None:
    if not content.strip() or len(content) > 4096 or len(content.encode()) > 16384:
        raise ValueError("消息必须非空，且不超过 4096 字符和 16 KiB")


@dataclass(frozen=True)
class Message:
    format: str
    template: str
    strict_images: bool

    def validate(self, event: str) -> None:
        if self.format not in ("text", "markdown") or not isinstance(self.template, str):
            raise ValueError("消息格式或模板类型无效")
        if len(self.template) > 32768 or any(not c.isprintable() and c not in "\n\r\t" for c in self.template):
            raise ValueError("模板过长或含控制字符")
        template = Template(self.template)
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
                raise ValueError("图片地址无效，请使用固定公网 URL 或本机器人的素材引用") from None
        if self.format == "markdown" and re.search(r"\]\([^()\n]*\$", self.template):
            raise ValueError("链接地址不能包含模板变量")
        _check_size(template.substitute(dict.fromkeys(VARIABLES, "x")))

    def body(self, *, member_openid: str, group_openid: str, nickname: str, group_name: str) -> dict:
        def literal(value: str) -> str:
            text = " ".join(value.split())
            if len(text) > 4096 or any(ord(c) < 32 for c in text):
                raise ValueError("动态字段过长或含控制字符")
            text = html.escape(text, quote=False).replace("@", "＠")
            return _MD_SPECIAL.sub(r"\\\1", text) if self.format == "markdown" else text

        template = Template(self.template)
        values = dict(at="\0", member_openid=literal(member_openid), group_openid=literal(group_openid),
                      nickname=literal(nickname), group_name=literal(group_name))
        tag = f'<qqbot-at-user id="{html.escape(member_openid, quote=True)}" />'
        # Measure expansions before allocating a message with repeated long names.
        size = len(self.template)
        for match in template.pattern.finditer(self.template):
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


def load_rules(config: dict) -> dict[tuple[str, str, str], Message]:
    enabled = _flag(config, "enabled")
    rows = config.get("rules")
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError("群规则必须是列表，且不超过 256 条")
    rules = {}
    seen = set()
    for i, row in enumerate(rows, 1):
        try:
            if not isinstance(row, dict) or row.get("__template_key", "group") != "group":
                raise ValueError("群规则类型无效")
            platform, group = row.get("platform_id"), row.get("group_openid")
            if not identifier(platform) or not identifier(group) or "*" in (platform, group):
                raise ValueError("请显式填写平台实例 ID 和群 OpenID")
            if (platform, group) in seen:
                raise ValueError("平台和群 OpenID 重复")
            seen.add((platform, group))
            for prefix, event in (("join", JOIN), ("leave", LEAVE)):
                message = Message(row.get(prefix + "_format"), row.get(prefix + "_template"), _flag(row, "strict_images"))
                message.validate(event)
                if _flag(row, prefix + "_enabled") and enabled:
                    rules[platform, group, event] = message
        except ValueError as exc:
            raise ValueError(f"第 {i} 条群规则：{exc}") from None
    return rules
