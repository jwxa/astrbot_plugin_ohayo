# Ohayo 早安插件

AyaBot 的 `Ohayo` 服务迁移版，为 AstrBot 提供定时早安问候、Lolipic 占位符渲染以及私聊口令触发。
- 支持 Cron 定时向指定好友/群聊推送
- 内置 `default` / `kirisame` / `pcr` 三套消息集合，可在配置中新增或覆盖
- 模板支持 `Pic(https://...)` 固定图片、`Lolipic` / `Loli(tag)` 占位符，自动调用 Lolicon API
- 私聊白名单好友发送包含 `ohayo` 的消息，可临时切换 `default` / `kirisame` / `pcr` 内容

## 配置

- `cron_expression`：定时推送的 Cron（默认每天 7:00），支持 5 或 6 个字段，示例：`0 30 6 * * *` 表示每天 6:30 |
- `targets`：接收早安消息的 unified_msg_origin 列表，支持在末尾附加消息数据集类型（`default`/`kirisame`/`pcr`），未填写或填写其他值时使用 `default`。
  - 示例：`qq:GroupMessage:123456789`、`qq:GroupMessage:123456789:pcr`
- `manual_trigger_whitelist`：允许通过私聊口令触发的好友 ID 列表。
- `message_sets`：自定义或覆盖消息集合，结构示例：`{"set_name": [{"text": "...", "weight": 10}]}`。
- `api_base` / `request_timeout` / `fetch_retry_count` / `send_retry_count`：Lolipic API 地址、HTTP 超时、获取图片与发送消息的重试次数。

## 模板占位符

- `Pic(https://example.com/a.png)`：移除占位符文本并在消息末尾附带该图片。
- `Lolipic`：调用 Lolicon API 获取随机图片。
- `Loli(tag 表达式)`：支持 `and` / `or` / 全角括号，效果与 AstrBot 色图插件一致。

## 依赖

使用 `apscheduler` 处理定时任务，`aiohttp` 访问 Lolicon API，请按 `requirements.txt` 安装依赖。
