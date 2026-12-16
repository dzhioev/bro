import json
from collections.abc import MutableMapping
from dataclasses import replace
from itertools import product
from typing import ClassVar, NoReturn, cast

import pytest

from bro.authority.authority import Atom, Authority
from bro.authority.oracle_test_helper import evaluate
from bro.authority.patterns import Descriptor
from bro.authority.rules import Refusal, Request
from bro.authority.syntax import parse_layer
from bro.base import credentials, host_config
from bro.base.condition import iff, when
from bro.bro import BaseBro, feature
from bro.harness import Harness
from bro.mcp import MCPServerSpec, ToolLayer, creds
from bro.mission_types import installed_types
from bro.workspace.settings import HomeSettings
from ride.authority_launch import mission_view
from ride.authority_scope import configured_entries, configured_kinds, existence
from ride.bro_worker import BroType
from ride.configuration_snapshot import (
  Configuration,
  ConfigurationSnapshot,
  HarnessConfiguration,
  Installation,
)


def unbuilt() -> NoReturn:
  raise AssertionError('a manifest must not build a server')


def layer(namespace, *required, optional=()):
  return ToolLayer(
    server_specs=(
      MCPServerSpec(namespace, build=unbuilt, needed_secrets=required, optional_secrets=optional),
    )
  )


class Parent(BaseBro):
  name = 'parent'
  tools: ClassVar = [layer('replacement', 'inherited')]


class Child(Parent):
  name = 'child'
  features: ClassVar = {'search': creds.contains('gate')}
  tools: ClassVar = [
    when(feature('search'), layer('replacement', 'active')),
    iff(creds.contains('gate'), layer('choice', 'active'), layer('choice', 'fallback')),
    layer('optional', optional=('optional',)),
  ]
  may_summon = ('other',)
  may_launch = ('webview',)


class Other(BaseBro):
  name = 'other'
  extra_secrets = ('other_key',)


@pytest.fixture
def installation(monkeypatch):
  kinds = frozenset(
    {
      'gate',
      'active',
      'fallback',
      'inherited',
      'optional',
      'other_key',
      'trails',
      'auth',
      'provider_key',
      'cookies',
    }
  )
  registry = {kind: credentials.CredentialKind(name=kind, description=kind) for kind in kinds}
  monkeypatch.setattr(credentials, 'default_registry', lambda: registry)
  monkeypatch.setattr(
    credentials, 'available', lambda name: pytest.fail('material probe during normalization')
  )
  native = Harness('native')
  native._llm_providers = ('echo',)
  auth = Harness('auth')
  auth._llm_providers = ('echo',)
  return Installation(
    {'child': Child(credential_presence=kinds), 'other': Other(credential_presence=kinds)},
    {
      'native': HarnessConfiguration(native, llm_key=True),
      'auth': HarnessConfiguration(auth, auth_kind='auth'),
    },
    kinds,
    {'echo': frozenset({'provider_key'})},
    {name: worker.authority_declaration(kinds) for name, worker in installed_types().items()},
  )


def reading(installation, configuration=None, defaults=None, settings=None):
  configuration = configuration or {}
  defaults_layer = {
    'llm': {'native': 'echo:echo', 'auth': 'echo:echo'},
    **configuration.get('defaults', {}),
  }
  return ConfigurationSnapshot(
    Configuration.parse(
      {**configuration, 'defaults': defaults_layer}, bros=installation.registered_bros
    ),
    defaults or {},
    installation,
    settings=settings or HomeSettings(summon_harness='native'),
  )


def normalized(source, **values):
  return source.rules.normalize(Request('bro', {'target': 'child', **values}), source)


def test_defaults_cover_all_gate_outcomes_without_probing_material(installation):
  source = reading(installation)
  descriptor = normalized(source)
  names = {name.removeprefix('cred.') for name in descriptor.values if name.startswith('cred.')}
  assert {'active', 'fallback', 'inherited'} <= names
  assert 'provider_key' in names
  assert 'auth' not in names
  alternate = normalized(source, harness='auth')
  assert 'cred.auth' in alternate.values and 'cred.provider_key' not in alternate.values
  assert (
    source.installation.declarations['bro']
    .options['talk']
    .domain.contains(descriptor.values['talk'])
  )
  source.rules.use(Authority.top(), descriptor)


def test_only_selected_components_hydrate(installation):
  source = reading(installation)
  descriptor = normalized(source)
  present = frozenset({'gate', 'active', 'fallback', 'inherited', 'provider_key'})
  selected = existence(descriptor, source, present)
  assert 'active' in selected.required
  assert not {'fallback', 'inherited'} & selected.kinds
  selected = existence(descriptor, source, present - {'gate', 'active'})
  assert {'fallback', 'inherited'} <= selected.required
  assert 'active' not in selected.kinds
  with pytest.raises(ValueError, match='missing.*active'):
    existence(descriptor, source, present - {'active'})


def test_optional_pick_absence_and_explicit_instance(installation):
  source = reading(installation)
  descriptor = normalized(source)
  present = frozenset({'fallback', 'inherited', 'provider_key'})
  assert 'optional' not in existence(descriptor, source, present).kinds
  with pytest.raises(ValueError, match='missing.*optional'):
    existence(descriptor, source, present, explicit=frozenset({'optional'}))
  picked = reading(installation, defaults={'optional': 'chosen'})
  with pytest.raises(ValueError, match='missing.*optional'):
    existence(normalized(picked), picked, present)


def test_add_drop_and_explicit_credentials(installation):
  source = reading(installation)
  descriptor = normalized(source, add=frozenset({'cookies'}), drop=frozenset({'gate'}))
  assert 'cred.cookies' in descriptor.values and 'cred.gate' not in descriptor.values
  descriptor = normalized(source, **{'cred.cookies': 'profile'})
  assert descriptor.values['cred.cookies'] == 'profile'
  with pytest.raises(Refusal, match=r'cred.cookies.*bro.drop'):
    normalized(source, drop=frozenset({'cookies'}), **{'cred.cookies': 'profile'})
  for value in (False, 1.5, 0, -1, 'auto'):
    with pytest.raises(Refusal, match='domain check'):
      normalized(source, timeout=value)
  normalized(source, timeout='none')


def test_uninstalled_target_and_harness_fail_only_at_existence(installation):
  source = reading(installation)
  for values in ({'target': 'uninstalled'}, {'harness': 'uninstalled'}):
    descriptor = normalized(source, **values)
    assert 'model' not in descriptor.values
    with pytest.raises(ValueError, match='not installed'):
      existence(descriptor, source, frozenset())
  with pytest.raises(Refusal, match='target must be set'):
    source.rules.normalize(Request('bro'), source)
  for target in ('Has-Caps', 'a_b', ''):
    with pytest.raises(Refusal, match='domain check'):
      normalized(source, target=target)


def test_configured_instances_are_target_harness_provider_scoped(installation):
  source = reading(
    installation,
    {
      'homes': {
        'test-home': {
          'bros': {
            'child': {'creds': ['active+child-secret']},
            'other': {'creds': ['other_key+other-secret']},
          }
        }
      }
    },
  )
  descriptor = normalized(source)
  base = installation.declarations['bro'].base(descriptor, source)
  assert len(configured_entries(source)) == len(installation.credential_kinds) + 2
  atom = Atom('bro', 'cred.active', 'child-secret')
  pair = base.evaluate(atom, descriptor, installation.declarations)
  assert pair.use.matches(descriptor)
  assert pair.give.is_empty
  for target, harness, provider in product(
    ('child', 'other'), ('native', 'auth'), ('echo', 'other-provider')
  ):
    probe = source.rules.partial(
      Request('bro', {'target': target, 'harness': harness, 'provider': provider}), source
    )
    actual = base.evaluate(atom, probe, installation.declarations).use.matches(probe)
    assert actual == (target == 'child' and provider == 'echo')
  other_atom = Atom('bro', 'cred.other_key', 'other-secret')
  assert not base.evaluate(other_atom, descriptor, installation.declarations).use.matches(
    descriptor
  )
  with pytest.raises(Refusal, match='use rule'):
    source.rules.use(base, normalized(source, **{'cred.active': 'foreign'}))


def test_bases_match_finite_evaluator_and_layer_caps_before_grants(installation):
  source = reading(
    installation,
    {
      'defaults': {'revoke': ['webview']},
      'homes': {
        'test-home': {
          'grant': ['webview'],
          'revoke': ['@other'],
          'bros': {'child': {'grant': ['@other']}},
        },
      },
    },
  )
  descriptor = normalized(source)
  mission = source.rules.start(Request('bro', {'target': 'child'}), Authority.top(), source)
  atoms = [
    Atom('bro'),
    Atom('bro', 'placement', 'boxed'),
    Atom('webview'),
    Atom('bro', 'target', 'other'),
    Atom('bro', 'timeout', 'none'),
    Atom('bro', 'cred.active', ''),
    Atom('bro', 'cred.active', 'fresh'),
  ]
  for atom in atoms:
    pair = mission.base.evaluate(atom, descriptor, installation.declarations)
    for probe in (descriptor, Descriptor('webview'), Descriptor('bro', {'target': 'other'})):
      assert pair.use.matches(probe) == evaluate(mission.base, atom, descriptor, probe, give=False)
      assert pair.give.matches(probe) == evaluate(mission.base, atom, descriptor, probe, give=True)
  assert mission.base.evaluate(Atom('webview'), descriptor, installation.declarations).use.matches(
    Descriptor('webview')
  )
  assert mission.base.evaluate(
    Atom('bro', 'target', 'other'), descriptor, installation.declarations
  ).use.matches(Descriptor('bro', {'target': 'other'}))
  assert not mission.base.evaluate(
    Atom('bro', 'target', 'unknown'), descriptor, installation.declarations
  ).use.matches(descriptor)
  source.rules.use(mission.base, normalized(source, target='other'))


def test_operator_caps_and_layer_conflicts(installation):
  source = reading(installation, {'operator': {'revoke': ['@other']}})
  descriptor = normalized(source, target='other')
  with pytest.raises(Refusal, match='use rule'):
    source.rules.use(source.operator(), descriptor)
  with pytest.raises(ValueError, match='grant and revoke'):
    reading(installation, {'defaults': {'grant': ['@other'], 'revoke': ['@other']}})


@pytest.mark.parametrize(
  'defaults', [['consumer_only'], ['consumer_only+one', 'consumer_only+two']]
)
def test_reading_validates_unregistered_default_syntax(tmp_path, installation, defaults):
  (tmp_path / 'creds.json').write_text(json.dumps({'defaults': defaults}))

  with pytest.raises(ValueError):
    ConfigurationSnapshot.take(store=tmp_path, installation=installation)


def test_home_settings_refuse_instance_entries(tmp_path, installation, home_settings_file):
  project = tmp_path / 'project'
  project.mkdir()
  for entry in ('bro.cred=cookies+profile', 'bro.cred=cookies+* to @child'):
    home_settings_file.write_text('grant = [' + json.dumps(entry) + ']')
    with pytest.raises(ValueError, match='credential instances'):
      ConfigurationSnapshot.take(store=tmp_path / 'absent', installation=installation)


def test_other_types_defaults_domains_and_empty_bases(installation):
  source = reading(installation)
  webview = source.rules.start(Request('webview'), Authority.top(), source)
  assert webview.base == Authority()
  source.rules.use(Authority.top(), webview.descriptor)
  with pytest.raises(Refusal, match='requires vnc'):
    source.rules.normalize(Request('webview', {'vnc_port': 2345}), source)
  with pytest.raises(Refusal, match='domain check'):
    source.rules.normalize(Request('webview', {'vnc': True, 'vnc_port': 1023}), source)
  source.rules.normalize(Request('webview', {'vnc': True, 'vnc_port': 2345}), source)
  job = source.rules.start(Request('benchmark'), Authority.top(), source)
  assert job.base == Authority()
  with pytest.raises(Refusal, match='domain check'):
    source.rules.normalize(Request('benchmark', {'timeout': 'none'}), source)


def test_wire_mapping_separates_values_from_content_and_checks_sentinels(installation):
  source = reading(installation)
  worker = installed_types()['bro']
  mapped = worker.option_values(
    {
      'target': 'child',
      'prompt': 'hello',
      'talk': ['worker.question'],
      'timeout': None,
      'pass': ['cookies+profile'],
      'placement': 'unboxed',
    },
    source,
  )
  descriptor = source.rules.normalize(Request('bro', mapped.values), source)
  assert 'prompt' in mapped.content and 'prompt' not in descriptor.values
  assert descriptor.values['timeout'] == 'none'
  assert descriptor.values['placement'] == 'unboxed'
  assert descriptor.values['talk'] == frozenset({'worker.say', 'worker.question'})
  with pytest.raises(Refusal, match='use rule'):
    source.rules.use(source.syntax.layer(parse_layer(grant=['bro', '@child'])).gift, descriptor)
  for fields in (
    {'manual': True, 'timeout': 1},
    {'manual': True, 'placement': 'join'},
    {'placement': 'join', 'into': 'ref'},
    {'unknown': 'value'},
  ):
    with pytest.raises(ValueError):
      worker.option_values(fields, source)
  webview = installed_types()['webview'].option_values(
    {
      'cookies': 'profile',
      'vnc_port': None,
      'allowed_origins': ['https://example.com'],
      'timeout': None,
    },
    source,
  )
  web_descriptor = source.rules.normalize(Request('webview', webview.values), source)
  assert web_descriptor.values['vnc_port'] == 'auto'
  assert 'allowed_origins' in webview.content and 'allowed_origins' not in web_descriptor.values
  benchmark = installed_types()['benchmark'].option_values(
    {'config': 'job.toml', 'timeout': 42}, source
  )
  assert benchmark.content['config'] == 'job.toml'
  assert (
    source.rules.normalize(Request('benchmark', benchmark.values), source).values['timeout'] == 42
  )


def test_export_is_a_guarded_flag_that_needs_its_own_use_permission(installation):
  source = reading(installation)
  worker = installed_types()['bro']
  mapped = worker.option_values({'target': 'child', 'export': True}, source)
  descriptor = source.rules.normalize(Request('bro', mapped.values), source)
  assert descriptor.values['export'] is True
  guarded = frozenset({'export'})
  with pytest.raises(Refusal, match='use rule'):
    source.rules.use(
      source.syntax.layer(parse_layer(grant=['bro', '@child'])).gift,
      descriptor,
      options=guarded,
      start=False,
    )
  source.rules.use(
    source.syntax.layer(parse_layer(grant=['bro.export'])).gift,
    descriptor,
    options=guarded,
    start=False,
  )
  unset = worker.option_values({'target': 'child', 'export': False}, source)
  assert 'export' not in unset.values
  with pytest.raises(ValueError, match='export must be a flag'):
    worker.option_values({'target': 'child', 'export': 'yes'}, source)


def test_joint_commit_refuses_join_even_for_operator(installation):
  source = reading(installation)
  prepared = source.rules.prepare(Request('bro', {'target': 'child'}), Authority.top(), source)
  with pytest.raises(Refusal, match='joint validity check'):
    source.rules.commit(prepared, {'placement': 'join'}, Authority.top(), Authority.top())
  source.rules.commit(prepared, {'placement': 'unboxed'}, Authority.top(), Authority.top())


def test_manifest_union_excludes_impossible_choice_outcomes(installation):
  class NeedsGate(BaseBro):
    name = 'choice-needs-gate'
    tools: ClassVar = [iff(creds.contains('gate'), layer('required', 'gate', 'active'))]

  bro = NeedsGate(credential_presence=installation.credential_kinds)
  harness = installation.harnesses['native'].harness
  assert bro.possible_credential_kinds(harness, installation.credential_kinds) == {'gate', 'active'}
  with pytest.raises(ValueError, match='no condition'):
    bro.credential_manifest(harness, frozenset(), installation.credential_kinds)


def test_configured_lazy_entries_match_eager_at_prepare_and_commit(installation):
  from bro.authority.authority import Entry, Pair, Permission
  from bro.authority.patterns import Pattern, PatternSet

  source = reading(
    installation,
    {
      'homes': {
        'test-home': {
          'bros': {
            'child': {'creds': ['active+child-secret']},
          }
        }
      }
    },
  )
  caller = source.rules.start(Request('bro', {'target': 'child'}), Authority.top(), source)
  passed = Request('bro', {'target': 'child', 'cred.active': 'child-secret'})
  prepared = source.rules.prepare(
    passed, caller.base.join(source.syntax.layer(parse_layer(grant=['@child'])).gift), source
  )
  declaration = installation.declarations['bro']
  pattern = Pattern(
    'bro',
    {
      name: declaration.options[name].domain.singleton(value)
      for name, value in {'target': 'child', 'harness': 'native', 'provider': 'echo'}.items()
    },
    frozenset({'target', 'harness', 'provider'}),
  )
  permission = Permission(
    'bro', 'cred.active', declaration.options['cred.active'].domain.singleton('child-secret')
  )
  eager = Authority((Entry(permission, Pair(PatternSet((pattern,)))),))
  lazy = Authority(
    tuple(entry for entry in configured_entries(source) if entry.permission == permission)
  )
  for values in (
    {},
    {'target': 'child'},
    {'target': 'child', 'harness': 'native'},
    {'target': 'child', 'harness': 'native', 'provider': 'echo'},
  ):
    descriptor = Descriptor('bro', {**values, 'cred.active': 'child-secret'})
    atom = Atom('bro', 'cred.active', 'child-secret')
    assert lazy.evaluate(atom, descriptor, installation.declarations).use.matches(
      descriptor, prepare=True
    )
    assert eager.evaluate(atom, descriptor, installation.declarations).use.matches(
      descriptor, prepare=True
    )
  source.rules.commit(
    prepared,
    {'harness': 'native'},
    caller.base.join(source.syntax.layer(parse_layer(grant=['@child'])).gift),
    Authority.top(),
  )
  with pytest.raises(Refusal, match='use rule'):
    source.rules.commit(
      prepared,
      {'target': 'other'},
      caller.base.join(source.syntax.layer(parse_layer(grant=['@child', '@other'])).gift),
      Authority.top(),
    )


def test_authorized_missing_target_reaches_existence(installation):
  source = reading(installation)
  mission = source.rules.start(Request('bro', {'target': 'uninstalled'}), Authority.top(), source)
  assert not any(name.startswith('cred.') for name in mission.descriptor.values)
  with pytest.raises(ValueError, match='target.*not installed'):
    existence(mission.descriptor, source, frozenset())


def test_drop_wins_over_add_during_hydration(installation):
  source = reading(installation)
  descriptor = normalized(source, add=frozenset({'cookies'}), drop=frozenset({'cookies'}))
  selected = existence(descriptor, source, frozenset({'fallback', 'inherited', 'provider_key'}))
  assert 'cookies' not in selected.kinds


def test_explicit_presence_never_initializes_ambient_store(installation, monkeypatch):
  monkeypatch.setattr(credentials, 'default_store', lambda: pytest.fail('ambient store opened'))
  child = Child(
    credential_presence=installation.credential_kinds,
    credential_kinds=installation.credential_kinds,
  )
  assert child.possible_credential_kinds(
    installation.harnesses['native'].harness, installation.credential_kinds
  )


def recipe_reading(installation, harness, spec):
  from bro.llm.providers import format_recipe

  driver = Harness(harness)
  driver._llm_providers = (spec.TYPE,)
  installed = replace(
    installation,
    harnesses={harness: HarnessConfiguration(driver, llm_key=True)},
    provider_needs={spec.TYPE: frozenset({'provider_key'})},
  )
  return reading(installed, {'defaults': {'llm': {harness: format_recipe(spec)}}})


def test_cheatsheet_examples_use_shipped_configuration_and_permission_grammar():
  import re
  import shlex

  from bro import reference
  from bro.authority.syntax import Syntax

  kinds = frozenset(credentials.default_registry())
  syntax = Syntax(
    {name: worker.authority_declaration(kinds) for name, worker in installed_types().items()},
    kinds,
  )
  text = (reference.DIRECTORY / 'permissions_cheatsheet.md').read_text()
  for language, body in re.findall(r'```(\w+)\n(.*?)```', text, re.DOTALL):
    if language == 'json':
      data = json.loads(body)
      bros = {
        bro
        for section in (data.get('defaults', {}), *data.get('homes', {}).values())
        for bro in section.get('bros', {})
      }
      for home in data.get('homes', {}) or {'test-home': {}}:
        configuration = Configuration.parse(data, home=home, bros=bros)
        syntax.layer(configuration.operator)
        for section in (configuration.defaults, configuration.home):
          syntax.layer(section.policy.layer)
          for policy in section.bros.values():
            syntax.layer(policy.layer)
    elif language == 'sh':
      for line in body.splitlines():
        words = shlex.split(line)
        for index, word in enumerate(words):
          if word in ('--grant', '--revoke', '--limit'):
            entries = {'grant': [], 'revoke': [], 'limit': []}
            entries[word[2:]] = [words[index + 1]]
            syntax.layer(
              parse_layer(grant=entries['grant'], revoke=entries['revoke'], limit=entries['limit'])
            )
          elif word in ('--pass', '--cred'):
            syntax.layer(parse_layer(grant=['bro.cred=' + words[index + 1]]))


def test_cheatsheet_shell_examples_parse_without_running_commands(monkeypatch):
  import importlib
  import re
  import shlex

  from bro import reference
  from bro.base.args import Parser

  class Captured(BaseException):
    def __init__(self, parser):
      self.parser = parser

  def capture(parser, argv):
    raise Captured(parser)

  commands = {
    'ride': 'ride.cli',
    'summon': 'bro.summon',
    'webview': 'bro.webview.cli',
    'benchmark-run': 'bro.bench.run',
  }
  text = (reference.DIRECTORY / 'permissions_cheatsheet.md').read_text()
  for body in re.findall(r'```sh\n(.*?)```', text, re.DOTALL):
    for line in body.splitlines():
      words = shlex.split(line)
      module = importlib.import_module(commands[words[0]])
      with monkeypatch.context() as context:
        context.setattr(Parser, 'parse', capture)
        with pytest.raises(Captured) as captured:
          module.main(words)
      captured.value.parser.parse(words)


def grown(installation, count):
  """The installation with `count` more targets, harnesses, and providers, all configured alike."""
  native = installation.harnesses['native']
  return replace(
    installation,
    bros={
      **installation.bros,
      **{
        f'extra{index}': type(f'Extra{index}', (Other,), {'name': f'extra{index}'})(
          credential_presence=installation.credential_kinds
        )
        for index in range(count)
      },
    },
    harnesses={
      **installation.harnesses,
      **{f'native{index}': native for index in range(count)},
    },
    provider_needs={
      **installation.provider_needs,
      **{f'echo{index}': frozenset({'provider_key'}) for index in range(count)},
    },
  )


def test_configured_authority_agrees_with_configured_kinds_on_every_start(installation):
  installation = grown(installation, 2)
  source = reading(
    installation,
    {'homes': {'test-home': {'bros': {'child': {'creds': ['active+child-secret']}}}}},
  )
  authority = Authority(configured_entries(source))
  types = tuple(installation.declarations)
  for target, harness, provider in product(
    installation.bros, installation.harnesses, installation.provider_needs
  ):
    start = source.rules.partial(
      Request('bro', {'target': target, 'harness': harness, 'provider': provider}), source
    )
    held = configured_kinds(target, harness, provider, source)
    for kind in installation.credential_kinds:
      for instance in {source.picks(name).get(kind, '') for name in installation.bros}:
        atom = Atom('bro', f'cred.{kind}', instance)
        expected = kind in held and source.picks(target).get(kind, '') == instance
        assert authority.evaluate(atom, start, types).use.matches(start) == expected
        assert evaluate(authority, atom, start, start, give=False) == expected


def test_growing_an_axis_or_value_set_does_not_grow_entries_or_rendered_size(installation):
  sizes = {}
  for count in (0, 4):
    source = reading(grown(installation, count))
    mission = source.rules.start(Request('bro', {'target': 'child'}), Authority.top(), source)
    view = mission_view(mission)
    sizes[count] = (
      len(configured_entries(source)),
      len(json.dumps(view['permits'])),
      len(json.dumps(view['authority'])),
    )
  assert sizes[0] == sizes[4]


def test_later_starts_under_a_reading_do_no_per_target_work(installation, monkeypatch):
  source = reading(grown(installation, 6))
  start = Request('bro', {'target': 'child'})
  source.rules.start(start, Authority.top(), source)
  calls = []
  picks = ConfigurationSnapshot.picks
  monkeypatch.setattr(
    ConfigurationSnapshot, 'picks', lambda self, target: calls.append(target) or picks(self, target)
  )
  source.rules.start(start, Authority.top(), source)
  assert len(calls) <= len(installation.credential_kinds)


def test_unset_harness_does_not_prevent_reading_or_explicit_summons(installation):
  source = ConfigurationSnapshot(Configuration.parse({}), {}, installation)
  with pytest.raises(ValueError, match='no recipe'):
    normalized(source, harness='native')
  with pytest.raises(ValueError, match='set "summon-harness" or "harness"'):
    normalized(source)


def test_summon_falls_back_to_the_child_stack_harness(installation):
  source = reading(
    installation,
    {
      'defaults': {'harness': 'auth'},
      'homes': {'test-home': {'bros': {'child': {'harness': 'native'}}}},
    },
    settings=HomeSettings(harness='auth'),
  )
  assert normalized(source).values['harness'] == 'native'
  assert normalized(source, target='other').values['harness'] == 'auth'


def test_summon_harness_in_any_layer_wins_over_the_harness_fallback(installation):
  source = reading(
    installation,
    {'homes': {'test-home': {'bros': {'child': {'harness': 'auth'}}}}},
    settings=HomeSettings(summon_harness='native'),
  )
  assert normalized(source).values['harness'] == 'native'


def test_passthrough_cannot_be_overridden_or_set_on_a_manual_start(installation):
  source = reading(installation)
  from bro.authority.rules import Override

  requested = Request('bro', {'target': 'child', 'passthrough': True})
  descriptor = source.rules.normalize(requested, source)
  source.rules.use(source.operator(), descriptor)
  mission = source.rules.start(requested, source.operator(), source)
  with pytest.raises(Refusal, match='not overridable'):
    source.rules.override(mission, Override(values={'passthrough': True}), source.operator())
  with pytest.raises(ValueError, match='launch-owned.*passthrough'):
    BroType.option_values({'target': 'child', 'manual': True, 'passthrough': True}, source)
  with pytest.raises(ValueError, match='passthrough.*flag'):
    BroType.option_values({'target': 'child', 'passthrough': 1}, source)


def test_layer_winners_are_per_harness_for_roots_and_summons(installation):
  from ride.authority_scope import checked_recipe, resolve_recipe

  source = ConfigurationSnapshot(
    Configuration.parse(
      {
        'defaults': {
          'harness': 'auth',
          'summon-harness': 'native',
          'llm': {'native': 'echo:echo', 'auth': 'echo:auth+passthrough'},
        },
        'homes': {'test-home': {'bros': {'child': {'llm': {'native': 'echo:child+passthrough'}}}}},
      }
    ),
    {},
    installation,
    settings=HomeSettings(
      harness='native', summon_harness='auth', llm={'native': 'echo:settings+passthrough'}
    ),
  )
  assert source.resolve_harness(target='child') == 'auth'
  root = resolve_recipe(source, 'child', 'auth')
  assert root.recipe.dump()['model'] == 'auth' and root.source == 'defaults'
  requested = Request('bro', {'target': 'child'})
  descriptor = source.rules.normalize(requested, source)
  child = resolve_recipe(source, 'child', cast(str, descriptor.values['harness']))
  assert child.recipe.dump()['model'] == 'child'
  assert child.source == 'homes.test-home.bros.child'
  assert checked_recipe(descriptor, source).recipe == child.recipe
  assert resolve_recipe(source, 'other', 'native').source == 'defaults'


@pytest.mark.parametrize('part', ['defaults', 'bro', 'settings'])
def test_owned_recipes_bind_even_when_no_start_uses_them(installation, part):
  config = (
    {'defaults': {'llm': {'native': 'echo:echo,invalid=field'}}}
    if part == 'defaults'
    else {
      'homes': {'test-home': {'bros': {'other': {'llm': {'native': 'echo:echo,invalid=field'}}}}}
    }
  )
  with pytest.raises(ValueError, match=r'(defaults|other|home settings).llm.native.*invalid'):
    if part == 'settings':
      ConfigurationSnapshot(
        Configuration.parse({}),
        {},
        installation,
        settings=HomeSettings(llm={'native': 'echo:echo,invalid=field'}),
      )
    else:
      reading(installation, config)


@pytest.mark.parametrize(
  ('entry', 'key'),
  [
    ({'harness': 'uninstalled'}, 'harness'),
    ({'grant': ['@uninstalled']}, 'grant'),
    ({'revoke': ['@uninstalled']}, 'revoke'),
    ({'grant': ['uninstalled-type']}, 'grant'),
    ({'grant': ['bro.uninstalled']}, 'grant'),
    ({'grant': ['bro.cred=uninstalled+instance']}, 'grant'),
    ({'limit': ['@child for @uninstalled']}, 'limit'),
    ({'grant': ['bro.add=[uninstalled]']}, 'grant'),
    ({'revoke': ['bro.drop=[uninstalled]']}, 'revoke'),
    ({'creds': ['uninstalled+instance']}, 'creds'),
    ({'llm': {'native': 'uninstalled:model'}}, 'llm.native'),
  ],
)
def test_a_shared_bro_entry_is_validated_in_full_even_when_shadowed(installation, entry, key):
  shadowing = {'harness': 'native', 'llm': {'native': 'echo:echo'}}
  with pytest.raises(ValueError) as failure:
    reading(
      installation,
      {
        'defaults': {'bros': {'child': entry}},
        'homes': {'test-home': {'bros': {'child': shadowing}}},
      },
    )
  message = str(failure.value)
  assert message.startswith(f'~/.bro.json: defaults.bros.child.{key}: ')
  assert 'uninstalled' in message and message.count('~/.bro.json') == 1
  assert message.count('belongs in') == 1
  assert message.endswith('belongs in their homes.<home>.bros.child')


def test_a_defaults_failure_points_at_the_home_entries(installation):
  with pytest.raises(ValueError) as failure:
    reading(installation, {'defaults': {'grant': ['@uninstalled']}})
  message = str(failure.value)
  assert message.startswith('~/.bro.json: defaults.grant: ')
  assert message.endswith('belongs in their homes.<home>')


@pytest.mark.parametrize(
  ('named', 'summon_harness', 'model'),
  [('default', 'auth', 'host'), ('file', 'native', 'named'), ('none', 'native', 'echo')],
)
def test_a_launch_names_the_configuration_its_tree_reads(
  tmp_path, monkeypatch, installation, home_settings_file, named, summon_harness, model
):
  home_settings_file.write_text('summon-harness = "native"\n[llm]\nnative = "echo:echo"\n')
  host = tmp_path / 'host.json'
  host.write_text(
    json.dumps(
      {
        'defaults': {'summon-harness': 'auth'},
        'homes': {'test-home': {'bros': {'child': {'llm': {'native': 'echo:host+passthrough'}}}}},
      }
    )
  )
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(host))
  file = tmp_path / 'named.json'
  file.write_text(
    json.dumps(
      {'homes': {'test-home': {'bros': {'child': {'llm': {'native': 'echo:named+passthrough'}}}}}}
    )
  )
  if named != 'default':
    host_config.select(str(file) if named == 'file' else None)
  from ride.authority_scope import resolve_recipe

  source = ConfigurationSnapshot.take(store=tmp_path / 'store', installation=installation)

  assert source.resolve_harness(target='child', summon=True) == summon_harness
  assert resolve_recipe(source, 'child', 'native').recipe.dump()['model'] == model


def test_a_named_configuration_names_itself_in_refusals(tmp_path, installation):
  file = tmp_path / 'named.json'
  file.write_text(json.dumps({'defaults': {'grant': ['@uninstalled']}}))
  host_config.select(str(file))

  with pytest.raises(ValueError) as failure:
    ConfigurationSnapshot.take(store=tmp_path / 'store', installation=installation)
  assert str(failure.value).startswith(f'{file}: defaults.grant: ')


def test_a_launch_reading_no_configuration_points_only_at_the_home_settings(
  tmp_path, installation, home_settings_file
):
  host_config.select(None)
  source = ConfigurationSnapshot.take(store=tmp_path / 'store', installation=installation)

  with pytest.raises(ValueError, match=r'set "harness" in the home settings$'):
    source.resolve_harness(target='child')


def test_an_installation_layer_failure_names_its_key_once_without_a_pointer(installation):
  with pytest.raises(ValueError) as failure:
    reading(
      installation, {'homes': {'test-home': {'bros': {'child': {'grant': ['@uninstalled']}}}}}
    )
  message = str(failure.value)
  assert message.startswith('~/.bro.json: homes.test-home.bros.child.grant: ')
  assert message.count('~/.bro.json') == 1 and 'uninstalled' in message and ';' not in message


@pytest.mark.parametrize(
  ('entry', 'reason'),
  [
    ({'llm': []}, 'defaults.bros.child.llm must be an object'),
    ({'harness': 'Bad'}, 'defaults.bros.child.harness: invalid name'),
    ({'summon-depth': -1}, 'defaults.bros.child.summon-depth must be a non-negative integer'),
    ({'unknown': []}, 'defaults.bros.child: unknown key(s): unknown'),
    ({'default-bro': 'other'}, 'defaults.bros.child: unknown key(s): default-bro'),
    ({'bros': {}}, 'defaults.bros.child: unknown key(s): bros'),
    (
      {'grant': ['webview'], 'revoke': ['webview']},
      'defaults.bros.child.revoke: cannot grant and revoke',
    ),
    ({'grant': ['webview for @*']}, 'defaults.bros.child.grant: '),
    ({'grant': ['bro.target="bad name"']}, 'defaults.bros.child.grant: '),
    ({'grant': ['bro.add=["Bad Kind"]']}, 'defaults.bros.child.grant: '),
    ({'grant': ['bro.add=uninstalled']}, 'defaults.bros.child.grant: '),
    ({'grant': ['bro.target=[uninstalled]']}, 'defaults.bros.child.grant: '),
  ],
)
def test_a_failure_every_installation_finds_alike_carries_no_pointer(installation, entry, reason):
  with pytest.raises(ValueError) as failure:
    reading(installation, {'defaults': {'bros': {'child': entry}}})
  assert reason in str(failure.value)
  assert 'belongs in' not in str(failure.value)


def test_a_shared_bro_entry_of_an_unregistered_bro_is_neither_read_nor_checked(installation):
  source = reading(
    installation,
    {'defaults': {'bros': {'absent': {'grant': ['@missing'], 'llm': [], 'unknown': 1}}}},
  )
  assert source.bro_layers('child') == ()
  source.rules.start(Request('bro', {'target': 'child'}), Authority.top(), source)
  with pytest.raises(ValueError, match=r'defaults.bros: invalid name'):
    reading(installation, {'defaults': {'bros': {'Bad': {}}}})


def test_a_registered_but_unavailable_bro_keeps_its_entries_and_references(installation):
  installed = replace(installation, unavailable_bros={'broken': 'import failed'})
  source = reading(
    installed,
    {
      'defaults': {'bros': {'broken': {'summon-depth': 0}, 'child': {'grant': ['@broken']}}},
      'homes': {
        'test-home': {
          'default-bro': 'broken',
          'limit': ['@child for @broken'],
          'bros': {'broken': {'summon-depth': 1}},
        }
      },
    },
  )
  assert [policy.source for policy in source.bro_layers('broken')] == [
    'defaults.bros.broken',
    'homes.test-home.bros.broken',
  ]
  source.rules.start(Request('bro', {'target': 'child'}), Authority.top(), source)
  with pytest.raises(ValueError, match="bro 'broken' is unavailable: import failed"):
    source.rules.start(Request('bro', {'target': source.default_bro}), Authority.top(), source)
  with pytest.raises(ValueError, match=r'defaults.bros.broken.grant'):
    reading(installed, {'defaults': {'bros': {'broken': {'grant': ['@missing']}}}})


def test_another_homes_section_is_never_read(installation):
  source = reading(
    installation,
    {
      'homes': {
        'other-home': {
          'broken': True,
          'grant': ['@missing'],
          'bros': {
            'child': {'grant': ['@missing'], 'revoke': ['@other'], 'harness': 'missing'},
            'absent': None,
          },
        }
      }
    },
  )
  assert source.bro_layers('child') == ()
  mission = source.rules.start(Request('bro', {'target': 'child'}), Authority.top(), source)
  assert mission.authority.evaluate(
    Atom('bro', 'target', 'other'), Descriptor('bro'), installation.declarations
  ).use.matches(Descriptor('bro', {'target': 'other'}))


def test_the_installation_bro_entry_follows_the_shared_one(installation):
  from ride.authority_scope import resolve_recipe

  source = reading(
    installation,
    {
      'defaults': {
        'bros': {
          'child': {
            'harness': 'auth',
            'summon-harness': 'auth',
            'llm': {'native': 'echo:shared+passthrough'},
            'creds': ['cookies+shared', 'active+shared'],
          }
        }
      },
      'homes': {
        'test-home': {
          'harness': 'native',
          'bros': {
            'child': {
              'harness': 'native',
              'llm': {'native': 'echo:own+passthrough'},
              'creds': ['cookies+own'],
            }
          },
        }
      },
    },
  )
  assert [policy.source for policy in source.layers('child')][-2:] == [
    'defaults.bros.child',
    'homes.test-home.bros.child',
  ]
  assert source.resolve_harness(target='child') == 'native'
  assert source.resolve_harness(target='child', summon=True) == 'auth'
  assert source.resolve_harness(target='other') == 'native'
  assert source.picks('child')['cookies'] == 'own'
  assert source.picks('child')['active'] == 'shared'
  assert 'cookies' not in source.picks('other')
  resolved = resolve_recipe(source, 'child', 'native')
  assert resolved.source == 'homes.test-home.bros.child'
  assert resolved.recipe.dump()['model'] == 'own'
  source.rules.start(Request('bro', {'target': 'child'}), Authority.top(), source)


def test_the_installation_bro_entry_revokes_a_shared_grant(installation):
  shared = {'defaults': {'bros': {'other': {'grant': ['webview']}}}}
  source = reading(
    installation, {**shared, 'homes': {'test-home': {'bros': {'other': {'revoke': ['webview']}}}}}
  )
  mission = source.rules.start(Request('bro', {'target': 'other'}), Authority.top(), source)
  assert mission.authority.evaluate(
    Atom('webview'), Descriptor('webview'), installation.declarations
  ).use.is_empty
  granted = reading(installation, shared)
  mission = granted.rules.start(Request('bro', {'target': 'other'}), Authority.top(), granted)
  assert mission.authority.evaluate(
    Atom('webview'), Descriptor('webview'), installation.declarations
  ).use.matches(Descriptor('webview'))


def test_other_homes_are_not_read_and_missing_harness_recipes_are_grammar_only(installation):
  source = reading(
    installation,
    {
      'homes': {'unrelated': {'broken': True, 'bros': {'other': None}}},
      'defaults': {'llm': {'native': 'echo:echo', 'absent': 'uninstalled:model,unknown=value'}},
    },
  )
  source.rules.start(Request('bro', {'target': 'child'}), Authority.top(), source)


@pytest.mark.parametrize(
  'entry',
  [
    {'default-bro': 'missing'},
    {'bros': {'missing': {}}},
    {'grant': ['@missing']},
    {'creds': ['missing+instance']},
    {'harness': 'missing'},
  ],
)
def test_owned_home_unknown_values_refuse_every_launch(installation, entry):
  with pytest.raises(ValueError, match='homes.test-home'):
    reading(installation, {'homes': {'test-home': entry}})


def test_reading_freezes_the_home_stack(tmp_path, monkeypatch, installation, home_settings_file):
  home_settings_file.write_text('summon-harness = "native"\n[llm]\nnative = "echo:echo"\n')
  config = {
    'homes': {
      'test-home': {
        'default-bro': 'other',
        'summon-depth': 0,
        'bros': {'child': {'llm': {'native': 'echo:chosen+passthrough'}}},
      }
    }
  }
  host = tmp_path / 'host.json'
  host.write_text(json.dumps(config))
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(host))
  source = ConfigurationSnapshot.take(installation=installation)
  config['homes']['test-home']['bros']['child']['llm']['native'] = 'uninstalled:model'
  host.write_text(json.dumps(config))
  from ride.authority_scope import resolve_recipe

  assert resolve_recipe(source, 'child', 'native').recipe.dump()['model'] == 'chosen'
  assert source.default_bro == 'other' and source.root_allowance('other').value == 0
  with pytest.raises(TypeError):
    cast(MutableMapping, source.layers('child')[-1].config.llm)['native'] = 'echo:changed'


@pytest.mark.parametrize(
  'config',
  [
    {'user': {'creds': ['missing+profile']}},
    {'user': {'tools': {'example.command': {'creds': ['missing+profile']}}}},
    {'operator': {'revoke': ['@missing']}},
    {'operator': {'revoke': ['bro.missing=value']}},
  ],
)
def test_owned_user_and_operator_values_are_validated_with_their_layer(installation, config):
  with pytest.raises(ValueError, match='(user|operator).*missing'):
    reading(installation, config)


@pytest.mark.parametrize('harness', ['native', 'uninstalled'])
def test_explicit_harness_existence_is_not_exposed_before_authorization(installation, harness):
  source = reading(installation)
  with pytest.raises(Refusal, match='use rule: bro:'):
    source.rules.start(Request('bro', {'target': 'child', 'harness': harness}), Authority(), source)


def test_explicit_text_replaces_configured_fields_whole(installation):
  from bro.openai.declaration import Recipe as OpenAIRecipe
  from ride.authority_scope import checked_recipe, option_values, resolve_recipe

  source = recipe_reading(
    installation,
    'native',
    OpenAIRecipe(model='gpt-5.6-terra', reasoning_effort='high', compact_threshold=12345),
  )
  text = 'openai:gpt-6.1-sol'
  mapped = option_values({'target': 'child', 'harness': 'native', 'llm': text}, source)
  request = Request('bro', mapped.values)
  descriptor = source.rules.normalize(request, source)
  recipe = checked_recipe(descriptor, source, (mapped.content['llm'], 'summon llm')).recipe
  assert isinstance(recipe, OpenAIRecipe)
  assert recipe.model == 'gpt-6.1-sol'
  assert recipe.reasoning_effort is None and recipe.compact_threshold is None
  assert resolve_recipe(source, 'child', 'native', (text, 'summon llm')).source == 'summon llm'


def test_configured_model_cap_refuses_without_selecting_another_model(installation):
  from bro.openai.declaration import Recipe as OpenAIRecipe

  source = recipe_reading(installation, 'native', OpenAIRecipe(model='gpt-6.1-sol'))
  cap = source.syntax.layer(parse_layer(revoke=['bro.model=gpt-6.1-sol'])).cap
  with pytest.raises(Refusal, match='use rule: bro.model'):
    source.rules.start(Request('bro', {'target': 'child'}), Authority.top().meet(cap), source)


@pytest.mark.parametrize(
  'option,value', [('provider', 'other'), ('model', 'different'), ('passthrough', True)]
)
def test_admission_refuses_a_descriptor_that_differs_from_the_recipe(installation, option, value):
  from ride.authority_scope import checked_recipe

  source = reading(installation)
  request = Request('bro', {'target': 'child'})
  descriptor = source.rules.normalize(request, source)
  altered = Descriptor('bro', {**descriptor.values, option: value})
  with pytest.raises(ValueError, match=f'descriptor {option} differs'):
    checked_recipe(altered, source)


@pytest.mark.parametrize(
  ('settings_depth', 'defaults_depth', 'home_depth', 'expected'),
  [(None, None, None, None), (5, None, None, 5), (5, 4, None, 4), (5, 4, 3, 3), (5, 4, 0, 0)],
)
def test_root_allowance_uses_the_last_general_layer(
  installation, settings_depth, defaults_depth, home_depth, expected
):
  from bro.base.configs import DEFAULT_SUMMON_DEPTH

  source = reading(
    installation,
    {
      'defaults': {} if defaults_depth is None else {'summon-depth': defaults_depth},
      'homes': {'test-home': {} if home_depth is None else {'summon-depth': home_depth}},
    },
    settings=HomeSettings(summon_depth=settings_depth),
  )
  assert source.root_allowance('child').value == (
    DEFAULT_SUMMON_DEPTH if expected is None else expected
  )


@pytest.mark.parametrize(
  ('shared_cap', 'own_cap', 'expected'), [(0, None, 0), (0, 8, 3), (8, 0, 0), (None, 1, 1)]
)
def test_bro_cap_last_wins_and_never_raises_the_received_allowance(
  installation, shared_cap, own_cap, expected
):
  source = reading(
    installation,
    {
      'defaults': {
        'summon-depth': 3,
        'bros': {'child': {} if shared_cap is None else {'summon-depth': shared_cap}},
      },
      'homes': {
        'test-home': {'bros': {'child': {} if own_cap is None else {'summon-depth': own_cap}}}
      },
    },
  )
  assert source.root_allowance('child').value == expected
  parent = source.root_allowance('other')
  assert source.child_allowance(parent, Descriptor('bro', {'target': 'child'})).value == min(
    parent.value - 1, expected
  )


def test_bro_cap_lowers_the_subtree_even_with_generations_left(installation):
  source = reading(
    installation,
    {
      'defaults': {'summon-depth': 7},
      'homes': {'test-home': {'bros': {'child': {'summon-depth': 1}}}},
    },
  )
  child = source.child_allowance(
    source.root_allowance('other'), Descriptor('bro', {'target': 'child'})
  )
  assert child.value == 1
  grandchild = source.child_allowance(child, Descriptor('bro', {'target': 'other'}))
  assert grandchild.value == 0
  with pytest.raises(ValueError, match=r'allowance 0.*homes.test-home.bros.child.summon-depth=1'):
    grandchild.check(Descriptor('webview'))


@pytest.mark.parametrize('boundary', ['unbounded', 'revoke', 'limit'])
def test_recorded_configured_base_keeps_layer_bounds(installation, boundary):
  from bro.authority.records import dump_authority, load_authority
  from ride.authority_launch import prepare_start

  scope = 'bro.cred=active+work'
  layer = {
    'unbounded': {},
    'revoke': {'revoke': [scope]},
    'limit': {'limit': [f'{scope} for @other']},
  }[boundary]
  snapshot = reading(
    installation, {'homes': {'test-home': {'bros': {'child': {'creds': ['active+work'], **layer}}}}}
  )
  request = Request('bro', {'target': 'child'})
  prepared = prepare_start(snapshot, request)
  restored = load_authority(json.loads(json.dumps(prepared.base)), snapshot.syntax)
  assert dump_authority(restored, prepared.descriptor) == prepared.base
  for configured in (None, {}, {'active': 'work'}, {'active': 'other'}):
    probe = replace(prepared.descriptor, configured=configured)
    permission = Atom('bro', 'cred.active', 'work')
    allowed = restored.evaluate(permission, probe, snapshot.rules.types).use
    assert allowed.matches(probe) == (boundary == 'unbounded' and configured == {'active': 'work'})
    assert allowed.matches(probe, prepare=True) == (
      boundary == 'unbounded' and (configured is None or configured == {'active': 'work'})
    )


def test_snapshot_does_not_treat_an_unreadable_source_as_missing(
  installation, tmp_path, monkeypatch
):
  source = tmp_path / 'config'
  source.mkdir()
  monkeypatch.setattr(host_config, 'HOST_CONFIG_FILE', str(source))
  with pytest.raises(ValueError, match=str(source)):
    ConfigurationSnapshot.take(store=tmp_path / 'store', installation=installation)
