-- One-time repair of taxonomy merge aliases (pornstars / studios / categories).
--
-- 1. Chains: an alias merged into a term that was itself merged later still
--    pointed at the intermediate tombstone. Re-point it at the live root.
-- 2. Resurrected aliases: rows with merged_into_id that are active again but
--    carry no videos are turned back into tombstones of their primary.
-- Aliases whose chain ends at a plainly deleted term are only reported.
--
-- Usage: psql "$PROMKING_DATABASE_URL" -v apply=0 -f fix_merge_alias_links.sql
--        (apply=0 reports and rolls back, apply=1 commits)

\set ON_ERROR_STOP 1
\if :{?apply}
\else
  \set apply 0
\endif

BEGIN;

CREATE TEMP TABLE merge_fix_log (tbl text, action text, id int, name text, old_target int, new_target int) ON COMMIT DROP;

DO $$
DECLARE
  t text;
  jt text;
  col text;
BEGIN
  FOR t, jt, col IN VALUES ('pornstars','video_pornstars','pornstar_id'),
                           ('studios','video_studios','studio_id'),
                           ('categories','video_categories','category_id')
  LOOP
    -- 1. Flatten chains to the first live term reached by following merged_into_id.
    EXECUTE format($q$
      WITH RECURSIVE walk AS (
        SELECT a.id AS alias_id, a.merged_into_id AS cur, 1 AS depth, ARRAY[a.id] AS seen
          FROM %1$I a WHERE a.merged_into_id IS NOT NULL AND a.deleted_at IS NOT NULL
        UNION ALL
        SELECT w.alias_id, n.merged_into_id, w.depth + 1, w.seen || n.id
          FROM walk w JOIN %1$I n ON n.id = w.cur
         WHERE n.deleted_at IS NOT NULL AND n.merged_into_id IS NOT NULL
           AND NOT n.id = ANY(w.seen) AND w.depth < 20
      ), roots AS (
        SELECT DISTINCT ON (w.alias_id) w.alias_id, w.cur AS root
          FROM walk w JOIN %1$I r ON r.id = w.cur
         WHERE r.deleted_at IS NULL
         ORDER BY w.alias_id, w.depth
      ), upd AS (
        UPDATE %1$I a SET merged_into_id = roots.root
          FROM roots
         WHERE a.id = roots.alias_id AND a.merged_into_id <> roots.root
        RETURNING a.id, a.name, roots.root
      )
      INSERT INTO merge_fix_log
      SELECT %1$L, 'repointed', upd.id, upd.name, o.merged_into_id, upd.root
        FROM upd JOIN %1$I o ON o.id = upd.id  -- o sees the pre-update snapshot
    $q$, t);

    -- 2. Re-tombstone active rows that still claim a merge into a live term and have no videos.
    EXECUTE format($q$
      WITH upd AS (
        UPDATE %1$I a SET deleted_at = now()
          FROM %1$I p
         WHERE p.id = a.merged_into_id AND p.deleted_at IS NULL
           AND a.deleted_at IS NULL AND a.merged_into_id IS NOT NULL
           AND NOT EXISTS (SELECT 1 FROM %2$I j WHERE j.%3$I = a.id)
        RETURNING a.id, a.name, a.merged_into_id
      )
      INSERT INTO merge_fix_log SELECT %1$L, 're-tombstoned', id, name, merged_into_id, merged_into_id FROM upd
    $q$, t, jt, col);

    -- Report: active rows with a merge that still have videos (not touched).
    EXECUTE format($q$
      INSERT INTO merge_fix_log
      SELECT %1$L, 'SKIPPED active alias with videos', a.id, a.name, a.merged_into_id, NULL
        FROM %1$I a WHERE a.deleted_at IS NULL AND a.merged_into_id IS NOT NULL
    $q$, t);

    -- Report: aliases whose target is a deleted term with no further merge (dead end).
    EXECUTE format($q$
      INSERT INTO merge_fix_log
      SELECT %1$L, 'REPORT target deleted (no live root)', a.id, a.name, a.merged_into_id, NULL
        FROM %1$I a JOIN %1$I p ON p.id = a.merged_into_id
       WHERE p.deleted_at IS NOT NULL
    $q$, t);
  END LOOP;
END $$;

SELECT tbl, action, count(*) FROM merge_fix_log GROUP BY 1, 2 ORDER BY 1, 2;
SELECT * FROM merge_fix_log ORDER BY tbl, action, id;

\if :apply
  COMMIT;
  \echo 'APPLIED'
\else
  ROLLBACK;
  \echo 'DRY RUN - rolled back'
\endif
