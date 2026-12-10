from dataclasses import dataclass
from typing import Callable, List, Optional


@dataclass
class ChunkPayload:
    segments: list
    image_urls: list


class RequestChunker:
    """按字节预算把转写切成多次 LLM 请求。

    历史实现每追加一段就重建整个 batch 的消息并序列化一次（O(n²)），
    一段 1MB / 1500 段的视频光「估算大小」就要序列化几十 MB。这里改成：
      1. 先给每段算一次独立开销（O(n) 次估算）；
      2. 累积时只用加法，不再重建消息；
      3. 对可能超限的 chunk 用精确算法兜底，保证绝不越过 max_bytes。
    """

    # 估算会略微低估（批量序列化有额外分隔符），留 2% 余量给兜底逻辑
    SAFETY_RATIO = 0.98

    def __init__(self, message_builder: Callable, max_bytes: int, size_estimator: Optional[Callable] = None):
        self.message_builder = message_builder
        self.max_bytes = max_bytes
        self.size_estimator = size_estimator

    def estimate(self, messages) -> int:
        if self.size_estimator:
            return self.size_estimator(messages)
        import json
        return len(json.dumps(messages, ensure_ascii=False).encode("utf-8"))

    def _messages_size(self, segments, image_urls, **kwargs) -> int:
        messages = self.message_builder(segments, image_urls, **kwargs)
        return self.estimate(messages)

    def _get_text(self, segment) -> str:
        if isinstance(segment, dict):
            return segment.get("text", "")
        return getattr(segment, "text", "")

    def _make_segment(self, segment, text: str):
        if isinstance(segment, dict):
            new_seg = dict(segment)
            new_seg["text"] = text
            return new_seg
        if hasattr(segment, "__dict__"):
            data = dict(segment.__dict__)
            data["text"] = text
            return type(segment)(**data)
        return type(segment)(segment.start, segment.end, text)

    def _split_segment_to_fit(self, segment, limit: Optional[int] = None, **kwargs):
        text = self._get_text(segment)
        if not text:
            raise ValueError("empty segment cannot be split")
        limit = limit or self.max_bytes
        lo, hi = 1, len(text)
        best = None
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate = self._make_segment(segment, text[:mid])
            size = self._messages_size([candidate], [], **kwargs)
            if size <= limit:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best is None:
            raise ValueError("single segment too large to fit request")
        head = self._make_segment(segment, text[:best])
        tail = self._make_segment(segment, text[best:])
        return head, tail

    def _unit_size(self, segment, base: int, **kwargs) -> int:
        return max(1, self._messages_size([segment], [], **kwargs) - base)

    def _greedy_exact(self, segments: list, **kwargs) -> List[ChunkPayload]:
        """精确贪心：只在估算结果超限时兜底，保证产物一定不越过 max_bytes。"""
        items = list(segments)
        chunks: List[ChunkPayload] = []
        batch: list = []
        idx = 0
        while idx < len(items):
            candidate = batch + [items[idx]]
            if self._messages_size(candidate, [], **kwargs) <= self.max_bytes:
                batch = candidate
                idx += 1
                continue
            if not batch:
                head, tail = self._split_segment_to_fit(items[idx], **kwargs)
                items[idx] = head
                items.insert(idx + 1, tail)
                continue
            chunks.append(ChunkPayload(segments=batch, image_urls=[]))
            batch = []
        if batch:
            chunks.append(ChunkPayload(segments=batch, image_urls=[]))
        return chunks

    def chunk(self, segments: list, image_urls: list, **kwargs) -> List[ChunkPayload]:
        items = list(segments or [])
        image_urls = list(image_urls or [])
        if not items and not image_urls:
            return []

        base = self._messages_size([], [], **kwargs)
        units = [self._unit_size(item, base, **kwargs) for item in items]
        budget = max(1, int(self.max_bytes * self.SAFETY_RATIO))

        chunks: List[ChunkPayload] = []
        batch: list = []
        used = base
        idx = 0
        while idx < len(items):
            size = units[idx]
            # 单段就超预算：二分切成两半再继续（保持顺序）
            if not batch and base + size > budget:
                head, tail = self._split_segment_to_fit(
                    items[idx], limit=max(1, budget - base), **kwargs
                )
                head_size = self._unit_size(head, base, **kwargs)
                # 防呆：切不动就原样收进独立 chunk，绝不允许原地空转
                if head_size >= size:
                    chunks.append(ChunkPayload(segments=[items[idx]], image_urls=[]))
                    idx += 1
                    continue
                items[idx] = head
                items.insert(idx + 1, tail)
                units[idx] = head_size
                units.insert(idx + 1, self._unit_size(tail, base, **kwargs))
                continue
            if batch and used + size > budget:
                chunks.append(ChunkPayload(segments=batch, image_urls=[]))
                batch, used = [], base
                continue
            batch.append(items[idx])
            used += size
            idx += 1

        if batch:
            chunks.append(ChunkPayload(segments=batch, image_urls=[]))

        # 估算可能偏低：逐个精确复核，超限的 chunk 走精确贪心
        verified: List[ChunkPayload] = []
        for chunk in chunks:
            if self._messages_size(chunk.segments, [], **kwargs) > self.max_bytes:
                verified.extend(self._greedy_exact(chunk.segments, **kwargs))
            else:
                verified.append(chunk)
        chunks = verified

        if not image_urls:
            return chunks

        if not chunks:
            chunks = [ChunkPayload(segments=[], image_urls=[])]

        if not items:
            for image in image_urls:
                appended = False
                for chunk in chunks[-1:]:
                    candidate_images = chunk.image_urls + [image]
                    if self._messages_size(chunk.segments, candidate_images, **kwargs) <= self.max_bytes:
                        chunk.image_urls = candidate_images
                        appended = True
                        break

                if appended:
                    continue

                if self._messages_size([], [image], **kwargs) > self.max_bytes:
                    raise ValueError("single image payload exceeds max_bytes")
                chunks.append(ChunkPayload(segments=[], image_urls=[image]))
            return chunks

        chunk_count = len(chunks)
        total_images = len(image_urls)
        for idx, image in enumerate(image_urls):
            preferred_idx = min(chunk_count - 1, (idx * chunk_count) // total_images)
            placed = False

            for chunk_idx in range(preferred_idx, len(chunks)):
                chunk = chunks[chunk_idx]
                candidate_images = chunk.image_urls + [image]
                if self._messages_size(chunk.segments, candidate_images, **kwargs) <= self.max_bytes:
                    chunk.image_urls = candidate_images
                    placed = True
                    break

            if placed:
                continue

            if self._messages_size([], [image], **kwargs) > self.max_bytes:
                raise ValueError("single image payload exceeds max_bytes")
            chunks.append(ChunkPayload(segments=[], image_urls=[image]))

        return chunks

    def group_texts_by_budget(self, texts: List[str], build_messages: Callable, **kwargs) -> List[List[str]]:
        """把若干文本块按预算分组（同样避免每次重建整个分组）。"""
        items = list(texts or [])
        if not items:
            return []

        def _estimate(group):
            try:
                return self.estimate(build_messages(group, [], **kwargs))
            except TypeError:
                return self.estimate(build_messages(group, **kwargs))

        base = _estimate([])
        units = [max(1, _estimate([t]) - base) for t in items]
        # 这里用严格预算（不留余量）：调用方（合并阶段）本身按上限切，少留 2% 会把
        # 恰好填满的文本块拆开，反而多打一次请求。
        budget = self.max_bytes

        groups: List[List[str]] = []
        group: List[str] = []
        used = base
        for text, size in zip(items, units):
            if not group and base + size > budget:
                raise ValueError("single text block exceeds max_bytes")
            if group and used + size > budget:
                groups.append(group)
                group, used = [], base
            group.append(text)
            used += size
        if group:
            groups.append(group)

        # 精确复核，超限分组退回精确贪心
        verified: List[List[str]] = []
        for grp in groups:
            if _estimate(grp) <= self.max_bytes:
                verified.append(grp)
                continue
            sub: List[str] = []
            for text in grp:
                if sub and _estimate(sub + [text]) > self.max_bytes:
                    verified.append(sub)
                    sub = []
                sub.append(text)
            if sub:
                verified.append(sub)
        return verified
