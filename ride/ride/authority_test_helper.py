"""Authority records for launch-boundary tests."""

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any, TypedDict, cast

from bro.authority.authority import Authority
from bro.authority.rules import Mission
from ride.authority_launch import request
from ride.bro_worker import BroType
from ride.configuration_snapshot import (
  Configuration,
  ConfigurationSnapshot,
  Installation,
  SummonAllowance,
)


def reading(*, declarations=None, config=None) -> ConfigurationSnapshot:
  config = config or {}
  installed = Installation.take()
  if declarations is not None:
    installed = replace(installed, declarations={**installed.declarations, **declarations})
  return ConfigurationSnapshot(
    Configuration.parse(
      {
        'defaults': {
          'harness': 'claude',
          'summon-harness': 'bro',
          'llm': {
            'bro': 'openai:gpt-5.6-terra,reasoning_effort=medium',
            'claude': 'anthropic:claude-opus-5',
          },
          **config.get('defaults', {}),
        },
        **{key: value for key, value in config.items() if key != 'defaults'},
      }
    ),
    {},
    installed,
  )


def mission(
  *,
  grant: Iterable[str] = (),
  revoke: Iterable[str] = (),
  limit: Iterable[str] = (),
  target: str = 'bro',
  source: ConfigurationSnapshot | None = None,
  values: Mapping[str, Any] | None = None,
  top: bool = False,
) -> Mission:
  source = source or reading()
  requested, _ = request(
    BroType,
    {
      'target': target,
      **(values or {}),
      'grant': list(grant),
      'revoke': list(revoke),
      'limit': list(limit),
    },
    source,
    source.operator(),
    forward=False,
  )
  result = source.rules.start(requested, source.operator(), source)
  return replace(result, authority=Authority.top()) if top else result


def continue_immediately(peer, ready, resume, *, opening=None):
  async def run():
    return await ready()

  resume(asyncio.run(run()))


class RootAuthority(TypedDict):
  mission: Mission
  root_allowance: SummonAllowance


def root_authority(mission: Mission) -> RootAuthority:
  snapshot = cast(ConfigurationSnapshot, mission.reading)
  allowance = snapshot.root_allowance(cast(str, mission.descriptor.values['target']))
  return {'mission': mission, 'root_allowance': allowance}
