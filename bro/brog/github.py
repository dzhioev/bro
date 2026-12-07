"""GitHub Issues backend of the brog System: brog ops mapped onto the REST API, and
task reads onto GraphQL.

One issue per task; labels are tags; there are no projects. The comment stream is
the issue's native comments, and the comment metadata is native too — the author is
the comment's login (the configured token's account is the acting identity), the
timestamp its creation time; only the topic needs a place, written as a leading
`### <topic>` heading in the body. Pull requests share the issues numbering; every op
rejects a ref resolving to one.
"""

import re
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Optional

import bro.brog.system as brog_system
from bro.base.git_url import github_repository, is_git_url
from bro.brog.model import Comment, Status, Task, TaskPage
from bro.extra.github import api

_PAGE_SIZE = 100

# write side of the status mapping: the PATCH payload each brog status selects.
# the read side (_status_from_node) folds every closed flavor into done/dropped.
_STATUS_TO_PATCH: dict[Status, dict[str, str]] = {
  'open': {'state': 'open'},
  'done': {'state': 'closed', 'state_reason': 'completed'},
  'dropped': {'state': 'closed', 'state_reason': 'not_planned'},
}

# closed stateReasons that mean won't-happen; every other closed issue
# (completed, legacy null) reads as done
_DROPPED_STATE_REASONS = ('NOT_PLANNED', 'DUPLICATE')

# GitHub caps an issue at 100 labels and 50 blocked-by issues, so one page of each
# connection reads it whole
_TASK_FIELDS = """
fragment TaskFields on Issue {
  number
  title
  url
  state
  stateReason
  labels(first: 100) { totalCount nodes { name } }
  blockedBy(first: 100) { totalCount nodes { number state } }
}
"""

_GET_TASK_QUERY = (
  """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issueOrPullRequest(number: $number) { __typename ...TaskFields }
  }
}
"""
  + _TASK_FIELDS
)

# cursors encode the creation time and id, so issues opening or closing between pages
# shift no page
_LIST_TASKS_QUERY = (
  """
query(
  $owner: String!, $name: String!, $first: Int!, $after: String,
  $states: [IssueState!], $labels: [String!]
) {
  repository(owner: $owner, name: $name) {
    issues(
      first: $first, after: $after, states: $states, labels: $labels,
      orderBy: {field: CREATED_AT, direction: DESC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes { ...TaskFields }
    }
  }
}
"""
  + _TASK_FIELDS
)

# the shape add_comment writes the topic in: the body's leading heading line
_TOPIC_HEADING_RE = re.compile(r'### (?P<topic>.+)')


def origin_repo() -> str:
  """the `owner/name` of the working directory's `origin` remote"""
  result = subprocess.run(['git', 'remote', 'get-url', 'origin'], capture_output=True, text=True)
  if result.returncode != 0:
    raise ValueError('the workspace has no origin remote to derive the GitHub repo from')
  url = result.stdout.strip()
  repository = github_repository(url) if is_git_url(url) else None
  if repository is None:
    raise ValueError(f'cannot derive owner/name from the origin remote {url!r}')
  return repository


def _status_from_node(node: dict[str, Any]) -> Status:
  if node['state'] == 'OPEN':
    return 'open'
  if node['stateReason'] in _DROPPED_STATE_REASONS:
    return 'dropped'
  return 'done'


def _whole(node: dict[str, Any], field: str) -> list[dict[str, Any]]:
  connection = node[field]
  if connection['totalCount'] != len(connection['nodes']):
    raise ValueError(
      f'#{node["number"]} has {connection["totalCount"]} {field}; '
      f'one query reads {len(connection["nodes"])}'
    )
  return connection['nodes']


def _task_from_node(node: dict[str, Any]) -> Task:
  return Task(
    id=str(node['number']),
    name=node['title'],
    status=_status_from_node(node),
    url=node['url'],
    tags=[label['name'] for label in _whole(node, 'labels')],
    project=None,
    blocked_by=[
      str(blocker['number']) for blocker in _whole(node, 'blockedBy') if blocker['state'] == 'OPEN'
    ],
  )


def _to_comment(native: dict[str, Any]) -> Comment:
  """one native comment as a stream entry: author and timestamp are the comment's own
  login and creation time; the topic is the body's leading `### <topic>` heading, and
  a headingless comment (not written through brog) reads whole with no topic"""
  body = native['body'] if native['body'] is not None else ''
  first_line, _, rest = body.partition('\n')
  heading = _TOPIC_HEADING_RE.fullmatch(first_line.rstrip())
  return Comment(
    topic=heading.group('topic') if heading is not None else None,
    author=native['user']['login'],
    timestamp=datetime.fromisoformat(native['created_at']).astimezone(UTC),
    body=rest.strip() if heading is not None else body,
  )


class System(brog_system.System):
  """brog ops over the GitHub Issues REST and GraphQL APIs of one `owner/name` repo

  The token's account is the acting identity: issues and comments are created
  under it, so comments carry no embedded author segment (authorship is native).
  `token` is a provider consulted per API call, so a short-lived minted credential
  (a GitHub App installation token) stays fresh for the System's whole lifetime.
  """

  def __init__(self, *, token: Callable[[], str], repo: str):
    if re.fullmatch(r'[^/\s]+/[^/\s]+', repo) is None:
      raise ValueError(f'GitHub repo must be owner/name, got {repo!r}')
    self._token = token
    self._repo = repo
    self._owner, self._name = repo.split('/')

  def _url(self, path: str) -> str:
    return f'https://api.github.com/repos/{self._repo}{path}'

  def _issue_number(self, ref: str) -> int:
    plain = re.fullmatch(r'#?(\d+)', ref)
    if plain is not None:
      return int(plain.group(1))
    url = re.fullmatch(r'https://github\.com/([^/]+/[^/]+)/issues/(\d+)', ref)
    if url is not None:
      if url.group(1) != self._repo:
        raise ValueError(f'issue URL {ref!r} is not in the configured repo {self._repo!r}')
      return int(url.group(2))
    raise ValueError(
      f'unrecognized GitHub issue ref {ref!r}; accepted: issue number, #N, or issue URL'
    )

  def _issue(self, ref: str) -> dict[str, Any]:
    """resolve a task ref to its issue object, rejecting pull requests

    every REST op on an existing task ref starts here — the issues API happily serves
    and mutates PRs, which brog does not track.
    """
    issue = api.get(self._url(f'/issues/{self._issue_number(ref)}'), self._token())
    if 'pull_request' in issue:
      raise ValueError(f'#{issue["number"]} is a pull request, not an issue')
    return issue

  def _graphql(self, query: str, description: str, **variables: Any) -> Any:
    return api.graphql(
      query, self._token(), description, owner=self._owner, name=self._name, **variables
    )['repository']

  def create_task(
    self, *, name: str, body: Optional[str] = None, tags: Optional[list[str]] = None
  ) -> Task:
    payload: dict[str, Any] = {'title': name}
    if body is not None:
      payload['body'] = body
    if tags is not None:
      payload['labels'] = tags
    issue = api.post(self._url('/issues'), self._token(), payload)
    # a just-created issue is open with no dependencies; no follow-up reads needed
    return Task(
      id=str(issue['number']),
      name=issue['title'],
      status='open',
      url=issue['html_url'],
      tags=[label['name'] for label in issue['labels']],
      project=None,
      blocked_by=[],
    )

  def get_task(self, task_id: str) -> Task:
    number = self._issue_number(task_id)
    node = self._graphql(_GET_TASK_QUERY, f'reading #{number}', number=number)['issueOrPullRequest']
    if node['__typename'] != 'Issue':
      raise ValueError(f'#{number} is a pull request, not an issue')
    return _task_from_node(node)

  def get_task_description(self, task_id: str) -> str:
    issue = self._issue(task_id)
    return issue['body'] if issue['body'] is not None else ''

  def get_task_comments(self, task_id: str) -> list[Comment]:
    issue = self._issue(task_id)
    return [_to_comment(comment) for comment in self._comments(issue['number'])]

  def _comments(self, number: int) -> list[dict[str, Any]]:
    comments: list[dict[str, Any]] = []
    page = 1
    while True:
      batch = api.get(
        self._url(f'/issues/{number}/comments?per_page={_PAGE_SIZE}&page={page}'), self._token()
      )
      comments.extend(batch)
      if len(batch) < _PAGE_SIZE:
        return comments
      page += 1

  def update_task(
    self,
    task_id: str,
    *,
    name: Optional[str] = None,
    status: Optional[Status] = None,
    tags: Optional[list[str]] = None,
  ) -> None:
    payload: dict[str, Any] = {}
    if name is not None:
      payload['title'] = name
    if status is not None:
      payload.update(_STATUS_TO_PATCH[status])
    if tags is not None:
      payload['labels'] = tags
    if len(payload) == 0:
      return
    issue = self._issue(task_id)
    api.patch(self._url(f'/issues/{issue["number"]}'), self._token(), payload)

  def add_comment(self, task_id: str, topic: str, body: str) -> None:
    issue = self._issue(task_id)
    entry = f'### {topic}\n\n{body}'
    api.post(self._url(f'/issues/{issue["number"]}/comments'), self._token(), {'body': entry})

  def append_description(self, task_id: str, markdown: str) -> None:
    issue = self._issue(task_id)
    body = issue['body'] if issue['body'] is not None else ''
    combined = markdown if body == '' else f'{body}\n\n{markdown}'
    api.patch(self._url(f'/issues/{issue["number"]}'), self._token(), {'body': combined})

  def edit_description(
    self, task_id: str, old_string: str, new_string: str, replace_all: bool = False
  ) -> int:
    if old_string == '':
      raise ValueError('old_string must not be empty')
    if old_string == new_string:
      raise ValueError('old_string and new_string are identical; nothing to change')
    issue = self._issue(task_id)
    body = issue['body'] if issue['body'] is not None else ''
    count = body.count(old_string)
    if count == 0:
      raise ValueError('old_string not found in the task description')
    if count > 1 and not replace_all:
      raise ValueError(
        f'old_string occurs {count} times in the description; pass replace_all=True or '
        'expand old_string with more context to make it unique'
      )
    api.patch(
      self._url(f'/issues/{issue["number"]}'),
      self._token(),
      {'body': body.replace(old_string, new_string)},
    )
    return count

  def list_tasks(
    self,
    *,
    status: Optional[Status] = None,
    project: Optional[str] = None,
    tag: Optional[str] = None,
    limit: int = 20,
    cursor: Optional[str] = None,
  ) -> TaskPage:
    if project is not None:
      raise ValueError('the GitHub backend has no projects; the project filter is not supported')
    if not 1 <= limit <= _PAGE_SIZE:
      raise ValueError(f'limit must be between 1 and {_PAGE_SIZE}, got {limit}')
    states = None if status is None else ['OPEN' if status == 'open' else 'CLOSED']
    labels = None if tag is None else [tag]
    issues = self._graphql(
      _LIST_TASKS_QUERY,
      'listing issues',
      first=limit,
      after=cursor,
      states=states,
      labels=labels,
    )['issues']
    page_info = issues['pageInfo']
    return TaskPage(
      # done vs dropped both live under CLOSED; the reason splits client-side
      items=[
        _task_from_node(node)
        for node in issues['nodes']
        if status is None or _status_from_node(node) == status
      ],
      next_cursor=page_info['endCursor'] if page_info['hasNextPage'] else None,
    )
