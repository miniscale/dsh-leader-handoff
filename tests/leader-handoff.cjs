/** 对独立交接版进行隔离测试，使用真实 Leader 存储和模拟的新会话控制器。 */
const fs = require('node:fs/promises')
const path = require('node:path')
const os = require('node:os')
const assert = require('node:assert/strict')
const { pathToFileURL } = require('node:url')
const { createRequire } = require('node:module')

/** 只修改临时目录内的状态，验证首条消息到达时 Leader 已生效。 */
async function main() {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'leader-takeover-'))
  try {
    process.env.DSH_HOME = root
    const profile = process.env.DSH_PROFILE_DIR || path.resolve(__dirname, '..')
    process.env.DSH_PROFILE_DIR = profile
    const entry = path.resolve(__dirname, '..', 'index.js')
    // 测试也须从本地包解析依赖，避免市场版的依赖掩盖部署遗漏。
    const schema = createRequire(entry).resolve('@deepseek-ai/schemastery')
    assert.equal(typeof (await import(pathToFileURL(entry).href)).apply, 'function')
    const source = (await fs.readFile(entry, 'utf8')).replace("from '@deepseek-ai/schemastery'", `from '${pathToFileURL(schema).href}'`)
    const code = source + '\nexport { performHandoff, normalizeConfig };'
    const { performHandoff, normalizeConfig } = await import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'))
    const leaderDir = path.join(profile, 'node_modules/dsh-leader')
    const { createSessionStore } = await import(pathToFileURL(path.join(leaderDir, 'lib/session-state.js')).href)
    const { createLeaderRuntime } = await import(pathToFileURL(path.join(leaderDir, 'index.js')).href)
    const store = createSessionStore()
    assert.equal(store.filePath, path.join(root, 'dsh-leader/session-state.json'))
    const runtime = createLeaderRuntime({ config: { enabled: false } })
    try {
      for (const [name, before, preset, expected] of [['on',true,null,true],['off',false,null,false],['preserve',true,false,false],['default',null,null,null],['failure',true,null,undefined]]) {
        const id = 'src-' + name
        const target = name === 'failure' ? id : 'dst-' + name
        if (before !== null) assert.equal(store.set(id,before),true)
        if (preset !== null) assert.equal(store.set(target,preset),true)
        const calls = []
        const sessionController = {
          create() { calls.push('create'); return { sessionId: target } },
          prompt(request) {
            calls.push('prompt')
            assert.equal(store.entry(target)?.enabled ?? null,expected)
            assert.equal(runtime.sessionEnabled(target),expected ?? false)
            assert.equal(runtime.selfMode(target),!(expected ?? false))
            assert.match(request.content[0].text, /Leader: /)
          },
        }
        const options = { ctx: { get: key => key === 'sessionController' ? sessionController : undefined }, session: { id, header: { cwd: root } }, config: normalizeConfig({ handoffDir: name, transcript: false, subagents: 'off' }), args: { summary: '模拟交接', nextPrompt: '核对记录' }, exec: { concludeTurn() { calls.push('end') } } }
        if (name === 'failure') {
          await assert.rejects(performHandoff(options),/未发送续接消息/)
          assert.deepEqual(calls,['create'])
        } else {
          const result = await performHandoff(options)
          assert.deepEqual(calls,['create','prompt','end'])
          assert.match(await fs.readFile(result.handoffPath, 'utf8'),/Leader: (ON|OFF|default)/)
          assert.equal(store.entry(id)?.enabled ?? null,before)
        }
        console.log('PASS',name)
      }
    } finally { runtime.dispose() }
  } finally {
    if (path.dirname(root) === os.tmpdir() && path.basename(root).startsWith('leader-takeover-')) await fs.rm(root, { recursive: true, force: true })
  }
}
main().catch(error => { console.error(error.message); process.exitCode = 1 })
