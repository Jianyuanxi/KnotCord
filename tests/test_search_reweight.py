"""检索调权（12-07）：提问原话降权、纠错笔记加权、被更新纠错盖过的旧总结/发现降权。"""
import sqlite3

from knotcord.search.api import _reweight


class Cfg(dict):
    def get(self, k, d=None):
        return super().get(k, d)


def _conn():
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, type TEXT, tags TEXT, title TEXT)")
    c.execute("CREATE TABLE summaries(id INTEGER PRIMARY KEY, request TEXT)")
    c.executemany("INSERT INTO notes VALUES(?,?,?,?)", [
        (1, "decision", '["correction"]', "错判官方无 400K 推荐 → 官方默认就是 400K"),   # 新的纠错
        (2, "discovery", '["gotcha"]', "300K 自动压缩是有意配置，官方默认约 967K"),     # 旧发现，同一件事
        (3, "discovery", "[]", "自动压缩"),                                             # 别的项目的旧发现
        (4, "change", "[]", "改了 400K"),
        (8, "discovery", "[]", "GitHub 账号被标记，全站对外 404"),                      # 同项目但无关 → 不降
    ])
    c.executemany("INSERT INTO summaries VALUES(?,?)", [(10, "确认官方是否建议自动压缩调到 400k"), (11, "后来的总结")])
    return c


def test_reweight():
    items = [
        (1.0, 0, "summary", 10, "A", 100),   # 比纠错旧的总结 → 降
        (1.0, 0, "note", 1, "A", 200),       # 纠错 → 升
        (1.0, 0, "note", 2, "A", 150),       # 比纠错旧的发现 → 降
        (1.0, 0, "note", 3, "B", 50),        # 别的项目 → 不动
        (1.0, 0, "prompt", 7, "A", 300),     # 提问原话 → 降
        (1.0, 0, "summary", 11, "A", 300),   # 比纠错新的总结 → 不动
        (1.0, 0, "note", 4, "A", 10),        # change 类不受"旧发现"规则影响
        (1.0, 0, "note", 8, "A", 120),       # 同项目更旧，但和纠错说的不是一件事 → 不动
    ]
    got = {(x[2], x[3]): round(x[0], 2) for x in _reweight(_conn(), items, Cfg())}
    assert got[("summary", 10)] == 0.6
    assert got[("note", 1)] == 1.3
    assert got[("note", 2)] == 0.6
    assert got[("note", 3)] == 1.0
    assert got[("prompt", 7)] == 0.6
    assert got[("summary", 11)] == 1.0
    assert got[("note", 4)] == 1.0
    assert got[("note", 8)] == 1.0


def test_old_unfinished_down():
    import time
    c = _conn()
    c.execute("INSERT INTO notes VALUES(5, 'unfinished', '[]', 'a')")
    c.execute("INSERT INTO notes VALUES(6, 'unfinished', '[]', 'b')")
    now = time.time()
    items = [(1.0, 0, "note", 5, "A", now - 40 * 86400), (1.0, 0, "note", 6, "A", now - 3 * 86400)]
    got = {x[3]: round(x[0], 2) for x in _reweight(c, items, Cfg())}
    assert got == {5: 0.5, 6: 1.0}
