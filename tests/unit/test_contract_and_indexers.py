"""Unit tests for contract matching, Python AST indexer, and TS structural parser."""

from __future__ import annotations

from pathlib import Path

from mrc.contract import check_call_against_signature, check_payload_against_func
from mrc.models import CallAssertion, FieldSpec, FuncSpec, ParamSpec, PayloadValue, SchemaSpec
from mrc.ts_auditor import parse_js_literal
from mrc.ts_indexer import index_ts_sources

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def test_attr_schema_rejects_raw_dict_and_flags_hallucinated_keys():
    user_schema = SchemaSpec(
        name="User",
        qualified_name="app.models.User",
        file="app/models.py",
        line=5,
        fields={
            "id": FieldSpec(name="id", type_tag="int", required=True),
            "email": FieldSpec(name="email", type_tag="str", required=True),
        },
        strict_keys=True,
        access_mode="attr",
    )
    fn = FuncSpec(
        name="get_user",
        qualified_name="app.svc.get_user",
        module_key="app.svc",
        file="app/svc.py",
        line=10,
        return_schema="User",
    )
    bad_payload = PayloadValue(
        kind="dict",
        type_tag="dict",
        dict_entries={"user_id": PayloadValue(kind="primitive", type_tag="int", literal_val=1)},
    )
    issues = check_payload_against_func(fn, bad_payload, {"User": user_schema})
    messages = [m for _, m in issues]
    assert any("属性模型" in m and "AttributeError" in m for m in messages)
    assert any("user_id" in m for m in messages)
    assert any("email" in m for m in messages)


def test_call_signature_binding_detects_extra_positional_and_unknown_kw():
    fn = FuncSpec(
        name="charge",
        qualified_name="app.pay.charge",
        module_key="app.pay",
        file="app/pay.py",
        line=3,
        params=[
            ParamSpec(name="amount", kind="pos_or_kw", has_default=False, type_tag="int"),
            ParamSpec(name="currency", kind="kwonly", has_default=True, type_tag="str"),
        ],
    )
    err_pos = check_call_against_signature(
        fn,
        CallAssertion(pos_count=2, has_star_args=False, kw_names=set(), has_double_star=False, line=20),
    )
    assert err_pos is not None and "位置参数过多" in err_pos

    err_kw = check_call_against_signature(
        fn,
        CallAssertion(pos_count=1, has_star_args=False, kw_names={"curr"}, has_double_star=False, line=21),
    )
    assert err_kw is not None and "curr" in err_kw


def test_ts_indexer_and_js_literal_parser_handles_spread_gracefully():
    ts_repo = FIXTURES / "ts_bad_repo"
    idx = index_ts_sources(ts_repo, [ts_repo / "src" / "api" / "user.ts"])
    assert "UserDto" in idx.schemas
    dto = idx.schemas["UserDto"]
    assert dto.fields["id"].required is True
    assert dto.fields["age"].required is False
    assert dto.fields["role"].literals == ("admin", "member")

    # Spread literal should degrade to unknown rather than false-positive missing keys
    spread_val = parse_js_literal("{ ...baseUser, role: 'admin' }")
    assert spread_val.kind == "unknown"


def test_class_method_patch_and_magicmock_partial_bag_detection(tmp_path: Path):
    from mrc.discover import discover_repo
    from mrc.py_auditor import audit_python_tests
    from mrc.py_indexer import index_python_sources

    svc_dir = tmp_path / "pkg"
    svc_dir.mkdir()
    (svc_dir / "__init__.py").write_text("", encoding="utf-8")
    (svc_dir / "client.py").write_text(
        "from dataclasses import dataclass\n\n"
        "@dataclass\n"
        "class ChargeReceipt:\n"
        "    tx_id: str\n"
        "    amount: int\n\n"
        "class PaymentClient:\n"
        "    def charge(self, amount: int) -> ChargeReceipt:\n"
        "        return ChargeReceipt(tx_id='tx1', amount=amount)\n",
        encoding="utf-8",
    )
    (svc_dir / "service.py").write_text(
        "from .client import PaymentClient\n\n"
        "def pay(amount: int) -> str:\n"
        "    client = PaymentClient()\n"
        "    return client.charge(amount).tx_id\n",
        encoding="utf-8",
    )
    tdir = tmp_path / "tests"
    tdir.mkdir()
    (tdir / "test_service.py").write_text(
        "from unittest.mock import MagicMock, patch\n"
        "from pkg.service import pay\n\n"
        "@patch('pkg.service.PaymentClient', autospec=True)\n"
        "def test_pay_hallucinated_magicmock_attr(mock_cls):\n"
        "    mock_cls.return_value.charge.return_value = MagicMock(transaction_id='tx_bad', amount=100)\n"
        "    res = pay(100)\n"
        "    assert res is not None\n",
        encoding="utf-8",
    )

    layout = discover_repo(tmp_path)
    idx = index_python_sources(tmp_path, layout.py_sources)
    res = audit_python_tests(tmp_path, layout.py_tests, idx)
    rules = {f.rule_id for f in res.findings}
    assert "MRC002" in rules
    assert any("transaction_id" in f.detail for f in res.findings if f.rule_id == "MRC002")

