-- 007: artifact role for a task.
--
-- A plan can declare that a task produces the canonical requirements document,
-- the QA checklist, or the traceability matrix. The orchestrator uses these
-- roles to enforce the dependency order and to validate consistency
-- deterministically before any paid review.

ALTER TABLE tasks ADD COLUMN artifact TEXT;
