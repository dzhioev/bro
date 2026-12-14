"""Mission-keyed descriptions for every peer in one broker root."""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from bro.authority.records import dump_values
from bro.authority.rules import Mission, Prepared
from bro.mission_types import Extension, PeerDescription, UnattributablePeer
from bro.workspace.paths import CONTAINER_TREE
from ride.configuration_snapshot import SummonAllowance
from ride.launch_reports import WorkerStarted
from ride.workspace.metadata import Isolation

if TYPE_CHECKING:
  from bro.broker.dispatcher import Dispatcher
  from bro.broker.journal import Event, Journal, Record
  from bro.broker.runtime import Peer

_UNATTRIBUTABLE = 'cannot attribute the requesting peer'


@dataclass
class WorkerFacts:
  type: str
  workspace: str | None
  tree: Path | None = None
  records: Path | None = None
  expected: bool = False
  artifact_view: PurePosixPath | None = None
  published_ports: tuple[tuple[int, int], ...] = ()
  extension: Extension | None = None
  record: Mission | Prepared | None = None
  allowance: SummonAllowance | None = None
  pending_override: dict[str, Any] | None = None
  credential_applier: Any = None
  isolation: Isolation | None = None
  member: str | None = None


class PeerFacts:
  """The worker-facts table for one broker root, keyed by mission."""

  def __init__(self, root: WorkerFacts):
    self._root = root
    self._facts: dict[str, WorkerFacts] = {}
    self._journal: Journal | None = None

  def bind_journal(self, journal: Journal) -> None:
    if self._journal is not None:
      raise ValueError('peer facts already have a journal')
    self._journal = journal

  def observe_journal(self, event: Event, record: Record) -> None:
    if record.kind == 'root' and event.transition == 'accepted':
      self.add(event.mission, self._root)

  def add(self, mission: str, facts: WorkerFacts) -> None:
    if mission in self._facts:
      raise ValueError(f'peer facts already recorded for mission {mission!r}')
    self._facts[mission] = facts

  def started(self, mission: str, report: WorkerStarted) -> None:
    from ride.bro_worker import BroFacts

    facts = self.for_mission(mission)
    facts.workspace = report.workspace
    facts.tree = report.tree
    facts.records = report.records
    facts.isolation = report.isolation
    facts.member = report.member
    facts.artifact_view = report.artifact_view
    facts.published_ports = report.published_ports
    if isinstance(facts.extension, BroFacts) and not facts.expected:
      facts.extension = replace(
        facts.extension,
        placement=replace(facts.extension.placement, isolation=report.isolation),
        member=report.member,
      )

  def for_mission(self, mission: str) -> WorkerFacts:
    facts = self._facts.get(mission)
    if facts is None:
      raise UnattributablePeer(f'{_UNATTRIBUTABLE} to facts for mission {mission!r}')
    return facts

  def __contains__(self, mission: str) -> bool:
    return mission in self._facts

  def records_directory(self, mission: str) -> Path:
    facts = self.for_mission(mission)
    if facts.records is None:
      raise UnattributablePeer(f'{_UNATTRIBUTABLE} to a records directory')
    return facts.records

  def describe(self, mission_id: str) -> PeerDescription:
    if self._journal is None:
      raise RuntimeError('peer facts have no journal')
    return self._description(mission_id, self._journal)

  def attributed_mission(self, context: Dispatcher, peer: Peer) -> str:
    mission = context.workers.get(peer)
    if mission is None:
      raise UnattributablePeer(f'{_UNATTRIBUTABLE} to an undertaken mission')
    return mission

  def resolve(self, context: Dispatcher, peer: Peer) -> PeerDescription:
    return self._description(self.attributed_mission(context, peer), context.journal)

  def _description(self, mission: str, journal: Journal) -> PeerDescription:
    facts = self.for_mission(mission)
    workspace = self._workspace(facts)
    tree, isolation = facts.tree, facts.isolation
    if tree is None or isolation is None:
      raise UnattributablePeer(f'{_UNATTRIBUTABLE} to a worker location')
    return PeerDescription(
      mission=mission,
      workspace=workspace,
      tree=tree,
      tree_view=CONTAINER_TREE if isolation is Isolation.BOXED else tree,
      type=facts.type,
      expected=facts.expected,
      artifact_view=facts.artifact_view,
      published_ports=facts.published_ports,
      depth=len(journal.ancestry(mission)),
      extension=facts.extension,
      mission_record=facts.record if isinstance(facts.record, Mission) else None,
    )

  def missions(self) -> list[dict[str, Any]]:
    if self._journal is None:
      raise RuntimeError('peer facts have no journal')
    missions = []
    for mission, facts in self._facts.items():
      record = self._journal.records.get(mission)
      view = record.view() if record is not None else self._journal.evicted_view(mission)
      if view is None:
        raise RuntimeError(f'mission {mission!r} has facts but no journal record')
      missions.append(
        {
          'id': mission,
          'parent': view['parent'],
          'type': facts.type,
          'state': view['state'],
          'workspace': facts.workspace,
          'options': (
            dump_values(facts.record.descriptor.values)
            if isinstance(facts.record, Mission)
            else None
          ),
          'extension': None if facts.extension is None else dict(facts.extension.view()),
        }
      )
    return missions

  def ancestors(self, context: Dispatcher, peer: Peer) -> tuple[str, ...]:
    description = self.resolve(context, peer)
    workspaces = []
    for ancestor in context.journal.ancestry(description.mission):
      facts = self.for_mission(ancestor)
      workspaces.append(self._workspace(facts))
    return tuple(workspaces)

  @staticmethod
  def _workspace(facts: WorkerFacts) -> str:
    if facts.workspace is None:
      if facts.expected:
        raise UnattributablePeer("the expected worker's launch has not claimed its token yet")
      raise UnattributablePeer(f'{_UNATTRIBUTABLE} to a workspace')
    return facts.workspace
