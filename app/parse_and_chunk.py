#!/usr/bin/env python3
"""
Optimized Phase 7 + 8 for large RFP PDFs

Pipeline:
1) Triage pages locally (PyPDF text extraction) to pick high-signal pages
2) Build a selected-pages PDF (keeps original order)
3) Run Azure Document Intelligence Layout on selected PDF only (SAS urlSource)
4) Chunk paragraphs + tables
5) Upload chunks.jsonl FIRST (small, essential)
6) Upload layout.json.gz (compressed debug artifact) to avoid large blob timeouts

Auth:
- DefaultAzureCredential (requires `az login`)
- Reads DOCINTELENDPOINT and DOCINTELKEY from Key Vault (no .env needed)

Usage:
python parse_and_chunk.py --vault kv-docintel24042001 --storage stdocintel24042001 --blob SAMPLE_TEST.pdf --raw raw --processed processed
"""

import argparse
import gzip
import io
import json
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests
from pypdf import PdfReader, PdfWriter

from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.storage.blob import (
    BlobServiceClient,
    BlobSasPermissions,
    ContentSettings,
    generate_blob_sas,
)
from azure.core.exceptions import ResourceNotFoundError


# -----------------------------
# Config (tune for your RFPs)
# -----------------------------
DOC_INTEL_API_VERSION = "2024-11-30"

# Triage settings (for 580-page RFPs)
TOP_PAGES = 120
NEIGHBOR_PAGES = 2
ALWAYS_INCLUDE_FIRST = 6
ALWAYS_INCLUDE_TOC = True
MAX_SELECTED_PAGES = 220

# Chunking settings
MAX_WORDS = 900
OVERLAP_WORDS = 120

# Throttling / polling
POLL_BASE_SECONDS = 6
POLL_MAX_SECONDS = 30
MAX_429_RETRIES = 12
HTTP_TIMEOUT = (10, 60)  # connect, read


# -----------------------------
# Utilities
# -----------------------------
def jitter(seconds: float) -> float:
    return seconds + random.uniform(0, 0.75)


def parse_retry_after(resp: requests.Response) -> Optional[float]:
    ra = resp.headers.get("Retry-After")
    if not ra:
        return None
    try:
        return float(ra)
    except Exception:
        return None


def derive_doc_id(blob_name: str) -> str:
    return blob_name.rsplit(".", 1)[0] if "." in blob_name else blob_name


def get_secret(vault_name: str, secret_name: str, credential) -> str:
    vault_url = f"https://{vault_name}.vault.azure.net"
    client = SecretClient(vault_url=vault_url, credential=credential)
    try:
        return client.get_secret(secret_name).value
    except Exception as e:
        print(f"ERROR: Failed to read secret {secret_name} from Key Vault {vault_name}")
        print(f"Details: {e}")
        sys.exit(1)


def get_bsc(storage_account: str, credential) -> BlobServiceClient:
    return BlobServiceClient(
        account_url=f"https://{storage_account}.blob.core.windows.net",
        credential=credential
    )


def blob_exists(bsc: BlobServiceClient, container: str, blob_path: str) -> bool:
    try:
        bsc.get_container_client(container).get_blob_client(blob_path).get_blob_properties()
        return True
    except ResourceNotFoundError:
        return False
    except Exception:
        return False


def download_blob_bytes(bsc: BlobServiceClient, container: str, blob_path: str) -> bytes:
    try:
        return bsc.get_container_client(container).get_blob_client(blob_path).download_blob().readall()
    except Exception as e:
        print(f"ERROR: Failed to download {container}/{blob_path}")
        print(f"Details: {e}")
        sys.exit(1)


def upload_bytes(bsc: BlobServiceClient, container: str, blob_path: str, data: bytes, content_type: str) -> None:
    try:
        bc = bsc.get_container_client(container).get_blob_client(blob_path)
        bc.upload_blob(
            data,
            overwrite=True,
            content_settings=ContentSettings(content_type=content_type),
            timeout=600,
            max_concurrency=2
        )
    except Exception as e:
        print(f"ERROR: Failed to upload bytes to {container}/{blob_path}")
        print(f"Details: {e}")
        sys.exit(1)


def upload_json(bsc: BlobServiceClient, container: str, blob_path: str, data: dict) -> None:
    try:
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        bc = bsc.get_container_client(container).get_blob_client(blob_path)
        bc.upload_blob(
            payload,
            overwrite=True,
            content_settings=ContentSettings(content_type="application/json"),
            timeout=600,
            max_concurrency=2
        )
    except Exception as e:
        print(f"ERROR: Failed to upload JSON to {container}/{blob_path}")
        print(f"Details: {e}")
        sys.exit(1)


def upload_jsonl(bsc: BlobServiceClient, container: str, blob_path: str, rows: list) -> None:
    try:
        payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in rows)).encode("utf-8")
        bc = bsc.get_container_client(container).get_blob_client(blob_path)
        bc.upload_blob(
            payload,
            overwrite=True,
            content_settings=ContentSettings(content_type="application/json"),
            timeout=600,
            max_concurrency=2
        )
    except Exception as e:
        print(f"ERROR: Failed to upload JSONL to {container}/{blob_path}")
        print(f"Details: {e}")
        sys.exit(1)


def upload_json_gz(bsc: BlobServiceClient, container: str, blob_path_gz: str, data: dict) -> None:
    """
    Upload compressed JSON to avoid large upload timeouts.
    """
    try:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        gz_payload = gzip.compress(raw, compresslevel=6)

        bc = bsc.get_container_client(container).get_blob_client(blob_path_gz)
        bc.upload_blob(
            gz_payload,
            overwrite=True,
            content_settings=ContentSettings(
                content_type="application/json",
                content_encoding="gzip"
            ),
            timeout=600,
            max_concurrency=2
        )
    except Exception as e:
        # Not fatal: chunks are the main artifact
        print(f"WARNING: Failed to upload compressed layout to {container}/{blob_path_gz}")
        print(f"Details: {e}")


def generate_ud_sas(bsc: BlobServiceClient, storage_account: str, container: str, blob_path: str, expiry_minutes: int = 90) -> str:
    start_time = datetime.now(timezone.utc) - timedelta(minutes=5)
    expiry_time = datetime.now(timezone.utc) + timedelta(minutes=expiry_minutes)

    try:
        udk = bsc.get_user_delegation_key(key_start_time=start_time, key_expiry_time=expiry_time)
    except Exception as e:
        print("ERROR: Failed to generate user delegation key.")
        print("Ensure you have Storage Blob Delegator role on the storage account.")
        print(f"Details: {e}")
        sys.exit(1)

    sas = generate_blob_sas(
        account_name=storage_account,
        container_name=container,
        blob_name=blob_path,
        user_delegation_key=udk,
        permission=BlobSasPermissions(read=True),
        expiry=expiry_time,
        start=start_time,
    )
    return f"https://{storage_account}.blob.core.windows.net/{container}/{blob_path}?{sas}"


# -----------------------------
# Document Intelligence (429-safe)
# -----------------------------
def analyze_layout(docintel_endpoint: str, docintel_key: str, sas_url: str) -> dict:
    analyze_url = (
        f"{docintel_endpoint.rstrip('/')}/documentintelligence/documentModels/prebuilt-layout:analyze"
        f"?_overload=analyzeDocument&api-version={DOC_INTEL_API_VERSION}"
    )
    headers = {"Content-Type": "application/json", "Ocp-Apim-Subscription-Key": docintel_key}
    body = {"urlSource": sas_url}

    # submit with retry
    backoff = 2.0
    for _ in range(MAX_429_RETRIES):
        resp = requests.post(analyze_url, headers=headers, json=body, timeout=HTTP_TIMEOUT)
        if resp.status_code == 202:
            break
        if resp.status_code == 429:
            sleep_s = parse_retry_after(resp) or backoff
            sleep_s = min(POLL_MAX_SECONDS, sleep_s)
            print(f"  Throttled (429) on submit. Sleeping {sleep_s:.1f}s...")
            time.sleep(jitter(sleep_s))
            backoff = min(POLL_MAX_SECONDS, backoff * 1.7)
            continue
        try:
            return {"__error__": True, "status_code": resp.status_code, "error": resp.json()}
        except Exception:
            return {"__error__": True, "status_code": resp.status_code, "error": {"raw": resp.text}}
    else:
        return {"__error__": True, "status_code": 429, "error": {"message": "Exceeded 429 retries on submit"}}

    op_loc = resp.headers.get("operation-location") or resp.headers.get("Operation-Location")
    if not op_loc:
        return {"__error__": True, "status_code": 0, "error": {"message": "Missing operation-location header"}}

    poll_headers = {"Ocp-Apim-Subscription-Key": docintel_key}
    poll_sleep = POLL_BASE_SECONDS

    while True:
        pr = requests.get(op_loc, headers=poll_headers, timeout=HTTP_TIMEOUT)

        if pr.status_code == 429:
            sleep_s = parse_retry_after(pr) or poll_sleep
            sleep_s = min(POLL_MAX_SECONDS, sleep_s)
            print(f"  Throttled (429) while polling. Sleeping {sleep_s:.1f}s...")
            time.sleep(jitter(sleep_s))
            poll_sleep = min(POLL_MAX_SECONDS, poll_sleep * 1.5)
            continue

        if pr.status_code >= 400:
            try:
                return {"__error__": True, "status_code": pr.status_code, "error": pr.json()}
            except Exception:
                return {"__error__": True, "status_code": pr.status_code, "error": {"raw": pr.text}}

        result = pr.json()
        status = result.get("status")
        if status == "succeeded":
            return result.get("analyzeResult", {})
        if status == "failed":
            return {"__error__": True, "status_code": 0, "error": result}

        time.sleep(jitter(poll_sleep))


# -----------------------------
# Triage logic (cheap local scoring)
# -----------------------------
KEYWORDS = {
    "solicitation": (3, [r"\bsolicitation\b", r"\brfp\b", r"\brequest for proposals\b", r"\bproposal\b"]),
    "dates": (3, [r"\bdue date\b", r"\bdeadline\b", r"\bsubmission\b", r"\bquestions due\b", r"\bissue date\b"]),
    "evaluation": (3, [r"\bevaluation\b", r"\bcriteria\b", r"\bscoring\b", r"\bpoints\b", r"\bweight\b"]),
    "scope": (2, [r"\bscope\b", r"\brequirements\b", r"\bshall\b", r"\bmust\b", r"\bdeliverables\b"]),
    "security": (3, [r"\bhipaa\b", r"\bphi\b", r"\bprivacy\b", r"\bsecurity\b", r"\bnist\b", r"\bsoc 2\b"]),
    "legal": (2, [r"\btermination\b", r"\bindemn", r"\bliability\b", r"\binsurance\b", r"\bconfidential\b"]),
    "pricing": (2, [r"\bprice\b", r"\bpricing\b", r"\bcost\b", r"\brate\b", r"\binvoice\b", r"\bpayment\b"]),
}
TOC_PATTERNS = [r"table of contents", r"\bcontents\b", r"\bindex\b"]


def triage_pages(pdf_bytes: bytes) -> Tuple[List[int], Dict[int, dict], int]:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    n = len(reader.pages)
    scores: Dict[int, dict] = {}

    for i in range(n):
        page_num = i + 1
        try:
            text = reader.pages[i].extract_text() or ""
        except Exception:
            text = ""
        t = " ".join(text.lower().split())

        score = 0
        hits = {}
        is_toc = any(re.search(p, t) for p in TOC_PATTERNS)

        for group, (w, pats) in KEYWORDS.items():
            cnt = 0
            for p in pats:
                cnt += len(re.findall(p, t))
            if cnt:
                score += w * cnt
                hits[group] = cnt

        if " shall " in f" {t} " or " must " in f" {t} ":
            score += 4

        scores[page_num] = {"score": score, "is_toc": is_toc, "hits": hits, "text_chars": len(t)}

    selected = set(range(1, min(ALWAYS_INCLUDE_FIRST, n) + 1))

    if ALWAYS_INCLUDE_TOC:
        for p, meta in scores.items():
            if meta["is_toc"]:
                selected.add(p)

    ranked = sorted(scores.items(), key=lambda kv: kv[1]["score"], reverse=True)
    top = [p for p, meta in ranked if meta["score"] > 0][:TOP_PAGES]
    selected.update(top)

    expanded = set()
    for p in selected:
        for q in range(max(1, p - NEIGHBOR_PAGES), min(n, p + NEIGHBOR_PAGES) + 1):
            expanded.add(q)

    selected_list = sorted(expanded)

    if len(selected_list) > MAX_SELECTED_PAGES:
        must_keep = set(range(1, min(ALWAYS_INCLUDE_FIRST, n) + 1))
        if ALWAYS_INCLUDE_TOC:
            must_keep |= {p for p, meta in scores.items() if meta["is_toc"]}

        remaining = [p for p in selected_list if p not in must_keep]
        remaining_ranked = sorted(remaining, key=lambda p: scores[p]["score"], reverse=True)
        selected_list = sorted(set(list(must_keep) + remaining_ranked[: max(0, MAX_SELECTED_PAGES - len(must_keep))]))

    return selected_list, scores, n


def build_selected_pdf(pdf_bytes: bytes, selected_pages_1based: List[int]) -> Tuple[bytes, List[int]]:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    writer = PdfWriter()
    page_map = []  # selected-page-index (1-based) -> original page number

    for p in selected_pages_1based:
        writer.add_page(reader.pages[p - 1])
        page_map.append(p)

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue(), page_map


# -----------------------------
# Chunking with original page mapping
# -----------------------------
def map_page_number(selected_page_number: int, page_map: List[int]) -> int:
    idx = selected_page_number - 1
    if 0 <= idx < len(page_map):
        return int(page_map[idx])
    return int(selected_page_number)


def extract_text_from_spans(content: str, spans: list) -> str:
    out = []
    for sp in spans or []:
        off = sp.get("offset", 0)
        ln = sp.get("length", 0)
        out.append(content[off:off + ln])
    return "".join(out)


def chunk_paragraphs(analyze_result: dict, doc_id: str, page_map: List[int]) -> list:
    chunks = []
    content = analyze_result.get("content", "") or ""
    paragraphs = analyze_result.get("paragraphs", []) or []
    if not paragraphs:
        return chunks

    heading_roles = {"title", "sectionHeading"}
    current_section = ""
    accumulated_words = []
    page_start = None
    page_end = None
    chunk_index = 0

    for para in paragraphs:
        role = para.get("role", "")
        spans = para.get("spans", []) or []
        br = para.get("boundingRegions", []) or []
        selected_page = br[0].get("pageNumber") if br else None
        orig_page = map_page_number(selected_page, page_map) if selected_page else None

        text = extract_text_from_spans(content, spans).strip()
        if not text:
            continue

        if role in heading_roles:
            if accumulated_words:
                chunks.append({
                    "id": f"{doc_id}_p{page_start}-{page_end}_text_{chunk_index}",
                    "doc_id": doc_id,
                    "page_start": page_start,
                    "page_end": page_end,
                    "chunk_type": "text",
                    "section": current_section,
                    "text": " ".join(accumulated_words),
                })
                chunk_index += 1
                if len(accumulated_words) > OVERLAP_WORDS:
                    accumulated_words = accumulated_words[-OVERLAP_WORDS:]
                    page_start = page_end
                else:
                    accumulated_words = []
                    page_start = None
                    page_end = None

            current_section = text[:180]
            continue

        words = text.split()
        if page_start is None and orig_page is not None:
            page_start = orig_page
        if orig_page is not None:
            page_end = orig_page

        accumulated_words.extend(words)

        while len(accumulated_words) >= MAX_WORDS:
            chunk_words = accumulated_words[:MAX_WORDS]
            chunks.append({
                "id": f"{doc_id}_p{page_start}-{page_end}_text_{chunk_index}",
                "doc_id": doc_id,
                "page_start": page_start,
                "page_end": page_end,
                "chunk_type": "text",
                "section": current_section,
                "text": " ".join(chunk_words),
            })
            chunk_index += 1
            accumulated_words = accumulated_words[MAX_WORDS - OVERLAP_WORDS:]
            page_start = page_end

    if accumulated_words:
        chunks.append({
            "id": f"{doc_id}_p{page_start}-{page_end}_text_{chunk_index}",
            "doc_id": doc_id,
            "page_start": page_start if page_start else 1,
            "page_end": page_end if page_end else 1,
            "chunk_type": "text",
            "section": current_section,
            "text": " ".join(accumulated_words),
        })

    return chunks


def table_to_tsv(table: dict, content: str) -> str:
    rows = {}
    for cell in table.get("cells", []) or []:
        r = cell.get("rowIndex", 0)
        c = cell.get("columnIndex", 0)
        spans = cell.get("spans", []) or []
        cell_text = extract_text_from_spans(content, spans) if spans else cell.get("content", "")
        cell_text = " ".join(cell_text.split())
        rows.setdefault(r, {})[c] = cell_text

    if not rows:
        return ""
    max_row = max(rows.keys())
    max_col = max(max(cols.keys()) for cols in rows.values()) if rows else 0

    lines = []
    for r in range(max_row + 1):
        lines.append("\t".join(rows.get(r, {}).get(c, "") for c in range(max_col + 1)))
    return "\n".join(lines)


def chunk_tables(analyze_result: dict, doc_id: str, page_map: List[int]) -> list:
    chunks = []
    content = analyze_result.get("content", "") or ""
    tables = analyze_result.get("tables", []) or []

    # section hints
    paragraphs = analyze_result.get("paragraphs", []) or []
    heading_roles = {"title", "sectionHeading"}
    section_by_orig_page = {}
    current_section = ""

    for para in paragraphs:
        role = para.get("role", "")
        spans = para.get("spans", []) or []
        br = para.get("boundingRegions", []) or []
        selected_page = br[0].get("pageNumber") if br else None
        orig_page = map_page_number(selected_page, page_map) if selected_page else None

        if role in heading_roles:
            current_section = extract_text_from_spans(content, spans).strip()[:180]
        if orig_page and current_section:
            section_by_orig_page[orig_page] = current_section

    for idx, table in enumerate(tables):
        brs = table.get("boundingRegions", []) or []
        selected_pages = [br.get("pageNumber") for br in brs if br.get("pageNumber")]
        if selected_pages:
            orig_pages = [map_page_number(p, page_map) for p in selected_pages]
            page_start = min(orig_pages)
            page_end = max(orig_pages)
        else:
            page_start = 1
            page_end = 1

        table_section = ""
        for p in range(page_start, 0, -1):
            if p in section_by_orig_page:
                table_section = section_by_orig_page[p]
                break

        tsv = table_to_tsv(table, content)
        if tsv:
            chunks.append({
                "id": f"{doc_id}_p{page_start}-{page_end}_table_{idx}",
                "doc_id": doc_id,
                "page_start": page_start,
                "page_end": page_end,
                "chunk_type": "table",
                "section": table_section,
                "text": tsv,
            })

    return chunks


# -----------------------------
# Main
# -----------------------------
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault", required=True)
    parser.add_argument("--storage", required=True)
    parser.add_argument("--blob", required=True)
    parser.add_argument("--raw", default="raw")
    parser.add_argument("--processed", default="processed")
    parser.add_argument("--force", action="store_true", help="Rebuild triage + rerun DI even if outputs exist")
    args = parser.parse_args()

    credential = DefaultAzureCredential()
    bsc = get_bsc(args.storage, credential)

    if not blob_exists(bsc, args.raw, args.blob):
        print(f"ERROR: Blob not found: {args.raw}/{args.blob}")
        sys.exit(1)

    doc_id = derive_doc_id(args.blob)

    out_chunks = f"{doc_id}/chunks.jsonl"
    out_layout_gz = f"{doc_id}/layout.json.gz"

    if (not args.force) and blob_exists(bsc, args.processed, out_chunks):
        print("Already have chunks.jsonl. Use --force to rebuild.")
        print(f"  {args.processed}/{out_chunks}")
        return

    print("Reading secrets from Key Vault...")
    docintel_endpoint = get_secret(args.vault, "DOCINTELENDPOINT", credential).rstrip("/")
    docintel_key = get_secret(args.vault, "DOCINTELKEY", credential)

    print("Downloading original PDF bytes for triage...")
    pdf_bytes = download_blob_bytes(bsc, args.raw, args.blob)

    print("Triage: scoring pages...")
    selected_pages, score_map, total_pages = triage_pages(pdf_bytes)

    triage_meta = {
        "source_blob": f"{args.raw}/{args.blob}",
        "total_pages": total_pages,
        "selected_pages_count": len(selected_pages),
        "selected_pages": selected_pages,
        "settings": {
            "TOP_PAGES": TOP_PAGES,
            "NEIGHBOR_PAGES": NEIGHBOR_PAGES,
            "ALWAYS_INCLUDE_FIRST": ALWAYS_INCLUDE_FIRST,
            "ALWAYS_INCLUDE_TOC": ALWAYS_INCLUDE_TOC,
            "MAX_SELECTED_PAGES": MAX_SELECTED_PAGES,
        },
        "top20_selected_by_score": sorted(
            [{"page": p, **score_map[p]} for p in selected_pages],
            key=lambda x: x["score"],
            reverse=True
        )[:20],
    }
    upload_json(bsc, args.processed, f"{doc_id}/triage/page_selection.json", triage_meta)
    print(f"Saved triage selection: {args.processed}/{doc_id}/triage/page_selection.json")

    print("Building selected-pages PDF...")
    selected_pdf_bytes, page_map = build_selected_pdf(pdf_bytes, selected_pages)

    upload_json(bsc, args.processed, f"{doc_id}/triage/page_map.json", {"page_map": page_map})
    print(f"Saved page map: {args.processed}/{doc_id}/triage/page_map.json")

    selected_pdf_blob = f"{doc_id}/triage/selected.pdf"
    if args.force or (not blob_exists(bsc, args.raw, selected_pdf_blob)):
        upload_bytes(bsc, args.raw, selected_pdf_blob, selected_pdf_bytes, "application/pdf")
        print(f"Uploaded selected PDF: {args.raw}/{selected_pdf_blob}")
    else:
        print(f"Selected PDF already exists: {args.raw}/{selected_pdf_blob}")

    print("Generating SAS for selected PDF...")
    sas_url = generate_ud_sas(bsc, args.storage, args.raw, selected_pdf_blob, expiry_minutes=90)

    print("Running Document Intelligence Layout on selected PDF...")
    analyze_result = analyze_layout(docintel_endpoint, docintel_key, sas_url)
    if analyze_result.get("__error__"):
        print("ERROR: Document Intelligence failed.")
        print(json.dumps(analyze_result, indent=2))
        sys.exit(1)

    print("Chunking with original page mapping...")
    text_chunks = chunk_paragraphs(analyze_result, doc_id, page_map)
    table_chunks = chunk_tables(analyze_result, doc_id, page_map)
    all_chunks = text_chunks + table_chunks

    print("Uploading chunks.jsonl (main artifact)...")
    upload_jsonl(bsc, args.processed, out_chunks, all_chunks)
    print(f"Uploaded: {args.processed}/{out_chunks}")

    print("Uploading layout.json.gz (optional debug artifact)...")
    upload_json_gz(bsc, args.processed, out_layout_gz, analyze_result)
    print(f"Uploaded (or skipped if timeout): {args.processed}/{out_layout_gz}")

    print("\nDONE")
    print(f"Total pages: {total_pages}")
    print(f"Selected pages: {len(selected_pages)}")
    print(f"Chunks: {len(all_chunks)} (text={len(text_chunks)}, tables={len(table_chunks)})")


if __name__ == "__main__":
    main()