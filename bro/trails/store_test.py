from itertools import combinations
from pathlib import Path
from typing import Any

import pytest

from bro.trails.store import InvalidRequest, build_store, describe_store, same_store

LOCAL = {'backend': 'local'}
SERVICE = {'base_url': 'https://trails.example', 'token': 'reader'}


def _postgres(**connection: str | int) -> dict[str, Any]:
  return {
    'backend': 'postgres',
    'connection': {'host': 'db.example', 'dbname': 'trails', 'user': 'reader', **connection},
  }


@pytest.mark.parametrize(('first', 'second'), list(combinations((LOCAL, SERVICE, _postgres()), 2)))
def test_different_backends_are_different_stores(first, second, tmp_path: Path) -> None:
  assert not same_store(first, second, first_local_root=tmp_path, second_local_root=tmp_path)


def test_local_store_depends_on_the_supplied_root(tmp_path: Path) -> None:
  assert same_store(LOCAL, LOCAL, first_local_root=tmp_path, second_local_root=tmp_path)
  assert not same_store(
    LOCAL, LOCAL, first_local_root=tmp_path, second_local_root=tmp_path / 'other'
  )
  assert describe_store(LOCAL, local_root=tmp_path) == f'the local store at {tmp_path}'


@pytest.mark.parametrize('suffix', ['', 'not-created'])
def test_local_store_recognizes_a_root_through_a_symlink(tmp_path: Path, suffix: str) -> None:
  root = tmp_path / 'root'
  root.mkdir()
  alias = tmp_path / 'alias'
  alias.symlink_to(root, target_is_directory=True)
  assert same_store(LOCAL, LOCAL, first_local_root=root / suffix, second_local_root=alias / suffix)


@pytest.mark.parametrize(
  'url',
  ['https://trails.example?token=private-value', 'https://user:private-value@trails.example'],
)
def test_service_url_refusals_do_not_echo_credentials(tmp_path: Path, url: str) -> None:
  config = {**SERVICE, 'base_url': url}
  with pytest.raises(InvalidRequest) as described:
    describe_store(config, local_root=tmp_path)
  with pytest.raises(InvalidRequest) as opened:
    build_store(config)
  message = str(described.value)
  assert 'base_url' in message
  assert 'private-value' not in message
  assert message == str(opened.value)


def test_service_store_depends_on_url_not_token(tmp_path: Path) -> None:
  common = {'first_local_root': tmp_path, 'second_local_root': tmp_path / 'unused'}
  assert same_store(SERVICE, {**SERVICE, 'backend': 'service', 'token': 'writer'}, **common)
  assert not same_store(SERVICE, {**SERVICE, 'base_url': 'https://other.example'}, **common)
  assert describe_store(SERVICE, local_root=tmp_path) == 'service https://trails.example'


@pytest.mark.parametrize('port', [5432, '5432'])
def test_postgres_default_port_and_login_do_not_distinguish_stores(
  port: str | int, tmp_path: Path
) -> None:
  first = _postgres(password='reader-secret')
  second = _postgres(port=port, user='writer', password='writer-secret')
  assert same_store(first, second, first_local_root=tmp_path, second_local_root=tmp_path / 'unused')
  assert describe_store(first, local_root=tmp_path) == 'postgres db.example:5432/trails'


@pytest.mark.parametrize(
  'location',
  [{'host': 'other.example'}, {'dbname': 'other'}, {'port': 5433}, {'hostaddr': '192.0.2.1'}],
)
def test_each_postgres_location_field_distinguishes_stores(location, tmp_path: Path) -> None:
  assert not same_store(
    _postgres(), _postgres(**location), first_local_root=tmp_path, second_local_root=tmp_path
  )


def test_postgres_description_names_non_default_port_and_host_address(tmp_path: Path) -> None:
  config = _postgres(port=5433, hostaddr='192.0.2.1')
  assert describe_store(config, local_root=tmp_path) == (
    'postgres db.example:5433/trails hostaddr 192.0.2.1'
  )
