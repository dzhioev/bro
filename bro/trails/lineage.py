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


def fork_chain(
  trail: Header, fetch_parent: Callable[[str], Header]
) -> list[tuple[Header, int | None]]:
  """Return root-first headers with each ancestor's inclusive fork step."""
  headers = {trail['id']: trail}
  steps: dict[str, int] = {}

  def parent_of(trail_id: str) -> str | None:
    if trail_id not in headers:
      header = fetch_parent(trail_id)
      if header['id'] != trail_id:
        raise InvalidRequest(f'lineage lookup for {trail_id!r} returned trail {header["id"]!r}')
      headers[trail_id] = header
    edge = headers[trail_id].get('forked_from')
    if edge is None:
      return None
    steps[edge['trail_id']] = edge['step']
    return edge['trail_id']

  return [
    (headers[trail_id], steps.get(trail_id)) for trail_id in parents_first([trail['id']], parent_of)
  ]
