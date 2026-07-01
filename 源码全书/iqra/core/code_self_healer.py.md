# `iqra/core/code_self_healer.py`

> 路径：`iqra/core/code_self_healer.py` | 行数：317


---


```python
#!/usr/bin/env python3
"""代码自愈引擎 — 诊断、生成修复方案、应用修复。"""
import ast, difflib, hashlib, logging, os, re, shutil, sqlite3, time
logger = logging.getLogger(__name__)
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

@dataclass
class HealProposal:
    proposal_id: str; issue_type: str; file_path: str; severity: str
    description: str; fix_diff: str; auto_applicable: bool
    applied: bool = False; created_at: float = field(default_factory=time.time)

# ==================== 工具 ====================

_BUILTINS = set("""print len range int str float bool list dict set tuple type
isinstance issubclass super object property classmethod staticmethod enumerate
zip map filter sorted reversed any all sum min max abs round pow open input iter
next hasattr getattr setattr delattr id hash repr chr ord bytes bytearray
memoryview complex divmod format frozenset slice True False None Exception
ValueError TypeError KeyError IndexError AttributeError RuntimeError
NotImplementedError OSError IOError FileNotFoundError StopIteration ImportError
ModuleNotFoundError self cls __name__ __file__ __init__ __class__ __doc__""".split())

def _hash4(s): return hashlib.sha256(s.encode()).hexdigest()[:4]
def _ts(): return int(time.time()*1000)

def _read(path):
    try:
        with open(path,"r",encoding="utf-8") as f: return f.read()
    except (OSError, UnicodeDecodeError):
        logger.warning("无法读取文件: %s", path)
        return None

def _write(path, content):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path,"w",encoding="utf-8") as f: f.write(content); return True
    except OSError:
        logger.warning("无法写入文件: %s", path)
        return False

class _NameCollector(ast.NodeVisitor):
    def __init__(self):
        self.used = set(); self.imported = set()
    def visit_Name(self, n):
        if isinstance(n.ctx, (ast.Load, ast.Store)): self.used.add(n.id)
    def visit_Import(self, n):
        for a in n.names: self.imported.add(a.asname or a.name.split(".")[0])
    def visit_ImportFrom(self, n):
        for a in n.names:
            if a.name != "*": self.imported.add(a.asname or a.name)
    @property
    def missing(self): return self.used - self.imported - _BUILTINS

def _missing_names(fp):
    src = _read(fp)
    if not src: return set()
    try:
        c = _NameCollector(); c.visit(ast.parse(src)); return c.missing
    except SyntaxError: return set()

def _search_defs(root, name):
    results = []
    try:
        for dp, ds, fs in os.walk(root):
            ds[:] = [d for d in ds if not d.startswith(".") and d not in ("__pycache__","node_modules",".git","temp","data")]
            for fn in fs:
                if not fn.endswith(".py"): continue
                fp = os.path.join(dp, fn)
                c = _read(fp)
                if not c: continue
                if re.search(rf'\bdef\s+{re.escape(name)}\s*\(',c) or \
                   re.search(rf'\bclass\s+{re.escape(name)}\s*[\(:]',c) or \
                   re.search(rf'(?<!\w){re.escape(name)}\s*=',c):
                    mod = os.path.relpath(fp,root).replace(os.sep,".").removesuffix(".py")
                    results.append((fp,mod))
    except OSError:
        logger.warning("遍历目录失败: %s", root)
    return results

def _diff(src, new, fname):
    return "".join(difflib.unified_diff(
        src.splitlines(True), new.splitlines(True),
        fromfile=f"a/{fname}", tofile=f"b/{fname}"))

# ==================== SQLite ====================

class _DB:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with sqlite3.connect(path) as c:
            c.execute("""CREATE TABLE IF NOT EXISTS heal_history (
                proposal_id TEXT PRIMARY KEY, issue_type TEXT, file_path TEXT,
                severity TEXT, description TEXT, fix_diff TEXT,
                auto_applicable INTEGER, applied INTEGER, created_at REAL)""")
        self.path = path
    def upsert(self, p):
        with sqlite3.connect(self.path) as c:
            c.execute("INSERT OR REPLACE INTO heal_history VALUES (?,?,?,?,?,?,?,?,?)",
                (p.proposal_id,p.issue_type,p.file_path,p.severity,
                 p.description,p.fix_diff,int(p.auto_applicable),
                 int(p.applied),p.created_at))
    def query(self, fp=None):
        with sqlite3.connect(self.path) as c:
            c.row_factory = sqlite3.Row
            sql = "SELECT * FROM heal_history" + (" WHERE file_path=?" if fp else "")
            rows = c.execute(sql, (fp,) if fp else ()).fetchall()
            return [HealProposal(proposal_id=r["proposal_id"],issue_type=r["issue_type"],
                file_path=r["file_path"],severity=r["severity"],
                description=r["description"],fix_diff=r["fix_diff"],
                auto_applicable=bool(r["auto_applicable"]),
                applied=bool(r["applied"]),created_at=r["created_at"]) for r in rows]

# ==================== 引擎 ====================

class CodeSelfHealer:
    PROTECTED = {"cosmic.py","agent.py","data.py","llm_client.py","voice.py"}
    EXTS = {".py",".md"}

    def __init__(self, project_root):
        self.root = os.path.abspath(project_root); self.data = os.path.join(self.root,"data")
        self.bak = os.path.join(self.data,"heal_backups")
        self.db = _DB(os.path.join(self.data,"heal_history.db"))

    def _ok(self, fp):
        return os.path.basename(fp) not in self.PROTECTED and os.path.splitext(fp)[1].lower() in self.EXTS

    def _backup(self, fp):
        if not os.path.isfile(fp): return None
        bak = os.path.join(self.bak, f"{os.path.basename(fp)}.{_ts()}.bak")
        try:
            os.makedirs(self.bak, exist_ok=True); shutil.copy2(fp, bak); return bak
        except (OSError, shutil.Error):
            logger.warning("备份失败: %s", fp)
            return None

    # ——— diagnose ———

    def diagnose(self):
        proposals = []
        try:
            from iqra.core.code_health_checker import CodeHealthChecker
            report = CodeHealthChecker().run_full_check()
        except ImportError:
            logger.warning("无法导入 CodeHealthChecker，诊断跳过")
            return proposals

        for fi in getattr(report,"broken_imports",[]):
            fp = fi.get("file_path","")
            if not fp or not self._ok(fp): continue
            src = _read(fp)
            if not src: continue
            missing = _missing_names(fp)
            if not missing: continue
            patches = []
            for name in sorted(missing):
                locs = _search_defs(self.root, name)
                if not locs: continue
                patches.append(f"from {min(locs,key=lambda x:len(x[1]))[1]} import {name}")
            if not patches: continue
            lines = src.splitlines()
            li = max((i for i,l in enumerate(lines) if re.match(r'^\s*(import |from )',l)), default=-1)
            new = "\n".join(lines[:li+1]+patches+lines[li+1:])+"\n"
            proposals.append(HealProposal(
                proposal_id=f"HEAL-{_ts()}-{_hash4(fp+'i')}",
                issue_type="missing_import",file_path=fp,severity="error",
                description=f"缺失导入：{', '.join(sorted(missing))}",
                fix_diff=_diff("\n".join(lines)+"\n",new,os.path.basename(fp)),
                auto_applicable=True))

        try:
            from iqra.core.module_dependency_graph import ModuleDependencyGraph
            mdg = ModuleDependencyGraph(self.root)
        except ImportError:
            logger.warning("无法导入 ModuleDependencyGraph，依赖图分析跳过")
            mdg = None
        for si in getattr(report,"stale_stubs",[]):
            fp = si.get("stub_path","")
            if not fp or not self._ok(fp): continue
            tgt = si.get("target","")
            if not tgt: continue
            exists = si.get("exists",False)
            if exists: continue  # 模块仍存在则跳过
            src = _read(fp)
            if not src: continue
            # 注释掉失效的 stub 导入
            pattern = rf'^(\s*)(from\s+{re.escape(tgt)}\s+import\s+\*)'
            new = re.sub(pattern, r'\1# STALE: \2', src, flags=re.MULTILINE)
            if new == src: continue
            proposals.append(HealProposal(
                proposal_id=f"HEAL-{_ts()}-{_hash4(fp+'s')}",
                issue_type="stale_stub",file_path=fp,severity="warning",
                description=f"存根失效：from {tgt} import *（目标模块已删除），建议注释掉该行",
                fix_diff=_diff(src,new,os.path.basename(fp)),auto_applicable=True))

        for oi in getattr(report,"oversized_files",[]):
            fp = oi.get("path","") or oi.get("file_path",""); ln = oi.get("lines",0)
            if not fp or not self._ok(fp): continue
            # 跳过虚拟环境和第三方库
            if '.venv' in fp or 'site-packages' in fp: continue
            proposals.append(HealProposal(
                proposal_id=f"HEAL-{_ts()}-{_hash4(fp+'o')}",
                issue_type="oversized_file",file_path=fp,severity="warning",
                description=f"文件过大（{ln} 行），建议按功能边界拆分为多个模块",
                fix_diff="",auto_applicable=False))

        # dead_code 是纯字符串列表
        for dc in getattr(report,"dead_code",[]):
            fp = dc if isinstance(dc, str) else dc.get("path","") or dc.get("file_path","")
            if not fp or not self._ok(fp): continue
            if '.venv' in fp or 'site-packages' in fp: continue
            proposals.append(HealProposal(
                proposal_id=f"HEAL-{_ts()}-{_hash4(fp+'dc')}",
                issue_type="dead_code",file_path=fp,severity="info",
                description="死代码文件，长期未被引用，建议删除或归档",
                fix_diff="",auto_applicable=False))

        for dg in getattr(report,"duplicate_groups",[]):
            for fp in (dg.get("files",[]) or []):
                if not self._ok(fp): continue
                proposals.append(HealProposal(
                    proposal_id=f"HEAL-{_ts()}-{_hash4(fp+'d')}",
                    issue_type="duplicate_code",file_path=fp,severity="info",
                    description="重复代码片段，建议抽取到 shared.py",
                    fix_diff="",auto_applicable=False))

        for p in proposals: self.db.upsert(p)
        return proposals

    # ——— generate_fix ———

    def generate_fix(self, issue_type, file_path, context):
        if not self._ok(file_path): return None
        pid = f"HEAL-{_ts()}-{_hash4(file_path+issue_type)}"
        src = _read(file_path)
        if not src: return None

        if issue_type == "missing_import":
            name, mod = context.get("name",""), context.get("source_module","")
            if not name or not mod: return None
            lines = src.splitlines()
            li = max((i for i,l in enumerate(lines) if re.match(r'^\s*(import |from )',l)), default=-1)
            new = "\n".join(lines[:li+1]+[f"from {mod} import {name}"]+lines[li+1:])+"\n"
            p = HealProposal(proposal_id=pid,issue_type=issue_type,file_path=file_path,
                severity="error",description=f"添加导入：from {mod} import {name}",
                fix_diff=_diff("\n".join(lines)+"\n",new,os.path.basename(file_path)),
                auto_applicable=True)
        elif issue_type == "stale_stub":
            o, n = context.get("old_import",""), context.get("new_import","")
            if not o or not n: return None
            new = src.replace(o, n, 1)
            if new == src: return None
            p = HealProposal(proposal_id=pid,issue_type=issue_type,file_path=file_path,
                severity="warning",description=f"修复存根：{o} → {n}",
                fix_diff=_diff(src,new,os.path.basename(file_path)),auto_applicable=True)
        else: return None

        self.db.upsert(p); return p

    # ——— apply ———

    def apply(self, p):
        if not p.fix_diff or not self._ok(p.file_path): return False
        src = _read(p.file_path)
        if not src: return False
        bak = self._backup(p.file_path)
        if not bak: return False
        try:
            new = self._patch(src, p.fix_diff)
            if new is None or new == src: return False
            if not _write(p.file_path, new): return False
            p.applied = True; self.db.upsert(p); return True
        except Exception:
            logger.warning("补丁应用失败，已回滚: %s", p.file_path)
            shutil.copy2(bak, p.file_path); return False

    def apply_all(self, proposals):
        ok = fail = 0
        for p in proposals:
            if not p.auto_applicable or p.applied: continue
            if self.apply(p): ok += 1
            else: fail += 1
        return ok, fail

    def _patch(self, orig, diff_text):
        ol = orig.splitlines(True); dl = diff_text.splitlines()
        r, idx = [], 0
        for line in dl:
            if line.startswith(" "):
                if idx < len(ol): r.append(ol[idx])
                idx += 1
            elif line.startswith("+"):
                r.append(line[1:]+("" if line[1:].endswith("\n") else "\n"))
            elif line.startswith("-"):
                if idx < len(ol): idx += 1
        return "".join(r)

    # ——— preview ———

    def preview(self, p):
        bar = "━"*40
        parts = [bar,
            f"ID      : {p.proposal_id}",
            f"类型    : {p.issue_type}",
            f"文件    : {p.file_path}",
            f"严重程度: {p.severity}",
            f"自动应用: {'是' if p.auto_applicable else '否（需人工审查）'}",
            f"已应用  : {'是' if p.applied else '否'}",
            f"描述    : {p.description}", bar]
        if p.fix_diff: parts.append(p.fix_diff)
        return "\n".join(parts)

    # ——— history ———

    def get_fix_history(self, file_path=None):
        return self.db.query(file_path)

```
