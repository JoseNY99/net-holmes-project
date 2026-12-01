-- Agrupa los informes por la carga que los originó.
BEGIN;

ALTER TABLE seizure_reports
  ADD COLUMN IF NOT EXISTS generation_group VARCHAR(64);

-- Primero se deja cada informe histórico en un grupo individual.
UPDATE seizure_reports
SET generation_group = 'legacy-' || id::text
WHERE generation_group IS NULL;

-- Los informes separados por marca conservan copias del mismo parte policial
-- y se crean dentro de la misma ejecución. Esas dos señales permiten recuperar
-- los grupos históricos sin mezclar cargas posteriores del mismo documento.
WITH historical_groups AS (
  SELECT report.id, MIN(sibling.id) AS first_report_id
  FROM seizure_reports report
  JOIN seizure_files document
    ON document.report_id = report.id AND document.kind = 'document'
  JOIN seizure_files sibling_document
    ON sibling_document.kind = 'document'
   AND sibling_document.original_name = document.original_name
   AND sibling_document.size_bytes = document.size_bytes
  JOIN seizure_reports sibling
    ON sibling.id = sibling_document.report_id
   AND ABS(EXTRACT(EPOCH FROM (sibling.created_at - report.created_at))) <= 10
  GROUP BY report.id
)
UPDATE seizure_reports report
SET generation_group = 'legacy-batch-' || historical_groups.first_report_id::text
FROM historical_groups
WHERE report.id = historical_groups.id
  AND report.generation_group LIKE 'legacy-%';

ALTER TABLE seizure_reports
  ALTER COLUMN generation_group SET NOT NULL;

CREATE INDEX IF NOT EXISTS ix_seizure_reports_generation_group
  ON seizure_reports(generation_group);

COMMIT;
