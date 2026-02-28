# Azure Portal Prerequisites

This document lists the exact IAM (RBAC) role assignments needed for the `parse_and_chunk.py` script to work.

## Required Role Assignments

You must assign the following roles to the identity running the script (your Azure AD user for local development, or a Managed Identity in production).

### 1. Azure Key Vault

| Role | Scope | Purpose |
|------|-------|---------|
| **Key Vault Secrets User** | Key Vault resource | Read secrets `DOCINTELENDPOINT` and `DOCINTELKEY` |

**How to assign:**
1. Go to your Key Vault in Azure Portal
2. Click **Access control (IAM)** → **Add role assignment**
3. Select **Key Vault Secrets User**
4. Assign to your user or managed identity

---

### 2. Azure Storage Account

| Role | Scope | Purpose |
|------|-------|---------|
| **Storage Blob Delegator** | Storage Account | Generate User Delegation Key for SAS tokens |
| **Storage Blob Data Contributor** | Storage Account or Container | Read source blobs, write output blobs |

**Important:** The **Storage Blob Delegator** role includes the action:
```
Microsoft.Storage/storageAccounts/blobServices/generateUserDelegationKey/action
```

This is required to create User Delegation SAS URLs without using account keys.

**How to assign:**
1. Go to your Storage Account in Azure Portal
2. Click **Access control (IAM)** → **Add role assignment**
3. Add **Storage Blob Delegator** (for SAS generation)
4. Add **Storage Blob Data Contributor** (for blob read/write)
5. Assign both to your user or managed identity

---

## Summary of Roles

| Resource | Role | Required For |
|----------|------|--------------|
| Key Vault | Key Vault Secrets User | Reading Document Intelligence credentials |
| Storage Account | Storage Blob Delegator | Generating User Delegation SAS |
| Storage Account | Storage Blob Data Contributor | Reading PDFs, writing JSON outputs |

---

## Verification

After assigning roles, you can verify access using Azure CLI:

```bash
# Check Key Vault access
az keyvault secret show --vault-name <your-vault> --name DOCINTELENDPOINT

# Check storage access (list blobs)
az storage blob list --account-name <storage> --container-name raw --auth-mode login
```

---

## Propagation Delay

Role assignments may take **up to 10 minutes** to propagate. If you receive 403 errors immediately after assignment, wait a few minutes and retry.
