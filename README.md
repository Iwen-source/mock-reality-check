# mock-reality-check

**给 Python 和 TypeScript / JavaScript 项目检查 Mock 契约与测试断言的 Agent Skill，也可作为 DSH 插件或独立 Python CLI 使用。**

它帮助发现：测试 Mock 了不存在的符号、返回数据与源码模型不一致、调用断言仍使用旧签名，或改坏业务逻辑后测试依然通过。每项发现提供文件、行号及修复提示，输出 Markdown 和 JSON。

工具包含两层：`scan` 做静态分析；`mutate` / `verify` 生成有限数量的变异并执行项目测试。Python 使用标准库 AST；TS/JS 使用正则与结构化扫描，不是完整编译器或类型检查器。它只能检查已识别的写法，零发现不代表所有测试都可靠。

## 项目架构

### 接入与分析架构

Skill 负责指导 Agent 选择检查范围、运行工具并复核结果；Python 引擎负责静态提取、规则检查、变异执行和报告生成。DSH 适配器只注册随包提供的 Skill，安装插件时不会自动运行项目测试。

```mermaid
flowchart LR
    User["开发者 / CI / Agent 宿主"] --> Access

    subgraph Access["接入与编排层"]
        Adapter["dsh/index.js<br/>DSH 插件注册"]
        Skill["SKILL.md<br/>审查边界与结果复核"]
        CLI["cli.py<br/>scan / mutate / verify / explain"]
        Adapter -.->|"注册技能"| Skill
        Skill -.->|"按授权调用"| CLI
    end

    CLI --> Discover["discover.py<br/>源码 · 测试 · Git 改动范围"]

    subgraph Static["静态契约分析层 (scripts/mrc/)"]
        PY["py_indexer.py + py_auditor.py<br/>Python AST 索引与断言检查"]
        TS["ts_indexer.py + ts_auditor.py<br/>TS / JS 结构化扫描"]
        Contract["contract.py + models.py<br/>符号存在性 · 载荷 · 签名核对"]
        PY --> Contract
        TS --> Contract
    end

    subgraph Mutation["有限变异验证层"]
        Mutator["mutator.py<br/>工作副本 · 逐项变异 · 字节还原"]
        Tests["目标项目测试进程<br/>基线检查 + 变异后执行"]
        Mutator <-->|"运行测试 / 退出码"| Tests
    end

    Discover -->|"scan / verify"| Static
    Discover -->|"mutate / verify"| Mutation
    Contract --> Report["report.py (AuditSummary)<br/>report.md / report.json + 退出码"]
    Mutator --> Report
    CLI -->|"explain"| Report
```

图中实线表示调用或数据流，虚线表示 Agent 根据 Skill 执行操作。静态层只分析能识别的源码与测试写法；变异层在工作副本中实际执行测试，不提供安全隔离。

### 一次审查的执行流程

`verify` 按顺序运行静态检查和变异验证；`scan` 只运行静态检查，`mutate` 直接进入变异阶段。`explain` 单独读取规则说明或已有报告，不启动测试。

```mermaid
flowchart TD
    Start["选择命令与审查范围"] --> Command{"命令"}
    Command -->|"explain"| Explain["读取规则说明或已有发现"]
    Explain --> Text["输出解释"]

    Command -->|"scan / verify"| Static["发现文件、建立索引<br/>检查 Mock 契约与断言"]
    Static --> NeedMutation{"当前是 verify？"}
    NeedMutation -->|"否：scan"| Merge["汇总当前发现与指标"]
    NeedMutation -->|"是"| Candidates["按目标文件和改动行生成候选"]
    Command -->|"mutate"| Candidates

    Candidates --> HasCandidates{"存在候选？"}
    HasCandidates -->|"否"| Merge
    HasCandidates -->|"是"| Copy["创建工作副本"]
    Copy --> Baseline["运行未变异基线测试<br/>执行可用的导入来源检查"]
    Baseline --> Pass{"基线检查通过？"}
    Pass -->|"否或执行出错"| Error["清理工作副本并保留报告<br/>返回执行错误，退出码 3"]
    Pass -->|"是"| Inject["改写一个候选位置"]
    Inject --> Run["运行所选测试"]
    Run --> Status{"测试结果与可用的导入检查"}
    Status -->|"测试通过且导入检查无错误"| Survived["SURVIVED<br/>记录 MRC007，需复核变异语义"]
    Status -->|"断言失败且导入检查无错误"| Killed["KILLED<br/>留存退出码与脱敏输出尾部"]
    Status -->|"收集/语法/OOM/导入检查失败"| MutErr["ERROR<br/>保留分类说明，不计入击杀"]
    Status -->|"超时"| Timeout["TIMEOUT<br/>单独记录，不计入击杀"]
    Survived --> Restore["字节级还原文件并清理字节码"]
    Killed --> Restore
    MutErr --> Restore
    Timeout --> Restore
    Restore --> More{"还有候选？"}
    More -->|"是"| Inject
    More -->|"否"| Cleanup["清理工作副本"]
    Cleanup --> Merge
    Merge --> Output["写出 report.md / report.json<br/>按发现及阈值返回退出码"]
```

没有候选时会跳过测试执行，在报告中显式警告且退出码不为 0（不构成变异验证）。基线测试或导入来源检查失败时停止变异、保留静态发现写入报告并返回退出码 3；变异期间导入检查失败或缺失结果时记为 `ERROR`。来源检查覆盖 pytest 主测试进程，具体边界见下文。`SURVIVED` 需要排查覆盖缺口、等价变异与不可达路径，`ERROR` 与 `TIMEOUT` 单列且不计入击杀。

### 核心代码导航

| 模块 | 职责 |
| --- | --- |
| [SKILL.md](skills/mock-reality-check/SKILL.md) | Agent 审查步骤、执行边界与结果复核 |
| [dsh/index.js](dsh/index.js) | 注册技能、提供安装路径与资源目录、处理卸载重载 |
| [cli.py](skills/mock-reality-check/scripts/mrc/cli.py) | 命令编排、结果汇总与退出码 |
| [discover.py](skills/mock-reality-check/scripts/mrc/discover.py) | 发现源码和测试文件、读取 Git 改动行 |
| [py_indexer.py](skills/mock-reality-check/scripts/mrc/py_indexer.py) / [py_auditor.py](skills/mock-reality-check/scripts/mrc/py_auditor.py) | Python 契约提取、Mock 绑定及断言审计 |
| [ts_lexer.py](skills/mock-reality-check/scripts/mrc/ts_lexer.py) | TS / JS 注释、字符串、模板 `${...}`、正则字面量与平衡括号共享词法工具 |
| [ts_indexer.py](skills/mock-reality-check/scripts/mrc/ts_indexer.py) / [ts_auditor.py](skills/mock-reality-check/scripts/mrc/ts_auditor.py) | TS / JS 可识别写法的索引与检查 |
| [models.py](skills/mock-reality-check/scripts/mrc/models.py) / [contract.py](skills/mock-reality-check/scripts/mrc/contract.py) | 共享数据结构、返回载荷与调用签名核对 |
| [mutator.py](skills/mock-reality-check/scripts/mrc/mutator.py) | 变异候选、工作副本、测试执行和清理 |
| [report.py](skills/mock-reality-check/scripts/mrc/report.py) | Markdown / JSON 输出与规则说明 |

## 看一个具体问题

```python
# 真实源码
@dataclass
class Account:
    id: int
    email: str

def get_account() -> Account:
    ...

# 测试中的替身：字段名和访问方式都可能与业务不一致
mock_get_account.return_value = {"user_id": 7}
```

对于能解析到的模型和 Mock 绑定，静态层会核对字段和返回方式。修复时优先构造真实模型实例，并按业务行为断言结果，而不是为了让报告归零而修改业务契约。

## 安装

### DeepSeek Harness / DSH

```bash
dsh plugin add github:Iwen-source/mock-reality-check
```

插件包含完整 Skill、Python 脚本与规则文档，安装后由适配器注册到 DSH 的技能目录。需要 **Python 3.10+**；静态引擎仅使用 Python 标准库，不要求 Node 或 Python 第三方运行依赖。DSH 自身的运行依赖由宿主提供。

安装后可发送：

```text
使用 mock-reality-check 审查 <项目绝对路径> 的测试。
先定位技能安装路径并运行 scan，解释证据与盲区。
若需要执行 mutate/verify，先说明目标测试、依赖和工作副本的共享边界，
按本次授权使用可信项目与指定环境，不要运行未知来源的测试命令。
```

执行 Python 项目的变异验证通常需要在所选环境安装 `pytest` 和项目自己的测试依赖；TS/JS 需要该项目可运行的 Node 测试工具和依赖。插件注册成功不等于这些依赖已经就绪。

DSH 市场由独立维护者审核收录；GitHub 安装与发行包下载可以先使用，是否已在市场展示以收录申请状态为准。

### 其他 Agent 宿主

```bash
git clone https://github.com/Iwen-source/mock-reality-check.git
```

将 `skills/mock-reality-check` **整个目录**放到宿主支持的技能目录，保留 `SKILL.md`、`scripts/` 和 `references/` 的相对位置。各宿主的发现和刷新方式以其配置为准。

### 独立 Python CLI

在自己选择的虚拟环境中安装：

```bash
python -m pip install git+https://github.com/Iwen-source/mock-reality-check.git
mrc explain --rule MRC002
mrc scan /path/to/repo --out /path/to/reports
```

也可下载 GitHub Release 中的 wheel 安装后使用 `mrc`，或直接运行仓库中的 `skills/mock-reality-check/scripts/mrc.py`。

## 常用命令

```bash
# 静态扫描：读取源码与测试，写报告；不执行目标项目测试
python skills/mock-reality-check/scripts/mrc.py scan /path/to/repo --out /path/to/reports

# 根据 Git 基线按改动行（含未跟踪文件）限制静态审查范围
python skills/mock-reality-check/scripts/mrc.py scan /path/to/repo --diff HEAD --out /path/to/reports

# 静态检查 + 执行工作副本中的目标测试（可加 --env / --no-share / --max-mutant-timeout / --mutation-budget）
python skills/mock-reality-check/scripts/mrc.py verify /path/to/repo --target billing/checkout.py --tests tests/test_checkout.py --max-mutants 20 --out /path/to/reports

# 单独运行变异验证，或解释规则/已有发现
python skills/mock-reality-check/scripts/mrc.py mutate /path/to/repo --target billing/checkout.py --tests tests/test_checkout.py --out /path/to/reports
python skills/mock-reality-check/scripts/mrc.py explain --rule MRC002
python skills/mock-reality-check/scripts/mrc.py explain /path/to/repo --finding F-001 --out /path/to/reports
```

`--cmd` 可以指定测试命令，例如 `--cmd "python -m pytest -q tests/test_checkout.py"`。它会实际执行命令；仅用于可信项目和用户授权的环境。首次使用优先指定少量目标文件和测试，先检查基线与报告，再决定门禁策略。

## 检查规则与双语言支持矩阵

| 规则 | Python | TS / JS | 检查方向与主要限制 |
| --- | --- | --- | --- |
| MRC001 | 支持（含 `conftest.py` 与类内 fixture、别名 `patch`、类级 `@patch`、关键字 `patch(target=...)`、`mocker.spy`、拼错顶层包名 `POSSIBLE`、`create=True` 降级 `POSSIBLE`） | 支持（`vi.mock`、`spyOn` 含 `Class.prototype` 幽灵方法、`tsconfig` `extends` 与精确别名；未声明 `@/` 计入盲区） | 不存在或未导出的 Mock / Spy 目标；动态导入、动态属性、`patch.dict` 与 `conftest` 模块级 `.start()` 计入盲区 |
| MRC002 | 支持（`@dataclass`/`BaseModel`/`TypedDict`/`NamedTuple`、MRO 继承合并、`dataclass.field()`、排除 `ClassVar`/`InitVar`、模块限定返回注解与嵌套 Schema 校验） | 支持（`interface` 含 `extends` 且防同名串话、`export { a as b }`、混合导入、类方法、单参箭头、`let spy` + `beforeEach`、链式 `.mock*Once`、`mockImplementation`；`mockRejectedValue` 单独计数） | 返回字段、必填项、非空 `None`、类型/字面量严格比对及访问方式漂移；双端均统计未知与嵌套未知载荷，CommonJS、跨文件 `export {...} from` 与同名 Schema 冲突计入盲区 |
| MRC003 | 支持（`assert_called*_with`、`assert_any_call`、`AsyncMock` `assert_awaited*_with`/`assert_any_await`、位置+关键字重复绑定） | 支持（`toHaveBeenCalledWith` / `OnceWith` / `LastCalledWith` / `NthCalledWith`） | 调用断言与真实签名冲突；需成功关联真实函数和参数 |
| MRC004 | 支持（`patch` / `mocker.patch`；`monkeypatch.setattr` 与 `mocker.spy` 不适用且不误报） | 不适用（Python only） | Python 内部 Mock 缺少 `autospec`/`spec_set` 约束 |
| MRC005 | 支持（含别名 `patch`） | 不适用（Python only） | 用 Mock 替换被测函数自身 |
| MRC006 | 支持（含无 `as m` 的 `patch`、`unittest` `assertTrue`/`assertIsNotNone`、`AsyncMock` `assert_awaited*`） | 支持（剥离注释、字符串、模板 `${...}` 与正则字面量；识别 `resolves.not` 与嵌套 `it.each`） | 恒真、空壳或仅检查存在性的弱断言 |
| MRC007 | 支持（AST 节点定位 + 算子优先级 + 多行 `if` `GUARD_NEGATE` + `compile()` 预检，6 类算子含 `in`/`/`/`//`/`%`；pytest 导入来源检查） | 支持（注释/正则/字符串/泛型/CRLF/`\u2028` 防护，无编译器预检，4 类带空格二元算子） | 变异后测试返回 0 且可用的导入检查无错误；按文件轮询抽样，`TIMEOUT`/`ERROR` 不计入击杀，全 `ERROR`/`TIMEOUT`/`SKIPPED` 返回退出码 1 |

详细示例见 [规则手册](skills/mock-reality-check/references/rules.md)。静态扫描对同一输入具有确定性；变异层受运行环境与超时影响，不承诺跨机逐字一致。发现层读取目标仓库 `pytest.ini` 时仅解析 `norecursedirs`（不解析 `testpaths` / `pythonpath`），支持 `src/` 布局探测与 `.mjs`/`.cjs`。通用忽略目录（`build`/`dist`/`env`/`coverage`/`.tmp`）内的源码类文件、测试目录内无测试定义而未分类的文件、超过 2MB 扫描上限的文件、未下降的仓内目录符号链接均计入盲区计数并在报告列出样本，不再静默消失；测试目录内含真实测试定义的文件（即使不以 `test_` 开头）会被识别为测试文件。变异目标源文件超过 5MB 时跳过并在 `mutation_meta.oversized_target_files` 列明。

## 执行测试与工作副本边界

`mutate` / `verify` 在 `<out>/../.sandbox` 创建工作副本并修改副本中的目标源文件。**工作副本不是安全隔离环境**：
- 环境变量默认按跨平台必需白名单透传，凭据类变量默认剔除（可用 `--env NAME` 显式放行，非法变量名直接报错退出 3，报告仅列变量名不列值；注意白名单包含 `HOME`/`USERPROFILE`/`PYTHONPATH`/`NODE_OPTIONS` 以保证运行时正常，故用户主目录配置仍可读）。`.env` / `.env.*`（含名为 `.env` 的目录）及常见凭据文件（`.npmrc`、`.pypirc`、`.netrc`、`.git-credentials`、`id_rsa` 等私钥名、`*.pem`/`*.key`/`*.p12`/`*.pfx`/`*.keystore`、`.docker/config.json`）默认不复制，可用 `--copy-dotenv` 一并显式启用。
- Python 测试优先导入工作副本的源码（仓库根目录、`src/`、`lib/` 及发现的 `packages/*/src` 等目录），并将 `PYTHONPATH` 中指向原仓库的路径改写到副本，适用于常见的 editable install 布局。
- pytest 在会话结束时检查主测试进程仍加载模块的 `__file__`。选中目标必须对应副本文件；若仍加载原仓库中已发现的项目 Python 文件，也会拒绝该结果，允许复用仓库内虚拟环境的依赖。基线检查失败时返回退出码 3，并在 `mutation_meta.import_path_errors` 保留原因；变异期间检查失败或缺失结果时记为 `ERROR`。未加载的目标仍可生成存活变异结论。非 pytest 的自定义 `--cmd` 仅应用路径改写，不执行该来源检查（`mutation_meta.python_import_check = "unsupported_runner"`）；独立子进程及已从模块表卸载的模块不在该检查覆盖范围内。
- **默认全复制模式（不共享目录）**：工具自身不再通过硬链接或目录链接共享任何原仓库目录；仓库内符号链接（文件与目录、相对与绝对）一律解引用复制为普通文件/目录，副本内写入不会经链接写回原仓库。单文件 >50MB、复制总量超过 1GiB 预算、嵌套 `node_modules`、源码内 `.sandbox` 以及指向仓库外或悬空/循环的符号链接均会跳过并在报告清单中明示；大仓库全复制会增加磁盘与复制耗时，如需提速可显式传入 `--share-deps` 链接根级 `node_modules`/`.cache`/`.turbo`（此时测试写入会落回原仓库）。注意：测试代码若主动读写绝对路径或 `$HOME` 下文件，仍可能触及副本外文件。
- 目标测试仍继承当前用户权限和网络访问能力，可能访问外部服务；重定向临时目录不能保证第三方测试的所有写入都在该目录。

请仅对可信项目、可丢弃副本和合适虚拟环境运行；需要隔离不可信代码时由操作系统、容器或虚拟机提供边界。不要把生产凭据或真实业务数据交给不可信测试。

Python 变异按 AST 节点的精确位置修改运算符或返回值，保留无关字符串、注释与同一行的其他语句，并先做 `compile()` 语法检查；TS/JS 变异采用文本替换（已跳过注释、字符串与泛型/箭头，二元运算符要求带空格），没有等价的编译预检。非零退出按启发式区分业务断言失败（`KILLED`）与收集/语法/依赖/OOM 错误（`ERROR`，这类启发式分类附 `[POSSIBLE]` 说明）；导入来源检查失败或缺失结果也记为 `ERROR`，具体原因见 `classification_note`。每个变异均留存退出码与尽力脱敏后的末 2KB 输出尾部（脱敏为 best-effort，覆盖常见凭据形态但不保证识别所有密钥，公开分享报告前请人工复核）；分类判定使用有界捕获的输出头+尾（各 64KB），长输出中部特征可能不在捕获范围内。`TIMEOUT` 单列且**不计入击杀**。击杀率公式为 `KILLED / (KILLED + SURVIVED + TIMEOUT + ERROR)`，总预算耗尽后剩余变异记为 `SKIPPED`（不计入分母）。单变异超时上限由 `--max-mutant-timeout`（默认 120s；基线上限 `min(this, 60s)`）控制；`--mutation-budget` 为软预算：仅在每个变异启动前检查，不缩减正在运行变异的超时，实际总时长可能超出预算至多一个单变异超时。数值参数须为有限数并有上限（`--max-mutants` 1..10000、`--max-mutant-timeout` ≤3600s、`--mutation-budget` ≤86400s，0 表示不限），`nan`/`inf`/超限直接报错退出 3；显式传入空的 `--target`/`--tests`/`--cmd`/`--out`/`--diff` 同样报错，不再静默回退为全部/自动探测。

工具先执行一次未变异基线。基线测试/导入来源检查失败（或探测不到运行器）时会保留静态扫描发现与 `mutation_meta` 写入报告并返回退出码 3；零候选或全部变异均为 `TIMEOUT`/`ERROR`/`SKIPPED`（无有效结论）时在报告显式警告且退出码为 1（不为 0）。零发现报告均附带 `checked_mocks = resolved_mocks + unresolved_mocks` 与分层未解析盲区统计。

## 报告与退出码

默认写入 `<repo>/.mrc/report/report.md` 与 `report.json`（含 `report_meta` 版本/命令/时间戳/schema 1.1，使用相对仓库名不泄漏本机绝对路径）；可用 `--out` 放到仓库外。报告包含发现、源码位置、指标、脱敏后的变异输出尾部与分层盲区统计。

| 退出码 | 含义 |
| --- | --- |
| 0 | 未达到当前规则阈值（且 `mutate`/`verify` 实际产生了有效 `KILLED`/`SURVIVED` 结论），不代表完整覆盖；仅有 LOW 发现且 `--fail-on` 为 MED/HIGH 时也返回 0（LOW 不单独触发 1） |
| 1 | 存在低于阻断阈值的 MED 警告，或 `mutate`/`verify` 零候选 / 全 `TIMEOUT`/`ERROR`/`SKIPPED`（无有效变异结论） |
| 2 | 发现达到 `--fail-on` 阈值的问题，默认 HIGH |
| 3 | 路径、参数（含未知选项、缺失参数值、`--max-mutants` 超出 1..10000、非有限/超限数值、空的显式 `--target`/`--tests`/`--cmd`/`--out`/`--diff`、非法 `--env` 名）或执行错误，包括基线测试/导入来源检查失败或无可用运行器（此时静态报告仍会生成）；`--help` 返回 0 |

不应把消灭全部发现作为唯一目标。对照源码复核规则适用性，优先修复已确认的契约冲突与行为断言；解释误报、等价变异和未验证内容。

## 维护验证与发版检查单

```bash
python -W error::SyntaxWarning -m compileall -q skills/mock-reality-check/scripts
ruff check --select E9,F,B skills/mock-reality-check/scripts tests   # ruff==0.9.6
python -m pytest -v
npm test   # 需 Node >=18；自动探测 python/python3，可用 MRC_TEST_PYTHON 指定解释器
python -m build --wheel && python -m pip install dist/*.whl && mrc explain --rule MRC002
```

本地若使用虚拟环境，请先激活或用该环境解释器运行上述命令；`npm test` 的打包验收会用 `MRC_TEST_PYTHON`（未设置时依次探测 `python`、`python3`）运行包内 CLI。CI 将 lint、六组合测试矩阵（ubuntu/windows/macos × Python 3.10/3.12，Node 22）、wheel 构建拆为独立 job，任一失败不掩盖其他结果。

发版前检查：同步 `package.json`、`pyproject.toml`、`plugin.json`、`.claude-plugin/plugin.json`、`.claude-plugin/marketplace.json`（2 处）与 `mrc/__init__.py` 共 7 处版本号并跑通 `test_all_six_manifest_versions_and_schemas_stay_in_sync`；更新 `CHANGELOG.md`；从干净副本打包 `npm pack` 与 `python -m build --wheel` 实测安装后的 CLI 报告输出。项目提供的正反样例证明对应样例行为，不能推出任意仓库零误报。

## 许可证

[MIT](LICENSE)。
