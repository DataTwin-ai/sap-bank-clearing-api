# SAP Bank Posting with Clearing API

FastAPI service that posts bank receipts in SAP S/4HANA **and clears the matching
customer invoice in one step**, then writes the SAP document number back to the
DataTwin PostgreSQL tables `active_bt3i` / `active_bs`.

```
Excel / JSON items ──► POST /api/bank/post
                         │
                         ├─ validate rows + match open items (SAP BSID via OData ZGENERIC_DATA_SRV)
                         ├─ post + clear in SAP   (RFC Z_BANK_POST_CLEAR via /sap/bc/soap/rfc)
                         └─ update active_bt3i / active_bs with document number (PostgreSQL)
```

## Repository layout

| Path | Purpose |
|---|---|
| `main.py` | Application entry point (`uvicorn main:app`, port 8000) |
| `api.py` | Compatibility entry point (`uvicorn api:app`) |
| `bank_posting/server.py` | FastAPI app, request/response schemas, endpoints |
| `bank_posting/posting.py` | Excel/JSON parsing, SAP validation, RFC posting |
| `bank_posting/document_link.py` | Writes SAP document numbers back to the DB |
| `bank_posting/sap_abap/` | ABAP source of `Z_BANK_POST_CLEAR` (install in SAP) |
| `db_manager.py` | PostgreSQL engine/credentials from `config.ini` or `DB_*` env vars |
| `sap_odata_extractor.py` | SAP OData client (reads `[sap]` from `config.ini` or `SAP_*` env vars) |
| `logger_setup.py` | Console + one log file per day: `log/log_YYYYMMDD.txt` (kept `log_retention_days`, default 30) |
| `config.example.ini` | Template for `config.ini` (never commit the real one) |
| `Dockerfile`, `.dockerignore` | Container image |
| `buildspec.yml` | AWS CodeBuild: package source → S3 → deploy to EC2 via SSM |
| `deploy/deploy.sh` | Runs on EC2 (via SSM): download bundle, `docker build`, restart container |
| `deploy/iam/` | IAM policies for the CodeBuild role and the EC2 instance role |
| `deploy/nginx/sap-bank.conf` | nginx location for `https://demo.datatwin.ai/sap/bank` |

More detail:
[module usage](bank_posting/README.md) ·
[process guide](bank_posting/BANK_POSTING_PROCESS.md) ·
[clearing & DB update](bank_posting/CLEARING_AND_DB_UPDATE.md) ·
[SAP function module](bank_posting/sap_abap/)

## API

| Method | Path | Description |
|---|---|---|
| GET | `/` | Redirects to `/docs` |
| GET | `/health` | Liveness check → `{"status":"ok","service":"bank_posting"}` |
| POST | `/api/bank/post` | Validate / post / clear bank receipts |
| GET | `/docs`, `/redoc` | Swagger UI / ReDoc |

Request body for `POST /api/bank/post` (send **either** `items` **or** `file_path`):

| Field | Default | Meaning |
|---|---|---|
| `items` | – | List of posting rows (`doc_date`, `posting_date`, `company_code`, `currency`, `customer`, `bank_gl`, `amount`, `invoice_ref`, `utr`, `item_text`, …) |
| `file_path` | – | Excel file on the server (17 columns as `ZFI_BANK_PROGRAM`); in Docker use `/app/data/<file>.xlsx` |
| `sheet` | first sheet | Excel sheet name |
| `dry_run` | `false` | Validate against SAP only, do not post |
| `match_by` | `XBLNR` | Invoice match field: `XBLNR` \| `ZUONR` \| `BELNR` |
| `check_open_items` | from config | Validate against live SAP BSID before posting |
| `update_db` | `true` | Write document numbers to `active_bt3i` / `active_bs` |

Values a row (or the Excel file) leaves empty are filled from SAP; config.ini is only the last fallback:

| Value | 1st | 2nd | 3rd | 4th |
|---|---|---|---|---|
| `company_code`, `customer` | request / Excel | SAP open item of the invoice (BSID) | DataTwin table | `[org:<org_id>]` |
| `currency` | request / Excel `WAERS` | currency of the open invoice in SAP (BSID `WAERS`) | `[company:<bukrs>]` | |
| `bank_gl` | request / Excel `NEWKO_2` / `HKONT` | SAP house bank account whose number is `bank_account` (Excel `BANKN`, T012K) | SAP: bank G/L of the latest earlier bank receipt (DZ, key 40, BSIS) of the customer, else of the company; then the company's only house bank account (T012K) | `[company:<bukrs>] bank_gl` |
| `value_date` | request | posting date, when SAP's latest posting on that bank G/L has a value date (if the G/L has no value date field in SAP, the posting is sent again without it, with a warning; the same for the assignment) | `value_date_required` in config | |

An unknown `bank_account` makes the row INVALID. `POST /api/clearing/post` uses the same order.
House bank accounts (T012K) are read with the standard RFC `RFC_READ_TABLE` (SOAP-RFC); in S/4 T012K is the
CDS view `V_T012K_DDL`, which the OData service cannot read. OData is the fallback.

`POST /api/invoice/post` (new invoice, not in SAP yet):

| Value | 1st | 2nd | 3rd | 4th |
|---|---|---|---|---|
| `customer` | request / Excel `ACCNT` | SAP customer whose master name (KNA1) = the invoice's customer name in `active_bt3i` | `[customers:<org_id>]` | |
| `company_code` | request / Excel `BUKRS` | `active_bt3i.bukrs` | the only company code the customer is created in (KNB1) | `[org:<org_id>]` |
| `currency` | request / Excel `WAERS` | `active_bt3i.currency` | company code currency (T001) | config |
| `gl_account` (+ tax code) | request / Excel `HKONT` | SAP: revenue G/L of the latest earlier invoice (DR, BSIS) of the customer, else of the company | config | |

The response says where each value came from (`resolved`, `from_sap`, `*_from`, `from_config`).

### Authorization

All `/api/bank/*` endpoints require an API key in the `X-API-Key` header
(`/health`, `/docs` and `/redoc` stay open). Keys are configured as a
comma-separated list in `config.ini` → `[auth] api_keys`, or in the `API_KEYS`
environment variable (which takes precedence). Missing/wrong key → `401`;
no key configured on the server → `503`. In Swagger UI use the **Authorize** button.

Generate a key:

```bash
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Example (dry run):

```bash
curl -X POST http://localhost:8000/api/bank/post \
  -H "X-API-Key: $API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"dry_run": true, "items": [{"company_code":"DAT1","customer":"30000001","bank_gl":"410000",
       "amount":1858500.0,"currency":"INR","invoice_ref":"0090000057","utr":"UTR123456789",
       "doc_date":"2026-11-15","posting_date":"2026-11-15"}]}'
```

Row statuses in the response: `VALID`, `INVALID`, `SUCCESS`, `POSTED_NOT_CLEARED`, `ERROR`, `NOT_POSTED`.

### Post now, clear after the match (two steps)

1. `POST /api/bank/post` with `"clear": false`: RFC `Z_BANK_POST` posts the bank receipt on account
   (Dr bank G/L 40, Cr customer 15). Nothing is cleared; the payment stays an open credit of the customer.
   - Response: `status` `POSTED` with `document_no` / `fiscal_year` (`ALREADY_POSTED` when SAP already has
     this UTR; its document is returned again).
   - DB: `active_bs.documentid` = SAP document (bank row with `transactionref` = UTR).
   - No invoice is needed, the UTR is. `company_code` + `customer` come from the request, the Excel file, or
     an `invoice_ref` that SAP finds open (its amount need not match).
   - `dry_run: true` runs an SAP simulation (FB01 checks, nothing saved): `sap_simulation` in each row.
2. `POST /api/clearing/post` (org_id + connection_id) when the match is complete. If the connection's bank
   receipt is already in SAP (`payment_doc` in the request, else `active_bs.documentid` by UTR, else an open
   customer credit in SAP with reference / assignment = UTR), RFC `Z_CUST_CLEAR` clears that payment against
   the invoices: no new line items, a clearing document only (`mode: "clear_only"`).
   - Only a full match is cleared: payment + invoices are open for the customer, same currency, balance 0.
   - Response: `clearing_doc`, `clearing_date`. DB: `active_cnx.clearingdocid` = clearing document.
   - A bank receipt that is not in SAP yet is posted and cleared in one document, as before (`mode: "post_and_clear"`).

### Bank vs invoice files

`file_type` selects the flow; when omitted it is detected from the Excel header.
`match_by` is optional: bank files default to `XBLNR` (config `default_match_by`), invoice files
check both `XBLNR` and `ZUONR`. Send it only to match on `ZUONR` or `BELNR` instead.

| `file_type` | Excel layout | SAP checks | DB update (`dry_run: false`) |
|---|---|---|---|
| `bank` | F-30, 17 columns (`NEWBS_2`, `NEWKO_2`, …) | format, open invoice in BSID (company, customer, reference, currency, amount); then post + clear via `Z_BANK_POST_CLEAR` | `active_bt3i` + `active_bs` `documentid` = new SAP document |
| `invoice` | FB70, 11 columns (`BUSCS`, `ACCNT`, `HKONT`, `ZUONR`, …) | format, customer in KNA1 (not blocked / deleted) and KNB1 for `company_code`, invoice found in BSID (open) or BSAD (cleared) by reference; currency and amount must match | `active_bt3i.documentid` = SAP invoice document number |

With `tenant_id` + `org_id`, `file_path` is read from S3:
`s3://dt-<tenant>-<env>/<org_id>/<file_path without drive>`.

```json
{ "file_type": "bank",    "file_path": "SAP/BANK EXCEL SHEET.xlsx", "sheet": "F-30 Upload",
  "dry_run": true, "tenant_id": "DM00005", "org_id": "OM0000000001" }

{ "file_type": "invoice", "file_path": "SAP/Invoice Excel.xlsx",    "sheet": "FB70_Upload",
  "company_code": "DAT1", "dry_run": true, "tenant_id": "DM00005", "org_id": "OM0000000001" }
```

## Configuration

All settings live in `config.ini` at the project root (copy `config.example.ini`):

| Section | Used for |
|---|---|
| `[environment]` | `current_env` (`development` / `production`), log settings |
| `[development]` / `[production]` | PostgreSQL host, port, db, user, password |
| `[defaults]` | `tenant_id`, `org_id` |
| `[sap]` | SAP host/port/client/user/password, OData service, TLS, timeouts |
| `[bank_posting]` | RFC name, default doc type, match field, open-item check |
| `[auth]` | `api_keys` – comma-separated keys accepted in `X-API-Key` |

SAP settings can also be given as environment variables (`SAP_HOST`, `SAP_PORT`,
`SAP_CLIENT`, `SAP_USER`, `SAP_PASSWORD`, …), which take precedence over `config.ini`.
Database settings work the same way: `APP_ENV`, `DB_HOST`, `DB_PORT`, `DB_NAME`,
`DB_USER`, `DB_PASSWORD`. If `DB_HOST` and `DB_PASSWORD` are set, `config.ini` is optional.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp config.example.ini config.ini                    # fill in DB and SAP credentials
uvicorn main:app --reload --port 8000               # or: python main.py
```

Standalone module server (port 8001): `python bank_posting/server.py --port 8001`.

## Run with Docker

```bash
docker build -t sap-bank-clearing-api .
docker run -d --name sap-bank-clearing-api -p 8000:8000 \
  -v "$PWD/config.ini:/app/config.ini:ro" \
  -v "$PWD/log:/app/log" \
  -v "$PWD/data:/app/data" \
  sap-bank-clearing-api
curl http://localhost:8000/health
```

`config.ini` is never baked into the image; it is mounted at runtime.

## Deployment (AWS, us-east-1)

No container registry is used; the image is built on the EC2 host.

```
GitHub main ──► CodeBuild sap-bank-clearing-api
                  ├─ py_compile check
                  ├─ tar source ──► s3://codepipeline-us-east-1-922151790333/sap-bank-clearing-api/releases/<commit>-<build>.tar.gz
                  └─ SSM Run Command ──► EC2 i-019cd9689708261b3 (development)
                                           ├─ download + extract bundle
                                           ├─ docker build -t sap-bank-clearing-api:<release>
                                           ├─ replace container on 127.0.0.1:8000 (ROOT_PATH=/sap/bank)
                                           └─ /health check, rollback to previous image on failure
```

Public URL: **https://demo.datatwin.ai/sap/bank/** (Swagger: `/sap/bank/docs`,
health: `/sap/bank/health`, posting: `POST /sap/bank/api/bank/post`). nginx on the
host proxies `/sap/bank/` to the container, which listens only on `127.0.0.1:8000`.

On the host: container `sap-bank-clearing-api`, files under `/opt/sap-bank-clearing-api/`
(`config.ini`, `log/`, `data/`, `releases/` — last 5 kept).

### One-time setup

1. **CodeBuild role** — allow SSM Run Command on the instance:
   ```bash
   aws iam put-role-policy --role-name codebuild-sap-bank-clearing-api-service-role \
     --policy-name sap-bank-clearing-api-deploy --policy-document file://deploy/iam/codebuild-policy.json
   ```
   (S3 upload to `codepipeline-us-east-1-*` is already in its base policy.)
2. **Docker on the instance** (Amazon Linux 2023):
   ```bash
   aws ssm send-command --region us-east-1 --instance-ids i-019cd9689708261b3 \
     --document-name AWS-RunShellScript \
     --parameters 'commands=["dnf install -y docker","systemctl enable --now docker"]'
   ```
3. **config.ini** — not in git and not in the release bundle (it holds the SAP / DB
   passwords and the API keys). Store it in Parameter Store and grant the instance role
   read access; every deploy copies it to `/opt/sap-bank-clearing-api/config.ini`:
   ```bash
   aws ssm put-parameter --region us-east-1 --name /sap-bank-clearing-api/config.ini \
     --type SecureString --value file://config.ini --overwrite
   aws iam put-role-policy --role-name DataTwinEC2Role \
     --policy-name sap-bank-clearing-api-config --policy-document file://deploy/iam/ec2-policy.json
   ```
   Without the parameter (or without read access) the deploy keeps the `config.ini`
   already on the host. (The instance role already has S3 read via `AmazonS3FullAccess`.)

### Changing config.ini or rotating the API key

1. Edit your local `config.ini`. For a new key, add it next to the old one:
   `[auth] api_keys = <old-key>,<new-key>` (both are accepted).
2. Upload it: the `aws ssm put-parameter ... --overwrite` command above.
3. Apply it without a release: on the host
   `sudo aws ssm get-parameter --region us-east-1 --name /sap-bank-clearing-api/config.ini --with-decryption --query Parameter.Value --output text | sudo tee /opt/sap-bank-clearing-api/config.ini >/dev/null && sudo docker restart sap-bank-clearing-api`
   (or start the CodeBuild project again). The keys are read once per container start.
4. Move every client to the new key, then remove the old key and repeat steps 2-3.
4. **nginx** — install [deploy/nginx/sap-bank.conf](deploy/nginx/sap-bank.conf) as
   `/etc/nginx/snippets/sap-bank.conf`, add `include /etc/nginx/snippets/sap-bank.conf;`
   inside the `demo.datatwin.ai` 443 server block, then `sudo nginx -t && sudo systemctl reload nginx`.
   Port 8000 does not need to be open in the security group.

### Operations

- Deploy: push to `main` (with a webhook) or *Start build* in CodeBuild on branch `main`.
- Only `main` deploys (`DEPLOY_BRANCH` in [buildspec.yml](buildspec.yml)). Pull-request builds and other
  branches only check and package the code (bundle in S3), the EC2 container is not touched.
  A manual build started on a commit id instead of a branch name does not deploy either.
- Build without deploying: set `DEPLOY_ENABLED=false` on the build.
- Roll back: re-run an older build, or on the host
  `docker rm -f sap-bank-clearing-api` and re-run with an older `sap-bank-clearing-api:<release>` image.
- Logs: `/opt/sap-bank-clearing-api/log/log_YYYYMMDD.txt` (UTC date, one file per day) or `sudo docker logs -f sap-bank-clearing-api`. Find a request by its `batch_id`; commands in `bank_posting/samples/README.md`.

## SAP sync every minute (inside the container)

The container also keeps DataTwin in step with SAP. No cron or extra service is needed on the server:
it ships with the normal deploy above.

```
API container ── sap_sync_scheduler.py (one uvicorn worker, every 60 s)
                   └─ python /app/sap_sync/cli.py delta --cron        (separate process)
                        ├─ SAP BSID / BSAD / VBRK / VBRP ──► active_bsid / _bsad / _vbrk / _vbrp
                        │    (new / changed rows only; each new SAP row gets a passportid)
                        └─ one ingestion job at a time ──► Ingestion API ──► active_bt3h / active_bt3i
```

| | |
|---|---|
| Code | `sap-extraction-api/*.py`, copied to `/app/sap_sync/` in the image; [sap_sync_scheduler.py](sap_sync_scheduler.py) starts it |
| Settings | Non-secret ones in [sap-extraction-api/container.ini](sap-extraction-api/container.ini): tables, ingestion URL, themes, and `[sync] org_id = OM0000000002` (org of the SAP data, used for ingestion and in new passport IDs `PPSAP02…`). DB / SAP connection and `tenant_id` come from this API's `config.ini` (same keys), which is read after it and wins |
| On / off | `SAP_SYNC_ENABLED` in [buildspec.yml](buildspec.yml) (default `true`), passed to the container by `deploy/deploy.sh`. On a developer PC it is off unless you set `SAP_SYNC_ENABLED=true` |
| Logs | `/opt/sap-bank-clearing-api/log/sap_sync/cron.log` and `cron.out`, written **only when data moved or something failed** (a quiet minute writes nothing). Start / stop lines go to the normal `log_YYYYMMDD.txt` |
| Is it running? | `GET https://demo.datatwin.ai/sap/bank/api/sap-sync/status` (header `X-API-Key`): `alive` (a run finished in the last 3 minutes), `seconds_since_last_run`, last run and last run that moved data, last poll per table, rows waiting for ingestion, last ingestion runs. Same data in the DB: `sap_extraction_state.last_poll_at`, `sap_ingestion_run` |
| Ingestion jobs | Each ingestion run shows in the ingestion console (lv.datatwin.ai/data-model-ingestion/dashboard) as `dm00005.active_<table>_delta`; its ID ends with the last 6 characters of our `run_id` (`TR_SAP_BSID_…_611288` → `7_611288`) |

Only one uvicorn worker runs the sync (lock file `data/sap_sync/scheduler.lock`). A run starts only after the previous one ended; a run still busy after 15 minutes is stopped (`SAP_SYNC_TIMEOUT`). A poll of the same table from another place, such as an old `sap-extraction-worker` on the host, is skipped through a database lock, so nothing is polled or sent twice. Still, stop that worker once the container sync runs (`sudo systemctl disable --now sap-extraction-worker`, if it exists).

AR Inbox fields: before each send the sync adds the customer name (SAP KNA1), the company code currency
(SAP T001; kept in `sap_ref_customer` / `sap_ref_company`, refreshed hourly), the invoice reference and
TDS / advance = 0 to BSID / BSAD rows; theme mapping in
[sap-extraction-api/deploy/sql/sap_ar_inbox_fields.sql](sap-extraction-api/deploy/sql/sap_ar_inbox_fields.sql)
(also backfills existing rows). An open invoice cleared in SAP gets `settlementstatus = 'Cleared'`,
`settlementdate` and `reference2` = clearing document in `active_bt3h`.

Run one cycle by hand on the host: `sudo docker exec -w /app/sap_sync sap-bank-clearing-api python cli.py delta --cron`;
queue status: `... python cli.py delta-status`.
