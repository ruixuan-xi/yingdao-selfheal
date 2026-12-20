import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

// Isolate message-map writes (rememberMessageSession) from the live profile.
const testHome = fs.mkdtempSync(path.join(os.tmpdir(), 'feishu-steer-test-'))
process.env.DSH_HOME = testHome
const realSetTimeout = globalThis.setTimeout
const sleep = (ms = 0) => new Promise((resolve) => realSetTimeout(resolve, ms))
// Only shorten the plugin's >=1s progress-card delay for tests; real sleeps below use realSetTimeout.
globalThis.setTimeout = (fn, ms, ...args) => realSetTimeout(fn, ms >= 1000 ? 15 : ms, ...args)

const pluginFile = process.env.NOTIFY_TEST_TARGET
  || path.join(os.homedir(), '.dsh', 'profiles', 'desktop', 'node_modules', 'dsh-plugin-feishu-im', 'lib', 'notify.js')
const { createNotifier } = await import(pathToFileURL(pluginFile).href)

async function waitFor(check, label, timeoutMs = 3000) {
  const started = Date.now()
  while (!check()) {
    if (Date.now() - started > timeoutMs) throw new Error(`timeout waiting for ${label}`)
    await sleep(5)
  }
}
function jsonResponse(body) {
  return { status: 200, async text() { return JSON.stringify(body) } }
}

let sends = []
let patches = []
let deletes = []
let nextSend = 0
globalThis.fetch = async (url, init = {}) => {
  const u = String(url)
  const method = String(init.method || 'GET').toUpperCase()
  if (u.includes('/auth/v3/tenant_access_token/internal')) {
    return jsonResponse({ code: 0, tenant_access_token: 'test-token', expire: 7200 })
  }
  if (u.includes('/im/v1/messages?') && method === 'POST') {
    const body = JSON.parse(init.body)
    nextSend += 1
    const messageId = `om_card_${nextSend}`
    sends.push({ messageId, body, card: JSON.parse(body.content) })
    return jsonResponse({ code: 0, data: { message_id: messageId } })
  }
  if (u.includes('/im/v1/messages/') && method === 'PATCH') {
    const messageId = u.slice(u.lastIndexOf('/') + 1)
    const card = JSON.parse(JSON.parse(init.body).content)
    patches.push({ messageId, card })
    return jsonResponse({ code: 0, data: {} })
  }
  if (u.includes('/im/v1/messages/') && method === 'DELETE') {
    deletes.push(u)
    return jsonResponse({ code: 0, data: {} })
  }
  throw new Error(`unexpected fetch ${method} ${u}`)
}

const STATE = { appId: 'cli_test', appSecret: 'secret_test', domain: 'feishu', homeChatId: 'oc_test' }
function makeNotifier() {
  let waiting = true
  const pending = { chatId: 'oc_test', at: Date.now(), messageId: 'om_user_initial' }
  const traces = []
  const notifier = createNotifier({
    readState: async () => STATE,
    log: () => {},
    trace: (stage, detail) => traces.push({ stage, detail }),
    takeReply: () => {
      if (!waiting) return undefined
      waiting = false
      return pending
    },
    takeTyping: () => undefined,
    peekReply: () => (waiting ? pending : undefined),
    describe: () => ({ text: 'rpa › steer-test' }),
  })
  const session = { id: 'session-steer', header: { title: 'steer-test', origin: 'main' }, projections: { values: { title: 'steer-test' } } }
  return { notifier, session, pending, traces }
}
function resetHttp() { sends = []; patches = []; deletes = []; nextSend = 0 }
function emit(notifier, session, type, data = {}) {
  notifier.onSessionEvent(session, { type, data })
}
async function startWithProgressCard(notifier, session) {
  emit(notifier, session, 'turn/start')
  await waitFor(() => sends.length === 1, 'progress card send')
  await sleep(20)
}

async function testNoInterjectionStillPatchesSameCard() {
  resetHttp()
  const { notifier, session, traces } = makeNotifier()
  await startWithProgressCard(notifier, session)
  const finalText = '正常完成的最终回答。'
  emit(notifier, session, 'assistant/message', { message: { content: [{ type: 'text', text: finalText }] } })
  emit(notifier, session, 'turn/end', { reason: { kind: 'completed' } })
  await waitFor(() => patches.length === 1, 'final PATCH same progress card')
  await sleep(20)
  assert.equal(sends.length, 1, 'no extra final message without interjection')
  assert.equal(patches.length, 1)
  assert.equal(patches[0].messageId, 'om_card_1')
  assert.equal(patches[0].card.header.title.content, '💬 DSH 回复')
  assert.equal(JSON.stringify(patches[0].card).includes(finalText), true)
  assert.equal(deletes.length, 0)
  assert.equal(traces.some((t) => t.stage === 'reply-updated-progress-card'), true)
  console.log('PASS 1: no steer -> same progress card becomes final reply')
}

async function testSteerSendsFinalBelowAndTurnsOldCardIntoPointer() {
  resetHttp()
  const { notifier, session, pending, traces } = makeNotifier()
  await startWithProgressCard(notifier, session)
  // 用户在原进度卡发出后追加消息（steer 仍属于同一个 turn；pending 被新消息覆盖）。
  await sleep(160)
  pending.at = Date.now()
  pending.messageId = 'om_user_followup'
  const finalText = '针对追加要求的最终回答。'
  emit(notifier, session, 'assistant/message', { message: { content: [{ type: 'text', text: finalText }] } })
  emit(notifier, session, 'turn/end', { reason: { kind: 'completed' } })
  await waitFor(() => sends.length === 2 && patches.length === 1, 'new final below + old card pointer')
  await sleep(20)

  // 原进度卡保留在原位置，但只改成指路提示。
  assert.equal(patches[0].messageId, 'om_card_1')
  assert.equal(patches[0].card.header.title.content, '已处理完成，见下方')
  assert.equal(patches[0].card.header.template, 'grey')
  assert.equal(patches[0].card.header.subtitle.content, 'rpa › steer-test')
  assert.equal(JSON.stringify(patches[0].card).includes(finalText), false)
  assert.equal(JSON.stringify(patches[0].card).includes('👇'), true)

  // 最终回复是新发的一张卡（时间晚于追加消息）。
  assert.equal(sends.length, 2)
  assert.equal(sends[0].card.header.title.content, '⏳ DSH 正在处理…')
  assert.equal(sends[1].card.header.title.content, '💬 DSH 回复')
  assert.equal(sends[1].body.receive_id, 'oc_test')
  assert.equal(sends[1].body.msg_type, 'interactive')
  assert.equal(JSON.stringify(sends[1].card).includes(finalText), true)
  assert.equal(deletes.length, 0)
  assert.equal(traces.some((t) => t.stage === 'reply-sent-below-followup'), true)
  console.log('PASS 2: steer -> old card says 已处理完成，见下方; final DSH reply is a new card below')
}

try {
  await testNoInterjectionStillPatchesSameCard()
  await testSteerSendsFinalBelowAndTurnsOldCardIntoPointer()
  console.log('ALL PASS (2 progress-steer scenarios, mocked Feishu HTTP only)')
} finally {
  fs.rmSync(testHome, { recursive: true, force: true })
  globalThis.setTimeout = realSetTimeout
}
