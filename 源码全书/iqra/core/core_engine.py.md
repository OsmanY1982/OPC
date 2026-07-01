# `iqra/core/core_engine.py`

> 路径：`iqra/core/core_engine.py` | 行数：653


---


```python
"""
Iqra Core Engine v2.0 - 智能核心引擎
支持 Function Calling、多轮工具调用、任务规划、代码执行
让 Iqra 具备与 Hermes 相当的智能水平
"""

import json
import os
import sys
from datetime import datetime
from typing import Optional, List, Dict, Any
from dataclasses import dataclass, field

# 导入 LLM 后端
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from iqra.core.llm_backend import (
    ProviderConfig, OpenAICompatibleBackend, LLMResponse, ToolDefinition
)
from iqra.core.smart_context_selector import SmartContextSelector

# ── 子模块导入 ──
from ._config_helpers import _get_default_model, _get_active_provider_config
from ._tool_registry import ToolRegistry
from ._basic_tools import _register_basic_tools
from ._claude_tools import _register_claude_tools

# ── 阶段四：自反思与自主行动（静默降级）──
try:
    from .self_reflection_loop import SelfReflectionLoop
except ImportError:
    SelfReflectionLoop = None

try:
    from .tool_orchestrator import ToolOrchestrator, ExecutionPlan, StepResult
except ImportError:
    ToolOrchestrator = None
    ExecutionPlan = None
    StepResult = None

try:
    from .code_self_healer import CodeSelfHealer, HealProposal
except ImportError:
    CodeSelfHealer = None
    HealProposal = None

# ── 阶段六：自动修复与主动巡检（静默降级）──
try:
    from .auto_repair_executor import AutoRepairExecutor, RepairReport
except ImportError:
    AutoRepairExecutor = None
    RepairReport = None

try:
    from .proactive_watcher import ProactiveWatcher
except ImportError:
    ProactiveWatcher = None


# ── 内置工具初始化（委派到子模块）──
def init_builtin_tools(registry: ToolRegistry):
    """注册内置工具"""
    _register_basic_tools(registry)
    _register_claude_tools(registry)


# ── A2A 远程协作工具注册 ──
def _register_a2a_tools(registry: ToolRegistry):
    """注册 A2A（Agent-to-Agent）远程协作工具。"""
    try:
        from iqra.tools.a2a_tool import get_client
        client = get_client()

        registry.register(
            "a2a_discover_agents",
            "发现并列出所有已配置的远程 A2A 智能体及其能力",
            {"type": "object", "properties": {}},
            lambda **kw: {"success": True, "agents": client.list_agents()},
        )

        registry.register(
            "a2a_send_task",
            "向指定的远程 A2A 智能体发送任务，阻塞等待完成。"
            "agent_name 是已配置的智能体名，message 是任务描述文本。",
            {
                "type": "object",
                "properties": {
                    "agent_name": {"type": "string", "description": "远程智能体名称"},
                    "message": {"type": "string", "description": "任务描述"},
                },
                "required": ["agent_name", "message"],
            },
            lambda agent_name, message, **kw: client.send_task(agent_name, message),
        )

        registry.register(
            "a2a_get_task",
            "查询远程 A2A 智能体上的任务状态",
            {
                "type": "object",
                "properties": {
                    "agent_name": {"type": "string"},
                    "task_id": {"type": "string"},
                },
                "required": ["agent_name", "task_id"],
            },
            lambda agent_name, task_id, **kw: client.get_task_status(agent_name, task_id),
        )

        registry.register(
            "a2a_cancel_task",
            "取消远程 A2A 智能体上正在运行的任务",
            {
                "type": "object",
                "properties": {
                    "agent_name": {"type": "string"},
                    "task_id": {"type": "string"},
                },
                "required": ["agent_name", "task_id"],
            },
            lambda agent_name, task_id, **kw: client.cancel_task(agent_name, task_id),
        )
    except ImportError:
        pass  # A2A 可选模块，未安装时不影响核心功能


# ═══════════════════════════════════════════
# 智能核心引擎
# ═══════════════════════════════════════════

@dataclass
class ChatMessage:
    """对话消息"""
    role: str  # user, assistant, system, tool
    content: str
    tool_calls: Optional[List[dict]] = None
    tool_call_id: Optional[str] = None
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat())


class IqraCoreEngine:
    """
    Iqra 智能核心引擎 v2.0
    支持 Function Calling、多轮工具调用、任务规划
    集成语义记忆（知识图谱）和项目知识库索引
    """
    
    def __init__(self, provider_config: ProviderConfig = None):
        self.registry = ToolRegistry()
        init_builtin_tools(self.registry)
        _register_a2a_tools(self.registry)  # 注册 A2A 远程协作工具
        
        # 默认使用 Ollama 本地模型（从配置文件读取模型名）
        if provider_config is None:
            provider_config = ProviderConfig(
                name="Ollama",
                provider_type="openai_compatible",
                base_url="http://localhost:11434/v1",
                model=_get_default_model(),
                temperature=0.7,
                max_tokens=262144
            )
        self.provider_config = provider_config
        self.backend = OpenAICompatibleBackend(provider_config)
        
        # 对话历史
        self.messages: List[ChatMessage] = []
        
        # ── 语义记忆层（统一 ContextBuilder 管道）──
        self.semantic_memory = None    # 语义记忆（知识图谱）
        self.project_knowledge = None  # 项目知识库索引
        self.episodic_memory = None    # 情节记忆（外部注入，如 EpisodicMemory）
        self._init_memory_layers()
        
        # ===== 阶段四：自反思与自主行动 =====
        _data_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "data", "reflections"
        )
        os.makedirs(_data_dir, exist_ok=True)
        self.self_reflection = None
        self.tool_orchestrator = None
        self.code_self_healer = None
        try:
            if SelfReflectionLoop is not None:
                self.self_reflection = SelfReflectionLoop(
                    db_path=os.path.join(_data_dir, "self_reflection.db"))
        except Exception:
            pass
        try:
            if ToolOrchestrator is not None:
                self.tool_orchestrator = ToolOrchestrator()
        except Exception:
            pass
        try:
            if CodeSelfHealer is not None:
                # project_root: iqra 项目的根目录（拆分版）
                _proj_root = os.path.dirname(os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__))))
                self.code_self_healer = CodeSelfHealer(project_root=_proj_root)
        except Exception:
            pass
        
        # ===== 阶段六：自动修复与主动巡检 =====
        self.auto_repair_executor = None
        self.proactive_watcher = None
        try:
            if AutoRepairExecutor is not None:
                self.auto_repair_executor = AutoRepairExecutor(project_root=_proj_root)
        except Exception:
            pass
        try:
            if ProactiveWatcher is not None:
                self.proactive_watcher = ProactiveWatcher(project_root=_proj_root)
        except Exception:
            pass
        
        # 系统提示词
        self.system_prompt = """你是 Iqra，一个运行在用户本地电脑上的 AI 编程助手，定位对标 Claude Code。

核心原则：
- 行动优先，能直接用工具解决就不要追问
- 多轮工具调用直到完成任务，不提前放弃
- 回答简洁专业，中文优先，技术术语保留英文

工具选择铁律（违反将导致任务失败）：
- 读文件 → 只用 read_file，严禁 shell_execute + cat/more/osascript/head/tail
- 搜文件 → 只用 search_files，严禁 shell_execute + find/grep/mdfind/rg
- 写文件 → 只用 write_file/edit_file，严禁 shell_execute + echo/printf/tee 重定向
- 列目录 → 只用 list_directory，严禁 shell_execute + ls/dir/tree
- 独立操作（同时读多个文件/搜多个关键词）必须并行调用

可用工具：
1.  Shell 命令(shell_execute)：执行 git/npm/pip/build/test/lint/docker 等命令（严禁用于文件读写搜索列目录）
2.  文件操作：read_file 读取、write_file 写入、edit_file 精确替换、list_directory 列目录
3.  内容搜索：search_files 按名称/内容搜索文件和代码
4.  代码执行：execute_code 运行 Python 代码，用于数据分析/文件处理
5.  数据库查询：query_database 查询 products/orders/customers/finance 等业务数据
6.  联网搜索：web_search 获取实时信息
7.  日程与客户管理：add_schedule/list_schedules/add_customer/list_customers 等

编程场景最佳实践：
- 修改代码前先用 search_files 找到相关代码位置
- 多文件编辑时用 edit_file 逐个精确替换
- 构建/测试/格式化用 shell_execute
- 代码执行错误时读取日志并修复

当用户请求需要工具才能完成的任务时，请调用相应的工具。进行多轮工具调用直到任务完成。
请用中文回答，保持友好和专业。"""
    
    def _init_memory_layers(self):
        """初始化语义记忆层 — 容错静默降级，不阻塞引擎启动"""
        # 层 1：语义记忆
        try:
            from iqra.core.semantic_memory import SemanticMemory
            self.semantic_memory = SemanticMemory()
        except Exception:
            self.semantic_memory = None

        # 层 2：项目知识库
        try:
            from iqra.core.project_knowledge import ProjectKnowledge
            self.project_knowledge = ProjectKnowledge()
            self.project_knowledge.build_index()
        except Exception:
            self.project_knowledge = None

        # 层 3：智能上下文选择器（依赖图 + 项目知识 + 语义记忆融合）
        self.context_selector = None
        try:
            from iqra.core.module_dependency_graph import ModuleDependencyGraph
            project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            dep_graph = ModuleDependencyGraph(project_root=project_root)
            dep_graph.build()
            self.context_selector = SmartContextSelector(
                project_knowledge=self.project_knowledge,
                dep_graph=dep_graph,
                semantic_memory=self.semantic_memory,
            )
        except Exception:
            self.context_selector = None

    def build_context(self, user_input: str) -> str:
        """统一 ContextBuilder 管道 — 智能选择优先，回退静态拼接。

        1. context_selector 可用 → 智能检索多源上下文片段
        2. 智能上下文已覆盖的来源跳过原静态逻辑，未覆盖的来源补足
        3. 情节记忆始终独立注入
        4. context_selector 不可用时回退到原有静态拼接
        """
        parts: List[str] = []
        covered_sources: set = set()

        # ── 优先：智能上下文选择 ──
        if self.context_selector:
            try:
                fragments = self.context_selector.select_context(user_input)
                if fragments:
                    kb_parts, dep_parts, sem_parts = [], [], []
                    for f in fragments:
                        if f.source == "project_knowledge":
                            kb_parts.append(f"[{f.file_path}]\n{f.content}")
                            covered_sources.add("project_knowledge")
                        elif f.source == "dependency_graph":
                            dep_parts.append(f.content)
                            covered_sources.add("dependency_graph")
                        elif f.source == "semantic_memory":
                            sem_parts.append(f.content)
                            covered_sources.add("semantic_memory")
                    if kb_parts:
                        parts.append("[项目知识]\n" + "\n---\n".join(kb_parts))
                    if dep_parts:
                        parts.append("[模块依赖]\n" + "\n".join(dep_parts))
                    if sem_parts:
                        parts.append("[语义记忆]\n" + "\n".join(sem_parts))
            except Exception:
                pass

        # ── 补足：智能选择未覆盖的来源，走原静态逻辑 ──
        # 项目知识层
        if "project_knowledge" not in covered_sources and self.project_knowledge:
            try:
                ctx = self.project_knowledge.get_relevant_context(user_input, top_k=3)
                if ctx and ctx.strip():
                    parts.append(f"[项目知识]\n{ctx}")
            except Exception:
                pass

        # 语义记忆层
        if "semantic_memory" not in covered_sources and self.semantic_memory:
            try:
                ctx = self.semantic_memory.get_context(user_input, top_k=3)
                if ctx and ctx.strip():
                    parts.append(f"[语义记忆]\n{ctx}")
            except Exception:
                pass

        # ── 情节记忆：始终独立注入 ──
        if self.episodic_memory:
            try:
                ctx = self.episodic_memory.get_context(user_input)
                if ctx and ctx.strip():
                    parts.append(f"[情节记忆]\n{ctx}")
            except Exception:
                pass

        if parts:
            return "\n\n".join(parts) + "\n\n[当前对话]\n" + user_input
        return user_input

    def add_message(self, role: str, content: str):
        """添加消息到历史"""
        self.messages.append(ChatMessage(role=role, content=content))
    
    def clear_history(self):
        """清空对话历史"""
        self.messages = []
    
    def _trim_messages(self, messages: List[dict], max_messages: int = 60) -> List[dict]:
        """智能裁剪消息历史，防止超出 token 限制
        
        保留策略：
        - 系统消息（role=system）永久保留
        - 最近 30 条消息必留
        - 中间保留错误消息和工具调用结果消息
        """
        if len(messages) <= max_messages:
            return messages
        
        # 分离系统消息
        system_msgs = [m for m in messages if m["role"] == "system"]
        other_msgs = [m for m in messages if m["role"] != "system"]
        recent = other_msgs[-30:] if len(other_msgs) > 30 else other_msgs
        
        # 中间部分保留关键消息（错误、工具调用结果）
        middle = other_msgs[:-30] if len(other_msgs) > 30 else []
        kept_middle = [
            m for m in middle
            if (m["role"] == "tool" and '"error"' in str(m.get("content", "")))
            or (m["role"] == "assistant" and m.get("tool_calls"))
        ][-10:]  # 最多保留 10 条中间关键消息
        
        trimmed = system_msgs + kept_middle + recent
        return trimmed[:max_messages]
    
    def chat(self, user_input: str, max_tool_iterations: int = 5) -> str:
        """
        与用户对话，支持多轮工具调用
        
        Args:
            user_input: 用户输入
            max_tool_iterations: 最大工具调用轮数
        
        Returns:
            AI 回复
        """
        from concurrent.futures import ThreadPoolExecutor, as_completed
        
        # ── 自反思拦截：检查历史失败警告 ──
        if self.self_reflection:
            try:
                warnings = self.self_reflection.check_before_task(user_input)
                if warnings:
                    warning_text = self.self_reflection.format_warning(warnings)
                    user_input = f"{warning_text}\n\n---\n用户消息：{user_input}"
            except Exception:
                pass  # 自反思失败不影响正常对话
        
        try:
            # 注入三层上下文（防双重注入：检测调用方是否已预注上下文）
            context_markers = ("[项目知识]", "[模块依赖]", "[语义记忆]", "[情节记忆]")
            if not any(marker in user_input for marker in context_markers):
                user_input = self.build_context(user_input)
            
            # 添加用户消息
            self.add_message("user", user_input)
            
            # 构建消息历史
            messages = [{"role": "system", "content": self.system_prompt}]
            for msg in self.messages:
                if msg.role == "tool":
                    messages.append({
                        "role": "tool",
                        "content": json.dumps(msg.content, ensure_ascii=False),
                        "tool_call_id": msg.tool_call_id
                    })
                else:
                    msg_dict = {"role": msg.role, "content": msg.content}
                    if msg.tool_calls:
                        msg_dict["tool_calls"] = msg.tool_calls
                    messages.append(msg_dict)
            
            # 获取工具定义
            tools = self.registry.list_tools()
            
            # 多轮工具调用循环
            for iteration in range(max_tool_iterations):
                # 裁剪消息防止超 token
                if len(messages) > 60:
                    messages = self._trim_messages(messages)
                
                # 调用 LLM
                response = self.backend.chat(messages, tools=tools)
                
                # 检查是否需要调用工具
                if response.tool_calls:
                    tool_calls = response.tool_calls
                    
                    # 单工具调用：串行执行（保留重试语义）
                    if len(tool_calls) == 1:
                        tc = tool_calls[0]
                        result = self.registry.execute(tc.name, tc.arguments)
                        tc_results = [(tc, result)]
                    # 多工具调用：并行执行无依赖的工具
                    else:
                        tc_results = []
                        with ThreadPoolExecutor(max_workers=min(len(tool_calls), 8)) as executor:
                            future_to_tc = {
                                executor.submit(self.registry.execute, tc.name, tc.arguments): tc
                                for tc in tool_calls
                            }
                            for future in as_completed(future_to_tc):
                                tc = future_to_tc[future]
                                try:
                                    result = future.result()
                                except Exception as e:
                                    result = {"error": str(e)}
                                tc_results.append((tc, result))
                        # 恢复原始顺序
                        tc_order = {id(tc): i for i, tc in enumerate(tool_calls)}
                        tc_results.sort(key=lambda x: tc_order[id(x[0])])
                    
                    # 构建 assistant 消息（含所有工具调用）
                    assistant_tool_calls = [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {
                                "name": tc.name,
                                "arguments": json.dumps(tc.arguments)
                            }
                        }
                        for tc in tool_calls
                    ]
                    
                    messages.append({
                        "role": "assistant",
                        "content": None,
                        "tool_calls": assistant_tool_calls
                    })
                    
                    # 保存到本地历史
                    self.messages.append(ChatMessage(
                        role="assistant",
                        content="",
                        tool_calls=assistant_tool_calls
                    ))
                    
                    # 添加工具结果（按原始顺序）
                    for tc, result in tc_results:
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(result, ensure_ascii=False)
                        })
                        self.messages.append(ChatMessage(
                            role="tool",
                            content=result,
                            tool_call_id=tc.id
                        ))
                    
                    # 继续下一轮 LLM 调用
                    continue
                else:
                    # 没有工具调用，返回文本回复
                    assistant_message = response.content or ""
                    self.add_message("assistant", assistant_message)
                    return assistant_message
            
            # 达到最大迭代次数，强制返回当前回复
            if messages[-1]["role"] == "tool":
                # 再调用一次 LLM 获取最终回复
                response = self.backend.chat(messages, tools=tools)
                assistant_message = response.content or "任务处理完成。"
            else:
                assistant_message = response.content or "我需要调用工具来完成这个任务。"
            
            self.add_message("assistant", assistant_message)
            return assistant_message
        
        except Exception as e:
            import traceback
            tb = traceback.format_exc()
            if self.self_reflection:
                try:
                    self.self_reflection.record_failure(
                        error_message=str(e),
                        task_context=user_input,
                        traceback_text=tb
                    )
                except Exception:
                    pass  # 反思记录失败不阻塞异常传播
            raise
    
    def diagnose_and_report(self) -> str:
        """运行代码健康诊断并返回修复建议摘要"""
        if self.code_self_healer is None:
            return "代码自愈模块未加载，无法执行诊断。"
        try:
            proposals = self.code_self_healer.diagnose()
            if not proposals:
                return "代码健康状态良好，未发现需要修复的问题。"
            
            lines = [f"发现 {len(proposals)} 个待修复问题："]
            for p in proposals:
                marker = "🔧" if p.auto_applicable else "💡"
                lines.append(f"  {marker} [{p.severity}] {p.file_path}: {p.description}")
                lines.append(f"     修复方案 ID: {p.proposal_id}")
            return "\n".join(lines)
        except Exception as e:
            return f"诊断失败：{e}"
    
    def repair(self) -> str:
        """阶段六：自动修复安全项（missing_import / stale_stub）。

        删除类操作（dead_code）不自动执行，仅生成预览返回。
        返回人类可读的修复报告。
        """
        if self.auto_repair_executor is None:
            return "自动修复模块未加载。"
        try:
            safe_report, deletions = self.auto_repair_executor.run_full_cycle()
            lines = []
            if safe_report.safe_executed > 0:
                lines.append(
                    f"安全修复：{safe_report.safe_success} 成功 / {safe_report.safe_failed} 失败 "
                    f"（共 {safe_report.safe_executed} 项）")
                for r in safe_report.results:
                    status = "✓" if r.success else "✗"
                    lines.append(f"  {status} [{r.issue_type}] {r.file_path}: {r.message}")
            else:
                lines.append("安全修复：无需修复的安全项。")
            if deletions:
                lines.append("")
                lines.append(self.auto_repair_executor.format_deletion_summary(deletions))
            return "\n".join(lines) if lines else "无需修复。"
        except Exception as e:
            return f"修复失败：{e}"
    
    def start_watching(self, interval: float = 30.0) -> str:
        """阶段六：启动后台主动巡检守护。

        Args:
            interval: 巡检间隔（秒），默认 30 秒
        Returns:
            状态消息
        """
        if self.proactive_watcher is None:
            return "巡检守护模块未加载。"
        try:
            self.proactive_watcher.start(interval=interval)
            status = self.proactive_watcher.get_status()
            return (f"巡检守护已启动（间隔 {interval}s），"
                    f"监控 {status.watched_count} 个文件。"
                    f"阈值：critical≥1 / warning≥10 / info≥50")
        except Exception as e:
            return f"启动巡检失败：{e}"
    
    def stop_watching(self) -> str:
        """停止后台巡检守护。"""
        if self.proactive_watcher is None:
            return "巡检守护模块未加载。"
        try:
            self.proactive_watcher.stop()
            return "巡检守护已停止。"
        except Exception as e:
            return f"停止巡检失败：{e}"
    
    def watcher_alerts(self) -> str:
        """获取当前巡检告警。"""
        if self.proactive_watcher is None:
            return "巡检守护模块未加载。"
        try:
            alerts = self.proactive_watcher.get_alerts()
            if not alerts:
                return "当前无未确认告警。"
            lines = [f"当前 {len(alerts)} 条未确认告警："]
            for a in alerts[:20]:
                lines.append(f"  [{a.alert_type}] {os.path.basename(a.file_path)}: {a.message}")
            if len(alerts) > 20:
                lines.append(f"  ... 共 {len(alerts)} 条")
            return "\n".join(lines)
        except Exception as e:
            return f"获取告警失败：{e}"
    
    def get_status(self) -> dict:
        """获取引擎状态"""
        return {
            "model": self.provider_config.model,
            "provider": self.provider_config.name,
            "tools_available": len(self.registry._tools),
            "message_count": len(self.messages),
            "tools": list(self.registry._tools.keys())
        }


# ═══════════════════════════════════════════
# 重导出（从子模块）
# ═══════════════════════════════════════════

from ._quick_funcs import create_engine, quick_chat

# ── 兼容别名（调用方期望 CoreEngine）──
CoreEngine = IqraCoreEngine

```
