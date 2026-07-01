# `iqra/core/agent_loop.py`

> 路径：`iqra/core/agent_loop.py` | 行数：500


---


```python
import logging

logger = logging.getLogger(__name__)

# -*- coding: utf-8 -*-
"""
AgentLoop — 自主 Agent 执行循环 (对标 Codex / Claude Code)

在 ChatEngine 的工具调用循环之上叠加 Think → Plan → Act → Observe → Reflect
自主执行模式，支持多步推理、错误恢复、进度追踪和可中断执行。

与 ChatEngine 的关系：
  - AgentLoop 是 ChatEngine 的上层封装，复用其工具注册表和 LLM 后端
  - AgentLoop 可直接替换 ChatEngine 用于需要自主多步执行的场景
  - ChatEngine 保留用于简单单轮问答

用法:
    from iqra.core.agent_loop import AgentLoop
    from iqra.core.chat_engine import ChatEngine

    engine = ChatEngine(backend=..., registry=..., ...)
    agent = AgentLoop(engine)

    # 同步执行
    result = agent.run("帮我重构 src/ 下所有 Python 文件的 import 语句")

    # 流式执行
    for event in agent.run_stream("排查为什么 API 返回 500"):
        print(event)

    # 取消执行
    agent.cancel()

特性:
  - Think-Plan-Act-Observe-Reflect 五阶段 ReAct 循环
  - 自动错误恢复（最多 3 次重试，每次尝试不同策略）
  - 进度事件流（每一步都有回调）
  - 可中断（cancel() 方法）
  - 可配置最大迭代、超时

架构:
  AgentLoop 通过多重继承组合各 mixin：
    - AgentLoopExecMixin: 工具执行引擎
    - AgentLoopCompatMixin: ChatEngine 兼容层
    - AgentLoopMetaMixin: 验证自检 + 智能建议
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Optional, Iterator, Set

from PyQt5.QtCore import QObject, pyqtSignal

from .chat_engine import ChatEngine
from .iqra_logging import logger
from .rag_context import RAGContextInjector
from ._agent_events import AgentEventType, AgentEvent, AgentResult
from ._agent_prompts import AGENT_SYSTEM_PROMPT
from ._agent_loop_exec_mixin import AgentLoopExecMixin
from ._agent_loop_compat_mixin import AgentLoopCompatMixin
from ._agent_loop_meta_mixin import AgentLoopMetaMixin


# ═══════════════════════════════════════════
# AgentLoop 主类
# ═══════════════════════════════════════════

class AgentLoop(QObject, AgentLoopExecMixin, AgentLoopCompatMixin, AgentLoopMetaMixin):
    """
    自主 Agent 执行循环

    信号:
      on_event: 每一步发出事件（THINK/PLAN/ACT/OBSERVE/REFLECT/COMPLETE/ERROR/CANCELLED）
      on_progress: 进度百分比更新 (0-100)
      on_tool_start: 工具开始执行（兼容 ChatEngine 信号）
      on_tool_result: 工具执行结果（兼容 ChatEngine 信号）
    """

    on_event = pyqtSignal(AgentEvent)
    on_progress = pyqtSignal(int)
    on_tool_start = pyqtSignal(str, dict)
    on_tool_result = pyqtSignal(str, bool, str)
    on_suggestion = pyqtSignal(str, str)  # (title, body) — 任务完成后的下一步建议

    # 默认配置
    DEFAULT_MAX_ITERATIONS = 50
    DEFAULT_MAX_RETRIES = 3
    DEFAULT_TIMEOUT_SECONDS = 600  # 10 分钟
    DEFAULT_TOOL_TIMEOUT_SECONDS = 120  # 单个工具执行超时（秒）

    # 类级单线程池：用于工具超时控制（所有 AgentLoop 实例共享）
    # 注：_get_tool_executor() 通过 AgentLoopExecMixin._get_tool_executor() 委托到 AgentLoopBase

    def __init__(
        self,
        engine: ChatEngine,
        max_iterations: int = DEFAULT_MAX_ITERATIONS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        verbose: bool = True,
    ):
        """
        Args:
            engine: ChatEngine 实例（已配置后端和工具）
            max_iterations: 最大迭代次数（超过后强制终止）
            max_retries: 单个操作的最大重试次数
            timeout_seconds: 总执行超时（秒）
            verbose: 是否发出详细事件
        """
        super().__init__()
        self._engine = engine
        self._max_iterations = max_iterations
        self._max_retries = max_retries
        self._timeout_seconds = timeout_seconds
        self._verbose = verbose

        self._cancelled = False
        self._events: list = []
        self._tools_called: list = []
        self._errors: list = []
        self._start_time: float = 0.0
        self._current_step = 0
        self._total_steps = 0
        self._running_pids: Set[int] = set()  # 正在执行工具的进程 PID
        self._tool_timeout = self.DEFAULT_TOOL_TIMEOUT_SECONDS

        # 保存原始 system prompt，以便注入 Agent 指令后恢复
        self._original_system_prompt = ""

        # RAG 上下文注入器（单例）
        self._rag_injector = RAGContextInjector()

        # 智能建议生成器（任务完成后生成下一步建议）
        self._suggester = None

        # 执行后自检钩子（工具调用完成后、COMPLETE 前触发）
        self._verification = None

        # 转发内部 engine 的信号到 AgentLoop 自身信号
        self._engine.on_tool_start.connect(self.on_tool_start.emit)
        self._engine.on_tool_result.connect(self.on_tool_result.emit)

    # ── 公开接口 ──

    def run(self, user_message: str) -> AgentResult:
        """
        同步执行任务

        Args:
            user_message: 用户的任务描述

        Returns:
            AgentResult: 包含成功状态、总结、事件日志等
        """
        self._reset()
        self._start_time = time.time()

        try:
            self._inject_agent_prompt()
            result = self._execute_loop(user_message)
        finally:
            self._restore_system_prompt()

        elapsed = time.time() - self._start_time
        return AgentResult(
            success=result.get("success", False),
            summary=result.get("summary", ""),
            steps_taken=self._current_step,
            tools_called=self._tools_called,
            errors=self._errors,
            events=self._events,
            duration_seconds=elapsed,
        )

    def run_stream(self, user_message: str) -> Iterator[AgentEvent]:
        """
        流式执行任务（生成器），每步 yield 事件

        Usage:
            for event in agent.run_stream("排查 API 报错"):
                if event.type == AgentEventType.COMPLETE:
                    print(event.message)
        """
        self._reset()
        self._start_time = time.time()

        try:
            self._inject_agent_prompt()
            for event in self._execute_loop_stream(user_message):
                yield event
        finally:
            self._restore_system_prompt()

    def cancel(self) -> None:
        """取消当前执行（含强制终止正在运行的工具进程）"""
        self._cancelled = True
        self._terminate_running_tools()
        event = AgentEvent(
            type=AgentEventType.CANCELLED,
            step=self._current_step,
            message="执行已被用户取消",
        )
        self._events.append(event)
        self.on_event.emit(event)
        logger.info("AgentLoop 被用户取消（已终止 %d 个子进程）", len(self._running_pids))

    # ── 内部方法 ──

    def _reset(self) -> None:
        self._cancelled = False
        self._events = []
        self._tools_called = []
        self._errors = []
        self._current_step = 0
        self._total_steps = 0

    def _inject_agent_prompt(self) -> None:
        """注入 Agent 系统提示词到 engine 的消息列表头部"""
        msgs = self._engine.messages
        self._original_system_prompt = ""

        # 替换已有的 system 消息（如果存在）为 Agent 增强版
        for i, msg in enumerate(msgs):
            if msg.get("role") == "system":
                self._original_system_prompt = msg["content"]
                msgs[i] = {
                    "role": "system",
                    "content": self._original_system_prompt + "\n\n" + AGENT_SYSTEM_PROMPT,
                }
                return

        # 没有 system 消息，插入到头部
        msgs.insert(0, {"role": "system", "content": AGENT_SYSTEM_PROMPT})

    def _restore_system_prompt(self) -> None:
        """恢复原始 system prompt"""
        msgs = self._engine.messages
        if not msgs or msgs[0].get("role") != "system":
            return

        if self._original_system_prompt:
            msgs[0]["content"] = self._original_system_prompt
        else:
            # 没有原始 prompt，说明是我们新插入的 → 移除
            msgs.pop(0)

    def _emit(self, event_type: AgentEventType, message: str, data: dict = None) -> None:
        """发出事件"""
        event = AgentEvent(
            type=event_type,
            step=self._current_step,
            total_steps=self._total_steps,
            message=message,
            data=data or {},
        )
        self._events.append(event)
        if self._verbose:
            self.on_event.emit(event)

        # 进度估算
        if self._total_steps > 0:
            progress = min(int(self._current_step / self._total_steps * 100), 99)
            self.on_progress.emit(progress)

    def _check_timeout(self) -> bool:
        """检查是否超时"""
        if self._timeout_seconds <= 0:
            return False
        elapsed = time.time() - self._start_time
        return elapsed > self._timeout_seconds

    def _inject_rag_context(self, user_message: str) -> str:
        """
        通过 RAGContextInjector 注入相关工作区上下文

        在每次 _tool_loop 迭代前调用，自动注入项目全书、设计规范等
        相关文件内容到用户消息中，减少 LLM 盲猜和重复文件读取。

        Returns:
            注入上下文后的消息（可能在原消息前添加了 <workspace_context> 块）
        """
        try:
            # 只在 injector 已有项目配置时才注入
            if not self._rag_injector.has_project:
                return user_message
            return self._rag_injector.inject_context(user_message)
        except Exception as e:
            logger.debug("RAG 上下文注入跳过: %s", e)
            return user_message

    # ── 核心执行循环 ──

    def _execute_loop(self, user_message: str) -> dict:
        """核心执行循环（同步版）"""
        # 先让 LLM 分析并生成计划（单轮）
        self._emit(AgentEventType.THINK, f"分析任务: {user_message[:100]}...")

        # RAG 上下文注入
        augmented_message = self._inject_rag_context(user_message)

        # 直接将用户消息发给 engine（engine 会自动追加到 messages）
        response = self._engine.backend.chat(
            self._engine.messages + [{"role": "user", "content": augmented_message}],
            self._engine.registry.to_openai_tools() if self._engine.registry.count() > 0 else None,
        )

        # 处理首轮响应
        if response.content and not response.tool_calls:
            # LLM 直接给出文本回复 → 简单任务，无需多步
            self._current_step = 1
            self._emit(AgentEventType.COMPLETE, response.content)
            self._emit_suggestions(user_message, response.content)
            self.on_progress.emit(100)
            return {"success": True, "summary": response.content}

        # 有工具调用 → 进入多步循环
        self._total_steps = self._max_iterations
        self._emit(AgentEventType.PLAN, f"开始执行，最多 {self._max_iterations} 步")

        return self._tool_loop(user_message)

    def _execute_loop_stream(self, user_message: str) -> Iterator[AgentEvent]:
        """核心执行循环（流式版）"""
        event = AgentEvent(AgentEventType.THINK, 0, 0, f"分析任务: {user_message[:100]}...")
        self._events.append(event)
        yield event

        augmented_message = self._inject_rag_context(user_message)

        response = self._engine.backend.chat(
            self._engine.messages + [{"role": "user", "content": augmented_message}],
            self._engine.registry.to_openai_tools() if self._engine.registry.count() > 0 else None,
        )

        if response.content and not response.tool_calls:
            self._current_step = 1
            event = AgentEvent(AgentEventType.COMPLETE, 1, 1, response.content)
            self._events.append(event)
            yield event
            self._emit_suggestions(user_message, response.content)
            yield from []  # end generator
            return

        self._total_steps = self._max_iterations
        event = AgentEvent(AgentEventType.PLAN, 0, self._max_iterations,
                          f"开始执行，最多 {self._max_iterations} 步")
        self._events.append(event)
        yield event

        yield from self._tool_loop_stream(user_message)

    def _tool_loop(self, user_message: str) -> dict:
        """工具调用循环（同步版）— 继承自 AgentLoopExecMixin 的增强版，追加验证自检"""
        augmented_message = self._inject_rag_context(user_message)
        self._engine.messages.append({"role": "user", "content": augmented_message})
        self._engine._trim_context()

        tools = self._engine.registry.to_openai_tools() if self._engine.registry.count() > 0 else None

        for iteration in range(self._max_iterations):
            if self._cancelled:
                return {"success": False, "summary": "执行被取消"}

            if self._check_timeout():
                self._emit(AgentEventType.ERROR, f"执行超时（{self._timeout_seconds} 秒）")
                return {"success": False, "summary": f"超时: 已执行 {self._current_step} 步"}

            self._current_step = iteration + 1

            # ACT 阶段
            try:
                response = self._engine.backend.chat(self._engine.messages, tools)
            except Exception as e:
                error_msg = f"LLM 调用失败: {e}"
                self._errors.append(error_msg)
                self._emit(AgentEventType.ERROR, error_msg)
                if iteration < self._max_retries:
                    time.sleep(1)
                    continue
                return {"success": False, "summary": error_msg}

            # 无工具调用 → 任务完成
            if not response.tool_calls:
                content = response.content or ""
                self._engine.messages.append({"role": "assistant", "content": content})
                self._emit(AgentEventType.REFLECT, "任务完成")
                self._run_verification()
                self._emit(AgentEventType.COMPLETE, content)
                self._emit_suggestions(user_message, content)
                self.on_progress.emit(100)
                return {"success": True, "summary": content}

            # 处理工具调用（委托 mixin 方法）
            assistant_msg = {"role": "assistant", "content": None, "tool_calls": []}

            if len(response.tool_calls) == 1:
                self._execute_single_tool(response.tool_calls[0], assistant_msg)
            else:
                self._execute_parallel_tools(response.tool_calls, assistant_msg)

            self._engine.messages.append(assistant_msg)

        # 达到最大迭代
        self._emit(AgentEventType.ERROR,
                  f"达到最大迭代次数 {self._max_iterations}，任务可能未完成")
        return {"success": False,
                "summary": f"达到最大迭代次数 ({self._max_iterations} 步)。"
                          f"已调用工具: {', '.join(self._tools_called)}"}

    def _tool_loop_stream(self, user_message: str) -> Iterator[AgentEvent]:
        """工具调用循环（流式版）— 继承自 AgentLoopExecMixin 的增强版，追加验证自检"""
        augmented_message = self._inject_rag_context(user_message)
        self._engine.messages.append({"role": "user", "content": augmented_message})
        self._engine._trim_context()

        tools = self._engine.registry.to_openai_tools() if self._engine.registry.count() > 0 else None

        for iteration in range(self._max_iterations):
            if self._cancelled:
                event = AgentEvent(AgentEventType.CANCELLED, self._current_step, self._total_steps, "执行被取消")
                self._events.append(event)
                yield event
                return

            if self._check_timeout():
                event = AgentEvent(AgentEventType.ERROR, self._current_step, self._total_steps,
                                  f"执行超时（{self._timeout_seconds} 秒）")
                self._events.append(event)
                yield event
                return

            self._current_step = iteration + 1

            try:
                response = self._engine.backend.chat(self._engine.messages, tools)
            except Exception as e:
                error_msg = f"LLM 调用失败: {e}"
                self._errors.append(error_msg)
                event = AgentEvent(AgentEventType.ERROR, self._current_step, self._total_steps, error_msg)
                self._events.append(event)
                yield event
                if iteration < self._max_retries:
                    time.sleep(1)
                    continue
                return

            if not response.tool_calls:
                content = response.content or ""
                self._engine.messages.append({"role": "assistant", "content": content})
                event = AgentEvent(AgentEventType.REFLECT, self._current_step, self._total_steps, "任务完成")
                self._events.append(event)
                yield event

                # 执行后自检（在 COMPLETE 前）
                self._run_verification()

                event = AgentEvent(AgentEventType.COMPLETE, self._current_step, self._total_steps, content)
                self._events.append(event)
                yield event
                self._emit_suggestions(user_message, content)
                return

            assistant_msg = {"role": "assistant", "content": None, "tool_calls": []}
            for tc in response.tool_calls:
                self._tools_called.append(tc.name)
                tool_data = {"tool": tc.name, "args": tc.arguments}
                event = AgentEvent(AgentEventType.ACT, self._current_step, self._total_steps,
                                  f"调用工具: {tc.name}", tool_data)
                self._events.append(event)
                yield event

                result = self._execute_one_tool(tc)

                success = result.get("success", False)
                output = str(result.get("result", result.get("error", "")))[:500]
                event = AgentEvent(AgentEventType.OBSERVE, self._current_step, self._total_steps,
                                  f"{'✅' if success else '❌'} {tc.name}: {output[:200]}",
                                  {"tool": tc.name, "success": success, "output": output})
                self._events.append(event)
                yield event

                assistant_msg["tool_calls"].append({
                    "id": tc.id, "type": "function",
                    "function": {"name": tc.name,
                                "arguments": json.dumps(tc.arguments, ensure_ascii=False)},
                })
                self._engine.messages.append({
                    "role": "tool", "tool_call_id": tc.id,
                    "content": json.dumps(result, ensure_ascii=False),
                })

            self._engine.messages.append(assistant_msg)

        event = AgentEvent(AgentEventType.ERROR, self._current_step, self._total_steps,
                          f"达到最大迭代次数 {self._max_iterations}")
        self._events.append(event)
        yield event

```
