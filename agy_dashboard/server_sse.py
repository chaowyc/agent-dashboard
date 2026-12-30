"""Server-Sent Events (SSE) pub/sub bus and subscriber queue for AGY Dashboard."""

from __future__ import annotations

from collections import deque
import json
import threading
from typing import Any


class _EventSubscriber:
    """Bounded per-connection SSE queue and condition wakeup."""

    def __init__(self, max_events: int = 64) -> None:
        self.cond = threading.Condition()
        self.queue: deque[tuple[str, str]] = deque(maxlen=max_events)
        self.closed = False


class _EventBus:
    """Thread-safe Server-Sent Events pub/sub fan-out."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subs: set[_EventSubscriber] = set()
        self._publish_hooks: list[Any] = []

    def add_publish_hook(self, fn: Any) -> None:
        if not callable(fn):
            return
        with self._lock:
            self._publish_hooks.append(fn)

    def subscribe(self) -> _EventSubscriber:
        sub = _EventSubscriber()
        with self._lock:
            self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: _EventSubscriber) -> None:
        with self._lock:
            self._subs.discard(sub)
        with sub.cond:
            sub.closed = True
            sub.cond.notify_all()

    def publish(self, event_type: str, data: dict[str, Any] | None = None) -> int:
        payload_obj = data if data is not None else {}
        payload_json = json.dumps(payload_obj, ensure_ascii=False)
        with self._lock:
            subs = list(self._subs)
            hooks = list(self._publish_hooks)
        for hk in hooks:
            try:
                hk(event_type, payload_obj)
            except Exception:
                pass
        delivered = 0
        for sub in subs:
            with sub.cond:
                if not sub.closed:
                    sub.queue.append((event_type, payload_json))
                    sub.cond.notify_all()
                    delivered += 1
        return delivered

    def close_all(self) -> None:
        with self._lock:
            subs = list(self._subs)
            self._subs.clear()
        for sub in subs:
            with sub.cond:
                sub.closed = True
                sub.cond.notify_all()
