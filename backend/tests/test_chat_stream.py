"""流式问答的事件序列测试。

不依赖真实 LLM：替换 _retrieve / _build_gpt 返回假数据与假 client，验证
  1) 纯文本回答 → sources + 多段 delta + done
  2) 工具调用 → tool 事件 + 工具结果回填后继续第二轮
  3) tool_calls 的 arguments 分片必须按 index 拼完整（最容易写错的地方）
  4) client 构造失败时，sources 必须已经发出（否则前端连引用都看不到）
"""
import json
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from app.services import chat_service


def _chunk(content=None, tool_calls=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, index=0)])


def _tc(index=0, id=None, name=None, arguments=None):
    return SimpleNamespace(
        index=index,
        id=id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


class _FakeCompletions:
    def __init__(self, rounds):
        self._rounds = list(rounds)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return iter(self._rounds.pop(0))


class _FakeClient:
    def __init__(self, rounds):
        self.chat = SimpleNamespace(completions=_FakeCompletions(rounds))


def _fake_gpt(rounds):
    return SimpleNamespace(client=_FakeClient(rounds), model="fake-model")


@contextmanager
def _patched(rounds, tool_result="TOOL_OK", execute_side_effect=None):
    """把 stream_chat 的三处外部依赖一起换掉。"""
    with patch.object(
        chat_service, "_retrieve",
        return_value=([{"role": "user", "content": "q"}], [{"text": "src"}]),
    ), patch.object(chat_service, "_build_gpt", return_value=_fake_gpt(rounds)), patch.object(
        chat_service, "execute_tool",
        side_effect=execute_side_effect, return_value=None if execute_side_effect else tool_result,
    ):
        yield


class ChatStreamTest(unittest.TestCase):
    def test_plain_answer_streams_deltas(self):
        rounds = [[_chunk("你"), _chunk("好"), _chunk("！")]]
        with _patched(rounds):
            events = list(chat_service.stream_chat("t", "q", [], "p", "m"))

        self.assertEqual(events[0], {"type": "sources", "sources": [{"text": "src"}]})
        self.assertEqual([e["text"] for e in events if e["type"] == "delta"], ["你", "好", "！"])
        self.assertEqual(events[-1], {"type": "done", "answer": "你好！"})
        self.assertEqual(len(events), 5)

    def test_tool_call_arguments_are_assembled_from_fragments(self):
        # 第一轮：要调工具，arguments 被切成 3 片；第二轮：给出答案
        round1 = [
            _chunk(tool_calls=[_tc(0, "call_1", "lookup_transcript", '{"que')]),
            _chunk(tool_calls=[_tc(0, None, None, 'ry": "关键')]),
            _chunk(tool_calls=[_tc(0, None, None, '词"}')]),
        ]
        round2 = [_chunk("答案")]
        captured = {}

        def fake_execute(task_id, name, args):
            captured.update({"name": name, "args": args})
            return "TOOL_RESULT"

        with _patched([round1, round2], execute_side_effect=fake_execute):
            events = list(chat_service.stream_chat("t", "q", [], "p", "m"))

        # 分片必须拼成合法 JSON 再解析
        self.assertEqual(captured["name"], "lookup_transcript")
        self.assertEqual(captured["args"], {"query": "关键词"})

        tool_events = [e for e in events if e["type"] == "tool"]
        self.assertEqual(len(tool_events), 1)
        self.assertEqual(tool_events[0]["name"], "lookup_transcript")
        self.assertEqual(events[-1], {"type": "done", "answer": "答案"})

    def test_tool_result_is_truncated(self):
        long_result = "x" * (chat_service.MAX_TOOL_RESULT_CHARS + 100)
        appended = chat_service._truncate_tool_result(long_result)
        self.assertLess(len(appended), len(long_result))
        self.assertTrue(appended.endswith("（内容过长已截断）"))

        # 非字符串结果也要能落成文本
        self.assertEqual(chat_service._truncate_tool_result({"a": 1}), '{"a": 1}')

    def test_max_rounds_falls_back_without_tools(self):
        def tool_round():
            return [_chunk(tool_calls=[_tc(0, "c1", "lookup_transcript", "{}")])]

        rounds = [tool_round(), tool_round(), tool_round(), [_chunk("兜底")]]
        with _patched(rounds, tool_result="r"):
            events = list(chat_service.stream_chat("t", "q", [], "p", "m"))

        self.assertEqual(events[-1], {"type": "done", "answer": "兜底"})
        # 三轮工具调用都产生了 tool 事件
        self.assertEqual(len([e for e in events if e["type"] == "tool"]), 3)

    def test_sources_emitted_before_client_error(self):
        """LLM client 建不起来（如没填 API Key）时，sources 应该已经发出去了。"""
        def boom(*a, **k):
            raise ValueError("模型供应商的 API Key 未配置")

        events = []
        with patch.object(
            chat_service, "_retrieve",
            return_value=([{"role": "user", "content": "q"}], [{"text": "src"}]),
        ), patch.object(chat_service, "_build_gpt", side_effect=boom):
            try:
                for event in chat_service.stream_chat("t", "q", [], "p", "m"):
                    events.append(event)
            except ValueError:
                pass

        self.assertEqual(events, [{"type": "sources", "sources": [{"text": "src"}]}])


class ChatStreamSSETest(unittest.TestCase):
    def test_sse_frames_are_parseable(self):
        """路由层把事件序列化成 data: {...}\\n\\n，前端按 \\n\\n 切分即可。"""
        from app.routers.chat import _sse

        frame = _sse({"type": "delta", "text": "你好"})
        self.assertTrue(frame.startswith("data: "))
        self.assertTrue(frame.endswith("\n\n"))
        payload = json.loads(frame[len("data: "):].strip())
        self.assertEqual(payload, {"type": "delta", "text": "你好"})

    def test_endpoint_streams_without_buffering(self):
        """端点必须回 text/event-stream 且告诉 nginx 别缓冲，否则前端会一次性收到全部内容。"""
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app.routers import chat as chat_router

        app = FastAPI()
        app.include_router(chat_router.router)

        fake_events = [
            {"type": "sources", "sources": []},
            {"type": "delta", "text": "你"},
            {"type": "delta", "text": "好"},
            {"type": "done", "answer": "你好"},
        ]

        with patch.object(chat_router, "chat_service_stream", return_value=iter(fake_events)):
            with TestClient(app) as client:
                res = client.post("/chat/ask/stream", json={
                    "task_id": "11111111-1111-1111-1111-111111111111",
                    "question": "问点什么",
                    "history": [],
                    "provider_id": "openai",
                    "model_name": "gpt-4o-mini",
                })

        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.headers["content-type"].startswith("text/event-stream"))
        self.assertEqual(res.headers.get("x-accel-buffering"), "no")

        frames = [f for f in res.text.split("\n\n") if f.strip()]
        payloads = [json.loads(f[len("data: "):]) for f in frames]
        self.assertEqual([p["type"] for p in payloads], ["sources", "delta", "delta", "done"])
        self.assertEqual(payloads[-1]["answer"], "你好")


if __name__ == "__main__":
    unittest.main()
