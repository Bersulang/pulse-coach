# Pulse-Coach 系统架构与工业级设计基线 (v2.0)

> **v3.0 说明**：产品定位已改为「每人自部署的飞书私人教练」，交互层与部署形态以 [FEISHU_NATIVE_DESIGN.md](./FEISHU_NATIVE_DESIGN.md) 为准。本文中涉及官网沙盒、Mock 切面、匿名 `sbx_` 会话与前端 Mock 面板的内容均**已废弃**，代码中已移除，仅保留作历史记录；测试使用 `tests/fakes` 中的确定性假模型离线运行，生产代码不包含任何模拟开关。

## 1. 项目定位与核心工程铁律

### 1.1 项目定位
- **核心目标**：构建一个开源、循证（Evidence-Based）、事件驱动的 **个人云端主动式 AI 健身与营养教练 Bot**（Personal Proactive Coach Bot）。
- **工程导向**：以 **Agent 编排层工程可靠性、确定性护栏与主动感知能力** 为核心竞争力，模拟“队医风控 + 体能教练 + 运动营养师 + 生理监测员”协同团队，持续关注用户生理与行为数据，在越界或关键节律节点主动询问与动态调整方案。
- **分发与零成本体验模式（\$0 自托管优先）**：
  - **交互入口（Channel-First）**：以 **飞书个人自建机器人（WebSocket 长连接 + 互动卡片 2.0）** 为首发标杆通道（免公网域名、免备案、国内直连、iPhone 系统级推送），抽象统一 `ChannelAdapter` 供开源社区扩展 Telegram / 钉钉等通道；
  - **数据采集**：iPhone 快捷指令（Shortcuts）直推飞书通道（`#telemetry` 协议，国内零翻墙）或可选独立 Webhook Token 接口；
  - **零成本云端托管**：`Neon Postgres`（\$0 托管库，永不因闲置彻底停服）+ `Hugging Face Spaces`（\$0 常驻 Docker 容器，原生承载飞书长连接）+ `GitHub Actions Cron`（\$0 主动心跳 + 容器保活）+ **BYOK**（自有模型密钥）。

### 1.2 六大核心工程铁律
1. **跨链路安全熔断优先于智能生成**：`SafetyTriageGate` 是覆盖建档、改档与日级反馈的公共确定性医疗风险闸门（PAR-Q+ 红线 + 原文高危词预检 + 显式确认门控）；命中高危特征立即短路拦截并提示就医，严禁强行生成或调整处方。
2. **用确定性代码驯服概率性模型**：BMR/TDEE（含基础代谢下限钳位）、每餐与全天宏量营养素汇总、Readiness 恢复度评分、器材/伤病/冲击等级/过敏原过滤一律由纯代码执行，严禁交由 LLM 口算或自由发挥。
3. **三锚定与契约隔离（Triple Grounding & DTO Isolation）**：动作严格锚定 `exercise_id`、食材严格锚定 `food_id`、科学建议严格锚定 `evidence_id`；LLM 输出使用精简 Draft DTO，与包含后端回填与确定性汇总字段的 Domain DTO 严格隔离。
4. **冷热分层（Always-On 哨兵）**：日常信号（穿戴同步、饮食记账、打卡汇总）先经确定性哨兵静默处理（0 Token），仅在状态越界或需要语义重组时发射领域事件唤醒 LangGraph。
5. **状态可回退、事件可重放、后台可续跑、失败有终态**：事件入口强制幂等，日历写操作强制版本并发控制，图执行与 SSE 连接解耦防断流中止，关键节点持久化快照支持 HITL 审批与 Time-Travel 回退；重试耗尽必须进入确定性安全兜底或安全转诊终态，禁止悬空崩溃。
6. **内部统一专业模型，外部按人群翻译**：后端核心算法维护唯一标准的专业领域数值；入站/出站边界按 `UserMode` 做认知翻译，工具与信号链路支持多级优雅降级并显式标注置信度。

---

## 2. Agent 架构范式选型

本项目采用 **三层混合架构范式**，平衡确定性、主动干预能力与长尾扩展性：

| 层级 | 采用范式 | 核心职责 | 解决的工程痛点 |
| :--- | :--- | :--- | :--- |
| **外层（感知与触发）** | **Event-Driven + Always-On 哨兵** | 统一接收对话、穿戴 Webhook、拍照记餐、完赛打卡与周期定时事件，经鉴权、幂等校验与确定性阈值过滤后按需发射领域事件 | 避免 24 小时轮询烧 Token，实现“主动干预”与多入口解耦 |
| **中层（核心编排）** | **Stateful Graph + Multi-Agent 仲裁** | 基于 LangGraph 实现跨链路安全分诊、条件路由、`Send()` 动态并行专家、跨领域冲突仲裁、局部定向重试、Checkpointer 断点续传与失败兜底 | 消除纯 ReAct 的不可控随机性，支持节点级快照回滚与强校验 |
| **内层（长尾扩展）** | **局部受控 Tool-Use / MCP** | 仅在用户主动追问长尾动作教学时，按需触发独立 MCP 工具（如 B站/YouTube 动作讲解视频检索） | 保留开放扩展能力，同时隔离外部网络不确定性对主链路的影响 |

---

## 3. 关键架构决策记录 (ADR)

| 编号 | 决策主题 | 最终选型 | 放弃方案及原因 |
| :--- | :--- | :--- | :--- |
| **ADR-01** | 终端形态与零成本托管栈 | **Channel-First 飞书机器人（WebSocket 长连接 + 互动卡片 2.0）** + `Python (FastAPI + LangGraph + Pydantic)` + `Neon PostgreSQL`（\$0 SSOT + 轻量队列 + Checkpointer）+ `Hugging Face Spaces Docker`（\$0 常驻容器）+ `GitHub Actions Cron`（\$0 定时心跳） | 放弃原生 iOS App（\$99/年开发者成本）、放弃重型多租户 Web 工作台与纯 Vercel Serverless（冷启动 + 跨境 + Neon 唤醒易撞飞书 3 秒硬超时且国内无域名 `vercel.app` 受阻）。 |
| **ADR-02** | 动作演示与交互卡片 | 开源 `free-exercise-db` 精选库（`exercise_id` 锚定）+ 飞书原生互动卡片 2.0（计划审批 / 记餐确认 / 恢复度调课按钮 / 周报）+ 按需轻量只读可视化 | 放弃在个人微信强挂非官方 Hook（封号且无交互卡片），放弃重开发移动端跟练播放器。 |
| **ADR-03** | 循证科学背书机制 | 权威协会共识代码化（ISSN / ACSM / NSCA）+ 精选 30~50 篇 Meta 分析结构化 JSON 内存检索（标签硬过滤 + 轻量 BM25/关键词排序）+ `evidence_id` 锚定防伪校验 | **放弃 `pgvector` 向量检索**：30~50 条元数据不足 50KB，内存检索 `< 1ms` 且 100% 确定性；更关键的是可彻底消除对外部 Embedding API 的依赖，防止 BYOK 模式下（如 DeepSeek/Claude Key 无匹配 Embedding 端点）导致检索链路崩溃。 |
| **ADR-04** | 三锚定与拍照饮食方案 | 链路一与链路二统一锚定本地 `data/foods.json`（`food_id` + 克重）由纯代码计算热量与宏量；拍照记餐经 VLM 拆解食材与烹饪方式后查表 + 前端 HITL 滑块微调 | 放弃让 LLM/VLM 直接口算热量（数值幻觉严重），彻底统一链路一与链路二的营养计算确定性。 |
| **ADR-05** | 穿戴设备数据接入 | `iOS 快捷指令` 双路径上报：**① 默认经飞书 `#telemetry` 消息直连国内机房（0 域名/0 翻墙，后端长连接秒收）**；**② 可选直连 HTTP Webhook（独立可吊销 SHA-256 Token，宽松清洗空串/0 值）** | 放弃商业聚合网关（收费昂贵）与国内直连海外 `*.hf.space`（受网络阻断影响）。 |
| **ADR-06** | 多模型路由与 BYOK 安全 | 统一模型工厂 `get_llm(task_type, api_key, base_url, model)`，优先级：`BYOK 入参 > VLM 配置(仅 vision) > 主模型默认配置`；BYOK 强制三元联动校验；默认采用 **Provider 域名白名单**，自部署自定义 Base URL 时在 `httpx` Transport 建连层校 IP 且 `follow_redirects=False`；使用 `SecretStr` 封装并脱敏日志与 PII | 放弃仅在网关做一次性 DNS 校验（无法防 DNS Rebinding 与 302 跳转绕过 SSRF）；放弃仅传 `api_key` 却隐式拼默认 DeepSeek URL 的错误回退。 |
| **ADR-07** | 数据分级与优雅降级 | 数据按门槛分 Tier 1/2/3；交互按 `UserMode` (`casual`/`standard`/`pro`) 翻译；代谢估算、日级调课（含 14 天基线冷启动）与周级校准（含 EMA 平滑与精细记录门控）均设降级链与 `data_confidence` 门控 | 放弃强制全量专业表单，防止新手与无穿戴设备用户流失，同时避免噪声数据反推导致热量震荡。 |
| **ADR-08** | 跨链路医疗安全分诊与防注入 | 将确定性 `SafetyTriageGate` 下沉为覆盖建档、改档与日级反馈的公共闸门；结合“原文确定性高危词预检 + 前端显式 `parq_confirmed` 确认 + 受控枚举检测”三道防线，隔离不可信输入并声明非医疗免责边界 | 放弃仅靠 Prompt 软提示，也放弃仅依赖上游 LLM 提取结果做判断（防止 Prompt 注入把高危项抹空绕过下游确定性节点）。 |
| **ADR-09** | 分布式可靠性、解耦执行与 SSOT | PostgreSQL 业务表为唯一事实来源（SSOT），Checkpointer 仅存会话态（24h TTL）；入口强制幂等键；日历写入强制 `plan_version` 乐观锁；图执行与 SSE 订阅解耦，定时与异步任务基于 PG `FOR UPDATE SKIP LOCKED` 队列；重试耗尽路由至 `SafeFallbackNode` | 放弃依赖 FastAPI `BackgroundTasks`（重启丢任务）、放弃在 SSE 生成器内直接驱动图执行（客户端断流会取消后台编排）。 |
| **ADR-10** | 受控词表与 DTO 隔离 | 器材、伤病、肌群、医疗红线与**饮食过敏原/忌口**均采用受控词表（Controlled Vocabulary）；严格拆分 `Draft DTO`（供 `with_structured_output`）与 `Domain DTO`（含确定性回填与汇总字段） | 放弃自由文本做硬过滤（中英文/同义词失配），防止过敏原泄露与模型污染回填字段。 |
| **ADR-11** | SSE 断线恢复与显式 Mock 切面 **【已废弃（v3.0 改为自部署，不提供模拟演示）】** | 统一 SSE 事件信封 + `GET /threads/{thread_id}/state` 快照恢复；仅当显式 `mock_mode=True` 或 `X-Sandbox-Mode: true` 时在 `llm.py` 注入 `FakeStructuredChatModel`，严禁因缺 Key 静默降级到 Mock | 放弃路由层静态 JSON Mock，也禁止线上配错 Key 时静默返回假数据掩盖故障。 |
| **ADR-12** | 认证鉴权、防越权与主动防骚扰 | API 层采用 HMAC Bearer 鉴权 + 防 IDOR；飞书长连接绑定 `owner_open_id`；主动心跳内置 **Quiet Hours（本地 22:30–07:30 免打扰）+ 每日主动上限（≤3 条）+ 24h 同类冷却期**；保留显式沙盒模式供 0 成本测试（沙盒部分**【已废弃（v3.0 改为自部署，不提供模拟演示）】**） | 放弃无约束主动推送（沦为骚扰闹钟）与无鉴权裸接口。 |
| **ADR-13** | 飞书 3 秒响应铁律与个人长期记忆 | 飞书长连接/回调收到事件或卡片点击后 **50ms 内秒回 ACK + “处理中”占位卡片**，耗时编排丢入后台 `asyncio.Task` 完成后调飞书 API 原地更新卡片；新增轻量 `coach_memories` 表沉淀个人长期偏好 | 放弃同步阻塞回调（超 3 秒触发飞书红字报错与重试风暴）。 |

---

## 4. 核心领域模型、受控词表与契约规范

### 4.1 受控标准词表（Controlled Vocabulary / Taxonomy）
`IntakeNode` 提取自然语言时必须映射到以下标准枚举集合，确保下游硬过滤零失配；未匹配到的冷门器材/特殊禁忌记入 `raw_notes` 供提示参考：

- **标准器材枚举 (`EquipmentTag`)**：`bodyweight`（纯徒手）、`yoga_mat`（瑜伽垫）、`dumbbell`（哑铃）、`kettlebell`（壶铃）、`resistance_band`（弹力带）、`pull_up_bar`（单杠）、`bench`（卧推凳）、`barbell`（杠铃）、`cable_machine`（龙门架/绳索）、`gym_machine`（健身房固定器械）、`cardio_machine`（跑步机/椭圆机/单车）。
- **标准伤病禁忌枚举 (`InjuryTag`)**：`knee_pain`（膝关节痛/半月板）、`lower_back_pain`（下背/腰椎间盘）、`shoulder_impingement`（肩峰撞击/肩袖）、`wrist_pain`（手腕疼痛）、`ankle_instability`（踝关节不稳）、`neck_strain`（颈椎不适）、`elbow_tendinitis`（网球/高尔夫球肘）。
- **医疗高危熔断枚举 (`MedicalRedFlag`)**：`chest_pain_or_dizziness`（运动胸痛/晕厥）、`uncontrolled_hypertension`（未控制高血压）、`recent_surgery_or_fracture`（急性术后/骨折康复期）、`pregnancy_high_risk`（孕期/产后未获医生运动许可）、`severe_cardiopulmonary_disease`（严重心肺疾病）。
- **标准饮食禁忌与过敏原枚举 (`DietaryRestrictionTag`)**：`peanut_allergy`（花生过敏）、`tree_nut_allergy`（坚果过敏）、`seafood_allergy`（海鲜/甲壳类过敏）、`dairy_intolerance`（乳糖不耐受/奶制品过敏）、`egg_allergy`（蛋类过敏）、`soy_allergy`（大豆过敏）、`gluten_free`（麸质不耐受）、`vegetarian`（蛋奶素）、`vegan`（纯素）、`halal`（清真/禁猪肉）。
- **标准肌群枚举 (`MuscleGroup`)**：`chest`、`back`、`shoulders`、`biceps`、`triceps`、`quads`、`hamstrings`、`glutes`、`calves`、`core`（与前端 SVG 人体热力图 `<path id="...">` 一一对应）。

### 4.2 五层用户画像 × 三级获取门槛（Tiered Data Model）
系统强制区分 **“未采集 (`None`)”** 与 **“明确为空/默认值 (`[]` / `sedentary`)”**，防止静默默认值污染降级链、置信度或跳过安全筛查：

| 数据层级 | 所属维度与具体字段 | 采集与阻塞策略 | 缺省时的确定性降级策略 |
| :--- | :--- | :--- | :--- |
| **Tier 1：零门槛基础层**<br>*(强必填，唯一阻塞建档)* | • **基础体格**：`gender`、`age`、`height_cm`、`weight_kg`<br>• **基础约束**：`goal`、`days_per_week`、`equipment`（`list[EquipmentTag] \| None`，徒手填 `["bodyweight"]`）、`injuries`（`list[InjuryTag] \| None`，无伤病填 `[]`）<br>• **医疗筛查**：`medical_red_flags`（`list[MedicalRedFlag] \| None`）、**`parq_confirmed`（`bool \| None`，显式确认已完成安全红线筛查）**<br>• **时空基准**：`timezone`（IANA 时区，如 `Asia/Shanghai`，前端自动探测注入） | **极低**。`IntakeNode` 仅检查 Tier 1 字段是否为 `None`（以及 `parq_confirmed` 是否为 `True`），任一缺失则追问补齐 | 无降级，构成生成安全计划的最小完备集；`parq_confirmed` 防止 LLM 在用户未提及病史时静默填 `[]` 跳过安全闸门 |
| **Tier 2：中等门槛辅助层**<br>*(可选，渐进式补全)* | • **体成分**：`body_fat_pct`、`waist_cm`、`neck_cm`、**`hip_cm`（女性海军体脂公式必填）**<br>• **训练背景**：`training_level`（默认 `novice`）、`session_minutes`<br>• **生活方式**：`activity_level`（`None` 表示未采集）、`baseline_sleep_hours`、`stress_level`、`dietary_restrictions`（`list[DietaryRestrictionTag] \| None`）、`cooking_condition`、`meal_pattern`、`user_mode` | **中等**。不阻塞首次建档，支持后续对话渐进补全（Progressive Profiling）；若用户提到过敏/忌口必须立即写入硬过滤 | • 代谢降级链：有 `body_fat_pct` → Katch-McArdle (`high`)；无体脂但围度齐全（男腰颈 / 女腰颈臀）→ 美国海军公式 (`medium`)；仅身高体重 → Mifflin-St Jeor (`baseline`)<br>• `activity_level` 为 `None` 时按保守系数计算并锁死置信度为 `baseline` |
| **Tier 3：高阶与遥测层**<br>*(可选，按设备与意愿启用)* | • **穿戴遥测**：昨夜睡眠时长、静息心率 (`RHR`)、`HRV`、昨日活动消耗<br>• **专业主观与表现**：分肌群 `DOMS (1–5)`、单次训练 `RPE (1–10)`、核心动作 `1RM`、7/14 天滚动平均体重 | **高**。仅限穿戴设备用户或进阶训练者 | 无穿戴设备降级为 1 秒快捷状态点选或自然语言抱怨映射；零输入则静默默认正常执行 |

### 4.3 交互认知模式 (`UserMode`) 与边界翻译
- **`casual`（随手练/新手）**：隐藏专业术语（DOMS/RPE/HRV/宏量克数细节），提供 3 档状态快捷按钮与大白话口述记餐。
- **`standard`（标准自律，默认）**：引导记录基础重量/次数、拍照记餐与大致睡眠，展示直观热量与蛋白质进度条。
- **`pro`（专业数据驱动）**：开放 Apple Watch Webhook 配置、HRV/RHR 14 天基线偏离图、分肌群 DOMS、RPE/RIR、1RM 与完整论文 DOI。
- **边界语义映射**：入站用轻量 LLM 将自然语言抱怨结构化为标准遥测事件（标记 `source="nlp_inferred"`），**但入站前必须先过 `SafetyTriageGate` 原文高危预检**；出站按 `UserMode` 改写解释话术。

### 4.4 六大目标策略路由 (`GoalPolicy`) 与源头钳位规则
`GoalPolicy` 为只读对象（`ConfigDict(frozen=True)`），由 `StrategyAndToolsNode` 一次性实例化并写入状态：

| 目标枚举 (`goal`) | 热量盈亏与蛋白策略 | 训练与过滤权重 | Phase 1 主规划强校验红线 | Phase 3 宏循环演进红线 |
| :--- | :--- | :--- | :--- | :--- |
| **`fat_loss`** *(减脂)* | `-15%~-20%` TDEE；蛋白 `1.8~2.2 g/kg` | 抗阻保肌优先 + 适量低强度有氧 | `calorie_floor="bmr"`（源头钳位）；热量误差 ≤ ±5% | 持续减脂 > 8 周高疲劳触发 1 周 Diet Break |
| **`weight_loss`** *(科学减重)* | 温和缺口 `300~500 kcal`；高膳食纤维 | **`require_low_impact=True`**（过滤高冲击，BMI ≥ 28 无论何目标均自动触发） | 0 高冲击动作；`calorie_floor="bmr"`（源头钳位） | `weekly_weight_change_pct_range=(0.005, 0.01)` |
| **`hypertrophy`** *(增肌)* | `+10%`（约 `+200~300 kcal`）；高碳水 | `6–15` 次区间；单肌群 `10–20` 组/周 | 数值校验 `reps_min/reps_max` 与 `weekly_sets_range` | 周增重 > 0.5% 自动收紧热量盈余 |
| **`recomposition`** *(体型重组)* | 维持热量 (±5%) 或训练/休息日双碳水；超高蛋白 | 渐进抗阻为核心，弱化体重绝对值 | 低体脂高阶用户触发循证提示 | 追踪力量与围度斜率而非单纯体重 |
| **`strength`** *(绝对力量)* | 维持或微盈余，充足碳水支撑 CNS 恢复 | 提高多关节复合动作权重；`1–5` 次大重量 | **`min_rest_seconds=180`** 强校验 | 拉高 CNS 疲劳降载权重，高疲劳禁冲极限 |
| **`endurance_longevity`** *(体能与健康)* | 能量平衡，按运动时长补碳 | 极化有氧（80% Zone 2 + 20% HIIT）+ 周 2 次功能性力量 | 核心力量与有氧配比均衡 | `max_weekly_cardio_increase_pct=0.10` |

> **源头钳位铁律（防不可满足约束）**：对于小体重/久坐人群，按 `-20% TDEE` 或 `-500 kcal` 计算出的原始热量可能低于 `BMR`。`StrategyAndToolsNode` 必须在计算阶段直接执行 `tdee_target = max(raw_target, bmr)`，并在 `policy_warnings` 写入保护说明（建议通过增加日常步数 NEAT 扩大缺口），绝不允许把“目标热量低于 BMR 下限”的数学矛盾传递给下游专家和校验器导致必败死循环。

### 4.5 Draft DTO 与 Domain DTO 隔离规范（对应 ADR-04 & ADR-10）
- **Draft 层（专供 `llm.with_structured_output()`）**：
  - `ExerciseDraft`：仅含 `exercise_id`、`sets`、成对出现的 `reps_min`/`reps_max` XOR `duration_seconds`（严禁只填 `reps_min` 同时又填 `duration_seconds`）、`rest_seconds`、`coach_note`。
  - `MealFoodDraft`：仅含 `food_id`（必须来自过滤后的 `available_foods`）、`grams: float`、`prep_note`。
  - `WorkoutPlanDraft` / `DietPlanDraft`：仅含业务编排结构（`weekly_schedule` / `meals`）与 `evidence_ids`，**不包含** `name`、`equipment`、`demo_images`、`target_muscles`、`calories`、`protein_g`、`carbs_g`、`fat_g`、`citations`、`status`、`rpe_score`。
- **Domain 层（对外响应与入库契约）**：
  - `ExerciseItem`、`WorkoutPlan`、`MealFoodItem`、`MealItem`、`DietPlan`：在校验与 `HydrationNode` 中由纯代码通过 `exercise_id` / `food_id` / `evidence_id` 确定性回填名称、媒体资源、真实论文 DOI，并**由代码按 `grams / 100 * per_100g` 精确累加每餐与全天热量及三大宏量**，初始化 `day_index`、`status="pending"`、`rpe_score=None`。

---

## 5. 循证科学底座与三锚定机制 (Triple Grounding)

### 5.1 循证知识检索（0 Embedding 依赖）
1. **共识参数代码化**：将 ISSN、ACSM、NSCA 立场声明中的数值边界编码为 `GoalPolicy` 映射表与校验器常量。
2. **精选结构化循证库**：精选 30~50 篇权威 Meta 分析与协会指南，存为 `data/evidence.json`（启动时加载至进程只读内存）：

```json
{
  "evidence_id": "ISSN_PRO_2017_01",
  "citation": "Jäger et al., JISSN (2017) - Position Stand: Protein and Exercise",
  "doi": "10.1186/s12970-017-0177-8",
  "applicable_goals": ["fat_loss", "hypertrophy", "recomposition"],
  "population": ["novice", "intermediate", "advanced"],
  "keywords": ["protein", "muscle", "deficit", "hypertrophy", "LBM"],
  "conclusion": "抗阻训练人群每日摄入 1.4-2.0 g/kg 蛋白质可有效支持肌肉合成，热量缺口期可提高至 2.3-3.1 g/kg LBM 以保留瘦体重。"
}
```

3. **检索与防伪校验**：先按 `applicable_goals` + `population` 做确定性结构化过滤，再按轻量 BM25/关键词权重取 Top-K 注入 `evidence_context`（`< 1ms`，不依赖 Embedding API，完美兼容任意 BYOK 提供商）；模型只输出 `evidence_ids`，`HeadCoachValidatorNode` 执行 O(1) 集合校验 `cited_ids ⊆ retrieved_evidence_ids`，通过后由 `HydrationNode` 回填完整 `EvidenceCitation`。

### 5.2 动作库硬过滤与空池终态护栏
1. 从 `free-exercise-db` 精选 100~150 个高频动作落盘 `data/exercises.json`，字段包含 `exercise_id`、`name`、`required_equipment`（`EquipmentTag`）、`impact_level` (`low`/`medium`/`high`)、`contraindicated_injuries`（`InjuryTag`）、`primary_muscles`、`secondary_muscles`、`demo_images`。
2. 确定性硬过滤：`required_equipment ⊆ user_equipment`、`contraindicated_injuries ∩ user_injuries == ∅`、且当 `policy.require_low_impact=True` 时排除 `impact_level == "high"`。
3. **两级降级规则**：
   - **池偏小降级 (`1 <= count < 6`)**：自动将符合无禁忌条件的 `bodyweight` 低冲击替代动作并入候选池，并在 `policy_warnings` 中提示用户。
   - **空池安全终态 (`count == 0`)**：若多部位全身伤病叠加导致补充徒手康复动作后候选池仍为空，禁止强行编排或崩溃——立即终止生成并进入标准化转诊提示（返回错误码 `3002 EMPTY_SAFE_EXERCISE_POOL`，建议线下物理治疗师评估）。

### 5.3 食物营养库硬过滤与过敏原隔离 (`data/foods.json`)
1. 精选 150~300 种常见中餐/基础食材与标准份落盘 `data/foods.json`，字段包含 `food_id`、`name`、`category`（主食/蛋白/蔬果/优质脂肪/常见菜品）、`kcal_per_100g`、`protein_per_100g`、`carbs_per_100g`、`fat_per_100g`、`allergen_tags`（`list[DietaryRestrictionTag]`）、`suitable_cooking`（`self_cook`/`eat_out`/`dorm_minimal`）。
2. **过敏原硬过滤**：在 `StrategyAndToolsNode` 中先剔除 `allergen_tags ∩ user.dietary_restrictions != ∅` 且按 `cooking_condition` 筛选候选集，再将精简 `available_foods` 列表注入 `DietitianNode` 与 `SafeFallbackNode`，确保规划与兜底阶段均实现 **0% 过敏原泄露**。

---

## 6. 系统全景架构与四大编排流水线

### 6.1 整体系统拓扑

```text
┌────────────────────────────────────────────────────────────────────────────────┐
│                  前端层 (Next.js + Tailwind CSS, Mobile-First)                  │
│ [建档(含PAR-Q显式确认)] [日历工作台] [Keep风跟练] [拍照/口述记餐] [沙盒与BYOK]   │
└────────────────┬──────────────────────┬───────────────────────┬────────────────┘
                 │ SSE 只读订阅 + 快照   │ REST API (JWT/沙盒)    │ Webhook (独立Token)
                 ▼                      ▼                       ▼
┌────────────────────────────────────────────────────────────────────────────────┐
│       FastAPI 网关、安全与异步事件总线层 (app/routers & app/common)              │
│ AuthN/防IDOR | 跨链路Safety预检 | BYOK校验(白名单/SSRF) | 幂等去重 | 后台Task调度│
└────────┬──────────────────────────────┬───────────────────────┬────────────────┘
         │ (与SSE解耦的后台图执行器)     │                       │ (PG SKIP LOCKED队列)
         ▼                              ▼                       ▼
┌────────────────────┐        ┌───────────────────┐   ┌──────────────────────────┐
│ 链路 1: 主规划图    │        │ 链路 2: 视觉记餐   │   │ 链路 3/4: 日/周双闭环图   │
│ PlanGeneration     │        │ VisionDiet        │   │ Daily & Weekly Adapt     │
│ ────────────────── │        │ ───────────────── │   │ ──────────────────────── │
│ 1.Intake(Patch合并) │       │ 1.精细(VLM)/粗略   │   │ [微循环·日级]             │
│ 2.SafetyTriageGate │        │ 2.food_id查表精算  │   │ 公共Safety预检→A/B/C降级  │
│   └─高危→熔断就医   │        │ 3.HITL滑块微调     │   │ 14天基线(冷启动降B)       │
│ 3.Strategy+Tools   │        │ 4.按本地时区扣预算 │   │ 绿(0LLM)/黄(降载)/红(置换)│
│   (BMR钳位+三库硬滤)│        │   超标→微调剩余餐  │   │ [宏循环·周级]             │
│ 4.Send()并行双专家  │        │   无剩余餐→温和兜底│   │ ≥14天&精细率≥70%门控      │
│ 5.HeadCoach仲裁    │        └─────────┬─────────┘   │ EMA平滑+限幅±150kcal      │
│   ├─失败→定向单边重跑│                 │             │ 双渐进 / Deload / Break   │
│   └─耗尽→SafeFallback│                │             └────────────┬─────────────┘
│ 6.Hydration+HITL   │                  │                          │
└─────────┬──────────┘                  │                          │
          └─────────────────────────────┴──────────────────────────┘
                                        ▼
┌────────────────────────────────────────────────────────────────────────────────┐
│         确定性工具层 (Tools / MCP) & 长期记忆底座 (PostgreSQL SSOT)              │
│ Tools: 跨链路分诊 | 降级BMR(钳位) | 动作/食物硬滤 | 内存循证检索 | 按需视频MCP   │
│ SSOT表: UserProfile | ActivePlans(version) | Workout/Diet/BiometricLogs        │
│ 运行支撑: LangGraph Checkpointer(24h TTL) | EventIdempotencyLog | AsyncJobs队列 │
└────────────────────────────────────────────────────────────────────────────────┘
```

### 6.2 链路一：主规划生成图 (`PlanGenerationGraph` — Phase 1 核心)
- **全局状态 (`PlanGenerationState(BaseModel)`)**：包含 `user_id`、`messages`（`add_messages` 归约器）、`user_profile`、`missing_tier1_fields`、`safety_blocked`、`safety_message`、`goal_policy`、`policy_warnings: list[str]`、`bmr`、`tdee_target`、`macro_targets: MacroTargets`、`data_confidence`、`available_exercises: list[ExerciseCandidate]`、`available_foods: list[FoodCandidate]`、`evidence_context: list[EvidenceItem]`、`workout_draft` / `diet_draft`、`workout_plan` / `diet_plan`、`validation_errors: list[ValidationIssue]`、`retry_count`。
- **关键编排与状态纪律**：
  1. **多轮建档 Patch/Merge 语义**：`IntakeNode` 若检测到 Tier 1 任一必填项为 `None` 或 `parq_confirmed != True`，直接生成追问消息路由至 `END`（等待下轮请求携带相同 `thread_id` 重入）。重入时提取结果为增量 Patch，**仅覆盖本轮非 `None` 字段**，保留前几轮已采集字段，同时允许用户显式纠错。
  2. **并行派发与定向单边重跑机制**：`StrategyAndToolsNode` 之后通过 LangGraph **`Send()` 动态派发**至 `WorkoutPlannerNode` 和 `DietitianNode`，Fan-in 汇聚至 `HeadCoachValidatorNode`（配置 `defer=True` 或经统一 Dispatch 路由确保每轮 Superstep 只触发一次仲裁）。并行分支严格只写各自 Draft 字段；`HeadCoachValidatorNode` 每次执行必须**全量覆写（清空旧错）`validation_errors`**，并根据 `ValidationIssue.target` (`"workout" | "diet" | "both"`) 用 `Send()` 仅定向重跑出错分支，并在重跑返回后重新执行跨领域全量校验（`max_retries = 3`）。
  3. **模型格式/上游异常边界**：`with_structured_output()` 若遇 JSON 截断或 Pydantic 解析失败，先经底层模型重试（最多 2 次）；仍失败则转化为 `ValidationIssue` 计入 `retry_count`，耗尽后进入 `SafeFallbackNode`；若遇上游 401/403/429/Timeout 基础设施错误，则中止本次执行并通过 SSE 推送标准 `error` 事件（错误码 `2004 UPSTREAM_LLM_ERROR`）。
- **节点流转**：
  1. **`SafetyPrecheck + IntakeNode`**：先对原始用户输入执行确定性高危症状关键词扫描，再结构化抽取并 Patch 合并至 `UserProfile`；Tier 1 不全或未确认 `parq_confirmed` 则结束本轮并追问。
  2. **`SafetyTriageGate`（确定性医疗熔断节点）**：检查 `medical_red_flags`、原文高危预检标记及极端体格异常（如 BMI < 15 或未成年人极限减重诉求）。一旦命中则设置 `safety_blocked=True`，短路路由至 `END` 输出标准化就医提示与非医疗免责声明。
  3. **`StrategyAndToolsNode`**：实例化 `GoalPolicy` → 走三级降级链计算 `bmr`、`tdee_target`（**含 BMR 下限钳位**）、`macro_targets`、`data_confidence` → 执行动作库硬过滤（含 `< 6` 徒手补充与 `== 0` 空池转诊终态）→ 执行食物库过敏原/烹饪条件硬过滤 → 内存结构化检索循证库注入 `evidence_context`。
  4. **并行专家层**：`WorkoutPlannerNode` 输出 `WorkoutPlanDraft`；`DietitianNode` 输出 `DietPlanDraft`（仅含 `food_id` 与 `grams`，严禁自算热量）。
  5. **`HeadCoachValidatorNode`（确定性汇总 + 硬规则 + 跨领域仲裁）**：
     - *确定性营养汇总*：先根据 `diet_draft` 的 `food_id` 与 `grams` 查 `data/foods.json` 算得真实每餐及全天热量与宏量。
     - *硬规则校验*：所有 `exercise_id ∈ available_exercises`（0 器材/伤病/冲击违规）、所有 `food_id ∈ available_foods`（0 过敏原违规）、所有 `evidence_id ∈ evidence_context`（0 伪造 DOI）、真实总热量与钳位后 `tdee_target` 误差 ≤ ±5%、热量 ≥ `calorie_floor`、蛋白质达标、目标专属规则（如 `min_rest_seconds`、`weekly_sets_range`）。
     - *跨领域冲突检测*：检测“激进热量缺口 + 过高训练容量”等过度训练组合。
     - *路由决策*：全通过 → `HydrationAndHITLNode`；有错且 `retry_count < 3` → 定向 `Send()` 重跑对应专家；`retry_count >= 3` → `SafeFallbackNode`。
  6. **`SafeFallbackNode`（重试耗尽终态兜底）**：记录告警指标，基于 `available_exercises` 与过敏原过滤后的 `available_foods` 通过纯代码模板生成保守、安全、零违规的基础训练与饮食草案，显式标记 `is_fallback=True`。
  7. **`HydrationAndHITLNode`**：纯代码回填完整 Domain DTO → 通过 `interrupt()` 挂起等待前端展示交互卡片与微调 → 用户确认后校验 `plan_version` 原子写入 PostgreSQL SSOT 业务表。

### 6.3 链路二：多模态饮食记录与预算纠偏 (`VisionDietPipeline` — Phase 2)
- **触发事件**：`MealPhotoUploaded` / `RoughMealLogged` / `MealConfirmed`
- **双粒度支持**：
  - *精细模式*：网关先校验图片大小（≤ 5MB）与真实 MIME/魔数（JPEG/PNG/WebP）→ VLM 路由拆解食材、估算克重与烹饪方式（或提取包装营养表完成 kJ → kcal 换算）→ 锚定 `data/foods.json` 算宏量 → 前端 HITL 滑块微调确认。
  - *粗略模式（低意愿/新手）*：口述常见菜品或点选 `[清淡正常]` / `[放纵大餐]`，按标准份区间估算并标记 `logging_precision="rough"`。
- **本地时区预算纠偏与防极端边界**：
  - 落库时按用户 `timezone` 归属至本地 `local_date` 并实时扣减当日剩余预算。
  - 若单餐超标且**当日仍有未进食的剩余餐次**，发射 `CalorieBudgetExceeded` 唤醒营养师节点，在确保剩余餐次热量不低于最低安全餐量且不突破过敏原约束的前提下动态微调剩余餐次。
  - **边界兜底（已是当日最后一餐 / 剩余预算为负）**：严禁建议次日断食或极端削减热量；静默记录超标并仅给出一句温和行为建议（如“今天好好休息，明天恢复正常饮食并增加 2000 步散步即可”），防止诱发进食障碍风险。

### 6.4 链路三：微循环 · 日级自适应调课 (`DailyAutoregulationGraph` — Phase 3)
- **触发事件**：`BiometricWebhookReceived`（iOS 快捷指令 / Mock 面板）/ `MorningCheckInSubmitted`
- **公共安全前置**：任何含自然语言主观反馈的日级输入，必须先过 `SafetyTriageGate` 原文高危预检（如用户报告突发胸痛、头晕、急性拉伤，立即触发医疗停止警示而非推荐主动恢复）。
- **三档输入信号降级引擎（含冷启动规则）**：
  - *Level A（穿戴 + 主观齐全，且穿戴历史 ≥ 7 天）*：对比个人 14 天动态基线（7~13 天用已有均值滚动过渡），HRV/RHR 偏离 (50%) + 睡眠时长 (25%) + 肌群 DOMS/精力 (25%)。**若穿戴历史 < 7 天（冷启动期），自动降级至 Level B 并标记 `baseline_calibrating=True`**。
  - *Level B（无设备或冷启动期，主观/NLP）*：前日训练 RPE (30%) + 主观睡眠感受 (35%) + 快捷点选或 NLP 抱怨映射分 (35%)。
  - *Level C（零输入）*：静默默认绿灯不打扰；仅连续 3 天漏打卡触发一次轻量化关怀事件。
- **条件路由与红灯确定性置换策略**：
  - `Readiness ≥ 75`：绿灯，0 LLM 沿用原课。
  - `50–74`：黄灯，降载缩减组数 20%–30% 并锁 RPE ≤ 7。
  - `< 50` 或目标肌群 `DOMS ≥ 4`：红灯，将当日训练置换为 20min Zone 2 主动恢复 + 动态拉伸。**原主课调度规则**：若本周后续存在休息日，则与最近的 1 个休息日对调；若本周已无休息日或连续 ≥ 2 天红灯，则将原主课标记为 `skipped_recovery` 归档（不跨周无限堆叠），且周级宏循环统计完赛率时将 `skipped_recovery` 豁免出“连续失败触发 Deload”的惩罚计数。

### 6.5 链路四：宏循环 · 周级周期演进 (`WeeklyAdaptationGraph` — Phase 3)
- **触发事件**：`WeeklyCronTriggered`（由 PG 扫描器按小时扫描 `next_weekly_eval_at <= NOW()`，对齐用户本地时区周日夜间触发，使用 `FOR UPDATE SKIP LOCKED` 防多副本重复消费）。
- **严格数据充分性门控与抗噪平滑**：
  - 仅当同时满足 **建档运行 ≥ 14 天（避开前两周储水/肌糖原噪声）**、**周有效体重记录 ≥ 3 天** 且 **精细饮食记录率 ≥ 70%（明确剔除 `logging_precision="rough"` 粗略记餐）** 时，才允许执行自适应 TDEE 校准。
  - TDEE 反推采用 **14~21 天 EMA（指数移动平均）体重斜率**，且单次周调幅强制限幅在 **`±100~150 kcal/周`** 内，防止生理周期或水钠波动导致热量目标剧烈震荡；连续 14 天平台期微调热量/步数，长周期减脂 > 8 周高疲劳插入 1 周 Diet Break。
  - 数据稀疏或处于前 14 天冷启动期时，锁定热量目标，仅执行温和训练负荷微调。
- **训练双渐进模型**：连续达标且平均 RPE ≤ 8 自动加重 2.5%–5%；连续两周完不成（不含 `skipped_recovery`）或平均 RPE ≥ 9.5 插入 Deload Week。

---

## 7. 生产级可靠性、安全、存储与协议契约

### 7.1 数据一致性、核心表契约与并发控制（SSOT）
- **SSOT 核心业务表（PostgreSQL，通过 Alembic 管理迁移）**：
  - `user_profiles`：`user_id (PK)`、`profile_json (JSONB)`、`timezone`、`parq_confirmed`、`next_weekly_eval_at (TIMESTAMPTZ, indexed)`、`updated_at`。
  - `active_plans`：`id (PK)`、`user_id (FK, indexed)`、`plan_version (INT, 默认 1)`、`status ('draft' | 'active' | 'archived')`、`workout_plan (JSONB)`、`diet_plan (JSONB)`、`is_fallback (BOOL)`、`created_at`；**建部分唯一索引 `UNIQUE (user_id) WHERE status = 'active'`**，从数据库层面杜绝同用户多份生效计划并存。
  - `workout_logs` / `diet_logs` / `biometric_logs`：统一存 `recorded_at (TIMESTAMPTZ, UTC)` + `local_date (DATE)` + 唯一业务幂等约束（如 `diet_logs` 含 `logging_precision ('fine' | 'rough')`）。
  - `event_idempotency_logs`：`idempotency_key (PK)`、`event_type`、`processed_at`、`response_snapshot (JSONB)`。
  - `async_jobs`（轻量任务与定时队列表）：`job_id (PK)`、`job_type`、`payload (JSONB)`、`status ('pending' | 'running' | 'done' | 'failed')`、`run_after (TIMESTAMPTZ)`、`locked_at`，消费者使用 `SELECT ... FOR UPDATE SKIP LOCKED` 抢占执行，支持多副本水平扩展与重启零丢失。
  - `coach_memories`（个人长期偏好记忆表）：`id (PK)`、`user_id (FK)`、`category`（`food_preference` / `schedule_habit` / `injury_note` / `tone_preference`）、`content`、`confidence`、`updated_at`，持续沉淀非结构化个人习惯并按需注入对话上下文。
- **Checkpointer TTL**：LangGraph Checkpointer 仅存进行中的会话态；HITL 挂起超过 **24 小时** 未确认自动标记过期，定时任务清理释放空间。
- **事件幂等键规范**：
  - 穿戴同步：`biometric:{user_id}:{local_date}:{source}`（同日重复推送走 Upsert，仅指标变动超阈值才重新评估）。
  - 训练打卡：`workout_complete:{user_id}:{plan_id}:{day_index}:{local_date}`。
  - 饮食确认：`diet_confirm:{user_id}:{client_request_id}`。
- **并发写保护**：所有计划写操作强制 `UPDATE active_plans SET ..., plan_version = plan_version + 1 WHERE id = :id AND user_id = :uid AND plan_version = :ver`，影响行数为 0 时自动重试或返回 `409 Conflict`（错误码 `1009 PLAN_VERSION_CONFLICT`）。

### 7.2 鉴权、时区与 BYOK 安全红线
- **认证鉴权与防 IDOR**：
  - 正式用户接口统一校验 JWT/Session；所有访问 `thread_id`、`plan_id`、日志的接口必须在服务端强制绑定校验 `owner_user_id == current_user.id`，严禁信任前端传入的裸 `user_id`（违者返回 `1003 FORBIDDEN_RESOURCE`）。
  - 穿戴设备 Webhook 使用独立长期 `Webhook Token`（库内仅存 SHA-256 哈希，支持一键重置吊销），最小权限仅限写入当前用户的 `biometric_logs`。
- **官网匿名 Mock 沙盒隔离** **【已废弃（v3.0 改为自部署，不提供模拟演示）】**：
  - 匿名沙盒访问分配带签名的临时 `sandbox_session_id`（前缀 `sbx_`），仅允许命中 `FakeStructuredChatModel` 切面；按 IP 施加严格限流，其 Checkpointer 与临时业务数据设 **1 小时 TTL** 定期清扫，防止匿名流量写爆生产表。
- **统一本地日切点**：内部时间戳一律 UTC (`TIMESTAMPTZ`)，所有业务日边界（今日课表、剩余预算、连续漏打卡）按 `UserProfile.timezone` 换算为 `local_date (YYYY-MM-DD)`。
- **BYOK 安全、SSRF 防护与隐私最小化**：
  - **三元联动校验**：当请求传入自定义 `X-LLM-API-Key` 时，必须同时提供合法的 `X-LLM-Provider` 预设或完整的 `(X-LLM-Base-URL, X-LLM-Model)`，禁止拿外部 Key 隐式拼接服务端默认 Base URL（违者抛 `2002 INVALID_BYOK_CONFIG`）。
  - **零落盘与脱敏**：密钥仅驻留请求内存并以 `SecretStr` 封装，绝不写入数据库/Redis/日志/Langfuse Trace。
  - **纵深 SSRF 防护**：线上公共部署默认仅放行 **Provider 官方 HTTPS 域名白名单**（如 `api.openai.com`、`api.deepseek.com`、`openrouter.ai` 等）；自部署模式开启自定义 `X-LLM-Base-URL` 时，除仅放行 `https://` 外，必须在 `httpx` Transport 实际建立 TCP 连接前拦截私有/回环/链路本地 IP（`127.0.0.0/8`、`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`169.254.0.0/16`、`::1`、`fc00::/7`）并强制 **`follow_redirects=False`**，彻底阻断 DNS Rebinding 与 302 跳转绕过。
  - **健康隐私最小化（PHI/PII 脱敏）**：发往任何外部 LLM/VLM 的 Prompt 上下文仅包含匿名化生理特征（年龄、性别、身高体重、标签），严禁携带用户真实姓名、邮箱、手机号或数据库真实主键。
  - **成本与上传护栏**：服务端默认 Key 配置单用户日 Token/请求上限；图片上传限制 ≤ 5MB 且校验真实魔数。

### 7.3 统一异常码与解耦式 SSE 断线恢复协议
- **全局异常规范（统一返回 `{"code": int, "message": str, "detail"?: str}`）**：
  - **`1xxx`（请求、鉴权、限流与并发冲突）**：`1001 VALIDATION_ERROR (422)`、`1002 UNAUTHORIZED (401)`、`1003 FORBIDDEN_RESOURCE (403)`、`1004 RATE_LIMITED (429)`、`1009 PLAN_VERSION_CONFLICT (409)`、`1500 INTERNAL_ERROR (500)`。
  - **`2xxx`（模型、BYOK 与基础设施）**：`2001 LLM_NOT_CONFIGURED (500)`、`2002 INVALID_BYOK_CONFIG (400)`、`2003 SSRF_BLOCKED (400)`、`2004 UPSTREAM_LLM_ERROR (502)`。
  - **`3xxx`（领域业务与医疗安全拦截）**：`3001 MEDICAL_TRIAGE_BLOCKED (422)`、`3002 EMPTY_SAFE_EXERCISE_POOL (422)`。
- **SSE 与图执行生命周期解耦**：
  - 发起编排时，服务端立即在独立后台 Task/Worker 中推进 LangGraph 执行并将事件按序写入可重放通道（或 Checkpoint 状态），SSE 路由仅作为**只读订阅者**向前端推送。移动端切后台导致 SSE 断流时，后台图执行**不被取消**，持续推进至下一个 `interrupt()` 或 `END`；前端重连后调用 `GET /api/v1/agent/threads/{thread_id}/state`（带归属权校验）即可无缝恢复进度与 HITL 审批卡片。
- **SSE 统一事件信封**：
  ```json
  {
    "event_id": "evt_01",
    "thread_id": "thr_abc",
    "type": "node_start | node_end | validation_retry | hitl_interrupt | fallback | safety_blocked | error | done",
    "node": "head_coach_validator",
    "payload": { "message": "主教练检测到热量缺口与容量冲突，正在定向重算训练分支" },
    "timestamp": "2026-12-04T09:00:00Z"
  }
  ```

### 7.4 可观测性（Mock 切面部分已废弃）
- **显式 Mock 切面（对应 ADR-11）** **【已废弃（v3.0 改为自部署，不提供模拟演示）】**：仅当 `settings.mock_mode=True` 或合法沙盒请求显式携带 `X-Sandbox-Mode: true` 时，在 `app/core/llm.py` 返回确定性 **`FakeStructuredChatModel`**（内嵌“首轮故意违规 → Validator 拦截定向重跑 → 二轮自愈”演示剧本）。生产环境缺 Key 必须明确抛出 `2001 LLM_NOT_CONFIGURED`，严禁静默降级至 Mock。
- **可观测性与核心 SLO 指标**：集成开源 **Langfuse**（强制脱敏认证 Header、API Key 与 PII）与结构化日志，重点监控：各节点 P95 延迟、Validator 一次通过率、定向重试触发原因分布、SafeFallback 触发率、LLM 429/Timeout/解析失败率。

---

## 8. 核心交互功能规格

1. **流式编排可视化（SSE）**：前端实时渲染各专家节点流转状态、定向反思重试原因、安全熔断提示与兜底标识，直观暴露编排层工程深度。
2. **Generative UI 日历工作台**：严格按 Domain DTO 渲染周/日训练日历、营养素环形图与 `[科学依据]` 悬浮卡片（点击可查看论文标题与 DOI 链接）。
3. **Keep 风格 Web 跟练播放器**：双帧示范图节拍切换 + SVG 肌肉热力图高亮 + `Web Speech API` 中文语音口令与组间休息倒计时；每组支持微调实际重量与次数，完赛后按 `UserMode` 采集反馈并幂等落库。
4. **官网沙盒与 BYOK 面板**：内置预设角色（如“大基数膝盖痛居家新手”、“Apple Watch 增肌进阶者”、“高血压熔断演示”）与可拖拽「生理模拟器滑块」；BYOK 配置仅存浏览器 `localStorage`，通过 Header 透传。

---

## 9. 工程目录结构（与仓库严格对齐）

```text
pulse-coach/
├── docs/
│   ├── ARCHITECTURE.md          # 系统架构与工业级设计基线（本文档，v1.3）
│   └── diagrams/                # 离线纯矢量 SVG 架构图与生成脚本
├── data/                        # 确定性本地静态知识库（随仓库版本管理，启动加载入内存）
│   ├── exercises.json           # 精选 free-exercise-db 动作库（受控词表标签）
│   ├── evidence.json            # 30~50 篇权威运动科学/营养学循证条目
│   └── foods.json               # 150~300 种常见食材与中餐标准份营养表（含过敏原标签）
├── app/
│   ├── main.py                  # FastAPI 启动入口（Pulse-Coach）、CORS、异常注册与生命周期
│   ├── common/
│   │   ├── exceptions.py        # 全局异常拦截器与分层 ErrorCode（1xxx/2xxx/3xxx）
│   │   └── security.py          # JWT/沙盒鉴权、防IDOR、BYOK白名单/SSRF、Webhook Token哈希与脱敏
│   ├── core/
│   │   ├── config.py            # pydantic-settings 配置（SecretStr、mock_mode 与 VLM 预留）
│   │   ├── llm.py               # 多模型路由工厂（BYOK三元校验 + FakeStructuredChatModel 切面）
│   │   └── database.py          # PostgreSQL 异步连接池、SSOT 业务表、任务队列与 Checkpointer
│   ├── schemas/                 # Pydantic 强类型契约（Taxonomy/Tier1-3/Policy/Draft & Domain DTO）
│   ├── tools/                   # 纯代码确定性工具（跨链路安全分诊、钳位BMR、三库硬滤与汇总、算分）
│   ├── agent/                   # 核心 LangGraph 编排层
│   │   ├── state.py             # PlanGenerationState(BaseModel) 与后续闭环状态定义
│   │   ├── nodes/               # Intake / SafetyTriage / Strategy / Planners / Validator / Fallback / Hydration
│   │   └── graphs/              # 组装 4 条独立编排图（含 Send() 并行与定向重试）
│   ├── routers/                 # FastAPI HTTP / 解耦SSE / Snapshot / Webhook 路由层
│   └── mcp_server/              # 按需独立 MCP Server（B站/YouTube 教学视频检索）
├── evals/                       # 自动化对照评测脚本与 30+ 组极端高约束评测集
├── .env                         # 本地密钥（严禁提交至 Git）
├── .env.example                 # 环境变量配置模板（值留空，纳入 Git）
└── pyproject.toml               # uv 依赖与项目配置（package = false）
```

---

## 10. 分阶段开发里程碑与量化评测指标 (Eval KPIs)

### 10.1 开发分期
- **Phase 1（核心编排闭环）**：按 v1.3 重构 `schemas`（受控词表含过敏原 + `parq_confirmed`/`hip_cm`/`timezone` + 三锚定 Draft/Domain 分离）与 `state.py` → 落地 `data/exercises.json`、`data/foods.json`、`data/evidence.json` → 手写确定性工具层（跨链路安全分诊、钳位降级 BMR、三库硬过滤与内存循证检索）→ 跑通 `PlanGenerationGraph`（`Send()` 并行专家、确定性热量汇总、主教练定向重试、SafeFallback 兜底、三锚定回填、HITL）→ 实现解耦式 SSE + 状态快照接口、基础鉴权/防 IDOR 与 `FakeStructuredChatModel` 切面 → 对接前端日历与跟练播放器。
- **Phase 2（多模态饮食闭环）**：接入 VLM 多模型路由与图片上传安全校验 → 跑通精细拍照（锚定 `foods.json`）与粗略口述记餐 → 实现按本地时区扣减剩余预算、超标动态纠偏与晚餐无余量温和兜底。
- **Phase 3（事件驱动自适应 & 工程化评测）**：实现独立 Webhook Token 的 `iOS 快捷指令` 接入与前端生理 Mock 面板 → 基于 PG `SKIP LOCKED` 跑通日级微循环（含公共安全预检、14 天冷启动降级、红灯置换）与周级宏循环（含 14 天门控、EMA 抗噪限幅、`plan_version` 乐观锁）→ 补齐按需视频 MCP Server → 集成开源 **Langfuse**（带密钥与 PII 脱敏）→ 完成自动化对照评测报告。

### 10.2 简历与开源量化评测指标 (`evals/`)
构建 30+ 组极端高约束、高危与对抗测试画像（含医疗红线用例、Prompt 注入绕过用例、大基数多伤病稀缺器材用例、重度过敏原用例、跨领域冲突用例），对比「纯 Prompt 直出」与「Pulse-Coach 多层编排」：
- **医疗高危分诊拦截召回率（含 Prompt 注入对抗）**：目标 **`100%`**
- **硬约束违规率（器材 / 伤病 / 大基数高冲击 / 食物过敏原）**：目标降至 **`0%`**
- **循证文献伪造率（幻觉 DOI / 不存在结论）**：目标降至 **`0%`**
- **热量与宏量营养素计算误差（三锚定代码精算）**：控制在 **`±5%`** 以内（单餐汇总误差 **`0%`**）
- **重试耗尽兜底可用率（异常与空池用例不崩溃率）**：目标 **`100%`**
- **并行编排延迟收益 & 冷热分层 Token 节省率**：量化记录实测降幅与 0-Token 拦截比例
