"""Fork ancestry in parent-first order."""

from collections.abc import Callable, Iterable, Iterator

from bro.trails.model import Header, InvalidRequest


def parents_first(
  trail_ids: Iterable[str], parent_of: Callable[[str], str | None]
) -> Iterator[str]:
  finished: set[str] = set()
  for trail_id in trail_ids:
    chain: list[str] = []
    visiting: set[str] = set()
    current: str | None = trail_id
    while current is not None and current not in finished:
      if current in visiting:
        raise InvalidRequest(f'fork ancestry cycles through {current}')
      visiting.add(current)
      chain.append(current)
      current = parent_of(current)
    for member in reversed(chain):
      finished.add(member)
      yield member


class ForkCycle(InvalidRequest):
  pass


def fork_ancestors(
  trail: Header, fetch_parent: Callable[[str], Header]
) -> Iterator[tuple[Header, int | None]]:
  """Yield the trail and then its ancestors with their inclusive fork steps."""
  seen = {trail['id']}
  yield trail, None
  while (edge := trail.get('forked_from')) is not None:
    trail_id = edge['trail_id']
    if trail_id in seen:
      raise ForkCycle(f'fork ancestry cycles through {trail_id}')
    trail = fetch_parent(trail_id)
    if trail['id'] != trail_id:
      raise InvalidRequest(f'lineage lookup for {trail_id!r} returned trail {trail["id"]!r}')
    seen.add(trail_id)
    yield trail, edge['step']
