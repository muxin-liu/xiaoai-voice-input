"""线程安全事件总线，用于解耦 BLE 协议、音频、输入控制与桌面 UI。"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from typing import Any, Callable

logger = logging.getLogger(__name__)

Handler = Callable[[str, dict[str, Any]], None]


class EventBus:
    """轻量线程安全发布/订阅事件总线。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._subscribers: dict[str, list[Handler]] = defaultdict(list)

    def subscribe(self, topic: str, handler: Handler) -> Callable[[], None]:
        """订阅主题（支持 '*' 监听所有事件），返回取消订阅函数。"""
        with self._lock:
            if handler not in self._subscribers[topic]:
                self._subscribers[topic].append(handler)

        def unsubscribe() -> None:
            self.unsubscribe(topic, handler)

        return unsubscribe

    def unsubscribe(self, topic: str, handler: Handler) -> None:
        with self._lock:
            handlers = self._subscribers.get(topic)
            if handlers and handler in handlers:
                handlers.remove(handler)

    def publish(self, topic: str, payload: dict[str, Any] | None = None) -> None:
        """向订阅者同步派发事件，单个回调异常不会中断其他监听者。"""
        data = payload if payload is not None else {}
        with self._lock:
            targets = list(self._subscribers.get(topic, ()))
            if topic != "*":
                targets.extend(self._subscribers.get("*", ()))

        for fn in targets:
            try:
                fn(topic, data)
            except Exception:
                logger.exception("事件回调执行异常 topic=%s handler=%r", topic, fn)
