# -*- coding: utf-8 -*-
"""
AgentLoopCompatMixin — ChatEngine 兼容层 mixin

为 AgentLoop 提供与 ChatEngine 接口兼容的方法。
依赖 AgentLoop 主类提供的 _engine / _emit / on_event 等属性。
从 agent_loop.py 拆分。
"""


class AgentLoopCompatMixin:
    """ChatEngine 兼容层 — 供 AgentLoop 多重继承使用"""
    pass
