# Pulse-Coach

开源、循证（Evidence-Based）、**每人自部署**的个人主动式 AI 健身与营养动态教练（**飞书机器人 + FastAPI + LangGraph + PostgreSQL**）。

以 **Agent 编排层工程可靠性与架构深度** 为核心目标，模拟「队医风控 + 体能教练 + 运动营养师 + 生理监测员」协同团队，用确定性代码驯服概率性模型，避免纯 Prompt 直出导致的伤病违规、热量幻觉与文献伪造；并以 **飞书单聊天窗口 + Card JSON 2.0 交互卡片 + 主动式心跳关怀** 交付接近真人的私人跟练体验。

> - 完整架构设计与 ADR 记录（v2.0）：[docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)
> - 飞书私人教练自部署指南：[docs/FEISHU_DEPLOY.md](./docs/FEISHU_DEPLOY.md)

---

## 核心工程特性

- **跨链路医疗安全熔断（PAR-Q+ 优先于生成）**：建档与日常日级调课全链路执行 0-Token 原文高危词扫描（带否定语境防误报）+ 显式 `parq_confirmed` 确认 + 极端体格检查，阻断 Prompt 注入绕过。
- **确定性代码驯服概率性模型（0 Token 核心）**：BMR/TDEE 三级降级链（Katch-McArdle → 美国海军公式 → Mifflin-St Jeor）、源头基础代谢下限钳位、动作/过敏原硬过滤、饮食宏量汇总、日级 Readiness 恢复度评分与周级 EMA 抗噪 TDEE 校准全部由纯代码确定性执行，严禁 LLM 口算。
- **三锚定与 Draft/Domain DTO 隔离（Triple Grounding）**：
  - 动作锚定 `exercise_id`（[data/exercises.json](./data/exercises.json)）
  - 食材锚定 `food_id`（[data/foods.json](./data/foods.json)，含 `excluded_for` 过敏原硬隔离）
  - 科学背书锚定 `evidence_id`（[data/evidence.json](./data/evidence.json)，真实 DOI，0 Embedding 依赖）
- **并行编排 + 定向单边自愈 + 终态安全兜底**：基于 LangGraph `Send()` 动态派发双专家 + `defer=True` 主教练单次 Fan-in 仲裁；报错后仅重跑违规分支，重试 3 次耗尽自动切换纯代码 `SafeFallbackNode`。
- **多模态记餐与反焦虑饮食纠偏（Phase 2）**：支持餐食拍照 / 营养成分表 VLM 识别 + 本地查表精算（自动处理 kJ→kcal、中式烹饪吸油拆封顶、防客户端篡改服务端二次重算）与粗略快记双轨汇流；按用户 IANA 本地时区切分自然日，超标仅温和建议下顿微调，绝不跨日惩罚或制造进食焦虑。
- **主动式飞书单聊教练 & 日/周自适应双闭环（Phase 3）**：
  - **飞书 WebSocket 长连接 + Card JSON 2.0**：无需公网回调域名，遵循 3 秒瞬时 ACK + 占位卡片异步 Patch 铁律，支持单主人 `open_id` 白名单锁定。
  - **日级微循环**：支持 Apple Health 快捷指令（飞书 `#telemetry` 或 SHA-256 哈希鉴权 Webhook）宽容清洗入库，按 7 天个人基线计算绿/黄/红恢复度并支持组数降载、休息日互换与主动恢复归档。
  - **周级宏循环与主动关怀**：三重防稀疏门槛（≥14 天 + ≥3 次体重 + ≥70% 精算记录）+ 14~21 天 EMA 体重斜率钳位校准（`±150 kcal/周` + BMR 下限）；内置 22:30–07:30 静默窗口、单日 3 条上限与 24h 冷却幂等。
- **生产级持久化**：PostgreSQL 业务 SSOT 表（含 `coach_memories` 长期记忆表、单生效计划部分唯一索引、`plan_version` 乐观锁与 Alembic 迁移）与 `AsyncPostgresSaver` 物理隔离；支持 BYOK（`SecretStr` 内存零落盘 + SSRF 拦截）。本项目定位为**每人自部署的飞书私人教练**，不提供模拟演示模式，运行需配置真实的 LLM API Key。

---

## 系统架构图览

全套纯矢量离线 SVG 图存放在 [docs/diagrams/](./docs/diagrams/README.md)：

| 图表 | 说明 |
| :--- | :--- |
| [01-系统全景架构.svg](./docs/diagrams/01-系统全景架构.svg) | 五层架构拓扑、0-Token 冷热分层旁路与 Checkpointer 回退通道 |
| [02-主规划生成闭环.svg](./docs/diagrams/02-主规划生成闭环.svg) | Phase 1 `PlanGenerationGraph` 节点流转、并行专家与仲裁自愈 |
| [03-前后端与HITL时序.svg](./docs/diagrams/03-前后端与HITL时序.svg) | BYOK 透传、SSE 流式进度与 `interrupt() → Command(resume)` 时序 |
| [04-多模态记餐与预算纠偏.svg](./docs/diagrams/04-多模态记餐与预算纠偏.svg) | Phase 2 拍照 VLM + 查表精算与粗略快记双轨汇流 |
| [05-日周自适应双闭环.svg](./docs/diagrams/05-日周自适应双闭环.svg) | Phase 3 日级 Readiness 绿/黄/红调课与周级防稀疏 TDEE 校准 |

---

## 技术栈

- **后端框架**：Python 3.12+ · FastAPI · Pydantic v2 · Uvicorn
- **Agent 编排**：LangGraph (`Send` / `defer` / `interrupt` / `Command`) · LangChain OpenAI
- **消息渠道**：飞书开放平台 `lark-oapi`（WebSocket 长连接 + Card JSON 2.0）
- **数据与迁移**：PostgreSQL 16（本地 Docker / Neon Free）· SQLAlchemy 2.0 (async) · psycopg3 (`psycopg[binary,pool]`) · Alembic · `langgraph-checkpoint-postgres`
- **部署与调度**：Docker Compose（家用常开设备，服务 + PostgreSQL）· 进程内调度器（无需外部定时任务）
- **工程工具链**：`uv` · `ruff` · `pytest` · `pytest-asyncio`

---

## 快速开始

### 方式 A：自部署飞书私人教练（推荐日常使用）

无需公网域名，按 [docs/FEISHU_DEPLOY.md](./docs/FEISHU_DEPLOY.md) 在家里常开的设备上用 `docker compose --profile app up -d` 运行，飞书通过长连接与服务通信。

### 方式 B：本地开发运行

确保已安装 [uv](https://docs.astral.sh/uv/) 与 Docker：

```bash
# 1) 复制环境变量模板
cp .env.example .env

# 2) 安装 Python 依赖
uv sync

# 3) 启动本地 PostgreSQL 16 容器
docker compose up -d --wait

# 4) 执行 Alembic 数据库迁移（创建全部 14 张业务表与索引）
uv run alembic upgrade head

# 5) 启动后端服务（Swagger 文档：http://127.0.0.1:8000/docs）
uv run uvicorn app.main:app --reload
```

本地运行前请在 `.env` 中填写 `LLM_API_KEY`（DeepSeek 或其他 OpenAI 兼容模型），并按 [docs/FEISHU_DEPLOY.md](./docs/FEISHU_DEPLOY.md) 配置飞书自建应用；日常交互全部发生在飞书单聊、训练本与日历中。HTTP 接口仅作为集成调试入口，一律需要 Bearer 凭证。

### 代码检查与自动化测试

```bash
# 代码规范与格式检查
uv run ruff check app/ tests/ alembic/

# 运行全套单元测试 + 真库 PostgreSQL 集成测试（测试内置确定性假模型 tests/fakes，离线运行、不消耗模型额度）
uv run pytest -v
```

---

## 核心 API 一览（Phase 1 ~ Phase 3）

| 分组 | 方法与路径 | 说明 |
| :--- | :--- | :--- |
| **健康检查** | `GET /` | 服务健康检查 |
| **Phase 1 主规划** | `POST /api/v1/plans/generate` | 发起或续写主规划编排（解耦式 SSE 流式推送，支持 BYOK；需 Bearer 鉴权） |
| **Phase 1 主规划** | `GET /api/v1/agent/threads/{thread_id}/state` | 断线恢复与 Checkpointer 最新快照查询（防 IDOR + TTL） |
| **Phase 1 主规划** | `POST /api/v1/agent/threads/{thread_id}/approve` | HITL 审批恢复（乐观锁校验 → `Command(resume)` → 原子落库） |
| **Phase 1 主规划** | `GET /api/v1/plans/active` | 读取 PostgreSQL SSOT 当前生效训练与饮食计划 |
| **Phase 2 饮食闭环** | `POST /api/v1/diet/analyze-photo` | 上传餐食/营养表图片，VLM 识别 + 本地查表精算预览（不落库） |
| **Phase 2 饮食闭环** | `POST /api/v1/diet/rough-preview` | 粗略快记纯代码预览（不污染周级校准精算基数） |
| **Phase 2 饮食闭环** | `POST /api/v1/diet/confirm` | 幂等确认入账 + 服务端二次重算 + 反焦虑动态预算微调 |
| **Phase 2 饮食闭环** | `GET /api/v1/diet/today` | 按用户本地时区汇总当日饮食流水与剩余热量/蛋白质预算 |
| **Phase 3 自适应** | `POST /api/v1/telemetry/webhook-token/rotate` | 签发或轮换个人专属 iPhone 快捷指令 Webhook 令牌（SHA-256 哈希落库） |
| **Phase 3 自适应** | `POST /api/v1/telemetry/webhook/biometrics` | 免会话穿戴体征直推入口（宽容清洗 + 自动触发日级 Readiness 评估） |
| **Phase 3 自适应** | `POST /api/v1/telemetry/daily-adapt` | 主动触发当日微循环调课（绿/黄/红降载与主动恢复） |
| **Phase 3 自适应** | `POST /api/v1/telemetry/workouts/checkin` | 训练打卡记录（支持 `completed` / `deloaded` / `skipped_recovery`） |
| **Phase 3 自适应** | `POST /api/v1/telemetry/weekly-adapt` | 周级宏循环复盘与防稀疏 EMA 抗噪 TDEE 校准 |
| **Phase 3 对话与心跳** | `GET /api/v1/telemetry/memories` | 查询沉淀的教练长期记忆（饮食禁忌/伤病/器械偏好） |
| **Phase 3 对话与心跳** | `POST /api/v1/chat/message` | 统一单聊天窗口文本路由（与飞书长连接共享同一 `CoachOrchestrator`） |
| **Phase 3 对话与心跳** | `POST /api/v1/cron/heartbeat` | 主动式心跳定时触发端点（`X-Cron-Secret` 鉴权，已挂载飞书时自动推卡片） |

---

## 项目目录结构

```text
pulse-coach/
├── .github/workflows/
│   └── heartbeat.yml              # 可选：外部定时心跳（仅部署在会休眠的平台时需要）
├── docs/
│   ├── ARCHITECTURE.md            # 系统架构与工业级设计基线 (v2.0)
│   ├── FEISHU_DEPLOY.md           # 飞书自部署分步指南
│   ├── FEISHU_NATIVE_DESIGN.md    # 飞书原生方案设计 (v3.0)
│   └── diagrams/                  # 离线矢量 SVG 架构图与生成脚本
├── data/                          # 只读静态知识库（启动加载入内存并强校验）
│   ├── exercises.json             # 精选动作库（器材/伤病/冲击受控标签）
│   ├── foods.json                 # 常见食材营养表（含过敏原 excluded_for）
│   └── evidence.json              # 权威运动科学/营养学循证条目（真实 DOI）
├── alembic/                       # PostgreSQL 迁移脚本（14 张业务表的完整演进）
├── app/
│   ├── main.py                    # FastAPI 入口、Postgres Checkpointer 与飞书长连接生命周期
│   ├── common/                    # 全局异常拦截、HMAC Bearer 鉴权、BYOK SSRF 护栏、图片校验
│   ├── core/                      # 配置、多模型路由、ORM、仓储、主动心跳引擎
│   ├── projections/               # 飞书投影层（训练本 / 日历 / 置顶 / 云文档）与 Outbox Worker
│   ├── channels/                  # 渠道适配层（通用 CoachCard + 飞书 WS/Card 2.0 适配器）
│   ├── schemas/                   # 受控词表、Phase 1~3 请求/响应与 Draft/Domain DTO
│   ├── tools/                     # 0-Token 确定性引擎（安全/代谢/硬过滤/饮食/Readiness/EMA 校准）
│   ├── agent/
│   │   ├── orchestrator.py        # 统一单聊天窗口中枢（#telemetry/拍照/预算/记忆/疲劳路由）
│   │   ├── state.py               # PlanGenerationState 全局状态契约
│   │   ├── nodes/                 # Intake / SafetyTriage / Strategy / Planners / Validator / Hydration
│   │   └── graphs/                # PlanGenerationGraph / VisionDietPipeline / AdaptiveLoops
│   └── routers/                   # plans.py / diet.py / telemetry.py 三大业务路由
├── tests/                         # 单元测试与真库 PostgreSQL 端到端集成测试
├── Dockerfile                     # 服务镜像（非 root UID 1000 / 端口 7860）
├── docker-compose.yml             # PostgreSQL 16 与常驻教练服务（--profile app）编排
├── LICENSE                        # MIT 许可证
├── .env.example                   # 环境变量配置模板
└── pyproject.toml                 # uv 依赖、ruff 与 pytest 配置
```

---

## 开发进度

- [x] **Phase 1 · 后端核心闭环**：v2.0 架构基线、受控词表与三锚定 DTO、0-Token 确定性工具层、`PlanGenerationGraph`（`Send()` 并行 + 定向重跑 + `SafeFallback` + HITL）、BYOK/SSRF/防 IDOR 护栏、解耦式 SSE、PostgreSQL SSOT + Alembic + `AsyncPostgresSaver`
- [x] **Phase 2 · 多模态饮食闭环**：`VisionDietPipeline`（VLM 餐食/营养表识别 + 本地查表精算 + 中式烹饪吸油拆封顶）、粗略快记双轨、本地时区预算扣减、防焦虑温和纠偏与服务端防篡改二次重算
- [x] **Phase 3 · 个人主动式飞书教练 & 零成本部署包**：`coach_memories` 长期记忆表、日级 Readiness 调课微循环、周级防稀疏 EMA 抗噪校准、单窗口 `CoachOrchestrator`、主动式心跳静默/防骚扰引擎、飞书 WebSocket 长连接 + Card JSON 2.0 适配器、`Dockerfile` 与部署指南
- [x] **飞书原生体验**：飞书内建档与方案确认、多维表格训练本、训练日历、置顶课表、每日改期与降载、周复盘、自由对话、动作手册与月报

### 当前验证状态

| 状态 | 功能 |
| :--- | :--- |
| 已在真实飞书环境跑通 | 建档、安全筛查、方案生成与确认，训练本 / 日历 / 置顶 / 动作手册同步 |
| 仅有自动化测试覆盖，尚未完整真机验证 | 拍照与文字记餐入账、训练打卡、晨间签到与当日调课、月报、语音转写 |

其余待确认事项见 [部署指南第十一节](./docs/FEISHU_DEPLOY.md)。食材营养数据暂未逐条标注来源，仅供估算。

---

## 免责声明

Pulse-Coach 仅提供基于运动科学与营养学公开文献的通用健康参考，**不构成任何医疗诊断、处方或治疗建议**。如有心血管疾病、未控制高血压、急性伤病/术后康复或孕期等高危情况，请务必先咨询执业医师。

## 许可证

本项目基于 [MIT License](./LICENSE) 开源。
