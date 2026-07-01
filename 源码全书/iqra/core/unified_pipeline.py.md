# `iqra/core/unified_pipeline.py`

> 路径：`iqra/core/unified_pipeline.py` | 行数：472


---


```python
"""
Unified Pipeline v1.0 —— 全栈推理与自主工作流。

单入口 run(task) 串联阶段一～四全部模块：
  前置 → 自反思拦截 + 代码健康巡检
  构建 → 智能上下文（依赖图/项目知识/语义记忆融合）
  执行 → 复杂任务走 ToolOrchestrator 编排，简单任务走标准 chat
  后置 → 失败模式学习 + 健康报告

用法:
    from iqra.core.unified_pipeline import UnifiedPipeline
    pipe = UnifiedPipeline()
    result = pipe.run("在 iqra 项目中新增一个代码格式化工具")
    print(pipe.status())
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# ── 引擎 / 阶段三 ──
from iqra.core.core_engine import IqraCoreEngine
from iqra.core.smart_context_selector import SmartContextSelector, ContextFragment
from iqra.core.module_dependency_graph import ModuleDependencyGraph

# ── 阶段四：静默降级 ──
try:
    from iqra.core.self_reflection_loop import SelfReflectionLoop
except ImportError:
    SelfReflectionLoop = None
try:
    from iqra.core.tool_orchestrator import ToolOrchestrator
except ImportError:
    ToolOrchestrator = None
try:
    from iqra.core.code_self_healer import CodeSelfHealer
except ImportError:
    CodeSelfHealer = None

# ── 阶段六：静默降级 ──
try:
    from iqra.core.auto_repair_executor import AutoRepairExecutor, RepairReport, DeletionPreview
except ImportError:
    AutoRepairExecutor = None
    RepairReport = None
    DeletionPreview = None
try:
    from iqra.core.proactive_watcher import ProactiveWatcher, WatcherAlert
except ImportError:
    ProactiveWatcher = None
    WatcherAlert = None


# ═══════════════════════════════════════════
# 管道执行记录
# ═══════════════════════════════════════════

@dataclass
class PipelineResult:
    """统一管道执行结果。"""
    task: str
    success: bool
    output: str
    phases: Dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0
    warnings_count: int = 0
    heals_found: int = 0
    context_size: int = 0
    orchestrator_used: bool = False
    timestamp: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M:%S"))


# ═══════════════════════════════════════════
# 统一管道
# ═══════════════════════════════════════════

class UnifiedPipeline:
    """全栈推理管道 —— 串联阶段一～四所有模块。"""

    def __init__(self, project_root: str = None):
        if project_root is None:
            project_root = os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__))))
        self.project_root: str = project_root

        # 阶段三基础设施
        self.dep_graph: Optional[ModuleDependencyGraph] = None
        self.context_selector: Optional[SmartContextSelector] = None

        # 阶段四模块
        self.self_reflection: Optional[SelfReflectionLoop] = None
        self.tool_orchestrator: Optional[ToolOrchestrator] = None
        self.code_self_healer: Optional[CodeSelfHealer] = None

        # 阶段六模块
        self.auto_repair: Optional[AutoRepairExecutor] = None
        self.watcher: Optional[ProactiveWatcher] = None
        self._deletion_queue: List[DeletionPreview] = []

        # 核心引擎
        self.engine: Optional[IqraCoreEngine] = None

        # 统计
        self.total_tasks: int = 0
        self.total_success: int = 0
        self.total_failures: int = 0
        self.total_warnings_issued: int = 0
        self._bootstrapped: bool = False

    # ── 启动 ─────────────────────────────────

    def bootstrap(self) -> Dict[str, Any]:
        """初始化所有阶段模块，返回状态字典。"""
        if self._bootstrapped:
            return self.status()

        status: Dict[str, Any] = {"project_root": self.project_root}

        # ── 阶段三：依赖图 + 上下文选择器 ──
        try:
            self.dep_graph = ModuleDependencyGraph(project_root=self.project_root)
            self.dep_graph.build()
            status["dep_graph"] = "ok"
        except Exception as e:
            status["dep_graph"] = f"failed: {e}"

        try:
            self.context_selector = SmartContextSelector(
                dep_graph=self.dep_graph,
                project_knowledge=None,   # 由 engine 内部管理
                semantic_memory=None,
            )
            status["context_selector"] = "ok"
        except Exception as e:
            status["context_selector"] = f"failed: {e}"

        # ── 阶段四：自反思 / 编排器 / 代码自愈 ──
        _data_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data", "reflections"
        )
        os.makedirs(_data_dir, exist_ok=True)

        try:
            if SelfReflectionLoop is not None:
                self.self_reflection = SelfReflectionLoop(
                    db_path=os.path.join(_data_dir, "pipeline_reflection.db"))
                status["self_reflection"] = "ok"
            else:
                status["self_reflection"] = "not_available"
        except Exception as e:
            status["self_reflection"] = f"failed: {e}"

        try:
            if ToolOrchestrator is not None:
                self.tool_orchestrator = ToolOrchestrator()
                status["tool_orchestrator"] = "ok"
            else:
                status["tool_orchestrator"] = "not_available"
        except Exception as e:
            status["tool_orchestrator"] = f"failed: {e}"

        try:
            if CodeSelfHealer is not None:
                self.code_self_healer = CodeSelfHealer(project_root=self.project_root)
                status["code_self_healer"] = "ok"
            else:
                status["code_self_healer"] = "not_available"
        except Exception as e:
            status["code_self_healer"] = f"failed: {e}"

        # ── 阶段六：自动修复 + 巡检 ──
        try:
            if AutoRepairExecutor is not None:
                self.auto_repair = AutoRepairExecutor(project_root=self.project_root)
                status["auto_repair"] = "ok"
            else:
                status["auto_repair"] = "not_available"
        except Exception as e:
            status["auto_repair"] = f"failed: {e}"

        try:
            if ProactiveWatcher is not None:
                self.watcher = ProactiveWatcher(project_root=self.project_root)
                status["proactive_watcher"] = "ok"
            else:
                status["proactive_watcher"] = "not_available"
        except Exception as e:
            status["proactive_watcher"] = f"failed: {e}"

        # ── 核心引擎 ──
        try:
            self.engine = IqraCoreEngine()
            status["engine"] = f"ok ({self.engine.provider_config.model})"
        except Exception as e:
            status["engine"] = f"failed: {e}"

        self._bootstrapped = True
        return status

    # ── 主入口 ──────────────────────────────

    def run(self, task: str, use_orchestrator: bool = False) -> PipelineResult:
        """执行一条任务，走完整流水线。

        阶段一/二能力已内化在项目结构本身（代码清理、大文件拆分、
        主题统一），无需额外步骤。管道从阶段三（上下文）开始串联。

        Args:
            task: 用户自然语言任务描述
            use_orchestrator: True 时复杂任务走 ToolOrchestrator 编排

        Returns:
            PipelineResult 含产出文本和各阶段状态
        """
        if not self._bootstrapped:
            self.bootstrap()
        t0 = time.time()
        result = PipelineResult(task=task, success=False, output="")
        self.total_tasks += 1

        # ──── Phase 1: 前置 ───────────────────────────────
        result.phases["pre"] = self._phase_pre(task)

        # ──── Phase 2: 上下文构建 ─────────────────────────
        ctx, ctx_size = self._phase_context(task)
        result.context_size = ctx_size
        result.phases["context"] = {"size": ctx_size}
        full_input = f"{ctx}\n\n[任务]\n{task}" if ctx else task

        # ──── Phase 3: 执行 ───────────────────────────────
        try:
            if use_orchestrator and self.tool_orchestrator:
                output = self._phase_orchestrate(full_input)
                result.orchestrator_used = True
            elif self.engine:
                output = self.engine.chat(full_input)
            else:
                output = "引擎未启动，无法执行。"
                result.phases["exec"] = "engine_not_available"
                return result
            result.output = output
            result.success = True
            self.total_success += 1
        except Exception as e:
            result.output = str(e)
            result.success = False
            self.total_failures += 1
            result.phases["exec"] = {"error": str(e)}
            # 自反思记录
            if self.self_reflection:
                import traceback
                try:
                    self.self_reflection.record_failure(
                        error_message=str(e),
                        task_context=task,
                        traceback_text=traceback.format_exc(),
                    )
                except Exception:
                    pass
            return result

        # ──── Phase 4: 后置 ───────────────────────────────
        result.phases["post"] = self._phase_post(task, result.success)
        result.elapsed_ms = (time.time() - t0) * 1000
        return result

    # ── 各阶段实现 ────────────────────────────

    def _phase_pre(self, task: str) -> Dict[str, Any]:
        """前置阶段：自反思拦截 + 代码健康巡检。"""
        phase: Dict[str, Any] = {}

        # 自反思拦截
        if self.self_reflection:
            try:
                warnings = self.self_reflection.check_before_task(task)
                phase["reflection_warnings"] = len(warnings)
                self.total_warnings_issued += len(warnings)
            except Exception as e:
                phase["reflection_warnings"] = f"error: {e}"
        else:
            phase["reflection_warnings"] = "n/a"

        # 代码健康快检（仅统计，不全量诊断）
        if self.code_self_healer:
            try:
                proposals = self.code_self_healer.diagnose()
                phase["health_issues"] = len(proposals)
                phase["heal_severity"] = {
                    "critical": sum(1 for p in proposals if p.severity == "critical"),
                    "warning": sum(1 for p in proposals if p.severity == "warning"),
                    "info": sum(1 for p in proposals if p.severity == "info"),
                }
            except Exception as e:
                phase["health_issues"] = f"error: {e}"
        else:
            phase["health_issues"] = "n/a"

        return phase

    def _phase_context(self, task: str) -> Tuple[str, int]:
        """上下文构建阶段：合并智能选择 + 静态回退。"""
        if not self.context_selector:
            return "", 0
        try:
            fragments = self.context_selector.select_context(task)
            if not fragments:
                return "", 0
            lines = []
            for frag in fragments:
                lines.append(f"[{frag.source}] {frag.file_path}\n{frag.content}")
            ctx = "\n---\n".join(lines)
            return ctx, len(ctx)
        except Exception:
            return "", 0

    def _phase_orchestrate(self, full_input: str) -> str:
        """编排器阶段：LLM 规划 → DAG 执行。"""
        if not self.tool_orchestrator:
            return "编排器不可用。"
        return self.tool_orchestrator.orchestrate(full_input)

    def _phase_post(self, task: str, success: bool) -> Dict[str, Any]:
        """后置阶段：自动修复安全项 + 健康报告摘要 + 删除队列更新。"""
        phase: Dict[str, Any] = {"success": success}

        # 阶段六：自动修复安全项（missing_import / stale_stub）
        if self.auto_repair and success:
            try:
                safe_report, deletions = self.auto_repair.run_full_cycle()
                phase["auto_repair"] = {
                    "safe_executed": safe_report.safe_executed,
                    "safe_success": safe_report.safe_success,
                    "safe_failed": safe_report.safe_failed,
                }
                self._deletion_queue = deletions
            except Exception as e:
                phase["auto_repair"] = f"error: {e}"
        else:
            phase["auto_repair"] = "n/a"

        # 健康报告
        if self.code_self_healer:
            try:
                proposals = self.code_self_healer.diagnose()
                phase["pending_heals"] = len(proposals)
            except Exception as e:
                phase["pending_heals"] = f"error: {e}"
        else:
            phase["pending_heals"] = "n/a"
        return phase

    # ── 运维接口 ──────────────────────────────

    def diagnose(self) -> str:
        """执行完整代码健康诊断并返回人类可读摘要。"""
        if self.code_self_healer is None:
            return "代码自愈模块未加载。"
        try:
            proposals = self.code_self_healer.diagnose()
            if not proposals:
                return "代码健康状况良好，无需修复。"
            lines = [f"发现 {len(proposals)} 个待修复问题："]
            for p in proposals:
                marker = "AUTO" if p.auto_applicable else "MANUAL"
                lines.append(
                    f"  [{p.severity} | {marker}] {p.file_path}: {p.description}")
            return "\n".join(lines)
        except Exception as e:
            return f"诊断失败：{e}"
    
    def repair(self) -> str:
        """阶段六：自动修复安全项并返回报告。删除类操作仅预览。"""
        if self.auto_repair is None:
            return "自动修复模块未加载。"
        try:
            safe_report, deletions = self.auto_repair.run_full_cycle()
            self._deletion_queue = deletions
            lines = []
            if safe_report.safe_executed > 0:
                lines.append(
                    f"安全修复：{safe_report.safe_success}/{safe_report.safe_executed} "
                    f"成功（{safe_report.safe_failed} 失败）")
                for r in safe_report.results:
                    lines.append(f"  {'✓' if r.success else '✗'} [{r.issue_type}] {r.file_path}")
            else:
                lines.append("安全修复：无需修复。")
            if deletions:
                lines.append("")
                lines.append(self.auto_repair.format_deletion_summary(deletions))
            return "\n".join(lines) if lines else "无需修复。"
        except Exception as e:
            return f"修复失败：{e}"
    
    def pending_deletions(self) -> List[DeletionPreview]:
        """返回当前待确认的删除队列。"""
        return self._deletion_queue
    
    def start_watching(self, interval: float = 30.0) -> str:
        """启动后台巡检守护。"""
        if self.watcher is None:
            return "巡检守护模块未加载。"
        try:
            self.watcher.start(interval=interval)
            s = self.watcher.get_status()
            return (f"巡检守护已启动（间隔 {interval}s），"
                    f"监控 {s.watched_count} 个文件。")
        except Exception as e:
            return f"启动失败：{e}"
    
    def stop_watching(self) -> str:
        if self.watcher:
            self.watcher.stop()
            return "巡检守护已停止。"
        return "巡检守护未启动。"
    
    def watcher_alerts(self) -> str:
        if self.watcher is None:
            return "巡检守护未加载。"
        alerts = self.watcher.get_alerts()
        if not alerts:
            return "无未确认告警。"
        lines = [f"{len(alerts)} 条告警："]
        for a in alerts[:15]:
            lines.append(f"  [{a.alert_type}] {os.path.basename(a.file_path)}: {a.message}")
        return "\n".join(lines)

    def status(self) -> Dict[str, Any]:
        """获取管道完整状态。"""
        return {
            "bootstrapped": self._bootstrapped,
            "project_root": self.project_root,
            "modules": {
                "dep_graph": self.dep_graph is not None,
                "context_selector": self.context_selector is not None,
                "self_reflection": self.self_reflection is not None,
                "tool_orchestrator": self.tool_orchestrator is not None,
                "code_self_healer": self.code_self_healer is not None,
                "auto_repair": self.auto_repair is not None,
                "proactive_watcher": self.watcher is not None,
                "engine": self.engine is not None,
            },
            "stats": {
                "total_tasks": self.total_tasks,
                "success": self.total_success,
                "failures": self.total_failures,
                "warnings": self.total_warnings_issued,
            },
            "deletion_queue": len(self._deletion_queue),
            "engine_status": self.engine.get_status() if self.engine else None,
        }

    def benchmark(self, tasks: List[str]) -> List[PipelineResult]:
        """批量基准测试，返回每个任务的结果列表。"""
        return [self.run(t) for t in tasks]


# ═══════════════════════════════════════════
# 快速入口
# ═══════════════════════════════════════════

def run_task(task: str, project_root: str = None) -> PipelineResult:
    """一键执行单条任务。"""
    pipe = UnifiedPipeline(project_root=project_root)
    pipe.bootstrap()
    return pipe.run(task)

```
