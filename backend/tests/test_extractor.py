"""Pipeline tests via the local-dev extractor — no network/keys.

The deterministic extractor is exercised only with ALLOW_DEMO_MODE
explicitly on, exactly as in local development. Production behaviour
(503 when unconfigured, Gemini otherwise) is covered in test_api.py.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest

from app.cache import TTLCache, cache_key
from app.config import Settings
from app.extractor import EngineNotConfigured, demo_extract, extract
from app.schemas import SCHEMAS, SchemaError, get_schema, resolve_schema

HOLDING_DOC = """PRIVATE MARKETS HOLDING STATEMENT
Fund Name: Aurora Private Credit Fund III
Borrower: Northwind Logistics Group
Instrument: Senior Secured Term Loan
Currency: USD
Principal Amount: $12,500,000
Spread: 450 bps
Interest Rate: 9.75%
Leverage Multiple: 4.5x
Valuation Date: 31 Dec 2026
Maturity Date: 15 Jun 2030
"""

INVOICE_DOC = """TAX INVOICE
Invoice Number: INV-2026-1042
Vendor: Kaveri Cloud Services Pvt Ltd
Currency: INR
Invoice Date: 05/12/2026
Due Date: 04/01/2027
Subtotal: 250,000
Tax: 45,000
Total: 295,000
"""


def _demo_settings() -> Settings:
    return Settings(gemini_api_key="", google_service_account_json="",
                    allow_demo_mode=True)


def test_demo_extract_matches_labels_and_aliases():
    schema = get_schema("private_markets_holding")
    found = demo_extract(schema, HOLDING_DOC)
    assert found["fund_name"][0] == "Aurora Private Credit Fund III"
    assert found["spread_bps"][0] == "450 bps"
    assert found["fund_name"][1] >= 0.9  # exact label -> high confidence
    assert "Spread" in found["spread_bps"][2]  # source snippet kept


def test_pipeline_normalizes_and_validates_holding():
    result = extract(get_schema("private_markets_holding"), HOLDING_DOC,
                     _demo_settings()).to_dict()
    assert result["mode"] == "demo"
    data = result["data"]
    assert data["principal_amount"] == 12_500_000.0
    assert data["spread_bps"] == 450.0
    assert data["interest_rate_pct"] == 9.75
    assert data["leverage_multiple"] == 4.5  # "4.5x" multiplier normalized
    assert data["valuation_date"] == "2026-12-31"
    assert data["maturity_date"] == "2030-06-15"
    assert result["validation"]["passed"] is True
    steps = [t["step"] for t in result["trace"]]
    assert steps == ["parse", "extract", "normalize", "validate", "output"]


def test_pipeline_invoice_reconciles():
    result = extract(get_schema("invoice"), INVOICE_DOC, _demo_settings()).to_dict()
    assert result["data"]["total_amount"] == 295_000.0
    assert result["validation"]["passed"] is True


def test_missing_required_fields_reported_not_invented():
    result = extract(get_schema("invoice"), "Invoice Number: X-1\n",
                     _demo_settings()).to_dict()
    assert result["data"]["vendor"] is None
    assert result["validation"]["passed"] is False
    missing = {e["field"] for e in result["validation"]["errors"]
               if e["rule"] == "required"}
    assert "vendor" in missing and "total_amount" in missing


def test_all_schemas_have_required_fields():
    for schema in SCHEMAS.values():
        assert any(f.required for f in schema.fields)
        assert schema.to_public_dict()["id"] == schema.id


def test_cache_lru_and_ttl():
    cache = TTLCache(max_entries=2, ttl_seconds=60)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1
    cache.set("c", 3)  # evicts least-recently-used ("b")
    assert cache.get("b") is None
    assert cache.get("c") == 3
    assert cache.stats()["hits"] >= 2

    expired = TTLCache(max_entries=2, ttl_seconds=-1)
    expired.set("x", 9)
    assert expired.get("x") is None


def test_cache_key_is_content_addressed():
    assert cache_key("invoice", "doc", "demo") == cache_key("invoice", "doc", "demo")
    assert cache_key("invoice", "doc", "demo") != cache_key("invoice", "doc2", "demo")


def test_unconfigured_engine_refuses_to_fake_results():
    settings = Settings(gemini_api_key="", google_service_account_json="",
                        allow_demo_mode=False)
    with pytest.raises(EngineNotConfigured):
        extract(get_schema("invoice"), INVOICE_DOC, settings)


def test_custom_fields_only_schema():
    schema = resolve_schema("custom", [
        {"name": "vendor", "label": "Vendor", "type": "string", "required": True},
        {"name": "total_amount", "label": "Total", "type": "number"},
    ])
    assert schema.id == "custom"
    result = extract(schema, INVOICE_DOC, _demo_settings()).to_dict()
    assert result["data"]["vendor"] == "Kaveri Cloud Services Pvt Ltd"
    assert result["data"]["total_amount"] == 295_000.0


def test_custom_fields_extend_builtin_schema():
    schema = resolve_schema("invoice", [
        {"name": "po_number", "label": "PO Number", "type": "string"},
    ])
    names = [f.name for f in schema.fields]
    assert "invoice_number" in names and "po_number" in names


def test_invalid_custom_field_rejected():
    with pytest.raises(SchemaError):
        resolve_schema("custom", [{"name": "Bad Name!", "type": "string"}])
    with pytest.raises(SchemaError):
        resolve_schema("custom", [{"name": "ok_name", "type": "blob"}])
    with pytest.raises(SchemaError):
        resolve_schema("no_such_schema")
