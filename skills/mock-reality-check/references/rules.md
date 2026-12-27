# `mock-reality-check` 规则手册（MRC001–MRC007）

本文描述受支持的静态写法，不表示完整语言覆盖。Python 使用 AST；TS/JS 使用正则和结构化扫描。规则 certainty 是当前模型下的判定，需要结合源码上下文复核。

## 目录
1. [规则总览表](#1-规则总览表)
2. [静态契约与反幻觉规则（MRC001–MRC006）](#2-静态契约与反幻觉规则mrc001mrc006)
3. [工作副本微变异规则（MRC007）](#3-工作副本微变异规则mrc007)
4. [误报抑制与静态盲区边界](#4-误报抑制与静态盲区边界)

---

## 1. 规则总览表

| 规则 ID | 名称 | 默认级别 | 确定性 | 支持语言 | 核心拦截场景 |
|---|---|---|---|---|---|
| `MRC001` | `GHOST_PATCH_TARGET` | `HIGH` | `DEFINITE` | Python / TS / JS | Patch / Spy / `vi.mock` 指向不存在的模块、未导入符号或已重命名函数 |
| `MRC002` | `MOCK_RETURN_SHAPE_DRIFT` | `HIGH` | `DEFINITE` / `POSSIBLE` | Python / TS / JS | Mock 返回值含幻觉字段、漏填必填字段、字段类型/枚举不符、裸 `dict` 冒充 `@dataclass` / `BaseModel` |
| `MRC003` | `CALL_SIGNATURE_DRIFT` | `HIGH` | `DEFINITE` | Python / TS / JS | `assert_called_with` / `toHaveBeenCalledWith` 参数个数或关键字参数名违反真实签名 |
| `MRC004` | `UNCONSTRAINED_INTERNAL_MOCK` | `MED` | `DEFINITE` | Python | 对仓库内部模块 `patch(...)` 未传 `autospec=True` / `spec_set` |
| `MRC005` | `TAUTOLOGICAL_SUT_MOCK` | `HIGH` | `DEFINITE` / `POSSIBLE` | Python | 把被测函数自身 Mock 掉并直接调用 Mock 对象断言结果 |
| `MRC006` | `HOLLOW_ASSERTION` | `HIGH` / `MED` | `DEFINITE` | Python / TS / JS | 零断言、`assert True` / `expect(true).toBe(true)`、或配置 Mock 后仅断言 `is not None` / `assert_called` |
| `MRC007` | `SURVIVING_MUTANT` | `HIGH` | `DEFINITE` | Python / TS / JS | 单点翻转业务条件、算术符号或破坏返回值后，所选测试命令仍返回 0（需结合等价变异与覆盖范围复核） |

---

## 2. 静态契约与反幻觉规则（MRC001–MRC006）

### `MRC001`：幽灵 Patch / Spy 目标
- **判定条件**：
  - Python：`@patch("pkg.mod.fn")`（含别名导入 `from unittest.mock import patch as p`、类级 `@patch`、关键字参数 `patch(target=...)`、`patch.object(mod, attribute=...)`、`patch.multiple`）、`mocker.spy(mod, "fn")`、`monkeypatch.setattr(mod, "fn", ...)` 指向仓库内模块，但目标模块既未定义 `fn`，也未通过 `import` / `from ... import fn` 暴露该符号（含经典的“Patch 在定义处而非使用处”反向错误：被测模块根本没导入该名字）。若显式传入 `create=True`，仍报告 `MRC001` 但确定性降为 `POSSIBLE` 并注明需确认目标本应存在。
  - TS/JS：`vi.mock('../api/ghost')` 模块文件不存在，或工厂函数 `() => ({ fakeFn: vi.fn() })` / `vi.spyOn(api, 'fakeFn')` 中的符号不在目标模块的 `export` 集合内。支持 `tsconfig.json` `extends` 继承与精确路径别名；未声明的 `@/` 别名不再盲猜为内部路径。
- **修复示例**：
  ```python
  # 错误：payment.py 已将 charge_card 重命名为 capture_charge
  @patch("app.orders.charge_card")

  # 正确：对齐真实导入符号并绑定 autospec
  @patch("app.orders.capture_charge", autospec=True)
  ```

### `MRC002`：Mock 返回值契约漂移
- **契约提取源**：
  - Python：`@dataclass`（支持 `field()` 必填识别、跳过 `InitVar`）、Pydantic `BaseModel` / `SQLModel`、`TypedDict`（识别 `total=False`、`Required`、`NotRequired`）、`NamedTuple`、按 Python MRO 合并继承基类字段（排除 `ClassVar`）、函数返回注解（支持模块限定注解如 `models.User`，自动解包 `Optional[T]`、`Union[T, None]`、`T | None`、`list[T]`、`Awaitable[T]`；非 Optional 契约拒绝 `None`），以及无注解函数体内的直接 `return {"k": ...}` 字典键交集（忽略嵌套子函数，标为 `POSSIBLE`）；同时审计 `conftest.py` 中的 Mock 配置，并识别 `conftest` 全局 fixture 与 `@pytest.mark.parametrize` 参数。
  - TS/JS：`interface`（支持 `extends` 字段合并，区分 `x?: T` 与必填 `x: T | undefined`）、对象字面量 `type`、类方法、`export { a as b }` 别名与导出函数返回注解（自动解包 `Promise<T>`、`T[]`、`Array<T>`、`T | null | undefined` 及字面量联合类型 `'paid' | 'failed'`），支持混合导入、`let spy` + `beforeEach` 赋值、链式 `.mock*Once`、`mockImplementation` 及 `Class.prototype` `spyOn`。
- **四类典型漂移**：
  1. **访问模式冲突**：真实函数或嵌套字段返回 `@dataclass` / `BaseModel`（属性访问 `.email`），Mock 却赋值为裸 `dict` `{"email": "..."}`。
  2. **幻觉/过期字段**：Mock 载荷出现契约中不存在的字段（自动给出编辑距离最近的字段提示，如 `user_id -> 疑似 id`）。
  3. **缺失必填字段或非空返回 `None`**：漏掉无默认值且非 Optional 的字段，或对非 Optional 契约返回 `None`。
  4. **类型与字面量枚举冲突**：如契约要求 `Literal["paid", "failed"]`，Mock 写了 `"success"`；严格区分 `Literal[1, 2]` 与布尔 `True`；或契约要求 `int`，Mock 写了 `"100"`。

### `MRC003`：Mock 调用签名冲突
- **判定条件**：将 `assert_called_with`、`assert_called_once_with`、`assert_any_call`、`AsyncMock` 的 `assert_awaited_with`/`assert_awaited_once_with`/`assert_any_await`、`toHaveBeenCalledWith` / `toHaveBeenCalledOnceWith` / `toHaveBeenLastCalledWith` / `toHaveBeenNthCalledWith` 以及测试内直接调用 Mock 的实参列表，与真实 `FuncSpec` 参数表（`posonly`、`pos_or_kw`、`*args`、`kwonly`、`**kwargs`、必填项及位置+关键字重复绑定）做静态绑定校验。

### `MRC004`：无规格约束的内部 Mock
- **判定条件**：Python 测试对仓库内部模块调用 `patch` / `mocker.patch` 时未设置 `autospec=True`、`spec=...` 或 `spec_set=...`。`monkeypatch.setattr` 与 `mocker.spy` 本身不支持 `autospec` 参数，不触发本规则。

### `MRC005`：被测对象自 Mock
- **判定条件**：测试构造了 Mock 变量并在测试体内仅调用了该 Mock 对象本身（0 次真实业务函数调用，含别名 `patch` 识别），或 `test_<fn>` 直接将 `<fn>` 自身 Patch 掉并调用。

### `MRC006`：空壳与弱断言
- **HIGH 级**：测试体内无任何 `assert` / `pytest.raises` / `expect(...)`，或仅含 `assert True`、`assert x == x`、`self.assertTrue(True)`、`expect(true).toBe(true)`。
- **MED 级**：测试搭建了 Mock 依赖（含无 `as m` 的 `with patch(...)`），却只写了 `assert result is not None`、`self.assertIsNotNone(result)`、`mock.assert_called()`、`mock.assert_awaited()`、`expect(res).toBeDefined()`（识别 `resolves.not`），对核心业务计算值零校验。`self.assertTrue(expr)` 按 `expr` 语义细分强/弱/恒真断言。

---

## 3. 工作副本微变异规则（MRC007）

`mutate` / `verify` 会实际运行项目测试，需使用可信项目及用户授权的运行环境。

1. 在 `<out>/../.sandbox` 建立工作副本：环境变量默认按必需白名单透传（`--env NAME` 显式放行，非法名报错），`.env*`（含 `.env` 目录）及常见凭据文件默认不复制（`--copy-dotenv` 一并显式启用），默认全复制模式不共享原仓库目录且仓内符号链接一律解引用复制（`--share-deps` 可显式链接根级 `node_modules`/`.cache`/`.turbo`，此时写入会落回原仓库；单文件 >50MB、复制总量超 1GiB、嵌套 `node_modules`、指向仓库外或悬空/循环符号链接均跳过并在报告列出）。工作副本仍非安全隔离环境，继承当前用户权限与网络访问能力。
2. 候选按文件确定性轮询抽样（`--max-mutants >= 1`）。有候选时先执行未变异基线；基线测试或导入来源检查失败、无运行器时，仍写出静态报告（保留 `mutation_meta` 并标注变异未执行）并返回退出码 3。单变异超时为 `min(--max-mutant-timeout, max(5s, 4 × T_base))`（默认上限 120s，基线上限 `min(this, 60s)`），并支持 `--mutation-budget` 总预算与进程组回收。
3. Python 按 AST 节点位置与算子优先级（`COND_FLIP > LOGIC_OP_FLIP > ARITH_OP_FLIP > BOOL_CONST_FLIP > GUARD_NEGATE > RETURN_SABOTAGE`）精确修改运算符、多行 `if` 守卫或返回值，换算 UTF-8 字节列以兼容中文，避开字符串/序列拼接与乘法及 `path / "sub"` 虚假击杀，并进行 `compile()` 检查（算子：`COND_FLIP` 含 `in`/`not in`、`LOGIC_OP_FLIP`、`GUARD_NEGATE`、`ARITH_OP_FLIP` 含 `+`/`-`/`*`/`/`/`//`/`%`、`BOOL_CONST_FLIP`、`RETURN_SABOTAGE`）；TS/JS 在规范化 CRLF 并剥离注释/正则/字符串区间后按 `\n` 切行进行文本替换并避开泛型/箭头（二元运算符要求带空格；算子：`COND_FLIP` 含 `===`/`!==`/`==`/`!=`/比较符、`LOGIC_OP_FLIP`、`BOOL_CONST_FLIP`、`ARITH_OP_FLIP` 含 `+`/`-`/`*`），无等价编译器预检。
4. 测试命令返回 0 且可用的导入检查无错误时，记为 `SURVIVED` 并产生 `MRC007`；非零退出按启发式区分业务失败（`KILLED`）与收集/语法/依赖/OOM 错误（`ERROR`，这类启发式分类附 `[POSSIBLE]` 标注）。变异期间导入检查失败或缺失结果也记为 `ERROR`，原因见 `classification_note`，不产生 `MRC007`。超时单列 `TIMEOUT`，超预算单列 `SKIPPED`。击杀率公式为 `KILLED / (KILLED + SURVIVED + TIMEOUT + ERROR)`（`TIMEOUT` 与 `ERROR` 不计入击杀，`SKIPPED` 不计入分母）。每个变异均留存退出码与尽力脱敏后的末 2KB 输出尾部供复核（分类用有界头+尾捕获；脱敏不保证识别所有密钥，公开分享前人工复核）；`--mutation-budget` 为软预算，仅在变异启动前检查；若全部变异均为 `TIMEOUT`/`ERROR`/`SKIPPED` 或零候选，退出码为 1 并在报告显式警告无有效结论。

Python 会优先导入副本根目录、`src/`、`lib/` 及发现的多包源码目录，并重写 `PYTHONPATH` 中的原仓库路径。pytest 在会话结束时检查主进程仍加载模块的 `__file__`：选中目标必须对应副本文件，也拒绝从原仓库已发现项目文件导入的模块，允许复用虚拟环境依赖。基线检查失败原因见 `mutation_meta.import_path_errors`。未加载的目标仍可能存活；非 pytest 自定义命令仅做路径改写（`mutation_meta.python_import_check = "unsupported_runner"`），独立子进程及已卸载模块不在来源检查范围内。

**存活不自动证明测试有错。** 需要判断变异是否改变可达业务行为、测试选择是否正确；等价变异不应靠无意义断言“消灭”。非零退出也可能来自语法、依赖或基础设施错误，不能把所有 KILLED 都解释为业务断言成功。没有候选时零发现不表示有效执行了变异验证。

---

## 4. 误报抑制与静态盲区边界

- **展开运算符自动豁免**：当 Python 字典含 `**base_fixture` 或 TS 对象字面量含 `{ ...baseUser, name: 'x' }` 时，因静态无法闭合完整键集合，引擎自动跳过缺失键判定，避免误报。
- **`MagicMock(field=val)` 部分属性包语义**：使用 `MagicMock(user_id=1)` 时仅校验显式传入的字段是否存在于契约及类型是否匹配，不报未显式列出的字段缺失；使用 `SimpleNamespace(...)` 或裸 `dict` 时执行全量必填字段检查。
- **跨仓 HTTP 拦截器**：`responses`、`respx`、`httpx_mock`、`MSW` 拦截外部第三方域名时，仓库内通常无对应服务端源码定义，报告会在「静态盲区声明」中单独列出。

- **未知不等于通过**：无法求值的载荷、动态模型、复杂导入或辅助断言可能不产生发现，需核查输入数量与实际解析范围。
- **结果是审查线索**：先复核契约和业务语义；不应通过改业务契约、删除有效测试或机械追求零发现来满足工具。
