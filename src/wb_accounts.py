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

AUTH_SUBDIR = ("WorkBuddySignin", "auths")
UID_RE = re.compile(r"[0-9A-Za-z_-]{1,80}")
FILE_RE = re.compile(r"workbuddy[A-Za-z0-9_.-]*\.json")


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
        os.replace(tmp_name, target)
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
    for key in ("device_token", "proxy", "weight", "skip_tasks"):
        if key in old:
            payload[key] = old[key]
    _atomic_write_json(path, payload)
    return filename, existed


def delete_account(filename, auth_dir=None):
    """删除账号目录内的指定账号文件（只删本机凭据，不影响账号本身）。"""
    base = auth_dir or default_auth_dir()
    path = _safe_path(filename, base)
    if not os.path.isfile(path):
        raise AccountError("账号文件不存在")
    os.remove(path)
    return filename


def update_tokens(filename, fields, auth_dir=None):
    """就地更新 token 字段，保留文件里的其余内容。"""
    base = auth_dir or default_auth_dir()
    path = _safe_path(filename, base)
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
