"""原子文件替换：Windows 上对杀毒/客户端占用导致的瞬时失败做退避重试。

参考 WorkDaddy 的 replaceFileWithRetry：临时文件写完后，os.replace 在 Windows
可能因杀毒扫描、客户端同时读文件等返回 EPERM/EACCES/EBUSY 等瞬时错误，直接
失败会让账号池写入或切号中断。这里在 Windows 上按短退避重试多次，非 Windows
保持单次行为。
"""

import os
import time

WINDOWS_MAX_ATTEMPTS = 80
RETRY_BASE_DELAY = 0.05
RETRY_MAX_DELAY = 0.25
_TRANSIENT_ERRNOS = (11, 13, 16, 24)   # EAGAIN / EACCES / EBUSY / EMFILE
_TRANSIENT_WINERRORS = (5, 32, 33)     # ACCESS_DENIED / SHARING_VIOLATION / LOCK_VIOLATION


def _is_transient(error):
    if isinstance(error, PermissionError):
        return True
    if getattr(error, "errno", None) in _TRANSIENT_ERRNOS:
        return True
    if getattr(error, "winerror", None) in _TRANSIENT_WINERRORS:
        return True
    return False


def replace_with_retry(src, dst, attempts=None, sleep=time.sleep):
    """用 os.replace 原子替换目标；Windows 瞬时错误按短退避重试。

    失败时不删除 src，交由调用方清理临时文件；抛出最后一次异常。
    """
    if attempts is None:
        attempts = WINDOWS_MAX_ATTEMPTS if os.name == "nt" else 1
    last = None
    for attempt in range(1, attempts + 1):
        try:
            os.replace(src, dst)
            return
        except OSError as e:
            last = e
            if os.name != "nt" or not _is_transient(e) or attempt >= attempts:
                break
            if attempt == 1:
                try:
                    os.chmod(dst, 0o666)
                except OSError:
                    pass
            sleep(min(RETRY_MAX_DELAY, RETRY_BASE_DELAY + attempt * 0.01))
    raise last
