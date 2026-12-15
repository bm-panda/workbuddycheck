"""本机客户端登录态切换。

WorkBuddy 桌面端与 CodeBuddy CLI 都把登录会话存在同一个目录：

    %LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\
        workbuddy-desktop.info            WorkBuddy 桌面端
        Tencent-Cloud.coding-copilot.info CodeBuddy CLI

本模块负责在项目账号与这些本机会话之间切换：读取当前身份、备份、
按目标客户端的格式写入会话、回滚，以及把本机会话导入账号目录。

只做本机文件的读写，不发任何网络请求（账号资料由 wb_tencent 提供）。
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

import signin
import wb_accounts
import wb_tencent

AUTH_SUBDIR = ("CodeBuddyExtension", "Data", "Public", "auth")
BACKUP_SUBDIR = ("WorkBuddySignin", "local-backup")
BACKUP_KEEP = 20
REFRESH_SKEW = 600
DEFAULT_REFRESH_DAYS = 30

TARGETS = (
    {
        "id": "workbuddy-desktop",
        "name": "WorkBuddy 桌面端",
        "file": "workbuddy-desktop.info",
        "product": "workbuddy",
        "domain": "www.workbuddy.cn",
        "processes": ("WorkBuddy-app.exe", "WorkBuddy.exe"),
        "restartable": True,
    },
    {
        "id": "codebuddy-cli",
        "name": "CodeBuddy CLI",
        "file": "Tencent-Cloud.coding-copilot.info",
        "product": "codebuddy",
        "domain": "www.codebuddy.cn",
        "processes": (),
        "restartable": False,
    },
)


class LocalError(RuntimeError):
    """本机会话操作失败，message 可直接展示给用户。"""


def _local_appdata():
    return os.environ.get("LOCALAPPDATA") or os.path.join(
        os.path.expanduser("~"), "AppData", "Local")


def _legacy_auth_root():
    if sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        base = _local_appdata()
    return os.path.join(base, *AUTH_SUBDIR)


def _candidate_paths(target):
    """候选会话文件路径，按"当前版本实际在用"到"旧版遗留"排序。

    WorkBuddy 5.13 起把 sharedDataPath 迁到了 ~/.workbuddy/auth，
    CodeBuddyExtension 下那份只会留着旧内容（旁边有 .migrated 标记）。
    """
    home = os.path.expanduser("~")
    paths = []
    if target["id"] == "workbuddy-desktop":
        if sys.platform == "darwin":
            paths.append(os.path.join(home, "Library", "Application Support",
                                      "WorkBuddy", "auth", target["file"]))
        else:
            paths.append(os.path.join(home, ".workbuddy", "auth", target["file"]))
        paths.append(os.path.join(_legacy_auth_root(), target["file"]))
    else:
        paths.append(os.path.join(_legacy_auth_root(), target["file"]))
        paths.append(os.path.join(home, ".codebuddy", "auth", target["file"]))
        paths.append(os.path.join(home, ".codebuddy", target["file"]))
    return paths


def target_path(target):
    candidates = _candidate_paths(target)
    if (target["id"] == "workbuddy-desktop"
            and os.path.exists(candidates[0] + ".migrated")):
        return candidates[0]
    existing = [path for path in candidates if os.path.isfile(path)]
    if existing:
        return max(existing,
                   key=lambda path: os.path.getmtime(path) if os.path.exists(path) else 0)
    for path in candidates:
        if os.path.isdir(os.path.dirname(path)):
            return path
    return candidates[0]


def backup_root():
    return os.path.join(_local_appdata(), *BACKUP_SUBDIR)


def get_target(target_id):
    for target in TARGETS:
        if target["id"] == target_id:
            return target
    raise LocalError("未知的本机客户端")


def _read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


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
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path, payload):
    _atomic_write_bytes(
        path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


def _logout_marker(path):
    return path + ".logout-origin.json"


def _retire_logout_marker(path):
    """清掉登出标记，否则客户端 restore 时会忽略会话文件。

    客户端真正的判据是 path + ".logged-out"（内容是 logout token），
    path + ".logout-origin.json" 只是来源诊断，两处都要清。
    """
    for suffix in (".logged-out", ".logout-origin.json"):
        marker = path + suffix
        if not os.path.exists(marker):
            continue
        retired = "%s.retired.%d.%s" % (marker, os.getpid(), uuid.uuid4().hex)
        try:
            os.replace(marker, retired)
        except OSError:
            continue
        try:
            os.unlink(retired)
        except OSError:
            pass


def _run_hidden(args, timeout=10):
    kwargs = {
        "capture_output": True,
        "timeout": timeout,
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0),
    }
    if os.name == "nt":
        kwargs.update(text=True, encoding="mbcs", errors="replace")
    else:
        kwargs.update(text=True, errors="replace")
    return subprocess.run(args, **kwargs)


def _is_running(target):
    names = target.get("processes") or ()
    if not names or os.name != "nt":
        return False
    for name in names:
        try:
            proc = _run_hidden(
                ["tasklist", "/FI", "IMAGENAME eq " + name, "/NH"], timeout=8)
        except Exception:
            continue
        if name.lower() in (proc.stdout or "").lower():
            return True
    return False


def _wait_stopped(target, timeout=8.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _is_running(target):
            return True
        time.sleep(0.4)
    return False


def _taskkill(target, force=False):
    names = target.get("processes") or ()
    if not names or os.name != "nt":
        return False
    done = False
    for name in names:
        args = ["taskkill", "/IM", name, "/T"]
        if force:
            args.append("/F")
        try:
            _run_hidden(args, timeout=10)
            done = True
        except Exception:
            continue
    return done


def stop_target(target):
    """结束目标客户端，返回 (是否已停止, 说明)。"""
    if not target.get("restartable") or not _is_running(target):
        return True, ""
    if not _taskkill(target):
        return False, "未能在本机结束 %s" % target["name"]
    if not _wait_stopped(target):
        _taskkill(target, force=True)
        if not _wait_stopped(target, timeout=5.0):
            return False, "%s 未能退出" % target["name"]
    return True, ""


def start_target(target):
    """启动目标客户端，返回 (是否启动, 说明)。"""
    try:
        exe = signin.find_workbuddy_launcher()
    except signin.AuthError:
        try:
            exe = signin.find_workbuddy_runtime()
        except signin.AuthError:
            return False, "未找到 WorkBuddy 可执行文件，请手动启动"
    flags = 0
    if os.name == "nt":
        flags = (getattr(subprocess, "DETACHED_PROCESS", 0)
                 | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    try:
        subprocess.Popen(
            [exe], cwd=os.path.dirname(exe), close_fds=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, creationflags=flags)
    except Exception as e:  # noqa: BLE001
        return False, "启动客户端失败（%s），请手动启动" % type(e).__name__
    return True, ""


def restart_target(target):
    """重启目标客户端，返回 (是否重启, 说明)。"""
    if not _is_running(target):
        return False, ""
    ok, message = stop_target(target)
    if not ok:
        return False, message + "，请手动重启客户端"
    ok, message = start_target(target)
    if not ok:
        return False, "已切换，但" + message
    return True, "已自动重启 %s" % target["name"]


def _account_nickname(raw):
    account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
    nickname = account.get("nickname")
    return nickname if isinstance(nickname, str) else ""


def _saved_by_uid(uid, accounts_dir):
    if not uid:
        return None
    for item in wb_accounts.list_accounts(accounts_dir):
        if item.get("uid") == uid and not item.get("error"):
            return item
    return None


def snapshot(accounts_dir=None):
    """返回两个本机客户端的当前登录状态，供窗口展示。"""
    out = []
    for target in TARGETS:
        path = target_path(target)
        item = {
            "id": target["id"],
            "name": target["name"],
            "path": path,
            "exists": os.path.isfile(path),
            "uid": "",
            "nickname": "",
            "matched_file": "",
            "matched_name": "",
            "error": "",
            "running": _is_running(target),
            "restartable": bool(target.get("restartable")),
            "backups": len(list_backups(target["id"])),
            "last_backup": "",
        }
        if item["exists"]:
            try:
                raw = _read_json(path)
                account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
                item["uid"] = str(account.get("uid") or "")
                item["nickname"] = _account_nickname(raw)
                matched = _saved_by_uid(item["uid"], accounts_dir)
                if matched:
                    item["matched_file"] = str(matched.get("file") or "")
                    item["matched_name"] = str(matched.get("nickname") or "")
            except Exception as e:  # noqa: BLE001
                item["error"] = "会话文件无法解析（%s: %s）" % (type(e).__name__, e)
        backups = list_backups(target["id"])
        if backups:
            item["last_backup"] = backups[0]["time"]
        out.append(item)
    return out


def list_backups(target_id):
    base = backup_root()
    if not os.path.isdir(base):
        return []
    prefix = target_id + "-"
    out = []
    for name in os.listdir(base):
        if not name.startswith(prefix) or not name.endswith(".json"):
            continue
        path = os.path.join(base, name)
        try:
            stat = os.stat(path)
        except OSError:
            continue
        stamp = name[len(prefix):-5]
        out.append({"file": name, "path": path, "time": stamp,
                    "size": stat.st_size, "mtime": stat.st_mtime})
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return out


def _backup(target):
    path = target_path(target)
    if not os.path.isfile(path):
        return None
    base = os.path.join(backup_root())
    os.makedirs(base, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = "%s-%s-%s.json" % (target["id"], stamp, uuid.uuid4().hex[:6])
    dest = os.path.join(base, name)
    shutil.copy2(path, dest)
    for old in list_backups(target["id"])[BACKUP_KEEP:]:
        try:
            os.unlink(old["path"])
        except OSError:
            pass
    return dest


def _decrypt_field(value):
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        return value
    try:
        return signin.decrypt_field(value)
    except signin.AuthError as e:
        raise LocalError("本机登录凭据解密失败：%s" % e) from e


def _session_tokens(raw):
    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
    access_token = _decrypt_field(auth.get("accessToken"))
    refresh_token = _decrypt_field(auth.get("refreshToken"))
    if not access_token or not isinstance(access_token, str):
        raise LocalError("本机会话缺少 accessToken")
    uid = str(account.get("uid") or "")
    if not uid:
        raise LocalError("本机会话缺少账号 uid")
    try:
        expires_at = int(auth.get("expiresAt") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at > 10 ** 12:
        expires_at //= 1000
    domain = str(auth.get("domain") or "")
    return {
        "uid": uid,
        "enterprise_id": str(account.get("enterpriseId") or ""),
        "nickname": _account_nickname(raw),
        "access_token": access_token,
        "refresh_token": refresh_token if isinstance(refresh_token, str) else "",
        "expires_at": expires_at,
        "domain": domain,
        "realm": "global" if wb_accounts.is_global_domain(domain) else "cn",
    }


def _ensure_saved_fresh(raw, filename, accounts_dir):
    """token 临近过期时先续期，并回写账号文件。"""
    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    try:
        expires_at = int(auth.get("expiresAt") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at <= 0 or expires_at - time.time() > REFRESH_SKEW:
        return raw
    if not str(auth.get("refreshToken") or "").strip():
        raise LocalError("账号令牌已过期且没有 refreshToken，请重新登录")
    account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
    ok, message, fields = wb_tencent.refresh_token(
        auth,
        uid=str(account.get("uid") or ""),
        enterprise_id=str(account.get("enterpriseId") or ""),
        device_token=str(raw.get("device_token") or ""),
    )
    if not ok:
        raise LocalError("账号令牌续期失败：%s" % message)
    wb_accounts.update_tokens(filename, fields, accounts_dir)
    return wb_accounts.read_account(filename, accounts_dir)


def _api_headers(uid, auth, realm="cn"):
    return wb_tencent._headers(
        token=str(auth.get("accessToken") or ""),
        uid=uid,
        enterprise_id=str(auth.get("enterpriseId") or ""),
        realm=realm,
    )


def _fetch_profile(uid, auth, realm):
    headers = _api_headers(uid, auth, realm)
    status, body = wb_tencent._request(
        wb_tencent.CHAT_BASE + "/v2/plugin/account", "GET", headers)
    code, data = wb_tencent._envelope(status, body)
    if status in (401, 403) or code in (401, 403):
        raise LocalError("账号登录状态已失效，请重新登录")
    if not (200 <= status < 300) or code != 0 or not isinstance(data, dict):
        raise LocalError("读取账号资料失败（HTTP %s / code %s）" % (status, code))
    if str(data.get("uid") or "") != uid:
        raise LocalError("账号资料与凭据不匹配，已放弃切换")
    return data


def _fetch_accounts(uid, auth, realm):
    headers = _api_headers(uid, auth, realm)
    status, body = wb_tencent._request(
        wb_tencent.CHAT_BASE + "/v2/plugin/accounts", "GET", headers)
    code, data = wb_tencent._envelope(status, body)
    if not (200 <= status < 300) or code != 0 or not isinstance(data, dict):
        return []
    accounts = data.get("accounts")
    return accounts if isinstance(accounts, list) else []


def _build_session(target, filename, accounts_dir):
    raw = wb_accounts.read_account(filename, accounts_dir)
    raw = _ensure_saved_fresh(raw, filename, accounts_dir)

    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
    uid = str(account.get("uid") or "")
    access_token = str(auth.get("accessToken") or "")
    refresh_token = str(auth.get("refreshToken") or "")
    if not uid or not access_token:
        raise LocalError("账号文件缺少 uid 或 accessToken")

    domain = str(auth.get("domain") or "")
    if wb_accounts.is_global_domain(domain):
        raise LocalError("国际版账号暂不支持切换本机客户端")

    realm = "cn"
    profile = _fetch_profile(uid, {"accessToken": access_token,
                                   "enterpriseId": account.get("enterpriseId")}, realm)
    accounts = _fetch_accounts(uid, {"accessToken": access_token,
                                     "enterpriseId": account.get("enterpriseId")}, realm)

    wanted = str(profile.get("uid") or "")
    normalized = []
    for entry in accounts:
        if not isinstance(entry, dict):
            continue
        item = dict(entry)
        item["lastLogin"] = str(item.get("uid") or "") == wanted
        normalized.append(item)
    if not normalized:
        fallback = dict(profile)
        fallback["lastLogin"] = True
        normalized = [fallback]
    else:
        for item in normalized:
            if item["lastLogin"]:
                for key, value in profile.items():
                    item.setdefault(key, value)
                break

    try:
        expires_at = int(auth.get("expiresAt") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at > 10 ** 12:
        expires_at //= 1000
    now = time.time()
    if expires_at <= now:
        raise LocalError("账号令牌已过期，请先重新登录")
    now_ms = int(now * 1000)
    refresh_expires_at = now_ms + DEFAULT_REFRESH_DAYS * 86400 * 1000

    current_path = target_path(target)
    existing_domain = ""
    if os.path.isfile(current_path):
        try:
            existing = _read_json(current_path)
            existing_auth = existing.get("auth") if isinstance(existing.get("auth"), dict) else {}
            existing_domain = str(existing_auth.get("domain") or "")
        except Exception:  # noqa: BLE001
            existing_domain = ""

    session = {
        "account": profile,
        "auth": {
            "accessToken": access_token,
            "refreshToken": refresh_token,
            "expiresIn": max(0, expires_at - int(now)),
            "refreshExpiresIn": DEFAULT_REFRESH_DAYS * 86400,
            "tokenType": "Bearer",
            "sessionState": str(uuid.uuid4()),
            "domain": existing_domain or target["domain"],
            "lastRefreshTime": now_ms,
            "expiresAt": expires_at * 1000,
            "refreshExpiresAt": refresh_expires_at,
        },
        "accounts": normalized,
    }
    if target.get("product") == "workbuddy":
        session["allAccounts"] = normalized
    return session


def _sync_current(target, accounts_dir):
    """切走之前，先把当前客户端的令牌同步回它对应的项目账号。"""
    path = target_path(target)
    if not os.path.isfile(path):
        return
    try:
        raw = _read_json(path)
        account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
        uid = str(account.get("uid") or "")
    except Exception:  # noqa: BLE001
        return
    if not uid:
        return
    try:
        sync_account_from_local(uid, accounts_dir)
    except Exception:  # noqa: BLE001
        pass


def switch(target_id, filename, accounts_dir=None, restart=True):
    """把本机客户端切换到指定账号，失败时自动回滚。"""
    target = get_target(target_id)
    path = target_path(target)
    previous = None
    if os.path.isfile(path):
        with open(path, "rb") as fh:
            previous = fh.read()
    _sync_current(target, accounts_dir)

    session = _build_session(target, filename, accounts_dir)
    backup = None
    if previous is not None:
        backup = _backup(target)

    # 先关客户端再写：运行中的客户端退出时会把自己的旧会话刷回文件，
    # 先写后关会被它覆盖。用户已确认可以接受自动重启。
    was_running = _is_running(target)
    if restart and was_running:
        ok, message = stop_target(target)
        if not ok:
            raise LocalError(message + "，已放弃切换")

    try:
        _retire_logout_marker(path)
        _atomic_write_json(path, session)
        raw = _read_json(path)
        account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
        if str(account.get("uid") or "") != str(session["account"].get("uid") or ""):
            raise LocalError("写入后校验失败，账号未切换成功")
    except Exception:
        try:
            if previous is not None:
                _atomic_write_bytes(path, previous)
            elif os.path.exists(path):
                os.unlink(path)
        except OSError:
            pass
        if restart and was_running:
            start_target(target)
        raise

    restarted = False
    restart_note = ""
    if restart and was_running:
        restarted, restart_note = start_target(target)
        if restarted:
            restart_note = "已自动重启 %s" % target["name"]

    nickname = session["account"].get("nickname") or str(session["account"].get("uid") or "")[:8]
    message = "已将 %s 切换为 %s" % (target["name"], nickname)
    if restart_note:
        message += "；" + restart_note
    elif not was_running:
        message += "；客户端下次启动生效"
    else:
        message += "；客户端正在运行，已写入会话文件"
    return {
        "ok": True,
        "message": message,
        "restarted": restarted,
        "backup": backup or "",
        "target": target["id"],
    }


def restore(target_id, accounts_dir=None):
    """回滚到该客户端最近一次备份。"""
    target = get_target(target_id)
    _sync_current(target, accounts_dir)
    backups = list_backups(target_id)
    if not backups:
        raise LocalError("没有可回滚的备份")
    backup = backups[0]
    with open(backup["path"], "rb") as fh:
        data = fh.read()
    path = target_path(target)
    was_running = _is_running(target)
    if was_running:
        ok, note = stop_target(target)
        if not ok:
            raise LocalError(note + "，已放弃回滚")
    _retire_logout_marker(path)
    _atomic_write_bytes(path, data)

    restarted = False
    restart_note = ""
    if was_running:
        restarted, _note = start_target(target)
        if restarted:
            restart_note = "已自动重启 %s" % target["name"]
        else:
            restart_note = "请手动启动 %s" % target["name"]
    message = "已回滚 %s 到备份 %s" % (target["name"], backup["time"])
    if restart_note:
        message += "；" + restart_note
    return {"ok": True, "message": message, "restarted": restarted,
            "backup": backup["path"]}


def import_local(target_id, accounts_dir=None):
    """把本机客户端当前登录导入为可切换账号，返回 (文件名, 是否已存在)。"""
    target = get_target(target_id)
    path = target_path(target)
    if not os.path.isfile(path):
        raise LocalError("%s 还没有登录，无法导入" % target["name"])
    raw = _read_json(path)
    tokens = _session_tokens(raw)

    refresh_auth = {
        "accessToken": tokens["access_token"],
        "refreshToken": tokens["refresh_token"],
    }
    if tokens["expires_at"] <= time.time() and tokens["refresh_token"]:
        ok, message, fields = wb_tencent.refresh_token(
            refresh_auth, uid=tokens["uid"], enterprise_id=tokens["enterprise_id"],
            device_token=str(raw.get("device_token") or ""))
        if not ok:
            raise LocalError("本机登录已过期且续期失败：%s" % message)
        tokens["access_token"] = fields.get("access_token") or tokens["access_token"]
        tokens["refresh_token"] = fields.get("refresh_token") or tokens["refresh_token"]
        tokens["expires_at"] = fields.get("expires_at") or tokens["expires_at"]
        tokens["domain"] = fields.get("domain") or tokens["domain"]

    profile = _fetch_profile(tokens["uid"], {
        "accessToken": tokens["access_token"],
        "enterpriseId": tokens["enterprise_id"],
    }, tokens["realm"])
    payload = {
        "uid": tokens["uid"],
        "enterprise_id": str(profile.get("enterpriseId") or tokens["enterprise_id"]),
        "nickname": str(profile.get("nickname") or tokens["nickname"] or ""),
        "access_token": tokens["access_token"],
        "refresh_token": tokens["refresh_token"],
        "expires_at": tokens["expires_at"],
        "domain": tokens["domain"] or target["domain"],
        "realm": tokens["realm"],
    }
    filename, existed = wb_accounts.save_account(payload, accounts_dir)
    return filename, existed


def sync_account_from_local(uid, accounts_dir=None):
    """用本机客户端里更新的令牌回写项目账号，返回更新的文件名或 None。

    客户端自己会定期续期并轮换 refreshToken；如果签到脚本继续用旧副本，
    下次续期就会失败。每次执行账号前先取一次本机最新令牌即可避免。
    """
    uid = str(uid or "")
    if not uid:
        return None
    for target in TARGETS:
        path = target_path(target)
        if not os.path.isfile(path):
            continue
        try:
            raw = _read_json(path)
            account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
            if str(account.get("uid") or "") != uid:
                continue
            tokens = _session_tokens(raw)
        except Exception:  # noqa: BLE001
            continue
        if tokens["expires_at"] <= 0:
            continue
        matched = _saved_by_uid(uid, accounts_dir)
        if not matched:
            return None
        if int(matched.get("expires_at") or 0) >= tokens["expires_at"]:
            return None
        fields = {
            "access_token": tokens["access_token"],
            "expires_at": tokens["expires_at"],
            "domain": tokens["domain"],
        }
        if tokens["refresh_token"]:
            fields["refresh_token"] = tokens["refresh_token"]
        try:
            wb_accounts.update_tokens(matched["file"], fields, accounts_dir)
        except Exception:  # noqa: BLE001
            return None
        return matched["file"]
    return None