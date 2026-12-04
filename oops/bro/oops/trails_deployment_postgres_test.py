import json
import os
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from bro.oops.postgres_bootstrap import bootstrap_statements
from bro.trails.server.loopback_test_helper import ALL_PERMISSIONS, TOKENS, serve
from bro.trails.server.postgres import PostgresStore
from bro.trails.server.postgres_test_helper import (
  cluster,
  postgres_cluster as postgres_cluster,
  postgres_database as postgres_database,
)
from bro.trails.server.server import create_app
from oops.trails.server.verify_routes import verify


def test_image_route_cases_against_postgres_without_transition_tables(postgres_database):
  server_directory = Path(__file__).resolve().parents[2] / 'trails/server'
  result = subprocess.run(
    [sys.executable, str(server_directory / 'local_store_config.py')],
    env={**os.environ, 'TRAILS_POSTGRES_DSN': make_conninfo(**postgres_database)},
    capture_output=True,
    check=True,
  )
  config = json.loads(result.stdout)
  assert 'legacy' not in config
  app = create_app(None, TOKENS, v2_store=PostgresStore.from_config(config))
  with serve(app) as base_url:
    verify(base_url, ALL_PERMISSIONS, server_directory / 'image_cases.json')


def test_bootstrap_leaves_the_master_password_login_available():
  master_role = 'test_master'
  server_role = 'trails_server'
  password = 'test-password'
  create, grant_iam, grant_schema = bootstrap_statements(server_role)

  rules = ('local all +rds_iam reject', f'local all {master_role} scram-sha-256')
  with cluster(auth_rules=rules) as running:
    connection = running.connection()
    master = make_conninfo(**{**connection, 'user': master_role, 'password': password})
    with psycopg.connect(make_conninfo(**connection), autocommit=True) as superuser:
      superuser.execute('CREATE ROLE rds_iam')
      superuser.execute(
        sql.SQL('CREATE ROLE {} LOGIN CREATEROLE PASSWORD {}').format(
          sql.Identifier(master_role), sql.Literal(password)
        )
      )
      superuser.execute(
        sql.SQL('GRANT CREATE ON SCHEMA public TO {} WITH GRANT OPTION').format(
          sql.Identifier(master_role)
        )
      )
      with pytest.raises(psycopg.OperationalError, match='password authentication failed'):
        psycopg.connect(make_conninfo(master, password='wrong')).close()

      for _ in range(2):
        with psycopg.connect(master, autocommit=True) as creator:
          creator.execute(create.encode())
          # Stock PostgreSQL ties grant authority to membership in the rejected group.
          superuser.execute(grant_iam.encode())
          creator.execute(grant_schema.encode())

        with psycopg.connect(master) as admitted:
          assert admitted.execute('SELECT current_user').fetchone() == (master_role,)
          assert admitted.execute(
            "SELECT has_schema_privilege(%s, 'public', 'CREATE')", (server_role,)
          ).fetchone() == (True,)
        with pytest.raises(psycopg.OperationalError, match='pg_hba.conf rejects connection'):
          psycopg.connect(make_conninfo(**{**connection, 'user': server_role})).close()
