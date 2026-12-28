"""Run-level token delta channel (P6 token 流式输出).

结论节点在流式生成答案正文时把增量分片按 ``run_id`` 发布到进程内通道;
会话层在发起图执行前打开通道、并发消费增量并转成 SSE 事件。没有消费者
打开通道时 ``publish_run_delta`` 是 no-op(普通非流式调用 / 测试零副作用)。

设计约束:
- **有界**:每个订阅者一个容量 ``max_buffer`` 的队列,满了丢最旧的一条并
  累加 ``dropped`` —— 展示用增量丢一两条可接受(最终 ``done`` 正文才是权威),
  但不能让慢消费者把内存撑爆或阻断生成节点。
- **只在事件循环内使用**:注册表是进程级 dict,键为 ``run_id``;打开/关闭
  由会话层成对调用,异常路径必须 ``close_run_channel`` 清掉登记。
- ``seq`` 由通道单调递增,供消费方去重/排序(与 SSE 序号解耦)。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

#: 每个订阅者队列的默认容量。
MAX_CHANNEL_BUFFER = 256


@dataclass(frozen=True)
class DeltaEvent:
    """一条带序号的增量分片。"""

    seq: int
    text: str


def _offer(queue: asyncio.Queue[DeltaEvent | None], item: DeltaEvent | None) -> bool:
    """非阻塞投递;队列满时丢弃最旧一条腾位。返回是否发生了丢弃。"""
    dropped = False
    if queue.full():
        try:
            queue.get_nowait()
            dropped = True
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        dropped = True
    return dropped


class RunDeltaChannel:
    """单个 run 的增量分片扇出通道。"""

    def __init__(self, run_id: str, *, max_buffer: int = MAX_CHANNEL_BUFFER) -> None:
        self.run_id = run_id
        self._max_buffer = max(1, int(max_buffer))
        self._seq = 0
        self._subscribers: list[asyncio.Queue[DeltaEvent | None]] = []
        self._closed = False
        self.dropped = 0

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def last_seq(self) -> int:
        return self._seq

    def subscribe(self) -> asyncio.Queue[DeltaEvent | None]:
        """订阅增量;队列收到 ``None`` 表示通道已关闭(流结束)。"""
        queue: asyncio.Queue[DeltaEvent | None] = asyncio.Queue(
            maxsize=self._max_buffer,
        )
        if self._closed:
            queue.put_nowait(None)
        else:
            self._subscribers.append(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[DeltaEvent | None]) -> None:
        try:
            self._subscribers.remove(queue)
        except ValueError:
            pass

    def publish(self, text: str) -> DeltaEvent | None:
        """发布一条增量;通道已关或空文本返回 None。"""
        if self._closed or not text:
            return None
        self._seq += 1
        event = DeltaEvent(seq=self._seq, text=text)
        for queue in list(self._subscribers):
            if _offer(queue, event):
                self.dropped += 1
        return event

    def close(self) -> None:
        """关闭通道:向所有订阅者投递结束哨兵并清空订阅表(幂等)。"""
        if self._closed:
            return
        self._closed = True
        for queue in list(self._subscribers):
            _offer(queue, None)
        self._subscribers.clear()


_CHANNELS: dict[str, RunDeltaChannel] = {}


def open_run_channel(
    run_id: str, *, max_buffer: int = MAX_CHANNEL_BUFFER,
) -> RunDeltaChannel:
    """为 run 打开(或替换)通道;空 run_id 返回未登记的新通道。"""
    channel = RunDeltaChannel(run_id, max_buffer=max_buffer)
    if run_id:
        _CHANNELS[run_id] = channel
    return channel


def get_run_channel(run_id: str) -> RunDeltaChannel | None:
    if not run_id:
        return None
    return _CHANNELS.get(run_id)


def close_run_channel(run_id: str) -> None:
    """关闭并注销 run 的通道(幂等;未打开时 no-op)。"""
    channel = _CHANNELS.pop(run_id, None) if run_id else None
    if channel is not None:
        channel.close()


def publish_run_delta(run_id: str, text: str) -> DeltaEvent | None:
    """把一条增量发布到 run 的通道;未打开时 no-op 返回 None。"""
    channel = get_run_channel(run_id)
    if channel is None:
        return None
    return channel.publish(text)
