/** 只向真实交接插件的投影回放合成事件，避免真实会话、消息、模型与侧栏操作。 */
const { test } = require('node:test')
const assert = require('node:assert/strict')

/** 抓取插件注册给宿主的定义，走真实初始化和视图路径，不构造浏览器页面。 */
async function projection(t, options = {}) {
  const plugin = await import('../index.js')
  let definition
  const cleanup = []
  const ctx = {
    get(key) { if (key === 'sessionProjections') return { register(unit) { definition = unit; return {} } } },
    effect(fn) { cleanup.push(fn()) },
    tools: { register() {} }, systemPrompt: { section() {}, context() {} },
  }
  t.after(() => { for (const stop of cleanup.reverse()) stop?.() })
  await plugin.apply(ctx, { modelRefreshMs: 0, ...options })
  assert.equal(definition.key, 'sessionHandoffPressure')
  assert.ok(definition.stateVersion > 4, '必须让丢失导航信息的旧版缓存失效')
  return definition
}

const source = { id: 'session-source' }
const target = 'session-next'
const nested = { name: 'session_handoff', rootCallId: 'r', parentCallId: 'r', subCallId: 'r:ptc:1' }
const timedOut = 'Error: The fresh Session session-next was created, but the continuation prompt was rejected: execution timed out during execution (120000ms). The handoff document is at demo.md.'
const successText = 'Handoff complete. A fresh Session is running.\n- New Session: session-next\n- Leader: OFF'
const textBlock = text => [{ type: 'text', text }]
const ptcStart = { type: 'tool/ptc-dispatch-start', data: nested }
const ptcResult = (extra = {}) => ({ type: 'tool/ptc-dispatch', time: Date.now(), data: { ...nested, isError: false, meta: { newSessionId: target }, ...extra } })
const nativeStart = { type: 'tool/call', data: { name: 'session_handoff', callId: 'a' } }
const nativeResult = (extra = {}) => ({ type: 'tool/result', time: Date.now(), data: { message: { toolCallId: 'a' }, meta: { newSessionId: target }, ...extra } })
const cmdStart = { type: 'command/run', data: { name: 'handoff', commandId: 'a' } }
const cmdResult = (text, kind = 'success') => ({ type: 'command/done', time: Date.now(), data: { commandId: 'a', kind, text } })

/** 每次从全新或持久化的中间状态折叠，仅取决定跳转的字段。 */
function replay(def, events, state = def.init(source, 0)) {
  return events.reduce((value, event, seq) => def.apply(value, { seq, ...event }), state)
}
function navigation(def, state) {
  const v = def.wire.view(state)
  return [v.newSessionId, v.handoffSucceeded, v.handoffDeliveryUnconfirmed, v.handoffPending, v.autoOpenNewSession]
}
const blank = [null, false, false, false, false]
const complete = [target, true, false, false, true]
const manual = [target, false, true, false, false]

test('真实 PTC 事件顺序：外层 run_code 不控制子工具的成功与否', async t => {
  const d = await projection(t)
  const outer = { type: 'tool/call', data: { name: 'run_code', callId: 'r' } }
  const waiting = replay(d, [outer, ptcStart])
  assert.deepEqual(navigation(d, waiting), [null, false, false, true, false])
  // 开始和结束之间可以保存检查点，恢复后仍须用子调用编号结算。
  const resumed = JSON.parse(JSON.stringify(waiting))
  const done = replay(d, [ptcResult(), nativeResult({ message: { toolCallId: 'r', isError: true } })], resumed)
  assert.deepEqual(navigation(d, done), complete)
})

test('旧会话：交接工具创建成功、续接超时，只恢复手动入口，不重发也不标成功', async t => {
  const d = await projection(t)
  const failed = ptcResult({ isError: true, meta: undefined, content: textBlock(timedOut) })
  const done = replay(d, [ptcStart, failed, { type: 'turn/end', data: {} }, { type: 'turn/start', data: { turn: 22 } }])
  assert.equal(done.turn, 22)
  assert.deepEqual(navigation(d, done), manual)
})

test('只回放旧成功记录时保留手动入口，不抢占当前会话', async t => {
  const d = await projection(t)
  const s = replay(d, [{ ...ptcResult(), time: 1 }])
  assert.deepEqual(navigation(d, s), [target, true, false, false, false])
})

test('禁用自动跳转不禁用手动打开', async t => {
  const d = await projection(t, { autoOpenNewSession: false })
  assert.deepEqual(navigation(d, replay(d, [ptcStart, ptcResult()])), [target, true, false, false, false])
})

test('直接工具调用及省略开始事件的 PTC 完成记录均识别结构化目标', async t => {
  const d = await projection(t)
  assert.deepEqual(navigation(d, replay(d, [nativeStart, nativeResult()])), complete)
  assert.deepEqual(navigation(d, replay(d, [ptcResult()])), complete)
})

test('命令只匹配对应编号的成功结果，支持复用，不解析其他命令或用户正文', async t => {
  const d = await projection(t)
  for (const text of [successText, 'Handoff already completed for this Session.\r\n- New Session: session-next']) {
    assert.deepEqual(navigation(d, replay(d, [cmdStart, cmdResult(text)])), complete)
  }
  assert.deepEqual(navigation(d, replay(d, [cmdStart, cmdResult(timedOut, 'error')])), manual)
  assert.deepEqual(navigation(d, replay(d, [cmdStart, cmdResult(successText, 'error')])), blank)
  assert.deepEqual(navigation(d, replay(d, [cmdStart, cmdResult('example: '+successText)])), blank)
  assert.deepEqual(navigation(d, replay(d, [{type:'command/run', data:{commandId:'a',name:'other'}}, cmdResult(successText)])), blank)
})

test('未创建目标、鉴权失败或缺少有效编号时绝不提供错误导航', async t => {
  const d = await projection(t)
  for (const bad of [
    { isError: true, content: textBlock('creation failed') },
    { isError: true, content: textBlock(successText) },
    { error: { code: 'CANCELLED' } },
    { meta: { newSessionId: source.id } }, { meta: { newSessionId: '  ' } },
    { meta: { newSessionId: 'bad/path' } }, { meta: undefined },
  ]) assert.deepEqual(navigation(d, replay(d, [ptcStart, ptcResult(bad)])), blank)
  assert.deepEqual(navigation(d, replay(d, [nativeStart, nativeResult({message: {toolCallId: 'a', isError:true}})])), blank)
})

test('普通工具或不匹配的结果不能伪造入口、清除等待或改变压力指标', async t => {
  const d = await projection(t)
  const state = replay(d, [ptcStart])
  for (const event of [ptcResult({ name:'other' }), nativeResult(), cmdResult(successText),
    {type:'user/message',data:{content:textBlock(successText)}},
    {type:'tool/result',data:{message:{toolCallId:nested.subCallId,content:textBlock(timedOut)}}},
  ]) assert.equal(d.apply(state, event), state)
})

test('相同编号跨通道不串线，第二次创建的目标能替换旧目标', async t => {
  const d = await projection(t)
  const waiting = replay(d, [nativeStart, cmdStart, nativeResult()])
  assert.equal(waiting.handoffPending.length, 1)
  const newer = replay(d, [cmdResult(successText.replace(target, 'session-replacement'))], waiting)
  assert.deepEqual(navigation(d, newer), ['session-replacement',true,false,false,true])
  assert.equal(waiting.newSessionId, target)
})

test('分叉会话不承接父会话跳转，继承边界后的新交接仍有效', async t => {
  const d = await projection(t)
  const inherited = replay(d, [ptcStart, ptcResult()], d.init(source, 2))
  assert.deepEqual(navigation(d, inherited), blank)
  assert.deepEqual(navigation(d, replay(d, [{...ptcResult(),seq:2}], inherited)), complete)
})

test('失败的重试不抹掉已确认的同一目标，排队未确认后新成功可升级', async t => {
  const d = await projection(t)
  const timeout = ptcResult({isError:true,meta:undefined,content:textBlock(timedOut)})
  assert.deepEqual(navigation(d, replay(d,[ptcStart,ptcResult(),ptcStart,timeout])),complete)
  assert.deepEqual(navigation(d, replay(d,[ptcStart,timeout,ptcStart,ptcResult()])),complete)
})
