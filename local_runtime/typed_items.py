"""DynamoDB JSON conversion for local COPY, application rows and reverse replay."""

import base64
import json
from decimal import Decimal

from boto3.dynamodb.types import Binary, TypeDeserializer, TypeSerializer

_serializer = TypeSerializer()
_deserializer = TypeDeserializer()


def _to_json(attribute):
    kind, value = next(iter(attribute.items()))
    if kind == "B":
        value = base64.b64encode(value).decode("ascii")
    elif kind == "BS":
        value = sorted(base64.b64encode(part).decode("ascii") for part in value)
    elif kind in ("NS", "SS"):
        value = sorted(value)
    elif kind == "L":
        value = [_to_json(part) for part in value]
    elif kind == "M":
        value = {name: _to_json(part) for name, part in value.items()}
    return {kind: value}


def _from_json(attribute):
    if not isinstance(attribute, dict) or len(attribute) != 1:
        raise ValueError("Invalid DynamoDB attribute")
    kind, value = next(iter(attribute.items()))
    if kind == "B":
        if not isinstance(value, str):
            raise ValueError("Invalid DynamoDB binary")
        value = base64.b64decode(value, validate=True)
    elif kind in ("BS", "NS", "SS"):
        if not isinstance(value, list) or not value:
            raise ValueError("Invalid DynamoDB set")
        scalar = kind[0]
        value = [_from_json({scalar: part})[scalar] for part in value]
    elif kind == "L":
        if not isinstance(value, list):
            raise ValueError("Invalid DynamoDB list")
        value = [_from_json(part) for part in value]
    elif kind == "M":
        if not isinstance(value, dict):
            raise ValueError("Invalid DynamoDB map")
        value = {name: _from_json(part) for name, part in value.items()}
    elif kind == "N":
        if not isinstance(value, str) or not Decimal(value).is_finite():
            raise ValueError("Invalid DynamoDB number")
    elif kind == "S":
        if not isinstance(value, str):
            raise ValueError("Invalid DynamoDB string")
    elif kind == "BOOL":
        if type(value) is not bool:
            raise ValueError("Invalid DynamoDB boolean")
    elif kind == "NULL":
        if value is not True:
            raise ValueError("Invalid DynamoDB null")
    else:
        raise ValueError("Unknown DynamoDB attribute type")
    return {kind: value}


def encode(item):
    return {name: _to_json(_serializer.serialize(value)) for name, value in item.items()}


def deserialize_typed(item):
    return {name: _from_json(value) for name, value in item.items()}


def encode_typed(item):
    return {name: _to_json(value) for name, value in item.items()}


def decode(item):
    return {name: _deserializer.deserialize(value)
            for name, value in deserialize_typed(item).items()}


def row(item):
    def key(name, required=False):
        attr = item.get(name)
        if attr is None and not required:
            return None
        if not attr or "S" not in attr or not attr["S"]:
            raise ValueError("Missing or invalid DynamoDB key")
        return attr["S"].encode("utf-8")

    expires = item.get("ttl", {}).get("N")
    return (key("PK", required=True), key("SK", required=True), key("GSI1PK"), key("GSI1SK"),
            Decimal(expires) if expires is not None else None, json.dumps(item))


def _canonical(value):
    """Compare exact DynamoDB values, including numeric set equality."""
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, Decimal):
        return ("number", value)
    if isinstance(value, Binary):
        return ("binary", value.value)
    if isinstance(value, dict):
        return ("map", {name: _canonical(part) for name, part in value.items()})
    if isinstance(value, list):
        return ("list", [_canonical(part) for part in value])
    if isinstance(value, set):
        return ("set", frozenset(_canonical(part) for part in value))
    return ("string", value)


def equal(left, right):
    if left is None or right is None:
        return left is right
    return _canonical(decode(left)) == _canonical(decode(right))
