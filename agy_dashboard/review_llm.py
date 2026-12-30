"""Strict async side-channel lightweight LLM summarizer (Mode B, opt-in OFF by default)."""

from __future__ import annotations

import json
import os
import queue
import re
import threading
import urllib.request
from typing import Any, Callable

from .review_parser import _clip_text
from .utils import redact_secret_text


class _ReviewLlmWorker:
    """Strict async side-channel lightweight LLM summarizer (Mode B, default OFF)."""

    def __init__(
        self,
        store: Any,
        llm_call_fn: Callable[[dict[str, Any], dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.store = store
        self._llm_call_fn = llm_call_fn
        self._q: queue.Queue[str] = queue.Queue(maxsize=128)
        self._pending: set[str] = set()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop = False

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run_loop,
                name="agy-review-mode-b",
                daemon=True,
            )
            self._thread.start()

    def queue_size(self) -> int:
        return self._q.qsize()

    def enqueue(self, session_id: str) -> bool:
        if not session_id:
            return False
        cfg = self.store.get_config()
        if not cfg.get("llm_async_enabled"):
            return False
        self.start()
        with self._lock:
            if session_id in self._pending:
                return False
            try:
                self._q.put_nowait(session_id)
                self._pending.add(session_id)
                return True
            except queue.Full:
                return False

    def _run_loop(self) -> None:
        while not self._stop:
            try:
                sid = self._q.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                cfg = self.store.get_config()
                if cfg.get("llm_async_enabled"):
                    self.store.run_mode_b_for_session(sid, llm_call_fn=self._llm_call_fn)
            except Exception:
                pass
            finally:
                with self._lock:
                    self._pending.discard(sid)
                self._q.task_done()

    @staticmethod
    def resolve_provider(cfg: dict[str, Any]) -> tuple[str, str, str, str]:
        """Resolve (provider, model, endpoint, api_key) purely from runtime env / config."""
        pref = str(cfg.get("llm_provider") or "auto").strip().lower()
        custom_ep = str(cfg.get("llm_endpoint") or os.environ.get("AGY_REVIEW_LLM_ENDPOINT") or "").strip()
        custom_key = os.environ.get("AGY_REVIEW_LLM_API_KEY", "").strip()
        custom_model = str(cfg.get("llm_model") or os.environ.get("AGY_REVIEW_LLM_MODEL") or "").strip()

        if custom_ep and pref in ("auto", "custom", "openai_compat", "ollama"):
            return (
                "openai_compat",
                custom_model or "qwen2.5:7b",
                custom_ep,
                custom_key,
            )

        gem_key = (os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or "").strip()
        if gem_key and pref in ("auto", "gemini", "aistudio"):
            mod = custom_model or "gemini-2.5-flash-lite"
            ep = f"https://generativelanguage.googleapis.com/v1beta/models/{mod}:generateContent"
            return ("gemini", mod, ep, gem_key)

        dsh_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
        if dsh_key and pref in ("auto", "deepseek"):
            return (
                "openai_compat",
                custom_model or "deepseek-chat",
                "https://api.deepseek.com/chat/completions",
                dsh_key,
            )

        oai_key = os.environ.get("OPENAI_API_KEY", "").strip()
        if oai_key and pref in ("auto", "openai"):
            return (
                "openai_compat",
                custom_model or "gpt-4o-mini",
                "https://api.openai.com/v1/chat/completions",
                oai_key,
            )

        return ("unconfigured", custom_model, custom_ep, "")

    @classmethod
    def default_llm_call(
        cls,
        session_context: dict[str, Any],
        cfg: dict[str, Any],
    ) -> dict[str, Any]:
        """Invoke lightweight side-channel LLM strictly out-of-band (Mode B)."""
        provider, model, endpoint, api_key = cls.resolve_provider(cfg)
        if provider == "unconfigured" or not endpoint:
            raise RuntimeError("No local Mode B endpoint or runtime API key configured in environment")

        prompt = (
            "You are summarizing an Antigravity CLI coding session from redacted structured notes.\n"
            "Return STRICT JSON with keys `summary` (1-2 concise Chinese sentences highlighting overall goal, main actions, and current outcome) "
            "and `tags` (array of 2-4 short keywords).\n\n"
            + json.dumps(session_context, ensure_ascii=False)[:3500]
        )

        if provider == "gemini":
            req_body = json.dumps(
                {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "temperature": 0.2,
                        "maxOutputTokens": 220,
                        "responseMimeType": "application/json",
                    },
                },
                ensure_ascii=False,
            ).encode("utf-8")
            headers = {
                "Content-Type": "application/json",
                "x-goog-api-key": api_key,
            }
        else:
            req_body = json.dumps(
                {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": "Output strict JSON with keys summary and tags."},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.2,
                    "max_tokens": 220,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"

        req = urllib.request.Request(endpoint, data=req_body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw)

        text_out = ""
        if provider == "gemini":
            cands = data.get("candidates") or []
            if cands:
                parts = ((cands[0].get("content") or {}).get("parts") or [])
                text_out = "".join(str(p.get("text") or "") for p in parts)
        else:
            choices = data.get("choices") or []
            if choices:
                text_out = str(((choices[0].get("message") or {}).get("content") or ""))

        text_out = text_out.strip()
        if text_out.startswith("```"):
            text_out = re.sub(r"^```(?:json)?\s*|\s*```$", "", text_out, flags=re.DOTALL).strip()
        parsed = json.loads(text_out)
        summary = _clip_text(redact_secret_text(str(parsed.get("summary") or "")), 260)
        raw_tags = parsed.get("tags") or []
        tags = [
            _clip_text(redact_secret_text(str(t)), 24)
            for t in raw_tags[:5]
            if str(t).strip()
        ]
        return {
            "summary": summary,
            "tags": tags,
            "model": model,
        }
