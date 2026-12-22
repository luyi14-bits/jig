"""流式 SSE 支持 — SOP 管道节点执行结果实时推送。

IDEA-040: 实时流式输出，对标 Reasonix streaming。
"""

from __future__ import annotations
import json
from threading import Condition
from typing import Any, Dict, Generator, List


class StreamEvent:
    def __init__(self, event: str, data: Any) -> None:
        self.event = event
        self.data = data

    def __str__(self) -> str:
        return f"event: {self.event}\ndata: {json.dumps(self.data)}\n\n"


class StreamManager:
    """Optional in-process SSE fan-out. Each subscription has a single reader."""

    def __init__(self) -> None:
        self._changed = Condition()
        # Use identity because two empty subscription lists compare equal.
        self._subscribers: dict[int, List[StreamEvent]] = {}

    def subscribe(self) -> List[StreamEvent]:
        queue: List[StreamEvent] = []
        with self._changed:
            self._subscribers[id(queue)] = queue
        return queue

    def unsubscribe(self, queue: List[StreamEvent]) -> None:
        """Drop pending events and wake an idle reader on disconnect."""
        with self._changed:
            if self._subscribers.pop(id(queue), None) is not None:
                queue.clear()
                self._changed.notify_all()

    def publish(self, event: str, data: Any) -> None:
        msg = StreamEvent(event, data)
        with self._changed:
            for queue in self._subscribers.values():
                queue.append(msg)
            self._changed.notify_all()

    def generate(self, queue: List[StreamEvent]) -> Generator[str, None, None]:
        try:
            while True:
                with self._changed:
                    self._changed.wait_for(lambda: queue or id(queue) not in self._subscribers)
                    if id(queue) not in self._subscribers:
                        return
                    event = queue.pop(0)
                yield str(event)
        finally:
            self.unsubscribe(queue)
