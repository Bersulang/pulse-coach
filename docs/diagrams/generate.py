#!/usr/bin/env python3
"""
Pulse-Coach 工业级矢量架构图生成器 (Zero-Dependency Pure SVG Design System)

设计原则：
- 面向人、可读性第一：极简精炼文案 + 单屏黄金比例 (1400px 宽)，5 秒抓核心
- Figma / Stripe / Vercel 风格：点阵画布、高对比留白卡片、柔和投影、4px 语义色条、白底胶囊标签
- 精确坐标与圆角正交连线：零文字压线、零生命线穿字、零冗余留白、零自动布局错位
- 100% 离线纯矢量 SVG：原生支持 GitHub README 高清缩放与 Figma/VS Code 直接编辑

运行方式：
    python docs/diagrams/generate.py
"""

from __future__ import annotations

from html import escape
from pathlib import Path

OUT_DIR = Path(__file__).resolve().parent

FONT_FAMILY = "'Inter', 'PingFang SC', 'Microsoft YaHei UI', 'Microsoft YaHei', -apple-system, BlinkMacSystemFont, sans-serif"

THEMES = {
    "orange": {
        "accent": "#EA580C",
        "soft": "#FFF7ED",
        "band": "#FFFBF5",
        "border": "#FDBA74",
        "text": "#9A3412",
        "pill_bg": "#FFEDD5",
    },
    "blue": {
        "accent": "#2563EB",
        "soft": "#EFF6FF",
        "band": "#F5F9FF",
        "border": "#93C5FD",
        "text": "#1E40AF",
        "pill_bg": "#DBEAFE",
    },
    "purple": {
        "accent": "#7C3AED",
        "soft": "#F5F3FF",
        "band": "#FAF7FF",
        "border": "#C4B5FD",
        "text": "#5B21B6",
        "pill_bg": "#EDE9FE",
    },
    "red": {
        "accent": "#DC2626",
        "soft": "#FEF2F2",
        "band": "#FFF5F5",
        "border": "#FCA5A5",
        "text": "#991B1B",
        "pill_bg": "#FEE2E2",
    },
    "green": {
        "accent": "#059669",
        "soft": "#ECFDF5",
        "band": "#F2FDF8",
        "border": "#6EE7B7",
        "text": "#065F46",
        "pill_bg": "#D1FAE5",
    },
    "amber": {
        "accent": "#D97706",
        "soft": "#FFFBEB",
        "band": "#FFFDF2",
        "border": "#FCD34D",
        "text": "#92400E",
        "pill_bg": "#FEF3C7",
    },
    "slate": {
        "accent": "#475569",
        "soft": "#F8FAFC",
        "band": "#F1F5F9",
        "border": "#CBD5E1",
        "text": "#334155",
        "pill_bg": "#E2E8F0",
    },
}


def est_width(text: str, font_size: float) -> float:
    """估算中英文混排像素宽度，确保胶囊标签与卡片绝不截断。"""
    w = 0.0
    for ch in text:
        code = ord(ch)
        if code > 0x2E7F:  # CJK 及全角符号
            w += font_size * 1.04
        elif ch.isupper():
            w += font_size * 0.66
        elif ch in " ilI1.,:;!|'\"()[]/":
            w += font_size * 0.38
        elif ch in "mwMW@#%&":
            w += font_size * 0.80
        else:
            w += font_size * 0.56
    return w


class SvgCanvas:
    def __init__(self, width: int, height: int):
        self.width = width
        self.height = height
        self.elements: list[str] = []

    def add(self, svg_str: str) -> None:
        self.elements.append(svg_str)

    def render(self) -> str:
        markers = []
        for name, t in THEMES.items():
            markers.append(
                f'<marker id="arrow-{name}" viewBox="0 0 10 10" refX="8.5" refY="5" '
                f'markerWidth="7" markerHeight="7" orient="auto-start-reverse">'
                f'<path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="{t["accent"]}" />'
                f"</marker>"
            )

        defs = f"""<defs>
  <pattern id="dot-grid" width="24" height="24" patternUnits="userSpaceOnUse">
    <circle cx="2" cy="2" r="1" fill="#CBD5E1" opacity="0.52" />
  </pattern>
  <filter id="card-shadow" x="-8%" y="-8%" width="116%" height="122%">
    <feDropShadow dx="0" dy="2" stdDeviation="4" flood-color="#0F172A" flood-opacity="0.055" />
  </filter>
  <filter id="pill-shadow" x="-10%" y="-20%" width="120%" height="145%">
    <feDropShadow dx="0" dy="1" stdDeviation="2" flood-color="#0F172A" flood-opacity="0.065" />
  </filter>
  {"".join(markers)}
</defs>"""

        bg = (
            f'<rect width="{self.width}" height="{self.height}" fill="#F8FAFC" rx="16" />'
            f'<rect width="{self.width}" height="{self.height}" fill="url(#dot-grid)" rx="16" />'
            f'<rect x="0.75" y="0.75" width="{self.width - 1.5}" height="{self.height - 1.5}" '
            f'fill="none" stroke="#E2E8F0" stroke-width="1.5" rx="16" />'
        )

        body = "\n  ".join(self.elements)
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" '
            f'viewBox="0 0 {self.width} {self.height}" '
            f'width="{self.width}" height="{self.height}" '
            f'style="font-family: {FONT_FAMILY};">\n'
            f"  {defs}\n"
            f"  {bg}\n"
            f"  {body}\n"
            f"</svg>\n"
        )

    # ------------------------------------------------------------------
    # 高级 UI 组件
    # ------------------------------------------------------------------
    def header(
        self,
        eyebrow: str,
        title: str,
        subtitle: str,
        legend: list[tuple[str, str]],
    ) -> None:
        self.add(
            f'<rect x="1" y="1" width="{self.width - 2}" height="94" fill="#FFFFFF" '
            f'rx="15" opacity="0.98" />'
        )
        self.add(
            f'<line x1="0" y1="95" x2="{self.width}" y2="95" stroke="#E2E8F0" stroke-width="1.2" />'
        )

        # Eyebrow
        ew = est_width(eyebrow, 10.5) + 20
        self.add(
            f'<rect x="36" y="14" width="{ew:.0f}" height="20" rx="10" fill="#EFF6FF" stroke="#BFDBFE" stroke-width="1" />'
        )
        self.add(
            f'<text x="{36 + ew / 2:.1f}" y="27.5" text-anchor="middle" font-size="10.5" '
            f'font-weight="700" fill="#1D4ED8" letter-spacing="0.4">{escape(eyebrow)}</text>'
        )

        # 主标题 + 精简副标题
        self.add(
            f'<text x="36" y="57" font-size="21" font-weight="800" fill="#0F172A">{escape(title)}</text>'
        )
        self.add(
            f'<text x="36" y="79" font-size="12" font-weight="500" fill="#64748B">{escape(subtitle)}</text>'
        )

        # 右上角对称图例胶囊 (左右内边距严格相等 14px)
        gap = 14.0
        items = []
        content_w = 0.0
        for idx, (label, theme_key) in enumerate(legend):
            iw = 16.0 + est_width(label, 11.5)
            items.append((label, theme_key, iw))
            content_w += iw + (gap if idx > 0 else 0.0)
        pill_w = content_w + 28.0
        pill_x = self.width - 36.0 - pill_w
        self.add(
            f'<rect x="{pill_x:.1f}" y="13" width="{pill_w:.1f}" height="28" rx="14" '
            f'fill="#F8FAFC" stroke="#E2E8F0" stroke-width="1" />'
        )
        cx = pill_x + 14.0
        for label, theme_key, iw in items:
            t = THEMES[theme_key]
            self.add(
                f'<circle cx="{cx + 5:.1f}" cy="27" r="4.8" fill="{t["soft"]}" stroke="{t["accent"]}" stroke-width="2" />'
            )
            self.add(
                f'<text x="{cx + 15:.1f}" y="31" font-size="11.5" font-weight="600" fill="#334155">{escape(label)}</text>'
            )
            cx += iw + gap

    def band(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        title: str,
        theme: str,
        badge: str | None = None,
        dashed: bool = False,
    ) -> None:
        t = THEMES[theme]
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        self.add(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" '
            f'fill="{t["band"]}" stroke="{t["border"]}" stroke-width="1.5"{dash} />'
        )
        tx = x + 14
        if badge:
            bw = est_width(badge, 10.5) + 16
            self.add(
                f'<rect x="{tx}" y="{y + 10}" width="{bw:.0f}" height="20" rx="6" '
                f'fill="{t["accent"]}" />'
            )
            self.add(
                f'<text x="{tx + bw / 2:.1f}" y="{y + 23.5}" text-anchor="middle" '
                f'font-size="10.5" font-weight="700" fill="#FFFFFF">{escape(badge)}</text>'
            )
            tx += bw + 10
        self.add(
            f'<text x="{tx}" y="{y + 24}" font-size="13.5" font-weight="700" fill="{t["text"]}">{escape(title)}</text>'
        )

    def card(
        self,
        x: float,
        y: float,
        w: float,
        h: float,
        title: str,
        lines: list[str],
        theme: str,
        tag: str | None = None,
        step: str | None = None,
        dashed: bool = False,
        tint_bg: bool = False,
        line_gap: float = 18.5,
    ) -> None:
        t = THEMES[theme]
        bg = t["soft"] if tint_bg else "#FFFFFF"
        dash = ' stroke-dasharray="5 4"' if dashed else ""
        self.add(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="10" '
            f'fill="{bg}" stroke="{t["border"]}" stroke-width="1.5"{dash} filter="url(#card-shadow)" />'
        )
        self.add(
            f'<rect x="{x + 1}" y="{y + 8}" width="4" height="{h - 16}" rx="2" fill="{t["accent"]}" />'
        )

        tx = x + 16
        title_y = y + 25
        if step:
            self.add(
                f'<circle cx="{tx + 9}" cy="{title_y - 4.5}" r="10" fill="{t["pill_bg"]}" />'
            )
            self.add(
                f'<text x="{tx + 9}" y="{title_y - 1}" text-anchor="middle" '
                f'font-size="10.5" font-weight="800" fill="{t["accent"]}">{escape(step)}</text>'
            )
            tx += 26

        self.add(
            f'<text x="{tx}" y="{title_y}" font-size="13.5" font-weight="700" fill="#0F172A">{escape(title)}</text>'
        )

        if tag:
            tw = est_width(tag, 10) + 14
            px = x + w - tw - 10
            self.add(
                f'<rect x="{px:.1f}" y="{y + 11}" width="{tw:.1f}" height="19" rx="9.5" '
                f'fill="{t["pill_bg"]}" />'
            )
            self.add(
                f'<text x="{px + tw / 2:.1f}" y="{y + 23.8}" text-anchor="middle" '
                f'font-size="10" font-weight="700" fill="{t["text"]}">{escape(tag)}</text>'
            )

        ly = y + 43
        for line in lines:
            line_w = est_width(line, 11.5)
            if 16 + line_w + 10 > w:
                raise ValueError(
                    f"Card '{title}' horizontal overflow: line '{line}' needs {16 + line_w + 10:.1f}px > w={w}"
                )
            self.add(
                f'<text x="{x + 16}" y="{ly}" font-size="11.5" font-weight="500" fill="#475569">{escape(line)}</text>'
            )
            ly += line_gap

        if lines:
            last_baseline = y + 43 + (len(lines) - 1) * line_gap
            bottom_gap = (y + h) - last_baseline
            if bottom_gap < 15.0:
                raise ValueError(
                    f"Card '{title}' bottom overflow/cramped: bottom_gap={bottom_gap:.1f}px < 15px (h={h}, lines={len(lines)})"
                )

    def pill_label(
        self,
        cx: float,
        cy: float,
        text: str,
        theme: str = "slate",
        font_size: float = 11,
    ) -> None:
        t = THEMES[theme]
        lines = text.split("\n")
        max_w = max(est_width(ln, font_size) for ln in lines)
        pw = max_w + 18
        ph = 21 if len(lines) == 1 else (16 * len(lines) + 8)
        self.add(
            f'<rect x="{cx - pw / 2:.1f}" y="{cy - ph / 2:.1f}" width="{pw:.1f}" height="{ph:.1f}" '
            f'rx="{min(10, ph / 2):.1f}" fill="#FFFFFF" stroke="{t["border"]}" stroke-width="1.2" '
            f'filter="url(#pill-shadow)" />'
        )
        if len(lines) == 1:
            self.add(
                f'<text x="{cx:.1f}" y="{cy + 3.8:.1f}" text-anchor="middle" '
                f'font-size="{font_size}" font-weight="600" fill="{t["text"]}">{escape(lines[0])}</text>'
            )
        else:
            start_y = cy - (len(lines) - 1) * 7.5 + 3.5
            for idx, ln in enumerate(lines):
                self.add(
                    f'<text x="{cx:.1f}" y="{start_y + idx * 15:.1f}" text-anchor="middle" '
                    f'font-size="{font_size}" font-weight="600" fill="{t["text"]}">{escape(ln)}</text>'
                )

    def arrow(
        self,
        pts: list[tuple[float, float]],
        theme: str = "slate",
        label: str | None = None,
        label_xy: tuple[float, float] | None = None,
        dashed: bool = False,
        stroke_width: float = 2.0,
        r: float = 10.0,
    ) -> None:
        t = THEMES[theme]
        if len(pts) < 2:
            return
        d_parts = [f"M {pts[0][0]:.1f} {pts[0][1]:.1f}"]
        for i in range(1, len(pts) - 1):
            p0, p1, p2 = pts[i - 1], pts[i], pts[i + 1]
            v1x, v1y = p1[0] - p0[0], p1[1] - p0[1]
            v2x, v2y = p2[0] - p1[0], p2[1] - p1[1]
            l1 = (v1x**2 + v1y**2) ** 0.5
            l2 = (v2x**2 + v2y**2) ** 0.5
            rr = min(r, l1 / 2, l2 / 2)
            if rr > 0.5:
                a_x = p1[0] - v1x / l1 * rr
                a_y = p1[1] - v1y / l1 * rr
                b_x = p1[0] + v2x / l2 * rr
                b_y = p1[1] + v2y / l2 * rr
                d_parts.append(f"L {a_x:.1f} {a_y:.1f}")
                d_parts.append(f"Q {p1[0]:.1f} {p1[1]:.1f} {b_x:.1f} {b_y:.1f}")
            else:
                d_parts.append(f"L {p1[0]:.1f} {p1[1]:.1f}")
        d_parts.append(f"L {pts[-1][0]:.1f} {pts[-1][1]:.1f}")
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        self.add(
            f'<path d="{" ".join(d_parts)}" fill="none" stroke="{t["accent"]}" '
            f'stroke-width="{stroke_width}" stroke-linecap="round" stroke-linejoin="round"{dash} '
            f'marker-end="url(#arrow-{theme})" />'
        )
        if label:
            if label_xy is None:
                mid = len(pts) // 2
                lx = (pts[mid - 1][0] + pts[mid][0]) / 2
                ly = (pts[mid - 1][1] + pts[mid][1]) / 2
            else:
                lx, ly = label_xy
            self.pill_label(lx, ly, label, theme=theme)


# ==============================================================================
# 图 1：系统全景分层架构图 (1400 x 925 · 精简高可读，卡片充裕留白)
# ==============================================================================
def build_01_architecture() -> str:
    svg = SvgCanvas(1400, 925)
    svg.header(
        eyebrow="01 · ARCHITECTURE OVERVIEW (v1.3)",
        title="Pulse-Coach 系统全景分层架构",
        subtitle="冷热分层 (0-Token 哨兵) · 跨链路医疗熔断 · 三锚定零幻觉 · PostgreSQL SSOT",
        legend=[
            ("交互 / HITL", "orange"),
            ("确定性代码", "blue"),
            ("LLM / VLM", "purple"),
            ("风控兜底", "red"),
            ("数据底座", "slate"),
        ],
    )

    lx = 36
    lw = 1084
    bh = 126  # 每层容器高度
    ch = 76   # 每张卡片高度 (line1=43, line2=60, 底部留白 16px，绝不压边)
    gap = 38

    # L1
    y1 = 112
    svg.band(lx, y1, lw, bh, "前端交互层  (Next.js + Tailwind · Mobile-First)", "orange", badge="L1")
    w4 = (lw - 28 - 16 * 3) / 4
    l1_cards = [
        ("建档 & 日历工作台", ["Tier 1 含 PAR-Q 显式确认", "Generative UI · DOI 浮卡"], "HITL"),
        ("Keep 风格跟练播放器", ["双帧动图 + SVG 肌群热力图", "语音口令 · 完赛 RPE 打卡"], "Web"),
        ("拍照 / 口述记餐", ["VLM 滑块微调 · 幂等确认", "新手 1 秒粗略快记"], "多模态"),
        ("Mock 沙盒 & BYOK", ["显式沙盒零成本自愈演示", "本地密钥请求头透传"], "BYOK"),
    ]
    for i, (t, lines, tag) in enumerate(l1_cards):
        svg.card(lx + 14 + i * (w4 + 16), y1 + 38, w4, ch, t, lines, "orange", tag=tag, line_gap=17.0)

    # L2
    y2 = y1 + bh + gap
    svg.band(lx, y2, lw, bh, "网关与事件哨兵层  (FastAPI + Always-On Sentinel)", "blue", badge="L2")
    w3 = (lw - 28 - 16 * 2) / 3
    l2_cards = [
        ("HTTP / 解耦 SSE & BYOK", ["鉴权防 IDOR · SSRF 白名单", "后台 Task 与 SSE 订阅解耦"], "网关"),
        ("穿戴 Webhook & 幂等", ["独立 Token 哈希 · 幂等去重", "Apple Health / export.xml"], "鉴权"),
        ("跨链路安全 & 阈值哨兵", ["原文高危词预检 · 常规 0 Token", "越界才发领域事件唤醒图"], "0 Token"),
    ]
    for i, (t, lines, tag) in enumerate(l2_cards):
        svg.card(lx + 14 + i * (w3 + 16), y2 + 38, w3, ch, t, lines, "blue", tag=tag, line_gap=17.0)

    # L3
    y3 = y2 + bh + gap
    svg.band(lx, y3, lw, bh, "智能体编排层  (LangGraph 四大解耦流水线)", "purple", badge="L3")
    l3_cards = [
        ("主规划生成图", ["PlanGenerationGraph", "并行专家 + 冲突仲裁 + HITL"], "Phase 1"),
        ("多模态记餐链路", ["VisionDietPipeline", "VLM 拆解 + 查表 + 超标救场"], "Phase 2"),
        ("日级自适应微循环", ["DailyAutoregulation", "Readiness → 绿 / 黄 / 红"], "Phase 3"),
        ("周级周期宏循环", ["WeeklyAdaptation", "双渐进 / Deload / 调 TDEE"], "Phase 3"),
    ]
    for i, (t, lines, tag) in enumerate(l3_cards):
        svg.card(lx + 14 + i * (w4 + 16), y3 + 38, w4, ch, t, lines, "purple", tag=tag, line_gap=17.0)

    # L4
    y4 = y3 + bh + gap
    svg.band(lx, y4, lw, bh, "确定性工具与三锚定层  (代码驯服模型 · 0 幻觉)", "blue", badge="L4")
    l4_cards = [
        ("BMR/TDEE 降级钳位", ["体脂 → 围度 → Mifflin 降级", "BMR 源头钳位 + 置信度"], "0 Token", False),
        ("动作与食物硬过滤", ["器材/伤病/冲击/过敏原硬滤", "0% 违规 · 0% 过敏原泄露"], "三锚定", False),
        ("内存循证检索", ["ISSN/ACSM + 精选 JSON", "0 Embedding · 兼容 BYOK"], "0 伪造", False),
        ("营养精算 & 视频 MCP", ["food_id 代码精算热量宏量", "教学视频仅主动追问触发"], "按需 MCP", True),
    ]
    for i, (t, lines, tag, is_dashed) in enumerate(l4_cards):
        svg.card(lx + 14 + i * (w4 + 16), y4 + 38, w4, ch, t, lines, "blue", tag=tag, dashed=is_dashed, line_gap=17.0)

    # L5
    y5 = y4 + bh + gap
    svg.band(lx, y5, lw, bh, "长期记忆与数据底座  (PostgreSQL SSOT + 静态库)", "slate", badge="L5")
    l5_cards = [
        ("PostgreSQL SSOT 业务表", ["9 表 · 单生效索引 · 乐观锁", "幂等表 · SKIP LOCKED 队列"], "持久化"),
        ("只读内存静态库 (JSON)", ["exercises / foods / evidence", "启动强校验 · 0 外部依赖"], "知识库"),
        ("PG Checkpointer (TTL)", ["白名单序列化 · 24h/1h TTL", "断点续传 · 重启零丢失"], "状态机"),
    ]
    for i, (t, lines, tag) in enumerate(l5_cards):
        svg.card(lx + 14 + i * (w3 + 16), y5 + 38, w3, ch, t, lines, "slate", tag=tag, line_gap=17.0)

    # 层间主干箭头
    svg.arrow([(375, y1 + bh), (375, y2)], "orange", label="REST / 图像 / BYOK / Webhook", label_xy=(375, y1 + bh + gap / 2))
    svg.arrow([(775, y2), (775, y1 + bh)], "orange", label="SSE 进度流 & HITL 审批卡片", label_xy=(775, y1 + bh + gap / 2), dashed=True)

    svg.arrow([(375, y2 + bh), (375, y3)], "purple", label="热路径：越界事件按需唤醒", label_xy=(375, y2 + bh + gap / 2), stroke_width=2.4)
    svg.arrow([(775, y3), (775, y2 + bh)], "orange", label="节点状态 & interrupt() 挂起", label_xy=(775, y2 + bh + gap / 2), dashed=True)

    svg.arrow([(578, y3 + bh), (578, y4)], "blue", label="确定性工具 · 三锚定校验 · 按需 MCP", label_xy=(578, y3 + bh + gap / 2))
    svg.arrow([(578, y4 + bh), (578, y5)], "slate", label="内存硬滤 · 乐观锁事务 · Checkpointer", label_xy=(578, y4 + bh + gap / 2))

    # 右侧双轨旁路 (与 L2 / L3 顶部严丝合缝对齐)
    rx = 1146
    rw = 200
    svg.band(rx, y2, rw, 126, "冷热分层旁路", "blue", badge="0 Token")
    svg.card(
        rx + 12, y2 + 38, rw - 24, 76,
        "常规信号直写",
        ["打卡 / 正常遥测跳过 LLM", "L2 哨兵直接落库 L5"],
        "blue", tint_bg=True, line_gap=17.0,
    )
    svg.arrow([(lx + lw, y2 + 63), (rx, y2 + 63)], "blue", stroke_width=2.4)
    svg.arrow([(rx + rw, y2 + 78), (1368, y2 + 78), (1368, y5 + 88), (lx + lw, y5 + 88)], "blue", stroke_width=2.4)

    svg.band(rx, y3, rw, 148, "风控与兜底", "red", badge="护栏", dashed=True)
    svg.card(
        rx + 12, y3 + 38, rw - 24, 98,
        "熔断 · 自愈 · 兜底",
        ["PAR-Q 红线 0-Token 短路", "定向单边重跑 (≤3 次)", "SafeFallback 零违规模板"],
        "red", dashed=True, tint_bg=True, line_gap=17.5,
    )
    svg.arrow([(lx + lw, y3 + 63), (rx, y3 + 63)], "red", dashed=True, stroke_width=2.2)
    svg.arrow([(rx + 42, y3 + 148), (rx + 42, y5 + 38), (lx + lw, y5 + 38)], "red", dashed=True, stroke_width=2.2)

    return svg.render()


# ==============================================================================
# 图 2：Phase 1 核心 —— 主规划生成闭环 (1400 x 680 · 紧凑高可读故事板)
# ==============================================================================
def build_02_plan_generation() -> str:
    svg = SvgCanvas(1400, 680)
    svg.header(
        eyebrow="02 · PHASE 1 CORE WORKFLOW (v1.3)",
        title="主规划生成闭环 (PlanGenerationGraph)",
        subtitle="Phase 1 施工图 · 原文熔断 → 三库硬滤 → Send() 并行专家 → 定向单边仲裁 → 三锚定 HITL",
        legend=[
            ("交互 / HITL", "orange"),
            ("确定性代码", "blue"),
            ("专家 Agent", "purple"),
            ("熔断 / 打回", "red"),
            ("落库生效", "green"),
        ],
    )

    col_y = 116
    col_h = 532
    cols = [
        (32, 296, "阶段 1 · 建档与准备", "blue", "S1"),
        (356, 296, "阶段 2 · 并行双专家", "purple", "S2"),
        (680, 304, "阶段 3 · 硬校验与仲裁", "red", "S3"),
        (1038, 330, "阶段 4 · 回填与 HITL", "green", "S4"),
    ]
    for cx, cw, title, theme, badge in cols:
        svg.band(cx, col_y, cw, col_h, title, theme, badge=badge)

    # --- S1：笔直向下的主轴，含医疗安全熔断闸门 ---
    svg.card(
        48, 158, 264, 96,
        "IntakeNode · Patch 建档",
        ["原文高危词 0-Token 预检", "Patch 合并 · 保留前轮字段", "强检 Tier 1 含 PAR-Q 确认"],
        "purple", step="1", tag="LLM", line_gap=17.5,
    )
    svg.card(
        48, 282, 264, 92,
        "SafetyTriageGate · 熔断",
        ["PAR-Q+ 红线 / BMI < 15 拦截", "命中立即短路 → END 就医", "防 Prompt 注入绕过约束"],
        "red", step="2", tag="0 Token", tint_bg=True, line_gap=17.0,
    )
    svg.card(
        48, 404, 264, 152,
        "StrategyAndToolsNode",
        [
            "• GoalPolicy + BMR 源头钳位",
            "• 动作库硬滤 (空池转诊终态)",
            "• 食物过敏原硬滤 (0% 泄露)",
            "• 0-Embedding 内存循证检索",
            "• 输出三锚定合法 ID 白名单",
        ],
        "blue", step="3", tag="0 Token", line_gap=18.0,
    )
    svg.pill_label(180, 602, "高危短路 END · 缺项暂停追问", theme="red")

    svg.arrow([(180, 254), (180, 282)], "orange")
    svg.arrow([(180, 374), (180, 404)], "green", label="安全放行", label_xy=(180, 389))

    # --- S2：严格与 S3 对齐的 Send() 并行双专家 ---
    svg.card(
        372, 226, 264, 134,
        "体能教练 Agent",
        [
            "WorkoutPlanner (Draft DTO)",
            "• 只从白名单选 exercise_id",
            "• 输出组数 / 次数 / 休间",
            "• PHI 脱敏 · 严守关节禁忌",
        ],
        "purple", step="4A", tag="并行", line_gap=18.0,
    )
    svg.card(
        372, 396, 264, 134,
        "运动营养师 Agent",
        [
            "DietitianAgent (Draft DTO)",
            "• 只选 food_id + 克重 (禁口算)",
            "• 0% 过敏原 · 适配烹饪条件",
            "• 仅引用检索 evidence_id",
        ],
        "purple", step="4B", tag="并行", line_gap=18.0,
    )
    svg.pill_label(504, 598, "Send() 动态并行 · 仅写各自 Draft", theme="purple")

    svg.arrow([(312, 474), (340, 474), (340, 293), (372, 293)], "blue")
    svg.arrow([(340, 463), (372, 463)], "blue")

    # --- S3：两关校验 + 底部安全兜底 ---
    svg.card(
        696, 226, 272, 134,
        "代码精算与硬规则校验",
        [
            "HeadCoachValidator (defer=True)",
            "• food_id 精算热量 ±5% · BMR",
            "• O(1) 三锚定 ID + 过敏原校验",
            "• 力量休间 ≥ 180s 等红线",
        ],
        "blue", step="5A", tag="0 Token", line_gap=18.0,
    )
    svg.card(
        696, 396, 272, 108,
        "跨领域冲突仲裁",
        [
            "HeadCoachValidator · 第 2 关",
            "• 拦截「高缺口 + 高容量」过载",
            "• 输出 ValidationIssue(target)",
        ],
        "red", step="5B", tag="仲裁", line_gap=18.0,
    )
    svg.card(
        696, 548, 272, 78,
        "SafeFallbackNode 安全兜底",
        ["retries = 3 触发 · 纯代码组装", "过敏原安全 + 误差 <0.1% 模板"],
        "red", tag="兜底", dashed=True, tint_bg=True, line_gap=17.0,
    )

    svg.arrow([(636, 293), (696, 293)], "purple")
    svg.arrow([(636, 463), (664, 463), (664, 326), (696, 326)], "purple")
    svg.arrow([(832, 360), (832, 396)], "red")

    # 顶部打回重试红虚线（高悬于 174px 走廊，零干扰）
    svg.arrow(
        [(832, 226), (832, 174), (504, 174), (504, 226)],
        "red",
        label="失败 (retries < 3) → Send() 定向单边重跑",
        label_xy=(668, 174),
        dashed=True,
        stroke_width=2.2,
    )
    svg.arrow([(832, 504), (832, 548)], "red", label="retries ≥ 3", label_xy=(832, 526), dashed=True)

    # --- S4：紧凑对齐 3 卡片 ---
    svg.card(
        1054, 168, 298, 108,
        "Hydration 三锚定回填",
        [
            "• exercise_id 补双帧图 + 肌群",
            "• food_id 精算每餐热量与宏量",
            "• evidence_id 补标题与真实 DOI",
        ],
        "blue", step="6", tag="0 Token", line_gap=18.0,
    )
    svg.card(
        1054, 326, 298, 114,
        "HITL 挂起审批 interrupt()",
        [
            "• PG Checkpointer 白名单快照",
            "• 解耦 SSE 推卡 · 重启可恢复",
            "• 确认触发 Command(resume)",
        ],
        "orange", step="7", tag="可回退", line_gap=18.0,
    )
    svg.card(
        1054, 496, 298, 110,
        "乐观锁原子落库 SSOT",
        [
            "• 校验 plan_version 防并发 409",
            "• 归档旧计划 · 单生效唯一索引",
            "• 同步写入 user_profiles 生效",
        ],
        "green", step="8", tag="完成", tint_bg=True, line_gap=18.0,
    )

    # S3 -> S4 双独立通道 (绿线 x=1004 标签置于直段 y=336，灰虚线 x=1026，绝不压拐角!)
    svg.arrow(
        [(968, 450), (1004, 450), (1004, 210), (1054, 210)],
        "green",
        label="通过",
        label_xy=(1004, 336),
        stroke_width=2.4,
    )
    svg.arrow(
        [(968, 585), (1026, 585), (1026, 248), (1054, 248)],
        "slate",
        dashed=True,
    )
    svg.arrow([(1203, 276), (1203, 326)], "orange", label="推送卡片", label_xy=(1203, 301))
    svg.arrow([(1203, 440), (1203, 496)], "green", label="确认 resume", label_xy=(1203, 468))

    return svg.render()


# ==============================================================================
# 图 3：前后端联调、BYOK、SSE 与 HITL 时序图 (1400 x 870 · 全白底标签防生命线穿字)
# ==============================================================================
def build_03_hitl_sequence() -> str:
    svg = SvgCanvas(1400, 875)
    svg.header(
        eyebrow="03 · INTERACTION & HITL SEQUENCE (v1.3)",
        title="前后端交互、解耦 SSE 与 HITL 断点续传时序图",
        subtitle="前后端联调图 · 鉴权/SSRF 白名单 · 后台 Task 解耦 SSE · 断线 /state 恢复与乐观锁落库",
        legend=[
            ("前端 / HITL", "orange"),
            ("网关 / 工具", "blue"),
            ("LangGraph", "purple"),
            ("状态快照", "slate"),
            ("生效落库", "green"),
        ],
    )

    actors = [
        (150, "前端 Web", "Next.js + Tailwind", "orange"),
        (425, "FastAPI 网关", "BYOK + SSE 路由", "blue"),
        (700, "LangGraph 引擎", "PlanGenerationGraph", "purple"),
        (975, "工具 & LLM 工厂", "Tools / get_llm", "blue"),
        (1250, "PostgreSQL", "业务表 + Checkpointer", "slate"),
    ]
    top_y = 114
    bot_y = 842

    phases = [
        (186, 336, "阶段 1 · 建档提交、BYOK 透传与 SSE 流式编排", "blue"),
        (536, 122, "阶段 2 · 双锚定回填与 HITL 挂起审批  interrupt()", "orange"),
        (672, 156, "阶段 3 · 用户确认微调与断点恢复  Command(resume)", "green"),
    ]
    for py, ph, ptitle, ptheme in phases:
        t = THEMES[ptheme]
        svg.add(
            f'<rect x="28" y="{py}" width="1344" height="{ph}" rx="12" '
            f'fill="{t["band"]}" stroke="{t["border"]}" stroke-width="1.2" opacity="0.90" />'
        )
        bw = est_width(ptitle, 11.5) + 22
        svg.add(
            f'<rect x="40" y="{py + 8}" width="{bw:.0f}" height="22" rx="6" fill="{t["pill_bg"]}" />'
        )
        svg.add(
            f'<text x="51" y="{py + 23}" font-size="11.5" font-weight="700" fill="{t["text"]}">{escape(ptitle)}</text>'
        )

    for ax, name, sub, theme in actors:
        t = THEMES[theme]
        svg.add(
            f'<line x1="{ax}" y1="{top_y + 54}" x2="{ax}" y2="{bot_y}" '
            f'stroke="{t["border"]}" stroke-width="1.8" stroke-dasharray="6 5" />'
        )
        svg.add(
            f'<rect x="{ax - 90}" y="{top_y}" width="180" height="54" rx="10" '
            f'fill="#FFFFFF" stroke="{t["accent"]}" stroke-width="1.8" filter="url(#card-shadow)" />'
        )
        svg.add(
            f'<rect x="{ax - 90}" y="{top_y}" width="180" height="4.5" rx="2.2" fill="{t["accent"]}" />'
        )
        svg.add(
            f'<text x="{ax}" y="{top_y + 26}" text-anchor="middle" font-size="13.5" font-weight="800" fill="#0F172A">{escape(name)}</text>'
        )
        svg.add(
            f'<text x="{ax}" y="{top_y + 43}" text-anchor="middle" font-size="11" font-weight="500" fill="#64748B">{escape(sub)}</text>'
        )

    activations = [
        (425, 228, 286, "blue"),
        (700, 296, 336, "purple"),
        (700, 718, 98, "purple"),
    ]
    for ax, ay, ah, theme in activations:
        t = THEMES[theme]
        svg.add(
            f'<rect x="{ax - 5}" y="{ay}" width="10" height="{ah}" rx="3" '
            f'fill="{t["pill_bg"]}" stroke="{t["accent"]}" stroke-width="1.2" />'
        )

    def msg(
        y: float,
        src: int,
        dst: int,
        num: int,
        text: str,
        theme: str,
        dashed: bool = False,
    ) -> None:
        x1 = actors[src][0]
        x2 = actors[dst][0]
        t = THEMES[theme]
        dash = ' stroke-dasharray="6 4"' if dashed else ""
        if src == dst:
            svg.add(
                f'<path d="M {x1 + 5} {y} L {x1 + 42} {y} Q {x1 + 50} {y} {x1 + 50} {y + 8} '
                f'L {x1 + 50} {y + 16} Q {x1 + 50} {y + 24} {x1 + 42} {y + 24} L {x1 + 8} {y + 24}" '
                f'fill="none" stroke="{t["accent"]}" stroke-width="1.8"{dash} marker-end="url(#arrow-{theme})" />'
            )
            bx = x1 + 60
            by = y + 12
            tw = est_width(text, 11.5)
            box_w = 24 + tw + 12
            # 白底衬托防止任何生命线穿透文字
            svg.add(
                f'<rect x="{bx - 4:.1f}" y="{by - 11:.1f}" width="{box_w:.1f}" height="22" rx="6" '
                f'fill="#FFFFFF" opacity="0.94" />'
            )
            svg.add(f'<circle cx="{bx + 6}" cy="{by}" r="8.5" fill="{t["accent"]}" />')
            svg.add(
                f'<text x="{bx + 6}" y="{by + 3.5}" text-anchor="middle" font-size="10" font-weight="700" fill="#FFFFFF">{num}</text>'
            )
            svg.add(
                f'<text x="{bx + 20}" y="{by + 4}" font-size="11.5" font-weight="600" fill="#1E293B">{escape(text)}</text>'
            )
        else:
            offset = 6 if x2 > x1 else -6
            svg.add(
                f'<line x1="{x1 + offset}" y1="{y}" x2="{x2 - offset}" y2="{y}" '
                f'stroke="{t["accent"]}" stroke-width="2"{dash} marker-end="url(#arrow-{theme})" />'
            )
            left_x, right_x = min(x1, x2), max(x1, x2)
            mid_x = (left_x + right_x) / 2
            tw = est_width(text, 11.5)
            total_w = 22 + tw
            start_x = max(left_x + 14, min(mid_x - total_w / 2, right_x - total_w - 14))
            # 柔和白底背板：跨多条生命线时 100% 遮挡背后虚线，文字极度清晰！
            svg.add(
                f'<rect x="{start_x - 5:.1f}" y="{y - 23:.1f}" width="{total_w + 12:.1f}" height="20" rx="6" '
                f'fill="#FFFFFF" opacity="0.94" />'
            )
            svg.add(f'<circle cx="{start_x + 8:.1f}" cy="{y - 13}" r="8" fill="{t["accent"]}" />')
            svg.add(
                f'<text x="{start_x + 8:.1f}" y="{y - 9.5}" text-anchor="middle" font-size="9.5" font-weight="700" fill="#FFFFFF">{num}</text>'
            )
            svg.add(
                f'<text x="{start_x + 21:.1f}" y="{y - 9}" font-size="11.5" font-weight="600" fill="#1E293B">{escape(text)}</text>'
            )

    # 阶段 1
    msg(240, 0, 1, 1, "POST /api/v1/plans/generate (Bearer / Sandbox + BYOK)", "orange")
    msg(262, 1, 1, 2, "鉴权防 IDOR · BYOK 三元与 SSRF 白名单校验（缺 Key 抛 2001）", "blue")
    msg(314, 1, 2, 3, "后台 Task 启动图 (解耦 SSE 断流不中止 · 写 thread_runs)", "blue")
    msg(350, 2, 3, 4, "0-Token 医疗熔断 + 钳位 TDEE + 三库硬滤", "blue")
    msg(384, 3, 2, 5, "返回 exercise_id / food_id / evidence_id 白名单", "blue", dashed=True)
    msg(418, 2, 0, 6, "SSE 推送标准事件信封（node_end / validation_retry...）", "orange", dashed=True)
    msg(452, 2, 3, 7, "Send() 并行调用双专家（PHI 脱敏 · 仅出 Draft DTO）", "purple")
    msg(480, 2, 2, 8, "主教练代码精算校验 + Send() 定向单边重跑 (≤3次)", "red")

    # 阶段 2
    msg(590, 2, 4, 9, "三锚定回填 · 写 PG Checkpointer 白名单快照", "slate")
    msg(634, 2, 0, 10, "interrupt() 挂起推卡（切后台断流调 GET /state 恢复）", "orange", dashed=True)

    # 阶段 3
    msg(724, 0, 1, 11, "POST /agent/threads/{id}/approve (expected_version)", "orange")
    msg(756, 1, 2, 12, "防 IDOR & 乐观锁校验 → Command(resume) 唤醒", "purple")
    msg(788, 2, 4, 13, "原子事务：归档旧计划 + 写 active_plans & user_profiles", "green")
    msg(816, 2, 0, 14, "返回 plan_id & version · 前端读 /plans/active 生效", "green", dashed=True)

    return svg.render()


# ==============================================================================
# 图 4：Phase 2 核心 —— 多模态记餐与预算纠偏 (1400 x 560 · 紧凑高密度)
# ==============================================================================
def build_04_vision_diet() -> str:
    svg = SvgCanvas(1400, 560)
    svg.header(
        eyebrow="04 · PHASE 2 MULTIMODAL PIPELINE (v1.3)",
        title="多模态记餐与当日热量预算动态纠偏 (VisionDietPipeline)",
        subtitle="Phase 2 施工图 · 图片安全校验 + VLM 锚定查表 vs 1 秒粗略快记 → 幂等时区扣减 → 超标兜底",
        legend=[
            ("输入 / HITL", "orange"),
            ("确定性查表", "blue"),
            ("VLM / 营养师", "purple"),
            ("预算健康", "green"),
            ("超标纠偏", "red"),
        ],
    )

    # 左侧：双轨输入 (紧贴文字高度，彻底消除底部空洞)
    svg.band(36, 116, 608, 186, "精细模式  (Standard / Pro · 拍照识图 + 查表精算)", "purple", badge="精细轨")
    svg.card(
        52, 158, 162, 128,
        "拍照上传",
        ["餐盘菜 / 包装营养表", "≤5MB + 真实魔数校验", "MealPhotoUploaded"],
        "orange", step="1A", line_gap=20.0,
    )
    svg.card(
        238, 158, 186, 128,
        "VLM 视觉拆解",
        ["识别食材 · 估算克重", "判断烹饪油盐方式", "严禁口算总热量"],
        "purple", step="2A", tag="VLM", line_gap=20.0,
    )
    svg.card(
        448, 158, 180, 128,
        "本地库查表",
        ["锚定 foods.json 精算", "标记 precision='fine'", "自动 kJ → kcal"],
        "blue", step="3A", tag="0 Token", line_gap=20.0,
    )
    svg.arrow([(214, 222), (238, 222)], "purple")
    svg.arrow([(424, 222), (448, 222)], "blue")

    svg.band(36, 328, 608, 198, "粗略模式  (Casual 新手 · 1 秒零负担快记)", "orange", badge="粗略轨")
    svg.card(
        52, 372, 266, 136,
        "口述菜品 / 快捷点选",
        ["自然语言口述常见菜品", "或点选 [清淡正常] / [放纵大餐]", "RoughMealLogged"],
        "orange", step="1B", tag="1 秒", line_gap=20.5,
    )
    svg.card(
        356, 372, 272, 136,
        "标准份区间估算",
        ["匹配常见中餐标准份热量", "标记 precision='rough' 隔离噪声", "降低门槛且不污染周级 TDEE"],
        "blue", step="2B", tag="0 Token", line_gap=20.5,
    )
    svg.arrow([(318, 440), (356, 440)], "blue")

    # 中列：汇流确认 + 实时扣减预算
    svg.band(682, 116, 296, 410, "汇流确认与预算扣减", "blue", badge="汇流")
    svg.card(
        698, 166, 264, 126,
        "HITL 滑块微调确认",
        ["前端拖拽修正份量误差", "client_request_id 幂等防重", "写入 diet_logs 业务表"],
        "orange", step="4", tag="HITL", line_gap=20.0,
    )
    svg.card(
        698, 356, 264, 126,
        "按本地时区扣减预算",
        ["按 timezone 归属 local_date", "刷新剩余热量与蛋白进度条", "判定是否超标且有剩余餐次"],
        "blue", step="5", tag="0 Token", line_gap=20.0,
    )

    svg.arrow([(628, 222), (698, 222)], "blue")
    svg.arrow([(628, 440), (662, 440), (662, 248), (698, 248)], "orange")
    svg.arrow([(830, 292), (830, 356)], "orange", label="幂等落库", label_xy=(830, 324))

    # 右列：分流出口
    svg.band(1018, 116, 346, 410, "预算判定与动态救场", "slate", badge="分流")
    svg.card(
        1036, 166, 310, 108,
        "预算健康 · 静默结束",
        ["未超标：仅刷新营养环形图", "全程 0 次 LLM 调用，零打扰"],
        "green", tag="0 LLM", tint_bg=True, line_gap=20.0,
    )
    svg.card(
        1036, 306, 310, 102,
        "营养师 Agent 动态纠偏",
        ["有剩余餐：重排当晚高蛋白低脂餐", "无剩余餐：温和建议，禁极端断食"],
        "purple", step="6", tag="救场", line_gap=20.0,
    )
    svg.card(
        1036, 434, 310, 74,
        "推送补救方案 / 防 ED 兜底",
        ["确认后更新今日饮食日历（0 过敏原）"],
        "orange", step="7", tag="HITL", line_gap=18.0,
    )

    svg.arrow([(962, 372), (992, 372), (992, 220), (1036, 220)], "green", label="未超标", label_xy=(992, 290))
    svg.arrow([(962, 396), (1036, 396)], "red", label="超标", label_xy=(999, 396), dashed=True, stroke_width=2.2)
    svg.arrow([(1191, 408), (1191, 434)], "purple")

    return svg.render()


# ==============================================================================
# 图 5：Phase 3 核心 —— 日级微循环 & 周级宏循环速查图 (1400 x 800 · 紧凑对称)
# ==============================================================================
def build_05_adaptive_loops() -> str:
    svg = SvgCanvas(1400, 800)
    svg.header(
        eyebrow="05 · PHASE 3 ADAPTIVE LOOPS (v1.3)",
        title="日级自适应微循环 & 周级周期演进宏循环",
        subtitle="Phase 3 阈值速查图 · 左侧跨链路安全预检与冷启动降级，右侧防稀疏门控与 EMA 限幅校准",
        legend=[
            ("信号 / HITL", "orange"),
            ("确定性算分", "blue"),
            ("绿灯 0 LLM", "green"),
            ("黄灯降载", "amber"),
            ("红灯置换", "red"),
            ("LLM 周期", "purple"),
        ],
    )

    # 左栏：链路 3 · 日级微循环
    svg.band(36, 114, 648, 536, "链路 3 · 微循环：日级自适应调课 (DailyAutoregulation)", "blue", badge="日级")

    svg.card(
        54, 156, 612, 60,
        "信号接入 & 公共 SafetyTriage 预检",
        ["独立 Webhook Token / 模拟面板 / 晨间打卡 · NLP 高危症状立即熔断就医"],
        "orange", step="1", tag="入口",
    )
    svg.card(
        54, 238, 612, 108,
        "三档信号降级与 Readiness 评分（含 14 天基线冷启动）",
        [
            "• Level A (穿戴 ≥7天)：14天基线(50%) + 睡眠(25%) + DOMS(25%)",
            "• Level B (无设备/冷启动 <7天)：前日RPE(30%) + 睡眠 + NLP/点选",
            "• Level C (零输入)：静默绿灯（仅连续 3 天漏打卡发一次轻关怀）",
        ],
        "blue", step="2", tag="0 Token", line_gap=18.0,
    )

    # 绿 / 黄 / 红 严格有序三卡 (紧凑无空行)
    card_w = 194
    gy = 388
    svg.card(
        54, gy, card_w, 116,
        "绿灯放行",
        ["• 严格沿用原计划", "• 0 LLM 调用", "• 静默零打扰"],
        "green", tag="≥ 75", tint_bg=True, line_gap=19.0,
    )
    svg.card(
        54 + card_w + 15, gy, card_w, 116,
        "黄灯降载",
        ["• 组数缩减 20~30%", "• 锁死 RPE ≤ 7", "• 微调碳水促恢复"],
        "amber", tag="50~74", tint_bg=True, line_gap=19.0,
    )
    svg.card(
        54 + (card_w + 15) * 2, gy, card_w, 116,
        "红灯置换",
        ["• 20min Zone 2 + 拉伸", "• 与本周休息日对调", "• 无休息日记 skipped"],
        "red", tag="<50 / 高酸痛", tint_bg=True, line_gap=19.0,
    )

    svg.card(
        54, 548, 612, 82,
        "写回今日日历 & 按 UserMode 翻译话术",
        [
            "• Pro：展示 14 天基线偏离与专业参数",
            "• Casual：隐藏术语，转为直观大白话行动指令",
        ],
        "orange", step="3", tag="边界翻译", line_gap=18.0,
    )

    svg.arrow([(360, 216), (360, 238)], "orange")
    svg.arrow([(360, 346), (360, 366), (151, 366), (151, gy)], "green")
    svg.arrow([(360, 346), (360, gy)], "amber")
    svg.arrow([(360, 346), (360, 366), (569, 366), (569, gy)], "red", dashed=True)
    svg.arrow([(360, gy + 116), (360, 548)], "amber")
    svg.arrow([(569, gy + 116), (569, 528), (440, 528), (440, 548)], "red", dashed=True)

    # 右栏：链路 4 · 周级宏循环 (左右两轨底部严格对齐于 y=516!)
    svg.band(716, 114, 648, 536, "链路 4 · 宏循环：周级周期演进 (WeeklyAdaptation)", "purple", badge="周级")

    svg.card(
        734, 156, 612, 60,
        "每周定时汇总  (PG FOR UPDATE SKIP LOCKED)",
        ["按用户本地时区周日夜间扫描 next_weekly_eval_at · 聚合 7~21 天日志"],
        "blue", step="1", tag="Cron",
    )

    # 2A (y=244..516, h=272) 与 2B+稀疏+TDEE (y=244..516) 底部像素级严丝合缝！
    svg.card(
        734, 244, 286, 272,
        "训练双渐进模型",
        [
            "Double Progression (纯规则)",
            "▲ 达标且平均 RPE ≤ 8",
            "   → 自动渐进加重 +2.5%~5%",
            "▼ 连败 2 周或 RPE ≥ 9.5",
            "   → 插入 Deload (豁免 skipped)",
            "• 独立执行，不受饮食稀疏影响",
        ],
        "blue", step="2A", tag="0 Token", line_gap=26.0,
    )

    svg.card(
        1040, 244, 306, 72,
        "数据充分性门控",
        ["运行≥14天 · 体重≥3天 · 精细饮食≥70%"],
        "blue", step="2B", tag="防噪音", tint_bg=True,
    )
    svg.card(
        1040, 344, 248, 58,
        "稀疏/冷启动保护",
        ["禁改热量目标，仅温和调负荷"],
        "slate", tag="保护", dashed=True,
    )
    svg.card(
        1040, 418, 306, 98,
        "自适应 TDEE & 周期策略",
        [
            "• 14~21 天 EMA 体重斜率反推",
            "• 单周限幅 ±100~150 kcal 防震荡",
            "• 减脂 >8 周高疲劳 → Diet Break",
        ],
        "purple", tag="充分", line_gap=17.5,
    )

    svg.card(
        734, 548, 612, 82,
        "生成下周演进计划 · HITL 乐观锁确认生效",
        [
            "• 整合负荷升级 + 热量校准建议，展示循证依据卡片",
            "• 用户确认后按 plan_version 乐观锁更新 active_plans",
        ],
        "orange", step="3", tag="HITL", line_gap=18.0,
    )

    svg.arrow([(1040, 216), (1040, 230), (877, 230), (877, 244)], "blue")
    svg.arrow([(1040, 216), (1040, 230), (1193, 230), (1193, 244)], "blue")
    svg.arrow([(1164, 316), (1164, 344)], "slate", label="否", label_xy=(1138, 330), dashed=True)
    svg.arrow([(1316, 316), (1316, 418)], "purple", label="是", label_xy=(1316, 372), stroke_width=2.2)
    svg.arrow([(877, 516), (877, 548)], "blue")
    svg.arrow([(1193, 516), (1193, 548)], "purple")

    # 底部通栏：PostgreSQL 长期记忆共享底座
    svg.card(
        36, 700, 1328, 76,
        "PostgreSQL 长期记忆共享底座  (日 / 周双闭环持续进化的唯一事实源)",
        [
            "左环每日沉淀完赛 RPE 与恢复遥测 → 滚动更新 14 天个人 HRV/RHR 基线与 7 天均重 → 右环每周聚合趋势完成负荷升级与 TDEE 校准"
        ],
        "slate", tag="长期记忆", tint_bg=True,
    )

    svg.arrow([(360, 650), (360, 700)], "blue", label="每日沉淀恢复与打卡日志", label_xy=(360, 675), stroke_width=2.2)
    svg.arrow([(1040, 700), (1040, 650)], "purple", label="每周读取 7~14 天趋势反馈", label_xy=(1040, 675), stroke_width=2.2)

    return svg.render()


def main() -> None:
    specs = [
        ("01-系统全景架构.svg", build_01_architecture),
        ("02-主规划生成闭环.svg", build_02_plan_generation),
        ("03-前后端与HITL时序.svg", build_03_hitl_sequence),
        ("04-多模态记餐与预算纠偏.svg", build_04_vision_diet),
        ("05-日周自适应双闭环.svg", build_05_adaptive_loops),
    ]
    for filename, builder in specs:
        out_path = OUT_DIR / filename
        out_path.write_text(builder(), encoding="utf-8")
        print(f"Generated {out_path.name} ({out_path.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
