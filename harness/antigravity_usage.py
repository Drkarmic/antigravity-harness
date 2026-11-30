"""Antigravity 本地额度查询（零 token 消耗）。

数据链路（全部本地/只读，不发任何模型对话请求）::

    Windows 凭据管理器 ``gemini:antigravity``
      -> token.access_token / token.refresh_token
      -> access_token 过期时用 refresh_token 换新（Antigravity 自带 OAuth 客户端）
      -> POST https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary
      -> 解析 groups[].buckets[]（weekly / 5h），与 Antigravity 的 View Usage 面板一致

为什么不是 ``fetchAvailableModels``：该接口确实能拿到每个模型的
``quotaInfo.remainingFraction`` / ``resetTime``，但没有 5 小时额度桶；
``retrieveUserQuotaSummary`` 直接返回面板上的两个分组和 weekly/5h 两个桶，
所以主路径用它，``retrieveUserQuota`` 与 ``fetchAvailableModels`` 只作降级。

安全约定：
* access_token / refresh_token / OAuth client secret 永不写入日志、JSON 或异常消息；
* 只调用额度读取接口，绝不调用 ``generateContent`` / ``streamGenerateContent`` /
  ``countTokens`` 等会产生用量或对话的接口。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

DEFAULT_CREDENTIAL_TARGET = "gemini:antigravity"
DEFAULT_CLOUDCODE_ENDPOINT = "https://daily-cloudcode-pa.googleapis.com"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"

# Antigravity/Gemini CLI 在安装包里的公开 installed-app OAuth 客户端。
# 这不是用户 token；可用环境变量覆盖。
# Antigravity/Gemini CLI 的 installed-app OAuth 客户端。
# 出于密钥扫描策略，仓库中不保存字面量；从环境变量或本地 oauth_client.local.json 读取。
def _load_oauth_client():
    hint = "请在环境变量 ANTIGRAVITY_OAUTH_CLIENT_ID / ANTIGRAVITY_OAUTH_CLIENT_SECRET"
    cid = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_ID", "").strip()
    csec = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "").strip()
    if cid and csec:
        return cid, csec
    local = pathlib.Path(__file__).with_name("oauth_client.local.json")
    if local.is_file():
        try:
            data = json.loads(local.read_text(encoding="utf-8"))
            cid = str(data.get("oauth_client_id", "")).strip()
            csec = str(data.get("oauth_client_secret", "")).strip()
        except (OSError, ValueError):
            pass
    if cid and csec:
        return cid, csec
    raise AntigravityUsageError("缺少 OAuth 客户端凭据：" + hint)


DEFAULT_OAUTH_CLIENT_ID = ""
DEFAULT_OAUTH_CLIENT_SECRET = ""
_SECRET_RE = re.compile(
    r"(ya29\.[A-Za-z0-9._-]+|1//[A-Za-z0-9._-]+|GOCSPX-[A-Za-z0-9._-]+)"
)
_ISO_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


class AntigravityUsageError(RuntimeError):
    """Antigravity 额度查询失败；消息里带具体卡点，但绝不含 token。"""


class AntigravityAuthError(AntigravityUsageError):
    """本地凭据缺失/过期/刷新失败。"""


def redact_secrets(text: str) -> str:
    """把误入字符串的 token/secret 替换掉，作为最后一道保险。"""
    return _SECRET_RE.sub("[REDACTED]", text or "")


# ----------------------------------------------------------------------
# dataclasses
# ----------------------------------------------------------------------
@dataclass
class AntigravityCredential:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expiry: datetime | None = None
    email: str = ""

    def to_safe_dict(self) -> dict[str, Any]:
        """只暴露非敏感元数据，供 JSON 输出/调试使用。"""
        return {
            "email": self.email,
            "expiry": self.expiry.isoformat() if self.expiry else "",
            "has_access_token": bool(self.access_token),
            "has_refresh_token": bool(self.refresh_token),
        }


@dataclass
class QuotaBucket:
    bucket_id: str
    label: str
    window: str
    remaining_fraction: float | None
    reset_time: str = ""
    reset_at: datetime | None = field(default=None, repr=False)
    description: str = ""
    disabled: bool = False

    def remaining_percent(self) -> float | None:
        if self.remaining_fraction is None:
            return None
        return round(self.remaining_fraction * 100.0, 2)

    def remaining_percent_rounded(self) -> int | None:
        if self.remaining_fraction is None:
            return None
        return int(round(self.remaining_fraction * 100.0))

    def reset_in(self, now: datetime | None = None, style: str = "zh") -> str:
        return _humanize_reset(self.reset_at, now, style=style)

    def to_dict(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or _now_utc()
        return {
            "bucket_id": self.bucket_id,
            "label": self.label,
            "window": self.window,
            "remaining_fraction": self.remaining_fraction,
            "remaining_percent": self.remaining_percent(),
            "remaining_percent_rounded": self.remaining_percent_rounded(),
            "reset_time": self.reset_time,
            "reset_time_utc": _format_utc(self.reset_at),
            "reset_time_local": _format_local(self.reset_at),
            "reset_in": _humanize_reset(self.reset_at, now, style="zh"),
            "reset_in_en": _humanize_reset(self.reset_at, now, style="en"),
            "disabled": self.disabled,
            "description": self.description,
        }


@dataclass
class QuotaGroup:
    name: str
    description: str = ""
    buckets: list[QuotaBucket] = field(default_factory=list)
    details: list[str] = field(default_factory=list)

    def weekly(self) -> QuotaBucket | None:
        return next((b for b in self.buckets if b.window == "weekly"), None)

    def five_hour(self) -> QuotaBucket | None:
        return next((b for b in self.buckets if b.window == "5h"), None)

    def to_dict(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or _now_utc()
        return {
            "name": self.name,
            "description": self.description,
            "buckets": [b.to_dict(now) for b in self.buckets],
            "details": self.details,
        }


@dataclass
class AntigravityUsage:
    groups: list[QuotaGroup]
    endpoint: str
    captured_at: str
    account: str = ""
    notes: list[str] = field(default_factory=list)
    captured_at_utc: datetime = field(default_factory=lambda: _now_utc(), repr=False)

    def to_dict(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or self.captured_at_utc
        return {
            "source": "antigravity-local",
            "endpoint": self.endpoint,
            "captured_at": self.captured_at,
            "account": self.account,
            "groups": [g.to_dict(now) for g in self.groups],
            "notes": self.notes,
        }


# ----------------------------------------------------------------------
# time helpers
# ----------------------------------------------------------------------
def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc(value: Any) -> datetime | None:
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    raw = _ISO_FRACTION_RE.sub(r"\1", raw)
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _format_local(dt: datetime | None) -> str:
    if dt is None:
        return ""
    local = dt.astimezone()
    text = local.strftime("%Y-%m-%d %H:%M:%S %Z").strip()
    if not text:
        text = local.strftime("%Y-%m-%d %H:%M:%S %z").strip()
    return text


def _format_utc(dt: datetime | None) -> str:
    if dt is None:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _humanize_reset(reset_at: datetime | None, now: datetime | None = None, style: str = "zh") -> str:
    if reset_at is None:
        return ""
    now = now or _now_utc()
    seconds = int((reset_at - now).total_seconds())
    if seconds <= 0:
        return "已到重置时间" if style == "zh" else "now"
    minutes = seconds // 60
    days, rem = divmod(minutes, 1440)
    hours, mins = divmod(rem, 60)
    if style == "en":
        parts: list[str] = []
        if days:
            parts.append(f"{days}d")
        if hours:
            parts.append(f"{hours}h")
        if not days and mins:
            parts.append(f"{mins}m")
        return " ".join(parts) or "<1m"
    parts = []
    if days:
        parts.append(f"{days}天")
    if hours:
        parts.append(f"{hours}小时")
    if not days and mins:
        parts.append(f"{mins}分钟")
    return "".join(parts) or "不到1分钟"


def _captured_at(now: datetime | None = None) -> str:
    return (now or _now_utc()).strftime("%Y-%m-%d %H:%M:%S UTC")


# ----------------------------------------------------------------------
# Windows Credential Manager
# ----------------------------------------------------------------------
class _CREDENTIALW(ctypes.Structure):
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


def read_windows_credential(target: str = DEFAULT_CREDENTIAL_TARGET) -> bytes:
    """读取 Windows 凭据管理器里的 Antigravity 登录凭据 blob。"""
    if sys.platform != "win32":
        raise AntigravityAuthError(
            "Antigravity 本地凭据目前只实现了 Windows Credential Manager（win32）。"
        )
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIALW)),
    ]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]

    pcred = ctypes.POINTER(_CREDENTIALW)()
    ok = advapi32.CredReadW(target, 1, 0, ctypes.byref(pcred))  # CRED_TYPE_GENERIC
    if not ok:
        code = ctypes.get_last_error()
        raise AntigravityAuthError(
            f"读不到 Windows 凭据管理器里的 `{target}`（CredReadW 错误 {code}）。"
            "请先启动并登录 Antigravity 桌面端。"
        )
    try:
        cred = pcred.contents
        size = int(cred.CredentialBlobSize)
        if size <= 0 or not cred.CredentialBlob:
            raise AntigravityAuthError(f"凭据 `{target}` 为空。")
        return bytes(bytearray(cred.CredentialBlob[i] for i in range(size)))
    finally:
        advapi32.CredFree(pcred)


def parse_credential_blob(blob: bytes) -> AntigravityCredential:
    """解析 ``gemini:antigravity`` 的 JSON blob；错误消息不含 blob 内容。"""
    try:
        obj = json.loads(blob.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AntigravityAuthError(
            f"Antigravity 凭据不是可解析的 JSON（{type(exc).__name__}）。"
        ) from None
    token = obj.get("token") if isinstance(obj, dict) else None
    if isinstance(token, str):
        token = {"access_token": token}
    if not isinstance(token, dict):
        raise AntigravityAuthError("Antigravity 凭据里没有 `token` 对象。")
    access = str(token.get("access_token") or "")
    refresh = str(token.get("refresh_token") or "")
    if not access and not refresh:
        raise AntigravityAuthError("Antigravity 凭据里既没有 access_token 也没有 refresh_token。")
    return AntigravityCredential(
        access_token=access,
        refresh_token=refresh,
        expiry=_parse_utc(token.get("expiry")),
        email=str(obj.get("id_token_email") or ""),
    )


# ----------------------------------------------------------------------
# OAuth / HTTP
# ----------------------------------------------------------------------
def _token_is_fresh(expiry: datetime | None, *, skew_seconds: int = 60) -> bool:
    if expiry is None:
        return False
    return expiry - timedelta(seconds=skew_seconds) > _now_utc()


def _oauth_settings() -> tuple[str, str]:
    return _load_oauth_client()


def _summarize_google_error(body: str) -> str:
    try:
        obj = json.loads(body)
    except (ValueError, TypeError):
        return redact_secrets(str(body or "").strip()[:300])
    err = obj.get("error") if isinstance(obj, dict) else None
    if isinstance(err, dict):
        status = str(err.get("status") or "").strip()
        message = str(err.get("message") or "").strip()
        text = f"{status} {message}".strip()
        return redact_secrets(text[:300] or "（无错误详情）")
    if err:
        return redact_secrets(str(err)[:300])
    return redact_secrets(json.dumps(obj, ensure_ascii=False)[:300])


def refresh_access_token(
    refresh_token: str,
    *,
    timeout: float = 20.0,
    client_id: str | None = None,
    client_secret: str | None = None,
) -> tuple[str, datetime | None]:
    """用 refresh_token 换 access_token；只返回 token 与到期时间，不打印。"""
    if not refresh_token:
        raise AntigravityAuthError("Antigravity 凭据里没有 refresh_token，无法自动续期。")
    cid, secret = _oauth_settings()
    cid = (client_id or cid).strip()
    secret = (client_secret or secret).strip()
    data = urllib.parse.urlencode(
        {
            "client_id": cid,
            "client_secret": secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        OAUTH_TOKEN_URL,
        data=data,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise AntigravityAuthError(
            f"刷新 Antigravity OAuth token 失败（HTTP {exc.code}）：{_summarize_google_error(body)}"
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AntigravityAuthError(
            f"连接 OAuth token 端点失败：{redact_secrets(str(exc))}"
        ) from None
    except json.JSONDecodeError:
        raise AntigravityAuthError("OAuth token 端点返回了非 JSON 响应。") from None

    access = str(payload.get("access_token") or "")
    if not access:
        raise AntigravityAuthError("OAuth 刷新成功但响应里没有 access_token。")
    expires_in = payload.get("expires_in")
    expiry = None
    if expires_in is not None:
        try:
            expiry = _now_utc() + timedelta(seconds=int(expires_in))
        except (TypeError, ValueError):
            expiry = None
    return access, expiry


def _post_quota_json(
    method: str,
    access_token: str,
    *,
    endpoint: str = DEFAULT_CLOUDCODE_ENDPOINT,
    body: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    url = f"{endpoint.rstrip('/')}/v1internal:{method}"
    data = json.dumps(body or {}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "antigravity/2.35.2",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body_text = exc.read().decode("utf-8", errors="replace")
        summary = _summarize_google_error(body_text)
        if exc.code in (401, 403):
            raise AntigravityAuthError(
                f"{method} 认证失败（HTTP {exc.code}）：{summary}"
            ) from None
        raise AntigravityUsageError(f"{method} 返回 HTTP {exc.code}：{summary}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AntigravityUsageError(
            f"连接 {url} 失败：{redact_secrets(str(exc))}"
        ) from None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        raise AntigravityUsageError(f"{method} 返回了非 JSON 响应（前 200 字符：{raw[:200]!r}）。") from None
    if not isinstance(obj, dict):
        raise AntigravityUsageError(f"{method} 返回的 JSON 不是对象。")
    return obj


def _request_quota(method: str, cred: AntigravityCredential, *, endpoint: str, timeout: float) -> dict[str, Any]:
    token = cred.access_token
    if not token or not _token_is_fresh(cred.expiry):
        if cred.refresh_token:
            token, expiry = refresh_access_token(cred.refresh_token, timeout=timeout)
            cred.access_token = token
            cred.expiry = expiry
        elif not token:
            raise AntigravityAuthError("Antigravity access_token 已缺失，且没有 refresh_token。")
    try:
        return _post_quota_json(method, token, endpoint=endpoint, timeout=timeout)
    except AntigravityAuthError:
        if not cred.refresh_token:
            raise
        token, expiry = refresh_access_token(cred.refresh_token, timeout=timeout)
        cred.access_token = token
        cred.expiry = expiry
        return _post_quota_json(method, token, endpoint=endpoint, timeout=timeout)


# ----------------------------------------------------------------------
# parsers
# ----------------------------------------------------------------------
def _normalize_group_name(name: str) -> str:
    text = (name or "").strip()
    if text.lower() == "claude and gpt models":
        return "Claude and GPT Models"
    return text or "Unknown group"


def _bucket_from_summary(raw: dict[str, Any]) -> QuotaBucket:
    reset_time = str(raw.get("resetTime") or "")
    fraction = raw.get("remainingFraction")
    try:
        fraction_value = float(fraction) if fraction is not None else None
    except (TypeError, ValueError):
        fraction_value = None
    return QuotaBucket(
        bucket_id=str(raw.get("bucketId") or ""),
        label=str(raw.get("displayName") or "Limit Remaining"),
        window=str(raw.get("window") or ""),
        remaining_fraction=fraction_value,
        reset_time=reset_time,
        reset_at=_parse_utc(reset_time),
        description=str(raw.get("description") or ""),
        disabled=bool(raw.get("disabled")),
    )


def parse_quota_summary(
    payload: dict[str, Any],
    *,
    account: str = "",
    endpoint: str = "v1internal:retrieveUserQuotaSummary",
    captured_at: str | None = None,
    notes: list[str] | None = None,
) -> AntigravityUsage:
    """解析 ``retrieveUserQuotaSummary``（与 Antigravity View Usage 面板同源）。"""
    raw_groups = payload.get("groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        raise AntigravityUsageError("retrieveUserQuotaSummary 响应里没有 groups。")
    groups: list[QuotaGroup] = []
    for raw_group in raw_groups:
        if not isinstance(raw_group, dict):
            continue
        buckets = [
            _bucket_from_summary(b)
            for b in (raw_group.get("buckets") or [])
            if isinstance(b, dict)
        ]
        if not buckets:
            continue
        groups.append(
            QuotaGroup(
                name=_normalize_group_name(str(raw_group.get("displayName") or "")),
                description=str(raw_group.get("description") or ""),
                buckets=buckets,
            )
        )
    if not groups:
        raise AntigravityUsageError("retrieveUserQuotaSummary 的 groups 里没有任何额度桶。")
    merged_notes = list(notes or [])
    merged_notes.append(
        "数据来自 Antigravity 本地登录凭据，只读额度接口，未发起任何模型对话。"
    )
    return AntigravityUsage(
        groups=groups,
        endpoint=endpoint,
        captured_at=captured_at or _captured_at(),
        account=account,
        notes=merged_notes,
    )


def _group_for_model(model_id: str) -> str | None:
    if model_id.startswith("gemini-"):
        return "Gemini Models"
    if model_id.startswith(("claude-", "gpt-")):
        return "Claude and GPT Models"
    return None


def _min_bucket(items: list[tuple[str, float, str]]) -> tuple[float, str]:
    # 缺 remainingFraction 的第三方模型按 0% 处理（与 Antigravity 面板一致）。
    return min(items, key=lambda item: item[1])[1:]


def parse_user_quota(
    payload: dict[str, Any],
    *,
    account: str = "",
    endpoint: str = "v1internal:retrieveUserQuota",
    captured_at: str | None = None,
    notes: list[str] | None = None,
) -> AntigravityUsage:
    """解析 ``retrieveUserQuota``（逐模型桶，降级路径）。"""
    raw_buckets = payload.get("buckets")
    if not isinstance(raw_buckets, list) or not raw_buckets:
        raise AntigravityUsageError("retrieveUserQuota 响应里没有 buckets。")
    grouped: dict[str, list[tuple[str, float, str]]] = {}
    for raw in raw_buckets:
        if not isinstance(raw, dict):
            continue
        model_id = str(raw.get("modelId") or "")
        if model_id.startswith("tab_"):
            continue
        group_name = _group_for_model(model_id)
        if group_name is None:
            continue
        fraction = raw.get("remainingFraction")
        try:
            value = float(fraction) if fraction is not None else 0.0
        except (TypeError, ValueError):
            value = 0.0
        grouped.setdefault(group_name, []).append(
            (model_id, value, str(raw.get("resetTime") or ""))
        )
    if not grouped:
        raise AntigravityUsageError("retrieveUserQuota 里没有可归组的 Gemini/Claude/GPT 模型。")

    groups: list[QuotaGroup] = []
    for name in ("Gemini Models", "Claude and GPT Models"):
        items = grouped.get(name)
        if not items:
            continue
        min_value, min_reset = _min_bucket(items)
        details = [
            f"{model_id}: {int(round(value * 100))}% left"
            for model_id, value, _ in sorted(items, key=lambda item: item[0])
        ]
        groups.append(
            QuotaGroup(
                name=name,
                description="按组内最低剩余比例汇总（逐模型详情见下）。",
                buckets=[
                    QuotaBucket(
                        bucket_id=f"{name.split()[0].lower()}-weekly",
                        label="Weekly Limit Remaining",
                        window="weekly",
                        remaining_fraction=min_value,
                        reset_time=min_reset,
                        reset_at=_parse_utc(min_reset),
                        description="降级路径：retrieveUserQuota 没有 5 小时桶。",
                    )
                ],
                details=details,
            )
        )
    if not groups:
        raise AntigravityUsageError("retrieveUserQuota 无法形成任何模型分组。")
    merged_notes = list(notes or [])
    merged_notes.append("已降级到 retrieveUserQuota：只有 weekly 桶，5h 桶不可用。")
    merged_notes.append(
        "数据来自 Antigravity 本地登录凭据，只读额度接口，未发起任何模型对话。"
    )
    return AntigravityUsage(
        groups=groups,
        endpoint=endpoint,
        captured_at=captured_at or _captured_at(),
        account=account,
        notes=merged_notes,
    )


def parse_available_models(
    payload: dict[str, Any],
    *,
    account: str = "",
    endpoint: str = "v1internal:fetchAvailableModels",
    captured_at: str | None = None,
    notes: list[str] | None = None,
) -> AntigravityUsage:
    """解析 ``fetchAvailableModels``（逐模型 quotaInfo，最后降级路径）。"""
    models = payload.get("models")
    if not isinstance(models, dict) or not models:
        raise AntigravityUsageError("fetchAvailableModels 响应里没有 models。")
    grouped: dict[str, list[tuple[str, float, str, str]]] = {}
    for key, raw in models.items():
        if not isinstance(raw, dict) or str(key).startswith("tab_"):
            continue
        provider = str(raw.get("modelProvider") or "")
        if provider == "MODEL_PROVIDER_GOOGLE":
            group_name = "Gemini Models"
        elif provider in ("MODEL_PROVIDER_ANTHROPIC", "MODEL_PROVIDER_OPENAI"):
            group_name = "Claude and GPT Models"
        else:
            continue
        quota = raw.get("quotaInfo") if isinstance(raw.get("quotaInfo"), dict) else {}
        fraction = quota.get("remainingFraction")
        try:
            value = float(fraction) if fraction is not None else 0.0
        except (TypeError, ValueError):
            value = 0.0
        display = str(raw.get("displayName") or key)
        grouped.setdefault(group_name, []).append(
            (str(key), value, str(quota.get("resetTime") or ""), display)
        )
    if not grouped:
        raise AntigravityUsageError("fetchAvailableModels 里没有可归组的 Gemini/Claude/GPT 模型。")

    groups: list[QuotaGroup] = []
    for name in ("Gemini Models", "Claude and GPT Models"):
        items = grouped.get(name)
        if not items:
            continue
        min_value, min_reset = _min_bucket([(key, value, reset) for key, value, reset, _ in items])
        details = [
            f"{display}: {int(round(value * 100))}% left"
            for _, value, _, display in sorted(items, key=lambda item: item[3])
        ]
        groups.append(
            QuotaGroup(
                name=name,
                description="按组内最低剩余比例汇总（逐模型详情见下）。",
                buckets=[
                    QuotaBucket(
                        bucket_id=f"{name.split()[0].lower()}-weekly",
                        label="Weekly Limit Remaining",
                        window="weekly",
                        remaining_fraction=min_value,
                        reset_time=min_reset,
                        reset_at=_parse_utc(min_reset),
                        description="降级路径：fetchAvailableModels 没有 5 小时桶。",
                    )
                ],
                details=details,
            )
        )
    if not groups:
        raise AntigravityUsageError("fetchAvailableModels 无法形成任何模型分组。")
    merged_notes = list(notes or [])
    merged_notes.append("已降级到 fetchAvailableModels：只有 weekly 桶，缺 remainingFraction 的模型按 0% 处理。")
    merged_notes.append(
        "数据来自 Antigravity 本地登录凭据，只读额度接口，未发起任何模型对话。"
    )
    return AntigravityUsage(
        groups=groups,
        endpoint=endpoint,
        captured_at=captured_at or _captured_at(),
        account=account,
        notes=merged_notes,
    )


# ----------------------------------------------------------------------
# live fetch
# ----------------------------------------------------------------------
def _mask_email(email: str) -> str:
    local, sep, domain = (email or "").partition("@")
    if not sep or not domain:
        return ""
    if len(local) <= 2:
        return f"***@{domain}"
    return f"{local[:2]}***@{domain}"


def fetch_antigravity_usage(
    *,
    credential_target: str | None = None,
    endpoint: str | None = None,
    timeout: float = 20.0,
) -> AntigravityUsage:
    """读取本地凭据并查询 Antigravity 额度；不发任何模型对话请求。"""
    target = (credential_target or os.environ.get("ANTIGRAVITY_CREDENTIAL_TARGET", "")).strip()
    target = target or DEFAULT_CREDENTIAL_TARGET
    base = (endpoint or os.environ.get("ANTIGRAVITY_CLOUDCODE_ENDPOINT", "")).strip()
    base = base or DEFAULT_CLOUDCODE_ENDPOINT

    cred = parse_credential_blob(read_windows_credential(target))
    account = _mask_email(cred.email)

    first_error: object = None
    second_error: object = None
    try:
        payload = _request_quota(
            "retrieveUserQuotaSummary", cred, endpoint=base, timeout=timeout
        )
        return parse_quota_summary(
            payload,
            account=account,
            endpoint=f"{base.rstrip('/')}/v1internal:retrieveUserQuotaSummary",
        )
    except AntigravityAuthError:
        raise
    except AntigravityUsageError as exc:
        first_error = exc
        first_note = f"retrieveUserQuotaSummary 不可用：{exc}"

    try:
        payload = _request_quota("retrieveUserQuota", cred, endpoint=base, timeout=timeout)
        return parse_user_quota(
            payload,
            account=account,
            endpoint=f"{base.rstrip('/')}/v1internal:retrieveUserQuota",
            notes=[first_note, "已降级到 retrieveUserQuota。"],
        )
    except AntigravityAuthError:
        raise
    except AntigravityUsageError as exc:
        second_error = exc
        second_note = f"retrieveUserQuota 也不可用：{exc}"

    try:
        payload = _request_quota("fetchAvailableModels", cred, endpoint=base, timeout=timeout)
        return parse_available_models(
            payload,
            account=account,
            endpoint=f"{base.rstrip('/')}/v1internal:fetchAvailableModels",
            notes=[first_note, second_note, "已降级到 fetchAvailableModels。"],
        )
    except AntigravityAuthError:
        raise
    except AntigravityUsageError as third_error:
        raise AntigravityUsageError(
            "Antigravity 额度接口全部失败："
            f"retrieveUserQuotaSummary={first_error}；"
            f"retrieveUserQuota={second_error}；"
            f"fetchAvailableModels={third_error}"
        ) from None


# ----------------------------------------------------------------------
# formatting
# ----------------------------------------------------------------------
def _group_summary(group: QuotaGroup, now: datetime | None = None) -> str:
    now = now or _now_utc()
    parts: list[str] = []
    weekly = group.weekly()
    if weekly and weekly.remaining_percent_rounded() is not None:
        parts.append(
            f"{weekly.remaining_percent_rounded()}% left / resets in {weekly.reset_in(now, 'en')}"
        )
    five = group.five_hour()
    if five and five.remaining_percent_rounded() is not None:
        text = f"5h limit {five.remaining_percent_rounded()}% left / resets in {five.reset_in(now, 'en')}"
        if five.disabled:
            text += " (disabled)"
        parts.append(text)
    if not parts:
        return group.name
    return f"{group.name}：" + "；".join(parts)


def format_antigravity_usage(usage: AntigravityUsage, now: datetime | None = None) -> str:
    """把额度对象格式化成可原样粘贴的中文报告（不含 token）。"""
    now = now or usage.captured_at_utc
    lines = ["Antigravity 用量（本地凭据直连，零模型对话）"]
    if usage.account:
        lines.append(f"  账户：{usage.account}")
    lines.append(f"  查询时间：{usage.captured_at}")
    for group in usage.groups:
        lines.append("  " + _group_summary(group, now))
        for bucket in group.buckets:
            pct = bucket.remaining_percent_rounded()
            if pct is None:
                line = f"    {bucket.label}（{bucket.window}）：remainingFraction 缺失"
            else:
                line = f"    {bucket.label}（{bucket.window}）：剩余 {pct}%"
                precise = bucket.remaining_percent()
                if precise is not None and abs(precise - pct) >= 0.01:
                    line += f"（{precise:.2f}%）"
                line += f" / 已用 {100 - pct}%"
            if bucket.reset_time:
                utc = _format_utc(bucket.reset_at)
                countdown = bucket.reset_in(now, "zh")
                if utc:
                    line += f" / 重置：{utc}"
                if countdown:
                    line += f"（{countdown}后）"
            if bucket.disabled:
                line += " / disabled（当前不适用）"
            lines.append(line)
        if group.description:
            lines.append(f"    {group.description}")
        for detail in group.details:
            lines.append(f"    - {detail}")
        for bucket in group.buckets:
            if bucket.description:
                lines.append(f"    {bucket.label} 说明：{bucket.description}")
    lines.append(f"  数据来源：{usage.endpoint}（Antigravity 本地登录凭据）")
    for note in usage.notes:
        lines.append(f"  说明：{note}")
    return "\n".join(lines)


def collect_antigravity_usage(
    *,
    credential_target: str | None = None,
    endpoint: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """CLI/插件友好的报告包装；失败时返回错误而不是抛异常。"""
    report: dict[str, Any] = {
        "captured_at": _captured_at(),
        "source": "antigravity-local",
        "antigravity": None,
        "antigravity_error": "",
    }
    try:
        usage = fetch_antigravity_usage(
            credential_target=credential_target,
            endpoint=endpoint,
            timeout=timeout,
        )
        data = usage.to_dict()
        report["captured_at"] = data["captured_at"]
        report["antigravity"] = data
        report["antigravity_text"] = format_antigravity_usage(usage)
    except AntigravityUsageError as exc:
        report["antigravity_error"] = redact_secrets(str(exc))
    except Exception as exc:  # noqa: BLE001 - 兜底也要脱敏
        report["antigravity_error"] = redact_secrets(
            f"{type(exc).__name__}: {exc}"
        )
    return report


__all__ = [
    "AntigravityAuthError",
    "AntigravityCredential",
    "AntigravityUsage",
    "AntigravityUsageError",
    "DEFAULT_CLOUDCODE_ENDPOINT",
    "DEFAULT_CREDENTIAL_TARGET",
    "QuotaBucket",
    "QuotaGroup",
    "collect_antigravity_usage",
    "fetch_antigravity_usage",
    "format_antigravity_usage",
    "parse_available_models",
    "parse_credential_blob",
    "parse_quota_summary",
    "parse_user_quota",
    "read_windows_credential",
    "redact_secrets",
    "refresh_access_token",
]
