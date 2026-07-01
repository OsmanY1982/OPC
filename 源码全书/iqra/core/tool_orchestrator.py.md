# `iqra/core/tool_orchestrator.py`

> 路径：`iqra/core/tool_orchestrator.py` | 行数：316


---


```python
"""iqra LLM 驱动的工具链编排器 —— 用户说目标，iqra 规划多步执行。"""

import json
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


# ============================================================
# 数据模型
# ============================================================

@dataclass
class PlanStep:
    step_id: int
    tool_name: str
    params: dict = field(default_factory=dict)
    depends_on: List[int] = field(default_factory=list)
    description: str = ""
    expected_output: str = ""


@dataclass
class ExecutionPlan:
    goal: str
    steps: List[PlanStep] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)


@dataclass
class StepResult:
    step_id: int
    success: bool
    output: str = ""
    error: str = ""
    retry_count: int = 0


# ============================================================
# 模板引擎（LLM 不可用时的回退）
# ============================================================

TEMPLATES: List[Tuple[List[str], List[Dict]]] = [
    # 关键词匹配 → 步骤模板
    (["搜索并读取", "search and read", "查找并读取"],
     [{"tool_name": "search_files",  "params": {"query": "{goal}"}, "depends_on": [],
       "description": "搜索相关文件", "expected_output": "文件路径列表"},
      {"tool_name": "read_file",     "params": {"file_path": "{step_1.output}"}, "depends_on": [1],
       "description": "读取搜索结果中的文件", "expected_output": "文件内容"}]),
    (["搜索", "search", "查找", "找"],
     [{"tool_name": "search_files",  "params": {"query": "{goal}"}, "depends_on": [],
       "description": "搜索文件", "expected_output": "搜索结果"}]),
    (["读取并分析", "read and analyze", "分析"],
     [{"tool_name": "read_file",     "params": {"file_path": "{goal}"}, "depends_on": [],
       "description": "读取文件", "expected_output": "文件内容"},
      {"tool_name": "analyze",       "params": {"content": "{step_1.output}"}, "depends_on": [1],
       "description": "分析内容", "expected_output": "分析结果"}]),
    (["写入", "write", "生成", "创建", "保存"],
     [{"tool_name": "write_file",    "params": {"file_path": "{output_path}", "content": "{goal}"},
       "depends_on": [], "description": "写入文件", "expected_output": "写入成功确认"}]),
    (["读取", "read", "打开", "查看"],
     [{"tool_name": "read_file",     "params": {"file_path": "{goal}"}, "depends_on": [],
       "description": "读取文件", "expected_output": "文件内容"}]),
    (["读取分析写入", "read analyze write"],
     [{"tool_name": "read_file",     "params": {"file_path": "{input_file}"}, "depends_on": [],
       "description": "读取文件", "expected_output": "文件内容"},
      {"tool_name": "analyze",       "params": {"content": "{step_1.output}"}, "depends_on": [1],
       "description": "分析内容", "expected_output": "分析结果"},
      {"tool_name": "write_file",    "params": {"file_path": "{output_file}", "content": "{step_2.output}"},
       "depends_on": [2], "description": "写入结果", "expected_output": "写入成功"}]),
]


def _match_template(goal: str) -> Optional[List[Dict]]:
    low = goal.lower()
    for keywords, steps in TEMPLATES:
        if any(kw.lower() in low for kw in keywords):
            return steps
    # 最终兜底：单步 read_file
    return [{"tool_name": "read_file", "params": {"file_path": "{goal}"}, "depends_on": [],
             "description": "读取目标文件", "expected_output": "文件内容"}]


# ============================================================
# 工具链编排器
# ============================================================

class ToolOrchestrator:

    def __init__(self, llm_client: Any = None):
        """llm_client: 可选，应提供 .chat(prompt) -> str 接口。"""
        self.llm_client = llm_client

    # ---- 计划生成 ----

    def plan(self, goal: str, available_tools: List[dict]) -> ExecutionPlan:
        """生成执行计划：优先 LLM，失败则模板引擎兜底。"""
        plan = ExecutionPlan(goal=goal)

        # 尝试 LLM
        llm_steps = self._plan_via_llm(goal, available_tools)
        if llm_steps:
            plan.steps = llm_steps
        else:
            # 回退模板
            plan.steps = self._plan_via_template(goal, available_tools)

        # 验证
        ok, err = self._validate_plan(plan)
        if not ok:
            # 验证失败也回退到模板
            plan.steps = self._plan_via_template(goal, available_tools)
        return plan

    def _plan_via_llm(self, goal: str, available_tools: List[dict]) -> Optional[List[PlanStep]]:
        if self.llm_client is None:
            return None
        tool_desc = json.dumps(available_tools, ensure_ascii=False, indent=2)
        prompt = f"""你是一个任务规划器。根据用户目标和可用工具，生成一个严格 JSON 格式的执行计划。

用户目标: {goal}

可用工具:
{tool_desc}

输出严格 JSON（不要包含任何其他文字，不要 markdown 代码块）:
{{"steps": [
  {{"step_id": 1, "tool_name": "...", "params": {{...}}, "depends_on": [],
    "description": "...", "expected_output": "..."}}
]}}

规则:
- step_id 从 1 开始递增
- depends_on 是该步骤依赖的 step_id 列表，空列表表示无依赖
- 无依赖的步骤不应引用 {step_N.output}
- 保持步骤最小化，最多 5 步"""
        try:
            resp = self.llm_client.chat(prompt)
            data = self._parse_json(resp)
            if data and "steps" in data:
                return [PlanStep(**s) for s in data["steps"]]
        except Exception:
            pass
        return None

    def _plan_via_template(self, goal: str, available_tools: List[dict]) -> List[PlanStep]:
        raw_steps = _match_template(goal)
        tool_names = {t.get("name", "") for t in available_tools}
        steps: List[PlanStep] = []
        for i, rs in enumerate(raw_steps, 1):
            tn = rs["tool_name"]
            # 如果模板工具不在可用列表中，替换为第一个可用工具
            if tn not in tool_names and tool_names:
                tn = next(iter(tool_names))
            steps.append(PlanStep(
                step_id=i,
                tool_name=tn,
                params=rs.get("params", {}),
                depends_on=rs.get("depends_on", []),
                description=rs.get("description", ""),
                expected_output=rs.get("expected_output", ""),
            ))
        return steps

    # ---- 计划执行 ----

    def execute(self, plan: ExecutionPlan,
                tool_executor: Callable[[str, dict], str]) -> List[StepResult]:
        """按拓扑顺序执行计划，支持最多 2 次失败重试。"""
        results: Dict[int, StepResult] = {}
        outputs: Dict[int, str] = {}
        remaining = {s.step_id: s for s in plan.steps}
        max_retries = 2

        while remaining:
            ready = [sid for sid, s in remaining.items()
                     if all(d in results and results[d].success for d in s.depends_on)]
            if not ready:
                # 死锁：剩余步骤的依赖永远不会满足
                for sid in list(remaining.keys()):
                    results[sid] = StepResult(sid, False, error="依赖步骤失败，无法执行")
                    del remaining[sid]
                break

            for sid in sorted(ready):
                step = remaining.pop(sid)
                result = self._execute_step(step, outputs, tool_executor, max_retries)
                results[sid] = result
                if result.success:
                    outputs[sid] = result.output

        return [results[s.step_id] for s in plan.steps]

    def _execute_step(self, step: PlanStep, outputs: Dict[int, str],
                      tool_executor: Callable[[str, dict], str],
                      max_retries: int) -> StepResult:
        params = self._resolve_params(step.params, outputs)
        last_error = ""

        for attempt in range(max_retries + 1):
            try:
                out = tool_executor(step.tool_name, params)
                out_str = str(out)[:2000]
                if self._check_output_ok(out_str, step.expected_output):
                    return StepResult(step.step_id, True, output=out_str,
                                      retry_count=attempt)
                last_error = f"输出不符合预期: {step.expected_output}"
            except Exception as e:
                last_error = str(e)[:500]

        return StepResult(step.step_id, False, error=last_error, retry_count=max_retries)

    def _resolve_params(self, params: dict, outputs: Dict[int, str]) -> dict:
        resolved = {}
        for k, v in params.items():
            if isinstance(v, str):
                resolved[k] = self._sub_placeholders(v, outputs)
            else:
                resolved[k] = v
        return resolved

    def _sub_placeholders(self, text: str, outputs: Dict[int, str]) -> str:
        def _repl(m):
            sid = int(m.group(1))
            return outputs.get(sid, m.group(0))
        return re.sub(r"\{step_(\d+)\.output\}", _repl, text)

    def _check_output_ok(self, output: str, expected: str) -> bool:
        if not expected:
            return True
        # 拆分中英文关键词：中文逐字切分，英文按单词切分
        chinese_chars = re.findall(r'[\u4e00-\u9fff]', expected)
        english_words = re.findall(r'[a-zA-Z0-9_]+', expected.lower())
        keywords = chinese_chars + english_words
        if not keywords:
            return True
        low = output.lower()
        return any(kw in low for kw in keywords)

    # ---- 组合方法 ----

    def plan_and_execute(self, goal: str, available_tools: List[dict],
                         tool_executor: Callable[[str, dict], str]
                         ) -> Tuple[ExecutionPlan, List[StepResult]]:
        plan = self.plan(goal, available_tools)
        results = self.execute(plan, tool_executor)
        return plan, results

    # ---- 摘要 ----

    def get_execution_summary(self, results: List[StepResult]) -> str:
        total = len(results)
        ok = sum(1 for r in results if r.success)
        fail = total - ok
        base = f"共 {total} 步，成功 {ok}，失败 {fail}。"
        if fail:
            failed = [f"步骤{r.step_id}: {r.error[:80]}" for r in results if not r.success]
            base += f" 失败步骤：{'；'.join(failed)}"
        return base

    # ---- 验证 ----

    def _validate_plan(self, plan: ExecutionPlan) -> Tuple[bool, str]:
        ids = {s.step_id for s in plan.steps}
        if len(ids) != len(plan.steps):
            return False, "步骤 ID 不唯一"

        for s in plan.steps:
            for d in s.depends_on:
                if d not in ids:
                    return False, f"步骤 {s.step_id} 依赖了不存在的步骤 {d}"
                if d >= s.step_id:
                    return False, f"步骤 {s.step_id} 不能依赖后续步骤 {d}"

        # 拓扑排序检测环
        in_degree = {s.step_id: len(s.depends_on) for s in plan.steps}
        adj = {s.step_id: [] for s in plan.steps}
        for s in plan.steps:
            for d in s.depends_on:
                adj[d].append(s.step_id)
        q = deque([sid for sid, deg in in_degree.items() if deg == 0])
        visited = 0
        while q:
            node = q.popleft()
            visited += 1
            for nxt in adj[node]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    q.append(nxt)
        if visited != len(plan.steps):
            return False, "执行计划存在循环依赖"

        return True, ""

    # ---- JSON 解析 ----

    @staticmethod
    def _parse_json(text: str) -> Optional[dict]:
        """从 LLM 响应中提取 JSON，容错处理。"""
        candidates = [text]
        # 尝试提取 markdown 代码块中的 JSON
        m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
        if m:
            candidates.insert(0, m.group(1))
        # 尝试提取花括号包裹的 JSON
        m2 = re.search(r"\{[\s\S]*\}", text)
        if m2:
            candidates.insert(0, m2.group(0))
        for c in candidates:
            try:
                return json.loads(c.strip())
            except json.JSONDecodeError:
                continue
        return None

```
