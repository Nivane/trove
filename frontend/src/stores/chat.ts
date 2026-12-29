// Chat turn state machine — ports the vanilla handleEvent()/finishTurn()
// logic, including the hard-won batched-done aggregation:
//   - intermediate per-task `done` events only APPEND answer chunks;
//   - only the terminal `done` carrying summary.batched finalizes the turn;
//   - HITL pauses render an actions card; resume continues the same stream.

import { defineStore } from 'pinia'
import { streamSse } from '../api/sse'
import { apiGet, apiPost } from '../api/http'
import { useUiStore } from './ui'
import { t } from '../i18n'
import { notifyError } from '../utils/notify'
import { telemetry, newRequestId } from '../utils/telemetry'
import type {
  DoneSummary,
  ErrorInfo,
  HitlPayload,
  SessionInfo,
  SseEvent,
  StepPayload,
  TaskItem,
} from '../api/types'
import { fmtDateTime } from '../utils/format'

export interface StepCard {
  node: string
  label?: string
  payload: StepPayload
}

/** SSE `step` 事件 → 步骤卡。直播(onEvent)、续跑(resume 回调)与历史恢复
 *  (restoreTurns)共用同一映射 —— 同一段映射此前抄了三份,收敛成一个,
 *  历史轮与直播轮的步骤卡才保证逐字段一致。 */
export function stepCardFromEvent(p: StepPayload): StepCard {
  return { node: p.node ?? p.label ?? 'step', label: p.label, payload: p }
}

/** A node currently in flight (from a `begin` event, not yet resolved by a step). */
export interface LiveStep {
  node: string
  label?: string
  /** Wall clock (Date.now) when the node started running. */
  startedAt: number
  startedSeq: number
}

export interface Turn {
  question: string
  thoughts: string[]
  steps: StepCard[]
  answer: string
  /** 批收尾综合回答(summary.final_response):与逐条子任务答案(answer)分离展示 */
  synthesis?: string
  summary: DoneSummary | null
  status: 'streaming' | 'done' | 'error' | 'hitl'
  error?: string
  /** 结构化错误(summary.error_info):错误卡片渲染这份,而非解析 error 文本。 */
  errorInfo?: ErrorInfo
  hitlBatch?: boolean
  hitlActionsShown?: boolean
  rating?: 1 | -1 | null
  requestId?: string
  /** In-flight nodes (from begin events) — powers the live "analysis now" bar. */
  live?: LiveStep[]
  /** Wall clock when the turn began streaming (live total-elapsed meter). */
  startedAt?: number
  /** 答案落盘的 ISO 时间(live 轮 = 终态时刻;历史轮 = 消息 timestamp)。
   *  缺席 = 拿不到 —— 溯源条省掉时间片段,不拿别的时刻冒名顶替。 */
  at?: string
  /** 历史轮:因上限被截掉、未随历史保存的步数(面板据此标注,
   *  不做静默丢步)。缺席/0 = 没有截断。 */
  stepsTruncated?: number
  /** 历史轮:提问已落盘但没有答案 —— 仍在跑 / 已中断(方案 ⑤)。
   *  渲染为灰字如实标注,不装作正常收官。 */
  unfinished?: boolean
  /** 历史轮:该轮停在 HITL 待确认(末条书签重建);resume 时随
   *  pendingHitl 回传工作流名。 */
  hitlWorkflow?: string
  /** 流式生成的暂定正文(P6 `answer_delta`):done 到达时让位给权威终稿,
   *  错误路径清空 —— 半截文本绝不冒充最终答案。 */
  streamedAnswer?: string
  /** 已消费的最后一条增量序号(单调去重,防乱序/重放重复追加)。 */
  lastDeltaSeq?: number
}

const SESSION_KEY = 'trove_ui_session'
const SESSION_PAGE_SIZE = 20

export const useChatStore = defineStore('chat', {
  state: () => ({
    sessionId: localStorage.getItem(SESSION_KEY) || '',
    sessions: [] as SessionInfo[],
    sessionsLoading: false,
    sessionsOffset: 0,
    sessionsHasMore: true,
    turns: [] as Turn[],
    tasks: [] as TaskItem[],
    batchRunning: false,
    streaming: false,
    pendingHitl: null as null | {
      sessionId: string
      workflow: string
      batch: boolean
      /** 已提交但未成功的审批动作 —— 重试要重发这一次审批,而不是把
       *  「是否执行」的确认当成一句新问题再问一遍。 */
      decision?: 'yes' | 'approve_all' | 'no'
    },
    controller: null as AbortController | null,
  }),
  getters: {
    currentTurn(state): Turn | null {
      return state.turns.length ? state.turns[state.turns.length - 1] : null
    },
  },
  actions: {
    setSessionId(id: string) {
      this.sessionId = id
      localStorage.setItem(SESSION_KEY, id)
    },
    clearSession() {
      this.setSessionId('')
      this.turns = []
      this.tasks = []
    },
    async listSessions() {
      // reset pagination and reload the first page (after create/delete/send)
      this.sessions = []
      this.sessionsOffset = 0
      this.sessionsHasMore = true
      return this.loadMoreSessions()
    },
    async loadMoreSessions() {
      if (this.sessionsLoading || !this.sessionsHasMore) return
      this.sessionsLoading = true
      try {
        const body = await apiGet<{
          sessions: SessionInfo[]
          has_more?: boolean
        }>(`/v1/sessions?limit=${SESSION_PAGE_SIZE}&offset=${this.sessionsOffset}`)
        const page = body.sessions ?? []
        this.sessions.push(...page)
        this.sessionsOffset += page.length
        this.sessionsHasMore = !!body.has_more && page.length > 0
        return page.length
      } finally {
        this.sessionsLoading = false
      }
    },
    async createSession() {
      const body = await apiPost('/v1/sessions', {})
      this.setSessionId(body.session_id)
      await this.loadTasks(body.session_id)
      return body.session_id
    },
    async loadSession(sid: string) {
      this.setSessionId(sid)
      try {
        const body = await apiGet(`/v1/sessions/${sid}`)
        this.turns = restoreTurns(body.messages ?? [])
        // HITL 书签回填(方案 ②):末条消息带未决书签时 restoreTurns 已把该轮
        // 恢复成待确认态 —— 这里把 pending 簿记接回 store,确认卡与既有
        // resume 通道即插即用(零新交互)。换会话必须清掉上一会话的残留。
        const tail = this.turns[this.turns.length - 1]
        this.pendingHitl =
          tail?.status === 'hitl'
            ? {
                sessionId: sid,
                workflow: tail.hitlWorkflow ?? 'reflection',
                batch: !!tail.hitlBatch,
              }
            : null
        // 会话级数据源记忆:服务端消息元数据为准(跨设备一致),
        // 本地按会话存储兜底。
        const ui = useUiStore()
        const ds = lastTurnDatasource(this.turns)
        if (ds && ui.datasourceList.some((d) => d.name === ds)) {
          ui.setDatasource(ds)
          ui.rememberSessionDatasource(sid)
        } else {
          ui.restoreSessionDatasource(sid)
        }
        // 主题域与数据源同口径:服务端消息元数据优先,本地按会话存储兜底。
        // 放在数据源之后 —— setDatasource 会重置主题域,这里把它放回来。
        const tp = lastTurnTopic(this.turns)
        if (tp) {
          ui.setTopic(tp)
          ui.rememberSessionTopic(sid)
        } else {
          ui.restoreSessionTopic(sid)
        }
      } catch {
        this.turns = []
      }
      await this.loadTasks(sid)
    },
    async loadTasks(sid: string) {
      try {
        const body = await apiGet(`/v1/sessions/${sid}/tasks`)
        this.tasks = body.tasks ?? []
      } catch {
        // silently ignore (cross-round restore is best-effort)
      }
    },
    async deleteSession(sid: string) {
      try {
        await fetch(`/v1/sessions/${sid}`, {
          method: 'DELETE',
          headers: this._authHeaders(),
        })
        if (sid === this.sessionId) this.setSessionId('')
        await this.listSessions()
      } catch (e) {
        notifyError(String((e as Error)?.message ?? 'delete failed'))
      }
    },
    async renameSession(sid: string, title: string) {
      try {
        await apiPost(`/v1/sessions/${sid}/title`, { title })
        const row = this.sessions.find((s) => s.session_id === sid)
        if (row) row.title = title
      } catch (e) {
        notifyError(String((e as Error)?.message ?? 'rename failed'))
      }
    },
    /** 置顶/取消置顶。排序在服务端(置顶在前 + updated_at desc):
     *  写成功后重取列表,而不是本地把行挪到顶部 —— 本地挪动只对
     *  「已加载的那一页」成立,翻到第二页就会露馅。 */
    async pinSession(sid: string, pinned: boolean) {
      try {
        await apiPost(`/v1/sessions/${sid}/pin`, { pinned })
        const row = this.sessions.find((s) => s.session_id === sid)
        if (row) row.pinned = pinned
        await this.listSessions()
      } catch (e) {
        notifyError(String((e as Error)?.message ?? 'pin failed'))
      }
    },
    /** 取某会话的整段轮次(导出用):当前会话用内存态,其余只读拉取。
     *  拿不到就如实抛错 —— 导出一份缺轮的文档比报错更糟。 */
    async fetchSessionTurns(sid: string): Promise<Turn[]> {
      if (sid && sid === this.sessionId && this.turns.length) return this.turns
      const body = await apiGet(`/v1/sessions/${sid}`)
      return restoreTurns((body.messages ?? []) as StoredMessage[])
    },
    _authHeaders(): Record<string, string> {
      const token = localStorage.getItem('trove_auth_token')
      return token ? { Authorization: `Bearer ${token}` } : {}
    },

    async send(question: string) {
      this.streaming = true
      this.batchRunning = false
      this.pendingHitl = null
      this.controller = new AbortController()
      const requestId = newRequestId()
      this.turns.push({
        question,
        thoughts: [],
        steps: [],
        answer: '',
        summary: null,
        status: 'streaming',
        requestId,
        live: [],
        startedAt: Date.now(),
      })

      let retried = false
      try {
        for (;;) {
          const ui = useUiStore()
          const body: Record<string, unknown> = {
            question,
            workflow: 'reflection',
          }
          if (ui.datasource) body.datasource = ui.datasource
          // 主题域经 activeTopic 校验后才带上:过期/不属于当前源的值静默退化为「不限定」
          if (ui.activeTopic) body.topic = ui.activeTopic
          if (this.sessionId) body.session_id = this.sessionId

          const resp = await streamSse(
            '/v1/chat',
            body,
            (ev) => this.onEvent(ev),
            this.controller.signal,
          )

          if (resp.status === 404 && this.sessionId && !retried) {
            // stale session on the server → retry once with a fresh one
            retried = true
            this.turns.pop()
            this.setSessionId('')
            await this.createSession()
            // re-instate the turn so the retried stream's events target it
            this.turns.push({
              question,
              thoughts: [],
              steps: [],
              answer: '',
              summary: null,
              status: 'streaming',
              requestId: newRequestId(),
              live: [],
              startedAt: Date.now(),
            })
            continue
          }
          if (!resp.ok) {
            telemetry.error('chat.send', `HTTP ${resp.status}`, {
              requestId,
              error: resp.statusText,
            })
            this._failTurn(`HTTP ${resp.status}`)
            break
          }
          break
        }

        const turn = this.currentTurn
        if (turn && turn.status === 'streaming') {
          // stream closed without a terminal event — guard against a hung turn
          if (!turn.answer && !turn.error) {
            telemetry.error('chat.send', 'stream interrupted', { requestId })
            turn.error = t('streamInterrupted', useUiStore().lang)
            turn.status = 'error'
          } else {
            turn.status = 'done'
            turn.at = new Date().toISOString()
          }
          turn.live = []
        }
      } catch (e) {
        // 断网 / reader 异常:没有终态事件,轮次必须自己落到 error ——
        // 否则 streaming 永远为真,输入框与重试按钮一起失联。
        const err = e as Error
        if (err?.name === 'AbortError') {
          const turn = this.currentTurn
          // stop() 已经把有答案的轮收成 done —— 别用 abort 覆盖它
          if (turn && turn.status === 'streaming') {
            turn.status = 'error'
            turn.error = 'aborted'
            turn.live = []
          }
        } else {
          telemetry.error('chat.send', 'stream failed', {
            requestId,
            error: err?.message,
          })
          this._failTurn(t('streamInterrupted', useUiStore().lang))
        }
      } finally {
        this.streaming = false
        this.batchRunning = false
        this.controller = null
        // 记住本轮实际使用的数据源与主题域,便于切回该会话时恢复
        const ui = useUiStore()
        ui.rememberSessionDatasource(this.sessionId)
        ui.rememberSessionTopic(this.sessionId)
        // 侧栏刷新是 best-effort:它失败不该把一轮已经收尾的问答再变成失败
        await this.listSessions().catch(() => {})
      }
    },

    onEvent(ev: SseEvent) {
      const t = this.currentTurn
      if (!t) return
      switch (ev.type) {
        case 'session': {
          const sid = (ev.data as { session_id?: string }).session_id
          if (sid) this.setSessionId(sid)
          break
        }
        case 'begin': {
          const node = String(ev.data.node ?? '')
          if (!node) break
          if (!t.startedAt) t.startedAt = Date.now()
          t.live = t.live ?? []
          // A repeated begin of the SAME node (backend re-fires for node
          // chains) should not double-count — bump the live marker instead.
          const tail = t.live[t.live.length - 1]
          if (tail && tail.node === node) {
            tail.startedAt = Date.now()
          } else {
            t.live.push({
              node,
              label: ev.data.label as string | undefined,
              startedAt: Date.now(),
              startedSeq: t.live.length + 1,
            })
          }
          break
        }
        case 'thought': {
          const text = String(ev.data.content ?? ev.data.text ?? '')
          if (text.trim()) t.thoughts.push(text)
          break
        }
        case 'step': {
          t.steps.push(stepCardFromEvent(ev.data as StepPayload))
          // A step marks the completion of the current node chain — resolve
          // every pending begin (nested sub-nodes included).
          t.live = []
          break
        }
        case 'task': {
          const task = ev.data as Partial<TaskItem> & { task_id: string }
          const idx = this.tasks.findIndex((x) => x.task_id === task.task_id)
          if (idx >= 0)
            this.tasks[idx] = { ...this.tasks[idx], ...task } as TaskItem
          else this.tasks.push(task as TaskItem)
          this.batchRunning = this.tasks.some(
            (x) => x.status === 'pending' || x.status === 'in_progress',
          )
          break
        }
        case 'hitl': {
          const p = ev.data as HitlPayload
          const total = p.payload?.task_context?.total
          t.status = 'hitl'
          t.hitlBatch = !!total && total > 1
          t.hitlActionsShown = false
          t.live = []
          this.pendingHitl = {
            sessionId: this.sessionId,
            workflow: 'reflection',
            batch: t.hitlBatch,
          }
          break
        }
        case 'answer_delta': {
          // 结论节点流式增量(P6):逐片追加到 answer 即可渐进渲染;
          // 终稿以 done 为准(done 先剥掉暂定后缀,再走原追加逻辑)。
          const chunk = String(ev.data.content ?? '')
          if (!chunk) break
          const seq = Number(ev.data.seq)
          if (Number.isFinite(seq) && seq > 0) {
            if (t.lastDeltaSeq !== undefined && seq <= t.lastDeltaSeq) break
            t.lastDeltaSeq = seq
          }
          t.answer += chunk
          t.streamedAnswer = (t.streamedAnswer ?? '') + chunk
          break
        }
        case 'done': {
          const summary = ev.data.summary as DoneSummary | undefined
          const content = String(ev.data.content ?? '')
          t.live = []
          // 流式暂定正文让位给权威终稿(同一段文字不重复追加;批内多任务
          // 只剥本次任务的暂定后缀,先前任务的答案保留)。
          if (t.streamedAnswer) {
            t.answer = t.answer.slice(
              0,
              Math.max(0, t.answer.length - t.streamedAnswer.length),
            )
            t.streamedAnswer = undefined
            t.lastDeltaSeq = undefined
          }
          if (summary?.batched) {
            // terminal batched done → finalize the whole turn; the synthesis
            // answer is kept separate (rendered above the per-task answers)
            t.summary = summary
            t.synthesis = summary.final_response
            t.status = 'done'
            t.at = new Date().toISOString()
          } else {
            const answerAdd = summary?.final_response || content
            if (answerAdd && !t.answer.includes(answerAdd)) {
              t.answer += (t.answer ? '\n\n' : '') + answerAdd
            }
            if (summary) t.summary = summary
            if (summary?.error_info) t.errorInfo = summary.error_info
            if (summary?.sql && !t.steps.some((s) => s.node === 'gen_sql')) {
              t.steps.push(stepCardFromEvent({ node: 'gen_sql', sql: summary.sql }))
            }
            // Batch in progress → intermediate per-task done; wait for the
            // terminal batched done. Otherwise this is the final answer.
            if (!this.batchRunning) {
              t.status = 'done'
              t.at = new Date().toISOString()
            }
          }
          break
        }
        case 'error': {
          // 原始串照旧留给诊断(telemetry / 反馈上报),呈现一律走 error_info。
          const summary = (ev.data as { summary?: DoneSummary }).summary
          const msg = String(
            ev.data.error ??
              ev.data.message ??
              summary?.error ??
              ev.data.content ??
              '',
          )
          this._failTurn(msg || 'unknown error', summary?.error_info)
          break
        }
        default:
          // legacy flat events (plan/verdict/correction/sql/result) are
          // rendered from `step` events — tolerated and ignored here
          break
      }
    },

    _failTurn(message: string, errorInfo?: ErrorInfo) {
      const t = this.currentTurn
      if (t) {
        // 错误路径不泄漏半截流式正文(暂定文本让位给错误卡)。
        if (t.streamedAnswer) {
          t.answer = t.answer.slice(
            0,
            Math.max(0, t.answer.length - t.streamedAnswer.length),
          )
          t.streamedAnswer = undefined
          t.lastDeltaSeq = undefined
        }
        t.error = message
        if (errorInfo) t.errorInfo = errorInfo
        t.status = 'error'
        t.live = []
      }
    },

    stop() {
      this.controller?.abort()
      const t = this.currentTurn
      if (t && t.status === 'streaming') {
        t.status = t.answer ? 'done' : 'error'
        if (t.answer) t.at = new Date().toISOString()
        t.error = t.answer ? undefined : 'aborted'
        t.live = []
      }
      this.streaming = false
      this.batchRunning = false
    },

    async resume(decision: 'yes' | 'approve_all' | 'no') {
      const hitl = this.pendingHitl
      if (!hitl) return
      // 审批发出去了、结果还没回来:失败时这份待确认(连同选择)要留着,
      // 重试才能重发「这一次审批」,而不是把确认当成一句新问题再问一遍。
      hitl.decision = decision
      const turn = this.currentTurn
      if (turn) {
        turn.status = 'streaming'
        turn.hitlActionsShown = true
      }
      this.streaming = true
      this.controller = new AbortController()
      let received = false
      try {
        const resp = await streamSse(
          `/v1/sessions/${hitl.sessionId}/resume`,
          { decision, workflow: hitl.workflow },
          (ev) => {
            received = true
            const tt = this.currentTurn
            if (!tt) return
            if (ev.type === 'begin') {
              const node = String(ev.data.node ?? '')
              if (!node) return
              if (!tt.startedAt) tt.startedAt = Date.now()
              tt.live = tt.live ?? []
              const tail = tt.live[tt.live.length - 1]
              if (tail && tail.node === node) {
                tail.startedAt = Date.now()
              } else {
                tt.live.push({
                  node,
                  label: ev.data.label as string | undefined,
                  startedAt: Date.now(),
                  startedSeq: tt.live.length + 1,
                })
              }
            } else if (ev.type === 'step') {
              tt.steps.push(stepCardFromEvent(ev.data as StepPayload))
              tt.live = []
            } else if (ev.type === 'task') {
              const task = ev.data as Partial<TaskItem> & { task_id: string }
              const idx = this.tasks.findIndex((x) => x.task_id === task.task_id)
              if (idx >= 0)
                this.tasks[idx] = { ...this.tasks[idx], ...task } as TaskItem
              this.batchRunning = this.tasks.some(
                (x) => x.status === 'pending' || x.status === 'in_progress',
              )
            } else if (ev.type === 'done') {
              const summary = ev.data.summary as DoneSummary | undefined
              const content = String(ev.data.content ?? '')
              tt.live = []
              if (summary?.batched) {
                // terminal batched done → synthesis kept separate from the
                // per-task answer chunks appended below
                tt.summary = summary
                tt.synthesis = summary.final_response
                tt.status = 'done'
                tt.at = new Date().toISOString()
              } else {
                const answerAdd = summary?.final_response || content
                if (answerAdd && !tt.answer.includes(answerAdd)) {
                  tt.answer += (tt.answer ? '\n\n' : '') + answerAdd
                }
                if (summary) tt.summary = summary
                if (summary?.error_info) tt.errorInfo = summary.error_info
              }
            } else if (ev.type === 'error') {
              // 服务端已经接下了这次审批并跑出了失败 —— 审批不再待确认,
              // 重试走「重问」而不是「重发审批」(避免重复执行)。
              this.pendingHitl = null
              const summary = ev.data.summary as DoneSummary | undefined
              this._failTurn(
                String(
                  ev.data.error ??
                    ev.data.message ??
                    summary?.error ??
                    ev.data.content ??
                    'resume failed',
                ),
                summary?.error_info,
              )
            }
          },
          this.controller.signal,
        )
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
        if (this.currentTurn?.status === 'streaming') {
          this.currentTurn.status = 'done'
          this.currentTurn.at = new Date().toISOString()
        }
        this.pendingHitl = null
      } catch (e) {
        const err = e as Error
        if (err?.name === 'AbortError') {
          // 用户主动停下:这一次确认作废,不诱导再点一次
          this.pendingHitl = null
          const tt = this.currentTurn
          if (tt && tt.status === 'streaming') {
            tt.status = 'error'
            tt.error = 'aborted'
            tt.live = []
          }
        } else {
          telemetry.error('chat.resume', 'resume failed', {
            error: err?.message,
          })
          // 已经收到过事件 = 服务端消费了这次审批;没收到 = 请求根本没成功。
          // 只有后者可以原地重试审批。
          if (received) this.pendingHitl = null
          else if (this.pendingHitl) this.pendingHitl.decision = decision
          this._failTurn(
            err?.message?.startsWith('HTTP ')
              ? err.message
              : t('streamInterrupted', useUiStore().lang),
          )
          const tt = this.currentTurn
          if (tt) tt.hitlActionsShown = false
        }
      } finally {
        if (this.currentTurn) this.currentTurn.live = []
        this.streaming = false
        this.batchRunning = false
        this.controller = null
      }
    },

    /** 重试一轮失败:被点的是哪一轮,就重发哪一轮的问题。
     *  HITL 审批失败的那一轮重发审批(见 resume),而不是把「是否执行」
     *  当成新问题再问一遍。 */
    async retry(index?: number) {
      const idx = index ?? this.turns.length - 1
      const t = this.turns[idx]
      if (!t || t.status !== 'error' || !t.question || this.streaming) return
      if (
        idx === this.turns.length - 1 &&
        this.pendingHitl?.decision
      ) {
        await this.resume(this.pendingHitl.decision)
        return
      }
      // 被点的轮及其之后的轮都作废 —— 重跑产生新的后续
      this.turns = this.turns.slice(0, idx)
      this.tasks = []
      await this.send(t.question)
    },

    /** Regenerate the last answer: drop its turn and stream a fresh run. */
    async regenerate() {
      const t = this.currentTurn
      if (!t || !t.question || this.streaming) return
      this.turns = this.turns.slice(0, -1)
      this.tasks = []
      await this.send(t.question)
    },

    /** Edit a past user message and branch from there (ChatGPT-style). */
    async editAndResend(index: number, question: string) {
      const q = question.trim()
      if (!q || this.streaming) return
      if (index < 0 || index >= this.turns.length) return
      this.turns = this.turns.slice(0, index)
      await this.send(q)
    },

    /** 提交评分。返回值 = 是否成功 —— 依据抽屉的回执只报真实去向,
     *  失败就什么都不说,不显示一张"已提交"的假回执。 */
    async rateTurn(index: number, vote: 1 | -1, reason?: string): Promise<boolean> {
      const t = this.turns[index]
      if (!t || !t.question) return false
      const summary = t.summary
      const body: Record<string, unknown> = {
        question: t.question,
        vote,
      }
      // 负评带原因标签:优先 reason,否则回退答案摘要
      if (reason) {
        body.note = reason
      } else if (t.answer) {
        body.note = t.answer.slice(0, 800)
      }
      if (summary?.sql) body.sql_snippet = summary.sql
      if (summary?.run_id) body.run_id = summary.run_id
      try {
        await apiPost('/v1/kb/ratings', body)
        t.rating = vote
        return true
      } catch (e) {
        console.error('rate failed', e)
        return false
      }
    },

    async clearConversation() {
      if (this.sessionId) {
        await fetch(`/v1/sessions/${this.sessionId}/clear`, {
          method: 'POST',
          headers: this._authHeaders(),
        })
      }
      this.turns = []
      this.tasks = []
    },

    async compactConversation() {
      if (!this.sessionId) return
      await fetch(`/v1/sessions/${this.sessionId}/compact`, {
        method: 'POST',
        headers: this._authHeaders(),
      })
    },
  },
})

interface StoredMessage {
  role: string
  content: string
  metadata?: Record<string, unknown>
  /** 消息落盘 ISO 时间(GET /v1/sessions/{id} 一直带着它)。 */
  timestamp?: string
}

/** 最近一个有数据源记录的 turn(会话元数据为准,从尾往前找)。 */
function lastTurnDatasource(turns: Turn[]): string {
  for (let i = turns.length - 1; i >= 0; i--) {
    const ds = turns[i].summary?.datasource
    if (ds) return ds
  }
  return ''
}

/** 最近一个有主题域记录的 turn(与数据源同口径:服务端元数据优先)。 */
function lastTurnTopic(turns: Turn[]): string {
  for (let i = turns.length - 1; i >= 0; i--) {
    const tp = turns[i].summary?.topic
    if (tp) return tp
  }
  return ''
}

/** Rebuild chat turns from GET /v1/sessions/{id} messages.
 *
 * Persisted metadata carries the structured summary (sql / chart /
 * rows_preview ...) written by the backend's _record_exchange; older
 * sessions only have plain text — those fall back to text-only turns.
 *
 * 方案 ①②⑤ 的历史重建:
 *  - ① 步骤历史:metadata.steps(run 期 SSE step 事件的有界前缀)按同一
 *    映射重建步骤卡;steps_truncated > 0 时透出被截步数 —— 面板据此
 *    标注「其后 N 步未随历史保存」,不做静默丢步。
 *  - ② HITL 书签:消息表 append-only、书签无更新通道,失效规则 = 「只认
 *    最后一条」—— 末条 assistant 消息带 pending 书签 → 该轮恢复为待确认
 *    态;书签之后已落答案(恢复成功)→ 视为已完成轮次,书签只是中间站。
 *  - ⑤ 提问起始落盘:末条停在 user 消息 = 该轮问了没答(仍在跑/已中断)
 *    → unfinished 灰字标注。
 */
export function restoreTurns(messages: StoredMessage[]): Turn[] {
  const turns: Turn[] = []
  /** 收到过答案消息(非书签)的轮次 —— 收口时据此标未完成。 */
  const answered = new Set<Turn>()
  for (const m of messages) {
    if (m.role === 'user') {
      turns.push({
        question: m.content,
        thoughts: [],
        steps: [],
        answer: '',
        summary: null,
        status: 'done',
      })
    } else if (m.role === 'assistant' && turns.length) {
      const t = turns[turns.length - 1]
      // 历史轮时间戳还原:消息自带的 timestamp 就是这一轮答案的落盘时刻
      // (此前只读了 metadata,把整条时间线丢了)。缺席就不填 —— 溯源条
      // 省掉时间片段,而不是拿"现在"冒名顶替。
      if (m.timestamp) t.at = m.timestamp
      const meta = m.metadata ?? {}
      // ① 步骤历史。一轮内可能有多条 assistant 消息(② 的中断书签 +
      // 恢复后的答案各带一段步骤),追加为一条时间线。
      const steps = meta.steps as StepPayload[] | undefined
      if (Array.isArray(steps) && steps.length) {
        t.steps.push(...steps.map(stepCardFromEvent))
      }
      const truncated = Number(meta.steps_truncated ?? 0)
      if (truncated > 0) t.stepsTruncated = (t.stepsTruncated ?? 0) + truncated
      // ② 书签消息只是中断现场:内容是本轮确认文案、不是答案 —— 直播路径
      // 里确认文案由 HitlCard 呈现(不进答案气泡),历史路径同样不落。
      if (meta.hitl) continue
      answered.add(t)
      const summary = (meta.summary ?? null) as DoneSummary | null
      if (summary) {
        t.summary = {
          ...summary,
          final_response: summary.final_response || m.content,
        }
        t.answer = summary.final_response || m.content
        if (summary.error_info) t.errorInfo = summary.error_info
      } else {
        t.answer = m.content
      }
    }
  }
  // ⑤ 问了没答的轮次 = 未完成(仍在跑 / 已中断)—— 含「问过、中断、又
  // 在新提问里被丢弃书签」的中间轮:没有答案消息就是没有答案。
  for (const turn of turns) {
    if (!answered.has(turn)) turn.unfinished = true
  }
  // ② 书签只认末条(方案 ②:消息表 append-only,失效规则「最后一条」)——
  // 末条 assistant 消息带 pending 书签 → 该轮是待确认态而非未完成;
  // 书签之后已落答案(恢复成功)→ 上面 answered 已把它算作完成轮。
  const lastMsg = messages[messages.length - 1]
  const tail = turns[turns.length - 1]
  if (lastMsg?.role === 'assistant' && tail) {
    const hitl = (lastMsg.metadata?.hitl ?? null) as {
      status?: string
      workflow?: string
      batch?: boolean
    } | null
    if (hitl?.status === 'pending') {
      tail.status = 'hitl'
      tail.hitlBatch = !!hitl.batch
      tail.hitlWorkflow = String(hitl.workflow || 'reflection')
      tail.hitlActionsShown = false
      tail.unfinished = false
    }
  }
  return turns.filter((t) => t.question || t.answer)
}

// ── 会话导出 Markdown(① 整段会话 → 一个 .md)────────────────────
//
// 纯函数(不碰 DOM):Sidebar 负责取轮次 + blob 下载,这里只把
// 已落盘的 turn 渲染成 Markdown。忠实渲染已定口径:每轮 = 用户问题
// heading + 答案 markdown + 有 SQL 时 ```sql 代码块 + 有分析时证据查询
// 节(补丁 2)+ 可渲染时结果表;图表不随文导出(界面里本来就有,HTML
// 报告另走 session-report.ts)。truncate 是**写明**的截断 ——
// 表格超过上限时 caption 同时给出「导出维度 / 完整维度」,不做静默丢行。

/** 结果表导出上限(超宽/超长只导出前 N,注明完整维度)。 */
export const EXPORT_MAX_ROWS = 50
export const EXPORT_MAX_COLS = 8

/** 分析证据节查询上限(超出写明「已截断 N/M」)。 */
export const EXPORT_MAX_QUERIES = 6

/** 分析证据节文案(补丁 2):答案 markdown 已含归因表/驱动树,本节只补
 *  证据查询 SQL 与降级标注 —— 不做同文重复。 */
export interface SessionAnalysisLabels {
  /** 节标题(「分析证据」)。 */
  title: string
  /** 证据抽屉摘要(「证据」)。 */
  evidence: string
  partial: string
  partialHint: string
  truncated: string
  /** purpose(overall/probe/drilldown/driver_tree)→ 显示名;缺 key 原样透出。 */
  purposes: Record<string, string>
}

/** 导出文档里的小标题/表头文案(由调用方按 ui.lang 从 i18n 取)。 */
export interface SessionExportLabels {
  results: string
  rows: string
  cols: string
  generatedAt: string
  rounds: string
  analysis: SessionAnalysisLabels
}

/** 单元格 → markdown 表格单元:null 空串,| 转义,换行压成 <br>。 */
function mdCell(v: unknown): string {
  if (v === null || v === undefined) return ''
  const s = typeof v === 'object' ? JSON.stringify(v) : String(v)
  return s.replace(/\|/g, '\\|').replace(/\r?\n/g, '<br>')
}

/** 多行问题压成一行(heading 里不能有换行)。 */
function oneLine(s: string): string {
  return s.replace(/\s*\r?\n\s*/g, ' ').trim()
}

/** 一轮的结果表(无列/无行时返回空数组 —— 不渲染空表)。 */
function resultTable(turn: Turn, labels: SessionExportLabels): string[] {
  const summary = turn.summary
  const columns = (summary?.columns ?? []).map((c) => String(c))
  const all = (summary?.rows?.length
    ? summary.rows
    : summary?.rows_preview ?? []) as unknown[][]
  if (!columns.length || !all.length) return []

  const shownCols = columns.slice(0, EXPORT_MAX_COLS)
  const shownRows = all.slice(0, EXPORT_MAX_ROWS)
  const truncated =
    all.length > shownRows.length || columns.length > shownCols.length
  const dims = `${all.length} ${labels.rows} × ${columns.length} ${labels.cols}`
  const shownDims =
    `${shownRows.length} ${labels.rows} × ${shownCols.length} ${labels.cols}`
  const lines = [
    '',
    `### ${labels.results} (${truncated ? `${shownDims} / ${dims}` : dims})`,
    '',
    `| ${shownCols.map((c) => mdCell(c)).join(' | ')} |`,
    `| ${shownCols.map(() => '---').join(' | ')} |`,
  ]
  for (const row of shownRows) {
    lines.push(`| ${shownCols.map((_, j) => mdCell(row[j])).join(' | ')} |`)
  }
  return lines
}

/** 一轮的分析证据节(补丁 2):降级标注 + 证据查询 SQL(上限
 *  EXPORT_MAX_QUERIES,超出写明)。无 analysis / 无证据 → 空数组,
 *  老会话逐项跳过(同①纪律)。 */
function analysisSection(turn: Turn, labels: SessionExportLabels): string[] {
  const a = turn.summary?.analysis
  const al = labels.analysis
  if (!a) return []
  const queries = a.evidence?.queries ?? []
  if (!queries.length && !a.partial) return []
  const lines: string[] = ['', `### ${al.title}`]
  if (a.partial) {
    lines.push('', `> **${al.partial}**: ${al.partialHint}`)
  }
  const shown = queries.slice(0, EXPORT_MAX_QUERIES)
  shown.forEach((ev, i) => {
    const purpose =
      al.purposes[String(ev.purpose ?? '')] ?? String(ev.purpose ?? '')
    const meta = [purpose, ev.period, ev.filter]
      .filter(Boolean)
      .map(String)
      .join(' · ')
    lines.push('', `**${i + 1}. ${meta}**`)
    const sql = (ev.sql ?? '').trim()
    if (sql) lines.push('', '```sql', sql, '```')
  })
  if (queries.length > shown.length) {
    lines.push('', `> ${al.truncated} (${shown.length}/${queries.length})`)
  }
  return lines
}

/** 整段会话 → 一个 Markdown 文档。 */
export function buildSessionMarkdown(
  turns: Turn[],
  opts: {
    title?: string
    sessionId: string
    labels: SessionExportLabels
    now?: Date
  },
): string {
  const { labels } = opts
  const now = opts.now ?? new Date()
  const sid = opts.sessionId || ''
  const head = (opts.title ?? '').trim() || sid.slice(0, 8) || 'session'
  const out = [
    `# ${head}`,
    '',
    `> ${labels.generatedAt}: ${fmtDateTime(now.toISOString())} · ` +
      `${labels.rounds}: ${turns.length} · session:${sid.slice(0, 8)}`,
  ]
  turns.forEach((turn, i) => {
    out.push('', '---', '')
    out.push(`## ${i + 1}. ${oneLine(turn.question || '')}`)
    // 与界面同口径(ChatView 的 `turn.answer || turn.synthesis`):
    // 批收尾轮界面上显示的是逐条子任务答案,synthesis 只在 answer 缺席时兜底
    const answer = (turn.answer || turn.synthesis || '').trim()
    if (answer) out.push('', answer)
    else if (turn.error) out.push('', `> ${oneLine(turn.error)}`)
    const sql = (turn.summary?.sql || '').trim()
    if (sql) out.push('', '```sql', sql, '```')
    out.push(...analysisSection(turn, labels))
    out.push(...resultTable(turn, labels))
  })
  out.push('')
  return out.join('\n')
}

/** 下载文件名基底:`<标题或首问截断>-<YYYYMMDD>`,非法字符清洗
 *  (md 导出与 HTML 报告共用)。 */
export function sessionFileBase(
  title: string | undefined,
  sessionId: string,
  now: Date = new Date(),
): string {
  const raw = (title ?? '').trim() || sessionId.slice(0, 8) || 'session'
  const safe = raw
    // eslint-disable-next-line no-control-regex
    .replace(/[\\/:*?"<>|\u0000-\u001f]+/g, '-')
    .replace(/\s+/g, ' ')
    .replace(/^[.\-\s]+|[.\-\s]+$/g, '')
    .slice(0, 40)
    .trim()
  const d =
    `${now.getFullYear()}` +
    `${String(now.getMonth() + 1).padStart(2, '0')}` +
    `${String(now.getDate()).padStart(2, '0')}`
  return `${safe || sessionId.slice(0, 8) || 'session'}-${d}`
}

/** 下载文件名:`<标题或首问截断>-<YYYYMMDD>.md`,非法字符清洗。 */
export function sessionMarkdownFilename(
  title: string | undefined,
  sessionId: string,
  now: Date = new Date(),
): string {
  return `${sessionFileBase(title, sessionId, now)}.md`
}
