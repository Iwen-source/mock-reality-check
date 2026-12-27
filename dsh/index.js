// DeepSeek Harness (dsh) plugin adapter for the mock-reality-check skill.
//
// Mounted through the package.json `dsh.bundle` manifest (cordis.patch.yml).
// Registers skills/mock-reality-check/SKILL.md as a DSH skill so the package
// installs cleanly through `dsh plugin add`, the desktop plugin installer,
// and dsh-market. Read-only by design: reads only the bundled SKILL.md.
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const PLUGIN_DIR = dirname(dirname(fileURLToPath(import.meta.url)))
const SKILL_DIR = join(PLUGIN_DIR, 'skills', 'mock-reality-check')
const SKILL_DIR_TOKEN = "'${CLAUDE_SKILL_DIR}'"
const FRONTMATTER = /^\uFEFF?---\r?\n([\s\S]*?)\r?\n---\r?\n?/u

export function parseFrontmatter(block) {
  const meta = {}
  const lines = block.split(/\r?\n/u)
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i]
    const match = /^([A-Za-z][\w-]*):\s*(.*)$/u.exec(line)
    if (!match) continue
    const key = match[1]
    const raw = match[2].trim()
    // YAML 块标量头：>| 后可跟 chomping (+/-) 与缩进指示符 (1-9)，顺序可互换，如 >2、>-2、|2-
    const blockHead = /^([>|])(?:[+-]?[1-9]?|[1-9][+-]?)(?:\s+#.*)?$/u.exec(raw)
    if (blockHead) {
      const folded = blockHead[1] === '>'
      const parts = []
      while (i + 1 < lines.length && (/^\s+\S/u.test(lines[i + 1]) || lines[i + 1].trim() === '')) {
        i++
        const trimmed = lines[i].trim()
        if (trimmed === '' && parts.length === 0) continue
        parts.push(trimmed)
      }
      while (parts.length > 0 && parts[parts.length - 1] === '') parts.pop()
      meta[key] = folded ? parts.join(' ').replace(/\s+/gu, ' ').trim() : parts.join('\n')
      continue
    }
    if (raw.startsWith('"')) {
      // 双引号标量后可跟行尾注释：description: "a: b" # comment
      const quoted = /^("(?:[^"\\]|\\.)*")\s*(?:#.*)?$/u.exec(raw)
      if (quoted) {
        try {
          meta[key] = JSON.parse(quoted[1])
          continue
        } catch {
          // fall through to plain value
        }
      }
    }
    if (raw.startsWith("'")) {
      const quoted = /^('(?:[^']|'')*')\s*(?:#.*)?$/u.exec(raw)
      if (quoted) {
        meta[key] = quoted[1].slice(1, -1).replaceAll("''", "'")
        continue
      }
    }
    // plain 标量：空格 + # 起为行尾注释（值内无空格的 # 保留）
    meta[key] = raw.replace(/\s+#.*$/u, '').trim()
  }
  return meta
}

export function loadSkill(skillDir = SKILL_DIR) {
  const text = readFileSync(join(skillDir, 'SKILL.md'), 'utf8')
  const match = FRONTMATTER.exec(text)
  const meta = match ? parseFrontmatter(match[1]) : {}
  let content = match ? text.slice(match[0].length) : text
  const portable = skillDir.replaceAll('\\', '/')
  if (!/['$`"]/u.test(portable)) {
    content = content.replaceAll(SKILL_DIR_TOKEN, `'${portable}'`)
  }
  return {
    name: meta.name || 'mock-reality-check',
    description:
      meta.description ||
      'Audit unit tests with deterministic static checks for hallucinated mocks, schema drift, and hollow assertions, plus working-copy micro-mutation checks.',
    whenToUse: meta.description || undefined,
    source: 'custom',
    path: join(skillDir, 'SKILL.md'),
    resourceBase: { kind: 'directory', path: skillDir },
    invocation: { modelInvocable: true, userInvocable: true },
    content: `本次安装的 Skill 根目录（JSON 字符串）：${JSON.stringify(portable)}。\n` +
      'scripts/ 和 references/ 均相对此目录；业务仓库是单独的审查目标。\n' +
      '静态扫描需要 Python 3.10+；mutate/verify 还会执行目标项目的测试，需要项目依赖和可信代码。工作副本不是安全隔离环境。\n\n' + content,
  }
}

export const name = 'mock-reality-check'
export const inject = ['skills']

const registeredByName = new WeakMap()

function logError(ctx, message) {
  if (typeof ctx?.logger?.error === 'function') {
    ctx.logger.error(message)
  } else {
    ctx?.logger?.warn?.(message)
  }
}

function alreadyRegistered(registry, skillName) {
  const owned = registeredByName.get(registry)
  return owned !== undefined && owned.has(skillName)
}

function remember(registry, skillName) {
  const owned = registeredByName.get(registry)
  if (owned !== undefined) {
    owned.add(skillName)
    return
  }
  registeredByName.set(registry, new Set([skillName]))
}

export function apply(ctx) {
  if (!ctx?.skills || typeof ctx.skills.register !== 'function') {
    logError(ctx, '[mock-reality-check] 宿主无 skills 注册表：技能未注册，请检查 DSH 版本')
    return
  }
  let skill
  try {
    skill = loadSkill()
  } catch (error) {
    logError(ctx, `[mock-reality-check] 无法读取 SKILL.md（${error.message}）：技能未注册`)
    return
  }
  if (alreadyRegistered(ctx.skills, name) || alreadyRegistered(ctx.skills, skill.name)) {
    ctx.logger?.warn?.('[mock-reality-check] 本次加载已注册过该技能，跳过重复注册')
    return
  }
  try {
    ctx.skills.register(skill)
  } catch (error) {
    logError(
      ctx,
      `[mock-reality-check] 技能注册失败（${error.message}）：请检查 DSH 版本，或移走手工安装的同名目录`
    )
    return
  }
  remember(ctx.skills, name)
  remember(ctx.skills, skill.name)
  // 卸载时释放幂等记录，使同一宿主注册表能够重新加载插件。
  ctx.effect?.(() => () => registeredByName.delete(ctx.skills))
}
