# Pulse-Coach 零成本（\$0/月）飞书私人教练部署指南

本指南帮助你在**不买云服务器、不注册 Apple 开发者账号、不备案域名**的前提下，用免费云基础设施搭建一套 7×24 小时在线的 **飞书个人 AI 健身与营养动态教练**。

---

## 一、零成本技术栈总览

| 组件 | 免费托管方案 | 作用与选型原因 |
| :--- | :--- | :--- |
| **交互入口（Chat + 卡片）** | **飞书个人自建应用（WebSocket 长连接 + Card 2.0）** | 国内直连秒达，支持交互卡片按钮与拍照传图；长连接无需公网回调域名 |
| **后端容器（FastAPI + LangGraph）** | **Hugging Face Spaces Free Docker（2 vCPU / 16GB RAM）** | 免费常驻 Docker 容器，原生承载飞书长连接线程；内置 `Dockerfile` 开箱即用 |
| **持久化数据库（SSOT + Checkpointer）** | **Neon PostgreSQL Free（1GB / 100 CU-h）** | 闲置 5 分钟自动缩容、有请求 1~2 秒自动唤醒，**不会像 Supabase 免费版那样 7 天休眠死锁** |
| **主动心跳 & 容器保活** | **GitHub Actions Cron（每 4 小时）** | 免费定时调用 `/api/v1/cron/heartbeat`，驱动早间/断联/周日复盘推送，同时防止 HF Space 48 小时休眠 |
| **穿戴数据回传（Apple Health）** | **iPhone 快捷指令 → 飞书 `#telemetry`** | 走飞书国内官方接口直连，**无需翻墙或海外代理**（也可改用直连 HTTP Webhook） |

> 💡 唯一可能产生少量按量费用的仅是你自备的 LLM / VLM API Key（如 DeepSeek 等，日常个人对话每月通常仅几元人民币；测试期也可开启 `MOCK_MODE=true` 零费用体验全链路）。

---

## 二、Step 1：创建免费 Neon PostgreSQL 数据库

1. 访问 [neon.tech](https://neon.tech/) 使用 GitHub 账号免费注册并新建项目（Region 可选 `AWS Singapore` 或 `AWS US East`）。
2. 在控制台点击 **Connect**，复制 **Pooled / Direct connection string**，形如：
   ```text
   postgresql://neondb_owner:xxxxxxxx@ep-xxxx.ap-southeast-1.aws.neon.tech/neondb?sslmode=require
   ```
3. **直接保留原串即可**：`Pulse-Coach` 启动时会自动将 `postgresql://` 规范化为 `postgresql+psycopg://`，并由 `Dockerfile` 在启动前自动执行 `alembic upgrade head` 建好全部 10 张业务表与 4 张 LangGraph Checkpointer 表。

---

## 三、Step 2：创建飞书个人自建机器人（WebSocket 长连接）

1. 打开 [飞书开放平台](https://open.feishu.cn/app)（个人手机注册飞书后可免费创建个人团队使用），点击 **创建企业自建应用**，名称填 `Pulse-Coach`。
2. 在 **凭证与基础信息** 页面记录：
   - `App ID`（填入 `FEISHU_APP_ID`）
   - `App Secret`（填入 `FEISHU_APP_SECRET`）
3. 在 **添加应用能力** 中开启 **机器人**。
4. 在 **权限管理** 中搜索并开通以下最小权限集：
   - `im:message`（获取与发送单聊、群组消息及更新互动卡片）
   - `im:message.p2p_msg:readonly`（接收用户发给机器人的单聊消息）
   - `im:message.reactions:write_only`（为图片消息添加表情回复，如 `EYES` 表示已收到）
   - `im:resource`（下载用户发送的餐食照片用于 VLM 识别）
   - `bitable:app`（自动创建与同步多维表格「训练本」三张表、视图与记录）
   - `drive:drive`（为本人开通多维表格与云文档协作者权限）
   - `docx:document`、`docx:document:create`（用于自动生成月度复盘云文档与个人「动作手册」云文档）
   - `calendar:calendar`、`calendar:calendar.event:create`、`calendar:calendar.event:update`、`calendar:calendar.event:delete`、`calendar:calendar.event.attendee:create`（或直接开通 `calendar:calendar` 全量权限，用于创建共享「Pulse-Coach 训练」日历、写入训练日程并添加本人参与人）
   - `im:message.pins:write_only`（或在 `im:message` 中包含置顶权限，用于在单聊置顶「本周课表」卡片）
   - `application:application:self_manage`（如后台提示机器人自定义菜单事件需应用权限则一并勾选）
5. 在 **事件与回调** 中配置长连接订阅（均无需公网 Request URL）：
   - **事件配置 → 订阅方式**：选择 **使用长连接接收事件（WebSocket）**
     - 添加事件：**接收消息 v2.0（`im.message.receive_v1`）**
     - 添加事件：**机器人自定义菜单（`application.bot.menu_v6`）**
   - **回调配置 → 订阅方式**：选择 **使用长连接接收回调（WebSocket）**
     - 添加回调：**卡片回传交互（`card.action.trigger`）**（用于建档表单提交、PAR-Q 提交、方案确认/调整/重试、餐食入账确认与准备度按钮）
   > ⚠️ 注意：飞书保存长连接配置时要求你的后端容器已启动并连上长连接。建议先完成 Step 3 启动容器，再回来点“保存长连接”并发布应用版本。
6. 在 **应用能力 → 机器人 → 自定义菜单** 中开启底部菜单，按需配置以下菜单项（响应类型选「推送事件」，`event_key` 必须严格一致）：

   | 菜单展示名称（建议） | `event_key` | 功能说明 |
   | :--- | :--- | :--- |
   | 开始建档 | `menu_start` | 开启或继续建档表单 / PAR-Q 安全筛查 |
   | 今日课表 | `menu_today_plan` | 有生效计划时推送今日训练卡片，无计划时引导建档 |
   | 记一餐 | `menu_log_meal` | 推送拍照/营养表记餐与预算查询指引卡片 |
   | 打开训练本 | `menu_open_workbook` | 直达专属多维表格训练本 |
   | 本周复盘 | `menu_weekly_review` | 有最近一次周复盘缓存时重发复盘卡片，否则提示每周日 20:00 自动推送 |

7. 在 **版本管理与发布** 中创建 `1.0.0` 版本并发布（个人团队无需审核，即时生效）。

> 🔒 **单主人安全白名单（强烈推荐）**：首次给机器人发一条消息后，可在容器日志或飞书开放平台 API 调试台拿到你自己的 `open_id`（形如 `ou_xxxxxxxxxxxxxxxx`），将其填入 `FEISHU_OWNER_OPEN_ID`，即可锁定机器人只响应你本人。

---

## 四、Step 3：部署到 Hugging Face Spaces（Free Docker）

1. 访问 [huggingface.co/spaces](https://huggingface.co/spaces) 点击 **Create new Space**：
   - **SDK**：选择 **Docker** → **Blank**
   - **Hardware**：选择 **CPU basic (2 vCPU · 16 GB · FREE)**
   - **Visibility**：可设为 **Private**（或 Public，但所有密钥务必只写在 Secrets 中，绝不写入代码仓库）
2. 将本仓库代码推送到你的 Space Git 仓库（`Dockerfile` 默认暴露端口 `7860`，已按 HF Spaces 规范配置非 root `UID 1000`）：
   ```bash
   git remote add hf https://huggingface.co/spaces/<你的用户名>/<你的Space名>
   git push hf master:main
   ```
3. 在 Space 页面进入 **Settings → Variables and secrets**，新增以下 **Secrets**：

| Secret 名称 | 必填 | 示例值 / 说明 |
| :--- | :---: | :--- |
| `DATABASE_URL` | ✅ | Neon 控制台复制的 `postgresql://...?sslmode=require` |
| `AUTH_SECRET_KEY` | ✅ | 任意 32 位以上随机字符串（如 `openssl rand -hex 32`） |
| `CRON_SECRET` | ✅ | 任意 32 位以上随机字符串（与 Step 4 GitHub Actions 一致） |
| `LLM_API_KEY` | ✅ | DeepSeek 或其他 OpenAI 兼容模型 API Key（若设 `MOCK_MODE=true` 可留空） |
| `LLM_BASE_URL` | 可选 | 默认 `https://api.deepseek.com/v1` |
| `LLM_MODEL` | 可选 | 默认 `deepseek-flash` |
| `VLM_API_KEY` / `VLM_BASE_URL` / `VLM_MODEL` | 可选 | 拍照记餐专用多模态模型（留空时自动复用主模型配置） |
| `FEISHU_ENABLE_WS` | ✅ | 填 `true` 开启飞书长连接 |
| `FEISHU_APP_ID` | ✅ | 飞书应用 `cli_xxxx` |
| `FEISHU_APP_SECRET` | ✅ | 飞书应用密钥 |
| `FEISHU_OWNER_OPEN_ID` | 推荐 | 你本人的 `ou_xxxx`（开启个人单主人白名单） |

4. 等待 Space 构建完成（Status 变为 `Running`），访问 `https://<用户名>-<Space名>.hf.space/` 看到：
   ```json
   {"status":"ok","message":"Pulse-Coach backend is running!"}
   ```
5. 回到 **Step 2 第 5 步** 的飞书开放平台，点击保存 **长连接接收事件** 并发布应用版本。

---

## 五、Step 4：开启 GitHub Actions 免费定时心跳

仓库已内置 [.github/workflows/heartbeat.yml](../.github/workflows/heartbeat.yml)，每 4 小时自动触发一次主动式教练巡检（同时为 HF Space 保活）：

1. 在你 Fork 后的 GitHub 仓库进入 **Settings → Secrets and variables → Actions**，新增两个 **Repository secrets**：
   - `COACH_BASE_URL`：你的 HF Space 地址，例如 `https://<用户名>-<Space名>.hf.space`
   - `CRON_SECRET`：与 Step 3 完全一致的随机密钥
2. 进入仓库 **Actions → Pulse-Coach Proactive Heartbeat → Run workflow** 手动触发一次，日志返回 `HTTP Status: 200` 即配置成功。

> 🌙 **防打扰保障**：服务端按用户本地时区自动执行 `22:30–07:30` 夜间静默窗口、单日最多 3 条主动推送上限、同类事件 24 小时冷却防轰炸。

---

## 六、Step 5：配置 iPhone 快捷指令自动同步 Apple Health

由于 `*.hf.space` 在国内直连可能不稳定，推荐使用 **路线 A（飞书国内直连通道）**，无需代理、0 故障率：

### 路线 A：iPhone 快捷指令 → 飞书 `#telemetry` 指令（推荐，国内直连）

1. 在 iPhone「快捷指令」App 新建自动化（例如：**每天早上 07:45** 或 **关闭起床闹钟时**，开启「立即运行」）。
2. 添加动作读取 Apple 健康样本：
   - **查找健康样本**：类型 `睡眠分析`（最近 1 天）→ 计算总睡眠小时数
   - **查找健康样本**：类型 `心率变异性 (HRV)`（最新 1 条）
   - **查找健康样本**：类型 `静息心率`（最新 1 条）
   - **查找健康样本**：类型 `体重`（最新 1 条）
3. 拼接文本为标准 `#telemetry` 格式（缺失字段留空或传 `0` 均可，后端会自动宽容清洗为 `null`）：
   ```text
   #telemetry sleep=7.2 hrv=56 rhr=58 weight=74.5
   ```
   也支持 JSON 格式：
   ```text
   #telemetry {"sleep": 7.2, "hrv": 56, "rhr": 58, "weight": 74.5, "doms": {"quads": 2}}
   ```
4. 使用「获取 URL 内容」调用飞书自建应用消息 API（或飞书捷径/快捷指令发送消息给你的 `Pulse-Coach` 机器人），后端收到 `#telemetry` 后会在 3 秒内推送 **早间恢复准备度与今日调课卡片**。

### 路线 B：直连 HTTP Webhook（适合有自建域名或海外网络环境）

1. 调用 `POST /api/v1/telemetry/webhook-token/rotate` 获取个人专属 `wh_...` 令牌（仅明文展示一次，数据库只存 SHA-256 哈希）。
2. 在 iPhone 快捷指令中添加 **获取 URL 内容**：
   - URL：`https://<你的服务域名>/api/v1/telemetry/webhook/biometrics`
   - 方法：`POST`
   - 请求头：`X-Webhook-Token: wh_你的令牌`、`Content-Type: application/json`
   - 请求体 JSON：`{"sleep_hours": 7.2, "hrv": 56, "rhr": 58, "weight_kg": 74.5}`

---

## 七、飞书单聊窗口日常使用速查

打开飞书，直接与 `Pulse-Coach` 机器人私聊：

| 场景 | 直接发送内容 | 机器人响应 |
| :--- | :--- | :--- |
| **早间同步体征** | `#telemetry sleep=6.0 hrv=41 rhr=65` | 立即返回恢复度评分卡片（绿/黄/红）+「照常练 / 接受降载 / 改主动恢复」交互按钮 |
| **拍照精算记餐** | 直接发送餐食照片或营养成分表照片 | 瞬时返回“正在分析”占位卡片 → 异步完成 VLM 识别 + 本地国标查表精算 → Patch 为确认卡片 |
| **查询剩余预算** | `今天还能吃多少` | 返回按本地时区实时核算的今日已摄入与剩余热量/蛋白质预算 |
| **沉淀长期偏好** | `记住我不吃香菜，膝盖不能做跳跃动作` | 写入 `coach_memories` 长期记忆表，后续调课与饮食建议自动遵守 |
| **临时反馈疲劳** | `今天有点累，睡不好` | 自动触发主观状态日级调课建议，避免过度训练 |
| **突发疼痛熔断** | `刚才深蹲突然刺痛发麻` | 0-Token 跨链路安全分诊立即熔断并推送红色就医安全卡片 |

---

## 八、在多维表格「训练本」手动添加仪表盘

完成首次建档并确认方案后，机器人会自动创建多维表格「Pulse-Coach 训练本」并将你加为管理员，同时推送「训练本已就绪」打开卡片。由于飞书免费版 API 暂不支持直接编排仪表盘图表，建议打开训练本后按以下 3 步手动添加一个「仪表盘」视图：

1. 在训练本底部或左侧点击 **新建 → 仪表盘**，命名为 `个人健身仪表盘`。
2. 依次点击 **添加图表**，新增以下 3 张核心卡片：
   - **体重趋势（折线图）**：数据源选 **「身体数据」**，X 轴选 `日期`（按天升序），Y 轴选 `体重(kg)`（聚合方式选平均值）。
   - **周训练量（柱状图）**：数据源选 **「训练日志」**，筛选条件 `完成状态 = 已完成`，X 轴选 `日期`（按周汇总），Y 轴选记录数（统计每周完成动作数）或 `实际重量`（总和）。
   - **热量达成率（柱状图 / 折线图）**：数据源选 **「饮食记录」**，X 轴选 `日期`（按天汇总），Y 轴选 `热量(kcal)`（求和），并可叠加 `蛋白质(g)` 指标观察每日达标趋势。
3. 如不想把训练与饮食数据投影到飞书云端多维表格，可在环境变量中设置 `FEISHU_WORKBOOK_ENABLED=false` 关闭投影，PostgreSQL 中的全部记录与机器人对话功能不受任何影响。

---

## 九、飞书训练日历与置顶课表（含自动降级与恢复）

- **训练日历（`FEISHU_CALENDAR_ENABLED=true`）**：方案生效或调整后，自动在「Pulse-Coach 训练」共享日历中为未来 14 天的每个训练日生成原生日程（默认当地时间 `19:00` 开始、60 分钟、提前 30 分钟提醒），并静默将你添加为参与人。
  - **无权限降级**：若未开通日历权限，系统自动标记日历能力不可用并发送一次说明卡片，不再报错重试，不影响训练本与日常对话；在飞书开发者后台开通日历权限并发布版本后，直接在机器人单聊中发送 **「重新同步日历」** 即可自动清除标记并补齐未来 14 天日程。
- **置顶本周课表（`FEISHU_PIN_ENABLED=true`）**：仅在**新方案确认生效**与**每周一 08:00（本地时间）**自动发送并置顶最新「本周课表」卡片（同时取消置顶旧卡片），日常日级调课不会刷屏。
  - **单聊不支持置顶降级**：若当前租户或单聊暂不支持机器人置顶（如飞书返回 `230006` 或权限不足），系统自动标记置顶不可用并发送一次说明卡片，后续自动降级为「每周一 08:00 仅推送一次本周课表，方案生效时不重复发卡」。
- **飞书云文档月报与动作手册（`FEISHU_DOCS_ENABLED=true`）**：方案生效或周模板动作集合变化时自动生成个人「动作手册」云文档并将链接写入训练本「动作说明链接」列；每月 1 日 `09:00`（本地时间）自动生成上月训练与营养月报云文档并推送带链接卡片。
  - **无权限降级与恢复**：若未开通 `docx:document` / `drive:drive` 权限，系统自动标记 `docs` 能力不可用并发送一次说明卡片，月报自动降级为卡片内文字摘要（不影响对话与多维表格）。在飞书开发者后台开通云文档权限并发布版本后，直接在机器人单聊中发送 **「重新开启文档」** 即可清除不可用标记并补建动作手册（注意：「重新同步日历」不会清除云文档标记）。

---

## 十、可选：语音消息转文字（ASR）

飞书机器人收到的语音是 ogg/opus 格式，而飞书自带的语音识别接口只接受 16k PCM，因此本项目改用 **OpenAI 兼容的 `/audio/transcriptions` 接口**直接上传语音文件。

| 环境变量 | 说明 |
| :--- | :--- |
| `ASR_API_KEY` | 语音转写服务的 API Key；留空则不启用 |
| `ASR_BASE_URL` | 例如 `https://api.openai.com/v1` 或 `https://api.groq.com/openai/v1`，必须在官方域名白名单内 |
| `ASR_MODEL` | 例如 `whisper-1`（OpenAI）或 `whisper-large-v3`（Groq） |

- 未配置时：收到语音会回复一张指引卡片，建议在飞书里**长按语音按钮选择「转文字发送」**，功能不受影响。
- 已配置时：转写结果会先回显「我听到的是：……」，再按普通文字消息处理（同样先经过医疗安全分诊）。
- 单条语音上限为 60 秒或 10MB。
