"""错误信息与日志脱敏：抹掉可能出现在文本里的令牌、密钥与密码。

网络响应体、异常文本或服务端 msg 偶尔会带回凭据片段；展示到终端、日志或
WebUI 之前统一走这里，避免把 accessToken / refreshToken 原样泄露出去。
"""

import re

_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]*")
_KV_RE = re.compile(
    r"(?i)((?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|"
    r"x-refresh-token|authorization|password)\s*[\"']?\s*[:=]\s*[\"']?)"
    r"([^\s\"',;}\]]+)")
_LONG_RE = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_~+/-]{48,}={0,2}(?![A-Za-z0-9_-])")


def redact(text):
    """返回脱敏后的文本；非字符串转成字符串处理。"""
    if text is None:
        return ""
    out = text if isinstance(text, str) else str(text)
    if not out:
        return out
    try:
        import signin
        for secret in list(getattr(signin, "_sensitive_values", ()) or ()):
            if isinstance(secret, str) and len(secret) >= 8:
                out = out.replace(secret, "[REDACTED]")
    except Exception:  # noqa: BLE001
        pass
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _JWT_RE.sub("[REDACTED]", out)
    out = _KV_RE.sub(r"\1[REDACTED]", out)
    out = _LONG_RE.sub("[REDACTED]", out)
    return out
