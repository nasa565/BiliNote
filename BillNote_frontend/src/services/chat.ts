import request from '@/utils/request'

export interface ChatMessage {
  role: 'user' | 'assistant'
  content: string
}

export interface ChatSource {
  text: string
  source_type: 'markdown' | 'transcript'
  section_title?: string
  start_time?: number
  end_time?: number
}

export interface AskResponse {
  answer: string
  sources: ChatSource[]
}

export type IndexStatus = 'idle' | 'indexing' | 'indexed' | 'failed'

export interface ChatStatusResponse {
  indexed: boolean
  status: IndexStatus
}

export const indexTask = async (taskId: string): Promise<void> => {
  // 首次索引会加载本地 embedding 模型（进程内一次性初始化），10s 容易踩线
  return await request.post('/chat/index', { task_id: taskId }, { timeout: 30_000 })
}

export const askQuestion = async (data: {
  task_id: string
  question: string
  history: ChatMessage[]
  provider_id: string
  model_name: string
}): Promise<AskResponse> => {
  // RAG 检索 + 多轮工具调用 + 慢模型，两分钟比一分钟更贴合真实情况
  return await request.post('/chat/ask', data, { timeout: 120_000 })
}

export const getChatStatus = async (taskId: string): Promise<ChatStatusResponse> => {
  return await request.get(`/chat/status?task_id=${taskId}`)
}

/* ---------------- 流式问答（SSE） ---------------- */

const API_BASE = ((import.meta.env.VITE_API_BASE_URL as string | undefined) || '/api').replace(/\/$/, '')

function streamAuthHeader(): Record<string, string> {
  const token =
    (typeof localStorage !== 'undefined' && localStorage.getItem('bilinote_backend_token')) ||
    (import.meta.env.VITE_BACKEND_TOKEN as string | undefined)
  return token ? { 'X-Bili-Token': token } : {}
}

export interface AskStreamHandlers {
  /** 检索到的引用来源，最先回调一次 */
  onSources?: (sources: ChatSource[]) => void
  /** 增量文本 */
  onDelta?: (text: string) => void
  /** 模型即将调用工具（可用于显示「正在查询原文…」） */
  onTool?: (name: string, round: number) => void
  signal?: AbortSignal
}

/**
 * 流式提问。返回完整回答文本（= 所有 delta 拼接，或 done 事件里的兜底文本）。
 *
 * 用 fetch + ReadableStream 而不是 EventSource：EventSource 只支持 GET，带不了 JSON body。
 */
export async function askQuestionStream(
  payload: {
    task_id: string
    question: string
    history: ChatMessage[]
    provider_id: string
    model_name: string
  },
  handlers: AskStreamHandlers = {},
): Promise<string> {
  const res = await fetch(`${API_BASE}/chat/ask/stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...streamAuthHeader() },
    body: JSON.stringify(payload),
    signal: handlers.signal,
  })

  // task_id 非法这类情况会在开流前直接返回 HTTP 200 + JSON 包（不是 SSE），
  // 只判断 res.ok 会把错误体当流去解析，最后显示成「模型没有返回内容」。
  const contentType = res.headers.get('content-type') || ''
  if (!res.ok || !res.body || !contentType.includes('text/event-stream')) {
    let msg = `问答请求失败 (${res.status})`
    try {
      const body = await res.json()
      msg = body?.msg || msg
    } catch {
      /* 非 JSON，保留默认文案 */
    }
    throw new Error(msg)
  }

  const reader = res.body.getReader()
  const decoder = new TextDecoder('utf-8')
  let buffer = ''
  let answer = ''

  try {
    for (;;) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })

      // SSE 以空行分帧；一次 read 可能带来半帧或多帧
      let sep = buffer.indexOf('\n\n')
      while (sep !== -1) {
        const rawFrame = buffer.slice(0, sep)
        buffer = buffer.slice(sep + 2)

        for (const line of rawFrame.split('\n')) {
          if (!line.startsWith('data:')) continue
          const data = line.slice(5).trim()
          if (!data) continue

          let evt: any
          try {
            evt = JSON.parse(data)
          } catch {
            continue
          }

          switch (evt.type) {
            case 'sources':
              handlers.onSources?.(evt.sources || [])
              break
            case 'delta': {
              const text = evt.text || ''
              answer += text
              if (text) handlers.onDelta?.(text)
              break
            }
            case 'tool':
              handlers.onTool?.(evt.name || '', evt.round || 1)
              break
            case 'done':
              // 只有没收到任何 delta（例如被中间层丢弃）时才退回 done.answer
              if (!answer && evt.answer) answer = evt.answer
              break
            case 'error':
              throw new Error(evt.message || '问答失败')
            default:
              break
          }
        }

        sep = buffer.indexOf('\n\n')
      }
    }
  } finally {
    // 提前 return（error/abort）时把连接释放掉，否则 reader 会一直占着 socket
    reader.cancel().catch(() => {})
  }

  return answer
}
