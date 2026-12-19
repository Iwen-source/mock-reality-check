# mock-reality-check

**给 Python 和 TypeScript / JavaScript 项目检查 Mock 契约与测试断言的 Agent Skill，也可作为 DSH 插件或独立 Python CLI 使用。**

它帮助发现：测试 Mock 了不存在的符号、返回数据与源码模型不一致、调用断言仍使用旧签名，或改坏业务逻辑后测试依然通过。每项发现提供文件、行号及修复提示，输出 Markdown 和 JSON。

工具包含两层：`scan` 做静态分析；`mutate` / `verify` 生成有限数量的变异并执行项目测试。Python 使用标准库 AST；TS/JS 使用正则与结构化扫描，不是完整编译器或类型检查器。它只能检查已识别的写法，零发现不代表所有测试都可靠。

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
