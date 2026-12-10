import json
import os
from typing import Iterator

from app.gpt.gpt_factory import GPTFactory
from app.models.model_config import ModelConfig
from app.services.provider import ProviderService
from app.services.vector_store import get_vector_store
from app.services.chat_tools import TOOLS, execute_tool
from app.utils.logger import get_logger

logger = get_logger(__name__)

# 单条输入/工具结果的长度上限：防止客户端塞超长内容把上下文和账单一起打爆
MAX_QUESTION_CHARS = 4000
MAX_HISTORY_CONTENT_CHARS = 8000
MAX_TOOL_RESULT_CHARS = 20000
# 实际进入上下文的历史条数。routers/chat.py 的 AskRequest.history 上限必须与之一致，
# 否则客户端会白传一大截永远用不上的历史。
MAX_HISTORY_MESSAGES = 20

# 单次 LLM 请求超时。历史实现完全不传，openai SDK 默认 600s；流式场景下上游
# 半开连接会让线程永久挂住，配合无并发上限足以把 Starlette 线程池吃空。
LLM_REQUEST_TIMEOUT = float(os.getenv("CHAT_LLM_TIMEOUT_SECONDS", "120"))

SYSTEM_PROMPT = """你是一个视频笔记问答助手。你拥有以下能力：

1. 系统已自动检索了一些相关内容作为初始参考（见下方）
2. 你可以调用工具主动查询更多信息：
   - lookup_transcript: 查询视频原始转录文本（支持按时间、关键词、位置筛选）
   - get_video_info: 获取视频元信息（标题、作者、简介、标签等）
   - get_note_content: 获取完整笔记内容

--- 初始检索内容 ---
{context}
---

回答要求：
- 如果初始检索内容不足以回答问题，请主动调用工具获取更多信息
- 回答关于视频具体原话、细节时，用 lookup_transcript 查询原文
- 回答关于作者、标题等基本信息时，用 get_video_info 查询
- 请用中文回答，保持简洁准确"""


def _build_context(chunks: list[dict]) -> str:
    """将检索到的片段拼接为上下文文本。"""
    parts = []
    for chunk in chunks:
        meta = chunk.get("metadata", {})
        source_type = meta.get("source_type", "unknown")
        if source_type == "meta":
            label = "[视频信息]"
        elif source_type == "markdown":
            label = f"[笔记 - {meta.get('section_title', '')}]"
        else:
            start = meta.get("start_time", 0)
            end = meta.get("end_time", 0)
            label = f"[转录 - {start:.0f}s~{end:.0f}s]"
        parts.append(f"{label}\n{chunk['text']}")
    return "\n\n".join(parts)


def _build_sources(chunks: list[dict]) -> list[dict]:
    """从检索片段中提取来源信息。"""
    sources = []
    for chunk in chunks:
        meta = chunk.get("metadata", {})
        source = {
            "text": chunk["text"][:200],
            "source_type": meta.get("source_type", "unknown"),
        }
        if meta.get("section_title"):
            source["section_title"] = meta["section_title"]
        if meta.get("start_time") is not None:
            source["start_time"] = meta["start_time"]
        if meta.get("end_time") is not None:
            source["end_time"] = meta["end_time"]
        sources.append(source)
    return sources


def _retrieve(task_id: str, question: str, history: list[dict]) -> tuple[list, list[dict]]:
    """向量检索 + 组消息。只读本地索引，不碰外部厂商。"""
    vector_store = get_vector_store()

    question = (question or "").strip()[:MAX_QUESTION_CHARS]
    if not question:
        raise ValueError("问题不能为空")

    chunks = vector_store.query(task_id, question, n_results=6)
    context = _build_context(chunks) if chunks else "（未检索到相关内容，请使用工具查询）"
    sources = _build_sources(chunks) if chunks else []

    system_msg = SYSTEM_PROMPT.format(context=context)
    messages: list = [{"role": "system", "content": system_msg}]

    for msg in history[-MAX_HISTORY_MESSAGES:]:
        role = msg.get("role")
        # 只接受 user/assistant：任何 system 注入都会覆盖上面的系统提示词
        if role not in ("user", "assistant"):
            continue
        content = str(msg.get("content") or "")[:MAX_HISTORY_CONTENT_CHARS]
        if not content:
            continue
        messages.append({"role": role, "content": content})

    messages.append({"role": "user", "content": question})
    return messages, sources


def _build_gpt(provider_id: str, model_name: str, task_id: str = ""):
    """按供应商配置构造 LLM client。API Key 未配置等问题在这里抛。"""
    provider = ProviderService.get_provider_by_id(provider_id)
    if not provider:
        raise ValueError(f"未找到模型供应商: {provider_id}")

    config = ModelConfig(
        api_key=provider["api_key"],
        base_url=provider["base_url"],
        model_name=model_name,
        provider=provider["type"],
        name=provider["name"],
    )
    gpt = GPTFactory.from_config(config)
    logger.info(f"Chat: task_id={task_id}, model={model_name}")
    return gpt


def _prepare(
    task_id: str,
    question: str,
    history: list[dict],
    provider_id: str,
    model_name: str,
) -> tuple[list, list[dict], object]:
    """检索 + 建 client（非流式路径用）。"""
    messages, sources = _retrieve(task_id, question, history)
    gpt = _build_gpt(provider_id, model_name, task_id)
    return messages, sources, gpt


def _truncate_tool_result(result) -> str:
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    if len(text) > MAX_TOOL_RESULT_CHARS:
        text = text[:MAX_TOOL_RESULT_CHARS] + "\n…（内容过长已截断）"
    return text


def chat(
    task_id: str,
    question: str,
    history: list[dict],
    provider_id: str,
    model_name: str,
) -> dict:
    """RAG + Tool Calling 问答（非流式）。

    保留给扩展 / 脚本等「一次性拿完整答案」的场景；前端走 stream_chat。
    """
    messages, sources, gpt = _prepare(task_id, question, history, provider_id, model_name)

    max_rounds = 3
    for round_i in range(max_rounds):
        response = gpt.client.chat.completions.create(
            model=gpt.model,
            messages=messages,
            tools=TOOLS,
            temperature=0.7,
            timeout=LLM_REQUEST_TIMEOUT,
        )

        msg = response.choices[0].message

        if not msg.tool_calls:
            return {"answer": msg.content or "", "sources": sources}

        messages.append(msg)

        for tool_call in msg.tool_calls:
            fn_name = tool_call.function.name
            try:
                fn_args = json.loads(tool_call.function.arguments)
            except json.JSONDecodeError:
                fn_args = {}

            logger.info(f"Tool call [{round_i+1}/{max_rounds}]: {fn_name}({fn_args})")
            messages.append({
                "role": "tool",
                "tool_call_id": tool_call.id,
                "content": _truncate_tool_result(execute_tool(task_id, fn_name, fn_args)),
            })

    response = gpt.client.chat.completions.create(
        model=gpt.model,
        messages=messages,
        temperature=0.7,
        timeout=LLM_REQUEST_TIMEOUT,
    )
    return {"answer": response.choices[0].message.content or "", "sources": sources}


def stream_chat(
    task_id: str,
    question: str,
    history: list[dict],
    provider_id: str,
    model_name: str,
) -> Iterator[dict]:
    """流式问答：逐 token 产出事件，由 SSE 端点序列化下发。

    事件类型：
      {"type": "sources", "sources": [...]}         引用来源（最先发一次）
      {"type": "delta", "text": "..."}              增量文本
      {"type": "tool", "name": "...", "round": 1}   即将调用工具（前端可显示「正在查询」）
      {"type": "done", "answer": "..."}            结束，answer 为最后一轮完整文本
    """
    # 先检索并立刻把引用来源发出去：client 构造失败（如没填 API Key）时，
    # 前端至少已经拿到 sources，体验上不会「什么都没发生就报错」。
    messages, sources = _retrieve(task_id, question, history)
    yield {"type": "sources", "sources": sources}

    gpt = _build_gpt(provider_id, model_name, task_id)

    max_rounds = 3
    for round_i in range(max_rounds):
        stream = gpt.client.chat.completions.create(
            model=gpt.model,
            messages=messages,
            tools=TOOLS,
            temperature=0.7,
            stream=True,
            timeout=LLM_REQUEST_TIMEOUT,
        )

        content_parts: list[str] = []
        # index -> {id, name, arguments}：流式下 tool_calls 是分片下发的，必须按 index 累积
        tool_calls: dict[int, dict] = {}

        for chunk in stream:
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta

            text = getattr(delta, "content", None)
            if text:
                content_parts.append(text)
                yield {"type": "delta", "text": text}

            for tc in (getattr(delta, "tool_calls", None) or []):
                idx = getattr(tc, "index", 0) or 0
                slot = tool_calls.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                if getattr(tc, "id", None):
                    slot["id"] = tc.id
                fn = getattr(tc, "function", None)
                if fn is not None:
                    if getattr(fn, "name", None):
                        slot["name"] = fn.name
                    if getattr(fn, "arguments", None):
                        slot["arguments"] += fn.arguments

        # 没有工具调用 = 这一轮就是最终回答
        if not tool_calls:
            yield {"type": "done", "answer": "".join(content_parts)}
            return

        ordered = [tool_calls[i] for i in sorted(tool_calls)]
        messages.append({
            "role": "assistant",
            "content": "".join(content_parts) or None,
            "tool_calls": [
                {
                    "id": slot["id"],
                    "type": "function",
                    "function": {"name": slot["name"], "arguments": slot["arguments"] or "{}"},
                }
                for slot in ordered
            ],
        })

        for slot in ordered:
            fn_name = slot["name"]
            yield {"type": "tool", "name": fn_name, "round": round_i + 1}
            try:
                fn_args = json.loads(slot["arguments"]) if slot["arguments"] else {}
            except json.JSONDecodeError:
                fn_args = {}
            logger.info(f"Tool call [{round_i+1}/{max_rounds}]: {fn_name}({fn_args})")
            messages.append({
                "role": "tool",
                "tool_call_id": slot["id"],
                "content": _truncate_tool_result(execute_tool(task_id, fn_name, fn_args)),
            })

    # 超过最大轮次：最后一次不带 tools，保证一定能给出答案
    stream = gpt.client.chat.completions.create(
        model=gpt.model,
        messages=messages,
        temperature=0.7,
        stream=True,
        timeout=LLM_REQUEST_TIMEOUT,
    )
    parts: list[str] = []
    for chunk in stream:
        if not chunk.choices:
            continue
        text = getattr(chunk.choices[0].delta, "content", None)
        if text:
            parts.append(text)
            yield {"type": "delta", "text": text}
    yield {"type": "done", "answer": "".join(parts)}
