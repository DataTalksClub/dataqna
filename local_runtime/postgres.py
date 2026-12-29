"""PostgreSQL storage for a single DataQnA request transaction."""

from botocore.exceptions import ClientError

from . import typed_items

LIVE = "(expires_at IS NULL OR expires_at > extract(epoch FROM transaction_timestamp()))"
UPSERT = """
    INSERT INTO dataqna.items (pk, sk, gsi_pk, gsi_sk, expires_at, item)
    VALUES (%s, %s, %s, %s, %s, %s)
    ON CONFLICT (pk, sk) DO UPDATE SET
        gsi_pk = excluded.gsi_pk, gsi_sk = excluded.gsi_sk,
        expires_at = excluded.expires_at, item = excluded.item
"""


def _key(key):
    return key["PK"].encode("utf-8"), key["SK"].encode("utf-8")


def _condition_failed():
    raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "DataQnA")


class PostgresTable:
    def __init__(self, conn):
        self.conn = conn

    def get_item(self, *, Key):
        record = self.conn.execute(
            f"SELECT item FROM dataqna.items WHERE pk = %s AND sk = %s AND {LIVE}", _key(Key)
        ).fetchone()
        return {"Item": typed_items.decode(record[0])} if record else {}

    def put_item(self, *, Item, ConditionExpression=None):
        if ConditionExpression is not None:
            if ConditionExpression not in ("attribute_not_exists(PK)", "attribute_not_exists(SK)"):
                raise ValueError("Unsupported insert condition")
            if self.get_item(Key=Item):
                _condition_failed()
        self.conn.execute(UPSERT, typed_items.row(typed_items.encode(Item)))

    def delete_item(self, *, Key, ConditionExpression=None, ExpressionAttributeValues=None):
        if ConditionExpression is not None:
            item = self.get_item(Key=Key).get("Item")
            if ConditionExpression == "attribute_exists(SK)":
                if item is None:
                    _condition_failed()
            elif ConditionExpression in ("invite_id = :dead", "invite_id = :id"):
                marker = ConditionExpression.split()[-1]
                if not item or item.get("invite_id") != ExpressionAttributeValues[marker]:
                    _condition_failed()
            else:
                raise ValueError("Unsupported delete condition")
        self.conn.execute("DELETE FROM dataqna.items WHERE pk = %s AND sk = %s", _key(Key))

    def patch(self, key, fields, remove, add, require):
        item = self.get_item(Key=key).get("Item")
        if item is None and require:
            _condition_failed()
        item = item or dict(key)
        for name in remove:
            item.pop(name, None)
        item.update(fields)
        for name, delta in add.items():
            item[name] = item.get(name, 0) + delta
        self.put_item(Item=item)
        return item

    def items(self, partition, *, prefix, since, index, descending, limit):
        hash_key, range_key = ("gsi_pk", "gsi_sk") if index else ("pk", "sk")
        conditions = [f"{hash_key} = %s", LIVE]
        params = [partition.encode("utf-8")]
        if index:
            conditions.append("gsi_sk IS NOT NULL")
        if prefix is not None:
            prefix_bytes = prefix.encode("utf-8")
            conditions.extend([f"{range_key} >= %s", f"{range_key} < %s"])
            params.extend([prefix_bytes, prefix_bytes + b"\xff"])
        if since is not None:
            conditions.append(f"{range_key} >= %s")
            params.append(since.encode("utf-8"))
        order = "DESC" if descending else "ASC"
        query = f"SELECT item FROM dataqna.items WHERE {' AND '.join(conditions)}"
        ties = f", pk {order}, sk {order}" if index else ""
        query += f" ORDER BY {range_key} {order}{ties}"
        if limit is not None:
            query += " LIMIT %s"
            params.append(limit)
        return [typed_items.decode(item) for (item,) in self.conn.execute(query, params)]

    def delete_room_items(self, room_id):
        pointer = f"COHOSTNAME#{room_id}#".encode()
        self.conn.execute(
            "DELETE FROM dataqna.items WHERE pk = %s OR (pk >= %s AND pk < %s)",
            (f"ROOM#{room_id}".encode(), pointer, pointer + b"\xff"),
        )

    def rate_allow(self, scope, window, expires, limit):
        key = {"PK": f"RATE#{scope}", "SK": str(window)}
        record = self.get_item(Key=key).get("Item", key)
        hits = int(record.get("hits", 0))
        if hits >= limit:
            return False, limit
        self.put_item(Item={**record, "hits": hits + 1, "ttl": expires})
        return True, hits + 1
