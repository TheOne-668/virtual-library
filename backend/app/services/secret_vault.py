"""Secret 加密存储（P1，v2.5.22）。

口径：
- DB 里存的 secret（runtime_config 覆盖密钥、TMDB key、Trakt token/secret、
  WebDAV 备份密码等）统一 Fernet 加密，密文带 ``enc:v1:`` 前缀可识别；
- 密钥文件与供源密码共用 VL_SECRET_DIR/provider-password.key（600，密钥与密文分离）；
- 读到旧明文自动识别为明文（兼容存量），下次保存即加密；解密失败返回空串
  并视为未配置，绝不把密文当明文用（fail-closed）。
"""
from __future__ import annotations

PREFIX = "enc:v1:"


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt_value(value: str) -> str:
    v = str(value or "")
    if not v or is_encrypted(v):
        return v
    from .provider_credentials import encrypt_password

    return PREFIX + encrypt_password(v)


def decrypt_value(value) -> str:
    v = str(value or "")
    if not is_encrypted(v):
        return v  # 存量明文兼容
    from .provider_credentials import decrypt_password

    try:
        return decrypt_password(v[len(PREFIX):])
    except Exception:
        return ""  # fail-closed：密钥丢失时当未配置，不拿密文去请求


def encrypt_fields(data: dict, fields) -> dict:
    out = dict(data or {})
    for f in fields:
        if out.get(f):
            out[f] = encrypt_value(str(out[f]))
    return out


def sweep_plaintext_secrets(session) -> int:
    """存量明文 secret 一次性加密（v2.5.23）：runtime_config/tmdb/trakt
    三个已知键里未加密的 secret 字段原地加密，返回改动字段数。
    幂等：已加密跳过；解密失败不碰。启动时 app/worker 各跑一次无害。"""
    from ..models.schema import AppState

    changed = 0
    plans = {
        "runtime_config": ("mp_api_token", "emby_new_apikey", "emby_password"),
        "tmdb_settings": ("api_key",),
        "trakt_settings": ("client_secret", "access_token", "refresh_token"),
        "gemini_settings": ("api_key",),
    }
    for key, fields in plans.items():
        row = session.get(AppState, key)
        if not row or not isinstance(row.value, dict):
            continue
        data = dict(row.value)
        dirty = False
        for f in fields:
            v = data.get(f)
            if isinstance(v, str) and v and not is_encrypted(v):
                data[f] = encrypt_value(v)
                changed += 1
                dirty = True
        if dirty:
            from .app_state import merge_state
            merge_state(session, key, data)
    if changed:
        session.commit()
    return changed


def decrypt_fields(data: dict, fields) -> dict:
    out = dict(data or {})
    for f in fields:
        if out.get(f):
            out[f] = decrypt_value(out[f])
    return out
