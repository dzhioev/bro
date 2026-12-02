"""Read the local record store collected with a trial's agent output."""

from pathlib import Path
from typing import Any

from bro.llm import providers, usage
from bro.llm.usage import Counts
from bro.trails import reading
from bro.trails.local import LocalStore
from bro.trails.model import Header


def open_store(root: Path) -> LocalStore | None:
  if not root.exists():
    return None
  return LocalStore(root, read_only=True)


def recorded_a_trail(root: Path) -> bool:
  store = open_store(root)
  if store is None:
    return False
  with store:
    return bool(store.list_trails(limit=1)['trails'])


def trail_recipe(header: Header) -> dict[str, Any]:
  recipe = header['run'].get('recipe')
  if recipe is None:
    raise ValueError(f'trail {header["id"]} requires run.recipe')
  return recipe


def trail_provider(header: Header) -> str:
  name = trail_recipe(header).get('type')
  if not isinstance(name, str) or not name:
    raise ValueError(f'trail {header["id"]} requires a non-empty run.recipe.type')
  return name


def token_totals(root: Path) -> Counts | None:
  """Sum token classes across the trial, or return None when it recorded no trail."""
  store = open_store(root)
  if store is None:
    return None
  totals: Counts | None = None
  with store:
    for header in store.iter_trails():
      if totals is None:
        totals = usage.zero()
      wire = providers.declaration(trail_provider(header)).Recipe.WIRE
      for message in reading.messages(store, header, extent=header['extent'], types={'llm_call'}):
        raw_usage = message.get('usage')
        if not isinstance(raw_usage, dict):
          raise ValueError('llm_call usage must be an object')
        totals = usage.add(totals, usage.from_wire_counts(wire, raw_usage))
  return totals
