"""Write a server credential for a local PostgreSQL database."""

import json
import os

from psycopg.conninfo import conninfo_to_dict


def _main() -> None:
  connection = conninfo_to_dict(os.environ['TRAILS_POSTGRES_DSN'])
  if not all(connection.get(name) for name in ('host', 'dbname', 'user')):
    raise ValueError('a local PostgreSQL DSN requires host, dbname, and user')
  print(json.dumps({'backend': 'postgres', 'connection': connection}))


if __name__ == '__main__':
  _main()
