import { test } from "node:test";
import assert from "node:assert/strict";
import {
  parseNumber, parseDate, parseCurrency, validate, resolveSchema, SCHEMAS,
} from "../src/index.js";

test("multiplier-aware number parsing", () => {
  assert.equal(parseNumber("4.5x"), 4.5);
  assert.equal(parseNumber("150 bps"), 150);
  assert.equal(parseNumber("1.50%"), 1.5);
  assert.equal(parseNumber("$12,500,000"), 12500000);
  assert.equal(parseNumber("12.5m"), 12500000);
  assert.equal(parseNumber("2bn"), 2e9);
  assert.equal(parseNumber("60 months"), 60);
  assert.equal(parseNumber("n/a"), null);
  assert.equal(parseNumber(null), null);
});

test("date normalization to ISO", () => {
  assert.equal(parseDate("2026-12-31"), "2026-12-31");
  assert.equal(parseDate("31/12/2026"), "2026-12-31");
  assert.equal(parseDate("31 Dec 2026"), "2026-12-31");
  assert.equal(parseDate("December 31, 2026"), "2026-12-31");
  assert.equal(parseDate("not a date"), null);
});

test("currency normalization", () => {
  assert.equal(parseCurrency("USD"), "USD");
  assert.equal(parseCurrency("$"), "USD");
  assert.equal(parseCurrency("₹"), "INR");
  assert.equal(parseCurrency("amount in EUR"), "EUR");
  assert.equal(parseCurrency("???"), null);
});

test("invoice cross-field validation", () => {
  const ok = validate(SCHEMAS.invoice, {
    invoice_number: "INV-1", vendor: "Acme", currency: "INR",
    invoice_date: "2026-12-05", due_date: null,
    subtotal: 250000, tax_amount: 45000, total_amount: 295000,
  });
  assert.equal(ok.passed, true);
  assert.equal(ok.score, 1);

  const bad = validate(SCHEMAS.invoice, {
    invoice_number: "INV-1", vendor: "Acme", currency: "INR",
    invoice_date: "2026-12-05", due_date: null,
    subtotal: 250000, tax_amount: 45000, total_amount: 300000,
  });
  assert.equal(bad.passed, false);
  assert.ok(bad.checks.some((c) => c.status === "fail"));
});

test("schema resolution and custom fields", () => {
  assert.equal(resolveSchema("invoice").id, "invoice");
  const custom = resolveSchema("custom", [{ name: "po_number", required: true }]);
  assert.equal(custom.fields[0].name, "po_number");
  assert.throws(() => resolveSchema("nope"), /Unknown schema_id/);
  assert.throws(() => resolveSchema("custom", [{ name: "Bad Name" }]),
    /Invalid custom field name/);
});
