# Azure Document Intelligence: Parse & Chunk Pipeline

> **Production-Grade Document Processing for Large RFPs and Complex PDFs**

A robust, cloud-native Python pipeline that extracts structured content from PDF documents using Azure Document Intelligence. Implements **Phase 7 (Parse)** and **Phase 8 (Chunk)** of an enterprise document processing workflow with intelligent page triage, semantic chunking, and zero local secrets.

---

## Table of Contents

- [Features](#features)
- [Architecture](#architecture)
- [Security Model](#security-model)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage](#usage)
- [Output Format](#output-format)
- [Processing Pipeline](#processing-pipeline)
- [Tunable Parameters](#tunable-parameters)
- [Error Handling](#error-handling)
- [Troubleshooting](#troubleshooting)
- [Performance Considerations](#performance-considerations)
- [Limitations](#limitations)
- [Contributing](#contributing)

---

## Features

| Feature | Description |
|---------|-------------|
| **Zero Local Secrets** | No `.env` files, no hardcoded credentials. All secrets retrieved from Azure Key Vault at runtime. |
| **Entra ID Authentication** | Uses `DefaultAzureCredential` for passwordless, identity-based access to all Azure services. |
| **User Delegation SAS** | Generates secure, short-lived SAS URLs without storage account keys. |
| **Intelligent Page Triage** | Scores pages locally using keyword heuristics to select high-signal content from large documents (e.g., 580-page RFPs). |
| **Cloud-Native Processing** | PDFs are never fully downloaded locally; Document Intelligence fetches directly via SAS URL. |
| **Semantic Chunking** | Section-aware paragraph chunking with configurable word limits and overlap. |
| **Table Extraction** | Converts tables to TSV format with section context preservation. |
| **429 Throttle Handling** | Exponential backoff with jitter for API rate limit resilience. |
| **Compressed Artifacts** | Layout JSON saved as gzip to reduce storage costs and upload timeouts. |
| **Idempotent Execution** | Skips processing if outputs already exist (use `--force` to override). |

---

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                              AZURE CLOUD                                     │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  ┌─────────────────┐    ┌─────────────────┐    ┌─────────────────────────┐  │
│  │   Azure Key     │    │  Azure Blob     │    │   Azure Document        │  │
│  │   Vault         │    │  Storage        │    │   Intelligence          │  │
│  │                 │    │                 │    │                         │  │
│  │  DOCINTELENDPT  │    │  raw/           │    │  prebuilt-layout model  │  │
│  │  DOCINTELKEY    │    │    ├─ doc.pdf   │    │                         │  │
│  │                 │    │    └─ triage/   │    │  API: 2024-11-30 (GA)   │  │
│  │                 │    │  processed/     │    │                         │  │
│  │                 │    │    └─ doc_id/   │    │                         │  │
│  └────────┬────────┘    └────────┬────────┘    └────────────┬────────────┘  │
│           │                      │                          │               │
│           │ Entra ID             │ Entra ID                 │ API Key       │
│           │ (RBAC)               │ (RBAC + SAS)             │ (from KV)     │
│           │                      │                          │               │
└───────────┼──────────────────────┼──────────────────────────┼───────────────┘
            │                      │                          │
            └──────────────────────┼──────────────────────────┘
                                   │
                    ┌──────────────┴──────────────┐
                    │     parse_and_chunk.py      │
                    │                             │
                    │  1. Authenticate (Entra ID) │
                    │  2. Fetch secrets from KV   │
                    │  3. Download PDF for triage │
                    │  4. Score & select pages    │
                    │  5. Build selected-pages PDF│
                    │  6. Generate SAS URL        │
                    │  7. Call Doc Intelligence   │
                    │  8. Chunk paragraphs/tables │
                    │  9. Upload outputs          │
                    └─────────────────────────────┘
```

### Data Flow

```
┌──────────────┐     ┌──────────────┐     ┌──────────────┐     ┌──────────────┐
│   raw/       │     │   Triage     │     │   Document   │     │  processed/  │
│   doc.pdf    │────▶│   (Local)    │────▶│Intelligence  │────▶│   doc_id/    │
│              │     │              │     │   (Cloud)    │     │              │
│  580 pages   │     │  Select 120  │     │  Layout API  │     │ chunks.jsonl │
│              │     │  high-signal │     │              │     │ layout.json  │
└──────────────┘     └──────────────┘     └──────────────┘     └──────────────┘
```

---

## Security Model

### Zero-Trust Principles

| Principle | Implementation |
|-----------|----------------|
| **No stored secrets** | Credentials retrieved from Key Vault at runtime; never written to disk or environment variables. |
| **Least privilege** | Each Azure resource requires specific RBAC roles (documented in `portal_prereqs.md`). |
| **Short-lived tokens** | User Delegation SAS expires in 90 minutes; DefaultAzureCredential tokens auto-refresh. |
| **No account keys** | Storage access uses Entra ID + User Delegation SAS (not storage account keys). |
| **Audit trail** | All access logged in Azure Activity Log and Key Vault audit logs. |

### Required RBAC Roles

| Azure Resource | Role | Purpose |
|----------------|------|---------|
| Key Vault | `Key Vault Secrets User` | Read `DOCINTELENDPOINT` and `DOCINTELKEY` secrets |
| Storage Account | `Storage Blob Delegator` | Generate User Delegation Key for SAS tokens |
| Storage Account | `Storage Blob Data Contributor` | Read PDFs from `raw/`, write outputs to `processed/` |

### Key Vault Secret Names

> **CRITICAL:** Secret names must have **NO underscores**. Use exactly:

| Secret Name | Value |
|-------------|-------|
| `DOCINTELENDPOINT` | Document Intelligence endpoint URL (e.g., `https://your-di.cognitiveservices.azure.com`) |
| `DOCINTELKEY` | Document Intelligence API key |

---

## Prerequisites

### Azure Resources

1. **Azure Key Vault**
   - Contains secrets: `DOCINTELENDPOINT`, `DOCINTELKEY`
   - RBAC: Your identity needs `Key Vault Secrets User`

2. **Azure Storage Account**
   - Container `raw` for source PDFs
   - Container `processed` for outputs (auto-created if missing)
   - RBAC: Your identity needs `Storage Blob Delegator` + `Storage Blob Data Contributor`

3. **Azure Document Intelligence**
   - Standard (S0) tier recommended for production
   - Region should match your storage account for lowest latency

### Local Environment

| Requirement | Version | Notes |
|-------------|---------|-------|
| Python | 3.9+ | Tested on 3.10, 3.11 |
| Azure CLI | 2.50+ | For `az login` authentication |
| pip | 21.0+ | For installing dependencies |

### Network Requirements

| Endpoint | Port | Purpose |
|----------|------|---------|
| `*.vault.azure.net` | 443 | Key Vault access |
| `*.blob.core.windows.net` | 443 | Blob Storage access |
| `*.cognitiveservices.azure.com` | 443 | Document Intelligence API |

---

## Installation

### 1. Clone or Download

```bash
cd "d:\data science\Data Science Final\Doc_Intelligence"
```

### 2. Create Virtual Environment (Recommended)

```bash
python -m venv .venv

# Windows PowerShell
.\.venv\Scripts\Activate.ps1

# Windows CMD
.\.venv\Scripts\activate.bat

# Linux/macOS
source .venv/bin/activate
```

### 3. Install Dependencies

```bash
pip install -r requirements.txt
```

### 4. Authenticate with Azure

```bash
az login
```

This opens a browser for interactive login. For service principals or managed identities, see [Advanced Authentication](#advanced-authentication).

---

## Configuration

### Key Vault Secrets Setup

Create secrets in your Key Vault (no underscores in names):

```bash
# Set your Document Intelligence endpoint
az keyvault secret set \
    --vault-name kv-docintel24042001 \
    --name DOCINTELENDPOINT \
    --value "https://your-di-resource.cognitiveservices.azure.com"

# Set your Document Intelligence key
az keyvault secret set \
    --vault-name kv-docintel24042001 \
    --name DOCINTELKEY \
    --value "your-api-key-here"
```

### Storage Container Setup

```bash
# Create containers if they don't exist
az storage container create \
    --account-name stdocintel24042001 \
    --name raw \
    --auth-mode login

az storage container create \
    --account-name stdocintel24042001 \
    --name processed \
    --auth-mode login
```

### Upload Source PDF

```bash
az storage blob upload \
    --account-name stdocintel24042001 \
    --container-name raw \
    --file ./your-document.pdf \
    --name your-document.pdf \
    --auth-mode login
```

---

## Usage

### Basic Command

```bash
python parse_and_chunk.py \
    --vault kv-docintel24042001 \
    --storage stdocintel24042001 \
    --blob your-document.pdf \
    --raw raw \
    --processed processed
```

### Command-Line Arguments

| Argument | Required | Default | Description |
|----------|----------|---------|-------------|
| `--vault` | Yes | - | Azure Key Vault name (not full URL) |
| `--storage` | Yes | - | Azure Storage Account name |
| `--blob` | Yes | - | PDF blob name in the raw container |
| `--raw` | No | `raw` | Container name for source PDFs |
| `--processed` | No | `processed` | Container name for output artifacts |
| `--force` | No | `false` | Force reprocessing even if outputs exist |

### Examples

**Process a single document:**
```bash
python parse_and_chunk.py \
    --vault kv-docintel24042001 \
    --storage stdocintel24042001 \
    --blob "RFP-2024-Healthcare.pdf"
```

**Force reprocessing:**
```bash
python parse_and_chunk.py \
    --vault kv-docintel24042001 \
    --storage stdocintel24042001 \
    --blob "RFP-2024-Healthcare.pdf" \
    --force
```

**Custom container names:**
```bash
python parse_and_chunk.py \
    --vault kv-docintel24042001 \
    --storage stdocintel24042001 \
    --blob "contract.pdf" \
    --raw incoming-documents \
    --processed analyzed-documents
```

---

## Output Format

### Directory Structure

```
processed/
└── {doc_id}/
    ├── chunks.jsonl           # Primary output: chunked content (JSONL)
    ├── layout.json.gz         # Compressed Document Intelligence result
    └── triage/
        ├── page_selection.json  # Triage scoring metadata
        ├── page_map.json        # Selected → original page mapping
        └── selected.pdf         # Subset PDF sent to Document Intelligence
```

### chunks.jsonl Schema

Each line is a JSON object with this structure:

```json
{
  "id": "RFP-2024_p15-17_text_3",
  "doc_id": "RFP-2024",
  "page_start": 15,
  "page_end": 17,
  "chunk_type": "text",
  "section": "3.2 Technical Requirements",
  "text": "The vendor shall provide..."
}
```

| Field | Type | Description |
|-------|------|-------------|
| `id` | string | Unique, stable identifier: `{doc_id}_p{start}-{end}_{type}_{index}` |
| `doc_id` | string | Document identifier (filename without extension) |
| `page_start` | integer | First page number (1-indexed, original document) |
| `page_end` | integer | Last page number (1-indexed, original document) |
| `chunk_type` | string | Either `"text"` or `"table"` |
| `section` | string | Nearest preceding section heading (may be empty) |
| `text` | string | Chunk content (plain text or TSV for tables) |

### Table Chunk Format

Tables are converted to TSV (tab-separated values):

```json
{
  "id": "RFP-2024_p42-42_table_0",
  "doc_id": "RFP-2024",
  "page_start": 42,
  "page_end": 42,
  "chunk_type": "table",
  "section": "Appendix A: Pricing",
  "text": "Item\tQuantity\tUnit Price\tTotal\nWidget A\t100\t$5.00\t$500.00\nWidget B\t50\t$10.00\t$500.00"
}
```

### page_selection.json Schema

```json
{
  "source_blob": "raw/RFP-2024.pdf",
  "total_pages": 580,
  "selected_pages_count": 145,
  "selected_pages": [1, 2, 3, 4, 5, 6, 12, 13, 14, ...],
  "settings": {
    "TOP_PAGES": 120,
    "NEIGHBOR_PAGES": 2,
    "ALWAYS_INCLUDE_FIRST": 6,
    "ALWAYS_INCLUDE_TOC": true,
    "MAX_SELECTED_PAGES": 220
  },
  "top20_selected_by_score": [
    {"page": 45, "score": 28, "is_toc": false, "hits": {"evaluation": 5, "scope": 3}},
    ...
  ]
}
```

---

## Processing Pipeline

### Phase 7: Parse (Document Intelligence)

```
┌─────────────────────────────────────────────────────────────────────────────┐
│ PHASE 7: PARSE                                                              │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  Step 1: Triage (Local)                                                     │
│  ├─ Download PDF bytes from Blob Storage                                    │
│  ├─ Extract text from each page using PyPDF                                 │
│  ├─ Score pages using keyword heuristics:                                   │
│  │   • solicitation, rfp, proposal (weight: 3)                              │
│  │   • due date, deadline, submission (weight: 3)                           │
│  │   • evaluation, criteria, scoring (weight: 3)                            │
│  │   • scope, requirements, shall, must (weight: 2)                         │
│  │   • hipaa, phi, security, nist (weight: 3)                               │
│  │   • termination, liability, insurance (weight: 2)                        │
│  │   • price, pricing, cost, payment (weight: 2)                            │
│  ├─ Select top N pages + neighbors + first pages + TOC                      │
│  └─ Build subset PDF preserving original order                              │
│                                                                             │
│  Step 2: Analyze (Cloud)                                                    │
│  ├─ Upload selected PDF to raw/{doc_id}/triage/selected.pdf                 │
│  ├─ Generate User Delegation SAS (90-minute expiry)                         │
│  ├─ POST to Document Intelligence Layout API:                               │
│  │   {endpoint}/documentintelligence/documentModels/prebuilt-layout:analyze │
│  │   ?_overload=analyzeDocument&api-version=2024-11-30                      │
│  │   Body: {"urlSource": "<sas_url>"}                                       │
│  ├─ Poll Operation-Location until status: "succeeded"                       │
│  │   (handles 429 with exponential backoff + jitter)                        │
│  └─ Extract analyzeResult from response                                     │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
```

### Phase 8: Chunk

```
┌─────────────────────────────────────────────────────────────────────────────┐
│ PHASE 8: CHUNK                                                              │
├─────────────────────────────────────────────────────────────────────────────┤
│                                                                             │
│  Text Chunking (from analyzeResult.paragraphs):                             │
│  ├─ Detect section headings via paragraph.role:                             │
│  │   • "title" → new section                                                │
│  │   • "sectionHeading" → new section                                       │
│  ├─ Map selected page numbers back to original page numbers                 │
│  ├─ Accumulate paragraph words until MAX_WORDS (900)                        │
│  ├─ On chunk boundary, keep OVERLAP_WORDS (120) for context                 │
│  └─ Each chunk includes: section name, page range, unique ID                │
│                                                                             │
│  Table Chunking (from analyzeResult.tables):                                │
│  ├─ Convert each table to TSV format (tab-separated)                        │
│  ├─ Inherit section from nearest preceding heading                          │
│  └─ Each table = one chunk (chunk_type: "table")                            │
│                                                                             │
│  Output:                                                                    │
│  ├─ Upload chunks.jsonl FIRST (primary artifact, small)                     │
│  └─ Upload layout.json.gz (compressed debug artifact)                       │
│                                                                             │
└─────────────────────────────────────────────────────────────────────────────┘
```

---

## Tunable Parameters

These constants are defined at the top of `parse_and_chunk.py`:

### Triage Settings

| Parameter | Default | Description |
|-----------|---------|-------------|
| `TOP_PAGES` | 120 | Maximum number of high-scoring pages to select |
| `NEIGHBOR_PAGES` | 2 | Pages before/after each selected page to include |
| `ALWAYS_INCLUDE_FIRST` | 6 | Always include first N pages (cover, intro, TOC) |
| `ALWAYS_INCLUDE_TOC` | True | Always include pages detected as table of contents |
| `MAX_SELECTED_PAGES` | 220 | Hard cap on total pages sent to Document Intelligence |

### Chunking Settings

| Parameter | Default | Description |
|-----------|---------|-------------|
| `MAX_WORDS` | 900 | Maximum words per text chunk |
| `OVERLAP_WORDS` | 120 | Words to overlap between consecutive chunks |

### API Settings

| Parameter | Default | Description |
|-----------|---------|-------------|
| `DOC_INTEL_API_VERSION` | `2024-11-30` | Document Intelligence API version (GA) |
| `POLL_BASE_SECONDS` | 6 | Initial polling interval for async operations |
| `POLL_MAX_SECONDS` | 30 | Maximum polling interval (exponential backoff cap) |
| `MAX_429_RETRIES` | 12 | Maximum retries on rate limit (429) errors |
| `HTTP_TIMEOUT` | (10, 60) | HTTP timeout (connect, read) in seconds |

### Keyword Weights

Modify the `KEYWORDS` dictionary to adjust page scoring:

```python
KEYWORDS = {
    "solicitation": (3, [r"\bsolicitation\b", r"\brfp\b", ...]),
    "evaluation": (3, [r"\bevaluation\b", r"\bcriteria\b", ...]),
    # Add custom categories for your domain
}
```

---

## Error Handling

### Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Fatal error (auth failure, missing blob, API error) |

### Error Messages

| Error | Cause | Solution |
|-------|-------|----------|
| `Failed to read secret {name} from Key Vault` | Secret missing or no access | Verify secret exists and you have `Key Vault Secrets User` role |
| `Failed to download {container}/{blob}` | Blob missing or no access | Verify blob exists and you have `Storage Blob Data Contributor` role |
| `Failed to generate user delegation key` | Missing RBAC role | Assign `Storage Blob Delegator` role on storage account |
| `Throttled (429)` | API rate limit exceeded | Script auto-retries with backoff; consider upgrading DI tier |
| `Document Intelligence failed` | Invalid PDF or service error | Check PDF validity; review error JSON in output |

### Graceful Degradation

- **layout.json.gz upload fails**: Warning printed, but pipeline continues (chunks are primary artifact)
- **429 throttling**: Automatic retry with exponential backoff (up to 12 attempts)
- **Partial page extraction**: Pages with extraction errors are scored as 0 but not fatal

---

## Troubleshooting

### 403 Forbidden to Key Vault

```
ERROR: Failed to read secret DOCINTELENDPOINT from Key Vault kv-docintel24042001
```

**Solution:** Assign `Key Vault Secrets User` role:

```bash
az role assignment create \
    --role "Key Vault Secrets User" \
    --assignee <your-email-or-object-id> \
    --scope /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.KeyVault/vaults/<vault>
```

### 403 Generating User Delegation Key

```
ERROR: Failed to generate user delegation key.
Ensure you have Storage Blob Delegator role on the storage account.
```

**Solution:** Assign `Storage Blob Delegator` role:

```bash
az role assignment create \
    --role "Storage Blob Delegator" \
    --assignee <your-email-or-object-id> \
    --scope /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Storage/storageAccounts/<storage>
```

### 403 Reading/Writing Blobs

```
ERROR: Failed to download raw/document.pdf
```

**Solution:** Assign `Storage Blob Data Contributor` role:

```bash
az role assignment create \
    --role "Storage Blob Data Contributor" \
    --assignee <your-email-or-object-id> \
    --scope /subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Storage/storageAccounts/<storage>
```

### Role Assignment Propagation

RBAC role assignments can take **up to 10 minutes** to propagate. If you just assigned a role and still get 403 errors, wait and retry.

### Document Intelligence Errors

**Invalid or corrupted PDF:**
```json
{"code": "InvalidRequest", "message": "Could not parse document"}
```

**PDF too large:**
- Standard tier: 500 MB max, 2000 pages max
- Consider using triage to reduce page count

**Timeout during analysis:**
- Large documents may take 5-10 minutes
- Script polls automatically; increase `POLL_MAX_SECONDS` if needed

### Authentication Issues

**DefaultAzureCredential fails:**
```
ERROR: DefaultAzureCredential failed to retrieve a token
```

**Solutions:**
1. Run `az login` to refresh credentials
2. Ensure Azure CLI is installed and up to date
3. Check if you're behind a proxy (set `HTTPS_PROXY` environment variable)

### Common Mistakes

| Mistake | Symptom | Fix |
|---------|---------|-----|
| Secret names with underscores | `Secret not found` | Use `DOCINTELENDPOINT` not `DOC_INTEL_ENDPOINT` |
| Missing `az login` | `DefaultAzureCredential failed` | Run `az login` before script |
| Wrong vault/storage name | `Resource not found` | Use account name only, not full URL |
| PDF in wrong container | `Blob not found` | Upload to `raw` container (or use `--raw` flag) |

---

## Performance Considerations

### Document Intelligence Quotas

| Tier | Transactions/Second | Max Document Size |
|------|---------------------|-------------------|
| Free (F0) | 1 TPS | 4 MB |
| Standard (S0) | 15 TPS | 500 MB |

### Optimization Strategies

1. **Page Triage**: Reduces pages sent to DI by 50-80% for large RFPs
2. **Compressed Upload**: `layout.json.gz` reduces storage and upload time
3. **Concurrent Uploads**: Uses `max_concurrency=2` for blob uploads
4. **Idempotent Runs**: Skips processing if outputs exist (use `--force` to override)

### Expected Processing Times

| Document Size | Triage | DI Analysis | Chunking | Total |
|---------------|--------|-------------|----------|-------|
| 50 pages | ~5s | 30-60s | <1s | ~1 min |
| 200 pages | ~15s | 2-4 min | <2s | ~5 min |
| 500 pages (with triage) | ~30s | 3-6 min | <3s | ~7 min |

---

## Limitations

### Document Intelligence Constraints

| Constraint | Limit | Notes |
|------------|-------|-------|
| Max file size | 500 MB (S0) | Use triage for very large documents |
| Max pages | 2000 | Triage recommended for >200 pages |
| Supported formats | PDF, JPEG, PNG, BMP, TIFF, HEIF, DOCX, XLSX, PPTX, HTML | PDF recommended |
| Languages | 300+ languages | Auto-detected |

### Script Constraints

| Constraint | Limit | Notes |
|------------|-------|-------|
| Single document per run | 1 PDF | Wrap in loop for batch processing |
| Synchronous processing | Sequential | Use Azure Functions for parallel processing |
| Local memory | ~2x PDF size | For triage page extraction |

### Chunking Limitations

- **Fixed word limits**: Does not adapt to semantic boundaries beyond sections
- **No cross-page paragraph merging**: Paragraph splits at page boundaries honored
- **Table size**: Very large tables become single chunks (no table splitting)
- **OCR quality**: Depends on Document Intelligence; scanned PDFs may have errors

---

## Advanced Authentication

### Service Principal

```bash
# Set environment variables before running
export AZURE_CLIENT_ID="<app-id>"
export AZURE_TENANT_ID="<tenant-id>"
export AZURE_CLIENT_SECRET="<client-secret>"

python parse_and_chunk.py --vault ... --storage ... --blob ...
```

### Managed Identity (Azure VM/Container)

No configuration needed. `DefaultAzureCredential` automatically uses the system-assigned or user-assigned managed identity.

### Azure CLI (Default)

```bash
az login
python parse_and_chunk.py --vault ... --storage ... --blob ...
```

---

## API Reference

### Document Intelligence API

- **Endpoint**: `{endpoint}/documentintelligence/documentModels/prebuilt-layout:analyze`
- **API Version**: `2024-11-30` (GA, not preview)
- **Method**: POST
- **Request Body**: `{"urlSource": "<sas-url>"}`
- **Response**: 202 Accepted with `Operation-Location` header

### User Delegation SAS

The script generates SAS URLs with:
- **Permissions**: Read only
- **Expiry**: 90 minutes from generation
- **Start time**: 5 minutes before generation (clock skew tolerance)

---

## Contributing

1. Fork the repository
2. Create a feature branch
3. Make changes with tests
4. Submit a pull request

### Code Style

- Python 3.9+ type hints
- Black formatting
- Descriptive variable names
- Error messages include actionable guidance

---

## License

This project is provided as-is for educational and production use. See your organization's policies for Azure resource usage and data handling.

---

## Changelog

### v1.0.0
- Initial release
- Intelligent page triage for large RFPs
- Section-aware paragraph chunking
- Table extraction with TSV format
- 429 throttle handling with exponential backoff
- Compressed layout artifact upload
- Zero local secrets architecture
