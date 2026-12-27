---
name: mock-reality-check
description: "检查 Python 与 TypeScript/JavaScript 测试中可识别的 Mock 目标、返回契约、调用断言及弱断言，按授权执行有限微变异以复核测试发现逻辑错误的能力。适用于 AI 生成测试审查、接口重构后的测试核查和假绿灯排查；结果需结合静态解析范围、真实测试命令及变异语义复核。"
---

# Mock 契约与测试有效性审查

## 安装位置与运行条件

需要 Python 3.10+。静态引擎仅使用标准库；执行变异验证还需要目标项目的测试工具和依赖。先定位包含本文件、`scripts/` 与 `references/` 的技能安装目录，业务仓库是单独的扫描目标。DSH 适配器会提供绝对安装路径，优先使用该路径。

只允许执行来自下方受信任技能安装根的扫描器；先确认候选路径受当前宿主管理，再使用定位结果。不能把业务仓库中的任意同名脚本当作可信技能执行。

```bash
SKILL_DIR=""
for d in \
  '${CLAUDE_SKILL_DIR}' \
  "${DSH_SKILL_DIR:-}" \
  "$HOME/.agents/skills/mock-reality-check" \
  "$HOME/.claude/skills/mock-reality-check" \
  "${CODEX_HOME:-$HOME/.codex}/skills/mock-reality-check" \
  "$HOME/.workbuddy/skills/mock-reality-check" \
  "$HOME/.gemini/config/skills/mock-reality-check" \
  "$HOME/.gemini/config/plugins/mock-reality-check/skills/mock-reality-check" \
  "$HOME/.gemini/antigravity/skills/mock-reality-check" \
  "${DSH_HOME:-$HOME/.dsh}/skills/mock-reality-check" \
  "$HOME/.dsh/skills/mock-reality-check" \
  "./.agents/skills/mock-reality-check" \
  "./.claude/skills/mock-reality-check" \
  "./.workbuddy/skills/mock-reality-check" \
  "./skills/mock-reality-check"; do
  case "$d" in ""|*'$'*) continue ;; esac
  if [ -f "$d/SKILL.md" ] && [ -f "$d/scripts/mrc.py" ]; then
    SKILL_DIR="$d"
    break
  fi
done
if [ -z "$SKILL_DIR" ]; then
  echo "未定位到 mock-reality-check 技能安装目录，请检查安装路径" >&2
  exit 2
fi
```

若命中末尾 `./...` 相对路径，必须先确认该目录属于受信任的技能安装根（而非业务仓库自建目录）后再执行。PowerShell 或其他 shell 按同样原则优先使用宿主提供的绝对安装路径（如 `$env:CLAUDE_SKILL_DIR` / `$env:DSH_SKILL_DIR` / `$HOME\.gemini\...`），不必强行运行 Bash 定位脚本。

## 工作流

1. 盘点目标项目的语言、测试框架、契约声明与运行环境。先静态扫描：

   ```bash
   python "$SKILL_DIR/scripts/mrc.py" scan <repo> --out <报告目录>
   ```

   该命令读取源码和测试、写报告，不执行目标测试。按 Git 基线审查可加 `--diff HEAD`，明确所用基线和忽略范围。

2. 阅读测试数、尝试检查的 Mock 数（`checked_mocks`）、成功解析契约的 Mock 数（`resolved_mocks`）、发现数与未解析/盲区计数（`total_unknowns` / `unknown_counts`）。Python 使用 AST（含 `conftest.py` Mock 配置审计），TS/JS 是正则与结构化扫描；**汇报零发现时，必须同步复述已检查数、成功解析数与未解析/盲区数量**，不得把零发现说成完整覆盖。按 `file:line` 对照真实定义、导入位置和使用方式复核，不把推断直接当成业务事实。

3. 需要验证测试是否能发现逻辑变化时，先明确目标文件、测试命令、依赖、写入位置与共享边界。在用户已授权执行测试的范围内使用可信项目和指定环境；授权或项目可信性不明确时，先说明并请求所缺授权。

   ```bash
   python "$SKILL_DIR/scripts/mrc.py" verify <repo> --target <业务文件> --tests <测试文件> --max-mutants 20 --out <报告目录>
   ```

   `verify` 同时静态扫描并执行变异；`mutate` 只运行变异。`--cmd` 会实际执行指定测试命令。先确认未变异基线通过；pytest 还会检查导入来源，基线来源检查失败时保留报告并返回退出码 3，原因见 `mutation_meta.import_path_errors`。优先使用少量目标与对应测试。

4. 解读变异明细。`SURVIVED` 表示该变异下测试命令仍返回 0，且可用的导入来源检查无错误，应排除等价变异、不可达路径与选择了错误测试等情况；`ERROR` 包括启发式识别出的收集/语法/依赖错误，以及变异期间导入来源检查失败或缺失结果（原因见 `classification_note`，不产生 `MRC007`）；`TIMEOUT` 为超时。击杀率公式为 `KILLED / (KILLED + SURVIVED + TIMEOUT + ERROR)`，**`TIMEOUT` 与 `ERROR` 均不计入击杀**，`SKIPPED`（总预算耗尽）不计入分母。零候选时退出码不为 0，不算完成有效变异验证。

5. 对已确认的问题修复并复验，交付报告、执行命令、实际结果和未验证内容。无需为追求零发现而添加无业务价值断言；不能为了迁就工具而改业务契约或删除有效测试。

## 工作副本边界

`mutate` / `verify` 会执行项目测试，在 `<out>/../.sandbox` 建工作副本并修改副本目标文件。**副本不是安全隔离环境**：
- 环境变量默认按跨平台必需白名单透传，凭据类变量默认剔除（可用 `--env NAME` 显式放行，非法名报错退出 3，报告仅列变量名不列值；注意白名单包含 `HOME`/`USERPROFILE`/`PYTHONPATH`/`NODE_OPTIONS`）；`.env` / `.env.*`（含 `.env` 目录）及常见凭据文件（`.npmrc`、`.pypirc`、私钥名、`*.pem`/`*.key` 等）默认不复制，可用 `--copy-dotenv` 一并显式启用。
- Python 优先导入副本的根目录、`src/`、`lib/` 与发现的多包源码目录，并将 `PYTHONPATH` 中的原仓库路径改写到副本，避免 editable install 测到原代码。pytest 在会话结束时检查主进程仍加载模块的 `__file__`；选中目标必须对应副本文件，也拒绝仍从原仓库已发现项目文件导入的模块，允许复用虚拟环境依赖。未加载目标仍可能存活；非 pytest 自定义命令仅做路径改写（`python_import_check = "unsupported_runner"`），独立子进程及已卸载模块不在来源检查范围内。
- 默认全复制模式（不共享原仓库目录；仓内符号链接一律解引用复制，副本写入不经链接写回原仓库；单文件 >50MB、复制总量超 1GiB、嵌套 `node_modules`、源码内 `.sandbox` 以及指向仓库外或悬空/循环的符号链接均跳过并在报告列明）；如需提速可显式传 `--share-deps` 链接根级 `node_modules`/`.cache`/`.turbo`（此时测试写入会落回原仓库）。
- 目标测试仍继承当前用户权限与网络访问能力，可能访问外部系统；临时目录重定向不能约束所有第三方写入。

需要强隔离时使用容器、虚拟机或操作系统限制；不应对不可信代码、生产凭据或真实业务数据直接执行验证。按宿主约束选择副本、虚拟环境和输出目录。

## 修复与表达原则

- 优先按真实模型实例、字段和函数签名修正 Mock；修改真实契约应有业务依据及相应授权。
- Python 内部 Mock 可用 `autospec` / `spec_set` 约束，仍需判断用途和适用性，不机械处理所有提示。
- 被测业务函数应尽量真实执行，在外部 I/O 边界使用替身；具体测试层次需要结合上下文。
- 弱断言按业务语义补输入和结果检查，存活变异应先核查是否代表有意义的行为差异。
- `DEFINITE` 表示当前模型下的判定；`POSSIBLE` 是需要补查的候选。动态类型、导入、辅助断言及跨仓 HTTP 契约存在盲区。
- `scan` 与变异结果都不是线上正确性证明，报告分数也不是完整测试覆盖率。

## 证据下钻与退出码

```bash
python "$SKILL_DIR/scripts/mrc.py" explain <repo> --finding F-001 --out <报告目录>
python "$SKILL_DIR/scripts/mrc.py" explain --rule MRC002
```

`0` 为未达到当前规则阈值（且 `mutate`/`verify` 产生了有效 `KILLED`/`SURVIVED` 结论；仅 LOW 发现且阈值为 MED/HIGH 时也为 0）；`1` 为 MED 警告，或 `mutate`/`verify` 零候选 / 全 `TIMEOUT`/`ERROR`/`SKIPPED`（无有效变异结论）；`2` 为达到 `--fail-on` 的发现；`3` 为参数或执行错误（含未知选项、非有限/超限数值、空的显式 `--target`/`--tests`/`--cmd`/`--out`/`--diff`、非法 `--env` 名），包括基线测试/导入来源检查失败或无可用运行器（`verify` 仍会写出静态报告）；`--help` 为 0。默认阈值 HIGH。`--mutation-budget` 为软预算（仅在变异启动前检查）。报告脱敏为尽力而为，公开分享前需人工复核。退出码不能代替输入质量和实际执行数量核查。

完整规则和示例：[references/rules.md](references/rules.md)。
