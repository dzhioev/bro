"""Prepare a disposable PostgreSQL for a local dual-store server."""

import json
import os

import psycopg
from psycopg.conninfo import conninfo_to_dict

from bro.trails.transition_schema import CREATE_TRANSITION


def _main() -> None:
  dsn = os.environ['TRAILS_POSTGRES_DSN']
  connection = conninfo_to_dict(dsn)
  if not all(connection.get(name) for name in ('host', 'dbname', 'user')):
    raise ValueError('a local PostgreSQL DSN requires host, dbname, and user')
  with psycopg.connect(dsn) as database:
    for statement in CREATE_TRANSITION:
      database.execute(statement)
  print(
    json.dumps({'backend': 'postgres', 'connection': connection, 'legacy': {'backend': 'local'}})
  )


if __name__ == '__main__':
  _main()
