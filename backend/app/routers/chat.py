import json
import os
import threading
import time
from collections import OrderedDict
from typing import Optional

from fastapi import APIRouter, BackgroundTasks
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator

from app.services.chat_service import MAX_HISTORY_MESSAGES
from app.services.chat_service import chat as chat_service
from app.services.chat_service import stream_chat as chat_service_stream
from app.services.vector_store import get_vector_store
from app.utils.logger import get_logger
from app.utils.response import ResponseWrapper as R
from app.utils.security import is_safe_task_id, public_error

logger = get_logger(__name__)

router = APIRouter()

# 索引状态追踪: task_id -> (status, updated_at)。
# 用有界 + TTL 的字典，避免长期运行后无限增长（历史实现是裸 dict）。
_INDEX_STATUS_MAX = 512
_INDEX_STATUS_TTL = 3600.0
_index_status: "OrderedDict[str, tuple[str, float]]" = OrderedDict()
_index_status_lock = threading.Lock()

# 并发问答上限。
# ask/stream 是同步端点，跑在 Starlette 的线程池里（默认 40 线程），而 LLM 流式
# 响应在上游挂住时会永久占住一个线程。历史实现没有任何上限：40 个挂起的流就能
# 把线程池吃空，导致 /task_status 等所有同步接口一起死。
_CHAT_MAX_CONCURRENCY = max(1, int(os.getenv("CHAT_MAX_CONCURRENCY", "8")))
_chat_slots = threading.BoundedSemaphore(_CHAT_MAX_CONCURRENCY)
# 单次问答（含多轮工具调用）的墙钟上限，防止上游不返回时永久占用线程。
CHAT_TIMEOUT_SECONDS = float(os.getenv("CHAT_TIMEOUT_SECONDS", "300"))

VALID_HISTORY_ROLES = frozenset({"user", "assistant"})


def _set_index_status(task_id: str, status: str) -> None:
    now = time.time()
    with _index_status_lock:
        _index_status[task_id] = (status, now)
        _index_status.move_to_end(task_id)
        while len(_index_status) > _INDEX_STATUS_MAX:
            _index_status.popitem(last=False)


def _get_index_status(task_id: str) -> Optional[str]:
    with _index_status_lock:
        entry = _index_status.get(task_id)
        if not entry:
            return None
        status, updated_at = entry
        if time.time() - updated_at > _INDEX_STATUS_TTL:
            _index_status.pop(task_id, None)
            return None
        return status


class IndexRequest(BaseModel):
    task_id: str = Field(max_length=64)


class ChatMessage(BaseModel):
    role: str = Field(max_length=32)
    content: str = Field(max_length=8000)

    @field_validator("role")
    def validate_role(cls, v):
        # 只允许 user/assistant：客户端塞 system 角色等于绕过系统提示词
        if v not in VALID_HISTORY_ROLES:
            raise ValueError("非法的消息角色")
        return v


class AskRequest(BaseModel):
    task_id: str = Field(max_length=64)
    question: str = Field(max_length=4000)
    # 与 chat_service._retrieve 实际消费的条数保持一致（直接引用常量，避免两处漂移）。
    # 历史实现这里是 50，但服务端只取最后 20 条 —— 客户端每次白传 30 条历史，
    # 既浪费带宽也让人误以为 50 条都进了上下文。
    history: list[ChatMessage] = Field(default_factory=list, max_length=MAX_HISTORY_MESSAGES)
    provider_id: str = Field(max_length=200)
    model_name: str = Field(max_length=200)


def _do_index(task_id: str):
    """后台执行索引任务。"""
    try:
        _set_index_status(task_id, "indexing")
        get_vector_store().index_task(task_id)
        _set_index_status(task_id, "indexed")
        logger.info(f"索引完成: {task_id}")
    except Exception as e:
        _set_index_status(task_id, "failed")
        logger.error(f"索引失败: {task_id}, {e}")


@router.post("/chat/index")
def index_task(data: IndexRequest, background_tasks: BackgroundTasks):
    """触发后台索引，立即返回。"""
    if not is_safe_task_id(data.task_id):
        return R.error(msg="task_id 非法", code=400)

    if _get_index_status(data.task_id) == "indexing":
        return R.success(msg="正在索引中")

    # 如果已经索引过，直接返回
    if get_vector_store().is_indexed(data.task_id):
        _set_index_status(data.task_id, "indexed")
        return R.success(msg="已完成索引")

    _set_index_status(data.task_id, "indexing")
    background_tasks.add_task(_do_index, data.task_id)
    return R.success(msg="开始索引")


@router.get("/chat/status")
def chat_status(task_id: str):
    """返回索引状态：idle / indexing / indexed / failed。"""
    try:
        if not is_safe_task_id(task_id):
            return R.error(msg="task_id 非法", code=400)

        status = _get_index_status(task_id)
        if status:
            return R.success(data={"status": status, "indexed": status == "indexed"})

        # 内存没有记录，检查持久化
        indexed = get_vector_store().is_indexed(task_id)
        if indexed:
            _set_index_status(task_id, "indexed")
        return R.success(data={"status": "indexed" if indexed else "idle", "indexed": indexed})
    except Exception as e:
        logger.error(f"查询索引状态失败: {e}")
        return R.success(data={"status": "idle", "indexed": False})


def _sse(payload: dict) -> str:
    """SSE 帧：data 一行 JSON + 空行分隔。"""
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@router.post("/chat/ask/stream")
def ask_question_stream(data: AskRequest):
    """流式问答（SSE）。

    与非流式 /chat/ask 走同一套检索 + 工具调用逻辑，只是把最终回答改成逐 token 下发，
    并额外推送 tool 事件，让前端能显示「正在查询原文」。

    注意：StreamingResponse 直接消费同步生成器，Starlette 会放到线程池里迭代，
    不会阻塞事件循环（openai SDK 是同步的，这一点很关键）。
    代价是每个挂起的流都会占住一个线程池线程，所以这里用信号量限流。
    """
    if not is_safe_task_id(data.task_id):
        return R.error(msg="task_id 非法", code=400)

    if not _chat_slots.acquire(blocking=False):
        logger.warning("问答并发已满（上限 %d），拒绝新的流式请求", _CHAT_MAX_CONCURRENCY)
        return R.error(
            msg=f"当前问答请求过多（上限 {_CHAT_MAX_CONCURRENCY}），请稍后再试",
            code=429,
        )

    history = [{"role": m.role, "content": m.content} for m in data.history]
    deadline = time.monotonic() + CHAT_TIMEOUT_SECONDS

    def event_gen():
        try:
            for event in chat_service_stream(
                task_id=data.task_id,
                question=data.question,
                history=history,
                provider_id=data.provider_id,
                model_name=data.model_name,
            ):
                if time.monotonic() > deadline:
                    logger.warning("问答超时（%ss），中断流: task_id=%s", CHAT_TIMEOUT_SECONDS, data.task_id)
                    yield _sse({"type": "error", "message": "问答超时，请重试"})
                    return
                yield _sse(event)
        except ValueError as e:
            yield _sse({"type": "error", "message": str(e)})
        except Exception as e:
            logger.error(f"Chat 流式问答失败: {e}", exc_info=True)
            yield _sse({"type": "error", "message": f"问答失败: {public_error(e)}"})
        finally:
            # 无论正常结束、异常还是客户端断开，都必须归还并发名额
            _chat_slots.release()

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            # no-transform 防止中间层压缩/缓冲把流切碎；X-Accel-Buffering 让 nginx 不攒包
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/chat/ask")
def ask_question(data: AskRequest):
    """基于笔记内容的 RAG 问答。"""
    if not is_safe_task_id(data.task_id):
        return R.error(msg="task_id 非法", code=400)

    if not _chat_slots.acquire(blocking=False):
        logger.warning("问答并发已满（上限 %d），拒绝新的请求", _CHAT_MAX_CONCURRENCY)
        return R.error(
            msg=f"当前问答请求过多（上限 {_CHAT_MAX_CONCURRENCY}），请稍后再试",
            code=429,
        )

    try:
        history = [{"role": m.role, "content": m.content} for m in data.history]
        result = chat_service(
            task_id=data.task_id,
            question=data.question,
            history=history,
            provider_id=data.provider_id,
            model_name=data.model_name,
        )
        return R.success(data=result)
    except ValueError as e:
        return R.error(msg=str(e))
    except Exception as e:
        logger.error(f"Chat 问答失败: {e}", exc_info=True)
        return R.error(msg=f"问答失败: {public_error(e)}")
    finally:
        _chat_slots.release()
