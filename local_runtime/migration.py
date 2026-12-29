"""Offline baseline and rollback tools. The caller owns both write fences."""

import json
from pathlib import Path

from . import typed_items

SCHEMA = Path(__file__).with_name("schema.sql")


def install(conn):
    with conn.transaction():
        conn.execute(SCHEMA.read_text())


def set_writer(conn, enabled):
    with conn.transaction():
        conn.execute(
            "UPDATE dataqna.writer SET enabled = %s, opened = opened OR %s WHERE singleton",
            (enabled, enabled),
        )
        return conn.execute("SELECT coalesce(max(seq), 0) FROM dataqna.reverse_journal").fetchone()[0]


def _strict_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field in DynamoDB export")
    return result


def _stage_snapshot(conn, lines):
    conn.execute("""
        CREATE TEMP TABLE dataqna_baseline (
            LIKE dataqna.items INCLUDING INDEXES
        ) ON COMMIT DROP
    """)
    count = 0
    with conn.cursor().copy("COPY dataqna_baseline FROM STDIN") as copy:
        for line in lines:
            if not line.strip():
                continue
            item = json.loads(line, object_pairs_hook=_strict_object)["Item"]
            typed_items.decode(item)  # Validate even attributes not used by projections.
            copy.write_row(typed_items.row(item))
            count += 1
    return count


def import_baseline(conn, lines):
    """Replace the unopened baseline with a complete DynamoDB JSON snapshot."""
    with conn.transaction():
        enabled, opened = conn.execute(
            "SELECT enabled, opened FROM dataqna.writer WHERE singleton FOR UPDATE"
        ).fetchone()
        if enabled or opened:
            raise RuntimeError("Baseline COPY requires a database whose writer has never opened")

        count = _stage_snapshot(conn, lines)
        # Owner-only table DDL takes an exclusive table lock. The transaction
        # restores triggers and the old baseline together if replacement fails.
        conn.execute("ALTER TABLE dataqna.items DISABLE TRIGGER USER")
        conn.execute("DELETE FROM dataqna.items")
        conn.execute("INSERT INTO dataqna.items SELECT * FROM dataqna_baseline")
        conn.execute("ALTER TABLE dataqna.items ENABLE TRIGGER USER")
        return count


def verify_baseline(conn, lines):
    """Compare every physical key and value with the fenced source snapshot."""
    with conn.transaction():
        enabled = conn.execute(
            "SELECT enabled FROM dataqna.writer WHERE singleton FOR SHARE"
        ).fetchone()[0]
        if enabled:
            raise RuntimeError("Close the PostgreSQL writer before verifying the snapshot")
        count = _stage_snapshot(conn, lines)
        with conn.cursor(name="dataqna_baseline_verification") as results:
            results.execute("""
                SELECT source.item, dest.item,
                       (source.gsi_pk, source.gsi_sk, source.expires_at) IS DISTINCT FROM
                       (dest.gsi_pk, dest.gsi_sk, dest.expires_at) AS projection_differs
                FROM dataqna_baseline AS source FULL JOIN dataqna.items AS dest USING (pk, sk)
                WHERE (source.item::text, source.gsi_pk, source.gsi_sk, source.expires_at)
                    IS DISTINCT FROM
                      (dest.item::text, dest.gsi_pk, dest.gsi_sk, dest.expires_at)
            """)
            for source, dest, projection_differs in results:
                if projection_differs or not typed_items.equal(source, dest):
                    raise ReplayConflict("Snapshot differs in keys or attribute values")
        return count


def purge_expired(conn, limit=500):
    if limit <= 0:
        raise ValueError("TTL batch size must be positive")
    with conn.transaction():
        return conn.execute("""
            WITH expired AS (
                SELECT pk, sk FROM dataqna.items
                WHERE expires_at <= extract(epoch FROM transaction_timestamp())
                ORDER BY expires_at, pk, sk LIMIT %s FOR UPDATE SKIP LOCKED
            )
            DELETE FROM dataqna.items AS item USING expired
            WHERE item.pk = expired.pk AND item.sk = expired.sk
        """, (limit,)).rowcount


def rollback_plan(conn, watermark):
    """Collapse all committed changes up to the exact closed-fence watermark."""
    with conn.transaction():
        enabled = conn.execute(
            "SELECT enabled FROM dataqna.writer WHERE singleton FOR SHARE"
        ).fetchone()[0]
        if enabled:
            raise RuntimeError("Close the PostgreSQL writer before preparing reverse replay")
        last = conn.execute("SELECT coalesce(max(seq), 0) FROM dataqna.reverse_journal").fetchone()[0]
        if watermark != last:
            raise RuntimeError("Rollback watermark does not match the closed fence")
        return conn.execute("""
            WITH originals AS (
                SELECT DISTINCT ON (pk, sk) pk, sk, before_item
                FROM dataqna.reverse_journal ORDER BY pk, sk, seq
            ), finals AS (
                SELECT DISTINCT ON (pk, sk) pk, sk, after_item
                FROM dataqna.reverse_journal ORDER BY pk, sk, seq DESC
            )
            SELECT pk, sk, before_item, after_item
            FROM originals JOIN finals USING (pk, sk) ORDER BY pk, sk
        """).fetchall()


class ReplayConflict(RuntimeError):
    pass


def reverse_replay(conn, watermark, dynamodb, table_name):
    """Apply final images to a fenced source using a caller-supplied DynamoDB client.

    The source app must remain fenced throughout this call and verification.
    On a partial network failure rerun with the same watermark. Keys already
    at their final images are skipped, and divergent keys abort preflight.
    """
    def read(key):
        item = dynamodb.get_item(TableName=table_name, Key=key, ConsistentRead=True).get("Item")
        return typed_items.encode_typed(item) if item else None

    with conn.transaction():
        changes = rollback_plan(conn, watermark)
        pending = []
        for pk, sk, before, after in changes:
            key = {"PK": {"S": pk.decode()}, "SK": {"S": sk.decode()}}
            current = read(key)
            if typed_items.equal(current, after):
                continue
            if not typed_items.equal(current, before):
                raise ReplayConflict("Source row differs from both rollback images")
            pending.append((key, before, after))
        for key, before, after in pending:
            # Consistent reads bound races with source-side TTL. The old app
            # writer fence is still mandatory for the whole replay.
            if not typed_items.equal(read(key), before):
                raise ReplayConflict("Source changed during reverse replay")
            if after is None:
                dynamodb.delete_item(TableName=table_name, Key=key)
            else:
                dynamodb.put_item(TableName=table_name, Item=typed_items.deserialize_typed(after))
        for pk, sk, _, after in changes:
            key = {"PK": {"S": pk.decode()}, "SK": {"S": sk.decode()}}
            if not typed_items.equal(read(key), after):
                raise ReplayConflict("Source failed reverse replay verification")
        return len(pending)
