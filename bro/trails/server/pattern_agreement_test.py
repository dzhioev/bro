from collections.abc import Iterator

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import TupleRow

from bro.trails.model import InvalidRequest
from bro.trails.pattern import Pattern, postgres_pattern_errors
from bro.trails.pattern_test_helper import PATTERN_CASES
from bro.trails.server.postgres_test_helper import (
  PostgresCluster,
  postgres_cluster as postgres_cluster,
)


@pytest.fixture(scope='module')
def database(postgres_cluster: PostgresCluster) -> Iterator[psycopg.Connection[TupleRow]]:
  with psycopg.connect(
    make_conninfo(**postgres_cluster.connection()), autocommit=True
  ) as connection:
    yield connection


@pytest.mark.parametrize(
  ('source', 'ignore_case'), [(source, mode) for source, mode, _, _ in PATTERN_CASES]
)
def test_postgres_agrees_with_python(
  database: psycopg.Connection[TupleRow], source: str, ignore_case: bool
) -> None:
  texts = sorted({text for _, _, matches, misses in PATTERN_CASES for text in (*matches, *misses)})
  pattern = Pattern(source, ignore_case=ignore_case)
  compiled = pattern.compile_python()
  with postgres_pattern_errors():
    rows = database.execute(
      'SELECT body, body ~ %s FROM unnest(%s::text[]) AS inputs(body)',
      (pattern.compile_postgres(), texts),
    ).fetchall()
  assert dict(rows) == {text: compiled.search(text, timeout=2) is not None for text in texts}


def test_postgres_reports_its_compilation_failure(database: psycopg.Connection[TupleRow]) -> None:
  pattern = Pattern(r'(?:a{255}){255}')
  with (
    pytest.raises(InvalidRequest, match='regular expression is too complex'),
    postgres_pattern_errors(),
  ):
    database.execute('SELECT %s ~ %s', ('a', pattern.compile_postgres()))
