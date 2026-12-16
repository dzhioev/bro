"""The optional host configuration, shared by installations of several homes.

`defaults` and `homes.<home>` layer over packaged home settings, and each holds
`bros.<bro>` entries: `defaults.bros.<bro>` applies wherever the bro is
registered, `homes.<home>.bros.<bro>` in installations of that home only.
Recipes are `llm` maps keyed by harness. No installation reads another home's
section. `user.creds` and `user.tools.<canonical command>.creds` select
credentials for ambient commands, independently of session policy. `operator`
restricts starts.

A process reads `~/.bro.json`, which may be absent, unless it selects another
file, which must exist, or none.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Optional

from bro.authority.syntax import Layer, parse_layer
from bro.base import configs, credentials
from bro.base.args import CLIError
from bro.llm.providers import parse_recipe

HOST_CONFIG_FILE = configs.DEFAULT_HOST_CONFIG
USER_LAYER = 'user'
TOOL_LAYER = 'user.tools'


@dataclass(frozen=True)
class ConfigLayer:
  default_bro: str | None = None
  harness: str | None = None
  summon_harness: str | None = None
  summon_depth: int | None = None
  llm: Mapping[str, str] = field(default_factory=dict)
  grant: tuple[str, ...] = ()
  revoke: tuple[str, ...] = ()
  limit: tuple[str, ...] = ()
  creds: tuple[str, ...] = ()

  def __post_init__(self) -> None:
    object.__setattr__(self, 'llm', MappingProxyType(dict(self.llm)))

  @property
  def selection(self) -> dict[str, str]:
    return credentials.parse_picks(list(self.creds), where='configuration', field='creds')


@dataclass(frozen=True)
class Section:
  """`defaults` or `homes.<home>`: one layer and the bro entries it holds."""

  layer: ConfigLayer = ConfigLayer()
  bros: Mapping[str, ConfigLayer] = field(default_factory=dict)

  def __post_init__(self) -> None:
    object.__setattr__(self, 'bros', MappingProxyType(dict(self.bros)))


@dataclass(frozen=True)
class CredentialSelection:
  instances: dict[str, str]
  layers: dict[str, str]


@dataclass(frozen=True)
class _User:
  credentials: dict[str, str]
  tools: dict[str, dict[str, str]]


@dataclass(frozen=True)
class Configuration:
  defaults: Section
  home: Section
  user: _User
  operator: Layer


def name(value: object, where: str) -> str:
  if not isinstance(value, str) or re.fullmatch(r'[a-z][a-z0-9-]*', value) is None:
    raise ValueError(f'{where}: invalid name {value!r}; expected [a-z][a-z0-9-]*')
  return value


def _object(value: object, where: str) -> dict:
  if not isinstance(value, dict):
    raise ValueError(f'{where} must be an object')
  return value


def _reject_unknown_fields(value: dict, allowed: set[str], where: str) -> None:
  if unknown := value.keys() - allowed:
    raise ValueError(f'{where}: unknown key(s): {", ".join(sorted(unknown))}')


def _scope_values(where: str, values: object, key: str) -> tuple[str, ...]:
  if not isinstance(values, list) or any(not isinstance(item, str) or not item for item in values):
    raise ValueError(f'{where}.{key} must be a list of non-empty strings')
  return tuple(values)


def _authority_entries(
  where: str, key: str, values: tuple[str, ...], *, operator: bool = False
) -> Layer:
  try:
    return parse_layer(**{key: values}, operator=operator)
  except ValueError as error:
    raise ValueError(f'{where}: {error}') from error


def parse_layer_config(value: object, *, source: str, level: str) -> ConfigLayer:
  table = _object(value, source)
  allowed = {'harness', 'summon-harness', 'summon-depth', 'llm', 'grant', 'revoke', 'limit'}
  if level in {'settings', 'home'}:
    allowed.add('default-bro')
  if level in {'home', 'bro'}:
    allowed.add('creds')
  _reject_unknown_fields(table, allowed, source)
  names = {
    key.replace('-', '_'): name(table[key], f'{source}.{key}')
    for key in ('default-bro', 'harness', 'summon-harness')
    if key in table
  }
  depth = table.get('summon-depth')
  if 'summon-depth' in table and (type(depth) is not int or depth < 0):
    raise ValueError(f'{source}.summon-depth must be a non-negative integer')
  recipes = _object(table.get('llm', {}), f'{source}.llm')
  for harness, text in recipes.items():
    name(harness, f'{source}.llm')
    try:
      if not isinstance(text, str):
        raise ValueError('recipe must be a string')
      parse_recipe(text)
    except (TypeError, ValueError) as error:
      raise ValueError(f'{source}.llm.{harness}: {error}') from error
  scope = {
    key: _scope_values(source, table.get(key, []), key)
    for key in ('grant', 'revoke', 'limit', 'creds')
  }
  for key in ('grant', 'revoke', 'limit'):
    _authority_entries(f'{source}.{key}', key, scope[key])
  credentials.parse_picks(list(scope['creds']), where=f'{source}.creds', field='creds')
  return ConfigLayer(
    default_bro=names.get('default_bro'),
    harness=names.get('harness'),
    summon_harness=names.get('summon_harness'),
    summon_depth=depth,
    llm=dict(recipes),
    grant=scope['grant'],
    revoke=scope['revoke'],
    limit=scope['limit'],
    creds=scope['creds'],
  )


def _section(value: object, *, source: str, level: str, bros: Collection[str] | None) -> Section:
  """Parse a layer with its `bros` object, reading only the entries `bros` names, or all."""
  table = _object(value, source)
  entries = _object(table.get('bros', {}), f'{source}.bros')
  for bro in entries:
    name(bro, f'{source}.bros')
  return Section(
    parse_layer_config(
      {key: entry for key, entry in table.items() if key != 'bros'}, source=source, level=level
    ),
    {
      bro: parse_layer_config(entry, source=f'{source}.bros.{bro}', level='bro')
      for bro, entry in entries.items()
      if bros is None or bro in bros
    },
  )


def parse(
  value: object,
  *,
  source: str = '~/.bro.json',
  home: str | None = None,
  bros: Collection[str] = (),
) -> Configuration:
  """Read `defaults` with its entries for `bros`, and `homes.<home>` whole."""
  table = _object(value, source)
  _reject_unknown_fields(table, {'defaults', 'homes', 'user', 'operator'}, source)
  defaults = _section(
    table.get('defaults', {}), source=f'{source}: defaults', level='defaults', bros=bros
  )
  raw_homes = _object(table.get('homes', {}), f'{source}: homes')
  for key in raw_homes:
    name(key, f'{source}: homes')
  own = (
    _section(raw_homes[home], source=f'{source}: homes.{home}', level='home', bros=None)
    if home is not None and home in raw_homes
    else Section()
  )
  operator = _object(table.get('operator', {}), f'{source}: operator')
  _reject_unknown_fields(operator, {'revoke', 'limit'}, f'{source}: operator')
  caps = {
    key: _authority_entries(
      f'{source}: operator.{key}',
      key,
      _scope_values(f'{source}: operator', operator.get(key, []), key),
      operator=True,
    )
    for key in ('revoke', 'limit')
  }
  return Configuration(
    defaults,
    own,
    _user(Path(source), table.get('user', {})),
    Layer(revoke=caps['revoke'].revoke, limit=caps['limit'].limit),
  )


@dataclass(frozen=True)
class Selection:
  """The host configuration a process selects: the file at `path`, which must exist, or none."""

  path: str | None


SELECTION: Selection | None = None


def select(path: str | None) -> None:
  """Read the file at `path` in place of HOST_CONFIG_FILE, or no file when `path` is None."""
  global SELECTION
  if path is not None and not Path(path).is_file():
    raise ValueError(f'host configuration {path} does not exist')
  SELECTION = Selection(path)


def file() -> str | None:
  """The file this process reads its host configuration from, or None when it reads none."""
  return HOST_CONFIG_FILE if SELECTION is None else SELECTION.path


def read_value() -> object:
  """The JSON value of the host configuration this process reads; none, or an
  absent HOST_CONFIG_FILE, reads as an empty object."""
  name = file()
  if name is None:
    return {}
  path = Path(name)
  try:
    text = path.read_text()
  except FileNotFoundError:
    if SELECTION is not None:
      raise ValueError(f'host configuration {path} does not exist') from None
    return {}
  except OSError as error:
    raise ValueError(f'{path}: {error}') from error
  try:
    return json.loads(text)
  except json.JSONDecodeError as error:
    raise ValueError(f'{path} is not valid json') from error


def _read() -> Configuration:
  name = file()
  try:
    value = read_value()
    return parse(value) if name is None else parse(value, source=name)
  except (TypeError, ValueError) as error:
    raise CLIError(str(error)) from error


def tool_selection(
  command: Optional[str], *, invoked_as: Optional[str] = None
) -> CredentialSelection:
  config = _read()
  if command is not None and (not isinstance(command, str) or not command):
    raise ValueError('command name must be a non-empty string')
  if (
    command is not None
    and invoked_as is not None
    and invoked_as != command
    and invoked_as in config.user.tools
  ):
    raise ValueError(
      f'{file()}: user.tools names {invoked_as!r}, an alias of {command!r}; key it by the canonical name'
    )
  instances = dict(config.user.credentials)
  layers = dict.fromkeys(instances, USER_LAYER)
  if command is not None:
    picked = config.user.tools.get(command, {})
    instances.update(picked)
    layers.update(dict.fromkeys(picked, TOOL_LAYER))
  return CredentialSelection(instances, layers)


def _user(path: Path, value: object) -> _User:
  where = f'{path}: {"user"}'
  if not isinstance(value, dict):
    raise ValueError(f'{where} must hold a json object')
  _reject_unknown_fields(value, {'creds', 'tools'}, where)
  tools = value.get('tools', {})
  if not isinstance(tools, dict):
    raise ValueError(f'{where}: {"tools"} must be a json object')
  parsed_tools: dict[str, dict[str, str]] = {}
  for name, entry in tools.items():
    if name == '':
      raise ValueError(f'{where}: command name must not be empty')
    parsed_tools[name] = _selection_object(path, f'{where}: command {name!r}', entry)
  return _User(_selection_entries(where, value.get('creds', [])), parsed_tools)


def _selection_object(path: Path, subject: str, value: object) -> dict[str, str]:
  where = f'{path}: {subject}' if not subject.startswith(f'{path}:') else subject
  if not isinstance(value, dict):
    raise ValueError(f'{where} must hold a json object')
  _reject_unknown_fields(value, {'creds'}, where)
  return _selection_entries(where, value.get('creds', []))


def _selection_entries(where: str, entries: object) -> dict[str, str]:
  return credentials.parse_picks(entries, where=where, field='creds')
