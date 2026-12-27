import assert from 'node:assert/strict'
import { execFileSync, spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, isAbsolute, join, relative, resolve } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import test from 'node:test'
import { apply, parseFrontmatter } from '../../dsh/index.js'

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

test('parseFrontmatter 支持单引号、双引号与 YAML 多行块', () => {
  const meta = parseFrontmatter([
    "name: 'mock-reality-check'",
    'description: >',
    '  First line of',
    '  folded description.',
    'notes: |',
    '  line one',
    '  line two',
    "escaped: 'it''s ok'",
  ].join('\n'))
  assert.equal(meta.name, 'mock-reality-check')
  assert.equal(meta.description, 'First line of folded description.')
  assert.equal(meta.notes, 'line one\nline two')
  assert.equal(meta.escaped, "it's ok")
})

test('parseFrontmatter 支持块标量缩进指示符与行尾注释', () => {
  const meta = parseFrontmatter([
    'description: >2',
    '  folded with',
    '  indent indicator',
    'quoted: "a: b" # trailing comment',
    "single: 'x # y' # comment",
    'plain: some value # comment',
    'hashy: value#notcomment',
    'literal: |2-',
    '  keep',
    '  lines',
  ].join('\n'))
  assert.equal(meta.description, 'folded with indent indicator')
  assert.equal(meta.quoted, 'a: b')
  assert.equal(meta.single, 'x # y')
  assert.equal(meta.plain, 'some value')
  assert.equal(meta.hashy, 'value#notcomment')
  assert.equal(meta.literal, 'keep\nlines')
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

function runNpmPack(packArgs, cwd) {
  if (process.env.npm_execpath) {
    return execFileSync(process.execPath, [process.env.npm_execpath, ...packArgs], { cwd, encoding: 'utf8' })
  }
  if (process.platform === 'win32') {
    return execFileSync(process.env.ComSpec || 'cmd.exe', ['/d', '/s', '/c', 'npm', ...packArgs], {
      cwd,
      encoding: 'utf8',
    })
  }
  return execFileSync('npm', packArgs, { cwd, encoding: 'utf8' })
}

test('完整插件包搬到中文空格目录后，真实扫描、变异与 UTF8 输出可用', async () => {
  const tempRoot = resolve(process.env.MRC_TEST_TMPDIR || tmpdir())
  mkdirSync(tempRoot, { recursive: true })
  // macOS tmpdir 经符号链接（/var→/private/var），import 解析真实路径，断言须用规范化路径
  const scratch = mkdtempSync(join(realpathSync(tempRoot), 'mrc-plugin-pack-'))
  const npmCache = process.env.MRC_NPM_CACHE || join(scratch, 'npm-cache')
  try {
    const packed = JSON.parse(
      runNpmPack(['pack', '--json', '--ignore-scripts', '--pack-destination', scratch, '--cache', npmCache], root)
    )[0]
    const paths = new Set(packed.files.map(file => file.path))
    for (const file of ['dsh/index.js', 'cordis.patch.yml', 'skills/mock-reality-check/SKILL.md',
      'skills/mock-reality-check/scripts/mrc.py', 'skills/mock-reality-check/scripts/mrc/contract.py',
      'skills/mock-reality-check/scripts/mrc/ts_lexer.py',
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
    // MRC_TEST_PYTHON 优先；否则探测 python / python3（部分环境只有 python3）
    const pythonCandidates = process.env.MRC_TEST_PYTHON
      ? [process.env.MRC_TEST_PYTHON]
      : ['python', 'python3']
    const probeErrors = []
    let python = null
    for (const candidate of pythonCandidates) {
      const probe = spawnSync(candidate, ['--version'], { encoding: 'utf8' })
      if (probe.error || probe.status !== 0) {
        probeErrors.push(`${candidate}: ${probe.error ? probe.error.message : `exit ${probe.status}`}`)
        continue
      }
      // 包内 verify 会用该解释器跑 pytest 基线，无 pytest 的解释器不可用
      const pytestProbe = spawnSync(candidate, ['-c', 'import pytest'], { encoding: 'utf8' })
      if (pytestProbe.error || pytestProbe.status !== 0) {
        probeErrors.push(`${candidate}: 无可用 pytest（请在该环境安装 pytest 或设置 MRC_TEST_PYTHON）`)
        continue
      }
      python = candidate
      break
    }
    assert.ok(python, `未找到可用 Python（可设置 MRC_TEST_PYTHON 指定装有 pytest 的解释器）：${probeErrors.join('; ')}`)
    const cli = join(installed, 'skills/mock-reality-check/scripts/mrc.py')
    const fixture = join(root, 'tests/fixtures/py_bad_repo')
    const out = join(scratch, 'report')
    const env = { ...process.env, PYTHONDONTWRITEBYTECODE: '1', PYTHONIOENCODING: 'cp1252' }
    const explain = spawnSync(python, [cli, 'explain', '--rule', 'MRC002'], { cwd: destination, env, encoding: 'utf8' })
    assert.equal(explain.status, 0, explain.error ? explain.error.message : explain.stderr)
    assert.ok(explain.stdout.includes('返回契约'))
    const verified = spawnSync(python, [cli, 'verify', fixture, '--target', 'billing/checkout.py',
      '--tests', 'tests/test_checkout.py', '--max-mutants', '2', '--out', out],
    { cwd: destination, env, encoding: 'utf8' })
    assert.equal(verified.status, 2, verified.error ? verified.error.message : (verified.stderr || verified.stdout))
    const report = JSON.parse(readFileSync(join(out, 'report.json'), 'utf8'))
    assert.ok(report.findings.some(finding => finding.rule_id === 'MRC001'))
    assert.ok(report.findings.some(finding => finding.rule_id === 'MRC002'))
    assert.equal(report.metrics.total_mutants, 2)
    assert.ok(readFileSync(join(out, 'report.md'), 'utf8').includes('MRC002'))
  } finally {
    const within = relative(realpathSync(tempRoot), scratch)
    assert.ok(within && !within.startsWith('..') && !isAbsolute(within))
    rmSync(scratch, { recursive: true, force: true })
  }
})
