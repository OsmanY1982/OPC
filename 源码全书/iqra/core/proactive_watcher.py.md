# `iqra/core/proactive_watcher.py`

> 路径：`iqra/core/proactive_watcher.py` | 行数：426


---


```python
"""
Proactive Watcher v1.0 —— 主动巡检守护。

基于 watchdog 监听项目 .py 文件变更，变更后自动触发针对性健康检查。
问题累积到阈值主动通知。与 SelfReflectionLoop 联动。

阈值策略：
  critical ≥ 1   → 立即通知
  warning  ≥ 10  → 通知
  info     ≥ 50  → 通知

用法:
    from iqra.core.proactive_watcher import ProactiveWatcher
    w = ProactiveWatcher(project_root="...")
    w.start()  # 后台线程启动
    # ... 修改代码 ...
    alerts = w.check()  # 手动获取当前累积告警
    w.stop()
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

# ═══════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════

@dataclass
class WatcherAlert:
    """巡检告警。"""
    alert_id: str
    alert_type: str          # critical / warning / info
    file_path: str
    message: str
    detected_at: float = field(default_factory=time.time)
    acknowledged: bool = False


@dataclass
class WatcherStatus:
    """巡检守护状态。"""
    running: bool = False
    watched_count: int = 0
    changed_count: int = 0
    last_scan_at: Optional[float] = None
    alerts_total: int = 0
    alerts_critical: int = 0
    alerts_warning: int = 0
    alerts_info: int = 0


# ═══════════════════════════════════════════
# 阈值配置
# ═══════════════════════════════════════════

THRESHOLDS = {
    "critical": 1,
    "warning": 10,
    "info": 50,
}

SKIP_PATTERNS = [
    r'\.venv/',
    r'site-packages/',
    r'__pycache__/',
    r'\.git/',
    r'node_modules/',
    r'/temp/',
    r'/data/',
    r'\.bak$',
    r'\.pyc$',
    r'\.db$',
]


# ═══════════════════════════════════════════
# SQLite 存储
# ═══════════════════════════════════════════

class _AlertDB:
    def __init__(self, db_path: str):
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        self.db_path = db_path
        with sqlite3.connect(db_path) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS alerts (
                alert_id TEXT PRIMARY KEY,
                alert_type TEXT,
                file_path TEXT,
                message TEXT,
                detected_at REAL,
                acknowledged INTEGER DEFAULT 0
            )""")
            c.execute("""CREATE TABLE IF NOT EXISTS file_states (
                file_path TEXT PRIMARY KEY,
                last_scan_at REAL,
                last_hash TEXT
            )""")
            c.execute("""CREATE TABLE IF NOT EXISTS watcher_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT,
                file_path TEXT,
                timestamp REAL
            )""")

    def insert_alert(self, a: WatcherAlert):
        with sqlite3.connect(self.db_path) as c:
            c.execute(
                "INSERT OR REPLACE INTO alerts VALUES (?,?,?,?,?,?)",
                (a.alert_id, a.alert_type, a.file_path, a.message,
                 a.detected_at, int(a.acknowledged)))

    def count_by_type(self) -> Dict[str, int]:
        with sqlite3.connect(self.db_path) as c:
            c.execute(
                "SELECT alert_type, COUNT(*) FROM alerts WHERE acknowledged=0 GROUP BY alert_type")
            return {r[0]: r[1] for r in c.fetchall()}

    def get_unacknowledged(self) -> List[WatcherAlert]:
        with sqlite3.connect(self.db_path) as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT * FROM alerts WHERE acknowledged=0 ORDER BY alert_type, detected_at"
            ).fetchall()
            return [WatcherAlert(
                alert_id=r["alert_id"], alert_type=r["alert_type"],
                file_path=r["file_path"], message=r["message"],
                detected_at=r["detected_at"], acknowledged=bool(r["acknowledged"]))
                for r in rows]

    def acknowledge_all(self, alert_type: str = None):
        with sqlite3.connect(self.db_path) as c:
            if alert_type:
                c.execute(
                    "UPDATE alerts SET acknowledged=1 WHERE alert_type=? AND acknowledged=0",
                    (alert_type,))
            else:
                c.execute(
                    "UPDATE alerts SET acknowledged=1 WHERE acknowledged=0")

    def get_file_hash(self, fp: str) -> Optional[str]:
        with sqlite3.connect(self.db_path) as c:
            r = c.execute(
                "SELECT last_hash FROM file_states WHERE file_path=?", (fp,)).fetchone()
            return r[0] if r else None

    def set_file_state(self, fp: str, hash_value: str):
        with sqlite3.connect(self.db_path) as c:
            c.execute(
                "INSERT OR REPLACE INTO file_states VALUES (?,?,?)",
                (fp, time.time(), hash_value))


# ═══════════════════════════════════════════
# 文件哈希
# ═══════════════════════════════════════════

def _file_hash(fp: str) -> str:
    """简单文件哈希（大小 + 修改时间 + 前 4096 字节 content hash）。"""
    try:
        stat = os.stat(fp)
        import hashlib
        h = hashlib.md5()
        h.update(str(stat.st_size).encode())
        h.update(str(stat.st_mtime).encode())
        with open(fp, "rb") as f:
            h.update(f.read(4096))
        return h.hexdigest()
    except Exception:
        return ""


def _should_skip(fp: str) -> bool:
    """检查路径是否应跳过。"""
    for pat in SKIP_PATTERNS:
        if re.search(pat, fp):
            return True
    return False


def _collect_py_files(root: str) -> List[str]:
    """收集项目下所有 .py 文件（排除跳过路径）。"""
    files = []
    for dp, ds, fs in os.walk(root):
        ds[:] = [d for d in ds if not d.startswith(".")
                 and d not in ("__pycache__", "node_modules", ".git", "temp", "data")]
        for fn in fs:
            if fn.endswith(".py") and not fn.startswith("."):
                fp = os.path.join(dp, fn)
                if not _should_skip(fp):
                    files.append(fp)
    return files


# ═══════════════════════════════════════════
# 巡检守护
# ═══════════════════════════════════════════

class ProactiveWatcher:
    """主动巡检守护。

    策略：不轮询，而是利用项目自有的 CodeHealthChecker 做目标扫描。
    每轮 scan() 对比文件哈希，仅对变更文件做健康检查。
    """

    def __init__(self, project_root: str, callback: Callable[[List[WatcherAlert]], None] = None):
        self.project_root: str = os.path.abspath(project_root)
        self.callback: Optional[Callable] = callback
        self.data_dir: str = os.path.join(self.project_root, "data")
        self.db: _AlertDB = _AlertDB(os.path.join(self.data_dir, "watcher_alerts.db"))
        self.status: WatcherStatus = WatcherStatus()

        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._scan_interval: float = 30.0  # 30 秒扫描一次

        # 阶段六联动模块（延迟初始化）
        self.self_reflection = None
        self.code_self_healer = None
        self.auto_repair_executor = None

    # ── 生命周期 ──────────────────────────────

    def start(self, interval: float = 30.0):
        """启动后台巡检线程。"""
        if self._thread and self._thread.is_alive():
            return
        self._scan_interval = interval
        self._stop_event.clear()
        self.status.running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        """停止后台巡检。"""
        self._stop_event.set()
        self.status.running = False
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self):
        """后台循环。"""
        # 首次全量索引
        self._full_index()
        while not self._stop_event.is_set():
            try:
                self.scan()
            except Exception:
                pass
            self._stop_event.wait(self._scan_interval)

    # ── 索引 ────────────────────────────────

    def _full_index(self):
        """首次全量索引所有 .py 文件。"""
        files = _collect_py_files(self.project_root)
        self.status.watched_count = len(files)
        for fp in files:
            h = _file_hash(fp)
            if h:
                self.db.set_file_state(fp, h)

    # ── 扫描 ────────────────────────────────

    def scan(self) -> List[WatcherAlert]:
        """执行一轮扫描：检测变更文件 → 健康检查 → 生成告警。"""
        files = _collect_py_files(self.project_root)
        self.status.watched_count = len(files)
        changed = []

        for fp in files:
            current_hash = _file_hash(fp)
            stored_hash = self.db.get_file_hash(fp)
            if current_hash and current_hash != stored_hash:
                changed.append(fp)
                self.db.set_file_state(fp, current_hash)

        self.status.changed_count += len(changed)
        self.status.last_scan_at = time.time()

        if not changed:
            return []

        # 对变更文件做健康检查（复用 CodeSelfHealer）
        alerts = self._check_changed(changed)
        return self._evaluate_thresholds(alerts)

    def _check_changed(self, files: List[str]) -> List[WatcherAlert]:
        """对变更文件列表做针对性健康检查。"""
        alerts: List[WatcherAlert] = []
        if not self._ensure_code_self_healer():
            return alerts

        try:
            proposals = self.code_self_healer.diagnose()
        except Exception:
            return alerts

        changed_set = set(os.path.abspath(f) for f in files)
        for p in proposals:
            if os.path.abspath(p.file_path) not in changed_set:
                continue
            import hashlib
            aid = hashlib.md5(
                f"{p.file_path}:{p.issue_type}:{p.severity}:{time.time()}".encode()
            ).hexdigest()[:12]
            a = WatcherAlert(
                alert_id=f"W-{aid}",
                alert_type=p.severity,
                file_path=p.file_path,
                message=f"[{p.issue_type}] {p.description}",
            )
            self.db.insert_alert(a)
            alerts.append(a)

        return alerts

    def _evaluate_thresholds(self, alerts: List[WatcherAlert]) -> List[WatcherAlert]:
        """评估阈值，触发回调。"""
        counts = self.db.count_by_type()
        self.status.alerts_total = sum(counts.values())
        self.status.alerts_critical = counts.get("critical", 0)
        self.status.alerts_warning = counts.get("warning", 0)
        self.status.alerts_info = counts.get("info", 0)

        triggered = False
        for level, threshold in THRESHOLDS.items():
            if counts.get(level, 0) >= threshold:
                triggered = True
                break

        if triggered and self.callback:
            unacked = self.db.get_unacknowledged()
            try:
                self.callback(unacked)
            except Exception:
                pass

        return alerts

    # ── 阶段六联动 ───────────────────────────

    def _ensure_code_self_healer(self) -> bool:
        """延迟初始化 CodeSelfHealer。"""
        if self.code_self_healer is None:
            try:
                from iqra.core.code_self_healer import CodeSelfHealer
                self.code_self_healer = CodeSelfHealer(project_root=self.project_root)
            except Exception:
                return False
        return True

    def _ensure_self_reflection(self) -> bool:
        """延迟初始化 SelfReflectionLoop。"""
        if self.self_reflection is None:
            try:
                from iqra.core.self_reflection_loop import SelfReflectionLoop
                _data_dir = os.path.join(
                    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                    "data", "reflections")
                os.makedirs(_data_dir, exist_ok=True)
                self.self_reflection = SelfReflectionLoop(
                    db_path=os.path.join(_data_dir, "watcher_reflection.db"))
            except Exception:
                return False
        return True

    def record_failure_to_reflection(self, error_msg: str, task_context: str):
        """将修复失败写入反思规则，跨会话学习。"""
        if not self._ensure_self_reflection():
            return
        import traceback
        try:
            self.self_reflection.record_failure(
                error_message=error_msg,
                task_context=task_context,
                traceback_text=traceback.format_exc(),
            )
        except Exception:
            pass

    # ── 查询接口 ──────────────────────────────

    def get_alerts(self) -> List[WatcherAlert]:
        """获取所有未确认告警。"""
        return self.db.get_unacknowledged()

    def acknowledge(self, alert_type: str = None):
        """确认告警。"""
        self.db.acknowledge_all(alert_type)
        self.status.alerts_total = 0
        self.status.alerts_critical = 0
        self.status.alerts_warning = 0
        self.status.alerts_info = 0

    def get_status(self) -> WatcherStatus:
        """获取当前状态。"""
        counts = self.db.count_by_type()
        self.status.alerts_total = sum(counts.values())
        self.status.alerts_critical = counts.get("critical", 0)
        self.status.alerts_warning = counts.get("warning", 0)
        self.status.alerts_info = counts.get("info", 0)
        return self.status


# ═══════════════════════════════════════════
# 快速入口
# ═══════════════════════════════════════════

def start_watching(project_root: str = None, interval: float = 30.0) -> ProactiveWatcher:
    """启动巡检守护并返回实例。"""
    if project_root is None:
        project_root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))))
    w = ProactiveWatcher(project_root=project_root)
    w.start(interval=interval)
    return w

```
