"""A writer speaking the legacy recording protocol for store tests."""

from dataclasses import dataclass

from bro.trails.legacy.model import StartRequest
from bro.trails.legacy.store import TrailsStore


@dataclass
class LegacyRecording:
  store: TrailsStore
  trail_id: str
  extent: int

  @classmethod
  def create(cls, store: TrailsStore, request: StartRequest) -> 'LegacyRecording':
    started = store.start_trail(request)
    return cls(store, started['id'], started['extent'])

  def append(self, records: list, *, tools: dict | None = None) -> int:
    offset = self.extent
    answer = self.store.append_records(self.trail_id, offset, records, tools=tools)
    self.extent = answer['extent']
    return offset

  def end(self, reason: str) -> None:
    self.store.end_trail(self.trail_id, reason)
