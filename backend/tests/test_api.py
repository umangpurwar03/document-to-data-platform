"""API tests: health, 503-when-unconfigured, file upload, custom fields.

Gemini is mocked at the transport layer (httpx.post) so the real
pipeline — prompt, structured-output parsing, normalization, validation
— runs end to end with no network and no real credentials.
"""
import io
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from fastapi.testclient import TestClient

from app import extractor as extractor_module
from app import main as main_module
from app.documents import DocumentError, parse_upload

INVOICE_TXT = (
    "TAX INVOICE\nInvoice Number: INV-2026-1042\n"
    "Vendor: Kaveri Cloud Services Pvt Ltd\nCurrency: INR\n"
    "Invoice Date: 05/12/2026\nDue Date: 04/01/2027\n"
    "Subtotal: 250,000\nTax: 45,000\nTotal: 295,000\n"
)

GEMINI_INVOICE_JSON = json.dumps({
    "invoice_number": {"value": "INV-2026-1042", "confidence": 0.99,
                       "source_snippet": "Invoice Number: INV-2026-1042"},
    "vendor": {"value": "Kaveri Cloud Services Pvt Ltd", "confidence": 0.97,
               "source_snippet": "Vendor: Kaveri Cloud Services Pvt Ltd"},
    "currency": {"value": "INR", "confidence": 0.99,
                 "source_snippet": "Currency: INR"},
    "invoice_date": {"value": "05/12/2026", "confidence": 0.95,
                     "source_snippet": "Invoice Date: 05/12/2026"},
    "due_date": {"value": "04/01/2027", "confidence": 0.95,
                 "source_snippet": "Due Date: 04/01/2027"},
    "subtotal": {"value": "250,000", "confidence": 0.98,
                 "source_snippet": "Subtotal: 250,000"},
    "tax_amount": {"value": "45,000", "confidence": 0.98,
                   "source_snippet": "Tax: 45,000"},
    "total_amount": {"value": "295,000", "confidence": 0.98,
                     "source_snippet": "Total: 295,000"},
})


@pytest.fixture()
def client(monkeypatch):
    # Start every test unconfigured, demo mode off, empty cache/rate state.
    monkeypatch.setattr(main_module.settings, "gemini_api_key", "")
    monkeypatch.setattr(main_module.settings, "google_service_account_json", "")
    monkeypatch.setattr(main_module.settings, "allow_demo_mode", False)
    main_module._cache._store.clear()
    main_module._rate_hits.clear()
    return TestClient(main_module.app)


def _mock_gemini(monkeypatch, text=GEMINI_INVOICE_JSON):
    captured = {}

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"candidates": [{"content": {"parts": [{"text": text}]}}]}

    def fake_post(url, json=None, headers=None, timeout=None):
        captured.update(url=url, payload=json, headers=headers)
        return FakeResponse()

    monkeypatch.setattr(extractor_module.httpx, "post", fake_post)
    monkeypatch.setattr(main_module.settings, "gemini_api_key", "test-key")
    return captured


# --- health / schemas -------------------------------------------------------

def test_health_reports_unconfigured_engine(client):
    body = client.get("/health").json()
    assert body["status"] == "ok"
    assert body["engine_configured"] is False
    assert body["model"] is None


def test_schemas_listed(client):
    ids = {s["id"] for s in client.get("/schemas").json()["schemas"]}
    assert ids == {"private_markets_holding", "invoice", "loan_term_sheet"}


# --- 503 when unconfigured: never fake results ------------------------------

def test_extract_text_503_when_unconfigured(client):
    resp = client.post("/extract", json={
        "document_text": INVOICE_TXT, "schema_id": "invoice"})
    assert resp.status_code == 503
    assert "not configured" in resp.json()["detail"]


def test_extract_file_503_when_unconfigured(client):
    resp = client.post(
        "/extract/file",
        files={"file": ("invoice.txt", INVOICE_TXT.encode(), "text/plain")},
        data={"schema_id": "invoice"},
    )
    assert resp.status_code == 503
    assert "not configured" in resp.json()["detail"]


# --- real Gemini path (mocked transport) ------------------------------------

def test_extract_file_txt_via_gemini(client, monkeypatch):
    captured = _mock_gemini(monkeypatch)
    resp = client.post(
        "/extract/file",
        files={"file": ("invoice.txt", INVOICE_TXT.encode(), "text/plain")},
        data={"schema_id": "invoice"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["mode"] == "gemini"
    assert body["model"] == main_module.settings.gemini_model
    assert body["document"]["filename"] == "invoice.txt"
    assert body["document"]["file_type"] == "txt"
    assert body["data"]["total_amount"] == 295_000.0
    assert body["validation"]["passed"] is True
    assert body["quality_score"] == 1.0
    field = next(f for f in body["fields"] if f["name"] == "total_amount")
    assert field["normalized"] == 295_000.0
    assert field["evidence_snippet"]
    # Structured output was requested and the key went in a header.
    config = captured["payload"]["generationConfig"]
    assert config["responseMimeType"] == "application/json"
    assert "responseSchema" in config
    assert captured["headers"]["x-goog-api-key"] == "test-key"


def test_extract_file_csv_and_custom_fields(client, monkeypatch):
    _mock_gemini(monkeypatch)
    csv_bytes = b"Vendor,Total\nKaveri Cloud Services Pvt Ltd,\"295,000\"\n"
    resp = client.post(
        "/extract/file",
        files={"file": ("invoice.csv", csv_bytes, "text/csv")},
        data={
            "schema_id": "custom",
            "custom_fields": json.dumps([
                {"name": "vendor", "type": "string", "required": True},
                {"name": "total_amount", "label": "Total", "type": "number"},
            ]),
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["schema_id"] == "custom"
    assert body["document"]["file_type"] == "csv"
    assert body["data"]["vendor"] == "Kaveri Cloud Services Pvt Ltd"


def test_extract_text_via_gemini_and_cache(client, monkeypatch):
    _mock_gemini(monkeypatch)
    payload = {"document_text": INVOICE_TXT, "schema_id": "invoice"}
    first = client.post("/extract", json=payload)
    second = client.post("/extract", json=payload)
    assert first.status_code == second.status_code == 200
    assert first.json()["cached"] is False
    assert second.json()["cached"] is True


def test_vertex_route_selected_for_service_account(client, monkeypatch):
    captured = _mock_gemini(monkeypatch)
    monkeypatch.setattr(main_module.settings, "gemini_api_key", "")
    monkeypatch.setattr(
        main_module.settings, "google_service_account_json",
        json.dumps({"type": "service_account", "project_id": "demo-project"}),
    )
    monkeypatch.setattr(
        extractor_module, "_vertex_access_token", lambda settings: "fake-token"
    )
    resp = client.post("/extract", json={
        "document_text": INVOICE_TXT, "schema_id": "invoice"})
    assert resp.status_code == 200, resp.text
    assert "aiplatform.googleapis.com" in captured["url"]
    assert "projects/demo-project" in captured["url"]
    assert captured["headers"]["Authorization"] == "Bearer fake-token"
    health = client.get("/health").json()
    assert health["engine_configured"] is True
    assert health["credential_route"] == "vertex_service_account"


# --- upload guards ------------------------------------------------------------

def test_unsupported_file_type_415(client, monkeypatch):
    _mock_gemini(monkeypatch)
    resp = client.post(
        "/extract/file",
        files={"file": ("archive.zip", b"PK\x03\x04", "application/zip")},
        data={"schema_id": "invoice"},
    )
    assert resp.status_code == 415


def test_oversized_file_413(client, monkeypatch):
    _mock_gemini(monkeypatch)
    monkeypatch.setattr(main_module.settings, "max_file_bytes", 16)
    resp = client.post(
        "/extract/file",
        files={"file": ("invoice.txt", INVOICE_TXT.encode(), "text/plain")},
        data={"schema_id": "invoice"},
    )
    assert resp.status_code == 413


def test_unknown_schema_404(client):
    resp = client.post("/extract", json={
        "document_text": INVOICE_TXT, "schema_id": "nope"})
    assert resp.status_code == 404


# --- document parsing ---------------------------------------------------------

def test_parse_txt_and_csv():
    doc = parse_upload("a.txt", INVOICE_TXT.encode())
    assert doc.file_type == "txt" and "INV-2026-1042" in doc.text
    doc = parse_upload("a.csv", b"Vendor,Total\nAcme,100\n")
    assert "Vendor: Acme" in doc.text and "Total: 100" in doc.text


def test_parse_docx_round_trip():
    import docx

    buffer = io.BytesIO()
    document = docx.Document()
    document.add_paragraph("Vendor: Kaveri Cloud Services Pvt Ltd")
    document.add_paragraph("Total: 295,000")
    document.save(buffer)
    doc = parse_upload("invoice.docx", buffer.getvalue())
    assert doc.file_type == "docx"
    assert "Kaveri" in doc.text


def test_parse_pdf_inline_and_pages():
    # One-page PDF with no text layer: inline data must still be
    # attached for Gemini multimodal extraction.
    from pypdf import PdfWriter

    buffer = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    writer.write(buffer)
    pdf = buffer.getvalue()
    doc = parse_upload("statement.pdf", pdf)
    assert doc.file_type == "pdf"
    assert doc.inline_mime == "application/pdf"
    assert doc.inline_data == pdf
    assert doc.pages == 1


def test_parse_image_inline_only():
    doc = parse_upload("scan.png", b"\x89PNG\r\n\x1a\nfake")
    assert doc.file_type == "image"
    assert doc.text is None
    assert doc.inline_mime == "image/png"


def test_parse_rejects_empty_and_unknown():
    with pytest.raises(DocumentError):
        parse_upload("a.txt", b"")
    with pytest.raises(DocumentError):
        parse_upload("a.exe", b"MZ")
