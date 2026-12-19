# mock-reality-check

**给 Python 和 TypeScript / JavaScript 项目检查 Mock 契约与测试断言的 Agent Skill，也可作为 DSH 插件或独立 Python CLI 使用。**

它帮助发现：测试 Mock 了不存在的符号、返回数据与源码模型不一致、调用断言仍使用旧签名，或改坏业务逻辑后测试依然通过。每项发现提供文件、行号及修复提示，输出 Markdown 和 JSON。

工具包含两层：`scan` 做静态分析；`mutate` / `verify` 生成有限数量的变异并执行项目测试。Python 使用标准库 AST；TS/JS 使用正则与结构化扫描，不是完整编译器或类型检查器。它只能检查已识别的写法，零发现不代表所有测试都可靠。

## 项目架构

### 接入与分析架构

Skill 负责指导 Agent 选择检查范围、运行工具并复核结果；Python 引擎负责静态提取、规则检查、变异执行和报告生成。DSH 适配器只注册随包提供的 Skill，安装插件时不会自动运行项目测试。

```mermaid
flowchart TB
    subgraph Access["接入层"]
        Host["DSH / 其他 Agent 宿主"]
        Adapter["DSH 适配器<br/>dsh/index.js"]
        Skill["SKILL.md<br/>审查工作流与结果解读"]
        Direct["开发者 / CI<br/>独立 Python CLI"]
        Adapter -->|"注册技能与资源路径"| Host
        Host -->|"读取技能说明"| Skill
    end

    subgraph Engine["Python 分析引擎"]
        CLI["cli.py<br/>scan / mutate / verify / explain"]
        Discover["discover.py<br/>源码、测试与 Git 改动范围"]
        PY["py_indexer.py + py_auditor.py<br/>Python AST 索引与测试审计"]
        TS["ts_indexer.py + ts_auditor.py<br/>TS / JS 有限结构化扫描"]
        Contract["contract.py + models.py<br/>契约模型与载荷、签名核对"]
        Mutator["mutator.py<br/>生成候选、创建工作副本、执行变异"]
        Summary["AuditSummary<br/>发现、指标、变异结果与盲区"]
        Report["report.py<br/>报告序列化与规则说明"]

        CLI --> Discover
        Discover -->|"scan / verify"| PY
        Discover -->|"scan / verify"| TS
        PY --> Contract
        TS --> Contract
        PY -->|"目标与断言检查"| Summary
        TS -->|"目标与断言检查"| Summary
        Contract -->|"契约冲突证据"| Summary
        Discover -->|"mutate / verify"| Mutator
        Mutator --> Summary
        Summary --> Report
        CLI -->|"explain：规则或已有发现"| Report
    end

    Tests["目标项目的测试进程<br/>需要项目测试工具与依赖"]
    Output["Markdown / JSON 报告<br/>终端说明与退出码"]

    Skill -.->|"Agent 按授权运行"| CLI
    Direct --> CLI
    Mutator -->|"运行基线及变异后的测试"| Tests
    Tests -->|"退出状态与耗时"| Mutator
    Report --> Output

    classDef entry fill:#eff6ff,stroke:#2563eb,color:#172554
    classDef analysis fill:#ecfdf5,stroke:#059669,color:#064e3b
    classDef execution fill:#fff7ed,stroke:#ea580c,color:#7c2d12
    classDef result fill:#f5f3ff,stroke:#7c3aed,color:#2e1065
    class Host,Adapter,Skill,Direct,CLI entry
    class Discover,PY,TS,Contract analysis
    class Mutator,Tests execution
    class Summary,Report,Output result
```

图中实线表示调用或数据流，虚线表示 Agent 根据 Skill 执行操作。静态层只分析能识别的源码与测试写法；变异层会实际执行测试。工作副本可能通过硬链接或目录链接共享资源，不提供安全隔离。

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
    Copy --> Baseline["运行未变异基线测试"]
    Baseline --> Pass{"基线通过？"}
    Pass -->|"否或执行出错"| Error["清理工作副本<br/>返回执行错误，退出码 3"]
    Pass -->|"是"| Inject["改写一个候选位置"]
    Inject --> Run["运行所选测试"]
    Run --> Status{"测试结果"}
    Status -->|"退出码 0"| Survived["SURVIVED<br/>记录 MRC007，需复核变异语义"]
    Status -->|"非零退出码"| Killed["KILLED<br/>也可能来自编译或依赖错误"]
    Status -->|"超时"| Timeout["TIMEOUT<br/>单独记录"]
    Survived --> Restore["恢复该文件并清理字节码"]
    Killed --> Restore
    Timeout --> Restore
    Restore --> More{"还有候选？"}
    More -->|"是"| Inject
    More -->|"否"| Cleanup["清理工作副本"]
    Cleanup --> Merge
    Merge --> Output["写出 report.md / report.json<br/>按发现及阈值返回退出码"]
```

没有候选时会跳过测试执行，因此零变异不能当成有效覆盖证明。基线失败时停止变异并返回执行错误；`SURVIVED` 需要排查覆盖缺口、等价变异与不可达路径，`KILLED` 也需要确认失败原因。

### 核心代码导航

| 模块 | 职责 |
| --- | --- |
| [SKILL.md](skills/mock-reality-check/SKILL.md) | Agent 审查步骤、执行边界与结果复核 |
| [dsh/index.js](dsh/index.js) | 注册技能、提供安装路径与资源目录、处理卸载重载 |
| [cli.py](skills/mock-reality-check/scripts/mrc/cli.py) | 命令编排、结果汇总与退出码 |
| [discover.py](skills/mock-reality-check/scripts/mrc/discover.py) | 发现源码和测试文件、读取 Git 改动行 |
| [py_indexer.py](skills/mock-reality-check/scripts/mrc/py_indexer.py) / [py_auditor.py](skills/mock-reality-check/scripts/mrc/py_auditor.py) | Python 契约提取、Mock 绑定及断言审计 |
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

# 根据 Git 基线限制静态审查范围
python skills/mock-reality-check/scripts/mrc.py scan /path/to/repo --diff HEAD --out /path/to/reports

# 静态检查 + 执行工作副本中的目标测试
python skills/mock-reality-check/scripts/mrc.py verify /path/to/repo   --target billing/checkout.py --tests tests/test_checkout.py   --max-mutants 20 --out /path/to/reports

# 单独运行变异验证，或解释规则/已有发现
python skills/mock-reality-check/scripts/mrc.py mutate /path/to/repo --target billing/checkout.py --tests tests/test_checkout.py --out /path/to/reports
python skills/mock-reality-check/scripts/mrc.py explain --rule MRC002
python skills/mock-reality-check/scripts/mrc.py explain /path/to/repo --finding F-001 --out /path/to/reports
```

`--cmd` 可以指定测试命令，例如 `--cmd "python -m pytest -q tests/test_checkout.py"`。它会实际执行命令；仅用于可信项目和用户授权的环境。首次使用优先指定少量目标文件和测试，先检查基线与报告，再决定门禁策略。

## 检查规则

| 规则 | 检查方向 | 主要限制 |
| --- | --- | --- |
| MRC001 | 不存在或未导出的 Mock / Spy 目标 | 动态导入、动态属性和复杂别名可能无法解析 |
| MRC002 | 返回字段、必填项、类型及访问方式漂移 | 仅依据可提取的契约和载荷；未知不等于验证通过 |
| MRC003 | 调用断言与真实签名冲突 | 需成功关联真实函数和参数 |
| MRC004 | Python 内部 Mock 缺少规格约束 | 需结合替身用途判断，不能机械增加 autospec |
| MRC005 | 用 Mock 替换被测函数自身 | 命名及静态调用关系可能不完整，需人工核对 |
| MRC006 | 恒真、空壳或只检查存在性的弱断言 | 间接断言、框架辅助函数可能需要人工复核 |
| MRC007 | 变异后测试仍返回成功 | 存活可能来自覆盖不足，也可能是等价变异或不可达路径 |

详细示例见 [规则手册](skills/mock-reality-check/references/rules.md)。Python 与 TS 的识别能力不完全相同；这不是完整的跨语言契约证明。

## 执行测试与工作副本边界

`mutate` / `verify` 在 `<out>/../.sandbox` 创建工作副本并修改副本中的目标源文件。**工作副本不是安全隔离环境**：大文件可能采用硬链接，`node_modules`、`data`、`public` 等目录可能通过链接共享；目标测试仍继承当前用户权限、环境变量和网络访问能力，可能写回共享资源或访问外部服务。重定向临时目录也不能保证第三方测试的所有写入都在该目录。

请使用可信项目、可丢弃的副本和合适的虚拟环境；需要隔离不可信代码时由操作系统、容器或虚拟机提供边界。不要把生产凭据或真实业务数据交给不可信测试。

Python 变异候选会先做 `compile()` 语法检查；TS/JS 变异采用文本替换，没有等价的编译预检。当前非零测试退出记为 `KILLED`，其中可能包含编译、依赖或基础设施失败；`TIMEOUT` 单独记录，但当前总分也将其计入检出。因此应同时查看明细与测试输出，不能把“100% 分数”当成所有业务分支都被精确断言。

工具先执行一次未变异基线。没有候选时不会进行有效变异验证；零测试、零候选或动态结构未被解析，均不能用退出码 0 证明覆盖充分。建议先阅读扫描文件数、测试数、Mock 数和变异数量，再解释结论。

## 报告与退出码

默认写入 `<repo>/.mrc/report/report.md` 与 `report.json`；可用 `--out` 放到仓库外。报告包含发现、源码位置、指标和已识别的盲区。

| 退出码 | 含义 |
| --- | --- |
| 0 | 未达到当前规则阈值，不证明完整覆盖 |
| 1 | 有低于阻断阈值的 MED 警告 |
| 2 | 发现达到 `--fail-on` 阈值的问题，默认 HIGH |
| 3 | 路径、参数或执行错误，包括基线测试失败 |

不应把消灭全部发现作为唯一目标。对照源码复核规则适用性，优先修复已确认的契约冲突与行为断言；解释误报、等价变异和未验证内容。

## 维护验证

```bash
python -m pip install pytest
python -m pytest -q
```

项目提供 Python 正反样例、TS 静态样例及变异端到端测试。它们证明对应样例行为，不能推出任意仓库零误报。发行前还应从干净副本打包，解包核对内容，并用安装后的 CLI 实际生成报告；只检查插件注册或命令退出码不够。

## 许可证

[MIT](LICENSE)。
