/**
 * Outbound notifications.
 *
 * The Host emits `session/event` after every committed durable event, so this
 * listener must stay cheap: it folds only the three event types a turn summary
 * needs and does everything else on `turn/end`.
 *
 * Rules:
 *   - subagent children are skipped (their parent reports the outcome);
 *   - a turn the plugin started from Feishu is answered by the inbound path,
 *     not by the generic notice, so it is suppressed once;
 *   - cancelled turns are silent; completed / failed / max-tokens announce.
 */
import { addReaction, deleteMessage, getTenantToken, removeReaction, sendCard, sendText, updateCard } from './feishu.js'
import { buildContentCards } from './markdown.js'
import { rememberMessageSession } from './message-map.js'

const MAX_BODY_CHARS = 1200

function sessionLabel(session) {
  const cwd = session?.header?.cwd || ''
  const base = cwd.split('/').filter(Boolean).pop() || 'session'
  const id = String(session?.id || '').replace(/^session-/, '')
  return `${base} · ${id.slice(0, 8)}`
}

function assistantText(message) {
  const content = message?.content
  if (!Array.isArray(content)) return ''
  return content
    .filter((block) => block && block.type === 'text' && typeof block.text === 'string')
    .map((block) => block.text)
    .join('\n')
    .trim()
}

function truncate(text, limit = MAX_BODY_CHARS) {
  if (!text) return ''
  if (text.length <= limit) return text
  return `${text.slice(0, limit)}\n…（已截断，共 ${text.length} 字）`
}

function reasonLine(reason) {
  if (!reason || typeof reason !== 'object') return ''
  if (reason.kind === 'error') return `结束原因：出错（${reason.error?.message || reason.error?.code || '未知错误'}）`
  if (reason.kind === 'max-tokens') return '结束原因：达到 max-tokens 上限'
  return ''
}

function formatDuration(ms) {
  if (!Number.isFinite(ms) || ms <= 0) return ''
  const seconds = Math.round(ms / 1000)
  if (seconds < 60) return `${seconds} 秒`
  const minutes = Math.floor(seconds / 60)
  const rest = seconds % 60
  return rest === 0 ? `${minutes} 分钟` : `${minutes} 分 ${rest} 秒`
}

/**
 * Compose the text of one turn notice. Pure, so it is unit-testable without a
 * connection.
 * @param input.session - the session that ended a turn.
 * @param input.reason - the durable `turn/end` reason.
 * @param input.text - the last assistant text of the turn.
 * @param input.durationMs - wall clock time from turn start to end.
 * @returns the message body sent to Feishu.
 */
export function turnNotice({ session, reason, text, durationMs, label }) {
  const kind = reason?.kind
  const duration = Number.isFinite(durationMs) && durationMs > 0 ? formatDuration(durationMs) : ''
  const meta = [duration ? `**用时**：${duration}` : '', reasonLine(reason)].filter((line) => line !== '')
  return {
    title: kind === 'completed' ? '✅ DSH 任务完成' : '⚠️ DSH 任务结束',
    template: kind === 'completed' ? 'green' : 'red',
    subtitle: label || sessionLabel(session),
    // The whole answer goes out; the card builder paginates it, never cuts it.
    markdown: `${meta.length > 0 ? `${meta.join('\n')}\n\n---\n\n` : ''}${text || '（这一轮没有文本输出）'}`,
    note: '',
  }
}

/**
 * Compose the answer posted back into the Feishu chat that asked. Unlike the
 * generic notice this carries no "task finished" header: the chat is mid
 * conversation, so the body is the answer plus one metadata line.
 */
export function replyNotice({ text, durationMs, reason, label }) {
  // The session label rides the card subtitle, so the footer only carries facts.
  const meta = []
  if (Number.isFinite(durationMs) && durationMs > 0) meta.push(formatDuration(durationMs))
  if (reason?.kind === 'error') meta.push(`出错：${reason.error?.message || '未知错误'}`)
  if (reason?.kind === 'max-tokens') meta.push('达到 max-tokens 上限')
  return {
    title: '💬 DSH 回复',
    template: reason?.kind === 'error' ? 'red' : 'blue',
    subtitle: label,
    markdown: text || '（这一轮没有文本输出）',
    note: meta.join(' · '),
  }
}

/**
 * Create the notifier bound to this plugin activation.
 * @param options.readState - resolves the current connection state.
 * @param options.log - diagnostic sink.
 */
export function createNotifier({ readState, log, trace, takeReply, takeTyping, peekReply, describe }) {
  /** sessionId → the last assistant text of the open turn. */
  const lastText = new Map()
  /** sessionId → turn start timestamp (ms). */
  const turnStart = new Map()
  /** sessionId → how many upcoming turn ends to keep quiet. */
  const suppressed = new Map()

  /** Mark the next turn end of a session as answered elsewhere. */
  function suppressNext(sessionId) {
    const key = String(sessionId)
    suppressed.set(key, (suppressed.get(key) || 0) + 1)
  }

  async function deliver(notice, override, sessionId) {
    const state = await readState()
    if (!state.appId || !state.appSecret) return trace?.('deliver-skip', { reason: 'not-configured' })
    if (!override?.chatId && !state.notify?.turnEnd) return trace?.('deliver-skip', { reason: 'notify-off' })
    const target = override?.chatId
      ? { id: override.chatId, type: 'chat_id' }
      : state.homeChatId
        ? { id: state.homeChatId, type: 'chat_id' }
        : state.ownerOpenId || state.allowedOpenIds[0]
          ? { id: state.ownerOpenId || state.allowedOpenIds[0], type: 'open_id' }
          : null
    if (!target) return trace?.('deliver-skip', { reason: 'no-target' })

    const cards = buildContentCards({
      title: notice.title,
      template: notice.template,
      subtitle: notice.subtitle,
      markdown: notice.markdown,
      note: notice.note,
    })
    const token = await getTenantToken(state.appId, state.appSecret, state.domain)
    const sidForMap = String(sessionId || override?.sessionId || '')
    const rememberSent = async (sent) => {
      if (!sidForMap || !sent?.messageId) return
      try {
        await rememberMessageSession(sent.messageId, sidForMap, target.id, 'outbound')
      } catch {
        // best-effort: reply routing must never break message delivery
      }
    }
    trace?.('deliver-send', { to: target.type, id: target.id.slice(0, 8), parts: cards.length, chars: notice.markdown.length })
    try {
      try {
        for (const card of cards) {
          const sent = await sendCard(state, { receiveId: target.id, receiveIdType: target.type }, card)
          await rememberSent(sent)
          trace?.('deliver-ok', { messageId: sent?.messageId || '' })
        }
        return
      } catch (error) {
        // The native `table` element is Card 2.0-only; an older app/client may
        // refuse the whole card. Rebuild with markdown tables before falling back
        // to plain text.
        trace?.('deliver-native-table-failed', { message: String((error && error.message) || error) })
        const legacy = buildContentCards({
          title: notice.title,
          template: notice.template,
          subtitle: notice.subtitle,
          markdown: notice.markdown,
          note: notice.note,
          tableMode: 'markdown',
        })
        for (const card of legacy) {
          const sent = await sendCard(state, { receiveId: target.id, receiveIdType: target.type }, card)
          await rememberSent(sent)
          trace?.('deliver-ok-markdown-table', { messageId: sent?.messageId || '' })
        }
        return
      }
    } catch (error) {
      // A refused card (app version, missing scope) must not swallow the answer.
      trace?.('deliver-card-failed', { message: String((error && error.message) || error) })
      const text = [notice.title, '', truncate(notice.markdown, 1500), notice.note].filter(Boolean).join('\n')
      const sent = await sendText(token, state.domain, { receiveId: target.id, receiveIdType: target.type, text })
      await rememberSent(sent)
      trace?.('deliver-fallback-ok', { messageId: sent.messageId })
    }
  }

  /**
   * Drop the progress reaction and, when the turn failed, leave a failure mark
   * where the typing badge was.
   */
  async function clearTyping(standing, failed) {
    const state = await readState()
    if (!state.appId || !state.appSecret) return
    const token = await getTenantToken(state.appId, state.appSecret, state.domain)
    const removed = await removeReaction(token, state.domain, standing.messageId, standing.reactionId)
    if (!removed?.ok) {
      trace?.('typing-clear-failed', { error: String(removed?.error || 'unknown') })
      return
    }
    if (failed) await addReaction(token, state.domain, standing.messageId, 'CrossMark')
  }

  /** Feed one committed session event. Never throws into the session loop. */
  function onSessionEvent(session, event) {
    try {
      if (!event || !session) return
      const sessionId = String(session.id)
      if (event.type === 'turn/start' || event.type === 'turn/end') trace?.('event', { type: event.type, session: sessionId.slice(0, 12), reason: event.data?.reason?.kind })
      if (session.header?.origin === 'subagent') return
      // [本地补丁] 飞书入站轮的实时进度卡：一轮一张，原地更新；turn/end 时撤回，只保留最终 DSH 回复。
      try {
        void onProgress(session, event).catch((error) => trace?.('progress-failed', { error: String((error && error.message) || error) }))
      } catch { /* progress must never break notices */ }

      if (event.type === 'turn/start') {
        turnStart.set(sessionId, Date.now())
        lastText.delete(sessionId)
        return
      }

      if (event.type === 'assistant/message') {
        const text = assistantText(event.data?.message)
        if (text) lastText.set(sessionId, text)
        return
      }

      if (event.type !== 'turn/end') return

      const pending = suppressed.get(sessionId) || 0
      if (pending > 0) {
        if (pending === 1) suppressed.delete(sessionId)
        else suppressed.set(sessionId, pending - 1)
        void dropProgress(sessionId)
        return
      }

      const reason = event.data?.reason
      const kind = reason?.kind
      if (kind !== 'completed' && kind !== 'error' && kind !== 'max-tokens') {
        // Cancelled/aborted turns have no final reply: retire their temporary card.
        void dropProgress(sessionId)
        return
      }

      const started = turnStart.get(sessionId)
      const label = describe?.(session)?.text
      const standingReaction = takeTyping?.(sessionId)
      if (standingReaction) {
        void clearTyping(standingReaction, kind === 'error').catch(() => {})
      }
      const pendingReply = takeReply?.(sessionId)
      if (pendingReply) {
        const answer = replyNotice({
          text: lastText.get(sessionId) || '',
          durationMs: started ? Date.now() - started : 0,
          reason,
          label,
        })
        trace?.('reply-send', { chat: String(pendingReply.chatId).slice(0, 10), chars: answer.markdown.length })
        void deliverFinalReply(sessionId, answer, pendingReply).catch((error) => {
          trace?.('reply-failed', { message: String((error && error.message) || error) })
        })
        return
      }

      const notice = turnNotice({
        session,
        reason,
        text: lastText.get(sessionId) || '',
        durationMs: started ? Date.now() - started : 0,
        label,
      })

      void deliver(notice, undefined, sessionId).catch((error) => {
        trace?.('deliver-failed', { message: String((error && error.message) || error) })
        log(`[feishu-im] notification failed: ${(error && error.message) || error}`)
      })
    } catch (error) {
      log(`[feishu-im] notifier error: ${(error && error.message) || error}`)
    }
  }

  // ===== [本地补丁] 飞书入站轮的实时进度卡 =====
  // 仅对飞书私聊触发的轮次生效（peekReply 有 pending）；同一轮只发一张卡并原地 PATCH。
  // 卡在 1.2s 后（或首次工具调用时）才出现，简短的「好的」不会闪卡；turn/end 时删除，
  // 飞书里最后只留下常规的「DSH 回复」最终结果。
  const progress = new Map()
  const PROGRESS_SEND_DELAY_MS = 1200
  const PROGRESS_THROTTLE_MS = 2500

  function progressElapsed(p) {
    const secs = Math.max(0, Math.round((Date.now() - p.startedAt) / 1000))
    return secs < 60 ? `${secs} 秒` : `${Math.floor(secs / 60)} 分 ${secs % 60} 秒`
  }

  function progressCard(p) {
    return {
      schema: '2.0',
      config: { update_multi: true, width_mode: 'fill' },
      header: {
        title: { tag: 'plain_text', content: '⏳ DSH 正在处理…' },
        subtitle: { tag: 'plain_text', content: p.label || 'DSH' },
        template: 'blue',
      },
      body: {
        elements: [{
          tag: 'markdown',
          content: `**第 ${Math.max(1, p.steps)} 步 · 已用 ${progressElapsed(p)}**\n${p.lastNote || '正在思考…'}`,
        }],
      },
    }
  }

  async function progressEnsure(sid) {
    const p = progress.get(sid)
    if (!p || p.messageId || p.closed || p.creating) return
    p.creating = (async () => {
      const state = await readState()
      if (!state.appId || !state.appSecret) return
      const chatId = p.chatId || state.homeChatId
      const openId = state.ownerOpenId || state.allowedOpenIds?.[0]
      const target = chatId
        ? { receiveId: chatId, receiveIdType: 'chat_id' }
        : openId ? { receiveId: openId, receiveIdType: 'open_id' } : null
      if (!target) return
      try {
        // 记录进度卡发出时间：之后若有飞书追加消息（steer）晚于它，最终回复要发到下方。
        p.createdAt = Date.now()
        const sent = await sendCard(state, target, progressCard(p))
        // Keep the id even if the turn ended while this send was in flight:
        // deliverFinalReply awaits p.creating and reuses this very message.
        p.messageId = sent?.messageId || ''
        p.lastSentAt = Date.now()
        trace?.('progress-card-sent', { messageId: p.messageId })
      } catch (error) {
        trace?.('progress-card-failed', { error: String((error && error.message) || error) })
      }
    })().finally(() => { p.creating = null })
    return p.creating
  }

  async function progressFlush(sid) {
    const p = progress.get(sid)
    if (!p || p.closed || !p.messageId || p.flushPromise) return
    p.flushPromise = Promise.resolve().then(async () => {
      try {
        const state = await readState()
        // turn/end 可能发生在 readState()/updateCard() 等待期间：已结束就不再写进度，
        // 否则迟到的进度 PATCH 会覆盖 deliverFinalReply() 已写入的最终回复。
        if (p.closed || !state.appId || !state.appSecret) return
        p.lastSentAt = Date.now()
        const r = await updateCard(state, p.messageId, progressCard(p))
        if (r?.error) trace?.('progress-update-failed', { error: r.error })
      } catch (error) {
        trace?.('progress-update-failed', { error: String((error && error.message) || error) })
      } finally {
        p.flushPromise = null
      }
    })
    return p.flushPromise
  }

  function progressTouch(sid) {
    const p = progress.get(sid)
    if (!p || p.closed || p.timer) return
    const wait = Math.max(0, PROGRESS_THROTTLE_MS - (Date.now() - p.lastSentAt))
    p.timer = setTimeout(() => {
      p.timer = null
      void progressFlush(sid)
    }, wait)
    if (typeof p.timer.unref === 'function') p.timer.unref()
  }

  async function onProgress(session, event) {
    const sid = String(session.id)
    if (event.type === 'turn/start') {
      const waiting = peekReply?.(sid)
      if (!waiting) return
      const old = progress.get(sid)
      if (old) {
        if (old.timer) clearTimeout(old.timer)
        if (old.kick) clearTimeout(old.kick)
      }
      const title = String(session?.projections?.values?.title || session?.header?.title || '')
      const p = {
        steps: 0, startedAt: Date.now(), lastNote: '', label: describe?.(session)?.text || title || 'DSH',
        chatId: waiting.chatId || '', messageId: '', createdAt: 0, lastSentAt: 0, timer: null, kick: null,
        closed: false, creating: null, flushPromise: null,
      }
      progress.set(sid, p)
      p.kick = setTimeout(() => {
        p.kick = null
        if (!p.closed) void progressEnsure(sid)
      }, PROGRESS_SEND_DELAY_MS)
      if (typeof p.kick.unref === 'function') p.kick.unref()
      return
    }
    const p = progress.get(sid)
    if (!p) return
    if (event.type === 'step/start') {
      p.steps = Number(event.data?.step || p.steps + 1)
    } else if (event.type === 'tool/call') {
      let desc = ''
      try {
        const args = typeof event.data?.arguments === 'string' ? JSON.parse(event.data.arguments) : event.data?.arguments
        desc = String(args?.description || args?.title || '').slice(0, 80)
      } catch { /* arguments may not be JSON */ }
      p.lastNote = `⚙ ${event.data?.name || 'tool'}${desc ? `：${desc}` : ''}`
      if (!p.messageId) void progressEnsure(sid)
      else progressTouch(sid)
      return
    } else if (event.type === 'assistant/message') {
      const text = assistantText(event.data?.message)
      if (text) p.lastNote = `💭 ${text.replace(/\s+/g, ' ').slice(0, 160)}`
    } else if (event.type === 'turn/end') {
      p.closed = true
      if (p.timer) { clearTimeout(p.timer); p.timer = null }
      if (p.kick) { clearTimeout(p.kick); p.kick = null }
      // Do not recall the card. deliverFinalReply() below awaits any in-flight
      // send/progress PATCH, then patches the same message into the final card.
      return
    } else {
      return
    }
    progressTouch(sid)
  }

  /**
   * Turn end: if a live-progress card exists for this Feishu-origin turn,
   * patch that exact message into the final 💬 DSH 回复 card (same look as
   * deliver()) instead of recalling it and sending a second card. If no
   * progress card was created (short turn), fall back to normal delivery.
   */
  async function deliverFinalReply(sessionId, answer, pendingReply) {
    const sid = String(sessionId)
    const p = progress.get(sid)
    if (!p) return deliver(answer, { chatId: pendingReply.chatId }, sid)

    // 先封住这张卡的进度入口并摘掉映射，避免等待刷新期间下一轮又复用/删除它。
    p.closed = true
    if (p.timer) { clearTimeout(p.timer); p.timer = null }
    if (p.kick) { clearTimeout(p.kick); p.kick = null }
    if (progress.get(sid) === p) progress.delete(sid)

    if (p.creating) {
      try { await p.creating } catch { /* progressEnsure logs its own failure */ }
    }
    // 在途进度 PATCH 必须先落地，最终回复才能覆盖同一张卡；反过来会被它覆盖。
    if (p.flushPromise) {
      try { await p.flushPromise } catch { /* progressFlush logs its own failure */ }
    }

    const state = await readState()
    if (p.messageId && state.appId && state.appSecret) {
      const chatId = String(pendingReply.chatId || p.chatId || state.homeChatId || '')
      const payload = {
        title: answer.title,
        template: answer.template,
        subtitle: answer.subtitle,
        markdown: answer.markdown,
        note: answer.note,
      }
      let cards = buildContentCards(payload)
      // 进度卡发出后，用户又发了飞书追加消息（steer）：仍属于同一个 turn，
      // 但最终回复不能 PATCH 到上面那张旧卡，否则会停在追加消息上方。
      // 最终回复另发到下方；旧卡只改成「已处理完成，见下方」的指路提示。
      const replyAt = Number(pendingReply?.at || 0)
      const interjected = Boolean(p.createdAt && replyAt && replyAt > p.createdAt + 100)
      if (interjected) {
        try {
          for (const card of cards) {
            const sent = await sendCard(state, { receiveId: chatId, receiveIdType: 'chat_id' }, card)
            if (sent?.messageId) await rememberMessageSession(sent.messageId, sid, chatId, 'outbound')
          }
          const superseded = {
            schema: '2.0',
            config: { update_multi: true, width_mode: 'fill' },
            header: {
              title: { tag: 'plain_text', content: '已处理完成，见下方' },
              subtitle: { tag: 'plain_text', content: answer.subtitle || p.label || 'DSH' },
              template: 'grey',
            },
            body: { elements: [{ tag: 'markdown', content: '👇' }] },
          }
          const done = await updateCard(state, p.messageId, superseded)
          if (done?.error) trace?.('reply-superseded-update-failed', { error: done.error })
          else trace?.('reply-sent-below-followup', { messageId: p.messageId, parts: cards.length })
          return
        } catch (error) {
          trace?.('reply-below-followup-failed', { error: String((error && error.message) || error) })
          // 新发最终回复失败时退回原路径（旧卡原地更新），至少保证最终结果送达。
        }
      }
      let r = await updateCard(state, p.messageId, cards[0])
      if (r?.error) {
        trace?.('reply-progress-update-failed', { error: r.error })
        // Same legacy fallback as deliver(): rebuild tables as markdown.
        cards = buildContentCards({ ...payload, tableMode: 'markdown' })
        r = await updateCard(state, p.messageId, cards[0])
      }
      if (r?.ok) {
        trace?.('reply-updated-progress-card', { messageId: p.messageId, parts: cards.length })
        await rememberMessageSession(p.messageId, sid, chatId, 'outbound')
        if (chatId) {
          for (const card of cards.slice(1)) {
            try {
              const sent = await sendCard(state, { receiveId: chatId, receiveIdType: 'chat_id' }, card)
              if (sent?.messageId) await rememberMessageSession(sent.messageId, sid, chatId, 'outbound')
            } catch (error) {
              trace?.('reply-continuation-failed', { error: String((error && error.message) || error) })
            }
          }
        }
        return
      }
      trace?.('reply-progress-update-final-failed', { error: r?.error || 'unknown' })
      // Last resort: old path (remove the temporary card, then send normally).
      const removed = await deleteMessage(state, p.messageId)
      if (removed?.error) trace?.('reply-progress-delete-failed', { error: removed.error })
    }

    return deliver(answer, { chatId: pendingReply.chatId }, sid)
  }

  /** Remove a temporary progress card when the turn will not produce a final reply. */
  async function dropProgress(sessionId) {
    const sid = String(sessionId)
    const p = progress.get(sid)
    if (!p) return
    p.closed = true
    if (p.timer) { clearTimeout(p.timer); p.timer = null }
    if (p.kick) { clearTimeout(p.kick); p.kick = null }
    if (progress.get(sid) === p) progress.delete(sid)
    if (p.creating) {
      try { await p.creating } catch { /* best-effort cleanup */ }
    }
    if (p.flushPromise) {
      try { await p.flushPromise } catch { /* best-effort cleanup */ }
    }
    if (p.messageId) {
      const state = await readState()
      if (state.appId && state.appSecret) {
        const r = await deleteMessage(state, p.messageId)
        if (r?.error) trace?.('progress-delete-failed', { error: r.error })
      }
    }
  }

  return { onSessionEvent, suppressNext }
}

// hmr reconnect attempt 20:53:15
