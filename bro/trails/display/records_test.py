from typing import get_args

from bro.trails.display import (
  ALL_RECORD_KINDS,
  DisplayRecord,
  RecordKind,
)


def test_display_record_union_is_closed_over_every_record_kind():
  record_types = get_args(DisplayRecord.__value__)
  assert {record_type.kind for record_type in record_types} == ALL_RECORD_KINDS


def test_record_kind_values_are_stable_human_readable_names():
  assert all('_' not in kind.value for kind in RecordKind)
