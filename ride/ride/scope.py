"""Prospective bro credential scopes and credential-store views."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from bro.base import credentials
from bro.llm import providers
from ride.workspace.store import ScopedSecrets

if TYPE_CHECKING:
  from bro.harness import Harness
  from bro.llm.llm import Recipe
  from ride.harness import SessionHarness


class LaunchScopeError(Exception):
  pass


@contextlib.contextmanager
def launch_scope_errors() -> Iterator[None]:
  try:
    yield
  except (ValueError, credentials.SecretNotFound) as error:
    raise LaunchScopeError(str(error)) from error


@dataclass(frozen=True)
class ScopeRecipe:
  name: str
  harness: Harness
  auth_secret: str | None
  llm_key: bool


def launch_recipe(driver: SessionHarness, bro_name: str, llm: str | None) -> Recipe:
  from ride.authority_launch import request
  from ride.authority_scope import checked_recipe
  from ride.bro_worker import BroType
  from ride.configuration_snapshot import ConfigurationSnapshot

  with launch_scope_errors():
    reading = ConfigurationSnapshot.take()
    fields = {'target': bro_name, 'harness': driver.name}
    if llm is not None:
      fields['llm'] = llm
    requested, _ = request(BroType, fields, reading, reading.operator(), forward=False)
    descriptor = reading.rules.normalize(requested, reading)
    return checked_recipe(descriptor, reading, None if llm is None else (llm, '--llm')).recipe


def scoped_secrets(
  bro_name: str,
  scope: ScopeRecipe,
  *,
  recipe: Recipe | None = None,
  cred: Sequence[str] = (),
  grant: Sequence[str] = (),
  revoke: Sequence[str] = (),
  recording: bool = True,
) -> ScopedSecrets:
  from ride.authority_launch import credentials_for, request
  from ride.bro_worker import BroType
  from ride.configuration_snapshot import ConfigurationSnapshot

  with launch_scope_errors():
    reading = ConfigurationSnapshot.take()
    fields = {
      'target': bro_name,
      'harness': scope.harness.name,
      'pass': list(cred),
      'grant': list(grant),
      'revoke': list(revoke),
    }
    if recipe is not None:
      fields['llm'] = providers.format_recipe(recipe)
    requested, _ = request(BroType, fields, reading, reading.operator(), forward=False)
    return credentials_for(
      reading.rules.start(requested, reading.operator(), reading), recording=recording
    )


def credential_store(scoped: ScopedSecrets) -> credentials.Store:
  return credentials.Store(credentials.default_registry(), credentials.STORE_DIR, scoped.selection)


def launch_view_store(scoped: ScopedSecrets) -> credentials.Store:
  with launch_scope_errors():
    return credentials.scoped_view_store(
      credential_store(scoped), scoped.required, optional=scoped.optional
    )
