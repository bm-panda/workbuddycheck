"""腾讯 CodeBuddy 登录与 token 续期（国内版）。

仅移植 workbuddy-manager 多账号所需的最小协议：

  POST {chat_base}/v2/plugin/auth/state?platform=CLI    发起授权
  GET  {chat_base}/v2/plugin/auth/token?state=...       轮询 token
  GET  {chat_base}/v2/plugin/login/account?state=...    读取账号信息
  POST {chat_base}/v2/plugin/auth/token/refresh         续期（refreshToken 走请求头）

不包含代理、分组、风控暂停等管理端能力。
"""

import hashlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

CHAT_BASE = "https://copilot.tencent.com"
ORIGIN = "https://www.codebuddy.cn"
GLOBAL_ORIGIN = "https://www.workbuddy.ai"
CN_BILLING_BASE = "https://www.codebuddy.cn"
GLOBAL_BILLING_BASE = "https://www.workbuddy.ai"
CLIENT_VERSION = os.environ.get("WORKBUDDY_CLIENT_VERSION", "5.11.3")
REQUEST_TIMEOUT = 30
CREDIT_TIMEOUT = 10
STATE_TTL = 900
REFRESH_LOCK_TIMEOUT = 30
REFRESH_LOCK_STALE = 60
SESSION_DEAD_CODE = 12153

_pending = {}


class _RefreshFlight(object):
    """同 UID 刷新单飞票据：等待方复用首发结果。"""

    def __init__(self):
        self.done = threading.Event()
        self.result = None


_refresh_flights = {}
_refresh_flights_lock = threading.Lock()


def _device_headers_enabled():
    return os.environ.get("WORKBUDDY_DEVICE_HEADERS", "hub").strip().lower() != "off"


class TencentError(RuntimeError):
    """登录/续期过程中的可读错误。"""


def _ua():
    return "WorkBuddy/%s" % CLIENT_VERSION


def _fingerprint(uid):
    u = str(uid or "").strip()
    if not u:
        return {}

    def derive(purpose):
        return hashlib.sha256(("wb2a:%s:%s" % (purpose, u)).encode()).hexdigest()[:36]

    return {
        "X-Machine-ID": derive("machine"),
        "X-Session-ID": derive("session"),
    }


def _headers(token=None, uid=None, refresh_token="", enterprise_id="",
             device_token="", realm="cn"):
    global_realm = realm == "global"
    origin = GLOBAL_ORIGIN if global_realm else ORIGIN
    user_agent = ("WorkBuddy AI/%s" % CLIENT_VERSION) if global_realm else _ua()
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Language": "en-US" if global_realm else "zh-CN",
        "X-Requested-With": "XMLHttpRequest",
        "X-CodeBuddy-Request": "1",
        "User-Agent": user_agent,
        "Origin": origin,
        "Referer": origin + "/",
    }
    if token:
        headers["Authorization"] = "Bearer %s" % token
    if uid and _device_headers_enabled():
        headers.update(_fingerprint(uid))
    if uid:
        headers["X-User-Id"] = str(uid)
    if enterprise_id:
        headers["X-Enterprise-Id"] = str(enterprise_id)
        headers["X-Tenant-Id"] = str(enterprise_id)
    if device_token:
        headers["X-Device-Token"] = str(device_token)
    if refresh_token:
        headers["X-Refresh-Token"] = str(refresh_token)
        headers["X-Auth-Refresh-Source"] = "plugin"
    return headers


def _parse(raw):
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return {"raw": raw[:500]}


def _request(url, method="GET", headers=None, payload=None, timeout=REQUEST_TIMEOUT):
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, _parse(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        return e.code, _parse(e.read().decode("utf-8", "replace"))
    except urllib.error.URLError as e:
        raise TencentError("网络不可达：%s" % (e.reason,))
    except Exception as e:  # noqa: BLE001
        raise TencentError("请求失败：%s: %s" % (type(e).__name__, e))


def _envelope(status, body):
    if isinstance(body, dict) and "code" in body:
        try:
            code = int(body.get("code"))
        except (TypeError, ValueError):
            code = -1
        return code, body.get("data")
    return status, body


def start_login():
    """发起登录，返回 {'state': ..., 'authUrl': ...}。"""
    url = CHAT_BASE + "/v2/plugin/auth/state?" + urllib.parse.urlencode(
        {"platform": "CLI"})
    status, body = _request(url, "POST", _headers(), {})
    code, data = _envelope(status, body)
    if code != 0 or not isinstance(data, dict):
        raise TencentError("获取授权链接失败（code=%s）" % code)
    state = str(data.get("state") or "")
    auth_url = str(data.get("authUrl") or "")
    if not state or not auth_url:
        raise TencentError("授权响应里没有 state / authUrl")
    _pending[state] = time.time()
    return {"state": state, "authUrl": auth_url}


def drop_state(state):
    _pending.pop(state, None)


def poll_login(state):
    """轮询授权结果：waiting / expired / invalid / ready。"""
    created = _pending.get(state)
    if created is None:
        return {"status": "invalid"}
    if time.time() - created > STATE_TTL:
        drop_state(state)
        return {"status": "expired"}

    token_url = CHAT_BASE + "/v2/plugin/auth/token?" + urllib.parse.urlencode(
        {"state": state})
    status, body = _request(token_url, "GET", _headers())
    code, data = _envelope(status, body)
    if code != 0 or not isinstance(data, dict) or not data.get("accessToken"):
        return {"status": "waiting"}

    access_token = str(data.get("accessToken") or "")
    refresh_token = str(data.get("refreshToken") or "")
    domain = str(data.get("domain") or "")
    try:
        expires_in = int(data.get("expiresIn") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600

    account_url = CHAT_BASE + "/v2/plugin/login/account?" + urllib.parse.urlencode(
        {"state": state})
    acct_status, acct_body = _request(
        account_url, "GET", _headers(access_token))
    _, acct = _envelope(acct_status, acct_body)
    acct = acct if isinstance(acct, dict) else {}
    uid = str(acct.get("uid") or "")
    if not uid:
        return {"status": "waiting"}

    return {
        "status": "ready",
        "uid": uid,
        "nickname": str(acct.get("nickname") or ""),
        "enterprise_id": str(acct.get("enterpriseId") or ""),
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(time.time()) + expires_in,
        "domain": domain,
        "realm": "global" if (domain == "workbuddy.ai" or domain.endswith(".workbuddy.ai")) else "cn",
    }


def _apply_refresh_fields(auth, fields):
    mapping = {
        "access_token": "accessToken",
        "refresh_token": "refreshToken",
        "expires_at": "expiresAt",
        "domain": "domain",
    }
    if not isinstance(auth, dict) or not isinstance(fields, dict):
        return
    for key, value in fields.items():
        if key in mapping:
            auth[mapping[key]] = value


def _refresh_lock_path(account_path):
    return "%s.refresh.lock" % account_path


def _acquire_refresh_lock(account_path):
    path = _refresh_lock_path(account_path)
    token = "%s:%s" % (os.getpid(), uuid.uuid4().hex)
    deadline = time.time() + REFRESH_LOCK_TIMEOUT
    while True:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                os.write(fd, token.encode("ascii"))
            finally:
                os.close(fd)
            return True, token
        except FileExistsError:
            try:
                age = time.time() - os.path.getmtime(path)
                if age > REFRESH_LOCK_STALE:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                return False, ""
            time.sleep(0.2)
        except OSError:
            return True, ""


def _release_refresh_lock(account_path, token):
    if not token:
        return
    path = _refresh_lock_path(account_path)
    try:
        with open(path, "r", encoding="ascii") as fh:
            current = fh.read().strip()
        if current == token:
            os.unlink(path)
    except OSError:
        pass


def _disk_refresh_fields(account_path, current_refresh,
                         current_expires=0, require_newer=False):
    """读取磁盘上已被其他进程换新的 token；仅当确有变化才返回。"""
    if not account_path:
        return None
    try:
        with open(account_path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict):
        return None
    auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
    access = str(auth.get("accessToken") or "").strip()
    refresh = str(auth.get("refreshToken") or "").strip()
    if not access or not refresh or refresh == str(current_refresh or "").strip():
        return None
    fields = {"access_token": access, "refresh_token": refresh}
    try:
        exp = int(auth.get("expiresAt") or 0)
    except (TypeError, ValueError):
        exp = 0
    if require_newer:
        try:
            local_exp = int(current_expires or 0)
        except (TypeError, ValueError):
            local_exp = 0
        if exp <= local_exp:
            return None
    if exp:
        fields["expires_at"] = exp
    domain = auth.get("domain")
    if isinstance(domain, str) and domain:
        fields["domain"] = domain
    return fields


def _is_session_dead_failure(fields):
    fields = fields if isinstance(fields, dict) else {}
    code = fields.get("code")
    detail = str(fields.get("detail") or "").lower()
    return (
        code == SESSION_DEAD_CODE
        or str(SESSION_DEAD_CODE) in detail
        or "invalid_grant" in detail
        or "revoked" in detail
        or fields.get("status") in (401, 403)
    )


def _refresh_token_core(auth, uid="", enterprise_id="", device_token=""):
    """一次实际上游刷新，失败时返回可读原因与 failure 分类。"""
    refresh = str(auth.get("refreshToken") or "").strip()
    headers = _headers(
        token=str(auth.get("accessToken") or ""),
        uid=uid,
        refresh_token=refresh,
        enterprise_id=enterprise_id,
        device_token=device_token,
    )
    url = CHAT_BASE + "/v2/plugin/auth/token/refresh"
    try:
        status, body = _request(url, "POST", headers)
    except TencentError as e:
        return False, "刷新异常：%s" % e, {"failure": "network"}

    detail = ""
    if isinstance(body, dict):
        msg = body.get("msg") or body.get("message") or body.get("error")
        if isinstance(msg, str):
            detail = msg.strip()[:200]

    if status >= 400:
        if status == 429:
            return False, "令牌刷新接口限流（HTTP 429），稍后重试", {
                "failure": "rate_limited", "status": status, "detail": detail}
        if status in (401, 403):
            return False, "刷新失败（HTTP %s），需要重新登录" % status, {
                "failure": "rejected", "status": status, "detail": detail}
        if status >= 500:
            return False, "令牌刷新接口异常（HTTP %s），稍后重试" % status, {
                "failure": "server", "status": status, "detail": detail}
        return False, "刷新失败（HTTP %s），若反复失败需要重新登录" % status, {
            "failure": "http", "status": status, "detail": detail}

    code, data = _envelope(status, body)
    if code != 0:
        failure = "rejected" if code in (401, 403, SESSION_DEAD_CODE) else "http"
        return False, "刷新失败（code=%s）%s，需要重新登录" % (
            code, "：%s" % detail if detail else ""), {
            "failure": failure, "code": code, "detail": detail}
    if not isinstance(data, dict):
        return False, "刷新响应格式异常", {"failure": "invalid_response"}

    access_token = str(data.get("accessToken") or "")
    if not access_token:
        return False, "刷新响应里没有 accessToken，需要重新登录", {
            "failure": "invalid_response"}

    out = {"access_token": access_token}
    new_refresh = str(data.get("refreshToken") or "")
    if new_refresh:
        out["refresh_token"] = new_refresh
    try:
        expires_in = int(data.get("expiresIn"))
    except (TypeError, ValueError):
        expires_in = 0
    if 0 < expires_in < 10 * 365 * 86400:
        out["expires_at"] = int(time.time() + expires_in)
    domain = data.get("domain")
    if isinstance(domain, str) and domain:
        out["domain"] = domain
    return True, "token 已刷新", out


def _refresh_token_once(auth, uid="", enterprise_id="", device_token="",
                        account_path=None):
    """跨进程文件锁 + 12153 回读磁盘采纳，覆盖一次性 RT 并发轮换。"""
    refresh = str(auth.get("refreshToken") or "").strip()
    if not refresh:
        return False, "该账号没有 refreshToken，需要重新登录", {
            "failure": "missing_refresh"}
    try:
        local_exp = int(auth.get("expiresAt") or 0)
    except (TypeError, ValueError):
        local_exp = 0

    locked = False
    lock_token = ""
    if account_path:
        locked, lock_token = _acquire_refresh_lock(account_path)
        if not locked:
            newer = _disk_refresh_fields(account_path, refresh, local_exp,
                                         require_newer=True)
            if newer:
                return True, "已采纳其他进程换新的 token", newer
            return False, "令牌刷新被其他进程占用，请稍后重试", {
                "failure": "busy"}
        newer = _disk_refresh_fields(account_path, refresh, local_exp,
                                     require_newer=True)
        if newer:
            return True, "已采纳其他进程换新的 token", newer

    try:
        ok, message, fields = _refresh_token_core(
            auth, uid=uid, enterprise_id=enterprise_id,
            device_token=device_token)
        if not ok and _is_session_dead_failure(fields) and account_path:
            newer = _disk_refresh_fields(account_path, refresh)
            if newer:
                _apply_refresh_fields(auth, newer)
                ok, message, fields = _refresh_token_core(
                    auth, uid=uid, enterprise_id=enterprise_id,
                    device_token=device_token)
        return ok, message, fields
    finally:
        if locked:
            _release_refresh_lock(account_path, lock_token)


def refresh_token(auth, uid="", enterprise_id="", device_token="",
                  account_path=None):
    """用 refreshToken 换新 token，返回 (ok, message, fields)。

    fields 使用账号文件的 snake_case 键，可直接交给 update_tokens。
    同 UID 刷新单飞：refreshToken 是一次性轮换的，并发刷新会撞
    12153 invalid_grant 导致整条 RT 链作废。
    """
    auth = auth if isinstance(auth, dict) else {}
    key = str(uid or "").strip() or ("ptr:%s" % id(auth))
    with _refresh_flights_lock:
        flight = _refresh_flights.get(key)
        if flight is None:
            flight = _RefreshFlight()
            _refresh_flights[key] = flight
            leader = True
        else:
            leader = False

    if not leader:
        flight.done.wait()
        ok, message, fields = flight.result or (
            False, "刷新未完成", {"failure": "unknown"})
        _apply_refresh_fields(auth, fields)
        return ok, message, dict(fields)

    try:
        result = _refresh_token_once(
            auth, uid=uid, enterprise_id=enterprise_id,
            device_token=device_token, account_path=account_path)
    finally:
        flight.result = result
        flight.done.set()
        with _refresh_flights_lock:
            if _refresh_flights.get(key) is flight:
                _refresh_flights.pop(key, None)
    ok, message, fields = result
    _apply_refresh_fields(auth, fields)
    return ok, message, dict(fields)

# ── 账号真实积分余额 ───────────────────────────────────────────

def _realm_of(session):
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    realm = str(auth.get("realm") or "").strip().lower()
    domain = str(auth.get("domain") or "").strip().lower()
    if realm == "global" or domain == "workbuddy.ai" or domain.endswith(".workbuddy.ai"):
        return "global"
    return "cn"


def _credit_body():
    now = time.time()
    return {
        "PageNumber": 1,
        "PageSize": 100,
        "ProductCode": "p_tcaca",
        "Status": [0, 3],
        "PackageEndTimeRangeBegin": time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(now)),
        "PackageEndTimeRangeEnd": time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(now + 365 * 101 * 24 * 3600)),
    }


def _extract_accounts(data):
    cur = data
    for _ in range(4):
        if isinstance(cur, dict):
            if isinstance(cur.get("Accounts"), list):
                return cur["Accounts"]
            for key in ("Response", "Data", "data", "response"):
                if isinstance(cur.get(key), (dict, list)):
                    cur = cur[key]
                    break
            else:
                return None
        elif isinstance(cur, list):
            return cur
        else:
            return None
    return None


def _num(item, key):
    value = item.get(key) if isinstance(item, dict) else None
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return 0.0
    return 0.0


def _round_credits(value):
    value = float(value)
    return int(value) if value.is_integer() else round(value, 2)


def _is_credit_unit(item):
    """只统计“积分”，排除资源点（point）等其它计量单位。"""
    unit = item.get("CapacityUnit")
    if not isinstance(unit, str) or not unit.strip():
        unit = item.get("OriginUnit")
    if not isinstance(unit, str) or not unit.strip():
        return True
    return unit.strip().lower() in ("credit", "credits")


def _package_remain(item):
    size = _num(item, "CycleCapacitySizePrecise")
    if size <= 0:
        size = _num(item, "CycleCapacitySize")
    if size > 0:
        remain = _num(item, "CycleCapacityRemainPrecise")
        if item.get("CycleCapacityRemainPrecise") is None:
            remain = _num(item, "CycleCapacityRemain")
        remain = min(max(remain, 0.0), size)
        used = size - remain
        cycle_used = _num(item, "CycleCapacityUsedPrecise")
        if cycle_used <= 0:
            cycle_used = _num(item, "CycleCapacityUsed")
        if cycle_used > used:
            used = cycle_used
            if size >= used:
                remain = size - used
        return remain
    if item.get("CapacityRemainPrecise") is not None:
        return _num(item, "CapacityRemainPrecise")
    return _num(item, "CapacityRemain")


def _credit_fail(message, expired=False, error_kind="unknown", http_status=0,
                 code=0, auth_suspect=False, detail=""):
    try:
        code_int = int(code or 0)
    except (TypeError, ValueError):
        code_int = 0
    try:
        status_int = int(http_status or 0)
    except (TypeError, ValueError):
        status_int = 0
    return {
        "ok": False,
        "credits": None,
        "unlimited": False,
        "expired": bool(expired),
        "message": str(message),
        "error_kind": str(error_kind or "unknown"),
        "http_status": status_int,
        "code": code_int,
        "auth_suspect": bool(auth_suspect),
        "detail": str(detail or ""),
        "expiring_at": 0,
        "expiring_credits": 0,
        "expiry_known": False,
    }


def _credit_success(credits, message="查询成功", **extra):
    result = {
        "ok": True,
        "credits": credits,
        "unlimited": False,
        "expired": False,
        "message": str(message),
        "error_kind": "",
        "http_status": 0,
        "code": 0,
        "auth_suspect": False,
        "detail": "",
        "expiring_at": 0,
        "expiring_credits": 0,
        "expiry_known": False,
    }
    result.update(extra)
    return result


def _parse_local_time(value):
    if not isinstance(value, str) or not value.strip():
        return 0
    text = value.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(time.mktime(time.strptime(text, fmt)))
        except (ValueError, OverflowError):
            continue
    return 0


def _package_expiry_ts(item):
    """积分包到期时间：优先 DeductionEndTime（毫秒时间戳），再退回字符串时间。"""
    raw = item.get("DeductionEndTime")
    ts = 0
    if raw not in (None, "", 0, "0"):
        try:
            ts = int(float(raw))
        except (TypeError, ValueError):
            ts = 0
        if ts > 10 ** 12:
            ts //= 1000
    if ts > 0:
        return ts
    for key in ("ExpiredTime", "CycleEndTime"):
        ts = _parse_local_time(item.get(key))
        if ts > 0:
            return ts
    return 0


def _expiry_from_accounts(accounts, now=None):
    """从积分包明细里找剩余积分中最早到期的一笔（同一时间到期的合并计数）。"""
    now = time.time() if now is None else now
    nearest = 0
    nearest_credits = 0.0
    for item in accounts or []:
        if not isinstance(item, dict) or not _is_credit_unit(item):
            continue
        status = item.get("Status")
        try:
            status_code = int(status) if status is not None else 0
        except (TypeError, ValueError):
            status_code = 0
        if status_code != 0:
            continue
        remain = _package_remain(item)
        if remain <= 0:
            continue
        ts = _package_expiry_ts(item)
        if ts <= 0 or ts <= now:
            continue
        if nearest and ts > nearest:
            continue
        if ts == nearest:
            nearest_credits += remain
        else:
            nearest = ts
            nearest_credits = remain
    return {
        "expiring_at": int(nearest) if nearest else 0,
        "expiring_credits": _round_credits(nearest_credits) if nearest else 0,
        "expiry_known": True,
    }


def _status_tag(status, code):
    parts = []
    if status:
        parts.append("HTTP %s" % status)
    if code and code != status:
        parts.append("code %s" % code)
    return " / ".join(parts)


def _credit_error(status, code, body):
    detail = ""
    if isinstance(body, dict):
        msg = body.get("msg") or body.get("message") or body.get("error")
        if isinstance(msg, str):
            detail = msg.strip()[:160]
    tag = _status_tag(status, code)
    suffix = "：%s" % detail if detail else ""
    if status == 401 or code == 401:
        return _credit_fail(
            "登录状态已失效，请重新登录（%s%s）" % (tag or "HTTP 401", suffix),
            expired=True, error_kind="auth", http_status=status, code=code,
            auth_suspect=True, detail=detail)
    if status == 403 or code == 403:
        return _credit_fail(
            "接口拒绝访问（%s%s），可能权限不足或触发风控" % (
                tag or "HTTP 403", suffix),
            expired=False, error_kind="permission", http_status=status,
            code=code, auth_suspect=False, detail=detail)
    if status == 429 or code == 429:
        return _credit_fail(
            "请求过于频繁（%s%s），请稍后重试" % (tag or "HTTP 429", suffix),
            expired=False, error_kind="rate_limit", http_status=status,
            code=code, detail=detail)
    if isinstance(status, int) and status >= 500:
        return _credit_fail(
            "积分服务异常（%s%s）" % (tag or "HTTP %s" % status, suffix),
            expired=False, error_kind="server", http_status=status,
            code=code, detail=detail)
    return _credit_fail(
        "查询失败（%s%s）" % (tag or "未知错误", suffix),
        expired=False, error_kind="http", http_status=status, code=code,
        detail=detail)


def _fetch_credit_summary(base, headers, timeout):
    """客户端同款口径：优先读 get-user-resource-summary 的 TotalCredits。

    该接口只汇总积分，不含资源点（point）；旧的 get-user-resource 会把资源点
    一起塞进 Accounts，两者直接相加会让余额虚高几千。
    """
    status = 0
    body = {}
    for path in ("/billing/meter/get-user-resource-summary",
                 "/v2/billing/meter/get-user-resource-summary"):
        status, body = _request(
            base + path, "POST", headers=headers, payload={}, timeout=timeout)
        if status != 404:
            break

    code, data = _envelope(status, body)
    if status in (401, 403) or code in (401, 403):
        return _credit_error(status, code, body)
    if status == 404 or not (200 <= status < 300) or code != 0:
        return None
    if not isinstance(data, dict):
        return None

    total = data.get("TotalCredits")
    if total is not None:
        try:
            value = float(total)
        except (TypeError, ValueError):
            value = None
        if value is not None:
            return _credit_success(_round_credits(max(0.0, value)))

    packages = data.get("Packages")
    if isinstance(packages, list):
        sum_remain = 0.0
        for item in packages:
            if not isinstance(item, dict):
                continue
            remain = max(0.0, _num(item, "CycleRemainCapacity"))
            total_cap = _num(item, "CycleTotalCapacity")
            if total_cap > 0:
                remain = min(remain, total_cap)
            sum_remain += remain
        return _credit_success(_round_credits(sum_remain))
    return None


def _fetch_personal_credits(base, paths, headers, timeout):
    """总积分取汇总接口，最近到期时间取积分包明细接口；明细失败不影响余额显示。"""
    summary = _fetch_credit_summary(base, headers, timeout)
    if summary is not None and not summary.get("ok"):
        return summary

    status = 0
    body = {}
    try:
        for path in paths:
            status, body = _request(
                base + path, "POST", headers=headers,
                payload=_credit_body(), timeout=timeout)
            if status != 404:
                break
    except TencentError:
        if summary is not None:
            return summary
        raise

    code, data = _envelope(status, body)
    if status in (401, 403) or code in (401, 403):
        if summary is not None:
            return summary
        return _credit_error(status, code, body)
    detail_ok = (200 <= status < 300) and code == 0
    accounts = _extract_accounts(data) if detail_ok else None
    expiry = {"expiring_at": 0, "expiring_credits": 0, "expiry_known": False}
    if accounts is not None:
        expiry = _expiry_from_accounts(accounts)

    if summary is not None:
        result = dict(summary)
        result.update(expiry)
        return result
    if not detail_ok:
        return _credit_error(status, code, body)
    if accounts is None:
        return _credit_fail("查询失败：响应结构无法识别", error_kind="invalid_response")
    total = 0.0
    for item in accounts:
        if isinstance(item, dict) and _is_credit_unit(item):
            total += max(0.0, _package_remain(item))
    return _credit_success(_round_credits(total), **expiry)


def _fetch_enterprise_credits(base, headers, timeout):
    url = base + "/v2/billing/meter/get-enterprise-user-usage"
    status, body = _request(
        url, "POST", headers=headers, payload={}, timeout=timeout)
    code, data = _envelope(status, body)
    if status in (401, 403) or code in (401, 403):
        return _credit_error(status, code, body)
    if not (200 <= status < 300) or code != 0:
        return _credit_error(status, code, body)
    if not isinstance(data, dict):
        return _credit_fail("查询失败：响应结构无法识别",
                            error_kind="invalid_response")

    raw_limit = data.get("limitNum")
    if raw_limit is None:
        raw_limit = data.get("limit_num")
    try:
        limit = float(raw_limit) if raw_limit is not None else 0.0
    except (TypeError, ValueError):
        return _credit_fail("查询失败：企业额度字段异常",
                            error_kind="invalid_response")
    if limit < 0:
        return _credit_success(None, "企业额度不限量", unlimited=True)
    raw_used = data.get("credit")
    if raw_used is None:
        raw_used = data.get("used_num")
    try:
        used = float(raw_used or 0.0)
    except (TypeError, ValueError):
        used = 0.0
    return _credit_success(_round_credits(max(0.0, limit - used)),
                           "查询成功（企业额度）")


def fetch_credits(session, timeout=CREDIT_TIMEOUT):
    """查询账号当前可用积分余额。

    返回统一结构：{ok, credits, unlimited, expired, message}。
    401/403 视为登录态失效；网络或结构异常只返回可读错误，不抛出。
    """
    session = session if isinstance(session, dict) else {}
    account = session.get("account") if isinstance(session.get("account"), dict) else {}
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    token = str(auth.get("accessToken") or "").strip()
    uid = str(account.get("uid") or "").strip()
    if not token or not uid:
        return _credit_fail("账号缺少 uid 或 accessToken", error_kind="local")

    realm = _realm_of(session)
    base = GLOBAL_BILLING_BASE if realm == "global" else CN_BILLING_BASE
    headers = _headers(
        token=token,
        uid=uid,
        enterprise_id=str(account.get("enterpriseId") or ""),
        device_token=str(session.get("device_token") or ""),
        realm=realm,
    )
    try:
        if str(account.get("enterpriseId") or "").strip():
            return _fetch_enterprise_credits(base, headers, timeout)
        paths = (["/billing/meter/get-user-resource",
                  "/v2/billing/meter/get-user-resource"]
                 if realm == "global"
                 else ["/v2/billing/meter/get-user-resource"])
        return _fetch_personal_credits(base, paths, headers, timeout)
    except TencentError as e:
        message = str(e)
        kind = "network" if ("网络" in message or "请求失败" in message) else "unknown"
        return _credit_fail(message, error_kind=kind)
    except Exception as e:  # noqa: BLE001
        return _credit_fail("查询异常（%s: %s）" % (type(e).__name__, e),
                            error_kind="unknown")
