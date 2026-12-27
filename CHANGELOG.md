# 更新记录

## 0.3.0 - 2026-12-27

### 破坏性 / 语义变更与迁移影响
- **参数错误退出码恢复为 3**：未知选项、缺失参数值等 argparse 错误不再返回 2（2 仅表示发现达到 `--fail-on`）；`--help` 仍为 0。仅 LOW 发现且阈值为 MED/HIGH 时返回 0，文档已明示。
- **显式空参数与非法数值直接报错**：空的 `--target`/`--tests`/`--cmd`/`--out`/`--diff`/仓库路径、非法 `--env` 名、`nan`/`inf` 及超限数值（`--max-mutants` 1..10000、`--max-mutant-timeout` ≤3600s、`--mutation-budget` ≤86400s）退出 3，不再静默回退为全部目标/自动探测。`--mutation-budget` 明确为软预算（仅变异启动前检查）。
- **凭据文件默认不复制**：除 `.env*`（含 `.env` 目录）外，`.npmrc`、`.pypirc`、`.netrc`、私钥名、`*.pem`/`*.key`/`*.p12`/`*.pfx`/`*.keystore`、`.docker/config.json` 默认排除，`--copy-dotenv` 一并放行。仓内符号链接一律解引用复制，副本写入不再经绝对链接写回原仓库。
- **资源上限**：扫描单文件 2MB、变异目标源文件 5MB、子进程输出有界头+尾捕获（各 64KB）、工作副本复制总量 1GiB；超限文件跳过并在报告盲区/`mutation_meta` 列明。

### 修复与加固
- **脱敏扩展（尽力而为）**：覆盖 `AWS_SECRET_ACCESS_KEY` 等复合键名、Basic/Bearer、URL 凭据、JWT、私钥块、`github_pat_`、Slack 等常见形态；发现证据、变异原行/变异行、分类说明与盲区文本一并脱敏；修复长输入下脱敏正则二次回溯。报告与文档明示脱敏不保证识别所有密钥。
- **变异分类不再只看 2KB 尾部**：改用有界头+尾输出判定 KILLED/ERROR；TS `return trueish` 不再被误变异为 `falseish`（词边界）；混合语言报错文案准确区分 `--target`/`--tests`/目标-测试不一致。
- **发现层盲区可见**：通用忽略目录（`build`/`dist`/`env`/`coverage`/`.tmp`）内源码类文件、测试目录未分类文件、超限文件、未下降仓内目录链接均计数并列样本；测试目录内含真实测试定义的文件识别为测试。Markdown 报告对发现标题/详情/修复提示与盲区文件名做注入转义。
- **健壮性**：不可读/缺失源码、深层嵌套载荷、基线删除变异目标、git 缺失/超时/超大输出、盲区文件不可读均降级为盲区/ERROR/明确报错，不再崩溃丢报告；`posonly` 参数同名关键字不再误报重复绑定；DSH frontmatter 支持块标量缩进指示符与引号标量行尾注释。
- **CI 与工程化**：修复 ruff `E9,F,B` 下 B023×2/B011（闭包改为显式参数函数，非关门禁）；lint/wheel 拆为独立 job 不再掩盖矩阵结果；`package.json` 增加 Node `engines >=18`；测试套件消除 venv/`python` 命令环境假设（`MRC_TEST_PYTHON` 或探测 `python`/`python3`）。

### 此前未发布内容（随 0.3.0 一并发布）

- **修复 editable install 下的变异误判**：优先导入工作副本的 Python 源码，支持 `src/`、`lib/` 与发现的多包源码目录；将 `PYTHONPATH` 中指向原仓库的路径改写到副本，避免测试仍运行未变异的原始代码。
- **增加 pytest 导入来源检查**：在主测试进程的会话结束时核对仍加载模块的 `__file__`（路径统一 `.resolve()` 规范化）。基线来源检查失败时保留报告并返回退出码 3；变异阶段检查失败或缺失结果时记为 `ERROR`，不产生存活变异发现。允许复用仓库内虚拟环境的依赖；非 pytest 自定义命令仅做路径改写（精准按可执行名或 `-m pytest` 判定，避免子串误判），独立子进程及已卸载模块不在来源检查范围内。
- **修复 Python 变异生成器优先级与多行 `if` 守卫（P0-01 / P1-07）**：`ast.If` 仅按条件表达式 `node.test` 单行范围生成 `GUARD_NEGATE`，恢复对常规多行 `if`/`elif` 生效；引入算子优先级表（`COND_FLIP > LOGIC_OP_FLIP > ARITH_OP_FLIP > BOOL_CONST_FLIP > GUARD_NEGATE > RETURN_SABOTAGE`），防止单行 `return <expr>` 被粗粒度 `return None` 吞噬；补齐 `in`/`/`/`//`/`%` 算子并过滤字符串/序列拼接与乘法及 `path / "sub"` 造成的虚假 `KILLED`。
- **修复 `--diff` 增量审查三条漏检路径（P0-02）**：接入 `git rev-parse --show-prefix` 兼容 monorepo 子目录执行；纯删行 hunk（`+start,0`）保留文件与锚点行以捕获删字段契约漂移与删断言；`MRC005`/`MRC006` 按测试函数起止行区间交集判定。
- **修复 `_resolve_schema` 去重与契约校验漏洞（P0-03 / P1-01）**：短名回退按 `qualified_name` 去重并在索引阶段预解析模块限定注解（如 `models.User`）；修正 `Literal` 布尔与整数严格类型比对、非 Optional 返回 `None` 拦截、嵌套 Schema `access_mode` 与基础类型对称校验，以及位置+关键字参数重复绑定检测。
- **补齐符号链接安全边界、目录剪枝与 Windows `--cmd` 解析（P0-04 / P0-05 / P2-01）**：`discover_repo` 改用 `os.walk` 提前剪枝忽略目录并拦截仓外/悬空符号链接（计入盲区）；工作副本复制跳过仓外/悬空/循环 symlink，POSIX 清理改用 `unlink()`；Windows 下 `--cmd` 正确剥离引号参数。
- **强化 Python 与 TS/JS 静态准确率（P1-02 ~ P1-06）**：
  - Python：修复嵌套函数污染 `inferred_dict_keys`、`dataclass.field()` 必填判定、`InitVar` 跳过、`Union[None, Literal[...]]` 保留枚举与多继承 MRO 左优先顺序；消除 `monkeypatch.setattr` 误报 `MRC004` 与 `self.assertTrue(expr)` 误报弱断言；支持 `AsyncMock` `assert_awaited*` 族、无 `as m` 的 `patch` 弱断言检测、两阶段 DFS 遍历、别名 `patch` 的 `MRC005` 识别、`conftest` 全局 fixture 与 `@pytest.mark.parametrize` 排除、类级 `@patch`、关键字 `patch(target=...)`、`new=`、`mocker.spy` 与 `patch.multiple`/`patch.dict`。
  - TS/JS：抽取共享 `ts_lexer.py`，`strip_ts_comments` 支持正则字面量（防止 `/[/*]/` 清空整文件）与模板字符串 `${...}` 嵌套栈；统一在所有正则扫描前过滤字符串区间；支持 `let spy;` + `beforeEach` 赋值、链式 `.mock*Once` 全量检查、嵌套 `unknown_payloads` 计数、`export { a as b }` 函数/类映射、混合导入、`tsconfig` `extends` 继承与精确路径别名、嵌套括号 `it.each(...)` 及 `resolves.not` 判定；TS 变异改用 `.split("\n")` 防止 `\u2028` 行偏移错位。
- **报告、CI 与工程化加固（P2-02 ~ P2-04）**：统一 Markdown 内联代码 `_md_code_span` 安全转义；`--diff` 正常跳过的 `conftest.py` 不再计入 `skipped_conftest_files`；`explain --finding` 增加 JSON 结构校验；CI `ruff` 扩展为 `E9,F,B`；`tests/plugin/package.test.mjs` 解耦 `npm_execpath` 与仓库根临时目录；`dsh/index.js` 支持单引号与 YAML 多行 frontmatter。

## 0.2.1 - 2026-12-20

- **混合仓库默认 `verify` 修复**：未指定 `--target` 时，按探测到的测试运行器自动筛选对应语言源文件，并在 Markdown 与 JSON 报告中同时列明跳过的异语言源文件清单（`skipped_other_lang_sources`）。
- **统计口径澄清**：`unresolved_mocks` 改为真实求和 `unresolved_targets + ts_unresolved_mocks`；`total_unknowns` 排除子计数 `undeclared_alias_mocks` 与 `rejected_value_mocks` 并在报告中明示口径。
- **测试与文档**：E2E 锁死 `py_bad_repo` 与 `ts_bad_repo` 全规则精确计数；补充 `0.2.x` 技术更新博客与系统架构图（`docs/blog-v0.2-release.md`）。

## 0.2.0 - 2026-12-20

### 破坏性 / 语义变更与迁移影响
- **退出码与计分口径**：`TIMEOUT` 与启发式识别的 `ERROR` 不再计入击杀，统一分母公式 `KILLED / (KILLED + SURVIVED + TIMEOUT + ERROR)`；`--max-mutants <= 0` 报错退出 3；零候选或全部变异均为 `TIMEOUT`/`ERROR`/`SKIPPED`（无有效结论）时返回退出码 1（不再返回 0）。
- **工作副本安全边界**：默认启用跨平台必需环境变量白名单（`--env NAME` 显式放行，报告仅列变量名），默认排除 `.env*`（`--copy-dotenv` 显式启用），默认全复制模式不共享原仓库目录（`--share-deps` 可显式启用根级 `node_modules`/`.cache`/`.turbo` 链接，嵌套 `node_modules` 跳过并在报告清单中明示）。全仓入口移除「隔离沙盒 / Isolated sandbox」措辞。
- **JSON Schema 1.1**：`report.json` 新增 `report_meta`、`mutation_meta`、`metrics.resolved_mocks`、`metrics.unresolved_mocks`（满足 `checked_mocks == resolved_mocks + unresolved_mocks`）、`metrics.unknown_counts_by_level`、`mutants[].exit_code` / `output_tail`（脱敏）/ `classification_note`（启发式标注 `[POSSIBLE]`）；`repo` 字段改为相对仓库名不泄漏本机绝对路径。
- **`--diff` 行级与契约感知**：`--diff` 精确到改动行并纳入未跟踪文件，修复中文路径 `git` 引号转义（`core.quotepath=false`）；仅修改源码契约/签名时，未改动的测试文件上的契约漂移发现（MRC001/MRC002/MRC003）不再被抑制。

### 覆盖扩展与工程化
- **Python**：纳入 `conftest.py`（含类内 fixture）Mock 审计并追踪模块级 `.start()`；支持基类 Schema 继承合并、排除 `ClassVar`、同名 Schema 冲突保护、解析 `patch` 别名、防止本地 `def patch` 误认、仓库模块优先于外部前缀、疑似拼错顶层包名报 `POSSIBLE` MRC001、跳过 pytest fixture 装饰器占位、`create=True` 降级 `POSSIBLE`。
- **TypeScript / JavaScript**：索引类方法与单参无括号箭头、合并 `interface extends`（防跨文件同名短名串话）、修正 `T | undefined` 必填判定、字符串字面量防护、支持 `mockImplementation` / `beforeEach` / `Class.prototype` `spyOn`（含幽灵方法 MRC001）/ 调用 matcher 家族；`mockRejectedValue`、未声明 `@/`、CommonJS 与重导出计入盲区。
- **变异健壮性与 CI**：按文件确定性轮询抽样；单变异超时封顶、总预算（`--mutation-budget`）与进程组回收；基线失败或无运行器时保留静态报告与 `mutation_meta`；按目标语言与结构化 `package.json` 探测运行器并加 `npx --no-install`（混合语言目标明确报错，TS 无运行器不静默回退 pytest）；字节级无损还原源文件；TS 变异规范化 CRLF 并跳过注释/字符串/泛型；CI Actions pin 真实 SHA 与依赖版本、增加 ruff 检查、补齐 TS clean 变异 E2E 与精确集合断言。

## 0.1.1 - 2026-12-19

- 完善 DSH 安装路径、技能资源定位及卸载重载行为。
- 补充下载包与安装后实际 CLI 验证，修复 Windows 非 UTF-8 输出兼容问题。
- 将 README、Skill 和规则说明改为中文，明确 TS/JS 解析范围、测试依赖、工作副本共享边界及变异分数含义。
- 统一插件与 Python 包版本，保留现有静态规则和变异实现。

## 0.1.0 - 2026-12-19

- 首次提供 Python 与 TypeScript/JavaScript Mock 契约、调用断言及弱断言扫描。
- 提供有限微变异执行器与 Markdown/JSON 报告。
- 提供 Agent Skill、DSH 适配器与独立 Python CLI。
