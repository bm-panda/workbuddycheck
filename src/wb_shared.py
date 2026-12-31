"""本机共享记忆与会话归属管理。

三个客户端（WorkBuddy 桌面端、CodeBuddy CLI、CodeBuddy 桌面端）的会话正文
和项目文件天然与账号无关，按账号隔离的只是 SQLite 索引里的 user_id 以及
WorkBuddy 的按 uid 记忆 / 人格档案文件。

本模块负责：
    - WorkBuddy 记忆与人格档案的多账号追加去重合并，并投影到目标 uid；
    - 会话索引 user_id 的跨账号投影（只改本地库，不碰云端数据）；
    - 切换前的数据快照与回滚；
    - 共享状态摘要。

只做本机文件与 SQLite 读写，不发网络请求。
"""

import datetime
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time

import wb_atomic

PERSONA_FILES = ("IDENTITY.md", "SOUL.md", "USER.md", "BOOTSTRAP.md")
MEMORY_JSON_RE = re.compile(r"RAW_JSON_START\s*(.*?)\s*RAW_JSON_END", re.S)
CLOUD_TRANSPORT = "cloud"
EDGE_SYNC_DB_NAME = "edge-sync-mapping-v4.db"
EDGE_CHANNEL_PREFIX = "convmsg:"


class ShareError(RuntimeError):
    """共享记忆 / 会话操作失败，message 可直接展示给用户。"""


def local_appdata():
    return os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local")


def workbuddy_home():
    return os.path.join(os.path.expanduser("~"), ".workbuddy")


def codebuddy_home():
    return os.path.join(os.path.expanduser("~"), ".codebuddy")


def workbuddy_db_path():
    return os.path.join(workbuddy_home(), "workbuddy.db")


def edge_sync_db_path():
    return os.path.join(workbuddy_home(), EDGE_SYNC_DB_NAME)


def codebuddy_db_path():
    return os.path.join(codebuddy_home(), "codebuddy.db")


def workbuddy_memory_dir():
    return os.path.join(workbuddy_home(), "memory")


def workbuddy_persona_dir(uid):
    return os.path.join(workbuddy_home(), "user-%s-personal" % uid)


def vault_root():
    return os.path.join(local_appdata(), "WorkBuddySignin", "shared")


def workbuddy_vault_dir():
    return os.path.join(vault_root(), "workbuddy")


def _atomic_write_bytes(path, data):
    directory = os.path.dirname(path) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + os.path.basename(path) + ".", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        wb_atomic.replace_with_retry(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_text(path, text):
    _atomic_write_bytes(path, text.encode("utf-8"))


def _read_text(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return ""


def _now_iso():
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (
        now.microsecond // 1000)


def _norm_key(text):
    return " ".join(text.split())


def merge_lines(texts):
    """多份文本按行追加去重：保留首次出现顺序，忽略空行与重复行。"""
    seen = set()
    merged = []
    for text in texts:
        if not isinstance(text, str) or not text.strip():
            continue
        for raw in text.splitlines():
            line = raw.rstrip()
            if not line.strip():
                continue
            key = _norm_key(line)
            if key in seen:
                continue
            seen.add(key)
            merged.append(line)
    return "\n".join(merged).strip()


def merge_markdown_blocks(texts):
    """人格档案按段落（空行分隔）追加去重，保留原始 Markdown 结构。"""
    seen = set()
    merged = []
    for text in texts:
        if not isinstance(text, str) or not text.strip():
            continue
        for block in re.split(r"\n\s*\n", text.strip()):
            block = block.strip("\n").rstrip()
            key = _norm_key(block)
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(block)
    return "\n\n".join(merged)


def parse_workbuddy_memory(text):
    """解析 WorkBuddy <uid>_memory.md，返回 memoryBlock / version 等。"""
    info = {"memory_block": "", "version": 0, "updated_at": ""}
    if not isinstance(text, str) or not text.strip():
        return info
    match = MEMORY_JSON_RE.search(text)
    if match:
        try:
            data = json.loads(match.group(1))
        except (ValueError, TypeError):
            data = None
        if isinstance(data, dict):
            block = data.get("memoryBlock")
            if isinstance(block, str):
                info["memory_block"] = block
            try:
                info["version"] = int(data.get("version") or 0)
            except (TypeError, ValueError):
                info["version"] = 0
            updated_at = data.get("updatedAt")
            if isinstance(updated_at, str):
                info["updated_at"] = updated_at
            return info
    # 旧格式或损坏的 JSON：退回到 ## Memory Block 与 --- 之间的正文
    body = text
    start = body.find("## Memory Block")
    if start >= 0:
        body = body[start + len("## Memory Block"):]
    sep = body.rfind("\n---")
    if sep >= 0:
        body = body[:sep]
    info["memory_block"] = body.strip()
    version = re.search(r">\s*Version:\s*(\d+)", text)
    if version:
        info["version"] = int(version.group(1))
    return info


def render_workbuddy_memory(uid, memory_block, version, updated_at=None):
    updated_at = updated_at or _now_iso()
    payload = {"uid": uid, "memoryBlock": memory_block or ""}
    if int(version or 0) > 0:
        payload["version"] = int(version)
    payload["updatedAt"] = updated_at
    raw = json.dumps(payload, ensure_ascii=False, indent=2)
    lines = [
        "# User Memory Profile",
        "> Last updated: " + updated_at,
        "> Version: %d" % int(version or 0),
        "",
        "## Memory Block",
        "",
        memory_block or "",
        "",
        "---",
        "",
        "<!-- RAW_JSON_START",
        raw,
        "RAW_JSON_END -->",
        "",
    ]
    return "\n".join(lines)


def _list_workbuddy_memory_files():
    directory = workbuddy_memory_dir()
    if not os.path.isdir(directory):
        return []
    names = [name for name in os.listdir(directory)
             if name.endswith("_memory.md")]
    paths = [os.path.join(directory, name) for name in names]
    paths.sort(key=lambda p: (os.path.getmtime(p), p))
    return paths


def _list_persona_dirs():
    home = workbuddy_home()
    if not os.path.isdir(home):
        return []
    out = []
    for name in sorted(os.listdir(home)):
        path = os.path.join(home, name)
        if name.startswith("user-") and name.endswith("-personal") and os.path.isdir(path):
            out.append(path)
    return out


def sync_workbuddy_shared(uid):
    """把各账号记忆 / 人格档案追加去重合并，并投影到目标 uid。"""
    uid = str(uid or "")
    if not uid:
        raise ShareError("缺少目标账号 uid")
    vault = workbuddy_vault_dir()
    vault_mem_path = os.path.join(vault, "memory_block.md")

    memory_entries = []
    for path in _list_workbuddy_memory_files():
        memory_entries.append(parse_workbuddy_memory(_read_text(path)))
    blocks = [entry["memory_block"] for entry in memory_entries]
    vault_block = _read_text(vault_mem_path)
    merged_block = merge_lines([vault_block] + blocks)
    max_version = max([entry["version"] for entry in memory_entries] + [0])

    if merged_block != vault_block.strip():
        _atomic_write_text(vault_mem_path, merged_block or "")

    memory_changed = False
    target_mem_path = os.path.join(workbuddy_memory_dir(), uid + "_memory.md")
    current = parse_workbuddy_memory(_read_text(target_mem_path))
    if current["memory_block"].strip() != merged_block:
        new_version = max_version + 1 if max_version else 1
        _atomic_write_text(
            target_mem_path,
            render_workbuddy_memory(uid, merged_block, new_version))
        memory_changed = True

    persona_dirs = _list_persona_dirs()
    merged_personas = {}
    for filename in PERSONA_FILES:
        vault_path = os.path.join(vault, "persona", filename)
        vault_text = _read_text(vault_path)
        sources = [vault_text]
        for directory in persona_dirs:
            sources.append(_read_text(os.path.join(directory, filename)))
        if not any(source.strip() for source in sources):
            continue
        merged = merge_markdown_blocks(sources)
        if merged != vault_text.strip():
            _atomic_write_text(vault_path, merged + ("\n" if merged else ""))
        merged_personas[filename] = merged

    persona_changed = []
    if merged_personas:
        target_dir = workbuddy_persona_dir(uid)
        if not os.path.isdir(target_dir):
            os.makedirs(target_dir, exist_ok=True)
        for filename, merged in merged_personas.items():
            path = os.path.join(target_dir, filename)
            if _read_text(path).strip() != merged:
                _atomic_write_text(path, merged + ("\n" if merged else ""))
                persona_changed.append(filename)

    return {
        "memory_changed": memory_changed,
        "persona_changed": persona_changed,
        "memory_lines": len([line for line in merged_block.splitlines() if line.strip()]),
    }


def _table_exists(con, name):
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _edge_mapping(path=None):
    """只读加载 edge_sync_mapping，返回 {session_id: (conversation_id, msg_channel)}。"""
    path = path or edge_sync_db_path()
    if not os.path.isfile(path):
        return {}
    uri = "file:" + path.replace(os.sep, "/") + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=5)
    except sqlite3.Error:
        return {}
    try:
        if not _table_exists(con, "edge_sync_mapping"):
            return {}
        return {
            str(row[0]): (str(row[1] or ""), str(row[2] or ""))
            for row in con.execute(
                "SELECT session_id, conversation_id, msg_channel "
                "FROM edge_sync_mapping")
        }
    except sqlite3.Error:
        return {}
    finally:
        con.close()


def _channel_uid(channel):
    if isinstance(channel, str) and channel.startswith(EDGE_CHANNEL_PREFIX):
        tail = channel[len(EDGE_CHANNEL_PREFIX):]
        return tail or ""
    return ""


def _soft_delete_duplicate_sessions(con, mapping):
    """对重复落库的活跃会话做软删除，保留最早一条；不物理删除任何数据。"""
    rows = con.execute(
        "SELECT id, title, cwd, created_at, COALESCE(transport, '') "
        "FROM sessions WHERE deleted_at IS NULL"
    ).fetchall()
    by_id = {str(row[0]): row for row in rows}
    groups = {}

    # 1) 同一云端 conversation_id 对应多条本地会话：最精确的重复判定
    for sid, (conv_id, _channel) in (mapping or {}).items():
        if not conv_id or sid not in by_id:
            continue
        if by_id[sid][4] == CLOUD_TRANSPORT:
            continue
        groups.setdefault("conv:" + conv_id, []).append(sid)

    # 2) 无映射的纯本地会话：title + cwd + created_at 完全一致才算重复
    for sid, row in by_id.items():
        if sid in (mapping or {}) or row[4] == CLOUD_TRANSPORT:
            continue
        title, cwd, created_at = row[1], row[2], row[3]
        if not title or not cwd or not created_at:
            continue
        groups.setdefault("local:%s|%s|%s" % (title, cwd, created_at), []).append(sid)

    duplicates = []
    for key, sids in groups.items():
        if len(sids) < 2:
            continue
        sids.sort(key=lambda s: (by_id[s][3] or 0, s))
        duplicates.extend(sids[1:])
    if not duplicates:
        return []
    now_ms = int(time.time() * 1000)
    con.executemany(
        "UPDATE sessions SET deleted_at = ? "
        "WHERE id = ? AND deleted_at IS NULL",
        [(now_ms, sid) for sid in duplicates])
    return duplicates


def sync_workbuddy_edge_mapping(uid, mapping=None, remove_sids=()):
    """把 edge_sync_mapping 的 msg_channel 归属对齐到目标 uid。"""
    result = {"mapped": 0}
    if not uid:
        return result
    if os.environ.get("WORKBUDDY_EDGE_SYNC_PROJECT", "on").strip().lower() in (
            "off", "0", "false"):
        return result
    path = edge_sync_db_path()
    wb_path = workbuddy_db_path()
    if not os.path.isfile(path) or not os.path.isfile(wb_path):
        return result
    mapping = mapping if mapping is not None else _edge_mapping(path)
    if not mapping:
        return result
    target = EDGE_CHANNEL_PREFIX + uid
    wb_con = sqlite3.connect("file:" + wb_path.replace(os.sep, "/") + "?mode=ro",
                             uri=True, timeout=5)
    try:
        if not _table_exists(wb_con, "sessions"):
            return result
        valid = {
            str(row[0]) for row in wb_con.execute(
                "SELECT id FROM sessions WHERE deleted_at IS NULL "
                "AND COALESCE(transport, '') != ?",
                (CLOUD_TRANSPORT,))
        }
    finally:
        wb_con.close()
    sids = [
        sid for sid, (_conv, channel) in mapping.items()
        if sid in valid and _channel_uid(channel)
    ]
    con = sqlite3.connect(path, timeout=30)
    try:
        con.execute("PRAGMA busy_timeout = 30000")
        with con:
            if not _table_exists(con, "edge_sync_mapping"):
                return result
            if remove_sids:
                con.executemany(
                    "DELETE FROM edge_sync_mapping WHERE session_id = ?",
                    [(sid,) for sid in remove_sids])
            if not sids:
                return result
            for sid in sids:
                cur = con.execute(
                    "UPDATE edge_sync_mapping SET msg_channel = ? "
                    "WHERE session_id = ? AND msg_channel != ?",
                    (target, sid, target))
                result["mapped"] += cur.rowcount
        return result
    finally:
        con.close()


def sync_workbuddy_conversations(uid):
    """把本地 WorkBuddy 会话索引归属投影到目标 uid（云会话保持不动）。"""
    uid = str(uid or "")
    path = workbuddy_db_path()
    result = {"sessions": 0, "spaces": 0, "events": 0, "deduped": [], "edge_mapping": 0}
    if not uid or not os.path.isfile(path):
        return result
    mapping = _edge_mapping()
    con = sqlite3.connect(path, timeout=30)
    try:
        con.execute("PRAGMA busy_timeout = 30000")
        with con:
            if _table_exists(con, "sessions"):
                result["deduped"] = _soft_delete_duplicate_sessions(con, mapping)
                cur = con.execute(
                    "UPDATE sessions SET user_id = ? "
                    "WHERE COALESCE(transport, '') != ?",
                    (uid, CLOUD_TRANSPORT))
                result["sessions"] = cur.rowcount
                if _table_exists(con, "session_model_switch_events"):
                    cur = con.execute(
                        "UPDATE session_model_switch_events SET user_id = ? "
                        "WHERE session_id IN (SELECT id FROM sessions "
                        "WHERE COALESCE(transport, '') != ?)",
                        (uid, CLOUD_TRANSPORT))
                    result["events"] = cur.rowcount
            if _table_exists(con, "spaces"):
                cur = con.execute(
                    "UPDATE spaces SET user_id = ? "
                    "WHERE COALESCE(transport, '') != ?",
                    (uid, CLOUD_TRANSPORT))
                result["spaces"] = cur.rowcount
            if _table_exists(con, "automations"):
                cur = con.execute(
                    "UPDATE automations SET owner_user_id = ? "
                    "WHERE owner_user_id IS NOT NULL AND owner_user_id != ''",
                    (uid,))
        edge = sync_workbuddy_edge_mapping(
            uid, mapping, remove_sids=result["deduped"])
        result["edge_mapping"] = edge["mapped"]
        return result
    finally:
        con.close()


def sync_codebuddy_conversations(uid):
    """把 CodeBuddy 本地会话索引归属投影到目标 uid。"""
    uid = str(uid or "")
    path = codebuddy_db_path()
    result = {"conversations": 0, "runtime_sources": 0}
    if not uid or not os.path.isfile(path):
        return result
    con = sqlite3.connect(path, timeout=30)
    try:
        con.execute("PRAGMA busy_timeout = 30000")
        with con:
            if _table_exists(con, "conversations"):
                cur = con.execute(
                    "UPDATE conversations SET user_id = ?", (uid,))
                result["conversations"] = cur.rowcount
            if _table_exists(con, "conversation_runtime_sources"):
                cur = con.execute(
                    "UPDATE conversation_runtime_sources SET user_id = ?", (uid,))
                result["runtime_sources"] = cur.rowcount
        return result
    finally:
        con.close()


def project_account(family, uid):
    if family == "workbuddy":
        memory = sync_workbuddy_shared(uid)
        conversations = sync_workbuddy_conversations(uid)
        return {"memory": memory, "conversations": conversations}
    if family == "codebuddy":
        return {"conversations": sync_codebuddy_conversations(uid)}
    raise ShareError("未知的客户端类型：%s" % family)


def _snapshot_sqlite(src, dest):
    if not os.path.isfile(src):
        return False
    directory = os.path.dirname(dest)
    os.makedirs(directory, exist_ok=True)
    tmp = dest + ".tmp"
    if os.path.exists(tmp):
        try:
            os.unlink(tmp)
        except OSError:
            pass
    src_con = sqlite3.connect(src, timeout=30)
    dst_con = sqlite3.connect(tmp)
    try:
        src_con.backup(dst_con)
    finally:
        dst_con.close()
        src_con.close()
    wb_atomic.replace_with_retry(tmp, dest)
    return True


def _restore_sqlite(snapshot, dest):
    if not os.path.isfile(snapshot):
        return False
    os.makedirs(os.path.dirname(dest) or ".", exist_ok=True)
    tmp = dest + ".restore.tmp"
    shutil.copy2(snapshot, tmp)
    wb_atomic.replace_with_retry(tmp, dest)
    for suffix in ("-wal", "-shm", "-journal"):
        path = dest + suffix
        if os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass
    return True


def _remove_path(path):
    if os.path.isdir(path):
        shutil.rmtree(path)
    elif os.path.exists(path):
        try:
            os.unlink(path)
        except OSError:
            pass


def snapshot_product(family, record_dir):
    """切换前快照该产品族的本地数据库、记忆与人格档案。"""
    os.makedirs(record_dir, exist_ok=True)
    meta = {}
    if family == "workbuddy":
        meta["workbuddy_db"] = _snapshot_sqlite(
            workbuddy_db_path(), os.path.join(record_dir, "workbuddy.db"))
        meta["edge_sync_db"] = _snapshot_sqlite(
            edge_sync_db_path(), os.path.join(record_dir, EDGE_SYNC_DB_NAME))
        memory_dir = workbuddy_memory_dir()
        if os.path.isdir(memory_dir):
            shutil.copytree(memory_dir, os.path.join(record_dir, "memory"))
            meta["memory"] = True
        else:
            meta["memory"] = False
        persona_dirs = [os.path.basename(p) for p in _list_persona_dirs()]
        for name in persona_dirs:
            shutil.copytree(
                os.path.join(workbuddy_home(), name),
                os.path.join(record_dir, "personas", name))
        meta["personas"] = persona_dirs
        vault = workbuddy_vault_dir()
        if os.path.isdir(vault):
            shutil.copytree(vault, os.path.join(record_dir, "vault_workbuddy"))
            meta["vault"] = True
        else:
            meta["vault"] = False
    elif family == "codebuddy":
        meta["codebuddy_db"] = _snapshot_sqlite(
            codebuddy_db_path(), os.path.join(record_dir, "codebuddy.db"))
    else:
        raise ShareError("未知的客户端类型：%s" % family)
    return meta


def restore_product(family, record_dir, meta):
    """按切换前快照还原该产品族的本地数据库、记忆与人格档案。"""
    meta = meta if isinstance(meta, dict) else {}
    if family == "workbuddy":
        if meta.get("workbuddy_db"):
            _restore_sqlite(
                os.path.join(record_dir, "workbuddy.db"), workbuddy_db_path())
        if meta.get("edge_sync_db"):
            _restore_sqlite(
                os.path.join(record_dir, EDGE_SYNC_DB_NAME), edge_sync_db_path())
        memory_dest = workbuddy_memory_dir()
        if meta.get("memory"):
            _remove_path(memory_dest)
            shutil.copytree(os.path.join(record_dir, "memory"), memory_dest)
        elif os.path.isdir(memory_dest):
            _remove_path(memory_dest)
        snapshot_personas = list(meta.get("personas") or [])
        for name in snapshot_personas:
            src = os.path.join(record_dir, "personas", name)
            dest = os.path.join(workbuddy_home(), name)
            if not os.path.isdir(src):
                continue
            _remove_path(dest)
            shutil.copytree(src, dest)
        for path in _list_persona_dirs():
            if os.path.basename(path) not in snapshot_personas:
                _remove_path(path)
        vault_dest = workbuddy_vault_dir()
        if meta.get("vault"):
            _remove_path(vault_dest)
            shutil.copytree(
                os.path.join(record_dir, "vault_workbuddy"), vault_dest)
        elif os.path.isdir(vault_dest):
            _remove_path(vault_dest)
    elif family == "codebuddy":
        if meta.get("codebuddy_db"):
            _restore_sqlite(
                os.path.join(record_dir, "codebuddy.db"), codebuddy_db_path())
    else:
        raise ShareError("未知的客户端类型：%s" % family)


def summary():
    """共享状态摘要，供界面展示。"""
    out = {
        "workbuddy_sessions": 0,
        "codebuddy_conversations": 0,
        "memory_lines": 0,
        "vault": vault_root(),
    }
    try:
        blocks = [parse_workbuddy_memory(_read_text(path))["memory_block"]
                  for path in _list_workbuddy_memory_files()]
        vault_block = _read_text(
            os.path.join(workbuddy_vault_dir(), "memory_block.md"))
        block = merge_lines([vault_block] + blocks)
        out["memory_lines"] = len(
            [line for line in block.splitlines() if line.strip()])
    except Exception:  # noqa: BLE001
        pass
    for key, path, sql in (
        ("workbuddy_sessions", workbuddy_db_path(),
         "SELECT COUNT(*) FROM sessions WHERE COALESCE(transport, '') != 'cloud'"),
        ("codebuddy_conversations", codebuddy_db_path(),
         "SELECT COUNT(*) FROM conversations"),
    ):
        if not os.path.isfile(path):
            continue
        try:
            uri = "file:" + path.replace(os.sep, "/") + "?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=5)
            try:
                row = con.execute(sql).fetchone()
                out[key] = int(row[0] if row else 0)
            finally:
                con.close()
        except Exception:  # noqa: BLE001
            pass
    return out
