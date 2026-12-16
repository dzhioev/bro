import importlib.metadata
import json
import os
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar

import pytest

from bro.base import credentials, host_config, log
from bro.base.args import CLIError, Parser
from bro.base.spawn import console_script


def _registry(*names: str) -> dict[str, credentials.CredentialKind]:
  return {name: credentials.CredentialKind(name, f'{name} credential') for name in names}


def _write_material(store_dir: Path, name: str, value: str) -> Path:
  path = store_dir / credentials.MATERIAL_DIR / f'{name}{credentials.MATERIAL_SUFFIX}'
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(value)
  return path


def _write_store_config(store_dir: Path, data: object) -> None:
  store_dir.mkdir(parents=True, exist_ok=True)
  (store_dir / credentials.STORE_FILE).write_text(json.dumps(data))


def _write_sources(store_dir: Path, data: object) -> None:
  _write_store_config(store_dir, {'sources': data})


def _store(
  store_dir: Path,
  *names: str,
  selection: dict[str, str] | None = None,
) -> credentials.Store:
  return credentials.Store(_registry(*names), store_dir, selection or {})


class _TicketSource(credentials.MintingSource):
  TYPE = 'ticket'

  def __init__(self, prefix: str):
    if not isinstance(prefix, str):
      raise ValueError('ticket prefix must be a string')
    super().__init__(prefix=prefix)
    self.prefix = prefix

  def mint(self, config: dict) -> credentials.Minted:
    return credentials.Minted(
      f'{self.prefix}:{config["seed"]}', datetime.now(UTC) + timedelta(hours=1)
    )


@pytest.fixture
def ticket_source(monkeypatch):
  entry_point = importlib.metadata.EntryPoint(
    'ticket', 'bro.base.credentials_test:_TicketSource', credentials._CREDENTIAL_SOURCE_GROUP
  )
  original = credentials._entry_points
  monkeypatch.setattr(
    credentials,
    '_entry_points',
    lambda group: (
      (entry_point,) if group == credentials._CREDENTIAL_SOURCE_GROUP else original(group)
    ),
  )


class TestRegistry:
  def test_builtin_and_contributed_entries_have_code_only_shape(self):
    registry = credentials.default_registry()

    assert {'github', 'openai', 'harbor'} <= set(registry)
    assert all(entry.description for entry in registry.values())
    assert registry['github'].install is not None

  @pytest.mark.parametrize('field', ['sources', 'instance', 'filename'])
  def test_retired_or_unknown_field_names_valid_storage_locations(self, field: str):
    with pytest.raises(ValueError, match='source configuration belongs in creds.json'):
      credentials.CredentialKind.from_dict(
        'github', {'description': 'GitHub access', field: object()}
      )

  def test_description_is_required_and_one_line(self):
    with pytest.raises(ValueError, match='missing required description'):
      credentials.CredentialKind.from_dict('github', {})
    with pytest.raises(ValueError, match='one trimmed line'):
      credentials.CredentialKind.from_dict('github', {'description': 'two\nlines'})

  def test_contribution_cannot_override_a_builtin(self, monkeypatch):
    monkeypatch.setattr(
      credentials,
      '_contributed_registry_data',
      lambda: {'github': {'description': 'other'}},
    )
    with pytest.raises(ValueError, match="duplicates kind 'github'"):
      credentials.default_registry()

  def test_literal_field_is_loaded_and_must_be_boolean(self):
    entry = credentials.CredentialKind.from_dict(
      'profile', {'description': 'Browser profile', 'literal': True}
    )
    assert entry.literal is True

    with pytest.raises(ValueError, match='literal must be a boolean'):
      credentials.CredentialKind.from_dict(
        'profile', {'description': 'Browser profile', 'literal': 'yes'}
      )

  def test_install_template_is_validated_at_registry_load(self):
    with pytest.raises(ValueError, match='unknown section'):
      credentials.CredentialKind('github', 'GitHub access', install={'unknown': {'x': 'y'}})

  def test_install_secret_names_a_kind_not_an_instance(self):
    with pytest.raises(ValueError, match="'github\\+bot', which names an instance"):
      credentials.CredentialKind(
        'github',
        'GitHub access',
        install={'commands': {'gh': {'env': {'GH_TOKEN': {'secret': 'github+bot'}}}}},
      )


class TestStore:
  def test_local_material_uses_the_convention_path(self, tmp_path: Path):
    _write_material(tmp_path, 'openai', '  token  ')
    store = _store(tmp_path, 'openai')

    assert store.get('openai') == 'token'
    assert isinstance(store.winning_source('openai'), credentials.LocalSource)

  def test_kind_read_applies_selection_and_instance_read_is_exact(self, tmp_path: Path):
    _write_material(tmp_path, 'github', 'bare')
    _write_material(tmp_path, 'github+reviewer', 'selected')
    store = _store(tmp_path, 'github', selection={'github': 'reviewer'})

    assert store.get('github') == 'selected'
    assert store.get_instance('github') == 'bare'
    assert store.get_instance('github+reviewer') == 'selected'

  def test_caller_selection_layers_over_the_store_default(self, tmp_path: Path):
    _write_material(tmp_path, 'github+default', 'default')
    _write_material(tmp_path, 'github+reviewer', 'selected')
    _write_store_config(tmp_path, {'defaults': ['github+default']})

    assert _store(tmp_path, 'github').get('github') == 'default'
    assert _store(tmp_path, 'github', selection={'github': 'reviewer'}).get('github') == 'selected'

  @pytest.mark.parametrize('indexed', [False, True])
  def test_defaults_of_unregistered_kinds_leave_other_reads_working(
    self, tmp_path: Path, indexed: bool, capsys
  ):
    _write_material(tmp_path, 'github+work', 'token')
    _write_material(tmp_path, 'consumer+host', 'unavailable')
    config: dict[str, object] = {'defaults': ['github+work', 'consumer+host']}
    if indexed:
      config.update(generation=1, material={'github+work': 'creds/github+work.cred'})
    _write_store_config(tmp_path, config)
    log.set_level(log.VERBOSE)

    store = _store(tmp_path, 'github')

    assert store.get('github') == 'token'
    assert store.defaults == {'github': 'work'}
    assert store.instance_names() == frozenset({'github+work'})
    assert store.try_get('consumer') is None
    with pytest.raises(credentials.SecretNotFound):
      store.get('consumer')
    assert "skipping pick for unregistered credential kind 'consumer'" in capsys.readouterr().err

  @pytest.mark.parametrize('kind', ['github', 'consumer'])
  @pytest.mark.parametrize(
    'instances, message',
    [(['+one', '+two'], 'selects kind.*twice'), ([''], 'names no instance'), (['+!'], 'malformed')],
  )
  def test_store_defaults_validate_syntax_even_for_unregistered_kinds(
    self, tmp_path: Path, kind: str, instances: list[str], message: str
  ):
    _write_store_config(tmp_path, {'defaults': [kind + instance for instance in instances]})
    with pytest.raises(ValueError, match=message):
      _store(tmp_path, 'github')

  def test_old_top_level_source_shape_names_the_sources_section(self, tmp_path: Path):
    _write_store_config(tmp_path, {'github': {'type': 'ssm', 'parameter': '/github'}})

    with pytest.raises(ValueError, match='outside "sources"'):
      _store(tmp_path, 'github')

  def test_the_empty_instance_is_selectable_like_any_other(self, tmp_path: Path):
    _write_material(tmp_path, 'github', 'default')
    _write_material(tmp_path, 'github+bot', 'bot')
    store = _store(tmp_path, 'github', selection={'github': ''})

    assert store.get('github') == 'default'
    assert store.get_instance('github+') == 'default'

  def test_material_spelling_the_empty_instance_long_fails_at_construction(self, tmp_path: Path):
    _write_material(tmp_path, 'github+', 'material')

    with pytest.raises(ValueError, match="'github\\+', which spells the stored name 'github'"):
      _store(tmp_path, 'github')

  def test_annotation_spelling_the_empty_instance_long_fails_at_construction(self, tmp_path: Path):
    _write_sources(tmp_path, {'github+': {'type': 'ssm', 'parameter': '/p'}})

    with pytest.raises(ValueError, match='which spells the stored name'):
      _store(tmp_path, 'github')

  def test_invalid_selection_fails_at_construction(self, tmp_path: Path):
    with pytest.raises(ValueError, match='unknown credential kind'):
      credentials.Store(_registry('github'), tmp_path, {'brog': 'github'})
    with pytest.raises(ValueError, match='storage instance'):
      credentials.Store(_registry('github'), tmp_path, {'github+bot': 'x'})

  def test_missing_selected_instance_names_the_storage_name(self, tmp_path: Path):
    store = _store(tmp_path, 'github', selection={'github': 'reviewer'})

    with pytest.raises(credentials.SecretNotFound) as error:
      store.get('github')
    assert error.value.name == 'github+reviewer'

  def test_known_names_are_registry_kinds_even_when_material_is_absent(self, tmp_path: Path):
    store = _store(tmp_path, 'github', 'openai')

    assert store.known_names() == frozenset({'github', 'openai'})
    assert not store.available('github')

  def test_instance_names_enumerate_material_and_typed_sources(self, tmp_path: Path):
    _write_material(tmp_path, 'github+reviewer', 'token')
    _write_material(tmp_path, 'unknown', 'ignored')
    _write_sources(
      tmp_path,
      {
        'openai': {'type': 'ssm', 'parameter': '/openai'},
        'other': {'type': 'ssm', 'parameter': '/other'},
      },
    )
    store = _store(tmp_path, 'github', 'openai')

    assert store.instance_names() == frozenset({'github+reviewer', 'openai'})

  def test_unknown_kind_annotation_is_skipped_for_shared_dotfiles(self, tmp_path: Path):
    _write_sources(tmp_path, {'consumer_only': {'type': 'from-another-package'}})

    assert _store(tmp_path, 'github').known_names() == frozenset({'github'})

  def test_known_source_shape_is_validated_even_for_an_unknown_kind(self, tmp_path: Path):
    _write_sources(tmp_path, {'consumer_only': {'type': 'ssm', 'unknown': True}})

    with pytest.raises(ValueError, match='unknown fields'):
      _store(tmp_path, 'github')

  @pytest.mark.parametrize(
    'data, message',
    [
      ([], 'must be a json object'),
      ({'github': []}, 'must be an object'),
      ({'github': {}}, 'non-empty string type'),
      ({'github': {'type': 'ssm'}}, "missing 'parameter'"),
      ({'github': {'type': 'ssm', 'parameter': '/x', 'extra': 1}}, 'unknown fields'),
    ],
  )
  def test_malformed_source_file_fails(self, tmp_path: Path, data: object, message: str):
    _write_sources(tmp_path, data)

    with pytest.raises(ValueError, match=message):
      _store(tmp_path, 'github')

  def test_ssm_source_takes_only_typed_parameters(self, tmp_path: Path, monkeypatch):
    class ParameterNotFound(Exception):
      pass

    class Client:
      exceptions = SimpleNamespace(ParameterNotFound=ParameterNotFound)

      def get_parameter(self, **arguments):
        assert arguments == {'Name': '/service/token', 'WithDecryption': True}
        return {'Parameter': {'Value': 'from-ssm'}}

    fake_boto3 = SimpleNamespace(client=lambda service, region_name=None: Client())
    monkeypatch.setitem(sys.modules, 'boto3', fake_boto3)
    _write_sources(
      tmp_path,
      {'github': {'type': 'ssm', 'parameter': '/service/token', 'region': 'eu-west-1'}},
    )

    assert _store(tmp_path, 'github').get('github') == 'from-ssm'

  def test_minting_source_receives_typed_parameters_and_material_path(
    self, tmp_path: Path, ticket_source
  ):
    _write_material(tmp_path, 'github', '{"seed": "abc"}')
    _write_sources(tmp_path, {'github': {'type': 'ticket', 'prefix': 'minted'}})

    assert _store(tmp_path, 'github').get('github') == 'minted:abc'

  def test_local_values_cache_for_store_lifetime(self, tmp_path: Path):
    path = _write_material(tmp_path, 'openai', 'first')
    store = _store(tmp_path, 'openai')

    assert store.get('openai') == 'first'
    path.write_text('second')
    assert store.get('openai') == 'first'

  def test_minting_values_are_not_cached_by_store(self, tmp_path: Path, ticket_source, monkeypatch):
    _write_material(tmp_path, 'github', '{"seed": "abc"}')
    _write_sources(tmp_path, {'github': {'type': 'ticket', 'prefix': 'minted'}})
    store = _store(tmp_path, 'github')
    source = store._sources['github']
    assert isinstance(source, _TicketSource)

    assert store.get('github') == 'minted:abc'
    source._minted = credentials.Minted('fresh', datetime.now(UTC) + timedelta(hours=1))
    assert store.get('github') == 'fresh'


class TestStoreWriter:
  def test_write_is_atomic_private_and_compares_expected_material(
    self, tmp_path: Path, monkeypatch
  ):
    path = _write_material(tmp_path, 'profile+work', 'before')
    path.chmod(0o644)
    store = _store(tmp_path, 'profile')
    replaced = []
    original_replace = credentials.os.replace

    def replace(source, target):
      assert Path(target).read_bytes() == b'before'
      assert Path(source).read_bytes() == b'after'
      replaced.append((Path(source), Path(target)))
      original_replace(source, target)

    monkeypatch.setattr(credentials.os, 'replace', replace)
    store.write_stored_material('profile+work', b'after', expected=b'before')

    assert path.read_bytes() == b'after'
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(replaced) == 1
    with pytest.raises(credentials.StoredMaterialChanged):
      store.write_stored_material('profile+work', b'lost', expected=b'before')
    assert path.read_bytes() == b'after'

  def test_write_preserves_a_target_changed_while_replacement_is_staged(
    self, tmp_path: Path, monkeypatch
  ):
    path = _write_material(tmp_path, 'profile+work', 'before')
    store = _store(tmp_path, 'profile')
    original_fsync = credentials.os.fsync

    def change_target(descriptor):
      path.write_text('hand edit')
      original_fsync(descriptor)

    monkeypatch.setattr(credentials.os, 'fsync', change_target)

    with pytest.raises(credentials.StoredMaterialChanged):
      store.write_stored_material('profile+work', b'after', expected=b'before')
    assert path.read_text() == 'hand edit'
    assert list(path.parent.glob(f'.{path.name}.*')) == []

  def test_write_requires_a_canonical_registered_local_name(self, tmp_path: Path):
    _write_sources(tmp_path, {'profile+remote': {'type': 'ssm', 'parameter': '/profile'}})
    store = _store(tmp_path, 'profile')

    with pytest.raises(ValueError, match='spells the stored name'):
      store.write_stored_material('profile+', b'value', expected=None)
    with pytest.raises(ValueError, match='unregistered kind'):
      store.write_stored_material('other', b'value', expected=None)
    with pytest.raises(ValueError, match='non-local source'):
      store.write_stored_material('profile+remote', b'value', expected=None)

  def test_name_lock_refuses_a_second_writer_and_releases_on_exit(self, tmp_path: Path):
    store = _store(tmp_path, 'profile')

    with store.stored_name_lock('profile+work', blocking=False):
      with pytest.raises(credentials.StoredNameLocked):
        with store.stored_name_lock('profile+work', blocking=False):
          pass
    with store.stored_name_lock('profile+work', blocking=False):
      assert True


class TestReferences:
  def test_kind_reference_uses_selection_and_instance_reference_is_exact(self, tmp_path: Path):
    _write_material(tmp_path, 'github', '{"login": "bare"}')
    _write_material(tmp_path, 'github+reviewer', '{"login": "reviewer"}')
    _write_material(
      tmp_path,
      'brog',
      json.dumps(
        {
          'selected': {'$cred': 'github', 'field': 'login'},
          'bare': {'$cred': 'github+reviewer', 'field': 'login'},
        }
      ),
    )
    store = _store(tmp_path, 'brog', 'github', selection={'github': 'reviewer'})

    assert store.get_json('brog') == {'selected': 'reviewer', 'bare': 'reviewer'}

  def test_reference_to_missing_value_propagates_absence(self, tmp_path: Path):
    _write_material(tmp_path, 'brog', '{"token": {"$cred": "github"}}')
    store = _store(tmp_path, 'brog', 'github')

    assert store.try_get('brog') is None
    with pytest.raises(credentials.SecretNotFound) as error:
      store.get('brog')
    assert error.value.name == 'github'

  def test_reference_field_and_nested_expansion(self, tmp_path: Path):
    _write_material(tmp_path, 'github', '{"token": "secret"}')
    _write_material(tmp_path, 'brog', '{"auth": {"$cred": "github", "field": "token"}}')

    assert _store(tmp_path, 'brog', 'github').get_json('brog') == {'auth': 'secret'}

  def test_reference_cycle_fails(self, tmp_path: Path):
    _write_material(tmp_path, 'brog', '{"$cred": "github"}')
    _write_material(tmp_path, 'github', '{"$cred": "brog"}')

    with pytest.raises(ValueError, match='credential reference cycle'):
      _store(tmp_path, 'brog', 'github').get('brog')

  def test_malformed_reference_fails(self, tmp_path: Path):
    _write_material(tmp_path, 'brog', '{"$cred": "github", "unexpected": true}')
    _write_material(tmp_path, 'github', 'token')

    with pytest.raises(ValueError, match='unknown keys'):
      _store(tmp_path, 'brog', 'github').get('brog')

  def test_literal_kind_keeps_reference_nodes_while_another_kind_expands_them(self, tmp_path: Path):
    material = '  {"nested": {"$cred": "github"}}\n'
    _write_material(tmp_path, 'profile', material)
    _write_material(tmp_path, 'brog', material)
    _write_material(tmp_path, 'github', 'token')
    registry = {
      'profile': credentials.CredentialKind('profile', 'Browser profile', literal=True),
      'brog': credentials.CredentialKind('brog', 'Task tracker'),
      'github': credentials.CredentialKind('github', 'GitHub access'),
    }
    store = credentials.Store(registry, tmp_path, {})

    assert store.get('profile') == material
    assert json.loads(store.get('brog')) == {'nested': 'token'}


class TestScopedStore:
  def test_literal_material_hydrates_without_following_its_reference_nodes(self, tmp_path: Path):
    material = '  {"nested": {"$cred": "missing"}}\n'
    _write_material(tmp_path, 'profile', material)
    registry = {
      'profile': credentials.CredentialKind('profile', 'Browser profile', literal=True),
      'missing': credentials.CredentialKind('missing', 'Missing target'),
    }
    store = credentials.Store(registry, tmp_path, {})

    class NonCacheableLiteralSource:
      CACHEABLE: ClassVar[bool] = False

      def fetch(self, material_path):
        return material

      def materialize_scoped(self, material_path, value):
        return None, value.encode()

    store._sources['profile'] = NonCacheableLiteralSource()

    files, kinds = credentials.build_scoped_store(store, {'profile'})

    assert files['creds/profile.cred'] == material.encode()
    assert set(files) == {'creds/profile.cred', 'creds.json'}
    assert kinds == frozenset({'profile'})

  def test_hydrates_convention_paths_and_reports_declared_kinds(self, tmp_path: Path):
    _write_material(tmp_path, 'openai+benchmark', 'key')
    source = _store(tmp_path, 'openai', selection={'openai': 'benchmark'})

    files, kinds = credentials.build_scoped_store(source, {'openai'})

    assert files['creds/openai+benchmark.cred'] == b'key'
    assert _scoped_index(files) == {
      'defaults': ['openai+benchmark'],
      'sources': {},
    }
    assert kinds == frozenset({'openai'})

  def test_explicit_instance_materializes_under_its_own_name(self, tmp_path: Path):
    _write_material(tmp_path, 'github+reviewer', 'token')

    files, kinds = credentials.build_scoped_store(_store(tmp_path, 'github'), {'github+reviewer'})

    assert files['creds/github+reviewer.cred'] == b'token'
    assert _scoped_index(files)['defaults'] == ['github+reviewer']
    assert kinds == frozenset({'github'})

  def test_optional_absence_is_skipped_and_required_absence_fails(self, tmp_path: Path):
    source = _store(tmp_path, 'openai')

    files, kinds = credentials.build_scoped_store(source, set(), optional={'openai'})
    assert _scoped_index(files) == {'defaults': [], 'sources': {}}
    assert kinds == frozenset()
    with pytest.raises(credentials.SecretNotFound):
      credentials.build_scoped_store(source, {'openai'})

  def test_unknown_manifest_kind_fails_in_either_tier(self, tmp_path: Path):
    source = _store(tmp_path, 'openai')

    with pytest.raises(ValueError, match='unknown secret'):
      credentials.build_scoped_store(source, {'typo'})
    with pytest.raises(ValueError, match='unknown secret'):
      credentials.build_scoped_store(source, set(), optional={'typo'})

  def test_two_instances_of_one_kind_ship_under_their_own_names(self, tmp_path: Path):
    _write_material(tmp_path, 'github', 'default')
    _write_material(tmp_path, 'github+reviewer', 'reviewer')

    files, kinds = credentials.build_scoped_store(
      _store(tmp_path, 'github'), {'github', 'github+reviewer'}
    )

    assert files['creds/github.cred'] == b'default'
    assert files['creds/github+reviewer.cred'] == b'reviewer'
    assert _scoped_index(files)['defaults'] == ['github+']
    assert kinds == frozenset({'github'})

  def test_a_picked_optional_instance_must_be_present(self, tmp_path: Path):
    source = _store(tmp_path, 'openai', selection={'openai': 'work'})

    with pytest.raises(credentials.SecretNotFound) as error:
      credentials.build_scoped_store(source, set(), optional={'openai'})
    assert error.value.name == 'openai+work'

  def test_an_explicit_empty_pick_must_be_present(self, tmp_path: Path):
    source = _store(tmp_path, 'openai', selection={'openai': ''})

    with pytest.raises(credentials.SecretNotFound) as error:
      credentials.build_scoped_store(source, set(), optional={'openai'})
    assert error.value.name == 'openai'

  def test_a_present_optional_source_that_does_not_load_fails(self, tmp_path: Path, monkeypatch):
    class ParameterNotFound(Exception):
      pass

    class Client:
      exceptions = SimpleNamespace(ParameterNotFound=ParameterNotFound)

      def get_parameter(self, **arguments):
        raise ParameterNotFound

    monkeypatch.setitem(
      sys.modules,
      'boto3',
      SimpleNamespace(client=lambda service, region_name=None: Client()),
    )
    _write_sources(tmp_path, {'openai': {'type': 'ssm', 'parameter': '/openai'}})

    with pytest.raises(credentials.SecretNotFound) as error:
      credentials.build_scoped_store(_store(tmp_path, 'openai'), set(), optional={'openai'})
    assert error.value.name == 'openai'

  def test_a_non_value_source_failure_names_the_credential(self, tmp_path: Path, monkeypatch):
    class Client:
      exceptions = SimpleNamespace(ParameterNotFound=KeyError)

      def get_parameter(self, **arguments):
        raise RuntimeError('service unavailable')

    monkeypatch.setitem(
      sys.modules,
      'boto3',
      SimpleNamespace(client=lambda service, region_name=None: Client()),
    )
    _write_sources(tmp_path, {'openai': {'type': 'ssm', 'parameter': '/openai'}})

    with pytest.raises(ValueError, match="secret 'openai' failed to load: service unavailable"):
      credentials.build_scoped_store(_store(tmp_path, 'openai'), {'openai'})

  def test_a_non_cacheable_second_load_failure_names_the_credential(
    self, tmp_path: Path, ticket_source, monkeypatch
  ):
    _write_material(tmp_path, 'github', '{"seed": "abc"}')
    _write_sources(tmp_path, {'github': {'type': 'ticket', 'prefix': 'minted'}})
    store = _store(tmp_path, 'github')
    source = store._sources['github']
    loads = iter(('first-value', RuntimeError('second load failed')))

    def fetch(material_path):
      result = next(loads)
      if isinstance(result, Exception):
        raise result
      return result

    monkeypatch.setattr(source, 'fetch', fetch)

    with pytest.raises(ValueError, match="secret 'github' failed to load: second load failed"):
      credentials.build_scoped_store(store, {'github'})

  def test_minting_source_ships_config_and_typed_annotation(self, tmp_path: Path, ticket_source):
    _write_material(tmp_path, 'github', '{"seed": "abc"}')
    _write_sources(tmp_path, {'github': {'type': 'ticket', 'prefix': 'minted'}})

    files, _ = credentials.build_scoped_store(_store(tmp_path, 'github'), {'github'})

    assert files['creds/github.cred'] == b'{"seed": "abc"}'
    assert _scoped_index(files) == {
      'defaults': ['github+'],
      'sources': {'github': {'type': 'ticket', 'prefix': 'minted'}},
    }

  def test_reference_chain_to_minting_source_pulls_target_without_declaring_it(
    self, tmp_path: Path, ticket_source
  ):
    _write_material(tmp_path, 'brog', '{"token": {"$cred": "github"}}')
    _write_material(tmp_path, 'github', '{"seed": "abc"}')
    _write_sources(tmp_path, {'github': {'type': 'ticket', 'prefix': 'minted'}})

    files, kinds = credentials.build_scoped_store(_store(tmp_path, 'brog', 'github'), {'brog'})

    assert set(files) == {'creds/brog.cred', 'creds/github.cred', 'creds.json'}
    assert kinds == frozenset({'brog'})
    assert _scoped_index(files) == {
      'defaults': ['brog+', 'github+'],
      'sources': {'github': {'type': 'ticket', 'prefix': 'minted'}},
    }

  def test_reference_preserving_material_ships_an_instance_target_under_its_name(
    self, tmp_path: Path, ticket_source
  ):
    _write_material(tmp_path, 'brog', '{"token": {"$cred": "github+reviewer"}}')
    _write_material(tmp_path, 'github+reviewer', '{"seed": "abc"}')
    _write_sources(tmp_path, {'github+reviewer': {'type': 'ticket', 'prefix': 'minted'}})

    files, kinds = credentials.build_scoped_store(_store(tmp_path, 'brog', 'github'), {'brog'})

    assert files['creds/github+reviewer.cred'] == b'{"seed": "abc"}'
    assert _scoped_index(files) == {
      'defaults': ['brog+'],
      'sources': {'github+reviewer': {'type': 'ticket', 'prefix': 'minted'}},
    }
    assert kinds == frozenset({'brog'})

  def test_scoped_view_is_lazy_bounded_and_keeps_selection(self, tmp_path: Path):
    path = _write_material(tmp_path, 'github+reviewer', 'token')
    _write_material(tmp_path, 'openai', 'key')
    source = _store(tmp_path, 'github', 'openai', selection={'github': 'reviewer'})

    view = credentials.scoped_view_store(source, {'github'})
    path.write_text('changed')

    assert view.get('github') == 'changed'
    assert view.try_get_instance('github') is None
    assert view.try_get('openai') is None
    assert view.known_names() == frozenset({'github', 'openai'})

  def test_scoped_view_skips_only_an_unpicked_absent_optional_name(self, tmp_path: Path):
    _write_material(tmp_path, 'github', 'token')
    source = _store(tmp_path, 'github', 'openai')

    view = credentials.scoped_view_store(source, {'github'}, optional={'openai'})

    assert view.try_get('openai') is None
    with pytest.raises(credentials.SecretNotFound) as error:
      credentials.scoped_view_store(
        _store(tmp_path, 'github', 'openai', selection={'openai': 'work'}),
        {'github'},
        optional={'openai'},
      )
    assert error.value.name == 'openai+work'


class TestInstallHooks:
  def _hook_registry(self) -> dict[str, credentials.CredentialKind]:
    return {
      'github': credentials.CredentialKind(
        'github',
        'GitHub credentials',
        install={
          'files': {'token': {'secret': 'github'}},
          'env': {'TOKEN_FILE': {'path': 'token'}},
          'commands': {'gh': {'env': {'GH_TOKEN': {'secret': 'github'}}}},
        },
      )
    }

  def test_applies_only_explicit_kinds_through_the_passed_store(self, tmp_path: Path, monkeypatch):
    store_dir = tmp_path / 'store'
    _write_material(store_dir, 'github+reviewer', 'selected')
    registry = self._hook_registry()
    store = credentials.Store(registry, store_dir, {'github': 'reviewer'})
    binary = tmp_path / 'bin'
    binary.mkdir()
    (binary / 'gh').write_text('')
    (binary / 'gh').chmod(0o700)

    exported = credentials.install_hooks(
      registry,
      {'github'},
      store,
      tmp_path / 'environment',
      {'PATH': str(binary)},
    )

    assert (tmp_path / 'environment/token').read_text() == 'selected'
    assert exported['TOKEN_FILE'] == str(tmp_path / 'environment/token')
    wrapper = (tmp_path / 'environment/bin/gh').read_text()
    assert 'credentials get github' in wrapper

  def test_the_github_hook_owns_github_authentication_alone(self, tmp_path: Path):
    registry = credentials.default_registry()
    store_dir = tmp_path / 'store'
    _write_material(store_dir, 'github', 'session-token')
    exported = credentials.install_hooks(
      registry,
      {'github'},
      credentials.Store(registry, store_dir, {}),
      tmp_path / 'environment',
      dict(os.environ),
    )
    user_config = tmp_path / 'gitconfig'
    user_config.write_text(
      '[credential]\n\thelper = "!f() { echo username=user; echo password=user-token; }; f"\n'
    )
    environment = {
      **os.environ,
      **exported,
      'PATH': os.pathsep.join(
        [str(Path(console_script('credentials')).parent), os.environ['PATH']]
      ),
      'BRO_STORE': str(store_dir),
      'GIT_CONFIG_GLOBAL': str(user_config),
      'GIT_CONFIG_NOSYSTEM': '1',
      'GIT_TERMINAL_PROMPT': '0',
    }

    def git(*arguments: str, stdin: str = '') -> str:
      return subprocess.run(
        ['git', *arguments],
        input=stdin,
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
      ).stdout

    def password(host: str) -> str:
      filled = git('credential', 'fill', stdin=f'protocol=https\nhost={host}\n\n')
      return dict(line.split('=', 1) for line in filled.splitlines())['password']

    assert password('github.com') == 'session-token'
    assert password('gitlab.com') == 'user-token'
    for spelling in ('git@github.com:owner/repo.git', 'ssh://git@github.com/owner/repo.git'):
      assert git('ls-remote', '--get-url', spelling).strip() == (
        'https://github.com/owner/repo.git'
      )

  def test_listed_kind_missing_from_store_fails(self, tmp_path: Path):
    registry = self._hook_registry()
    store = credentials.Store(registry, tmp_path / 'store', {})

    with pytest.raises(credentials.SecretNotFound):
      credentials.install_hooks(registry, {'github'}, store, tmp_path / 'environment', {})

  def test_kind_without_hook_is_validated_then_noop(self, tmp_path: Path):
    registry = _registry('openai')
    _write_material(tmp_path / 'store', 'openai', 'key')
    store = credentials.Store(registry, tmp_path / 'store', {})

    exported = credentials.install_hooks(registry, {'openai'}, store, tmp_path / 'environment', {})
    assert Path(exported['PATH'].split(os.pathsep)[0]).is_dir()

  def test_hook_contention_fails(self, tmp_path: Path):
    registry = {
      name: credentials.CredentialKind(
        name, f'{name} credentials', install={'env': {'TOKEN': name}}
      )
      for name in ('one', 'two')
    }
    _write_material(tmp_path / 'store', 'one', '1')
    _write_material(tmp_path / 'store', 'two', '2')
    store = credentials.Store(registry, tmp_path / 'store', {})

    with pytest.raises(ValueError, match='both declare variable TOKEN'):
      credentials.install_hooks(registry, {'one', 'two'}, store, tmp_path / 'environment', {})


class TestDefaultStore:
  def _ambient_store(self, tmp_path: Path, monkeypatch) -> Path:
    store = tmp_path / 'store'
    monkeypatch.delenv('BRO_STORE', raising=False)
    monkeypatch.setattr(credentials, 'STORE_DIR', str(store))
    monkeypatch.setattr(credentials, '_default_store', None)
    monkeypatch.setattr(credentials, 'default_registry', lambda: _registry('openai'))
    monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(tmp_path / 'bro.json'))
    return store

  def test_ambient_command_store_merges_the_layers_it_reads(self, tmp_path: Path, monkeypatch):
    store = self._ambient_store(tmp_path, monkeypatch)
    _write_material(store, 'openai+default', 'default')
    _write_material(store, 'openai+benchmark', 'benchmark')
    _write_store_config(store, {'defaults': ['openai+default']})
    Path(host_config.HOST_CONFIG_FILE).write_text(
      json.dumps({'user': {'tools': {'bro.bench.job': {'creds': ['openai+benchmark']}}}})
    )
    monkeypatch.setattr(credentials, 'canonical_cli_name', lambda: 'bro.bench.job')

    assert credentials.get('openai') == 'benchmark'

  def test_ambient_library_read_uses_store_defaults_without_a_tool(
    self, tmp_path: Path, monkeypatch
  ):
    store = self._ambient_store(tmp_path, monkeypatch)
    _write_material(store, 'openai+default', 'default')
    _write_store_config(store, {'defaults': ['openai+default']})
    monkeypatch.setattr(credentials, 'canonical_cli_name', lambda: None)

    assert credentials.get('openai') == 'default'

  def test_parser_does_not_read_a_malformed_host_config(self, tmp_path: Path, monkeypatch):
    self._ambient_store(tmp_path, monkeypatch)
    Path(host_config.HOST_CONFIG_FILE).write_text('{')

    assert Parser().parse(['rewind']) == {}

  def test_malformed_host_config_fails_as_a_cli_error(self, tmp_path: Path, monkeypatch):
    self._ambient_store(tmp_path, monkeypatch)
    Path(host_config.HOST_CONFIG_FILE).write_text('{')

    with pytest.raises(CLIError, match='is not valid json'):
      credentials.default_store()

  def test_explicit_bro_store_reads_its_defaults_and_never_the_host_config(
    self, tmp_path: Path, monkeypatch
  ):
    store = self._ambient_store(tmp_path, monkeypatch)
    _write_material(store, 'openai+directed', 'directed')
    _write_store_config(store, {'defaults': ['openai+directed']})
    Path(host_config.HOST_CONFIG_FILE).write_text('{')
    monkeypatch.setenv('BRO_STORE', str(store))
    Parser().parse(['rewind'])

    assert credentials.get('openai') == 'directed'

  def test_a_selected_store_reads_under_the_host_config_picks(self, tmp_path: Path, monkeypatch):
    self._ambient_store(tmp_path, monkeypatch)
    selected = tmp_path / 'selected'
    _write_material(selected, 'openai+default', 'default')
    _write_material(selected, 'openai+picked', 'picked')
    _write_store_config(selected, {'defaults': ['openai+default']})
    Path(host_config.HOST_CONFIG_FILE).write_text(
      json.dumps({'user': {'creds': ['openai+picked']}})
    )
    monkeypatch.setattr(credentials, 'canonical_cli_name', lambda: None)
    credentials.select_store(str(selected))

    assert credentials.get('openai') == 'picked'

  def test_a_store_selection_is_refused_while_bro_store_directs_one(
    self, tmp_path: Path, monkeypatch
  ):
    self._ambient_store(tmp_path, monkeypatch)
    (tmp_path / 'selected').mkdir()
    monkeypatch.setenv('BRO_STORE', str(tmp_path / 'store'))

    with pytest.raises(ValueError, match='BRO_STORE already directs'):
      credentials.select_store(str(tmp_path / 'selected'))

  def test_a_selected_store_must_exist(self, tmp_path: Path, monkeypatch):
    self._ambient_store(tmp_path, monkeypatch)

    with pytest.raises(ValueError, match='does not exist'):
      credentials.select_store(str(tmp_path / 'absent'))

  @pytest.mark.parametrize(
    ('config', 'command'),
    [
      ({'user': {'creds': ['consumer_only+host']}}, None),
      (
        {'user': {'tools': {'bro.trails.rewind': {'creds': ['consumer_only+host']}}}},
        'bro.trails.rewind',
      ),
    ],
  )
  def test_unknown_configured_kinds_leave_ambient_reads_working(
    self, tmp_path: Path, monkeypatch, config: dict, command: str | None, capsys
  ):
    store = self._ambient_store(tmp_path, monkeypatch)
    _write_material(store, 'openai+work', 'token')
    _write_store_config(store, {'defaults': ['openai+work']})
    Path(host_config.HOST_CONFIG_FILE).write_text(json.dumps(config))
    monkeypatch.setattr(credentials, 'canonical_cli_name', lambda: command)
    log.set_level(log.VERBOSE)

    assert credentials.get('openai') == 'token'
    assert not credentials.available('consumer_only')
    assert (
      f"{host_config.HOST_CONFIG_FILE}: skipping pick for unregistered credential kind 'consumer_only'"
      in capsys.readouterr().err
    )

  def test_console_script_layers_user_and_tool_picks_over_store_defaults(self, tmp_path: Path):
    store = tmp_path / '.bro'
    _write_material(store, 'openai+store', 'store')
    _write_material(store, 'openai+user', 'user')
    _write_material(store, 'openai+tool', 'tool')
    _write_store_config(store, {'defaults': ['openai+store']})
    (tmp_path / '.bro.json').write_text(
      json.dumps(
        {
          'user': {
            'creds': ['openai+user'],
            'tools': {'bro.base.credentials': {'creds': ['openai+tool']}},
          }
        }
      )
    )
    environment = {**os.environ, 'HOME': str(tmp_path)}
    environment.pop('BRO_STORE', None)

    result = subprocess.run(
      [console_script('credentials'), 'get', 'openai'],
      capture_output=True,
      text=True,
      env=environment,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == 'tool\n'

  def test_directed_console_script_reads_only_that_stores_defaults(self, tmp_path: Path):
    store = tmp_path / 'directed'
    _write_material(store, 'openai+directed', 'directed')
    _write_store_config(store, {'defaults': ['openai+directed']})
    (tmp_path / '.bro.json').write_text('{')

    result = subprocess.run(
      [console_script('credentials'), 'get', 'openai'],
      capture_output=True,
      text=True,
      env={**os.environ, 'HOME': str(tmp_path), 'BRO_STORE': str(store)},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == 'directed\n'

  def test_a_block_scoped_store_is_local_to_its_thread(self, tmp_path: Path, monkeypatch):
    self._ambient_store(tmp_path, monkeypatch)
    ambient = credentials.default_store()
    first_store = _store(tmp_path / 'first', 'openai')
    second_store = _store(tmp_path / 'second', 'openai')
    first_entered = threading.Event()
    second_entered = threading.Event()
    seen: dict[str, credentials.Store] = {}

    def first():
      with credentials.as_default_store(first_store):
        first_entered.set()
        second_entered.wait()
        seen['first'] = credentials.default_store()

    def second():
      first_entered.wait()
      with credentials.as_default_store(second_store):
        second_entered.set()
        seen['second'] = credentials.default_store()
      seen['second after'] = credentials.default_store()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
      thread.start()
    for thread in threads:
      thread.join()

    assert seen == {'first': first_store, 'second': second_store, 'second after': ambient}
    assert credentials.default_store() is ambient

  def test_bro_store_is_exclusive(self, tmp_path: Path, monkeypatch):
    first = tmp_path / 'first'
    second = tmp_path / 'second'
    _write_material(first, 'openai', 'first')
    _write_material(second, 'openai', 'second')
    monkeypatch.setattr(credentials, 'STORE_DIR', str(first))
    monkeypatch.setattr(credentials, '_default_store', None)
    monkeypatch.setattr(credentials, 'default_registry', lambda: _registry('openai'))

    assert credentials.get('openai') == 'first'

  @pytest.mark.parametrize('filename', ['registry.json', 'credentials.json'])
  def test_retired_file_fails_loudly(self, tmp_path: Path, monkeypatch, filename: str):
    (tmp_path / filename).write_text('{}')
    monkeypatch.setattr(credentials, 'STORE_DIR', str(tmp_path))
    monkeypatch.setattr(credentials, '_default_store', None)

    with pytest.raises(ValueError, match='retired credential file'):
      credentials.default_store()


class TestCli:
  def test_list_prints_registry_descriptions(self, tmp_path: Path, monkeypatch, capsys):
    store = _store(tmp_path, 'github', 'openai')
    monkeypatch.setattr(credentials, 'default_store', lambda: store)

    assert credentials.main(['credentials', 'list']) is None
    assert capsys.readouterr().out.splitlines() == [
      'github: github credential',
      'openai: openai credential',
    ]

  def test_instance_list_enumerates_without_resolving(self, tmp_path: Path, monkeypatch, capsys):
    _write_material(tmp_path, 'github+reviewer', 'token')
    store = _store(tmp_path, 'github')
    monkeypatch.setattr(credentials, 'default_store', lambda: store)

    assert credentials.main(['credentials', 'list', '--instance']) is None
    assert capsys.readouterr().out == 'github+reviewer\n'

  def test_get_instance_reads_exact_storage_name(self, tmp_path: Path, monkeypatch, capsys):
    _write_material(tmp_path, 'github', 'bare')
    _write_material(tmp_path, 'github+reviewer', 'selected')
    store = _store(tmp_path, 'github', selection={'github': 'reviewer'})
    monkeypatch.setattr(credentials, 'default_store', lambda: store)

    assert credentials.main(['credentials', 'get', '--instance', 'github']) is None
    assert capsys.readouterr().out == 'bare\n'


def _scoped_index(files):
  index = json.loads(files['creds.json'])
  assert index.pop('generation') == 0
  assert set(index.pop('material').values()) == set(files) - {'creds.json'}
  index.pop('kinds')
  return index
