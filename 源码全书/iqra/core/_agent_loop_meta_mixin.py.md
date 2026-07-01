# `iqra/core/_agent_loop_meta_mixin.py`

> 路径：`iqra/core/_agent_loop_meta_mixin.py` | 行数：92


---


```python
# -*- coding: utf-8 -*-
"""
AgentLoopMetaMixin — 验证自检与智能建议 mixin

包含 _run_verification / enable_verification / disable_verification /
enable_suggestions / disable_suggestions / _emit_suggestions。
依赖 AgentLoopBase 提供的 _engine / _emit / on_suggestion 等属性。
从 agent_loop.py 拆分。
"""

from typing import Optional

from ._agent_events import AgentEventType
from .iqra_logging import logger
from .proactive_engine import SuggestionEngine
from .verification_hook import VerificationHook, format_findings_context


class AgentLoopMetaMixin:
    """验证自检与智能建议 — 供 AgentLoop 多重继承使用，不继承任何基类"""

    def enable_suggestions(self, backend):
        """启用智能建议：传入 BaseLLMBackend 实例"""
        self._suggester = SuggestionEngine(backend)

    def disable_suggestions(self):
        """关闭智能建议"""
        self._suggester = None

    def enable_verification(self):
        """启用执行后自检：Agent 完成工具调用后自动审查操作正确性"""
        if self._engine and hasattr(self._engine, "backend"):
            self._verification = VerificationHook(
                chat_fn=self._engine.backend.chat,
                enabled=True,
            )

    def disable_verification(self):
        """关闭执行后自检"""
        self._verification = None

    def _emit_suggestions(self, user_message: str, completion_text: str):
        """生成并发射下一步建议"""
        if not self._suggester:
            return
        suggestions = self._suggester.generate(
            user_message=user_message,
            completion_summary=completion_text,
        )
        for s in suggestions:
            self.on_suggestion.emit(s.get("title", ""), s.get("body", ""))

    def _run_verification(self) -> None:
        """执行后自检：调用 VerificationHook 审查本轮工具调用"""
        if not self._verification or not self._verification.enabled:
            return
        if not self._tools_called:
            return

        # 收集工具结果（从 events 中提取）
        tool_results = []
        for ev in self._events:
            if ev.type == AgentEventType.OBSERVE and ev.data:
                tool_results.append({
                    "tool": ev.data.get("tool", ""),
                    "success": ev.data.get("success", False),
                    "output": ev.data.get("output", ""),
                })

        # 获取 user_query（从 messages 第一条 user 消息）
        user_query = ""
        for msg in self._engine.messages:
            if msg.get("role") == "user":
                user_query = msg.get("content", "")[:500]
                break

        result = self._verification.review(
            messages=self._engine.messages,
            tools_called=self._tools_called,
            tool_results=tool_results,
            user_query=user_query,
        )

        if result.findings:
            context = format_findings_context(result.findings)
            self._emit(AgentEventType.OBSERVE,
                      f"自检: {result.verdict} ({len(result.findings)} 项发现)",
                      {"verification_verdict": result.verdict,
                       "verification_summary": result.summary,
                       "verification_findings_count": len(result.findings)})
            logger.info("VerificationHook: verdict=%s, findings=%d, summary=%s",
                       result.verdict, len(result.findings), result.summary)

```
