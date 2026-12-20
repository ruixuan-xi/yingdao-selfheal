import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { pathToFileURL } from 'node:url'

// Keep message-map writes (rememberMessageSession) away from the live profile.
const testHome = fs.mkdtempSync(path.join(os.tmpdir(), 'feishu-race-test-'))
process.env.DSH_HOME = testHome

const realSetTimeout = globalThis.setTimeout
const sleep = (ms = 0) => new Promise((resolve) => realSetTimeout(resolve, ms))
// The production throttle is 2.5s. Shorten only the two long timer delays so tests
// run in milliseconds without changing the ordering or the promises being tested.
globalThis.setTimeout = (fn, ms, ...args) => realSetTimeout(fn, ms >= 1000 ? 15 : ms, ...args)

const pluginFile = process.env.NOTIFY_TEST_TARGET
  || path.join(os.homedir(), '.dsh', 'profiles', 'desktop', 'node_modules', 'dsh-plugin-feishu-im', 'lib', 'notify.js')
const { createNotifier } = await import(pathToFileURL(pluginFile).href)

function deferred() {
  let resolve
  const promise = new Promise((r) => { resolve = r })
  return { promise, resolve }
}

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
let onPatch = null

globalThis.fetch = async (url, init = {}) => {
  const u = String(url)
  const method = String(init.method || 'GET').toUpperCase()
  if (u.includes('/auth/v3/tenant_access_token/internal')) {
    return jsonResponse({ code: 0, tenant_access_token: 'test-token', expire: 7200 })
  }
  if (u.includes('/im/v1/messages?') && method === 'POST') {
    sends.push(JSON.parse(init.body))
    return jsonResponse({ code: 0, data: { message_id: 'om_test_card' } })
  }
  if (u.endsWith('/im/v1/messages/om_test_card') && method === 'PATCH') {
    const card = JSON.parse(JSON.parse(init.body).content)
    const record = { title: card.header.title.content, card }
    patches.push(record)
    if (onPatch) await onPatch(record)
    return jsonResponse({ code: 0, data: {} })
  }
  if (u.endsWith('/im/v1/messages/om_test_card') && method === 'DELETE') {
    deletes.push(u)
    return jsonResponse({ code: 0, data: {} })
  }
  throw new Error(`unexpected fetch ${method} ${u}`)
}

const STATE = { appId: 'cli_test', appSecret: 'secret_test', domain: 'feishu', homeChatId: 'oc_test' }

function makeNotifier({ readState = async () => STATE } = {}) {
  const pending = { chatId: 'oc_test', at: Date.now(), messageId: 'om_user' }
  let waiting = true
  const traces = []
  const notifier = createNotifier({
    readState,
    log: () => {},
    trace: (stage, detail) => traces.push({ stage, detail }),
    takeReply: () => {
      if (!waiting) return undefined
      waiting = false
      return pending
    },
    takeTyping: () => undefined,
    peekReply: () => (waiting ? pending : undefined),
    describe: () => ({ text: 'rpa › race-test' }),
  })
  const session = { id: 'session-race', header: { title: 'race-test', origin: 'main' }, projections: { values: { title: 'race-test' } } }
  return { notifier, session, traces }
}

function resetHttp() {
  sends = []
  patches = []
  deletes = []
  onPatch = null
}

function emit(notifier, session, type, data = {}) {
  notifier.onSessionEvent(session, { type, data })
}

async function startWithCard(notifier, session) {
  emit(notifier, session, 'turn/start')
  await waitFor(() => sends.length === 1, 'progress card send')
  await sleep(5) // let progressEnsure finish assigning p.messageId / p.lastSentAt
}

async function testInFlightProgressIsAwaitedBeforeFinalPatch() {
  resetHttp()
  const gate = deferred()
  onPatch = async (record) => {
    if (record.title.includes('正在处理')) await gate.promise
  }
  const { notifier, session, traces } = makeNotifier()
  const finalText = '这是完整的最终回复。'
  await startWithCard(notifier, session)
  emit(notifier, session, 'assistant/message', { message: { content: [{ type: 'text', text: finalText }] } })
  await waitFor(() => patches.length === 1, 'in-flight progress PATCH to start')
  assert.match(patches[0].title, /正在处理/)

  emit(notifier, session, 'turn/end', { reason: { kind: 'completed' } })
  await sleep(40)
  assert.equal(patches.length, 1, 'final PATCH must wait while progress PATCH is in flight')

  gate.resolve()
  await waitFor(() => patches.length === 2, 'final PATCH after progress PATCH')
  await sleep(20)
  assert.equal(patches[0].title.includes('正在处理'), true)
  assert.equal(patches[1].title, '💬 DSH 回复')
  assert.equal(JSON.stringify(patches[1].card).includes(finalText), true, 'final content must be present')
  assert.equal(deletes.length, 0)
  assert.equal(sends.length, 1)
  assert.equal(traces.some((t) => t.stage === 'reply-updated-progress-card'), true)
  console.log('PASS 1: in-flight progress PATCH is awaited, final card is last')
}

async function testClosedDuringReadStateAbortsLateProgressPatch() {
  resetHttp()
  const readGate = deferred()
  let readCalls = 0
  const readState = async () => {
    readCalls += 1
    if (readCalls === 2) await readGate.promise
    return STATE
  }
  const { notifier, session, traces } = makeNotifier({ readState })
  await startWithCard(notifier, session)
  emit(notifier, session, 'assistant/message', { message: { content: [{ type: 'text', text: '完整最终回复' }] } })
  await waitFor(() => readCalls === 2, 'progress flush to pause inside readState')

  emit(notifier, session, 'turn/end', { reason: { kind: 'completed' } })
  await sleep(40)
  assert.equal(patches.length, 0, 'final PATCH must wait for the in-flight flush to settle')

  readGate.resolve()
  await waitFor(() => patches.length === 1, 'only final PATCH')
  await sleep(20)
  assert.equal(patches.length, 1, 'closed progress flush must not PATCH')
  assert.equal(patches[0].title, '💬 DSH 回复')
  assert.equal(deletes.length, 0)
  assert.equal(sends.length, 1)
  assert.equal(traces.some((t) => t.stage === 'reply-updated-progress-card'), true)
  console.log('PASS 2: turn/end during readState suppresses late progress PATCH, final reply wins')
}

async function testDropProgressWaitsForFlushBeforeDelete() {
  resetHttp()
  const readGate = deferred()
  let readCalls = 0
  const readState = async () => {
    readCalls += 1
    if (readCalls === 2) await readGate.promise
    return STATE
  }
  const { notifier, session } = makeNotifier({ readState })
  await startWithCard(notifier, session)
  emit(notifier, session, 'assistant/message', { message: { content: [{ type: 'text', text: '取消前的中间回复' }] } })
  await waitFor(() => readCalls === 2, 'progress flush to pause inside readState')

  emit(notifier, session, 'turn/end', { reason: { kind: 'cancelled' } })
  await sleep(40)
  assert.equal(deletes.length, 0, 'delete must wait for the in-flight flush')

  readGate.resolve()
  await waitFor(() => deletes.length === 1, 'progress card delete')
  await sleep(20)
  assert.equal(patches.length, 0, 'cancelled progress flush must not PATCH after close')
  assert.equal(deletes.length, 1)
  assert.equal(sends.length, 1)
  console.log('PASS 3: cancelled turn waits for flush, suppresses PATCH, then deletes card')
}

try {
  await testInFlightProgressIsAwaitedBeforeFinalPatch()
  await testClosedDuringReadStateAbortsLateProgressPatch()
  await testDropProgressWaitsForFlushBeforeDelete()
  console.log('ALL PASS (3 race scenarios, mocked Feishu HTTP only)')
} finally {
  fs.rmSync(testHome, { recursive: true, force: true })
  globalThis.setTimeout = realSetTimeout
}
