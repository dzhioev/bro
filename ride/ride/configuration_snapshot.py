"""A root's frozen sources and installation for use/give declarations."""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

from bro.authority.authority import Authority
from bro.authority.patterns import Descriptor
from bro.authority.rules import Declaration, Rules
from bro.authority.syntax import (
  Layer,
  ParsedEntry,
  Syntax,
  UnregisteredName,
  ValueExpression,
  parse_layer,
)
from bro.base import credentials, host_config, log
from bro.bro import BaseBro
from bro.harness import Harness
from bro.llm import providers
from bro.workspace.installation import installation_home
from bro.workspace.settings import HomeSettings, home_settings


def _object(value: object, where: str, allowed: set[str] | None = None) -> dict[str, Any]:
  if not isinstance(value, dict):
    raise ValueError(f'{where} must be an object')
  if allowed is not None and value.keys() - allowed:
    raise ValueError(f'{where}: unknown keys {sorted(value.keys() - allowed)}')
  return value


def _names_instance(entry: ParsedEntry) -> bool:
  options = [entry.permission.option]
  options.extend(
    condition.option
    for pattern in (*(entry.use or ()), *(entry.give or ()))
    for condition in pattern.conditions
  )
  return any(option is not None and option.startswith('cred.') for option in options)


@dataclass(frozen=True)
class Policy:
  """One configuration layer: `shared` marks a layer every installation reads, `bro` a bro entry's bro."""

  config: host_config.ConfigLayer = host_config.ConfigLayer()
  source: str = ''
  shared: bool = False
  bro: str | None = None
  home_settings: bool = False

  layer: Layer = field(init=False)
  picks: Mapping[str, str] = field(init=False)

  def __post_init__(self) -> None:
    object.__setattr__(
      self,
      'layer',
      parse_layer(grant=self.config.grant, revoke=self.config.revoke, limit=self.config.limit),
    )
    object.__setattr__(self, 'picks', MappingProxyType(self.config.selection))


@dataclass(frozen=True)
class SectionPolicy:
  policy: Policy
  bros: Mapping[str, Policy]

  def __post_init__(self) -> None:
    object.__setattr__(self, 'bros', MappingProxyType(dict(self.bros)))

  @classmethod
  def of(cls, section: host_config.Section, source: str, *, shared: bool) -> SectionPolicy:
    return cls(
      Policy(section.layer, source, shared=shared),
      {
        bro: Policy(config, f'{source}.bros.{bro}', shared=shared, bro=bro)
        for bro, config in section.bros.items()
      },
    )


@dataclass(frozen=True)
class Configuration:
  defaults: SectionPolicy
  home: SectionPolicy
  operator: Layer
  user: tuple[Policy, ...] = ()
  # The file the configuration was read from, as messages name it; None when none was read.
  source: str | None = '~/.bro.json'

  @classmethod
  def parse(
    cls,
    value: object,
    *,
    source: str = '~/.bro.json',
    home: str | None = None,
    bros: Collection[str] | None = None,
  ) -> Configuration:
    """Read `value` from `source` for an installation of `home` registering `bros`, by default this one's."""
    home = installation_home() if home is None else home
    if bros is None:
      from bro import registry

      bros = registry.known_names()
    parsed = host_config.parse(value, source=source, home=home, bros=bros)
    user = [
      Policy(
        host_config.ConfigLayer(
          creds=tuple(f'{kind}+{instance}' for kind, instance in parsed.user.credentials.items())
        ),
        'user',
      )
    ]
    user.extend(
      Policy(
        host_config.ConfigLayer(
          creds=tuple(f'{kind}+{instance}' for kind, instance in picks.items())
        ),
        f'user.tools.{command}',
      )
      for command, picks in parsed.user.tools.items()
    )
    return cls(
      SectionPolicy.of(parsed.defaults, 'defaults', shared=True),
      SectionPolicy.of(parsed.home, f'homes.{home}', shared=False),
      parsed.operator,
      tuple(user),
      source,
    )


@dataclass(frozen=True)
class HarnessConfiguration:
  harness: Harness
  auth_kind: str | None = None
  llm_key: bool = False


@dataclass(frozen=True)
class Installation:
  bros: Mapping[str, BaseBro]
  harnesses: Mapping[str, HarnessConfiguration]
  credential_kinds: frozenset[str]
  provider_needs: Mapping[str, frozenset[str]]
  declarations: Mapping[str, Declaration]
  unavailable_harnesses: Mapping[str, str] = field(default_factory=dict)
  unavailable_bros: Mapping[str, str] = field(default_factory=dict)
  unavailable_providers: Mapping[str, str] = field(default_factory=dict)

  def __post_init__(self) -> None:
    for name in (
      'bros',
      'harnesses',
      'provider_needs',
      'declarations',
      'unavailable_harnesses',
      'unavailable_bros',
      'unavailable_providers',
    ):
      object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))

  @classmethod
  def take(cls) -> Installation:
    from bro import registry
    from bro.mission_types import installed_types
    from ride.harness import get_harness, installed_harness_names

    kinds = frozenset(credentials.default_registry())
    bros: dict[str, BaseBro] = {}
    unavailable_bros: dict[str, str] = {}
    for name in registry.known_names():
      try:
        bros[name] = registry.get_class(name)(credential_presence=kinds, credential_kinds=kinds)
      except Exception as error:
        unavailable_bros[name] = str(error)
        log.warning('bro %r is unavailable: %s', name, error)
    harnesses = {}
    unavailable_harnesses = {}
    for name in installed_harness_names():
      try:
        driver = get_harness(name)
        scope = driver.scope_recipe()
      except Exception as error:
        unavailable_harnesses[name] = str(error)
        log.warning('harness %r is unavailable: %s', name, error)
        continue
      harnesses[name] = HarnessConfiguration(scope.harness, scope.auth_secret, scope.llm_key)
    provider_needs = {}
    unavailable_providers = {}
    for name in providers.known_names():
      try:
        provider_needs[name] = frozenset(providers.declaration(name).Recipe.needed_secrets())
      except Exception as error:
        unavailable_providers[name] = str(error)
        log.warning('provider %r is unavailable: %s', name, error)
    return cls(
      bros,
      harnesses,
      kinds,
      provider_needs,
      {name: worker.authority_declaration(kinds) for name, worker in installed_types().items()},
      unavailable_harnesses,
      unavailable_bros,
      unavailable_providers,
    )

  @property
  def registered_bros(self) -> frozenset[str]:
    return frozenset(self.bros) | frozenset(self.unavailable_bros)

  def check_harness(self, name: str) -> None:
    if name in self.unavailable_harnesses:
      raise ValueError(f'harness {name!r} is unavailable: {self.unavailable_harnesses[name]}')

  def check_bro(self, name: str) -> None:
    if name in self.unavailable_bros:
      raise ValueError(f'bro {name!r} is unavailable: {self.unavailable_bros[name]}')

  def bro(self, name: str) -> BaseBro:
    self.check_bro(name)
    if name not in self.bros:
      raise ValueError(f'target {name!r} is not installed')
    return self.bros[name]

  def check_provider(self, name: str) -> None:
    if name in self.unavailable_providers:
      raise ValueError(f'provider {name!r} is unavailable: {self.unavailable_providers[name]}')
    if name not in self.provider_needs:
      raise ValueError(
        f'unknown provider {name!r}; installed providers: {", ".join(sorted(self.provider_needs)) or "(none)"}; '
        'install the plug-in that provides it'
      )


@dataclass(frozen=True)
class SummonAllowance:
  value: int
  sources: tuple[str, ...]

  def capped(self, cap: SummonAllowance | None) -> SummonAllowance:
    if cap is None:
      return self
    return SummonAllowance(min(self.value, cap.value), (*self.sources, *cap.sources))

  def child(self, cap: SummonAllowance | None) -> SummonAllowance:
    return SummonAllowance(
      self.value - 1, (*self.sources, f'inherited {self.value} minus 1')
    ).capped(cap)

  def check(self, descriptor: Descriptor) -> None:
    if self.value < 1:
      raise ValueError(
        f'allowance {self.value}; a launch needs at least 1; ' + '; '.join(self.sources)
      )


@dataclass(frozen=True)
class ConfigurationSnapshot:
  configuration: Configuration
  store_defaults: Mapping[str, str]
  installation: Installation
  home_policy: Policy = Policy()
  settings: HomeSettings = HomeSettings()
  home: str = field(default_factory=installation_home)
  derived: dict[str, Any] = field(default_factory=dict, init=False, repr=False, compare=False)

  def __post_init__(self) -> None:
    object.__setattr__(
      self,
      'store_defaults',
      MappingProxyType(
        credentials.registered_picks(
          self.store_defaults, self.installation.credential_kinds, where='store defaults'
        )
      ),
    )
    if self.home_policy == Policy() and self.settings != HomeSettings():
      object.__setattr__(
        self, 'home_policy', Policy(self.settings, f'{self.home} home settings', home_settings=True)
      )
    self.validate()

  @classmethod
  def take(
    cls,
    *,
    store: Path | None = None,
    installation: Installation | None = None,
  ) -> ConfigurationSnapshot:
    """Read the host configuration and the store this process selects."""
    home = installation_home()
    installed = installation or Installation.take()
    source = host_config.file()
    if source is None:
      configuration = replace(
        Configuration.parse({}, home=home, bros=installed.registered_bros), source=None
      )
    else:
      configuration = Configuration.parse(
        host_config.read_value(), source=source, home=home, bros=installed.registered_bros
      )
    directory = store or Path(credentials.STORE_DIR)
    index = Path(directory) / credentials.STORE_FILE
    try:
      value = json.loads(index.read_text())
    except FileNotFoundError:
      value = {}
    except (OSError, ValueError) as error:
      raise ValueError(f'{index}: {error}') from error
    data = _object(value, str(index))
    defaults = credentials.parse_picks(data.get('defaults', []), where=str(index), field='defaults')
    home = installation_home()
    settings = home_settings(home)
    policy = Policy(settings, source=f'{home} home settings', home_settings=True)
    result = cls(configuration, defaults, installed, policy, settings, home)
    return result

  @property
  def syntax(self) -> Syntax:
    return Syntax(self.installation.declarations, self.installation.credential_kinds)

  @property
  def rules(self) -> Rules:
    return Rules(self.installation.declarations)

  def general_layers(self) -> tuple[Policy, ...]:
    return (
      self.home_policy,
      self.configuration.defaults.policy,
      self.configuration.home.policy,
    )

  @property
  def default_bro(self) -> str:
    for policy in reversed(self.general_layers()):
      if policy.config.default_bro is not None:
        return policy.config.default_bro
    raise ValueError(
      'no default bro: pass a bro or set default-bro in home settings or homes.' + self.home
    )

  def layers(self, target: str) -> tuple[Policy, ...]:
    return (*self.general_layers(), *self.bro_layers(target))

  def bro_layers(self, target: str) -> tuple[Policy, ...]:
    return tuple(
      section.bros[target]
      for section in (self.configuration.defaults, self.configuration.home)
      if target in section.bros
    )

  def winning(self, target: str, key: str) -> tuple[object, Policy] | None:
    for policy in reversed(self.layers(target)):
      value = getattr(policy.config, key)
      if value is not None:
        return value, policy
    return None

  def resolve_harness(
    self, selected: str | None = None, *, target: str = '', summon: bool = False
  ) -> str:
    if selected is not None:
      return selected
    keys = ('summon_harness', 'harness') if summon else ('harness',)
    for key in keys:
      winner = self.winning(target, key)
      if winner is not None:
        break
    else:
      names = ' or '.join(f'"{key.replace("_", "-")}"' for key in keys)
      raise ValueError(
        f'no harness for {target}: pass --harness, or set {names} in {self.settable}'
      )
    return cast(str, winner[0])

  @property
  def settable(self) -> str:
    """Where a launch's configuration sets a value, as a refusal naming a missing one says it."""
    source = self.configuration.source
    return 'the home settings' if source is None else f'a layer of {source} or in the home settings'

  def root_allowance(self, target: str) -> SummonAllowance:
    from bro.base.configs import DEFAULT_SUMMON_DEPTH

    allowance = SummonAllowance(DEFAULT_SUMMON_DEPTH, ('framework default summon-depth',))
    for policy in self.general_layers():
      if policy.config.summon_depth is not None:
        allowance = SummonAllowance(
          policy.config.summon_depth,
          (f'{policy.source}.summon-depth={policy.config.summon_depth}',),
        )
    return allowance.capped(self.allowance_cap(target))

  def child_allowance(self, parent: SummonAllowance, descriptor: Descriptor) -> SummonAllowance:
    cap = (
      self.allowance_cap(cast(str, descriptor.values['target']))
      if descriptor.type == 'bro'
      else None
    )
    return parent.child(cap)

  def allowance_cap(self, target: str) -> SummonAllowance | None:
    for policy in reversed(self.bro_layers(target)):
      cap = policy.config.summon_depth
      if cap is not None:
        return SummonAllowance(cap, (f'{policy.source}.summon-depth={cap} (cap)',))
    return None

  def picks(self, target: str) -> dict[str, str]:
    result = dict(self.store_defaults)
    for policy in self.layers(target):
      result.update(policy.picks)
    return result

  def failure(
    self, policy: Policy, key: str, error: Exception, *, alike: bool = False
  ) -> ValueError:
    """The refusal of `policy`'s `key`; `alike` marks a failure every installation finds alike."""
    origin = '' if policy.home_settings else f'{self.configuration.source}: '
    message = f'{origin}{policy.source}.{key}: {error}'
    if policy.shared and not alike:
      reach, home_layer = (
        ('in every installation', 'homes.<home>')
        if policy.bro is None
        else (f'wherever {policy.bro} is installed', f'homes.<home>.bros.{policy.bro}')
      )
      message += (
        f'; {policy.source} applies {reach}, '
        f'so a value only some installations support belongs in their {home_layer}'
      )
    return ValueError(message)

  def resolve(self, policy: Policy):
    return self.bind_policy(policy, policy.layer)

  def bind_policy(self, policy: Policy, layer: Layer):
    for key in ('grant', 'revoke', 'limit'):
      entries = getattr(layer, key)
      if policy.home_settings and any(_names_instance(entry) for entry in entries):
        raise self.failure(
          policy,
          key,
          ValueError('home settings cannot name credential instances'),
          alike=True,
        )
      try:
        self.bind_layer(Layer(**{key: entries}))
      except ValueError as error:
        raise self.failure(
          policy, key, error, alike=not isinstance(error, UnregisteredName)
        ) from error
    try:
      return self.bind_layer(layer)
    except ValueError as error:
      raise self.failure(policy, 'revoke', error, alike=True) from error

  def bind_layer(self, layer: Layer):
    self._check_registered(layer)
    return self.syntax.layer(layer)

  def _check_registered(self, layer: Layer) -> None:
    """Refuse a well-formed bro target, `bro.add` or `bro.drop` kind the installation lacks."""
    installed = self.installation
    declaration = installed.declarations.get('bro')
    if declaration is None:
      return
    scalar, subset = frozenset({'scalar', 'finite'}), frozenset({'subset', 'atmost', 'atleast'})
    kinds = (installed.credential_kinds, credentials.is_kind_name, 'unknown credential kind {!r}')
    names = {
      'target': (
        scalar,
        installed.registered_bros,
        declaration.options['target'].domain.contains,
        'bro target {!r} is not installed',
      ),
      'add': (subset, *kinds),
      'drop': (subset, *kinds),
    }

    def check(option: str | None, expression: ValueExpression | None) -> None:
      if option not in names or expression is None:
        return
      forms, registered, well_formed, message = names[option]
      if expression.operation in forms:
        for item in expression.items:
          name = json.loads(item) if item.startswith('"') else item
          if name not in registered and well_formed(name):
            raise UnregisteredName(message.format(name))
      for operand in expression.operands:
        check(option, operand)

    for entry in (*layer.grant, *layer.revoke, *layer.limit):
      if entry.permission.type == 'bro':
        check(entry.permission.option, entry.permission.values)
      for pattern in (*(entry.use or ()), *(entry.give or ())):
        if pattern.type == 'bro':
          for condition in pattern.conditions:
            check(condition.option, condition.values)

  def validate(self) -> None:
    installed = self.installation
    configuration = self.configuration
    for target, policy in configuration.home.bros.items():
      if target not in installed.registered_bros:
        raise ValueError(
          f'{self.configuration.source}: {policy.source}: bro {target!r} is not installed'
        )
    for policy in (
      *self.general_layers(),
      *configuration.defaults.bros.values(),
      *configuration.home.bros.values(),
      *configuration.user,
    ):
      self.resolve(policy)
      for kind in policy.picks:
        if kind not in installed.credential_kinds:
          raise self.failure(policy, 'creds', ValueError(f'unknown credential kind {kind!r}'))
      default = policy.config.default_bro
      if default is not None and default not in installed.registered_bros:
        raise self.failure(policy, 'default-bro', ValueError(f'bro {default!r} is not installed'))
      for key in ('harness', 'summon_harness'):
        name = getattr(policy.config, key)
        if name is not None:
          try:
            installed.check_harness(name)
            if name not in installed.harnesses:
              raise ValueError(f'harness {name!r} is not installed')
          except ValueError as error:
            raise self.failure(policy, key.replace('_', '-'), error) from error
      for harness, text in policy.config.llm.items():
        if harness in installed.harnesses:
          try:
            installed.check_provider(providers.parse_recipe(text).provider)
            providers.bind_recipe(text)
          except ValueError as error:
            raise self.failure(policy, f'llm.{harness}', error) from error
    self.operator()

  def operator(self) -> Authority:
    resolved = self.bind_policy(Policy(source='operator'), self.configuration.operator)
    if resolved.hold or resolved.drop:
      raise ValueError('operator caps cannot hold or drop credential kinds')
    return resolved.apply(Authority.top())
