# Native trail projector

`bro-native-trails` registers the `bro` projector from `bro/native_trails/projector.py`.
It folds and projects native run-log lines through the `bro.trail_projectors` entry for `bro`, decoding each LLM response through the wire named on the call.
It depends on core alone;
neither a harness nor a provider SDK is needed to read native trails.

Formatting, linting, typing and the test gate belong to the repository root.
Build with `uv build --package bro-native-trails`.
The package `__init__.py` stays empty.
