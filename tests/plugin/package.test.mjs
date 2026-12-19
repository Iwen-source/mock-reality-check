import assert from 'node:assert/strict'
import { execFileSync, spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { dirname, isAbsolute, join, relative, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import test from 'node:test'
import { apply } from '../../dsh/index.js'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..')

test('技能资源指向安装目录，卸载后同一宿主可重新注册', () => {
  const got = []
  const effects = []
  const ctx = { skills: { register: skill => got.push(skill) }, effect: factory => effects.push(factory()) }
  apply(ctx)
  apply(ctx)
  assert.equal(got.length, 1)
  assert.equal(got[0].resourceBase.path, join(root, 'skills/mock-reality-check'))
  assert.equal(got[0].path, join(root, 'skills/mock-reality-check/SKILL.md'))
  assert.match(got[0].content, /Python 3\.10\+/u)
  assert.ok(!got[0].content.includes('${CLAUDE_SKILL_DIR}'))
  effects[0]()
  apply(ctx)
  assert.equal(got.length, 2)
})

test('注册失败能说明原因，修复后允许重试', () => {
  const errors = []
  const ctx = { skills: { register() { throw new Error('注册失败') } }, logger: { error: msg => errors.push(msg) } }
  apply(ctx)
  assert.equal(errors.length, 1)
  let ok = false
  ctx.skills.register = () => { ok = true }
  apply(ctx)
  assert.ok(ok)
})

test('完整插件包搬到中文空格目录后，真实扫描、变异与 UTF8 输出可用', async () => {
  const tempRoot = resolve(root, '.mrc')
  mkdirSync(tempRoot, { recursive: true })
  const scratch = mkdtempSync(join(tempRoot, 'plugin-pack-'))
  try {
    assert.ok(process.env.npm_execpath, '请使用 npm test 运行')
    const packed = JSON.parse(execFileSync(process.execPath, [process.env.npm_execpath,
      'pack', '--json', '--ignore-scripts', '--pack-destination', scratch,
      '--cache', resolve(root, '.cache/npm')], { cwd: root, encoding: 'utf8' }))[0]
    const paths = new Set(packed.files.map(file => file.path))
    for (const file of ['dsh/index.js', 'cordis.patch.yml', 'skills/mock-reality-check/SKILL.md',
      'skills/mock-reality-check/scripts/mrc.py', 'skills/mock-reality-check/scripts/mrc/contract.py',
      'skills/mock-reality-check/scripts/mrc/mutator.py', 'skills/mock-reality-check/references/rules.md', 'LICENSE']) {
      assert.ok(paths.has(file), `安装包缺少 ${file}`)
    }
    assert.ok(![...paths].some(file => /(^|\/)(tests|node_modules|__pycache__|\.git|\.mrc)(\/|$)|\.pyc$/u.test(file)))
    const destination = join(scratch, '安装 后的包')
    mkdirSync(destination)
    // 避免 Windows 系统 tar 将中文路径参数按 ANSI 编码。
    execFileSync('tar', ['-xzf', '-'], { cwd: destination, input: readFileSync(join(scratch, packed.filename)) })
    const installed = join(destination, 'package')
    for (const file of packed.files) {
      assert.ok(readFileSync(join(installed, file.path)).equals(readFileSync(join(root, file.path))), `包内文件损坏：${file.path}`)
    }
    const adapter = await import(pathToFileURL(join(installed, 'dsh/index.js')).href)
    assert.equal(adapter.loadSkill().resourceBase.path, join(installed, 'skills/mock-reality-check'))
    const python = process.env.MRC_TEST_PYTHON || 'python'
    const cli = join(installed, 'skills/mock-reality-check/scripts/mrc.py')
    const fixture = join(root, 'tests/fixtures/py_bad_repo')
    const out = join(scratch, 'report')
    const env = { ...process.env, PYTHONDONTWRITEBYTECODE: '1', PYTHONIOENCODING: 'cp1252' }
    const explain = spawnSync(python, [cli, 'explain', '--rule', 'MRC002'], { cwd: destination, env, encoding: 'utf8' })
    assert.equal(explain.status, 0, explain.stderr)
    assert.ok(explain.stdout.includes('返回契约'))
    const verified = spawnSync(python, [cli, 'verify', fixture, '--target', 'billing/checkout.py',
      '--tests', 'tests/test_checkout.py', '--max-mutants', '2', '--out', out],
    { cwd: destination, env, encoding: 'utf8' })
    assert.equal(verified.status, 2, verified.stderr || verified.stdout)
    const report = JSON.parse(readFileSync(join(out, 'report.json'), 'utf8'))
    assert.ok(report.findings.some(finding => finding.rule_id === 'MRC001'))
    assert.ok(report.findings.some(finding => finding.rule_id === 'MRC002'))
    assert.equal(report.metrics.total_mutants, 2)
    assert.ok(readFileSync(join(out, 'report.md'), 'utf8').includes('MRC002'))
  } finally {
    const within = relative(tempRoot, scratch)
    assert.ok(within && !within.startsWith('..') && !isAbsolute(within))
    rmSync(scratch, { recursive: true, force: true })
  }
})
