"""uvicorn 自定义事件循环工厂。

uvicorn ≥0.36 在 Windows 上（未开启 reload / workers 时）会强制使用 ProactorEventLoop，
而 psycopg3 的异步模式不支持 Proactor，导致数据库连接池初始化超时。
Windows 本机运行时请使用：

    uv run uvicorn app.main:app --loop app.loop:selector_event_loop

Linux / Docker 环境默认即为 SelectorEventLoop，无需此参数（传了也无害）。
本模块刻意不导入任何业务代码，保证在服务启动前可以被 uvicorn 轻量加载。
"""

import asyncio
import selectors


def selector_event_loop() -> asyncio.AbstractEventLoop:
    """返回基于 SelectSelector 的事件循环（psycopg 异步模式兼容）。"""
    return asyncio.SelectorEventLoop(selectors.SelectSelector())
