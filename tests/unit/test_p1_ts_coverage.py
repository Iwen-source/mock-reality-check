"""Regression tests for P1-04 (TS class methods, interface extends, T|undefined, strings) & P1-05 (TS auditor)."""

from __future__ import annotations

from pathlib import Path

from mrc.ts_auditor import audit_ts_tests
from mrc.ts_indexer import index_ts_sources


def test_p1_04_ts_class_methods_extends_undefined_and_string_guard(tmp_path: Path) -> None:
    repo = tmp_path / "ts_idx_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "service.ts").write_text(
        "export interface BaseUser {\n"
        "  id: number;\n"
        "  tag: string | undefined;\n"
        "}\n"
        "export interface AdminUser extends BaseUser {\n"
        "  role: string;\n"
        "}\n"
        "export const fakeInString = 'export function ghostFn(a: number): string { return \"\"; }';\n"
        "export class UserService {\n"
        "  async getAdmin(uid: number): Promise<AdminUser> {\n"
        "    return { id: uid, tag: undefined, role: 'admin' };\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )

    idx = index_ts_sources(repo, [repo / "src" / "service.ts"])

    # 1. String literal fake declaration must NOT be indexed
    assert "src/service::ghostFn" not in idx.functions

    # 2. Interface extends must merge BaseUser fields into AdminUser
    admin = idx.schemas["src/service::AdminUser"]
    assert "id" in admin.fields
    assert "role" in admin.fields
    # 3. `tag: string | undefined` is still a required key in TS (not optional `tag?:`)
    assert "tag" in admin.fields
    assert admin.fields["tag"].required is True

    # 4. Class method must be indexed
    assert "src/service::UserService.getAdmin" in idx.functions
    mfunc = idx.functions["src/service::UserService.getAdmin"]
    assert mfunc.return_schema == "AdminUser"


def test_p1_05_ts_mock_impl_matchers_before_each_prototype_alias_and_string_expect(tmp_path: Path) -> None:
    repo = tmp_path / "ts_aud_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "api.ts").write_text(
        "export interface Item {\n"
        "  id: number;\n"
        "  title: string;\n"
        "}\n"
        "export function fetchItem(id: number): Item {\n"
        "  return { id, title: 'ok' };\n"
        "}\n"
        "export class ItemClient {\n"
        "  load(id: number): Item {\n"
        "    return { id, title: 'ok' };\n"
        "  }\n"
        "}\n",
        encoding="utf-8",
    )
    (repo / "src" / "api.test.ts").write_text(
        "import { describe, it, beforeEach, expect, vi } from 'vitest';\n"
        "import { fetchItem, ItemClient } from './api';\n"
        "vi.mock('@/unconfigured/alias', () => ({ x: 1 }));\n"
        "describe('api', () => {\n"
        "  beforeEach(() => {\n"
        "    vi.mocked(fetchItem).mockImplementation(() => ({ id: 1, wrongKey: 'bad' }));\n"
        "  });\n"
        "  it('checks nth called with wrong arity', () => {\n"
        "    expect(fetchItem).toHaveBeenNthCalledWith(1, 10, 'extra_arg');\n"
        "  });\n"
        "  it('spies on prototype method with drifted payload', () => {\n"
        "    vi.spyOn(ItemClient.prototype, 'load').mockReturnValue({ id: 1, badField: true });\n"
        "    const c = new ItemClient();\n"
        "    expect(c.load(1).id).toBe(1);\n"
        "  });\n"
        "  it('string expect is still hollow', () => {\n"
        "    const msg = 'expect(1).toBe(1)';\n"
        "    console.log(msg);\n"
        "  });\n"
        "});\n",
        encoding="utf-8",
    )

    idx = index_ts_sources(repo, [repo / "src" / "api.ts"])
    res = audit_ts_tests(repo, [repo / "src" / "api.test.ts"], idx)

    # 1. Unconfigured `@/` alias without tsconfig must NOT emit DEFINITE ghost module MRC001
    assert not any(f.rule_id == "MRC001" and "@/unconfigured/alias" in f.title and f.certainty == "DEFINITE" for f in res.findings)
    # 2. beforeEach mockImplementation payload drift -> MRC002
    assert any(f.rule_id == "MRC002" and f.test_name == "<beforeEach>" for f in res.findings)
    # 3. toHaveBeenNthCalledWith wrong arity -> MRC003
    assert any(f.rule_id == "MRC003" and "checks nth called" in f.test_name for f in res.findings)
    # 4. ItemClient.prototype spyOn payload drift -> MRC002
    assert any(f.rule_id == "MRC002" and "prototype method" in f.test_name for f in res.findings)
    # 5. String literal 'expect(1).toBe(1)' must NOT count as real assertion -> MRC006
    assert any(f.rule_id == "MRC006" and "string expect" in f.test_name for f in res.findings)
