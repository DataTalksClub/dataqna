CREATE SCHEMA IF NOT EXISTS dataqna;

CREATE TABLE IF NOT EXISTS dataqna.writer (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    enabled boolean NOT NULL DEFAULT false,
    opened boolean NOT NULL DEFAULT false
);

INSERT INTO dataqna.writer (singleton) VALUES (true) ON CONFLICT DO NOTHING;

-- UTF-8 bytes keep DynamoDB's key ordering and allow all DynamoDB strings.
-- The DynamoDB JSON envelope retains exact N, binary, set and NULL values.
CREATE TABLE IF NOT EXISTS dataqna.items (
    pk bytea NOT NULL,
    sk bytea NOT NULL,
    gsi_pk bytea,
    gsi_sk bytea,
    expires_at numeric,
    item json NOT NULL,
    PRIMARY KEY (pk, sk)
);

CREATE INDEX IF NOT EXISTS items_gsi1
    ON dataqna.items (gsi_pk, gsi_sk, pk, sk)
    WHERE gsi_pk IS NOT NULL AND gsi_sk IS NOT NULL;

CREATE INDEX IF NOT EXISTS items_expiry
    ON dataqna.items (expires_at, pk, sk)
    WHERE expires_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS dataqna.reverse_journal (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    pk bytea NOT NULL,
    sk bytea NOT NULL,
    before_item json,
    after_item json
);

CREATE OR REPLACE FUNCTION dataqna.check_writer() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    -- Compatible locks allow concurrent writers. Closing the fence waits
    -- for their transactions. A stale serializable transaction must retry.
    PERFORM 1 FROM dataqna.writer WHERE singleton AND enabled FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'DataQnA write fence is closed' USING ERRCODE = 'DQ001';
    END IF;
    RETURN NULL;
END;
$$;

CREATE OR REPLACE FUNCTION dataqna.journal_change() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF TG_OP = 'UPDATE' AND (
        NEW.pk IS DISTINCT FROM OLD.pk OR NEW.sk IS DISTINCT FROM OLD.sk
    ) THEN
        RAISE EXCEPTION 'DataQnA item keys are immutable';
    END IF;
    INSERT INTO dataqna.reverse_journal (pk, sk, before_item, after_item)
    VALUES (coalesce(NEW.pk, OLD.pk), coalesce(NEW.sk, OLD.sk), OLD.item, NEW.item);
    RETURN NULL;
END;
$$;

CREATE OR REPLACE TRIGGER check_writer
    BEFORE INSERT OR UPDATE OR DELETE ON dataqna.items
    FOR EACH STATEMENT EXECUTE FUNCTION dataqna.check_writer();

CREATE OR REPLACE TRIGGER journal_change
    AFTER INSERT OR UPDATE OR DELETE ON dataqna.items
    FOR EACH ROW EXECUTE FUNCTION dataqna.journal_change();
