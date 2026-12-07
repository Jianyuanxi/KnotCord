"""hook 统一入口（细则 6.3 的六条模板）。

用法：python -I -S -X utf8 <插件根>\\knotcord\\hooks\\entry.py <session-start|prompt|session-end|stop|pre-compact>
stdin 是 Claude Code 给的 JSON。任何情况下都 exit 0；只许 import 标准库和 knotcord.core / knotcord.inject。
"""

import os
import sys

# 模板第 1 条：第一行检查 KNOTCORD_INTERNAL（提炼子进程、drain 自己都带它，防止递归）
if __name__ == "__main__" and os.environ.get("KNOTCORD_INTERNAL"):
    os._exit(0)

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

KILL_AFTER_S = 1.0          # 模板第 3 条：1 秒自杀定时器
INJECT_KILL_AFTER_S = 2.5   # 会注入的两个事件（session-start、prompt）放宽到这么久
DB_BUSY_MS = 400            # 写 pending 时撞锁最多等这么久；SessionStart 是 300
LAST_MSG_MAX = 20_000       # kv 里存的 last_assistant_message 上限

# 调用方：argv 里带 --codex 就是 Codex 的 hook（字段名和 Claude Code 一致，差别只有下面几处）
_CLIENT = "claude"


def _log_error(what: str) -> None:
    try:
        from knotcord.core import log
        log.get_logger("hook").error("%s", what, exc_info=True)
    except Exception:
        pass


def _read_input() -> dict:
    # 模板第 5 条：按字节读再按 UTF-8 解码，路径原样用
    import json
    try:
        raw = sys.stdin.buffer.read()
    except Exception:
        return {}
    try:
        data = json.loads(raw.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


_FIRST_PROMPT_MAX_BYTES = 100_000  # 补注入只给刚开的会话：记录文件超过这么大就当老会话，不补


def _started_marker(sid) -> str | None:
    if not isinstance(sid, str) or not sid or any(c in sid for c in "\\/:"):
        return None
    from knotcord.core import paths
    if not paths.db_path().exists():
        return None  # 库还没建：没有记忆可注入，也不凭空建目录
    return str(paths.tmp_dir() / f"started-{sid}")  # janitor 6 小时后清掉；之后靠记录文件大小判断


def _mark_started(data: dict) -> None:
    marker = _started_marker(data.get("session_id"))
    if marker:
        try:
            open(marker, "a").close()
        except OSError:
            pass


def _session_start(data: dict) -> None:
    if data.get("source") == "resume":  # 保住提示缓存：resume 不注入
        _mark_started(data)
        return
    # 标记在输出之后才写：注入途中被自杀定时器杀掉时没有标记，第一问还能补（12-04 TrayVol 会话就是先写标记后被杀）
    _emit_inject(data, "session-start")
    _mark_started(data)


def _need_first_prompt_inject(data: dict) -> bool:
    """桌面端有时整个不触发 SessionStart:startup（11-19～23 实测 7 个新会话，连全局开局 hook 也没跑），
    UserPromptSubmit 照常触发：没见过开局标记、记录文件还很小的会话，第一问时补注入。"""
    tp = data.get("transcript_path")
    if _CLIENT != "claude" or not isinstance(tp, str) or not tp:
        return False
    try:
        if os.path.getsize(tp) > _FIRST_PROMPT_MAX_BYTES:
            return False  # 老会话：多数提问走到这里就返回，不碰 tmp、不连库
    except OSError:
        pass  # 文件还没建：就是刚开的会话
    marker = _started_marker(data.get("session_id"))
    return bool(marker) and not os.path.exists(marker)  # 标记由 _prompt 在输出后写，只补一次


def _emit_inject(data: dict, via: str) -> None:
    import time
    t0 = time.perf_counter()
    from knotcord.core import db, project
    sid = data.get("session_id")
    # Codex：env={} 防止从 Claude Code 终端里启动时带进 CLAUDE_PROJECT_DIR；入库那边也是 env={}，两边才对得上
    proj = project.project_key(data.get("cwd") or "", env={} if _CLIENT == "codex" else None)
    try:
        conn = db.connect(readonly=True, busy_timeout_ms=300)
    except FileNotFoundError:
        return  # 库还没建：没有记忆，什么都不注入
    try:
        from knotcord import inject
        text = inject.read_for_hook(conn, proj, exclude_session=sid if isinstance(sid, str) else None,
                                    client=_CLIENT)
    finally:
        conn.close()
    if text:
        if _CLIENT == "codex":
            # Codex 在 Windows 里经 PowerShell 转发 hook 输出，会按系统代码页（GBK）重编码，中文会坏；
            # 输出 ASCII 的 JSON（\uXXXX 转义）就不受影响。additionalContext 会作为开发者上下文注入
            import json
            sys.stdout.write(json.dumps({"hookSpecificOutput": {
                "hookEventName": "SessionStart", "additionalContext": text}}, ensure_ascii=True) + "\n")
        else:
            sys.stdout.write(text + "\n")
        sys.stdout.flush()
    try:  # 每个会话一两行：留证据看注入是否真的发出、花了多久（排查漏注入用）
        from knotcord.core import log
        log.get_logger("hook").info("注入 via=%s client=%s project=%s session=%s 字数=%d 耗时=%.2fs",
                                    via, _CLIENT, proj, str(sid)[:8], len(text or ""), time.perf_counter() - t0)
    except Exception:
        pass


def _prompt(data: dict) -> None:
    """UserPromptSubmit：开局漏注入时第一问补上；提问前自动召回（默认关闭）。"""
    if _need_first_prompt_inject(data):
        _emit_inject(data, "first-prompt")
        _mark_started(data)
    from knotcord.core import config
    cfg = config.load()
    if not cfg.get("recall.enabled", False):
        return
    from knotcord import recall
    text = recall.run(data, cfg)
    if text:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()


def _pre_tool(data: dict) -> None:
    """PreToolUse（读写文件）：第一次碰某个文件时附上它以前的坑、修复、决定（filectx.enabled，默认开）。"""
    from knotcord.core import config
    cfg = config.load()
    if not cfg.get("filectx.enabled", True):
        return
    from knotcord import filectx
    text = filectx.run(data, cfg)
    if text:
        import json
        sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                                            "additionalContext": text}}, ensure_ascii=True) + "\n")
        sys.stdout.flush()


def _enqueue(data: dict, reason: str, *, keep_last_msg: bool = False) -> None:
    from knotcord.core import db
    sid = data.get("session_id")
    if not isinstance(sid, str) or not sid:
        return
    path = data.get("transcript_path")
    # retry=False：撞锁只等 busy_timeout（0.4 秒）一次，等不到就放弃，由外层记日志；
    # 带退避的重试会超过 hook 的 1 秒上限
    conn = db.connect(busy_timeout_ms=DB_BUSY_MS, retry=False)
    try:
        import time
        with db.write_tx(conn, retry=False):
            conn.execute(
                "INSERT INTO pending(session_id, client, transcript_path, reason, enqueued_at) VALUES(?,?,?,?,?)",
                (sid, _CLIENT, path if isinstance(path, str) else None, reason, int(time.time())))
            msg = data.get("last_assistant_message")
            if keep_last_msg and isinstance(msg, str) and msg.strip():
                from knotcord.core.redact import redact
                if len(msg) > LAST_MSG_MAX:
                    msg = msg[:15_000] + "\n…\n" + msg[-5_000:]
                conn.execute(
                    "INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (f"last_msg:{sid}", redact(msg)))
    finally:
        conn.close()


def _drain_cmd() -> list:
    import json
    override = os.environ.get("KNOTCORD_DRAIN_CMD")  # 测试用：整体替换拉起的命令
    if override:
        cmd = json.loads(override)
        if isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd):
            return cmd
    exe = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(exe):
        exe = sys.executable
    return [exe, "-I", "-X", "utf8", os.path.join(ROOT, "knotcord", "boot.py"), "drain"]


def _session_end(data: dict) -> None:
    try:
        _enqueue(data, "end")
    except Exception:
        _log_error("session-end 写 pending 失败")
    try:  # 召回的会话内去重状态文件：会话结束就删（没开召回时文件不存在，unlink 失败即忽略）
        sid = data.get("session_id")
        if isinstance(sid, str) and sid:
            from knotcord import filectx, recall
            recall.forget(sid)
            filectx.forget(sid)
    except Exception:
        _log_error("session-end 清理召回状态失败")
    from knotcord.core import proc
    proc.spawn_detached(_drain_cmd())  # 拉起后不等待；失败由外层记日志


def _stop(data: dict) -> None:
    _enqueue(data, "stop", keep_last_msg=True)  # mcp_tool hook 不可用时的备用路径


def _pre_compact(data: dict) -> None:
    _enqueue(data, "compact")


_EVENTS = {
    "session-start": _session_start,
    "prompt": _prompt,
    "session-end": _session_end,
    "stop": _stop,
    "pre-compact": _pre_compact,
    "pre-tool": _pre_tool,
}


def main(argv=None) -> int:
    if os.environ.get("KNOTCORD_INTERNAL"):
        return 0
    import threading
    timer = threading.Timer(KILL_AFTER_S, os._exit, (0,))
    timer.daemon = True
    timer.start()
    try:
        # 模板第 2 条：-I 会忽略编码环境变量，输出编码自己设
        try:
            sys.stdout.reconfigure(encoding="utf-8", newline="\n")  # 不让 Windows 把 \n 写成 \r\n
        except Exception:
            pass
        argv = sys.argv[1:] if argv is None else argv
        global _CLIENT
        _CLIENT = "codex" if "--codex" in argv[1:] else "claude"
        handler = _EVENTS.get(argv[0]) if argv else None
        if handler is None:
            return 0
        if argv[0] in ("session-start", "prompt"):
            # 注入要连库、拼文本：开会话时机器忙，冷启动可能超过 1 秒。放宽到 2.5 秒（hook 超时 3～5 秒）
            timer.cancel()
            timer = threading.Timer(INJECT_KILL_AFTER_S, os._exit, (0,))
            timer.daemon = True
            timer.start()
        handler(_read_input())
    except Exception:
        _log_error("hook %s 失败" % (argv[0] if argv else "?"))  # 模板第 4 条：只写日志，不让 Claude Code 看到报错
    return 0


if __name__ == "__main__":
    try:
        main()
        sys.stdout.flush()
    except Exception:
        pass
    os._exit(0)
