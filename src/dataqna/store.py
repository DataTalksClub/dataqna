"""DynamoDB access.

One table, one partition per room. Every question and vote for a room lives
under that room's partition key, so a room loads with a single Query and
ranking happens in memory — rooms hold hundreds of questions, not millions.

A participant's votes are keyed ``V#<participant>#<question>`` rather than
``V#<question>#<participant>`` so that "which of these has this person already
voted for" is one range query instead of a scan.
"""

import time
from contextlib import contextmanager
from contextvars import ContextVar

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

from . import config

_table = None
_request_table = ContextVar("dataqna_request_table", default=None)


@contextmanager
def using_table(backend):
    token = _request_table.set(backend)
    try:
        yield
    finally:
        _request_table.reset(token)


def in_transaction():
    return _request_table.get() is not None


def table():
    global _table
    backend = _request_table.get()
    if backend is not None:
        return backend
    if _table is None:
        _table = boto3.resource("dynamodb").Table(config.TABLE_NAME)
    return _table


def now():
    return int(time.time())


def sort_key(timestamp):
    """GSI range keys are strings, so timestamps are zero-padded to sort."""
    return f"{int(timestamp):012d}"


def _room_pk(room_id):
    return f"ROOM#{room_id}"


def _conditional(func, *args, **kwargs):
    """Run a write, returning False instead of raising when its condition fails."""
    try:
        func(*args, **kwargs)
        return True
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False
        raise


def _items(partition, *, prefix=None, since=None, index=False, descending=False, limit=None,
           projection=None):
    backend = _request_table.get()
    if backend is not None:
        return backend.items(partition, prefix=prefix, since=since, index=index,
                             descending=descending, limit=limit)
    partition_key, sort = ("GSI1PK", "GSI1SK") if index else ("PK", "SK")
    condition = Key(partition_key).eq(partition)
    if prefix is not None:
        condition = condition & Key(sort).begins_with(prefix)
    if since is not None:
        condition = condition & Key(sort).gte(since)
    kwargs = {"KeyConditionExpression": condition, "ScanIndexForward": not descending}
    if index:
        kwargs["IndexName"] = "GSI1"
    if projection:
        kwargs["ProjectionExpression"] = projection
    items = []
    while True:
        if limit is not None:
            kwargs["Limit"] = limit - len(items)
        page = table().query(**kwargs)
        items.extend(page["Items"])
        if not page.get("LastEvaluatedKey") or (limit is not None and len(items) >= limit):
            return items
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]


def _patch(key, *, fields=None, remove=(), add=None, require=False):
    fields = fields or {}
    add = add or {}
    backend = _request_table.get()
    if backend is not None:
        return backend.patch(key, fields, remove, add, require)

    names, values, clauses = {}, {}, []
    for operation, operands, separator in (
        ("SET", fields, " = "), ("REMOVE", dict.fromkeys(remove), ""), ("ADD", add, " "),
    ):
        parts = []
        for field, value in operands.items():
            index = len(names)
            name, placeholder = f"#f{index}", f":v{index}"
            names[name] = field
            if operation == "REMOVE":
                parts.append(name)
            else:
                values[placeholder] = value
                parts.append(name + separator + placeholder)
        if parts:
            clauses.append(operation + " " + ", ".join(parts))
    kwargs = {"ConditionExpression": Attr("PK").exists()} if require else {}
    result = table().update_item(
        Key=key,
        UpdateExpression=" ".join(clauses),
        ExpressionAttributeNames=names,
        ExpressionAttributeValues=values or None,
        ReturnValues="ALL_NEW",
        **kwargs,
    )
    return result.get("Attributes")


# --- pointers ---------------------------------------------------------------


def claim_pointer(kind, value, room_id):
    return _conditional(
        table().put_item,
        Item={"PK": f"{kind}#{value}", "SK": "META", "room_id": room_id, "kind": kind},
        ConditionExpression="attribute_not_exists(PK)",
    )


def release_pointer(kind, value):
    table().delete_item(Key={"PK": f"{kind}#{value}", "SK": "META"})


def resolve_pointer(kind, value):
    item = table().get_item(Key={"PK": f"{kind}#{value}", "SK": "META"}).get("Item")
    return item.get("room_id") if item else None


# --- rooms ------------------------------------------------------------------


def put_room(room):
    item = dict(room)
    item["PK"] = _room_pk(room["room_id"])
    item["SK"] = "META"
    item["entity"] = "room"
    item["GSI1PK"] = f"STATE#{room['state']}"
    item["GSI1SK"] = sort_key(room.get("state_changed_at") or room["created_at"])
    if room.get("ttl"):
        item["ttl"] = room["ttl"]
    table().put_item(Item=item)
    return room


def get_room(room_id):
    item = table().get_item(Key={"PK": _room_pk(room_id), "SK": "META"}).get("Item")
    return item if item and item.get("entity") == "room" else None


def resolve_room(identifier):
    """Accept a room id or a slug."""
    if not identifier:
        return None
    room = get_room(identifier)
    if room:
        return room
    room_id = resolve_pointer("SLUG", identifier.lower())
    return get_room(room_id) if room_id else None


def update_room(room_id, fields):
    """A None value removes the attribute rather than storing a null — the
    caller is clearing a field, not blanking it."""
    if not fields:
        return get_room(room_id)
    return _patch(
        {"PK": _room_pk(room_id), "SK": "META"},
        fields={key: value for key, value in fields.items() if value is not None},
        remove=[key for key, value in fields.items() if value is None],
        require=True,
    )


def delete_room(room):
    """Remove a room and everything under its partition."""
    room_id = room["room_id"]
    backend = _request_table.get()
    if backend is not None:
        backend.delete_room_items(room_id)
        if room.get("slug"):
            release_pointer("SLUG", room["slug"])
        return
    items = _items(_room_pk(room_id))
    with table().batch_writer() as batch:
        for item in items:
            batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
        # Link-name pointers are deliberately keyed outside the room's
        # partition, so the purge above does not reach them. Nothing can ever
        # claim them again — the room id is never reused — so they leave with
        # the room rather than sit held forever.
        kwargs = {}
        while True:
            page = table().scan(
                FilterExpression=Attr("PK").begins_with(f"COHOSTNAME#{room_id}#"),
                ProjectionExpression="PK, SK",
                **kwargs,
            )
            for item in page["Items"]:
                batch.delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
            if not page.get("LastEvaluatedKey"):
                break
            kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    if room.get("slug"):
        release_pointer("SLUG", room["slug"])


def rooms_for_user(email):
    grants = _items(f"USER#{email.lower()}", index=True)
    rooms = []
    for grant in grants:
        room = get_room(grant["room_id"])
        if room:
            rooms.append(room)
    return rooms


def rooms_by_state(state, limit=25, since=None):
    """Rooms in a state, newest first. `since` is an epoch cutoff on the
    moment the room entered that state — which is what "closed this week"
    means."""
    return _items(f"STATE#{state}", index=True, descending=True, limit=limit,
                  since=sort_key(since) if since is not None else None)


def bump_counter(room_id, field, delta):
    _patch({"PK": _room_pk(room_id), "SK": "META"}, add={field: delta})


# --- admin grants -----------------------------------------------------------


def add_admin(room_id, email, role="owner"):
    """Records who owns or administers a room. Also powers "your sessions"."""
    email = email.lower()
    table().put_item(
        Item={
            "PK": _room_pk(room_id),
            "SK": f"ADMIN#{email}",
            "entity": "admin",
            "room_id": room_id,
            "email": email,
            "role": role,
            "GSI1PK": f"USER#{email}",
            "GSI1SK": _room_pk(room_id),
            "created_at": now(),
        }
    )


def get_admin(room_id, email):
    if not email:
        return None
    item = table().get_item(Key={"PK": _room_pk(room_id), "SK": f"ADMIN#{email.lower()}"}).get("Item")
    return item if item and item.get("entity") == "admin" else None


def list_admins(room_id):
    items = _items(_room_pk(room_id), prefix="ADMIN#")
    return sorted(items, key=lambda item: item.get("email", ""))


def remove_admin(room_id, email):
    return _conditional(
        table().delete_item,
        Key={"PK": _room_pk(room_id), "SK": f"ADMIN#{email.lower()}"},
        ConditionExpression="attribute_exists(SK)",
    )


def is_admin(room_id, email):
    if not email:
        return False
    email = email.lower()
    if email in config.ROOT_ADMINS:
        return True
    item = table().get_item(Key={"PK": _room_pk(room_id), "SK": f"ADMIN#{email}"}).get("Item")
    return item is not None


# --- questions --------------------------------------------------------------


def put_question(question):
    item = dict(question)
    item["PK"] = _room_pk(question["room_id"])
    item["SK"] = f"Q#{question['question_id']}"
    item["entity"] = "question"
    if question.get("ttl"):
        item["ttl"] = question["ttl"]
    table().put_item(Item=item)
    return question


def get_question(room_id, question_id):
    item = table().get_item(Key={"PK": _room_pk(room_id), "SK": f"Q#{question_id}"}).get("Item")
    return item if item and item.get("entity") == "question" else None


def list_questions(room_id):
    return _items(_room_pk(room_id), prefix="Q#")


def update_question(room_id, question_id, fields):
    return _patch({"PK": _room_pk(room_id), "SK": f"Q#{question_id}"}, fields=fields, require=True)


def delete_question(room_id, question_id):
    table().delete_item(Key={"PK": _room_pk(room_id), "SK": f"Q#{question_id}"})


# --- votes ------------------------------------------------------------------


def add_vote(room_id, question_id, participant, ttl=None):
    """Record a vote, returning False when this participant already voted."""
    item = {
        "PK": _room_pk(room_id),
        "SK": f"V#{participant}#{question_id}",
        "entity": "vote",
        "question_id": question_id,
        "created_at": now(),
    }
    if ttl:
        item["ttl"] = ttl
    if not _conditional(table().put_item, Item=item, ConditionExpression="attribute_not_exists(SK)"):
        return False
    _patch({"PK": _room_pk(room_id), "SK": f"Q#{question_id}"}, add={"score": 1})
    return True


def remove_vote(room_id, question_id, participant):
    removed = _conditional(
        table().delete_item,
        Key={"PK": _room_pk(room_id), "SK": f"V#{participant}#{question_id}"},
        ConditionExpression="attribute_exists(SK)",
    )
    if not removed:
        return False
    _patch({"PK": _room_pk(room_id), "SK": f"Q#{question_id}"}, add={"score": -1})
    return True


def votes_for_participant(room_id, participant):
    if not participant:
        return set()
    items = _items(_room_pk(room_id), prefix=f"V#{participant}#", projection="question_id")
    return {item["question_id"] for item in items}


# --- co-host invites --------------------------------------------------------

# An invite is two halves. The `name` sits in the URL and is not a secret — it
# only says which invite you mean. The `passcode` is the secret, and is what
# actually grants access. Splitting them means a link forwarded to the wrong
# chat, or pasted into a public channel, is not enough on its own.
#
# Both are stored in the clear under the room partition, because a host has to
# read them back and say them out loud, and both are only ever returned through
# admin-authorized endpoints. The lookup pointer is keyed on the name, which is
# not secret, so nothing sensitive sits outside the room's partition.


def normalize_cohost_code(value):
    return "".join(str(value or "").split()).replace("-", "").upper()


def normalize_cohost_name(value):
    return "".join(str(value or "").strip().lower().split())


def _cohost_name_pk(room_id, name):
    """Scoped to the room, so a name only has to be free within its session."""
    return f"COHOSTNAME#{room_id}#{normalize_cohost_name(name)}"


def create_cohost_invite(invite):
    """Write an invite and the pointer that reserves its name.

    The two live in different partitions, so they cannot be one write — and
    the order they go in decides what a failure in between can leave behind.
    The invite goes first: if the pointer never lands, the residue is a row
    the panel lists and the host can revoke, with the name still free. The
    pointer — the claim — goes last, so a pointer can never name an invite
    that was never written. That ghost is what held sma/ivan's name while
    answering every re-creation with 'already taken'.
    """
    room_id = invite["room_id"]
    key = {"PK": _cohost_name_pk(room_id, invite["name"]), "SK": "META"}
    held = table().get_item(Key=key).get("Item")
    if held and get_cohost_invite(room_id, held.get("invite_id")):
        return False
    if held:
        # A pointer is a claim only while the invite it names still exists.
        # Rows stranded by the old two-step writes — or deleted from outside
        # this code — must not hold the name forever. Release it conditionally
        # on it still naming the dead invite, so a claim that just rewrote it
        # is not dropped underneath anyone.
        if not _conditional(
            table().delete_item,
            Key=key,
            ConditionExpression="invite_id = :dead",
            ExpressionAttributeValues={":dead": held["invite_id"]},
        ):
            return False

    item = dict(invite)
    item["PK"] = _room_pk(room_id)
    item["SK"] = f"COHOST#{invite['invite_id']}"
    item["entity"] = "cohost_invite"
    table().put_item(Item=item)
    if not _conditional(
        table().put_item,
        Item={
            "PK": key["PK"],
            "SK": "META",
            "entity": "cohost_pointer",
            "room_id": room_id,
            "invite_id": invite["invite_id"],
        },
        ConditionExpression="attribute_not_exists(PK)",
    ):
        # A live invite claimed the name between our check and our write.
        # Take the invite back out, so the refusal leaves nothing behind.
        table().delete_item(Key={"PK": item["PK"], "SK": item["SK"]})
        return False
    return True


def list_cohost_invites(room_id):
    items = _items(_room_pk(room_id), prefix="COHOST#")
    return sorted(items, key=lambda item: item.get("created_at", 0), reverse=True)


def get_cohost_invite(room_id, invite_id):
    item = table().get_item(
        Key={"PK": _room_pk(room_id), "SK": f"COHOST#{invite_id}"}
    ).get("Item")
    return item if item and item.get("entity") == "cohost_invite" else None


def revoke_cohost_invite(room_id, invite_id):
    invite = get_cohost_invite(room_id, invite_id)
    if not invite:
        return False
    # The claim goes first: a revoke interrupted between its two deletes then
    # leaves an invite the panel still lists and a name already free, and
    # revoking again finishes it. The other order is what leaves a name held
    # by a ghost after its invite is gone. The release is conditional on the
    # pointer naming this invite, so one room's revoke cannot free another's.
    _conditional(
        table().delete_item,
        Key={"PK": _cohost_name_pk(room_id, invite["name"]), "SK": "META"},
        ConditionExpression="invite_id = :id",
        ExpressionAttributeValues={":id": invite_id},
    )
    table().delete_item(Key={"PK": _room_pk(room_id), "SK": f"COHOST#{invite_id}"})
    return True


def resolve_cohost_name(room_id, name):
    """Find a room's invite by its link name. Says nothing about the passcode."""
    normalized = normalize_cohost_name(name)
    if not normalized:
        return None
    pointer = table().get_item(
        Key={"PK": _cohost_name_pk(room_id, normalized), "SK": "META"}
    ).get("Item")
    if not pointer or pointer.get("entity") != "cohost_pointer":
        return None
    return get_cohost_invite(pointer["room_id"], pointer["invite_id"])


# --- api keys ---------------------------------------------------------------


def put_api_key(record):
    item = dict(record)
    item["PK"] = f"KEY#{record['key_hash']}"
    item["SK"] = "META"
    item["entity"] = "api_key"
    item["GSI1PK"] = f"USER#{record['email']}"
    item["GSI1SK"] = f"KEY#{record['key_id']}"
    table().put_item(Item=item)
    return record


def get_api_key(key_hash):
    item = table().get_item(Key={"PK": f"KEY#{key_hash}", "SK": "META"}).get("Item")
    return item if item and item.get("entity") == "api_key" else None


def list_api_keys(email):
    items = _items(f"USER#{email.lower()}", prefix="KEY#", index=True)
    return sorted(items, key=lambda item: item.get("created_at", 0), reverse=True)


def delete_api_key(key_hash):
    table().delete_item(Key={"PK": f"KEY#{key_hash}", "SK": "META"})


def touch_api_key(key_hash):
    _patch({"PK": f"KEY#{key_hash}", "SK": "META"}, fields={"last_used_at": now()})


# --- rate limiting ----------------------------------------------------------


def rate_allow(scope, window_seconds, limit):
    """Fixed-window counter. Returns False once the window's limit is spent."""
    window = now() // window_seconds
    backend = _request_table.get()
    if backend is not None:
        return backend.rate_allow(scope, window, (window + 2) * window_seconds, limit)
    try:
        result = table().update_item(
            Key={"PK": f"RATE#{scope}", "SK": str(window)},
            UpdateExpression="ADD hits :one SET #ttl = :ttl",
            ExpressionAttributeNames={"#ttl": "ttl"},
            ExpressionAttributeValues={
                ":one": 1,
                ":ttl": (window + 2) * window_seconds,
                ":limit": limit,
            },
            ConditionExpression="attribute_not_exists(hits) OR hits < :limit",
            ReturnValues="UPDATED_NEW",
        )
        return True, int(result["Attributes"]["hits"])
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return False, limit
        raise


# --- idempotency ------------------------------------------------------------


def claim_idempotency(email, key, room_id, ttl_seconds=86400):
    scope = _idempotency_pk(email, key)
    if _conditional(
        table().put_item,
        Item={
            "PK": scope,
            "SK": "META",
            "entity": "idempotency",
            "room_id": room_id,
            "ttl": now() + ttl_seconds,
        },
        ConditionExpression="attribute_not_exists(PK)",
    ):
        return None
    existing = table().get_item(Key={"PK": scope, "SK": "META"}).get("Item")
    return existing.get("room_id") if existing else None


def _idempotency_pk(email, key):
    return f"IDEM#{email.lower()}#{key}"


def complete_idempotency(email, key, room_id):
    _patch({"PK": _idempotency_pk(email, key), "SK": "META"}, fields={"room_id": room_id})
