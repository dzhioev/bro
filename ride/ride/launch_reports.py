"""Worker location and parent context supplied by a launcher."""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from bro.mission_types import PeerDescription
from ride.attachments import Attachment
from ride.workspace.metadata import Isolation


@dataclass(frozen=True)
class WorkerStarted:
  workspace: str
  isolation: Isolation
  tree: Path
  records: Path
  member: str | None = None
  artifact_view: PurePosixPath | None = None
  published_ports: tuple[tuple[int, int], ...] = ()


@dataclass(frozen=True)
class ParentContext:
  owner: PeerDescription
  attribution: dict[str, Any]
  attachments: tuple[Attachment, ...]
  isolation: Isolation
  member: str | None
