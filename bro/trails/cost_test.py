import json
from decimal import Decimal

import pytest

from bro.trails.contract_test_helper import start_request
from bro.trails.cost import UnpricedCallError, strict_trail_cost, trail_cost
from bro.trails.local import LocalStore
from bro.trails.model import NoProjector, TrailPointer
from bro.trails.store import ROW_PAGE_SIZE
from bro.trails.transfer import import_trail


def _recording(store: LocalStore, *, summoned_by: TrailPointer | None = None) -> str:
  request = start_request()
  request['record'] = {'format': 'bro', 'version': 2, 'id': request['id']}
  request['run']['recipe'] = {'type': 'openai', 'model': 'gpt-5.6-terra'}
  if summoned_by is not None:
    request['summoned_by'] = summoned_by
  return store.start_trail(request)['id']


def _call(model: str = 'gpt-5.6-terra', *, service_tier: str = 'default') -> str:
  return json.dumps(
    {
      'kind': 'llm_call',
      'at': '2026-11-30T12:00:00Z',
      'wire': 'responses',
      'body': {
        'request': {'model': model},
        'response': {
          'model': model,
          'status': 'completed',
          'service_tier': service_tier,
          'usage': {'input_tokens': 1, 'output_tokens': 1},
          'output': [],
        },
      },
    }
  )


def test_trail_cost_sums_raw_calls_and_service_tiers_with_local_projection(tmp_path):
  store = LocalStore(tmp_path, projector_for=lambda _: None)
  trail = _recording(store)
  store.append_records(trail, 0, [_call(), _call(service_tier='priority')])
  store.end_trail(trail, 'ok')

  with pytest.raises(NoProjector):
    store.get_messages(trail)
  assert trail_cost(store, trail) == Decimal('0.000042')
  assert strict_trail_cost(store, trail) == Decimal('0.000042')


def test_an_unpriced_call_invalidates_the_whole_trail(tmp_path):
  store = LocalStore(tmp_path)
  trail = _recording(store)
  store.append_records(trail, 0, [_call(), _call('unknown')])

  assert trail_cost(store, trail) is None
  with pytest.raises(UnpricedCallError, match='unknown'):
    strict_trail_cost(store, trail)


def test_trail_cost_walks_no_summon_closure(tmp_path):
  store = LocalStore(tmp_path)
  parent = _recording(store)
  store.append_records(parent, 0, [_call()])
  child = _recording(store, summoned_by={'trail_id': parent})
  store.append_records(child, 0, [_call(service_tier='priority')])

  assert trail_cost(store, parent) == Decimal('0.000014')
  assert trail_cost(store, child) == Decimal('0.000028')


def test_a_trail_without_llm_calls_costs_zero(tmp_path):
  store = LocalStore(tmp_path)
  assert trail_cost(store, _recording(store)) == Decimal(0)


def test_a_refusal_on_a_later_page_reprojects_without_double_billing(tmp_path, monkeypatch):
  store = LocalStore(tmp_path)
  trail = _recording(store)
  store.append_records(
    trail,
    0,
    [_call(), *(['non-call record'] * (ROW_PAGE_SIZE - 1)), _call(service_tier='priority')],
  )
  fetch = store.get_messages

  def messages(trail_id, *, after, **kwargs):
    if after is not None:
      raise NoProjector('bro', 2)
    return fetch(trail_id, after=after, **kwargs)

  monkeypatch.setattr(store, 'get_messages', messages)
  assert strict_trail_cost(store, trail) == Decimal('0.000042')


@pytest.mark.parametrize('has_call', [False, True])
def test_a_converted_trail_without_a_recipe_needs_a_provider_only_if_it_has_a_call(
  tmp_path, has_call
):
  source = LocalStore(tmp_path / 'source')
  trail = _recording(source)
  if has_call:
    source.append_records(trail, 0, [_call()])
  store = LocalStore(tmp_path / 'destination')
  with source.export_snapshot(trail) as (header, rows):
    header['run'].pop('recipe')
    import_trail(store, header, rows, source.get_tool)

  if has_call:
    assert trail_cost(store, trail) is None
    with pytest.raises(UnpricedCallError, match='no provider declared for model') as caught:
      strict_trail_cost(store, trail)
    assert caught.value.provider is None and caught.value.model == 'gpt-5.6-terra'
  else:
    assert strict_trail_cost(store, trail) == Decimal(0)
