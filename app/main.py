import json
import os
import subprocess
import sys
import uuid
from datetime import datetime
from typing import Optional
from pathlib import Path

from fastapi import FastAPI, UploadFile, File, Form, HTTPException
from fastapi.responses import JSONResponse

from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient, ContentSettings

app = FastAPI(title="Doc Intelligence Extraction API", version="1.0.0")


def require_env(name: str) -> str:
    v = os.getenv(name)
    if not v:
        raise RuntimeError(f"Missing env var {name}. Check /etc/docintel_api.env and systemd EnvironmentFile.")
    return v


# Required env
VAULT = require_env("VAULTNAME")
STORAGE = require_env("STORAGEACCOUNT")

# Optional env
RAW_CONTAINER = os.environ.get("RAWCONTAINER", "raw")
PROCESSED_CONTAINER = os.environ.get("PROCESSEDCONTAINER", "processed")
RESULTS_CONTAINER = os.environ.get("RESULTSCONTAINER", "results")
SEARCH_INDEX = os.environ.get("SEARCHINDEX", "docchunks")
CHAT_DEPLOYMENT = os.environ.get("CHATCHATDEPLOYMENT", "extract")

# Azure clients
credential = DefaultAzureCredential()
bsc = BlobServiceClient(account_url=f"https://{STORAGE}.blob.core.windows.net", credential=credential)

# IMPORTANT: scripts live in /home/doc_int/app/
BASE_DIR = Path(__file__).resolve().parent  # /home/doc_int/app


def script_path(filename: str) -> str:
    p = BASE_DIR / filename
    if not p.exists():
        raise RuntimeError(f"Script not found: {p}")
    return str(p)


def upload_to_raw(doc_id: str, file: UploadFile) -> str:
    blob_path = f"{doc_id}.pdf"
    data = file.file.read()
    bc = bsc.get_container_client(RAW_CONTAINER).get_blob_client(blob_path)
    bc.upload_blob(
        data,
        overwrite=True,
        content_settings=ContentSettings(content_type="application/pdf"),
        timeout=600,
        max_concurrency=2,
    )
    return blob_path


def run_cmd(stage: str, cmd: list) -> None:
    r = subprocess.run(cmd, capture_output=True, text=True, cwd=str(BASE_DIR))
    if r.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail={
                "stage": stage,
                "returncode": r.returncode,
                "cmd": cmd,
                "stdout_tail": (r.stdout or "")[-2000:],
                "stderr_tail": (r.stderr or "")[-2000:],
            },
        )


@app.get("/health")
def health():
    return {"ok": True, "time": datetime.utcnow().isoformat() + "Z"}


@app.post("/v1/documents")
def create_document(file: UploadFile = File(...)):
    doc_id = str(uuid.uuid4())
    blob_path = upload_to_raw(doc_id, file)
    return {"doc_id": doc_id, "raw_blob": f"{RAW_CONTAINER}/{blob_path}"}


@app.post("/v1/extractions")
def run_extraction(
    file: Optional[UploadFile] = File(None),
    doc_id: Optional[str] = Form(None),
    schema_json: str = Form(...),
    prompt: str = Form(""),
    debug: bool = Form(False),
    threshold: float = Form(0.65),
):
    if not doc_id and not file:
        raise HTTPException(status_code=400, detail="Provide either doc_id or file")

    # Validate schema_json early
    try:
        schema_obj = json.loads(schema_json)
        schema_id = schema_obj.get("schema_id", "custom")
        if "fields" not in schema_obj or not isinstance(schema_obj["fields"], list):
            raise ValueError("schema_json must include a 'fields' list")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid schema_json: {e}")

    # Upload file if doc_id not provided
    if not doc_id:
        doc_id = str(uuid.uuid4())
        blob_name = upload_to_raw(doc_id, file)
    else:
        blob_name = f"{doc_id}.pdf"

    # Store schema so extractor can read it
    schema_blob = f"{doc_id}/request/schema.json"
    bsc.get_container_client(RESULTS_CONTAINER).get_blob_client(schema_blob).upload_blob(
        schema_json.encode("utf-8"),
        overwrite=True,
        content_settings=ContentSettings(content_type="application/json"),
        timeout=300,
        max_concurrency=2,
    )

    if debug and prompt:
        prompt_blob = f"{doc_id}/request/prompt.txt"
        bsc.get_container_client(RESULTS_CONTAINER).get_blob_client(prompt_blob).upload_blob(
            prompt.encode("utf-8"),
            overwrite=True,
            content_settings=ContentSettings(content_type="text/plain"),
            timeout=300,
            max_concurrency=2,
        )

    # 1) Parse + chunk
    cmd1 = [
        sys.executable, script_path("parse_and_chunk.py"),
        "--vault", VAULT,
        "--storage", STORAGE,
        "--blob", blob_name,
        "--raw", RAW_CONTAINER,
        "--processed", PROCESSED_CONTAINER,
    ]
    run_cmd("parse_and_chunk", cmd1)

    # 2) Index chunks
    cmd2 = [
        sys.executable, script_path("index_chunks.py"),
        "--vault", VAULT,
        "--storage", STORAGE,
        "--docid", doc_id,
        "--processed", PROCESSED_CONTAINER,
        "--index", SEARCH_INDEX,
    ]
    run_cmd("index_chunks", cmd2)

    # 3) Extract dynamically
    cmd3 = [
        sys.executable, script_path("extract_any_schema.py"),
        "--vault", VAULT,
        "--storage", STORAGE,
        "--docid", doc_id,
        "--index", SEARCH_INDEX,
        "--chatdeployment", CHAT_DEPLOYMENT,
        "--resultscontainer", RESULTS_CONTAINER,
        "--threshold", str(threshold),
        "--schema_blob", schema_blob,
    ]
    run_cmd("extract_any_schema", cmd3)

    # Return output
    out_blob = f"{doc_id}/{schema_id}.json"
    out = bsc.get_container_client(RESULTS_CONTAINER).get_blob_client(out_blob).download_blob().readall()
    return JSONResponse(content=json.loads(out))