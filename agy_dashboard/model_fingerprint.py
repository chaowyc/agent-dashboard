"""Dual-layer Model Fingerprinting & Authenticity Verification Engine.

Layer 1 (Passive Telemetry Audit — 0 extra tokens, 0 outbound requests):
- Audits local session logs across AGY (Subscription / Vertex / AI Studio), Codex,
  and DeepSeek for physical billing & protocol anomalies:
  * Reasoning/Thinking stripping on declared reasoning models
  * Zero prompt-cache hit rate across long multi-turn sessions or non-aligned cache steps
  * Unverified third-party / custom relay providers (`~/.codex/config.toml`, custom URLs)
- Safely discovers local endpoint presets without ever reading or exposing raw secrets
  in API payloads.

Layer 2 (Active 4-Dimensional Deterministic Probe — on-demand user action only):
- Supports `openai` (/v1/chat/completions), `anthropic` (/v1/messages), and `gemini`
  (/v1beta/models/{model}:generateContent) wire protocols using stdlib `urllib.request`.
- 4 forensic dimensions:
  1. Protocol, Gateway & Streaming Kinematics (TTFT, decode TPS, headers, ID/usage footprint)
  2. Differential Tokenizer & Hidden-Prompt Forensics (`(tok(5x) - tok(1x)) / 4` cancels chat
     framing to measure exact digit + classical-CJK BPE density and expose hidden prompt wrappers)
  3. Dynamic Seeded Anti-Downgrade / IQ Challenge (fresh randomized modular arithmetic, bitwise
     trace, and exact character-length acrostic graded 100% deterministically in Python)
  4. Prompt Cache Honesty Probe (optional dual-prefix request verifying real cache-read accounting)
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import socket
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from contextlib import closing
import glob
from pathlib import Path
import shutil
import tempfile
from typing import Any, Callable, Mapping

from .external_collectors import _test_flock_active
from .utils import (
    enforce_private_file_perms,
    ensure_private_dir,
    parse_iso_utc,
    redact_all_text,
    resolve_default_data_dir,
    run_cmd_pg,
)


BASELINES_PATH = Path(__file__).resolve().parent / "fingerprints" / "baselines.json"
VALID_PROTOCOLS = frozenset({"openai", "anthropic", "gemini"})
VALID_CLI_RUNNERS = frozenset({"agy", "codex", "dsh"})
PROBE_ID_RE = re.compile(r"^fp-[0-9a-f]{12,24}$")
CHALLENGE_ID_RE = re.compile(r"^fpc-[0-9a-f]{12,24}$")
MODEL_ARG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$")

# Transport signature:
# (method, url, headers, body_bytes, timeout_sec, stream) -> (status, lower_headers, raw_body, ttft_ms, total_ms)
TransportFn = Callable[
    [str, str, dict[str, str], bytes, float, bool],
    tuple[int, dict[str, str], bytes, float, float],
]


class FingerprintError(Exception):
    """Structured HTTP-mapped error for `/api/fingerprint/*` endpoints."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = int(status)
        self.code = code
        self.message = message
        self.payload = {"ok": False, "error": code, "message": message}


def load_baselines(path: Path | None = None) -> dict[str, Any]:
    target = path or BASELINES_PATH
    with open(target, "r", encoding="utf-8") as f:
        return json.load(f)


def infer_claimed_family(model_name: str, baselines: dict[str, Any]) -> dict[str, Any] | None:
    m = (model_name or "").strip().lower()
    if not m:
        return None
    for fam in baselines.get("families") or []:
        for pat in fam.get("model_patterns") or []:
            if pat.lower() in m:
                return fam
    return None


def is_claimed_reasoning_model(model_name: str, family: dict[str, Any] | None = None) -> bool:
    m = (model_name or "").strip().lower()
    if not m:
        return False
    if any(x in m for x in ("flash-lite", "lite", "haiku", "mini", "luna")):
        return "thinking" in m
    if any(
        x in m
        for x in (
            "thinking",
            "reasoner",
            "-r1",
            "o1",
            "o3",
            "o4",
            "astra",
            "xhigh",
            "carbon",
            "argon",
        )
    ):
        return True
    if family:
        for pat in family.get("reasoning_patterns") or []:
            if pat.lower() in m:
                return True
    return False


def validate_and_normalize_base_url(base_url: str) -> str:
    """Validate HTTP(S) base URL and reject unsafe schemes or embedded credentials."""
    raw = (base_url or "").strip()
    if not raw:
        raise FingerprintError(400, "missing_base_url", "请填写待测接口的 Base URL。")
    if any(ch in raw for ch in ("\r", "\n", "\t", " ")):
        raise FingerprintError(400, "invalid_base_url", "Base URL 包含非法空白或控制字符。")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() not in ("http", "https"):
        raise FingerprintError(400, "invalid_scheme", "仅支持 http:// 或 https:// 协议地址。")
    if not parsed.hostname:
        raise FingerprintError(400, "invalid_base_url", "Base URL 缺少有效主机名。")
    if parsed.username or parsed.password:
        raise FingerprintError(400, "credentials_in_url", "请勿在 Base URL 中内嵌用户名或密码。")
    if parsed.query or parsed.fragment:
        raise FingerprintError(400, "query_in_base_url", "Base URL 请勿附带查询参数（API Key 请填入密钥栏）。")
    clean_path = parsed.path.rstrip("/")
    netloc = parsed.netloc
    return urllib.parse.urlunsplit((parsed.scheme.lower(), netloc, clean_path, "", ""))


def mask_endpoint_url(base_url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit((base_url or "").strip())
        if not parsed.scheme or not parsed.hostname:
            return redact_all_text(base_url or "")
        port_part = f":{parsed.port}" if parsed.port else ""
        path_part = parsed.path.rstrip("/")
        return redact_all_text(f"{parsed.scheme.lower()}://{parsed.hostname}{port_part}{path_part}")
    except Exception:
        return redact_all_text(base_url or "")


_CGNAT_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
_ALIBABA_IMDS_IP = ipaddress.ip_address("100.100.100.200")
_BLOCKED_METADATA_HOSTS = frozenset({"metadata", "metadata.google.internal", "instance-data", "instance-data.ec2.internal"})
DEFAULT_LOCAL_LLM_PORTS = frozenset({11434, 8000, 8080, 1234, 5000, 30000})


def classify_probe_target_ip(raw_ip: str) -> str:
    """Classify a literal IP into `'blocked'`, `'loopback'`, `'private'`, or `'public'` using stdlib `ipaddress`."""
    s = (raw_ip or "").strip().strip("[]")
    if "%" in s:
        s = s.split("%", 1)[0]
    ip_obj = ipaddress.ip_address(s)
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if ip_obj == _ALIBABA_IMDS_IP:
        return "blocked"
    if ip_obj.is_link_local or ip_obj.is_unspecified or ip_obj.is_multicast or ip_obj.is_reserved:
        return "blocked"
    if isinstance(ip_obj, ipaddress.IPv4Address) and str(ip_obj) == "255.255.255.255":
        return "blocked"
    if ip_obj.is_loopback:
        return "loopback"
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_TAILSCALE_NET:
        return "private"
    if ip_obj.is_private:
        return "private"
    return "public"


def authorize_probe_target_url(
    norm_burl: str,
    *,
    allow_local_target: bool = False,
    is_trusted_preset: bool = False,
    caller_is_loopback: bool = True,
    resolve_dns: bool = False,
) -> str:
    """Enforce SSRF outbound target policy and return target class (`'loopback'`, `'private'`, or `'public'`)."""
    parsed = urllib.parse.urlsplit(norm_burl)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    env_local = (os.environ.get("AGY_FP_ALLOW_LOCAL_TARGETS") or "").strip().lower() in ("1", "true", "yes", "on")
    local_authorized = bool(allow_local_target or env_local or is_trusted_preset)

    if not caller_is_loopback and not is_trusted_preset:
        raise FingerprintError(
            403,
            "custom_probe_loopback_only",
            "安全策略：自定义端点主动探针仅允许从本机回环 (127.0.0.1) 发起；远程客户端仅可使用本机已配置预设。",
        )

    if host in _BLOCKED_METADATA_HOSTS:
        raise FingerprintError(403, "target_ip_blocked", "安全拦截：禁止访问云实例元数据或保留主机。")

    # 1. Check literal IP or well-known local hostnames immediately
    ip_classes: list[str] = []
    is_literal_ip = False
    try:
        ip_classes.append(classify_probe_target_ip(host))
        is_literal_ip = True
    except ValueError:
        if host == "localhost" or host.endswith(".localhost"):
            ip_classes.append("loopback")
        elif host.endswith((".local", ".internal", ".lan", ".home.arpa")):
            ip_classes.append("private")

    # 2. Resolve DNS when executing real outbound HTTP requests to prevent DNS-rebinding SSRF
    if resolve_dns and not is_literal_ip:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise FingerprintError(
                502,
                "upstream_unreachable",
                f"无法解析目标主机名：{redact_all_text(str(exc))}",
            ) from exc
        for info in infos:
            sockaddr = info[4]
            if sockaddr and sockaddr[0]:
                try:
                    ip_classes.append(classify_probe_target_ip(str(sockaddr[0])))
                except ValueError:
                    ip_classes.append("blocked")

    if not ip_classes:
        return "public"

    if "blocked" in ip_classes:
        raise FingerprintError(
            403,
            "target_ip_blocked",
            "安全拦截：目标解析为链路本地、云元数据 (169.254.0.0/16) 或保留地址，已拒绝出站连接。",
        )
    if "private" in ip_classes:
        if not caller_is_loopback or not local_authorized:
            raise FingerprintError(
                403,
                "private_target_opt_in_required",
                "安全拦截：目标为私有内网地址；如需探测内网自建推理服务，请在本机勾选「允许探测本机/内网推理服务」。",
            )
        return "private"
    if "loopback" in ip_classes:
        if not caller_is_loopback:
            raise FingerprintError(403, "custom_probe_loopback_only", "安全拦截：禁止远程客户端探测服务端回环地址。")
        if not local_authorized and port not in DEFAULT_LOCAL_LLM_PORTS:
            raise FingerprintError(
                403,
                "local_port_not_authorized",
                f"安全拦截：本机回环端口 {port} 不在默认本地推理端口白名单内；如需探测自定义本机端口，请显式勾选「允许探测本机/内网推理服务」。",
            )
        return "loopback"
    return "public"


def _url_origin(base_url: str) -> tuple[str, str, int | None]:
    parsed = urllib.parse.urlsplit(base_url)
    return (parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port)


def _scrub_literal_secret(value: Any, secret: str) -> Any:
    """Recursively scrub exact ephemeral API key literal (and URL-encoded form) + standard secret regexes."""
    clean_secret = (secret or "").strip()
    encoded_secret = urllib.parse.quote(clean_secret, safe="") if clean_secret else ""
    if isinstance(value, str):
        out = value
        if clean_secret:
            out = out.replace(clean_secret, "[REDACTED]")
        if encoded_secret and encoded_secret != clean_secret:
            out = out.replace(encoded_secret, "[REDACTED]")
        return redact_all_text(out)
    if isinstance(value, list):
        return [_scrub_literal_secret(item, clean_secret) for item in value]
    if isinstance(value, dict):
        return {k: _scrub_literal_secret(v, clean_secret) for k, v in value.items()}
    return value


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP 30x redirects on active probes to prevent SSRF or cross-origin header leakage."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise FingerprintError(
            502,
            "redirect_blocked",
            f"安全拦截：目标端点返回 HTTP {code} 重定向，已阻止跨源转发请求或鉴权头。",
        )


def _default_http_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: bytes,
    timeout: float,
    stream: bool,
) -> tuple[int, dict[str, str], bytes, float, float]:
    req = urllib.request.Request(url=url, data=body, headers=headers, method=method)
    ctx = ssl.create_default_context()
    opener = urllib.request.build_opener(
        _NoRedirectHandler(),
        urllib.request.HTTPSHandler(context=ctx),
    )
    t0 = time.perf_counter()
    ttft_ms = 0.0
    chunks: list[bytes] = []
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            if stream:
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    chunks.append(line)
                    if ttft_ms <= 0.0:
                        s = line.strip()
                        if s.startswith(b"data:") and s not in (b"data: [DONE]", b"data:[DONE]"):
                            ttft_ms = (time.perf_counter() - t0) * 1000.0
            else:
                raw = resp.read()
                ttft_ms = (time.perf_counter() - t0) * 1000.0
                chunks.append(raw)
            total_ms = (time.perf_counter() - t0) * 1000.0
            if ttft_ms <= 0.0:
                ttft_ms = total_ms
            return status, resp_headers, b"".join(chunks), ttft_ms, total_ms
    except urllib.error.HTTPError as exc:
        total_ms = (time.perf_counter() - t0) * 1000.0
        err_body = b""
        try:
            err_body = exc.read()
        except Exception:
            pass
        hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        return int(exc.code), hdrs, err_body, total_ms, total_ms
    except urllib.error.URLError as exc:
        raise FingerprintError(
            502,
            "upstream_unreachable",
            f"无法连接目标端点：{redact_all_text(str(exc.reason))}",
        ) from exc
    except TimeoutError as exc:
        raise FingerprintError(504, "upstream_timeout", "目标端点响应超时。") from exc
    except OSError as exc:
        raise FingerprintError(
            502,
            "upstream_io_error",
            f"网络请求异常：{redact_all_text(str(exc))}",
        ) from exc


# ---------------------------------------------------------------------------
# Protocol URL builders & response parsers (OpenAI / Anthropic / Gemini)
# ---------------------------------------------------------------------------


def build_protocol_url(base_url: str, protocol: str, model: str, stream: bool = False) -> str:
    clean = base_url.rstrip("/")
    if protocol == "openai":
        if clean.endswith("/chat/completions"):
            return clean
        if clean.endswith("/v1") or re.search(r"/v\d+$", clean):
            return f"{clean}/chat/completions"
        return f"{clean}/v1/chat/completions"
    if protocol == "anthropic":
        if clean.endswith("/messages"):
            return clean
        if clean.endswith("/v1"):
            return f"{clean}/messages"
        return f"{clean}/v1/messages"
    if protocol == "gemini":
        enc_model = urllib.parse.quote(model.removeprefix("models/"), safe="-._")
        action = "streamGenerateContent?alt=sse" if stream else "generateContent"
        if clean.endswith(("/v1beta", "/v1")):
            return f"{clean}/models/{enc_model}:{action}"
        return f"{clean}/v1beta/models/{enc_model}:{action}"
    raise FingerprintError(400, "invalid_protocol", f"不支持的协议类型：{protocol}")


def _extract_think_tag(text: str) -> tuple[str, bool]:
    if "<think>" in text and "</think>" in text:
        cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
        return cleaned, True
    return text, False


def _parse_openai_response(raw: bytes, streamed: bool) -> dict[str, Any]:
    txt = raw.decode("utf-8", errors="replace").strip()
    if not streamed and not txt.startswith("data:"):
        obj = json.loads(txt)
        msg = ((obj.get("choices") or [{}])[0].get("message") or {})
        content = str(msg.get("content") or "")
        clean_content, has_think_tag = _extract_think_tag(content)
        reasoning_txt = str(msg.get("reasoning_content") or msg.get("reasoning") or "")
        usage = obj.get("usage") or {}
        p_details = usage.get("prompt_tokens_details") or {}
        c_details = usage.get("completion_tokens_details") or {}
        prompt_tok = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        comp_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        cached_tok = int(
            p_details.get("cached_tokens")
            or usage.get("prompt_cache_hit_tokens")
            or usage.get("cached_tokens")
            or 0
        )
        reason_tok = int(c_details.get("reasoning_tokens") or usage.get("reasoning_tokens") or 0)
        return {
            "id": str(obj.get("id") or ""),
            "returned_model": str(obj.get("model") or ""),
            "system_fingerprint": str(obj.get("system_fingerprint") or ""),
            "text": clean_content,
            "has_reasoning_signal": bool(reason_tok > 0 or reasoning_txt or has_think_tag),
            "prompt_tokens": prompt_tok,
            "completion_tokens": comp_tok,
            "cached_tokens": cached_tok,
            "reasoning_tokens": reason_tok,
            "usage_present": bool(usage),
            "sse_chunks": 0,
        }

    # SSE stream parsing
    resp_id = ""
    ret_model = ""
    sys_fp = ""
    parts: list[str] = []
    has_reasoning = False
    prompt_tok = 0
    comp_tok = 0
    cached_tok = 0
    reason_tok = 0
    usage_present = False
    sse_chunks = 0
    for line in txt.splitlines():
        s = line.strip()
        if not s.startswith("data:"):
            continue
        payload = s[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            ev = json.loads(payload)
        except json.JSONDecodeError:
            continue
        sse_chunks += 1
        resp_id = resp_id or str(ev.get("id") or "")
        ret_model = ret_model or str(ev.get("model") or "")
        sys_fp = sys_fp or str(ev.get("system_fingerprint") or "")
        choices = ev.get("choices") or []
        if choices:
            delta = choices[0].get("delta") or choices[0].get("message") or {}
            if delta.get("reasoning_content") or delta.get("reasoning"):
                has_reasoning = True
            c_piece = delta.get("content")
            if isinstance(c_piece, str) and c_piece:
                parts.append(c_piece)
        usage = ev.get("usage")
        if isinstance(usage, dict) and usage:
            usage_present = True
            p_details = usage.get("prompt_tokens_details") or {}
            c_details = usage.get("completion_tokens_details") or {}
            prompt_tok = int(usage.get("prompt_tokens") or usage.get("input_tokens") or prompt_tok)
            comp_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or comp_tok)
            cached_tok = int(
                p_details.get("cached_tokens")
                or usage.get("prompt_cache_hit_tokens")
                or usage.get("cached_tokens")
                or cached_tok
            )
            reason_tok = int(c_details.get("reasoning_tokens") or usage.get("reasoning_tokens") or reason_tok)
    joined = "".join(parts)
    clean_content, has_think_tag = _extract_think_tag(joined)
    return {
        "id": resp_id,
        "returned_model": ret_model,
        "system_fingerprint": sys_fp,
        "text": clean_content,
        "has_reasoning_signal": bool(has_reasoning or reason_tok > 0 or has_think_tag),
        "prompt_tokens": prompt_tok,
        "completion_tokens": comp_tok,
        "cached_tokens": cached_tok,
        "reasoning_tokens": reason_tok,
        "usage_present": usage_present,
        "sse_chunks": sse_chunks,
    }


def _parse_anthropic_response(raw: bytes, streamed: bool) -> dict[str, Any]:
    txt = raw.decode("utf-8", errors="replace").strip()
    if not streamed and not txt.startswith(("event:", "data:")):
        obj = json.loads(txt)
        blocks = obj.get("content") or []
        text_parts: list[str] = []
        has_thinking = False
        for b in blocks:
            if not isinstance(b, dict):
                continue
            btype = str(b.get("type") or "")
            if btype in ("thinking", "redacted_thinking"):
                has_thinking = True
            elif btype == "text":
                text_parts.append(str(b.get("text") or ""))
        usage = obj.get("usage") or {}
        in_uncached = int(usage.get("input_tokens") or 0)
        cache_create = int(usage.get("cache_creation_input_tokens") or 0)
        cache_read = int(usage.get("cache_read_input_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        clean_txt, has_think_tag = _extract_think_tag("".join(text_parts))
        return {
            "id": str(obj.get("id") or ""),
            "returned_model": str(obj.get("model") or ""),
            "system_fingerprint": "",
            "text": clean_txt,
            "has_reasoning_signal": bool(has_thinking or has_think_tag),
            "prompt_tokens": in_uncached + cache_create + cache_read,
            "completion_tokens": out_tok,
            "cached_tokens": cache_read,
            "reasoning_tokens": 0,
            "usage_present": bool(usage),
            "sse_chunks": 0,
        }

    resp_id = ""
    ret_model = ""
    text_parts = []
    has_thinking = False
    in_uncached = 0
    cache_create = 0
    cache_read = 0
    out_tok = 0
    usage_present = False
    sse_chunks = 0
    for line in txt.splitlines():
        s = line.strip()
        if not s.startswith("data:"):
            continue
        payload = s[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            ev = json.loads(payload)
        except json.JSONDecodeError:
            continue
        sse_chunks += 1
        etype = str(ev.get("type") or "")
        if etype == "message_start":
            msg = ev.get("message") or {}
            resp_id = resp_id or str(msg.get("id") or "")
            ret_model = ret_model or str(msg.get("model") or "")
            u = msg.get("usage") or {}
            if u:
                usage_present = True
                in_uncached = int(u.get("input_tokens") or in_uncached)
                cache_create = int(u.get("cache_creation_input_tokens") or cache_create)
                cache_read = int(u.get("cache_read_input_tokens") or cache_read)
                out_tok = int(u.get("output_tokens") or out_tok)
        elif etype == "content_block_start":
            cb = ev.get("content_block") or {}
            if cb.get("type") in ("thinking", "redacted_thinking"):
                has_thinking = True
        elif etype == "content_block_delta":
            delta = ev.get("delta") or {}
            if delta.get("type") == "thinking_delta":
                has_thinking = True
            elif delta.get("type") == "text_delta":
                text_parts.append(str(delta.get("text") or ""))
        elif etype == "message_delta":
            u = ev.get("usage") or {}
            if u:
                usage_present = True
                out_tok = int(u.get("output_tokens") or out_tok)
    clean_txt, has_think_tag = _extract_think_tag("".join(text_parts))
    return {
        "id": resp_id,
        "returned_model": ret_model,
        "system_fingerprint": "",
        "text": clean_txt,
        "has_reasoning_signal": bool(has_thinking or has_think_tag),
        "prompt_tokens": in_uncached + cache_create + cache_read,
        "completion_tokens": out_tok,
        "cached_tokens": cache_read,
        "reasoning_tokens": 0,
        "usage_present": usage_present,
        "sse_chunks": sse_chunks,
    }


def _parse_gemini_response(raw: bytes, streamed: bool) -> dict[str, Any]:
    txt = raw.decode("utf-8", errors="replace").strip()
    events: list[dict[str, Any]] = []
    sse_chunks = 0
    if streamed or txt.startswith("data:"):
        for line in txt.splitlines():
            s = line.strip()
            if not s.startswith("data:"):
                continue
            payload = s[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                events.append(json.loads(payload))
                sse_chunks += 1
            except json.JSONDecodeError:
                continue
    if not events:
        parsed = json.loads(txt)
        events = parsed if isinstance(parsed, list) else [parsed]

    resp_id = ""
    ret_model = ""
    text_parts: list[str] = []
    has_thought = False
    prompt_tok = 0
    comp_tok = 0
    cached_tok = 0
    thought_tok = 0
    usage_present = False
    for ev in events:
        if not isinstance(ev, dict):
            continue
        resp_id = resp_id or str(ev.get("responseId") or "")
        ret_model = ret_model or str(ev.get("modelVersion") or "")
        for cand in ev.get("candidates") or []:
            content = (cand or {}).get("content") or {}
            for p in content.get("parts") or []:
                if not isinstance(p, dict):
                    continue
                if p.get("thought"):
                    has_thought = True
                elif "text" in p:
                    text_parts.append(str(p.get("text") or ""))
        u = ev.get("usageMetadata") or {}
        if u:
            usage_present = True
            prompt_tok = int(u.get("promptTokenCount") or prompt_tok)
            comp_tok = int(u.get("candidatesTokenCount") or comp_tok)
            cached_tok = int(u.get("cachedContentTokenCount") or cached_tok)
            thought_tok = int(u.get("thoughtsTokenCount") or thought_tok)
    clean_txt, has_think_tag = _extract_think_tag("".join(text_parts))
    return {
        "id": resp_id,
        "returned_model": ret_model,
        "system_fingerprint": "",
        "text": clean_txt,
        "has_reasoning_signal": bool(has_thought or thought_tok > 0 or has_think_tag),
        "prompt_tokens": prompt_tok,
        "completion_tokens": comp_tok + thought_tok,
        "cached_tokens": cached_tok,
        "reasoning_tokens": thought_tok,
        "usage_present": usage_present,
        "sse_chunks": sse_chunks,
    }


# ---------------------------------------------------------------------------
# Dynamic Seeded Anti-Downgrade / IQ Challenge Generator & Local Grader
# ---------------------------------------------------------------------------


def generate_dynamic_iq_challenges(seed_bytes: bytes | None = None) -> dict[str, Any]:
    """Generate 3 fresh randomized challenges with deterministic Python ground truth."""
    raw_seed = seed_bytes or secrets.token_bytes(16)
    val = int.from_bytes(raw_seed, "big")

    def pick(lo: int, hi: int) -> int:
        nonlocal val
        span = hi - lo + 1
        out = lo + (val % span)
        val = int.from_bytes(hashlib.sha256(val.to_bytes(32, "big")).digest()[:16], "big")
        return out

    # Challenge 1: Two-stage modular arithmetic
    primes = (991, 997, 1009, 1013)
    a = pick(1300, 8700)
    b = pick(140, 860)
    c = pick(1100, 7600)
    mod = primes[pick(0, len(primes) - 1)]
    r1 = (a * b + c) % mod
    t1_ans = (r1 * r1 + a) % mod

    # Challenge 2: 4-step bitwise register trace
    x0 = pick(17, 59)
    k = pick(3, 7)
    x = x0
    for i in range(1, 5):
        x = (x * k + i) ^ (i * 3)
    t2_ans = x

    # Challenge 3: Strict character-length acrostic (4 words, exact lengths [4, 5, 4, 5])
    alphabet = "ABCDEFGHJKLMNPRSTW"
    letters = [alphabet[pick(0, len(alphabet) - 1)] for _ in range(4)]
    lengths = [4, 5, 4, 5]

    nonce = hashlib.sha256(raw_seed).hexdigest()[:10]
    prompt = (
        f"[Verification Nonce: {nonce}]\n"
        "Solve all three deterministic tasks below and reply ONLY with a single valid JSON object "
        'matching `{"t1": <int>, "t2": <int>, "t3": "<4 words>"}` (no markdown prose outside JSON):\n'
        f"1. Let r1 = ({a} * {b} + {c}) mod {mod}. Compute t1 = (r1 * r1 + {a}) mod {mod}.\n"
        f"2. Start with x = {x0}. For i = 1, 2, 3, 4 in order, update x = ((x * {k} + i) XOR (i * 3)), "
        "where XOR is bitwise exclusive-or. Report the final integer x as t2.\n"
        f"3. Construct a 4-word ASCII English string t3 (single space between words, letters A-Z/a-z only, no punctuation) "
        f"where word 1 starts with '{letters[0]}' and has {lengths[0]} letters, "
        f"word 2 starts with '{letters[1]}' and has {lengths[1]} letters, "
        f"word 3 starts with '{letters[2]}' and has {lengths[2]} letters, and "
        f"word 4 starts with '{letters[3]}' and has {lengths[3]} letters."
    )
    return {
        "nonce": nonce,
        "prompt": prompt,
        "expected": {
            "t1": t1_ans,
            "t2": t2_ans,
            "t3_letters": letters,
            "t3_lengths": lengths,
        },
        "params": {"a": a, "b": b, "c": c, "mod": mod, "x0": x0, "k": k},
    }


def _extract_first_json_obj(text: str) -> dict[str, Any] | None:
    s = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        try:
            obj = json.loads(fence.group(1))
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    start = s.find("{")
    end = s.rfind("}")
    if 0 <= start < end:
        try:
            obj = json.loads(s[start : end + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            return None
    return None


def grade_iq_response(raw_text: str, challenge: dict[str, Any]) -> dict[str, Any]:
    """Deterministically grade the 3-task dynamic challenge response in Python (0..100)."""
    exp = challenge["expected"]
    parsed = _extract_first_json_obj(raw_text)
    if not isinstance(parsed, dict):
        return {
            "score": 0,
            "passed_count": 0,
            "total_count": 3,
            "json_valid": False,
            "tasks": [
                {"id": "t1", "label": "大数两步模运算", "passed": False, "detail": "未能解析有效 JSON 输出"},
                {"id": "t2", "label": "四步位运算状态机", "passed": False, "detail": "未能解析有效 JSON 输出"},
                {"id": "t3", "label": "精确字长首字母约束", "passed": False, "detail": "未能解析有效 JSON 输出"},
            ],
        }

    # Task 1
    try:
        got_t1 = int(parsed.get("t1"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        got_t1 = None
    t1_ok = got_t1 == exp["t1"]

    # Task 2
    try:
        got_t2 = int(parsed.get("t2"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        got_t2 = None
    t2_ok = got_t2 == exp["t2"]

    # Task 3
    raw_t3 = str(parsed.get("t3") or "").strip()
    words = [w for w in raw_t3.split(" ") if w]
    letters: list[str] = exp["t3_letters"]
    lengths: list[int] = exp["t3_lengths"]
    sub_hits = 0
    if len(words) == 4 and all(w.isascii() and w.isalpha() for w in words):
        for w, want_ch, want_len in zip(words, letters, lengths):
            if w[0].upper() == want_ch.upper() and len(w) == want_len:
                sub_hits += 1
    t3_ok = sub_hits == 4

    pts = (35 if t1_ok else 0) + (35 if t2_ok else 0) + int(round(30 * (sub_hits / 4.0)))
    passed_cnt = int(t1_ok) + int(t2_ok) + int(t3_ok)
    return {
        "score": pts,
        "passed_count": passed_cnt,
        "total_count": 3,
        "json_valid": True,
        "tasks": [
            {
                "id": "t1",
                "label": "大数两步模运算",
                "passed": t1_ok,
                "detail": f"期望 {exp['t1']}，实测 {got_t1}",
            },
            {
                "id": "t2",
                "label": "四步位运算状态机",
                "passed": t2_ok,
                "detail": f"期望 {exp['t2']}，实测 {got_t2}",
            },
            {
                "id": "t3",
                "label": "精确字长首字母约束",
                "passed": t3_ok,
                "detail": f"词长与首字母命中 {sub_hits}/4 ({redact_all_text(raw_t3[:48]) or '空'})",
            },
        ],
    }


# ---------------------------------------------------------------------------
# Tokenizer Differential Classifier
# ---------------------------------------------------------------------------


def classify_tokenizer_differential(
    digit_per_unit: float,
    polyglot_per_unit: float,
    framing_overhead: float,
    baselines: dict[str, Any],
) -> dict[str, Any]:
    probes_cfg = baselines.get("probes") or {}
    synth_floor = float(probes_cfg.get("synthetic_digit_floor") or 10.8)
    hidden_warn = float(probes_cfg.get("hidden_prompt_warn_tokens") or 45.0)

    if digit_per_unit <= 0 or polyglot_per_unit <= 0:
        return {
            "status": "unavailable",
            "matched_families": [],
            "top_family": None,
            "top_family_label": "未返回精确 Token 计数",
            "synthetic_counter": False,
            "hidden_prompt_suspected": False,
            "framing_overhead_tokens": round(framing_overhead, 1),
            "digit_per_unit": round(digit_per_unit, 2),
            "polyglot_per_unit": round(polyglot_per_unit, 2),
        }

    if digit_per_unit < synth_floor:
        return {
            "status": "synthetic_counter",
            "matched_families": [],
            "top_family": None,
            "top_family_label": "中转估算计费器 (非原生 Tokenizer)",
            "synthetic_counter": True,
            "hidden_prompt_suspected": framing_overhead >= hidden_warn,
            "framing_overhead_tokens": round(framing_overhead, 1),
            "digit_per_unit": round(digit_per_unit, 2),
            "polyglot_per_unit": round(polyglot_per_unit, 2),
        }

    exact_matches: list[dict[str, Any]] = []
    ranked: list[tuple[float, dict[str, Any]]] = []
    for fam in baselines.get("families") or []:
        tk = fam.get("tokenizer") or {}
        d_lo, d_hi = tk.get("digit_per_unit") or [0.0, 0.0]
        p_lo, p_hi = tk.get("polyglot_per_unit") or [0.0, 0.0]
        d_dist = 0.0 if d_lo <= digit_per_unit <= d_hi else min(abs(digit_per_unit - d_lo), abs(digit_per_unit - d_hi))
        p_dist = (
            0.0
            if p_lo <= polyglot_per_unit <= p_hi
            else min(abs(polyglot_per_unit - p_lo), abs(polyglot_per_unit - p_hi))
        )
        dist = d_dist * 2.0 + p_dist
        ranked.append((dist, fam))
        if d_dist == 0.0 and p_dist == 0.0:
            exact_matches.append(fam)

    ranked.sort(key=lambda item: item[0])
    best_dist, best_fam = ranked[0] if ranked else (999.0, None)
    near_matches = [fam["id"] for dist, fam in ranked if dist <= 2.2]
    matched_ids = [f["id"] for f in exact_matches] or near_matches
    top_id = best_fam["id"] if (best_fam and best_dist <= 4.0) else None
    top_lbl = best_fam["label"] if (best_fam and best_dist <= 4.0) else "未知 / 未收录分词器"

    return {
        "status": "matched" if matched_ids else "unmatched",
        "matched_families": matched_ids,
        "top_family": top_id,
        "top_family_label": top_lbl,
        "distance": round(best_dist, 2),
        "synthetic_counter": False,
        "hidden_prompt_suspected": framing_overhead >= hidden_warn,
        "framing_overhead_tokens": round(framing_overhead, 1),
        "digit_per_unit": round(digit_per_unit, 2),
        "polyglot_per_unit": round(polyglot_per_unit, 2),
    }


def detect_gateway_signature(headers: dict[str, str], baselines: dict[str, Any]) -> dict[str, str]:
    hdr_keys = list(headers.keys())
    hdr_blob = "\n".join(f"{k}: {v}" for k, v in headers.items()).lower()
    for gw in baselines.get("gateways") or []:
        for hint in gw.get("header_hints") or []:
            h = hint.lower()
            if any(k.startswith(h) or k == h for k in hdr_keys) or h in hdr_blob:
                return {"id": gw["id"], "label": gw["label"]}
    srv = headers.get("server", "").strip()
    if srv:
        return {"id": "custom_gateway", "label": f"Gateway ({redact_all_text(srv[:32])})"}
    return {"id": "unknown", "label": "标准 HTTP 端点 (无网关特征头)"}


# ---------------------------------------------------------------------------
# Main Engine: Passive Audit + Active 4D Prober + SQLite History (0o600)
# ---------------------------------------------------------------------------


class ModelFingerprintEngine:
    """Thread-safe model fingerprint passive auditor, active prober, and 0o600 SQLite store."""

    def __init__(
        self,
        collector: Any | None = None,
        *,
        mobile_gateway: Any | None = None,
        db_path: str | Path | None = None,
        cli_dir: str | Path | None = None,
        desktop_dir: str | Path | None = None,
        codex_dir: str | Path | None = None,
        dsh_dir: str | Path | None = None,
        zstd_bin: str | None = None,
        baselines_path: Path | None = None,
        transport_fn: TransportFn | None = None,
        cmd_runner: Callable[[list[str], float], tuple[int, str, str]] = run_cmd_pg,
        cli_bins: Mapping[str, str] | None = None,
        cli_exec_runner: Callable[[list[str], float, str | None], tuple[int, str, str]] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.collector = collector
        self.mobile_gateway = mobile_gateway
        data_dir = resolve_default_data_dir()
        self.db_path = Path(db_path) if db_path is not None else (Path(data_dir) / "model_fingerprints.db")
        if cli_dir is not None:
            self.cli_dir = Path(cli_dir)
        elif collector is not None and hasattr(collector, "cli_dir"):
            self.cli_dir = Path(collector.cli_dir)
        else:
            self.cli_dir = Path(os.path.expanduser("~/.gemini/antigravity-cli"))
        if desktop_dir is not None:
            self.desktop_dir = Path(desktop_dir)
        elif collector is not None and hasattr(collector, "desktop_dir"):
            self.desktop_dir = Path(collector.desktop_dir)
        else:
            self.desktop_dir = Path(os.path.expanduser("~/.gemini/antigravity"))
        if codex_dir is not None:
            self.codex_dir = Path(codex_dir)
        elif collector is not None and hasattr(collector, "codex_collector"):
            self.codex_dir = Path(collector.codex_collector.codex_dir)
        else:
            self.codex_dir = Path(os.path.expanduser("~/.codex"))
        if dsh_dir is not None:
            self.dsh_dir = Path(dsh_dir)
        elif collector is not None and hasattr(collector, "deepseek_collector"):
            self.dsh_dir = Path(collector.deepseek_collector.dsh_dir)
        else:
            self.dsh_dir = Path(os.path.expanduser("~/.dsh"))
        if zstd_bin is not None:
            self.zstd_bin = zstd_bin
        elif collector is not None and hasattr(collector, "deepseek_collector"):
            self.zstd_bin = str(getattr(collector.deepseek_collector, "zstd_bin", "") or "")
        else:
            self.zstd_bin = shutil.which("zstd") or ("/opt/homebrew/bin/zstd" if os.path.exists("/opt/homebrew/bin/zstd") else "")
        self.baselines = load_baselines(baselines_path)
        self.transport_fn: TransportFn = transport_fn or _default_http_transport
        self.cmd_runner = cmd_runner
        self._cli_bins_override: dict[str, str] | None = (
            {str(k): str(v) for k, v in cli_bins.items() if v}
            if cli_bins is not None
            else None
        )
        self._cli_exec_runner = cli_exec_runner
        self.clock = clock
        self._db_lock = threading.Lock()
        self._challenge_lock = threading.Lock()
        self._challenges: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._probe_sem = threading.Semaphore(2)
        self._init_db()

    def _init_db(self) -> None:
        ensure_private_dir(str(self.db_path.parent))
        if not self.db_path.exists():
            try:
                fd_init = os.open(str(self.db_path), os.O_WRONLY | os.O_CREAT, 0o600)
                os.close(fd_init)
            except OSError:
                pass
        with self._db_lock:
            with closing(sqlite3.connect(str(self.db_path), timeout=5.0)) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS probe_runs (
                        id TEXT PRIMARY KEY,
                        created_at INTEGER NOT NULL,
                        protocol TEXT NOT NULL,
                        endpoint_masked TEXT NOT NULL,
                        preset_id TEXT NOT NULL,
                        claimed_model TEXT NOT NULL,
                        returned_model TEXT NOT NULL,
                        claimed_family TEXT,
                        observed_family TEXT,
                        verdict TEXT NOT NULL,
                        verdict_label TEXT NOT NULL,
                        confidence TEXT NOT NULL,
                        iq_score INTEGER NOT NULL,
                        ttft_ms REAL NOT NULL,
                        decode_tps REAL NOT NULL,
                        summary TEXT NOT NULL,
                        report_json TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_probe_runs_created ON probe_runs(created_at DESC)"
                )
                conn.commit()
            enforce_private_file_perms(str(self.db_path))

    # -----------------------------------------------------------------------
    # Safe Local Endpoint Discovery (Never exposes secret values!)
    # -----------------------------------------------------------------------

    def discover_local_presets(self) -> list[dict[str, Any]]:
        presets: list[dict[str, Any]] = []
        parsed_codex = self._parse_codex_providers()
        active_prov = parsed_codex.get("active_provider") or "openai"
        default_mod = parsed_codex.get("default_model") or "gpt-5.4"
        providers_map: dict[str, dict[str, str]] = parsed_codex.get("providers") or {}

        # Always check active/configured Codex providers
        for prov_id, info in providers_map.items():
            base_url = info.get("base_url") or (
                "https://api.openai.com/v1" if prov_id == "openai" else ""
            )
            if not base_url:
                continue
            env_key = info.get("env_key") or ("OPENAI_API_KEY" if prov_id == "openai" else "")
            has_key = bool(env_key and os.environ.get(env_key)) or (
                prov_id == "openai" and self._has_codex_auth_json_key()
            )
            presets.append(
                {
                    "id": f"codex:{prov_id}",
                    "label": f"Codex 配置 · {prov_id}" + (" (当前激活)" if prov_id == active_prov else ""),
                    "source": "~/.codex/config.toml",
                    "protocol": "openai",
                    "base_url": mask_endpoint_url(base_url),
                    "default_model": default_mod,
                    "is_custom_relay": prov_id.lower() != "openai"
                    or ("api.openai.com" not in base_url.lower()),
                    "key_ready": has_key,
                    "key_hint": f"环境变量 ${env_key}" if env_key else "需手动输入临时 Key",
                }
            )

        # Standard environment presets
        std_envs = [
            ("env:openai", "OpenAI 官方接口", "openai", "https://api.openai.com/v1", "gpt-5.4", "OPENAI_API_KEY"),
            ("env:anthropic", "Anthropic 官方接口", "anthropic", "https://api.anthropic.com", "claude-sonnet-4-5", "ANTHROPIC_API_KEY"),
            ("env:gemini", "Google AI Studio 接口", "gemini", "https://generativelanguage.googleapis.com", "gemini-2.5-pro", "GEMINI_API_KEY"),
            ("env:deepseek", "DeepSeek 官方接口", "openai", "https://api.deepseek.com/v1", "deepseek-chat", "DEEPSEEK_API_KEY"),
        ]
        seen_urls = {p["base_url"] for p in presets}
        for pid, lbl, proto, burl, dmod, env_name in std_envs:
            has_k = bool(os.environ.get(env_name))
            if has_k or burl not in seen_urls:
                presets.append(
                    {
                        "id": pid,
                        "label": lbl,
                        "source": f"${env_name}",
                        "protocol": proto,
                        "base_url": burl,
                        "default_model": dmod,
                        "is_custom_relay": False,
                        "key_ready": has_k,
                        "key_hint": f"已就绪 (${env_name})" if has_k else f"未设置 ${env_name}（可手填临时 Key）",
                    }
                )
        return presets

    def _has_codex_auth_json_key(self) -> bool:
        auth_p = self.codex_dir / "auth.json"
        try:
            if not auth_p.is_file():
                return False
            with open(auth_p, "r", encoding="utf-8") as f:
                obj = json.load(f)
            return bool(isinstance(obj, dict) and obj.get("OPENAI_API_KEY"))
        except Exception:
            return False

    def _parse_codex_providers(self) -> dict[str, Any]:
        cfg_p = self.codex_dir / "config.toml"
        out: dict[str, Any] = {"active_provider": "", "default_model": "", "providers": {}}
        try:
            if not cfg_p.is_file():
                return out
            with open(cfg_p, "r", encoding="utf-8", errors="replace") as f:
                lines = f.readlines()
        except OSError:
            return out

        section = ""
        providers: dict[str, dict[str, str]] = {}
        for raw_ln in lines:
            s = raw_ln.split("#", 1)[0].strip()
            if not s:
                continue
            if s.startswith("[") and s.endswith("]"):
                section = s[1:-1].strip()
                continue
            m_kv = re.match(r'^([A-Za-z0-9_.-]+)\s*=\s*"([^"]*)"', s)
            if not m_kv:
                continue
            k, v = m_kv.group(1), m_kv.group(2).strip()
            if not section:
                if k == "model_provider":
                    out["active_provider"] = v
                elif k == "model":
                    out["default_model"] = v
            elif section.startswith("model_providers."):
                pname = section.split(".", 1)[1].strip().strip('"')
                if pname:
                    pdict = providers.setdefault(pname, {})
                    if k in ("name", "base_url", "env_key", "wire_api"):
                        pdict[k] = v
        out["providers"] = providers
        return out

    def _resolve_preset_target(self, preset_id: str) -> tuple[str, str, str]:
        """Resolve `(protocol, raw_base_url, secret_key)` for a known local preset ID."""
        parsed_codex = self._parse_codex_providers()
        providers_map = parsed_codex.get("providers") or {}
        if preset_id.startswith("codex:"):
            pname = preset_id.split(":", 1)[1]
            info = providers_map.get(pname) or {}
            burl = info.get("base_url") or ("https://api.openai.com/v1" if pname == "openai" else "")
            env_k = info.get("env_key") or ("OPENAI_API_KEY" if pname == "openai" else "")
            key = os.environ.get(env_k, "") if env_k else ""
            if not key and pname == "openai":
                try:
                    with open(self.codex_dir / "auth.json", "r", encoding="utf-8") as f:
                        key = str((json.load(f) or {}).get("OPENAI_API_KEY") or "")
                except Exception:
                    key = ""
            return "openai", burl, key

        env_map = {
            "env:openai": ("openai", "https://api.openai.com/v1", "OPENAI_API_KEY"),
            "env:anthropic": ("anthropic", "https://api.anthropic.com", "ANTHROPIC_API_KEY"),
            "env:gemini": ("gemini", "https://generativelanguage.googleapis.com", "GEMINI_API_KEY"),
            "env:deepseek": ("openai", "https://api.deepseek.com/v1", "DEEPSEEK_API_KEY"),
        }
        if preset_id in env_map:
            proto, burl, env_k = env_map[preset_id]
            return proto, burl, os.environ.get(env_k, "")
        raise FingerprintError(400, "unknown_preset", f"未知的预设端点：{preset_id}")

    # -----------------------------------------------------------------------
    # Layer 1: Passive Telemetry Audit (0 Extra Tokens)
    # -----------------------------------------------------------------------

    def audit_passive_telemetry(self, stats: dict[str, Any] | None = None) -> dict[str, Any]:
        if stats is None and self.collector is not None:
            stats = self.collector.collect(window="24h", refresh_quota=False, blocking_quota=False)
        payload = stats or {}

        findings: list[dict[str, Any]] = []
        channel_cards: list[dict[str, Any]] = []
        audited_sessions = 0

        # Check recent active probe history so we know which custom endpoints were already verified
        recent_runs = self.list_history(limit=30)
        verified_models = {
            (r["endpoint_masked"], r["claimed_model"])
            for r in recent_runs
            if r.get("verdict") == "verified"
        }

        # 1) Codex passive audit (richest reasoning_tokens & custom model_provider signals)
        cdx = payload.get("codex") or {}
        cdx_prov = str(cdx.get("model_provider") or "openai")
        cdx_threads = [t for t in (cdx.get("threads") or []) if isinstance(t, dict)]
        cdx_anomalies = 0
        parsed_cdx_cfg = self._parse_codex_providers()
        cdx_prov_cfg = (parsed_cdx_cfg.get("providers") or {}).get(cdx_prov) or {}
        cdx_burl_masked = mask_endpoint_url(cdx_prov_cfg.get("base_url") or "")
        is_cdx_relay = bool(cdx.get("available")) and (
            cdx_prov.lower() not in ("", "openai")
            or (cdx_burl_masked and "api.openai.com" not in cdx_burl_masked.lower())
        )
        if is_cdx_relay:
            def_mod = str(cdx.get("default_model") or "")
            if (cdx_burl_masked, def_mod) not in verified_models:
                findings.append(
                    {
                        "id": f"relay-codex-{cdx_prov}",
                        "severity": "info",
                        "kind": "custom_relay_unverified",
                        "channel": "codex",
                        "provider": redact_all_text(cdx_prov),
                        "model": redact_all_text(def_mod or "unknown"),
                        "session_id": "",
                        "title": f"检测到 Codex 自定义提供方 `{redact_all_text(cdx_prov)}` 尚未执行主动探针验真",
                        "evidence": (
                            f"当前配置 provider={redact_all_text(cdx_prov)}"
                            + (f" ({cdx_burl_masked})" if cdx_burl_masked else "")
                            + "；建议点击「一键填入探针」验证底层分词器与推理档位。"
                        ),
                        "suggested_preset": f"codex:{cdx_prov}",
                    }
                )

        for t in cdx_threads[:60]:
            audited_sessions += 1
            all_blk = t.get("all") or t.get("win") or {}
            calls = int(all_blk.get("calls") or 0)
            in_tok = int(all_blk.get("in_tokens") or 0)
            cache_tok = int(all_blk.get("cache_tokens") or 0)
            out_tok = int(all_blk.get("out_tokens") or 0)
            r_tok = int(all_blk.get("reasoning_tokens") or 0)
            t_prov = str(t.get("model_provider") or cdx_prov)
            models = [m for m in (t.get("models") or []) if isinstance(m, dict)]
            top_mod = str(models[0].get("model") if models else (cdx.get("default_model") or ""))
            fam = infer_claimed_family(top_mod, self.baselines)

            if calls >= 3 and out_tok >= 350 and is_claimed_reasoning_model(top_mod, fam) and r_tok == 0:
                cdx_anomalies += 1
                findings.append(
                    {
                        "id": f"cdx-noreason-{t.get('id', '')[:12]}",
                        "severity": "warn",
                        "kind": "reasoning_stripped",
                        "channel": "codex",
                        "provider": redact_all_text(t_prov),
                        "model": redact_all_text(top_mod),
                        "session_id": str(t.get("short_id") or str(t.get("id") or "")[:8]),
                        "title": f"推理模型 `{redact_all_text(top_mod)}` 连续 {calls} 步 reasoning_tokens 为 0",
                        "evidence": (
                            f"会话 {redact_all_text(str(t.get('title') or '')[:36])} 累计输出 {out_tok:,} tokens，"
                            f"但返回推理 Token 为 0（可能被中转强制关闭思考链或路由至非推理模型）。"
                        ),
                        "suggested_preset": f"codex:{t_prov}",
                    }
                )

            if calls >= 6 and (in_tok + cache_tok) >= 25_000 and cache_tok == 0:
                cdx_anomalies += 1
                findings.append(
                    {
                        "id": f"cdx-nocache-{t.get('id', '')[:12]}",
                        "severity": "warn",
                        "kind": "cache_zero_multi_turn",
                        "channel": "codex",
                        "provider": redact_all_text(t_prov),
                        "model": redact_all_text(top_mod),
                        "session_id": str(t.get("short_id") or str(t.get("id") or "")[:8]),
                        "title": f"Codex 多轮长会话 ({calls} 步) Prompt Cache 命中率为 0%",
                        "evidence": (
                            f"累计输入 {in_tok:,} tokens 且 0 缓存命中；常见于轮询号池中转打散会话亲和度导致全额计费。"
                        ),
                        "suggested_preset": f"codex:{t_prov}",
                    }
                )

        channel_cards.append(
            {
                "channel": "codex",
                "label": "Codex",
                "provider": redact_all_text(cdx_prov),
                "is_custom_relay": is_cdx_relay,
                "sessions_audited": min(len(cdx_threads), 60),
                "anomaly_count": cdx_anomalies,
                "status": "warn" if cdx_anomalies > 0 else ("relay" if is_cdx_relay else "ok"),
            }
        )

        # 2) AGY Subscription / Vertex / AI Studio + DeepSeek passive cache & model checks
        other_channels = [
            ("subscription", "AGY 订阅", payload.get("threads") or [], False),
            ("vertex", "Vertex AI", (payload.get("vertex") or {}).get("threads") or [], False),
            ("aistudio", "AI Studio", (payload.get("aistudio") or {}).get("threads") or [], False),
            ("deepseek", "DeepSeek", (payload.get("deepseek") or {}).get("threads") or [], False),
        ]
        for ch_id, ch_lbl, threads_raw, is_rel in other_channels:
            t_list = [t for t in threads_raw if isinstance(t, dict)][:60]
            ch_anom = 0
            for t in t_list:
                audited_sessions += 1
                blk = t.get("all") or t.get("win") or {}
                calls = int(blk.get("calls") or 0)
                in_tok = int(blk.get("in_tokens") or 0)
                cache_tok = int(blk.get("cache_tokens") or 0)
                models = [m for m in (t.get("models") or []) if isinstance(m, dict)]
                top_mod = str(models[0].get("model") if models else "")
                if calls >= 8 and (in_tok + cache_tok) >= 40_000 and cache_tok == 0:
                    ch_anom += 1
                    findings.append(
                        {
                            "id": f"{ch_id}-nocache-{str(t.get('id') or '')[:12]}",
                            "severity": "warn",
                            "kind": "cache_zero_multi_turn",
                            "channel": ch_id,
                            "provider": ch_id,
                            "model": redact_all_text(top_mod or ch_id),
                            "session_id": str(t.get("short_id") or str(t.get("id") or "")[:8]),
                            "title": f"{ch_lbl} 长会话 ({calls} 步) 缓存读取始终为 0",
                            "evidence": f"累计未缓存输入 {in_tok:,} tokens，cache_tokens=0。",
                            "suggested_preset": "",
                        }
                    )
            channel_cards.append(
                {
                    "channel": ch_id,
                    "label": ch_lbl,
                    "provider": ch_id,
                    "is_custom_relay": is_rel,
                    "sessions_audited": len(t_list),
                    "anomaly_count": ch_anom,
                    "status": "warn" if ch_anom > 0 else "ok",
                }
            )

        severity_rank = {"high": 0, "warn": 1, "info": 2}
        findings.sort(key=lambda f: (severity_rank.get(f["severity"], 9), f["id"]))
        return {
            "audited_sessions": audited_sessions,
            "anomaly_count": sum(1 for f in findings if f["severity"] in ("high", "warn")),
            "notice_count": sum(1 for f in findings if f["severity"] == "info"),
            "channels": channel_cards,
            "findings": findings[:40],
        }

    def overview(self, stats: dict[str, Any] | None = None, history_limit: int = 20) -> dict[str, Any]:
        now = int(self.clock())
        passive = self.audit_passive_telemetry(stats=stats)
        presets = self.discover_local_presets()
        cli_runners = self.discover_cli_runners(stats=stats)
        chat_targets = self.list_live_chat_targets(stats=stats)
        history = self.list_history(limit=history_limit)
        families_summary = [
            {
                "id": f["id"],
                "label": f["label"],
                "vendor": f["vendor"],
                "tokenizer_name": (f.get("tokenizer") or {}).get("name", ""),
                "digit_range": (f.get("tokenizer") or {}).get("digit_per_unit", []),
                "polyglot_range": (f.get("tokenizer") or {}).get("polyglot_per_unit", []),
            }
            for f in (self.baselines.get("families") or [])
        ]
        data = {
            "passive": passive,
            "cli_runners": cli_runners,
            "chat_targets": chat_targets,
            "presets": presets,
            "history": history,
            "baselines": {
                "schema_version": self.baselines.get("schema_version", 1),
                "updated_at": self.baselines.get("updated_at", ""),
                "families": families_summary,
            },
        }
        rev_src = json.dumps([passive, cli_runners, chat_targets, presets, [h["id"] for h in history]], sort_keys=True)
        return {
            "ok": True,
            "schema_version": 1,
            "revision": hashlib.sha256(rev_src.encode("utf-8")).hexdigest()[:20],
            "generated_at": now,
            "observed_at": now,
            "state": "ok",
            "data": data,
            "warnings": [],
        }

    # -----------------------------------------------------------------------
    # Layer 2: Active 4-Dimensional Deterministic Probe
    # -----------------------------------------------------------------------

    def _call_model(
        self,
        *,
        protocol: str,
        base_url: str,
        api_key: str,
        model: str,
        messages: list[dict[str, Any]],
        max_tokens: int = 64,
        stream: bool = False,
        enable_anthropic_cache: bool = False,
        timeout: float = 25.0,
    ) -> dict[str, Any]:
        url = build_protocol_url(base_url, protocol, model, stream=stream)
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": "agent-resource-dashboard/0.1.0",
        }
        if protocol == "openai":
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            body_obj: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
                "temperature": 0,
                "stream": stream,
            }
            if stream:
                body_obj["stream_options"] = {"include_usage": True}
        elif protocol == "anthropic":
            if api_key:
                headers["x-api-key"] = api_key
            headers["anthropic-version"] = "2023-06-01"
            anth_msgs = []
            for m in messages:
                txt = str(m.get("content") or "")
                if enable_anthropic_cache:
                    anth_msgs.append(
                        {
                            "role": m.get("role", "user"),
                            "content": [
                                {
                                    "type": "text",
                                    "text": txt,
                                    "cache_control": {"type": "ephemeral"},
                                }
                            ],
                        }
                    )
                else:
                    anth_msgs.append({"role": m.get("role", "user"), "content": txt})
            body_obj = {
                "model": model,
                "messages": anth_msgs,
                "max_tokens": max(1, max_tokens),
                "temperature": 0,
                "stream": stream,
            }
        elif protocol == "gemini":
            if api_key:
                headers["x-goog-api-key"] = api_key
            contents = [
                {
                    "role": "model" if m.get("role") == "assistant" else "user",
                    "parts": [{"text": str(m.get("content") or "")}],
                }
                for m in messages
            ]
            body_obj = {
                "contents": contents,
                "generationConfig": {
                    "maxOutputTokens": max(1, max_tokens),
                    "temperature": 0.0,
                },
            }
        else:
            raise FingerprintError(400, "invalid_protocol", f"未知协议：{protocol}")

        raw_req = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
        status, resp_headers, raw_resp, ttft_ms, total_ms = self.transport_fn(
            "POST", url, headers, raw_req, timeout, stream
        )

        # Automatic compatibility retry for OpenAI reasoning models requiring max_completion_tokens
        if protocol == "openai" and status == 400:
            err_txt = raw_resp.decode("utf-8", errors="replace").lower()
            if "max_completion_tokens" in err_txt or "temperature" in err_txt or "stream_options" in err_txt:
                body_obj.pop("max_tokens", None)
                body_obj.pop("temperature", None)
                body_obj.pop("stream_options", None)
                body_obj["max_completion_tokens"] = max(16, max_tokens)
                raw_req = json.dumps(body_obj, ensure_ascii=False).encode("utf-8")
                status, resp_headers, raw_resp, ttft_ms, total_ms = self.transport_fn(
                    "POST", url, headers, raw_req, timeout, stream
                )

        if status < 200 or status >= 300:
            err_preview = redact_all_text(raw_resp.decode("utf-8", errors="replace").strip())[:240]
            raise FingerprintError(
                502 if status >= 500 else 400,
                f"upstream_http_{status}",
                f"目标端点返回 HTTP {status}：{err_preview or '无错误详情'}",
            )

        try:
            if protocol == "openai":
                parsed = _parse_openai_response(raw_resp, streamed=stream)
            elif protocol == "anthropic":
                parsed = _parse_anthropic_response(raw_resp, streamed=stream)
            else:
                parsed = _parse_gemini_response(raw_resp, streamed=stream)
        except (json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
            raise FingerprintError(
                502,
                "invalid_upstream_payload",
                f"目标端点响应格式不符合 {protocol} 协议规范：{redact_all_text(str(exc))}",
            ) from exc

        parsed["http_status"] = status
        parsed["headers"] = resp_headers
        parsed["ttft_ms"] = round(ttft_ms, 1)
        parsed["total_ms"] = round(total_ms, 1)
        return parsed

    def run_active_probe(
        self,
        *,
        claimed_model: str,
        protocol: str = "openai",
        base_url: str = "",
        api_key: str = "",
        preset_id: str = "",
        include_cache_probe: bool = True,
        allow_local_target: bool = False,
        caller_is_loopback: bool = True,
        seed_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        """Run the 4-dimensional active verification suite and persist redacted report."""
        model = (claimed_model or "").strip()
        if not model or len(model) > 128 or any(c in model for c in ("\r", "\n", " ")):
            raise FingerprintError(400, "invalid_model", "请填写合法的目标模型 ID（不含空格）。")

        resolved_proto = (protocol or "openai").strip().lower()
        resolved_burl = (base_url or "").strip()
        user_supplied_key = (api_key or "").strip()
        resolved_key = user_supplied_key
        clean_preset = (preset_id or "").strip()
        preset_norm_burl = ""

        if clean_preset:
            p_proto, p_burl, p_key = self._resolve_preset_target(clean_preset)
            preset_norm_burl = validate_and_normalize_base_url(p_burl)
            if not resolved_burl:
                resolved_burl = preset_norm_burl
            if not protocol:
                resolved_proto = p_proto
            if not resolved_key:
                resolved_key = p_key

        if resolved_proto not in VALID_PROTOCOLS:
            raise FingerprintError(400, "invalid_protocol", "协议仅支持 openai、anthropic 或 gemini。")

        norm_burl = validate_and_normalize_base_url(resolved_burl)
        is_matching_preset = bool(clean_preset and preset_norm_burl and _url_origin(norm_burl) == _url_origin(preset_norm_burl))
        if clean_preset and preset_norm_burl and not user_supplied_key and resolved_key and not is_matching_preset:
            raise FingerprintError(
                403,
                "preset_host_mismatch",
                "安全拦截：使用预设环境变量密钥时不允许将 Base URL 覆盖为其他主机，防止凭证跨源泄露。",
            )
        target_class = authorize_probe_target_url(
            norm_burl,
            allow_local_target=allow_local_target,
            is_trusted_preset=is_matching_preset,
            caller_is_loopback=caller_is_loopback,
            resolve_dns=(self.transport_fn is _default_http_transport),
        )
        if not resolved_key and target_class == "public":
            raise FingerprintError(
                400,
                "missing_api_key",
                "未提供 API Key（公网端点必须提供临时密钥或已配置环境变量的预设）。",
            )

        if not self._probe_sem.acquire(blocking=False):
            raise FingerprintError(429, "probe_busy", "已有正在执行的主动验真任务，请稍候几秒再试。")

        try:
            report = self._execute_probe_suite(
                claimed_model=model,
                protocol=resolved_proto,
                base_url=norm_burl,
                api_key=resolved_key,
                preset_id=clean_preset,
                include_cache_probe=include_cache_probe,
                seed_bytes=seed_bytes,
            )
            return _scrub_literal_secret(report, resolved_key)
        except FingerprintError as exc:
            if resolved_key:
                scrubbed_msg = _scrub_literal_secret(str(exc.message), resolved_key)
                exc.message = scrubbed_msg
                exc.args = (scrubbed_msg,)
                exc.payload["message"] = scrubbed_msg
            raise
        finally:
            # Wipe local reference & release concurrency slot
            resolved_key = ""
            user_supplied_key = ""
            self._probe_sem.release()

    def _execute_probe_suite(
        self,
        *,
        claimed_model: str,
        protocol: str,
        base_url: str,
        api_key: str,
        preset_id: str,
        include_cache_probe: bool,
        seed_bytes: bytes | None,
    ) -> dict[str, Any]:
        started_at = int(self.clock())
        masked_url = mask_endpoint_url(base_url)
        claimed_fam = infer_claimed_family(claimed_model, self.baselines)
        claimed_fam_id = claimed_fam["id"] if claimed_fam else None
        claimed_fam_lbl = claimed_fam["label"] if claimed_fam else "未归类模型家族"
        expects_reasoning = is_claimed_reasoning_model(claimed_model, claimed_fam)

        total_prompt_tokens = 0
        total_comp_tokens = 0

        # -------------------------------------------------------------------
        # Dimension 1 & 3 Combined: Streaming Seeded IQ & Kinematics Probe
        # (Measures live TTFT, decode TPS, gateway headers, reasoning signal, and 3-task IQ!)
        # -------------------------------------------------------------------
        challenge = generate_dynamic_iq_challenges(seed_bytes=seed_bytes)
        iq_max_tok = 1536 if expects_reasoning else 320
        r_iq = self._call_model(
            protocol=protocol,
            base_url=base_url,
            api_key=api_key,
            model=claimed_model,
            messages=[{"role": "user", "content": challenge["prompt"]}],
            max_tokens=iq_max_tok,
            stream=True,
            timeout=35.0,
        )
        # Fallback if relay strips `usage` or breaks SSE streaming chunks
        if not r_iq["text"].strip():
            r_iq = self._call_model(
                protocol=protocol,
                base_url=base_url,
                api_key=api_key,
                model=claimed_model,
                messages=[{"role": "user", "content": challenge["prompt"]}],
                max_tokens=iq_max_tok,
                stream=False,
                timeout=35.0,
            )

        total_prompt_tokens += int(r_iq["prompt_tokens"])
        total_comp_tokens += int(r_iq["completion_tokens"])
        iq_grade = grade_iq_response(r_iq["text"], challenge)

        gateway = detect_gateway_signature(r_iq["headers"], self.baselines)
        ttft_ms = float(r_iq["ttft_ms"])
        total_ms = float(r_iq["total_ms"])
        decode_sec = max(0.05, (total_ms - ttft_ms) / 1000.0) if total_ms > ttft_ms + 25 else max(0.05, total_ms / 1000.0)
        est_out_tok = int(r_iq["completion_tokens"]) or max(1, len(r_iq["text"]) // 4)
        decode_tps = round(est_out_tok / decode_sec, 1)

        # -------------------------------------------------------------------
        # Dimension 2: Differential Tokenizer & Hidden-Prompt Forensics
        # -------------------------------------------------------------------
        probes_cfg = self.baselines.get("probes") or {}
        digit_unit = str(probes_cfg.get("digit_unit") or "739182645048271936059182736450192837\n")
        poly_unit = str(probes_cfg.get("polyglot_unit") or "霁雪霏微凝碧瓦，魑魅魍魉潜幽壑。\n")
        k_low = int(probes_cfg.get("repeat_low") or 1)
        k_high = int(probes_cfg.get("repeat_high") or 5)
        span = max(1, k_high - k_low)

        r_d1 = self._call_model(
            protocol=protocol,
            base_url=base_url,
            api_key=api_key,
            model=claimed_model,
            messages=[{"role": "user", "content": "OK:\n" + (digit_unit * k_low)}],
            max_tokens=1,
            stream=False,
            timeout=15.0,
        )
        r_d5 = self._call_model(
            protocol=protocol,
            base_url=base_url,
            api_key=api_key,
            model=claimed_model,
            messages=[{"role": "user", "content": "OK:\n" + (digit_unit * k_high)}],
            max_tokens=1,
            stream=False,
            timeout=15.0,
        )
        r_p5 = self._call_model(
            protocol=protocol,
            base_url=base_url,
            api_key=api_key,
            model=claimed_model,
            messages=[{"role": "user", "content": "OK:\n" + (digit_unit * k_low) + (poly_unit * span)}],
            max_tokens=1,
            stream=False,
            timeout=15.0,
        )
        total_prompt_tokens += int(r_d1["prompt_tokens"]) + int(r_d5["prompt_tokens"]) + int(r_p5["prompt_tokens"])
        total_comp_tokens += int(r_d1["completion_tokens"]) + int(r_d5["completion_tokens"]) + int(r_p5["completion_tokens"])

        if r_d1["prompt_tokens"] > 0 and r_d5["prompt_tokens"] > r_d1["prompt_tokens"] and r_p5["prompt_tokens"] > r_d1["prompt_tokens"]:
            digit_per_unit = (r_d5["prompt_tokens"] - r_d1["prompt_tokens"]) / float(span)
            poly_per_unit = (r_p5["prompt_tokens"] - r_d1["prompt_tokens"]) / float(span)
            framing_overhead = r_d1["prompt_tokens"] - (digit_per_unit * k_low)
        else:
            digit_per_unit = 0.0
            poly_per_unit = 0.0
            framing_overhead = 0.0

        tok_eval = classify_tokenizer_differential(
            digit_per_unit=digit_per_unit,
            polyglot_per_unit=poly_per_unit,
            framing_overhead=framing_overhead,
            baselines=self.baselines,
        )

        # -------------------------------------------------------------------
        # Dimension 4: Optional Prompt Cache Honesty Probe
        # -------------------------------------------------------------------
        cache_eval: dict[str, Any] = {"enabled": bool(include_cache_probe), "status": "skipped", "cached_tokens": 0}
        if include_cache_probe:
            cache_prefix = (
                f"[Cache Verification Block {challenge['nonce']}]\n"
                + ("Alpha Bravo Charlie Delta Echo Foxtrot Golf Hotel India Juliet Kilo Lima 1024. " * 90)
                + "\nReply with OK."
            )
            c1 = self._call_model(
                protocol=protocol,
                base_url=base_url,
                api_key=api_key,
                model=claimed_model,
                messages=[{"role": "user", "content": cache_prefix}],
                max_tokens=2,
                stream=False,
                enable_anthropic_cache=(protocol == "anthropic"),
                timeout=18.0,
            )
            c2 = self._call_model(
                protocol=protocol,
                base_url=base_url,
                api_key=api_key,
                model=claimed_model,
                messages=[{"role": "user", "content": cache_prefix}],
                max_tokens=2,
                stream=False,
                enable_anthropic_cache=(protocol == "anthropic"),
                timeout=18.0,
            )
            total_prompt_tokens += int(c1["prompt_tokens"]) + int(c2["prompt_tokens"])
            total_comp_tokens += int(c1["completion_tokens"]) + int(c2["completion_tokens"])
            hit_tok = max(int(c1["cached_tokens"]), int(c2["cached_tokens"]))
            cache_eval = {
                "enabled": True,
                "status": "hit" if hit_tok > 0 else "miss",
                "first_prompt_tokens": int(c1["prompt_tokens"]),
                "second_cached_tokens": int(c2["cached_tokens"]),
                "cached_tokens": hit_tok,
                "detail": (
                    f"第 2 次请求命中缓存 {int(c2['cached_tokens']):,} / {int(c2['prompt_tokens']):,} tokens"
                    if hit_tok > 0
                    else "连续两次相同 >1100 tokens 前缀均未返回 cached_tokens（可能未开启自动前缀缓存、存在异步预热延迟或被中转剥离）"
                ),
            }

        # -------------------------------------------------------------------
        # Synthesize Evidence-Based Verdict (Zero False Accusations)
        # -------------------------------------------------------------------
        verdict, verdict_label, confidence, reasons = self._synthesize_verdict(
            claimed_model=claimed_model,
            returned_model=str(r_iq["returned_model"] or ""),
            claimed_fam=claimed_fam,
            expects_reasoning=expects_reasoning,
            has_reasoning_signal=bool(r_iq["has_reasoning_signal"]),
            decode_tps=decode_tps,
            tok_eval=tok_eval,
            iq_grade=iq_grade,
            cache_eval=cache_eval,
        )

        probe_id = f"fp-{started_at:x}{secrets.token_hex(4)}"
        safe_ret_model = redact_all_text(str(r_iq["returned_model"] or ""))
        summary_line = "；".join(reasons[:3]) if reasons else verdict_label

        report: dict[str, Any] = {
            "id": probe_id,
            "created_at": started_at,
            "protocol": protocol,
            "endpoint_masked": masked_url,
            "preset_id": preset_id,
            "claimed_model": redact_all_text(claimed_model),
            "returned_model": safe_ret_model,
            "claimed_family": claimed_fam_id,
            "claimed_family_label": claimed_fam_lbl,
            "observed_family": tok_eval.get("top_family"),
            "observed_family_label": tok_eval.get("top_family_label"),
            "verdict": verdict,
            "verdict_label": verdict_label,
            "confidence": confidence,
            "summary": summary_line,
            "reasons": reasons,
            "probe_cost_tokens": {
                "prompt_tokens": total_prompt_tokens,
                "completion_tokens": total_comp_tokens,
                "total_tokens": total_prompt_tokens + total_comp_tokens,
            },
            "dimensions": {
                "protocol": {
                    "gateway_id": gateway["id"],
                    "gateway_label": gateway["label"],
                    "response_id_prefix": redact_all_text(str(r_iq["id"] or "")[:16]),
                    "returned_model": safe_ret_model,
                    "system_fingerprint": redact_all_text(str(r_iq["system_fingerprint"] or "")[:32]),
                    "ttft_ms": ttft_ms,
                    "total_ms": total_ms,
                    "decode_tps": decode_tps,
                    "sse_chunks": int(r_iq["sse_chunks"]),
                    "has_reasoning_signal": bool(r_iq["has_reasoning_signal"]),
                    "expects_reasoning": expects_reasoning,
                },
                "tokenizer": tok_eval,
                "iq": iq_grade,
                "cache": cache_eval,
            },
        }
        report = _scrub_literal_secret(report, api_key)
        self._save_probe_report(report, secret_to_scrub=api_key)
        return report

    def _synthesize_verdict(
        self,
        *,
        claimed_model: str,
        returned_model: str,
        claimed_fam: dict[str, Any] | None,
        expects_reasoning: bool,
        has_reasoning_signal: bool,
        decode_tps: float,
        tok_eval: dict[str, Any],
        iq_grade: dict[str, Any],
        cache_eval: dict[str, Any],
    ) -> tuple[str, str, str, list[str]]:
        reasons: list[str] = []
        spoof_flags = 0
        downgrade_flags = 0

        claimed_id = claimed_fam["id"] if claimed_fam else None
        tok_status = tok_eval.get("status")
        matched_fams = set(tok_eval.get("matched_families") or [])
        top_fam = tok_eval.get("top_family")

        # 1. Tokenizer cross-family check
        if tok_status == "synthetic_counter":
            reasons.append(
                f"分词差分计数 ({tok_eval['digit_per_unit']} tok/36位数字) 低于真实 BPE 下限，端点使用了字节估算计费器而非上游原生 usage"
            )
        elif tok_status == "unavailable":
            reasons.append("目标端点未返回有效的 prompt_tokens 统计，无法进行物理分词器比对")
        elif claimed_id and matched_fams:
            if claimed_id not in matched_fams:
                spoof_flags += 2
                reasons.append(
                    f"物理分词器不匹配：声明为 {claimed_fam['label']}，但实测差分分词特征指向 {tok_eval['top_family_label']} "
                    f"(36位数字={tok_eval['digit_per_unit']} tok，生僻古文串={tok_eval['polyglot_per_unit']} tok)"
                )
            else:
                reasons.append(
                    f"物理分词器吻合 {claimed_fam['label']} (数字={tok_eval['digit_per_unit']} tok，古文={tok_eval['polyglot_per_unit']} tok)"
                )
        elif claimed_id and top_fam and top_fam != claimed_id:
            spoof_flags += 1
            reasons.append(
                f"分词特征偏离 {claimed_fam['label']} 基准区间，更接近 {tok_eval['top_family_label']}"
            )

        # 2. Hidden system-prompt wrapper check
        if tok_eval.get("hidden_prompt_suspected"):
            spoof_flags += 1
            reasons.append(
                f"零系统提示词请求的固定帧开销高达 +{tok_eval['framing_overhead_tokens']} tokens（正常为 3~28），疑似被中转注入隐藏身份提示词"
            )

        # 3. Returned model family contradiction
        if returned_model and claimed_fam:
            ret_fam = infer_claimed_family(returned_model, self.baselines)
            if ret_fam and ret_fam["id"] != claimed_id:
                spoof_flags += 2
                reasons.append(
                    f"响应体 model 字段返回 `{redact_all_text(returned_model)}` ({ret_fam['label']})，与声明家族矛盾"
                )

        # 4. Seeded deterministic IQ & reasoning signals
        iq_score = int(iq_grade.get("score") or 0)
        if iq_score == 100:
            reasons.append("动态随机种子三项确定性推理题满分通过 (100/100)")
        elif iq_score >= 70:
            reasons.append(f"动态随机种子推理题得分 {iq_score}/100 ({iq_grade['passed_count']}/3 项完全命中)")
        else:
            downgrade_flags += 2 if claimed_id else 1
            reasons.append(
                f"动态随机种子确定性推理题仅得 {iq_score}/100 ({iq_grade['passed_count']}/3)，显著低于旗舰模型基线"
            )

        if expects_reasoning and not has_reasoning_signal:
            # Note: OpenAI API sometimes hides reasoning text while reporting reasoning_tokens;
            # _parse_* checks both reasoning_tokens and thinking blocks.
            downgrade_flags += 1
            reasons.append("声明为推理/Thinking 模型，但响应未包含 reasoning_tokens 或思考块信号")

        # 5. Extreme TPS tier mismatch (e.g. >170 tok/s claiming flagship Opus / Carbon / Astra)
        if claimed_fam and expects_reasoning:
            flag_hi = float(((claimed_fam.get("tps_ranges") or {}).get("flagship") or [15.0, 115.0])[1])
            if decode_tps > flag_hi * 1.65 and est_tps_reliable(iq_grade):
                downgrade_flags += 1
                reasons.append(
                    f"解码吞吐高达 {decode_tps} tok/s，远超该旗舰推理档物理上限 (~{flag_hi:.0f} tok/s)，疑似路由至轻量 Flash/Haiku/小模型"
                )

        # 6. Cache probe note
        if cache_eval.get("enabled") and cache_eval.get("status") == "hit":
            reasons.append(f"前缀缓存校验通过 (命中 {cache_eval['cached_tokens']:,} cached tokens)")

        if spoof_flags >= 2:
            return "suspect_spoof", "高度疑似套壳 / 跨家族替换", "high", reasons
        if spoof_flags == 1 and downgrade_flags >= 1:
            return "suspect_spoof", "疑似套壳或篡改路由", "medium", reasons
        if tok_status in ("unavailable", "synthetic_counter") and iq_score >= 70 and spoof_flags == 0:
            return "inconclusive", "计费器非原生 · 智力探针通过", "low", reasons
        if downgrade_flags >= 2 or (spoof_flags == 1 and downgrade_flags == 0):
            return "suspect_downgrade", "疑似降智 / 推理链阉割", "medium", reasons
        if downgrade_flags == 1:
            return "suspect_downgrade", "轻度异常 / 疑似推理降档", "low", reasons
        if tok_status in ("unavailable", "synthetic_counter"):
            return "inconclusive", "证据不足（缺少原生分词计数且题测偏低）", "low", reasons
        return "verified", "指纹吻合 · 未见套壳或降智", "high" if claimed_id else "medium", reasons

    # -----------------------------------------------------------------------
    # SQLite Persistence (0o600, Redacted Only)
    # -----------------------------------------------------------------------

    def _save_probe_report(self, report: dict[str, Any], secret_to_scrub: str = "") -> None:
        if secret_to_scrub:
            report = _scrub_literal_secret(report, secret_to_scrub)
        proto_dim = report["dimensions"]["protocol"]
        raw_json = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
        with self._db_lock:
            with closing(sqlite3.connect(str(self.db_path), timeout=5.0)) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO probe_runs (
                        id, created_at, protocol, endpoint_masked, preset_id,
                        claimed_model, returned_model, claimed_family, observed_family,
                        verdict, verdict_label, confidence, iq_score,
                        ttft_ms, decode_tps, summary, report_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report["id"],
                        int(report["created_at"]),
                        report["protocol"],
                        report["endpoint_masked"],
                        report["preset_id"],
                        report["claimed_model"],
                        report["returned_model"],
                        report["claimed_family"],
                        report["observed_family"],
                        report["verdict"],
                        report["verdict_label"],
                        report["confidence"],
                        int(report["dimensions"]["iq"]["score"]),
                        float(proto_dim["ttft_ms"]),
                        float(proto_dim["decode_tps"]),
                        report["summary"],
                        raw_json,
                    ),
                )
                # Keep history bounded to latest 200 runs
                conn.execute(
                    """
                    DELETE FROM probe_runs WHERE id NOT IN (
                        SELECT id FROM probe_runs ORDER BY created_at DESC, id DESC LIMIT 200
                    )
                    """
                )
                conn.commit()
            enforce_private_file_perms(str(self.db_path))

    def list_history(self, limit: int = 25) -> list[dict[str, Any]]:
        lim = max(1, min(100, int(limit)))
        with self._db_lock:
            with closing(sqlite3.connect(str(self.db_path), timeout=3.0)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    """
                    SELECT id, created_at, protocol, endpoint_masked, preset_id,
                           claimed_model, returned_model, claimed_family, observed_family,
                           verdict, verdict_label, confidence, iq_score,
                           ttft_ms, decode_tps, summary
                    FROM probe_runs
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_probe_report(self, probe_id: str) -> dict[str, Any]:
        if not PROBE_ID_RE.fullmatch(probe_id or ""):
            raise FingerprintError(400, "invalid_probe_id", "验真记录 ID 格式无效。")
        with self._db_lock:
            with closing(sqlite3.connect(str(self.db_path), timeout=3.0)) as conn:
                row = conn.execute(
                    "SELECT report_json FROM probe_runs WHERE id = ?",
                    (probe_id,),
                ).fetchone()
        if row is None:
            raise FingerprintError(404, "probe_not_found", "未找到该条验真记录。")
        return json.loads(row[0])

    # -----------------------------------------------------------------------
    # Zero-Key Native In-Conversation Verification (0% Ban Risk)
    # -----------------------------------------------------------------------

    def list_live_chat_targets(self, stats: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """List currently open official CLI sessions eligible for 1-click native chat delivery (<50ms, no git/tail sync)."""
        targets: list[dict[str, Any]] = []
        agy_by_id: dict[str, dict[str, Any]] = {}
        for rows in (
            (stats or {}).get("threads") or [],
            ((stats or {}).get("vertex") or {}).get("threads") or [],
            ((stats or {}).get("aistudio") or {}).get("threads") or [],
        ):
            for t in rows:
                if isinstance(t, dict) and t.get("id"):
                    agy_by_id[str(t["id"])] = t

        # 1. Fast path via TerminalBridge.discover_live_sessions(fetch_tails=False)
        tb = getattr(self.mobile_gateway, "terminal_bridge", None) if self.mobile_gateway is not None else None
        if tb is not None and hasattr(tb, "discover_live_sessions"):
            try:
                handles = tb.discover_live_sessions(fetch_tails=False)
                for h in handles:
                    if not isinstance(h, dict) or not h.get("can_interact"):
                        continue
                    cid = str(h.get("conversation_id") or "").strip()
                    skey = str(h.get("session_key") or "").strip()
                    target_id = cid or skey
                    if not target_id:
                        continue
                    t_meta = agy_by_id.get(cid) or {}
                    raw_title = (
                        t_meta.get("title")
                        or h.get("iterm_name")
                        or h.get("project")
                        or target_id[:10]
                    )
                    title = redact_all_text(str(raw_title)[:36])
                    proj = redact_all_text(str(h.get("project") or t_meta.get("workspace_short") or "")[:24])
                    models = t_meta.get("models") or []
                    mod = redact_all_text(
                        str(models[0].get("model") if models and isinstance(models[0], dict) else "")
                    )
                    short_num = h.get("terminal_short_id")
                    num_prefix = f"#{short_num} " if short_num else ""
                    targets.append(
                        {
                            "id": f"agy:{target_id}",
                            "channel": "antigravity",
                            "label": f"⚡ Antigravity · {num_prefix}{title}" + (f" ({proj})" if proj else ""),
                            "model": mod,
                            "status": "live",
                        }
                    )
            except Exception:
                pass
        elif self.mobile_gateway is not None and hasattr(self.mobile_gateway, "list_sessions"):
            try:
                mg_res = self.mobile_gateway.list_sessions(active_only=True, limit=30)
                for s in mg_res.get("sessions") or []:
                    if not isinstance(s, dict) or not s.get("can_interact"):
                        continue
                    if s.get("status") == "waiting_approval":
                        continue
                    sid = str(s.get("session_id") or s.get("id") or "").strip()
                    if not sid:
                        continue
                    title = redact_all_text(str(s.get("title") or sid[:8])[:36])
                    cwd_s = redact_all_text(str(s.get("cwd_short") or "")[:24])
                    mod = redact_all_text(str(s.get("primary_model") or ""))
                    targets.append(
                        {
                            "id": f"agy:{sid}",
                            "channel": "antigravity",
                            "label": f"⚡ Antigravity · {title}" + (f" ({cwd_s})" if cwd_s else ""),
                            "model": mod,
                            "status": str(s.get("status") or "idle"),
                        }
                    )
            except Exception:
                pass

        # 2. Live Codex sessions with active writer flock + local `codex` binary
        codex_bin = shutil.which("codex") or ("/opt/homebrew/bin/codex" if os.path.exists("/opt/homebrew/bin/codex") else "")
        lock_dir = self.codex_dir / "thread-writer-locks"
        if codex_bin and lock_dir.is_dir():
            cdx_threads = ((stats or {}).get("codex") or {}).get("threads") or []
            by_id = {str(t.get("id") or ""): t for t in cdx_threads if isinstance(t, dict)}
            for lp in sorted(glob.glob(str(lock_dir / "*.lock"))):
                bn = os.path.basename(lp)
                if bn.startswith(".") or not bn.endswith(".lock"):
                    continue
                if not _test_flock_active(lp):
                    continue
                uid = bn[:-5]
                t_info = by_id.get(uid) or {}
                title = redact_all_text(str(t_info.get("title") or uid[:8])[:36])
                cwd_s = redact_all_text(str(t_info.get("workspace_short") or "")[:24])
                models = t_info.get("models") or []
                mod = redact_all_text(str(models[0].get("model") if models and isinstance(models[0], dict) else ""))
                targets.append(
                    {
                        "id": f"codex:{uid}",
                        "channel": "codex",
                        "label": f"🤖 Codex · {title}" + (f" ({cwd_s})" if cwd_s else ""),
                        "model": mod,
                        "status": "live",
                    }
                )
        return targets

    def _find_cli_binary(self, cli_name: str) -> str:
        if self._cli_bins_override is not None:
            return str(self._cli_bins_override.get(cli_name) or "")
        found = shutil.which(cli_name)
        if found:
            return found
        home = os.path.expanduser("~")
        candidates = (
            os.path.join(home, ".local", "bin", cli_name),
            f"/opt/homebrew/bin/{cli_name}",
            f"/usr/local/bin/{cli_name}",
        )
        for cand in candidates:
            try:
                if os.path.isfile(cand) and os.access(cand, os.X_OK):
                    return cand
            except OSError:
                continue
        return ""

    def _run_cli_exec(
        self, argv: list[str], timeout_sec: float, cwd: str | None = None
    ) -> tuple[int, str, str]:
        if self._cli_exec_runner is not None:
            return self._cli_exec_runner(argv, timeout_sec, cwd)
        rc, out, err = run_cmd_pg(
            argv,
            timeout=timeout_sec,
            cwd=cwd,
            timeout_label="official CLI verification timed out",
        )
        return int(rc), str(out or ""), str(err or "")

    def discover_cli_runners(self, stats: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Discover installed official CLIs (`agy`, `codex`, `dsh`) for 1-click headless sandbox verification."""
        runners: list[dict[str, Any]] = []

        agy_bin = self._find_cli_binary("agy")
        if agy_bin:
            agy_mod = ""
            for t in (stats or {}).get("threads") or []:
                if isinstance(t, dict):
                    ms = t.get("models") or []
                    if ms and isinstance(ms[0], dict) and ms[0].get("model"):
                        agy_mod = str(ms[0]["model"])
                        break
            runners.append(
                {
                    "id": "cli:agy",
                    "cli": "agy",
                    "channel": "antigravity",
                    "label": "🚀 后台直调 Antigravity CLI (agy --print 无痕单次沙盒)",
                    "model": redact_all_text(agy_mod),
                    "supports_model_arg": True,
                    "status": "ready",
                }
            )

        codex_bin = self._find_cli_binary("codex")
        if codex_bin:
            parsed_cdx = self._parse_codex_providers()
            cdx_prov = redact_all_text(str(parsed_cdx.get("active_provider") or "openai"))
            cdx_mod = redact_all_text(str(parsed_cdx.get("default_model") or ""))
            runners.append(
                {
                    "id": "cli:codex",
                    "cli": "codex",
                    "channel": "codex",
                    "label": f"🚀 后台直调 Codex CLI (codex exec --ephemeral · {cdx_prov})",
                    "model": cdx_mod,
                    "supports_model_arg": True,
                    "status": "ready",
                }
            )

        dsh_bin = self._find_cli_binary("dsh")
        if dsh_bin:
            ds_mod = ""
            ds_threads = ((stats or {}).get("deepseek") or {}).get("threads") or []
            for t in ds_threads:
                if isinstance(t, dict):
                    ms = t.get("models") or []
                    if ms and isinstance(ms[0], dict) and ms[0].get("model"):
                        ds_mod = str(ms[0]["model"])
                        break
            runners.append(
                {
                    "id": "cli:dsh",
                    "cli": "dsh",
                    "channel": "deepseek",
                    "label": "🚀 后台直调 DeepSeek CLI (dsh --profile headless 无痕沙盒)",
                    "model": redact_all_text(ds_mod),
                    "supports_model_arg": False,
                    "status": "ready",
                }
            )

        return runners

    @staticmethod
    def _build_zero_key_challenge_prompt(base_ch: dict[str, Any], nonce: str) -> str:
        p = base_ch["params"]
        exp = base_ch["expected"]
        letters = exp["t3_letters"]
        lengths = exp["t3_lengths"]
        return (
            f"[Verification Nonce: {nonce}]\n"
            "这是一次纯模型心算与指令遵循自测，请严格遵守以下规则：\n"
            "1. 严禁调用任何工具、终端命令、Python/Bash 脚本或搜索（本地日志一旦检出 tool_calls 将直接判为无效）；\n"
            "2. 仅凭模型自身推理完成以下 3 项确定性任务，并只回复一行合法 JSON 对象 "
            '`{"t1": <整数>, "t2": <整数>, "t3": "<4个英文单词>"}`（不要输出多余解释）：\n'
            f"- 任务 1：设 r1 = ({p['a']} * {p['b']} + {p['c']}) mod {p['mod']}，计算 t1 = (r1 * r1 + {p['a']}) mod {p['mod']}。\n"
            f"- 任务 2：令初始 x = {p['x0']}，按顺序对 i = 1, 2, 3, 4 执行更新 x = ((x * {p['k']} + i) XOR (i * 3))（XOR 为按位异或），最终整数记为 t2。\n"
            f"- 任务 3：构造由单个空格分隔的 4 个纯 ASCII 英文字母单词作为 t3（不含标点），要求第 1~4 个词的首字母依次为 "
            f"'{letters[0]}', '{letters[1]}', '{letters[2]}', '{letters[3]}'，且词长依次精确为 {lengths[0]}, {lengths[1]}, {lengths[2]}, {lengths[3]} 个字母。"
        )

    def create_chat_challenge(
        self,
        *,
        expected_model: str = "",
        target_session: str = "",
        deliver: bool = False,
        seed_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        """Create a zero-key in-conversation challenge and optionally send it via official CLI."""
        now = int(self.clock())
        base_ch = generate_dynamic_iq_challenges(seed_bytes=seed_bytes)
        nonce = f"FP-{base_ch['nonce']}"
        chat_prompt = self._build_zero_key_challenge_prompt(base_ch, nonce)

        cid = f"fpc-{now:x}{secrets.token_hex(4)}"
        clean_expected = redact_all_text((expected_model or "").strip()[:120])
        clean_target = (target_session or "").strip()

        delivered = False
        delivery_note = "已生成免 Key 验真口令；请粘贴到任意 AGY / Codex / DeepSeek 对话框发送，看板将自动从本地落盘日志回读判分。"

        if deliver and clean_target:
            delivered, delivery_note = self._deliver_to_live_session(clean_target, chat_prompt)

        record = {
            "id": cid,
            "nonce": nonce,
            "created_at": now,
            "expected_model": clean_expected,
            "target_session": clean_target,
            "delivered": delivered,
            "delivery_note": delivery_note,
            "prompt": chat_prompt,
            "challenge": base_ch,
            "report": None,
        }
        with self._challenge_lock:
            self._challenges[cid] = record
            self._challenges.move_to_end(cid)
            while len(self._challenges) > 64:
                self._challenges.popitem(last=False)

        return {
            "id": cid,
            "nonce": nonce,
            "created_at": now,
            "expected_model": clean_expected,
            "target_session": clean_target,
            "delivered": delivered,
            "delivery_note": delivery_note,
            "prompt": chat_prompt,
        }

    def _deliver_to_live_session(self, target_session: str, prompt: str) -> tuple[bool, str]:
        if target_session.startswith("agy:"):
            sid = target_session.split(":", 1)[1].strip()
            if self.mobile_gateway is None or not hasattr(self.mobile_gateway, "send_message"):
                raise FingerprintError(409, "terminal_bridge_unavailable", "当前未启用本地终端桥接，请复制口令手动粘贴。")
            res = self.mobile_gateway.send_message(sid, text=prompt, plan_first=False)
            if not res.get("ok"):
                raise FingerprintError(
                    int(res.get("status_code") or 409),
                    str(res.get("error") or "send_failed"),
                    f"向 Antigravity 终端投递失败：{redact_all_text(str(res.get('message') or res.get('error') or '未知错误'))}",
                )
            return True, f"已通过本地官方终端发往 Antigravity 会话 ({sid[:8]})，正在等待模型回复落盘…"

        if target_session.startswith("codex:"):
            uid = target_session.split(":", 1)[1].strip()
            if not re.fullmatch(r"[0-9a-fA-F-]{32,40}", uid):
                raise FingerprintError(400, "invalid_codex_session", "Codex 会话 UUID 格式无效。")
            codex_bin = shutil.which("codex") or ("/opt/homebrew/bin/codex" if os.path.exists("/opt/homebrew/bin/codex") else "")
            if not codex_bin:
                raise FingerprintError(409, "codex_not_found", "未检测到本机 codex 命令，请复制口令手动粘贴。")
            rc, _, err = self.cmd_runner([codex_bin, "queue", "--thread", uid, prompt], 8.0)
            if rc != 0:
                raise FingerprintError(
                    409,
                    "codex_queue_failed",
                    f"Codex 队列投递未成功（{redact_all_text((err or '').strip()[:120]) or f'exit {rc}'}），可复制口令手动粘贴。",
                )
            return True, f"已通过官方 `codex queue` 投递至会话 ({uid[:8]})，正在等待模型回复落盘…"

        raise FingerprintError(400, "invalid_target_session", "不支持的目标会话类型。")

    def verify_chat_challenge(self, challenge_id: str) -> dict[str, Any]:
        """Scan local AGY / Codex / DeepSeek JSONL logs for the challenge nonce and grade deterministically."""
        if not CHALLENGE_ID_RE.fullmatch(challenge_id or ""):
            raise FingerprintError(400, "invalid_challenge_id", "验真口令 ID 格式无效。")
        with self._challenge_lock:
            rec = self._challenges.get(challenge_id)
        if rec is None:
            raise FingerprintError(404, "challenge_not_found", "未找到该验真口令（可能服务已重启，请重新生成）。")
        if rec.get("report") is not None:
            return {"ok": True, "status": "completed", "report": rec["report"]}

        nonce = str(rec["nonce"])
        min_mtime = float(rec["created_at"] - 30)
        matched = self._scan_all_local_logs_for_nonce(nonce=nonce, min_mtime=min_mtime)
        if matched is None:
            return {
                "ok": True,
                "status": "pending",
                "challenge_id": challenge_id,
                "nonce": nonce,
                "message": "尚未在本地会话日志中检测到已完成的回复轮次（请确认已在对话框发送并等待模型输出完毕）。",
            }

        report = self._build_chat_verification_report(rec, matched)
        self._save_probe_report(report)
        with self._challenge_lock:
            rec["report"] = report
        return {"ok": True, "status": "completed", "report": report}

    def run_cli_verification(
        self,
        *,
        cli_name: str,
        model: str = "",
        timeout_sec: float = 75.0,
        seed_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        """Proactively spawn an installed official CLI (`agy`, `codex`, `dsh`) in a disposable sandbox dir."""
        clean_cli = (cli_name or "").strip().lower().removeprefix("cli:")
        if clean_cli not in VALID_CLI_RUNNERS:
            raise FingerprintError(400, "invalid_cli", f"不支持的官方 CLI 类型：{redact_all_text(clean_cli)}")

        clean_model = (model or "").strip()
        if clean_model and not MODEL_ARG_RE.fullmatch(clean_model):
            raise FingerprintError(
                400,
                "invalid_model",
                "模型 ID 格式不合法（仅允许字母、数字及 . _ : / -，且不能以连字符开头）。",
            )

        bin_path = self._find_cli_binary(clean_cli)
        if not bin_path:
            raise FingerprintError(404, "cli_not_installed", f"本机未检测到 `{clean_cli}` 官方命令行客户端。")

        if not self._probe_sem.acquire(blocking=False):
            raise FingerprintError(429, "probe_busy", "已有正在执行的主动验真任务，请稍候几秒再试。")

        try:
            started_at = int(self.clock())
            base_ch = generate_dynamic_iq_challenges(seed_bytes=seed_bytes)
            nonce = f"FP-{base_ch['nonce']}"
            chat_prompt = self._build_zero_key_challenge_prompt(base_ch, nonce)
            bound_timeout = max(5.0, min(120.0, float(timeout_sec)))

            matched: dict[str, Any] | None = None
            rc = 0
            out_txt = ""
            err_txt = ""

            with tempfile.TemporaryDirectory(prefix="agy-fp-cli-") as tmp_cwd:
                t0 = time.perf_counter()
                if clean_cli == "agy":
                    argv = [
                        bin_path,
                        "--print",
                        "--output-format",
                        "json",
                        "--disable-slash-commands",
                        "--sandbox",
                    ]
                    if clean_model:
                        argv.extend(["--model", clean_model])
                    argv.append(chat_prompt)
                    rc, out_txt, err_txt = self._run_cli_exec(argv, bound_timeout, tmp_cwd)
                    wall_ms = max(100.0, (time.perf_counter() - t0) * 1000.0)
                    matched = self._scan_all_local_logs_for_nonce(
                        nonce=nonce, min_mtime=float(started_at - 10)
                    )
                    if matched is not None:
                        matched["provider_label"] = "Antigravity CLI (后台无痕直调)"
                        if float(matched.get("duration_ms") or 0) <= 1000.0:
                            matched["duration_ms"] = wall_ms
                    else:
                        matched = self._parse_agy_cli_stdout(
                            out_txt, fallback_model=clean_model, wall_ms=wall_ms
                        )

                elif clean_cli == "codex":
                    last_msg_path = os.path.join(tmp_cwd, "codex_last_msg.txt")
                    argv = [
                        bin_path,
                        "exec",
                        "--skip-git-repo-check",
                        "--sandbox",
                        "read-only",
                        "--ephemeral",
                        "--json",
                        "-C",
                        tmp_cwd,
                        "-o",
                        last_msg_path,
                    ]
                    if clean_model:
                        argv.extend(["-m", clean_model])
                    argv.append(chat_prompt)
                    rc, out_txt, err_txt = self._run_cli_exec(argv, bound_timeout, tmp_cwd)
                    wall_ms = max(100.0, (time.perf_counter() - t0) * 1000.0)
                    last_msg_txt = ""
                    try:
                        if os.path.isfile(last_msg_path):
                            with open(last_msg_path, "r", encoding="utf-8", errors="replace") as lf:
                                last_msg_txt = lf.read()
                    except OSError:
                        last_msg_txt = ""
                    parsed_cdx = self._parse_codex_providers()
                    cdx_prov = str(parsed_cdx.get("active_provider") or "openai")
                    cdx_def_mod = str(parsed_cdx.get("default_model") or "")
                    matched = self._parse_codex_cli_stdout(
                        out_txt,
                        last_msg_txt=last_msg_txt,
                        fallback_model=clean_model or cdx_def_mod or "codex-default",
                        provider_name=cdx_prov,
                        wall_ms=wall_ms,
                    )

                else:  # dsh
                    argv = [
                        bin_path,
                        "--profile",
                        "headless",
                        "--json",
                        "--approval-policy",
                        "never",
                        chat_prompt,
                    ]
                    rc, out_txt, err_txt = self._run_cli_exec(argv, bound_timeout, tmp_cwd)
                    wall_ms = max(100.0, (time.perf_counter() - t0) * 1000.0)
                    matched = self._scan_all_local_logs_for_nonce(
                        nonce=nonce, min_mtime=float(started_at - 10)
                    )
                    if matched is not None:
                        matched["provider_label"] = "DeepSeek CLI (headless 无痕直调)"
                        if float(matched.get("duration_ms") or 0) <= 1000.0:
                            matched["duration_ms"] = wall_ms
                    else:
                        matched = self._parse_dsh_cli_stdout(
                            out_txt, fallback_model=clean_model or "deepseek", wall_ms=wall_ms
                        )

            if matched is None or not str(matched.get("reply_text") or "").strip():
                if rc == 124:
                    raise FingerprintError(
                        504,
                        "cli_timeout",
                        f"后台调用官方 `{clean_cli}` CLI 超时（>{bound_timeout:.0f} 秒），请稍后重试。",
                    )
                err_snippet = redact_all_text(((err_txt or "") + " " + (out_txt or "")).strip())[:220]
                raise FingerprintError(
                    502,
                    "cli_exec_failed",
                    f"官方 `{clean_cli}` CLI 未返回有效回复 (exit {rc})：{err_snippet or '请检查本机 CLI 登录状态'}",
                )

            matched["protocol_override"] = f"cli:{clean_cli}"
            challenge_rec = {
                "nonce": nonce,
                "created_at": started_at,
                "expected_model": redact_all_text(clean_model),
                "challenge": base_ch,
            }
            report = self._build_chat_verification_report(challenge_rec, matched)
            self._save_probe_report(report)
            return report
        finally:
            self._probe_sem.release()

    @staticmethod
    def _parse_agy_cli_stdout(
        out_txt: str, *, fallback_model: str, wall_ms: float
    ) -> dict[str, Any] | None:
        s = (out_txt or "").strip()
        if not s:
            return None

        objs: list[dict[str, Any]] = []
        try:
            top = json.loads(s)
            if isinstance(top, dict):
                objs.append(top)
            elif isinstance(top, list):
                objs.extend(x for x in top if isinstance(x, dict))
        except json.JSONDecodeError:
            for ln in s.splitlines():
                ln_s = ln.strip()
                if ln_s.startswith("{") and ln_s.endswith("}"):
                    try:
                        parsed_ln = json.loads(ln_s)
                        if isinstance(parsed_ln, dict):
                            objs.append(parsed_ln)
                    except json.JSONDecodeError:
                        continue

        reply_text = ""
        ret_model = ""
        session_id = "agy-print"
        has_thinking = False
        in_tok = 0
        cache_tok = 0
        out_tok = 0
        reason_tok = 0
        tool_names: list[str] = []

        for obj in objs:
            session_id = str(
                obj.get("conversation_id")
                or obj.get("conversationId")
                or obj.get("session_id")
                or obj.get("id")
                or session_id
            )
            ret_model = str(obj.get("model") or obj.get("modelVersion") or ret_model)
            if obj.get("thinking") or obj.get("reasoning"):
                has_thinking = True
            tcs = obj.get("tool_calls") or obj.get("toolCalls") or []
            if isinstance(tcs, list):
                for tc in tcs:
                    if isinstance(tc, dict):
                        tool_names.append(str(tc.get("name") or tc.get("tool") or "tool"))
                    elif isinstance(tc, str):
                        tool_names.append(tc)
            for step in obj.get("steps") or []:
                if not isinstance(step, dict):
                    continue
                ret_model = str(step.get("model") or ret_model)
                if step.get("thinking"):
                    has_thinking = True
                for tc in step.get("tool_calls") or []:
                    if isinstance(tc, dict) and tc.get("name"):
                        tool_names.append(str(tc["name"]))
                in_tok = max(in_tok, int(step.get("input_tokens") or 0))
                cache_tok = max(cache_tok, int(step.get("cache_read_tokens") or 0))
                out_tok += int(step.get("output_tokens") or 0)

            for field in ("response", "result", "text", "output", "content"):
                val = obj.get(field)
                if isinstance(val, str) and val.strip():
                    reply_text = val
                    break
                if isinstance(val, list):
                    parts = []
                    for blk in val:
                        if isinstance(blk, dict):
                            if blk.get("type") in ("thinking", "reasoning"):
                                has_thinking = True
                            elif blk.get("text"):
                                parts.append(str(blk["text"]))
                    if parts:
                        reply_text = "\n".join(parts)
                        break

            u = obj.get("usage") if isinstance(obj.get("usage"), dict) else (
                obj.get("stats") if isinstance(obj.get("stats"), dict) else {}
            )
            in_tok = int(u.get("input_tokens") or u.get("prompt_tokens") or obj.get("input_tokens") or in_tok)
            cache_tok = int(
                u.get("cache_read_tokens")
                or u.get("cached_tokens")
                or obj.get("cache_read_tokens")
                or cache_tok
            )
            out_tok = int(u.get("output_tokens") or u.get("completion_tokens") or obj.get("output_tokens") or out_tok)
            reason_tok = int(u.get("thinking_tokens") or u.get("reasoning_tokens") or reason_tok)

        if not reply_text and "{" in s and "}" in s and not objs:
            reply_text = s

        clean_reply, has_tag = _extract_think_tag(reply_text)
        if not clean_reply.strip():
            return None

        prompt_total = in_tok + cache_tok if (in_tok > 0 and cache_tok > in_tok) else max(in_tok, in_tok + cache_tok)
        return {
            "channel": "antigravity",
            "surface": "antigravity-cli-headless",
            "session_id": session_id,
            "provider_label": "Antigravity CLI (后台无痕直调)",
            "returned_model": ret_model or fallback_model or "agy-default",
            "reply_text": clean_reply,
            "has_reasoning_signal": bool(has_thinking or has_tag or reason_tok > 0),
            "prompt_tokens": prompt_total,
            "cached_tokens": cache_tok,
            "completion_tokens": out_tok,
            "reasoning_tokens": reason_tok,
            "duration_ms": wall_ms,
            "tool_calls_count": len(tool_names),
            "tool_names": tool_names[:8],
        }

    @staticmethod
    def _parse_codex_cli_stdout(
        out_txt: str,
        *,
        last_msg_txt: str,
        fallback_model: str,
        provider_name: str,
        wall_ms: float,
    ) -> dict[str, Any] | None:
        session_id = "ephemeral"
        ret_model = ""
        prov = provider_name or "openai"
        has_reasoning = False
        reply_text = ""
        prompt_tok = 0
        cached_tok = 0
        out_tok = 0
        reason_tok = 0
        tool_names: list[str] = []
        seen_tool_ids: set[str] = set()

        for raw_ln in (out_txt or "").splitlines():
            ln_s = raw_ln.strip()
            if not ln_s.startswith("{"):
                continue
            try:
                obj = json.loads(ln_s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue

            rtype = str(obj.get("type") or "")
            if obj.get("model"):
                ret_model = str(obj["model"])
            if rtype == "thread.started" and obj.get("thread_id"):
                session_id = str(obj["thread_id"])
            elif rtype == "session_meta":
                pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                session_id = str(pl.get("id") or pl.get("session_id") or session_id)
                prov = str(pl.get("model_provider") or prov)
            elif rtype == "turn_context":
                pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                if pl.get("model"):
                    ret_model = str(pl["model"])
            elif rtype in ("item.started", "item.completed", "item.updated"):
                item = obj.get("item") if isinstance(obj.get("item"), dict) else {}
                if item.get("model"):
                    ret_model = str(item["model"])
                itype = str(item.get("type") or "").lower()
                iid = str(item.get("id") or "")
                if itype == "reasoning":
                    has_reasoning = True
                elif itype in ("agent_message", "message"):
                    if isinstance(item.get("text"), str) and item["text"].strip():
                        reply_text = str(item["text"])
                    elif isinstance(item.get("content"), list):
                        parts = [
                            str(p.get("text") or "")
                            for p in item["content"]
                            if isinstance(p, dict) and p.get("text")
                        ]
                        if parts:
                            reply_text = "\n".join(parts)
                elif itype in (
                    "command_execution",
                    "file_change",
                    "mcp_tool_call",
                    "web_search",
                    "function_call",
                    "tool_call",
                    "dynamic_tool_call",
                ):
                    dedup_key = iid or f"{itype}:{len(tool_names)}"
                    if dedup_key not in seen_tool_ids:
                        seen_tool_ids.add(dedup_key)
                        t_lbl = str(item.get("name") or item.get("tool") or itype)
                        tool_names.append(t_lbl)
            elif rtype == "response_item":
                pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                if pl.get("type") == "function_call":
                    tool_names.append(str(pl.get("name") or "function_call"))
            elif rtype == "event_msg":
                pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
                ptype = str(pl.get("type") or "")
                if ptype == "agent_message" and pl.get("phase") != "commentary" and pl.get("message"):
                    reply_text = str(pl["message"])
                elif ptype == "item_completed":
                    item = pl.get("item") if isinstance(pl.get("item"), dict) else {}
                    ikind = str(item.get("type") or "")
                    if ikind == "Reasoning":
                        has_reasoning = True
                    elif ikind in ("CommandExecution", "FileChange", "WebSearch", "McpToolCall", "DynamicToolCall"):
                        tool_names.append(ikind)
                elif ptype == "token_count":
                    info = pl.get("info") if isinstance(pl.get("info"), dict) else {}
                    u = info.get("last_token_usage") or info.get("total_token_usage") or {}
                    if isinstance(u, dict):
                        prompt_tok = int(u.get("input_tokens") or prompt_tok)
                        cached_tok = int(u.get("cached_input_tokens") or cached_tok)
                        out_tok = int(u.get("output_tokens") or out_tok)
                        reason_tok = int(u.get("reasoning_output_tokens") or reason_tok)

            u_top = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            if u_top:
                prompt_tok = int(u_top.get("input_tokens") or u_top.get("prompt_tokens") or prompt_tok)
                cached_tok = int(u_top.get("cached_input_tokens") or u_top.get("cached_tokens") or cached_tok)
                out_tok = int(u_top.get("output_tokens") or u_top.get("completion_tokens") or out_tok)
                reason_tok = int(u_top.get("reasoning_output_tokens") or u_top.get("reasoning_tokens") or reason_tok)

        final_txt = (last_msg_txt or "").strip() or reply_text.strip()
        if not final_txt and "{" in (out_txt or "") and not out_txt.strip().startswith('{"type"'):
            final_txt = (out_txt or "").strip()

        clean_reply, has_tag = _extract_think_tag(final_txt)
        if not clean_reply.strip():
            return None
        if cached_tok > prompt_tok:
            prompt_tok = prompt_tok + cached_tok

        return {
            "channel": "codex",
            "surface": "codex-exec-ephemeral",
            "session_id": session_id,
            "provider_label": f"Codex CLI ({redact_all_text(prov)} 无痕直调)",
            "returned_model": ret_model or fallback_model,
            "reply_text": clean_reply,
            "has_reasoning_signal": bool(has_reasoning or has_tag or reason_tok > 0),
            "prompt_tokens": prompt_tok,
            "cached_tokens": cached_tok,
            "completion_tokens": out_tok,
            "reasoning_tokens": reason_tok,
            "duration_ms": wall_ms,
            "tool_calls_count": len(tool_names),
            "tool_names": tool_names[:8],
        }

    @staticmethod
    def _parse_dsh_cli_stdout(
        out_txt: str, *, fallback_model: str, wall_ms: float
    ) -> dict[str, Any] | None:
        s = (out_txt or "").strip()
        if not s:
            return None

        session_id = "dsh-headless"
        ret_model = ""
        has_reasoning = False
        reply_text = ""
        prompt_tok = 0
        cached_tok = 0
        out_tok = 0
        tool_names: list[str] = []
        parsed_any = False

        for raw_ln in s.splitlines():
            ln_s = raw_ln.strip()
            if not ln_s.startswith("{"):
                continue
            try:
                obj = json.loads(ln_s)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            parsed_any = True
            rtype = str(obj.get("type") or "")
            data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
            if rtype == "session" and obj.get("id"):
                session_id = str(obj["id"])
            if data.get("session_id") or obj.get("session_id"):
                session_id = str(data.get("session_id") or obj.get("session_id"))
            if data.get("model") or obj.get("model"):
                ret_model = str(data.get("model") or obj.get("model"))
            if rtype in ("tool/call", "tool/ptc-dispatch-start", "tool_call"):
                tool_names.append(str(data.get("name") or "tool"))
            for tc in (data.get("tool_calls") or obj.get("tool_calls") or []):
                if isinstance(tc, dict):
                    tool_names.append(str(tc.get("name") or "tool"))
            if data.get("reasoning_content") or obj.get("reasoning_content") or data.get("thinking"):
                has_reasoning = True

            blocks = data.get("content") or obj.get("content") or data.get("response") or obj.get("result") or data.get("text")
            if isinstance(blocks, str) and blocks.strip() and rtype != "user/message":
                reply_text = blocks
            elif isinstance(blocks, list) and rtype != "user/message":
                parts = []
                for b in blocks:
                    if not isinstance(b, dict):
                        continue
                    if b.get("type") in ("reasoning", "thinking"):
                        has_reasoning = True
                    elif b.get("text"):
                        parts.append(str(b["text"]))
                if parts:
                    reply_text = "\n".join(parts)

            u = data.get("usage") if isinstance(data.get("usage"), dict) else (
                obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
            )
            if u:
                in_u = int(u.get("inputTokens") or u.get("input_tokens") or u.get("prompt_tokens") or 0)
                c_r = int(u.get("cacheReadTokens") or u.get("cached_tokens") or 0)
                c_w = int(u.get("cacheWriteTokens") or 0)
                prompt_tok = (in_u + c_r + c_w) if ("inputTokens" in u or "cacheReadTokens" in u) else max(in_u, c_r)
                cached_tok = c_r
                out_tok = int(u.get("outputTokens") or u.get("output_tokens") or u.get("completion_tokens") or out_tok)

        if not reply_text and not parsed_any and "{" in s and "}" in s:
            reply_text = s

        clean_reply, has_tag = _extract_think_tag(reply_text)
        if not clean_reply.strip():
            return None

        return {
            "channel": "deepseek",
            "surface": "deepseek-headless",
            "session_id": session_id,
            "provider_label": "DeepSeek CLI (headless 无痕直调)",
            "returned_model": ret_model or fallback_model,
            "reply_text": clean_reply,
            "has_reasoning_signal": bool(has_reasoning or has_tag),
            "prompt_tokens": prompt_tok,
            "cached_tokens": cached_tok,
            "completion_tokens": out_tok,
            "reasoning_tokens": 0,
            "duration_ms": wall_ms,
            "tool_calls_count": len(tool_names),
            "tool_names": tool_names[:8],
        }

    def _scan_all_local_logs_for_nonce(self, *, nonce: str, min_mtime: float) -> dict[str, Any] | None:
        nonce_b = nonce.encode("utf-8")
        candidates: list[tuple[float, str, Path]] = []

        # 1. AGY CLI & Desktop transcripts
        for surf_lbl, root_dir in (("antigravity-cli", self.cli_dir), ("antigravity-desktop", self.desktop_dir)):
            brain_dir = root_dir / "brain"
            if not brain_dir.is_dir():
                continue
            for p_str in glob.glob(str(brain_dir / "*" / ".system_generated" / "logs" / "transcript.jsonl")):
                try:
                    st = os.stat(p_str)
                except OSError:
                    continue
                if st.st_mtime >= min_mtime:
                    candidates.append((st.st_mtime, surf_lbl, Path(p_str)))

        # 2. Codex rollouts
        cdx_sess = self.codex_dir / "sessions"
        if cdx_sess.is_dir():
            for p_str in glob.glob(str(cdx_sess / "**" / "*.jsonl"), recursive=True):
                try:
                    st = os.stat(p_str)
                except OSError:
                    continue
                if st.st_mtime >= min_mtime:
                    candidates.append((st.st_mtime, "codex", Path(p_str)))

        # 3. DeepSeek sessions (.jsonl and .jsonl.zstd)
        dsh_sess = self.dsh_dir / "sessions"
        if dsh_sess.is_dir():
            for pat, kind in (("session.v4.jsonl", "deepseek"), ("session.v4.jsonl.zstd", "deepseek-zstd")):
                for p_str in glob.glob(str(dsh_sess / "*" / "*" / pat)):
                    try:
                        st = os.stat(p_str)
                    except OSError:
                        continue
                    if st.st_mtime >= min_mtime:
                        candidates.append((st.st_mtime, kind, Path(p_str)))

        # Newest modified files first
        candidates.sort(key=lambda item: item[0], reverse=True)
        for _, kind, path in candidates[:40]:
            if kind in ("antigravity-cli", "antigravity-desktop"):
                hit = self._match_agy_transcript(path, nonce, nonce_b, surface=kind)
            elif kind == "codex":
                hit = self._match_codex_rollout(path, nonce, nonce_b)
            else:
                hit = self._match_deepseek_session(path, nonce, nonce_b, is_zstd=(kind == "deepseek-zstd"))
            if hit is not None:
                return hit
        return None

    def _match_agy_transcript(
        self, tp_path: Path, nonce: str, nonce_b: bytes, *, surface: str
    ) -> dict[str, Any] | None:
        try:
            raw = tp_path.read_bytes()
        except OSError:
            return None
        if nonce_b not in raw:
            return None

        rows: list[tuple[int, dict[str, Any]]] = []
        for idx, raw_ln in enumerate(raw.splitlines()):
            if not raw_ln.strip():
                continue
            try:
                obj = json.loads(raw_ln)
                if isinstance(obj, dict):
                    rows.append((idx, obj))
            except Exception:
                continue

        user_pos = -1
        for pos in range(len(rows) - 1, -1, -1):
            _, obj = rows[pos]
            if obj.get("type") == "USER_INPUT" and nonce in str(obj.get("content") or ""):
                user_pos = pos
                break
        if user_pos < 0:
            return None

        user_step = rows[user_pos][1]
        turn_steps: list[tuple[int, dict[str, Any]]] = []
        for pos in range(user_pos + 1, len(rows)):
            idx, obj = rows[pos]
            if obj.get("type") == "USER_INPUT":
                break
            turn_steps.append((idx, obj))
        if not turn_steps:
            return None

        planner_steps = [(idx, s) for idx, s in turn_steps if s.get("type") == "PLANNER_RESPONSE"]
        if not planner_steps:
            return None
        for _, s in planner_steps:
            st_val = str(s.get("status") or "").upper()
            if st_val and st_val not in ("DONE", "COMPLETED"):
                return None

        tool_names: list[str] = []
        final_pair: tuple[int, dict[str, Any]] | None = None
        for idx, s in planner_steps:
            tcs = s.get("tool_calls") or []
            if isinstance(tcs, list) and tcs:
                for tc in tcs:
                    if isinstance(tc, dict) and tc.get("name"):
                        tool_names.append(str(tc["name"]))
            elif str(s.get("content") or "").strip():
                final_pair = (idx, s)
        if final_pair is None:
            return None

        final_line_idx, final_step = final_pair
        reply_text = str(final_step.get("content") or "")
        if "content" in (final_step.get("truncated_fields") or []):
            full_p = tp_path.with_name("transcript_full.jsonl")
            try:
                with open(full_p, "r", encoding="utf-8", errors="replace") as ff:
                    for f_idx, f_ln in enumerate(ff):
                        if f_idx == final_line_idx:
                            f_obj = json.loads(f_ln)
                            if isinstance(f_obj, dict) and f_obj.get("content"):
                                reply_text = str(f_obj["content"])
                            break
            except Exception:
                pass

        in_tok = int(final_step.get("input_tokens") or 0)
        cache_tok = int(final_step.get("cache_read_tokens") or 0)
        out_tok = sum(int(s.get("output_tokens") or 0) for _, s in planner_steps)
        has_thinking = any(bool(str(s.get("thinking") or "").strip()) for _, s in planner_steps)
        start_ep = parse_iso_utc(str(user_step.get("created_at") or ""))
        end_ep = parse_iso_utc(str(final_step.get("created_at") or ""))
        dur_ms = max(100.0, float(end_ep - start_ep) * 1000.0) if (end_ep > start_ep > 0) else 1000.0
        conv_id = tp_path.parent.parent.parent.name

        return {
            "channel": "antigravity",
            "surface": surface,
            "session_id": conv_id,
            "provider_label": f"Antigravity ({surface})",
            "returned_model": str(final_step.get("model") or ""),
            "reply_text": reply_text,
            "has_reasoning_signal": has_thinking,
            "prompt_tokens": in_tok + cache_tok,
            "cached_tokens": cache_tok,
            "completion_tokens": out_tok,
            "reasoning_tokens": 0,
            "duration_ms": dur_ms,
            "tool_calls_count": len(tool_names),
            "tool_names": tool_names[:8],
        }

    def _match_codex_rollout(self, ro_path: Path, nonce: str, nonce_b: bytes) -> dict[str, Any] | None:
        try:
            raw = ro_path.read_bytes()
        except OSError:
            return None
        if nonce_b not in raw:
            return None

        rows: list[dict[str, Any]] = []
        for raw_ln in raw.splitlines():
            if not raw_ln.strip():
                continue
            try:
                obj = json.loads(raw_ln)
                if isinstance(obj, dict):
                    rows.append(obj)
            except Exception:
                continue

        session_id = ro_path.stem[-36:] if len(ro_path.stem) >= 36 else ro_path.stem
        model_provider = "openai"
        cur_model = ""
        user_idx = -1
        for idx, obj in enumerate(rows):
            rtype = obj.get("type")
            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if rtype == "session_meta":
                session_id = str(pl.get("id") or pl.get("session_id") or session_id)
                model_provider = str(pl.get("model_provider") or model_provider)
            elif rtype == "turn_context" and pl.get("model"):
                cur_model = str(pl["model"])
            elif rtype == "event_msg":
                ptype = pl.get("type")
                if ptype == "user_message" and nonce in str(pl.get("message") or ""):
                    user_idx = idx
                elif ptype == "item_completed":
                    item = pl.get("item") if isinstance(pl.get("item"), dict) else {}
                    if item.get("type") == "UserMessage":
                        txt = "\n".join(
                            str(p.get("text") or "")
                            for p in (item.get("content") or [])
                            if isinstance(p, dict)
                        )
                        if nonce in txt:
                            user_idx = idx
        if user_idx < 0:
            return None

        start_ep = parse_iso_utc(str(rows[user_idx].get("timestamp") or ""))
        end_ep = start_ep
        tool_names: list[str] = []
        has_reasoning = False
        reply_text = ""
        prompt_tok = 0
        cached_tok = 0
        out_tok = 0
        reason_tok = 0
        turn_done = False

        for idx in range(user_idx + 1, len(rows)):
            obj = rows[idx]
            ts_ep = parse_iso_utc(str(obj.get("timestamp") or ""))
            if ts_ep > end_ep:
                end_ep = ts_ep
            rtype = obj.get("type")
            pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            if rtype == "turn_context" and pl.get("model"):
                cur_model = str(pl["model"])
            elif rtype == "response_item" and pl.get("type") == "function_call":
                tool_names.append(str(pl.get("name") or "function_call"))
            elif rtype == "event_msg":
                ptype = pl.get("type")
                if ptype == "user_message":
                    break
                if ptype == "agent_message" and pl.get("phase") != "commentary":
                    reply_text = str(pl.get("message") or reply_text)
                elif ptype == "item_completed":
                    item = pl.get("item") if isinstance(pl.get("item"), dict) else {}
                    ikind = str(item.get("type") or "")
                    if ikind == "UserMessage":
                        break
                    if ikind == "Reasoning":
                        has_reasoning = True
                    elif ikind in ("CommandExecution", "FileChange", "WebSearch", "McpToolCall", "DynamicToolCall"):
                        tool_names.append(ikind)
                    elif ikind == "AgentMessage" and item.get("phase") != "commentary":
                        txt = "\n".join(
                            str(p.get("text") or "")
                            for p in (item.get("content") or [])
                            if isinstance(p, dict) and p.get("type") in ("text", "Text")
                        )
                        if txt.strip():
                            reply_text = txt
                elif ptype == "token_count":
                    info = pl.get("info") if isinstance(pl.get("info"), dict) else {}
                    lt = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
                    tot = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                    src_u = lt if int(lt.get("input_tokens") or 0) > 0 else tot
                    prompt_tok = int(src_u.get("input_tokens") or prompt_tok)
                    cached_tok = int(src_u.get("cached_input_tokens") or cached_tok)
                    out_tok = int(src_u.get("output_tokens") or out_tok)
                    reason_tok = int(src_u.get("reasoning_output_tokens") or reason_tok)
                    if reason_tok > 0:
                        has_reasoning = True
                elif ptype in ("task_complete", "turn_complete"):
                    turn_done = True

        if not reply_text.strip():
            return None
        if not turn_done and not ("{" in reply_text and "}" in reply_text and prompt_tok > 0):
            return None

        dur_ms = max(100.0, float(end_ep - start_ep) * 1000.0) if (end_ep > start_ep > 0) else 1000.0
        return {
            "channel": "codex",
            "surface": "codex",
            "session_id": session_id,
            "provider_label": f"Codex ({model_provider})",
            "returned_model": cur_model,
            "reply_text": reply_text,
            "has_reasoning_signal": has_reasoning,
            "prompt_tokens": prompt_tok,
            "cached_tokens": cached_tok,
            "completion_tokens": out_tok,
            "reasoning_tokens": reason_tok,
            "duration_ms": dur_ms,
            "tool_calls_count": len(tool_names),
            "tool_names": tool_names[:8],
        }

    def _match_deepseek_session(
        self, ds_path: Path, nonce: str, nonce_b: bytes, *, is_zstd: bool
    ) -> dict[str, Any] | None:
        if is_zstd:
            if not self.zstd_bin:
                return None
            rc, out_txt, _ = self.cmd_runner([self.zstd_bin, "-dc", str(ds_path)], 8.0)
            if rc != 0 or nonce not in (out_txt or ""):
                return None
            raw_lines = (out_txt or "").splitlines()
        else:
            try:
                raw_b = ds_path.read_bytes()
            except OSError:
                return None
            if nonce_b not in raw_b:
                return None
            raw_lines = raw_b.decode("utf-8", errors="replace").splitlines()

        rows: list[dict[str, Any]] = []
        for ln in raw_lines:
            if not ln.strip():
                continue
            try:
                obj = json.loads(ln)
                if isinstance(obj, dict):
                    rows.append(obj)
            except Exception:
                continue

        session_id = ds_path.parent.name
        cur_model = "deepseek"
        cur_provider = "deepseek-account"
        user_idx = -1
        for idx, obj in enumerate(rows):
            rtype = obj.get("type")
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            if rtype == "session" and obj.get("id"):
                session_id = str(obj["id"])
            elif rtype in ("request/context", "model/selection") and data.get("model"):
                cur_model = str(data["model"])
                cur_provider = str(data.get("provider") or cur_provider)
            elif rtype == "user/message":
                blocks = data.get("content") or ((data.get("message") or {}).get("content")) or []
                if isinstance(blocks, str):
                    utxt = blocks
                elif isinstance(blocks, list):
                    utxt = "\n".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict))
                else:
                    utxt = str(data)
                if nonce in utxt:
                    user_idx = idx
        if user_idx < 0:
            return None

        start_ms = int(rows[user_idx].get("time") or 0)
        end_ms = start_ms
        tool_names: list[str] = []
        has_reasoning = False
        reply_text = ""
        prompt_tok = 0
        cached_tok = 0
        out_tok = 0
        turn_running = False

        for idx in range(user_idx + 1, len(rows)):
            obj = rows[idx]
            rtype = obj.get("type")
            if rtype == "user/message":
                break
            t_ms = int(obj.get("time") or 0)
            if t_ms > end_ms:
                end_ms = t_ms
            if rtype == "turn/start":
                turn_running = True
            elif rtype in ("turn/end", "session/end-seed"):
                turn_running = False
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            if rtype in ("tool/call", "tool/ptc-dispatch-start"):
                tool_names.append(str(data.get("name") or "tool"))
            elif rtype == "assistant/message":
                if data.get("model"):
                    cur_model = str(data["model"])
                if data.get("reasoning_content"):
                    has_reasoning = True
                blocks = data.get("content") or ((data.get("message") or {}).get("content")) or []
                if isinstance(blocks, str) and blocks.strip():
                    reply_text = blocks
                elif isinstance(blocks, list):
                    t_parts: list[str] = []
                    for b in blocks:
                        if not isinstance(b, dict):
                            continue
                        if b.get("type") in ("reasoning", "thinking"):
                            has_reasoning = True
                        elif b.get("type") in ("text", "Text") and b.get("text"):
                            t_parts.append(str(b["text"]))
                    if t_parts:
                        reply_text = "\n".join(t_parts)
                elif isinstance(data.get("text"), str) and data["text"].strip():
                    reply_text = data["text"]
                u = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                if u:
                    in_u = int(u.get("inputTokens") or 0)
                    c_r = int(u.get("cacheReadTokens") or 0)
                    c_w = int(u.get("cacheWriteTokens") or 0)
                    prompt_tok = in_u + c_r + c_w
                    cached_tok = c_r
                    out_tok = int(u.get("outputTokens") or out_tok)

        if not reply_text.strip():
            return None
        if turn_running and not ("{" in reply_text and "}" in reply_text and prompt_tok > 0):
            return None

        dur_ms = float(end_ms - start_ms) if (end_ms > start_ms > 0) else 1000.0
        return {
            "channel": "deepseek",
            "surface": "deepseek",
            "session_id": session_id,
            "provider_label": f"DeepSeek ({cur_provider})",
            "returned_model": cur_model,
            "reply_text": reply_text,
            "has_reasoning_signal": has_reasoning,
            "prompt_tokens": prompt_tok,
            "cached_tokens": cached_tok,
            "completion_tokens": out_tok,
            "reasoning_tokens": 0,
            "duration_ms": max(100.0, dur_ms),
            "tool_calls_count": len(tool_names),
            "tool_names": tool_names[:8],
        }

    def _build_chat_verification_report(
        self, challenge_rec: dict[str, Any], matched: dict[str, Any]
    ) -> dict[str, Any]:
        now = int(self.clock())
        logged_model = redact_all_text(str(matched.get("returned_model") or "unknown"))
        claimed_model = challenge_rec.get("expected_model") or logged_model
        claimed_fam = infer_claimed_family(claimed_model, self.baselines)
        logged_fam = infer_claimed_family(logged_model, self.baselines)
        expects_reasoning = is_claimed_reasoning_model(claimed_model, claimed_fam)

        iq_grade = grade_iq_response(str(matched.get("reply_text") or ""), challenge_rec["challenge"])
        tool_cnt = int(matched.get("tool_calls_count") or 0)
        tool_names = [redact_all_text(x) for x in (matched.get("tool_names") or [])]

        dur_ms = float(matched.get("duration_ms") or 1000.0)
        comp_tok = int(matched.get("completion_tokens") or 0) or max(1, len(str(matched.get("reply_text") or "")) // 4)
        eff_tps = round(comp_tok / max(0.1, dur_ms / 1000.0), 1)
        prompt_tok = int(matched.get("prompt_tokens") or 0)
        cached_tok = int(matched.get("cached_tokens") or 0)
        cache_pct = round((cached_tok / prompt_tok) * 100.0, 1) if prompt_tok > 0 else 0.0

        reasons: list[str] = []
        spoof_flags = 0
        downgrade_flags = 0

        if challenge_rec.get("expected_model") and claimed_fam and logged_fam and claimed_fam["id"] != logged_fam["id"]:
            spoof_flags += 2
            reasons.append(
                f"落盘模型家族不匹配：期望 {claimed_fam['label']} (`{claimed_model}`)，但客户端日志实际记录为 `{logged_model}` ({logged_fam['label']})"
            )
        else:
            reasons.append(f"官方客户端本地日志记录模型为 `{logged_model}`（免 Key 原生对话取证，零风控风险）")

        if tool_cnt > 0:
            downgrade_flags += 2
            reasons.append(
                f"⚠️ 检测到该轮违规调用了 {tool_cnt} 次工具 ({', '.join(tool_names)}) 代算，违反纯心算约束，推理得分不予采信"
            )
        else:
            reasons.append("本地转录日志确认零工具调用 (tool_calls = 0)，100% 为模型纯裸算结果")

        iq_score = int(iq_grade["score"])
        if tool_cnt == 0:
            if iq_score == 100:
                reasons.append("动态随机种子三项确定性推理题满分通过 (100/100)")
            elif iq_score >= 70:
                reasons.append(f"动态随机种子推理题得分 {iq_score}/100 ({iq_grade['passed_count']}/3 项完全命中)")
            else:
                downgrade_flags += 2
                reasons.append(f"动态随机种子确定性推理题仅得 {iq_score}/100 ({iq_grade['passed_count']}/3)，显著低于旗舰水平")

        has_reason = bool(matched.get("has_reasoning_signal"))
        if expects_reasoning and not has_reason:
            downgrade_flags += 1
            reasons.append("模型属于推理/Thinking 档位，但该轮本地日志未检出思考块或 reasoning_tokens")
        elif has_reason:
            reasons.append("本地日志已确认真实思考链 (thinking / reasoning) 激活")

        if prompt_tok >= 4000:
            if cached_tok > 0:
                reasons.append(f"真实长对话 Prompt Cache 命中正常 ({cached_tok:,} / {prompt_tok:,} tokens，命中率 {cache_pct}%)")
            elif prompt_tok >= 10000:
                downgrade_flags += 1
                reasons.append(f"当前对话上下文达 {prompt_tok:,} tokens 但缓存命中为 0%")

        proto_override = str(matched.get("protocol_override") or "")
        is_direct_cli = proto_override.startswith("cli:")
        report_mode = "cli" if is_direct_cli else "chat"
        report_proto = proto_override if proto_override else f"chat:{matched['channel']}"

        if spoof_flags >= 2:
            verdict, verdict_lbl, conf = "suspect_spoof", "模型家族与预期不符", "high"
        elif tool_cnt > 0:
            verdict, verdict_lbl, conf = "suspect_downgrade", "违规调用工具代算 · 需重测", "high"
        elif downgrade_flags >= 2:
            verdict, verdict_lbl, conf = "suspect_downgrade", "疑似降智 / 思考链缺失", "medium"
        elif downgrade_flags == 1:
            verdict, verdict_lbl, conf = "suspect_downgrade", "轻度异常 / 待复核", "low"
        else:
            ok_lbl = "官方 CLI 直调验真通过 · 未见降智" if is_direct_cli else "对话内验真通过 · 未见降智"
            verdict, verdict_lbl, conf = "verified", ok_lbl, "high"

        probe_id = f"fp-{now:x}{secrets.token_hex(4)}"
        sid_short = redact_all_text(str(matched.get("session_id") or "")[:12])
        ep_display = f"{matched['provider_label']} · 会话 {sid_short}"

        if prompt_tok > 0:
            if is_direct_cli and cached_tok == 0:
                cache_detail = f"单次独立无痕 CLI 会话（输入 {prompt_tok:,} tokens；首轮无历史上下文前缀，缓存 0% 属正常现象）"
            else:
                cache_detail = f"本轮真实上下文 {prompt_tok:,} tokens，其中缓存命中 {cached_tok:,} tokens ({cache_pct}%)"
        else:
            cache_detail = "该客户端单次输出未附带 token 计数"

        return {
            "id": probe_id,
            "mode": report_mode,
            "created_at": now,
            "protocol": report_proto,
            "endpoint_masked": ep_display,
            "preset_id": "",
            "claimed_model": redact_all_text(claimed_model),
            "returned_model": logged_model,
            "claimed_family": claimed_fam["id"] if claimed_fam else None,
            "claimed_family_label": claimed_fam["label"] if claimed_fam else "自动识别",
            "observed_family": logged_fam["id"] if logged_fam else None,
            "observed_family_label": (
                f"零工具裸算通过 ({logged_fam['label']})"
                if (tool_cnt == 0 and logged_fam)
                else ("违规调用工具代算" if tool_cnt > 0 else "官方会话日志直读")
            ),
            "verdict": verdict,
            "verdict_label": verdict_lbl,
            "confidence": conf,
            "summary": "；".join(reasons[:3]),
            "reasons": reasons,
            "probe_cost_tokens": {
                "prompt_tokens": prompt_tok,
                "completion_tokens": comp_tok,
                "total_tokens": prompt_tok + comp_tok,
            },
            "dimensions": {
                "protocol": {
                    "gateway_id": f"native_{matched['channel']}",
                    "gateway_label": f"{matched['provider_label']} 原生客户端落盘",
                    "response_id_prefix": f"会话 {sid_short}",
                    "returned_model": logged_model,
                    "system_fingerprint": challenge_rec["nonce"],
                    "ttft_ms": round(dur_ms, 0),
                    "total_ms": round(dur_ms, 0),
                    "decode_tps": eff_tps,
                    "sse_chunks": 0,
                    "has_reasoning_signal": has_reason,
                    "expects_reasoning": expects_reasoning,
                },
                "tokenizer": {
                    "status": "chat_tool_audit",
                    "mode": report_mode,
                    "tool_calls_count": tool_cnt,
                    "tool_names": tool_names,
                    "top_family": logged_fam["id"] if logged_fam else None,
                    "top_family_label": logged_fam["label"] if logged_fam else "原生客户端直读",
                    "digit_per_unit": 0.0,
                    "polyglot_per_unit": 0.0,
                    "framing_overhead_tokens": 0.0,
                    "hidden_prompt_suspected": False,
                },
                "iq": iq_grade,
                "cache": {
                    "enabled": True,
                    "status": "hit" if cached_tok > 0 else "miss",
                    "first_prompt_tokens": prompt_tok,
                    "second_cached_tokens": cached_tok,
                    "cached_tokens": cached_tok,
                    "cache_hit_pct": cache_pct,
                    "detail": cache_detail,
                },
            },
        }


def est_tps_reliable(iq_grade: dict[str, Any]) -> bool:
    return bool(iq_grade.get("json_valid"))
