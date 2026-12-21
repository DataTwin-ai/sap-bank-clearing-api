-- =====================================================================================
-- Cutover: old SAP (client 200, 183.83.196.74:44343) -> new SAP (client 400, 49.200.4.238:44383)
-- Org OM0000000002, database dm00005
--
-- What this does (one transaction, nothing is committed until YOU run COMMIT):
--   1. Backs up and deletes the old-SAP rows in active_bt3h / active_bt3i
--        active_bt3h : SAP_BSID_INV 78, SAP_BSAD_CA 148, SAP_VBRK_SI 105, SAP_AR 17,
--                      IT_Invoice from active_bsid 16                     (= 364 rows)
--        active_bt3i : SAP_VBRP_SI 46, SAP_AR 20                          (=  66 rows)
--      (counts as of 2026-12-21; IT_Invoice rows NOT from SAP (60) are kept)
--   2. Renames the delta tables active_bsid / active_bsad / active_vbrk / active_vbrp
--      (and their indexes) to *_oldsap_20261221, so `cli.py delta-init` can build them again
--      from the new SAP.
--   3. Backs up and clears the sync state (sap_extraction_state) of those 4 tables and the
--      SAP reference tables (sap_ref_company / sap_ref_customer, reloaded from the new SAP).
--
-- Not touched (history): active_cnx, active_bs, active_pa, sap_ingestion_run.
--
-- BEFORE running:
--   * Stop the sync: deploy with SAP_SYNC_ENABLED=false (and stop any separate
--     sap-extraction worker). The script stops if a run is RUNNING or a table is busy.
--
-- HOW to run (psql):
--   psql -h <host> -U postgres -d dm00005
--   \i sap-extraction-api/sql/cutover_new_sap_20261221.sql
--   -> read the "check" output at the end, then type  COMMIT;   (or  ROLLBACK;  to undo)
--   In DBeaver: switch to manual commit mode first, run the script, check, then Commit.
--
-- AFTER commit:
--   1. Deploy with the new config (config.live.ini), sync still off.
--   2. cd sap-extraction-api
--      python cli.py delta-init BSID
--      python cli.py delta-init BSAD
--      python cli.py delta-init VBRK
--      python cli.py delta-init VBRP
--      Each result should show done = 0 (nothing from the new SAP is in BT3H yet).
--      If done > 0, a new SAP document number matched an existing non-SAP BT3H row
--      (e.g. BILL_BT3I_V11_H 9000011901-926, Bill_BT3H 5100000293 / 5100003961) - tell me.
--   3. Turn the sync on (SAP_SYNC_ENABLED=true). The PENDING rows are ingested into BT3H/BT3I.
-- =====================================================================================

BEGIN;

-- 0. Safety checks ---------------------------------------------------------------------
DO $$
DECLARE
    n int;
BEGIN
    IF current_database() <> 'dm00005' THEN
        RAISE EXCEPTION 'Wrong database: % (expected dm00005)', current_database();
    END IF;
    IF to_regclass('public.active_bsid_oldsap_20261221') IS NOT NULL
       OR to_regclass('public.bak_20261221_oldsap_bt3h') IS NOT NULL THEN
        RAISE EXCEPTION 'This script has already been run (backup tables exist)';
    END IF;
    SELECT count(*) INTO n FROM public.sap_ingestion_run WHERE status = 'RUNNING';
    IF n > 0 THEN
        RAISE EXCEPTION '% ingestion run(s) still RUNNING - stop the sync and wait', n;
    END IF;
    SELECT (SELECT count(*) FROM public.active_bsid WHERE ingestion_status = 'IN_PROGRESS')
         + (SELECT count(*) FROM public.active_bsad WHERE ingestion_status = 'IN_PROGRESS')
         + (SELECT count(*) FROM public.active_vbrk WHERE ingestion_status = 'IN_PROGRESS')
         + (SELECT count(*) FROM public.active_vbrp WHERE ingestion_status = 'IN_PROGRESS')
      INTO n;
    IF n > 0 THEN
        RAISE EXCEPTION '% delta row(s) IN_PROGRESS - an ingestion is still open', n;
    END IF;
END $$;

-- Fails at once (instead of waiting) if a sync poll is using these tables right now.
LOCK TABLE public.active_bsid, public.active_bsad, public.active_vbrk, public.active_vbrp,
           public.sap_extraction_state
    IN ACCESS EXCLUSIVE MODE NOWAIT;


-- 1. BT3H / BT3I: back up, then delete exactly the backed-up rows (by primary key) ------
CREATE TABLE public.bak_20261221_oldsap_bt3h AS
SELECT *
  FROM public.active_bt3h
 WHERE orgid = 'OM0000000002'
   AND (themename IN ('SAP_BSID_INV', 'SAP_BSAD_CA', 'SAP_VBRK_SI', 'SAP_AR')
        OR (themename = 'IT_Invoice' AND source_table = 'active_bsid'));

CREATE TABLE public.bak_20261221_oldsap_bt3i AS
SELECT *
  FROM public.active_bt3i
 WHERE orgid = 'OM0000000002'
   AND themename IN ('SAP_VBRP_SI', 'SAP_AR');

DELETE FROM public.active_bt3h h
 USING public.bak_20261221_oldsap_bt3h b
 WHERE h.processcode = b.processcode AND h.themename = b.themename
   AND h.transactiontype = b.transactiontype AND h.orgid = b.orgid
   AND h.documentnumber = b.documentnumber AND h.sno = b.sno;

DELETE FROM public.active_bt3i i
 USING public.bak_20261221_oldsap_bt3i b
 WHERE i.processcode = b.processcode AND i.themename = b.themename
   AND i.transactiontype = b.transactiontype AND i.orgid = b.orgid
   AND i.documentnumber = b.documentnumber AND i.sno = b.sno;


-- 2. Delta tables: rename table + indexes (delta-init creates indexes with these names) -
ALTER TABLE public.active_bsid RENAME TO active_bsid_oldsap_20261221;
ALTER INDEX public.active_bsid_passportid_uq      RENAME TO active_bsid_oldsap_20261221_passportid_uq;
ALTER INDEX public.active_bsid_keyhash_uq         RENAME TO active_bsid_oldsap_20261221_keyhash_uq;
ALTER INDEX public.active_bsid_ingestion_status_ix RENAME TO active_bsid_oldsap_20261221_ingestion_status_ix;

ALTER TABLE public.active_bsad RENAME TO active_bsad_oldsap_20261221;
ALTER INDEX public.active_bsad_passportid_uq      RENAME TO active_bsad_oldsap_20261221_passportid_uq;
ALTER INDEX public.active_bsad_keyhash_uq         RENAME TO active_bsad_oldsap_20261221_keyhash_uq;
ALTER INDEX public.active_bsad_ingestion_status_ix RENAME TO active_bsad_oldsap_20261221_ingestion_status_ix;

ALTER TABLE public.active_vbrk RENAME TO active_vbrk_oldsap_20261221;
ALTER INDEX public.active_vbrk_passportid_uq      RENAME TO active_vbrk_oldsap_20261221_passportid_uq;
ALTER INDEX public.active_vbrk_keyhash_uq         RENAME TO active_vbrk_oldsap_20261221_keyhash_uq;
ALTER INDEX public.active_vbrk_ingestion_status_ix RENAME TO active_vbrk_oldsap_20261221_ingestion_status_ix;

ALTER TABLE public.active_vbrp RENAME TO active_vbrp_oldsap_20261221;
ALTER INDEX public.active_vbrp_passportid_uq      RENAME TO active_vbrp_oldsap_20261221_passportid_uq;
ALTER INDEX public.active_vbrp_keyhash_uq         RENAME TO active_vbrp_oldsap_20261221_keyhash_uq;
ALTER INDEX public.active_vbrp_ingestion_status_ix RENAME TO active_vbrp_oldsap_20261221_ingestion_status_ix;


-- 3. Sync state + SAP reference tables (old watermarks, old customers / company codes) ---
CREATE TABLE public.bak_20261221_oldsap_extraction_state AS
SELECT * FROM public.sap_extraction_state
 WHERE target_table IN ('active_bsid', 'active_bsad', 'active_vbrk', 'active_vbrp', 'sap_ref_customer');

DELETE FROM public.sap_extraction_state
 WHERE target_table IN ('active_bsid', 'active_bsad', 'active_vbrk', 'active_vbrp', 'sap_ref_customer');

CREATE TABLE public.bak_20261221_oldsap_ref_company  AS SELECT * FROM public.sap_ref_company;
CREATE TABLE public.bak_20261221_oldsap_ref_customer AS SELECT * FROM public.sap_ref_customer;
TRUNCATE public.sap_ref_company, public.sap_ref_customer;


-- 4. Check (expected as of 2026-12-21: 364 / 66 / 5 / 387 / 159, and 0 left) -----------
SELECT 'backup bt3h'            AS what, count(*) FROM public.bak_20261221_oldsap_bt3h
UNION ALL SELECT 'backup bt3i',            count(*) FROM public.bak_20261221_oldsap_bt3i
UNION ALL SELECT 'backup state rows',      count(*) FROM public.bak_20261221_oldsap_extraction_state
UNION ALL SELECT 'backup ref_company',     count(*) FROM public.bak_20261221_oldsap_ref_company
UNION ALL SELECT 'backup ref_customer',    count(*) FROM public.bak_20261221_oldsap_ref_customer
UNION ALL SELECT 'old SAP left in bt3h (must be 0)', count(*) FROM public.active_bt3h
           WHERE orgid = 'OM0000000002'
             AND (themename IN ('SAP_BSID_INV', 'SAP_BSAD_CA', 'SAP_VBRK_SI', 'SAP_AR')
                  OR (themename = 'IT_Invoice' AND source_table = 'active_bsid'))
UNION ALL SELECT 'old SAP left in bt3i (must be 0)', count(*) FROM public.active_bt3i
           WHERE orgid = 'OM0000000002' AND themename IN ('SAP_VBRP_SI', 'SAP_AR')
UNION ALL SELECT 'non-SAP IT_Invoice kept (60)', count(*) FROM public.active_bt3h
           WHERE orgid = 'OM0000000002' AND themename = 'IT_Invoice';

-- Now type  COMMIT;  if the numbers are right, otherwise  ROLLBACK;
-- (The file deliberately does not commit.)


-- =====================================================================================
-- OPTIONAL, not run: old-SAP rows that went to the OTHER org OM0000000001 by mistake
--   active_bt3i SAP_VBRP_SI 105 rows, active_bt3i IT_Invoice from active_bsid 14 rows.
-- Run only if that org should be cleaned too.
-- =====================================================================================
-- BEGIN;
-- CREATE TABLE public.bak_20261221_oldsap_bt3i_org1 AS
-- SELECT * FROM public.active_bt3i
--  WHERE orgid = 'OM0000000001'
--    AND (themename = 'SAP_VBRP_SI' OR (themename = 'IT_Invoice' AND source_table = 'active_bsid'));
-- DELETE FROM public.active_bt3i i USING public.bak_20261221_oldsap_bt3i_org1 b
--  WHERE i.processcode = b.processcode AND i.themename = b.themename
--    AND i.transactiontype = b.transactiontype AND i.orgid = b.orgid
--    AND i.documentnumber = b.documentnumber AND i.sno = b.sno;
-- COMMIT;


-- =====================================================================================
-- UNDO after COMMIT (only BEFORE delta-init has been run; after delta-init first drop the
-- new active_bsid/bsad/vbrk/vbrp tables, or rename them out of the way)
-- =====================================================================================
-- BEGIN;
-- INSERT INTO public.active_bt3h SELECT * FROM public.bak_20261221_oldsap_bt3h;
-- INSERT INTO public.active_bt3i SELECT * FROM public.bak_20261221_oldsap_bt3i;
-- ALTER TABLE public.active_bsid_oldsap_20261221 RENAME TO active_bsid;
-- ALTER INDEX public.active_bsid_oldsap_20261221_passportid_uq       RENAME TO active_bsid_passportid_uq;
-- ALTER INDEX public.active_bsid_oldsap_20261221_keyhash_uq          RENAME TO active_bsid_keyhash_uq;
-- ALTER INDEX public.active_bsid_oldsap_20261221_ingestion_status_ix RENAME TO active_bsid_ingestion_status_ix;
-- ALTER TABLE public.active_bsad_oldsap_20261221 RENAME TO active_bsad;
-- ALTER INDEX public.active_bsad_oldsap_20261221_passportid_uq       RENAME TO active_bsad_passportid_uq;
-- ALTER INDEX public.active_bsad_oldsap_20261221_keyhash_uq          RENAME TO active_bsad_keyhash_uq;
-- ALTER INDEX public.active_bsad_oldsap_20261221_ingestion_status_ix RENAME TO active_bsad_ingestion_status_ix;
-- ALTER TABLE public.active_vbrk_oldsap_20261221 RENAME TO active_vbrk;
-- ALTER INDEX public.active_vbrk_oldsap_20261221_passportid_uq       RENAME TO active_vbrk_passportid_uq;
-- ALTER INDEX public.active_vbrk_oldsap_20261221_keyhash_uq          RENAME TO active_vbrk_keyhash_uq;
-- ALTER INDEX public.active_vbrk_oldsap_20261221_ingestion_status_ix RENAME TO active_vbrk_ingestion_status_ix;
-- ALTER TABLE public.active_vbrp_oldsap_20261221 RENAME TO active_vbrp;
-- ALTER INDEX public.active_vbrp_oldsap_20261221_passportid_uq       RENAME TO active_vbrp_passportid_uq;
-- ALTER INDEX public.active_vbrp_oldsap_20261221_keyhash_uq          RENAME TO active_vbrp_keyhash_uq;
-- ALTER INDEX public.active_vbrp_oldsap_20261221_ingestion_status_ix RENAME TO active_vbrp_ingestion_status_ix;
-- INSERT INTO public.sap_extraction_state SELECT * FROM public.bak_20261221_oldsap_extraction_state;
-- INSERT INTO public.sap_ref_company  SELECT * FROM public.bak_20261221_oldsap_ref_company;
-- INSERT INTO public.sap_ref_customer SELECT * FROM public.bak_20261221_oldsap_ref_customer;
-- COMMIT;
