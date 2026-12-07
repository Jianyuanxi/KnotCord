"""项目键：CLAUDE_PROJECT_DIR 优先；否则向上找 .git 取那层目录名；找不到取 cwd 目录名。不调 git。

Claude Code 和 Codex 共用这一套规则（同一个文件夹两边得到同一个名字）。取名前先把路径写法理平：
Windows 的 \\\\?\\ 前缀、WSL 的 /mnt/c/ 写法、盘符和目录名的大小写（以磁盘上的实际写法为准；
路径不存在就原样用）。
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path

_WSL_RE = re.compile(r"^/mnt/([A-Za-z])(?:/(.*))?$")


def _name_of(p: Path) -> str:
    if p.name:
        return p.name
    # 盘符根目录：C:\ -> "C"
    return p.anchor.replace(":", "").replace("\\", "").replace("/", "") or "root"


def _normalize(path: str) -> str:
    """去掉 \\\\?\\ 前缀、把 WSL 的 /mnt/<盘>/ 换成盘符写法。只在 Windows 上动路径。"""
    if sys.platform != "win32" or not path:
        return path
    if path.startswith("\\\\?\\UNC\\"):
        path = "\\\\" + path[8:]
    elif path.startswith("\\\\?\\") or path.startswith("//?/"):
        path = path[4:]
    m = _WSL_RE.match(path)
    if m:
        path = f"{m.group(1).upper()}:/{m.group(2) or ''}"
    return path


def _true_name(p: Path) -> str:
    """目录名取磁盘上的实际写法（大小写、8.3 短名展开成长名）；路径不存在或不在 Windows 上就原样用。
    只查这一层：GetLongPathNameW 对中间层的大小写不可靠（实测只修了部分层），FindFirstFileW 取到的是真名。"""
    name = _name_of(p)
    if sys.platform != "win32" or not p.name:
        return name.upper() if sys.platform == "win32" and len(name) == 1 else name  # 盘符根目录："c" 和 "C" 同一个
    try:
        import ctypes
        from ctypes import wintypes

        class _FindData(ctypes.Structure):
            _fields_ = [("attrs", wintypes.DWORD), ("ctime", wintypes.FILETIME), ("atime", wintypes.FILETIME),
                        ("wtime", wintypes.FILETIME), ("size_hi", wintypes.DWORD), ("size_lo", wintypes.DWORD),
                        ("r0", wintypes.DWORD), ("r1", wintypes.DWORD),
                        ("name", wintypes.WCHAR * 260), ("alt", wintypes.WCHAR * 14)]

        k32 = ctypes.windll.kernel32
        k32.FindFirstFileW.restype = ctypes.c_void_p
        k32.FindFirstFileW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(_FindData)]
        k32.FindClose.argtypes = [ctypes.c_void_p]
        data = _FindData()
        h = k32.FindFirstFileW(str(p), ctypes.byref(data))
        if h and h != ctypes.c_void_p(-1).value:
            k32.FindClose(h)
            if data.name:
                return data.name
    except Exception:
        pass
    return name


_GITDIR_RE = re.compile(r"^gitdir:\s*(.+?)\s*$", re.M)
_map_cache: dict[str, tuple[float, list[tuple[str, str]]]] = {}


def _worktree_main(repo: Path) -> Path:
    """repo/.git 是文件（git worktree）时，换成主仓库目录：gitdir 指向 <主仓库>/.git/worktrees/<名>。
    worktree 和主仓库是同一件事，不该各算一个项目（12-07 评测：一个比赛项目被 worktree 拆走了三分之一的记录）。"""
    g = repo / ".git"
    try:
        if not g.is_file():
            return repo
        m = _GITDIR_RE.search(g.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return repo
    if not m:
        return repo
    gd = Path(_normalize(m.group(1)))
    if not gd.is_absolute():
        gd = (repo / gd).resolve()
    parts = gd.parts
    for i in range(len(parts) - 1, 0, -1):
        if parts[i].lower() == "worktrees" and parts[i - 1].lower() == ".git":
            main = Path(*parts[:i - 1])
            return main if (main / ".git").is_dir() else repo  # 主仓库不在了（或是测试里的假路径）就用自己
    return repo


def _map_dirs() -> list[tuple[str, str]]:
    """用户项目地图（~/CLAUDE.md，可由 projmap.map_file 改）里各行的目录：[(小写正斜杠路径, 项目键)]，按路径从深到浅。
    读失败返回空表；按文件修改时间缓存。"""
    try:
        from knotcord.core import config
        v = str(config.load().get("projmap.map_file", "") or "").strip()
        mp = Path(v).expanduser() if v else Path(os.path.expanduser("~")) / "CLAUDE.md"
        mt = mp.stat().st_mtime
    except Exception:
        return []
    hit = _map_cache.get(str(mp))
    if hit and hit[0] == mt:
        return hit[1]
    out: list[tuple[str, str]] = []
    try:
        from knotcord import projmap  # 延迟 import：projmap 也 import 本模块
        for row in projmap.parse_map(mp.read_text(encoding="utf-8-sig", errors="replace")):
            p = projmap._resolve_path(row.path_cell, row.base)
            if p:
                out.append((p.lower().rstrip("/"), _true_name(Path(p))))
    except Exception:
        out = []
    out.sort(key=lambda x: -len(x[0]))
    _map_cache[str(mp)] = (mt, out)
    return out


def _map_owner(d: Path) -> str | None:
    """d 等于或落在地图里某个项目目录下：返回那个项目的键（最深的那个）。家目录、磁盘根不算。"""
    s = str(d).replace("\\", "/").lower().rstrip("/")
    for root, key in _map_dirs():
        if s == root or s.startswith(root + "/"):
            return key
    return None


def _resolve(d: Path) -> str:
    """目录 → 项目键：先认用户地图（子目录、子仓库都归到地图里那一行），再认 git 仓库（worktree 归到主仓库）。"""
    owner = _map_owner(d)
    if owner:
        return owner
    return _true_name(d)


def project_key(cwd: str, env: Mapping | None = None) -> str:
    env = os.environ if env is None else env
    forced = env.get("CLAUDE_PROJECT_DIR")
    if forced:
        p = Path(_normalize(forced))
        return _resolve(_worktree_main(p) if (p / ".git").exists() else p)
    start = Path(_normalize(cwd)) if cwd else Path.cwd()
    owner = _map_owner(start)
    if owner:
        return owner
    cur = start
    for _ in range(64):  # 防御：不会有这么深的目录
        try:
            if (cur / ".git").exists():  # 目录或文件（worktree）都算
                return _resolve(_worktree_main(cur))
        except OSError:
            pass
        if cur.parent == cur:
            break
        cur = cur.parent
    return _true_name(start)
