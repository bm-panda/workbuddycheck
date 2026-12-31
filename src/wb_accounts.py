"""多账号凭据存储。

账号文件与 workbuddy2api / workbuddy-manager 保持同一结构：::

    {
      "account": {"uid": "...", "enterpriseId": "...", "nickname": "..."},
      "auth": {"accessToken": "...", "refreshToken": "...",
               "expiresAt": 1234567890, "domain": "", "realm": "cn"}
    }

默认目录：%LOCALAPPDATA%\\WorkBuddySignin\\auths（可用参数覆盖）。
只做文件的读取、原子写入与 token 回写，不发网络请求。
"""

import json
import os
import re
import tempfile
import time
import uuid
from contextlib import contextmanager

import wb_atomic

AUTH_SUBDIR = ("WorkBuddySignin", "auths")
UID_RE = re.compile(r"[0-9A-Za-z_-]{1,80}")
FILE_RE = re.compile(r"workbuddy[A-Za-z0-9_.-]*\.json")
UPDATE_LOCK_TIMEOUT = 10.0
UPDATE_LOCK_STALE = 60.0
# 账号文件里可手动开关的布尔标记：
#   skip_tasks   跳过该账号的定时任务
#   multi_device 多设备账号：脚本只同步本机令牌、不主动续期，避免与其他设备互顶 RT
ACCOUNT_FLAGS = ("skip_tasks", "multi_device")


@contextmanager
def _update_lock(path):
    """跨进程互斥：保护账号池文件的读-改-写，避免并发写覆盖或回写旧 token。"""
    lock_path = path + ".update.lock"
    token = "%s:%s" % (os.getpid(), uuid.uuid4().hex)
    deadline = time.time() + UPDATE_LOCK_TIMEOUT
    acquired = False
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, token.encode("ascii"))
            finally:
                os.close(fd)
            acquired = True
            break
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_path) > UPDATE_LOCK_STALE:
                    try:
                        os.unlink(lock_path)
                    except OSError:
                        pass
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                break
            time.sleep(0.05)
        except OSError:
            break
    try:
        yield
    finally:
        if acquired:
            try:
                with open(lock_path, "r", encoding="ascii") as fh:
                    current = fh.read().strip()
                if current == token:
                    os.unlink(lock_path)
            except OSError:
                pass


class AccountError(ValueError):
    """账号文件不合法或无法写入。"""


def default_auth_dir():
    """账号目录：%LOCALAPPDATA%\\WorkBuddySignin\\auths。"""
    local = os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local")
    return os.path.join(local, *AUTH_SUBDIR)


def ensure_dir(auth_dir):
    os.makedirs(auth_dir, exist_ok=True)
    return auth_dir


def _safe_path(filename, auth_dir):
    name = str(filename or "")
    if "/" in name or "\\" in name or ".." in name or "\x00" in name:
        raise AccountError("非法的账号文件名")
    if not FILE_RE.fullmatch(name):
        raise AccountError("非法的账号文件名")
    return os.path.join(auth_dir, name)


def account_path(filename, auth_dir=None):
    """账号文件的完整路径，供刷新单飞与磁盘采纳使用。"""
    return _safe_path(filename, auth_dir or default_auth_dir())


def _atomic_write_json(target, payload):
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix="." + os.path.basename(target) + ".", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=1))
            fh.flush()
            os.fsync(fh.fileno())
        wb_atomic.replace_with_retry(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def list_accounts(auth_dir=None):
    """扫描账号目录，返回文件信息列表（含解析失败项，交由调用方跳过）。"""
    base = auth_dir or default_auth_dir()
    if not os.path.isdir(base):
        return []
    out = []
    for name in sorted(os.listdir(base)):
        if not name.startswith("workbuddy") or not name.endswith(".json"):
            continue
        path = os.path.join(base, name)
        if not os.path.isfile(path):
            continue
        item = {
            "file": name,
            "path": path,
            "uid": "",
            "nickname": "",
            "enterprise_id": "",
            "domain": "",
            "realm": "",
            "expires_at": 0,
            "skip_tasks": False,
            "multi_device": False,
            "error": "",
        }
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception as e:  # noqa: BLE001
            item["error"] = "文件无法解析（%s: %s）" % (type(e).__name__, e)
            out.append(item)
            continue
        if not isinstance(raw, dict):
            item["error"] = "账号文件结构异常"
            out.append(item)
            continue
        account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
        auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
        item["uid"] = str(account.get("uid") or "")
        item["nickname"] = str(account.get("nickname") or "")
        item["enterprise_id"] = str(account.get("enterpriseId") or "")
        item["domain"] = str(auth.get("domain") or "")
        item["realm"] = str(auth.get("realm") or "")
        try:
            item["expires_at"] = int(auth.get("expiresAt") or 0)
        except (TypeError, ValueError):
            item["expires_at"] = 0
        item["skip_tasks"] = raw.get("skip_tasks") is True
        item["multi_device"] = raw.get("multi_device") is True
        if not item["uid"] or not str(auth.get("accessToken") or "").strip():
            item["error"] = "缺少 uid 或 accessToken"
        out.append(item)
    return out


def find_by_uid(uid, auth_dir=None):
    base = auth_dir or default_auth_dir()
    uid = str(uid or "").strip()
    if not uid or not os.path.isdir(base):
        return None
    for name in sorted(os.listdir(base)):
        if name.startswith("workbuddy") and name.endswith(".json"):
            path = os.path.join(base, name)
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
            except Exception:  # noqa: BLE001
                continue
            account = raw.get("account") if isinstance(raw, dict) else None
            if isinstance(account, dict) and str(account.get("uid") or "") == uid:
                return name
    return None


def read_account(filename, auth_dir=None):
    base = auth_dir or default_auth_dir()
    path = _safe_path(filename, base)
    with open(path, "r", encoding="utf-8") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict):
        raise AccountError("账号文件结构异常")
    return raw


def save_account(account, auth_dir=None):
    """写入登录得到的账号，返回 (文件名, 是否覆盖)。

    同 uid 优先覆盖已有文件，并保留 device_token / proxy / weight /
    skip_tasks 等本脚本不处理的字段。
    """
    base = ensure_dir(auth_dir or default_auth_dir())
    uid = str(account.get("uid") or "").strip()
    if not UID_RE.fullmatch(uid):
        raise AccountError("账号 uid 形态异常，已拒绝写入")
    access_token = str(account.get("access_token") or "")
    if not access_token:
        raise AccountError("登录结果缺少 access_token")

    filename = find_by_uid(uid, base) or "workbuddy-%s.json" % uid
    path = _safe_path(filename, base)
    with _update_lock(os.path.join(base, ".save")):
        existed = os.path.exists(path)

        old = {}
        if existed:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
                if isinstance(raw, dict):
                    old = raw
            except Exception:  # noqa: BLE001
                old = {}

        payload = {
            "account": {
                "uid": uid,
                "enterpriseId": str(account.get("enterprise_id") or ""),
                "nickname": str(account.get("nickname") or ""),
            },
            "auth": {
                "accessToken": access_token,
                "refreshToken": str(account.get("refresh_token") or ""),
                "expiresAt": int(account.get("expires_at") or 0),
                "domain": str(account.get("domain") or ""),
                "realm": str(account.get("realm") or "cn"),
            },
        }
        for key in ("device_token", "proxy", "weight") + ACCOUNT_FLAGS:
            if key in old:
                payload[key] = old[key]
        _atomic_write_json(path, payload)
    return filename, existed


def write_account_raw(raw, auth_dir=None):
    """按原始账号结构写入（导入备份用），保留账号标记字段。

    校验 uid 与 accessToken 形态后，同 uid 覆盖已有文件或新建 workbuddy-<uid>.json。
    返回 (文件名, 是否已存在)。
    """
    base = ensure_dir(auth_dir or default_auth_dir())
    if not isinstance(raw, dict):
        raise AccountError("账号数据格式异常")
    account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    uid = str(account.get("uid") or "").strip()
    if not UID_RE.fullmatch(uid):
        raise AccountError("账号 uid 形态异常，已拒绝写入")
    access_token = str(auth.get("accessToken") or "").strip()
    if not access_token:
        raise AccountError("账号数据缺少 accessToken")
    try:
        expires_at = int(auth.get("expiresAt") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    filename = find_by_uid(uid, base) or "workbuddy-%s.json" % uid
    path = _safe_path(filename, base)
    payload = {
        "account": {
            "uid": uid,
            "enterpriseId": str(account.get("enterpriseId") or ""),
            "nickname": str(account.get("nickname") or ""),
        },
        "auth": {
            "accessToken": access_token,
            "refreshToken": str(auth.get("refreshToken") or ""),
            "expiresAt": expires_at,
            "domain": str(auth.get("domain") or ""),
            "realm": str(auth.get("realm") or "cn"),
        },
    }
    for key in ("device_token", "proxy", "weight") + ACCOUNT_FLAGS:
        if key in raw:
            payload[key] = raw[key]
    with _update_lock(os.path.join(base, ".save")):
        existed = os.path.exists(path)
        _atomic_write_json(path, payload)
    return filename, existed


def set_flag(filename, key, value, auth_dir=None):
    """设置账号级布尔标记（skip_tasks / multi_device），保留其余内容。"""
    if key not in ACCOUNT_FLAGS:
        raise AccountError("不支持的账号设置项")
    base = auth_dir or default_auth_dir()
    path = _safe_path(filename, base)
    with _update_lock(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            raise
        except Exception as e:  # noqa: BLE001
            raise AccountError("账号文件无法解析，已放弃写入（%s: %s）" % (
                type(e).__name__, e))
        if not isinstance(raw, dict):
            raise AccountError("账号文件格式异常，已放弃写入")
        if value:
            raw[key] = True
        else:
            raw.pop(key, None)
        _atomic_write_json(path, raw)
        return raw


def delete_account(filename, auth_dir=None):
    """删除账号目录内的指定账号文件（只删本机凭据，不影响账号本身）。"""
    base = auth_dir or default_auth_dir()
    path = _safe_path(filename, base)
    if not os.path.isfile(path):
        raise AccountError("账号文件不存在")
    os.remove(path)
    return filename


def update_tokens(filename, fields, auth_dir=None):
    """就地更新 token 字段，保留文件里的其余内容（带跨进程写锁）。"""
    base = auth_dir or default_auth_dir()
    path = _safe_path(filename, base)
    with _update_lock(path):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            raise
        except Exception as e:  # noqa: BLE001
            raise AccountError("账号文件无法解析，已放弃写入（%s: %s）" % (
                type(e).__name__, e))
        if not isinstance(raw, dict):
            raise AccountError("账号文件格式异常，已放弃写入")

        auth = raw.get("auth")
        if not isinstance(auth, dict):
            auth = {}
            raw["auth"] = auth
        if "access_token" in fields:
            auth["accessToken"] = fields["access_token"]
        if "refresh_token" in fields:
            auth["refreshToken"] = fields["refresh_token"]
        if "expires_at" in fields:
            auth["expiresAt"] = fields["expires_at"]
        if "domain" in fields:
            auth["domain"] = fields["domain"]
        _atomic_write_json(path, raw)
        return raw


def is_global_domain(domain):
    d = str(domain or "").strip().lower()
    return d == "workbuddy.ai" or d.endswith(".workbuddy.ai")


RUN_LOCK_STALE = 30 * 60.0


def run_lock_path(path):
    return "%s.run.lock" % path


def acquire_run_lock(path, stale=RUN_LOCK_STALE):
    """账号级执行互斥锁：同一账号同一时间只允许一个签到/查询流程运行。

    返回锁令牌字符串；"" 表示已被其他实例占用；None 表示无法创建锁（调用方继续）。
    """
    if not path:
        return None
    lock_path = run_lock_path(path)
    token = "%s:%s" % (os.getpid(), uuid.uuid4().hex)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    except OSError:
        pass
    for attempt in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, token.encode("ascii"))
            finally:
                os.close(fd)
            return token
        except FileExistsError:
            try:
                if attempt == 0 and time.time() - os.path.getmtime(lock_path) > stale:
                    try:
                        os.unlink(lock_path)
                    except OSError:
                        pass
                    continue
            except OSError:
                pass
            return ""
        except OSError:
            return None
    return ""


def release_run_lock(path, token):
    if not path or not token:
        return
    lock_path = run_lock_path(path)
    try:
        with open(lock_path, "r", encoding="ascii") as fh:
            current = fh.read().strip()
        if current == token:
            os.unlink(lock_path)
    except OSError:
        pass
