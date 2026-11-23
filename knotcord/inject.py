"""开头注入文本（方案书第 4 节）。只许 import 标准库和 knotcord.core。

render()：worker/drain 在提炼落库后整段重拼，存进 kv 的 inject:<项目>。
read_for_hook()：SessionStart 只读 kv，再补第 7 项（最新会话还没提炼的提示原文前 80 字）。
装填：按顺序贪心，装不下的块整块跳过、继续试后面的；token 预算和 9000 字符硬上限都要满足。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time

from knotcord.core import config as _config
from knotcord.core import db as _db
from knotcord.core import log as _log
from knotcord.core import tokens as _tokens

_log_ = _log.get_logger("inject")

HEADER = "翻旧账：内置记忆 → knotcord search/timeline/get → ~/.claude/projects/**/*.jsonl"
_CLOSE = "</knotcord-context>"
_KEY_POINTS_MAX = 4  # 要点和开局问题关系最弱（11-23 统计），排最后、只留 4 条
_REQUEST_MAX = 50
_DONE_MAX = 80
_ASK_MAX = 40
_KEY_DAYS = 7
# 用户会说"最近那个 XX 的对话"：列近两周最近 6 个会话，带用户原话开头；更早的靠 search
_SESSIONS_DAYS, _SESSIONS_MAX = 14, 6
_SESSIONS_HINT = "用户提到“上次/最近那个对话”先对照这里；细节 get S编号，还没提炼的翻 jsonl"
_CONTINUED = "This session is being continued"
_CARD_STALE_S = 3 * 86400
_DUP_RATIO = 0.6  # 一行的汉字二元组有这么多已出现在前面的块里，就算重复，不再列
_TAIL_CHARS = 80
PROMOTE_PREFIX = "promote:"  # kv 键 promote:<项目>，由 consolidate.nominate 写
_PROMOTE_SHOW = 3
_PROMOTE_TITLE = 40
_SENT_END = re.compile(r"[。！？!?；;\n]|\.(?=\s|$)")


def _one(text) -> str:
    """压成一行，并防止内容里的标签把外层标签提前闭合。"""
    s = " ".join(str(text or "").split())
    return s.replace("<knotcord-context", "<​knotcord-context").replace(_CLOSE, "<​/knotcord-context>")


def _md(ts) -> str:
    try:
        return time.strftime("%m-%d", time.localtime(int(ts)))
    except (TypeError, ValueError, OSError, OverflowError):
        return "??-??"


_GRAM_DROP = re.compile(r"[\s\W_]+")


def _grams(text: str) -> set[str]:
    s = _GRAM_DROP.sub("", str(text or "").lower())
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _is_dup(text: str, seen: set[str]) -> bool:
    """text 的二元组大部分已在 seen（前面块的全部二元组）里：同一件事前面已经说过。"""
    g = _grams(text)
    return len(g) >= 4 and len(g & seen) / len(g) >= _DUP_RATIO


def _first_sentence(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    m = _SENT_END.search(text)
    s = text[:m.start()] if m else text
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _head(project: str, now: float) -> str:
    p = str(project).replace('"', "'")
    return f'<knotcord-context project="{p}" at="{time.strftime("%m-%d %H:%M", time.localtime(now))}">\n{HEADER}\n'


# ---------------------------------------------------------------- 各块

def _join_val(v) -> str:
    if isinstance(v, (list, tuple)):
        return "；".join(_one(x) for x in v if str(x or "").strip())
    return _one(v)


def _card_block(conn, project: str, cfg, newest: float = 0) -> str:
    """newest：本项目最近一次会话活动时间。现状卡比它早 3 天以上没更新，标一句可能过时。"""
    row = conn.execute("SELECT card, ts FROM state_cards WHERE project=? ORDER BY ts DESC, id DESC LIMIT 1",
                       (project,)).fetchone()
    if row is None:
        return ""
    try:
        card = json.loads(row[0])
    except (TypeError, ValueError):
        _log_.warning("现状卡不是合法 JSON，跳过: %s", project)
        return ""
    if not isinstance(card, dict):
        return ""
    cap = int(cfg.get("inject.card_tokens", 600))

    def build(max_items: int | None) -> str:
        lines = []
        for label, key in (("目标", "goal"), ("现状", "status"), ("决定", "decisions"),
                           ("坑", "pitfalls"), ("下一步", "next")):
            v = card.get(key)
            if isinstance(v, (list, tuple)) and max_items is not None:
                v = list(v)[:max_items]
            s = _join_val(v)
            if s:
                lines.append(f"{label}：{s}")
        if lines and newest and (row["ts"] or 0) < newest - _CARD_STALE_S:
            lines.insert(0, f"（这张卡 {_md(row['ts'])} 之后没更新，可能过时，以最近会话为准）")
        return ("## 现状\n" + "\n".join(lines) + "\n") if lines else ""

    for mi in (None, 3, 2, 1, 0):  # 超过卡的 token 上限：先砍各列表的尾部
        block = build(mi)
        if not block:
            return ""
        if _tokens.estimate(block) <= cap:
            return block
    return ""


def _unfinished_block(conn, project: str, cfg, now: float, seen: set[str] | None = None) -> str:
    """seen：现状卡的二元组；和现状卡说的是同一件事的条目不再列（去掉的不拿更旧的补位，省下的就是省下的）。"""
    cutoff = now - int(cfg.get("inject.unfinished_days", 14)) * 86400
    rows = conn.execute(
        "SELECT id, ts, title, body FROM notes WHERE project=? AND type='unfinished' AND state='active' "
        "AND coalesce(last_mentioned, ts) >= ? ORDER BY coalesce(last_mentioned, ts) DESC, id DESC LIMIT ?",
        (project, cutoff, int(cfg.get("inject.unfinished_max", 8)))).fetchall()
    lines = []
    for r in rows:
        # title 只是全文前 60 字，长条目会被截在半句：有 body（全文）用 body
        text = _one(r['body'] or r['title'])[:120]
        if not (seen and _is_dup(text, seen)):
            lines.append(f"u{r['id']} {_md(r['ts'])} {text}")
    return ("## 没做完\n" + "\n".join(lines) + "\n") if lines else ""


def _resolve_memfile(conn, file: str) -> str | None:
    if os.path.isabs(file):
        return file
    row = conn.execute("SELECT path FROM memfiles WHERE name=? OR path=?", (file, file)).fetchone()
    if row:
        return row[0]
    tail = file.replace("/", "\\").lstrip("\\")
    for (p,) in conn.execute("SELECT path FROM memfiles"):
        if p and p.replace("/", "\\").lower().endswith("\\" + tail.lower()):
            return p
    return None


def _flags_block(conn, project: str) -> str:
    rows = conn.execute("SELECT file, why, flagged_at FROM mem_flags WHERE project=? OR project IS NULL "
                        "OR project='' ORDER BY flagged_at DESC", (project,)).fetchall()
    shown, stale = [], []
    for r in rows:
        path = _resolve_memfile(conn, r["file"])
        if path is not None:
            try:
                if os.stat(path).st_mtime > (r["flagged_at"] or 0):
                    stale.append(r["file"])  # 文件在标记之后改过：当作已核实，直接删
                    continue
            except FileNotFoundError:
                stale.append(r["file"])
                continue
            except OSError:
                pass
        shown.append(f"{os.path.basename(r['file'].replace(chr(92), '/'))}：{_one(r['why'])}")
    if stale:
        with _db.write_tx(conn):
            conn.executemany("DELETE FROM mem_flags WHERE file=?", [(f,) for f in stale])
    return ("## 记忆文件可能过时\n" + "\n".join(shown) + "\n") if shown else ""


def _first_prompt(conn, sid: str) -> str:
    """会话里用户第一句像样的话：用户说"上次那个 XX 的对话"时，多半就是指这句。"""
    for (body,) in conn.execute("SELECT body FROM events WHERE session_id=? AND kind='prompt' ORDER BY id LIMIT 6",
                                (sid,)):
        s = " ".join(str(body or "").split())
        if len(s) < 4 or s.startswith(("<", "Stop hook", "[Request interrupted")) or _CONTINUED in s:
            continue
        return s
    return ""


def _last_activity(conn, project: str, now: float) -> list[tuple[str, float]]:
    """近 _SESSIONS_DAYS 天本项目的会话，按最后活动时间倒序：总结时间和 sessions.last_seen 取晚的
    （长会话的总结可能停在几天前，但人昨天还在里面聊）。"""
    cutoff = now - _SESSIONS_DAYS * 86400
    return [(r[0], r[1]) for r in conn.execute(
        "SELECT sid, max(t) FROM (SELECT session_id sid, ts t FROM summaries WHERE project=? AND ts>=? "
        "UNION ALL SELECT id, last_seen FROM sessions WHERE project=? AND last_seen>=?) "
        "GROUP BY sid ORDER BY 2 DESC LIMIT ?", (project, cutoff, project, cutoff, _SESSIONS_MAX * 2))]


def _sessions_block(conn, project: str, now: float) -> str:
    lines = []
    for sid, t in _last_activity(conn, project, now):
        s = conn.execute("SELECT id, request, completed FROM summaries WHERE session_id=? ORDER BY id DESC LIMIT 1",
                         (sid,)).fetchone()
        ask = _first_prompt(conn, sid)
        topic = _one(ask)[:_ASK_MAX] + ("…" if len(_one(ask)) > _ASK_MAX else "") if ask else ""
        if s is None:
            if topic:
                lines.append(f"{str(sid)[:8]} {_md(t)} 「{topic}」（还没提炼）")
        else:
            req = _first_sentence(s["request"], _REQUEST_MAX)
            done = _first_sentence(s["completed"], _DONE_MAX)
            head = f"「{topic}」" if topic else req
            if head or done:
                lines.append(f"S{s['id']} {_md(t)} {head}" + (f" → {done}" if done else ""))
        if len(lines) >= _SESSIONS_MAX:
            break
    return ("## 最近会话\n" + _SESSIONS_HINT + "\n" + "\n".join(lines) + "\n") if lines else ""


_OVERVIEW_DAYS, _OVERVIEW_MAX = 7, 10


def _home_key(cfg) -> str:
    forced = cfg.get("inject.home_project", "")
    if forced:
        return str(forced)
    from pathlib import Path
    from knotcord.core import project as _project
    return _project.project_key(str(Path.home()), env={})


def _overview_block(conn, project: str, now: float) -> str:
    """家目录会话常问跨项目的事（整理备忘录、各比赛进度）：每个近 7 天动过的项目一行最新进展。"""
    rows = conn.execute(
        "SELECT project, max(last_seen) t FROM sessions WHERE last_seen>=? AND project IS NOT NULL AND project!=? "
        "GROUP BY project ORDER BY t DESC LIMIT ?", (now - _OVERVIEW_DAYS * 86400, project, _OVERVIEW_MAX)).fetchall()
    lines = []
    for r in rows:
        s = conn.execute("SELECT request, completed FROM summaries WHERE project=? ORDER BY ts DESC, id DESC LIMIT 1",
                         (r["project"],)).fetchone()
        text = ""
        if s is not None:
            text = _first_sentence(s["completed"], _DONE_MAX) or _first_sentence(s["request"], _REQUEST_MAX)
        if text:
            lines.append(f"{_one(r['project'])} {_md(r['t'])} {text}")
    return ("## 各项目近况（细节 search 时带 project）\n" + "\n".join(lines) + "\n") if lines else ""


def _points_block(conn, project: str, now: float, seen: set[str] | None = None) -> str:
    """seen：现状卡 + 没做完的二元组；前面已经说过的同一件事不再列。"""
    rows = conn.execute(
        "SELECT id, ts, type, title FROM notes WHERE project=? AND state='active' AND ts>=? "
        "AND type!='unfinished' AND (type IN ('decision','bugfix') OR tags LIKE '%gotcha%') "
        "ORDER BY ts DESC, id DESC LIMIT ?", (project, now - _KEY_DAYS * 86400, _KEY_POINTS_MAX)).fetchall()
    lines = [f"n{r['id']} {_md(r['ts'])} {_one(r['type'])} {_one(r['title'])[:120]}"
             for r in rows if not (seen and _is_dup(r["title"], seen))]
    return ("## 要点\n" + "\n".join(lines) + "\n") if lines else ""


# ---------------------------------------------------------------- 装填

def _fits(text: str, cfg) -> bool:
    return (len(text) <= int(cfg.get("inject.hard_chars", 9000))
            and _tokens.estimate(text) <= int(cfg.get("inject.budget_tokens", 2000)))


def render(conn, project: str) -> str:
    """按方案书第 4 节顺序重拼注入文本（第 7 项除外），写入 kv 的 inject:<project>，返回文本。"""
    cfg = _config.load()
    now = time.time()
    act = _last_activity(conn, project, now)
    card = _card_block(conn, project, cfg, act[0][1] if act else 0)
    seen = _grams(card)
    unf = _unfinished_block(conn, project, cfg, now, seen)
    blocks = [  # 装不下时靠前的优先：最近会话排第二，保证"上次那个对话"能对上
        card,
        _overview_block(conn, project, now) if project == _home_key(cfg) else "",
        _sessions_block(conn, project, now),
        unf,
        _flags_block(conn, project),
        _points_block(conn, project, now, seen | _grams(unf)),
    ]
    head = _head(project, now)
    accepted: list[str] = []
    for blk in blocks:
        if not blk:
            continue
        if _fits(head + "".join(accepted) + blk + _CLOSE, cfg):
            accepted.append(blk)
        # 装不下：整块跳过，继续试后面的
    text = (head + "".join(accepted) + _CLOSE) if accepted else ""
    _db.kv_set(conn, f"inject:{project}", text)
    return text


def render_with_home(conn, project: str) -> str:
    """提炼提交后用：重拼本项目，再顺带重拼家目录的（它的「各项目近况」要跟着别的项目变）。"""
    text = render(conn, project)
    home = _home_key(_config.load())
    if home and home != project:
        render(conn, home)
    return text


# ---------------------------------------------------------------- SessionStart 用

def _tail_block(conn, project: str, exclude_session: str | None, cfg, now: float) -> str:
    cutoff = now - int(cfg.get("inject.unfinished_days", 14)) * 86400
    sql = "SELECT id FROM sessions WHERE project=? AND last_seen>=?"
    args: list = [project, cutoff]
    if exclude_session:
        sql += " AND id!=?"
        args.append(exclude_session)
    sess = conn.execute(sql + " ORDER BY last_seen DESC LIMIT 1", args).fetchone()
    if sess is None:
        return ""
    sid = sess[0]
    cnt, first_id = conn.execute(
        # 从 claude-mem 迁来的事件（origin='claude-mem'）按设计不提炼，batch_id 永远为空，不算"未提炼"
        "SELECT count(*), min(id) FROM events WHERE session_id=? AND batch_id IS NULL AND kind='prompt' "
        "AND origin='knotcord'",
        (sid,)).fetchone()
    if not cnt:
        return ""
    ts, body = conn.execute("SELECT ts, body FROM events WHERE id=?", (first_id,)).fetchone()
    files = []
    for (brief,) in conn.execute(
            "SELECT brief FROM events WHERE session_id=? AND batch_id IS NULL AND kind='tool' "
            "AND tool IN ('Edit','Write') AND origin='knotcord' ORDER BY id DESC LIMIT 12", (sid,)):
        name = os.path.basename((brief or "").replace("\\", "/"))
        if name and name not in files:
            files.append(name)
        if len(files) >= 3:
            break
    line = f"未提炼 {_md(ts)} {str(sid)[:8]}：{_one(body)[:_TAIL_CHARS]}"
    if cnt > 1:
        line += f"（另有 {cnt - 1} 条提示）"
    if files:
        line += "｜改过：" + "、".join(files)
    return "## 未提炼\n" + line + "\n"


def _corrupt_line(conn) -> str:
    """细则 5.3：quick_check 没过时 janitor 在 kv 的 db_corrupt 里写了说明，注入第一行就写出来。不受预算约束。"""
    try:
        msg = _db.kv_get(conn, "db_corrupt", "") or ""
    except sqlite3.Error:
        return ""
    msg = msg.split("（quick_check")[0].strip()
    lines = [f"! {_one(msg)}\n"] if msg else []
    try:  # 提炼告警（余额不足、到上限、批次作废）：和库损坏一样放最前面，不占预算
        from knotcord import health  # 不能经 knotcord.extract：hook 进程要轻
        # 偶尔坏 1 批不用用户动手（事件已走零模型兜底），开局只在 24 小时内坏 2 批以上才提；doctor 照常全报
        lines += [f"! {_one(h)}\n" for h in health.lines(conn, _config.load(), min_dead=2)]
    except Exception:
        pass
    return "".join(lines)


def _promote_block(conn, project: str) -> str:
    """每周整理（consolidate.nominate）按项目存的晋升提名：一行提示，列前 3 条。"""
    try:
        raw = _db.kv_get(conn, PROMOTE_PREFIX + project, "") or ""
        items = json.loads(raw) if raw else []
    except (sqlite3.Error, ValueError):
        return ""
    if not isinstance(items, list) or not items:
        return ""
    names = []
    for it in items[:_PROMOTE_SHOW]:
        if isinstance(it, dict):
            names.append(f"n{it.get('id')} {_one(it.get('title'))[:_PROMOTE_TITLE]}")
    if not names:
        return ""
    return f"有 {len(items)} 条笔记被反复取用，可考虑写进记忆文件：{'；'.join(names)}\n"


def _related_block(conn, project: str, cfg) -> str:
    """项目地图（projmap）里本项目的相关项目：一行（只给 Codex 用）。没算过、关着、没有相关项目都不输出。"""
    if not cfg.get("projmap.enabled", True):
        return ""
    from knotcord import projmap
    items = projmap.related(conn, project)
    parts = [f"{_one(it['project'])}（{_one(it.get('why'))}）" if it.get("why") else _one(it["project"])
             for it in items]
    return ("相关项目：" + "、".join(parts) + "\n") if parts else ""


def read_for_hook(conn, project: str, *, exclude_session: str | None = None, client: str = "claude") -> str:
    """读 kv 里拼好的文本，再补：库损坏提示（第一行，不占预算）、第 7 项、相关项目行、晋升提名行（后三项受预算约束）。
    相关项目行只给 Codex（client="codex"）：Claude Code 本来就会加载项目的 CLAUDE.local.md，不重复输出。
    无内容返回空串。conn 可以是只读连接。"""
    cfg = _config.load()
    text = _db.kv_get(conn, f"inject:{project}", "") or ""
    now = time.time()
    corrupt = _corrupt_line(conn)
    optional = [b for b in (_tail_block(conn, project, exclude_session, cfg, now),
                            _related_block(conn, project, cfg) if client == "codex" else "",
                            _promote_block(conn, project)) if b]
    if not corrupt and not optional:
        return text
    base = text[:-len(_CLOSE)] if text.endswith(_CLOSE) else _head(project, now)
    if corrupt:  # 插在开头标签行之后、抬头之前：整段注入的第一行内容
        first, _, rest = base.partition("\n")
        base = first + "\n" + corrupt + rest
    cur, changed = base, bool(corrupt)
    for blk in optional:
        if _fits(cur + blk + _CLOSE, cfg):
            cur += blk
            changed = True
    return (cur + _CLOSE) if changed else text
