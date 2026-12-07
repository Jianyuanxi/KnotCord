"""项目键归并（12-07）：worktree 归到主仓库；落在用户地图某行目录下的子目录、子仓库归到那一行。"""
from knotcord.core import config, project


def _map(tmp_path, monkeypatch, rows):
    mp = tmp_path / "MAP.md"
    lines = ["# 地图", "", "| 名字 | 路径 | 是什么 | 关联 |", "|---|---|---|---|"]
    lines += [f"| {n} | `{p}` | x | — |" for n, p in rows]
    mp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    real = config.load

    class Fake:
        def get(self, k, d=None):
            return str(mp) if k == "projmap.map_file" else real().get(k, d)
    monkeypatch.setattr(config, "load", lambda *a, **kw: Fake())
    project._map_cache.clear()


def test_worktree_goes_to_main_repo(tmp_path, monkeypatch):
    _map(tmp_path, monkeypatch, [])
    main = tmp_path / "Kernel"
    (main / ".git" / "worktrees" / "wt-fix").mkdir(parents=True)
    wt = tmp_path / "wt-fix"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'wt-fix'}\n", encoding="utf-8")
    assert project.project_key(str(wt), env={}) == "Kernel"
    assert project.project_key(str(wt / "src"), env={}) == "Kernel"
    assert project.project_key("", env={"CLAUDE_PROJECT_DIR": str(wt)}) == "Kernel"


def test_subrepo_under_map_row_merges(tmp_path, monkeypatch):
    comp = tmp_path / "某比赛"
    repo = comp / "KernelRepo"
    (repo / ".git").mkdir(parents=True)
    _map(tmp_path, monkeypatch, [("比赛", str(comp).replace("\\", "/"))])
    assert project.project_key(str(repo), env={}) == "某比赛"
    assert project.project_key(str(repo / "kernel"), env={}) == "某比赛"
    assert project.project_key(str(comp), env={}) == "某比赛"
    assert project.project_key("", env={"CLAUDE_PROJECT_DIR": str(repo)}) == "某比赛"


def test_outside_map_unchanged(tmp_path, monkeypatch):
    _map(tmp_path, monkeypatch, [("别的", str(tmp_path / "Other").replace("\\", "/"))])
    p = tmp_path / "Solo"
    (p / ".git").mkdir(parents=True)
    assert project.project_key(str(p), env={}) == "Solo"
    # 名字是前缀但不是子目录：OtherX 不归 Other
    q = tmp_path / "OtherX"
    q.mkdir()
    assert project.project_key(str(q), env={}) == "OtherX"
