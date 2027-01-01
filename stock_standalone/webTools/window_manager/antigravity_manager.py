# -*- coding: utf-8 -*-
"""
Antigravity 账户管理与多 IDE 状态自动同步引擎
集成在桌面窗口管理器 (manage_window_layout) 架构下：
1. 本地多账户管理：识别当前激活账户、枚举本地账户配置、支持无损切换
2. 跨 IDE 双向智能同步：根据变动时序与数据新鲜度，自动双向对齐 Antigravity 与 Antigravity IDE
3. 配置文件自动持续保鲜：随着 IDE 运行产生的新 Token / UserStatus，自动同步持久化更新回本地账户 JSON 文件
4. 容灾自愈与新账户自动建档：当账户目录丢失或在任一 IDE 发现新登录账户时，全自动自愈备份并对齐数据库
5. 后台守护线程：AntigravitySyncWorker 实时监听数据库与账户目录变动，自动保鲜与对齐
"""

import os
import sys
import time
import json
import glob
import sqlite3
import logging
import threading
from datetime import datetime, timezone

logger = logging.getLogger("window_manager.antigravity")

# 1. 桌面独立客户端 Antigravity (App)
APP_DB_PATH = os.path.expandvars(r"%APPDATA%\Antigravity\User\globalStorage\state.vscdb")
APP_EXE_PATH = os.path.expandvars(r"%LOCALAPPDATA%\Programs\antigravity\Antigravity.exe")
APP_NAME = "Antigravity 客户端"
APP_TITLE = "🚀 Antigravity (桌面端)"
APP_STORAGE_PATH = os.path.expandvars(r"%APPDATA%\Antigravity\app_storage.json")
APP_CREDENTIAL_SCOPE_PATH = os.path.expandvars(r"%APPDATA%\Antigravity\credential-user-scope")
APP_LOGIN_STORAGE_KEY_NEW = "agy.onboarding.lastLoginUsername"
APP_LOGIN_STORAGE_KEY = "jetski.onboarding.lastLoginUsername"
APP_PROFILE_LOGIN_KEY = "__app_last_login_username"

# Antigravity App 的真实 OAuth 会话由 Windows Credential Manager 提供给
# LanguageServer。JSON / state.vscdb 只是辅助状态，不能单独代表切换成功。
APP_CREDENTIAL_TARGET = "gemini:antigravity"
APP_CREDENTIAL_TARGET_UNIFIED = "gemini:antigravity-unified"
APP_CREDENTIAL_TARGETS = (APP_CREDENTIAL_TARGET_UNIFIED, APP_CREDENTIAL_TARGET)
APP_PROFILE_CRED_BLOB_KEY = "__app_credential_dpapi_b64"
APP_PROFILE_CRED_USER_KEY = "__app_credential_username"
APP_PROFILE_CRED_PERSIST_KEY = "__app_credential_persist"
APP_PROFILE_CRED_TARGET_KEY = "__app_credential_target"
APP_PROFILE_CRED_SCOPE_KEY = "__app_credential_user_scope"
APP_PROFILE_VERIFIED_KEY = "__app_live_verified"

# 2. 编辑器集成环境 Antigravity IDE
IDE_DB_PATH = os.path.expandvars(r"%APPDATA%\Antigravity IDE\User\globalStorage\state.vscdb")
IDE_EXE_PATH = r"D:\JohnsonProgram\AntigravityIDE\Antigravity IDE.exe"
IDE_NAME = "Antigravity IDE"
IDE_TITLE = "💻 Antigravity IDE (开发环境)"

# 兼容既有全局常量引用
OLD_DB_PATH = APP_DB_PATH
NEW_DB_PATH = IDE_DB_PATH
ACCOUNTS_DIR = os.path.expandvars(r"%USERPROFILE%\.antigravity-agent\antigravity-accounts")

SYNC_KEYS = [
    'antigravityAuthStatus',
    'oauthToken',
    'userStatus',
    'antigravityOnboarding',
    'antigravityUnifiedStateSync.oauthToken',
    'antigravityUnifiedStateSync.userStatus',
]

# Antigravity 桌面客户端额外依赖 profileUrl；Antigravity IDE 继续严格使用
# 上面的 legacy SYNC_KEYS，不共享这个字段，避免两套实现互相污染。
APP_SYNC_KEYS = [
    'antigravity.profileUrl',
    *SYNC_KEYS,
    'antigravityUnifiedStateSync.modelCredits',
]


def _collect_sync_data(data: dict, keys) -> dict:
    if not data:
        return {}
    return {k: data[k] for k in keys if k in data and data[k] is not None}


def _read_app_storage() -> dict:
    if not os.path.exists(APP_STORAGE_PATH):
        return {}
    try:
        with open(APP_STORAGE_PATH, "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"读取 Antigravity app_storage.json 失败: {e}")
        return {}


def _get_app_login_username() -> str:
    """读取 App 当前登录邮箱：优先新版 agy.onboarding.lastLoginUsername，回退旧版 jetski 键。"""
    st = _read_app_storage()
    value = st.get(APP_LOGIN_STORAGE_KEY_NEW) or st.get(APP_LOGIN_STORAGE_KEY) or ""
    return str(value).strip().lower()


def _write_app_login_username(email: str) -> bool:
    email = str(email or "").strip()
    if not email:
        return False
    data = _read_app_storage()
    data[APP_LOGIN_STORAGE_KEY_NEW] = email
    data[APP_LOGIN_STORAGE_KEY] = email
    try:
        ensure_db_dir(APP_STORAGE_PATH)
        temp = APP_STORAGE_PATH + f".tmp_{int(time.time() * 1000)}"
        with open(temp, "w", encoding="utf-8") as fp:
            json.dump(data, fp, indent=2, ensure_ascii=False)
        os.replace(temp, APP_STORAGE_PATH)
        return True
    except Exception as e:
        logger.error(f"写入 Antigravity app_storage.json 登录账号失败: {e}")
        return False


def _read_app_credential_scope() -> str:
    """读取 %APPDATA%\\Antigravity\\credential-user-scope。"""
    if not os.path.exists(APP_CREDENTIAL_SCOPE_PATH):
        return ""
    try:
        with open(APP_CREDENTIAL_SCOPE_PATH, "r", encoding="utf-8", errors="ignore") as fp:
            return fp.read().strip()
    except Exception:
        return ""


def _write_app_credential_scope(scope: str) -> bool:
    """原子写回 %APPDATA%\\Antigravity\\credential-user-scope。"""
    scope = str(scope or "").strip()
    if not scope:
        return False
    try:
        ensure_db_dir(APP_CREDENTIAL_SCOPE_PATH)
        temp = APP_CREDENTIAL_SCOPE_PATH + f".tmp_{int(time.time() * 1000)}"
        with open(temp, "w", encoding="utf-8") as fp:
            fp.write(scope)
        os.replace(temp, APP_CREDENTIAL_SCOPE_PATH)
        return True
    except Exception as e:
        logger.warning(f"写入 Antigravity credential-user-scope 失败: {e}")
        return False


def _capture_app_credential_snapshot() -> dict:
    """读取当前 App 系统凭据并用当前 Windows 用户的 DPAPI 再加密保存。"""
    if sys.platform != "win32":
        return {}
    import base64
    import ctypes
    from ctypes import wintypes

    raw_bytes = None
    username = ""
    persist = 2
    matched_target = ""

    # 1. 优先使用 Windows 原生 Advapi32.dll CredReadW (对 PyInstaller 打包环境 100% 免疫，无需任何外部依赖)
    # 依次尝试新版 (gemini:antigravity-unified) 与旧版 (gemini:antigravity) 凭据目标
    advapi32 = None
    CREDENTIALW_READ = None
    try:
        advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)

        class CREDENTIALW_READ(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR),
            ]

        advapi32.CredReadW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(CREDENTIALW_READ))
        ]
        advapi32.CredReadW.restype = wintypes.BOOL
        advapi32.CredFree.argtypes = [ctypes.c_void_p]
    except Exception as e:
        logger.debug(f"初始化 Advapi32.CredReadW 失败: {e}")
        advapi32 = None

    for target in APP_CREDENTIAL_TARGETS:
        if advapi32 is not None and CREDENTIALW_READ is not None:
            try:
                pcred = ctypes.POINTER(CREDENTIALW_READ)()
                if advapi32.CredReadW(target, 1, 0, ctypes.byref(pcred)):
                    cred = pcred.contents
                    raw_bytes = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
                    username = str(cred.UserName or "")
                    persist = int(cred.Persist or 2)
                    matched_target = target
                    advapi32.CredFree(pcred)
                    break
                else:
                    last_err = ctypes.get_last_error()
                    logger.debug(f"Advapi32.CredReadW({target}) 返回 False (GetLastError={last_err})")
            except Exception as e:
                logger.debug(f"Advapi32.CredReadW({target}) 读取凭据异常: {e}")

        # 2. 备用路径：如果 ctypes 读取失败，尝试通过 win32cred 读取
        if not raw_bytes:
            try:
                import win32cred
                cred = win32cred.CredRead(
                    target, win32cred.CRED_TYPE_GENERIC, 0
                )
                blob = cred.get("CredentialBlob")
                if isinstance(blob, str):
                    raw_bytes = blob.encode("utf-16-le")
                elif isinstance(blob, memoryview):
                    raw_bytes = blob.tobytes()
                elif blob:
                    raw_bytes = bytes(blob)
                username = str(cred.get("UserName") or "")
                persist = int(cred.get("Persist") or 2)
                if raw_bytes:
                    matched_target = target
                    break
            except Exception as e:
                logger.debug(f"win32cred.CredRead({target}) 备用读取失败: {e}")

    if not raw_bytes:
        logger.warning(
            f"读取 Antigravity Windows 安全凭据失败: 未能从系统凭据管理器读取到 {' / '.join(APP_CREDENTIAL_TARGETS)}"
        )
        return {}

    # 3. 使用 Windows 原生 Crypt32.dll CryptProtectData 进行 DPAPI 加密 (打包安全且无需 pywin32 模块依赖)
    protected_bytes = None
    try:
        crypt32 = ctypes.WinDLL("Crypt32.dll", use_last_error=True)
        kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

        in_buf = (ctypes.c_byte * len(raw_bytes)).from_buffer_copy(raw_bytes)
        in_blob = DATA_BLOB(len(raw_bytes), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
        out_blob = DATA_BLOB()

        if crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            "Antigravity App account credential backup",
            None, None, None, 0,
            ctypes.byref(out_blob)
        ):
            protected_bytes = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            kernel32.LocalFree(out_blob.pbData)
        else:
            last_err = ctypes.get_last_error()
            logger.debug(f"Crypt32.CryptProtectData 返回 False (GetLastError={last_err})")
    except Exception as e:
        logger.debug(f"Crypt32.CryptProtectData 异常: {e}")

    # 4. 备用 DPAPI 加密：win32crypt
    if not protected_bytes:
        try:
            import win32crypt
            protected_bytes = win32crypt.CryptProtectData(
                raw_bytes,
                "Antigravity App account credential backup",
                None, None, None, 0,
            )
        except Exception as e:
            logger.debug(f"win32crypt.CryptProtectData 备用加密失败: {e}")

    if not protected_bytes:
        logger.warning("对 Antigravity 安全凭据执行 DPAPI 加密失败")
        return {}

    snap = {
        APP_PROFILE_CRED_BLOB_KEY: base64.b64encode(protected_bytes).decode("ascii"),
        APP_PROFILE_CRED_USER_KEY: username,
        APP_PROFILE_CRED_PERSIST_KEY: persist,
        APP_PROFILE_CRED_TARGET_KEY: matched_target or APP_CREDENTIAL_TARGET,
    }
    scope_val = _read_app_credential_scope()
    if scope_val:
        snap[APP_PROFILE_CRED_SCOPE_KEY] = scope_val
    return snap


def _write_generic_credential_blob(target: str, username: str, blob: bytes, persist: int = 2) -> bool:
    """通过 Win32 CredWriteW 写回不透明凭据 blob；不解析、不输出凭据内容。"""
    if sys.platform != "win32" or not target or not blob:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        class CREDENTIALW(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR),
            ]

        blob_buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        credential = CREDENTIALW()
        credential.Flags = 0
        credential.Type = 1  # CRED_TYPE_GENERIC
        credential.TargetName = target
        credential.Comment = None
        credential.LastWritten = wintypes.FILETIME(0, 0)
        credential.CredentialBlobSize = len(blob)
        credential.CredentialBlob = ctypes.cast(
            blob_buffer, ctypes.POINTER(ctypes.c_ubyte)
        )
        credential.Persist = int(persist or 2)
        credential.AttributeCount = 0
        credential.Attributes = None
        credential.TargetAlias = None
        credential.UserName = str(username or "")

        advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        advapi32.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wintypes.DWORD]
        advapi32.CredWriteW.restype = wintypes.BOOL
        if advapi32.CredWriteW(ctypes.byref(credential), 0):
            return True
        last_err = ctypes.get_last_error()
        logger.warning(f"Advapi32.CredWriteW 返回 False (GetLastError={last_err})")
    except Exception as e:
        logger.debug(f"Advapi32.CredWriteW 写回异常: {e}")

    # 备用路径：win32cred
    try:
        import win32cred
        cred_dict = {
            "Type": win32cred.CRED_TYPE_GENERIC,
            "TargetName": target,
            "UserName": str(username or ""),
            "CredentialBlob": blob,
            "Persist": int(persist or win32cred.CRED_PERSIST_LOCAL_MACHINE),
        }
        win32cred.CredWrite(cred_dict, 0)
        return True
    except Exception as e:
        logger.error(f"恢复 Antigravity Windows 安全凭据失败: {e}")
        return False


def _unprotect_dpapi_blob(b64_str: str) -> bytes:
    """使用 Windows DPAPI 解密保存的凭据密文（纯内存返回，绝不记录日志）。"""
    if not b64_str:
        return b""
    import base64
    try:
        protected = base64.b64decode(b64_str)
    except Exception:
        return b""
    blob = b""
    try:
        import ctypes
        from ctypes import wintypes
        crypt32 = ctypes.WinDLL("Crypt32.dll", use_last_error=True)
        kernel32 = ctypes.WinDLL("Kernel32.dll", use_last_error=True)

        class DATA_BLOB(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

        in_buf = (ctypes.c_byte * len(protected)).from_buffer_copy(protected)
        in_blob = DATA_BLOB(len(protected), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_byte)))
        out_blob = DATA_BLOB()

        if crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None, None, None, None, 0,
            ctypes.byref(out_blob)
        ):
            blob = ctypes.string_at(out_blob.pbData, out_blob.cbData)
            kernel32.LocalFree(out_blob.pbData)
    except Exception:
        pass
    if not blob:
        try:
            import win32crypt
            _, blob = win32crypt.CryptUnprotectData(protected, None, None, None, 0)
        except Exception:
            pass
    return blob or b""


def _extract_credential_id_token_email(cred_or_profile: dict) -> str:
    """从 DPAPI 凭据快照中读取 id_token_email（防张冠李戴污染校验）。"""
    if not cred_or_profile or not cred_or_profile.get(APP_PROFILE_CRED_BLOB_KEY):
        return ""
    blob = _unprotect_dpapi_blob(cred_or_profile.get(APP_PROFILE_CRED_BLOB_KEY, ""))
    if not blob:
        return ""
    try:
        obj = json.loads(blob.decode("utf-8", errors="ignore"))
        if isinstance(obj, dict):
            return str(obj.get("id_token_email") or "").strip().lower()
    except Exception:
        pass
    return ""


def _inspect_credential_snapshot_health(cred_or_profile: dict) -> dict:
    """只读检查 DPAPI 凭据快照的元数据健康度（不输出任何 token 内容）。"""
    result = {
        "ok": False,
        "id_token_email": "",
        "has_refresh_token": False,
        "expiry_iso": "",
        "is_expired": False,
        "expired_days": 0.0,
        "writer_id": "",
    }
    if not cred_or_profile or not cred_or_profile.get(APP_PROFILE_CRED_BLOB_KEY):
        return result
    blob = _unprotect_dpapi_blob(cred_or_profile.get(APP_PROFILE_CRED_BLOB_KEY, ""))
    if not blob:
        return result
    try:
        obj = json.loads(blob.decode("utf-8", errors="ignore"))
        if not isinstance(obj, dict):
            return result
        result["ok"] = True
        result["id_token_email"] = str(obj.get("id_token_email") or "").strip().lower()
        result["writer_id"] = str(obj.get("writer_id") or "")
        tok = obj.get("token")
        if isinstance(tok, dict):
            result["has_refresh_token"] = bool(tok.get("refresh_token"))
            exp_raw = str(tok.get("expiry") or tok.get("expires_at") or tok.get("expiry_date") or "").strip()
            result["expiry_iso"] = exp_raw
            if exp_raw:
                try:
                    # 兼容 Python 3.9 fromisoformat（截断超过6位的小数秒，如 2899720）
                    norm = exp_raw.replace("Z", "+00:00")
                    if "." in norm:
                        head, rest = norm.split(".", 1)
                        tz_idx = max(rest.find("+"), rest.find("-"))
                        if tz_idx != -1:
                            frac, tz = rest[:tz_idx], rest[tz_idx:]
                            norm = f"{head}.{frac[:6]}{tz}"
                    dt = datetime.fromisoformat(norm)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    now = datetime.now(timezone.utc)
                    delta = (now - dt.astimezone(timezone.utc)).total_seconds()
                    if delta > 0:
                        result["is_expired"] = True
                        result["expired_days"] = round(delta / 86400.0, 1)
                except Exception:
                    pass
    except Exception:
        pass
    return result


def _read_credential_blob(target: str):
    """只读指定 Windows 通用凭据；返回 (UserName, blob, persist)，不存在返回 None。"""
    if sys.platform != "win32" or not target:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class CREDENTIALW_READ(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR),
            ]

        advapi32 = ctypes.WinDLL("Advapi32.dll", use_last_error=True)
        advapi32.CredReadW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.POINTER(ctypes.POINTER(CREDENTIALW_READ))
        ]
        advapi32.CredReadW.restype = wintypes.BOOL
        advapi32.CredFree.argtypes = [ctypes.c_void_p]

        pcred = ctypes.POINTER(CREDENTIALW_READ)()
        if advapi32.CredReadW(target, 1, 0, ctypes.byref(pcred)):
            cred = pcred.contents
            blob = ctypes.string_at(cred.CredentialBlob, cred.CredentialBlobSize)
            username = str(cred.UserName or "")
            persist = int(cred.Persist or 2)
            advapi32.CredFree(pcred)
            if blob:
                return username, blob, persist
    except Exception as e:
        logger.debug(f"Advapi32 读取凭据 {target} 异常: {e}")

    try:
        import win32cred
        cred = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC, 0)
        blob = cred.get("CredentialBlob")
        if isinstance(blob, str):
            blob = blob.encode("utf-16-le")
        elif isinstance(blob, memoryview):
            blob = blob.tobytes()
        elif blob:
            blob = bytes(blob)
        if blob:
            return (
                str(cred.get("UserName") or ""),
                blob,
                int(cred.get("Persist") or 2),
            )
    except Exception as e:
        logger.debug(f"win32cred 读取凭据 {target} 失败: {e}")
    return None


def _active_app_credential_target() -> str:
    """返回当前 Antigravity 客户端真正读取的凭据目标名。

    新版客户端（--standalone LanguageServer）只认 gemini:antigravity-unified，
    旧版只认 gemini:antigravity。这里以系统里实际存在的凭据为证据；
    两者都不存在时按新版默认 unified，绝不回落到旧目标造成“写了个没人读的名字”。
    """
    if _read_credential_blob(APP_CREDENTIAL_TARGET_UNIFIED):
        return APP_CREDENTIAL_TARGET_UNIFIED
    if _read_credential_blob(APP_CREDENTIAL_TARGET):
        return APP_CREDENTIAL_TARGET
    return APP_CREDENTIAL_TARGET_UNIFIED


def _read_active_credential_email() -> str:
    """从客户端真正读取的凭据中解析 id_token_email（离线唯一可信的会话身份）。"""
    got = _read_credential_blob(_active_app_credential_target())
    if not got:
        return ""
    _, blob, _ = got
    try:
        obj = json.loads(blob.decode("utf-8", errors="ignore"))
        if isinstance(obj, dict):
            return str(obj.get("id_token_email") or "").strip().lower()
    except Exception:
        pass
    return ""


def _normalize_credential_blob(blob: bytes, target: str) -> bytes:
    """把历史快照的凭据 blob 规整为目标客户端所需的 schema。

    新版 unified 目标要求 unified=true；旧目标不认这个字段。解析失败时原样写回，
    由后续在线校验如实报告失败，不做静默猜测。
    """
    if not blob:
        return blob
    try:
        obj = json.loads(blob.decode("utf-8", errors="ignore"))
    except Exception:
        return blob
    if not isinstance(obj, dict):
        return blob

    changed = False
    if target == APP_CREDENTIAL_TARGET_UNIFIED:
        if obj.get("unified") is not True:
            obj["unified"] = True
            changed = True
    elif "unified" in obj:
        obj.pop("unified", None)
        changed = True

    if not changed:
        return blob
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _restore_app_credential_snapshot(profile: dict, target: str = "") -> bool:
    if not profile or not profile.get(APP_PROFILE_CRED_BLOB_KEY):
        return False
    blob = _unprotect_dpapi_blob(profile[APP_PROFILE_CRED_BLOB_KEY])
    if not blob:
        logger.error("解密 Antigravity App 安全凭据失败: DPAPI 未能解密数据")
        return False

    # 必须写入“客户端当前真正读取的凭据名”。沿用快照采集时的旧目标会让新版客户端
    # 完全忽略本次写入，界面显示成功但账号没有任何变化。
    resolved_target = (target or "").strip() or _active_app_credential_target()
    blob = _normalize_credential_blob(blob, resolved_target)

    username = str(profile.get(APP_PROFILE_CRED_USER_KEY) or "")
    if resolved_target == APP_CREDENTIAL_TARGET_UNIFIED:
        username = "antigravity-unified"
    elif resolved_target == APP_CREDENTIAL_TARGET:
        username = "antigravity"

    ok = _write_generic_credential_blob(
        resolved_target,
        username,
        blob,
        int(profile.get(APP_PROFILE_CRED_PERSIST_KEY, 2) or 2),
    )
    if ok:
        scope_val = str(profile.get(APP_PROFILE_CRED_SCOPE_KEY) or "").strip()
        if scope_val:
            _write_app_credential_scope(scope_val)
        logger.info(f"已写入 Antigravity App 系统凭据目标: {resolved_target}")
    return ok


def _has_app_credential_snapshot(profile: dict) -> bool:
    return bool(
        profile
        and profile.get(APP_PROFILE_VERIFIED_KEY)
        and profile.get(APP_PROFILE_CRED_BLOB_KEY)
    )


APP_PROFILES_DIRNAME = "app_profiles"


def _app_profile_path(email: str, accounts_dir: str = ACCOUNTS_DIR) -> str:
    return os.path.join(accounts_dir, APP_PROFILES_DIRNAME, f"{email}.json")


def _load_app_profile(email: str, accounts_dir: str = ACCOUNTS_DIR) -> dict:
    path = _app_profile_path(email, accounts_dir)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception:
        return {}


def _save_app_profile(
    email: str,
    data: dict,
    accounts_dir: str = ACCOUNTS_DIR,
    credential_snapshot: dict = None,
    live_verified: bool = None,
) -> str:
    profile_dir = os.path.join(accounts_dir, APP_PROFILES_DIRNAME)
    os.makedirs(profile_dir, exist_ok=True)
    path = _app_profile_path(email, accounts_dir)
    temp = path + f".tmp_{int(time.time() * 1000)}"

    # 保留已有安全凭据快照；普通状态刷新不能把它覆盖掉。
    snapshot = _load_app_profile(email, accounts_dir)
    for key, value in _collect_sync_data(data, APP_SYNC_KEYS).items():
        snapshot[key] = value
    snapshot[APP_PROFILE_LOGIN_KEY] = str(email or "").strip().lower()

    if credential_snapshot:
        snapshot.update(credential_snapshot)
    if live_verified is not None:
        snapshot[APP_PROFILE_VERIFIED_KEY] = bool(live_verified)

    with open(temp, "w", encoding="utf-8") as fp:
        json.dump(snapshot, fp, indent=2, ensure_ascii=False)
    os.replace(temp, path)
    return path


def _find_saved_account_without_autosync(target: str, accounts_dir: str = ACCOUNTS_DIR):
    """App 专用账户查找：只读共享 JSON，绝不触发 list_accounts() 的跨库自愈。"""
    target_clean = (target or "").strip().lower()
    for fpath in glob.glob(os.path.join(accounts_dir, "*.json")):
        try:
            with open(fpath, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            detail = parse_account_detail(data.get("antigravityAuthStatus"))
            email = (detail.get("email") or "").strip()
            name = (detail.get("name") or "").strip()
            if (
                os.path.normpath(fpath).lower() == os.path.normpath(target).lower()
                or email.lower() == target_clean
                or target_clean in email.lower()
                or target_clean in name.lower()
            ):
                return {
                    "email": email,
                    "name": name,
                    "file_path": fpath,
                    "filename": os.path.basename(fpath),
                    "data": data,
                    "masked_summary": f"{name} <{mask_email(email)}>".strip(),
                }
        except Exception:
            continue
    return None


def _pid_belongs_to_app(pid: int) -> bool:
    """判断 LanguageServer/子进程是否属于桌面 App，而不是 Antigravity IDE。"""
    try:
        import psutil
        proc = psutil.Process(int(pid))
        app_exe = os.path.normcase(os.path.normpath(APP_EXE_PATH))
        ide_exe = os.path.normcase(os.path.normpath(IDE_EXE_PATH))
        for _ in range(12):
            try:
                name = (proc.name() or "").lower()
                exe = proc.exe() or ""
            except Exception:
                name, exe = "", ""
            exe_norm = os.path.normcase(os.path.normpath(exe)) if exe else ""
            if exe_norm == ide_exe or "antigravity ide" in name:
                return False
            if exe_norm == app_exe or name == "antigravity.exe":
                return True
            parent = proc.parent()
            if parent is None:
                break
            proc = parent
    except Exception:
        pass
    return False


def _extract_unified_user_status_proto_b64(raw_val) -> str:
    """从 antigravityUnifiedStateSync.userStatus 提取内层 userStatusProto 的 base64 串。"""
    if not raw_val or not isinstance(raw_val, str):
        return ""
    try:
        import base64, re
        outer = base64.b64decode(raw_val)
        runs = re.findall(rb"[A-Za-z0-9+/=]{100,}", outer)
        if not runs:
            return ""
        # 取最长的一段内层 base64
        best = max(runs, key=len)
        return best.decode("ascii", errors="ignore")
    except Exception:
        return ""


def _extract_db_app_email_and_b64(db_data: dict) -> tuple:
    """从 state.vscdb 同时提取 (email, best_proto_b64)，兼容新版 UnifiedStateSync 与旧版 AuthStatus。"""
    if not db_data or not isinstance(db_data, dict):
        return "", ""
    auth_raw = db_data.get("antigravityAuthStatus")
    auth_detail = parse_account_detail(auth_raw) if auth_raw else {}
    auth_email = (auth_detail.get("email") or "").strip().lower()
    auth_b64 = _extract_proto_b64(auth_raw)

    unified_raw = db_data.get("antigravityUnifiedStateSync.userStatus") or ""
    unified_b64 = _extract_unified_user_status_proto_b64(unified_raw)
    unified_email = ""
    if unified_b64:
        try:
            import base64, re
            raw_bytes = base64.b64decode(unified_b64)
            m = re.search(rb"([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})", raw_bytes)
            if m:
                unified_email = m.group(1).decode("ascii", errors="ignore").strip().lower()
        except Exception:
            pass

    email = unified_email or auth_email
    # 优先使用含模型最多的 proto（新版 antigravityUnifiedStateSync.userStatus 通常更新更全）
    best_b64 = unified_b64 if len(unified_b64) > len(auth_b64) else (auth_b64 or unified_b64)
    return email, best_b64


def _has_app_standalone_language_server() -> bool:
    """检测 Antigravity App 是否已拉起新版 --standalone LanguageServer 进程。

    注意：Windows 下严禁在 psutil.process_iter 中传入 'cmdline'，否则会对全系统所有
    进程逐一打开句柄读 PEB，遇到安全/挂起进程会在内核态长期卡死。必须先按 name 过滤。
    """
    try:
        import psutil
        for p in psutil.process_iter(['pid', 'name']):
            try:
                pname = (p.info.get('name') or '').lower()
                if 'language_server' not in pname:
                    continue
                cmd = p.info['cmdline'] if 'cmdline' in p.info else (p.cmdline() or [])
                has_csrf = any(
                    c == '--csrf_token' or c.startswith('--csrf_token=')
                    for c in cmd
                )
                if not has_csrf and '--standalone' in cmd and _pid_belongs_to_app(p.info['pid']):
                    return True
            except Exception:
                continue
    except Exception:
        pass
    return False


def _verify_app_standalone_session(expected_email: str = "") -> str:
    """
    校验新版 Antigravity App (2.35.1+ --standalone) 的真实在线会话：
    1. Antigravity.exe 主进程运行中；
    2. 邮箱来源：必须是客户端真正读取的 Windows 凭据 id_token_email。
       app_storage.json / state.vscdb 都是本程序自己会写的东西，读它们等于自证成功，
       会造成“提示切换成功但账号没变”的假阳性，这里一律不作为判定依据；
    3. 若指定 expected_email 则识别出的邮箱必须匹配。

    不再强制要求 --standalone LanguageServer：不同小版本拉起参数不一致，
    卡这一条会把“其实已经切好”误判成失败并触发回滚。进程在跑 + 凭据一致
    已足以证明重启后的会话归属。
    """
    if not _is_antigravity_app_running():
        return ""

    resolved = _read_active_credential_email()
    if not resolved:
        return ""

    exp = str(expected_email or "").strip().lower()
    if exp and resolved != exp:
        return ""
    return resolved


def _probe_app_live_email(timeout: float = 0.5) -> str:
    """从 App 自己的 LanguageServer GetUserStatus 回读真实在线邮箱（兼容 Standalone daemon 发现）。"""
    try:
        result = fetch_antigravity_quotas(target_email="", timeout=timeout)
        discovered = result.get("all_accounts_quotas") or {}
        for email, info in discovered.items():
            pid = info.get("target_pid")
            if pid and _pid_belongs_to_app(pid):
                return str(email or "").strip().lower()
        pid = result.get("target_pid")
        if result.get("success") and pid and _pid_belongs_to_app(pid):
            return str(result.get("account_email") or "").strip().lower()
        # 仅当 RPC 未能直接返回有效 target_pid（例如 daemon 文件尚未写出）时，回退多因子会话校验
        if result.get("mode") in ("not_running", "standalone_no_csrf", "standalone_snapshot"):
            standalone_email = _verify_app_standalone_session()
            if standalone_email:
                return standalone_email
    except Exception as e:
        logger.debug(f"App 在线账户探针失败: {type(e).__name__}")
    return ""


def _get_app_processes() -> list:
    try:
        import psutil
        result = []
        app_exe = os.path.normcase(os.path.normpath(APP_EXE_PATH))
        ide_exe = os.path.normcase(os.path.normpath(IDE_EXE_PATH))
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                name = (proc.info.get("name") or "").lower()
                if "antigravity" not in name:
                    continue
                if "antigravity ide" in name:
                    continue
                try:
                    exe = proc.exe() or ""
                except Exception:
                    exe = ""
                exe_norm = os.path.normcase(os.path.normpath(exe)) if exe else ""
                if exe_norm == ide_exe:
                    continue
                if exe_norm == app_exe or name == "antigravity.exe":
                    result.append(proc)
            except Exception:
                continue
        return result
    except Exception:
        return []


def _is_antigravity_app_running() -> bool:
    """快速判断桌面 Antigravity App 是否仍有主进程存活。"""
    return bool(_get_antigravity_running_flags()[0])


def _wait_for_antigravity_app_stopped(timeout: float = 7.0) -> bool:
    """等待旧 App 完全退出；切换账户时禁止旧实例未退净就启动新实例。"""
    deadline = time.monotonic() + max(0.5, float(timeout))
    while time.monotonic() < deadline:
        if not _is_antigravity_app_running():
            # Electron/文件锁释放留一个很短的稳定窗口。
            time.sleep(0.12)
            return not _is_antigravity_app_running()
        time.sleep(0.10)
    return not _is_antigravity_app_running()


def _stop_antigravity_app(timeout: float = 5.0) -> bool:
    """仅关闭桌面 App 进程树，并确认 Antigravity.exe 已完全退出。"""
    try:
        import psutil
        roots = _get_app_processes()

        # 正常路径：按已识别的 Electron 根进程及其子树优雅结束。
        if roots:
            targets = {}
            for root in roots:
                targets[root.pid] = root
                try:
                    for child in root.children(recursive=True):
                        targets[child.pid] = child
                except Exception:
                    pass
            procs = list(targets.values())
            for proc in reversed(procs):
                try:
                    proc.terminate()
                except Exception:
                    pass
            _, alive = psutil.wait_procs(procs, timeout=max(0.5, timeout))
            for proc in alive:
                try:
                    proc.kill()
                except Exception:
                    pass
            if alive:
                psutil.wait_procs(alive, timeout=2.0)

        # 容灾路径：原生检测仍显示 App 存活，但 psutil 没拿到对象时，
        # 用精确镜像名强制结束 Antigravity.exe；不会匹配 Antigravity IDE.exe。
        if _is_antigravity_app_running():
            try:
                import subprocess
                subprocess.run(
                    ["taskkill", "/IM", "Antigravity.exe", "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=3.0,
                    check=False,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
            except Exception:
                pass

        return _wait_for_antigravity_app_stopped(timeout=max(2.0, timeout))
    except Exception as e:
        logger.error(f"关闭 Antigravity App 失败: {type(e).__name__}")
        return False


def _launch_antigravity_app() -> bool:
    if not os.path.exists(APP_EXE_PATH):
        logger.error(f"未找到 Antigravity App: {APP_EXE_PATH}")
        return False
    try:
        import subprocess
        try:
            from .antigravity_autostart import resolve_antigravity_launch_args
            launch_args = resolve_antigravity_launch_args(APP_EXE_PATH)
        except Exception:
            launch_args = []
        cmd = [APP_EXE_PATH, *launch_args]
        creationflags = 0
        if sys.platform == "win32":
            creationflags = (
                getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
            )
        subprocess.Popen(
            cmd,
            cwd=os.path.dirname(APP_EXE_PATH) or None,
            close_fds=True,
            creationflags=creationflags,
        )
        logger.info(f"启动 Antigravity App: {cmd}")
        return True
    except Exception as e:
        logger.error(f"启动 Antigravity App 失败: {type(e).__name__}")
        return False


def _wait_for_app_live_email(expected_email: str, timeout: float = 10.0) -> str:
    """等待 App 在线并返回真实 LanguageServer 回读邮箱（优先 RPC，绝不盲信刚写入的本地文件）。"""
    expected = str(expected_email or "").strip().lower()
    deadline = time.monotonic() + max(1.0, timeout)
    last_email = ""
    while time.monotonic() < deadline:
        last_email = _probe_app_live_email(timeout=0.45)
        if last_email and (not expected or last_email == expected):
            return last_email
        time.sleep(0.35)
    return last_email


def mask_email(email: str) -> str:
    """邮箱脱敏打码函数，保护隐私显示"""
    if not email or "@" not in email:
        return email or "None"
    parts = email.split("@")
    if len(parts) != 2:
        return email
    local, domain = parts[0], parts[1]
    if len(local) <= 1:
        return f"{local}*@{domain}"
    elif len(local) == 2:
        return f"{local[0]}*@{domain}"
    else:
        return f"{local[0]}***{local[-1]}@{domain}"


def ensure_db_dir(path: str):
    os.makedirs(os.path.dirname(path), exist_ok=True)


def read_db_data(db_path: str):
    if not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ItemTable'")
        if not cur.fetchone():
            conn.close()
            return None
        cur.execute("SELECT key, value FROM ItemTable")
        data = {k: v for k, v in cur.fetchall()}
        conn.close()
        return data
    except Exception as e:
        logger.warning(f"读取数据库异常 ({db_path}): {e}")
        return None


def write_db_data(db_path: str, data_dict: dict) -> int:
    ensure_db_dir(db_path)
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        updated = 0
        for k, v in data_dict.items():
            cur.execute("INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)", (k, v))
            updated += 1
        conn.commit()
        conn.close()
        return updated
    except Exception as e:
        logger.error(f"写入数据库失败 ({db_path}): {e}")
        return 0


def _replace_app_sync_state(db_path: str, data_dict: dict) -> int:
    """仅替换 App 固定账户字段；不碰 IDE，也不清理其它命名空间。"""
    state = _collect_sync_data(data_dict, APP_SYNC_KEYS)
    ensure_db_dir(db_path)
    try:
        conn = sqlite3.connect(db_path, timeout=5)
        cur = conn.cursor()
        cur.execute("CREATE TABLE IF NOT EXISTS ItemTable (key TEXT PRIMARY KEY, value TEXT)")
        placeholders = ",".join("?" for _ in APP_SYNC_KEYS)
        cur.execute(
            f"DELETE FROM ItemTable WHERE key IN ({placeholders})",
            tuple(APP_SYNC_KEYS),
        )
        for k, v in state.items():
            cur.execute(
                "INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                (k, v),
            )
        conn.commit()
        conn.close()
        return len(state)
    except Exception as e:
        logger.error(f"替换 Antigravity App 账户状态失败 ({db_path}): {e}")
        return 0


def extract_account_summary(auth_val) -> str:
    if not auth_val:
        return "None"
    try:
        d = json.loads(auth_val) if isinstance(auth_val, str) else auth_val
        email = d.get("email", "unknown_email")
        name = d.get("name", "unknown_name")
        return f"{name} ({email})"
    except Exception:
        return f"Token(len={len(str(auth_val))})"


def parse_account_detail(auth_val) -> dict:
    if not auth_val:
        return {}
    try:
        d = json.loads(auth_val) if isinstance(auth_val, str) else auth_val
        return {
            "email": d.get("email", ""),
            "name": d.get("name", ""),
            "has_api_key": bool(d.get("apiKey")),
            "raw": d
        }
    except Exception:
        return {}


def auto_backup_new_accounts_from_databases(accounts_dir: str = ACCOUNTS_DIR) -> list:
    """
    【容灾与新账户自愈核心】：
    当本地账户目录缺失、文件损坏，或者用户在 Antigravity / Antigravity IDE 中新登录了任何账户，
    系统自动扫描目标数据库和源数据库，识别未收录的新账户并自动在账户库中创建备份，
    同时在单边数据库损坏或丢失时实现跨数据库自愈恢复！
    """
    os.makedirs(accounts_dir, exist_ok=True)
    discovered = []

    # 优先检查目标库(Antigravity IDE)，再检查源库(Antigravity)
    db_candidates = [
        ("Antigravity IDE (目标库)", NEW_DB_PATH, OLD_DB_PATH),
        ("Antigravity (源库)", OLD_DB_PATH, NEW_DB_PATH)
    ]

    for db_desc, db_path, peer_db_path in db_candidates:
        if not os.path.exists(db_path):
            continue
        data = read_db_data(db_path)
        if not data or not data.get("antigravityAuthStatus"):
            continue

        detail = parse_account_detail(data.get("antigravityAuthStatus"))
        email = detail.get("email")
        if not email:
            continue

        acc_file = os.path.join(accounts_dir, f"{email}.json")
        # 1. 如果账户文件在本地账户库中不存在，自动建立新账户备份！
        if not os.path.exists(acc_file):
            content_map = {}
            for k in [
                'antigravityAuthStatus',
                'antigravityUnifiedStateSync.oauthToken',
                'antigravityUnifiedStateSync.userStatus',
                'oauthToken',
                'userStatus',
                'antigravityOnboarding',
            ]:
                if k in data and data[k] is not None:
                    content_map[k] = data[k]

            try:
                temp_file = acc_file + f".tmp_{int(time.time() * 1000)}"
                with open(temp_file, "w", encoding="utf-8") as fp:
                    json.dump(content_map, fp, indent=2, ensure_ascii=False)
                os.replace(temp_file, acc_file)

                name = detail.get("name") or "Antigravity User"
                msg = f"【容灾自愈】从 {db_desc} 自动识别新账户 [{name} ({email})] 并建立本地备份！"
                logger.info(msg)
                discovered.append((email, name, acc_file, msg))
            except Exception as e:
                logger.error(f"自动备份新账户失败 ({email}): {e}")

        # 2. 如果对方数据库不存在或严重损坏，执行跨库自愈同步
        peer_data = read_db_data(peer_db_path) if os.path.exists(peer_db_path) else None
        if not peer_data or not peer_data.get("antigravityAuthStatus"):
            try:
                keys_to_heal = {k: data[k] for k in SYNC_KEYS if k in data and data[k] is not None}
                if keys_to_heal:
                    write_db_data(peer_db_path, keys_to_heal)
                    logger.info(f"【数据库自愈】成功从 {db_desc} 自愈恢复另一侧损坏/丢失的数据库: {peer_db_path}")
            except Exception as e:
                logger.error(f"数据库自愈恢复异常: {e}")

    # 3. 兼容新版 Antigravity App (agy.onboarding.lastLoginUsername)：若存在未建档的新登录邮箱，自动建档
    try:
        app_login_email = _get_app_login_username()
        if app_login_email and "@" in app_login_email:
            acc_file = os.path.join(accounts_dir, f"{app_login_email}.json")
            if not os.path.exists(acc_file):
                short_name = app_login_email.split("@")[0]
                payload = {
                    "antigravityAuthStatus": json.dumps(
                        {"email": app_login_email, "name": short_name},
                        ensure_ascii=False,
                    )
                }
                temp_file = acc_file + f".tmp_{int(time.time() * 1000)}"
                with open(temp_file, "w", encoding="utf-8") as fp:
                    json.dump(payload, fp, indent=2, ensure_ascii=False)
                os.replace(temp_file, acc_file)
                msg = f"【容灾自愈】从 app_storage.json 自动识别新账户 [{app_login_email}] 并建立本地备份！"
                logger.info(msg)
                discovered.append((app_login_email, short_name, acc_file, msg))
    except Exception as e:
        logger.debug(f"从 app_storage 自动识别新账户异常: {e}")

    return discovered


def get_current_account(db_path: str = None) -> dict:
    """获取当前生效活跃账户（优先从最新修改且有效的库读取）"""
    if db_path:
        paths_to_check = [db_path]
    else:
        cands = [NEW_DB_PATH, OLD_DB_PATH]
        # 按修改时间与存在性排序
        paths_to_check = sorted(cands, key=lambda p: os.path.getmtime(p) if os.path.exists(p) else 0, reverse=True)

    for p in paths_to_check:
        if not p or not os.path.exists(p):
            continue
        data = read_db_data(p)
        if data and data.get("antigravityAuthStatus"):
            detail = parse_account_detail(data["antigravityAuthStatus"])
            if detail.get("email"):
                detail["source_db"] = p
                detail["summary"] = f"{detail.get('name', '')} ({detail.get('email', '')})".strip()
                detail["masked_email"] = mask_email(detail.get("email", ""))
                detail["masked_summary"] = f"{detail.get('name', '')} <{detail['masked_email']}>".strip()
                return detail
    return {"email": "", "name": "", "summary": "未登录/无有效账户", "masked_email": "", "masked_summary": "未登录/无有效账户", "source_db": ""}


def get_dual_target_active_accounts(probe_live: bool = True) -> tuple:
    """
    独立获取 Antigravity 独立客户端与 Antigravity IDE 当前分别在使用的账户邮箱。
    返回: (app_active_email, ide_active_email)
    """
    app_email = ""
    ide_email = ""

    # 1. 独立客户端当前账户：运行时以 LanguageServer 回读为最高权威。
    # 离线时优先用客户端真正读取的系统凭据；app_storage / state.vscdb 是本程序也会写的
    # 派生态，只能作为最后兜底，不能用来证明“当前是哪个账户”。
    app_email = ""
    if probe_live and _get_app_processes():
        app_email = _probe_app_live_email(timeout=0.35)
    if not app_email:
        app_email = _read_active_credential_email()
    if not app_email:
        app_email = _get_app_login_username()
    if not app_email:
        target_app_db = OLD_DB_PATH
        if os.path.exists(target_app_db):
            app_d = read_db_data(target_app_db)
            if app_d and app_d.get("antigravityAuthStatus"):
                app_acc = parse_account_detail(app_d["antigravityAuthStatus"])
                app_email = (app_acc.get("email") or "").strip().lower()

    # 2. IDE 当前账户
    target_ide_db = NEW_DB_PATH
    if os.path.exists(target_ide_db):
        ide_d = read_db_data(target_ide_db)
        if ide_d and ide_d.get("antigravityAuthStatus"):
            ide_acc = parse_account_detail(ide_d["antigravityAuthStatus"])
            ide_email = (ide_acc.get("email") or "").strip().lower()

    return app_email, ide_email


def list_accounts(
    accounts_dir: str = ACCOUNTS_DIR,
    auto_discover: bool = True,
    active_accounts: tuple = None,
) -> list:
    """扫描账户；可复用调用方已取得的活跃账户快照，避免重复在线探针。"""
    if auto_discover:
        auto_backup_new_accounts_from_databases(accounts_dir)

    if not os.path.exists(accounts_dir):
        return []

    account_files = glob.glob(os.path.join(accounts_dir, "*.json"))
    if active_accounts is None:
        app_active_email, ide_active_email = get_dual_target_active_accounts()
    else:
        app_active_email, ide_active_email = active_accounts

    results = []
    for fpath in account_files:
        fname = os.path.basename(fpath)
        if fname.endswith(".old") or fname.endswith(".bak"):
            continue
        try:
            with open(fpath, "r", encoding="utf-8") as fp:
                data = json.load(fp)
            auth_str = data.get("antigravityAuthStatus")
            detail = parse_account_detail(auth_str)
            email = detail.get("email") or fname[:-5]
            name = detail.get("name") or "Antigravity User"
            mtime = os.path.getmtime(fpath)
            mtime_str = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M:%S")

            email_clean = email.lower()
            is_app_active = bool(app_active_email and email_clean == app_active_email)
            is_ide_active = bool(ide_active_email and email_clean == ide_active_email)
            is_current = is_app_active or is_ide_active

            app_profile = _load_app_profile(email, accounts_dir)
            app_ready = _has_app_credential_snapshot(app_profile)

            if is_app_active and is_ide_active:
                active_role = "both"
                active_role_desc = "🟢 双端均在使用"
            elif is_app_active:
                active_role = "app"
                active_role_desc = "🚀 客户端使用中"
            elif is_ide_active:
                active_role = "ide"
                active_role_desc = "💻 IDE 使用中"
            else:
                active_role = "none"
                active_role_desc = "⚪ 备用账户"

            results.append({
                "email": email,
                "name": name,
                "summary": f"{name} ({email})",
                "masked_email": mask_email(email),
                "masked_summary": f"{name} <{mask_email(email)}>",
                "file_path": fpath,
                "filename": fname,
                "mtime": mtime,
                "mtime_str": mtime_str,
                "is_current": is_current,
                "is_app_active": is_app_active,
                "is_ide_active": is_ide_active,
                "app_ready": app_ready,
                "app_profile_verified": bool(app_profile.get(APP_PROFILE_VERIFIED_KEY)),
                "active_role": active_role,
                "active_role_desc": active_role_desc,
                "data": data,
            })
        except Exception as e:
            logger.warning(f"读取账户备份失败 {fname}: {e}")

    results.sort(key=lambda x: x["mtime"], reverse=True)
    return results


def persist_active_account_to_file(accounts_dir: str = ACCOUNTS_DIR, force: bool = False) -> tuple:
    """
    核心保鲜机制：将 IDE 当前运行产生的最新 Token / UserStatus 自动回写更新到本地账户配置文件中。
    随着 IDE 运行时间推移，Token 刷新与状态更新将被全自动持久化保留。
    """
    os.makedirs(accounts_dir, exist_ok=True)
    
    cands = [NEW_DB_PATH, OLD_DB_PATH]
    valid_paths = [p for p in cands if os.path.exists(p)]
    if not valid_paths:
        return False, "未找到任何可用的 Antigravity 数据库", None

    sorted_paths = sorted(valid_paths, key=lambda p: os.path.getmtime(p), reverse=True)
    latest_db = sorted_paths[0]
    data = read_db_data(latest_db)
    if not data or not data.get("antigravityAuthStatus"):
        if len(sorted_paths) > 1:
            latest_db = sorted_paths[1]
            data = read_db_data(latest_db)

    if not data or not data.get("antigravityAuthStatus"):
        return False, "数据库中未找到活跃的账户认证数据", None

    detail = parse_account_detail(data.get("antigravityAuthStatus"))
    email = detail.get("email")
    if not email:
        return False, "未能从当前认证信息中解析有效邮箱", None

    account_file = os.path.join(accounts_dir, f"{email}.json")

    new_content = {}
    for k in [
        'antigravityAuthStatus',
        'antigravityUnifiedStateSync.oauthToken',
        'antigravityUnifiedStateSync.userStatus',
        'oauthToken',
        'userStatus',
        'antigravityOnboarding',
    ]:
        if k in data and data[k] is not None:
            new_content[k] = data[k]

    has_changed = True
    if os.path.exists(account_file) and not force:
        try:
            with open(account_file, "r", encoding="utf-8") as fp:
                old_json = json.load(fp)
            changed_keys = [k for k in new_content if new_content[k] != old_json.get(k)]
            if not changed_keys:
                has_changed = False
        except Exception:
            has_changed = True

    if not has_changed:
        return False, f"账户配置文件已是最新 ({email})", account_file

    temp_file = account_file + f".tmp_{int(time.time() * 1000)}"
    try:
        with open(temp_file, "w", encoding="utf-8") as fp:
            json.dump(new_content, fp, indent=2, ensure_ascii=False)
        if os.path.exists(account_file):
            try:
                os.replace(temp_file, account_file)
            except Exception:
                os.remove(account_file)
                os.rename(temp_file, account_file)
        else:
            os.rename(temp_file, account_file)

        msg = f"成功将 IDE 最新认证凭据自动同步更新至配置文件: {os.path.basename(account_file)}"
        logger.info(msg)
        return True, msg, account_file
    except Exception as e:
        if os.path.exists(temp_file):
            try: os.remove(temp_file)
            except Exception: pass
        msg = f"持久化账户配置文件失败 ({email}): {e}"
        logger.error(msg)
        return False, msg, None


def backup_current_account(accounts_dir: str = ACCOUNTS_DIR) -> tuple:
    """手动备份当前活跃账户（legacy：保持 IDE 原业务逻辑不变）。"""
    return persist_active_account_to_file(accounts_dir=accounts_dir, force=True)


def backup_current_app_account(accounts_dir: str = ACCOUNTS_DIR) -> tuple:
    """备份真实在线 App 账户，并绑定 Windows Credential Manager 安全凭据。"""
    os.makedirs(accounts_dir, exist_ok=True)

    live_email = _probe_app_live_email(timeout=0.7)
    if not live_email:
        return False, (
            "未检测到 Antigravity App 的真实在线账户。请先启动 App、确认已登录，"
            "再执行“备份客户端当前”；离线 JSON 不再作为成功依据。"
        ), None

    email = live_email.strip().lower()
    app_login_email = _get_app_login_username()
    db_data = read_db_data(OLD_DB_PATH) if os.path.exists(OLD_DB_PATH) else {}
    db_detail = parse_account_detail(db_data.get("antigravityAuthStatus"))
    db_email = (db_detail.get("email") or "").strip().lower()

    source_data = {}
    if db_email == email and db_data.get("antigravityAuthStatus"):
        source_data = dict(db_data)
    else:
        matched = _find_saved_account_without_autosync(email, accounts_dir)
        if matched and matched.get("data", {}).get("antigravityAuthStatus"):
            source_data = dict(matched["data"])
        existing_profile = _load_app_profile(email, accounts_dir)
        for key, value in existing_profile.items():
            if key in APP_SYNC_KEYS and value is not None:
                source_data[key] = value

    if not source_data.get("antigravityAuthStatus"):
        # 新版 Standalone 切号/登录新账户可能只更新 app_storage 与 Windows 凭据，未回写旧版 state.vscdb；
        # 允许以当前确认的邮箱合成基础认证占位，避免拒绝备份新账户。
        source_data["antigravityAuthStatus"] = json.dumps(
            {"email": email, "name": email.split("@")[0]},
            ensure_ascii=False,
        )

    credential_snapshot = _capture_app_credential_snapshot()
    if not credential_snapshot:
        return False, (
            f"已在线确认 {mask_email(email)}，但未能读取系统安全凭据 "
            f"{' / '.join(APP_CREDENTIAL_TARGETS)}，因此不能建立可恢复的 App Profile。"
        ), None

    cred_email = _extract_credential_id_token_email(credential_snapshot)
    if cred_email and cred_email != email:
        return False, (
            f"系统凭据 {credential_snapshot.get(APP_PROFILE_CRED_TARGET_KEY) or APP_CREDENTIAL_TARGET} 属于 {mask_email(cred_email)}，"
            f"与当前识别账户 {mask_email(email)} 不一致，已拒绝交叉备份污染。"
        ), None

    try:
        # 只在真实在线邮箱已确认后修正 app_storage，避免历史假切换污染。
        if app_login_email != email:
            _write_app_login_username(email)

        profile_path = _save_app_profile(
            email,
            source_data,
            accounts_dir,
            credential_snapshot=credential_snapshot,
            live_verified=True,
        )

        # 共享 JSON 仍保持 IDE legacy 结构，不写入 App 的系统凭据；若已存在则同步最新状态字段。
        legacy_file = os.path.join(accounts_dir, f"{email}.json")
        sync_payload = _collect_sync_data(source_data, SYNC_KEYS)
        if sync_payload:
            temp_file = legacy_file + f".tmp_{int(time.time() * 1000)}"
            with open(temp_file, "w", encoding="utf-8") as fp:
                json.dump(sync_payload, fp, indent=2, ensure_ascii=False)
            os.replace(temp_file, legacy_file)

        msg = (
            f"成功备份并在线验证 Antigravity App 账户 {mask_email(email)}；"
            "Windows 安全凭据已使用 DPAPI 加密绑定到该 App Profile。"
        )
        logger.info(msg)
        return True, msg, profile_path
    except Exception as e:
        logger.error(f"备份 Antigravity 客户端账户失败 ({email}): {e}")
        return False, f"备份 Antigravity 客户端账户失败: {e}", None


def _get_antigravity_running_flags() -> tuple:
    """轻量检测 App/IDE 是否运行；Windows 主路径避免 psutil 全进程枚举开销。"""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            TH32CS_SNAPPROCESS = 0x00000002
            INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

            class PROCESSENTRY32W(ctypes.Structure):
                _fields_ = [
                    ("dwSize", wintypes.DWORD),
                    ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p),
                    ("th32ModuleID", wintypes.DWORD),
                    ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD),
                    ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD),
                    ("szExeFile", wintypes.WCHAR * 260),
                ]

            kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
            kernel32.CreateToolhelp32Snapshot.argtypes = [
                wintypes.DWORD, wintypes.DWORD
            ]
            kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
            kernel32.Process32FirstW.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)
            ]
            kernel32.Process32FirstW.restype = wintypes.BOOL
            kernel32.Process32NextW.argtypes = [
                wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)
            ]
            kernel32.Process32NextW.restype = wintypes.BOOL
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

            handle = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
            if handle == INVALID_HANDLE_VALUE:
                raise OSError(ctypes.get_last_error())

            app_running = False
            ide_running = False
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            try:
                ok = kernel32.Process32FirstW(handle, ctypes.byref(entry))
                while ok:
                    name = (entry.szExeFile or "").lower()
                    if "antigravity ide" in name:
                        ide_running = True
                    elif name == "antigravity.exe":
                        app_running = True
                    if app_running and ide_running:
                        break
                    ok = kernel32.Process32NextW(handle, ctypes.byref(entry))
            finally:
                kernel32.CloseHandle(handle)
            return app_running, ide_running
        except Exception as e:
            logger.debug(f"Toolhelp 运行态探测失败，回退 psutil: {e}")

    try:
        import psutil
        app_running = False
        ide_running = False
        for p in psutil.process_iter(["name"]):
            try:
                name = (p.info.get("name") or "").lower()
                if "antigravity ide" in name:
                    ide_running = True
                elif name == "antigravity.exe":
                    app_running = True
            except Exception:
                pass
        return app_running, ide_running
    except Exception as e:
        logger.debug(f"运行态进程探测失败: {e}")
        return False, False


def get_runtime_app_status(probe_live: bool = True) -> dict:
    """
    实时检测当前系统正在运行的是 Antigravity 客户端 还是 Antigravity IDE。
    返回两端运行状态、活跃标识、数据库账户等全景信息。
    """
    app_running, ide_running = _get_antigravity_running_flags()

    # 读取两端数据库信息
    app_acc = None
    app_mtime = 0
    if os.path.exists(APP_DB_PATH):
        app_mtime = os.path.getmtime(APP_DB_PATH)
        d = read_db_data(APP_DB_PATH)
        if d and d.get("antigravityAuthStatus"):
            app_acc = parse_account_detail(d["antigravityAuthStatus"])

    live_app_email = (
        _probe_app_live_email(timeout=0.35)
        if (probe_live and app_running)
        else ""
    )
    app_login = _get_app_login_username()
    app_db_email = ((app_acc or {}).get("email") or "").strip().lower()
    if live_app_email:
        matched = _find_saved_account_without_autosync(live_app_email, ACCOUNTS_DIR)
        app_acc = {
            "email": live_app_email,
            "name": (matched or {}).get("name", ""),
            "source": "language_server",
        }
    elif app_login and app_login != app_db_email:
        matched = _find_saved_account_without_autosync(app_login, ACCOUNTS_DIR)
        app_acc = {
            "email": app_login,
            "name": (matched or {}).get("name", ""),
            "source": "app_storage_offline",
        }

    ide_acc = None
    ide_mtime = 0
    if os.path.exists(IDE_DB_PATH):
        ide_mtime = os.path.getmtime(IDE_DB_PATH)
        d = read_db_data(IDE_DB_PATH)
        if d and d.get("antigravityAuthStatus"):
            ide_acc = parse_account_detail(d["antigravityAuthStatus"])

    # 确定主要活跃目标
    if app_running and not ide_running:
        active_target = "app"
        status_text = "🚀 Antigravity 客户端运行中"
        status_badge = "🟢 正在使用: Antigravity 客户端"
    elif ide_running and not app_running:
        active_target = "ide"
        status_text = "💻 Antigravity IDE 运行中"
        status_badge = "🟢 正在使用: Antigravity IDE"
    elif app_running and ide_running:
        active_target = "both"
        status_text = "🚀 Antigravity 与 💻 IDE 均在运行"
        status_badge = "🟢 正在使用: 两者同时运行"
    else:
        if app_mtime >= ide_mtime:
            active_target = "app"
            status_badge = "⚪ 离线 (上次使用: Antigravity 客户端)"
        else:
            active_target = "ide"
            status_badge = "⚪ 离线 (上次使用: Antigravity IDE)"
        status_text = "⚪ 两端均未运行"

    return {
        "app_running": app_running,
        "ide_running": ide_running,
        "active_target": active_target,
        "status_text": status_text,
        "status_badge": status_badge,
        "app": {
            "name": APP_NAME,
            "title": APP_TITLE,
            "db_path": APP_DB_PATH,
            "exe_path": APP_EXE_PATH,
            "running": app_running,
            "mtime": app_mtime,
            "account": app_acc
        },
        "ide": {
            "name": IDE_NAME,
            "title": IDE_TITLE,
            "db_path": IDE_DB_PATH,
            "exe_path": IDE_EXE_PATH,
            "running": ide_running,
            "mtime": ide_mtime,
            "account": ide_acc
        }
    }


def _sync_to_app(source_account: str = None, accounts_dir: str = ACCOUNTS_DIR) -> tuple:
    """App 入口：当前账号只做真实备份；指定账号统一走事务式切换。"""
    if source_account:
        return _switch_app_account(source_account, accounts_dir=accounts_dir)

    ok, msg, _ = backup_current_app_account(accounts_dir=accounts_dir)
    return ok, msg


def sync_to_target(target: str = "app", source_account: str = None, accounts_dir: str = ACCOUNTS_DIR) -> tuple:
    """App 使用独立实现；IDE/both 精确委托修复前 legacy 实现。"""
    target_norm = (target or "app").strip().lower()
    if target_norm == "app":
        return _sync_to_app(source_account=source_account, accounts_dir=accounts_dir)
    return _legacy_sync_to_target(
        target=target_norm,
        source_account=source_account,
        accounts_dir=accounts_dir,
    )


def _legacy_sync_to_target(target: str = "app", source_account: str = None, accounts_dir: str = ACCOUNTS_DIR) -> tuple:
    """
    定向同步核心函数：
    target: "app" -> 明确同步至 Antigravity 桌面客户端 (APP_DB_PATH)
            "ide" -> 明确同步至 Antigravity IDE (IDE_DB_PATH)
            "both" -> 智能双向对齐同步至两者
    source_account: 可选指定的邮箱/文件，默认从最新活跃配置或最新文件提取
    """
    os.makedirs(accounts_dir, exist_ok=True)
    auto_backup_new_accounts_from_databases(accounts_dir=accounts_dir)

    target = (target or "app").strip().lower()

    if target == "both":
        return do_sync(auto_persist_to_file=True)

    # 确定目标数据库与名称 (兼容既有测试与新调用)
    if target == "app":
        dest_db = OLD_DB_PATH
        dest_title = APP_TITLE
        peer_db = NEW_DB_PATH
        peer_title = IDE_TITLE
    elif target == "ide":
        dest_db = NEW_DB_PATH
        dest_title = IDE_TITLE
        peer_db = OLD_DB_PATH
        peer_title = APP_TITLE
    else:
        return False, f"未知的同步目标: {target} (仅支持 'app', 'ide', 'both')"

    keys_to_write = {}
    source_desc = ""

    if source_account:
        all_accs = list_accounts(accounts_dir)
        matched = None
        s_clean = source_account.strip().lower()
        for a in all_accs:
            if a["email"].lower() == s_clean or s_clean in a["name"].lower() or s_clean == os.path.normpath(a["file_path"]).lower():
                matched = a
                break
        if matched and matched.get("data"):
            for k in SYNC_KEYS:
                if k in matched["data"] and matched["data"][k] is not None:
                    keys_to_write[k] = matched["data"][k]
            source_desc = matched.get("masked_summary") or matched["email"]

    if not keys_to_write:
        curr = get_current_account()
        curr_email = curr.get("email")
        if curr_email:
            acc_file = os.path.join(accounts_dir, f"{curr_email}.json")
            if os.path.exists(acc_file):
                try:
                    with open(acc_file, "r", encoding="utf-8") as fp:
                        adata = json.load(fp)
                    for k in SYNC_KEYS:
                        if k in adata and adata[k] is not None:
                            keys_to_write[k] = adata[k]
                    source_desc = curr.get("masked_summary") or curr_email
                except Exception:
                    pass

        if not keys_to_write and os.path.exists(peer_db):
            peer_data = read_db_data(peer_db)
            if peer_data and peer_data.get("antigravityAuthStatus"):
                for k in SYNC_KEYS:
                    if k in peer_data and peer_data[k] is not None:
                        keys_to_write[k] = peer_data[k]
                source_desc = f"来自 {peer_title} 最新状态"

    if not keys_to_write:
        return False, "未获取到可用于同步的有效账户认证数据"

    if 'antigravityOnboarding' not in keys_to_write:
        keys_to_write['antigravityOnboarding'] = 'true'

    count = write_db_data(dest_db, keys_to_write)
    backup_db = dest_db + ".backup"
    if os.path.exists(backup_db):
        write_db_data(backup_db, keys_to_write)

    persist_active_account_to_file(accounts_dir)

    msg = f"✅ 成功将配置同步至 [{dest_title}] (写入 {count} 项)！当前生效: {source_desc}"
    logger.info(msg)
    return True, msg

def _switch_app_account(target: str, accounts_dir: str = ACCOUNTS_DIR) -> tuple:
    """事务式切换 App：恢复状态+系统凭据，重启后必须在线回读目标邮箱。"""
    matched = _find_saved_account_without_autosync(target, accounts_dir)
    if not matched:
        return False, f"未匹配到 Antigravity 客户端账户 '{target}'"

    email = (matched.get("email") or "").strip().lower()
    if not email:
        return False, "目标账户缺少有效邮箱"

    app_running_before = _is_antigravity_app_running()
    # Standalone 模式下 _probe_app_live_email 直接走快速多因子校验，< 100ms
    live_before = (
        _probe_app_live_email(timeout=0.45)
        if app_running_before
        else ""
    )
    profile = _load_app_profile(email, accounts_dir)

    # 当前已是目标账户，直接就地确保凭据已建档（不走慢速 backup_current_app_account）。
    if live_before == email:
        if not _has_app_credential_snapshot(profile):
            # 尝试快速建档：直接捕获当前凭据并保存 profile（不重启 App）
            cred_snap = _capture_app_credential_snapshot()
            cred_email = _extract_credential_id_token_email(cred_snap) if cred_snap else ""
            if cred_snap and (not cred_email or cred_email == email):
                db_data = read_db_data(OLD_DB_PATH) if os.path.exists(OLD_DB_PATH) else {}
                _save_app_profile(
                    email, db_data, accounts_dir,
                    credential_snapshot=cred_snap, live_verified=True,
                )
                return True, (
                    f"{mask_email(email)} 已是当前在线账户，已就地建立 App Profile 安全凭据。"
                )
            # 凭据无法捕获时才走完整备份（不常见）
            ok, msg, _ = backup_current_app_account(accounts_dir=accounts_dir)
            return ok, msg
        return True, f"{mask_email(email)} 已是 Antigravity App 当前真实在线账户"

    if not _has_app_credential_snapshot(profile):
        return False, (
            f"{mask_email(email)} 尚未建立可恢复的 Antigravity App 安全凭据。"
            "该账号需要先在 Antigravity App 中真实登录一次，然后点击“备份客户端当前”。"
            "仅有 IDE/历史 JSON 不能完成 App 切换。"
        )

    prof_cred_email = _extract_credential_id_token_email(profile)
    if prof_cred_email and prof_cred_email != email:
        return False, (
            f"{mask_email(email)} 的安全凭据快照已被混淆（实际属于 {mask_email(prof_cred_email)}），"
            "已拦截本次切换！请先在 Antigravity 客户端登录一次 "
            f"{mask_email(email)}，再点击“备份客户端当前”重新建立该账户凭据。"
        )

    merged = dict(matched.get("data") or {})
    for key, value in profile.items():
        if key in APP_SYNC_KEYS and value is not None:
            merged[key] = value
    app_keys = _collect_sync_data(merged, APP_SYNC_KEYS)
    if not app_keys.get("antigravityAuthStatus"):
        return False, f"{mask_email(email)} 的 App Profile 缺少基础认证状态"

    auth_email = (
        parse_account_detail(app_keys.get("antigravityAuthStatus")).get("email") or ""
    ).strip().lower()
    if auth_email and auth_email != email:
        return False, (
            f"App Profile 账户身份不一致：目标 {mask_email(email)}，"
            f"认证快照属于 {mask_email(auth_email)}"
        )

    # 若当前系统存在 Windows 凭据则采集用于失败回滚；若不存在（如未登录/已被清理）不阻断切换。
    previous_credential = _capture_app_credential_snapshot() or {}
    cred_health = _inspect_credential_snapshot_health(profile)
    if cred_health.get("is_expired"):
        logger.warning(
            f"账户 {mask_email(email)} 的 access_token 快照已过期约 "
            f"{cred_health.get('expired_days')} 天（has_refresh_token={cred_health.get('has_refresh_token')}），"
            "将尝试切换并在启动后由客户端自动刷新或提示重新验证。"
        )

    recorded_target = str(profile.get(APP_PROFILE_CRED_TARGET_KEY) or "").strip()
    active_target = _active_app_credential_target()
    if recorded_target and recorded_target != active_target:
        logger.warning(
            f"账户 {mask_email(email)} 的凭据快照来自 {recorded_target}，"
            f"当前客户端读取 {active_target}，本次将按 {active_target} 写入并做真实在线校验"
        )

    # 切换前重新确认运行态：已打开则必须先完整退出；未打开则直接准备新状态。
    was_running = _is_antigravity_app_running()
    if was_running:
        logger.info("检测到 Antigravity App 已运行，切换账户前先完整关闭旧实例")
        if not _stop_antigravity_app():
            return False, "检测到 Antigravity App 已打开，但无法完整关闭旧实例，已取消切换"
        if not _wait_for_antigravity_app_stopped(timeout=5.0):
            return False, "Antigravity App 旧实例未完全退出，已取消启动新账户实例"
    else:
        logger.info("Antigravity App 当前未运行，直接准备目标账户后启动")

    import shutil
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    db_existed = os.path.exists(OLD_DB_PATH)
    storage_existed = os.path.exists(APP_STORAGE_PATH)
    db_rescue = OLD_DB_PATH + f".switch_rescue_{stamp}"
    storage_rescue = APP_STORAGE_PATH + f".switch_rescue_{stamp}"
    rescue_meta = os.path.join(
        accounts_dir, APP_PROFILES_DIRNAME, f".switch_rescue_{stamp}.json"
    )
    os.makedirs(os.path.dirname(rescue_meta), exist_ok=True)

    try:
        if db_existed:
            shutil.copy2(OLD_DB_PATH, db_rescue)
        if storage_existed:
            shutil.copy2(APP_STORAGE_PATH, storage_rescue)
        with open(rescue_meta, "w", encoding="utf-8") as fp:
            json.dump(
                {
                    "previous_credential": previous_credential,
                    "previous_login": _get_app_login_username(),
                    "was_running": was_running,
                },
                fp,
                indent=2,
                ensure_ascii=False,
            )

        count = _replace_app_sync_state(OLD_DB_PATH, app_keys)
        if count <= 0:
            raise RuntimeError("App state.vscdb 写入失败")
        if not _write_app_login_username(email):
            raise RuntimeError("app_storage 登录身份写入失败")
        if not _restore_app_credential_snapshot(profile):
            raise RuntimeError("Windows Credential Manager 凭据恢复失败")

        # 启动前最后一道硬门：旧 Antigravity.exe 必须已经完全退出。
        if _is_antigravity_app_running():
            raise RuntimeError("旧 Antigravity App 实例仍在运行，拒绝启动第二个实例")

        if not _launch_antigravity_app():
            raise RuntimeError("Antigravity App 启动失败")

        # 真实在线校验必须等 LanguageServer 起来（冷启动可能超过 10 秒），
        # 超时短了会把“还没起来”误判成“切换失败”并回滚。
        live_after = _wait_for_app_live_email(email, timeout=25.0)
        if live_after != email:
            actual = mask_email(live_after) if live_after else "未检测到在线账户"
            raise RuntimeError(
                f"LanguageServer 在线校验未通过，实际: {actual}"
            )

        written = read_db_data(OLD_DB_PATH) or {}
        _save_app_profile(
            email,
            written,
            accounts_dir,
            credential_snapshot={
                APP_PROFILE_CRED_TARGET_KEY: active_target,
                APP_PROFILE_CRED_USER_KEY: (
                    "antigravity-unified"
                    if active_target == APP_CREDENTIAL_TARGET_UNIFIED
                    else "antigravity"
                ),
            },
            live_verified=True,
        )

        for rescue in (db_rescue, storage_rescue, rescue_meta):
            try:
                if os.path.exists(rescue):
                    os.remove(rescue)
            except Exception:
                pass

        user_summary = matched.get("masked_summary") or mask_email(email)
        expire_note = ""
        if cred_health.get("is_expired"):
            expire_note = (
                f" ⚠️ 注意：该账户快照 access_token 已过期约 {cred_health.get('expired_days')} 天；"
                "若客户端弹出重新登录验证，请在客户端登录一次并重新执行“备份客户端当前”。"
            )
        msg = (
            f"已切换 Antigravity App 至 {user_summary}；"
            f"系统凭据与状态已写入（{count} 项 App 状态）。{expire_note}"
        )
        logger.info(f"✅ {msg}")
        return True, msg

    except Exception as e:
        logger.error(f"Antigravity App 切换失败，开始自动回滚: {e}")
        _stop_antigravity_app()

        rollback_ok = True
        try:
            if db_existed and os.path.exists(db_rescue):
                shutil.copy2(db_rescue, OLD_DB_PATH)
            elif not db_existed and os.path.exists(OLD_DB_PATH):
                os.remove(OLD_DB_PATH)
        except Exception:
            rollback_ok = False

        try:
            if storage_existed and os.path.exists(storage_rescue):
                shutil.copy2(storage_rescue, APP_STORAGE_PATH)
            elif not storage_existed and os.path.exists(APP_STORAGE_PATH):
                os.remove(APP_STORAGE_PATH)
        except Exception:
            rollback_ok = False

        if previous_credential and not _restore_app_credential_snapshot(previous_credential):
            rollback_ok = False

        if was_running:
            _launch_antigravity_app()

        if rollback_ok:
            for rescue in (db_rescue, storage_rescue, rescue_meta):
                try:
                    if os.path.exists(rescue):
                        os.remove(rescue)
                except Exception:
                    pass

        suffix = "已自动恢复原账户状态。" if rollback_ok else (
            f"自动回滚未完全成功，请保留救援文件: {rescue_meta}"
        )
        hint = ""
        if recorded_target and recorded_target != active_target:
            hint = (
                f" 该账户快照采集自旧凭据目标 {recorded_target}，当前客户端只读 "
                f"{active_target}；请在客户端真实登录一次该账号后点击“备份客户端当前”重建快照。"
            )
        return False, f"Antigravity App 实际切换失败：{e}；{suffix}{hint}"


def switch_account(target: str, accounts_dir: str = ACCOUNTS_DIR, auto_sync: bool = True, sync_target: str = "both") -> tuple:
    """App 使用独立实现；IDE/both 精确委托修复前 legacy 实现。"""
    target_norm = (sync_target or "both").lower()
    if target_norm == "app":
        return _switch_app_account(target, accounts_dir=accounts_dir)
    return _legacy_switch_account(
        target,
        accounts_dir=accounts_dir,
        auto_sync=auto_sync,
        sync_target=target_norm,
    )


def _legacy_switch_account(target: str, accounts_dir: str = ACCOUNTS_DIR, auto_sync: bool = True, sync_target: str = "both") -> tuple:
    """
    切换到指定账户：
    sync_target: "both" (同时更新客户端与IDE)
                 "app" (仅更新 Antigravity 客户端)
                 "ide" (仅更新 Antigravity IDE)
    """
    persist_active_account_to_file(accounts_dir=accounts_dir)
    auto_backup_new_accounts_from_databases(accounts_dir=accounts_dir)

    all_accs = list_accounts(accounts_dir)
    if not all_accs:
        return False, f"在 {accounts_dir} 中未找到任何已保存的账户"

    matched = None
    target_clean = target.strip().lower()

    for acc in all_accs:
        if os.path.normpath(acc["file_path"]).lower() == os.path.normpath(target).lower():
            matched = acc
            break

    if not matched:
        for acc in all_accs:
            if acc["email"].lower() == target_clean:
                matched = acc
                break

    if not matched:
        for acc in all_accs:
            if target_clean in acc["email"].lower() or target_clean in acc["name"].lower():
                matched = acc
                break

    if not matched:
        available = ", ".join([a["email"] for a in all_accs])
        return False, f"未匹配到账户 '{target}'。可用账户列表: {available}"

    acc_data = matched.get("data") or {}
    if not acc_data.get("antigravityAuthStatus"):
        return False, f"目标账户文件 {matched['filename']} 缺失 antigravityAuthStatus 认证字段"

    keys_to_write = {}
    for k in SYNC_KEYS:
        if k in acc_data and acc_data[k] is not None:
            keys_to_write[k] = acc_data[k]

    if 'antigravityOnboarding' not in keys_to_write:
        keys_to_write['antigravityOnboarding'] = 'true'

    sync_target = (sync_target or "both").lower()
    targets_written = []

    target_app_db = OLD_DB_PATH
    target_ide_db = NEW_DB_PATH

    if sync_target in ("both", "app"):
        count_app = write_db_data(target_app_db, keys_to_write)
        backup_app = target_app_db + ".backup"
        if os.path.exists(backup_app):
            write_db_data(backup_app, keys_to_write)
        targets_written.append(f"客户端({count_app}项)")

    if sync_target in ("both", "ide"):
        count_ide = write_db_data(target_ide_db, keys_to_write)
        backup_ide = target_ide_db + ".backup"
        if os.path.exists(backup_ide):
            write_db_data(backup_ide, keys_to_write)
        targets_written.append(f"IDE({count_ide}项)")

    user_summary = matched.get("masked_summary") or f"{matched['name']} <{matched.get('masked_email') or mask_email(matched['email'])}>"
    logger.info(f"✅ 成功切换至账户: {user_summary} (目标: {', '.join(targets_written)})")

    if auto_sync and sync_target == "both":
        do_sync(auto_persist_to_file=True)

    dest_name = APP_TITLE if sync_target == "app" else (IDE_TITLE if sync_target == "ide" else "两端应用(客户端 & IDE)")
    return True, f"已成功切换账户至 {user_summary} [目标: {dest_name}]"

def do_sync(auto_persist_to_file: bool = True) -> tuple:
    """
    双向智能对齐同步 + 账户文件保鲜 + 缺失自愈：
    1. 自动执行容灾检测，若数据库有未建档账户立即自动备份；
    2. 智能识别最新源数据库，双向同步对齐；
    3. 持续将最新 Token 与状态持久化回配置文件。
    """
    # 0. 容灾检测：若有新登录账号或目录缺失，全自动建档
    new_accs = auto_backup_new_accounts_from_databases(ACCOUNTS_DIR)

    exists_old = os.path.exists(OLD_DB_PATH)
    exists_new = os.path.exists(NEW_DB_PATH)

    if not exists_old and not exists_new:
        return False, "未找到任何 Antigravity 数据库"

    old_data = read_db_data(OLD_DB_PATH) if exists_old else {}
    new_data = read_db_data(NEW_DB_PATH) if exists_new else {}

    mtime_old = os.path.getmtime(OLD_DB_PATH) if exists_old else 0
    mtime_new = os.path.getmtime(NEW_DB_PATH) if exists_new else 0

    is_new_fresher = (mtime_new > mtime_old + 0.5) and bool(new_data and new_data.get('antigravityAuthStatus'))

    source_data = new_data if is_new_fresher else old_data
    target_data = old_data if is_new_fresher else new_data
    source_name = "Antigravity IDE (目标库)" if is_new_fresher else "Antigravity (源库)"
    target_db_path = OLD_DB_PATH if is_new_fresher else NEW_DB_PATH

    if not source_data:
        return False, "源数据库暂不可用或为空"

    keys_to_update = {}
    for k in SYNC_KEYS:
        if k in source_data and source_data[k] != target_data.get(k):
            keys_to_update[k] = source_data[k]

    db_updated = False
    source_user = extract_account_summary(source_data.get('antigravityAuthStatus'))
    
    if keys_to_update:
        count = write_db_data(target_db_path, keys_to_update)
        if count > 0:
            db_updated = True
            logger.info(f"成功从 {source_name} 同步 {count} 项配置至另一端数据库！当前账号: {source_user}")

    file_updated = False
    file_msg = ""
    if auto_persist_to_file:
        f_ok, f_msg, _ = persist_active_account_to_file(ACCOUNTS_DIR)
        if f_ok:
            file_updated = True
            file_msg = f_msg

    if new_accs:
        acc_names = ", ".join([f"{a[1]} <{a[0]}>" for a in new_accs])
        return True, f"已自动从数据库备份新账户 [{acc_names}] 并完成同步！"
    elif db_updated and file_updated:
        return True, f"已双向同步更新数据库与本地配置文件: {source_user}"
    elif db_updated:
        return True, f"已同步最新配置至数据库: {source_user}"
    elif file_updated:
        return True, file_msg
    else:
        return False, f"数据已是最新，两边与本地配置均保持一致: {source_user}"


def open_accounts_directory():
    """打开本地账户配置所在的物理文件夹"""
    os.makedirs(ACCOUNTS_DIR, exist_ok=True)
    try:
        if sys.platform == 'win32':
            os.startfile(ACCOUNTS_DIR)
        else:
            import subprocess
            subprocess.Popen(['xdg-open', ACCOUNTS_DIR])
        return True, "已打开账户配置目录"
    except Exception as e:
        return False, f"打开账户配置目录失败: {e}"


class AntigravitySyncWorker(threading.Thread):
    """后台持续监控 Antigravity 变动并自动同步与保鲜配置的工作线程"""

    def __init__(self, check_interval_sec: float = 1.0, on_sync_callback=None):
        super().__init__(name="AntigravitySyncWorker", daemon=True)
        self.check_interval_sec = check_interval_sec
        self.on_sync_callback = on_sync_callback
        self._running = False
        self._stop_event = threading.Event()

    def stop(self):
        self._running = False
        self._stop_event.set()

    def run(self):
        self._running = True
        logger.info("[AntigravitySyncWorker] 自动同步与保鲜守护线程已启动")

        try:
            changed, msg = do_sync(auto_persist_to_file=True)
            if changed and self.on_sync_callback:
                self.on_sync_callback(msg)
        except Exception as e:
            logger.error(f"初次同步异常: {e}")

        last_mtime_old = os.path.getmtime(OLD_DB_PATH) if os.path.exists(OLD_DB_PATH) else 0
        last_mtime_new = os.path.getmtime(NEW_DB_PATH) if os.path.exists(NEW_DB_PATH) else 0
        last_mtime_acc = os.path.getmtime(ACCOUNTS_DIR) if os.path.exists(ACCOUNTS_DIR) else 0

        while self._running and not self._stop_event.is_set():
            try:
                mtime_old = os.path.getmtime(OLD_DB_PATH) if os.path.exists(OLD_DB_PATH) else 0
                mtime_new = os.path.getmtime(NEW_DB_PATH) if os.path.exists(NEW_DB_PATH) else 0
                mtime_acc = os.path.getmtime(ACCOUNTS_DIR) if os.path.exists(ACCOUNTS_DIR) else 0

                if mtime_old != last_mtime_old or mtime_new != last_mtime_new or mtime_acc != last_mtime_acc:
                    last_mtime_old = mtime_old
                    last_mtime_new = mtime_new
                    last_mtime_acc = mtime_acc
                    time.sleep(0.5)
                    changed, msg = do_sync(auto_persist_to_file=True)
                    if changed and self.on_sync_callback:
                        self.on_sync_callback(msg)

                self._stop_event.wait(self.check_interval_sec)
            except Exception as e:
                logger.error(f"[AntigravitySyncWorker] 循环巡检异常: {e}")
                self._stop_event.wait(2.0)

        logger.info("[AntigravitySyncWorker] 守护线程已退出")


# ==========================================
# ⚡ 额度 (Quota) 与重置时间极速探测核心引擎
# ==========================================

def format_time_until_reset(iso_time_str: str) -> tuple:
    """
    解析 ISO 格式重置时间，返回 (剩余秒数, 人类可读倒计时描述)
    根据真实系统当前时钟实时动态计算，绝不死板使用缓存旧时间。
    例如: (14400.0, "4小时0分后") 或 (0.0, "已重置/已就绪")
    """
    if not iso_time_str:
        return 0.0, "已就绪"
    try:
        clean_str = str(iso_time_str).strip()
        if not clean_str:
            return 0.0, "已就绪"
        # 统一处理 Z 为 +00:00 (UTC)
        clean_str = clean_str.replace("Z", "+00:00")
        
        # 兼容纳秒：若小数秒部分超过 6 位，安全截断至 6 位 (微秒)
        if "." in clean_str:
            base, rest = clean_str.split(".", 1)
            tz_part = ""
            if "+" in rest:
                sub_sec, tz_part = rest.split("+", 1)
                tz_part = "+" + tz_part
            elif "-" in rest and rest.count("-") == 1:
                sub_sec, tz_part = rest.split("-", 1)
                tz_part = "-" + tz_part
            else:
                sub_sec = rest
            sub_sec = sub_sec[:6]
            clean_str = f"{base}.{sub_sec}{tz_part}"

        dt = None
        try:
            dt = datetime.fromisoformat(clean_str)
        except Exception:
            pass

        if dt is None:
            for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                try:
                    dt = datetime.strptime(clean_str, fmt)
                    break
                except Exception:
                    pass

        if dt is None:
            return 0.0, str(iso_time_str)

        # 统一转换为 UTC 时间戳计算当前剩余秒数
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        
        now_ts = datetime.now(timezone.utc).timestamp()
        diff_sec = dt.timestamp() - now_ts
        if diff_sec <= 0:
            return 0.0, "已重置/已就绪"
        
        hours = int(diff_sec // 3600)
        minutes = int((diff_sec % 3600) // 60)
        seconds = int(diff_sec % 60)
        days = int(hours // 24)

        if days > 0:
            return diff_sec, f"{days}天{hours % 24}小时{minutes}分后"
        elif hours > 0:
            return diff_sec, f"{hours}小时{minutes}分后"
        elif minutes > 0:
            return diff_sec, f"{minutes}分{seconds}秒后"
        else:
            return diff_sec, f"{seconds}秒后"
    except Exception as e:
        logger.debug(f"解析重置时间异常 ({iso_time_str}): {e}")
        return 0.0, str(iso_time_str)


def resolve_quota_reset_desc(quota_entry: dict, fallback_updated_at: float = None) -> tuple:
    """
    动态解析特定配额项当前的真实剩余倒计时：
    优先基于绝对 reset_time 结合当前系统时钟进行实时计算；
    若缺少 reset_time 但有旧 diff_sec 与更新时间戳，则根据时间流逝衰减计算；
    返回值: (diff_sec: float, reset_desc: str)
    """
    if not quota_entry or not isinstance(quota_entry, dict):
        return 0.0, "已就绪"
    
    reset_time = quota_entry.get("reset_time")
    if reset_time:
        diff_sec, desc = format_time_until_reset(reset_time)
        return diff_sec, desc
    
    # 备用方案：基于 diff_sec 与更新时间流逝递减
    orig_diff = quota_entry.get("diff_sec")
    if orig_diff is not None:
        try:
            orig_diff = float(orig_diff)
            ref_time = fallback_updated_at or quota_entry.get("updated_at")
            if ref_time:
                elapsed = max(0.0, time.time() - float(ref_time))
                cur_diff = max(0.0, orig_diff - elapsed)
            else:
                cur_diff = orig_diff
            
            if cur_diff <= 0:
                return 0.0, "已重置/已就绪"
            hours = int(cur_diff // 3600)
            minutes = int((cur_diff % 3600) // 60)
            seconds = int(cur_diff % 60)
            days = int(hours // 24)
            if days > 0:
                return cur_diff, f"{days}天{hours % 24}小时{minutes}分后"
            elif hours > 0:
                return cur_diff, f"{hours}小时{minutes}分后"
            elif minutes > 0:
                return cur_diff, f"{minutes}分{seconds}秒后"
            else:
                return cur_diff, f"{seconds}秒后"
        except Exception:
            pass

    desc = quota_entry.get("reset_desc", "")
    return 0.0, desc or "已就绪"



def categorize_model_label(label: str) -> str:
    """将复杂/复合模型标签标准化归入用户核心四大类"""
    l = (label or "").lower()
    if "claude" in l or "sonnet" in l or "opus" in l:
        return "Claude"
    elif "flash" in l:
        return "Gemini Flash"
    elif "pro" in l or "gemini" in l:
        return "Gemini Pro"
    elif "gpt" in l or "oss" in l:
        return "GPT-OSS"
    else:
        return "其他模型"


def parse_quota_summary(summary_data: dict) -> dict:
    """
    解析 RetrieveUserQuotaSummary 返回的双层配额体系（周限额与5小时滚动限额）：
    官方原生两大共享池：
    1. Gemini Models (Gemini Flash, Gemini Pro)
    2. Claude and GPT models (Claude Opus, Claude Sonnet, GPT-OSS)
    每个组均包含 weekly (周限额) 与 5h (5小时限额) 两个 Bucket。
    """
    if not summary_data or not isinstance(summary_data, dict):
        return {}

    raw_groups = summary_data.get("response", {}).get("groups", [])
    if not raw_groups and "groups" in summary_data:
        raw_groups = summary_data.get("groups", [])

    res = {
        "gemini": {
            "displayName": "Gemini Models",
            "models_desc": "Gemini Flash / Gemini Pro",
            "weekly": {"remaining_pct": 100.0, "remaining_fraction": 1.0, "reset_time": "", "reset_desc": "已就绪", "diff_sec": 0.0},
            "5h": {"remaining_pct": 100.0, "remaining_fraction": 1.0, "reset_time": "", "reset_desc": "已就绪", "diff_sec": 0.0},
        },
        "claude_gpt": {
            "displayName": "Claude and GPT models",
            "models_desc": "Claude Opus / Sonnet / GPT-OSS",
            "weekly": {"remaining_pct": 100.0, "remaining_fraction": 1.0, "reset_time": "", "reset_desc": "已就绪", "diff_sec": 0.0},
            "5h": {"remaining_pct": 100.0, "remaining_fraction": 1.0, "reset_time": "", "reset_desc": "已就绪", "diff_sec": 0.0},
        }
    }
    has_valid_data = False
    for g in raw_groups:
        dname = (g.get("displayName") or "").lower()
        key = None
        if "gemini" in dname:
            key = "gemini"
        elif "claude" in dname or "gpt" in dname:
            key = "claude_gpt"

        if not key:
            continue

        for b in g.get("buckets", []):
            w = (b.get("window") or "").lower()
            rem_frac = b.get("remainingFraction")
            rem_frac = float(rem_frac) if rem_frac is not None else 1.0
            rem_pct = round(rem_frac * 100.0, 1)
            reset_iso = b.get("resetTime", "")
            diff_sec, reset_desc = format_time_until_reset(reset_iso)

            b_info = {
                "displayName": b.get("displayName", "Limit Remaining"),
                "remaining_pct": rem_pct,
                "remaining_fraction": rem_frac,
                "reset_time": reset_iso,
                "reset_desc": reset_desc,
                "diff_sec": diff_sec,
                "window": w
            }
            if "week" in w:
                res[key]["weekly"] = b_info
                has_valid_data = True
            elif "5h" in w or "hour" in w:
                res[key]["5h"] = b_info
                has_valid_data = True

    return res if has_valid_data else {}


def _extract_quotas_from_user_status_b64(b64_str: str) -> dict:
    """从 state.vscdb / 账户 JSON 的 userStatusProtoBinaryBase64 中无依赖解析模型配额快照。"""
    if not b64_str or not isinstance(b64_str, str):
        return {}
    import base64
    import struct
    from datetime import datetime as _dt, timezone as _tz

    def _read_varint(buf: bytes, pos: int):
        res, shift = 0, 0
        while pos < len(buf):
            b = buf[pos]
            pos += 1
            res |= (b & 0x7F) << shift
            if not (b & 0x80):
                break
            shift += 7
        return res, pos

    def _parse_fields(buf: bytes):
        pos, fields = 0, []
        n = len(buf)
        while pos < n:
            tag, pos = _read_varint(buf, pos)
            fn, wt = tag >> 3, tag & 7
            if wt == 0:
                v, pos = _read_varint(buf, pos)
                fields.append((fn, wt, v))
            elif wt == 1:
                if pos + 8 > n:
                    break
                fields.append((fn, wt, buf[pos:pos + 8]))
                pos += 8
            elif wt == 2:
                ln, pos = _read_varint(buf, pos)
                if ln < 0 or pos + ln > n:
                    break
                fields.append((fn, wt, buf[pos:pos + ln]))
                pos += ln
            elif wt == 5:
                if pos + 4 > n:
                    break
                fields.append((fn, wt, buf[pos:pos + 4]))
                pos += 4
            else:
                break
        return fields

    try:
        raw = base64.b64decode(b64_str)
    except Exception:
        return {}

    parsed_models = []
    seen_labels = set()

    def _scan(buf: bytes, depth: int = 0):
        if depth > 6:
            return
        try:
            fs = _parse_fields(buf)
        except Exception:
            return
        strs = [v.decode("utf-8", "ignore") for _, wt, v in fs if wt == 2 and 3 <= len(v) < 80]
        label = next((s for s in strs if any(k in s for k in ("Gemini", "Claude", "GPT-")) and s.isprintable()), None)
        if label and label not in seen_labels:
            for _, wt, v in fs:
                if wt == 2 and 2 <= len(v) <= 48:
                    sub = _parse_fields(v)
                    f32s = [struct.unpack("<f", sv)[0] for _, swt, sv in sub if swt == 5 and len(sv) == 4]
                    ts_iso = ""
                    for _, swt, sv in sub:
                        if swt == 2 and 4 <= len(sv) <= 16:
                            tf = _parse_fields(sv)
                            secs = next((tv for tfn, twt, tv in tf if tfn == 1 and twt == 0), None)
                            if secs and 1700000000 < secs < 2100000000:
                                ts_iso = _dt.fromtimestamp(secs, _tz.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                                break
                    if f32s or ts_iso:
                        rem_frac = float(f32s[0]) if f32s else 1.0
                        rem_frac = max(0.0, min(1.0, rem_frac))
                        diff_sec, reset_desc = format_time_until_reset(ts_iso)
                        if ts_iso and diff_sec <= 0:
                            rem_frac = 1.0
                        rem_pct = round(rem_frac * 100.0, 1)
                        seen_labels.add(label)
                        parsed_models.append({
                            "label": label,
                            "remaining_fraction": rem_frac,
                            "remaining_pct": rem_pct,
                            "reset_time": ts_iso,
                            "reset_desc": reset_desc,
                            "diff_sec": diff_sec,
                        })
                        return
        for _, wt, v in fs:
            if wt == 2 and len(v) > 4:
                _scan(v, depth + 1)

    _scan(raw)
    if not parsed_models:
        return {}

    groups = {
        "Claude": {"remaining_fraction": 1.0, "remaining_pct": 100.0, "reset_time": "", "reset_desc": "未知", "models": []},
        "Gemini Pro": {"remaining_fraction": 1.0, "remaining_pct": 100.0, "reset_time": "", "reset_desc": "未知", "models": []},
        "Gemini Flash": {"remaining_fraction": 1.0, "remaining_pct": 100.0, "reset_time": "", "reset_desc": "未知", "models": []},
        "GPT-OSS": {"remaining_fraction": 1.0, "remaining_pct": 100.0, "reset_time": "", "reset_desc": "未知", "models": []},
    }
    for m_entry in parsed_models:
        cat = categorize_model_label(m_entry["label"])
        if cat in groups:
            grp = groups[cat]
            grp["models"].append(m_entry)
            if len(grp["models"]) == 1 or m_entry["remaining_fraction"] < grp["remaining_fraction"]:
                grp["remaining_fraction"] = m_entry["remaining_fraction"]
                grp["remaining_pct"] = m_entry["remaining_pct"]
                grp["reset_time"] = m_entry["reset_time"]
                grp["reset_desc"] = m_entry["reset_desc"]

    quota_summary = {
        "gemini": {
            "displayName": "Gemini Models",
            "models_desc": "Gemini Flash / Gemini Pro",
            "weekly": dict(groups["Gemini Pro"], diff_sec=0.0),
            "5h": dict(groups["Gemini Pro"], diff_sec=0.0),
        },
        "claude_gpt": {
            "displayName": "Claude and GPT models",
            "models_desc": "Claude Opus / Sonnet / GPT-OSS",
            "weekly": dict(groups["Claude"], diff_sec=0.0),
            "5h": dict(groups["Claude"], diff_sec=0.0),
        },
    }
    for m_key in ("Gemini Pro", "Gemini Flash"):
        groups[m_key]["weekly"] = quota_summary["gemini"]["weekly"]
        groups[m_key]["5h"] = quota_summary["gemini"]["5h"]
    for m_key in ("Claude", "GPT-OSS"):
        groups[m_key]["weekly"] = quota_summary["claude_gpt"]["weekly"]
        groups[m_key]["5h"] = quota_summary["claude_gpt"]["5h"]

    return {
        "groups": groups,
        "quota_summary": quota_summary,
        "models": parsed_models,
    }


def _extract_proto_b64(auth_raw) -> str:
    """直接从 antigravityAuthStatus JSON 取 userStatusProtoBinaryBase64（parse_account_detail 不返回该字段）。"""
    try:
        obj = json.loads(auth_raw) if isinstance(auth_raw, (str, bytes)) else (auth_raw or {})
        return str(obj.get("userStatusProtoBinaryBase64") or "") if isinstance(obj, dict) else ""
    except Exception:
        return ""


def _collect_standalone_quotas(wanted_email: str, curr_email: str) -> dict:
    """在 Standalone 模式无 CLI CSRF Token 时，从本地 state.vscdb 与已保存账户解析最新配额快照。"""
    discovered = {}
    cached = get_cached_quotas()

    # 1. 从所有已备份账户提取 userStatusProtoBinaryBase64（作为缺省缓存补齐）
    for acc in list_accounts(auto_discover=False):
        em = (acc.get("email") or "").strip().lower()
        if not em:
            continue
        auth_raw = (acc.get("data") or {}).get("antigravityAuthStatus")
        detail = parse_account_detail(auth_raw) if auth_raw else {}
        b64 = _extract_proto_b64(auth_raw)
        if not b64:
            # 旧账户 JSON 无配额快照时，回退读取 App Profile
            b64 = _extract_proto_b64(_load_app_profile(em).get("antigravityAuthStatus"))
        parsed = _extract_quotas_from_user_status_b64(b64) if b64 else {}
        if parsed:
            discovered[em] = {
                "server_email": em,
                "groups": parsed["groups"],
                "quota_summary": parsed["quota_summary"],
                "models": parsed["models"],
            }
            if em not in cached:
                save_cached_quota(em, parsed["groups"], quota_summary=parsed["quota_summary"])
        elif em in cached:
            c_entry = cached[em]
            discovered[em] = {
                "server_email": em,
                "groups": c_entry.get("groups", {}),
                "quota_summary": c_entry.get("quota_summary", {}),
                "models": [
                    mo
                    for g in (c_entry.get("groups") or {}).values()
                    if isinstance(g, dict)
                    for mo in (g.get("models") or [])
                ],
            }

    # 2. 优先用当前 App state.vscdb 的最新快照覆盖对应账户（支持 UnifiedStateSync 与 AuthStatus）
    if os.path.exists(OLD_DB_PATH):
        db_data = read_db_data(OLD_DB_PATH)
        db_email, b64 = _extract_db_app_email_and_b64(db_data or {})
        if not db_email:
            db_email = (_get_app_login_username() or "").strip().lower()
        parsed = _extract_quotas_from_user_status_b64(b64) if b64 else {}
        if db_email and parsed:
            discovered[db_email] = {
                "server_email": db_email,
                "groups": parsed["groups"],
                "quota_summary": parsed["quota_summary"],
                "models": parsed["models"],
            }
            save_cached_quota(db_email, parsed["groups"], quota_summary=parsed["quota_summary"])

    return discovered


def _load_daemon_ls_discovery() -> dict:
    """读取 ~/.gemini/antigravity/daemon/*.json，按 pid 映射 {csrf, ports}（兼容 Standalone 模式）。"""
    daemon_dir = os.path.expandvars(r"%USERPROFILE%\.gemini\antigravity\daemon")
    mapping = {}
    if not os.path.isdir(daemon_dir):
        return mapping
    for fpath in glob.glob(os.path.join(daemon_dir, "*.json")):
        try:
            with open(fpath, "r", encoding="utf-8") as fp:
                info = json.load(fp)
            if not isinstance(info, dict):
                continue
            pid = int(info.get("pid") or 0)
            csrf = str(info.get("csrfToken") or "").strip()
            if pid <= 0 or not csrf:
                continue
            ports = []
            for pk in ("httpsPort", "httpPort"):
                pv = info.get(pk)
                if pv:
                    try:
                        ports.append(int(pv))
                    except Exception:
                        pass
            mapping[pid] = {"csrf": csrf, "ports": ports}
        except Exception:
            continue
    return mapping


def fetch_antigravity_quotas(target_email: str = None, timeout: float = 0.8, target_role: str = None) -> dict:
    """
    【极速探针】：通过本地 Connect-RPC 探测运行中的 LanguageServer，
    秒级拉取指定（或当前活跃）账户的全部 AI 模型真实配额与精确重置时间。
    特性：
    1. 进程-邮箱精准识别：按 target_email 严格过滤，绝不把其他账号的配额张冠李戴；
    2. 多实例全量收集：一次探测同时捕获所有运行中 LanguageServer，并分别写入各自账户的专属缓存快照；
    3. 支持返回 all_accounts_quotas 供多卡片批量刷新。
    """
    import urllib.request
    import ssl
    import subprocess
    t0 = time.time()

    curr_acc = get_current_account()
    curr_email = (curr_acc.get("email") or "").strip().lower()
    explicit_target = bool(str(target_email or "").strip())
    wanted_email = (target_email or curr_email).strip().lower()

    # 1. 搜寻系统中所有运行中的 language_server 进程及其 csrf_token，按创建时间倒序排查
    # 注意：只传 ['pid', 'name']，命中 language_server 后再按需读 cmdline/create_time，防止 Windows 内核态卡死！
    daemon_map = _load_daemon_ls_discovery()
    pids_tokens = []
    daemon_ports_by_pid = {}
    standalone_app_ls_found = False
    try:
        import psutil
        for p in psutil.process_iter(['pid', 'name']):
            try:
                pname = (p.info['name'] or '').lower()
                if 'language_server' in pname:
                    pid = p.info['pid']
                    cmd = p.info['cmdline'] if 'cmdline' in p.info else (p.cmdline() or [])
                    csrf = None
                    for i, c in enumerate(cmd):
                        if c == '--csrf_token' and i + 1 < len(cmd):
                            csrf = cmd[i + 1]
                        elif c.startswith('--csrf_token='):
                            csrf = c.split('=', 1)[1]
                    if not csrf and int(pid) in daemon_map:
                        d_entry = daemon_map[int(pid)]
                        csrf = d_entry.get("csrf")
                        if d_entry.get("ports"):
                            daemon_ports_by_pid[str(pid)] = list(d_entry["ports"])
                    if csrf:
                        if 'create_time' in p.info:
                            ctime = p.info['create_time']
                        else:
                            try:
                                ctime = p.create_time()
                            except Exception:
                                ctime = 0
                        pids_tokens.append((pid, csrf, ctime))
                    elif '--standalone' in cmd and _pid_belongs_to_app(pid):
                        standalone_app_ls_found = True
            except Exception:
                pass
        pids_tokens.sort(key=lambda x: x[2], reverse=True)
    except Exception as e:
        logger.debug(f"psutil 检测进程异常: {e}")

    if not pids_tokens:
        if standalone_app_ls_found:
            discovered = _collect_standalone_quotas(wanted_email, curr_email)
            # Standalone 模式下以当前 App 真实在线会话邮箱为最高权威（兼容外部手动切换账户）
            app_live = (_verify_app_standalone_session() or _get_app_login_username() or "").strip().lower()
            active_app_email = (
                (app_live if app_live in discovered else "")
                or app_live
                or (wanted_email if wanted_email in discovered else "")
                or wanted_email
                or curr_email
            )
            target_match = discovered.get(active_app_email) or (
                next(iter(discovered.values()), None) if discovered else None
            )
            if target_match:
                return {
                    "success": True,
                    "mode": "standalone_snapshot",
                    "error": None,
                    "account_email": target_match.get("server_email", active_app_email),
                    "target_pid": None,
                    "target_port": None,
                    "latency_ms": int((time.time() - t0) * 1000),
                    "groups": target_match.get("groups", {}),
                    "quota_summary": target_match.get("quota_summary", {}),
                    "models": target_match.get("models", []),
                    "all_accounts_quotas": discovered,
                }
            return {
                "success": False,
                "mode": "standalone_no_csrf",
                "error": "Antigravity 客户端运行中（Standalone 模式未暴露 CLI Token，且本地暂无可用配额快照）",
                "account_email": wanted_email or curr_email,
                "latency_ms": int((time.time() - t0) * 1000),
                "groups": {},
                "models": [],
                "all_accounts_quotas": {}
            }
        return {
            "success": False,
            "mode": "not_running",
            "error": "未检测到运行中的 Antigravity IDE 语言服务器进程",
            "account_email": wanted_email or curr_email,
            "latency_ms": int((time.time() - t0) * 1000),
            "groups": {},
            "models": [],
            "all_accounts_quotas": {}
        }

    # 2. 获取监听端口 (优先使用 daemon 发现文件端口，缺失时再通过 netstat 查找 LISTENING)
    pid_ports = dict(daemon_ports_by_pid)
    missing_pids = [str(pid) for pid, _, _ in pids_tokens if str(pid) not in pid_ports]
    if missing_pids:
        try:
            out = subprocess.check_output(
                ['netstat', '-ano'], shell=False, text=True, errors='ignore', timeout=3,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            for line in out.splitlines():
                if 'LISTENING' in line:
                    parts = line.strip().split()
                    if len(parts) >= 5:
                        addr = parts[1]
                        p_id = parts[-1]
                        if ':' in addr:
                            try:
                                port = int(addr.split(':')[-1])
                                pid_ports.setdefault(p_id, []).append(port)
                            except ValueError:
                                pass
        except Exception as e:
            logger.debug(f"netstat 端口获取异常: {e}")

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    discovered_accounts = {}

    # 3. 逐个尝试向本地端口发送 GetUserStatus 请求，精准提取各服务的真实用户与配额
    for pid, csrf, ctime in pids_tokens:
        ports = pid_ports.get(str(pid), [])
        for port in ports:
            for proto in ['https', 'http']:
                url = f"{proto}://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/GetUserStatus"
                req = urllib.request.Request(
                    url,
                    data=json.dumps({'metadata': {'ideName': 'antigravity', 'extensionName': 'antigravity', 'locale': 'en'}}).encode('utf-8'),
                    headers={
                        'Content-Type': 'application/json',
                        'Connect-Protocol-Version': '1',
                        'X-Codeium-Csrf-Token': csrf
                    }
                )
                try:
                    resp = urllib.request.urlopen(req, context=ctx, timeout=timeout)
                    data = json.loads(resp.read().decode('utf-8'))
                    us = data.get('userStatus', {})
                    raw_configs = us.get('cascadeModelConfigData', {}).get('clientModelConfigs', [])
                    if not raw_configs and 'clientModelConfigs' in data:
                        raw_configs = data.get('clientModelConfigs', [])

                    server_email = (us.get('email') or '').strip().lower()
                    if not server_email:
                        # 兼容：如果 userStatus 未直接暴露 email，尝试从当前活跃账户比对
                        server_email = curr_email

                    if raw_configs:
                        # 4. 解析各模型配额与聚合组
                        parsed_models = []
                        groups = {
                            "Claude": {"remaining_fraction": 1.0, "remaining_pct": 100.0, "reset_time": "", "reset_desc": "未知", "models": []},
                            "Gemini Pro": {"remaining_fraction": 1.0, "remaining_pct": 100.0, "reset_time": "", "reset_desc": "未知", "models": []},
                            "Gemini Flash": {"remaining_fraction": 1.0, "remaining_pct": 100.0, "reset_time": "", "reset_desc": "未知", "models": []},
                            "GPT-OSS": {"remaining_fraction": 1.0, "remaining_pct": 100.0, "reset_time": "", "reset_desc": "未知", "models": []},
                        }

                        for item in raw_configs:
                            q_info = item.get('quotaInfo')
                            label = item.get('label') or item.get('modelOrAlias', {}).get('model') or 'Unknown'
                            if not q_info:
                                continue
                            
                            rem_frac = q_info.get('remainingFraction')
                            rem_frac = float(rem_frac) if rem_frac is not None else 0.0
                            rem_pct = round(rem_frac * 100.0, 1)
                            reset_iso = q_info.get('resetTime', '')
                            diff_sec, reset_desc = format_time_until_reset(reset_iso)

                            model_entry = {
                                "label": label,
                                "remaining_fraction": rem_frac,
                                "remaining_pct": rem_pct,
                                "reset_time": reset_iso,
                                "reset_desc": reset_desc,
                                "diff_sec": diff_sec
                            }
                            parsed_models.append(model_entry)

                            cat = categorize_model_label(label)
                            if cat in groups:
                                grp = groups[cat]
                                grp["models"].append(model_entry)
                                # 聚合组采用具有代表性的最小值（最快耗尽）指标
                                if len(grp["models"]) == 1 or rem_frac < grp["remaining_fraction"]:
                                    grp["remaining_fraction"] = rem_frac
                                    grp["remaining_pct"] = rem_pct
                                    grp["reset_time"] = reset_iso
                                    grp["reset_desc"] = reset_desc

                        # 4.1 尝试请求 RetrieveUserQuotaSummary 获取双层限额（周限额与5小时滚动限额）
                        quota_summary = {}
                        try:
                            url_summary = f"{proto}://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/RetrieveUserQuotaSummary"
                            req_summary = urllib.request.Request(
                                url_summary,
                                data=json.dumps({'metadata': {'ideName': 'antigravity', 'extensionName': 'antigravity', 'locale': 'en'}}).encode('utf-8'),
                                headers={
                                    'Content-Type': 'application/json',
                                    'Connect-Protocol-Version': '1',
                                    'X-Codeium-Csrf-Token': csrf
                                }
                            )
                            resp_summary = urllib.request.urlopen(req_summary, context=ctx, timeout=timeout)
                            data_summary = json.loads(resp_summary.read().decode('utf-8'))
                            quota_summary = parse_quota_summary(data_summary)
                        except Exception:
                            pass

                        # 4.2 若获得了官方双层限额，注入到 groups 与各模型中；若未获得，优雅推导兜底
                        if quota_summary:
                            gw = quota_summary.get("gemini", {}).get("weekly", {})
                            g5 = quota_summary.get("gemini", {}).get("5h", {})
                            cw = quota_summary.get("claude_gpt", {}).get("weekly", {})
                            c5 = quota_summary.get("claude_gpt", {}).get("5h", {})
                            for m_key in ["Gemini Pro", "Gemini Flash"]:
                                if m_key in groups:
                                    groups[m_key]["weekly"] = gw
                                    groups[m_key]["5h"] = g5
                            for m_key in ["Claude", "GPT-OSS"]:
                                if m_key in groups:
                                    groups[m_key]["weekly"] = cw
                                    groups[m_key]["5h"] = c5
                        else:
                            # 兜底生成双层结构
                            quota_summary = {
                                "gemini": {
                                    "displayName": "Gemini Models",
                                    "models_desc": "Gemini Flash / Gemini Pro",
                                    "weekly": {
                                        "remaining_pct": groups["Gemini Pro"]["remaining_pct"],
                                        "remaining_fraction": groups["Gemini Pro"]["remaining_fraction"],
                                        "reset_time": groups["Gemini Pro"]["reset_time"],
                                        "reset_desc": groups["Gemini Pro"]["reset_desc"],
                                        "diff_sec": 0.0
                                    },
                                    "5h": {
                                        "remaining_pct": groups["Gemini Pro"]["remaining_pct"],
                                        "remaining_fraction": groups["Gemini Pro"]["remaining_fraction"],
                                        "reset_time": groups["Gemini Pro"]["reset_time"],
                                        "reset_desc": groups["Gemini Pro"]["reset_desc"],
                                        "diff_sec": 0.0
                                    }
                                },
                                "claude_gpt": {
                                    "displayName": "Claude and GPT models",
                                    "models_desc": "Claude Opus / Sonnet / GPT-OSS",
                                    "weekly": {
                                        "remaining_pct": groups["Claude"]["remaining_pct"],
                                        "remaining_fraction": groups["Claude"]["remaining_fraction"],
                                        "reset_time": groups["Claude"]["reset_time"],
                                        "reset_desc": groups["Claude"]["reset_desc"],
                                        "diff_sec": 0.0
                                    },
                                    "5h": {
                                        "remaining_pct": groups["Claude"]["remaining_pct"],
                                        "remaining_fraction": groups["Claude"]["remaining_fraction"],
                                        "reset_time": groups["Claude"]["reset_time"],
                                        "reset_desc": groups["Claude"]["reset_desc"],
                                        "diff_sec": 0.0
                                    }
                                }
                            }

                        # 自动持久化保存属于该账号的专属配额缓存！
                        if server_email:
                            save_cached_quota(server_email, groups, quota_summary=quota_summary)

                        # 如果当前账户已发现，优先保留配置更详细或更新的
                        is_app_proc = bool(_pid_belongs_to_app(pid))
                        if server_email not in discovered_accounts or (
                            target_role == "app" and is_app_proc and not discovered_accounts[server_email].get("is_app")
                        ) or (
                            target_role == "ide" and not is_app_proc and discovered_accounts[server_email].get("is_app")
                        ):
                            discovered_accounts[server_email] = {
                                "groups": groups,
                                "quota_summary": quota_summary,
                                "models": parsed_models,
                                "target_pid": pid,
                                "target_port": port,
                                "server_email": server_email,
                                "is_app": is_app_proc,
                            }
                        break
                except Exception:
                    pass

    latency_ms = int((time.time() - t0) * 1000)

    # 5. 精准匹配主结果。显式请求某个邮箱时必须严格命中；
    # 若仅指定 target_role（app/ide），优先匹配归属该端进程的实时在线账户，防止被另一端抢占。
    target_match = None
    role_norm = str(target_role or "").strip().lower()
    if explicit_target and wanted_email and wanted_email in discovered_accounts:
        target_match = discovered_accounts[wanted_email]
    elif not explicit_target and role_norm == "app":
        for info in discovered_accounts.values():
            if info.get("is_app"):
                target_match = info
                break
    elif not explicit_target and role_norm == "ide":
        for info in discovered_accounts.values():
            if not info.get("is_app"):
                target_match = info
                break
    if not target_match and not explicit_target:
        if wanted_email and wanted_email in discovered_accounts:
            target_match = discovered_accounts[wanted_email]
        elif curr_email and curr_email in discovered_accounts:
            target_match = discovered_accounts[curr_email]
        elif discovered_accounts:
            first_key = list(discovered_accounts.keys())[0]
            target_match = discovered_accounts[first_key]

    if not target_match:
        return {
            "success": False,
            "mode": "unreachable",
            "error": f"未检测到账户 {wanted_email or curr_email} 对应的在线语言服务器",
            "account_email": wanted_email or curr_email,
            "latency_ms": latency_ms,
            "groups": {},
            "quota_summary": {},
            "models": [],
            "all_accounts_quotas": discovered_accounts
        }

    return {
        "success": True,
        "mode": "live",
        "error": None,
        "account_email": target_match.get("server_email", wanted_email or curr_email),
        "target_pid": target_match.get("target_pid"),
        "target_port": target_match.get("target_port"),
        "latency_ms": latency_ms,
        "groups": target_match.get("groups", {}),
        "quota_summary": target_match.get("quota_summary", {}),
        "models": target_match.get("models", []),
        "all_accounts_quotas": discovered_accounts
    }


QUOTA_CACHE_FILE = os.path.join(ACCOUNTS_DIR, ".quota_cache.json")

def get_cached_quotas(cache_file: str = None) -> dict:
    """读取所有账户历史配额快照缓存"""
    f = cache_file or QUOTA_CACHE_FILE
    if not os.path.exists(f):
        return {}
    try:
        with open(f, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception as e:
        logger.debug(f"读取配额缓存失败: {e}")
        return {}


def save_cached_quota(email: str, groups: dict, quota_summary: dict = None, cache_file: str = None):
    """持久化缓存特定账户的配额快照（包含四大模型组与双层周限额）"""
    if not email:
        return
    f = cache_file or QUOTA_CACHE_FILE
    try:
        os.makedirs(os.path.dirname(f), exist_ok=True)
        cache = get_cached_quotas(f)
        entry = {
            "groups": groups,
            "updated_at": time.time(),
            "updated_at_str": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }
        if quota_summary:
            entry["quota_summary"] = quota_summary
        cache[email.lower()] = entry
        temp_file = f + f".tmp_{int(time.time() * 1000)}"
        with open(temp_file, "w", encoding="utf-8") as fp:
            json.dump(cache, fp, indent=2, ensure_ascii=False)
        os.replace(temp_file, f)
    except Exception as e:
        logger.debug(f"保存配额缓存异常: {e}")



def delete_account(target_email_or_file: str, accounts_dir: str = ACCOUNTS_DIR) -> tuple:
    """
    安全删除本地账户备份文件（备份并重命名为 .bak）
    """
    all_accs = list_accounts(accounts_dir)
    matched = None
    target_clean = target_email_or_file.strip().lower()

    for acc in all_accs:
        if os.path.normpath(acc["file_path"]).lower() == os.path.normpath(target_email_or_file).lower():
            matched = acc
            break
        if acc["email"].lower() == target_clean or acc["filename"].lower() == target_clean:
            matched = acc
            break

    if not matched:
        return False, f"未找到账户文件: {target_email_or_file}"

    fpath = matched["file_path"]
    try:
        bak_path = fpath + ".bak"
        if os.path.exists(bak_path):
            os.remove(bak_path)
        os.rename(fpath, bak_path)
        return True, f"已安全移除账户备份: {matched['email']}"
    except Exception as e:
        return False, f"删除账户失败: {e}"


def get_antigravity_cli_info() -> dict:
    """
    探测并获取系统 Antigravity CLI (agy) 状态与信息
    """
    import shutil
    import subprocess

    candidate_paths = [
        os.path.expandvars(r"%LOCALAPPDATA%\agy\bin\agy.exe"),
        os.path.expandvars(r"%USERPROFILE%\.gemini\bin\agy.exe"),
        os.path.expandvars(r"%APPDATA%\npm\agy.cmd"),
    ]

    cli_path = ""
    for cp in candidate_paths:
        if os.path.exists(cp):
            cli_path = cp
            break

    if not cli_path:
        which_agy = shutil.which("agy")
        if which_agy:
            cli_path = which_agy

    if not cli_path:
        return {
            "available": False,
            "path": "",
            "version": "",
            "commands": ["agy", "antigravity", "gemini"],
            "error": "未在标准路径找到 Antigravity CLI"
        }

    version_str = ""
    try:
        proc = subprocess.run(
            [cli_path, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            shell=False,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        if proc.returncode == 0 and proc.stdout:
            version_str = proc.stdout.strip().split("\n")[0].strip()
    except Exception as e:
        logger.debug(f"探测 CLI 版本异常: {e}")

    return {
        "available": bool(version_str or os.path.exists(cli_path)),
        "path": cli_path,
        "version": version_str or "1.2.3",
        "commands": ["agy", "antigravity", "gemini"],
        "error": None
    }


# ============================================================
# 夜间/定时账户自动轮询刷新与自动备份引擎（可按账户独立开关）
# ============================================================

AUTO_REFRESH_CONFIG_FILENAME = "auto_refresh_config.json"
DEFAULT_AUTO_REFRESH_CONFIG = {
    "enabled": True,
    "schedule_hour": 3,
    "schedule_minute": 0,
    "stale_days": 3.0,
    "accounts": [],
    "last_run_date": "",
    "last_run_summary": "",
}


def _auto_refresh_config_path(accounts_dir: str = ACCOUNTS_DIR) -> str:
    return os.path.join(accounts_dir, AUTO_REFRESH_CONFIG_FILENAME)


def _discover_local_app_profile_emails(accounts_dir: str = ACCOUNTS_DIR) -> list:
    """自适应扫描本机 app_profiles 目录下已建档的账户邮箱。"""
    profile_dir = os.path.join(accounts_dir, APP_PROFILES_DIRNAME)
    if not os.path.isdir(profile_dir):
        return []
    found = set()
    for fname in os.listdir(profile_dir):
        if not fname.endswith(".json") or fname.startswith("."):
            continue
        email = fname[:-5].strip().lower()
        if "@" in email:
            found.add(email)
    return sorted(found)


def get_auto_refresh_config(accounts_dir: str = ACCOUNTS_DIR, auto_create: bool = True) -> dict:
    """读取自动定期刷新配置；新机器缺失时自动扫描本机账户并自适应构建配置文件。"""
    cfg = dict(DEFAULT_AUTO_REFRESH_CONFIG)
    cfg["accounts"] = []
    path = _auto_refresh_config_path(accounts_dir)
    if not os.path.exists(path):
        discovered = _discover_local_app_profile_emails(accounts_dir)
        cfg["accounts"] = discovered
        if auto_create and os.path.isdir(accounts_dir):
            save_auto_refresh_config(cfg, accounts_dir)
        return cfg
    try:
        with open(path, "r", encoding="utf-8") as fp:
            loaded = json.load(fp)
        if isinstance(loaded, dict):
            cfg["enabled"] = bool(loaded.get("enabled", False))
            cfg["schedule_hour"] = max(0, min(23, int(loaded.get("schedule_hour", 3))))
            cfg["schedule_minute"] = max(0, min(59, int(loaded.get("schedule_minute", 0))))
            cfg["stale_days"] = max(0.1, float(loaded.get("stale_days", 3.0)))
            accts = loaded.get("accounts") or []
            if isinstance(accts, list):
                cfg["accounts"] = sorted(
                    {str(e).strip().lower() for e in accts if str(e).strip()}
                )
            cfg["last_run_date"] = str(loaded.get("last_run_date") or "")
            cfg["last_run_summary"] = str(loaded.get("last_run_summary") or "")
    except Exception as e:
        logger.warning(f"读取 Antigravity 自动刷新配置失败: {e}")
    return cfg


def save_auto_refresh_config(cfg: dict, accounts_dir: str = ACCOUNTS_DIR) -> bool:
    """原子保存自动定期刷新配置。"""
    os.makedirs(accounts_dir, exist_ok=True)
    normalized = dict(DEFAULT_AUTO_REFRESH_CONFIG)
    normalized["enabled"] = bool(cfg.get("enabled", False))
    normalized["schedule_hour"] = max(0, min(23, int(cfg.get("schedule_hour", 3))))
    normalized["schedule_minute"] = max(0, min(59, int(cfg.get("schedule_minute", 0))))
    normalized["stale_days"] = max(0.1, float(cfg.get("stale_days", 3.0)))
    accts = cfg.get("accounts") or []
    normalized["accounts"] = sorted(
        {str(e).strip().lower() for e in accts if str(e).strip()}
    )
    normalized["last_run_date"] = str(cfg.get("last_run_date") or "")
    normalized["last_run_summary"] = str(cfg.get("last_run_summary") or "")

    path = _auto_refresh_config_path(accounts_dir)
    temp = path + f".tmp_{int(time.time() * 1000)}"
    try:
        with open(temp, "w", encoding="utf-8") as fp:
            json.dump(normalized, fp, indent=2, ensure_ascii=False)
        os.replace(temp, path)
        return True
    except Exception as e:
        logger.error(f"保存 Antigravity 自动刷新配置失败: {e}")
        return False


def set_account_auto_refresh(email: str, enabled: bool, accounts_dir: str = ACCOUNTS_DIR) -> dict:
    """按单个账户邮箱开启或关闭自动定期刷新。"""
    em = str(email or "").strip().lower()
    cfg = get_auto_refresh_config(accounts_dir)
    if not em:
        return cfg
    accts = set(cfg.get("accounts") or [])
    if enabled:
        accts.add(em)
    else:
        accts.discard(em)
    cfg["accounts"] = sorted(accts)
    save_auto_refresh_config(cfg, accounts_dir)
    return cfg


def get_account_refresh_candidates(
    accounts_dir: str = ACCOUNTS_DIR,
    stale_days: float = None,
    now_ts: float = None,
    force: bool = False,
) -> list:
    """枚举已勾选自动刷新、且距上次更新/过期超过 stale_days 的账户候选列表。"""
    cfg = get_auto_refresh_config(accounts_dir)
    enabled_set = set(cfg.get("accounts") or [])
    if not enabled_set:
        return []
    threshold_days = float(cfg.get("stale_days", 3.0) if stale_days is None else stale_days)
    now_val = float(time.time() if now_ts is None else now_ts)

    candidates = []
    profile_dir = os.path.join(accounts_dir, APP_PROFILES_DIRNAME)
    for email in sorted(enabled_set):
        profile_path = os.path.join(profile_dir, f"{email}.json")
        if not os.path.exists(profile_path):
            continue
        profile = _load_app_profile(email, accounts_dir)
        if not _has_app_credential_snapshot(profile):
            continue
        health = _inspect_credential_snapshot_health(profile)
        mtime = os.path.getmtime(profile_path)
        age_days = round(max(0.0, (now_val - mtime) / 86400.0), 1)
        expired_days = float(health.get("expired_days") or 0.0)
        needs_refresh = force or (age_days >= threshold_days) or (
            bool(health.get("is_expired")) and expired_days >= threshold_days
        )
        if needs_refresh:
            candidates.append({
                "email": email,
                "age_days": age_days,
                "expired_days": expired_days,
                "is_expired": bool(health.get("is_expired")),
                "expiry_iso": health.get("expiry_iso") or "",
                "has_refresh_token": bool(health.get("has_refresh_token")),
            })
    return candidates


def _wait_for_fresh_credential(
    expected_email: str,
    previous_expiry_iso: str = "",
    timeout: float = 25.0,
) -> tuple:
    """等待客户端在后台刷新出新的 access_token expiry。返回 (refreshed_bool, new_expiry_iso)。"""
    deadline = time.time() + max(1.0, float(timeout))
    exp_email = str(expected_email or "").strip().lower()
    while time.time() < deadline:
        got = _read_credential_blob(_active_app_credential_target())
        if got:
            _, blob, _ = got
            try:
                obj = json.loads(blob.decode("utf-8", errors="ignore"))
                cur_email = str(obj.get("id_token_email") or "").strip().lower()
                tok = obj.get("token") if isinstance(obj.get("token"), dict) else {}
                new_exp = str(tok.get("expiry") or tok.get("expires_at") or tok.get("expiry_date") or "").strip()
                if cur_email == exp_email and new_exp and new_exp != previous_expiry_iso:
                    return True, new_exp
            except Exception:
                pass
        time.sleep(1.5)
    return False, previous_expiry_iso


def seconds_until_next_auto_refresh(
    cfg: dict = None,
    now_dt: datetime = None,
    accounts_dir: str = ACCOUNTS_DIR,
) -> float:
    """计算距下一次定时保鲜唤醒的精确秒数（用于零轮询单次定时器）。未启用返回 -1.0。"""
    if cfg is None:
        cfg = get_auto_refresh_config(accounts_dir)
    if not cfg.get("enabled"):
        return -1.0
    from datetime import timedelta
    now_val = now_dt if now_dt is not None else datetime.now()
    hour = max(0, min(23, int(cfg.get("schedule_hour", 3))))
    minute = max(0, min(59, int(cfg.get("schedule_minute", 0))))
    target = now_val.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now_val:
        target = target + timedelta(days=1)
    return max(5.0, (target - now_val).total_seconds())


def run_auto_refresh_cycle(
    accounts_dir: str = ACCOUNTS_DIR,
    wait_refresh_timeout: float = 25.0,
    force: bool = False,
) -> dict:
    """
    执行一次夜间/定时账户凭证自动保鲜流程：
    1. 仅处理 auto_refresh_config.json 中勾选的账户；
    2. 逐个切换到过期/超期账户，等待客户端用 refresh_token 刷新出新 expiry；
    3. 刷新成功后立即调用 backup_current_app_account() 覆盖快照（含 credential-user-scope）；
    4. 无论中途是否失败，结束时尽力切回原本在线的账户。
    """
    cfg = get_auto_refresh_config(accounts_dir)
    if not force and not cfg.get("enabled"):
        return {"ran": False, "reason": "auto_refresh_disabled", "results": []}

    candidates = get_account_refresh_candidates(accounts_dir=accounts_dir, force=force)
    if not candidates:
        summary = "无需刷新：所选账户均在有效期内"
        cfg["last_run_date"] = datetime.now().strftime("%Y-%m-%d")
        cfg["last_run_summary"] = summary
        save_auto_refresh_config(cfg, accounts_dir)
        return {"ran": True, "reason": "no_candidates", "summary": summary, "results": []}

    origin_email = _read_active_credential_email()
    results = []
    last_active = origin_email
    logger.info(
        f"[AG-REFRESH][START] origin={origin_email or 'none'} "
        f"candidates={[c['email'] for c in candidates]} force={force}"
    )

    for item in candidates:
        email = item["email"]
        prev_exp = item.get("expiry_iso") or ""
        try:
            ok, msg = _switch_app_account(email, accounts_dir=accounts_dir)
            if not ok:
                logger.warning(f"[AG-REFRESH][SWITCH_FAIL] account={email} reason={msg}")
                results.append({"email": email, "status": "switch_failed", "message": msg})
                continue
            last_active = email
            refreshed, new_exp = _wait_for_fresh_credential(
                email, previous_expiry_iso=prev_exp, timeout=wait_refresh_timeout
            )
            if refreshed:
                b_ok, b_msg, _ = backup_current_app_account(accounts_dir=accounts_dir)
                if b_ok:
                    logger.info(
                        f"[AG-REFRESH][OK] account={email} prev_expiry={prev_exp} new_expiry={new_exp} backup={b_msg}"
                    )
                else:
                    logger.error(
                        f"[AG-REFRESH][BACKUP_FAIL] account={email} new_expiry={new_exp} reason={b_msg}"
                    )
                results.append({
                    "email": email,
                    "status": "refreshed_and_backed_up" if b_ok else "refreshed_backup_failed",
                    "new_expiry": new_exp,
                    "message": b_msg,
                })
            else:
                # 客户端启动后可能不会在 25s 内立刻重写 token.expiry；
                # 只要系统凭据仍匹配目标邮箱且含 refresh_token，即视为切换有效并执行备份（补齐 credential-user-scope）。
                live_email = _read_active_credential_email()
                live_health = _inspect_credential_snapshot_health(_capture_app_credential_snapshot())
                if live_email == email and live_health.get("has_refresh_token"):
                    b_ok, b_msg, _ = backup_current_app_account(accounts_dir=accounts_dir)
                    if b_ok:
                        logger.info(
                            f"[AG-REFRESH][OK_KEEP] account={email} expiry={prev_exp} "
                            "note=客户端暂未触发expiry重写，但会话在线且含refresh_token，已更新备份"
                        )
                    else:
                        logger.error(
                            f"[AG-REFRESH][BACKUP_FAIL] account={email} reason={b_msg}"
                        )
                    results.append({
                        "email": email,
                        "status": "refreshed_and_backed_up" if b_ok else "refreshed_backup_failed",
                        "new_expiry": prev_exp,
                        "message": b_msg,
                    })
                else:
                    logger.warning(
                        f"[AG-REFRESH][NEED_LOGIN] account={email} live_email={live_email or 'none'} "
                        f"has_refresh={live_health.get('has_refresh_token')} prev_expiry={prev_exp} "
                        "reason=切换后会话无效或缺少refresh_token"
                    )
                    results.append({
                        "email": email,
                        "status": "needs_manual_login",
                        "message": "切换后会话无效或缺少 refresh_token，请在客户端手动登录验证",
                    })
        except Exception as e:
            logger.error(f"[AG-REFRESH][ERROR] account={email} err={e}")
            results.append({"email": email, "status": "error", "message": str(e)})

    # 尽力切回原始在线账户，避免影响第二天使用
    if origin_email and last_active != origin_email:
        try:
            r_ok, r_msg = _switch_app_account(origin_email, accounts_dir=accounts_dir)
            if r_ok:
                logger.info(f"[AG-REFRESH][RESTORE_ORIGIN] account={origin_email} status=ok")
            else:
                logger.warning(f"[AG-REFRESH][RESTORE_ORIGIN_FAIL] account={origin_email} reason={r_msg}")
        except Exception as e:
            logger.warning(f"[AG-REFRESH][RESTORE_ORIGIN_FAIL] account={origin_email} err={e}")

    ok_count = sum(1 for r in results if r["status"] == "refreshed_and_backed_up")
    fail_count = len(results) - ok_count
    summary = f"自动刷新完成：成功更新备份 {ok_count} 个，需关注/失败 {fail_count} 个"
    cfg["last_run_date"] = datetime.now().strftime("%Y-%m-%d")
    cfg["last_run_summary"] = summary
    save_auto_refresh_config(cfg, accounts_dir)
    logger.info(f"[AG-REFRESH][DONE] ok={ok_count} fail={fail_count} summary={summary}")
    return {
        "ran": True,
        "origin_email": origin_email,
        "summary": summary,
        "results": results,
    }



