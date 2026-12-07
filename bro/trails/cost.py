"""Post-run pricing over credited calls."""

from decimal import Decimal
from typing import Any

from bro.llm import providers
from bro.trails import reading
from bro.trails.model import Header
from bro.trails.store import TrailsStore


class UnpricedCallError(ValueError):
  def __init__(self, provider: str | None, model: str, service_tier: str | None):
    tier = '' if service_tier is None else f' at service tier {service_tier!r}'
    if provider is None:
      detail = f'no provider declared for model {model!r}{tier}'
    else:
      detail = f'no {provider} price for model {model!r}{tier}'
    super().__init__(detail)
    self.provider = provider
    self.model = model
    self.service_tier = service_tier


def _required_string(value: Any, field: str) -> str:
  if not isinstance(value, str) or len(value) == 0:
    raise ValueError(f'{field} must be a non-empty string')
  return value


def _provider(header: Header) -> str | None:
  recipe = header['run'].get('recipe')
  if recipe is None:
    return None
  return _required_string(recipe.get('type'), 'trail header run.recipe.type')


def _trail_cost(store: TrailsStore, trail_id: str) -> Decimal:
  total = Decimal(0)
  with reading.credited_calls(store, trail_id) as (header, calls):
    provider = _provider(header)
    for _, call in calls:
      model, usage, service_tier = call['model'], call['usage'], call.get('service_tier')
      cost = None if provider is None else providers.price(provider, model, usage, service_tier)
      if cost is None:
        raise UnpricedCallError(provider, model, service_tier)
      total += cost
  return total


def trail_cost(store: TrailsStore, trail_id: str) -> Decimal | None:
  """Sum one trail without following forks or summons; return None for incomplete costs."""
  try:
    return _trail_cost(store, trail_id)
  except (UnpricedCallError, reading.IncompleteIndexError):
    return None


def strict_trail_cost(store: TrailsStore, trail_id: str) -> Decimal:
  """Sum one trail, raising if the index is incomplete or a call is unpriced."""
  return _trail_cost(store, trail_id)
