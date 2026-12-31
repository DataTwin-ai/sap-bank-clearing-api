# SAP side – RFC function modules (Z_BANK_POST_CLEAR and others)

Posts a bank receipt (Dr bank G/L, key 40) and clears the customer's open
invoice via `POSTING_INTERFACE_CLEARING` (FB05 incoming-payment logic).
Called from Python ([../posting.py](../posting.py)) through SAP's built-in
SOAP-RFC endpoint `/sap/bc/soap/rfc` – no OData / SEGW project needed.

## Objects in SAP

Current system: **A4H, client 400** (S/4HANA release 816, host `s4hana25`, `49.200.4.238:44383`).
It replaced the old system (A4H, client 200, `183.83.196.74:44343`) on 2026-12-21. All objects
below were created in the new system on 2026-12-21 via ADT from the sources in this folder and in
[../../sap-extraction-api/sap_abap/](../../sap-extraction-api/sap_abap/). Each one is active and RFC-enabled,
and each answers over SOAP-RFC.

| Function group | Function module (RFC-enabled) | Used by | Source |
|---|---|---|---|
| `ZBANK_POST` | `Z_BANK_POST` | `/api/bank/post` (post, no clearing) | [Z_BANK_POST.abap](Z_BANK_POST.abap) |
| `ZBANK_POST` | `Z_CUST_CLEAR` | `/api/clearing/post` (clear posted items) | [Z_CUST_CLEAR.abap](Z_CUST_CLEAR.abap) |
| `ZBANK_POST` | `Z_BANK_POST_CLEAR` | post + clear one invoice | [Z_BANK_POST_CLEAR.abap](Z_BANK_POST_CLEAR.abap) |
| `ZBANK_POST` | `Z_BANK_POST_CLEAR_MULTI` | post + clear several invoices | [Z_BANK_POST_CLEAR_MULTI.abap](Z_BANK_POST_CLEAR_MULTI.abap) |
| `ZBANK_POST` | `Z_INVOICE_POST` | `/api/invoice/post` | [Z_INVOICE_POST.abap](Z_INVOICE_POST.abap) |
| `ZDT_DELTA` | `Z_DT_DELTA_READ` | SAP sync, watermark mode (read-only) | [Z_DT_DELTA_READ.abap](../../sap-extraction-api/sap_abap/Z_DT_DELTA_READ.abap) |

The OData service `ZGENERIC_DATA_SRV` (used by the sync) already existed in the new system.

Package `$TMP` in both systems. `$TMP` is local: move the objects to a Z package
with a transport (SE03 / ADT "Change Package Assignment") before moving to QA/PRD.

Tests in the new system so far (2026-12-21):

- Every function above is found over SOAP-RFC (`RFC_GET_FUNCTION_INTERFACE`, HTTP 200).
- `Z_DT_DELTA_READ` returns the SAP clock and 66 BSID rows changed since 2026-12-01.
- No posting function has been called yet, not even in simulation. The new client has
  different company codes (e.g. 9819, N211, 1200, 4656), so start with `IV_SIMULATE = X`.

The sections below describe each function. The test results in them come from the old system (client 200).

### Creating the objects in another system (ADT REST API)

Sources are in ADT format (the signature is part of the code). With an SAP user that may develop
(base `https://<host>:<port>`, parameter `sap-client`, basic auth, stateful session):

1. `GET /sap/bc/adt/discovery` with header `X-CSRF-Token: Fetch` and `X-sap-adt-sessiontype: stateful`.
   Send the returned token on every later call.
2. Function group: `POST /sap/bc/adt/functions/groups`, content type
   `application/vnd.sap.adt.functions.groups.v3+xml`, body `group:abapFunctionGroup` with
   `adtcore:name`, `adtcore:description`, `adtcore:type="FUGR/F"` and `<adtcore:packageRef adtcore:name="$TMP"/>`.
3. Function module: `POST /sap/bc/adt/functions/groups/<group>/fmodules`, content type
   `application/vnd.sap.adt.functions.fmodules.v3+xml`, body `fmodule:abapFunctionModule` with
   `adtcore:type="FUGR/FF"`, `fmodule:processingType="rfc"` and a `containerRef` to the group.
4. `POST .../fmodules/<fm>?_action=LOCK&accessMode=MODIFY` → `LOCK_HANDLE`.
   Then `PUT .../fmodules/<fm>/source/main?lockHandle=…` (text/plain, the `.abap` file).
   Then `POST ...?_action=UNLOCK&lockHandle=…`.
5. `POST /sap/bc/adt/activation?method=activate&preauditRequested=true` with an
   `adtcore:objectReferences` body naming the function module.
6. Check: `GET .../fmodules/<fm>` shows `fmodule:processingType="rfc"` and `adtcore:version="active"`.
   A SOAP-RFC call of `RFC_GET_FUNCTION_INTERFACE` with `FUNCNAME = <fm>` answers HTTP 200.

## Interface

| Import | Type | |
|---|---|---|
| IV_BUKRS | BUKRS | company code |
| IV_KUNNR | KUNNR | customer |
| IV_BLDAT / IV_BUDAT | BLDAT / BUDAT | document / posting date |
| IV_VALUT | VALUT | value date (optional) |
| IV_BLART | BLART | default `DZ` |
| IV_MONAT | MONAT | optional |
| IV_WAERS | WAERS | currency |
| IV_HKONT | HKONT | bank G/L account |
| IV_WRBTR | WRBTR | amount |
| IV_MATCH_BY | FIELDNAME | `XBLNR` / `ZUONR` / `BELNR` |
| IV_INVOICE_REF | CHAR20 | value to find the open item |
| IV_UTR | XBLNR1 | optional; duplicate check + header reference |
| IV_SGTXT | SGTXT | optional item text |
| IV_SKIP_FIELDS | STRING | optional; bank line fields to leave out, e.g. `VALUT,ZUONR` (see below) |

| Export | |
|---|---|
| EV_STATUS | `S` posted + cleared, `W` posted but clearing not confirmed, `E` error (nothing posted) |
| EV_BELNR / EV_GJAHR | posted document |
| EV_AUGBL / EV_AUGDT | clearing document / date (from `BSAD_VIEW`) |
| EV_MESSAGE | SAP message text |

## Logic

1. If `IV_UTR` given: reject if a non-reversed document with the same BLART/XBLNR exists.
2. Open item must exist in `BSID_VIEW` for company/customer/match field.
3. `POSTING_INTERFACE_START` (call transaction, mode N, sync update)
   → `POSTING_INTERFACE_CLEARING` (`EINGZAHL`, `FB05`) → `POSTING_INTERFACE_END`.
4. Read clearing doc from `BSAD_VIEW`.

## Tested

- SOAP call with unknown invoice → `E`, "No open item …" (no posting).
- Unsupported match field → `E`.
- Real posting **not yet tested** – needs a valid bank G/L for the company code.

## Z_BANK_POST_CLEAR_MULTI (connection clearing)

Same function group, RFC-enabled, `$TMP`. Created and activated via ADT on 2026-11-23.
Source: [Z_BANK_POST_CLEAR_MULTI.abap](Z_BANK_POST_CLEAR_MULTI.abap). Called by `POST /api/clearing/post`
([../clearing.py](../clearing.py), API guide [../CONNECTION_CLEARING_API.md](../CONNECTION_CLEARING_API.md)).

One bank receipt clears **several** invoices in one FB05 document (one `FTCLEAR` row per invoice).
Interface as `Z_BANK_POST_CLEAR`, except:

| Parameter | |
|---|---|
| IV_INVOICE_REFS (STRING) | invoice references separated by `,` (replaces IV_INVOICE_REF) |
| IV_ZUONR (DZUONR, optional) | assignment on the bank line (default: UTR, else first invoice) |
| EV_CLEARED (INT4) | number of invoices found cleared by EV_BELNR |

`EV_STATUS`: `S` all invoices cleared, `W` posted but not all found in `BSAD_VIEW`, `E` nothing posted.

Tested 2026-11-23 over SOAP-RFC: unsupported match field, empty list and unknown invoices all return `E`
without posting. A real posting has not been run yet.

## Z_INVOICE_POST (new customer invoice)

Same function group, RFC-enabled, `$TMP`. Created and activated via ADT on 2026-11-23.
Source: [Z_INVOICE_POST.abap](Z_INVOICE_POST.abap). Called by `POST /api/invoice/post`
([../invoice_post.py](../invoice_post.py)).

Tested 2026-11-23 in simulation only (nothing posted; BSID unchanged afterwards):

| Case | Result |
|---|---|
| Reference WEB000001 already posted | `D`, document 1800000002 |
| Customer not in KNB1 | `E` |
| G/L 800000 | `E` "G/L account 800000 DAT1 does not exist" |
| G/L 34400000 / 40010000 without tax code | `E` "requires a valid tax code" |
| Tax code A0 | `E` "Tax code A0 does not exist in company code DAT1": DAT1's tax procedure ITC3IN has only input codes S0–S4 |
| G/L 40400000 (Sales Offsetting Acct), no tax, 100 INR | `V` simulation passed |
| Posting date 2026-03-15 | `E` "Posting period 012 2025 is not open" |

Posts FB01 with `POSTING_INTERFACE_DOCUMENT`: line 1 key 01 customer (debit), line 2 key 50 revenue G/L
(credit), tax calculated by SAP when `IV_MWSKZ` is set. `IV_XBLNR` / `IV_ZUONR` / `IV_BKTXT` carry the
DataTwin invoice number.

`IV_SIMULATE = X` passes `I_XSIMU` to the posting interface, which replaces the save code `/11` by `BS`
(simulate): FB01 runs all checks and stops on the overview screen, nothing is saved (`EV_STATUS = V`).

`EV_STATUS`: `S` posted, `V` simulation passed, `D` reference already posted (`EV_BELNR` = that document),
`E` error, nothing posted.

## House bank parameters (2026-11-24)

`Z_BANK_POST_CLEAR` and `Z_BANK_POST_CLEAR_MULTI` take optional `IV_HBKID` (house bank) and `IV_HKTID`
(house bank account ID). When given they are posted on the bank line (`BSEG-HBKID`, `BSEG-HKTID`); bank G/Ls
whose field status requires them (DPDL 10601012: SBIDL / SBIM) fail with "Make an entry in mandatory field
House Bank" without them. Existing callers are not affected.

House bank accounts (T012K: `BUKRS HBKID HKTID BANKN WAERS HKONT`) are read with the standard
`RFC_READ_TABLE` (2026-12-31): in the new SAP (S/4) T012K is the CDS view `V_T012K_DDL`, and
`ZGENERIC_DATA_SRV` fails on it ("Use the associated entity V_T012K_DDL" for T012K, '"." is invalid here'
for the view's `.NODE1` field). The SAP user needs table read authorization for T012K (S_TABU_DIS /
S_TABU_NAM). Company DATA has no house bank account in BAM, so its bank G/L comes from BSIS history.

## Skipped bank line fields (2026-12-31)

`Z_BANK_POST`, `Z_BANK_POST_CLEAR` and `Z_BANK_POST_CLEAR_MULTI` take an optional `IV_SKIP_FIELDS` (string,
e.g. `VALUT,ZUONR`). The listed optional fields (`ZUONR`, `SGTXT`, `VALUT`, `HBKID`, `HKTID`) are not filled on
the bank line (line 1); the customer line is unchanged. In the new SAP (A4H client 400) the bank G/Ls have no
assignment field (24500000 / G001 has no value date either), so FB01 / FB05 stopped with
"Field BSEG-ZUONR. does not exist in dynpro SAPMF05A 0300" before anything was posted. The API then sends the
same posting again with that field in `IV_SKIP_FIELDS` and returns a warning. Existing callers are not affected.

## Z_BANK_POST and Z_CUST_CLEAR (two-step flow, 2026-12-01)

Same function group `ZBANK_POST`, RFC-enabled, `$TMP`. Created and activated via ADT on 2026-12-01.
Sources: [Z_BANK_POST.abap](Z_BANK_POST.abap), [Z_CUST_CLEAR.abap](Z_CUST_CLEAR.abap).

`Z_BANK_POST` posts a bank receipt **without clearing** (FB01, `POSTING_INTERFACE_DOCUMENT`):
line 1 key 40 bank G/L (debit), line 2 key 15 customer (credit, stays open on account).
`IV_UTR` = header reference (`BKPF-XBLNR`) and duplicate check; `IV_ZUONR` = assignment on both lines.
`IV_SIMULATE = X` runs the FB01 checks only. `EV_STATUS`: `S` posted, `V` simulation passed,
`D` UTR already posted (`EV_BELNR` = that document), `E` error.

`Z_CUST_CLEAR` clears open items that are already posted (FB05 `UMBUCHNG`, `POSTING_INTERFACE_CLEARING`):
`IV_DOCS` = document numbers (payment + invoices), comma separated. Every document must be open for the
customer in `IV_WAERS` and the balance must be 0, else `E` and nothing is posted. SAP creates a clearing
document only (`IV_BLART`, default `DZ`; `AB` uses number range 02, which DAT1 has not got for 2026). `EV_STATUS`: `S` cleared (`EV_CLEARED` items), `W` clearing
document posted but not every item found cleared, `E` error.

Tested 2026-12-01: `Z_BANK_POST` simulation DAT1 / 30000001 / G/L 24520000 / 2,102,760 INR → `V`;
`Z_CUST_CLEAR` with 1900000030 + 4800000038 (not balanced) → `E` "Not a full match", nothing posted.

## Authorisation for the calling user

`S_RFC` (function group `ZBANK_POST`), `S_TCODE` FB05,
`F_BKPF_BUK`, `F_BKPF_BLA`, `F_BKPF_KOA` (D, S) – activity 01.
