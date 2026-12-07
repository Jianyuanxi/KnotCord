"""按新的项目键规则（worktree 归主仓库、地图子目录归地图那一行）把库里拆散的旧项目并回去。

用法：python tools/merge_projects.py            预演，只打印计划
      python tools/merge_projects.py --apply    执行（先自己备份库）
判定：某个旧项目名的所有会话 cwd 用新规则算出来都是同一个新名，且新名不同，才合并；cwd 各归各的就不动、打印出来。
"""
import os
import sys
from collections import defaultdict

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from knotcord.cli import rename_project  # noqa: E402
from knotcord.core import db, project    # noqa: E402

apply = "--apply" in sys.argv
conn = db.connect()
plan, mixed = [], []
rows = conn.execute("SELECT project, cwd FROM sessions WHERE cwd IS NOT NULL AND cwd != ''").fetchall()
by = defaultdict(set)
for r in rows:
    by[r[0]].add(r[1])
for old, cwds in sorted(by.items()):
    news = {project.project_key(c, env={}) for c in cwds}
    if len(news) == 1:
        new = news.pop()
        if new != old:
            plan.append((old, new))
    elif old not in news:
        mixed.append((old, sorted(news)))
for old, new in plan:
    n = conn.execute("SELECT count(*) FROM notes WHERE project=?", (old,)).fetchone()[0]
    print(f"{'合并' if apply else '计划'} {old} → {new}（笔记 {n}）")
    if apply:
        rename_project(conn, old, new)
for old, news in mixed:
    print(f"不动（会话分属多个新项目）{old}: {news}")
conn.close()
print(f"共 {len(plan)} 个旧名{'已合并' if apply else '待合并'}")
