"""按文件注入历史（12-07）：第一次 Read/Edit/Write 某个文件时，附上这个文件过去的坑、修复、决定。

为什么：62% 的笔记带文件路径，但只有主动搜才用得上；同一会话里同一个文件被反复读 20 多次
（fs.rs 26 次、Index.ets 21 次），每次都在重新弄懂它。参照 claude-mem 在读文件前附上该文件的记忆时间线。

规则：
- PreToolUse（Read|Edit|Write|MultiEdit|NotebookEdit）的 command hook 调这里，只许标准库和 knotcord.core；
- 每个会话每个文件只附一次（状态在 tmp/filectx-<会话>.json，SessionEnd 删，janitor 兜底）；
- 匹配：笔记 files 里的绝对路径要和目标相等；相对路径要是目标路径的结尾，而且笔记属于当前项目
  （entry/src/main/ets/pages/Index.ets 这种相对路径各个鸿蒙工程都有）；
- 排序：纠错 > 修复 > 决定 > 带 gotcha 的 > 其余，同类按时间新的在前；最多 filectx.max_items 条，标题截断；
- 会话记录、临时目录、scratchpad 里的文件不附。
"""

from __future__ import annotations

import json
import os
import re
import time

from knotcord.core import paths as _paths

_SAFE_SID = re.compile(r"[^A-Za-z0-9_-]")
_SKIP = ("/.claude/projects/", "/appdata/local/temp/", "/.knotcord/", "/scratchpad/")
_TOOLS = {"Read", "Edit", "Write", "MultiEdit", "NotebookEdit"}
_TITLE = 90


def _norm(p: str) -> str:
    return str(p or "").replace("\\", "/").strip().lower().rstrip("/")


def _state_path(sid: str):
    return _paths.tmp_dir() / f"filectx-{_SAFE_SID.sub('', sid)[:64]}.json"


def _load(sid: str) -> set[str]:
    try:
        return set(json.loads(_state_path(sid).read_text(encoding="utf-8")))
    except Exception:
        return set()


def _save(sid: str, seen: set[str]) -> None:
    try:
        p = _state_path(sid)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(sorted(seen)[-500:], ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def forget(sid: str) -> None:
    try:
        _state_path(sid).unlink()
    except Exception:
        pass


def _rank(typ: str, tags: str) -> int:
    if "correction" in tags:
        return 0
    if typ == "bugfix":
        return 1
    if typ == "decision":
        return 2
    if "gotcha" in tags:
        return 3
    return 4


def find(conn, target: str, project: str, cfg) -> list[tuple]:
    """返回 [(id, ts, type, title)]，已排序、已截到上限。"""
    t = _norm(target)
    base = t.rsplit("/", 1)[-1]
    if len(base) < 3:
        return []
    pat = "%" + base.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = conn.execute(
        "SELECT id, project, ts, type, title, files, tags FROM notes WHERE state='active' AND type<>'unfinished' "
        "AND files LIKE ? ESCAPE '\\' ORDER BY ts DESC LIMIT 400", (pat,)).fetchall()
    hits = []
    for r in rows:
        try:
            files = json.loads(r[5] or "[]")
        except ValueError:
            continue
        ok = False
        for f in files:
            e = _norm(f)
            if not e:
                continue
            if re.match(r"^[a-z]:/|^/", e):
                ok = e == t
            else:
                ok = r[1] == project and (t == e or t.endswith("/" + e))
            if ok:
                break
        if ok:
            hits.append((_rank(r[3] or "", r[6] or ""), -(r[2] or 0), r[0], r[2], r[3], r[4]))
    hits.sort()
    n = int(cfg.get("filectx.max_items", 3))
    return [(h[2], h[3], h[4], h[5]) for h in hits[:n]]


def run(data: dict, cfg) -> str:
    if data.get("tool_name") not in _TOOLS:
        return ""
    ti = data.get("tool_input") or {}
    target = ti.get("file_path") or ti.get("notebook_path") or ""
    sid = data.get("session_id")
    if not isinstance(target, str) or not target or not isinstance(sid, str) or not sid:
        return ""
    t = _norm(target)
    if any(s in t for s in _SKIP):
        return ""
    seen = _load(sid)
    if t in seen:
        return ""
    seen.add(t)
    _save(sid, seen)
    from knotcord.core import db, project
    if not _paths.db_path().exists():
        return ""
    proj = project.project_key(data.get("cwd") or "")
    conn = db.connect(readonly=True, busy_timeout_ms=200)
    try:
        items = find(conn, target, proj, cfg)
    finally:
        conn.close()
    if not items:
        return ""
    lines = [f"KnotCord：{os.path.basename(target)} 以前的记录（详情用 get 编号）"]
    for nid, ts, typ, title in items:
        title = " ".join(str(title or "").split())
        title = title if len(title) <= _TITLE else title[:_TITLE] + "…"
        lines.append(f"- n{nid} {time.strftime('%m-%d', time.localtime(ts or 0))} {typ} {title}")
    return "\n".join(lines)
