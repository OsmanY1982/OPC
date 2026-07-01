# `iqra/core/self_reflection_loop.py`

> 路径：`iqra/core/self_reflection_loop.py` | 行数：227


---


```python
"""iqra 自反思闭环引擎 —— 从失败中学习，跨会话"长记性"。存储：SQLite (iqra/data/self_reflection.db)"""

import hashlib
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional


@dataclass
class SelfReflectionRule:
    rule_id: str
    failure_pattern: str
    trigger_signature: str
    task_context: str
    root_cause: str
    fix_suggestion: str
    created_at: float = field(default_factory=time.time)
    hit_count: int = 1


FAILURE_PATTERNS: Dict[str, List[str]] = {
    "ImportError":   ["ImportError", "ModuleNotFoundError", "No module named"],
    "SyntaxError":   ["SyntaxError", "invalid syntax"],
    "FileNotFound":  ["FileNotFoundError", "No such file", "ENOENT"],
    "Permission":    ["PermissionError", "Permission denied", "EACCES"],
    "Timeout":       ["Timeout", "timed out", "ConnectionError"],
    "APINotFound":   ["has no attribute", "object has no attribute", "AttributeError"],
    "ConfigError":   ["KeyError", ".env", "token"],
    "ValueError":    ["ValueError", "invalid literal", "json decode"],
}

ROOT_CAUSE: Dict[str, str] = {
    "ImportError": "缺少依赖包或模块导入路径错误",
    "SyntaxError": "代码存在语法错误",
    "FileNotFound": "目标文件或目录不存在",
    "Permission": "文件或目录权限不足",
    "Timeout": "网络请求或子进程超时",
    "APINotFound": "调用了对象上不存在的属性/方法",
    "ConfigError": "配置文件缺失或关键字段未定义",
    "ValueError": "数据格式与预期不符，输入校验失败",
}

FIX_HINTS: Dict[str, str] = {
    "ImportError": "检查依赖是否已安装，确认模块导入路径正确",
    "SyntaxError": "检查对应文件中的代码语法",
    "FileNotFound": "确认文件路径正确，文件确实存在于目标位置",
    "Permission": "检查文件/目录权限，必要时使用 sudo 或 chmod",
    "Timeout": "增加超时时间，检查网络连接或服务可用性",
    "APINotFound": "检查对象/模块的实际属性列表，确认 API 调用方式",
    "ConfigError": "检查 .env 文件或配置字典中缺失的键值",
    "ValueError": "检查输入数据格式，添加类型转换和校验逻辑",
}


def _jaccard(a: str, b: str) -> float:
    sa, sb = set(a.lower().split()), set(b.lower().split())
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _hash4(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:4]


def _rule_id() -> str:
    return f"SRL-{int(time.time()*1000)}-{_hash4(str(time.monotonic_ns()))}"


class SelfReflectionLoop:

    TABLE_DDL = """CREATE TABLE IF NOT EXISTS reflection_rules (
        rule_id TEXT PRIMARY KEY, failure_pattern TEXT NOT NULL,
        trigger_signature TEXT NOT NULL, task_context TEXT NOT NULL DEFAULT '',
        root_cause TEXT NOT NULL DEFAULT '', fix_suggestion TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL, hit_count INTEGER NOT NULL DEFAULT 1);"""

    def __init__(self, db_path: Optional[str] = None):
        if db_path is None:
            base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
            data_dir = os.path.join(base, "data")
            os.makedirs(data_dir, exist_ok=True)
            db_path = os.path.join(data_dir, "self_reflection.db")
        self.db_path = db_path
        try:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute("PRAGMA journal_mode=WAL;")
                conn.execute(self.TABLE_DDL)
        except sqlite3.Error:
            pass

    # ---- 连接 ----
    def _conn(self):
        c = sqlite3.connect(self.db_path, timeout=5.0)
        c.row_factory = sqlite3.Row
        return c

    # ---- 分类 ----
    def _classify(self, msg: str) -> str:
        if not msg:
            return "Unknown"
        low = msg.lower()
        for pat, kws in FAILURE_PATTERNS.items():
            if any(kw.lower() in low for kw in kws):
                return pat
        return "Unknown"

    # ---- 核心方法 ----

    def record_failure(self, error_message: str, task_context: str,
                       traceback_text: str = "") -> Optional[SelfReflectionRule]:
        """记录一次失败；空错误返回 None。已有相似规则则 hit_count+1 而非新增。"""
        if not error_message:
            return None
        merged = f"{error_message}\n{traceback_text}"
        pattern = self._classify(merged)
        lines = [l.strip() for l in merged.split("\n") if l.strip()]
        sig = (lines[0] if lines else error_message[:120])[:200]
        root = ROOT_CAUSE.get(pattern, "未分类的错误")
        fix = FIX_HINTS.get(pattern, "手动排查错误原因")

        existing = self._find_similar(sig)
        try:
            with self._conn() as conn:
                if existing:
                    conn.execute("UPDATE reflection_rules SET hit_count=hit_count+1 WHERE rule_id=?",
                                 (existing.rule_id,))
                    existing.hit_count += 1
                    return existing
                rule = SelfReflectionRule(rule_id=_rule_id(), failure_pattern=pattern,
                    trigger_signature=sig, task_context=task_context, root_cause=root,
                    fix_suggestion=fix, created_at=time.time(), hit_count=1)
                conn.execute("INSERT INTO reflection_rules VALUES(?,?,?,?,?,?,?,?)",
                    (rule.rule_id, rule.failure_pattern, rule.trigger_signature,
                     rule.task_context, rule.root_cause, rule.fix_suggestion,
                     rule.created_at, rule.hit_count))
                return rule
        except sqlite3.Error:
            return None

    def check_before_task(self, task_description: str) -> List[SelfReflectionRule]:
        """任务执行前查询相关失败规则（最多 5 条，按 hit_count 降序）。"""
        if not task_description:
            return []
        low = task_description.lower()
        # 拆分关键词：中文双字片段（bigram滑动窗口）+ 英文单词
        chinese_only = re.sub(r'[^\u4e00-\u9fff]', '', low)
        chinese_bigrams = [chinese_only[i:i+2] for i in range(len(chinese_only)-1)]
        english_words = re.findall(r'[a-z0-9_]+', low)
        keywords = sorted(set(chinese_bigrams + english_words), key=len, reverse=True)[:10]
        results: List[SelfReflectionRule] = []
        seen: set = set()
        try:
            with self._conn() as conn:
                all_rows = conn.execute(
                    "SELECT * FROM reflection_rules ORDER BY hit_count DESC").fetchall()
                for row in all_rows:
                    sig_low = row["trigger_signature"].lower()
                    pat_low = row["failure_pattern"].lower()
                    ctx_low = row["task_context"].lower()
                    # 关键词匹配：signature、pattern 或 context 中包含任一关键词
                    if any(kw in sig_low or kw in pat_low or kw in ctx_low for kw in keywords):
                        if row["rule_id"] not in seen:
                            seen.add(row["rule_id"])
                            results.append(SelfReflectionRule(
                                rule_id=row["rule_id"], failure_pattern=row["failure_pattern"],
                                trigger_signature=row["trigger_signature"],
                                task_context=row["task_context"], root_cause=row["root_cause"],
                                fix_suggestion=row["fix_suggestion"],
                                created_at=row["created_at"], hit_count=row["hit_count"]))
                results.sort(key=lambda r: r.hit_count, reverse=True)
                return results[:5]
        except sqlite3.Error:
            return []

    def get_all_rules(self) -> List[SelfReflectionRule]:
        """返回所有规则，按 created_at 降序。"""
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    "SELECT * FROM reflection_rules ORDER BY created_at DESC").fetchall()
                return [SelfReflectionRule(
                    rule_id=r["rule_id"], failure_pattern=r["failure_pattern"],
                    trigger_signature=r["trigger_signature"], task_context=r["task_context"],
                    root_cause=r["root_cause"], fix_suggestion=r["fix_suggestion"],
                    created_at=r["created_at"], hit_count=r["hit_count"]) for r in rows]
        except sqlite3.Error:
            return []

    def clear_rules(self, pattern: Optional[str] = None) -> int:
        """清除规则。pattern=None 清空全部；否则按 failure_pattern 过滤。返回删除行数。"""
        try:
            with self._conn() as conn:
                cur = conn.execute("DELETE FROM reflection_rules") if pattern is None else \
                      conn.execute("DELETE FROM reflection_rules WHERE failure_pattern=?", (pattern,))
                return cur.rowcount
        except sqlite3.Error:
            return 0

    def format_warning(self, rules: List[SelfReflectionRule]) -> str:
        """将规则列表格式化为精简上下文警告，可直接注入 LLM prompt。"""
        if not rules:
            return ""
        parts = [f"[{r.failure_pattern}] {r.trigger_signature[:100]} (此前发生{r.hit_count}次)"
                 for r in rules]
        sugs = {r.fix_suggestion for r in rules if r.fix_suggestion}
        return (f"⚠️ 历史失败警告：之前执行类似任务时出现过以下错误——{'；'.join(parts)}。"
                f"建议：{'；'.join(sugs) if sugs else '谨慎执行'}")

    # ---- 内部 ----
    def _find_similar(self, sig: str) -> Optional[SelfReflectionRule]:
        try:
            with self._conn() as conn:
                for row in conn.execute("SELECT * FROM reflection_rules").fetchall():
                    if _jaccard(sig, row["trigger_signature"]) > 0.7:
                        return SelfReflectionRule(
                            rule_id=row["rule_id"], failure_pattern=row["failure_pattern"],
                            trigger_signature=row["trigger_signature"],
                            task_context=row["task_context"], root_cause=row["root_cause"],
                            fix_suggestion=row["fix_suggestion"],
                            created_at=row["created_at"], hit_count=row["hit_count"])
        except sqlite3.Error:
            pass
        return None

```
