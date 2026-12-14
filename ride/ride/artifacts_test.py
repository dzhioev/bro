import asyncio
import dataclasses
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import SimpleNamespace
from typing import Any, cast

import pytest

import ride.artifact_bytes
import ride.artifacts
from bro.artifact import (
  EXPORT,
  FETCH,
  LIST,
  LOCATE,
  MINT,
  SHARE,
  compose_ref,
  digest_path,
  split_ref,
)
from bro.broker import brotocol
from bro.broker.dispatcher import Dispatcher
from bro.broker.environment import Talk
from bro.broker.job import STATUS_FILE
from bro.broker.journal import Journal, Record
from bro.mission_types import ArtifactDenied, PeerDescription, UnattributablePeer
from bro.workspace.paths import CONTAINER_ARTIFACTS_ROOT, workspace_dir, workspace_tree
from ride.artifact_bytes import ArtifactBytes, artifact_store
from ride.artifacts import JOB_RUN_NAME, ArtifactAccess, ArtifactControl, JobArtifacts
from ride.bro_worker import BroFacts
from ride.peer_facts import PeerFacts, WorkerFacts
from ride.repo_attachment import repository_attachment
from ride.workspace.metadata import Isolation
from ride.workspace.model import Workspace

ROOT = 'ROOT-CHANNEL'
CHILD = 'CHILD-CHANNEL'
UNKNOWN_REF = f'sha256:{"a" * 64}/unknown.bin'
_DEFAULT_ARTIFACT_VIEW = PurePosixPath(CONTAINER_ARTIFACTS_ROOT)


@pytest.fixture
def workspace(tmp_path):
  workspace = Workspace.ensure('ws', (repository_attachment(tmp_path, 'ws'),), Isolation.BOXED)
  workspace_tree('ws').mkdir(parents=True)
  return workspace


@pytest.fixture
def content(workspace):
  with artifact_store(workspace.name) as content:
    content.provision_mint(workspace.name)
    content.view(workspace.name)
    yield content


@pytest.fixture
def store(workspace, content):
  return ArtifactAccess(workspace.name, content)


def PeerIdentity(
  workspace: str,
  tree: Path,
  manual: bool = False,
  artifact_view: PurePosixPath | None = _DEFAULT_ARTIFACT_VIEW,
) -> PeerDescription:
  if manual:
    artifact_view = None
  return PeerDescription(
    mission='mission',
    workspace=workspace,
    tree=tree,
    tree_view=tree if artifact_view is None else Path('/tree'),
    type='bro',
    expected=manual,
    artifact_view=artifact_view,
    published_ports=(),
    depth=0,
  )


def _root_identity() -> PeerDescription:
  return PeerIdentity(workspace='ws', tree=workspace_tree('ws'))


def _unboxed_root_identity() -> PeerDescription:
  return PeerIdentity(workspace='ws', tree=workspace_tree('ws'), artifact_view=None)


def _tree_file(name: str, content: bytes) -> str:
  path = workspace_tree('ws') / name
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_bytes(content)
  return name


def _object(ref: str) -> Path:
  digest, _ = split_ref(ref)
  return ride.artifact_bytes.store_dir('ws') / 'objects' / digest


def _staged_entries() -> list[Path]:
  return list((ride.artifact_bytes.store_dir('ws') / 'staging').glob('*/*'))


def _audit(ride_name: str = 'ws') -> list[dict]:
  lines = ride.artifacts.audit_file(ride_name).read_text().splitlines()
  return [json.loads(line) for line in lines]


class TestEntryMint:
  def test_ingests_a_private_copy_with_ancestor_reach_and_entry_origin(self, store, content):
    directory = content.provision_mint('child')
    entry = directory / 'staged.bin'
    entry.write_bytes(b'payload')
    ref, size = store.mint_entry(
      PeerIdentity('child', workspace_tree('ws')), ('ws',), entry.name, 'report.bin'
    )
    entry.write_bytes(b'rewritten')
    assert _object(ref).read_bytes() == b'payload'
    assert size == len(b'payload')
    assert split_ref(ref)[1] == 'report.bin'
    assert store.reachable(ref, 'child')
    assert store.reachable(ref, 'ws')
    assert not store.reachable(ref, 'sibling')
    assert _audit()[-1]['path'] == 'entry:staged.bin'
    assert list(ride.artifact_bytes.view_dir('ws', 'ws').iterdir()) == []

  @pytest.mark.parametrize('kind', ['missing', 'symlink', 'fifo', 'directory', 'socket'])
  def test_refuses_an_entry_that_is_not_a_regular_file(self, store, tmp_path, monkeypatch, kind):
    import socket

    entry = ride.artifact_bytes.mint_dir('ws', 'ws') / 'entry'
    outside = tmp_path / 'outside'
    outside.write_bytes(b'never minted')
    with socket.socket(socket.AF_UNIX) as server:
      if kind == 'symlink':
        entry.symlink_to(outside)
      elif kind == 'fifo':
        os.mkfifo(entry)
      elif kind == 'directory':
        entry.mkdir()
      elif kind == 'socket':
        with monkeypatch.context() as environment:
          environment.chdir(entry.parent)
          server.bind(entry.name)
      error = (
        'no entry entry in the mint directory'
        if kind == 'missing'
        else 'entry entry is not a regular file'
      )
      with pytest.raises(ArtifactDenied, match=error):
        store.mint_entry(_root_identity(), (), entry.name, 'report')
    assert store.readable('ws') == []

  def test_a_workspace_without_a_provisioned_directory_is_denied(self, store):
    with pytest.raises(ArtifactDenied, match='no mint directory for this peer'):
      store.mint_entry(PeerIdentity('manual', workspace_tree('ws'), manual=True), (), 'x', 'x')

  def test_entry_mints_share_tree_mint_dedup_and_cap(self, store, monkeypatch):
    entry = ride.artifact_bytes.mint_dir('ws', 'ws') / 'entry'
    entry.write_bytes(b'payload')
    ref, size = store.mint_entry(_root_identity(), (), entry.name, 'first')
    monkeypatch.setattr(ride.artifacts, 'MAX_STORE_BYTES', size)
    second, _ = store.mint_entry(_root_identity(), (), entry.name, 'second')
    assert split_ref(second)[0] == split_ref(ref)[0]
    entry.write_bytes(b'different')
    with pytest.raises(ArtifactDenied, match='byte cap'):
      store.mint_entry(_root_identity(), (), entry.name, 'third')


class TestMint:
  def test_mints_a_file_without_materializing_it(self, store):
    relative = _tree_file('out/a.bin', b'payload')
    ref, size = store.mint(_root_identity(), (), str(Path('/tree') / relative))
    digest = digest_path(workspace_tree('ws') / relative)
    assert ref == f'{digest}/a.bin'
    assert size == 7
    assert _object(ref).read_bytes() == b'payload'
    assert store.readable('ws') == [ref]
    assert list(ride.artifact_bytes.view_dir('ws', 'ws').iterdir()) == []
    [entry] = _audit()
    assert entry['event'] == 'mint'
    assert entry['ride'] == 'ws'
    assert entry['peer'] == 'ws'
    assert entry['path'] == str(Path('/tree') / relative)
    assert entry['ref'] == ref
    assert entry['size'] == 7
    assert entry['shared_with'] == ['ws']

  def test_stored_bytes_are_private_to_the_store(self, store):
    relative = _tree_file('a.bin', b'payload')
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / relative))
    (workspace_tree('ws') / relative).write_bytes(b'REWRITTEN AFTER MINT')
    assert _object(ref).read_bytes() == b'payload'

  def test_reminting_identical_content_is_free(self, store, monkeypatch):
    first = _tree_file('a.bin', b'payload')
    second = _tree_file('b.bin', b'payload')
    ref, size = store.mint(_root_identity(), (), str(Path('/tree') / first))
    # the cap admits one copy of the content; the dedup mint still fits, so the
    # re-mint under another name stored nothing new
    monkeypatch.setattr(ride.artifacts, 'MAX_STORE_BYTES', size)
    digest, _ = split_ref(ref)
    assert store.mint(_root_identity(), (), str(Path('/tree') / second)) == (
      f'{digest}/b.bin',
      size,
    )
    different = _tree_file('c.bin', b'other!!')
    with pytest.raises(ArtifactDenied, match='byte cap'):
      store.mint(_root_identity(), (), str(Path('/tree') / different))

  def test_mints_a_directory_with_normalized_modes(self, store):
    tree = workspace_tree('ws')
    (tree / 'bundle' / 'sub').mkdir(parents=True)
    (tree / 'bundle' / 'data.txt').write_bytes(b'alpha')
    (tree / 'bundle' / 'data.txt').chmod(0o600)
    (tree / 'bundle' / 'sub' / 'tool').write_bytes(b'#!/bin/sh\n')
    (tree / 'bundle' / 'sub' / 'tool').chmod(0o700)
    os.symlink('data.txt', tree / 'bundle' / 'link')
    ref, size = store.mint(_root_identity(), (), str(Path('/tree') / 'bundle'))
    assert ref == compose_ref(digest_path(tree / 'bundle'), 'bundle')
    stored = _object(ref)
    assert digest_path(stored) == split_ref(ref)[0]
    assert (stored / 'data.txt').stat().st_mode & 0o777 == 0o644
    assert (stored / 'sub' / 'tool').stat().st_mode & 0o777 == 0o755
    assert os.readlink(stored / 'link') == 'data.txt'
    assert size == len(b'alpha') + len(b'#!/bin/sh\n')

  def test_an_explicit_name_names_the_ref_and_the_view_entry(self, store):
    ref, _ = store.mint(
      _root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')), 'renamed.txt'
    )
    digest, name = split_ref(ref)
    assert name == 'renamed.txt'
    assert _audit()[-1]['path'] == '/tree/a.bin'
    store.fetch(_root_identity(), ref)
    assert (
      ride.artifact_bytes.view_dir('ws', 'ws') / digest / 'renamed.txt'
    ).read_bytes() == b'payload'

  def test_the_tree_root_can_be_minted(self, store):
    _tree_file('a.bin', b'payload')
    ref, _ = store.mint(_root_identity(), (), '/tree')
    store.fetch(_root_identity(), ref)
    assert (ride.artifact_bytes.view_dir('ws', 'ws') / ref / 'a.bin').read_bytes() == b'payload'

  def test_equal_names_of_different_content_do_not_collide(self, store):
    first, _ = store.mint(
      _root_identity(), (), str(Path('/tree') / _tree_file('one/report.md', b'first'))
    )
    second, _ = store.mint(
      _root_identity(), (), str(Path('/tree') / _tree_file('two/report.md', b'second'))
    )
    assert first != second
    store.fetch(_root_identity(), first)
    store.fetch(_root_identity(), second)
    view = ride.artifact_bytes.view_dir('ws', 'ws')
    assert (view / first).read_bytes() == b'first'
    assert (view / second).read_bytes() == b'second'

  def test_one_content_under_two_names_keeps_both_view_entries(self, store):
    first, _ = store.mint(
      _root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload'))
    )
    second, _ = store.mint(
      _root_identity(), (), str(Path('/tree') / _tree_file('b.bin', b'payload'))
    )
    store.fetch(_root_identity(), first)
    store.fetch(_root_identity(), second)
    view = ride.artifact_bytes.view_dir('ws', 'ws')
    assert sorted(path.name for path in (view / split_ref(first)[0]).iterdir()) == [
      'a.bin',
      'b.bin',
    ]
    assert (view / first).stat().st_ino == (view / second).stat().st_ino

  def test_shared_with_covers_the_minter_and_its_ancestors(self, store):
    relative = _tree_file('a.bin', b'payload')
    child = PeerIdentity(workspace='broker-CH', tree=workspace_tree('ws'))
    ref, _ = store.mint(child, ('ws',), str(Path('/tree') / relative))
    assert store.reachable(ref, 'broker-CH')
    assert store.reachable(ref, 'ws')
    assert not store.reachable(ref, 'broker-OTHER')

  def test_a_mint_reaches_every_reader_without_materializing_for_any(self, store, content):
    content.view('broker-CH')
    relative = _tree_file('a.bin', b'payload')
    child = PeerIdentity(workspace='broker-CH', tree=workspace_tree('ws'))
    ref, _ = store.mint(child, ('ws',), str(Path('/tree') / relative))
    assert store.readable('broker-CH') == [ref]
    assert store.readable('ws') == [ref]
    assert list(ride.artifact_bytes.view_dir('ws', 'broker-CH').iterdir()) == []
    assert list(ride.artifact_bytes.view_dir('ws', 'ws').iterdir()) == []

  @pytest.mark.parametrize(
    ('relative', 'error'),
    [
      ('/etc/passwd', 'outside the tree'),
      ('relative.bin', 'must be an absolute path'),
      ('/tree/../outside', 'outside the tree'),
      ('/tree/absent.bin', 'no file or directory'),
    ],
  )
  def test_bad_paths_are_denied(self, store, relative, error):
    with pytest.raises(ArtifactDenied, match=error):
      store.mint(_root_identity(), (), relative)

  @pytest.mark.parametrize('boxed', [False, True])
  def test_a_symlink_outside_the_tree_is_denied(self, store, tmp_path, boxed):
    outside = tmp_path / 'outside'
    outside.write_bytes(b'private')
    (workspace_tree('ws') / 'link').symlink_to(outside)
    identity = _root_identity() if boxed else _unboxed_root_identity()
    path = str(identity.tree_view / 'link')

    with pytest.raises(ArtifactDenied, match='crosses a symbolic link') as raised:
      store.mint(identity, (), path)

    assert repr(path) in str(raised.value)
    assert store.readable('ws') == []

  @pytest.mark.parametrize('last', [False, True])
  def test_even_a_link_inside_the_tree_is_not_followed(self, store, last):
    _tree_file('real/data', b'payload')
    tree = workspace_tree('ws')
    (tree / 'link').symlink_to('real/data' if last else 'real')
    path = '/tree/link' if last else '/tree/link/data'
    with pytest.raises(ArtifactDenied, match="crosses a symbolic link at 'link'"):
      store.mint(_root_identity(), (), path)
    assert store.readable('ws') == []

  @pytest.mark.parametrize('component', ['.', '..'])
  def test_dot_components_are_not_normalized_away(self, store, component):
    _tree_file('data', b'payload')
    with pytest.raises(ArtifactDenied, match='outside the tree'):
      store.mint(_root_identity(), (), f'/tree/{component}/data')

  @pytest.mark.parametrize('components', [('.',), ('..',), ('a/b',), ('',)])
  def test_the_opening_rejects_non_component_names(self, store, components):
    with pytest.raises(ValueError, match='invalid path component'):
      with ride.artifact_bytes._open_source(workspace_tree('ws'), components):
        pytest.fail('invalid components were opened')

  def test_a_fifo_source_is_refused_without_reading_it(self, store):
    os.mkfifo(workspace_tree('ws') / 'pipe')
    with pytest.raises(ArtifactDenied, match='not a file or directory'):
      store.mint(_root_identity(), (), '/tree/pipe')

  @pytest.mark.parametrize('kind', ['directory', 'fifo', 'link'])
  def test_a_file_only_opening_refuses_other_types(self, store, kind):
    tree = workspace_tree('ws')
    _tree_file('regular', b'payload')
    if kind == 'directory':
      (tree / 'entry').mkdir()
    elif kind == 'fifo':
      os.mkfifo(tree / 'entry')
    else:
      (tree / 'entry').symlink_to('regular')
    with pytest.raises(ValueError, match='not a regular file|symbolic link'):
      with ride.artifact_bytes._open_source(tree, ['entry'], file_only=True):
        pytest.fail('non-file source was opened')

  def test_replacing_an_opened_middle_component_keeps_its_directory(
    self, store, monkeypatch, tmp_path
  ):
    tree = workspace_tree('ws')
    _tree_file('middle/data', b'payload')
    (tmp_path / 'data').write_bytes(b'private')
    open_component = ride.artifact_bytes._open_component

    def racing(stack, parent, component, *, directory):
      descriptor = open_component(stack, parent, component, directory=directory)
      if component == 'middle':
        (tree / 'middle').rename(tree / 'saved')
        (tree / 'middle').symlink_to(tmp_path)
      return descriptor

    monkeypatch.setattr(ride.artifact_bytes, '_open_component', racing)
    ref, _ = store.mint(_root_identity(), (), '/tree/middle/data')
    assert _object(ref).read_bytes() == b'payload'

  @pytest.mark.parametrize('directory', [False, True])
  def test_replacing_an_opened_source_cannot_redirect_its_copy(
    self, store, monkeypatch, tmp_path, directory
  ):
    tree = workspace_tree('ws')
    _tree_file('source/data' if directory else 'source', b'payload')
    outside = tmp_path / 'outside'
    if directory:
      outside.mkdir()
      (outside / 'data').write_bytes(b'private')
    else:
      outside.write_bytes(b'private')
    copy = ride.artifact_bytes._private_copy

    def racing(source, destination, prefix=''):
      (tree / 'source').rename(tree / 'saved')
      (tree / 'source').symlink_to(outside)
      return copy(source, destination, prefix)

    monkeypatch.setattr(ride.artifact_bytes, '_private_copy', racing)
    ref, size = store.mint(_root_identity(), (), '/tree/source')
    copied = _object(ref) / 'data' if directory else _object(ref)
    assert copied.read_bytes() == b'payload'
    assert size == len(b'payload')
    assert digest_path(_object(ref)) == split_ref(ref)[0]

  @pytest.mark.parametrize('directory', [False, True])
  @pytest.mark.parametrize('after_open', [False, True])
  def test_a_directory_entry_swapped_for_a_link_is_never_followed(
    self, store, monkeypatch, tmp_path, directory, after_open
  ):
    tree = workspace_tree('ws')
    _tree_file('bundle/entry/data' if directory else 'bundle/entry', b'payload')
    outside = tmp_path / 'outside'
    if directory:
      outside.mkdir()
      (outside / 'data').write_bytes(b'private')
    else:
      outside.write_bytes(b'private')
    open_component = ride.artifact_bytes._open_component

    def swap():
      (tree / 'bundle/entry').rename(tree / 'saved')
      (tree / 'bundle/entry').symlink_to(outside)

    def racing(stack, parent, component, *, directory):
      if component == 'entry' and not after_open:
        swap()
      descriptor = open_component(stack, parent, component, directory=directory)
      if component == 'entry' and after_open:
        swap()
      return descriptor

    monkeypatch.setattr(ride.artifact_bytes, '_open_component', racing)
    if not after_open:
      with pytest.raises(ArtifactDenied, match='symbolic link'):
        store.mint(_root_identity(), (), '/tree/bundle')
      assert store.readable('ws') == []
    else:
      ref, _ = store.mint(_root_identity(), (), '/tree/bundle')
      copied = _object(ref) / 'entry/data' if directory else _object(ref) / 'entry'
      assert copied.read_bytes() == b'payload'
    assert not _staged_entries()

  def test_an_escaping_symlink_inside_the_tree_is_denied(self, store):
    tree = workspace_tree('ws')
    (tree / 'bundle').mkdir()
    os.symlink('/etc/passwd', tree / 'bundle' / 'evil')
    with pytest.raises(ArtifactDenied, match='escapes the directory'):
      store.mint(_root_identity(), (), str(Path('/tree') / 'bundle'))
    assert not _staged_entries()

  def test_an_unsupported_entry_is_denied(self, store):
    tree = workspace_tree('ws')
    (tree / 'bundle').mkdir()
    os.mkfifo(tree / 'bundle' / 'pipe')
    with pytest.raises(ArtifactDenied, match='unsupported entry type'):
      store.mint(_root_identity(), (), str(Path('/tree') / 'bundle'))

  def test_a_mint_past_the_byte_cap_is_denied(self, store, monkeypatch):
    monkeypatch.setattr(ride.artifacts, 'MAX_STORE_BYTES', 3)
    relative = _tree_file('a.bin', b'payload')
    with pytest.raises(ArtifactDenied, match='byte cap'):
      store.mint(_root_identity(), (), str(Path('/tree') / relative))
    assert not _staged_entries()
    assert store.readable('ws') == []


class TestReachAndResolve:
  def test_resolve_answers_the_object_path_for_a_reader(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    assert store.resolve(ref, 'ws') == _object(ref)

  def test_reach_is_to_the_content_under_any_name(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    renamed = compose_ref(split_ref(ref)[0], 'renamed.bin')
    assert store.reachable(renamed, 'ws')
    assert store.resolve(renamed, 'ws') == _object(ref)

  def test_denial_is_uniform_between_unknown_and_unshared(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    with pytest.raises(ArtifactDenied) as unshared:
      store.resolve(ref, 'broker-OTHER')
    with pytest.raises(ArtifactDenied) as unknown:
      store.resolve(UNKNOWN_REF, 'broker-OTHER')
    assert str(unshared.value) == f'artifact {ref} is not shared with this peer'
    assert str(unknown.value) == f'artifact {UNKNOWN_REF} is not shared with this peer'


class TestShare:
  def test_share_extends_reach_alone(self, store, content):
    content.view('broker-CH')
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    store.share([ref], to='broker-CH', by='ws')
    assert store.reachable(ref, 'broker-CH')
    assert store.readable('broker-CH') == [ref]
    assert list(ride.artifact_bytes.view_dir('ws', 'broker-CH').iterdir()) == []
    assert _audit()[-1] == {
      **_audit()[-1],
      'event': 'share',
      'by': 'ws',
      'to': 'broker-CH',
      'refs': [ref],
    }

  def test_sharing_nothing_writes_nothing(self, store):
    store.share([], to='broker-CH', by='ws')
    assert not ride.artifacts.audit_file('ws').exists()

  def test_a_reader_lists_refs_in_the_order_they_reached_it_once_each(self, store):
    first, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'first')))
    second, _ = store.mint(
      _root_identity(), (), str(Path('/tree') / _tree_file('b.bin', b'second'))
    )
    store.share([second, first], to='broker-CH', by='ws')
    store.share([second], to='broker-CH', by='ws')
    assert store.readable('broker-CH') == [second, first]
    assert store.readable('broker-OTHER') == []


class TestHostReach:
  def test_the_operator_reads_only_what_a_session_exported(self, store, tmp_path):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    with pytest.raises(ArtifactDenied, match='not available to the operator'):
      store.copy_to_host(ref, tmp_path / 'out')
    store.export(ref, by='ws')
    destination = store.copy_to_host(ref, tmp_path / 'out')
    assert destination == tmp_path / 'out' / 'a.bin'
    assert destination.read_bytes() == b'payload'
    assert [entry['event'] for entry in _audit()] == ['mint', 'export', 'host-fetch']

  def test_an_exported_ref_reaches_no_other_peer(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    store.export(ref, by='ws')
    assert not store.reachable(ref, 'broker-OTHER')

  def test_the_operator_lists_exports_and_its_own_shares_alone(self, store, tmp_path):
    exported, _ = store.mint(
      _root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'exported'))
    )
    store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('b.bin', b'kept')))
    store.export(exported, by='ws')
    source = tmp_path / 'notes.txt'
    source.write_bytes(b'from the host')
    shared, _ = store.share_from_host(source, 'notes.txt', to='broker-CH')
    assert store.host_readable() == [exported, shared]

  def test_copying_never_replaces_an_existing_path(self, store, tmp_path):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    store.export(ref, by='ws')
    (tmp_path / 'a.bin').write_bytes(b'mine')
    with pytest.raises(ArtifactDenied, match='already exists'):
      store.copy_to_host(ref, tmp_path)
    assert (tmp_path / 'a.bin').read_bytes() == b'mine'

  @pytest.mark.parametrize('directory_ref', [False, True])
  def test_a_destination_created_during_the_copy_is_never_replaced(
    self, store, tmp_path, monkeypatch, directory_ref
  ):
    if directory_ref:
      _tree_file('out/a/inner.txt', b'payload')
      relative = 'out/a'
    else:
      relative = _tree_file('a', b'payload')
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / relative))
    store.export(ref, by='ws')
    copy = ride.artifact_bytes._private_copy

    def racing(source, destination, prefix=''):
      total = copy(source, destination, prefix)
      (tmp_path / 'a').mkdir() if directory_ref else (tmp_path / 'a').write_bytes(b'mine')
      return total

    monkeypatch.setattr(ride.artifact_bytes, '_private_copy', racing)
    with pytest.raises(ArtifactDenied, match='already exists'):
      store.copy_to_host(ref, tmp_path)
    assert (tmp_path / 'a').is_dir() if directory_ref else (tmp_path / 'a').read_bytes() == b'mine'
    assert not list(tmp_path.glob('.*'))

  def test_a_host_path_is_shared_with_the_target_and_stays_readable_to_the_operator(
    self, store, tmp_path
  ):
    source = tmp_path / 'notes.txt'
    source.write_bytes(b'from the host')
    ref, size = store.share_from_host(source, 'notes.txt', to='broker-CH')
    assert size == 13
    assert store.reachable(ref, 'broker-CH')
    assert not store.reachable(ref, 'ws')
    assert not ride.artifact_bytes.view_dir('ws', 'broker-CH').exists()
    store.share_to_peer(ref, to='broker-OTHER')
    assert store.reachable(ref, 'broker-OTHER')

  def test_a_host_named_link_keeps_the_operators_namespace(self, store, tmp_path):
    (tmp_path / 'data').write_bytes(b'payload')
    (tmp_path / 'link').symlink_to('data')
    ref, _ = store.share_from_host(tmp_path / 'link', 'report', to='ws')
    assert _object(ref).read_bytes() == b'payload'

  def test_the_operator_cannot_share_a_ref_it_cannot_read(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    with pytest.raises(ArtifactDenied, match='not available to the operator'):
      store.share_to_peer(ref, to='broker-CH')


class TestFetch:
  def test_a_container_peer_gets_its_view_path(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    assert store.fetch(_root_identity(), ref) == str(CONTAINER_ARTIFACTS_ROOT / ref)
    assert (ride.artifact_bytes.view_dir('ws', 'ws') / ref).stat().st_ino == _object(
      ref
    ).stat().st_ino
    assert _audit()[-1]['event'] == 'fetch'
    assert _audit()[-1]['peer'] == 'ws'
    assert _audit()[-1]['ref'] == ref
    assert _audit()[-1]['checked'] is False

  def test_a_directory_ref_is_a_hardlinked_tree_in_the_view(self, store):
    _tree_file('bundle/sub/data.txt', b'alpha')
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / 'bundle'))
    store.fetch(_root_identity(), ref)
    entry = ride.artifact_bytes.view_dir('ws', 'ws') / ref / 'sub' / 'data.txt'
    assert entry.stat().st_ino == (_object(ref) / 'sub' / 'data.txt').stat().st_ino
    assert not _staged_entries()

  def test_a_shared_boxed_child_gets_its_view_path(self, store, content, tmp_path):
    Workspace.create(
      'broker-CH', (repository_attachment(tmp_path, 'broker-CH'),), Isolation.BOXED, throwaway=True
    )
    content.view('broker-CH')
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    store.share([ref], to='broker-CH', by='ws')
    child = PeerIdentity(
      workspace='broker-CH',
      tree=workspace_tree('broker-CH'),
      artifact_view=PurePosixPath('/tree/shared'),
    )
    assert store.fetch(child, ref) == f'/tree/shared/{ref}'
    assert (ride.artifact_bytes.view_dir('ws', 'broker-CH') / ref).read_bytes() == b'payload'

  def test_a_boxed_peer_without_a_view_directory_fails(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    store.share([ref], to='broker-CH', by='ws')
    child = PeerIdentity(workspace='broker-CH', tree=workspace_tree('ws'))
    with pytest.raises(RuntimeError, match='has no artifact view directory'):
      store.fetch(child, ref)

  def test_a_shared_unboxed_child_gets_a_private_workspace_copy(self, store, tmp_path):
    workspace = Workspace.create(
      'broker-CH',
      (repository_attachment(tmp_path, 'broker-CH'),),
      Isolation.UNBOXED,
      throwaway=True,
    )
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    store.share([ref], to=workspace.name, by='ws')
    child = PeerIdentity(workspace=workspace.name, tree=workspace.tree, artifact_view=None)

    path = Path(store.fetch(child, ref))

    assert path == workspace.path / 'artifacts' / ref
    assert path.read_bytes() == b'payload'

  def test_the_unboxed_root_gets_a_private_copy_and_a_repeat_keeps_it(self, workspace, store):
    ref, _ = store.mint(
      _unboxed_root_identity(), (), str(workspace_tree('ws') / _tree_file('a.bin', b'payload'))
    )
    path = store.fetch(_unboxed_root_identity(), ref)
    copy = workspace_dir('ws') / 'artifacts' / ref
    assert path == str(copy)
    assert copy.read_bytes() == b'payload'
    copy.write_bytes(b'edited')
    assert _object(ref).read_bytes() == b'payload'
    assert store.fetch(_unboxed_root_identity(), ref) == path
    assert copy.read_bytes() == b'edited'

  @pytest.mark.parametrize('directory_ref', [False, True])
  def test_a_checked_fetch_replaces_a_copy_that_no_longer_matches(self, store, directory_ref):
    relative = 'bundle' if directory_ref else 'a.bin'
    _tree_file('bundle/data.txt' if directory_ref else 'a.bin', b'payload')
    ref, _ = store.mint(_unboxed_root_identity(), (), str(workspace_tree('ws') / relative))
    copy = Path(store.fetch(_unboxed_root_identity(), ref))
    edited = copy / 'data.txt' if directory_ref else copy
    edited.write_bytes(b'edited')

    assert store.fetch(_unboxed_root_identity(), ref, checked=True) == str(copy)

    assert edited.read_bytes() == b'payload'
    assert digest_path(copy) == split_ref(ref)[0]
    assert sorted(path.name for path in copy.parent.iterdir()) == [split_ref(ref)[1]]
    assert _audit()[-1]['checked'] is True

  @pytest.mark.parametrize('dangling', [False, True])
  def test_a_checked_fetch_replaces_a_symlink_without_following_it(self, store, tmp_path, dangling):
    ref, _ = store.mint(
      _unboxed_root_identity(), (), str(workspace_tree('ws') / _tree_file('a.bin', b'payload'))
    )
    copy = Path(store.fetch(_unboxed_root_identity(), ref))
    target = tmp_path / 'elsewhere'
    if not dangling:
      target.mkdir()
      (target / 'kept.txt').write_bytes(b'not the artifact')
    copy.unlink()
    copy.symlink_to(target)

    assert store.fetch(_unboxed_root_identity(), ref, checked=True) == str(copy)

    assert not copy.is_symlink()
    assert copy.read_bytes() == b'payload'
    assert sorted(path.name for path in copy.parent.iterdir()) == [split_ref(ref)[1]]
    if not dangling:
      assert (target / 'kept.txt').read_bytes() == b'not the artifact'

  def test_a_checked_fetch_keeps_a_matching_copy(self, workspace, store):
    ref, _ = store.mint(
      _unboxed_root_identity(), (), str(workspace_tree('ws') / _tree_file('a.bin', b'payload'))
    )
    copy = Path(store.fetch(_unboxed_root_identity(), ref))
    inode = copy.stat().st_ino
    store.fetch(_unboxed_root_identity(), ref, checked=True)
    assert copy.stat().st_ino == inode

  def test_a_checked_fetch_fails_when_the_stored_content_changed(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    store.fetch(_root_identity(), ref)
    _object(ref).write_bytes(b'corrupted')
    assert store.fetch(_root_identity(), ref) == str(CONTAINER_ARTIFACTS_ROOT / ref)
    with pytest.raises(RuntimeError, match='no longer matches its digest'):
      store.fetch(_root_identity(), ref, checked=True)

  def test_an_unboxed_joined_member_uses_the_partys_workspace_copy(self, workspace, store):
    ref, _ = store.mint(
      _unboxed_root_identity(), (), str(workspace_tree('ws') / _tree_file('a.bin', b'payload'))
    )
    member = PeerIdentity(workspace='ws', tree=workspace.tree, artifact_view=None)

    path = Path(store.fetch(member, ref))

    assert path == workspace.path / 'artifacts' / ref
    assert path.read_bytes() == b'payload'

  def test_a_manual_child_is_denied_with_the_reason(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    store.share([ref], to='my-manual', by='ws')
    manual = PeerIdentity(workspace='my-manual', tree=workspace_tree('my-manual'), manual=True)
    with pytest.raises(ArtifactDenied, match='manually launched worker'):
      store.fetch(manual, ref)
    with pytest.raises(ArtifactDenied, match='manually launched worker'):
      store.locate(manual, ref)
    assert store.readable('my-manual') == [ref]

  def test_an_unreachable_ref_is_denied_uniformly(self, store):
    with pytest.raises(ArtifactDenied, match='is not shared with this peer'):
      store.fetch(_root_identity(), UNKNOWN_REF)
    with pytest.raises(ArtifactDenied, match='is not shared with this peer'):
      store.locate(_root_identity(), UNKNOWN_REF)

  def test_a_reader_fetches_reached_content_under_a_new_name_which_it_then_lists(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    renamed = compose_ref(split_ref(ref)[0], 'renamed.bin')
    assert store.fetch(_root_identity(), renamed) == str(CONTAINER_ARTIFACTS_ROOT / renamed)
    assert (ride.artifact_bytes.view_dir('ws', 'ws') / renamed).read_bytes() == b'payload'
    assert store.readable('ws') == [ref, renamed]


class TestLocate:
  def test_locate_answers_a_fetched_ref_and_refuses_an_unfetched_one(self, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    with pytest.raises(ArtifactDenied, match='not fetched yet; fetch it first'):
      store.locate(_root_identity(), ref)
    assert not (ride.artifact_bytes.view_dir('ws', 'ws') / ref).exists()
    path = store.fetch(_root_identity(), ref)
    assert store.locate(_root_identity(), ref) == path

  def test_locate_answers_an_unboxed_copy(self, workspace, store):
    ref, _ = store.mint(
      _unboxed_root_identity(), (), str(workspace_tree('ws') / _tree_file('a.bin', b'payload'))
    )
    path = store.fetch(_unboxed_root_identity(), ref)
    assert store.locate(_unboxed_root_identity(), ref) == path


@pytest.mark.parametrize('kind', ['file', 'directory', 'empty-directory'])
def test_publish_drops_a_duplicate_without_replacing_the_object(content, tmp_path, kind):
  source = tmp_path / 'source'
  if kind == 'file':
    source.write_bytes(b'payload')
  else:
    source.mkdir()
    if kind == 'directory':
      (source / 'file').write_bytes(b'payload')
  first = content.store(source)
  second = content.store(source)
  assert first.path.exists() and second.path.exists()
  assert not content.object_path(first.digest).exists()
  content.publish(first)
  object_path = content.object_path(first.digest)
  inode = object_path.stat().st_ino
  content.publish(second)
  assert object_path.stat().st_ino == inode
  assert digest_path(object_path) == first.digest
  assert not _staged_entries()


def test_a_pending_admission_refuses_a_different_kind_with_the_same_digest(
  workspace, store, content, monkeypatch
):
  directory = workspace.tree / 'empty'
  directory.mkdir()
  file = workspace.tree / _tree_file('manifest', b'[]')
  assert digest_path(directory) == digest_path(file)
  admitted = threading.Event()
  release = threading.Event()
  publish = content.publish

  def held_publish(staged):
    assert staged.directory, 'the file should not have reached publication'
    admitted.set()
    assert release.wait(10), 'the admitted directory was not released'
    publish(staged)

  monkeypatch.setattr(content, 'publish', held_publish)
  identity = _root_identity()
  with ThreadPoolExecutor(1) as worker:
    pending = worker.submit(store.mint, identity, (), '/tree/empty')
    with ExitStack() as cleanup:
      cleanup.callback(release.set)
      assert admitted.wait(10), 'the directory was not admitted'
      with pytest.raises(ArtifactDenied, match='different kind or size'):
        store.mint(identity, (), '/tree/manifest')
      assert len(_staged_entries()) == 1
    ref, size = pending.result(timeout=10)
  assert size == 0
  assert _object(ref).is_dir()
  assert store.readable('ws') == [ref]
  assert not _staged_entries()


def test_closing_a_launcher_drops_its_unpublished_copy_only(workspace, content):
  source = workspace.tree / _tree_file('file', b'payload')
  kept = content.store(source)
  with closing(ArtifactBytes(workspace.name)) as other:
    abandoned = other.store(source)
    assert abandoned.path.exists()
  assert not abandoned.path.parent.exists()
  assert kept.path.exists()


@pytest.mark.parametrize('boxed', [False, True])
def test_two_launchers_serialize_placement_in_the_same_party(
  workspace, content, monkeypatch, boxed
):
  source = workspace.tree / 'bundle'
  source.mkdir()
  (source / 'file').write_bytes(b'payload')
  staged = content.store(source)
  content.publish(staged)
  ref = compose_ref(staged.digest, source.name)
  view = _DEFAULT_ARTIFACT_VIEW if boxed else None
  build_name = '_link_tree' if boxed else '_private_copy'
  build = getattr(ride.artifact_bytes, build_name)
  flock = ride.artifact_bytes.fcntl.flock
  building = threading.Event()
  second_tries_lock = threading.Event()
  release = threading.Event()
  builds = []

  def held_build(*args):
    builds.append(args)
    building.set()
    assert release.wait(10), 'the first copy was not released'
    return build(*args)

  def observe_contention(handle, operation):
    if building.is_set():
      with pytest.raises(BlockingIOError):
        flock(handle, operation | ride.artifact_bytes.fcntl.LOCK_NB)
      second_tries_lock.set()
    return flock(handle, operation)

  monkeypatch.setattr(ride.artifact_bytes, build_name, held_build)
  monkeypatch.setattr(ride.artifact_bytes.fcntl, 'flock', observe_contention)
  with closing(ArtifactBytes(workspace.name)) as member, ThreadPoolExecutor(2) as workers:
    first = workers.submit(content.materialize, workspace.name, view, ref, checked=False)
    with ExitStack() as cleanup:
      cleanup.callback(release.set)
      assert building.wait(10), 'the first fetch did not start building its copy'
      second = workers.submit(member.materialize, workspace.name, view, ref, checked=False)
      assert second_tries_lock.wait(10), 'the second fetch did not contend on the party lock'
    assert first.result(timeout=10) == second.result(timeout=10)
    assert len(builds) == 1


@pytest.mark.parametrize('operation', ['fetch', 'locate', 'resolve'])
def test_reach_is_checked_before_asking_for_bytes(store, content, monkeypatch, operation):
  ref, _ = store.mint(_root_identity(), (), '/tree/' + _tree_file('file', b'payload'))
  child = PeerIdentity(workspace='child', tree=workspace_tree('child'))
  for method in ('materialize', 'locate', 'object_path'):
    monkeypatch.setattr(content, method, lambda *a, **kw: pytest.fail('called without reach'))
  with pytest.raises(ArtifactDenied, match='not shared'):
    if operation == 'resolve':
      store.resolve(ref, child.workspace)
    else:
      getattr(store, operation)(child, ref)


class TestLifecycle:
  def test_opening_wipes_a_leftover_store(self, workspace):
    old = ArtifactBytes(workspace.name)
    source = workspace.tree / _tree_file('a.bin', b'payload')
    staged = old.store(source)
    old.publish(staged)
    assert old.object_path(staged.digest).is_file()

    with artifact_store(workspace.name) as fresh:
      assert not fresh.object_path(staged.digest).exists()

  def test_close_removes_the_store_and_keeps_the_audit(self, workspace):
    with artifact_store(workspace.name) as content:
      access = ArtifactAccess(workspace.name, content)
      access.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    assert not ride.artifact_bytes.store_dir('ws').exists()
    assert [entry['event'] for entry in _audit()] == ['mint']


@dataclass
class FakeContext:
  journal: Journal
  workers: dict
  replies: list = field(default_factory=list)
  delivered: list = field(default_factory=list)

  def reply(self, peer, payload):
    self.replies.append((peer, payload))

  def deliver(self, peer, message):
    self.delivered.append((peer, message))


def _facts_context(workspace):
  facts = PeerFacts(
    WorkerFacts(
      type='bro',
      workspace=workspace.name,
      tree=workspace.tree,
      isolation=workspace.isolation,
      records=workspace.path,
      artifact_view=PurePosixPath(CONTAINER_ARTIFACTS_ROOT),
      extension=BroFacts('bro-dev'),
    ),
  )
  journal = Journal()
  facts.bind_journal(journal)
  journal.subscribe(facts.observe_journal)
  root = journal.open('root-quest', 'root', None, None, {}, type='bro')
  journal.bind(root, ROOT)
  return facts, FakeContext(journal, {ROOT: root.mission_id})


async def _delivered(context: FakeContext) -> tuple[str, brotocol.Message]:
  for _ in range(1000):
    if len(context.delivered) > 0:
      return context.delivered[-1]
    await asyncio.sleep(0.005)
  raise AssertionError('no result delivered')


class _ArtifactControlHarness(ArtifactControl):
  def __init__(self, store, facts, context):
    super().__init__(store, facts)
    self.test_context = context
    self.test_facts = facts


class _JobArtifactsHarness(JobArtifacts):
  def __init__(self, store, facts, context, content):
    super().__init__(store, facts, content)
    self.test_context = context


@pytest.fixture
def control(workspace, store):
  facts, context = _facts_context(workspace)
  return _ArtifactControlHarness(store, facts, context)


def _context(owner: Any) -> FakeContext:
  return owner.test_context


def _live_mission(
  control: _ArtifactControlHarness,
  *,
  owner: str = ROOT,
  expected: bool = False,
  mission_id: str = 'WEB-1',
  talk: Talk = frozenset({'owner.question', 'worker.say'}),
) -> Record:
  Workspace.ensure('webview-CH', (), Isolation.BOXED)
  context = _context(control)
  record = context.journal.open(
    mission_id,
    'launch',
    'root-quest',
    owner,
    {'type': 'webview'},
    type='webview',
    talk=talk,
  )
  control.test_facts.add(
    mission_id,
    WorkerFacts(
      type='webview',
      workspace='webview-CH',
      tree=workspace_tree('ws'),
      isolation=Isolation.BOXED,
      expected=expected,
      artifact_view=PurePosixPath('/tree/artifacts'),
    ),
  )
  return record


class TestJobArtifacts:
  @pytest.fixture
  def jobs(self, workspace, store, content):
    facts, context = _facts_context(workspace)
    return _JobArtifactsHarness(store, facts, context, content)

  def test_a_run_directory_lives_in_the_store(self, jobs):
    directory = jobs.open()
    assert directory.is_dir()
    assert directory.is_relative_to(ride.artifact_bytes.store_dir('ws'))
    assert jobs.open() != directory

  @pytest.mark.asyncio
  async def test_collect_answers_the_ref_the_requester_reaches(self, jobs, store):
    directory = jobs.open()
    (directory / 'stdout').write_bytes(b'ran')
    status = {'reason': 'exit', 'exit_code': 0}
    await jobs.record_status(directory, status)
    value = await jobs.collect(directory, cast(Dispatcher, _context(jobs)), ROOT)
    ref = compose_ref(digest_path(directory), JOB_RUN_NAME)
    assert value == {'ref': ref, 'size': 3 + (directory / STATUS_FILE).stat().st_size}
    await jobs.remove(directory)
    assert not directory.exists()
    result = store.resolve(ref, 'ws')
    assert (result / 'stdout').read_bytes() == b'ran'
    assert json.loads((result / STATUS_FILE).read_text()) == status
    assert [entry['event'] for entry in _audit()] == ['job']

  @pytest.mark.asyncio
  async def test_an_unattributable_requester_collects_nothing(self, jobs):
    directory = jobs.open()
    (directory / 'stdout').write_bytes(b'ran')
    with pytest.raises(UnattributablePeer):
      await jobs.collect(directory, cast(Dispatcher, _context(jobs)), CHILD)


class TestArtifactControl:
  @pytest.mark.asyncio
  async def test_entry_mint_answers_the_correlated_result(self, control, store):
    entry = ride.artifact_bytes.mint_dir('ws', 'ws') / 'staged'
    entry.write_bytes(b'payload')
    context = _context(control)
    message = brotocol.request(MINT, {'entry': entry.name, 'name': 'returned.bin'})
    control.mint(cast(Dispatcher, context), ROOT, message)
    _, result = await _delivered(context)
    assert result.request == message.id
    assert result.payload == {
      'outcome': 'ok',
      'value': {'ref': compose_ref(digest_path(entry), 'returned.bin'), 'size': 7},
    }

  @pytest.mark.parametrize(
    'args',
    [
      {},
      {'path': '/tree/x', 'entry': 'x', 'name': 'x'},
      {'entry': 'x'},
      {'entry': None, 'name': 'x'},
      {'entry': '../x', 'name': 'x'},
      {'entry': '', 'name': 'x'},
      {'entry': 'x', 'name': '../x'},
      {'entry': 'x', 'name': None},
    ],
  )
  def test_invalid_entry_mint_arguments_are_denied_before_io(self, control, args):
    context = _context(control)
    control.mint(cast(Dispatcher, context), ROOT, brotocol.request(MINT, args))
    assert len(context.replies) == 1
    assert context.replies[0][1]['outcome'] == 'denied'
    assert context.delivered == []

  @pytest.mark.asyncio
  async def test_mint_answers_the_correlated_ok_result(self, control):
    _tree_file('out/a.bin', b'payload')
    context = _context(control)
    message = brotocol.request(MINT, {'path': '/tree/out/a.bin'})
    control.mint(cast(Dispatcher, context), ROOT, message)
    assert context.replies == []
    peer, result = await _delivered(context)
    assert peer == ROOT
    assert result.request == message.id
    assert result.payload['outcome'] == 'ok'
    value = result.payload['value']
    assert value['ref'] == compose_ref(digest_path(workspace_tree('ws') / 'out/a.bin'), 'a.bin')
    assert value['size'] == 7

  @pytest.mark.asyncio
  async def test_mint_carries_the_requested_name(self, control):
    _tree_file('out/a.bin', b'payload')
    context = _context(control)
    control.mint(cast(Dispatcher, context), ROOT, brotocol.request(MINT, {'path': '/tree/out/a.bin', 'name': 'b.bin'}))  # fmt: skip
    _, result = await _delivered(context)
    assert split_ref(result.payload['value']['ref'])[1] == 'b.bin'

  @pytest.mark.asyncio
  @pytest.mark.parametrize('args', [{}, {'checked': True}])
  async def test_fetch_answers_the_view_path(self, control, store, args):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    context = _context(control)
    message = brotocol.request(FETCH, {'ref': ref, **args})
    control.fetch(cast(Dispatcher, context), ROOT, message)
    _, result = await _delivered(context)
    assert result.payload == {
      'outcome': 'ok',
      'value': {'path': str(CONTAINER_ARTIFACTS_ROOT / ref)},
    }

  @pytest.mark.asyncio
  async def test_locate_answers_only_after_a_fetch(self, control, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    context = _context(control)
    control.locate(cast(Dispatcher, context), ROOT, brotocol.request(LOCATE, {'ref': ref}))
    _, refused = await _delivered(context)
    assert refused.payload == {
      'outcome': 'denied',
      'error': f'artifact {ref} is not fetched yet; fetch it first',
    }
    store.fetch(_root_identity(), ref)
    context.delivered.clear()
    control.locate(cast(Dispatcher, context), ROOT, brotocol.request(LOCATE, {'ref': ref}))
    _, located = await _delivered(context)
    assert located.payload == {
      'outcome': 'ok',
      'value': {'path': str(CONTAINER_ARTIFACTS_ROOT / ref)},
    }

  def test_list_pages_the_readable_refs_inside_the_frame(self, control, store, monkeypatch):
    refs = [
      store.mint(
        _root_identity(), (), str(Path('/tree') / _tree_file(f'{index}.bin', bytes([index])))
      )[0]
      for index in range(8)
    ]
    monkeypatch.setattr(brotocol, 'MAX_FRAME_BYTES', 400)
    context = _context(control)
    listed: list[str] = []
    args: dict[str, Any] = {}
    while True:
      control.listing(cast(Dispatcher, context), ROOT, brotocol.request(LIST, args))
      _, payload = context.replies[-1]
      assert payload['outcome'] == 'ok'
      listed.extend(payload['value']['refs'])
      if 'cursor' not in payload['value']:
        break
      args = {'cursor': payload['value']['cursor']}
    assert len(context.replies) > 1
    assert listed == refs

  def test_list_refuses_a_cursor_out_of_range(self, control):
    context = _context(control)
    control.listing(cast(Dispatcher, context), ROOT, brotocol.request(LIST, {'cursor': 1}))
    [(_, payload)] = context.replies
    assert payload == {
      'outcome': 'denied',
      'error': 'artifact list denied: listing cursor out of range',
    }

  @pytest.mark.asyncio
  @pytest.mark.parametrize(
    ('talk', 'announced'),
    [
      (frozenset({'owner.say'}), True),
      (frozenset({'owner.question', 'worker.say'}), True),
      (frozenset({'worker.question'}), False),
    ],
  )
  async def test_share_hands_an_owner_reachable_ref_to_the_live_worker(
    self, control, store, talk, announced
  ):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    record = _live_mission(control, talk=talk)
    context = _context(control)
    message = brotocol.request(SHARE, {'id': 'WEB-1', 'ref': ref})

    control.share(cast(Dispatcher, context), ROOT, message)

    assert context.replies == []
    peer, result = await _delivered(context)
    assert peer == ROOT
    assert result.request == message.id
    assert result.payload == {'outcome': 'ok', 'value': {}}
    assert store.readable('webview-CH') == [ref]
    assert not ride.artifact_bytes.view_dir('ws', 'webview-CH').exists()
    shares = [(entry['ref'], entry['by']) for entry in record.shares]
    assert shares == ([(ref, 'owner')] if announced else [])

  def test_share_refuses_a_mission_whose_talk_carries_no_ref_to_its_worker(self, control, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    record = _live_mission(control, talk=frozenset({'worker.say'}))
    context = _context(control)

    control.share(cast(Dispatcher, context), ROOT, brotocol.request(SHARE, {'id': 'WEB-1', 'ref': ref}))  # fmt: skip

    [(_, payload)] = context.replies
    assert payload['outcome'] == 'denied'
    assert 'carries no ref to its worker' in payload['error']
    assert not store.reachable(ref, 'webview-CH')
    assert record.shares == []

  @pytest.mark.parametrize('terminal', [False, True])
  def test_share_refuses_a_mission_the_caller_does_not_live_own(self, control, terminal):
    record = _live_mission(control, owner=ROOT if terminal else CHILD)
    context = _context(control)
    if terminal:
      context.journal.end(record, {'outcome': 'ok'})

    control.share(
      cast(Dispatcher, context),
      ROOT,
      brotocol.request(SHARE, {'id': 'WEB-1', 'ref': UNKNOWN_REF}),
    )

    [(peer, payload)] = context.replies
    assert peer == ROOT
    assert payload['outcome'] == 'denied'
    assert payload['error'] == "no live mission 'WEB-1' owned by this peer"

  def test_share_refuses_a_ref_the_owner_cannot_reach(self, control, store):
    _live_mission(control)
    context = _context(control)

    control.share(
      cast(Dispatcher, context),
      ROOT,
      brotocol.request(SHARE, {'id': 'WEB-1', 'ref': UNKNOWN_REF}),
    )

    [(_, payload)] = context.replies
    assert payload['outcome'] == 'denied'
    assert payload['error'] == f'cannot share artifact the owner cannot reach: {UNKNOWN_REF}'
    assert not store.reachable(UNKNOWN_REF, 'webview-CH')

  def test_share_refuses_a_manual_worker_without_a_host_built_view(self, control, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    _live_mission(control, expected=True)
    context = _context(control)

    control.share(
      cast(Dispatcher, context),
      ROOT,
      brotocol.request(SHARE, {'id': 'WEB-1', 'ref': ref}),
    )

    [(_, payload)] = context.replies
    assert payload['outcome'] == 'denied'
    assert 'manually launched worker' in payload['error']

  @pytest.mark.asyncio
  async def test_a_store_refusal_is_the_correlated_denial(self, control):
    context = _context(control)
    message = brotocol.request(MINT, {'path': '/tree/absent.bin'})
    control.mint(cast(Dispatcher, context), ROOT, message)
    _, result = await _delivered(context)
    assert result.payload['outcome'] == 'denied'
    assert 'no file or directory' in result.payload['error']
    assert _audit()[-1]['event'] == 'deny'

  @pytest.mark.asyncio
  async def test_an_unreachable_fetch_is_denied_uniformly(self, control):
    context = _context(control)
    control.fetch(cast(Dispatcher, context), ROOT, brotocol.request(FETCH, {'ref': UNKNOWN_REF}))
    _, result = await _delivered(context)
    assert result.payload['outcome'] == 'denied'
    assert result.payload['error'] == f'artifact {UNKNOWN_REF} is not shared with this peer'

  def test_malformed_args_are_denied_synchronously(self, control):
    context = _context(control)
    control.mint(cast(Dispatcher, context), ROOT, brotocol.request(MINT, {'path': ''}))
    control.mint(cast(Dispatcher, context), ROOT, brotocol.request(MINT, {'path': 'x', 'extra': 1}))  # fmt: skip
    control.mint(cast(Dispatcher, context), ROOT, brotocol.request(MINT, {'path': 'x', 'name': 'a/b'}))  # fmt: skip
    control.fetch(cast(Dispatcher, context), ROOT, brotocol.request(FETCH, {'ref': 'nope'}))
    control.fetch(cast(Dispatcher, context), ROOT, brotocol.request(FETCH, {'ref': UNKNOWN_REF, 'checked': 1}))  # fmt: skip
    control.locate(cast(Dispatcher, context), ROOT, brotocol.request(LOCATE, {'ref': UNKNOWN_REF, 'checked': True}))  # fmt: skip
    control.share(
      cast(Dispatcher, context), ROOT, brotocol.request(SHARE, {'id': '', 'ref': UNKNOWN_REF})
    )
    control.share(
      cast(Dispatcher, context),
      ROOT,
      brotocol.request(SHARE, {'id': 'WEB-1', 'ref': UNKNOWN_REF, 'extra': 1}),
    )
    assert [payload['outcome'] for _, payload in context.replies] == ['denied'] * 8
    assert "non-empty string 'path'" in context.replies[0][1]['error']
    assert 'unknown artifact.mint field(s): extra' in context.replies[1][1]['error']
    assert 'must be one file name' in context.replies[2][1]['error']
    assert "well-formed 'ref'" in context.replies[3][1]['error']
    assert "'checked' must be a boolean" in context.replies[4][1]['error']
    assert 'unknown artifact.locate field(s): checked' in context.replies[5][1]['error']
    assert "non-empty string 'id'" in context.replies[6][1]['error']
    assert 'unknown artifact.share field(s): extra' in context.replies[7][1]['error']
    assert [entry['event'] for entry in _audit()] == ['deny'] * 8

  def test_an_unattributable_peer_is_denied(self, control):
    context = _context(control)
    control.mint(cast(Dispatcher, context), CHILD, brotocol.request(MINT, {'path': 'x'}))
    [(peer, payload)] = context.replies
    assert peer == CHILD
    assert payload['outcome'] == 'denied'
    assert 'cannot attribute' in payload['error']

  def test_resolve_serves_mission_types_with_the_same_denial(self, control, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    resolved = control.resolve(ref, _root_identity())
    assert resolved.read_bytes() == b'payload'
    with pytest.raises(ArtifactDenied, match='is not shared with this peer'):
      control.resolve(ref, PeerIdentity('broker-OTHER', workspace_tree('broker-OTHER')))


def _exporting(control: _ArtifactControlHarness, *, flag: bool = True) -> None:
  """resolve the root peer as a session started with (or without) `bro.export`."""
  values = {'export': True} if flag else {}
  description = dataclasses.replace(
    PeerIdentity(workspace='ws', tree=workspace_tree('ws')),
    mission_record=cast(Any, SimpleNamespace(descriptor=SimpleNamespace(values=values))),
  )
  control.test_facts.resolve = lambda context, peer: description  # type: ignore[method-assign]


class TestExportAndOperatorKinds:
  @pytest.mark.asyncio
  async def test_export_publishes_a_reachable_ref_to_the_operator(self, control, store, tmp_path):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    _exporting(control)
    context = _context(control)
    control.export(cast(Dispatcher, context), ROOT, brotocol.request(EXPORT, {'ref': ref}))
    _, result = await _delivered(context)
    assert result.payload == {'outcome': 'ok', 'value': {}}
    assert store.copy_to_host(ref, tmp_path).read_bytes() == b'payload'

  def test_export_needs_the_session_to_have_started_with_it(self, control, store):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    _exporting(control, flag=False)
    context = _context(control)
    control.export(cast(Dispatcher, context), ROOT, brotocol.request(EXPORT, {'ref': ref}))
    [(_, payload)] = context.replies
    assert payload['outcome'] == 'denied'
    assert 'not started with bro.export' in payload['error']

  def test_export_refuses_a_ref_the_peer_cannot_reach(self, control):
    _exporting(control)
    context = _context(control)
    control.export(cast(Dispatcher, context), ROOT, brotocol.request(EXPORT, {'ref': UNKNOWN_REF}))  # fmt: skip
    [(_, payload)] = context.replies
    assert payload == {
      'outcome': 'denied',
      'error': f'artifact {UNKNOWN_REF} is not shared with this peer',
    }

  @pytest.mark.asyncio
  async def test_the_operator_shares_a_host_path_into_any_live_mission(
    self, control, store, tmp_path
  ):
    record = _live_mission(control, owner='someone-else', talk=frozenset({'worker.say'}))
    source = tmp_path / 'notes.txt'
    source.write_bytes(b'from the host')
    context = _context(control)
    message = brotocol.request('operator.artifact.share', {'id': 'WEB-1', 'path': str(source)})
    control.host_share(cast(Dispatcher, context), 'operator', message)
    _, result = await _delivered(context)
    ref = result.payload['value']['ref']
    assert split_ref(ref)[1] == 'notes.txt'
    assert store.reachable(ref, 'webview-CH')
    assert [(entry['ref'], entry['by']) for entry in record.shares] == [(ref, 'operator')]

  @pytest.mark.asyncio
  async def test_the_operator_share_into_a_mission_that_ends_meanwhile_announces_nothing(
    self, control, store, tmp_path
  ):
    record = _live_mission(control)
    source = tmp_path / 'notes.txt'
    source.write_bytes(b'from the host')
    context = _context(control)
    message = brotocol.request('operator.artifact.share', {'id': 'WEB-1', 'path': str(source)})
    control.host_share(cast(Dispatcher, context), 'operator', message)
    context.journal.end(record, {'outcome': 'ok'})

    _, result = await _delivered(context)
    assert result.payload['outcome'] == 'ok'
    assert record.shares == []

  @pytest.mark.asyncio
  async def test_a_failed_announcement_fails_the_request(self, control, store, monkeypatch):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    _live_mission(control)
    context = _context(control)

    def broken_share(record, ref, sharer):
      raise RuntimeError('journal unavailable')

    monkeypatch.setattr(context.journal, 'share', broken_share)
    control.share(cast(Dispatcher, context), ROOT, brotocol.request(SHARE, {'id': 'WEB-1', 'ref': ref}))  # fmt: skip

    _, result = await _delivered(context)
    assert result.payload['outcome'] == 'failed'
    assert result.payload['error'] == 'journal unavailable'

  @pytest.mark.asyncio
  async def test_the_operator_reads_an_exported_ref_into_a_directory(
    self, control, store, tmp_path
  ):
    ref, _ = store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload')))
    store.export(ref, by='ws')
    context = _context(control)
    message = brotocol.request('operator.artifact.fetch', {'ref': ref, 'to': str(tmp_path / 'out')})  # fmt: skip
    control.host_fetch(cast(Dispatcher, context), 'operator', message)
    _, result = await _delivered(context)
    assert result.payload['value'] == {'path': str(tmp_path / 'out' / 'a.bin')}

  def test_the_operator_lists_what_it_may_read(self, control, store):
    exported, _ = store.mint(
      _root_identity(), (), str(Path('/tree') / _tree_file('a.bin', b'payload'))
    )
    store.mint(_root_identity(), (), str(Path('/tree') / _tree_file('b.bin', b'kept')))
    store.export(exported, by='ws')
    context = _context(control)
    control.host_listing(cast(Dispatcher, context), 'operator', brotocol.request('operator.artifact.list', {}))  # fmt: skip
    [(_, payload)] = context.replies
    assert payload == {'outcome': 'ok', 'value': {'refs': [exported]}}

  def test_the_operator_shares_nothing_into_an_ended_mission(self, control, tmp_path):
    record = _live_mission(control)
    _context(control).journal.end(record, {'outcome': 'ok'})
    context = _context(control)
    message = brotocol.request('operator.artifact.share', {'id': 'WEB-1', 'path': str(tmp_path)})
    control.host_share(cast(Dispatcher, context), 'operator', message)
    [(_, payload)] = context.replies
    assert payload == {'outcome': 'denied', 'error': "no live mission 'WEB-1'"}

  @pytest.mark.parametrize(
    'args',
    [
      {'id': 'WEB-1'},
      {'id': 'WEB-1', 'path': '/x', 'ref': UNKNOWN_REF},
      {'id': 'WEB-1', 'path': 'relative'},
      {'id': 'WEB-1', 'ref': UNKNOWN_REF, 'name': 'n'},
    ],
  )
  def test_a_malformed_operator_share_is_denied(self, control, args):
    context = _context(control)
    control.host_share(cast(Dispatcher, context), 'operator', brotocol.request('operator.artifact.share', args))  # fmt: skip
    [(_, payload)] = context.replies
    assert payload['outcome'] == 'denied'


@pytest.mark.parametrize('operation', ['close', 'restart'])
@pytest.mark.parametrize('depth', [2, 1100])
def test_store_removal_clears_unwritable_mint_trees_without_following_links(
  workspace, tmp_path, operation, depth
):
  outside = tmp_path / 'outside-mint'
  outside.mkdir()
  (outside / 'keep').write_bytes(b'outside')
  outside.chmod(0o500)
  with ExitStack() as lifetime:
    content = (
      ArtifactBytes(workspace.name)
      if operation == 'restart'
      else lifetime.enter_context(artifact_store(workspace.name))
    )
    directory = content.provision_mint('child')
    locked = directory / 'locked'
    locked.mkdir()
    nested = locked
    for _ in range(depth):
      nested = nested / 'd'
      nested.mkdir()
    (nested / 'file').write_bytes(b'leftover')
    (locked / 'link').symlink_to(outside, target_is_directory=True)
    os.mkfifo(locked / 'fifo')
    nested.chmod(0)
    locked.chmod(0)
    directory.chmod(0)
    if operation == 'restart':
      with artifact_store(workspace.name):
        assert not directory.exists()
  assert not ride.artifact_bytes.store_dir('ws').exists()
  assert (outside / 'keep').read_bytes() == b'outside'
  assert outside.stat().st_mode & 0o777 == 0o500
