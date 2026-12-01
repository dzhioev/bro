"""Provision the legacy tables and spill bucket in emulated AWS."""

from contextlib import contextmanager

import boto3
from moto import mock_aws

from bro.trails.server import dynamo as dynamo_store

TRAILS_TABLE = 'headers'
STEPS_TABLE = 'steps'
BUCKET = 'bucket'
_REGION = 'eu-west-1'


def _attribute_type(attribute: dynamo_store.DynamoAttribute) -> str:
  return {'string': 'S', 'number': 'N'}[attribute.type]


def _key_schema(
  partition_key: dynamo_store.DynamoAttribute,
  sort_key: dynamo_store.DynamoAttribute | None,
) -> list[dict]:
  keys = [{'AttributeName': partition_key.name, 'KeyType': 'HASH'}]
  if sort_key is not None:
    keys.append({'AttributeName': sort_key.name, 'KeyType': 'RANGE'})
  return keys


def _create_table(dynamo, name: str, schema: dynamo_store.DynamoTable) -> None:
  attributes = {
    attribute.name: attribute
    for index in schema.indexes
    for attribute in (index.partition_key, index.sort_key)
    if attribute is not None
  }
  attributes[schema.partition_key.name] = schema.partition_key
  if schema.sort_key is not None:
    attributes[schema.sort_key.name] = schema.sort_key
  dynamo.create_table(
    TableName=name,
    KeySchema=_key_schema(schema.partition_key, schema.sort_key),
    AttributeDefinitions=[
      {'AttributeName': attribute.name, 'AttributeType': _attribute_type(attribute)}
      for attribute in attributes.values()
    ],
    GlobalSecondaryIndexes=[
      {
        'IndexName': index.name,
        'KeySchema': _key_schema(index.partition_key, index.sort_key),
        'Projection': {'ProjectionType': index.projection.upper()},
      }
      for index in schema.indexes
    ],
    BillingMode='PAY_PER_REQUEST',
  )


def _create_tables(dynamo) -> None:
  _create_table(dynamo, TRAILS_TABLE, dynamo_store.TRAILS_TABLE)
  _create_table(dynamo, STEPS_TABLE, dynamo_store.STEPS_TABLE)


@contextmanager
def emulated_dynamo():
  with mock_aws():
    session = boto3.Session(region_name=_REGION)
    dynamo = session.client('dynamodb')
    s3 = session.client('s3')
    _create_tables(dynamo)
    s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={'LocationConstraint': _REGION})
    store = dynamo_store.DynamoStore(
      dynamo=dynamo,
      s3=s3,
      trails_table=TRAILS_TABLE,
      steps_table=STEPS_TABLE,
      bucket=BUCKET,
      uuid_index=dynamo_store.UUID_INDEX,
    )
    with store:
      yield store, dynamo, s3, session
