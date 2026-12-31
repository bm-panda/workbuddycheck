"""WorkBuddy 自动签到 · 不忙脚本盒子入口。

盒子启动脚本时，把参数 JSON 文件的路径作为命令行第一个参数传入。
本文件解析 JSON 中的 environment / params，映射到 signin.py 的核心逻辑
（原 CLI 的 action 即 params.mode），并把盒子参数转成对应的环境变量。

多账号：账号由「添加账号」模式在浏览器登录后写入本地 auths 目录，运行时逐账号执行；
没有本地账号时回退到桌面端单个登录态，保持老用法可用。

作者：88lin
仓库：https://github.com/88lin/workbuddy-auto-signin
协议：MIT
"""

import json
import os
import sys
import time
import urllib.request
import webbrowser

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import signin  # noqa: E402
import wb_accounts  # noqa: E402
import wb_events  # noqa: E402
import wb_local  # noqa: E402
import wb_redact  # noqa: E402
import wb_tencent  # noqa: E402

APP_NAME = "WorkBuddy 自动签到"
APP_VERSION = "1.6.5"
APP_TAGLINE = "多账号签到 · 成长中心全自动 · 定时无忧"

REFRESH_SKEW = 600
REFRESH_KEEPALIVE_MAX_AGE = 14 * 86400
REFRESH_UNKNOWN_EXPIRY_GRACE = 24 * 3600
ACCOUNT_INTERVAL = 1.5
LOGIN_TIMEOUT = 900

KNOWN_MODES = ("auto", "growth", "status", "doctor", "claim", "all", "login", "accounts")


def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _print_banner(stream=None):
    """在终端打印脚本标头，让用户一眼看清正在运行什么。"""
    stream = stream or sys.stdout
    banner = (
        "╔══════════════════════════════════════════╗\n"
        "║  %s  v%s              ║\n"
        "║  %s    ║\n"
        "╚══════════════════════════════════════════╝\n"
    ) % (APP_NAME, APP_VERSION, APP_TAGLINE)
    print(banner, file=stream, flush=True)


def _countdown(seconds=5):
    """倒计时后自动退出，给用户留出阅读结果的时间。"""
    for i in range(seconds, 0, -1):
        print("\r%d 秒后自动关闭终端..." % i, end="", flush=True)
        time.sleep(1)
    print("\r终端即将关闭。                       ", flush=True)


def _write_envelope(env, code, out_dict):
    """无人值守时把结果写回 output_json（盒子信封契约：节点联动/定时任务记录结果）。"""
    out_path = env.get("output_json")
    if not out_path:
        return
    payload = out_dict if isinstance(out_dict, dict) else {}
    envelope = {
        "code": 0 if code == 0 else -1,
        "msg": str(payload.get("msg") or payload.get("report") or ("ok" if code == 0 else "failed")),
        "result": str(payload.get("result", "")),
        "report": str(payload.get("report", "")),
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(envelope, f, ensure_ascii=False, indent=2)


def _notify(env, notify_type, message):
    """静默运行时通过盒子本地 API 发气泡通知；失败不影响脚本结果。"""
    api_base = str((env or {}).get("api_base") or "").rstrip("/")
    if not api_base:
        return False
    body = json.dumps({
        "notify_type": notify_type,
        "message": str(message or "")[:800],
        "duration": 6000,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        api_base + "/api/notify",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()
        return True
    except Exception:  # noqa: BLE001
        return False


def _display_name(item):
    nick = str(item.get("nickname") or "").strip()
    if nick:
        return nick
    uid = str(item.get("uid") or "").strip()
    if uid:
        return uid[:8] + ("…" if len(uid) > 8 else "")
    return os.path.basename(str(item.get("path") or item.get("file") or "本机账号"))


def _out_text(out):
    out = out if isinstance(out, dict) else {}
    text = out.get("report") or out.get("growth")
    if text:
        return wb_redact.redact(str(text))
    if out.get("http") is not None:
        return "HTTP %s" % out.get("http")
    return wb_redact.redact(str(out.get("result") or "完成"))


def _refresh_error_code(failure):
    return {
        "rejected": "AUTH_REVOKED",
        "restricted": "AUTH_RESTRICTED",
        "rate_limited": "RATE_LIMITED",
        "server": "UPSTREAM_UNAVAILABLE",
        "network": "NETWORK",
        "busy": "REFRESH_BUSY",
        "missing_refresh": "AUTH_NO_REFRESH",
        "invalid_response": "AUTH_INVALID_RESPONSE",
    }.get(str(failure or ""), "AUTH_REFRESH_FAILED")


def _persist_refresh_fields(item, session, fields):
    """把刷新返回的新 token 原子回写池文件并同步到内存 session。"""
    auth_dir = os.path.dirname(os.path.abspath(item["path"]))
    wb_accounts.update_tokens(item["file"], fields, auth_dir)

    mapping = {
        "access_token": "accessToken",
        "refresh_token": "refreshToken",
        "expires_at": "expiresAt",
        "domain": "domain",
    }
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    for key, value in fields.items():
        if key in mapping:
            auth[mapping[key]] = value
    uid = str((session.get("account") or {}).get("uid") or item.get("uid") or "")
    errors = []
    try:
        wb_local.write_tokens_to_local_sessions(uid, fields, errors=errors)
    except Exception as e:  # noqa: BLE001
        errors.append(str(e))
    if errors:
        detail = wb_redact.redact("；".join(errors[:2]))
        print("⚠️ 新令牌回写本机客户端登录文件未完成：%s" % detail,
              file=sys.stderr, flush=True)
        wb_events.record("local_write_failed", uid=uid, account=item.get("file"),
                         detail=detail)


def _session_expires_at(session):
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    try:
        expires_at = int(auth.get("expiresAt") or 0)
    except (TypeError, ValueError):
        expires_at = 0
    if expires_at > 10 ** 12:
        expires_at //= 1000
    return expires_at


def _adopt_local_tokens(item, session):
    """从本机客户端同步最新 token 到池并刷新内存 session；返回 (ok, error)。"""
    uid = str(item.get("uid") or "")
    accounts_dir = os.path.dirname(os.path.abspath(item["path"]))
    try:
        wb_local.sync_account_from_local(uid, accounts_dir)
        fresh = signin.load_session_retry(item["path"])
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    session.clear()
    session.update(fresh)
    return True, ""


def _refresh_if_needed(item, session):
    """临近过期、超过保活窗口或旧域名迁移时自动续期并原子回写。

    返回 (ok, message, fields)。保护规则：
    - 多设备账号：只同步本机令牌，绝不主动续期；
    - 正登在运行中的本机客户端里：续期归客户端负责，只同步其最新 token；
    - 旧 codebuddy.cn 域令牌：即使未过期也续期一次，迁移到 workbuddy.cn；
    - 刷新前预检客户端加密文件可回写，避免续期成功却写不回去。
    """
    if item.get("external"):
        return True, "", {}
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    expires_at = _session_expires_at(session)
    now = time.time()
    path = str(item.get("path") or "")
    mtime = 0
    if path:
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            pass
    near_expiry = expires_at > 0 and expires_at - now <= REFRESH_SKEW
    stale = False
    if mtime > 0:
        stale = now - mtime >= REFRESH_KEEPALIVE_MAX_AGE
        if expires_at <= 0 and now - mtime >= REFRESH_UNKNOWN_EXPIRY_GRACE:
            stale = True
    domain = str(item.get("domain") or auth.get("domain") or "")
    legacy_domain = wb_tencent.is_legacy_cn_domain(domain)
    if not near_expiry and not stale and not legacy_domain:
        return True, "", {}

    account = session.get("account") if isinstance(session.get("account"), dict) else {}
    uid = str(item.get("uid") or account.get("uid") or "")
    if item.get("multi_device"):
        _ok, err = _adopt_local_tokens(item, session)
        if _session_expires_at(session) > time.time() + 30:
            return True, "该账号已标记为多设备账号，脚本只同步本机令牌、不主动续期", {}
        wb_events.record("multi_device_expired", uid=uid, account=item.get("file"),
                         detail=err)
        return False, (
            "该账号已标记为多设备账号，脚本不主动续期；本机令牌已过期或读取失败（%s），"
            "请在其他设备续期后再试" % (wb_redact.redact(err) or "无可用令牌")
        ), {"failure": "multi_device"}

    holders = wb_local.running_client_holders(uid, include_recent=True)
    if holders:
        names = wb_local.holders_label(holders)
        _ok, err = _adopt_local_tokens(item, session)
        adopted_domain = str((session.get("auth") or {}).get("domain") or "")
        still_legacy = legacy_domain and wb_tencent.is_legacy_cn_domain(adopted_domain)
        if not still_legacy:
            if _session_expires_at(session) > time.time() + 30:
                return True, "本机客户端（%s）在线，已沿用其最新令牌（脚本不主动续期）" % names, {}
            wb_events.record("client_held", uid=uid, account=item.get("file"),
                             detail=err, holders=names)
            return False, (
                "本机客户端（%s）正在运行该账号，但本地令牌已过期或读取失败（%s）；"
                "为避免并发刷新顶掉客户端登录，脚本本次不主动续期，请稍后待客户端自动续期后重试"
            ) % (names, wb_redact.redact(err) or "客户端可能正在续期"), {"failure": "client_held"}

    # 在线客户端同步（_adopt_local_tokens）会整体替换 session，旧域名迁移续期前需重取 auth。
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    if not str(auth.get("refreshToken") or "").strip():
        return True, "", {}

    preflight_ok, preflight_err = wb_local.preflight_token_write(uid)
    if not preflight_ok:
        message = "本机登录文件凭据无法加密回写（%s）" % wb_redact.redact(preflight_err)
        if expires_at > now + 30:
            return True, "%s，本次跳过续期" % message, {}
        wb_events.record("preflight_failed", uid=uid, account=item.get("file"),
                         detail=preflight_err)
        return False, "%s，为避免续期后无法同步已暂停续期" % message, {
            "failure": "local_write_unavailable"}

    ok, message, fields = wb_tencent.refresh_token(
        auth,
        uid=str(account.get("uid") or ""),
        enterprise_id=str(account.get("enterpriseId") or ""),
        device_token=str(session.get("device_token") or ""),
        account_path=path or None,
        persist=lambda f: _persist_refresh_fields(item, session, f),
    )
    if not ok:
        failure = str((fields or {}).get("failure") or "")
        if failure in ("rate_limited", "busy", "server") and (
                expires_at > now + REFRESH_SKEW):
            return True, "保活刷新暂不可用（%s），继续使用现有令牌" % wb_redact.redact(message), fields
        wb_events.record("refresh_failed", uid=uid, account=item.get("file"),
                         failure=failure, error_code=_refresh_error_code(failure),
                         detail=message)
        return False, wb_redact.redact(message), fields
    return True, wb_redact.redact(message), fields


def _out_http_code(out):
    if not isinstance(out, dict):
        return 0
    for key in ("http",):
        try:
            val = int(out.get(key) or 0)
            if val:
                return val
        except (TypeError, ValueError):
            pass
    status = out.get("status")
    if isinstance(status, dict):
        try:
            return int(status.get("http") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def _execute_account(mode, item):
    """执行单个账号，返回 (退出码, 输出 dict)。"""
    if item.get("error"):
        return 1, {"result": "ERROR", "error_code": "ACCOUNT_FILE_ERROR",
                   "report": wb_redact.redact(str(item["error"])),
                   "needs_attention": True}
    if wb_accounts.is_global_domain(item.get("domain")) or item.get("realm") == "global":
        return 0, {"result": "SKIPPED", "report": "国际版无签到体系，已跳过"}

    # 本机客户端会自己续期并轮换 refreshToken；执行前先取一次最新令牌，
    # 避免签到脚本拿着被轮换掉的旧副本，续期时被判失效。
    if item.get("uid") and not item.get("external"):
        accounts_dir = os.path.dirname(os.path.abspath(item["path"]))
        uid_text = str(item["uid"])
        try:
            wb_local.sync_account_from_local(uid_text, accounts_dir)
        except Exception as e:  # noqa: BLE001
            print("⚠️ %s 本机令牌同步回池未完成：%s" % (
                _display_name(item), wb_redact.redact(e)),
                  file=sys.stderr, flush=True)
        try:
            pushed, push_errors = wb_local.reconcile_local_tokens(uid_text, accounts_dir)
            if pushed:
                print("ℹ️ %s 已将账号池较新令牌补写到本机登录文件" % _display_name(item),
                      file=sys.stderr, flush=True)
            if push_errors:
                detail = wb_redact.redact("；".join(push_errors[:2]))
                print("⚠️ %s 账号池令牌补写本机登录文件未完成：%s" % (
                    _display_name(item), detail), file=sys.stderr, flush=True)
                wb_events.record("reconcile_failed", uid=uid_text,
                                 account=item.get("file"), detail=detail)
        except Exception as e:  # noqa: BLE001
            print("⚠️ %s 账号池令牌补写本机登录文件异常：%s" % (
                _display_name(item), wb_redact.redact(e)),
                  file=sys.stderr, flush=True)

    try:
        session = signin.load_session_retry(item["path"])
    except Exception as e:  # noqa: BLE001
        return 1, {"result": "ERROR", "error_code": "ACCOUNT_READ_FAILED",
                   "report": "读取账号文件失败（%s: %s）" % (
                       type(e).__name__, wb_redact.redact(e)),
                   "needs_attention": True}

    if mode != "doctor":
        ok, message, fields = _refresh_if_needed(item, session)
        if not ok:
            failure = str((fields or {}).get("failure") or "")
            if failure == "multi_device":
                error_code = "AUTH_MULTI_DEVICE"
            elif failure == "client_held":
                error_code = "AUTH_CLIENT_HELD"
            else:
                error_code = _refresh_error_code(failure)
            return 1, {"result": "AUTH_ERROR", "error_code": error_code,
                       "report": wb_redact.redact(message), "needs_attention": True}

    try:
        signin._start_budget(mode)
        code, out = signin.run_account(mode, session)

        # 服务端明确报 401 但本地 exp 尚未到时，先尝试一次 RT 续期并重试一次；
        # 若 RT 已被撤销（rejected）则直接提示重登，不重放旧 RT。
        if (mode != "doctor" and not item.get("external")
                and code != 0 and _out_http_code(out) == 401
                and signin._budget_left() > 10):
            account = session.get("account") if isinstance(session.get("account"), dict) else {}
            uid = str(item.get("uid") or account.get("uid") or "")
            holders = wb_local.running_client_holders(uid, include_recent=True)
            multi_device = bool(item.get("multi_device"))
            if holders or multi_device:
                # 在线客户端持有该号 / 多设备账号：只同步本机换新的 token 重试一次，不动 RT
                old_at = str((session.get("auth") or {}).get("accessToken") or "")
                adopt_ok, adopt_err = _adopt_local_tokens(item, session)
                new_at = str((session.get("auth") or {}).get("accessToken") or "")
                if adopt_ok and new_at and new_at != old_at:
                    signin._start_budget(mode)
                    return signin.run_account(mode, session)
                out = dict(out)
                if multi_device and not holders:
                    held = "该账号已标记为多设备账号，脚本未主动刷新 RT，请在其他设备续期后再试"
                    error_code = "AUTH_MULTI_DEVICE"
                else:
                    names = wb_local.holders_label(holders)
                    held = (
                        "该账号正由本机客户端（%s）在线持有，脚本未主动刷新 RT，"
                        "请稍后待客户端自动续期后重试" % names)
                    error_code = "AUTH_CLIENT_HELD"
                out["report"] = (
                    "%s；%s" % (out.get("report") or "HTTP 401", held)) if adopt_ok else (
                    "%s；同步本机客户端最新令牌失败（%s），脚本未主动刷新 RT" % (
                        out.get("report") or "HTTP 401", wb_redact.redact(adopt_err)))
                out["error_code"] = error_code
                wb_events.record("http_401_held", uid=uid, account=item.get("file"),
                                 error_code=error_code, detail=held,
                                 mode=mode)
                return 1, out

            auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
            preflight_ok, preflight_err = wb_local.preflight_token_write(uid)
            if not preflight_ok:
                out = dict(out)
                out["report"] = "%s；本机登录文件凭据无法加密回写（%s），已跳过自动续期" % (
                    out.get("report") or "HTTP 401", wb_redact.redact(preflight_err))
                out["error_code"] = "AUTH_LOCAL_WRITE_UNAVAILABLE"
                wb_events.record("http_401_preflight_failed", uid=uid,
                                 account=item.get("file"),
                                 detail=preflight_err, mode=mode)
                return 1, out
            ok, message, fields = wb_tencent.refresh_token(
                auth,
                uid=str(account.get("uid") or ""),
                enterprise_id=str(account.get("enterpriseId") or ""),
                device_token=str(session.get("device_token") or ""),
                account_path=str(item.get("path") or "") or None,
                persist=lambda f: _persist_refresh_fields(item, session, f),
            )
            if ok:
                signin._start_budget(mode)
                code, out = signin.run_account(mode, session)
            elif fields.get("failure") == "rejected":
                wb_events.record("http_401_refresh_rejected", uid=uid,
                                 account=item.get("file"), detail=message, mode=mode)
                return 1, {
                    "result": "AUTH_ERROR", "error_code": "AUTH_REVOKED",
                    "report": "登录凭证已被服务端撤销或失效，请重新扫码登录",
                    "needs_attention": True,
                }
            elif fields.get("failure") == "restricted":
                wb_events.record("http_401_refresh_restricted", uid=uid,
                                 account=item.get("file"), detail=message, mode=mode)
                return 1, {
                    "result": "FORBIDDEN", "http": 403, "error_code": "AUTH_RESTRICTED",
                    "report": wb_redact.redact(message), "needs_attention": True,
                }
            else:
                wb_events.record("http_401_refresh_failed", uid=uid,
                                 account=item.get("file"),
                                 failure=str(fields.get("failure") or ""),
                                 detail=message, mode=mode)
        return code, out
    except signin.AuthError as e:
        out = e.output()
        out.setdefault("error_code", "AUTH_%s" % (e.reason or "ERROR"))
        return 1, out
    except Exception as e:  # noqa: BLE001
        return 1, {"result": "ERROR", "error_code": "INTERNAL_ERROR",
                   "report": "脚本运行异常（%s: %s）" % (
                       type(e).__name__, wb_redact.redact(e)),
                   "needs_attention": True}


def _fallback_account():
    """本地账号目录为空时，回退到桌面端单个登录态。"""
    path, looked_in = signin.find_auth_file()
    if not path or not os.path.exists(path):
        return None, looked_in
    return {
        "file": path,
        "path": path,
        "uid": "",
        "nickname": "本机桌面端",
        "domain": "",
        "skip_tasks": False,
        "external": True,
        "error": "",
    }, looked_in


def _result_icon(code, out):
    result = str((out or {}).get("result") or "")
    if result == "SKIPPED":
        return "⏭️"
    if code == 0:
        return "✅"
    return "❌"


def _emit(on_event, event):
    if not on_event:
        return
    try:
        on_event(event)
    except Exception:  # noqa: BLE001
        pass


def _run_accounts(mode, accounts_dir, stream=None, on_event=None):
    """逐账号执行，返回 (退出码, 汇总 dict)；on_event 用于窗口实时进度。"""
    listed = wb_accounts.list_accounts(accounts_dir)
    results = []

    if listed:
        entries = listed
    else:
        fallback, looked_in = _fallback_account()
        if fallback is None:
            out = {
                "result": "NO_AUTH",
                "msg": "未找到可用账号",
                "report": ("未找到 WorkBuddy 登录凭据。请先用「添加账号」登录；"
                           "或在本机登录 WorkBuddy 桌面端。已检查：%s")
                          % "；".join(looked_in or []),
            }
            if stream:
                print("❌ %s" % out["report"], file=stream, flush=True)
            _emit(on_event, {
                "type": "done", "code": 2, "result": "NO_AUTH",
                "msg": out["msg"], "report": out["report"], "summary": "",
                "total": 0, "succeeded": 0, "skipped": 0, "failed": 0,
            })
            return 2, out
        entries = [fallback]

    total = len(entries)
    _emit(on_event, {
        "type": "plan",
        "mode": mode,
        "entries": [{
            "index": index,
            "name": _display_name(item),
            "uid": str(item.get("uid") or ""),
            "skip": bool(item.get("skip_tasks")),
        } for index, item in enumerate(entries, 1)],
    })

    for index, item in enumerate(entries, 1):
        name = _display_name(item)
        _emit(on_event, {"type": "account_start", "index": index,
                         "total": total, "name": name})
        if item.get("skip_tasks"):
            code, out = 0, {"result": "SKIPPED",
                            "report": "已按账号设置跳过定时任务"}
        else:
            lock_token = None
            locked_path = ""
            if item.get("path") and not item.get("external"):
                locked_path = str(item["path"])
                lock_token = wb_accounts.acquire_run_lock(locked_path)
            if lock_token == "":
                code, out = 0, {"result": "SKIPPED", "error_code": "ACCOUNT_BUSY",
                                "report": "另一个任务正在处理该账号，本次跳过"}
            else:
                if stream:
                    print("[%d/%d] %s：开始执行..." % (index, total, name),
                          file=stream, flush=True)
                try:
                    code, out = _execute_account(mode, item)
                finally:
                    if lock_token:
                        wb_accounts.release_run_lock(locked_path, lock_token)
        results.append({"item": item, "code": code, "out": out})
        if stream:
            print("[%d/%d] %s %s：%s" % (
                index, total, _result_icon(code, out), name, _out_text(out)),
                file=stream, flush=True)
        _emit(on_event, {
            "type": "account_done", "index": index, "total": total,
            "name": name, "code": code,
            "result": str((out or {}).get("result") or ""),
            "text": _out_text(out),
        })
        if index < total and not item.get("skip_tasks"):
            time.sleep(ACCOUNT_INTERVAL)

    lines = []
    for i, entry in enumerate(results, 1):
        item = entry["item"]
        lines.append("[%d/%d] %s %s：%s" % (
            i, len(results), _result_icon(entry["code"], entry["out"]),
            _display_name(item), _out_text(entry["out"])))

    failed = [entry for entry in results if entry["code"] != 0]
    skipped = [entry for entry in results
               if entry["code"] == 0
               and str(entry["out"].get("result") or "") == "SKIPPED"]
    succeeded = len(results) - len(failed) - len(skipped)
    if not results:
        result = "FAILED"
    elif not failed:
        result = "OK"
    elif len(failed) == len(results):
        result = "FAILED"
    else:
        result = "PARTIAL"

    summary = "共 %d 个账号：成功 %d / 跳过 %d / 失败 %d" % (
        len(results), succeeded, len(skipped), len(failed))
    msg = "多账号运行完成：成功 %d / 跳过 %d / 失败 %d" % (
        succeeded, len(skipped), len(failed))
    report = "\n".join(lines + ([summary] if lines else []))
    if stream:
        print("", file=stream, flush=True)
        print(summary, file=stream, flush=True)
    code = 0 if not failed else 1
    _emit(on_event, {
        "type": "done", "code": code, "result": result,
        "msg": msg, "report": report, "summary": summary,
        "total": len(results), "succeeded": succeeded,
        "skipped": len(skipped), "failed": len(failed),
    })
    return code, {"result": result, "msg": msg, "report": report}


def _list_accounts(accounts_dir, stream):
    listed = wb_accounts.list_accounts(accounts_dir)
    if not listed:
        print("本地还没有账号。请把运行模式改为「添加账号」登录。", file=stream, flush=True)
        return 0, {"result": "OK", "msg": "本地还没有账号", "report": "本地还没有账号"}
    lines = []
    for i, item in enumerate(listed, 1):
        exp = item.get("expires_at") or 0
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)) if exp else "未知"
        extra = "｜%s" % item["error"] if item.get("error") else ""
        line = "[%d] %s  uid=%s  到期=%s%s" % (
            i, _display_name(item), item.get("uid") or "-", when, extra)
        lines.append(line)
        print(line, file=stream, flush=True)
    return 0, {"result": "OK", "msg": "共 %d 个账号" % len(listed),
               "report": "\n".join(lines)}


def _run_login(accounts_dir, stream):
    try:
        info = wb_tencent.start_login()
    except wb_tencent.TencentError as e:
        print("❌ %s" % e, file=stream, flush=True)
        return 2, {"result": "ERROR", "report": str(e), "needs_attention": True}

    url = info.get("authUrl") or ""
    print("请打开下面的链接完成登录（支持扫码或手机号）：", file=stream, flush=True)
    print(url, file=stream, flush=True)
    try:
        webbrowser.open(url)
    except Exception:  # noqa: BLE001
        pass
    print("登录完成后会自动保存账号，请勿关闭本窗口。", file=stream, flush=True)

    state = info["state"]
    deadline = time.time() + LOGIN_TIMEOUT
    last_status = ""
    while time.time() < deadline:
        time.sleep(2)
        try:
            result = wb_tencent.poll_login(state)
        except wb_tencent.TencentError as e:
            if last_status != "network":
                print("⚠️ 轮询失败，继续重试：%s" % e, file=stream, flush=True)
                last_status = "network"
            continue
        status = result.get("status")
        if status == "ready":
            try:
                filename, existed = wb_accounts.save_account(result, accounts_dir)
            except Exception as e:  # noqa: BLE001
                message = "账号已授权，但写入账号文件失败（%s: %s）" % (
                    type(e).__name__, e)
                print("❌ %s" % message, file=stream, flush=True)
                return 2, {"result": "ERROR", "report": message, "needs_attention": True}
            wb_tencent.drop_state(state)
            action = "更新" if existed else "添加"
            name = result.get("nickname") or str(result.get("uid"))[:8]
            message = "%s账号成功：%s（%s）" % (action, name, filename)
            print("✅ %s" % message, file=stream, flush=True)
            return 0, {"result": "OK", "msg": message, "report": message}
        if status == "expired":
            message = "授权链接已过期，请重新选择「添加账号」"
            print("❌ %s" % message, file=stream, flush=True)
            return 2, {"result": "ERROR", "report": message, "needs_attention": True}
        if status == "invalid":
            message = "登录状态已失效，请重新选择「添加账号」"
            print("❌ %s" % message, file=stream, flush=True)
            return 2, {"result": "ERROR", "report": message, "needs_attention": True}
        if last_status != "waiting":
            print("等待授权中...", file=stream, flush=True)
            last_status = "waiting"

    message = "登录超时（%d 秒），请重新选择「添加账号」" % LOGIN_TIMEOUT
    print("❌ %s" % message, file=stream, flush=True)
    return 2, {"result": "ERROR", "report": message, "needs_attention": True}


def main():
    with open(sys.argv[1], encoding="utf-8") as f:
        payload = json.load(f)
    env = payload.get("environment") or {}
    params = payload.get("params") or {}

    mode = str(params.get("mode", "auto"))
    budget = _as_int(params.get("budget_seconds", 0))
    accounts_dir = str(params.get("accounts_dir", "")).strip()
    if not accounts_dir:
        accounts_dir = wb_accounts.default_auth_dir()
    auth_file = str(params.get("auth_file", "")).strip()

    if budget > 0:
        os.environ["WORKBUDDY_BUDGET_SECONDS"] = str(budget)
    if auth_file:
        os.environ["WORKBUDDY_AUTH_FILE"] = auth_file

    invoke_mode = env.get("invoke_mode")
    manual = invoke_mode == "manual"
    if invoke_mode == "scheduled":
        os.environ["WORKBUDDY_PROGRESS"] = "1"
        _print_banner(sys.stderr)

    if manual:
        import webui
        code, message = webui.open_window(env, accounts_dir, _run_accounts)
        if message:
            print("❌ %s" % message, file=sys.stderr, flush=True)
            _notify(env, "error", "WorkBuddy 窗口启动失败：%s" % message)
        return code

    if mode not in KNOWN_MODES:
        code = 2
        out = {"result": "ERROR",
               "report": "未知运行模式：%s（可用：%s）" % (mode, " / ".join(KNOWN_MODES)),
               "needs_attention": True}
        if invoke_mode == "node" or (invoke_mode == "scheduled" and env.get("output_json")):
            _write_envelope(env, code, out)
        else:
            print(out["report"], file=sys.stderr, flush=True)
        if invoke_mode == "scheduled":
            _notify(env, "error", out["report"])
        return code

    if mode in ("login", "accounts") and invoke_mode in ("node", "scheduled"):
        code = 2
        out = {"result": "ERROR",
               "report": "「%s」只能在手动运行时使用" % (
                   "添加账号" if mode == "login" else "查看账号"),
               "needs_attention": True}
        _write_envelope(env, code, out)
        if invoke_mode == "scheduled":
            _notify(env, "error", out["report"])
        return code

    if mode == "login":
        code, out = _run_login(accounts_dir, sys.stdout)
    elif mode == "accounts":
        code, out = _list_accounts(accounts_dir, sys.stdout)
    else:
        stream = sys.stderr if invoke_mode == "scheduled" else None
        if stream:
            print("账号目录：%s" % accounts_dir, file=stream, flush=True)
        code, out = _run_accounts(mode, accounts_dir, stream)

    if invoke_mode == "node":
        _write_envelope(env, code, out)
        return code
    if invoke_mode == "scheduled":
        if env.get("output_json"):
            _write_envelope(env, code, out)
        _notify(env, "success" if code == 0 else "error",
                out.get("msg") or out.get("report") or "WorkBuddy 签到完成")
        return code

    return code


if __name__ == "__main__":
    sys.exit(main())
