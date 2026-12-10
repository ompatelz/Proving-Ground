-- Server-created control agents: their adapter proves a run's role (gold patch / empty submission)
-- because register_agent never accepts these values from API clients.
ALTER TABLE agents DROP CONSTRAINT agents_adapter_check;
ALTER TABLE agents ADD CONSTRAINT agents_adapter_check
    CHECK (adapter IN ('mock', 'naive', 'anvil', 'control_gold', 'control_empty'));
