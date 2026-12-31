"""腾讯 CodeBuddy 登录与 token 续期（国内版）。

仅移植 workbuddy-manager 多账号所需的最小协议：

  POST {chat_base}/v2/plugin/auth/state?platform=CLI    发起授权
  GET  {chat_base}/v2/plugin/auth/token?state=...       轮询 token
  GET  {chat_base}/v2/plugin/login/account?state=...    读取账号信息
  POST {chat_base}/v2/plugin/auth/token/refresh         续期（refreshToken 走请求头）

不包含代理、分组、风控暂停等管理端能力。
"""

import base64
import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import wb_redact

CHAT_BASE = "https://copilot.tencent.com"
ORIGIN = "https://www.codebuddy.cn"
GLOBAL_ORIGIN = "https://www.workbuddy.ai"
CN_BILLING_BASE = "https://www.codebuddy.cn"
GLOBAL_BILLING_BASE = "https://www.workbuddy.ai"
# WorkBuddy 5.13+ 官方当前域名；旧 codebuddy.cn 域令牌续期时按该域名请求迁移
WORKBUDDY_CN_HOST = "www.workbuddy.cn"
LEGACY_CN_HOSTS = ("www.codebuddy.cn", "codebuddy.cn", "copilot.tencent.com")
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


def _request_ex(url, method="GET", headers=None, payload=None, timeout=REQUEST_TIMEOUT):
    """同 _request，但额外返回响应头 dict（认证信号常藏在 WWW-Authenticate 里）。"""
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            hdrs = {k: v for k, v in resp.headers.items()}
            return resp.status, hdrs, _parse(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        hdrs = {k: v for k, v in e.headers.items()} if e.headers else {}
        return e.code, hdrs, _parse(e.read().decode("utf-8", "replace"))
    except urllib.error.URLError as e:
        raise TencentError("网络不可达：%s" % (e.reason,))
    except Exception as e:  # noqa: BLE001
        raise TencentError("请求失败：%s: %s" % (type(e).__name__, e))


def _request(url, method="GET", headers=None, payload=None, timeout=REQUEST_TIMEOUT):
    status, _hdrs, body = _request_ex(
        url, method=method, headers=headers, payload=payload, timeout=timeout)
    return status, body


# 只读查询（积分/额度/模型目录）的短退避重试：网络抖动、5xx、429/6004 限流时
# 最多重试两次；刷新与登录轮询属于有副作用的写操作，不走这里。
READ_RETRY_DELAYS = (0.6, 1.5)


def _request_read_ex(url, method="GET", headers=None, payload=None,
                     timeout=CREDIT_TIMEOUT):
    attempts = len(READ_RETRY_DELAYS) + 1
    last_error = None
    for attempt in range(attempts):
        try:
            status, resp_headers, body = _request_ex(
                url, method=method, headers=headers, payload=payload, timeout=timeout)
        except TencentError as e:
            last_error = e
            if attempt >= attempts - 1:
                raise
            time.sleep(READ_RETRY_DELAYS[attempt])
            continue
        retryable = False
        if isinstance(status, int) and status >= 500:
            retryable = True
        elif status == 429:
            retryable = True
        elif not _header_get(resp_headers, "www-authenticate"):
            if _business_codes(body) & {429, 6020, 6004}:
                retryable = True
        if not retryable or attempt >= attempts - 1:
            return status, resp_headers, body
        time.sleep(READ_RETRY_DELAYS[attempt])
    if last_error is not None:
        raise last_error
    return 0, {}, {}


def _envelope(status, body):
    if isinstance(body, dict) and "code" in body:
        try:
            code = int(body.get("code"))
        except (TypeError, ValueError):
            code = -1
        return code, body.get("data")
    return status, body


# ── 认证信号分类（对齐 workbuddy-manager 2.19.2 upstreamerrors.auth_signal） ──

_HTML_RE = re.compile(r"<(?:html|!doctype\s+html)(?:\s+[^<>]*)?>", re.I)
_TOKEN_RE = re.compile(
    r"\b(?:(?:access|refresh|invalid|bearer)[ _-]?token|credentials?|"
    r"token (?:has been |has |was |is )?(?:revoked|expired))\b|令牌|凭证|憑證|token已")
_RESTRICT_MSG_RE = re.compile(
    r"账[号户]访问受限|帳[號戶]訪問受限|account access (?:is )?restricted"
    r"|账号因安全策略限制|帳號因安全策略限制")


def _header_get(headers, name):
    if not isinstance(headers, dict):
        return ""
    low = name.lower()
    for k, v in headers.items():
        if str(k).lower() == low:
            return str(v or "")
    return ""


def _is_html_doc(text):
    prefix = text.lstrip(" \t\r\n\xef\xbb\xbf")
    for _ in range(10):
        if not prefix.startswith("<!--"):
            break
        end = prefix.find("-->")
        if end < 0:
            break
        prefix = prefix[end + 3:].lstrip()
    return bool(_HTML_RE.search(prefix[:4096]))


def _token_signal(text, explicit=False):
    if not explicit and not _TOKEN_RE.search(text):
        return ""
    revoked = bool(re.search(r"\brevoked\b|撤销|吊销|撤銷|吊銷", text))
    expired = bool(re.search(r"\bexpired\b|过期|過期", text))
    if revoked == expired or re.search(
            r"\b(?:not|never) (?:revoked|expired)\b|未撤销|未过期|未吊销", text):
        return ""
    return "token_revoked" if revoked else "token_expired"


def _bearer_signal(headers):
    value = _header_get(headers, "www-authenticate")
    if not value or len(value) > 8192 or "bearer" not in value.lower():
        return ""
    err_m = re.search(r'\berror\s*=\s*"([^"]*)"', value, re.I)
    desc_m = re.search(r'\berror_description\s*=\s*"([^"]*)"', value, re.I)
    err = err_m.group(1).strip().lower() if err_m else ""
    desc = desc_m.group(1).strip() if desc_m else ""
    if err != "invalid_token" and not desc:
        return ""
    if err == "invalid_token":
        sig = _token_signal(desc, explicit=True)
        if sig:
            return sig
    return _token_signal(desc) or ("auth_rejected" if err == "invalid_token" else "")


def classify_auth_signal(status, body, headers=None):
    """返回 token_revoked / token_expired / session_dead / account_restricted /
    auth_rejected / auth_gateway_unavailable / "" 之一。"""
    if status not in (200, 400, 401, 403):
        return ""
    text = ""
    if isinstance(body, dict) and isinstance(body.get("raw"), str):
        text = body["raw"]
    if status in (401, 403) and text and _is_html_doc(text):
        return _bearer_signal(headers) or "auth_gateway_unavailable"

    obj = body if isinstance(body, dict) and "raw" not in body else None
    codes = set()
    messages = []
    bearer = _bearer_signal(headers) if status == 401 else ""

    def collect(node):
        if not isinstance(node, dict):
            return
        for key in ("code", "errCode", "errcode", "error_code"):
            val = node.get(key)
            if type(val) in (int, str):
                codes.add(str(val).strip().lower())
        for key in ("message", "msg", "error_description", "displayMsg", "displayTips"):
            val = node.get(key)
            if isinstance(val, str):
                messages.append(val[:512].lower())

    if obj is not None:
        collect(obj)
        err = obj.get("error")
        if isinstance(err, str):
            codes.add(err.strip().lower())
            messages.append(err[:512].lower())
        for sub in (err, obj.get("data"), obj.get("extError")):
            collect(sub)
        if obj.get("externalRevocation") is True:
            codes.add("token_revoked")
        for sub in (err, obj.get("data")):
            if isinstance(sub, dict) and sub.get("externalRevocation") is True:
                codes.add("token_revoked")
    elif status in (401, 403) and text:
        messages.append(text[:512].lower())

    msg = "\n".join(messages)
    if bearer:
        codes.add(bearer)
    if ("account_restricted" in codes
            or ("11140" in codes and any(m in msg for m in (
                "unusual activity", "abnormal activity", "异常行为", "異常行為",
                "安全策略限制", "request illegal", "account banned")))
            or _RESTRICT_MSG_RE.search(msg)):
        return "account_restricted"
    if "token_revoked" in codes:
        return "token_revoked"
    if (codes & {"session_dead", "12153", "invalid_grant"}
            or "offline user session not found" in msg
            or re.match(r"^\s*(?:code\s*[:=]\s*)?12153(?:\s|[:：]|$)", msg)):
        return "session_dead"
    if codes & {"token_expired", "expired_token"}:
        return "token_expired"
    if status == 401 or codes & {"401", "auth_rejected", "unauthorized", "invalid_token"}:
        return "auth_rejected"
    return ""


def _business_codes(body):
    out = set()
    if isinstance(body, dict):
        for node in (body, body.get("error"), body.get("data")):
            if isinstance(node, dict):
                for key in ("code", "errCode", "errcode", "error_code"):
                    val = node.get(key)
                    if type(val) in (int, str):
                        try:
                            out.add(int(str(val).strip()))
                        except ValueError:
                            pass
    return out


def _retry_after_seconds(headers, body):
    raw = _header_get(headers, "retry-after").strip()
    wait = 0
    if raw.isdigit():
        wait = int(raw[:8])
    if not wait and isinstance(body, dict):
        for node in (body, body.get("data")):
            if isinstance(node, dict):
                for key in ("retry_after", "retryAfter"):
                    val = node.get(key)
                    try:
                        v = int(val)
                        if v > 0:
                            wait = v
                            break
                    except (TypeError, ValueError):
                        pass
    return max(300, min(wait, 21600)) if wait else 300


def is_refresh_locked(account_path):
    """账号是否正被其它进程持有刷新锁（陈旧锁文件不算）。"""
    if not account_path:
        return False
    lock = _refresh_lock_path(account_path)
    try:
        age = time.time() - os.path.getmtime(lock)
    except OSError:
        return False
    return age <= REFRESH_LOCK_STALE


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


def _jwt_claims(token):
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        part = token.split(".")[1]
        part += "=" * ((4 - len(part) % 4) % 4)
        data = json.loads(base64.urlsafe_b64decode(part).decode("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def is_legacy_cn_domain(domain):
    """是否为旧的 codebuddy.cn 域（需要续期一次迁移到 workbuddy.cn）。"""
    return _host_of(domain) in LEGACY_CN_HOSTS


def _host_of(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = urllib.parse.urlsplit(raw if "://" in raw else "https://" + raw)
        return (parsed.hostname or "").lower()
    except Exception:  # noqa: BLE001
        return ""


def _refresh_generation(refresh_token, expires_at=0):
    """用于比较两份 refreshToken 的新旧：优先 JWT iat/exp，退回 expiresAt。"""
    claims = _jwt_claims(refresh_token)
    try:
        iat = int(claims.get("iat") or 0)
    except (TypeError, ValueError):
        iat = 0
    try:
        exp = int(claims.get("exp") or 0)
    except (TypeError, ValueError):
        exp = 0
    if exp <= 0:
        try:
            exp = int(expires_at or 0)
        except (TypeError, ValueError):
            exp = 0
        if exp > 10 ** 12:
            exp //= 1000
    return (iat, exp)


def _disk_refresh_fields(account_path, current_refresh,
                         current_expires=0, require_newer=False):
    """读取磁盘上已被其他进程换新的 token；仅当确有变化且不更旧才返回。"""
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
        disk_gen = _refresh_generation(refresh, exp)
        local_gen = _refresh_generation(current_refresh, current_expires)
        if disk_gen < local_gen:
            return None
    if exp:
        fields["expires_at"] = exp
    domain = auth.get("domain")
    if isinstance(domain, str) and domain:
        fields["domain"] = domain
    return fields


def _is_session_dead_failure(fields):
    fields = fields if isinstance(fields, dict) else {}
    failure = str(fields.get("failure") or "")
    if failure in ("rate_limited", "server", "network", "busy", "restricted"):
        return False
    code = fields.get("code")
    signal = str(fields.get("auth_signal") or "")
    detail = str(fields.get("detail") or "").lower()
    return (
        failure == "rejected"
        or signal in ("token_revoked", "session_dead")
        or code == SESSION_DEAD_CODE
        or str(SESSION_DEAD_CODE) in detail
        or "invalid_grant" in detail
        or "revoked" in detail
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
    domain = str(auth.get("domain") or "").strip()
    # 旧 codebuddy.cn 域令牌用当前官方域名请求续期，让服务端签发 workbuddy.cn 域令牌；
    # 新域或未填域名时沿用现有域名，缺失则按官方当前域名兜底。
    if is_legacy_cn_domain(domain) or not domain:
        headers["X-Domain"] = WORKBUDDY_CN_HOST
    else:
        headers["X-Domain"] = domain
    url = CHAT_BASE + "/v2/plugin/auth/token/refresh"
    try:
        status, resp_headers, body = _request_ex(url, "POST", headers)
    except TencentError as e:
        return False, "刷新异常：%s" % wb_redact.redact(e), {"failure": "network"}

    detail = ""
    if isinstance(body, dict):
        msg = body.get("msg") or body.get("message") or body.get("error")
        if isinstance(msg, str):
            detail = wb_redact.redact(msg.strip()[:200])

    signal = classify_auth_signal(status, body, resp_headers)
    biz_codes = _business_codes(body)
    challenge = bool(_header_get(resp_headers, "www-authenticate"))

    # 429 / 业务码 429、6020 限流：即使外层 HTTP 是 400/401 也不能当会话失效。
    if signal not in ("token_revoked", "session_dead") and (
            status == 429 or (status in (200, 400, 401, 403)
                              and biz_codes & {429, 6020}
                              and not (signal == "auth_rejected" and challenge))):
        wait = _retry_after_seconds(resp_headers, body)
        return False, "令牌刷新接口限流（约 %d 秒后可重试）" % wait, {
            "failure": "rate_limited", "status": status, "retry_after": wait,
            "code": (sorted(biz_codes & {429, 6020}) or [429])[0],
            "detail": detail}

    if signal == "auth_gateway_unavailable":
        return False, "上游认证网关暂时不可用（HTTP %s），请稍后重试" % status, {
            "failure": "server", "status": status, "auth_signal": signal,
            "detail": detail}
    if signal == "account_restricted":
        return False, "账号访问受限（安全策略/风控），请在官方客户端核实", {
            "failure": "restricted", "status": status, "code": 11140,
            "auth_signal": signal, "detail": detail}

    if status >= 400:
        if status in (401, 403) or signal in ("token_revoked", "session_dead", "auth_rejected"):
            reason = "登录会话已被服务端撤销" if signal == "token_revoked" else (
                "登录会话已失效（refresh token 被拒）")
            return False, "刷新失败：%s（HTTP %s）%s，需要重新登录" % (
                reason, status, "：%s" % detail if detail else ""), {
                "failure": "rejected", "status": status,
                "auth_signal": signal or "auth_rejected", "detail": detail}
        if status >= 500:
            return False, "令牌刷新接口异常（HTTP %s），稍后重试" % status, {
                "failure": "server", "status": status, "detail": detail}
        return False, "刷新失败（HTTP %s），若反复失败需要重新登录" % status, {
            "failure": "http", "status": status, "detail": detail}

    code, data = _envelope(status, body)
    if code != 0:
        if signal in ("token_revoked", "session_dead") or code in (401, 403, SESSION_DEAD_CODE):
            failure = "rejected"
        else:
            failure = "http"
        return False, "刷新失败（code=%s）%s，需要重新登录" % (
            code, "：%s" % detail if detail else ""), {
            "failure": failure, "code": code, "auth_signal": signal,
            "detail": detail}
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
    if not (isinstance(domain, str) and domain.strip()):
        issuer = _jwt_claims(access_token).get("iss")
        domain = _host_of(issuer) if isinstance(issuer, str) else ""
    if isinstance(domain, str) and domain.strip():
        out["domain"] = _host_of(domain) or domain.strip()
    return True, "token 已刷新", out


def _refresh_token_once(auth, uid="", enterprise_id="", device_token="",
                        account_path=None, persist=None):
    """跨进程文件锁 + 12153 回读磁盘采纳，覆盖一次性 RT 并发轮换。

    persist(fields) 在持有刷新锁期间被调用，用于把新 token 原子写回池文件，
    保证锁释放前磁盘已经是新 RT，其他进程不会拿旧 RT 重放触发吊销。
    """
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
            _release_refresh_lock(account_path, lock_token)
            return True, "已采纳其他进程换新的 token", newer

    def _persist(fields):
        if persist is None:
            return
        try:
            persist(fields)
        except Exception as e:  # noqa: BLE001
            fields["persist_error"] = "%s: %s" % (type(e).__name__, e)

    try:
        ok, message, fields = _refresh_token_core(
            auth, uid=uid, enterprise_id=enterprise_id,
            device_token=device_token)
        if not ok and _is_session_dead_failure(fields) and account_path:
            newer = _disk_refresh_fields(account_path, refresh, local_exp,
                                         require_newer=True)
            if newer:
                _apply_refresh_fields(auth, newer)
                ok, message, fields = _refresh_token_core(
                    auth, uid=uid, enterprise_id=enterprise_id,
                    device_token=device_token)
        if ok and isinstance(fields, dict):
            _persist(fields)
            if fields.get("persist_error"):
                return False, "token 已刷新但回写账号文件失败（%s）" % fields["persist_error"], fields
        return ok, message, fields
    finally:
        if locked:
            _release_refresh_lock(account_path, lock_token)


def refresh_token(auth, uid="", enterprise_id="", device_token="",
                  account_path=None, persist=None):
    """用 refreshToken 换新 token，返回 (ok, message, fields)。

    fields 使用账号文件的 snake_case 键，可直接交给 update_tokens。
    同 UID 刷新单飞：refreshToken 是一次性轮换的，并发刷新会撞
    12153 invalid_grant 导致整条 RT 链作废。
    persist(fields) 若提供，会在跨进程刷新锁内被调用完成池文件写回。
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
            device_token=device_token, account_path=account_path,
            persist=persist)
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
                 code=0, auth_suspect=False, detail="", error_code=""):
    try:
        code_int = int(code or 0)
    except (TypeError, ValueError):
        code_int = 0
    try:
        status_int = int(http_status or 0)
    except (TypeError, ValueError):
        status_int = 0
    kind = str(error_kind or "unknown")
    if not error_code:
        error_code = {
            "auth": "AUTH", "permission": "PERMISSION",
            "rate_limit": "RATE_LIMITED", "gateway": "AUTH_GATEWAY_UNAVAILABLE",
            "server": "UPSTREAM_ERROR", "network": "NETWORK",
            "local": "LOCAL_ERROR", "busy": "REFRESH_BUSY", "http": "HTTP_ERROR",
        }.get(kind, "UNKNOWN")
    return {
        "ok": False,
        "credits": None,
        "unlimited": False,
        "expired": bool(expired),
        "message": wb_redact.redact(message),
        "error_kind": kind,
        "error_code": str(error_code),
        "http_status": status_int,
        "code": code_int,
        "auth_suspect": bool(auth_suspect),
        "detail": wb_redact.redact(str(detail or "")),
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
        "error_code": "",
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


def _credit_error(status, code, body, headers=None):
    detail = ""
    if isinstance(body, dict):
        msg = body.get("msg") or body.get("message") or body.get("error")
        if isinstance(msg, str):
            detail = wb_redact.redact(msg.strip()[:160])
    tag = _status_tag(status, code)
    suffix = "：%s" % detail if detail else ""
    signal = classify_auth_signal(status, body, headers)
    biz_codes = _business_codes(body)
    challenge = bool(_header_get(headers, "www-authenticate"))

    # 限流优先：外层 401 但业务码为 429/6020/6004 且没有 Bearer 挑战头时是限流而非掉线。
    # 6004 是短时频率限制，不能当会话失效处理。
    if signal not in ("token_revoked", "session_dead") and (
            status == 429 or code in (429, 6004)
            or (status in (200, 400, 401, 403)
                and biz_codes & {429, 6020, 6004}
                and not challenge and signal in ("", "auth_rejected"))):
        retry_after = _retry_after_seconds(headers, body)
        out = _credit_fail(
            "请求过于频繁（%s%s），请稍后重试" % (tag or "HTTP 429", suffix),
            expired=False, error_kind="rate_limit", http_status=status,
            code=code or (6004 if 6004 in biz_codes else 429), detail=detail,
            error_code="RATE_LIMITED")
        if retry_after:
            out["retry_after"] = retry_after
            out["rate_limited_until"] = int(time.time() + retry_after)
        return out

    if signal == "auth_gateway_unavailable":
        out = _credit_fail(
            "上游认证网关暂时不可用（HTTP %s），请稍后重试" % (status or 401),
            expired=False, error_kind="gateway", http_status=status,
            code=code, auth_suspect=False, detail=detail)
        out["auth_signal"] = signal
        return out
    if signal == "account_restricted":
        out = _credit_fail(
            "账号访问受限（安全策略/风控），请在官方客户端核实账号状态",
            expired=False, error_kind="permission", http_status=status,
            code=code or 11140, auth_suspect=False, detail=detail,
            error_code="ACCOUNT_RESTRICTED")
        out["auth_signal"] = signal
        return out
    if signal in ("token_revoked", "session_dead"):
        # 会话已被吊销 / RT 链已死（12153）：续期也救不回来，直接提示重登、不触发重放。
        msg = ("登录会话已被服务端撤销，请重新扫码登录" if signal == "token_revoked"
               else "登录会话已失效（refresh token 已被拒绝），请重新扫码登录")
        out = _credit_fail(
            "%s（%s%s）" % (msg, tag or "HTTP 401", suffix),
            expired=True, error_kind="auth", http_status=status,
            code=code, auth_suspect=False, detail=detail,
            error_code=("AUTH_REVOKED" if signal == "token_revoked" else "AUTH_SESSION_DEAD"))
        out["auth_signal"] = signal
        return out
    if signal == "token_expired":
        out = _credit_fail(
            "访问令牌已过期（%s%s）" % (tag or "HTTP 401", suffix),
            expired=True, error_kind="auth", http_status=status, code=code,
            auth_suspect=True, detail=detail, error_code="AUTH_TOKEN_EXPIRED")
        out["auth_signal"] = signal
        return out
    if status == 401 or code == 401 or signal == "auth_rejected":
        return _credit_fail(
            "登录状态已失效，请重新登录（%s%s）" % (tag or "HTTP 401", suffix),
            expired=True, error_kind="auth", http_status=status, code=code,
            auth_suspect=True, detail=detail, error_code="AUTH_REJECTED")
    if status == 403 or code == 403:
        return _credit_fail(
            "接口拒绝访问（%s%s），可能权限不足或触发风控" % (
                tag or "HTTP 403", suffix),
            expired=False, error_kind="permission", http_status=status,
            code=code, auth_suspect=False, detail=detail,
            error_code="PERMISSION_DENIED")
    if isinstance(status, int) and status >= 500:
        return _credit_fail(
            "积分服务异常（%s%s）" % (tag or "HTTP %s" % status, suffix),
            expired=False, error_kind="server", http_status=status,
            code=code, detail=detail, error_code="UPSTREAM_ERROR")
    return _credit_fail(
        "查询失败（%s%s）" % (tag or "未知错误", suffix),
        expired=False, error_kind="http", http_status=status, code=code,
        detail=detail, error_code="HTTP_ERROR")


def _fetch_credit_summary(base, headers, timeout):
    """客户端同款口径：优先读 get-user-resource-summary 的 TotalCredits。

    该接口只汇总积分，不含资源点（point）；旧的 get-user-resource 会把资源点
    一起塞进 Accounts，两者直接相加会让余额虚高几千。
    """
    status = 0
    body = {}
    resp_headers = {}
    for path in ("/billing/meter/get-user-resource-summary",
                 "/v2/billing/meter/get-user-resource-summary"):
        status, resp_headers, body = _request_read_ex(
            base + path, "POST", headers=headers, payload={}, timeout=timeout)
        if status != 404:
            break

    code, data = _envelope(status, body)
    signal = classify_auth_signal(status, body, resp_headers)
    if signal or status in (401, 403) or code in (401, 403):
        return _credit_error(status, code, body, resp_headers)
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
    resp_headers = {}
    try:
        for path in paths:
            status, resp_headers, body = _request_read_ex(
                base + path, "POST", headers=headers,
                payload=_credit_body(), timeout=timeout)
            if status != 404:
                break
    except TencentError:
        if summary is not None:
            return summary
        raise

    code, data = _envelope(status, body)
    signal = classify_auth_signal(status, body, resp_headers)
    if signal or status in (401, 403) or code in (401, 403):
        # 汇总接口已成功而明细接口报认证错时，不把真实余额抹掉，也不误触重登。
        if summary is not None:
            return summary
        return _credit_error(status, code, body, resp_headers)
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
    status, resp_headers, body = _request_read_ex(
        url, "POST", headers=headers, payload={}, timeout=timeout)
    code, data = _envelope(status, body)
    if classify_auth_signal(status, body, resp_headers) or status in (401, 403) or code in (401, 403):
        return _credit_error(status, code, body, resp_headers)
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
    if auth.get("domain"):
        headers["X-Domain"] = str(auth["domain"])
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


# ── 免费模型额度与重置时间（官方 /v2/chat/rate-limit/progress 口径） ──

DEFAULT_FREE_QUOTA_MODELS = ("hy4.1-flash",)
FREE_QUOTA_PROGRESS_PATH = "/v2/chat/rate-limit/progress"
FREE_QUOTA_CN_HOSTS = ("https://www.workbuddy.cn", CHAT_BASE)
MODEL_CATALOG_PATHS = ("/v2/enterprises/personal/models",
                       "/console/enterprises/personal/models")
MODEL_CATALOG_TTL = 600
MODEL_PROGRESS_BATCH = 20
_MODEL_CATALOG_CACHE = {}
_MODEL_CATALOG_LOCK = threading.Lock()


def _catalog_credit_rate(value):
    text = str(value or "").strip()
    match = re.match(r"(?i)^x\s*([0-9]+(?:\.[0-9]+)?)", text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def _catalog_free_models(data):
    """从官方模型目录响应里找出需要查询额度的免费模型 id。

    与 WorkDaddy 口径一致：优先 ModelRateLimitCap.lines 的 freeId，其次目录里
    积分倍率为 0（x0.00）或 id 以 -free 结尾的模型。
    """
    ids = []

    def add(value):
        name = str(value or "").strip()
        if name and name not in ids:
            ids.append(name)

    if not isinstance(data, dict):
        return ids
    config = data.get("productFeaturesConfig")
    config = config if isinstance(config, dict) else {}
    cap = config.get("ModelRateLimitCap") or config.get("modelRateLimitCap")
    lines = cap.get("lines") if isinstance(cap, dict) else None
    if isinstance(lines, list):
        for line in lines:
            if isinstance(line, dict):
                add(line.get("freeId"))
    models = data.get("models")
    if isinstance(models, list):
        for item in models:
            if not isinstance(item, dict):
                continue
            model_id = str(item.get("id") or "").strip()
            if not model_id:
                continue
            rate = _catalog_credit_rate(item.get("credits"))
            if rate == 0 or model_id.lower().endswith("-free"):
                add(model_id)
    return ids


def _discover_free_quota_models(session, headers, timeout):
    """读取官方模型目录发现全部免费模型；失败时退回默认 hy4.1-flash。"""
    account = session.get("account") if isinstance(session.get("account"), dict) else {}
    uid = str(account.get("uid") or "").strip()
    now = time.time()
    with _MODEL_CATALOG_LOCK:
        cached = _MODEL_CATALOG_CACHE.get(uid)
    if cached and now - cached[0] < MODEL_CATALOG_TTL:
        return list(cached[1])
    found = []
    for base in FREE_QUOTA_CN_HOSTS:
        for path in MODEL_CATALOG_PATHS:
            try:
                status, _resp_headers, body = _request_read_ex(
                    base + path, "GET", headers=headers, timeout=timeout)
            except TencentError:
                continue
            if status == 404:
                continue
            code, data = _envelope(status, body)
            if not (200 <= status < 300) or code != 0 or not isinstance(data, dict):
                continue
            ids = _catalog_free_models(data)
            if ids:
                found = ids
                break
        if found:
            break
    if found:
        with _MODEL_CATALOG_LOCK:
            _MODEL_CATALOG_CACHE[uid] = (now, list(found))
        return found
    return list(DEFAULT_FREE_QUOTA_MODELS)


def _free_quota_item(raw, now):
    if not isinstance(raw, dict):
        return None
    model = str(raw.get("model") or "").strip()
    if not model:
        return None
    try:
        pct = float(raw.get("percent"))
    except (TypeError, ValueError):
        return None
    pct = min(100.0, max(0.0, pct))
    try:
        raw_reset = raw.get("reset_at")
        if raw_reset in (None, ""):
            raw_reset = raw.get("resetAt")
        reset_at = int(float(raw_reset or 0))
    except (TypeError, ValueError):
        reset_at = 0
    if reset_at > 10 ** 12:
        reset_at //= 1000

    shared = raw.get("shared_models")
    if shared is None:
        shared = raw.get("sharedModels")
    shared_models = [str(x) for x in shared
                     if isinstance(x, str) and x] if isinstance(shared, list) else []

    status_raw = str(raw.get("status") or "").strip().lower()
    exhausted_flag = pct >= 100 or status_raw == "exhausted"
    # 官方 resolveFreeQuotaView 口径：percent>=100 为用尽，reset_at 为恢复可用时间；
    # 已过 reset_at 视为新一轮满额可用；未用过（percent=0）时 reset_at=0 表示未开始计时。
    if exhausted_flag and (not reset_at or now < reset_at):
        status_kind = "exhausted"
        percent_used = 100
        percent_remain = 0
    elif (not exhausted_flag and pct <= 0) or (reset_at and now >= reset_at):
        status_kind = "unused"
        percent_used = 0
        percent_remain = 100
    else:
        rem = max(0.0, 100.0 - pct)
        percent_remain = int(rem) if rem.is_integer() else round(rem, 1)
        percent_used = int(pct) if pct.is_integer() else round(pct, 1)
        status_kind = "low" if percent_remain <= 20 else "normal"

    return {
        "model": model,
        "percent_used": percent_used,
        "percent_remain": percent_remain,
        "reset_at": reset_at,
        "status": status_kind,
        "exhausted": status_kind == "exhausted",
        "shared_models": shared_models,
    }


def fetch_model_quotas(session, timeout=CREDIT_TIMEOUT, models=None):
    """查询账号免费模型额度的已用百分比与重置时间（不发聊天、不消耗积分）。

    models 不传时先读官方模型目录发现全部免费模型（失败退回 hy4.1-flash），
    按 20 个一批请求 rate-limit/progress。返回 {ok, items, message, error_kind,
    error_code, ...}。items 每项含 model / percent_remain / percent_used /
    reset_at（秒级时间戳，0 表示未开始计时）/ status（unused / normal / low /
    exhausted）。前端展示 status == exhausted 的项及恢复时间；6004/429 限流
    返回 error_kind=rate_limit（含 retry_after / rate_limited_until）。
    """
    session = session if isinstance(session, dict) else {}
    account = session.get("account") if isinstance(session.get("account"), dict) else {}
    auth = session.get("auth") if isinstance(session.get("auth"), dict) else {}
    token = str(auth.get("accessToken") or "").strip()
    uid = str(account.get("uid") or "").strip()
    if not token or not uid:
        return {"ok": False, "items": [], "message": "账号缺少 uid 或 accessToken",
                "error_kind": "local", "error_code": "LOCAL_ERROR"}

    realm = _realm_of(session)
    if realm == "global":
        return {"ok": True, "items": [], "message": "国际版无国内免费模型额度池",
                "error_kind": "", "error_code": ""}

    headers = _headers(
        token=token, uid=uid,
        enterprise_id=str(account.get("enterpriseId") or ""),
        device_token=str(session.get("device_token") or ""),
        realm=realm,
    )
    domain = str(auth.get("domain") or "").strip()
    if domain:
        headers["X-Domain"] = domain

    if models is None:
        model_list = _discover_free_quota_models(session, headers, timeout)
    else:
        model_list = [str(m).strip() for m in models if str(m or "").strip()]
    if not model_list:
        return {"ok": True, "items": [], "message": "无查询模型",
                "error_kind": "", "error_code": ""}

    last_net_err = None
    for base in FREE_QUOTA_CN_HOSTS:
        all_items = []
        host_ok = True
        for start in range(0, len(model_list), MODEL_PROGRESS_BATCH):
            batch = model_list[start:start + MODEL_PROGRESS_BATCH]
            try:
                status, resp_headers, body = _request_read_ex(
                    base + FREE_QUOTA_PROGRESS_PATH, "POST",
                    headers=headers, payload={"models": batch}, timeout=timeout)
            except TencentError as e:
                last_net_err = wb_redact.redact(e)
                host_ok = False
                break
            code, data = _envelope(status, body)
            signal = classify_auth_signal(status, body, resp_headers)
            biz_codes = _business_codes(body)
            if (status == 404 and not signal) or (
                    status >= 500 and base != FREE_QUOTA_CN_HOSTS[-1]):
                host_ok = False
                break
            if signal or status in (401, 403) or code in (401, 403) or biz_codes & {429, 6020, 6004}:
                return _credit_error(status, code, body, resp_headers)
            if not (200 <= status < 300) or code != 0 or not isinstance(data, dict):
                return {"ok": False, "items": [],
                        "message": "免费额度查询失败（HTTP %s / code %s）" % (status, code),
                        "http_status": status, "code": code or 0,
                        "error_kind": "http", "error_code": "HTTP_ERROR"}
            raw_items = data.get("models")
            now = time.time()
            if isinstance(raw_items, list):
                for raw_item in raw_items:
                    item = _free_quota_item(raw_item, now)
                    if item is not None:
                        all_items.append(item)
        if host_ok:
            return {"ok": True, "items": all_items, "message": "查询成功",
                    "http_status": 200, "code": 0, "error_kind": "", "error_code": ""}

    return {"ok": False, "items": [],
            "message": last_net_err or "免费额度查询网络不可达",
            "error_kind": "network", "error_code": "NETWORK"}
