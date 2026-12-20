# 更新记录

## Unreleased

- **安全口径与工作副本边界（P0-01~P0-03）**：全仓移除入口表面的「隔离沙盒 / Isolated sandbox」措辞，统一为工作副本（非安全隔离环境）；默认启用跨平台必需环境变量白名单（`--env` 显式放行，报告仅列变量名），默认排除 `.env*`（`--copy-dotenv` 显式启用），取消数据目录链接与 >1MB 硬链接（`node_modules`/`.cache`/`.turbo` 可通过 `--no-share` 改为全复制）。
- **消除工具自身假绿（P0-04~P0-07）**：`TIMEOUT` 与启发式识别的 `ERROR` 不再计入击杀，统一分母公式 `KILLED / (KILLED + SURVIVED + TIMEOUT + ERROR)`；留存每条变异退出码与末 2KB 输出尾部；引入 `unknown_counts` 与 `resolved_mocks`，零发现报告强制附覆盖与未解析限定语；`--max-mutants <= 0` 报错退出 3，零候选退出 1 并显式警告。
- **双语言静态覆盖扩展（P1-01~P1-05）**：纳入 `conftest.py` Mock 审计；Python 支持基类 Schema 继承合并、排除 `ClassVar`、解析 `patch` 别名、避免本地同名函数误认、仓库内模块优先于外部前缀、跳过 pytest fixture 装饰器占位、`create=True` 幽灵降级 `POSSIBLE`；TS 支持类方法索引、`interface extends` 合并、`T | undefined` 必填判定、字符串字面量防护、`mockImplementation`、`beforeEach`、`Class.prototype` `spyOn`、调用 matcher 家族、停止盲猜未声明 `@/`。
- **变异健壮性与报告增量（P1-06~P1-13）**：按文件确定性轮询抽样；单变异超时封顶、总预算（`--mutation-budget`）与进程组回收；基线失败保留静态报告；按目标语言与结构化 `package.json` 探测运行器并加 `npx --no-install`；防止 `.sandbox` 递归自复制并字节级无损还原源文件；TS 变异避开注释/字符串/泛型；`--diff` 精确到改动行并纳入未跟踪文件；报告新增 `report_meta`（schema 1.1）、相对仓库名与 Markdown 反引号/竖线转义。
- **工程化与测试补齐（P2-01~P2-04）**：支持 `.mjs`/`.cjs`、Git ref 注入防护与超时、CLI 层校验仓库外路径；调整 `SKILL.md` 相对路径探测顺序；CI Actions pin 真实 SHA 与依赖版本并增加 ruff 检查；缺失 node 改显式 `pytest.skip`；新增 TS/JS clean fixture 与变异 E2E 测试。

## 0.1.1 - 2026-12-19

- 完善 DSH 安装路径、技能资源定位及卸载重载行为。
- 补充下载包与安装后实际 CLI 验证，修复 Windows 非 UTF-8 输出兼容问题。
- 将 README、Skill 和规则说明改为中文，明确 TS/JS 解析范围、测试依赖、工作副本共享边界及变异分数含义。
- 统一插件与 Python 包版本，保留现有静态规则和变异实现。

## 0.1.0 - 2026-12-19

- 首次提供 Python 与 TypeScript/JavaScript Mock 契约、调用断言及弱断言扫描。
- 提供有限微变异执行器与 Markdown/JSON 报告。
- 提供 Agent Skill、DSH 适配器与独立 Python CLI。
