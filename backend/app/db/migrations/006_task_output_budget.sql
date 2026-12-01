-- 006: per-task output ceiling.
--
-- A deliverable and a short status note do not need the same output budget.
-- The value is set by the caller (the objective workflow uses a larger ceiling
-- for planning/repair deliverables) and is passed to the API as max_tokens.
-- NULL means "use the agent profile's default".

ALTER TABLE tasks ADD COLUMN max_output_tokens INTEGER;
