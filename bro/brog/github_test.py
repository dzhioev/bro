from datetime import UTC, datetime
from typing import Any, Optional

import pytest

import bro.brog.github as brog_github
import bro.extra.github.api
from bro.brog.github import System, origin_repo
from bro.brog.model import Comment

_REPO = 'octo/scratch'
_API = f'https://api.github.com/repos/{_REPO}'


def _issue(
  number: int = 5,
  title: str = 'fix the thing',
  state: str = 'open',
  state_reason: Optional[str] = None,
  body: Optional[str] = 'the description',
  labels: tuple[str, ...] = (),
  pull_request: bool = False,
) -> dict[str, Any]:
  issue: dict[str, Any] = {
    'number': number,
    'title': title,
    'state': state,
    'state_reason': state_reason,
    'body': body,
    'labels': [{'name': name} for name in labels],
    'html_url': f'https://github.com/{_REPO}/issues/{number}',
  }
  if pull_request:
    issue['pull_request'] = {'url': f'{_API}/pulls/{number}'}
  return issue


def _node(
  number: int = 5,
  title: str = 'fix the thing',
  state: str = 'OPEN',
  state_reason: Optional[str] = None,
  labels: tuple[str, ...] = (),
  blockers: tuple[tuple[int, str], ...] = (),
) -> dict[str, Any]:
  return {
    '__typename': 'Issue',
    'number': number,
    'title': title,
    'url': f'https://github.com/{_REPO}/issues/{number}',
    'state': state,
    'stateReason': state_reason,
    'labels': {'totalCount': len(labels), 'nodes': [{'name': name} for name in labels]},
    'blockedBy': {
      'totalCount': len(blockers),
      'nodes': [{'number': blocker, 'state': state} for blocker, state in blockers],
    },
  }


def _listing(*nodes: dict[str, Any], has_next_page: bool = False) -> dict[str, Any]:
  end_cursor = f'c{nodes[-1]["number"]}' if len(nodes) > 0 else None
  return {
    'pageInfo': {'hasNextPage': has_next_page, 'endCursor': end_cursor},
    'nodes': list(nodes),
  }


def _comment(
  id: int, login: str, body: str, created_at: str = '2026-07-13T10:30:00Z'
) -> dict[str, Any]:
  return {'id': id, 'user': {'login': login}, 'body': body, 'created_at': created_at}


def _issue_url(number: int = 5) -> str:
  return f'{_API}/issues/{number}'


def _comments_url(number: int = 5, page: int = 1) -> str:
  return f'{_API}/issues/{number}/comments?per_page=100&page={page}'


class _FakeAPI:
  """serves canned REST responses by url, GraphQL issues by number and listing pages by
  their `after` cursor; records every call as (method, url or query description, body
  or variables)"""

  def __init__(self):
    self.responses: dict[str, Any] = {}
    self.nodes: dict[int, dict[str, Any]] = {}
    self.listings: dict[Optional[str], dict[str, Any]] = {}
    self.calls: list[tuple[str, str, Optional[Any]]] = []
    self.tokens: set[str] = set()

  def graphql(self, query: str, token: str, description: str, **variables: Any) -> Any:
    self.tokens.add(token)
    self.calls.append(('GRAPHQL', description, variables))
    assert (variables['owner'], variables['name']) == tuple(_REPO.split('/'))
    if 'number' in variables:
      return {'repository': {'issueOrPullRequest': self.nodes[variables['number']]}}
    return {'repository': {'issues': self.listings[variables['after']]}}

  def get(self, url: str, token: str) -> Any:
    self.tokens.add(token)
    self.calls.append(('GET', url, None))
    return self.responses[url]

  def post(self, url: str, token: str, body: Any) -> Any:
    self.tokens.add(token)
    self.calls.append(('POST', url, body))
    return self.responses.get(url)

  def patch(self, url: str, token: str, body: Any) -> Any:
    self.tokens.add(token)
    self.calls.append(('PATCH', url, body))
    return self.responses.get(url)


@pytest.fixture
def api(monkeypatch) -> _FakeAPI:
  fake = _FakeAPI()
  monkeypatch.setattr(bro.extra.github.api, 'get', fake.get)
  monkeypatch.setattr(bro.extra.github.api, 'post', fake.post)
  monkeypatch.setattr(bro.extra.github.api, 'patch', fake.patch)
  monkeypatch.setattr(bro.extra.github.api, 'graphql', fake.graphql)
  return fake


def _system() -> System:
  return System(token=lambda: 't', repo=_REPO)


class TestConstruction:
  @pytest.mark.parametrize('repo', ['no-slash', 'a/b/c', 'a /b', ''])
  def test_malformed_repo_rejected(self, repo):
    with pytest.raises(ValueError, match='must be owner/name'):
      System(token=lambda: 't', repo=repo)

  def test_token_provider_consulted_per_call(self, api):
    api.nodes[1] = _node(number=1)
    api.nodes[2] = _node(number=2)
    tokens = iter(['t1', 't2'])
    system = System(token=lambda: next(tokens), repo=_REPO)
    system.get_task('1')
    system.get_task('2')
    # each API call reads the provider afresh, so a re-minted token is picked up
    assert api.tokens == {'t1', 't2'}


class TestRefs:
  @pytest.mark.parametrize(
    'ref', ['5', '#5', f'https://github.com/{_REPO}/issues/5'], ids=['number', 'hash', 'url']
  )
  def test_natural_refs_accepted(self, api, ref):
    api.nodes[5] = _node(number=5)
    task = _system().get_task(ref)
    assert task.id == '5'

  def test_url_outside_the_configured_repo_rejected(self, api):
    with pytest.raises(ValueError, match='not in the configured repo'):
      _system().get_task('https://github.com/other/repo/issues/5')
    assert api.calls == []

  @pytest.mark.parametrize('ref', ['abc', '5.0', f'https://github.com/{_REPO}/pull/5', ''])
  def test_unrecognized_ref_rejected(self, api, ref):
    with pytest.raises(ValueError, match='unrecognized GitHub issue ref'):
      _system().get_task(ref)
    assert api.calls == []

  def test_pull_request_ref_rejected_on_every_op(self, api):
    api.responses[_issue_url(7)] = _issue(number=7, pull_request=True)
    api.nodes[7] = {'__typename': 'PullRequest'}
    system = _system()
    for operation in (
      lambda: system.get_task('7'),
      lambda: system.get_task_description('7'),
      lambda: system.get_task_comments('7'),
      lambda: system.update_task('7', name='renamed'),
      lambda: system.add_comment('7', 'plan', 'body'),
      lambda: system.append_description('7', 'more'),
      lambda: system.edit_description('7', 'the', 'a'),
    ):
      with pytest.raises(ValueError, match='is a pull request'):
        operation()
    # the rejection happens on the pre-fetch; nothing was written
    assert all(method in ('GET', 'GRAPHQL') for method, _, _ in api.calls)


class TestStatusMapping:
  @pytest.mark.parametrize(
    ('state', 'state_reason', 'expected'),
    [
      ('OPEN', None, 'open'),
      ('CLOSED', 'COMPLETED', 'done'),
      ('CLOSED', None, 'done'),
      ('CLOSED', 'NOT_PLANNED', 'dropped'),
      ('CLOSED', 'DUPLICATE', 'dropped'),
    ],
  )
  def test_read(self, api, state, state_reason, expected):
    api.nodes[5] = _node(state=state, state_reason=state_reason)
    assert _system().get_task('5').status == expected

  @pytest.mark.parametrize(
    ('status', 'payload'),
    [
      ('done', {'state': 'closed', 'state_reason': 'completed'}),
      ('dropped', {'state': 'closed', 'state_reason': 'not_planned'}),
      ('open', {'state': 'open'}),
    ],
  )
  def test_write(self, api, status, payload):
    api.responses[_issue_url()] = _issue()
    _system().update_task('5', status=status)
    assert api.calls[-1] == ('PATCH', _issue_url(), payload)


class TestGetTask:
  def test_maps_issue_fields(self, api):
    api.nodes[5] = _node(title='a bug', labels=('dev', 'urgent'))
    task = _system().get_task('5')
    assert task.id == '5'
    assert task.name == 'a bug'
    assert task.url == f'https://github.com/{_REPO}/issues/5'
    assert task.tags == ['dev', 'urgent']
    assert task.project is None
    assert api.tokens == {'t'}
    assert len(api.calls) == 1

  def test_blocked_by_lists_open_blockers_only(self, api):
    api.nodes[5] = _node(blockers=((8, 'OPEN'), (9, 'CLOSED')))
    assert _system().get_task('5').blocked_by == ['8']

  @pytest.mark.parametrize('field', ['labels', 'blockedBy'])
  def test_partly_read_connection_raises(self, api, field):
    node = _node(labels=('dev',), blockers=((8, 'OPEN'),))
    node[field]['totalCount'] = 101
    api.nodes[5] = node
    with pytest.raises(ValueError, match=f'#5 has 101 {field}'):
      _system().get_task('5')


class TestCreateTask:
  def test_minimal_payload(self, api):
    api.responses[f'{_API}/issues'] = _issue(number=11, title='new task', body=None)
    task = _system().create_task(name='new task')
    assert api.calls == [('POST', f'{_API}/issues', {'title': 'new task'})]
    assert task.id == '11'
    assert task.status == 'open'
    assert task.url == f'https://github.com/{_REPO}/issues/11'
    assert task.blocked_by == []

  def test_body_and_tags_forwarded(self, api):
    api.responses[f'{_API}/issues'] = _issue(number=11, title='new task', labels=('dev',))
    task = _system().create_task(name='new task', body='details', tags=['dev'])
    assert api.calls == [
      ('POST', f'{_API}/issues', {'title': 'new task', 'body': 'details', 'labels': ['dev']})
    ]
    assert task.tags == ['dev']


class TestUpdateTask:
  def test_name_and_tags_map_to_title_and_labels(self, api):
    api.responses[_issue_url()] = _issue()
    _system().update_task('5', name='renamed', tags=['a', 'b'])
    assert api.calls[-1] == ('PATCH', _issue_url(), {'title': 'renamed', 'labels': ['a', 'b']})

  def test_nothing_to_update_makes_no_calls(self, api):
    _system().update_task('5')
    assert api.calls == []


class TestGetTaskDescription:
  def test_returns_the_issue_body(self, api):
    api.responses[_issue_url()] = _issue(body='just the body')
    assert _system().get_task_description('5') == 'just the body'
    # the description is the issue body alone; comments are never fetched
    assert api.calls == [('GET', _issue_url(), None)]

  def test_null_body_reads_as_empty(self, api):
    api.responses[_issue_url()] = _issue(body=None)
    assert _system().get_task_description('5') == ''


class TestGetTaskComments:
  def test_no_comments_is_empty(self, api):
    api.responses[_issue_url()] = _issue()
    api.responses[_comments_url()] = []
    assert _system().get_task_comments('5') == []

  def test_topic_from_the_leading_heading(self, api):
    api.responses[_issue_url()] = _issue()
    api.responses[_comments_url()] = [
      _comment(1, 'octo-dev', '### plan\n\nthe plan body', created_at='2026-07-13T10:30:00Z')
    ]
    assert _system().get_task_comments('5') == [
      Comment(
        topic='plan',
        author='octo-dev',
        timestamp=datetime(2026, 7, 13, 10, 30, tzinfo=UTC),
        body='the plan body',
      )
    ]

  def test_headingless_comment_reads_whole_with_no_topic(self, api):
    api.responses[_issue_url()] = _issue()
    api.responses[_comments_url()] = [
      _comment(1, 'reviewer', 'drive-by note', created_at='2026-07-13T09:05:00Z')
    ]
    assert _system().get_task_comments('5') == [
      Comment(
        topic=None,
        author='reviewer',
        timestamp=datetime(2026, 7, 13, 9, 5, tzinfo=UTC),
        body='drive-by note',
      )
    ]

  def test_comment_pages_are_read_to_exhaustion(self, api):
    api.responses[_issue_url()] = _issue()
    api.responses[_comments_url(page=1)] = [
      _comment(i, 'octo-dev', f'### note {i}\n\nx') for i in range(100)
    ]
    api.responses[_comments_url(page=2)] = [_comment(100, 'octo-dev', '### last\n\nx')]
    comments = _system().get_task_comments('5')
    assert len(comments) == 101
    assert comments[-1].topic == 'last'
    assert ('GET', _comments_url(page=2), None) in api.calls


class TestAddComment:
  def test_posts_the_topic_as_a_leading_heading(self, api):
    api.responses[_issue_url()] = _issue()
    _system().add_comment('5', 'plan', 'the plan body')
    assert api.calls[-1] == (
      'POST',
      f'{_API}/issues/5/comments',
      {'body': '### plan\n\nthe plan body'},
    )


class TestAppendDescription:
  def test_appends_to_the_issue_body(self, api):
    api.responses[_issue_url()] = _issue(body='existing')
    _system().append_description('5', '## Design\n\nnew section')
    assert api.calls[-1] == (
      'PATCH',
      _issue_url(),
      {'body': 'existing\n\n## Design\n\nnew section'},
    )

  def test_empty_body_becomes_the_markdown(self, api):
    api.responses[_issue_url()] = _issue(body=None)
    _system().append_description('5', 'fresh')
    assert api.calls[-1] == ('PATCH', _issue_url(), {'body': 'fresh'})


class TestEditDescription:
  def test_replaces_a_unique_match(self, api):
    api.responses[_issue_url()] = _issue(body='alpha beta gamma')
    count = _system().edit_description('5', 'beta', 'delta')
    assert count == 1
    assert api.calls[-1] == ('PATCH', _issue_url(), {'body': 'alpha delta gamma'})

  def test_absent_old_string_errors(self, api):
    api.responses[_issue_url()] = _issue(body='alpha')
    with pytest.raises(ValueError, match='not found'):
      _system().edit_description('5', 'missing', 'x')

  def test_ambiguous_match_requires_replace_all(self, api):
    api.responses[_issue_url()] = _issue(body='dup and dup')
    with pytest.raises(ValueError, match='occurs 2 times'):
      _system().edit_description('5', 'dup', 'x')

  def test_replace_all_replaces_every_occurrence(self, api):
    api.responses[_issue_url()] = _issue(body='dup and dup')
    count = _system().edit_description('5', 'dup', 'x', replace_all=True)
    assert count == 2
    assert api.calls[-1] == ('PATCH', _issue_url(), {'body': 'x and x'})

  def test_empty_old_string_rejected(self, api):
    with pytest.raises(ValueError, match='must not be empty'):
      _system().edit_description('5', '', 'x')
    assert api.calls == []

  def test_identical_strings_rejected(self, api):
    with pytest.raises(ValueError, match='identical'):
      _system().edit_description('5', 'same', 'same')
    assert api.calls == []


def _listed_variables(**overrides: Any) -> dict[str, Any]:
  variables = {
    'owner': 'octo',
    'name': 'scratch',
    'first': 20,
    'after': None,
    'states': None,
    'labels': None,
  }
  variables.update(overrides)
  return variables


class TestListTasks:
  def test_project_filter_rejected(self, api):
    with pytest.raises(ValueError, match='has no projects'):
      _system().list_tasks(project='p-1')
    assert api.calls == []

  def test_no_filters_list_every_state(self, api):
    api.listings[None] = _listing(_node(number=2), _node(number=1, state='CLOSED'))
    page = _system().list_tasks()
    assert [task.id for task in page.items] == ['2', '1']
    assert page.next_cursor is None
    assert api.calls == [('GRAPHQL', 'listing issues', _listed_variables())]

  @pytest.mark.parametrize(
    ('status', 'states'), [('open', ['OPEN']), ('done', ['CLOSED']), ('dropped', ['CLOSED'])]
  )
  def test_status_selects_the_issue_state(self, api, status, states):
    api.listings[None] = _listing()
    _system().list_tasks(status=status)
    assert api.calls[0][2]['states'] == states

  def test_tag_filters_by_label(self, api):
    api.listings[None] = _listing(_node(number=3, labels=('snag',)))
    page = _system().list_tasks(tag='snag')
    assert [task.tags for task in page.items] == [['snag']]
    assert api.calls[0][2]['labels'] == ['snag']

  def test_done_excludes_not_planned_closures(self, api):
    api.listings[None] = _listing(
      _node(number=3, state='CLOSED', state_reason='COMPLETED'),
      _node(number=2, state='CLOSED', state_reason='NOT_PLANNED'),
      _node(number=1, state='CLOSED', state_reason='DUPLICATE'),
    )
    page = _system().list_tasks(status='done')
    assert [task.id for task in page.items] == ['3']

  def test_dropped_selects_not_planned_and_duplicate(self, api):
    api.listings[None] = _listing(
      _node(number=3, state='CLOSED', state_reason='COMPLETED'),
      _node(number=2, state='CLOSED', state_reason='NOT_PLANNED'),
      _node(number=1, state='CLOSED', state_reason='DUPLICATE'),
    )
    page = _system().list_tasks(status='dropped')
    assert [task.id for task in page.items] == ['2', '1']

  def test_next_page_yields_its_end_cursor(self, api):
    api.listings[None] = _listing(_node(number=3), _node(number=2), has_next_page=True)
    page = _system().list_tasks(limit=2)
    assert [task.id for task in page.items] == ['3', '2']
    assert page.next_cursor == 'c2'

  def test_cursor_resumes_the_listing(self, api):
    api.listings['c2'] = _listing(_node(number=1))
    page = _system().list_tasks(limit=2, cursor='c2')
    assert [task.id for task in page.items] == ['1']
    assert page.next_cursor is None
    assert api.calls == [('GRAPHQL', 'listing issues', _listed_variables(first=2, after='c2'))]

  def test_filtered_out_page_resumes_to_a_later_match(self, api):
    api.listings[None] = _listing(
      _node(number=4, state='CLOSED', state_reason='COMPLETED'),
      _node(number=3, state='CLOSED', state_reason='COMPLETED'),
      has_next_page=True,
    )
    api.listings['c3'] = _listing(
      _node(number=2, state='CLOSED', state_reason='NOT_PLANNED'),
      _node(number=1, state='CLOSED', state_reason='COMPLETED'),
    )
    system = _system()
    first = system.list_tasks(status='dropped', limit=2)
    assert first.items == []
    assert first.next_cursor == 'c3'
    second = system.list_tasks(status='dropped', limit=2, cursor=first.next_cursor)
    assert [task.id for task in second.items] == ['2']
    assert second.next_cursor is None
    assert [call[2]['after'] for call in api.calls] == [None, 'c3']

  @pytest.mark.parametrize('limit', [0, 101])
  def test_limit_outside_a_page_rejected(self, api, limit):
    with pytest.raises(ValueError, match=f'limit must be between 1 and 100, got {limit}'):
      _system().list_tasks(limit=limit)
    assert api.calls == []


class _FakeCompletedProcess:
  def __init__(self, returncode: int, stdout: str = ''):
    self.returncode = returncode
    self.stdout = stdout


class TestOriginRepo:
  @pytest.mark.parametrize(
    'url',
    [
      'git@github.com:octo/scratch.git',
      'git@github.com:octo/scratch',
      'https://github.com/octo/scratch.git',
      'https://github.com/octo/scratch',
      'ssh://git@github.com/octo/scratch.git',
    ],
  )
  def test_remote_url_forms(self, monkeypatch, url):
    monkeypatch.setattr(
      brog_github.subprocess, 'run', lambda *args, **kwargs: _FakeCompletedProcess(0, f'{url}\n')
    )
    assert origin_repo() == 'octo/scratch'

  def test_no_origin_remote_errors(self, monkeypatch):
    monkeypatch.setattr(
      brog_github.subprocess, 'run', lambda *args, **kwargs: _FakeCompletedProcess(2)
    )
    with pytest.raises(ValueError, match='no origin remote'):
      origin_repo()

  def test_non_github_remote_errors(self, monkeypatch):
    monkeypatch.setattr(
      brog_github.subprocess,
      'run',
      lambda *args, **kwargs: _FakeCompletedProcess(0, 'https://gitlab.com/octo/scratch.git\n'),
    )
    with pytest.raises(ValueError, match='cannot derive owner/name'):
      origin_repo()
