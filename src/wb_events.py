"""本地事件留痕：记录 401/凭证撤销/并发保护等关键事件（只记元数据，不含令牌）。

默认写到 %LOCALAPPDATA%\\WorkBuddySignin\\events.log（可用 WORKBUDDY_EVENTS_FILE
覆盖），按大小自动截断保留最近记录，便于排查 401 是脚本并发、客户端在线还是
服务端撤销引起。所有 detail 落盘前统一脱敏。
"""

import json
import os
import threading
import time

import wb_atomic
import wb_redact

_LOCK = threading.Lock()
MAX_BYTES = 512 * 1024
KEEP_LINES = 400


def events_path():
    override = os.environ.get("WORKBUDDY_EVENTS_FILE")
    if override:
        return override
    local = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(local, "WorkBuddySignin", "events.log")


def _trim(path):
    try:
        if os.path.getsize(path) <= MAX_BYTES:
            return
    except OSError:
        return
    tmp = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
        tail = lines[-KEEP_LINES:]
        tmp = path + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.writelines(tail)
        wb_atomic.replace_with_retry(tmp, path)
    except Exception:  # noqa: BLE001
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:  # noqa: BLE001
                pass


def record(event, uid="", account="", detail="", **extra):
    """追加一条事件记录；任何异常都吞掉，不能影响主流程。"""
    entry = {
        "time": int(time.time()),
        "event": str(event or "unknown")[:64],
        "uid": str(uid or "")[:80],
        "account": str(account or "")[:120],
        "detail": wb_redact.redact(str(detail or ""))[:200],
    }
    for key, value in extra.items():
        if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
            entry[str(key)[:32]] = value
        elif isinstance(value, str):
            entry[str(key)[:32]] = wb_redact.redact(value)[:120]
    try:
        path = events_path()
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        line = json.dumps(entry, ensure_ascii=False)
        with _LOCK:
            _trim(path)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass
