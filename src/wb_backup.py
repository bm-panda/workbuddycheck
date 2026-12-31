"""账号备份加密导出/导入。

把账号目录里的全部账号文件（含 token）打包成单个加密文件，便于换机迁移。
文件格式：JSON 文本，密钥由 PBKDF2-HMAC-SHA256 从密码派生，使用 AES-256-GCM
加密（AAD 绑定格式名）；明文只存在于内存中，落盘文件只有密文。密码错误或
文件损坏会明确报错，不会覆盖现有账号。
"""

import base64
import hashlib
import json
import os
import secrets
import sys
import tempfile
import time

import wb_accounts
import wb_atomic

FORMAT_NAME = "workbuddy-signin-backup"
FORMAT_VERSION = 1
KDF_NAME = "pbkdf2-sha256"
KDF_ITERATIONS = 200000
SALT_LEN = 16
NONCE_LEN = 12
AAD = b"workbuddy-signin-backup-v1"


class BackupError(RuntimeError):
    """导出/导入失败，message 可直接展示给用户。"""


def _b64e(data):
    return base64.b64encode(data).decode("ascii")


def _b64d(text):
    if not isinstance(text, str):
        raise ValueError("bad base64")
    raw = base64.b64decode(text, validate=True)
    if base64.b64encode(raw).decode("ascii") != text:
        raise ValueError("bad base64")
    return raw


def _derive_key(password, salt, iterations):
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations, dklen=32)


def _venv_site_candidates():
    """项目自带的 .venv 的 site-packages 路径（盒子用基础 Python 启动脚本时需要手动加入）。"""
    project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    venv = os.environ.get("WORKBUDDY_VENV") or os.path.join(project_dir, ".venv")
    if not os.path.isdir(venv):
        return []
    if os.name == "nt":
        return [os.path.join(venv, "Lib", "site-packages")]
    lib_dir = os.path.join(venv, "lib")
    out = []
    try:
        for name in sorted(os.listdir(lib_dir)):
            if name.startswith("python"):
                out.append(os.path.join(lib_dir, name, "site-packages"))
    except OSError:
        pass
    return out


def _ensure_venv_site_packages():
    """盒子依赖装在项目 .venv 里，但启动脚本用的是基础 Python，需把 .venv 的
    site-packages 追加到 sys.path，否则 import Crypto / cryptography 会失败。"""
    for path in _venv_site_candidates():
        if os.path.isdir(path) and path not in sys.path:
            sys.path.append(path)


def _load_aes_backend():
    """返回 ("pycryptodome", AES) 或 ("cryptography", AESGCM)；都不可用时抛出可读错误。"""
    _ensure_venv_site_packages()
    first_error = None
    try:
        from Crypto.Cipher import AES
        return "pycryptodome", AES
    except Exception as e:  # noqa: BLE001
        first_error = e
    try:
        import warnings
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        return "cryptography", AESGCM
    except Exception as e:  # noqa: BLE001
        detail = first_error or e
        raise BackupError(
            "当前 Python 环境无法加载加密库 pycryptodome（或 cryptography）：%s；"
            "请确认已安装依赖：pip install pycryptodome" % type(detail).__name__)


def _aes_gcm_encrypt(key, nonce, plaintext):
    backend, aes = _load_aes_backend()
    if backend == "pycryptodome":
        cipher = aes.new(key, aes.MODE_GCM, nonce=nonce)
        cipher.update(AAD)
        ciphertext, tag = cipher.encrypt_and_digest(plaintext)
        return ciphertext + tag
    return aes(key).encrypt(nonce, plaintext, AAD)


def _aes_gcm_decrypt(key, nonce, data):
    backend, aes = _load_aes_backend()
    if backend == "pycryptodome":
        if len(data) < 16:
            raise ValueError("ciphertext too short")
        cipher = aes.new(key, aes.MODE_GCM, nonce=nonce)
        cipher.update(AAD)
        return cipher.decrypt_and_verify(data[:-16], data[-16:])
    return aes(key).decrypt(nonce, data, AAD)


def default_backup_dir(accounts_dir=None):
    base = accounts_dir or wb_accounts.default_auth_dir()
    return os.path.join(os.path.dirname(os.path.abspath(base)), "backups")


def default_export_path(accounts_dir=None, now=None):
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    return os.path.join(default_backup_dir(accounts_dir),
                        "workbuddy-accounts-%s.wbk" % stamp)


def _collect_accounts(accounts_dir):
    base = accounts_dir or wb_accounts.default_auth_dir()
    out = []
    if not os.path.isdir(base):
        return out
    for name in sorted(os.listdir(base)):
        if not (name.startswith("workbuddy") and name.endswith(".json")):
            continue
        path = os.path.join(base, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(raw, dict):
            continue
        account = raw.get("account") if isinstance(raw.get("account"), dict) else {}
        auth = raw.get("auth") if isinstance(raw.get("auth"), dict) else {}
        if (not str(account.get("uid") or "").strip()
                or not str(auth.get("accessToken") or "").strip()):
            continue
        out.append(raw)
    return out


def _check_password(password):
    if not isinstance(password, str) or len(password) < 4:
        raise BackupError("备份密码至少需要 4 个字符")
    if len(password) > 256:
        raise BackupError("备份密码过长")


def export_accounts(accounts_dir, password, out_path=None):
    """把账号目录全部账号加密导出到单个文件，返回 {path, count, exported_at}。"""
    _check_password(password)
    accounts = _collect_accounts(accounts_dir)
    if not accounts:
        raise BackupError("没有可导出的账号")
    exported_at = int(time.time())
    plaintext = json.dumps({
        "version": FORMAT_VERSION,
        "exported_at": exported_at,
        "accounts": accounts,
    }, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    salt = secrets.token_bytes(SALT_LEN)
    nonce = secrets.token_bytes(NONCE_LEN)
    key = _derive_key(password, salt, KDF_ITERATIONS)
    ciphertext = _aes_gcm_encrypt(key, nonce, plaintext)
    doc = {
        "format": FORMAT_NAME,
        "version": FORMAT_VERSION,
        "kdf": KDF_NAME,
        "iterations": KDF_ITERATIONS,
        "salt": _b64e(salt),
        "nonce": _b64e(nonce),
        "ciphertext": _b64e(ciphertext),
        "exported_at": exported_at,
        "count": len(accounts),
    }
    path = out_path or default_export_path(accounts_dir)
    directory = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as e:
        raise BackupError("无法创建备份目录（%s）" % e) from e
    data = json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".backup-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        wb_atomic.replace_with_retry(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return {"path": path, "count": len(accounts), "exported_at": exported_at}


def read_backup(path, password):
    """读取并解密备份文件，返回 (payload, accounts)。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        raise BackupError("备份文件不存在")
    except Exception:  # noqa: BLE001
        raise BackupError("备份文件无法读取或不是合法 JSON")
    if not isinstance(doc, dict) or doc.get("format") != FORMAT_NAME:
        raise BackupError("不是 WorkBuddy 账号备份文件")
    if doc.get("version") != FORMAT_VERSION or doc.get("kdf") != KDF_NAME:
        raise BackupError("备份文件版本或加密方式不受支持")
    try:
        iterations = int(doc.get("iterations") or 0)
        salt = _b64d(doc.get("salt"))
        nonce = _b64d(doc.get("nonce"))
        ciphertext = _b64d(doc.get("ciphertext"))
    except Exception:  # noqa: BLE001
        raise BackupError("备份文件内容不完整")
    if not (10000 <= iterations <= 5000000) or len(salt) < 8 or len(nonce) != NONCE_LEN:
        raise BackupError("备份文件参数异常")
    _check_password(password)
    key = _derive_key(password, salt, iterations)
    try:
        plaintext = _aes_gcm_decrypt(key, nonce, ciphertext)
    except BackupError:
        raise
    except Exception:  # noqa: BLE001
        raise BackupError("解密失败：密码错误或备份文件已损坏")
    try:
        payload = json.loads(plaintext.decode("utf-8"))
    except Exception:  # noqa: BLE001
        raise BackupError("备份数据格式异常")
    accounts = payload.get("accounts") if isinstance(payload, dict) else None
    if not isinstance(accounts, list):
        raise BackupError("备份数据缺少账号列表")
    return payload, accounts


def import_accounts(accounts_dir, password, in_path):
    """解密备份并导入账号（同 uid 覆盖），返回 {added, updated, skipped, files}。"""
    if not in_path:
        raise BackupError("缺少备份文件路径")
    payload, accounts = read_backup(in_path, password)
    added = updated = skipped = 0
    files = []
    for raw in accounts:
        try:
            filename, existed = wb_accounts.write_account_raw(raw, accounts_dir)
        except Exception:  # noqa: BLE001
            skipped += 1
            continue
        files.append(filename)
        if existed:
            updated += 1
        else:
            added += 1
    if not files:
        raise BackupError("备份里没有可导入的有效账号")
    return {"added": added, "updated": updated, "skipped": skipped,
            "files": files, "exported_at": int(payload.get("exported_at") or 0)}
