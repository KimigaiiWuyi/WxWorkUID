"""异步并发与按资源排队原语（零主进程阻塞、严格 FIFO）。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from collections import deque
from dataclasses import dataclass
from collections.abc import AsyncIterator


class AsyncRWLock:
    """公平 FIFO 异步读写锁：读者并发执行，写者独占排队且不饿死。"""

    def __init__(self) -> None:
        self._active_readers = 0
        self._writer_active = False
        self._waiters: deque[tuple[bool, asyncio.Future[None]]] = deque()

    @property
    def active_readers(self) -> int:
        return self._active_readers

    @property
    def writer_active(self) -> bool:
        return self._writer_active

    @property
    def pending_waiters(self) -> int:
        return len(self._waiters)

    async def acquire_read(self) -> None:
        if not self._writer_active and not self._waiters:
            self._active_readers += 1
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((False, fut))
        try:
            await fut
        except asyncio.CancelledError:
            self._cancel_waiter(fut, is_writer=False)
            raise

    def release_read(self) -> None:
        if self._active_readers <= 0:
            raise RuntimeError("AsyncRWLock 读锁释放次数超出获取次数")
        self._active_readers -= 1
        self._wake_next()

    async def acquire_write(self) -> None:
        if not self._writer_active and self._active_readers == 0 and not self._waiters:
            self._writer_active = True
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((True, fut))
        try:
            await fut
        except asyncio.CancelledError:
            self._cancel_waiter(fut, is_writer=True)
            raise

    def release_write(self) -> None:
        if not self._writer_active:
            raise RuntimeError("AsyncRWLock 写锁未持有时被释放")
        self._writer_active = False
        self._wake_next()

    def _cancel_waiter(self, fut: asyncio.Future[None], *, is_writer: bool) -> None:
        if fut.done() and not fut.cancelled():
            # 已被唤醒但当前协程刚被取消，立即归还所有权并唤醒后续排队者。
            if is_writer:
                self.release_write()
            else:
                self.release_read()
            return
        for idx, (_, queued_fut) in enumerate(self._waiters):
            if queued_fut is fut:
                del self._waiters[idx]
                break
        self._wake_next()

    def _wake_next(self) -> None:
        while self._waiters:
            is_writer, fut = self._waiters[0]
            if fut.cancelled():
                self._waiters.popleft()
                continue
            if is_writer:
                if self._active_readers == 0 and not self._writer_active:
                    self._waiters.popleft()
                    self._writer_active = True
                    fut.set_result(None)
                return
            if self._writer_active:
                return
            self._waiters.popleft()
            self._active_readers += 1
            fut.set_result(None)

    @asynccontextmanager
    async def read(self) -> AsyncIterator[None]:
        await self.acquire_read()
        try:
            yield
        finally:
            self.release_read()

    @asynccontextmanager
    async def write(self) -> AsyncIterator[None]:
        await self.acquire_write()
        try:
            yield
        finally:
            self.release_write()


@dataclass
class _KeySlot:
    lock: asyncio.Lock
    refs: int = 0


class KeyedSerialQueue:
    """按资源键串行 FIFO 排队的异步锁池：不同键全并发，同键严格排队，空闲自动回收。"""

    def __init__(self) -> None:
        self._slots: dict[str, _KeySlot] = {}

    @property
    def active_keys(self) -> int:
        return len(self._slots)

    @asynccontextmanager
    async def hold(self, key: str | None) -> AsyncIterator[None]:
        if not key:
            yield
            return
        if key not in self._slots:
            self._slots[key] = _KeySlot(lock=asyncio.Lock(), refs=0)
        slot = self._slots[key]
        slot.refs += 1
        try:
            async with slot.lock:
                yield
        finally:
            slot.refs -= 1
            if slot.refs <= 0 and key in self._slots and self._slots[key] is slot:
                del self._slots[key]


class ConcurrencyLimiter:
    """可动态调整上限的异步并发闸门：超限时异步 FIFO 排队，绝不阻塞事件循环。"""

    def __init__(self, limit: int) -> None:
        self._limit = max(1, limit)
        self._in_flight = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_flight(self) -> int:
        return self._in_flight

    @property
    def queued(self) -> int:
        return len(self._waiters)

    def set_limit(self, limit: int) -> None:
        self._limit = max(1, limit)
        self._wake()

    async def acquire(self) -> None:
        if self._in_flight < self._limit and not self._waiters:
            self._in_flight += 1
            return
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append(fut)
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()
            else:
                for idx, queued_fut in enumerate(self._waiters):
                    if queued_fut is fut:
                        del self._waiters[idx]
                        break
                self._wake()
            raise

    def release(self) -> None:
        if self._in_flight <= 0:
            raise RuntimeError("ConcurrencyLimiter 释放次数超出获取次数")
        self._in_flight -= 1
        self._wake()

    def _wake(self) -> None:
        while self._waiters and self._in_flight < self._limit:
            fut = self._waiters.popleft()
            if fut.cancelled():
                continue
            self._in_flight += 1
            fut.set_result(None)

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        await self.acquire()
        try:
            yield
        finally:
            self.release()
