"""Validation and normalization tests — no network, no API keys."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.schemas import get_schema
from app.validation import bps_to_pct, parse_currency, parse_date, parse_number, validate


def test_multiplier_aware_number_parsing():
    assert parse_number("4.5x") == 4.5
    assert parse_number("150 bps") == 150.0
    assert parse_number("1.50%") == 1.5
    assert parse_number("$12,500,000") == 12_500_000.0
    assert parse_number("12.5m") == 12_500_000.0
    assert parse_number("2bn") == 2_000_000_000.0
    assert parse_number(42) == 42.0
    assert parse_number("n/a") is None
    assert parse_number(None) is None
    assert parse_number("no digits here") is None


def test_bps_conversion():
    assert bps_to_pct(150) == 1.5
    assert bps_to_pct(450) == 4.5


def test_date_normalization():
    assert parse_date("2026-12-31") == "2026-12-31"
    assert parse_date("31 Dec 2026") == "2026-12-31"
    assert parse_date("Dec 31, 2026") == "2026-12-31"
    assert parse_date("31/12/2026") == "2026-12-31"
    assert parse_date("not a date") is None


def test_currency_normalization():
    assert parse_currency("USD") == "USD"
    assert parse_currency("$") == "USD"
    assert parse_currency("₹") == "INR"
    assert parse_currency("Amount in EUR") == "EUR"
    assert parse_currency("???") is None


def test_invoice_cross_field_reconciliation_passes():
    schema = get_schema("invoice")
    values = {
        "invoice_number": "INV-1", "vendor": "Acme", "currency": "INR",
        "invoice_date": "2026-12-05", "due_date": "2027-01-04",
        "subtotal": 250_000.0, "tax_amount": 45_000.0, "total_amount": 295_000.0,
    }
    report = validate(schema, values)
    assert report.passed
    assert report.score == 1.0


def test_invoice_cross_field_mismatch_is_an_error():
    schema = get_schema("invoice")
    values = {
        "invoice_number": "INV-1", "vendor": "Acme", "currency": "INR",
        "invoice_date": "2026-12-05",
        "subtotal": 250_000.0, "tax_amount": 45_000.0, "total_amount": 300_000.0,
    }
    report = validate(schema, values)
    assert not report.passed
    assert any(i.rule == "cross_field" for i in report.errors)


def test_required_and_range_checks():
    schema = get_schema("private_markets_holding")
    report = validate(schema, {"spread_bps": 9000.0})  # over max, rest missing
    rules = {(i.field, i.rule) for i in report.errors}
    assert ("fund_name", "required") in rules
    assert ("spread_bps", "range") in rules
    assert report.score < 1.0


def test_spread_exceeding_all_in_rate_warns():
    schema = get_schema("loan_term_sheet")
    values = {
        "borrower": "Helios", "lender": "Meridian", "currency": "USD",
        "facility_amount": 40_000_000.0, "spread_bps": 900.0,
        "interest_rate_pct": 8.25,
    }
    report = validate(schema, values)
    assert report.passed  # warning only, not an error
    assert any(i.rule == "cross_field" for i in report.warnings)
