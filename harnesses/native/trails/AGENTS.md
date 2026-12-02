# Native trail format

`bro-native-trails` registers the `bro` projector from `bro/native_trails/projector.py`.
It folds and projects native run-log lines through the `bro.trail_projectors` entry for `bro`, decoding each LLM response through the wire named on the call.
It depends on core alone;
neither a harness nor a provider SDK is needed to read native trails.

`format.py` implements the legacy `bro.trail_formats` entry for legacy rows, which carry a run-log line or spread step fields.

Formatting, linting, typing and the test gate belong to the repository root.
Build with `uv build --package bro-native-trails`.
The package `__init__.py` stays empty.
