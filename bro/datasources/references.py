"""ready-made sources over the repo's canonical reference docs.

Each doc is declared once as a `FileSource`. A bro lists it in `tools` either
as `source(<doc>)`, for a dedicated `read` tool of its own, or as
`man(<doc>)`, joining the manual the bro's declared pages fold into. The
instances are stateless, so sharing them across bros is fine.
"""

from bro import prompts, reference
from bro.datasources.file import FileSource

environment = FileSource(
  'environment',
  summary=(
    'session-banner playbook: how to interpret the `bro::banner` session '
    'facts (`isolation` / `name` / workspace paths). Read at session start.'
  ),
  path=prompts.get_prompt_path('environment.md'),
)

template = FileSource(
  'template',
  summary=(
    'the `{{…}}` template-directive reference: grammar, directive semantics, '
    'rendering surfaces. Read it when the meaning of a directive matters; '
    'builds on the `conditions` reference.'
  ),
  path=reference.DIRECTORY / 'template.md',
  # the payload is the directive syntax itself; rendering would execute it
  render=False,
)

conditions = FileSource(
  'conditions',
  summary=(
    'the declarative conditioning model: typed variables, condition '
    'combinators (`eq` / `contains`), `when` / `select` for declarative '
    'lists, the facts pair.'
  ),
  path=reference.DIRECTORY / 'conditions.md',
  # carries directive examples; rendering would execute them
  render=False,
)

ride = FileSource(
  'ride',
  summary=(
    'the managed-workspace runtime: harness selection and seam, solo/along modes, lifecycle '
    'verbs, workspace policy, credential scoping, boxed/unboxed launch, and session state.'
  ),
  path=reference.DIRECTORY / 'ride.md',
)

trails = FileSource(
  'trails',
  summary=(
    'record files and projectors, store selection, running the PostgreSQL trails '
    'service, and reading and administering trails.'
  ),
  path=reference.DIRECTORY / 'trails.md',
)

dive_in = FileSource(
  'dive-in',
  summary=(
    'the task → ready-to-go session wrapper: its modes, workspace naming, the '
    'spell command it seeds as the first message, and `--unboxed`.'
  ),
  path=reference.DIRECTORY / 'dive_in.md',
)

extending = FileSource(
  'extending',
  summary=(
    'how a distribution extends the framework: declaring and registering a bro, '
    'adding a data source, toolset or file type (bro.file_types), and the entry-point groups. '
    'Read it when '
    'writing or changing a persona declaration or file-type provider.'
  ),
  path=reference.DIRECTORY / 'extending.md',
  # carries directive examples; rendering would execute them
  render=False,
)


permission_model = FileSource(
  'permission-model',
  summary=(
    'the abstract use/give permission model: atoms, patterns, authorities, '
    'starts, joint starts, overrides, and resumes.'
  ),
  path=reference.DIRECTORY / 'permission_model.md',
)

permissions = FileSource(
  'permissions',
  summary=(
    'the shipped permission system: type options, syntax, configuration readings '
    'and layers, every launch surface, overrides, settlement, records, and refusals.'
  ),
  path=reference.DIRECTORY / 'permissions.md',
)

permissions_cheatsheet = FileSource(
  'permissions-cheatsheet',
  summary=(
    'everyday permission setups with working examples: summoning, credentials, '
    'webviews, delegation and relays, placements, limits, overrides, and manual children.'
  ),
  path=reference.DIRECTORY / 'permissions_cheatsheet.md',
)


llm_providers = FileSource(
  'llm-providers',
  summary=(
    'how to adopt an LLM provider or model: provider and wire contracts, isolation, '
    'client extras, the artifact checklist, live probes and operator setup. '
    'Read when adding or changing a provider, wire or model.'
  ),
  path=reference.DIRECTORY / 'llm_providers.md',
)


mu = FileSource(
  'mu',
  summary=(
    'structured one-shot calls: mu and mu.aio, roles, Text and File content, '
    'path typing, content gates and errors. Read when writing auxiliary model calls.'
  ),
  path=reference.DIRECTORY / 'mu.md',
)
