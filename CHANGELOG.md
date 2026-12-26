# 更新记录

## 未发布

- **修复 editable install 下的变异误判**：优先导入工作副本的 Python 源码，支持 `src/`、`lib/` 与发现的多包源码目录；将 `PYTHONPATH` 中指向原仓库的路径改写到副本，避免测试仍运行未变异的原始代码。
- **增加 pytest 导入来源检查**：在主测试进程的会话结束时核对仍加载模块的 `__file__`。基线来源检查失败时保留报告并返回退出码 3；变异阶段检查失败或缺失结果时记为 `ERROR`，不产生存活变异发现。允许复用仓库内虚拟环境的依赖；非 pytest 自定义命令仅做路径改写，独立子进程及已卸载模块不在来源检查范围内。
- **修复 Python 字符串变异误报**：按 AST 节点位置修改目标运算符或返回值，正确换算 UTF-8 字节列，避免误改字符串、注释或同一行的其他表达式。
- **回归测试与说明**：新增 17 个用例，覆盖字符串与中文、多行文本、运算符位置、editable 导入、多包布局、`PYTHONPATH`、仓库内依赖以及基线和变异阶段的导入来源漂移；同步 README、Skill 与规则手册。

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
