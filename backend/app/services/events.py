"""单进程目录失效通知。序号只在当前服务实例中有意义。"""

import asyncio
import json
from collections.abc import AsyncIterator

HEARTBEAT_SECONDS = 15


class CatalogEvents:
    """每个 SSE 订阅仅保留一个待通知标记，慢连接不积压目录内容。"""

    def __init__(self) -> None:
        self._sequence = 0
        self._task_sequence = 0
        self._listeners: set[asyncio.Event] = set()

    def publish(self) -> None:
        """只在共享写入提交成功后调用，不推送网址、搜索词或成员信息。"""
        self._sequence += 1
        for listener in self._listeners:
            listener.set()

    def task_progress(self) -> None:
        """只推送任务失效序号，避免与目录版本混用。"""
        self._task_sequence += 1
        for listener in self._listeners:
            listener.set()

    async def stream(self, generation: str) -> AsyncIterator[str]:
        """先注册再发送握手，重连依靠目录摘要补偿，不重放历史操作。"""
        listener = asyncio.Event()
        self._listeners.add(listener)
        try:
            seen = -1
            task_seen = self._task_sequence
            while True:
                listener.clear()
                if seen != self._sequence:
                    event = "ready" if seen < 0 else "catalog.changed"
                    seen = self._sequence
                    payload = json.dumps({"schema": 1, "resource": "catalog", "sequence": seen})
                    yield f"event: {event}\nid: {generation}:{seen}\ndata: {payload}\n\n"
                if task_seen != self._task_sequence:
                    task_seen = self._task_sequence
                    payload = json.dumps({"schema": 1, "resource": "tasks", "sequence": task_seen})
                    yield f"event: task.progress\nid: {generation}:tasks:{task_seen}\ndata: {payload}\n\n"
                while not listener.is_set():
                    try:
                        await asyncio.wait_for(listener.wait(), HEARTBEAT_SECONDS)
                    except TimeoutError:
                        yield "event: heartbeat\ndata: alive\n\n"
        finally:
            self._listeners.discard(listener)


catalog_events = CatalogEvents()
