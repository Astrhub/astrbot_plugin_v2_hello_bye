"""Avatar template variables and public URL rendering."""

import pytest
from conftest import APPID, GROUP, MEMBER, RULES


def message(template, *, fmt="markdown", strict=True, event=RULES.JOIN):
    item = RULES.Message(fmt, template, strict)
    item.validate(event)
    return item


def render(item, *, member_avatar="", bot_avatar=""):
    return item.body(
        member_openid=MEMBER,
        group_openid=GROUP,
        nickname="新同学",
        group_name="测试群",
        member_avatar=member_avatar,
        bot_avatar=bot_avatar,
    )


def test_member_avatar_uses_public_url_and_custom_size():
    url = f"https://q.qlogo.cn/qqapp/{APPID}/{MEMBER}/140"
    body = render(message("${member_avatar:140}\n欢迎 $nickname"), member_avatar=url)
    assert body["msg_type"] == 2
    assert body["markdown"]["content"].startswith(f"![头像 #140px #140px]({url})")
    assert "新同学" in body["markdown"]["content"]


def test_default_avatar_size_is_100():
    url = f"https://q.qlogo.cn/qqapp/{APPID}/{MEMBER}/100"
    body = render(message("欢迎 $member_avatar"), member_avatar=url)
    assert f"![头像 #100px #100px]({url})" in body["markdown"]["content"]


def test_bot_avatar_uses_official_url():
    url = "https://thirdqq.qlogo.cn/g?b=oidb&k=example&s=0"
    body = render(message("${bot_avatar:640}"), bot_avatar=url)
    assert body["markdown"]["content"] == f"![头像 #640px #640px]({url})"


@pytest.mark.parametrize(
    "template", ["${member_avatar:200}", "${group_avatar:100}", "$member_avatar"]
)
def test_invalid_avatar_templates_are_rejected(template):
    item = RULES.Message(
        "markdown" if "group" not in template else "markdown", template, True
    )
    if template == "$member_avatar":
        item = RULES.Message("text", template, True)
    with pytest.raises(ValueError):
        item.validate(RULES.JOIN)


def test_missing_avatar_respects_strict_images():
    with pytest.raises(ValueError, match="头像地址不可用"):
        render(message("$member_avatar", strict=True))
    body = render(message("欢迎 $nickname $member_avatar", strict=False))
    assert body["markdown"]["content"] == "欢迎 新同学 "
