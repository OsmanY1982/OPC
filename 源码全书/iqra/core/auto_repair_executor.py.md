# `iqra/core/auto_repair_executor.py`

> 路径：`iqra/core/auto_repair_executor.py` | 行数：435


---


```python
"""
Auto Repair Executor v1.0 —— 自动修复执行器。

接收 CodeSelfHealer 的 HealProposal 列表，按安全等级分发：
  🟢 安全操作（自动执行）：
     - missing_import → AST 补全缺失 import
     - stale_stub → 改写循环自导入
  验证：每修一个文件立即 py_compile，失败自动回滚（从备份恢复）
  
  🔴 删除操作（必须用户确认）：
     - dead_code → 读取文件摘要，列出路径/用途/删除理由，弹窗确认
     严禁在执行器内部直接删除任何文件或代码块

用法:
    from iqra.core.auto_repair_executor import AutoRepairExecutor
    exe = AutoRepairExecutor(project_root="...")
    
    # 阶段 1：安全修复自动执行
    report = exe.execute_safe(proposals)
    
    # 阶段 2：删除类先预览再等确认
    deletions = exe.prepare_deletions(proposals)
    # → 展示给用户，用户确认后调用 exe.execute_deletions(deletions, confirmed_ids)
"""

from __future__ import annotations

import ast
import difflib
import hashlib
import os
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

# ── 阶段四类型 ──
try:
    from iqra.core.code_self_healer import HealProposal, CodeSelfHealer
except ImportError:
    HealProposal = None
    CodeSelfHealer = None

# ═══════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════

@dataclass
class RepairResult:
    """单项修复结果。"""
    proposal_id: str
    file_path: str
    issue_type: str
    success: bool
    message: str
    py_compile_ok: Optional[bool] = None
    backup_path: Optional[str] = None
    diff_preview: str = ""


@dataclass
class RepairReport:
    """修复报告。"""
    total: int = 0
    safe_executed: int = 0
    safe_success: int = 0
    safe_failed: int = 0
    deletions_pending: int = 0
    results: List[RepairResult] = field(default_factory=list)
    timestamp: str = field(default_factory=lambda: time.strftime("%Y-%m-%d %H:%M:%S"))


@dataclass
class DeletionPreview:
    """删除预览 —— 展示给用户确认。"""
    proposal_id: str
    file_path: str
    severity: str
    reason: str              # 为什么判定为死代码
    file_summary: str        # 文件前 15 行摘要（是什么文件）
    file_size_bytes: int = 0
    last_modified: str = ""


# ═══════════════════════════════════════════
# 工具函数
# ═══════════════════════════════════════════

def _hash4(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()[:4]


def _ts() -> int:
    return int(time.time() * 1000)


def _read(path: str) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None


def _write(path: str, content: str) -> bool:
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return True
    except Exception:
        return False


def _backup(fp: str, backup_dir: str) -> Optional[str]:
    """创建文件备份，返回备份路径。"""
    if not os.path.isfile(fp):
        return None
    os.makedirs(backup_dir, exist_ok=True)
    bak = os.path.join(backup_dir, f"{os.path.basename(fp)}.{_ts()}.bak")
    try:
        shutil.copy2(fp, bak)
        return bak
    except Exception:
        return None


def _py_compile_ok(fp: str) -> bool:
    """编译验证，返回 True/False。"""
    try:
        import py_compile
        py_compile.compile(fp, doraise=True)
        return True
    except Exception:
        return False


def _get_import_insert_line(source: str) -> int:
    """找到最后一个 import 语句的行号（0-based），用于插入新 import。"""
    lines = source.splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if re.match(r'^\s*(import |from )', lines[i]):
            return i
    return 0


def _get_shebang_and_docstring_end(source: str) -> int:
    """跳过 shebang 和 docstring，返回实际代码起始行号。"""
    lines = source.splitlines()
    idx = 0
    # 跳过 shebang
    if lines and lines[0].startswith("#!"):
        idx = 1
    # 跳过模块级 docstring
    if idx < len(lines) and (lines[idx].startswith('"""') or lines[idx].startswith("'''")):
        quote = lines[idx][:3]
        idx += 1
        while idx < len(lines):
            if quote in lines[idx]:
                idx += 1
                break
            idx += 1
    # 跳过空行
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    return idx


def _extract_file_summary(fp: str, max_lines: int = 15) -> str:
    """提取文件摘要 —— 文档字符串 + 前几行有效代码。"""
    src = _read(fp)
    if not src:
        return "(无法读取文件)"
    lines = src.splitlines()
    start = _get_shebang_and_docstring_end(src)
    summary_lines = []
    for line in lines[:start]:
        s = line.strip()
        if s and not s.startswith("#!"):
            summary_lines.append(s)
    code_started = False
    for line in lines[start:]:
        if len(summary_lines) >= max_lines:
            break
        s = line.strip()
        if s and not s.startswith("#"):
            summary_lines.append(s)
            code_started = True
        elif code_started and not s:
            break
        elif s.startswith("#"):
            summary_lines.append(s)
    return "\n".join(summary_lines) if summary_lines else "(无有效内容)"


# ═══════════════════════════════════════════
# 修复执行器
# ═══════════════════════════════════════════

class AutoRepairExecutor:
    """自动修复执行器。

    安全等级：
      🟢 SAFE   — missing_import / stale_stub → 自动执行
      🔴 DELETE — dead_code → 预览后等待用户确认
    """

    def __init__(self, project_root: str):
        self.project_root: str = os.path.abspath(project_root)
        self.data_dir: str = os.path.join(self.project_root, "data")
        self.backup_dir: str = os.path.join(self.data_dir, "repair_backups")
        os.makedirs(self.backup_dir, exist_ok=True)

        self.code_self_healer: Optional[CodeSelfHealer] = None
        try:
            if CodeSelfHealer is not None:
                self.code_self_healer = CodeSelfHealer(project_root=self.project_root)
        except Exception:
            pass

    # ── 安全操作：自动执行 ──────────────────────

    def execute_safe(self, proposals: List[HealProposal]) -> RepairReport:
        """自动执行所有 SAFE 类修复（missing_import / stale_stub）。

        每修复一个文件立即 py_compile 验证，失败自动回滚。
        绝不执行任何删除类提案。
        """
        report = RepairReport(total=len(proposals))

        safe_types = {"missing_import", "stale_stub"}
        for p in proposals:
            if p.issue_type not in safe_types:
                continue
            if not p.auto_applicable or p.applied:
                continue
            if not p.fix_diff:
                continue

            report.safe_executed += 1
            result = self._apply_single(p)
            report.results.append(result)

            if result.success:
                report.safe_success += 1
            else:
                report.safe_failed += 1

        return report

    def _apply_single(self, p: HealProposal) -> RepairResult:
        """应用单个修复，编译验证 + 失败回滚。"""
        result = RepairResult(
            proposal_id=p.proposal_id,
            file_path=p.file_path,
            issue_type=p.issue_type,
            success=False,
            message="",
            diff_preview=p.fix_diff,
        )

        src = _read(p.file_path)
        if src is None:
            result.message = "无法读取源文件"
            return result

        bak = _backup(p.file_path, self.backup_dir)
        if bak is None:
            result.message = "备份失败，中止修复"
            return result
        result.backup_path = bak

        # 应用 diff
        try:
            new_src = self._apply_diff(src, p.fix_diff)
        except Exception as e:
            result.message = f"diff 应用失败：{e}"
            return result

        if new_src is None or new_src == src:
            result.message = "diff 无变更"
            return result

        if not _write(p.file_path, new_src):
            result.message = "写入失败"
            return result

        # py_compile 验证
        ok = _py_compile_ok(p.file_path)
        result.py_compile_ok = ok
        if ok:
            result.success = True
            result.message = "修复成功，编译验证通过"
        else:
            # 回滚
            shutil.copy2(bak, p.file_path)
            result.success = False
            result.message = "编译验证失败，已自动回滚"
            result.backup_path = bak

        return result

    def _apply_diff(self, orig: str, diff_text: str) -> Optional[str]:
        """将 unified diff 应用到原始文本，返回新文本。"""
        ol = orig.splitlines(True)
        dl = diff_text.splitlines()
        r, idx = [], 0
        for line in dl:
            if line.startswith(" "):
                if idx < len(ol):
                    r.append(ol[idx])
                idx += 1
            elif line.startswith("+"):
                r.append(line[1:] + ("" if line[1:].endswith("\n") else "\n"))
            elif line.startswith("-"):
                if idx < len(ol):
                    idx += 1
        return "".join(r)

    # ── 删除操作：预览 + 等确认 ──────────────────

    def prepare_deletions(self, proposals: List[HealProposal]) -> List[DeletionPreview]:
        """提取所有 dead_code 类提案，生成删除预览。

        每个预览包含：
          - 文件路径
          - 文件摘要（前 15 行有效内容）
          - 删除理由
          - 文件大小、最后修改时间
        """
        previews: List[DeletionPreview] = []
        for p in proposals:
            if p.issue_type != "dead_code":
                continue
            if not os.path.isfile(p.file_path):
                continue

            stat = os.stat(p.file_path)
            previews.append(DeletionPreview(
                proposal_id=p.proposal_id,
                file_path=p.file_path,
                severity=p.severity,
                reason=p.description,
                file_summary=_extract_file_summary(p.file_path),
                file_size_bytes=stat.st_size,
                last_modified=time.strftime(
                    "%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime)),
            ))
        return previews

    def execute_deletions(
        self, previews: List[DeletionPreview], confirmed_ids: Set[str]
    ) -> List[RepairResult]:
        """执行已确认的删除操作。仅删除 confirmed_ids 中的文件。

        删除方式：移入 backup_dir 归档（非永久删除，可恢复）。
        """
        results: List[RepairResult] = []
        archive_dir = os.path.join(self.backup_dir, "deleted_files")
        os.makedirs(archive_dir, exist_ok=True)

        for dv in previews:
            if dv.proposal_id not in confirmed_ids:
                continue
            result = RepairResult(
                proposal_id=dv.proposal_id,
                file_path=dv.file_path,
                issue_type="dead_code",
                success=False,
                message="",
            )

            if not os.path.isfile(dv.file_path):
                result.message = "文件已不存在"
                results.append(result)
                continue

            # 归档（非永久删除）
            dest = os.path.join(archive_dir, f"{os.path.basename(dv.file_path)}.{_ts()}.archived")
            try:
                shutil.move(dv.file_path, dest)
                result.success = True
                result.message = f"已归档至 {dest}"
                result.backup_path = dest
            except Exception as e:
                result.message = f"归档失败：{e}"

            results.append(result)

        return results

    # ── 便捷入口 ──────────────────────────────

    def run_full_cycle(self) -> Tuple[RepairReport, List[DeletionPreview]]:
        """完整修复循环：诊断 → 安全修复自动执行 → 删除预览返回等确认。"""
        if self.code_self_healer is None:
            return RepairReport(), []

        proposals = self.code_self_healer.diagnose()
        safe_report = self.execute_safe(proposals)
        deletions = self.prepare_deletions(proposals)
        safe_report.deletions_pending = len(deletions)
        return safe_report, deletions

    def format_deletion_summary(self, deletions: List[DeletionPreview]) -> str:
        """格式化删除预览为可读文本。"""
        if not deletions:
            return "没有待删除的死代码文件。"

        lines = [f"共 {len(deletions)} 个死代码文件待删除：\n"]
        for i, dv in enumerate(deletions, 1):
            size_kb = dv.file_size_bytes / 1024
            lines.append(f"── {i}. {os.path.basename(dv.file_path)}")
            lines.append(f"   路径: {dv.file_path}")
            lines.append(f"   大小: {size_kb:.1f} KB | 修改: {dv.last_modified}")
            lines.append(f"   理由: {dv.reason}")
            lines.append(f"   摘要:\n{dv.file_summary}")
            lines.append("")
        lines.append("以上文件将被移入归档目录（非永久删除，可恢复）。")
        return "\n".join(lines)


# ═══════════════════════════════════════════
# 快速入口
# ═══════════════════════════════════════════

def auto_repair(project_root: str = None) -> Tuple[RepairReport, List[DeletionPreview]]:
    """一键自动修复。"""
    if project_root is None:
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
    exe = AutoRepairExecutor(project_root=project_root)
    return exe.run_full_cycle()

```
