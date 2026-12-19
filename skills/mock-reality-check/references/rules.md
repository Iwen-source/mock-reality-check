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
| `MRC007` | `SURVIVING_MUTANT` | `HIGH` | `DEFINITE` | Python / TS / JS | 单点翻转业务条件、算术符号或破坏返回值后，测试套件依然 100% 绿灯通过 |

---

## 2. 静态契约与反幻觉规则（MRC001–MRC006）

### `MRC001`：幽灵 Patch / Spy 目标
- **判定条件**：
  - Python：`@patch("pkg.mod.fn")`、`patch.object(mod, "fn")`、`monkeypatch.setattr(mod, "fn", ...)` 指向仓库内模块，但目标模块既未定义 `fn`，也未通过 `import` / `from ... import fn` 暴露该符号（含经典的“Patch 在定义处而非使用处”反向错误：被测模块根本没导入该名字）。
  - TS/JS：`vi.mock('../api/ghost')` 模块文件不存在，或工厂函数 `() => ({ fakeFn: vi.fn() })` / `vi.spyOn(api, 'fakeFn')` 中的符号不在目标模块的 `export` 集合内。
- **修复示例**：
  ```python
  # 错误：payment.py 已将 charge_card 重命名为 capture_charge
  @patch("app.orders.charge_card")

  # 正确：对齐真实导入符号并绑定 autospec
  @patch("app.orders.capture_charge", autospec=True)
  ```

### `MRC002`：Mock 返回值契约漂移
- **契约提取源**：
  - Python：`@dataclass`、Pydantic `BaseModel` / `SQLModel`、`TypedDict`（识别 `total=False`、`Required`、`NotRequired`）、`NamedTuple`、函数返回注解（自动解包 `Optional[T]`、`T | None`、`list[T]`、`Awaitable[T]`），以及无注解函数体内的直接 `return {"k": ...}` 字典键交集（标为 `POSSIBLE`）。
  - TS/JS：`interface`、对象字面量 `type`、函数返回注解（自动解包 `Promise<T>`、`T[]`、`Array<T>`、`T | null | undefined` 及字面量联合类型 `'paid' | 'failed'`）。
- **四类典型漂移**：
  1. **访问模式冲突**：真实函数返回 `@dataclass` / `BaseModel`（属性访问 `.email`），Mock 却赋值为裸 `dict` `{"email": "..."}`。
  2. **幻觉/过期字段**：Mock 载荷出现契约中不存在的字段（自动给出编辑距离最近的字段提示，如 `user_id -> 疑似 id`）。
  3. **缺失必填字段**：漏掉无默认值且非 Optional 的字段。
  4. **类型与字面量枚举冲突**：如契约要求 `Literal["paid", "failed"]`，Mock 写了 `"success"`；或契约要求 `int`，Mock 写了 `"100"`。

### `MRC003`：Mock 调用签名冲突
- **判定条件**：将 `assert_called_with`、`assert_called_once_with`、`assert_any_call`、`toHaveBeenCalledWith` 以及测试内直接调用 Mock 的实参列表，与真实 `FuncSpec` 参数表（`posonly`、`pos_or_kw`、`*args`、`kwonly`、`**kwargs`、必填项）做静态绑定校验。

### `MRC004`：无规格约束的内部 Mock
- **判定条件**：Python 测试对仓库内部模块调用 `patch` / `mocker.patch` 时未设置 `autospec=True`、`spec=...` 或 `spec_set=...`。

### `MRC005`：被测对象自 Mock
- **判定条件**：测试构造了 Mock 变量并在测试体内仅调用了该 Mock 对象本身（0 次真实业务函数调用），或 `test_<fn>` 直接将 `<fn>` 自身 Patch 掉并调用。

### `MRC006`：空壳与弱断言
- **HIGH 级**：测试体内无任何 `assert` / `pytest.raises` / `expect(...)`，或仅含 `assert True`、`assert x == x`、`expect(true).toBe(true)`。
- **MED 级**：测试搭建了 Mock 依赖，却只写了 `assert result is not None`、`mock.assert_called()`、`expect(res).toBeDefined()`，对核心业务计算值零校验。

---

## 3. 工作副本微变异规则（MRC007）

`mutate` / `verify` 会实际运行项目测试，需使用可信项目及用户授权的运行环境。

1. 在 `<out>/../.sandbox` 建立工作副本，部分大文件使用硬链接，`node_modules`、`data`、`public` 等目录可能通过链接共享。临时目录重定向不构成权限、网络或外部系统隔离，测试可能修改共享数据。
2. 有候选变异时先执行未变异基线；基线失败返回执行错误。后续单个变异的超时阈值为 `max(5s, 4 × T_base)`。
3. Python 用 AST 选择候选行并进行 `compile()` 检查；TS/JS 使用有限文本替换，没有相同的编译预检。常见算子包括条件翻转、布尔操作翻转、算术符号替换和返回值替换，支持程度因语言和语法而异。
4. 测试命令仍返回0记为 `SURVIVED` 并产生 `MRC007`；非零记为 `KILLED`，超时单列 `TIMEOUT`。当前分数将 KILLED 和 TIMEOUT 都计入检出。

**存活不自动证明测试有错。** 需要判断变异是否改变可达业务行为、测试选择是否正确；等价变异不应靠无意义断言“消灭”。非零退出也可能来自语法、依赖或基础设施错误，不能把所有 KILLED 都解释为业务断言成功。没有候选时零发现不表示有效执行了变异验证。

---

## 4. 误报抑制与静态盲区边界

- **展开运算符自动豁免**：当 Python 字典含 `**base_fixture` 或 TS 对象字面量含 `{ ...baseUser, name: 'x' }` 时，因静态无法闭合完整键集合，引擎自动跳过缺失键判定，避免误报。
- **`MagicMock(field=val)` 部分属性包语义**：使用 `MagicMock(user_id=1)` 时仅校验显式传入的字段是否存在于契约及类型是否匹配，不报未显式列出的字段缺失；使用 `SimpleNamespace(...)` 或裸 `dict` 时执行全量必填字段检查。
- **跨仓 HTTP 拦截器**：`responses`、`respx`、`httpx_mock`、`MSW` 拦截外部第三方域名时，仓库内通常无对应服务端源码定义，报告会在「静态盲区声明」中单独列出。

- **未知不等于通过**：无法求值的载荷、动态模型、复杂导入或辅助断言可能不产生发现，需核查输入数量与实际解析范围。
- **结果是审查线索**：先复核契约和业务语义；不应通过改业务契约、删除有效测试或机械追求零发现来满足工具。
