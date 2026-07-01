# `iqra/core/_agent_events.py`

> 路径：`iqra/core/_agent_events.py` | 行数：46


---


```python
# -*- coding: utf-8 -*-
"""
Agent 事件/结果数据类

AgentEventType: 所有可能的事件类型枚举
AgentEvent:    单步执行事件（含类型、步骤号、消息、附加数据）
AgentResult:    AgentLoop.run() 的同步返回值（含成功/失败状态、总结等）
"""

from dataclasses import dataclass, field
from enum import Enum, auto
from typing import List, Dict, Any, Optional


class AgentEventType(Enum):
    THINK = auto()       # 分析/思考
    PLAN = auto()        # 制定计划
    ACT = auto()         # 执行动作（工具调用）
    OBSERVE = auto()     # 观察结果
    REFLECT = auto()     # 反思/总结
    ERROR = auto()       # 错误
    COMPLETE = auto()    # 任务完成
    CANCELLED = auto()   # 被取消
    TOOL_CALL = auto()   # 工具调用开始
    TOOL_RESULT = auto() # 工具调用结果


@dataclass
class AgentEvent:
    type: AgentEventType
    step_number: int = 0
    total_steps: int = 0
    message: str = ""
    data: Optional[Dict[str, Any]] = None
    timestamp: float = 0.0


@dataclass
class AgentResult:
    success: bool = False
    summary: str = ""
    steps_taken: int = 0
    tools_called: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    events: List[AgentEvent] = field(default_factory=list)
    duration_seconds: float = 0.0

```
