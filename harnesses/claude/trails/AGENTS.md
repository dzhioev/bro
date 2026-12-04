# Claude trail projector

`bro-claude-trails` registers the `claude` projector from `bro/claude_trails/projector.py` through `bro.trail_projectors`.
It folds and projects transcript lines, decoding assistant content through the Messages wire roster entry.
Its row entry marks whether the row billed a response, even if the same response spans several lines.
It depends on core and `bro-wire-messages`; reading trails needs no harness or provider SDK.
The package `__init__.py` stays empty.

Formatting, linting, typing and the test gate belong to the repository root.
Build with `uv build --package bro-claude-trails`.
