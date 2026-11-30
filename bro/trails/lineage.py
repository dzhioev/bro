"""Fork ancestry in parent-first order."""

from collections.abc import Callable, Iterable, Iterator

from bro.trails.model import InvalidRequest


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
