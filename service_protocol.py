from typing import Protocol

from astrbot.api.star import service_contract


@service_contract("member-notices")
class MemberNotices(Protocol):
    """接收 QQ 适配器绑定到本插件的群成员通知。"""

    async def accept_binding(self, challenge: str, token: str) -> bool:
        """仅在一次性挑战匹配时接收绑定令牌并返回真。"""
        ...

    async def on_event(self, notice: dict) -> None:
        """将匹配的已认证通知写入本地队列，存储失败时抛出异常。"""
        ...
