"""本机客户端登录态切换。

WorkBuddy 桌面端、CodeBuddy CLI 与 CodeBuddy 桌面端都把登录会话存在同一个目录：

    %LOCALAPPDATA%\CodeBuddyExtension\Data\Public\auth\
        workbuddy-desktop.info                       WorkBuddy 桌面端
        Tencent-Cloud.coding-copilot.info            CodeBuddy CLI
        Tencent-Cloud.genie-ide-cn@codebuddycn.info  CodeBuddy 桌面端

本模块负责在项目账号与这些本机会话之间切换：读取当前身份、备份、
按目标客户端的格式写入会话、回滚，以及把本机会话导入账号目录。
CodeBuddy CLI 与桌面端共用本地数据目录，切换时强制两端一起换到同一账号；
历史会话归属与 WorkBuddy 共享记忆由 wb_shared 同步，切换前一并快照。

只做本机文件的读写，不发任何网络请求（账号资料由 wb_tencent 提供）。
"""

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

try:
    import winreg
except ImportError:  # pragma: no cover - 非 Windows 平台
    winreg = None

import signin
import wb_accounts
import wb_shared
import wb_tencent

AUTH_SUBDIR = ("CodeBuddyExtension", "Data", "Public", "auth")
BACKUP_SUBDIR = ("WorkBuddySignin", "local-backup")
BACKUP_KEEP = 20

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
    {
        "id": "codebuddy-desktop",
        "name": "CodeBuddy 桌面端",
        "file": "Tencent-Cloud.genie-ide-cn@codebuddycn.info",
        "product": "codebuddy",
        "domain": "www.codebuddy.cn",
        "processes": ("CodeBuddy CN.exe",),
        "restartable": True,
        "session_format": "genie-ide",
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
            and os.path.exists(candidates[0] + ".migrated")
            and os.path.isdir(os.path.dirname(candidates[0]))):
        return candidates[0]
    existing = [path for path in candidates if os.path.isfile(path)]
    if existing:
        return max(existing,
                   key=lambda path: os.path.getmtime(path) if os.path.exists(path) else 0)
    for path in candidates:
        if os.path.isdir(os.path.dirname(path)):
            return path
    return candidates[0]


def write_paths(target):
    """切换时需要一并写入的会话文件路径。

    WorkBuddy 5.13.1+ 迁移到 ~/.workbuddy/auth，但迁移标记只代表客户端迁移过，
    旧路径残留或脚本兜底读取仍可能碰到老路径；与 workbuddy-manager 一致两处都写，
    保证读哪一处都是刚切换的账号。读取当前状态仍用 target_path。
    """
    if target["id"] == "workbuddy-desktop":
        candidates = _candidate_paths(target)
        out = [candidates[0]]
        legacy = candidates[1]
        if os.path.isdir(os.path.dirname(legacy)) or os.path.isfile(legacy):
            out.append(legacy)
        return out
    return [target_path(target)]


# 从旧 .info 继承 account 字段时必须剔除的敏感/易串号字段
SENSITIVE_ACCOUNT_KEYS = {
    "accessToken", "refreshToken", "token", "nickname", "phoneNumber",
    "departmentFullName", "uid", "lastLogin", "type", "id", "label",
}


def _jwt_payload(token):
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        part = token.split(".")[1]
        part += "=" * ((4 - len(part) % 4) % 4)
        data = json.loads(base64.urlsafe_b64decode(part).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _to_ms(value):
    if value in (None, ""):
        return 0
    if type(value) in (int, float):
        stamp = int(value)
    elif isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,15}(?:\.0+)?", value.strip()):
        stamp = int(float(value))
    else:
        return 0
    if 0 < stamp < 10 ** 12:
        stamp *= 1000
    return stamp if stamp >= 0 else 0


def _jwt_exp_ms(token):
    exp = _jwt_payload(token).get("exp")
    return int(exp * 1000) if type(exp) in (int, float) and exp > 0 else 0


def _jwt_iat_ms(token):
    iat = _jwt_payload(token).get("iat")
    return int(iat * 1000) if type(iat) in (int, float) and iat > 0 else 0


def backup_root():
    return os.path.join(_local_appdata(), *BACKUP_SUBDIR)


def get_target(target_id):
    for target in TARGETS:
        if target["id"] == target_id:
            return target
    raise LocalError("未知的本机客户端")


def _family_members(target):
    product = target.get("product")
    return [item for item in TARGETS if item.get("product") == product]


def _read_json(path):
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


def _atomic_write_bytes(path, data):
    directory = os.path.dirname(path) or "."
    if os.path.exists(directory) and not os.path.isdir(directory):
        raise LocalError(
            "会话路径 %s 不是文件夹（被同名文件挡住），无法写入登录文件；"
            "请先重命名或移除该文件，或启动一次 WorkBuddy 客户端重建 auth 文件夹"
            % directory)
    try:
        os.makedirs(directory, exist_ok=True)
    except FileExistsError as e:
        raise LocalError(
            "会话目录 %s 无法创建（%s），请检查是否已有同名文件或目录权限异常"
            % (directory, e)) from e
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


def _registry_codebuddy_desktop_exe():
    if sys.platform != "win32" or winreg is None:
        return None
    roots = (
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    exe_names = ("CodeBuddy CN.exe", "CodeBuddy.exe")

    def resolve(value):
        raw = signin._clean_registry_path(value)
        if not raw:
            return None
        if os.path.isfile(raw) and os.path.basename(raw).lower() in tuple(n.lower() for n in exe_names):
            return raw
        for directory in (raw, os.path.dirname(raw)):
            for name in exe_names:
                candidate = os.path.join(directory, name)
                if os.path.isfile(candidate):
                    return candidate
        return None

    for hive, subkey in roots:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        name = winreg.EnumKey(key, i)
                        with winreg.OpenKey(key, name) as sub:
                            try:
                                display = winreg.QueryValueEx(sub, "DisplayName")[0]
                            except OSError:
                                continue
                            if not isinstance(display, str):
                                continue
                            low = display.lower()
                            # CodeBuddy CN 新版卸载名是 "WorkBuddy Code CN (User)"
                            if "codebuddy" not in low and "workbuddy code" not in low:
                                continue
                            if any(word in low for word in ("extension", "manager", "cli")):
                                continue
                            for field in ("DisplayIcon", "InstallLocation"):
                                try:
                                    value = winreg.QueryValueEx(sub, field)[0]
                                except OSError:
                                    continue
                                candidate = resolve(value)
                                if candidate:
                                    return os.path.abspath(candidate)
                    except OSError:
                        continue
        except OSError:
            continue
    return None


def _find_codebuddy_desktop_exe():
    override = os.environ.get("CODEBUDDY_IDE_EXE")
    if override:
        path = os.path.abspath(os.path.expanduser(override))
        if os.path.isfile(path):
            return path
    found = _registry_codebuddy_desktop_exe()
    if found:
        return found
    home = os.path.expanduser("~")
    local = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    candidates = [
        os.path.join(local, "Programs", "CodeBuddy CN", "CodeBuddy CN.exe"),
    ]
    for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env_name)
        if base:
            candidates.append(
                os.path.join(base, "CodeBuddy CN", "CodeBuddy CN.exe"))
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _find_target_exe(target):
    if target["id"] == "codebuddy-desktop":
        return _find_codebuddy_desktop_exe()
    try:
        return signin.find_workbuddy_launcher()
    except signin.AuthError:
        try:
            return signin.find_workbuddy_runtime()
        except signin.AuthError:
            return None


def start_target(target):
    """启动目标客户端，返回 (是否启动, 说明)。"""
    exe = _find_target_exe(target)
    if not exe:
        return False, "未找到 %s 可执行文件，请手动启动" % target["name"]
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
    """返回本机客户端当前登录状态与共享状态，供窗口展示。"""
    out = []
    for target in TARGETS:
        path = target_path(target)
        item = {
            "id": target["id"],
            "name": target["name"],
            "product": target.get("product") or "",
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


def _record_root(family):
    return os.path.join(backup_root(), "switches", family)


def _list_records(family):
    root = _record_root(family)
    if not os.path.isdir(root):
        return []
    out = []
    for name in os.listdir(root):
        directory = os.path.join(root, name)
        meta_path = os.path.join(directory, "meta.json")
        if not os.path.isdir(directory) or not os.path.isfile(meta_path):
            continue
        try:
            meta = _read_json(meta_path)
            stat = os.stat(meta_path)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(meta, dict):
            continue
        out.append({
            "file": name,
            "path": directory,
            "time": str(meta.get("time") or name[:15]),
            "mtime": float(meta.get("created_at") or stat.st_mtime),
            "meta": meta,
            "legacy": False,
        })
    out.sort(key=lambda item: item["mtime"], reverse=True)
    return out


def _list_legacy_backups(target_id):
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
                    "size": stat.st_size, "mtime": stat.st_mtime,
                    "legacy": True})
    out.sort(key=lambda item: item["mtime"], reverse=True)
    return out


def list_backups(target_id):
    target = get_target(target_id)
    family = target.get("product") or target_id
    out = _list_records(family)
    out.extend(_list_legacy_backups(target["id"]))
    out.sort(key=lambda item: item["mtime"], reverse=True)
    return out


def _prune_records(family):
    for old in _list_records(family)[BACKUP_KEEP:]:
        shutil.rmtree(old["path"], ignore_errors=True)


def _create_record(family, target_id, filename, uid, nickname):
    """切换前快照：登录文件 + 会话索引数据库 + 记忆/人格档案。"""
    members = [t for t in TARGETS if t.get("product") == family]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    record_id = "%s-%s" % (stamp, uuid.uuid4().hex[:6])
    record_dir = os.path.join(_record_root(family), record_id)
    os.makedirs(record_dir, exist_ok=True)
    try:
        members_meta = []
        for member in members:
            for index, path in enumerate(write_paths(member)):
                existed = os.path.isfile(path)
                backup_name = ""
                if existed:
                    backup_name = "auth/%s-%d.info" % (member["id"], index)
                    dest = os.path.join(record_dir, backup_name)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    shutil.copy2(path, dest)
                members_meta.append({
                    "id": member["id"],
                    "path": path,
                    "existed": existed,
                    "backup": backup_name,
                })
        data_meta = wb_shared.snapshot_product(family, record_dir)
        meta = {
            "id": record_id,
            "family": family,
            "target_id": target_id,
            "account_file": filename,
            "uid": uid,
            "nickname": nickname,
            "time": stamp,
            "created_at": time.time(),
            "members": members_meta,
            "data": data_meta,
        }
        _atomic_write_json(os.path.join(record_dir, "meta.json"), meta)
    except Exception as e:  # noqa: BLE001
        shutil.rmtree(record_dir, ignore_errors=True)
        raise LocalError(
            "切换前备份失败（%s: %s），已放弃切换" % (type(e).__name__, e)) from e
    _prune_records(family)
    return {"file": record_id, "path": record_dir, "time": stamp,
            "mtime": meta["created_at"], "meta": meta, "legacy": False}


def _apply_record(record):
    """按切换记录还原数据与登录文件。调用前需确保客户端已停止。"""
    meta = record.get("meta") or {}
    wb_shared.restore_product(
        str(meta.get("family") or ""), record["path"],
        meta.get("data") or {})
    for item in meta.get("members") or []:
        path = str(item.get("path") or "")
        if not path:
            continue
        if item.get("existed"):
            backup_path = os.path.join(record["path"], str(item.get("backup") or ""))
            with open(backup_path, "rb") as fh:
                data = fh.read()
            _retire_logout_marker(path)
            _atomic_write_bytes(path, data)
        elif os.path.exists(path):
            try:
                os.unlink(path)
            except OSError:
                pass


def _stop_running_members(members, action):
    stopped = []
    for member in members:
        if not member.get("restartable") or not _is_running(member):
            continue
        ok, message = stop_target(member)
        if not ok:
            for started in stopped:
                start_target(started)
            raise LocalError(message + "，已放弃" + action)
        stopped.append(member)
    return stopped


def _restart_members(stopped):
    restarted = []
    failed = []
    for member in stopped:
        ok, note = start_target(member)
        if ok:
            restarted.append(member)
        else:
            failed.append((member, note))
    return restarted, failed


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
    """纯搬运构造客户端会话：不预刷新 RT、不改池文件、不伪造刷新/过期时间。

    与 workbuddy-manager 2.19.2 desktopswitch.build_session 对齐：
    accessToken / refreshToken 直接用池里现有值，到期时间取账号字段或各自 JWT exp，
    未知就不写时长；lastRefreshTime 取真实签发/刷新时间。客户端加载后按真实
    expiresAt 自行决定续期，避免脚本和客户端各持不同代际的 RT。
    """
    raw = wb_accounts.read_account(filename, accounts_dir)
    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
    uid = str(account.get("uid") or "")
    access_token = str(auth.get("accessToken") or "").strip()
    refresh_token = str(auth.get("refreshToken") or "").strip()
    if not uid or not access_token:
        raise LocalError("账号文件缺少 uid 或 accessToken")
    if not refresh_token:
        raise LocalError("账号缺少 refreshToken，请先重新登录后再切换")

    domain = str(auth.get("domain") or "")
    if wb_accounts.is_global_domain(domain) or str(auth.get("realm") or "") == "global":
        raise LocalError("国际版账号暂不支持切换本机客户端")

    now_ms = int(time.time() * 1000)
    session_auth = {
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "tokenType": "Bearer",
        "scope": str(auth.get("scope") or "openid profile offline_access"),
        "domain": domain or target["domain"],
    }
    for token_value, abs_key, rel_key in (
            (access_token, "expiresAt", "expiresIn"),
            (refresh_token, "refreshExpiresAt", "refreshExpiresIn")):
        expiry = _to_ms(auth.get(abs_key)) or _jwt_exp_ms(token_value)
        if expiry:
            session_auth[abs_key] = expiry
            session_auth[rel_key] = max(0, (expiry - now_ms) // 1000)
    refreshed = _to_ms(auth.get("lastRefreshTime")) or _jwt_iat_ms(access_token)
    if 0 < refreshed <= now_ms and (
            "expiresAt" not in session_auth or refreshed < session_auth["expiresAt"]):
        session_auth["lastRefreshTime"] = refreshed

    nickname = account.get("nickname")
    if not isinstance(nickname, str) or nickname.lstrip().startswith("{"):
        nickname = ""

    current_path = target_path(target)
    prev = {}
    if os.path.isfile(current_path):
        try:
            loaded = _read_json(current_path)
            if isinstance(loaded.get("account"), dict):
                prev = loaded["account"]
        except Exception:  # noqa: BLE001
            prev = {}

    base_acct = {}
    if prev.get("uid") and str(prev.get("uid")) == uid:
        base_acct = {
            k: v for k, v in prev.items()
            if k not in SENSITIVE_ACCOUNT_KEYS and not str(k).startswith("$")
        }

    enterprise_id = str(account.get("enterpriseId") or "")
    acct = dict(base_acct)
    acct.update({
        "uid": uid,
        "nickname": nickname,
        "enterpriseId": enterprise_id,
        "type": str(account.get("type") or base_acct.get("type") or "personal"),
        "lastLogin": True,
        "isCreator": False,
        "isAdmin": False,
        "pluginEnabled": True,
        "deployStatus": {"statusCode": 0, "statusMsg": "", "detailMsg": ""},
        "accountType": str(account.get("accountType") or ""),
        "sso": {"domain": "", "domainModifiedTimes": 0},
        "idp": "",
        "areaInfoComplete": True,
        "oneidAccountId": str(account.get("oneidAccountId") or ""),
        "isCurrentOneIdEnterprise": False,
        "isCurrentOneIdPersonal": False,
        "isFirstLogin": False,
        "logOutEnable": False,
        "uniqueUserId": "personal_%s" % uid,
    })

    session = {
        "account": acct,
        "auth": session_auth,
        "accounts": [acct],
    }
    if target.get("product") == "workbuddy":
        session["allAccounts"] = [acct]
    if target.get("session_format") == "genie-ide":
        # CodeBuddy 桌面端登录文件带有旧版顶层字段与 converted 标记，一并写入
        acct["id"] = str(account.get("id") or uid)
        acct["label"] = nickname
        session["accounts"] = [acct]
        expires_ms = int(session_auth.get("expiresAt") or 0)
        session.update({
            "id": "Tencent-Cloud.genie-ide-cn",
            "token": access_token,
            "refreshToken": refresh_token,
            "expiresAt": expires_ms,
            "domain": session_auth["domain"],
            "accessToken": access_token,
            "converted": True,
        })
    return session


def _sync_current(target, accounts_dir):
    """切走之前，先把当前客户端的令牌同步回它对应的项目账号。

    返回告警文本（同步/解密失败时）或 None；不再静默吞掉解密失败导致池里留旧 RT。
    """
    path = target_path(target)
    if not os.path.isfile(path):
        return None
    try:
        raw = _read_json(path)
        account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
        uid = str(account.get("uid") or "")
    except Exception as e:  # noqa: BLE001
        return "读取 %s 当前会话失败（%s），旧账号最新令牌未同步回账号池" % (
            target["name"], type(e).__name__)
    if not uid:
        return None
    try:
        sync_account_from_local(uid, accounts_dir)
    except Exception as e:  # noqa: BLE001
        return "%s 的令牌同步回账号池失败：%s" % (target["name"], e)
    return None


def switch(target_id, filename, accounts_dir=None, restart=True):
    """把本机客户端切换到指定账号，失败时自动回滚。

    WorkBuddy 单独切换；CodeBuddy CLI 与 CodeBuddy 桌面端共用一份本地数据，
    切换任意一端都会同时把两端登录文件与本地会话归属切到同一账号。
    纯搬运池内凭证（不预刷新 RT），凭证正在续期或已变化时拒绝写入。
    """
    target = get_target(target_id)
    family = target.get("product") or target_id
    members = _family_members(target)
    pool_path = wb_accounts.account_path(filename, accounts_dir)
    if wb_tencent.is_refresh_locked(pool_path):
        raise LocalError("该账号正在续期或更新，请稍后再切换")

    sync_notes = []
    for member in members:
        warn = _sync_current(member, accounts_dir)
        if warn:
            sync_notes.append(warn)

    pool_before = wb_accounts.read_account(filename, accounts_dir)
    built = []
    for member in members:
        built.append((member, _build_session(member, filename, accounts_dir)))
    primary = built[0][1]
    uid = str(primary["account"].get("uid") or "")
    nickname = primary["account"].get("nickname") or uid[:8]

    running_members = [m for m in members if m.get("restartable") and _is_running(m)]
    stopped = []
    if restart:
        stopped = _stop_running_members(members, "切换")
    record = None
    projection = {}
    try:
        if wb_tencent.is_refresh_locked(pool_path) or (
                wb_accounts.read_account(filename, accounts_dir) != pool_before):
            raise LocalError("账号凭证在切换前已变化（可能正在续期），请稍后重试")
        record = _create_record(family, target_id, filename, uid, nickname)
        projection = wb_shared.project_account(family, uid)
        if wb_tencent.is_refresh_locked(pool_path) or (
                wb_accounts.read_account(filename, accounts_dir) != pool_before):
            raise LocalError("账号凭证在切换过程中已变化（可能正在续期），已放弃写入")
        for member, session in built:
            for path in write_paths(member):
                _retire_logout_marker(path)
                _atomic_write_json(path, session)
                raw = _read_json(path)
                account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
                if str(account.get("uid") or "") != str(session["account"].get("uid") or ""):
                    raise LocalError("写入后校验失败，账号未切换成功")
    except Exception as e:  # noqa: BLE001
        rollback_note = ""
        if record is not None:
            try:
                _apply_record(record)
            except Exception as rollback_err:  # noqa: BLE001
                rollback_note = "；自动回滚失败（%s: %s），备份保存在 %s" % (
                    type(rollback_err).__name__, rollback_err, record["path"])
        for member in stopped:
            start_target(member)
        if isinstance(e, LocalError):
            message = str(e)
        else:
            message = "切换失败（%s: %s）" % (type(e).__name__, e)
        raise LocalError(message + rollback_note) from e

    restarted = []
    failed_restart = []
    if restart and stopped:
        restarted, failed_restart = _restart_members(stopped)

    names = "、".join(member["name"] for member in members)
    message = "已切换 %s → %s" % (names, nickname)
    notes = []
    if restarted:
        notes.append("已重启 " + "、".join(m["name"] for m in restarted))
    for member, note in failed_restart:
        notes.append(note or ("%s 未能自动重启，请手动启动" % member["name"]))
    if not notes:
        if running_members:
            notes.append("已写入登录，重启客户端后生效")
        else:
            notes.append("下次启动生效")
    deduped = (projection.get("conversations") or {}).get("deduped") or []
    if deduped:
        notes.append("已收敛重复会话 %d 条" % len(deduped))
    for warn in sync_notes:
        notes.append("注意：" + warn)
    message += "；" + "；".join(notes)
    return {
        "ok": True,
        "message": message,
        "restarted": bool(restarted),
        "backup": record["path"] if record else "",
        "target": target["id"],
        "restart_failed": [m["name"] for m, _note in failed_restart],
        "sync_warnings": sync_notes,
    }


def _restore_legacy(target, backup):
    """旧版仅含登录文件的备份：只恢复登录。"""
    with open(backup["path"], "rb") as fh:
        data = fh.read()
    was_running = bool(target.get("restartable") and _is_running(target))
    if was_running:
        ok, note = stop_target(target)
        if not ok:
            raise LocalError(note + "，已放弃回滚")
    for path in write_paths(target):
        _retire_logout_marker(path)
        _atomic_write_bytes(path, data)
    restarted = False
    restart_note = ""
    if was_running:
        restarted, note = start_target(target)
        if restarted:
            restart_note = "已自动重启 %s" % target["name"]
        else:
            restart_note = note or ("请手动启动 %s" % target["name"])
    message = "已回滚 %s → 旧版备份 %s（仅登录）" % (
        target["name"], backup["time"])
    if restart_note:
        message += "；" + restart_note
    return {"ok": True, "message": message, "restarted": restarted,
            "backup": backup["path"]}


def restore(target_id, accounts_dir=None):
    """回滚到该客户端最近一次备份（含登录、会话归属与共享记忆）。"""
    target = get_target(target_id)
    family = target.get("product") or target_id
    members = _family_members(target)
    for member in members:
        _sync_current(member, accounts_dir)
    backups = list_backups(target_id)
    if not backups:
        raise LocalError("没有可回滚的备份")
    backup = backups[0]
    if backup.get("legacy"):
        return _restore_legacy(target, backup)

    stopped = _stop_running_members(members, "回滚")
    try:
        _apply_record(backup)
    except Exception as e:  # noqa: BLE001
        for member in stopped:
            start_target(member)
        if isinstance(e, LocalError):
            raise
        raise LocalError("回滚失败（%s: %s）" % (type(e).__name__, e)) from e

    restarted, failed = _restart_members(stopped)
    names = "、".join(member["name"] for member in members)
    message = "已回滚 %s → 备份 %s" % (names, backup["time"])
    if restarted:
        message += "；已自动重启 " + "、".join(m["name"] for m in restarted)
    elif failed:
        message += "；" + "；".join(
            note or ("请手动启动 %s" % member["name"])
            for member, note in failed)
    return {"ok": True, "message": message, "restarted": bool(restarted),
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
            device_token=str(raw.get("device_token") or ""),
            account_path=path)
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


def _candidate_session_files():
    """所有客户端会话文件候选路径（每个 target 主路径在前，其余候选随后，去重）。"""
    seen = set()
    out = []
    for target in TARGETS:
        paths = [target_path(target)] + _candidate_paths(target)
        for path in paths:
            if path and path not in seen and path not in out:
                seen.add(path)
                out.append(path)
    return out


def sync_account_from_local(uid, accounts_dir=None):
    """用本机客户端里更新的令牌回写项目账号，返回更新的文件名或 None。

    客户端自己会定期续期并轮换 refreshToken；如果签到脚本继续用旧副本，
    下次续期就会失败。这里扫描全部客户端/候选路径（不在第一个同 uid 但较旧的
    文件处提前 return），按到期时间与 JWT 签发时间选出最新的一份同步回池。
    匹配到该账号但令牌解密失败时抛出 LocalError，由调用方提示而不是静默漏同步。
    """
    uid = str(uid or "")
    if not uid:
        return None
    matched = _saved_by_uid(uid, accounts_dir)
    if not matched:
        return None

    best = None
    errors = []
    for path in _candidate_session_files():
        if not os.path.isfile(path) or os.path.exists(path + ".logged-out"):
            continue
        try:
            raw = _read_json(path)
        except Exception as e:  # noqa: BLE001
            errors.append("读取 %s 失败（%s）" % (os.path.basename(path), type(e).__name__))
            continue
        account = raw.get("account") if isinstance(raw, dict) else None
        account = account if isinstance(account, dict) else {}
        if str(account.get("uid") or "") != uid:
            continue
        try:
            tokens = _session_tokens(raw)
        except Exception as e:  # noqa: BLE001
            errors.append("%s 解密/解析失败（%s）" % (os.path.basename(path), e))
            continue
        if tokens["expires_at"] <= 0:
            continue
        rt_iat_ms = _jwt_iat_ms(tokens["refresh_token"])
        at_iat_ms = _jwt_iat_ms(tokens["access_token"])
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0.0
        rank = (tokens["expires_at"], rt_iat_ms or at_iat_ms,
                1 if tokens["refresh_token"] else 0, mtime)
        if best is None or rank > best[0]:
            best = (rank, tokens, rt_iat_ms)

    if best is None:
        if errors:
            raise LocalError("；".join(errors[:2]))
        return None

    tokens, rt_iat_ms = best[1], best[2]
    try:
        pool_raw = wb_accounts.read_account(matched["file"], accounts_dir)
        pool_auth = pool_raw.get("auth") if isinstance(pool_raw.get("auth"), dict) else {}
        pool_exp = int(pool_auth.get("expiresAt") or 0)
        if pool_exp > 10 ** 12:
            pool_exp //= 1000
        pool_iat_ms = _jwt_iat_ms(pool_auth.get("refreshToken"))
    except Exception as e:  # noqa: BLE001
        raise LocalError("读取池内账号文件失败（%s）" % e) from e

    newer_exp = tokens["expires_at"] > pool_exp
    newer_iat = (bool(tokens["refresh_token"]) and rt_iat_ms > pool_iat_ms
                 and tokens["expires_at"] > time.time())
    if not (newer_exp or newer_iat):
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
    except Exception as e:  # noqa: BLE001
        raise LocalError("最新令牌写回账号池失败（%s）" % e) from e
    return matched["file"]


def running_client_holders(uid):
    """返回正在运行且当前登录 uid 的客户端列表。

    用于「令牌续期归属」判断：这些客户端在线时由它们负责刷新 RT，
    签到脚本只读/同步最新 token，不主动调 refresh 以免顶掉客户端会话。
    """
    uid = str(uid or "")
    holders = []
    if not uid:
        return holders
    for target in TARGETS:
        if not _is_running(target):
            continue
        paths = []
        for p in [target_path(target)] + _candidate_paths(target):
            if p and p not in paths:
                paths.append(p)
        for path in paths:
            if not os.path.isfile(path) or os.path.exists(path + ".logged-out"):
                continue
            try:
                raw = _read_json(path)
            except Exception:  # noqa: BLE001
                continue
            account = raw.get("account") if isinstance(raw, dict) else None
            if not isinstance(account, dict) or str(account.get("uid") or "") != uid:
                continue
            item = {
                "id": target["id"], "name": target["name"], "path": path,
                "expires_at": 0, "token_ok": False, "error": "",
            }
            try:
                tokens = _session_tokens(raw)
                item["expires_at"] = tokens["expires_at"]
                item["token_ok"] = tokens["expires_at"] > time.time()
            except Exception as e:  # noqa: BLE001
                item["error"] = str(e)
            holders.append(item)
            break
    return holders