"""Transactional schema revisions with a server compatibility floor."""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, LiteralString, cast

from psycopg import Connection, sql
from psycopg.rows import tuple_row

SCHEMA_DIRECTORY = Path(__file__).with_name('schema')
_LEDGER_LOCK = int.from_bytes(b'brotrail', 'big')


@dataclass(frozen=True)
class Revision:
  number: int
  floor: int
  statements: str


def read_revisions(directory: Path) -> tuple[Revision, ...]:
  revisions = []
  previous_floor = 0
  for number, path in enumerate(sorted(directory.glob('*.sql')), 1):
    first, separator, statements = path.read_text(encoding='utf-8').partition('\n')
    floor = re.fullmatch(r'-- floor: ([0-9]+)', first)
    if (
      not re.fullmatch(rf'{number:04d}_[a-z0-9_]+\.sql', path.name)
      or not separator
      or not statements.strip()
      or floor is None
      or not previous_floor <= int(floor[1]) <= number
    ):
      raise ValueError(f'invalid schema revision: {path.name}')
    previous_floor = int(floor[1])
    revisions.append(Revision(number, previous_floor, statements))
  if not revisions:
    raise ValueError(f'no schema revisions in {directory}')
  return tuple(revisions)


def apply_revisions(connection: Connection[Any], revisions: tuple[Revision, ...]) -> None:
  latest = revisions[-1].number
  with connection.cursor(row_factory=tuple_row) as cursor:
    cursor.execute('SELECT pg_advisory_xact_lock(%s)', (_LEDGER_LOCK,))
    cursor.execute("""
      CREATE TABLE IF NOT EXISTS schema_revisions (
        revision integer PRIMARY KEY,
        floor integer NOT NULL,
        applied_at timestamptz NOT NULL
      )
    """)
    current = cursor.execute(
      'SELECT revision, floor FROM schema_revisions ORDER BY revision DESC LIMIT 1'
    ).fetchone()
    revision, floor = (0, 0) if current is None else current
    if revision > latest and floor > latest:
      raise ValueError(
        f'server schema revision {latest} cannot use database revision {revision} with floor {floor}'
      )
    for change in revisions[revision:]:
      cursor.execute(sql.SQL(cast(LiteralString, change.statements)))
      cursor.execute(
        'INSERT INTO schema_revisions (revision, floor, applied_at) VALUES (%s, %s, clock_timestamp())',
        (change.number, change.floor),
      )
