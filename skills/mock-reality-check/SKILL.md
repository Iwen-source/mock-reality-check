---
name: mock-reality-check
description: "Deterministically audits unit tests for hallucinated mock targets, mock return-payload drift against real Python/TypeScript schemas (dataclass, Pydantic BaseModel, TypedDict, TS interface/type, return signatures), call-signature mismatches, self-mocking SUTs, hollow assertions, and surviving micro-mutants (fake green tests). Use IMMEDIATELY after writing or modifying unit tests that use mocks/patches/spies (unittest.mock, pytest-mock, monkeypatch, vi.mock, jest.mock, spyOn), when reviewing AI-generated test suites, or when diagnosing why tests pass in CI while production fails with AttributeError, KeyError, TypeError, or logic bugs."
---

# mock-reality-check（幻觉 Mock 与假测试处刑器）

## 何时必须触发

1. **Agent 写完或修改测试后（提交前必跑门禁）**：新增或修改了任何含 `patch`、`MagicMock`、`monkeypatch`、`vi.mock`、`jest.mock`、`spyOn`、`mockResolvedValue` 的单元测试。
2. **审查测试真伪**：排查测试是否存在“自欺欺人绿灯”（Mock 了已删除/未导出的幽灵符号、把裸 `dict` 当 `@dataclass` 返回、漏填必填字段、把被测函数自身 Mock 掉、或仅有 `assert res is not None` / 悬空 `expect(x);`）。
3. **排查“CI 全绿但线上报错”**：生产环境爆发 `AttributeError` / `KeyError` / `TypeError` 或分支逻辑故障，而对应单测却全部通过。

## 脚本定位与信任边界

所有命令均通过技能安装目录下的 `scripts/mrc.py` 执行（Python >= 3.10，零第三方运行时依赖）。只允许执行来自下方受信任技能安装根的扫描器，绝不把当前工作目录（`.`）当作技能目录兜底执行：

```bash
SKILL_DIR=""
for d in \
  '${CLAUDE_SKILL_DIR}' \
  "${DSH_SKILL_DIR:-}" \
  "./.agents/skills/mock-reality-check" \
  "./.claude/skills/mock-reality-check" \
  "./.workbuddy/skills/mock-reality-check" \
  "./skills/mock-reality-check" \
  "$HOME/.agents/skills/mock-reality-check" \
  "$HOME/.claude/skills/mock-reality-check" \
  "${CODEX_HOME:-$HOME/.codex}/skills/mock-reality-check" \
  "$HOME/.workbuddy/skills/mock-reality-check" \
  "$HOME/.gemini/config/skills/mock-reality-check" \
  "$HOME/.gemini/config/plugins/mock-reality-check/skills/mock-reality-check" \
  "$HOME/.gemini/antigravity/skills/mock-reality-check" \
  "${DSH_HOME:-$HOME/.dsh}/skills/mock-reality-check" \
  "$HOME/.dsh/skills/mock-reality-check"; do
  case "$d" in ""|*'$'*) continue ;; esac
  if [ -f "$d/scripts/mrc.py" ]; then
    SKILL_DIR="$d"
    break
  fi
done
if [ -z "$SKILL_DIR" ]; then
  echo "未定位到 mock-reality-check 技能安装目录，请检查安装路径" >&2
  exit 2
fi
```

## 标准闭环工作流（写测 → 静态契约对撞 → 沙盒微变异处刑 → 复核归零）

1. **快速静态契约扫描**（只读 AST 对撞，毫秒级完成，仅写入 `--out` 报告目录）：
   ```bash
   python "$SKILL_DIR/scripts/mrc.py" scan <repo> --out <repo>/.mrc/report
   ```
   - 仅审计本次 Git 改动涉及的测试文件：`--diff HEAD`（或 `--diff main`）。

2. **执行全量真伪门禁（静态契约 + 隔离沙盒微变异）**：
   ```bash
   python "$SKILL_DIR/scripts/mrc.py" verify <repo> --target <改动业务文件> --tests <对应测试文件> --out <repo>/.mrc/report
   ```
   - 脚本自动在 `<out>/../.sandbox` 隔离目录复制并注入单点业务破坏（翻转比较条件、反转布尔与算术运算符、破坏返回值），**绝不就地篡改用户工作区，也不污染系统临时盘**。
   - 自定义测试命令：加 `--cmd "pytest -q tests/test_order.py"`；限制最大变异体数量：加 `--max-mutants 25`。

3. **下钻单条违规证据与真实契约位置**：
   ```bash
   python "$SKILL_DIR/scripts/mrc.py" explain <repo> --finding F-001
   python "$SKILL_DIR/scripts/mrc.py" explain --rule MRC002
   ```

4. **按证据修复测试后复跑验收**：
   - 修复所有 `HIGH` 级违规（`MRC001`–`MRC003`、`MRC005`–`MRC007`），并对内部依赖补齐 `autospec=True`（消除 `MRC004`）。
   - 重新执行 `verify` 直至退出码为 `0`，将报告路径与变异击杀率附在答复中作为验收证据。

## 修复铁律（严禁违背）

1. **禁止篡改真实业务契约去迁就错误测试**：检出 `MRC002` / `MRC003` 时，必须以真实业务源码的模型定义与函数签名为准修正测试载荷，除非确认业务代码本身存在 Bug 并经用户同意。
2. **属性模型严禁用裸字典冒充**：真实函数返回 `@dataclass` / Pydantic `BaseModel` / `NamedTuple` 时，测试 Mock 必须返回真实模型实例，严禁塞裸 `dict`（会导致线上 `.attr` 访问抛 `AttributeError`）。
3. **内部 Patch 强制绑定 `autospec=True`**：Python 仓库内模块使用 `patch` / `patch.object` 时一律显式传 `autospec=True`，让签名漂移在测试运行期即刻暴露。
4. **严禁自 Mock 被测函数（SUT）**：测试业务函数时只准隔离下游 I/O 边界，严禁 Patch 被测函数自身。
5. **消灭存活变异体（`MRC007`）必须靠真实业务断言**：针对存活变异体暴露的未覆盖条件分支与返回值补充反向输入与精确值断言。

## 解读纪律与退出码

- **区分确定与疑似**：标记 `[可能]`（`certainty: POSSIBLE`，如从无类型注解函数体的 `return {...}` 推断出的字典键集合）需结合多分支返回核实；`DEFINITE` 为确定性契约冲突。
- **主动声明网络拦截器盲区**：当报告第 4 节提示使用了 `responses`、`respx`、`httpx_mock` 或 `MSW` 拦截跨仓外部 URL 时，须提醒结合外部服务 OpenAPI 规范核对载荷。
- **退出码**：`0` 通过；`1` 警告（仅存在低于 `--fail-on` 的 `MED` 项）；`2` 阻断（存在 `≥ --fail-on` 问题）；`3` 参数或基线执行错误。
- **参考手册**：`MRC001`–`MRC007` 详细判定规则、误报豁免边界与双语言修复示例见 [references/rules.md](references/rules.md)。
