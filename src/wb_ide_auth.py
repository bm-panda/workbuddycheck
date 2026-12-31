"""WorkBuddy Code（原 CodeBuddy 桌面端）原生登录会话读写。

新版 IDE（1.122+）登录态由 Electron 主进程维护（native auth），并不只存在
auth 目录的 .info 文件里。真正权威的一份加密存放在：

    %APPDATA%\\CodeBuddy CN\\User\\globalStorage\\state.vscdb
        ItemTable.key   = secret://{"extensionId":"tencent-cloud.coding-copilot",
                                   "key":"planning-genie.new.accessTokencn"}
        ItemTable.value = {"type":"Buffer","data":[...]}

密文格式（Electron safeStorage / Chromium OSCrypt，Windows）：
    b"v10" + 12 字节 nonce + AES-256-GCM(明文，session JSON)
AES-256 密钥来自 %APPDATA%\\CodeBuddy CN\\Local State 的
os_crypt.encrypted_key（base64 -> 去掉 "DPAPI" 前缀 -> DPAPI 解密）。
更早的 Electron 直接用 DPAPI 加密（同样是 "v10" 前缀），解密时一并兼容。

扩展的 SharedAuthFileWriter 会根据主进程会话回写
Tencent-Cloud.genie-ide-cn@codebuddycn.info，因此切号必须同时改写这份原生会话，
否则客户端重启后会把 .info 覆盖回旧账号。

只做本机文件与 SQLite 读写，不发网络请求。
"""

import base64
import ctypes
import json
import os
import sqlite3
import time
import uuid

try:
    import ctypes.wintypes as wt
except ImportError:  # pragma: no cover - 非 Windows 平台
    wt = None

import wb_backup

SESSION_KEY = (
    'secret://{"extensionId":"tencent-cloud.coding-copilot",'
    '"key":"planning-genie.new.accessTokencn"}'
)
USERDATA_CANDIDATES = ("CodeBuddy CN", "WorkBuddy Code CN", "WorkBuddy Code")
REPLACE_RETRY_DELAYS = (0.15, 0.3, 0.5)
V10_PREFIX = b"v10"
GCM_NONCE_SIZE = 12


class IdeAuthError(RuntimeError):
    """WorkBuddy Code 原生会话读写失败，message 可直接展示给用户。"""


def _userdata_dir():
    """WorkBuddy Code 的 Electron userData 目录（%APPDATA%\\CodeBuddy CN）。"""
    override = os.environ.get("WB_CODE_DESKTOP_DATA", "").strip()
    if override:
        return os.path.abspath(os.path.expanduser(override))
    roaming = os.environ.get("APPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Roaming")
    candidates = [os.path.join(roaming, name) for name in USERDATA_CANDIDATES]
    for path in candidates:
        db = os.path.join(path, "User", "globalStorage", "state.vscdb")
        if os.path.isfile(db):
            return path
    return candidates[0]


def state_db_path():
    return os.path.join(_userdata_dir(), "User", "globalStorage", "state.vscdb")


def state_db_backup_path():
    return state_db_path() + ".backup"


def local_state_path():
    return os.path.join(_userdata_dir(), "Local State")


def is_available():
    return os.path.isfile(state_db_path())


# ---------------------------------------------------------------- Windows DPAPI

if wt is not None:
    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]
else:  # pragma: no cover
    _DataBlob = None


def _dpapi_unprotect(blob):
    if os.name != "nt":
        raise IdeAuthError("当前系统不是 Windows，无法解密 WorkBuddy Code 原生会话")
    if not blob:
        raise IdeAuthError("原生会话密文为空")
    buf = ctypes.create_string_buffer(blob, len(blob))
    inb = _DataBlob(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    outb = _DataBlob()
    ok = ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(inb), None, None, None, None, 0, ctypes.byref(outb))
    if not ok:
        raise IdeAuthError("DPAPI 解密失败（错误码 %d）" % ctypes.GetLastError())
    try:
        return ctypes.string_at(outb.pbData, outb.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(outb.pbData)


def _dpapi_protect(data):
    if os.name != "nt":
        raise IdeAuthError("当前系统不是 Windows，无法加密 WorkBuddy Code 原生会话")
    buf = ctypes.create_string_buffer(data, len(data))
    inb = _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    outb = _DataBlob()
    ok = ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(inb), None, None, None, None, 0x1, ctypes.byref(outb))
    if not ok:
        raise IdeAuthError("DPAPI 加密失败（错误码 %d）" % ctypes.GetLastError())
    try:
        return ctypes.string_at(outb.pbData, outb.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(outb.pbData)


# ---------------------------------------------------------------- AES-GCM

def _aes_backend():
    try:
        return wb_backup._load_aes_backend()
    except Exception as e:  # noqa: BLE001
        raise IdeAuthError("无法加载 AES 加密库（%s）" % e) from e


def _aes_gcm_encrypt(key, nonce, data):
    backend, aes = _aes_backend()
    if backend == "pycryptodome":
        cipher = aes.new(key, aes.MODE_GCM, nonce=nonce)
        ciphertext, tag = cipher.encrypt_and_digest(data)
        return ciphertext + tag
    return aes(key).encrypt(nonce, data, None)


def _aes_gcm_decrypt(key, nonce, data):
    backend, aes = _aes_backend()
    if backend == "pycryptodome":
        if len(data) < 16:
            raise ValueError("ciphertext too short")
        cipher = aes.new(key, aes.MODE_GCM, nonce=nonce)
        return cipher.decrypt_and_verify(data[:-16], data[-16:])
    return aes(key).decrypt(nonce, data, None)


def _storage_key():
    """从 Local State 的 os_crypt.encrypted_key 解出 32 字节 AES 密钥。"""
    path = local_state_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError as e:
        raise IdeAuthError("未找到 WorkBuddy Code 的 Local State（%s）" % path) from e
    except Exception as e:  # noqa: BLE001
        raise IdeAuthError("读取 Local State 失败（%s: %s）" % (type(e).__name__, e)) from e
    raw = ((doc.get("os_crypt") or {}).get("encrypted_key")
           if isinstance(doc, dict) else None)
    if not isinstance(raw, str) or not raw:
        raise IdeAuthError("Local State 缺少 os_crypt.encrypted_key")
    try:
        blob = base64.b64decode(raw)
    except Exception as e:  # noqa: BLE001
        raise IdeAuthError("os_crypt.encrypted_key 不是合法 base64") from e
    if blob.startswith(b"DPAPI"):
        blob = blob[5:]
    key = _dpapi_unprotect(blob)
    if len(key) not in (16, 24, 32):
        raise IdeAuthError("os_crypt 密钥长度异常（%d）" % len(key))
    return key


def _decrypt_buffer(raw):
    if raw.startswith(b"{"):
        # password-store=basic 等明文模式
        return raw
    if not raw.startswith(V10_PREFIX):
        raise IdeAuthError("原生会话密文格式无法识别（客户端版本可能已变化）")
    body = raw[len(V10_PREFIX):]
    errors = []
    try:
        key = _storage_key()
    except IdeAuthError as e:
        key = None
        errors.append(str(e))
    if key is not None:
        if len(body) <= GCM_NONCE_SIZE:
            errors.append("密文长度异常")
        else:
            try:
                return _aes_gcm_decrypt(key, body[:GCM_NONCE_SIZE], body[GCM_NONCE_SIZE:])
            except Exception as e:  # noqa: BLE001
                errors.append("AES-GCM 解密失败（%s）" % type(e).__name__)
    try:
        return _dpapi_unprotect(body)
    except Exception as e:  # noqa: BLE001
        errors.append("DPAPI 解密失败（%s）" % e)
    raise IdeAuthError(
        "无法解密 WorkBuddy Code 原生登录会话（%s）；客户端版本可能已更新，"
        "已放弃操作" % "；".join(errors[:2]))


def _encrypt_plain(plain):
    """返回 v10 密文字节；优先使用 Local State 的 AES 密钥，老版本退回 DPAPI。"""
    try:
        key = _storage_key()
    except IdeAuthError:
        key = None
    if key is not None:
        nonce = os.urandom(GCM_NONCE_SIZE)
        return (V10_PREFIX + nonce
                + _aes_gcm_encrypt(key, nonce, plain))
    return V10_PREFIX + _dpapi_protect(plain)


def check_encryption():
    """写前自检：确认当前环境能按原格式加密/解密原生会话。返回 (ok, message)。"""
    if not is_available():
        return True, ""
    try:
        key = _storage_key()
    except IdeAuthError as e:
        return False, str(e)
    try:
        probe = b"preflight-session-probe"
        nonce = os.urandom(GCM_NONCE_SIZE)
        blob = _aes_gcm_encrypt(key, nonce, probe)
        if _aes_gcm_decrypt(key, nonce, blob) != probe:
            return False, "AES-GCM 自检结果不一致"
    except Exception as e:  # noqa: BLE001
        return False, "AES 加密自检失败（%s: %s）" % (type(e).__name__, e)
    return True, ""


# ---------------------------------------------------------------- SQLite 存取

def _connect(path):
    try:
        con = sqlite3.connect(path, timeout=15)
        con.execute("PRAGMA busy_timeout = 15000")
        return con
    except sqlite3.Error as e:
        raise IdeAuthError("无法打开 %s（%s）" % (os.path.basename(path), e)) from e


def _table_exists(con):
    row = con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ItemTable'"
    ).fetchone()
    return row is not None


def read_raw_value(db_path=None, key=SESSION_KEY):
    """读取 ItemTable 里该 key 的原始文本；文件/表/键不存在返回 None。"""
    path = db_path or state_db_path()
    if not os.path.isfile(path):
        return None
    con = _connect(path)
    try:
        if not _table_exists(con):
            return None
        row = con.execute(
            "SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
        if not row or row[0] is None:
            return None
        value = row[0]
        if isinstance(value, bytes):
            return value.decode("utf-8")
        return str(value)
    except sqlite3.Error as e:
        raise IdeAuthError("读取 %s 失败（%s）" % (os.path.basename(path), e)) from e
    finally:
        con.close()


def _write_raw_value(path, key, value):
    if not os.path.isfile(path):
        return False
    last_error = None
    for attempt in range(len(REPLACE_RETRY_DELAYS) + 1):
        con = None
        try:
            con = _connect(path)
            with con:
                if value is None:
                    con.execute("DELETE FROM ItemTable WHERE key = ?", (key,))
                else:
                    cur = con.execute(
                        "UPDATE ItemTable SET value = ? WHERE key = ?", (value, key))
                    if cur.rowcount == 0:
                        con.execute(
                            "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
                            (key, value))
            return True
        except sqlite3.Error as e:
            last_error = e
            if attempt < len(REPLACE_RETRY_DELAYS):
                time.sleep(REPLACE_RETRY_DELAYS[attempt])
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
    raise IdeAuthError("写入 %s 失败（%s）" % (os.path.basename(path), last_error))


def _decode_value(raw):
    try:
        doc = json.loads(raw)
        data = doc.get("data") if isinstance(doc, dict) else None
        if not isinstance(data, list):
            raise ValueError("缺少 data 数组")
        return bytes(int(b) & 0xFF for b in data)
    except IdeAuthError:
        raise
    except Exception as e:  # noqa: BLE001
        raise IdeAuthError("原生会话存储格式异常（%s）" % type(e).__name__) from e


def _encode_session(session):
    plain = json.dumps(
        session, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    encrypted = _encrypt_plain(plain)
    return json.dumps({"type": "Buffer", "data": list(encrypted)},
                      separators=(",", ":"))


def read_native_session_with_raw(db_path=None):
    """返回 (session dict, 原始 value 文本)；不存在时返回 (None, None)。"""
    path = db_path or state_db_path()
    raw = read_raw_value(path)
    if raw is None:
        return None, None
    plain = _decrypt_buffer(_decode_value(raw))
    try:
        session = json.loads(plain.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise IdeAuthError("原生会话内容无法解析（%s）" % type(e).__name__) from e
    if not isinstance(session, dict) or not isinstance(session.get("account"), dict):
        raise IdeAuthError("原生会话缺少账号信息")
    return session, raw


def read_native_session(db_path=None):
    session, _raw = read_native_session_with_raw(db_path)
    return session


def native_session_uid():
    """原生会话里的 uid；不存在返回 ""；解密失败抛 IdeAuthError。"""
    session = read_native_session()
    if not session:
        return ""
    return str((session.get("account") or {}).get("uid") or "")


def write_native_session(session):
    """把目标账号会话加密写入 state.vscdb 及其 .backup（若存在）。"""
    if not isinstance(session, dict) or not isinstance(session.get("account"), dict):
        raise IdeAuthError("待写入的原生会话缺少账号信息")
    path = state_db_path()
    if not os.path.isfile(path):
        raise IdeAuthError(
            "未找到 WorkBuddy Code 的登录存储（%s），无法写入原生会话；"
            "请先启动一次 WorkBuddy Code 并登录" % path)
    value = _encode_session(session)
    written = []
    for candidate in (path, state_db_backup_path()):
        if _write_raw_value(candidate, SESSION_KEY, value):
            written.append(candidate)
    if not written:
        raise IdeAuthError("未能写入 WorkBuddy Code 原生会话")
    return written[0]


def snapshot_native(record_dir):
    """切换前快照原生登录值到 record_dir/native_auth.json，返回元信息。"""
    if not is_available():
        return {"saved": False}
    data = {}
    for name, path in (("main", state_db_path()),
                       ("backup", state_db_backup_path())):
        value = None
        if os.path.isfile(path):
            try:
                value = read_raw_value(path)
            except IdeAuthError:
                value = None
        data[name] = {"path": path, "value": value}
    os.makedirs(record_dir, exist_ok=True)
    target = os.path.join(record_dir, "native_auth.json")
    tmp = "%s.%s.tmp" % (target, uuid.uuid4().hex)
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
    os.replace(tmp, target)
    return {
        "saved": True,
        "main": data["main"]["value"] is not None,
        "backup": data["backup"]["value"] is not None,
    }


def restore_native(record_dir):
    """按切换前快照还原 state.vscdb / .backup 的原生登录值。"""
    source = os.path.join(record_dir, "native_auth.json")
    if not os.path.isfile(source):
        return False
    try:
        with open(source, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as e:  # noqa: BLE001
        raise IdeAuthError("读取原生登录备份失败（%s）" % type(e).__name__) from e
    restored = False
    for name in ("main", "backup"):
        item = data.get(name) if isinstance(data, dict) else None
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "")
        if not path or not os.path.isfile(path):
            continue
        _write_raw_value(path, SESSION_KEY, item.get("value"))
        restored = True
    return restored
