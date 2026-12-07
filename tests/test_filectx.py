"""按文件注入历史（12-07）。"""
import json
import sqlite3

from knotcord import filectx


class Cfg(dict):
    def get(self, k, d=None):
        return super().get(k, d)


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, project TEXT, ts INTEGER, type TEXT, title TEXT, "
              "files TEXT, tags TEXT, state TEXT)")
    rows = [
        (1, "K", 100, "change", "改了 fs.rs 的 openat", ["kernel/src/syscall/fs.rs"], [], "active"),
        (2, "K", 200, "bugfix", "fs.rs 里 dup3 少判 fd 上限", ["NoAxiom/kernel/src/syscall/fs.rs"], [], "active"),
        (3, "K", 300, "decision", "错把相对路径当绝对 → 先 canonicalize", ["kernel/src/syscall/fs.rs"],
         ["correction"], "active"),
        (4, "Other", 400, "bugfix", "别的项目同名文件", ["src/syscall/fs.rs"], [], "active"),
        (5, "K", 500, "bugfix", "已被取代", ["kernel/src/syscall/fs.rs"], [], "superseded"),
        (6, "X", 50, "discovery", "绝对路径记录", ["E:/Proj/kernel/src/syscall/fs.rs"], [], "active"),
        (7, "K", 600, "unfinished", "尚未改完", ["kernel/src/syscall/fs.rs"], [], "active"),
    ]
    c.executemany("INSERT INTO notes VALUES(?,?,?,?,?,?,?,?)",
                  [(i, p, t, ty, ti, json.dumps(f), json.dumps(tg), s) for i, p, t, ty, ti, f, tg, s in rows])
    return c


def test_find_ranks_and_filters():
    got = filectx.find(_conn(), r"E:\Proj\NoAxiom\kernel\src\syscall\fs.rs", "K", Cfg())
    ids = [g[0] for g in got]
    assert ids == [3, 2, 1]          # 纠错 > 修复 > 其余；别的项目的相对路径、已取代、未完成都不要


def test_absolute_path_any_project():
    got = filectx.find(_conn(), "E:/Proj/kernel/src/syscall/fs.rs", "Z", Cfg())
    assert [g[0] for g in got] == [6]


def test_run_once_per_file(tmp_path, monkeypatch):
    monkeypatch.setenv("KNOTCORD_HOME", str(tmp_path))
    data = {"tool_name": "Read", "session_id": "s1", "cwd": str(tmp_path),
            "tool_input": {"file_path": r"D:\Proj\a.py"}}
    assert filectx.run(data, Cfg()) == ""   # 库不存在：静默
    assert filectx.run(data, Cfg()) == ""
    assert filectx._load("s1") == {"d:/proj/a.py"}
    tmpf = dict(data, session_id="s2", tool_input={"file_path": str(tmp_path / "b.py")})
    assert filectx.run(tmpf, Cfg()) == "" and filectx._load("s2") == set()   # 临时目录里的文件不附、不记
    data2 = dict(data, tool_name="Grep")
    assert filectx.run(data2, Cfg()) == ""
    skip = dict(data, tool_input={"file_path": "C:/Users/x/.claude/projects/p/s.jsonl"})
    assert filectx.run(skip, Cfg()) == ""
