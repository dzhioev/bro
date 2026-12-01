"""DynamoDB row constants, conversion, and errors."""

import decimal
import hashlib
import json
from datetime import UTC, datetime
from functools import cache
from typing import Any, Optional

from bro.base.lulid import lulid
from bro.trails.legacy.store import manifest_name

SPILLOVER_THRESHOLD_BYTES = 50 * 1024
MAX_BODY_BYTES = 10 * 1024 * 1024
# keeps both DynamoDB transaction limits: 51 operations and under 4 MB when every inline body
# is just below the spill threshold.
MAX_TRANSACTION_RECORDS = 50


class BodyTooLarge(Exception):
  pass


@cache
def _serializer():
  from boto3.dynamodb.types import TypeSerializer

  return TypeSerializer()


@cache
def _deserializer():
  from boto3.dynamodb.types import TypeDeserializer

  return TypeDeserializer()


def new_id() -> str:
  return lulid()


def now_iso() -> str:
  return datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def normalise_float(value: Any) -> Any:
  if isinstance(value, float):
    return decimal.Decimal(str(value))
  if isinstance(value, list):
    return [normalise_float(item) for item in value]
  if isinstance(value, dict):
    return {key: normalise_float(item) for key, item in value.items()}
  return value


def ddb(value: Any) -> dict:
  return _serializer().serialize(normalise_float(value))


def ddb_item(item: dict) -> dict:
  return {key: ddb(value) for key, value in item.items()}


def normalise_decimal(value: Any) -> Any:
  if isinstance(value, decimal.Decimal):
    return int(value) if value == value.to_integral_value() else float(value)
  if isinstance(value, list):
    return [normalise_decimal(item) for item in value]
  if isinstance(value, dict):
    return {key: normalise_decimal(item) for key, item in value.items()}
  return value


def from_ddb(value: dict) -> Any:
  return normalise_decimal(_deserializer().deserialize(value))


def from_ddb_item(item: Optional[dict]) -> Optional[dict]:
  if item is None:
    return None
  return {key: from_ddb(value) for key, value in item.items()}


def body_bytes(body: Any) -> bytes:
  if isinstance(body, bytes):
    return body
  if isinstance(body, str):
    return body.encode('utf-8')
  return json.dumps(body, ensure_ascii=False).encode('utf-8')


def sha256_hex(payload: bytes) -> str:
  return hashlib.sha256(payload).hexdigest()


def spillover_key(trail_id: str, step_id: int, payload: bytes) -> str:
  return f'trails/steps/{trail_id}/{step_id}-{sha256_hex(payload)}.json'


def tool_blob_key(sha256: str) -> str:
  return f'trails/tools/{sha256}.json'


def context_key(trail_id: str, stamp: Optional[str] = None) -> str:
  name = 'context' if stamp is None else f'context-{stamp}'
  return f'trails/{trail_id}/{name}.json'


def relink_manifest_key(trail_id: str, timestamp: str) -> str:
  return f'trails/migrations/relink/{manifest_name(trail_id, timestamp)}'


def delete_manifest_key(trail_id: str, timestamp: str) -> str:
  return f'trails/migrations/delete/{manifest_name(trail_id, timestamp)}'
