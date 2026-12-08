# Pulse-Coach

开源、循证（Evidence-Based）、事件驱动的多智能体 AI 私人健身与营养动态教练系统。

以 **Agent 编排层工程可靠性与架构深度** 为核心目标，模拟「队医风控 + 体能教练 + 运动营养师 + 生理监测员」协同团队，用确定性代码驯服概率性模型，避免纯 Prompt 直出导致的伤病违规、热量幻觉与文献伪造。

> 完整架构设计与 ADR 记录请阅读：[docs/ARCHITECTURE.md](./docs/ARCHITECTURE.md)（v1.3）

---

## 核心工程特性

- **跨链路医疗安全熔断（PAR-Q+ 优先于生成）**：建档前先执行 0-Token 原文高危词扫描（带否定语境防误报）+ 显式 `parq_confirmed` 确认 + 极端体格检查，阻断 Prompt 注入绕过。
- **确定性代码驯服概率性模型（0 Token 核心）**：BMR/TDEE 三级降级链（Katch-McArdle → 美国海军公式 → Mifflin-St Jeor）、源头基础代谢下限钳位、动作/过敏原硬过滤与饮食宏量汇总全部由纯代码执行，严禁 LLM 口算。
- **三锚定与 Draft/Domain DTO 隔离（Triple Grounding）**：
  - 动作锚定 `exercise_id`（[data/exercises.json](./data/exercises.json)）
  - 食材锚定 `food_id`（[data/foods.json](./data/foods.json)，含 `excluded_for` 过敏原硬隔离）
  - 科学背书锚定 `evidence_id`（[data/evidence.json](./data/evidence.json)，真实 DOI，0 Embedding 依赖）
- **并行编排 + 定向单边自愈 + 终态安全兜底**：基于 LangGraph `Send()` 动态派发双专家 + `defer=True` 主教练单次 Fan-in 仲裁；报错后仅重跑违规分支（省 Token），重试 3 次耗尽自动切换纯代码 `SafeFallbackNode`。
- **生产级持久化与断线可恢复**：PostgreSQL 业务 SSOT 表（单生效计划部分唯一索引 + `plan_version` 乐观锁 + Alembic 迁移）与 `AsyncPostgresSaver` 物理隔离；后台 `asyncio.Task` 与 SSE 只读订阅解耦，切后台断流不中断编排，重启服务可零丢失恢复 HITL 审批。
- **BYOK 安全护栏 & 0 成本沙盒切面**：支持通过请求头透传自有模型密钥（`SecretStr` 内存零落盘 + 三元联动校验 + SSRF 官方域名白名单/私网拦截）；开启 `X-Sandbox-Mode: true` 通过 `FakeStructuredChatModel` 切面零成本完整演示「首轮违规 → 主教练拦截 → 定向自愈 → HITL 确认」。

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
- **数据与迁移**：PostgreSQL 16 · SQLAlchemy 2.0 (async) · psycopg3 (`psycopg[binary,pool]`) · Alembic · `langgraph-checkpoint-postgres`
- **工程工具链**：`uv` · `ruff` · `pytest` · `pytest-asyncio` · Docker Compose

---

## 快速开始（1 分钟跑通零成本沙盒）

### 1. 环境准备
确保已安装 [uv](https://docs.astral.sh/uv/) 与 Docker。

```bash
# 1) 复制环境变量模板
cp .env.example .env

# 2) 安装 Python 依赖
uv sync

# 3) 启动 PostgreSQL 16 容器
docker compose up -d --wait

# 4) 执行 Alembic 数据库迁移（创建全部 9 张业务 SSOT 表与索引）
uv run alembic upgrade head
```

### 2. 启动后端服务

```bash
uv run uvicorn app.main:app --reload
```

启动后访问 Swagger 文档：`http://127.0.0.1:8000/docs`

### 3. 零 API Key 体验完整编排链路（沙盒模式）

无需配置任何 LLM API Key，直接带 `X-Sandbox-Mode: true` 请求，即可在 SSE 流中看到双专家并行、主教练拦截定向重跑与 HITL 挂起：

```bash
# 1) 发起主规划生成（SSE 流式返回，留意响应头中的 X-Thread-Id）
curl -N -i -X POST "http://127.0.0.1:8000/api/v1/plans/generate" \
  -H "Content-Type: application/json" \
  -H "X-Sandbox-Mode: true" \
  -H "X-Sandbox-Session: demo01" \
  -d '{"message": "男28岁，膝盖不舒服，家里有哑铃，想减脂，确认无高危病史"}'

# 2) 拉取挂起快照（将 <thread_id> 替换为上一步响应头 X-Thread-Id）
curl "http://127.0.0.1:8000/api/v1/agent/threads/<thread_id>/state" \
  -H "X-Sandbox-Mode: true" \
  -H "X-Sandbox-Session: demo01"

# 3) HITL 审批确认并原子落库（乐观锁 expected_version=0）
curl -X POST "http://127.0.0.1:8000/api/v1/agent/threads/<thread_id>/approve" \
  -H "Content-Type: application/json" \
  -H "X-Sandbox-Mode: true" \
  -H "X-Sandbox-Session: demo01" \
  -d '{"approved": true, "expected_version": 0}'

# 4) 从 PostgreSQL SSOT 读取当前生效计划
curl "http://127.0.0.1:8000/api/v1/plans/active" \
  -H "X-Sandbox-Mode: true" \
  -H "X-Sandbox-Session: demo01"
```

### 4. 运行代码检查与自动化测试

```bash
# 代码规范与格式检查
uv run ruff check app/ tests/ alembic/

# 运行全套单元测试 + 真库 PostgreSQL 持久化/重启恢复集成测试
uv run pytest -v
```

---

## 核心 API 一览（Phase 1）

| 方法与路径 | 说明 |
| :--- | :--- |
| `GET /` | 服务健康检查 |
| `POST /api/v1/plans/generate` | 发起或续写主规划编排（解耦式 SSE 流式推送，支持 BYOK Header 与沙盒模式） |
| `GET /api/v1/agent/threads/{thread_id}/state` | 断线恢复与 Checkpointer 最新快照查询（防 IDOR + TTL 校验） |
| `POST /api/v1/agent/threads/{thread_id}/approve` | HITL 断点恢复（乐观锁校验 → `Command(resume)` → 原子落库 `active_plans`） |
| `GET /api/v1/plans/active` | 直接从 PostgreSQL SSOT 读取当前生效训练与饮食计划 |

---

## 项目目录结构

```text
pulse-coach/
├── docs/
│   ├── ARCHITECTURE.md            # 系统架构与工业级设计基线 (v1.3)
│   └── diagrams/                  # 离线矢量 SVG 架构图与生成脚本
├── data/                          # 只读静态知识库（启动加载入内存并强校验）
│   ├── exercises.json             # 精选动作库（器材/伤病/冲击受控标签）
│   ├── foods.json                 # 常见食材营养表（含过敏原 excluded_for）
│   └── evidence.json              # 权威运动科学/营养学循证条目（真实 DOI）
├── alembic/                       # PostgreSQL 迁移脚本（类似 Flyway）
├── app/
│   ├── main.py                    # FastAPI 入口、CORS 与 Postgres Checkpointer 生命周期
│   ├── common/
│   │   ├── exceptions.py          # 全局异常拦截与 1xxx/2xxx/3xxx 分层错误码
│   │   └── security.py            # HMAC 鉴权、匿名沙盒隔离、防 IDOR、BYOK SSRF 护栏
│   ├── core/
│   │   ├── config.py              # pydantic-settings 配置（SecretStr 脱敏）
│   │   ├── llm.py                 # 多模型路由工厂（BYOK 三元校验 + 显式 Mock 切面）
│   │   ├── mock_llm.py            # 确定性 FakeStructuredChatModel（内置自愈演示剧本）
│   │   ├── database.py            # SQLAlchemy 异步引擎与 AsyncPostgresSaver 管理
│   │   ├── models.py              # 9 张核心业务表 ORM 模型定义
│   │   └── repository.py          # SSOT 异步仓储（原子乐观锁与单生效归档事务）
│   ├── schemas/fitness.py         # 受控词表、Tier 1-3 画像与 Draft/Domain DTO 隔离
│   ├── tools/                     # 0-Token 确定性核心工具（加载器/安全分诊/代谢钳位/硬过滤）
│   ├── agent/
│   │   ├── state.py               # PlanGenerationState 全局状态契约
│   │   ├── nodes/                 # Intake / SafetyTriage / Strategy / Planners / Validator / Hydration
│   │   └── graphs/                # PlanGenerationGraph（Send 并行 + defer 汇聚 + HITL）
│   └── routers/plans.py           # 解耦式 SSE、快照恢复、HITL 审批与生效计划路由
├── tests/                         # pytest 单元测试与真库 PostgreSQL 集成测试
├── docker-compose.yml             # 本地 PostgreSQL 16 容器编排
├── .env.example                   # 环境变量配置模板
└── pyproject.toml                 # uv 依赖、ruff 与 pytest 配置
```

---

## 开发进度与路线图

- [x] **Phase 1 · 后端核心闭环**：v1.3 架构基线、受控词表与三锚定 DTO、0-Token 确定性工具层、`PlanGenerationGraph`（`Send()` 并行 + 定向重跑 + `SafeFallback` + HITL）、BYOK/SSRF/防 IDOR 安全护栏、解耦式 SSE、PostgreSQL 9 表 ORM + Alembic + `AsyncPostgresSaver`、`pytest` 自动化测试套件
- [ ] **Phase 1 · 收尾与联调**：真实 LLM（DeepSeek 等）端到端 Prompt 调优、`evals/` 30+ 组对抗评测集、Next.js Mobile-First 前端（日历工作台 + Keep 风跟练播放器 + 沙盒/BYOK 面板）
- [ ] **Phase 2 · 多模态饮食闭环**：VLM 拍照识图拆解 + 本地查表精算 + 粗略快记 + 本地时区预算扣减与超标动态纠偏
- [ ] **Phase 3 · 事件驱动自适应与可观测性**：iOS 快捷指令独立 Webhook Token 接入、日级微循环与周级宏循环（`FOR UPDATE SKIP LOCKED` 调度 + EMA 抗噪校准）、按需教学视频 MCP Server、Langfuse（带脱敏）集成

---

## 免责声明

Pulse-Coach 仅提供基于运动科学与营养学公开文献的通用健康参考，**不构成任何医疗诊断、处方或治疗建议**。如有心血管疾病、未控制高血压、急性伤病/术后康复或孕期等高危情况，请务必先咨询执业医师。
