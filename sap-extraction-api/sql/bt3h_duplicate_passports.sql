-- =====================================================================================
-- Cleanup: duplicate BT3H rows of one SAP line (two passports), org OM0000000002
--
-- Why: until PR #23 (2026-12-31) the watermark read (Z_DT_DELTA_READ) returned BSID / BSAD rows
-- with MANDT '400' and empty dates '', the full read (ZGENERIC_DATA_SRV) with MANDT '' and
-- '0000-00-00'. MANDT and AUGDT are key fields, so one SAP line got two passports and two
-- active_bt3h rows. The full compare then marked the watermark copy REMOVED, but its BT3H row
-- stayed (an open invoice showing twice, or a stale SAP_BSAD_CA row).
--
-- A row is a duplicate when ALL of these hold:
--   * active_bt3h theme SAP_BSID_INV (from active_bsid) or SAP_BSAD_CA (from active_bsad)
--   * its passport's delta row is REMOVED
--   * another delta row of the same SAP line (bukrs, belnr, gjahr, buzei) is not REMOVED
--     and has its own active_bt3h row of the same theme
-- The live twin keeps the document, so no invoice leaves active_bt3h.
--
-- History:
--   2026-12-31  54 rows (SAP_BSID_INV 19, SAP_BSAD_CA 35) -> active_bt3h_dup_bak_20261231
--   ~2027-01-02 run again: the 52 watermark-format rows still live on 2026-12-31 (BSID 11,
--               BSAD 41) become REMOVED after 2 full compares (one a day) and leave new duplicates.
--
-- HOW to run (psql):
--   psql -h <host> -U postgres -d dm00005
--   \i sap-extraction-api/sql/bt3h_duplicate_passports.sql
--   -> read the "check" output at the end, then type  COMMIT;   (or  ROLLBACK;  to undo)
--   In DBeaver: switch to manual commit mode first, run the script, check, then Commit.
--   Step 0 alone is a read-only preview.
--
-- Undo after COMMIT (the NOTICE names the backup table):
--   INSERT INTO public.active_bt3h SELECT * FROM public.active_bt3h_dup_bak_<yyyymmdd>;
-- =====================================================================================

-- The duplicate rows (temporary view, gone when the session ends)
CREATE OR REPLACE TEMP VIEW bt3h_duplicate_rows AS
SELECT h.* FROM public.active_bt3h h
JOIN public.active_bsid d ON d.passportid = h.passportid
WHERE h.orgid = 'OM0000000002' AND h.themename = 'SAP_BSID_INV' AND d.sap_status = 'REMOVED'
  AND EXISTS (SELECT 1 FROM public.active_bsid t
              JOIN public.active_bt3h th ON th.passportid = t.passportid
                                        AND th.themename = h.themename AND th.orgid = h.orgid
              WHERE t.bukrs = d.bukrs AND t.belnr = d.belnr AND t.gjahr = d.gjahr AND t.buzei = d.buzei
                AND t.passportid <> d.passportid AND t.sap_status <> 'REMOVED')
UNION ALL
SELECT h.* FROM public.active_bt3h h
JOIN public.active_bsad d ON d.passportid = h.passportid
WHERE h.orgid = 'OM0000000002' AND h.themename = 'SAP_BSAD_CA' AND d.sap_status = 'REMOVED'
  AND EXISTS (SELECT 1 FROM public.active_bsad t
              JOIN public.active_bt3h th ON th.passportid = t.passportid
                                        AND th.themename = h.themename AND th.orgid = h.orgid
              WHERE t.bukrs = d.bukrs AND t.belnr = d.belnr AND t.gjahr = d.gjahr AND t.buzei = d.buzei
                AND t.passportid <> d.passportid AND t.sap_status <> 'REMOVED');

-- 0. Preview (read-only)
SELECT themename, count(*) FROM bt3h_duplicate_rows GROUP BY themename ORDER BY themename;
SELECT themename, documentid, passportid, settlementstatus, reference2
FROM bt3h_duplicate_rows ORDER BY themename, documentid;

BEGIN;

-- 1. Backup into active_bt3h_dup_bak_<today>, delete exactly those rows, check
DO $$
DECLARE
    bak     text := 'active_bt3h_dup_bak_' || to_char(current_date, 'YYYYMMDD');
    n       bigint;
    gone    bigint;
    left_n  bigint;
    lost    bigint;
BEGIN
    IF to_regclass('public.' || bak) IS NOT NULL THEN
        RAISE EXCEPTION 'Backup table % already exists (already run today?)', bak;
    END IF;
    EXECUTE format('CREATE TABLE public.%I AS SELECT * FROM bt3h_duplicate_rows', bak);
    EXECUTE format('SELECT count(*) FROM public.%I', bak) INTO n;

    -- delete by the active_bt3h primary key + passport
    EXECUTE format($q$
        DELETE FROM public.active_bt3h h USING public.%I b
        WHERE h.orgid = b.orgid AND h.themename = b.themename AND h.passportid = b.passportid
          AND h.documentnumber  IS NOT DISTINCT FROM b.documentnumber
          AND h.sno             IS NOT DISTINCT FROM b.sno
          AND h.transactiontype IS NOT DISTINCT FROM b.transactiontype
          AND h.processcode     IS NOT DISTINCT FROM b.processcode
    $q$, bak);
    GET DIAGNOSTICS gone = ROW_COUNT;
    IF gone <> n THEN
        RAISE EXCEPTION 'Deleted % rows but backed up % - stopping', gone, n;
    END IF;

    -- check: no duplicates left, and every document still has its (twin) active_bt3h row
    SELECT count(*) INTO left_n FROM bt3h_duplicate_rows;
    EXECUTE format($q$
        SELECT count(*) FROM public.%I b
        WHERE NOT EXISTS (SELECT 1 FROM public.active_bt3h h
                          WHERE h.orgid = b.orgid AND h.themename = b.themename AND h.documentid = b.documentid)
    $q$, bak) INTO lost;
    IF lost <> 0 THEN
        RAISE EXCEPTION '% documents would have no active_bt3h row left - stopping', lost;
    END IF;
    RAISE NOTICE 'Backed up and deleted % duplicate rows -> public.% (duplicates left: %, documents lost: %)',
                 n, bak, left_n, lost;
END $$;

-- Read the NOTICE above, then:
-- COMMIT;   or   ROLLBACK;
