-- Actual provider usage above a call's reservation is recorded, never silently clamped.
ALTER TABLE proxy_calls ADD COLUMN overspend_micro bigint NOT NULL DEFAULT 0;
ALTER TABLE trial_budgets ADD COLUMN overspend_micro bigint NOT NULL DEFAULT 0;
