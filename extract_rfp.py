import argparse
import json
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.storage.blob import BlobServiceClient, ContentSettings
from azure.core.credentials import AzureKeyCredential
from azure.search.documents import SearchClient

try:
    from azure.search.documents.models import VectorizedQuery
except Exception:
    VectorizedQuery = None

from openai import AzureOpenAI


# -------------------------
# Key Vault
# -------------------------
def get_secret(vault: str, name: str, cred) -> str:
    client = SecretClient(vault_url=f"https://{vault}.vault.azure.net", credential=cred)
    return client.get_secret(name).value


# -------------------------
# Blob save
# -------------------------
def upload_json_to_blob(bsc: BlobServiceClient, container: str, blob_path: str, data: dict) -> None:
    bc = bsc.get_container_client(container).get_blob_client(blob_path)
    payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    bc.upload_blob(
        payload,
        overwrite=True,
        content_settings=ContentSettings(content_type="application/json"),
        timeout=600,
        max_concurrency=2,
    )


# -------------------------
# Robust JSON parse (handles ```json fences)
# -------------------------
def parse_json_lenient(s: str) -> dict:
    if not s:
        raise ValueError("Empty LLM output")

    t = s.strip()

    # Strip markdown fences if present
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t).strip()

    # Attempt direct parse
    try:
        return json.loads(t)
    except Exception:
        pass

    # Extract first {...}
    start = t.find("{")
    end = t.rfind("}")
    if start != -1 and end != -1 and end > start:
        return json.loads(t[start:end + 1])

    raise ValueError(f"Could not parse JSON from output: {s[:300]}")


def norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


# -------------------------
# Retrieval
# -------------------------
def retrieve_chunks(
    search_client: SearchClient,
    embed_client: AzureOpenAI,
    embed_deployment: str,
    doc_id: str,
    query: str,
    top_k: int,
) -> List[dict]:
    flt = f"doc_id eq '{doc_id}'"
    q_emb = embed_client.embeddings.create(model=embed_deployment, input=query).data[0].embedding

    kwargs = {
        "search_text": query,
        "top": top_k,
        "filter": flt,
        "select": ["id", "doc_id", "page_start", "page_end", "chunk_type", "section", "text"],
    }

    if VectorizedQuery is not None:
        kwargs["vector_queries"] = [VectorizedQuery(vector=q_emb, k_nearest_neighbors=top_k, fields="textVector")]

    results = search_client.search(**kwargs)

    out = []
    for r in results:
        d = dict(r)
        d["_score"] = r.get("@search.score", None)
        out.append(d)
    return out


def build_evidence_pack(chunks: List[dict], max_chars: int) -> Tuple[List[dict], Dict[str, str]]:
    pack = []
    text_by_id = {}
    used = 0
    for c in chunks:
        txt = c.get("text", "") or ""
        if used + len(txt) > max_chars and pack:
            break

        item = {
            "chunk_id": c.get("id"),
            "page_start": int(c.get("page_start", 0)),
            "page_end": int(c.get("page_end", 0)),
            "chunk_type": c.get("chunk_type", ""),
            "section": (c.get("section") or "")[:180],
            "text": txt,
        }
        pack.append(item)
        text_by_id[item["chunk_id"]] = txt
        used += len(txt)

    return pack, text_by_id


def retrieval_confidence(chunks: List[dict], query: str) -> Dict[str, Any]:
    if not chunks:
        return {"retr_conf": 0.0, "page_diversity": 0.0, "keyword_hit_rate": 0.0, "top_scores": [], "pages": []}

    q_terms = [t for t in re.split(r"[\|\s]+", norm_text(query)) if len(t) >= 4][:12]

    pages = set()
    hits = 0
    checked = min(8, len(chunks))
    for c in chunks[:checked]:
        pages.add(int(c.get("page_start", 0)))
        pages.add(int(c.get("page_end", 0)))
        txt = norm_text(c.get("text", ""))
        if any(term in txt for term in q_terms):
            hits += 1

    page_div = min(1.0, len(pages) / 6.0)
    hit_rate = hits / max(1, checked)

    retr_conf = 0.55 * hit_rate + 0.45 * page_div

    return {
        "retr_conf": float(max(0.0, min(1.0, retr_conf))),
        "page_diversity": float(page_div),
        "keyword_hit_rate": float(hit_rate),
        "top_scores": [c.get("_score") for c in chunks[:5]],
        "pages": sorted(list(pages))[:20],
    }


# -------------------------
# LLM call + canonicalization
# -------------------------
def call_llm_extract(chat_client: AzureOpenAI, chat_deployment: str, field_name: str, instructions: str, evidence: List[dict]) -> dict:
    system = (
        "Extract one field from an RFP using only the provided evidence.\n"
        "Return valid JSON only with exactly these keys:\n"
        "value, normalized_value, confidence, needs_review, rationale, citations.\n"
        "Do not wrap in markdown code fences.\n"
        "citations is a list of objects with keys: chunk_id, page_start, page_end, quote.\n"
        "If missing, set value null and needs_review true.\n"
        "confidence is a number from 0 to 1.\n"
        "quote must be short, maximum 25 words."
    )

    user = {
        "field_name": field_name,
        "instructions": instructions,
        "evidence": evidence
    }

    last = None
    for _ in range(2):
        resp = chat_client.chat.completions.create(
            model=chat_deployment,
            temperature=0.0,
            max_tokens=900,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(user, ensure_ascii=False)},
            ],
        )
        last = resp.choices[0].message.content or ""
        try:
            return parse_json_lenient(last)
        except Exception:
            system += "\nReturn JSON only. No markdown. No extra keys."
    raise ValueError(f"LLM did not return valid JSON. Last output: {str(last)[:400]}")


def coerce_to_canonical(field_name: str, out: dict) -> dict:
    if not isinstance(out, dict):
        out = {}

    # If already correct
    if "value" in out:
        value = out.get("value", None)
        citations = out.get("citations", []) or []
        needs_review = bool(out.get("needs_review", value is None))
        confidence = out.get("confidence", None)
        rationale = out.get("rationale", "") or ""
        normv = out.get("normalized_value", None)
    else:
        # common bad shape: {field_name: ...}
        value = out.get(field_name, None)
        citations = out.get("citations", []) or []
        needs_review = bool(out.get("needs_review", value is None))
        confidence = out.get("confidence", None)
        rationale = out.get("rationale", "") or ""
        normv = out.get("normalized_value", None)

        if isinstance(value, dict) and "value" in value:
            citations = value.get("citations", citations) or citations
            needs_review = bool(value.get("needs_review", needs_review))
            rationale = value.get("rationale", rationale) or rationale
            confidence = value.get("confidence", confidence)
            normv = value.get("normalized_value", normv)
            value = value.get("value", None)

    if confidence is None:
        confidence = 0.05 if value is None else (0.65 if citations else 0.4)

    if normv is None and isinstance(value, str):
        normv = value.strip()

    return {
        "value": value,
        "normalized_value": normv,
        "confidence": float(max(0.0, min(1.0, float(confidence)))),
        "needs_review": bool(needs_review),
        "rationale": rationale,
        "citations": citations,
    }


def evidence_support_score(canon: dict, evidence_text_by_id: Dict[str, str]) -> Tuple[float, List[str]]:
    issues = []
    value = canon.get("value", None)
    citations = canon.get("citations", []) or []

    if value is None:
        return 0.0, ["value_null"]
    if not citations:
        return 0.2, ["no_citations"]

    good_chunk = 0
    good_quote = 0
    value_hit = 0

    val_str = norm_text(str(value))
    for c in citations[:6]:
        cid = c.get("chunk_id")
        if cid not in evidence_text_by_id:
            issues.append("citation_chunk_missing_in_evidence")
            continue
        good_chunk += 1
        txt = norm_text(evidence_text_by_id[cid])

        q = c.get("quote", "")
        if q:
            qn = norm_text(q)
            if qn and qn in txt:
                good_quote += 1

        if isinstance(value, str) and val_str and val_str in txt:
            value_hit += 1

    chunk_score = min(1.0, good_chunk / max(1, min(3, len(citations))))
    quote_score = min(1.0, good_quote / max(1, min(2, len(citations))))
    value_score = 1.0 if value_hit > 0 else 0.6

    score = 0.45 * chunk_score + 0.35 * quote_score + 0.20 * value_score
    return float(max(0.0, min(1.0, score))), issues


def final_confidence(retr_conf: float, llm_conf: float, ev_conf: float) -> float:
    return float(max(0.0, min(1.0, 0.35 * retr_conf + 0.35 * llm_conf + 0.30 * ev_conf)))


# -------------------------
# RFP schema
# -------------------------
RFP_SCHEMA_V1_1 = [
    {"name": "solicitation_number",
     "queries": ["solicitation number", "RFP number", "solicitation no", "HHS"],
     "instructions": "Extract the solicitation or RFP number exactly as written."},

    {"name": "proposal_due_datetime",
     "queries": ["deadline for submission of proposals", "proposal due", "proposals must be received", "Central Time"],
     "instructions": "Extract the proposal due date and time including timezone."},

    {"name": "questions_deadline",
     "queries": ["deadline for submitting questions", "questions due", "deadline for questions"],
     "instructions": "Extract the deadline for submitting questions, including time and timezone."},

    {"name": "submission_method_and_address",
     "queries": ["submit proposals", "submission instructions", "hand delivery", "overnight", "U.S. Postal", "response coordinator", "email to"],
     "instructions": "Extract how to submit and submission email and physical address if present. Return a concise object."},

    {"name": "evaluation_criteria",
     "queries": ["evaluation criteria", "points", "weights", "scoring"],
     "instructions": "Extract evaluation criteria and weights if present. Return list of {criterion, weight}."},

    {"name": "scope_and_deliverables",
     "queries": ["scope of work", "scope of services", "deliverables", "work order", "contractor shall"],
     "instructions": "Extract core scope and key deliverables. Keep concise."},

    {"name": "security_privacy_compliance",
     "queries": ["public information act", "confidential", "HIPAA", "PHI", "privacy", "security requirements"],
     "instructions": "Extract security, privacy, and confidentiality requirements."},

    {"name": "termination_terms",
     "queries": ["termination for convenience", "termination for cause", "terminate", "termination"],
     "instructions": "Extract termination related terms at a high level."},

    {"name": "insurance_requirements",
     "queries": ["commercial general liability", "workers' compensation", "certificate of insurance", "insurance requirements"],
     "instructions": "Extract insurance requirements and key limits if present."},

    {"name": "pricing_instructions",
     "queries": ["pricing proposal", "price sheet", "unit prices", "invoice", "application for payment"],
     "instructions": "Extract pricing instructions, required forms, and invoicing terms."},
]


def run_field(
    search_client: SearchClient,
    embed_client: AzureOpenAI,
    embed_deployment: str,
    chat_client: AzureOpenAI,
    chat_deployment: str,
    doc_id: str,
    field: dict,
    threshold: float,
) -> dict:
    query = " | ".join(field["queries"])

    # Pass 1
    chunks = retrieve_chunks(search_client, embed_client, embed_deployment, doc_id, query, top_k=12)
    retr_meta = retrieval_confidence(chunks, query)
    evidence, evidence_text = build_evidence_pack(chunks, max_chars=16000)

    raw = call_llm_extract(chat_client, chat_deployment, field["name"], field["instructions"], evidence)
    canon = coerce_to_canonical(field["name"], raw)

    ev_conf, ev_issues = evidence_support_score(canon, evidence_text)
    fin = final_confidence(retr_meta["retr_conf"], canon["confidence"], ev_conf)
    needs_review = bool(canon["needs_review"] or fin < threshold)

    best = {
        "field": field["name"],
        "query": query,
        "pass": 1,
        "retrieval": retr_meta,
        "evidence_support": {"ev_conf": ev_conf, "issues": ev_issues},
        "final_confidence": fin,
        "output": canon,
        "needs_review": needs_review,
    }

    # Pass 2
    if needs_review:
        chunks2 = retrieve_chunks(search_client, embed_client, embed_deployment, doc_id, query, top_k=35)
        retr2 = retrieval_confidence(chunks2, query)
        evidence2, evidence_text2 = build_evidence_pack(chunks2, max_chars=26000)

        raw2 = call_llm_extract(chat_client, chat_deployment, field["name"], field["instructions"], evidence2)
        canon2 = coerce_to_canonical(field["name"], raw2)

        ev_conf2, ev_issues2 = evidence_support_score(canon2, evidence_text2)
        fin2 = final_confidence(retr2["retr_conf"], canon2["confidence"], ev_conf2)
        needs_review2 = bool(canon2["needs_review"] or fin2 < threshold)

        if fin2 > fin:
            best = {
                "field": field["name"],
                "query": query,
                "pass": 2,
                "retrieval": retr2,
                "evidence_support": {"ev_conf": ev_conf2, "issues": ev_issues2},
                "final_confidence": fin2,
                "output": canon2,
                "needs_review": needs_review2,
            }

    return best


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--vault", required=True)
    p.add_argument("--storage", required=True)
    p.add_argument("--docid", required=True)
    p.add_argument("--index", default="docchunks")
    p.add_argument("--resultscontainer", default="results")
    p.add_argument("--chatdeployment", default="extract")
    p.add_argument("--threshold", type=float, default=0.65)
    args = p.parse_args()

    cred = DefaultAzureCredential()

    search_endpoint = get_secret(args.vault, "SEARCHENDPOINT", cred).rstrip("/")
    search_admin_key = get_secret(args.vault, "SEARCHADMINKEY", cred)

    embed_endpoint = get_secret(args.vault, "AOAIEMBEDENDPOINT", cred).rstrip("/")
    embed_key = get_secret(args.vault, "AOAIEMBEDKEY", cred)
    embed_deployment = get_secret(args.vault, "AOAIEMBEDDEPLOYMENT", cred)
    embed_api_version = get_secret(args.vault, "AOAIEMBEDAPIVERSION", cred)

    chat_endpoint = get_secret(args.vault, "AOAICHATENDPOINT", cred).rstrip("/")
    chat_key = get_secret(args.vault, "AOAICHATKEY", cred)
    chat_api_version = get_secret(args.vault, "AOAICHATAPIVERSION", cred)

    search_client = SearchClient(
        endpoint=search_endpoint,
        index_name=args.index,
        credential=AzureKeyCredential(search_admin_key),
    )
    embed_client = AzureOpenAI(api_key=embed_key, azure_endpoint=embed_endpoint, api_version=embed_api_version)
    chat_client = AzureOpenAI(api_key=chat_key, azure_endpoint=chat_endpoint, api_version=chat_api_version)

    bsc = BlobServiceClient(account_url=f"https://{args.storage}.blob.core.windows.net", credential=cred)

    started = time.time()
    fields_meta = []
    data = {}

    for f in RFP_SCHEMA_V1_1:
        print(f"\n=== {f['name']} ===")
        meta = run_field(
            search_client=search_client,
            embed_client=embed_client,
            embed_deployment=embed_deployment,
            chat_client=chat_client,
            chat_deployment=args.chatdeployment,
            doc_id=args.docid,
            field=f,
            threshold=args.threshold,
        )
        fields_meta.append(meta)
        data[f["name"]] = meta["output"]["value"]
        print(f"pass={meta['pass']} final_conf={meta['final_confidence']:.2f} needs_review={meta['needs_review']}")

    confidences = [m["final_confidence"] for m in fields_meta]
    low = [m["field"] for m in fields_meta if m["needs_review"]]

    result = {
        "schema_id": "rfp_schema_v1_1",
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "doc_id": args.docid,
        "data": data,
        "fields": fields_meta,
        "quality_report": {
            "doc_id": args.docid,
            "index": args.index,
            "fields_total": len(fields_meta),
            "fields_needing_review": low,
            "avg_confidence": sum(confidences) / max(1, len(confidences)),
            "min_confidence": min(confidences) if confidences else 0.0,
            "max_confidence": max(confidences) if confidences else 0.0,
            "runtime_seconds": round(time.time() - started, 2),
            "threshold": args.threshold,
        },
    }

    out_blob = f"{args.docid}/rfp_schema_v1_1.json"
    upload_json_to_blob(bsc, args.resultscontainer, out_blob, result)
    print(f"\nSaved results to: {args.resultscontainer}/{out_blob}")


if __name__ == "__main__":
    main()