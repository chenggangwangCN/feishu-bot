# 飞书 × DSH 多机器人工作台

把飞书当作遥控器，让你自己的电脑（或服务器）上的 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) 变成一组可以随时派活的「工作机器人」。

- **手机上发一条消息**，机器上的 agent 就开始干活；
- **多个角色机器人**（写作、监控、研究…），各自独立的工作区、会话、状态；
- **w bot 做管理台**：列出所有机器人、看状态、切换、告警；
- 支持**图片、文件、语音**输入，结果以**卡片**回传。

> 它不是"云端 AI 助手"，而是"你的机器的一个远程终端"——数据不出本机，工具跑在本地，模型 API 只是推理。

---

## 目录

- [它能做什么](#它能做什么)
- [架构](#架构)
- [快速开始](#快速开始)
- [飞书应用配置](#飞书应用配置)
- [配置项](#配置项)
- [使用](#使用)
- [主动推送](#主动推送)
- [常见问题（都是踩过的坑）](#常见问题都是踩过的坑)
- [安全](#安全)
- [限制与路线图](#限制与路线图)
- [License](#license)

---

## 它能做什么

| 能力 | 说明 |
|---|---|
| 多机器人 | 每个 bot 独立的 DSH home / 会话 / workspace，上下文互不污染 |
| 工作台 | `/bots` 列出全部机器人、状态、最近工作内容 |
| 切换 | 回复编号进入某个 bot，`/back` 回到工作台 |
| 任务执行 | 调用 `dsh --profile headless`，事件流驱动卡片进度 |
| 图片/文件 | 自动下载到工作区，agent 可直接读取 |
| 语音 | 本地 faster-whisper 转写（默认中文，可换模型） |
| 主动推送 | `push.py` 可被 cron / 脚本调用，随时给飞书发消息 |
| 告警 | 任务失败时 w bot 主动发消息（可扩展到卡死检测） |

## 架构

```
飞书用户
   │  消息（长连接，无需公网）
   ▼
w bot（控制台）
   ├─ 命令解析 / 列表 / 切换
   ├─ 每个 bot 独立 home 与锁
   └─ 调 dsh --profile headless --json
          │
          ├── bot1 → ~/.feishu-dsh-bot/users/<uid>/bots/bot1/
          ├── bot2 → .../bot2/
          └── bot3 → .../bot3/
```

关键设计：

- **控制面与执行面分离**：w bot 只做路由，不执行任务，上下文永远是干净的；
- **一个飞书应用，多个逻辑机器人**：不用为每个 bot 建一个应用；
- **事件流驱动**：解析 `session` / `text` / `tool_call` / `final`，实时更新卡片。

## 快速开始

### 前置条件

- macOS 或 Linux（Windows 未验证）
- 已安装 [DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) CLI，`dsh --version` 可用
- Python 3.10+
- 一个 DeepSeek API Key（headless 模式需要，不接受网页登录态）
- 飞书企业/团队（可免费注册）

### 安装

```sh
git clone <your-repo-url> feishu-bot
cd feishu-bot
python3 -m venv .venv
. .venv/bin/activate
pip install lark-oapi faster-whisper
```

### 配置

```sh
cp .env.example .env
```

编辑 `.env`：

```ini
FEISHU_APP_ID=cli_xxxxxxxx
FEISHU_APP_SECRET=xxxxxxxx
DEEPSEEK_API_KEY=sk-xxxxxxxx
FSBOT_WHITELIST=ou_xxxxxxxx      # 建议立刻设上
```

### 验证凭据

```sh
python3 feishu-dsh-bot.py --check
# 凭据有效，已获取 tenant_access_token（长度 42）
```

### 启动

```sh
python3 feishu-dsh-bot.py
# w bot 工作台已启动（mock=False）
```

首次给机器人发消息时，会自动创建「机器人1」。

> 在 macOS 上如果从别的 agent/沙箱里启动，`dsh` 子进程可能无法创建自己的命令沙箱；请在普通终端里启动。

## 飞书应用配置

1. [开放平台](https://open.feishu.cn/app) → 创建**企业自建应用**
2. **凭证与基础信息** → 拿到 `App ID` / `App Secret`
3. **添加应用能力 → 机器人**
4. **权限管理** 开通：
   - `im:message`（接收消息）
   - `im:message:send_as_bot`（发送消息）
   - `im:resource`（下载图片/文件）
   - `im:message.p2p_msg:readonly`（读取单聊消息，**容易漏**）
5. **事件与回调 → 事件订阅**：添加 `im.message.receive_v1`，订阅方式选 **长连接**
6. **版本管理与发布**：创建版本 → 发布 → 可用范围包含自己

## 配置项

| 变量 | 默认 | 说明 |
|---|---|---|
| `FEISHU_APP_ID` | — | 必填 |
| `FEISHU_APP_SECRET` | — | 必填 |
| `DEEPSEEK_API_KEY` | — | headless 调模型用 |
| `FSBOT_HOME` | `~/.feishu-dsh-bot` | 状态、用户目录、模型 |
| `FSBOT_WHITELIST` | 空 | 逗号分隔的 open_id；空=同租户所有人 |
| `DSH_BIN` | 自动探测 `~/.local/dsh/bin/dsh` | dsh 可执行文件 |
| `FSBOT_TIMEOUT` | `600` | 单次任务超时（秒） |
| `FSBOT_WHISPER_MODEL` | `small` | tiny/base/small/medium |
| `FSBOT_PUSH_CHAT` | — | `push.py` 默认发送目标 |
| `FSBOT_MOCK` | 关闭 | `1` 时不调 DSH，只回声（用于验证飞书链路） |
| `FSBOT_DEBUG` | 关闭 | `1` 时打印 WebSocket 帧日志 |

## 使用

| 命令 | 作用 |
|---|---|
| `/bots` | 列出机器人（名称、状态、最近任务） |
| `1` 或 `进入 1` | 进入 1 号机器人 |
| `/back` | 回到工作台 |
| `/new 名称` | 新建机器人（最多 8 个） |
| `/del 1` | 删除 1 号机器人 |
| `/reset` | 当前机器人开新会话 |
| `/help` | 帮助 |

进入某个机器人后，**直接发消息就是给它派活**。可以发图片、文件、语音。

## 主动推送

`push.py` 不依赖机器人进程，任何脚本都能调用：

```sh
.venv/bin/python push.py "备份完成"
echo "构建失败" | .venv/bin/python push.py -
.venv/bin/python push.py --to oc_xxx "发到另一个群"
```

配合 cron 做定时汇报、监控告警、长任务完成通知。

## 常见问题（都是踩过的坑）

**收不到消息 / 长连接连上但没事件**
- 权限、事件订阅、版本发布三处都要对；
- `im:message.p2p_msg:readonly` 容易漏，单聊靠它；
- 发布版本后重启机器人才会拿到新订阅；
- 别同时开多个实例：旧进程占着连接会让事件被"吃掉"。`pgrep -f feishu-dsh-bot` 确认只有一个。

**图片报 `234001 Invalid request param`**
- 不能用 `/im/v1/images`，要用消息资源接口：
  `GET /im/v1/messages/{message_id}/resources/{file_key}?type=image`

**图片读不出来**
- 飞书图片实际是 JPEG，按 `image_key` 猜成 `.png` 会被读图工具拒绝；
- 本项目按**文件头魔数**修正扩展名。

**语音转写卡住**
- 模型默认会联网校验，代理不稳时会挂很久；
- 项目用 `local_files_only=True` 只读本地；首次需先下载模型。

**HTTPS 全部报 `CERTIFICATE_VERIFY_FAILED`**
- macOS 上 Python 可能没有 CA 包；项目会自动回退到 `certifi` 或 `/etc/ssl/cert.pem`。

**命令工具不可用（"沙箱无法启动"）**
- 机器人若从另一个沙箱里启动，子进程 `dsh` 无法再创建 Seatbelt 沙箱；
- 在普通终端启动即可。

**Markdown 显示成原文**
- 飞书卡片只支持 lark_md 子集；项目做了降级转换（标题→粗体、表格→行、列表→圆点），超长内容拆多张卡片。

## 安全

这个 bot 拥有执行代码的能力，**等同于一台上可远程操作的机器**。请务必：

- 设置 `FSBOT_WHITELIST`，只允许自己；
- 只在可信网络使用；不要暴露到公网（如需远程，用 Tailscale/内网穿透 + 认证）；
- App Secret、API Key 只放在 `.env`（已在 `.gitignore`），泄露后立即重置；
- 单次任务默认 `workspace-write` + `approval-policy never`，不要随意改成 full-access。

## 限制与路线图

**已知限制**

- 飞书卡片不支持完整 Markdown（表格、标题层级、代码高亮）；
- 单聊主动消息受飞书频率与可见范围限制；
- 一次任务一个 `dsh` 进程，冷启动约 10–30 秒（首次会初始化 profile）；
- 语音仅中文，默认 CPU 推理。

**路线图**

- [ ] 告警：失败/超时/卡死检测 + 恢复通知
- [ ] 定时任务挂到指定 bot（cron 调度器）
- [ ] 文件回传（生成的 Excel/PDF 直接发飞书）
- [ ] 卡片按钮（点选机器人，而不是回复编号）
- [ ] 多用户配额与用量统计

## License

MIT
