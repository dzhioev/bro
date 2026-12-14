"""Prepare launch inputs and bind request entries against an authority."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, cast

from bro.authority.authority import Authority
from bro.authority.patterns import Descriptor
from bro.authority.records import dump_authority, dump_values, load_authority
from bro.authority.rules import Mission, Request
from bro.authority.syntax import Layer, Syntax, parse_layer
from bro.authority.values import Value
from bro.base import credentials
from bro.llm.resolved import ResolvedRecipe
from bro.mission_types import Expect, LaunchRequest, MissionType, OptionValues, Run
from ride.authority_scope import checked_recipe, existence
from ride.configuration_snapshot import ConfigurationSnapshot, Installation, SummonAllowance
from ride.workspace.store import ScopedSecrets

if TYPE_CHECKING:
  from ride.bro_worker import BroType, Session
  from ride.launch_reports import ParentContext
  from ride.overrides import PreparedOverride


def map_request(
  worker: type[MissionType],
  fields: Mapping[str, Any],
  snapshot: ConfigurationSnapshot,
) -> tuple[OptionValues, Layer]:
  lists = {}
  for name in ('grant', 'revoke', 'limit'):
    value = fields.get(name, [])
    if not isinstance(value, (list, tuple)) or any(type(item) is not str for item in value):
      raise ValueError(f'declaration check: {name}: expected a list of entries')
    lists[name] = value
  layer, hold, drop = snapshot.syntax.separate_credentials(parse_layer(**lists))
  mapped = worker.option_values(
    {name: value for name, value in fields.items() if name not in lists}, snapshot
  )
  values = dict(mapped.values)
  if hold or drop:
    if worker.name != 'bro':
      raise ValueError(f'declaration check: {worker.name}: credential kinds require a bro start')
    for name, members in (('add', hold), ('drop', drop)):
      values[name] = cast(frozenset[str], values.get(name, frozenset())) | members
  return OptionValues(values, mapped.content), layer


def bind_request(
  requested: Request,
  layer: Layer,
  syntax: Syntax,
  giver: Authority,
  *,
  forward: bool = True,
) -> Request:
  resolved = syntax.layer(layer)
  gift = resolved.gift
  if forward:
    gift = Authority()
    for entry in layer.grant:
      gift = gift.join(syntax.forward(entry, giver))
  return replace(requested, gift=gift, cap=resolved.cap)


def request(
  worker: type[MissionType],
  fields: Mapping[str, Any],
  reading: ConfigurationSnapshot,
  giver: Authority,
  *,
  forward: bool = True,
) -> tuple[Request, Mapping[str, Any]]:
  mapped, layer = map_request(worker, fields, reading)
  return bind_request(
    Request(worker.name, mapped.values), layer, reading.syntax, giver, forward=forward
  ), mapped.content


@dataclass(frozen=True)
class PreparedOptions:
  descriptor: Descriptor
  operator: dict[str, Any]


@dataclass(frozen=True)
class PreparedStart(PreparedOptions):
  base: dict[str, Any]
  recipe: ResolvedRecipe | None
  attachable: bool
  allowance_cap: SummonAllowance | None
  root_allowance: SummonAllowance | None
  existence_fault: str | None


@dataclass(frozen=True)
class PreparedSummon:
  options: Descriptor | PreparedStart
  values: Mapping[str, Value]
  layer: Layer
  content: Mapping[str, Any]
  parent: ParentContext | None = None


def prepare_start(
  snapshot: ConfigurationSnapshot,
  requested: Request,
  *,
  explicit: tuple[str, str] | None = None,
  recipe: ResolvedRecipe | None = None,
  root: bool = False,
  joint: bool = False,
) -> PreparedStart:
  rules = snapshot.rules
  descriptor = (
    rules.joint_descriptor(requested, snapshot) if joint else rules.normalize(requested, snapshot)
  )
  base = rules.base(descriptor, snapshot)
  target = None if descriptor.type != 'bro' else cast(str, descriptor.values['target'])
  attachable, existence_fault = False, None
  if target is not None:
    installation = snapshot.installation
    harness = cast(str, descriptor.values['harness'])
    try:
      attachable = installation.bro(target).attachable
      installation.check_harness(harness)
      if harness not in installation.harnesses:
        raise ValueError(f'harness {harness!r} is not installed')
    except ValueError as error:
      existence_fault = str(error)
    else:
      if recipe is None:
        recipe = checked_recipe(descriptor, snapshot, explicit)
  return PreparedStart(
    descriptor,
    dump_authority(snapshot.operator(), descriptor),
    dump_authority(base, descriptor),
    recipe,
    attachable,
    None if target is None else snapshot.allowance_cap(target),
    snapshot.root_allowance(target) if root and target is not None else None,
    existence_fault,
  )


def prepare_options(snapshot: ConfigurationSnapshot, requested: Request) -> PreparedOptions:
  descriptor = snapshot.rules.normalize(requested, snapshot)
  return PreparedOptions(descriptor, dump_authority(snapshot.operator(), descriptor))


class LaunchPreparation:
  def __init__(
    self, snapshot: ConfigurationSnapshot, parent: Callable[[str], ParentContext] | None = None
  ):
    self._snapshot = snapshot
    self._parent = parent

  async def prepare(
    self,
    worker: MissionType,
    fields: Mapping[str, Any],
    parent: str,
    *,
    manual: bool,
  ) -> PreparedSummon:
    if self._parent is None:
      raise RuntimeError('summon preparation needs a parent context reader')
    context = self._parent(parent)
    prepared = self.summon(type(worker), fields, manual=manual)
    return replace(
      prepared, content=worker.prepare_content(prepared.content, context.owner), parent=context
    )

  def summon(
    self,
    worker: type[MissionType],
    fields: Mapping[str, Any],
    *,
    manual: bool,
  ) -> PreparedSummon:
    mapped, layer = map_request(worker, fields, self._snapshot)
    requested = Request(worker.name, mapped.values)
    explicit = mapped.content.get('llm')
    options = (
      self._snapshot.rules.partial(requested, self._snapshot)
      if manual
      else prepare_start(
        self._snapshot, requested, explicit=None if explicit is None else (explicit, 'summon llm')
      )
    )
    return PreparedSummon(options, mapped.values, layer, mapped.content)

  async def commit(
    self,
    worker: type[MissionType],
    original: Mapping[str, Value],
    fields: Mapping[str, Any],
  ) -> tuple[Request, frozenset[str], PreparedStart]:
    target = cast(str, original['target'])
    selected: dict[str, Any] = {
      **fields,
      'target': target,
      'harness': self._snapshot.resolve_harness(fields.get('harness'), target=target),
    }
    mapped, layer = map_request(worker, selected, self._snapshot)
    if layer.grant or layer.revoke or layer.limit:
      raise ValueError('commit check: authority entries belong to the prepared request')
    combined = credential_values(original, mapped.values)
    for name in ('add', 'drop'):
      if name in fields:
        combined[name] = mapped.values[name]
    operator = {
      name: value
      for name, value in mapped.values.items()
      if name != 'target'
      and (name not in ('provider', 'model', 'passthrough') or 'llm' in fields or name in fields)
    }
    for name in ('add', 'drop'):
      if name in combined and (name in mapped.values or combined[name] != original.get(name)):
        operator[name] = combined[name]
    values = {name: value for name, value in original.items() if name in combined}
    request = Request(worker.name, {**values, **operator})
    explicit = None if selected.get('llm') is None else (selected['llm'], '--llm')
    options = prepare_start(self._snapshot, request, explicit=explicit, joint=True)
    return request, frozenset(operator), options

  async def override(self, mission: Mission, changes: list[tuple[str, str]]) -> PreparedOverride:
    from ride.overrides import prepare_override

    return prepare_override(mission, changes, self._snapshot)

  def credentials(self, mission: Mission) -> ScopedSecrets:
    return credentials_for(replace(mission, reading=self._snapshot))

  def declare_run(self, worker: MissionType, request: LaunchRequest) -> Run:
    return worker.launch(request)

  def lower_session(
    self,
    worker: BroType,
    request: LaunchRequest,
    prepared: PreparedSummon,
  ) -> Session | Expect:
    if prepared.parent is None:
      raise ValueError('session launch needs a prepared parent context')
    return worker.prepare_session(request, prepared=prepared.options, parent=prepared.parent)


def credentials_for(
  mission: Mission, *, recording: bool = True, check_presence: bool = True
) -> ScopedSecrets:
  reading = cast(ConfigurationSnapshot, mission.reading)
  values = mission.descriptor.values
  selection = {
    name.removeprefix('cred.'): cast(str, value)
    for name, value in values.items()
    if name.startswith('cred.')
  }
  store = credentials.Store(credentials.default_registry(), credentials.STORE_DIR, selection)
  names = store.instance_names()
  present = frozenset(
    kind
    for kind, instance in selection.items()
    if credentials.storage_name(kind, instance) in names
  )
  explicit = frozenset(
    name.removeprefix('cred.') for name in mission.request.values if name.startswith('cred.')
  )
  manifest = existence(
    mission.descriptor,
    reading,
    present,
    explicit=explicit,
    recording=recording,
    check_presence=False,
  )
  if check_presence and (missing := manifest.required - present):
    instances = ', '.join(
      credentials.storage_name(kind, selection[kind]) for kind in sorted(missing)
    )
    raise ValueError(f'required credential instances are missing: {instances}')
  return ScopedSecrets(set(manifest.required), set(manifest.optional & present), selection)


def hydrate(scoped: ScopedSecrets) -> tuple[dict[str, bytes], frozenset[str]]:
  store = credentials.Store(credentials.default_registry(), credentials.STORE_DIR, scoped.selection)
  return credentials.build_scoped_store(store, scoped.required, optional=scoped.optional)


def mission_view(mission: Mission, installation: Installation | None = None) -> dict[str, Any]:
  from bro.authority.authority import Atom, Entry, Pair, partition
  from bro.authority.syntax import render_entry

  if installation is None:
    installation = cast(ConfigurationSnapshot, mission.reading).installation
  descriptor = Descriptor('bro', {})
  types = tuple(installation.declarations)
  usable, give_only, targets, summon_entries = [], [], [], []
  entries = []
  for region in partition(mission.authority.permissions()):
    pair = mission.authority.evaluate_region(region, descriptor, types)
    if not pair.is_empty:
      entries.append(Entry(region, pair))
    if not pair.use.is_empty:
      rows = summon_entries if (region.type, region.option) == ('bro', 'target') else usable
      rows.append(render_entry(Entry(region, Pair(use=pair.use)), types))
    elif not pair.give.is_empty:
      give_only.append(render_entry(Entry(region, Pair(give=pair.give)), types))
  for name in installation.bros:
    start = Descriptor('bro', {'target': name})
    atom = Atom('bro', 'target', name)
    use = mission.authority.evaluate(atom, start, types).use.meet(
      mission.authority.evaluate(Atom('bro'), start, types).use
    )
    if use.matches(start, prepare=True):
      targets.append(name)
  return {
    'descriptor': {
      'type': mission.descriptor.type,
      'values': dump_values(mission.descriptor.values),
    },
    'authority': dump_authority(Authority(tuple(entries)), descriptor),
    'operator_values': sorted(mission.operator_values),
    'may_summon': sorted(targets),
    'summon_entries': sorted(summon_entries),
    'permits': sorted(usable),
    'may_give': sorted(give_only),
  }


def credential_values(
  original: Mapping[str, Value], changes: Mapping[str, Value]
) -> dict[str, Value]:
  dropped = cast(frozenset[str], changes.get('drop', frozenset()))
  for kind in dropped:
    if 'cred.' + kind in changes:
      raise ValueError(f'validity check: bro.cred.{kind}: cannot be set and in bro.drop')
  values = dict(original)
  for name in ('add', 'drop'):
    other = 'drop' if name == 'add' else 'add'
    changed = cast(frozenset[str], changes.get(name, frozenset()))
    removed = cast(frozenset[str], changes.get(other, frozenset()))
    if name in values or changed or removed:
      values[name] = (cast(frozenset[str], values.get(name, frozenset())) - removed) | changed
  for name, value in changes.items():
    if name.startswith('cred.'):
      values[name] = value
      values['drop'] = cast(frozenset[str], values.get('drop', frozenset())) - {
        name.removeprefix('cred.')
      }
  for kind in cast(frozenset[str], changes.get('drop', frozenset())):
    values.pop('cred.' + kind, None)
  return values


def resume_request(
  requested: Request, spec: Any, reading: ConfigurationSnapshot
) -> tuple[Request, Authority, Authority]:
  from bro.authority.authority import Cap
  from ride.bro_worker import BroType

  changes, _ = request(
    BroType,
    {'pass': spec.cred, 'grant': spec.grant, 'revoke': spec.revoke, 'limit': spec.limit},
    reading,
    reading.operator(),
    forward=False,
  )
  values = credential_values(requested.values, changes.values)
  gift = load_authority(spec.operator_gift, reading.syntax) if spec.operator_gift else Authority()
  cap = load_authority(spec.operator_cap, reading.syntax) if spec.operator_cap else Cap()
  gift, cap = replace_operator_layer(gift, cap, changes.gift, changes.cap)
  return replace(requested, values=values), gift, cap


def replace_operator_layer(
  gift: Authority, cap: Authority, added: Authority, removed: Authority
) -> tuple[Authority, Authority]:
  replaced = (*added.permissions(), *removed.permissions())

  def keep(authority: Authority) -> Authority:
    entries = []
    for entry in authority.entries:
      regions = (entry.permission,)
      for replacement in replaced:
        regions = tuple(piece for region in regions for piece in region.difference(replacement))
      entries.extend(replace(entry, permission=region) for region in regions)
    return Authority(
      tuple(entries), authority.operation, tuple(keep(item) for item in authority.operands)
    )

  def compact(authority: Authority) -> Authority:
    if authority.operation == 'top':
      return authority
    entries = list(authority.entries)
    operands = []
    for operand in authority.operands:
      operand = compact(operand)
      if not operand.entries and not operand.operands:
        is_top = operand.operation in ('meet', 'top')
        if is_top == (authority.operation == 'meet'):
          continue
        return Authority.top() if is_top else Authority()
      if operand.operation == authority.operation:
        entries.extend(operand.entries)
        operands.extend(operand.operands)
      else:
        operands.append(operand)
    if not entries and len(operands) == 1:
      return operands[0]
    return Authority(tuple(entries), authority.operation, tuple(operands))

  return compact(keep(gift).join(added)), compact(keep(cap).meet(removed))
