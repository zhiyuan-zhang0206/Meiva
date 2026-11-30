ALTER TABLE public.agents_meta
    ADD COLUMN write_lease_id uuid,
    ADD COLUMN runtime_activation_version integer;

CREATE FUNCTION clear_invalid_runtime_write_lease() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.write_lease_id := NULL;
    RETURN NEW;
END;
$$;

CREATE TRIGGER agents_meta_clear_invalid_runtime_write_lease
BEFORE UPDATE OF status, machine, runtime_owner, runtime_generation, harness ON agents_meta
FOR EACH ROW
WHEN (
    OLD.write_lease_id IS NOT NULL AND (
        NEW.status = 'terminated' OR NEW.machine IS DISTINCT FROM OLD.machine
        OR NEW.runtime_owner IS DISTINCT FROM OLD.runtime_owner
        OR NEW.runtime_generation IS DISTINCT FROM OLD.runtime_generation
        OR NEW.harness IS DISTINCT FROM OLD.harness
    )
)
EXECUTE FUNCTION clear_invalid_runtime_write_lease();
