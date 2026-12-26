# 从「能跑」到「敢给陌生人用」：mock-reality-check v0.2.x 深度重构与架构演进日志

> **版本区间**：`v0.1.1` → `v0.2.1`  
> **仓库地址**：https://github.com/Iwen-source/mock-reality-check  
> **核心定位**：面向 Python 与 TypeScript/JavaScript 项目的「假绿灯」测试审计工具（Agent Skill / DSH 插件 / 独立 Python CLI）

---

## 为什么做这次大版本升级

在 AI 辅助编码普及之后，一种新型测试失效越来越常见：**CI 一片绿灯，线上却报 `AttributeError`、`KeyError` 或 `TypeError`**。原因往往不是没写单测，而是测试里充斥着：

- **幽灵 Mock**：`patch` 或 `vi.mock` 指向了已经重命名或根本不存在的符号；
- **契约漂移**：业务源码改了 `dataclass` / Pydantic / `TypedDict` / TS `interface` 字段，测试里的裸字典 Mock 却停留在三个月前；
- **空壳与弱断言**：配置了一堆 Mock，最后只断言 `assert res is not None` 或 `expect(fn).toHaveBeenCalled()`；
- **假绿灯分支**：把业务代码里的 `>=` 改成 `<`、把 `+` 改成 `-`，测试套件依然 100% 通过。

`mock-reality-check` 在 `v0.1.1` 跑通了「静态契约审计（MRC001–MRC006）+ 工作副本微变异（MRC007）」的原型闭环。但在经历两轮严格的代码审计与边界核验后，我们发现距离「陌生人拿去就能放心用」的市场标准，还有四类硬伤必须一次啃透：

1. **安全口径与事实矛盾**：入口文案写了「隔离沙盒」，实际却全量透传环境变量并链接共享原仓库目录；
2. **查假绿的工具自己会「假绿」**：超时算击杀、收集报错算击杀、零候选和全基础设施失败仍返回退出码 `0`、未知载荷和解析失败静默吞掉；
3. **双语言覆盖与增量审查存在盲区**：`conftest.py` 不审、继承字段不合并、TS 类方法与 `beforeEach` 漏检、`--diff` 只改源码契约时反而把测试侧漂移吞掉；
4. **变异执行器在真实仓库不够皮实**：字母序前 N 抽样偏差、超时无上限、基线失败丢整份报告、混合仓库默认报错、非 UTF-8 编码有损恢复。

`v0.2.0` 与 `v0.2.1` 围绕这四大痛点完成了系统级加固：发版基线时测试套件从 `17` 项扩展至 `48` 项 Python 测试 + `3` 项 Node 插件打包验收测试（后续 `未发布` 分支又持续补充了 AST 精确变异、pytest 导入来源检查与全仓系统审计回归测试），并在 Linux / macOS / Windows × Python 3.10 / 3.12 六矩阵 CI 全绿通过。

---

## 核心代码系统架构图

### 1. 分层架构与模块协作全景

整个系统坚持**静态引擎零第三方依赖（仅 Python 标准库）**的设计原则，将「接入层」「发现与增量层」「双语言静态分析层」「工作副本变异层」与「证据报告门禁层」清晰解耦：

```mermaid
flowchart TB
    subgraph Access["接入与编排层 (Access & Orchestration)"]
        Host["Agent 宿主 (DSH / Claude Code / Codex / Antigravity)"]
        Adapter["dsh/index.js (DSH 适配器: 路径注入与幂等重载)"]
        Skill["skills/mock-reality-check/SKILL.md (工作流与盲区复核规范)"]
        CLI["mrc/cli.py (scan / mutate / verify / explain 编排与参数校验)"]
        Host --> Adapter
        Adapter --> Skill
        Skill -. "按授权调用 CLI" .-> CLI
    end

    subgraph Discovery["发现与增量切片层 (Discovery & Diff)"]
        Disc["mrc/discover.py (源码/测试/conftest/.mjs/.cjs 发现)"]
        GitDiff["git_changed_lines (core.quotepath=false + 未跟踪文件 + ref 防注入)"]
        CLI --> Disc
        CLI --> GitDiff
    end

    subgraph StaticEngine["双语言静态分析与契约核对层 (Static Engine)"]
        PyIdx["mrc/py_indexer.py (AST Schema/继承合并/排除ClassVar/歧义追踪)"]
        PyAud["mrc/py_auditor.py (MRC001-006 / conftest / 别名 / 顶层包拼写)"]
        TsIdx["mrc/ts_indexer.py (注释与字符串剥离 / interface extends / 类方法 / 单参箭头)"]
        TsAud["mrc/ts_auditor.py (MRC001-003,006 / beforeEach / mockImpl / prototype)"]
        Contract["mrc/contract.py (载荷-Schema 匹配与调用签名绑定)"]
        Disc --> PyIdx
        Disc --> TsIdx
        PyIdx --> PyAud
        TsIdx --> TsAud
        PyAud --> Contract
        TsAud --> Contract
        GitDiff --> PyAud
        GitDiff --> TsAud
    end

    subgraph MutEngine["工作副本微变异引擎 (Working-Copy Mutator)"]
        Sampler["确定性按文件轮询抽样 (_select_round_robin)"]
        Copy["安全工作副本 (_copy_repo_to_sandbox: 默认全复制 + 排除 .env*/.sandbox)"]
        EnvGate["环境变量白名单 (_build_sandbox_env: 凭据默认剔除 + --env 放行)"]
        Runner["测试运行器探测 (_resolve_test_command: 语言对齐 + npx --no-install)"]
        Exec["进程组执行器 (_run_with_group_timeout: 超时封顶 + 总预算 + 字节无损还原)"]
        Classify["启发式分类与脱敏 (_classify_mutant_failure + _sanitize_output_tail)"]
        Disc --> Sampler
        Sampler --> Copy
        Copy --> EnvGate
        Runner --> Exec
        EnvGate --> Exec
        Exec --> Classify
    end

    subgraph ReportGate["模型汇总、报告与门禁层 (Summary & Gate)"]
        Models["mrc/models.py (AuditSummary / MutantOutcome / 不变量与计分公式)"]
        Report["mrc/report.py (report.md + report.json Schema 1.1 / 动态围栏转义)"]
        ExitGate["_compute_exit_code (0=通过 / 1=警告或无有效结论 / 2=阻断 / 3=执行错误)"]
        Contract --> Models
        Classify --> Models
        Models --> Report
        Models --> ExitGate
    end

    classDef access fill:#eff6ff,stroke:#2563eb,color:#1e3a8a
    classDef discover fill:#f0fdf4,stroke:#16a34a,color:#14532d
    classDef static fill:#ecfeff,stroke:#0891b2,color:#164e63
    classDef mutate fill:#fff7ed,stroke:#ea580c,color:#7c2d12
    classDef report fill:#faf5ff,stroke:#9333ea,color:#581c87

    class Host,Adapter,Skill,CLI access
    class Disc,GitDiff discover
    class PyIdx,PyAud,TsIdx,TsAud,Contract static
    class Sampler,Copy,EnvGate,Runner,Exec,Classify mutate
    class Models,Report,ExitGate report
```

### 2. 微变异执行与五态分类数据流

为了彻底杜绝「基础设施报错冒充业务击杀」和「无有效结论却返回绿灯」，`v0.2.x` 重构了变异执行器的完整状态流转：

```mermaid
flowchart LR
    Start["候选生成与按文件轮询抽样"] --> Zero{"候选数 == 0?"}
    Zero -- "是" --> ZeroWarn["标记 zero_candidates -> 退出码 1"]
    Zero -- "否" --> RunDetect["探测运行器 (按目标语言 / JSON 依赖)"]
    RunDetect --> NoRunner{"运行器缺失?"}
    NoRunner -- "是" --> BaseFail["保留静态报告 + mutation_meta -> 退出码 3"]
    NoRunner -- "否" --> BaseRun["工作副本执行未变异基线 (上限 min(cap, 60s))"]
    BaseRun --> BaseOK{"基线通过?"}
    BaseOK -- "否/超时" --> BaseFail
    BaseOK -- "是" --> Loop["逐个注入单行变异 (记录原始 bytes)"]
    Loop --> Budget{"总预算耗尽?"}
    Budget -- "是" --> Skipped["SKIPPED (不计入分母)"]
    Budget -- "否" --> ExecM["进程组执行测试 + 字节级还原"]
    ExecM --> Res{"退出结果"}
    Res -- "exit == 0" --> Survived["SURVIVED (报 MRC007)"]
    Res -- "超时" --> Timeout["TIMEOUT (不计入击杀)"]
    Res -- "非零 + 收集/语法/OOM特征" --> Error["ERROR [POSSIBLE] (不计入击杀)"]
    Res -- "非零 + 断言失败" --> Killed["KILLED (计入击杀)"]
    Killed --> Score["计分: KILLED / (KILLED + SURVIVED + TIMEOUT + ERROR)"]
    Survived --> Score
    Timeout --> Score
    Error --> Score
    Skipped --> Score
    Score --> Inconc{"KILLED==0 且 SURVIVED==0?"}
    Inconc -- "是" --> InconcExit["标记 inconclusive_mutation -> 退出码 1"]
    Inconc -- "否" --> FinalExit["按发现严重级返回 0 / 1 / 2"]
```

---

## 本轮详细更新内容：到底解决了哪些问题

### 一、安全口径与工作副本边界止血（P0-01 ~ P0-03）

| 痛点 | v0.1.1 现状 | v0.2.x 解决方案 |
|---|---|---|
| **误导性「隔离沙盒」措辞** | `plugin.json`、`cli.py --help`、`report.py` 规则目录与标题写「隔离沙盒」「证明」，与 README 边界章节自相矛盾 | 明确采用「诚实工作副本口径 + 最小暴露面」策略：全仓（含代码、提示词、help、报告、测试注释）清零「隔离沙盒 / Isolated sandbox」措辞，子命令 `--help` 与报告头直接提示「非安全隔离环境，仅对可信项目运行」 |
| **全量环境变量与 `.env` 泄漏** | `_build_sandbox_env` 直接 `os.environ.copy()`，密钥类变量与 `.env` 文件全部暴露给测试进程 | 建立跨平台最小必需环境变量白名单（`PATH`、`PYTHONPATH`、`SystemRoot` 等），默认剔除所有凭据变量；提供 `--env NAME` 显式放行，报告仅列变量名绝不记录值；默认排除 `.env` / `.env.*`（`--copy-dotenv` 显式启用），并在文档中透明披露白名单含 `HOME`/`PYTHONPATH`/`NODE_OPTIONS` 的边界 |
| **共享目录链接与大文件硬链接写回** | 默认对 `node_modules`、`data`、`uploads`、`public`、`assets` 建目录链接，对 >1MB 文件建硬链接，测试原地写入直接改坏原仓库 | 改为**默认全复制模式**：取消所有数据目录链接与 >1MB 硬链接，确保工具自身不创建任何指向原仓库的链接；单文件 >50MB、嵌套 `node_modules` 与源码内 `.sandbox` 跳过并在报告清单中明示；如需提速可显式传 `--share-deps`（附写回警告） |

### 二、消灭工具自身的「假绿灯」（P0-04 ~ P0-07）

1. **修正变异击杀率公式与分母口径**：
   - 旧公式把 `TIMEOUT` 计入击杀、分母不含 `ERROR`，机器慢时分数反而虚高。
   - 新公式全仓统一为：`KILLED / (KILLED + SURVIVED + TIMEOUT + ERROR)`，`TIMEOUT` 与 `ERROR` 均不计入击杀，`SKIPPED` 不计入分母，并在报告正文与 JSON 中显式输出公式与五态计数。
2. **留存变异证据、区分 `ERROR` 并脱敏**：
   - 将 pytest 默认参数从 `--tb=no` 调整为 `--tb=line`，每个变异留存 `exit_code` 与脱敏后的末 2KB `output_tail`（自动对 `Bearer`、`sk-`、`ghp_`、`AKIA`、`api_key/token/secret/password=` 进行 `[REDACTED]` 脱敏）。
   - 新增启发式分类器 `_classify_mutant_failure`，识别 pytest 收集/内部退出码（2/3/4/5）以及 `SyntaxError`、`ImportError`、`ERR_MODULE_NOT_FOUND`、`fixture not found`、OOM 等基础设施错误并归类为 `ERROR`（标注 `[POSSIBLE]` 提示人工复核边界）；非 pytest 运行器不再无条件记 `KILLED`，需命中失败断言特征才记 `KILLED`。
3. **堵死参数校验与无有效结论的「退出码 0」**：
   - `--max-mutants <= 0`（含 0 与负数）立即报错退出 `3`。
   - 零候选（`zero_candidates`）或全部变异均为 `TIMEOUT`/`ERROR`/`SKIPPED`（`inconclusive_mutation`）时，报告输出显式警告，退出码强制为 `1`（不再返回表示通过的 `0`）。
4. **让「未知与盲区」全链路可见**：
   - 统一 Python 与 TS 的 Mock 计数定义，强制满足不变量：`checked_mocks == resolved_mocks + unresolved_mocks`（且 `unresolved_mocks` 由真实的 `unresolved_targets + ts_unresolved_mocks` 求和，而非恒等式相减）。
   - 引入按层级归类的 `unknown_counts_by_level`（文件级 / Mock 级 / 载荷与 Schema 级），追踪语法错误跳过文件、动态与嵌套未知载荷、同名 Schema 冲突、`star import`、未解析基类、未声明 `@/` 别名、CommonJS/重导出文件、conftest 动态 `.start()` 等盲区；排除子计数避免 `total_unknowns` 重复统计。
   - 零发现报告不再输出无条件绿灯文案，而是强制附带覆盖与盲区限定语（已检查用例数、尝试与成功解析的 Mock 数、未解析/未知项数）。

### 三、双语言静态覆盖深度升级（P1-01 ~ P1-05）

- **Python 侧 (`py_indexer.py` / `py_auditor.py`)**：
  - **纳入 `conftest.py` 审计**：扫描顶层 fixture 与类内 fixture 中的 Mock 配置（目标、契约、约束），自动跳过 MRC006 避免把 fixture 误报为空壳测试，同时记录模块级 `patch(...).start()` 盲区。
  - **Schema 继承与类型精度**：多轮合并跨文件基类字段（支持 `dataclass` / `BaseModel` / `TypedDict`），排除 `ClassVar` 避免误当实例字段，同名 Schema 短名冲突时拒绝盲目覆盖并记入盲区。
  - **`patch` 识别全面补齐**：支持导入别名（`from unittest.mock import patch as p`）；本地 `def patch(...)` 不再误认；仓库内自有模块（如自有 `time.py`）优先于 `EXTERNAL_PREFIXES`；装饰器参数绑定自动跳过已知 pytest fixture 占位；对疑似拼错的仓库顶层包名（如 `biling` → `billing`）通过编辑距离报 `POSSIBLE` MRC001 且不误伤第三方库；`create=True` 的幽灵目标降级为 `POSSIBLE` 并附说明。
- **TypeScript / JavaScript 侧 (`ts_indexer.py` / `ts_auditor.py`)**：
  - **索引扩展与防误匹配**：提取字符串与正则区间，彻底杜绝字符串字面量里的伪 `function` 或 `expect(` 产生误索引/误计数；新增类方法索引、`interface extends` 字段合并（防跨文件同名短名串话）、单参无括号箭头函数索引；修正 `x: T | undefined` 在 TS 中仍为必填键的语义。
  - **审计扩展**：支持 `beforeEach`/`beforeAll` 块内 Mock 扫描、`mockImplementation`/`mockImplementationOnce` 载荷提取、`vi.spyOn(Class.prototype, 'method')`（含幽灵原型方法报 `MRC001`）、调用签名 matcher 家族（`toHaveBeenCalledWith` / `OnceWith` / `LastCalledWith` / `NthCalledWith`，正确跳过 `Nth` 首参索引）；无 `tsconfig.json` 时不再盲猜 `@/` 报幽灵，改为计入盲区；`mockRejectedValue`、CommonJS（`module.exports`/`exports.*`）与 `export {...} from` 重导出显式计入盲区并在 README 支持矩阵对齐。

### 四、变异引擎健壮性与增量审查升级（P1-06 ~ P1-13 & P2-01）

1. **按文件确定性轮询抽样（P1-06）**：替代旧版按字母序截取前 N 个候选，确保多文件仓库变异分布均衡且同输入 100% 可复现，报告输出候选总数与覆盖文件数。
2. **超时上限、总预算与进程组回收（P1-07）**：单变异超时封顶 `--max-mutant-timeout`（默认 120s，基线上限 `min(cap, 60s)`）；支持 `--mutation-budget` 总预算（超预算标记 `SKIPPED` 且不缩减单变异超时避免分数漂移）；POSIX 使用 `start_new_session` + `os.killpg`，Windows 使用 `CREATE_NEW_PROCESS_GROUP` + `taskkill /F /T` 整树回收孙进程。
3. **基线失败与无运行器保报告（P1-08）**：抛 `BaselineFailureError` 时仍写出完整静态报告与 `mutation_meta`（含透传环境变量名、跳过清单、基线输出尾部），同时保持退出码 `3`。
4. **智能运行器探测与防联网（P1-09）**：按目标/测试语言选择运行器，结构化解析 `package.json` 的依赖与 `scripts.test`（告别全文子串误判），`npx` 强制附加 `--no-install` 杜绝静默联网下载；显式混合 `--target` 明确报错，TS 无运行器绝不静默回退 pytest；混合仓库未指定 `--target` 运行默认 `verify` 时自动对齐探测到的语言并在 MD/JSON 报告中列出跳过的异语言源文件。
5. **防副本自噬与字节级无损还原（P1-10）**：`--out` 位于仓库内时自动排除 `.sandbox` 杜绝递归复制；源码改写保留原编码并在 `finally` 中按原始 `bytes` 字节级无损还原（兼容 GBK 等非 UTF-8 仓库）。
6. **TS 变异防护（P1-11）**：规范化 CRLF 行偏移，跳过注释、字符串、泛型 `<T>` 与箭头 `=>` 区间，并补齐 `==`/`!=` 与 `*` 算子。
7. **`--diff` 行级过滤、契约穿透与中文路径（P1-12）**：发现过滤精确到改动行并纳入未跟踪文件；当仅修改源码 Schema/函数签名而测试文件未改时，指向该源码的契约漂移（MRC001/002/003）自动穿透保留不被吞掉；所有 `git` 调用附加 `-c core.quotepath=false`、30s 超时与 ref `-` 前缀防注入校验。
8. **报告元数据与 Markdown 安全转义（P1-13）**：`report.json` 升级至 Schema `1.1`，新增 `report_meta`（工具版本、命令、UTC 时间戳、确定性范围）；仓库名相对化不泄漏本机绝对路径；代码片段与输出尾部采用动态反引号围栏（`_md_code_span` / `_md_fenced_block`）防止内嵌 ```` ``` ```` 或 `|` 冲破 Markdown 排版。

### 五、工程化与验证体系（P2-02 ~ P2-05）

- **CI 供应链与静态质量门禁**：`.github/workflows/tests.yml` 中 `actions/checkout`、`setup-python`、`setup-node` 全部固定到官方实测 Commit SHA，固定 `pytest`/`ruff`/`build` 版本，新增 `ruff` 检查；`pyproject.toml` 固定 `setuptools<82`；`test_dsh_plugin.py` 缺失 `node` 改为显式 `pytest.skip`。
- **SKILL 定位安全**：`SKILL.md` 将 `./...` 相对路径降到所有 `$HOME/...` 受信任安装根之后，并以单元测试锁死排序不回退。
- **精确断言与端到端覆盖**：新增 `ts_clean_repo` 样例与基于 `node --test` 的 TS/JS 变异 E2E 测试；将 `py_bad_repo` 与 `ts_bad_repo` 的 E2E 断言从宽松的 `issubset` 升级为全规则精确计数锁死（多报一条误报立即变红）。
- **版本一致性**：7 处清单与包版本同步升至 `0.2.1` 并由一致性单测守护。

---

## 回归与验证数据

| 验证项 | v0.1.1 基线 (`a45ccf9`) | v0.2.1 当前状态 |
|---|---|---|
| 字节码与语法警告检查 (`-W error::SyntaxWarning -m compileall`) | exit `0` | exit `0` |
| Python 单元与端到端测试 (`python -m pytest -v`) | `17 passed` | **`48 passed, 0 failed, 0 skipped`**（`v0.2.1` 发版基线数据；后续持续递增见 `CHANGELOG.md` 未发布节） |
| Node 插件注册、真实打包搬移与 CLI 验收 (`npm test`) | `3 passed` | **`3 passed, 0 failed`** |
| 全仓违规措辞扫描（`隔离沙盒 \| Isolated sandbox \| 沙盒微变异`） | 4 处 | **`0` 处** |
| GitHub Actions 三 OS × Python 3.10/3.12 矩阵 | — | 全绿通过 |

---

## 坦诚的边界声明

即使在 `v0.2.x` 完成全面加固之后，我们依然坚持把能力边界写在最显眼的位置：

1. **静态扫描不是完整编译器**：Python 基于标准库 AST，TS/JS 基于注释/字符串剥离后的结构化扫描；动态元编程、运行时属性注入、CommonJS 导出与复杂跨文件重导出无法完全静态闭合，均已计入报告盲区。
2. **工作副本不是安全沙盒**：默认全复制 + 环境变量白名单显著降低了凭据外泄与原仓写回风险，但测试进程仍继承当前用户权限与网络能力，且白名单包含 `HOME`/`PYTHONPATH`/`NODE_OPTIONS`，只应用于**可信项目**。
3. **变异分数不是完整覆盖率**：微变异仅抽样有限候选，且非零退出的 `KILLED`/`ERROR` 区分属于启发式判定；任何结果都应结合源码与输出尾部人工复核，而非把退出码 `0` 当作线上零缺陷的担保。
