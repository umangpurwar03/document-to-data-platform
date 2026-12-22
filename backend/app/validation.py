"""Agentic validation: normalize raw extracted values, then check them.

Extraction (Gemini) produces raw strings. This module is the
deterministic guardrail layer on top:

- multiplier-aware numeric parsing: "4.5x" -> 4.5, "150 bps" -> 150 (bps),
  "1.50%" -> 1.5, "$12,500,000" -> 12500000.0, "12.5m" -> 12500000.0
- date normalization to ISO 8601 from common document formats
- required-field, type and numeric-range checks
- cross-field checks (invoice total = subtotal + tax; spread/rate sanity)

Every check is reported, never silently swallowed, so the UI can show a
validation report next to the structured output.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field as dc_field
from datetime import datetime
from typing import Any

from .schemas import ExtractionSchema, Field

_NUMBER_RE = re.compile(r"-?\d[\d,]*\.?\d*")
_SUFFIX_MULTIPLIERS = {"k": 1e3, "m": 1e6, "mn": 1e6, "b": 1e9, "bn": 1e9, "cr": 1e7}
_DATE_FORMATS = (
    "%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y", "%d %b %Y",
    "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%d-%b-%Y", "%Y/%m/%d",
)
_CURRENCY_CODES = {"USD", "EUR", "GBP", "INR", "JPY", "AUD", "CAD", "CHF", "SGD", "AED"}
_CURRENCY_SYMBOLS = {"$": "USD", "€": "EUR", "£": "GBP", "₹": "INR", "¥": "JPY"}


def parse_number(raw: Any) -> float | None:
    """Parse a numeric value out of document text, multiplier-aware.

    >>> parse_number("4.5x"), parse_number("150 bps"), parse_number("1.50%")
    (4.5, 150.0, 1.5)
    >>> parse_number("$12,500,000"), parse_number("12.5m"), parse_number("n/a")
    (12500000.0, 12500000.0, None)
    """
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip().lower().replace("−", "-")
    if not text or text in {"n/a", "na", "-", "none", "null"}:
        return None
    match = _NUMBER_RE.search(text)
    if not match:
        return None
    try:
        value = float(match.group().replace(",", ""))
    except ValueError:
        return None
    suffix = text[match.end():].strip().lstrip("x×% ").strip()
    # "12.5m" / "2bn" scale suffixes; "bps"/"%" are units, value stays as-is
    for token, factor in _SUFFIX_MULTIPLIERS.items():
        if suffix.startswith(token) and not suffix.startswith(("bps", "months")):
            value *= factor
            break
    return value


def bps_to_pct(bps: float) -> float:
    return bps / 100.0


def parse_date(raw: Any) -> str | None:
    """Normalize a document date to ISO 8601 (YYYY-MM-DD), or None."""
    if raw is None:
        return None
    text = str(raw).strip()
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_currency(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if text in _CURRENCY_SYMBOLS:
        return _CURRENCY_SYMBOLS[text]
    code = re.search(r"\b([A-Z]{3})\b", text.upper())
    if code and code.group(1) in _CURRENCY_CODES:
        return code.group(1)
    for symbol, iso in _CURRENCY_SYMBOLS.items():
        if symbol in text:
            return iso
    return None


def normalize_value(field: Field, raw: Any) -> Any:
    """Convert a raw extracted value to the field's canonical type."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if field.type == "number":
        return parse_number(raw)
    if field.type == "date":
        return parse_date(raw)
    if field.type == "currency":
        return parse_currency(raw)
    return str(raw).strip()


@dataclass
class ValidationIssue:
    field: str
    rule: str
    severity: str  # "error" | "warning"
    message: str

    def to_dict(self) -> dict:
        return {
            "field": self.field,
            "rule": self.rule,
            "severity": self.severity,
            "message": self.message,
        }


@dataclass
class ValidationReport:
    issues: list[ValidationIssue] = dc_field(default_factory=list)
    checks_run: int = 0

    @property
    def errors(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[ValidationIssue]:
        return [i for i in self.issues if i.severity == "warning"]

    @property
    def passed(self) -> bool:
        return not self.errors

    @property
    def score(self) -> float:
        """0..1 quality score: full marks minus weighted issue penalties."""
        if self.checks_run == 0:
            return 1.0
        penalty = len(self.errors) * 1.0 + len(self.warnings) * 0.25
        return max(0.0, round(1.0 - penalty / self.checks_run, 3))

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "score": self.score,
            "checks_run": self.checks_run,
            "errors": [i.to_dict() for i in self.errors],
            "warnings": [i.to_dict() for i in self.warnings],
        }


def validate(schema: ExtractionSchema, values: dict[str, Any]) -> ValidationReport:
    """Run all validation rules for a schema over normalized values."""
    report = ValidationReport()

    for f in schema.fields:
        value = values.get(f.name)
        report.checks_run += 1
        if value is None:
            if f.required:
                report.issues.append(ValidationIssue(
                    f.name, "required", "error", f"{f.label} is required but missing."))
            continue
        if f.type == "number":
            report.checks_run += 1
            if not isinstance(value, (int, float)):
                report.issues.append(ValidationIssue(
                    f.name, "type", "error", f"{f.label} is not numeric: {value!r}."))
                continue
            if f.minimum is not None and value < f.minimum:
                report.issues.append(ValidationIssue(
                    f.name, "range", "error",
                    f"{f.label} {value} is below minimum {f.minimum}."))
            if f.maximum is not None and value > f.maximum:
                report.issues.append(ValidationIssue(
                    f.name, "range", "error",
                    f"{f.label} {value} exceeds maximum {f.maximum}."))
        if f.type == "date" and parse_date(value) is None:
            report.checks_run += 1
            report.issues.append(ValidationIssue(
                f.name, "date_format", "error",
                f"{f.label} is not a valid date: {value!r}."))

    _cross_field_checks(schema, values, report)
    return report


def _cross_field_checks(
    schema: ExtractionSchema, values: dict[str, Any], report: ValidationReport
) -> None:
    # Invoice reconciliation: total must equal subtotal + tax (1 cent/unit tol.)
    if schema.id == "invoice":
        subtotal, tax, total = (values.get(k) for k in
                                ("subtotal", "tax_amount", "total_amount"))
        if all(isinstance(v, (int, float)) for v in (subtotal, tax, total)):
            report.checks_run += 1
            if abs((subtotal + tax) - total) > 0.01:
                report.issues.append(ValidationIssue(
                    "total_amount", "cross_field", "error",
                    f"Total {total} != subtotal {subtotal} + tax {tax} "
                    f"(= {subtotal + tax})."))

    # Spread sanity: the all-in rate should normally cover the spread alone.
    spread, rate = values.get("spread_bps"), values.get("interest_rate_pct")
    if isinstance(spread, (int, float)) and isinstance(rate, (int, float)):
        report.checks_run += 1
        if bps_to_pct(spread) > rate:
            report.issues.append(ValidationIssue(
                "interest_rate_pct", "cross_field", "warning",
                f"Spread {spread} bps ({bps_to_pct(spread):.2f}%) exceeds the "
                f"all-in interest rate {rate}% — check the extraction."))

    # Maturity should not precede the valuation / invoice date.
    start = values.get("valuation_date") or values.get("invoice_date")
    end = values.get("maturity_date") or values.get("due_date")
    if start and end and parse_date(start) and parse_date(end):
        report.checks_run += 1
        if parse_date(end) < parse_date(start):
            report.issues.append(ValidationIssue(
                "maturity_date", "cross_field", "warning",
                f"End date {end} is before start date {start}."))
