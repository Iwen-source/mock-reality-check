# mock-reality-check

**Deterministic Mock-Contract Drift & Isolated Sandbox Micro-Mutation Test Auditor** — a cross-client Agent Skill and DeepSeek Harness (DSH) plugin (`Python >= 3.10`, stdlib-only, zero external runtime dependencies) for **Python** (`pytest`, `unittest.mock`, `monkeypatch`) and **TypeScript / JavaScript** (`vitest`, `jest`, `node:test`, Playwright).

AI coding agents frequently pass CI by patching non-existent symbols, mocking stale return dictionaries that drift from real `@dataclass` / Pydantic / `TypedDict` / TypeScript `interface` schemas, mocking the function under test itself, or writing hollow assertions that stay green even when production logic is broken. `mock-reality-check` eliminates fake green tests with two deterministic verification layers:

1. **Static AST Contract & Assertion Audit (`scan`)**: Cross-checks every mock target, mocked return payload, and call-signature assertion in your tests against the real models and function signatures in your codebase (`MRC001`–`MRC006`).
2. **Isolated Sandbox Micro-Mutation Audit (`mutate` / `verify`)**: Copies code into an isolated sandbox (with NTFS-junction-safe cleanup and zero mutation of your working tree), injects compile-checked single-line logic mutations on target files or `git diff` lines, and flags any mutant where your tests still pass green (`MRC007`).

---

## Rules (`MRC001`–`MRC007`)

| Rule ID | Severity | Languages | What It Catches |
|---|---|---|---|
| `MRC001` | `HIGH` | Python / TS / JS | **Ghost Patch / Spy Target**: `@patch`, `monkeypatch.setattr`, `vi.mock`, or `spyOn` targeting a non-existent module, unimported symbol, or deleted export. |
| `MRC002` | `HIGH` | Python / TS / JS | **Mock Return Shape Drift**: Hallucinated fields, missing required fields, primitive/literal-union type mismatches, or returning a raw `dict` for an attribute-accessed `@dataclass` / `BaseModel`. |
| `MRC003` | `HIGH` | Python / TS / JS | **Call Signature Drift**: `assert_called_with` / `toHaveBeenCalledWith` passing too many positional arguments, missing required parameters, or unknown keyword arguments. |
| `MRC004` | `MED` | Python | **Unconstrained Internal Mock**: Patching internal repository modules without `autospec=True` / `spec_set`. |
| `MRC005` | `HIGH` | Python | **Tautological SUT Self-Mock**: Patching the function under test itself and invoking the mock directly. |
| `MRC006` | `HIGH` / `MED` | Python / TS / JS | **Hollow Assertion**: Zero assertions, dangling `expect(x);` without a matcher, tautologies (`assert True`, `expect(true).toBe(true)`), or mock-heavy tests that only check `is not None` / `toBeDefined()`. |
| `MRC007` | `HIGH` | Python / TS / JS | **Surviving Micro-Mutant**: Flipping a comparison, boolean operator, arithmetic sign, or return value in production code leaves the test suite 100% green. |

Full rule specifications and repair examples: [`skills/mock-reality-check/references/rules.md`](skills/mock-reality-check/references/rules.md).

---

## Installation

### 1. DeepSeek Harness (DSH) / `dsh-market`

```bash
dsh plugin add github:Iwen-source/mock-reality-check
```

Or install directly in the **dsh-market** storefront under the **Skills** category.

### 2. Claude Code / Antigravity / Codex / WorkBuddy

```bash
# Project-level or user-level agent skills directory
git clone https://github.com/Iwen-source/mock-reality-check.git
cp -r mock-reality-check/skills/mock-reality-check ~/.agents/skills/mock-reality-check
```

### 3. Standalone Python CLI (`pip` / `uv`)

```bash
pip install git+https://github.com/Iwen-source/mock-reality-check.git
mrc scan /path/to/repo
```

---

## CLI Usage

```bash
# 1. Static AST mock-contract & assertion audit across an entire repository
python skills/mock-reality-check/scripts/mrc.py scan /path/to/repo

# 2. Audit only files/lines modified since a Git reference
python skills/mock-reality-check/scripts/mrc.py scan /path/to/repo --diff HEAD

# 3. Full gate: static contract scan + isolated sandbox micro-mutation
python skills/mock-reality-check/scripts/mrc.py verify /path/to/repo \
  --target src/billing/checkout.py \
  --tests tests/test_checkout.py

# 4. Inspect detailed contract evidence for a finding or rule
python skills/mock-reality-check/scripts/mrc.py explain /path/to/repo --finding F-001
python skills/mock-reality-check/scripts/mrc.py explain --rule MRC002
```

### Exit Codes

- `0`: Clean pass (no findings `>= --fail-on` and no `MED` warnings).
- `1`: Warning only (no findings `>= --fail-on`, `MED` warnings present).
- `2`: Blocked (one or more findings `>= --fail-on`, default `HIGH`).
- `3`: Invalid CLI arguments, invalid path, or baseline test suite already failing prior to mutation.

---

## License

[MIT](LICENSE)
