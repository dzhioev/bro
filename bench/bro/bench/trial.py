"""Paths in the collected output of a benchmark trial."""

from pathlib import Path

AGENT_STORE_DIRECTORY = Path('ride') / 'trails' / 'store'
TRIAL_STORE_DIRECTORY = Path('agent') / AGENT_STORE_DIRECTORY
