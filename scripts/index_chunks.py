import argparse
import json
import sys
from typing import List

from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.storage.blob import BlobServiceClient
from azure.core.credentials import AzureKeyCredential
from azure.search.documents import SearchClient
from openai import AzureOpenAI


def get_secret(vault_name: str, secret_name: str, credential) -> str:
    client = SecretClient(vault_url=f"https://{vault_name}.vault.azure.net", credential=credential)
    return client.get_secret(secret_name).value


def download_chunks(bsc: BlobServiceClient, container: str, blob_path: str) -> List[dict]:
    data = bsc.get_container_client(container).get_blob_client(blob_path).download_blob().readall().decode("utf-8")
    return [json.loads(line) for line in data.splitlines() if line.strip()]


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--vault", required=True)
    p.add_argument("--storage", required=True)
    p.add_argument("--processed", default="processed")
    p.add_argument("--docid", required=True)  # SAMPLE_TEST
    p.add_argument("--index", default="docchunks")
    args = p.parse_args()

    credential = DefaultAzureCredential()

    # Key Vault secrets (your naming)
    search_endpoint = get_secret(args.vault, "SEARCHENDPOINT", credential).rstrip("/")
    search_admin_key = get_secret(args.vault, "SEARCHADMINKEY", credential)

    embed_endpoint = get_secret(args.vault, "AOAIEMBEDENDPOINT", credential).rstrip("/")
    embed_key = get_secret(args.vault, "AOAIEMBEDKEY", credential)
    embed_deployment = get_secret(args.vault, "AOAIEMBEDDEPLOYMENT", credential)
    embed_api_version = get_secret(args.vault, "AOAIEMBEDAPIVERSION", credential)

    # Blob client
    bsc = BlobServiceClient(account_url=f"https://{args.storage}.blob.core.windows.net", credential=credential)

    # Load chunks
    chunks_blob = f"{args.docid}/chunks.jsonl"
    chunks = download_chunks(bsc, args.processed, chunks_blob)
    print(f"Loaded chunks: {len(chunks)} from {args.processed}/{chunks_blob}")

    # Azure OpenAI embeddings client
    aoai = AzureOpenAI(
        api_key=embed_key,
        azure_endpoint=embed_endpoint,
        api_version=embed_api_version,
    )

    # Search client
    sc = SearchClient(
        endpoint=search_endpoint,
        index_name=args.index,
        credential=AzureKeyCredential(search_admin_key),
    )

    batch = []
    total = 0

    for c in chunks:
        text = c["text"]
        emb = aoai.embeddings.create(model=embed_deployment, input=text).data[0].embedding

        doc = {
            "id": c["id"],
            "doc_id": c["doc_id"],
            "page_start": int(c["page_start"]),
            "page_end": int(c["page_end"]),
            "chunk_type": c["chunk_type"],
            "section": c.get("section", ""),
            "text": text,
            "textVector": emb,
        }

        batch.append(doc)

        if len(batch) >= 100:
            sc.upload_documents(batch)
            total += len(batch)
            print(f"Uploaded {total}...")
            batch = []

    if batch:
        sc.upload_documents(batch)
        total += len(batch)

    print(f"Done. Indexed documents: {total}")


if __name__ == "__main__":
    main()