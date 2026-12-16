"""add_table_and_column_comments_drop_unused_weekly_eval

- 为全部业务表与字段补充中文注释（内容与 app/core/models.py 中的 comment 保持一致）；
- 删除从未被使用的 user_profiles.next_weekly_eval_at 及其部分索引
  （周复盘改由进程内调度器按触发点驱动，不再扫描该字段）。

LangGraph 的 checkpoint* 表由 AsyncPostgresSaver.setup() 在服务启动时创建，
其注释在 app/core/database.py 中于 setup() 之后写入。

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-16 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0009"
down_revision: str | Sequence[str] | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COMMENTS: dict[str, dict] = {'active_plans': {'table': '训练与饮食计划：每个用户同时最多一条 status=active；周课表模板只在方案确认生效或周复盘采纳时改变，日级调课见 '
                           'daily_session_overrides',
                  'columns': {'id': '计划 ID',
                              'user_id': '所属用户 ID（关联 users.id）',
                              'thread_id': '生成该计划的会话 ID（对应 thread_runs.thread_id）',
                              'status': '状态：draft 草稿 / active 生效中 / archived 已归档',
                              'plan_version': '乐观锁版本号：每次修改计划加 1，防止并发写入互相覆盖',
                              'is_fallback': '是否为模型多次审核未通过后启用的确定性安全兜底方案',
                              'goal_policy': '目标策略 JSON（热量缺口或盈余、蛋白系数、训练侧重等，由确定性代码生成）',
                              'workout_plan': '周训练课表模板 JSON（按星期几组织，含每个动作的组次与目标重量）',
                              'diet_plan': '饮食方案 JSON（每日热量与三大营养素目标、示例餐单）',
                              'bmr': '基础代谢率 kcal/天（确定性公式计算）',
                              'tdee_target': '每日热量目标 kcal（周复盘采纳后可能被校准）',
                              'created_at': '创建时间（UTC）',
                              'updated_at': '最后更新时间（UTC）'}},
 'async_jobs': {'table': '后台任务队列（Outbox）：业务写入时在同一事务内入队，进程内 Worker 用 FOR UPDATE SKIP LOCKED '
                         '领取执行；用于同步训练本、日历、置顶、云文档和主动推送',
                'columns': {'job_id': '任务 ID',
                            'job_type': '任务类型，如 workbook_sync_plan / calendar_sync_plan / '
                                        'pin_refresh / proactive_morning_checkin',
                            'dedupe_key': '去重键：同一实体的多次变更合并为一个待执行任务',
                            'payload': '实体引用 JSON（只存 ID，执行时再读取最新数据）',
                            'status': '状态：pending 待执行 / running 执行中 / done 完成 / failed 重试耗尽',
                            'attempts': '已失败次数',
                            'run_after': '最早可执行时间（失败后按指数退避推迟）',
                            'locked_at': '被领取的时间；超时未完成视为进程崩溃遗留，会被重新领取',
                            'last_error': '最近一次失败原因（已脱敏并截断）',
                            'created_at': '创建时间（UTC）'}},
 'biometric_logs': {'table': '身体状态记录：每个用户每天每个来源一条（同日重复上报会覆盖），用于准备度评估与体重趋势',
                    'columns': {'id': '记录 ID',
                                'user_id': '所属用户 ID（关联 users.id）',
                                'local_date': '用户当地日期（按 user_profiles.timezone 换算）',
                                'source': '数据来源：apple_watch 穿戴设备或快捷指令 / manual_checkin '
                                          '手动打卡或晨间签到 / nlp_inferred 从聊天内容推断',
                                'weight_kg': '体重 kg',
                                'sleep_hours': '睡眠时长（小时）',
                                'rhr': '静息心率（次/分）',
                                'hrv': '心率变异性 HRV（毫秒）',
                                'doms_json': '延迟性肌肉酸痛 JSON（肌群 → 酸痛等级）',
                                'readiness_score': '当日准备度 0–100：≥75 绿灯 / 50–74 黄灯 / <50 红灯',
                                'recorded_at': '记录写入时间（UTC）'}},
 'chat_turns': {'table': '自由对话记录：每条最多 2000 字，每个用户只保留最近 50 条',
                'columns': {'id': '消息 ID',
                            'user_id': '所属用户 ID（关联 users.id）',
                            'role': '发言方：user 用户 / assistant 教练',
                            'content': '消息内容',
                            'created_at': '创建时间（UTC）'}},
 'coach_memories': {'table': '教练长期记忆：用户说「记住……」时保存，在自由对话与重新生成计划时作为参考（软约束）',
                    'columns': {'id': '记忆 ID',
                                'user_id': '所属用户 ID（关联 users.id）',
                                'category': '类别：food_preference 饮食偏好 / schedule_habit 作息习惯 / '
                                            'injury_note 伤病备注 / tone_preference 沟通偏好 / general '
                                            '其他',
                                'content': '记忆内容（用户原话）',
                                'confidence': '置信度：high / medium / baseline，影响注入上下文时的排序',
                                'updated_at': '最后更新时间（UTC）'}},
 'daily_session_overrides': {'table': '按日期的调课覆盖：只影响某一天的课表，不改周模板；来源包括准备度自动降载、用户按钮选择、周复盘减载周、当天改期',
                             'columns': {'id': '覆盖记录 ID',
                                         'user_id': '所属用户 ID（关联 users.id）',
                                         'local_date': '被覆盖的用户当地日期',
                                         'plan_id': '所属计划 ID（计划删除时一并删除；换了新计划后旧覆盖自动失效）',
                                         'plan_version': '写入或重算时的计划版本',
                                         'mode': '覆盖方式：deload 降载 / active_recovery 主动恢复 / keep '
                                                 '保持原计划',
                                         'original_day': '周模板中当天的原始课表 JSON（所有重算都以它为基准）',
                                         'adjusted_day': '调整后的当天课表 JSON',
                                         'start_time': '当天改期后的训练开始时间 HH:MM；为空则使用偏好训练时间',
                                         'source': '来源：readiness_auto 自动评估 / morning_checkin '
                                                   '晨间签到 / readiness_button 用户选择 / '
                                                   'weekly_deload 周复盘减载 / calendar_reschedule '
                                                   '当天改期',
                                         'created_at': '创建时间（UTC）',
                                         'updated_at': '最后更新时间（UTC）'}},
 'diet_logs': {'table': '饮食入账记录：每餐一条，营养数字一律由服务端按 data/foods.json 重新计算',
               'columns': {'id': '记录 ID',
                           'user_id': '所属用户 ID（关联 users.id）',
                           'local_date': '用户当地日期（按 user_profiles.timezone 换算）',
                           'meal_type': '餐次：breakfast 早餐 / lunch 午餐 / dinner 晚餐 / snack 加餐',
                           'logging_precision': '记录精度：fine 精记（拍照识别并查表）/ rough '
                                                '粗记（文字估算）；周复盘按精记比例决定是否校准热量',
                           'calories': '热量 kcal',
                           'protein_g': '蛋白质 g',
                           'carbs_g': '碳水化合物 g',
                           'fat_g': '脂肪 g',
                           'foods_json': '食物明细 JSON（food_id、克重、烹饪方式等）',
                           'client_request_id': '入账幂等键（飞书侧为预览卡片的 message_id），防止重复入账',
                           'recorded_at': '记录写入时间（UTC）'}},
 'event_idempotency_logs': {'table': '通用幂等与轻量状态表，按 key 前缀区分用途：feishu_msg: 消息去重 / '
                                     'feishu_card_action: 按钮防重复 / proactive: 主动消息冷却 / '
                                     'feishu_onboarding_draft: 建档草稿 / feishu_*_preview: 预览缓存 / '
                                     'safety_blocked_day: 当日安全熔断标记 等',
                            'columns': {'idempotency_key': '幂等键（前缀表示用途，例如 '
                                                           'feishu_msg:{message_id}）',
                                        'event_type': '事件类型',
                                        'response_snapshot': '处理结果或状态快照 JSON',
                                        'processed_at': '处理时间（UTC）'}},
 'feishu_workbooks': {'table': '用户的飞书多维表格「训练本」登记信息与分步初始化进度',
                      'columns': {'user_id': '用户 ID（主键，关联 users.id）',
                                  'app_token': '多维表格 app_token',
                                  'url': '训练本访问链接',
                                  'table_ids': '各数据表 ID 与初始化进度标记 '
                                               'JSON（训练日志/身体数据/饮食记录、视图、协作者、就绪卡片）',
                                  'schema_version': '训练本字段结构版本',
                                  'created_at': '创建时间（UTC）',
                                  'updated_at': '最后更新时间（UTC）'}},
 'projection_map': {'table': '投影映射：数据库实体与飞书侧对象（多维表格行、日程、置顶消息、云文档）的对应关系，保证重复同步不产生重复数据；也用于记录飞书能力不可用的降级标记',
                    'columns': {'id': '映射 ID',
                                'user_id': '所属用户 ID（关联 users.id）',
                                'entity_type': '实体类型，如 workout_row / diet_log / calendar_event '
                                               '/ weekly_plan / capability',
                                'entity_id': '实体 ID，如 2026-12-16:1 表示某天第 1 个动作',
                                'target': '投影目标，如 bitable_workout / feishu_calendar_event / '
                                          'feishu_pin / feishu_capability',
                                'target_id': '飞书侧 ID（record_id / event_id / message_id / '
                                             'document_id），或 unavailable 等标记',
                                'updated_at': '最后更新时间（UTC）'}},
 'thread_runs': {'table': '计划生成会话：记录归属（防止越权访问）、状态与过期时间；编排图的中间状态保存在 LangGraph 的 checkpoint* 表中',
                 'columns': {'thread_id': '会话 ID（同时作为 LangGraph checkpoint 的 thread_id）',
                             'owner_user_id': '会话所属用户（每次访问都强制校验）',
                             'status': '状态：running 运行中 / needs_input 待补充信息 / safety_blocked '
                                       '安全熔断 / awaiting_approval 等待确认 / completed 完成 / expired '
                                       '过期 / failed 失败',
                             'plan_version': '确认生效时使用的乐观锁期望版本',
                             'expires_at': '会话过期时间（默认创建后 24 小时）',
                             'created_at': '创建时间（UTC）',
                             'updated_at': '最后更新时间（UTC）'}},
 'user_profiles': {'table': '用户画像：完整画像存于 profile_json，常用字段冗余为独立列便于查询；与 users 一对一',
                   'columns': {'user_id': '用户 ID（主键，关联 users.id）',
                               'profile_json': '完整用户画像 JSON（体格、目标、器械、伤病、PAR-Q 筛查结果、偏好训练时间等）',
                               'timezone': 'IANA 时区，如 Asia/Shanghai；系统中所有「今天」都按它计算',
                               'parq_confirmed': '是否已显式完成 PAR-Q+ 运动安全筛查',
                               'goal': '训练目标（冗余列）：fat_loss 减脂 / weight_loss 减重 / hypertrophy '
                                       '增肌 / recomposition 体态重组 / strength 力量 / '
                                       'endurance_longevity 体能与长寿',
                               'updated_at': '最后更新时间（UTC）'}},
 'users': {'table': '用户主表：每个使用者一行。飞书用户 ID 形如 feishu_{open_id}；HTTP 调试接口的用户 ID 为签发 Bearer '
                    '令牌时指定的 ID',
           'columns': {'id': '用户 ID',
                       'webhook_token_hash': '外部设备上报（如 iPhone 快捷指令）所用 Webhook 令牌的 SHA-256 '
                                             '哈希，明文不落库',
                       'created_at': '创建时间（UTC）'}},
 'workout_logs': {'table': '训练打卡记录：每个用户每个计划每天一条，来源为卡片「练完了 / 今天没练」或训练本回读，两者会合并',
                  'columns': {'id': '记录 ID',
                              'user_id': '所属用户 ID（关联 users.id）',
                              'plan_id': '关联计划 ID（计划删除时置空）',
                              'day_index': '星期几：1=周一 … 7=周日',
                              'local_date': '用户当地日期（按 user_profiles.timezone 换算）',
                              'status': '状态：completed 已完成 / adjusted 调整后完成 / skipped_recovery '
                                        '红灯恢复豁免 / skipped 未训练',
                              'rpe_score': '主观用力程度 RPE（1–10），周级渐进判断依据之一',
                              'sets_detail': '各动作完成明细 JSON（动作 ID、组数、每组最少次数、重量、是否达标），供周级渐进使用',
                              'recorded_at': '记录写入时间（UTC）'}},
 'alembic_version': {'table': 'Alembic 迁移版本记录：保存数据库当前所处的迁移版本号（由 alembic 自动维护，勿手动修改）',
                     'columns': {'version_num': '当前迁移版本号'}}}


def _quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _apply_comments(clear: bool) -> None:
    for table, spec in COMMENTS.items():
        table_comment = "NULL" if clear else _quote(spec["table"])
        op.execute(f'COMMENT ON TABLE "{table}" IS {table_comment}')
        for column, comment in spec["columns"].items():
            col_comment = "NULL" if clear or not comment else _quote(comment)
            op.execute(f'COMMENT ON COLUMN "{table}"."{column}" IS {col_comment}')


def upgrade() -> None:
    op.drop_index("idx_profiles_weekly_eval", table_name="user_profiles")
    op.drop_column("user_profiles", "next_weekly_eval_at")
    _apply_comments(clear=False)


def downgrade() -> None:
    _apply_comments(clear=True)
    op.add_column(
        "user_profiles",
        sa.Column("next_weekly_eval_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "idx_profiles_weekly_eval",
        "user_profiles",
        ["next_weekly_eval_at"],
        postgresql_where=sa.text("next_weekly_eval_at IS NOT NULL"),
    )
