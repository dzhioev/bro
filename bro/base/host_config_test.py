import json

import pytest

from bro.base import host_config


@pytest.fixture
def config_file(tmp_path, monkeypatch):
  path = tmp_path / 'bro.json'
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(path))

  def write(data):
    path.write_text(json.dumps(data))
    return path

  return write


class TestToolSelection:
  def test_the_tool_layer_overrides_the_user_layer(self, config_file, tmp_path):
    config_file(
      {
        'user': {
          'creds': ['github+me', 'brog+linear', 'trails+write'],
          'tools': {'bro.trails.rewind': {'creds': ['trails+analyst', 'openai+benchmark']}},
        },
        'homes': {'test-home': {'creds': ['brog+github']}},
      }
    )

    selected = host_config.tool_selection('bro.trails.rewind')

    assert selected.instances == {
      'trails': 'analyst',
      'github': 'me',
      'brog': 'linear',
      'openai': 'benchmark',
    }
    assert selected.layers == {
      'trails': host_config.TOOL_LAYER,
      'github': host_config.USER_LAYER,
      'brog': host_config.USER_LAYER,
      'openai': host_config.TOOL_LAYER,
    }

  def test_unknown_command_uses_the_user_layer(self, config_file):
    config_file({'user': {'creds': ['brog+linear']}})

    assert host_config.tool_selection('other').instances == {'brog': 'linear'}

  def test_a_tools_key_naming_the_invoked_alias_is_rejected(self, config_file):
    config_file({'user': {'tools': {'rewind': {'creds': ['trails+analyst']}}}})

    with pytest.raises(ValueError, match="names 'rewind', an alias of 'bro.trails.rewind'"):
      host_config.tool_selection('bro.trails.rewind', invoked_as='rewind')

  def test_a_retired_top_level_tools_section_names_its_home(self, config_file):
    config_file({'tools': {'bro.trails.rewind': {'creds': ['trails+analyst']}}})

    with pytest.raises(ValueError, match='unknown key.*tools'):
      host_config.tool_selection(None)


@pytest.mark.parametrize('key', ['projects', 'harness', 'summon-harness', 'summon-depth', 'llm'])
def test_retired_top_level_keys_are_refused(key):
  with pytest.raises(ValueError, match=key):
    host_config.parse({key: {}})


@pytest.mark.parametrize('level', ['settings', 'defaults', 'home', 'bro'])
def test_shared_layer_schema(level):
  parsed = host_config.parse_layer_config(
    {
      'harness': 'custom',
      'summon-harness': 'custom',
      'summon-depth': 0,
      'llm': {'custom': 'uninstalled:model,unknown=field'},
      'grant': ['uninstalled'],
    },
    source='example',
    level=level,
  )
  assert parsed.summon_depth == 0
  assert parsed.llm['custom'] == 'uninstalled:model,unknown=field'


@pytest.mark.parametrize(
  ('level', 'key'),
  [
    ('defaults', 'default-bro'),
    ('bro', 'default-bro'),
    ('settings', 'creds'),
    ('defaults', 'creds'),
    ('settings', 'bros'),
    ('bro', 'bros'),
  ],
)
def test_keys_are_restricted_by_layer(level, key):
  with pytest.raises(ValueError, match=key):
    host_config.parse_layer_config({key: []}, source='example', level=level)


@pytest.mark.parametrize('value', [-1, True, '2', 1.5, None])
def test_depth_requires_a_nonnegative_integer(value):
  with pytest.raises(ValueError, match='example.summon-depth.*non-negative'):
    host_config.parse_layer_config({'summon-depth': value}, source='example', level='bro')


@pytest.mark.parametrize(
  'value', [[], {'bro': 3}, {'bro': ''}, {'Bad': 'echo:echo'}, {'bro': ':echo'}]
)
def test_llm_shape_and_grammar_are_checked(value):
  with pytest.raises(ValueError, match='example.llm'):
    host_config.parse_layer_config({'llm': value}, source='example', level='bro')


def test_only_the_installation_home_is_parsed():
  parsed = host_config.parse(
    {
      'homes': {
        'own': {'summon-depth': 1, 'bros': {'unregistered': {'summon-depth': 0}}},
        'other': {'unknown': 1, 'bros': {'registered': None}},
      }
    },
    home='own',
    bros=('registered',),
  )
  assert parsed.home.layer.summon_depth == 1
  assert tuple(parsed.home.bros) == ('unregistered',)


def test_shared_bro_entries_are_parsed_only_for_the_named_bros():
  config = {
    'defaults': {
      'bros': {
        'registered': {'creds': ['github+shared'], 'llm': {'absent': 'absent:model'}},
        'other': {'unknown': 1},
      }
    }
  }
  parsed = host_config.parse(config, bros=('registered',))
  assert tuple(parsed.defaults.bros) == ('registered',)
  assert parsed.defaults.bros['registered'].creds == ('github+shared',)
  assert host_config.parse(config).defaults.bros == {}
  config['defaults']['bros']['registered'] = {'llm': []}
  with pytest.raises(ValueError, match=r'defaults.bros.registered.llm'):
    host_config.parse(config, bros=('registered',))


@pytest.mark.parametrize(
  ('config', 'reason'),
  [
    ({'defaults': {'bros': []}}, 'defaults.bros must be an object'),
    ({'defaults': {'bros': {'Bad': {}}}}, 'defaults.bros: invalid name'),
    ({'defaults': {'creds': ['github+x']}}, 'defaults: unknown key.*creds'),
    ({'defaults': {'bros': {'listed': {'bros': {}}}}}, 'defaults.bros.listed: unknown key.*bros'),
  ],
)
def test_the_bros_object_belongs_to_defaults_and_every_reader_checks_it(config, reason):
  with pytest.raises(ValueError, match=reason):
    host_config.parse(config, bros=('listed',))


@pytest.mark.parametrize(
  ('config', 'prefix'),
  [
    ({'defaults': {'bros': {'listed': {'grant': ['@']}}}}, 'defaults.bros.listed.grant'),
    ({'defaults': {'bros': {'listed': {'revoke': ['@x for @y']}}}}, 'defaults.bros.listed.revoke'),
    ({'defaults': {'bros': {'listed': {'creds': ['cookies']}}}}, 'defaults.bros.listed.creds'),
    ({'defaults': {'bros': {'listed': {'creds': ['a+b+c']}}}}, 'defaults.bros.listed.creds'),
    ({'homes': {'own': {'limit': ['@x']}}}, 'homes.own.limit'),
    ({'operator': {'revoke': ['@']}}, 'operator.revoke'),
    ({'operator': {'limit': ['@x']}}, 'operator.limit'),
  ],
)
def test_a_parse_refusal_names_its_layer_and_key_once(config, prefix):
  with pytest.raises(ValueError) as failure:
    host_config.parse(config, home='own', bros=('listed',))
  message = str(failure.value)
  assert message.startswith(f'~/.bro.json: {prefix}: ')
  assert message.count('~/.bro.json') == 1


def test_an_ambient_read_names_the_file_once(config_file):
  path = config_file({'defaults': {'grant': ['@']}})
  with pytest.raises(ValueError) as failure:
    host_config.tool_selection(None)
  assert str(failure.value).startswith(f'{path}: defaults.grant: ')
  assert str(failure.value).count(str(path)) == 1


def test_ambient_picks_do_not_require_a_launch_installation_marker(
  config_file, monkeypatch, tmp_path
):
  from bro.workspace import installation

  monkeypatch.setattr(installation, 'ENVIRONMENT', tmp_path / 'credential-only-environment')
  config_file({'user': {'creds': ['github+operator']}})
  assert host_config.tool_selection(None).instances == {'github': 'operator'}


class TestSelection:
  def test_a_named_file_replaces_the_default(self, config_file, tmp_path):
    config_file({'user': {'creds': ['github+default']}})
    named = tmp_path / 'named.json'
    named.write_text(json.dumps({'user': {'creds': ['github+named']}}))
    host_config.select(str(named))

    assert host_config.file() == str(named)
    assert host_config.tool_selection(None).instances == {'github': 'named'}

  def test_none_reads_no_file(self, config_file):
    config_file({'user': {'creds': ['github+default']}})
    host_config.select(None)

    assert host_config.file() is None
    assert host_config.read_value() == {}
    assert host_config.tool_selection(None).instances == {}

  def test_a_named_file_must_exist(self, tmp_path):
    with pytest.raises(ValueError, match='does not exist'):
      host_config.select(str(tmp_path / 'absent.json'))

  def test_a_named_file_removed_after_selection_fails_its_read(self, tmp_path):
    named = tmp_path / 'named.json'
    named.write_text('{}')
    host_config.select(str(named))
    named.unlink()

    with pytest.raises(ValueError, match='does not exist'):
      host_config.read_value()

  def test_an_absent_default_reads_as_empty(self):
    assert host_config.read_value() == {}
