ALTER TABLE agents_meta ADD COLUMN IF NOT EXISTS recovery_halted_at TIMESTAMPTZ;
ALTER TABLE inbound_messages ADD COLUMN IF NOT EXISTS recovery_held_at TIMESTAMPTZ;
