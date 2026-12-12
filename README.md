# QQ 群迎新送别 (astrbot_plugin_v2_hello_bye)

基于 [QQ 官方 V2 适配器](https://github.com/Astrhub/astrbot_plugin_qq_official_v2adapter) 的群成员迎新送别插件，在指定 QQ 群自动发送入群欢迎和退群告别消息。

> [!TIP]
> 本插件直接复用已启用的 V2 适配器服务，无需重复配置 AppSecret 或新建机器人连接。

## 环境要求

| 依赖 | 版本要求 | 说明 |
| --- | --- | --- |
| AstrBot | `>= 4.30.4, < 5` | 提供插件间服务能力 |
| [QQ 官方 V2 适配器](https://github.com/Astrhub/astrbot_plugin_qq_official_v2adapter) | `>= 1, < 2` | 提供群成员事件订阅与消息发送能力 |

**平台支持**：QQ 官方 WebSocket（`qq_official_v2`）、QQ 官方 Webhook（`qq_official_v2_webhook`）。

## 功能

- 入群欢迎与退群告别：监听 QQ 群成员加入和退出事件，自动向对应群发送通知。
- 按群独立配置：为不同群单独设置欢迎和告别的开关、消息格式（纯文本 / Markdown）及模板。
- 模板变量与图文：支持提及新成员、成员昵称、群名称、成员/机器人头像和 Markdown 内联图片。
- 群名单过滤：支持可选的全局白名单或黑名单，对已配置规则的群做统一筛选。

## 安装

### 两种方式

**插件市场**：搜索 `QQ 群迎新送别` 并安装。

**链接安装**：在 AstrBot 插件管理中选择“从 Git 仓库安装”，输入：

```text
https://github.com/Astrhub/astrbot_plugin_v2_hello_bye
```

## 配置

### 开启群成员事件

在 V2 适配器的平台配置中，为现有 `Intents` 加上 `GROUP_MEMBER_EVENT`（`1 << 24`）并保存重载。默认值 `1174409216` 加入后为 `1191186432`；自定义掩码请保留原有位。如果使用 Webhook，还需在 QQ 开放平台订阅群成员加入、退出事件。

### 插件设置

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | ---: | --- |
| `enabled` | bool | `false` | 插件总开关；配好规则后开启并重载生效 |
| `group_list_mode` | string | `whitelist` | 全局群名单模式，可选 `whitelist` 或 `blacklist` |
| `group_umos` | list | `[]` | 全局群名单，仅筛选已配置规则的群 |
| `rules` | list | `[]` | 群规则列表，为指定群配置欢迎与告别内容 |

在 `rules` 中添加群规则，选择目标 V2 群会话（`group_umo`），再分别设置入群欢迎与退群告别的开关、格式（`text` 或 `markdown`）和模板；`strict_images` 默认开启，开启后图片转存失败或头像不可用时会放弃发送该条 Markdown。

`group_umos` 不会自动创建规则：留空时不过滤；非空时，`whitelist`（默认）仅允许命中的群（无有效群时全部拦截），`blacklist` 仅排除命中的群。

## 模板

| 变量 | 说明 |
| --- | --- |
| `$at` | 提及当前入群成员（仅入群 Markdown 可用，退群不可用） |
| `$nickname` | 成员昵称（退群仅读缓存）；查不到时入群显示“新成员”，退群显示“一位成员” |
| `$group_name` | 群名称（缓存 5 分钟）；查不到时显示“本群” |
| `$member_openid`、`$group_openid` | 本次事件的成员 OpenID、群 OpenID |
| `$member_avatar`、`${member_avatar:140}` | 成员头像（仅 Markdown）；尺寸支持 `0`、`100`、`140`、`640`，默认 `100` |
| `$bot_avatar`、`${bot_avatar:640}` | 机器人头像（仅 Markdown）；尺寸规则同上 |
| `$$` | 输出字面 `$`；变量后紧跟英文或下划线时可用 `${nickname}` 分隔 |

入群 Markdown 示例：

```markdown
${member_avatar:140}
欢迎 $at 加入 **$group_name**！
![群指南 #640px #320px](https://example.com/welcome.png)
```

退群纯文本示例：`$nickname 离开了$group_name。`

- Markdown 固定图片支持无凭据、无变量的 HTTP(S) 地址，或本机器人有效的 `qqbot-media://image/v1/<token>` 素材引用；模板中不能手写 QQ 标签、HTML 或 `@everyone`。
- 动态字段会自动转义，模板自身的换行会保留；渲染结果为空或超过 4096 字符 / 16 KiB 时跳过发送，不会截断。

## 限制与排障

- 通知使用 QQ 群主动发送接口，实际权限与频控以 QQ 服务端返回为准。
- 开启 AstrBot 独立会话（`platform_settings.unique_session`）后，需先在该会话收到至少一条群消息，插件才能识别所属群。
- 未选群会话、选了私聊或模板有误的条目会记录警告并跳过，不影响加载；同一群的同一事件命中多条启用规则时会跳过发送。
- 事件超过 10 分钟未发送会自动跳过；发送失败、超时或断线期间错过的事件不会自动重发。

## 支持

- [AstrBot 文档](https://docs.astrbot.app/)
- [QQ 官方 V2 适配器](https://github.com/Astrhub/astrbot_plugin_qq_official_v2adapter)
- [Issue 区](https://github.com/Astrhub/astrbot_plugin_v2_hello_bye/issues)

## 社区

> [!NOTE]
> 欢迎加入 QQ 群 **1073129740** 一起讨论

## 许可

本项目使用 [AGPL-3.0](LICENSE)。
