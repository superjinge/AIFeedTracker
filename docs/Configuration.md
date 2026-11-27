# 配置总入口（Configuration）

这份文档只做一件事：帮你把项目跑起来。

## 1) 先初始化

```bash
uv sync --frozen
cp env.example .env
cp data/feishu_channels.json.example data/feishu_channels.json
cp data/bilibili_creators.json.example data/bilibili_creators.json
```

本仓库开发和 E2E 使用同一个根目录 `.env`，不需要拆成多个 dotenv 文件。

## 2) `.env` 里最重要的字段

### B 站登录

- 必填：`SESSDATA`
- 强烈建议：`bili_jct`、`buvid3`、`DedeUserID`、`ac_time_value`

`ac_time_value` 可在已登录 B 站页面控制台执行 `window.localStorage.ac_time_value` 获取。

### 飞书卡片

- `FEISHU_TEMPLATE_ID`
- `FEISHU_TEMPLATE_VERSION`

卡片模板文件在：`docs/博主更新订阅.card`。

### AI 总结

- `AI_API_KEY`（必填）
- `AI_SERVICE`（可选，默认 `deepseek`）

注意：`AI_API_KEY` 缺失时，`AISummaryService` 会直接报错，不会静默跳过。

## 3) `data/` 里的两个配置文件

### `data/feishu_channels.json`（通用通知通道注册表）

支持飞书与 Telegram 混用或纯 Telegram 独立运行（环境变量优先 `CHANNELS_CONFIG`，回退 `FEISHU_CHANNELS_CONFIG`）：

- 飞书通道：`app:<name>`（推荐）与 `webhook:<name>`
- Telegram 通道：`telegram:<name>`，以及 `telegram:<name>#<thread_id>`（按单个超级群的 Forum Topic ID 分区推送）
- `defaults.content`、`defaults.alert` 以及创作者的 `channels`（兼容 `feishu_channel` / `channel`）均支持单字符串或字符串数组（实现同时并推到多个目标，例如 `["telegram:default", "app:default"]`）

`apps.<name>` 最关键字段：`app_id`、`app_secret`、`receive_id_type`、`receive_id`。
`telegram.<name>` 最关键字段：`bot_token`、`chat_id`，可选 `message_thread_id`、`proxy`、`api_base`、`disable_notification`、`secret_header_name`、`secret_header_value`。

#### 纯 Telegram 极简配置（可不建 `feishu_channels.json`）

如果只想用 Telegram 推送（可选配合后端无头写入飞书知识库），无需配置 `FEISHU_TEMPLATE_ID` 或创建 `data/feishu_channels.json`，直接在 `.env` 填写：

- `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`（必填）
- `TELEGRAM_THREAD_ID`（可选：默认内容话题 ID）
- `TELEGRAM_ALERT_CHAT_ID`、`TELEGRAM_ALERT_THREAD_ID`（可选：系统告警独立群/话题）
- `TELEGRAM_PROXY`（可选：HTTP/HTTPS 代理，仅用于访问 Telegram API，不影响 B 站图片下载）
- `TELEGRAM_API_BASE_URL`、`TELEGRAM_API_SECRET_HEADER`、`TELEGRAM_API_SECRET_VALUE`（可选：反代地址与鉴权头）

> 推荐组合（方案 B1）：`defaults.content = "telegram:default"` + 开启 `FEISHU_DOCS_ENABLED=true`。日常在原生 Telegram 收图文卡片、折叠时间线与 `[📖 飞书知识库]` 按钮，电脑端无需常驻飞书客户端，精读长文时点击按钮在浏览器打开飞书文档即可。

### `data/bilibili_creators.json`

每个 UP 至少要有：

- `uid`
- `name`

可选字段：`crons`、`check_interval`、`feishu_channel` / `channel` / `channels`（支持字符串或数组，如 `["telegram:default#12"]`）。

## 4) 可选能力 A：ASR 回退（高级）

默认流程先用 B 站字幕。

如果你想在“无字幕视频”场景继续生成总结，再开启 ASR 回退：

- `LOCAL_ASR_ENABLED=true`
- `LOCAL_ASR_PROVIDER=sensevoice_api`
- `ASR_API_URL=http://127.0.0.1:8900/v1/transcribe`
- `ASR_API_TIMEOUT_SECONDS=300`

主服务通过 HTTP 调用外部 ASR，不在主进程内跑 Whisper。

- 主服务 Docker：`deploy/docker-compose.yml`
- ASR 服务 Docker：`asr_service/deploy/docker-compose.yml`
- ASR 详细部署：`asr_service/README.md`

## 5) 可选能力 B：飞书知识库写入

开启所需字段：

- `FEISHU_DOCS_ENABLED=true`
- `FEISHU_DOCS_APP_ID`
- `FEISHU_DOCS_APP_SECRET`
- `FEISHU_DOCS_WIKI_SPACE_ID`

飞书应用建议至少开通这些权限（用于“消息推送 + 知识库写入”）：

- `im:message`（应用向群发送消息）
- `im:chat:readonly`（按群名称查找 chat_id）
- `wiki:wiki`（创建/查询知识库节点）
- `docx:document`（写入文档内容）
- `docx:document.block:convert`（把 Markdown 转为有样式的文档块）

可选：

- `im:url_preview.update`（增强链接预览稳定性）
- `wiki:wiki:readonly`、`docx:document:readonly`（只读排查）

目录结构是：`根 -> 博主 -> YYYY-MM -> 视频文档`。

关键行为：

- 写入失败不阻断消息推送
- 写入成功后，消息会附带知识库链接（优先用租户域名 wiki 链接）
- 开通 `docx:document.block:convert` 后，Markdown 会转成带样式的文档块

## 6) 可选能力 C：创作者管理 Web 服务

用途：提供一个受密码保护的本地管理界面，用于维护 `data/bilibili_creators.json`。

它和主监控服务的关系：该页面修改创作者配置文件后，主服务会基于现有的热重载机制感知 `data/bilibili_creators.json` 变化并应用，无需重启主进程。

环境变量：

- `CREATOR_ADMIN_PASSWORD`
- `CREATOR_ADMIN_SECRET_KEY`
- `CREATOR_ADMIN_HOST`
- `CREATOR_ADMIN_PORT`
- `CREATOR_ADMIN_CREATORS_FILE`

启动示例：

- `uv run python main.py --mode creator-admin`

安全与部署建议：

- 默认建议仅本地监听（例如 `127.0.0.1`），不要直接暴露到公网
- 对外访问请放在反向代理后（如 Nginx/Caddy），并配置 TLS 与访问控制

并发写入说明：

- `data/bilibili_creators.json` 采用单写者模型，任一时刻只应有一个写入端（该管理服务或人工编辑）

## 7) 常用运行命令

- 持续运行：`uv run python main.py --mode service`
- 单次检查：`uv run python main.py --mode monitor --once`
- 重置状态并单次检查：`uv run python main.py --mode monitor --reset --once`
- 全量测试：`uv run python -m unittest discover -s tests -p "test_*.py" -q`

## 8) 升级时要做的事

每次升级后，请对照示例文件刷新本地配置：

- `env.example`
- `data/feishu_channels.json.example`
- `data/bilibili_creators.json.example`

## 9) 二次开发建议阅读

- 架构模式：`docs/architectural_patterns.md`
- 文档索引：`docs/README.md`
