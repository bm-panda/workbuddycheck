"""WorkBuddy 多账号管理窗口。

本地起一个只监听 127.0.0.1 的 HTTP 服务，页面交给 htmlinvoke 加载：
账号列表、登录、运行签到都在同一个窗口里完成。

作者：88lin
协议：MIT
"""

import json
import os
import secrets
import shutil
import subprocess
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

import signin
import wb_accounts
import wb_local
import wb_shared
import wb_tencent

HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(HERE)
UI_DIR = os.path.join(PROJECT_DIR, "ui")
WINDOW_TITLE = "WorkBuddy多账号管理面板"
WINDOW_ICON = os.path.join(PROJECT_DIR, "imgs", "workbuddy.png")
# 窗口尺寸只在这里定义一次；页面用 100% 撑满，不写死像素宽高。
WINDOW_WIDTH = 940
WINDOW_HEIGHT = 680

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

RUN_MODES = ("auto", "growth", "claim", "all", "status", "doctor")
CREDIT_CACHE_OK = 60
CREDIT_CACHE_FAIL = 15


def _credit_ttl(result):
    return CREDIT_CACHE_OK if result.get("ok") else CREDIT_CACHE_FAIL


def _idle_run():
    return {
        "status": "idle",
        "mode": "",
        "started_at": 0,
        "finished_at": 0,
        "items": [],
        "code": None,
        "result": "",
        "msg": "",
        "summary": "",
        "report": "",
        "error": "",
        "total": 0,
        "succeeded": 0,
        "skipped": 0,
        "failed": 0,
    }


def _credit_error_result(message, kind="unknown", status=0, code=0, detail=""):
    try:
        status_int = int(status or 0)
    except (TypeError, ValueError):
        status_int = 0
    try:
        code_int = int(code or 0)
    except (TypeError, ValueError):
        code_int = 0
    return {
        "ok": False,
        "credits": None,
        "unlimited": False,
        "expired": False,
        "message": str(message),
        "error_kind": str(kind or "unknown"),
        "http_status": status_int,
        "code": code_int,
        "auth_suspect": False,
        "detail": str(detail or ""),
        "expiring_at": 0,
        "expiring_credits": 0,
        "expiry_known": False,
    }


class UISession(object):
    """窗口会话：账号、登录与运行状态都只存在内存里。"""

    def __init__(self, accounts_dir, run_accounts):
        self.accounts_dir = accounts_dir
        self.run_accounts = run_accounts
        self.token = secrets.token_urlsafe(24)
        self.state_lock = threading.Lock()
        self.login_lock = threading.Lock()
        self.run_lock = threading.Lock()
        self.credits_lock = threading.Lock()
        self.local_lock = threading.Lock()
        self.credits_cache = {}
        self.credits_generation = 0
        self.auth_failures = {}
        self.login = None
        self.run = _idle_run()
        self.run_thread = None

    def _has_fallback(self):
        try:
            path, _ = signin.find_auth_file()
            return bool(path and os.path.exists(path))
        except Exception:  # noqa: BLE001
            return False

    def accounts_snapshot(self):
        accounts = []
        for item in wb_accounts.list_accounts(self.accounts_dir):
            accounts.append({
                "file": str(item.get("file") or ""),
                "uid": str(item.get("uid") or ""),
                "nickname": str(item.get("nickname") or ""),
                "expires_at": int(item.get("expires_at") or 0),
                "realm": str(item.get("realm") or ""),
                "skip_tasks": bool(item.get("skip_tasks")),
                "error": str(item.get("error") or ""),
            })
        return {
            "accounts": accounts,
            "has_fallback": self._has_fallback(),
            "accounts_dir": self.accounts_dir,
        }

    def invalidate_credits(self, filename=None):
        with self.credits_lock:
            self.credits_generation += 1
            if filename:
                self.credits_cache.pop(str(filename), None)
            else:
                self.credits_cache.clear()

    def _note_auth_failure(self, uid):
        uid = str(uid or "")
        if not uid:
            return 1
        now = time.time()
        with self.credits_lock:
            rec = self.auth_failures.get(uid) or {"n": 0, "at": now}
            if now - rec["at"] > 7 * 86400:
                rec = {"n": 0, "at": now}
            rec["n"] = min(int(rec["n"]) + 1, 99)
            self.auth_failures[uid] = rec
            return rec["n"]

    def _clear_auth_failure(self, uid):
        with self.credits_lock:
            self.auth_failures.pop(str(uid or ""), None)

    @staticmethod
    def _exact_401(result):
        try:
            status = int(result.get("http_status") or 0)
            code = int(result.get("code") or 0)
        except (TypeError, ValueError):
            return False
        return status == 401 or code == 401

    @staticmethod
    def _locally_expired(session):
        auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
        try:
            exp = int(auth.get("expiresAt") or 0)
        except (TypeError, ValueError):
            exp = 0
        if exp > 10 ** 12:
            exp //= 1000
        return exp > 0 and time.time() >= exp

    def _credit_for(self, item):
        result = self._fetch_credit_with_auth(item)
        result = dict(result)
        # 附带免费模型额度与重置时间（只读进度接口，不发聊天、不主动刷新 token）。
        # 已确认需重登的账号不额外请求额度接口。
        if result.get("expired") and result.get("error_kind") == "auth":
            result["model_quotas"] = []
            result["model_quota_ok"] = False
            return result
        try:
            fresh = signin.load_session_retry(item["path"])
            quota = wb_tencent.fetch_model_quotas(fresh)
            result["model_quotas"] = quota.get("items") or []
            result["model_quota_ok"] = bool(quota.get("ok"))
        except Exception:  # noqa: BLE001
            result["model_quotas"] = []
            result["model_quota_ok"] = False
        return result

    def _fetch_credit_with_auth(self, item):
        try:
            session = signin.load_session_retry(item["path"])
        except Exception as e:  # noqa: BLE001
            return _credit_error_result(
                "账号文件无法读取（%s: %s）" % (type(e).__name__, e),
                kind="local")
        account = session.get("account") if isinstance(session.get("account"), dict) else {}
        uid = str(account.get("uid") or "")
        result = wb_tencent.fetch_credits(session)
        if result.get("ok") or result.get("unlimited"):
            self._clear_auth_failure(uid)
            return result
        if result.get("auth_suspect"):
            result = self._retry_credit_after_refresh(item, session, result)
            if result.get("ok"):
                self._clear_auth_failure(uid)
                return result
            definitive = bool(result.pop("auth_definitive", False))
            if definitive:
                self._clear_auth_failure(uid)
                return result
            if self._locally_expired(session) and result.get("error_kind") in (
                    "network", "rate_limit", "server", "http", "busy"):
                result = dict(result)
                result["expired"] = False
                result["error_kind"] = "expired"
                result["message"] = "本地令牌已过期且续期暂不可用：%s" % (
                    result.get("message") or "")
                return result
            if self._exact_401(result):
                n = self._note_auth_failure(uid)
                result = dict(result)
                if n >= 2:
                    result["expired"] = True
                    result["error_kind"] = "auth"
                    result["message"] = "%s（连续 %d 次 401）" % (
                        result.get("message") or "登录状态已失效", n)
                else:
                    result["expired"] = False
                    result["error_kind"] = "auth_pending"
                    result["message"] = "%s（等待再次确认）" % (
                        result.get("message") or "积分查询返回 401")
            return result
        if result.get("expired") and result.get("error_kind") == "auth":
            # 已确认的会话撤销/12153（不经 auth_suspect 重试）：直接给出需重登结论
            self._clear_auth_failure(uid)
        return result

    def _retry_credit_after_refresh(self, item, session, first_result):
        """精确 401 时先用 refreshToken 续期一次并重试；续期失败再区分原因。

        若账号正登在运行中的本机客户端里：不调用 refresh_token 顶客户端 RT，
        只同步客户端已换新的 token 重查一次。
        """
        auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
        account = session.get("account") if isinstance(session.get("account"), dict) else {}
        uid = str(account.get("uid") or "")
        holders = wb_local.running_client_holders(uid)
        if holders:
            names = "、".join(sorted({str(h["name"]) for h in holders}))
            try:
                wb_local.sync_account_from_local(uid, self.accounts_dir)
                new_session = signin.load_session_retry(item["path"])
            except Exception as e:  # noqa: BLE001
                result = _credit_error_result(
                    "该账号正由本机客户端（%s）在线持有，同步最新令牌失败（%s），未主动刷新 RT；请稍后重试"
                    % (names, e), kind="gateway", status=0)
                result["auth_definitive"] = True
                return result
            new_auth = new_session.get("auth") if isinstance(new_session.get("auth"), dict) else {}
            new_at = str(new_auth.get("accessToken") or "")
            old_at = str(auth.get("accessToken") or "")
            if new_at and new_at != old_at:
                retry = wb_tencent.fetch_credits(new_session)
                if retry.get("ok") or retry.get("unlimited"):
                    self._clear_auth_failure(uid)
                    return retry
            result = _credit_error_result(
                "该账号正由本机客户端（%s）在线持有，脚本未主动刷新 RT；请稍后刷新重试" % names,
                kind="gateway", status=0)
            result["auth_definitive"] = True
            return result
        ok, message, fields = wb_tencent.refresh_token(
            auth,
            uid=uid,
            enterprise_id=str(account.get("enterpriseId") or ""),
            device_token=str(session.get("device_token") or ""),
            account_path=str(item.get("path") or "") or None,
        )
        fields = fields if isinstance(fields, dict) else {}
        if not ok:
            failure = str(fields.get("failure") or "")
            if failure == "restricted":
                result = _credit_error_result(
                    message or "账号访问受限（安全策略/风控），请在官方客户端核实",
                    kind="permission", status=fields.get("status") or 403,
                    code=fields.get("code") or 0)
                result["auth_definitive"] = True
                return result
            if failure in ("network", "rate_limited", "server", "http",
                           "busy", "invalid_response"):
                kind = {
                    "network": "network",
                    "rate_limited": "rate_limit",
                    "server": "server",
                    "http": "http",
                    "busy": "busy",
                    "invalid_response": "http",
                }.get(failure, "unknown")
                result = _credit_error_result(
                    "令牌续期失败：%s" % message, kind=kind,
                    status=first_result.get("http_status") or fields.get("status") or 0,
                    code=fields.get("code") or 0)
                result["auth_definitive"] = False
                return result
            result = dict(first_result)
            result.update({
                "ok": False,
                "credits": None,
                "unlimited": False,
                "expired": True,
                "error_kind": "auth",
                "auth_suspect": False,
                "auth_definitive": True,
                "message": "%s；自动续期失败：%s" % (
                    str(first_result.get("message") or "登录状态已失效"), message),
            })
            return result

        self._clear_auth_failure(uid)
        new_session = dict(session)
        new_auth = dict(auth)
        if fields.get("access_token"):
            new_auth["accessToken"] = fields["access_token"]
        if fields.get("refresh_token"):
            new_auth["refreshToken"] = fields["refresh_token"]
        if fields.get("expires_at"):
            new_auth["expiresAt"] = fields["expires_at"]
        if fields.get("domain"):
            new_auth["domain"] = fields["domain"]
        new_session["auth"] = new_auth
        try:
            wb_accounts.update_tokens(item["file"], fields, self.accounts_dir)
        except Exception as e:  # noqa: BLE001
            return _credit_error_result(
                "令牌续期成功但写入账号文件失败（%s: %s）" % (
                    type(e).__name__, e), kind="local")
        retry = wb_tencent.fetch_credits(new_session)
        if not retry.get("ok") and not retry.get("unlimited"):
            retry = dict(retry)
            if self._exact_401(retry):
                retry["auth_definitive"] = True
                retry["message"] = "%s（已自动续期并重试）" % (
                    retry.get("message") or "登录状态已失效")
        return retry

    def credits_snapshot(self, force=False):
        items = wb_accounts.list_accounts(self.accounts_dir)
        credits = {}
        tasks = []
        now = time.time()
        with self.credits_lock:
            generation = self.credits_generation
            for item in items:
                filename = str(item.get("file") or "")
                if not filename:
                    continue
                if item.get("error"):
                    result = _credit_error_result(
                        str(item.get("error") or "账号文件异常"), kind="local")
                    result["checked_at"] = int(now)
                    credits[filename] = result
                    continue
                cached = None if force else self.credits_cache.get(filename)
                if cached:
                    ts, result = cached
                    if now - ts <= _credit_ttl(result):
                        credits[filename] = dict(result)
                        continue
                    self.credits_cache.pop(filename, None)
                tasks.append(item)

        if tasks:
            workers = min(4, len(tasks))
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(self._credit_for, item): item
                    for item in tasks
                }
                for future in as_completed(futures):
                    item = futures[future]
                    filename = str(item.get("file") or "")
                    try:
                        result = future.result()
                    except Exception as e:  # noqa: BLE001
                        result = _credit_error_result(
                            "积分查询异常（%s: %s）" % (type(e).__name__, e),
                            kind="unknown")
                    result = dict(result)
                    result["checked_at"] = int(time.time())
                    credits[filename] = result
                    with self.credits_lock:
                        if self.credits_generation == generation:
                            self.credits_cache[filename] = (time.time(), result)

        return {"credits": credits, "at": int(time.time())}

    def local_snapshot(self):
        with self.local_lock:
            return {
                "targets": wb_local.snapshot(self.accounts_dir),
                "shared": wb_shared.summary(),
            }

    def _ensure_idle(self, message):
        with self.run_lock:
            if self.run.get("status") == "running":
                raise RuntimeError(message)

    def local_switch(self, target, filename, restart=True):
        self._ensure_idle("正在执行签到，请等待完成后再切换本机账号")
        with self.local_lock:
            result = wb_local.switch(
                str(target or ""), str(filename or ""),
                self.accounts_dir, restart=bool(restart))
        self.invalidate_credits()
        return result

    def local_restore(self, target):
        self._ensure_idle("正在执行签到，请等待完成后再回滚本机账号")
        with self.local_lock:
            result = wb_local.restore(str(target or ""), self.accounts_dir)
        self.invalidate_credits()
        return result

    def local_import(self, target):
        self._ensure_idle("正在执行签到，请等待完成后再导入本机账号")
        with self.local_lock:
            filename, existed = wb_local.import_local(
                str(target or ""), self.accounts_dir)
        self.invalidate_credits(filename)
        return {"ok": True, "file": filename, "existed": existed,
                "message": ("已更新本机账号：%s" if existed else "已导入本机账号：%s")
                           % filename}

    def delete_account(self, filename):
        with self.run_lock:
            if self.run.get("status") == "running":
                raise RuntimeError("正在执行签到，请等待完成后再删除账号")
        result = wb_accounts.delete_account(str(filename), self.accounts_dir)
        self.invalidate_credits(str(filename))
        return result

    def login_start(self):
        with self.login_lock:
            info = wb_tencent.start_login()
            state = str(info.get("state") or "")
            auth_url = str(info.get("authUrl") or "")
            if not state or not auth_url:
                raise wb_tencent.TencentError("授权响应缺少 state / authUrl")
            with self.state_lock:
                old = self.login
                self.login = {"state": state, "auth_url": auth_url}
            if old and old.get("state") and old["state"] != state:
                wb_tencent.drop_state(old["state"])
            try:
                opened = bool(webbrowser.open(auth_url))
            except Exception:  # noqa: BLE001
                opened = False
            return {
                "state": state,
                "authUrl": auth_url,
                "opened": opened,
            }

    def login_poll(self, state):
        state = str(state or "")
        with self.login_lock:
            with self.state_lock:
                current = self.login
                if not current or current.get("state") != state:
                    return {"status": "invalid"}
            try:
                result = wb_tencent.poll_login(state)
            except wb_tencent.TencentError as e:
                return {"status": "waiting", "warning": str(e)}
            except Exception as e:  # noqa: BLE001
                return {"status": "error",
                        "message": "查询授权状态失败（%s: %s）" % (type(e).__name__, e)}

            status = result.get("status")
            if status == "waiting":
                return {"status": "waiting"}
            if status in ("expired", "invalid"):
                with self.state_lock:
                    self.login = None
                if status == "invalid":
                    wb_tencent.drop_state(state)
                return {"status": status}
            if status != "ready":
                return {"status": "waiting"}

            try:
                filename, existed = wb_accounts.save_account(result, self.accounts_dir)
            except Exception as e:  # noqa: BLE001
                return {
                    "status": "error",
                    "message": "账号已授权，但写入账号文件失败（%s: %s）" % (
                        type(e).__name__, e),
                }

            wb_tencent.drop_state(state)
            self.invalidate_credits(filename)
            with self.state_lock:
                self.login = None
            name = result.get("nickname") or str(result.get("uid") or "")[:8]
            action = "更新" if existed else "添加"
            return {
                "status": "ready",
                "created": not existed,
                "updated": existed,
                "account": {
                    "uid": str(result.get("uid") or ""),
                    "nickname": str(result.get("nickname") or ""),
                    "realm": str(result.get("realm") or "cn"),
                },
                "message": "%s账号成功：%s（%s）" % (action, name, filename),
            }

    def login_cancel(self, state=""):
        state = str(state or "")
        with self.login_lock:
            with self.state_lock:
                current = self.login
                if current and (not state or current.get("state") == state):
                    wb_tencent.drop_state(current.get("state") or "")
                    self.login = None

    def login_open(self, state=""):
        state = str(state or "")
        with self.state_lock:
            current = self.login
            url = ""
            if current and (not state or current.get("state") == state):
                url = str(current.get("auth_url") or "")
        if not url:
            return False
        try:
            return bool(webbrowser.open(url))
        except Exception:  # noqa: BLE001
            return False

    def _item_locked(self, index):
        try:
            index = int(index)
        except (TypeError, ValueError):
            return None
        for item in self.run.get("items") or []:
            if item.get("index") == index:
                return item
        return None

    def _run_snapshot_locked(self):
        snapshot = dict(self.run)
        snapshot["items"] = [dict(item) for item in self.run.get("items") or []]
        return snapshot

    def _on_run_event(self, event):
        if not isinstance(event, dict):
            return
        with self.run_lock:
            event_type = event.get("type")
            if event_type == "plan":
                self.run["mode"] = str(event.get("mode") or self.run.get("mode") or "")
                self.run["items"] = [{
                    "index": int(entry.get("index") or i + 1),
                    "name": str(entry.get("name") or ""),
                    "uid": str(entry.get("uid") or ""),
                    "skip": bool(entry.get("skip")),
                    "status": "pending",
                    "code": None,
                    "result": "",
                    "text": "",
                } for i, entry in enumerate(event.get("entries") or [])]
                self.run["total"] = len(self.run["items"])
            elif event_type == "account_start":
                item = self._item_locked(event.get("index"))
                if item is not None:
                    item["status"] = "running"
            elif event_type == "account_done":
                item = self._item_locked(event.get("index"))
                if item is not None:
                    item["code"] = event.get("code")
                    item["result"] = str(event.get("result") or "")
                    item["text"] = str(event.get("text") or "")
                    if item["result"] == "SKIPPED":
                        item["status"] = "skipped"
                    elif event.get("code") == 0:
                        item["status"] = "ok"
                    else:
                        item["status"] = "fail"
            elif event_type == "done":
                self.run["status"] = "done"
                self.run["finished_at"] = time.time()
                for key in ("code", "result", "msg", "summary", "report"):
                    if key in event:
                        self.run[key] = event.get(key)
                for key in ("total", "succeeded", "skipped", "failed"):
                    if key in event:
                        self.run[key] = event.get(key)

    def _run_worker(self, mode):
        try:
            self.run_accounts(mode, self.accounts_dir, on_event=self._on_run_event)
        except Exception as e:  # noqa: BLE001
            with self.run_lock:
                self.run["status"] = "done"
                self.run["finished_at"] = time.time()
                self.run["code"] = 2
                self.run["result"] = "ERROR"
                self.run["error"] = "脚本运行异常（%s: %s）" % (type(e).__name__, e)
                self.run["msg"] = self.run["error"]
        finally:
            self.invalidate_credits()
            with self.run_lock:
                if self.run.get("status") == "running":
                    self.run["status"] = "done"
                    self.run["finished_at"] = time.time()
                    self.run["code"] = 2
                    self.run["result"] = "ERROR"
                    self.run["error"] = "运行线程意外结束"
                    self.run["msg"] = self.run["error"]

    def run_start(self, mode):
        mode = str(mode or "")
        if mode not in RUN_MODES:
            raise ValueError("未知运行模式：%s" % mode)
        if not self.local_lock.acquire(blocking=False):
            raise RuntimeError("正在切换本机账号，请等待完成后再签到")
        self.local_lock.release()
        with self.run_lock:
            if self.run.get("status") == "running":
                raise RuntimeError("正在执行签到，请等待当前任务完成")
            self.run = _idle_run()
            self.run["status"] = "running"
            self.run["mode"] = mode
            self.run["started_at"] = time.time()
            snapshot = self._run_snapshot_locked()
        self.run_thread = threading.Thread(
            target=self._run_worker, args=(mode,), daemon=True)
        self.run_thread.start()
        return snapshot

    def run_status(self):
        with self.run_lock:
            return self._run_snapshot_locked()


class _Handler(BaseHTTPRequestHandler):
    server_version = "WorkBuddyUI/1.0"

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def log_message(self, *args):
        pass

    def _handle(self, method):
        try:
            parsed = urlsplit(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)

            if method == "GET" and path in self.server.assets:
                body, ctype = self.server.assets[path]
                self._send(200, ctype, body)
                return
            if method == "GET" and path == "/favicon.ico":
                self._send(204, "image/x-icon", b"")
                return
            if not path.startswith("/api/"):
                self._send(404, "text/plain; charset=utf-8", b"not found")
                return
            if not self._authorized(parsed, query):
                self._json(401, {"error": "unauthorized"})
                return

            session = self.server.session
            if method == "GET":
                if path == "/api/accounts":
                    self._json(200, session.accounts_snapshot())
                elif path == "/api/accounts/credits":
                    force = (query.get("force") or [""])[0] in (
                        "1", "true", "yes")
                    self._json(200, session.credits_snapshot(force=force))
                elif path == "/api/login/poll":
                    state = (query.get("state") or [""])[0]
                    self._json(200, session.login_poll(state))
                elif path == "/api/local/targets":
                    self._json(200, session.local_snapshot())
                elif path == "/api/run/status":
                    self._json(200, session.run_status())
                else:
                    self._json(404, {"error": "not found"})
                return

            try:
                body = self._read_json()
            except ValueError as e:
                self._json(400, {"error": str(e)})
                return

            if path == "/api/login/start":
                try:
                    self._json(200, session.login_start())
                except wb_tencent.TencentError as e:
                    self._json(502, {"error": str(e)})
            elif path == "/api/login/cancel":
                session.login_cancel(str(body.get("state") or ""))
                self._json(200, {"ok": True})
            elif path == "/api/login/open":
                ok = session.login_open(str(body.get("state") or ""))
                if ok:
                    self._json(200, {"ok": True})
                else:
                    self._json(409, {"error": "当前没有可打开的授权链接"})
            elif path == "/api/accounts/delete":
                filename = str(body.get("file") or "")
                if not filename:
                    self._json(400, {"error": "缺少账号文件名"})
                    return
                try:
                    session.delete_account(filename)
                except RuntimeError as e:
                    self._json(409, {"error": str(e)})
                except wb_accounts.AccountError as e:
                    self._json(400, {"error": str(e)})
                else:
                    self._json(200, {"ok": True})
            elif path == "/api/local/switch":
                target = str(body.get("target") or "")
                filename = str(body.get("file") or "")
                if not target or not filename:
                    self._json(400, {"error": "缺少客户端或账号"})
                    return
                self._local_action(
                    lambda: session.local_switch(
                        target, filename, body.get("restart", True) is not False))
            elif path == "/api/local/restore":
                target = str(body.get("target") or "")
                if not target:
                    self._json(400, {"error": "缺少客户端"})
                    return
                self._local_action(lambda: session.local_restore(target))
            elif path == "/api/local/import":
                target = str(body.get("target") or "")
                if not target:
                    self._json(400, {"error": "缺少客户端"})
                    return
                self._local_action(lambda: session.local_import(target))
            elif path == "/api/run/start":
                try:
                    self._json(200, session.run_start(str(body.get("mode") or "")))
                except ValueError as e:
                    self._json(400, {"error": str(e)})
                except RuntimeError as e:
                    self._json(409, {"error": str(e)})
            else:
                self._json(404, {"error": "not found"})
        except Exception as e:  # noqa: BLE001
            try:
                self._json(500, {"error": "服务端异常（%s: %s）" % (
                    type(e).__name__, e)})
            except Exception:  # noqa: BLE001
                pass

    def _local_action(self, action):
        try:
            self._json(200, action())
        except wb_local.LocalError as e:
            self._json(400, {"error": str(e)})
        except wb_accounts.AccountError as e:
            self._json(400, {"error": str(e)})
        except wb_tencent.TencentError as e:
            self._json(502, {"error": str(e)})
        except RuntimeError as e:
            self._json(409, {"error": str(e)})
        except ValueError as e:
            self._json(400, {"error": str(e)})

    def _authorized(self, parsed, query):
        token = self.server.session.token
        header = self.headers.get("X-WB-Token") or ""
        if header and secrets.compare_digest(header, token):
            return True
        for value in query.get("token") or []:
            if secrets.compare_digest(str(value), token):
                return True
        return False

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise ValueError("请求体过大")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001
            raise ValueError("请求体不是合法 JSON")
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def _json(self, code, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(code, "application/json; charset=utf-8", body)

    def _send(self, code, ctype, body):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if body:
            self.wfile.write(body)


class LocalServer(object):
    """绑定 127.0.0.1:0，向 htmlinvoke 提供页面与 API。"""

    def __init__(self, session):
        self.session = session
        self.assets = {}
        for route, (filename, ctype) in STATIC_FILES.items():
            path = os.path.join(UI_DIR, filename)
            with open(path, "rb") as fh:
                self.assets[route] = (fh.read(), ctype)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.httpd.session = session
        self.httpd.assets = self.assets
        self.port = self.httpd.server_address[1]
        self.thread = None

    def start(self):
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return "http://127.0.0.1:%d/" % self.port

    def shutdown(self):
        try:
            self.httpd.shutdown()
        finally:
            self.httpd.server_close()


def _find_htmlinvoke(env):
    binaries = (env or {}).get("binaries")
    if isinstance(binaries, dict):
        values = []
        group = binaries.get("htmlinvoke")
        if isinstance(group, dict):
            values.extend(group.values())
        elif isinstance(group, str):
            values.append(group)
        for value in values:
            if isinstance(value, str) and value and os.path.exists(value):
                return value
    return shutil.which("htmlinvoke") or "htmlinvoke"


def open_window(env, accounts_dir, run_accounts):
    """打开管理窗口，返回 (退出码, 错误信息)。用户正常关窗视为成功。"""
    session = UISession(accounts_dir, run_accounts)
    server = LocalServer(session)
    base_url = server.start()
    page_url = base_url + "?token=" + quote(session.token, safe="")

    cmd = [_find_htmlinvoke(env), "open", "--wait", "--wait-timeout-ms", "0",
           "--title", WINDOW_TITLE,
           "--width", str(WINDOW_WIDTH), "--height", str(WINDOW_HEIGHT)]
    if os.path.isfile(WINDOW_ICON):
        cmd.extend(["--icon", WINDOW_ICON])
    if os.environ.get("WORKBUDDY_UI_DEVTOOLS") == "1":
        cmd.append("--devtools")
    cmd.append(page_url)

    try:
        proc = subprocess.run(
            cmd,
            input="",
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError:
        return 2, "未找到 htmlinvoke，请更新或重新安装脚本"
    except Exception as e:  # noqa: BLE001
        return 2, "启动窗口失败（%s: %s）" % (type(e).__name__, e)
    finally:
        server.shutdown()

    if proc.returncode in (0, 2):
        return 0, ""
    detail = (proc.stderr or proc.stdout or "").strip()
    if not detail:
        detail = "窗口异常退出（退出码 %s）" % proc.returncode
    return (proc.returncode or 1), detail