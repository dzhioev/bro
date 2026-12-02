from bro.claude import references as claude_references
from bro.datasources.references import conditions, dive_in, environment, ride, template, trails
from bro.local import references
from bro.local.prompts import FRAMEWORK_PROJECT
from bro.mcp import man
from bro.native import references as native_references
from bros.dev import Dev

AUTHORING = """\
Once the user confirms a design, carry it out.

Follow the repository's own docs for its formatter, test gate, and package build
checks.
"""


class BroDev(Dev):
  name = 'bro-dev'
  description = 'bro framework development: task → implement → verify → land'
  features = {'brog': True}
  extra_secrets = ('github',)
  tools = [
    man(environment),
    man(template),
    man(conditions),
    man(ride),
    man(trails),
    man(native_references.harness),
    man(claude_references.harness),
    man(dive_in),
    man(references.bump_claude_code),
  ]
  system_prompt = f'{FRAMEWORK_PROJECT}\n{AUTHORING}'
