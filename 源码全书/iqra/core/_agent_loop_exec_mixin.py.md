# `iqra/core/_agent_loop_exec_mixin.py`

> 路径：`iqra/core/_agent_loop_exec_mixin.py` | 行数：74


---


```python
# -*- coding: utf-8 -*-
"""
AgentLoopExecMixin — 工具执行引擎 mixin

包含 _execute_single_tool / _execute_parallel_tools / _execute_one_tool /
_get_tool_executor 等工具执行方法。
依赖 AgentLoop 主类提供的 _engine / _emit / on_tool_start / on_tool_result 等属性。
从 agent_loop.py 拆分。
"""

import json
import time
import threading

from ._agent_events import AgentEventType


class AgentLoopExecMixin:
    """工具执行引擎 — 供 AgentLoop 多重继承使用"""

    def _get_tool_executor(self):
        """返回单线程池（用于工具超时控制）"""
        if not hasattr(self.__class__, '_executor'):
            self.__class__._executor = threading.ThreadPoolExecutor(max_workers=1)
        return self.__class__._executor

    def _execute_one_tool(self, tc) -> dict:
        """执行单个工具调用，返回 {'success': bool, 'result': ...} 或 {'success': False, 'error': ...}"""
        self.on_tool_start.emit(tc.name, tc.arguments)
        self._emit(AgentEventType.TOOL_CALL,
                  f"调用工具: {tc.name}",
                  {"tool": tc.name, "args": tc.arguments})
        try:
            result = self._engine.registry.execute(tc)
            self.on_tool_result.emit(tc.name, True, str(result)[:200])
            return {"success": True, "result": result}
        except Exception as e:
            error_msg = str(e)
            self._errors.append(f"{tc.name}: {error_msg}")
            self.on_tool_result.emit(tc.name, False, error_msg)
            self._emit(AgentEventType.ERROR, f"工具 {tc.name} 执行失败: {error_msg}")
            return {"success": False, "error": error_msg}

    def _execute_single_tool(self, tc, assistant_msg: dict) -> None:
        """执行单个工具调用并将结果追加到 assistant_msg 和 engine.messages"""
        self._tools_called.append(tc.name)
        result = self._execute_one_tool(tc)

        assistant_msg["tool_calls"].append({
            "id": tc.id, "type": "function",
            "function": {"name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False)},
        })
        self._engine.messages.append({
            "role": "tool", "tool_call_id": tc.id,
            "content": json.dumps(result, ensure_ascii=False),
        })

    def _execute_parallel_tools(self, tool_calls: list, assistant_msg: dict) -> None:
        """并行执行多个工具调用"""
        results = {}
        for tc in tool_calls:
            self._tools_called.append(tc.name)
            result = self._execute_one_tool(tc)
            results[tc.id] = result
            assistant_msg["tool_calls"].append({
                "id": tc.id, "type": "function",
                "function": {"name": tc.name,
                            "arguments": json.dumps(tc.arguments, ensure_ascii=False)},
            })
            self._engine.messages.append({
                "role": "tool", "tool_call_id": tc.id,
                "content": json.dumps(results[tc.id], ensure_ascii=False),
            })

```
