# Data sources

The `DataSource` ABC and `SourceUnavailable` (`base.py`), and the read-only connectors built on them.
The base declares `name`, `summary`, `namespace` (a property, `f'{name}-source'`), `needed_secrets` / `optional_secrets`, and `as_mcp_server()`.
`SearchableDataSource` (`searchable.py`) is the search/fetch shape:
bare `search` / `fetch` tools inside the source's `<name>-source` namespace (wire name `<name>-source__search`),
where the base `fetch` summarises a record for a query through `mu` (one `source_summary` prompt for every source) as long as `SUMMARY_SECRET` (`mu`, a base-level `optional_secret`) resolves.
The fetch tool's description advertises which mode is live via a `#features` directive (`bro/AGENTS.md`, "Optional credential tier").
How to add a source of either shape: `bro/reference/extending.md`, "Adding a data source".

## Modules

- `http.py` — shared HTTP transport for the sources (`get_json` / `get_text`):
  throwaway per-request sessions with a tight timeout and the common User-Agent
- `wikipedia.py` — Wikipedia REST API;
  `_fetch_content` returns the article extract (base layers the query summary)
- `web_search.py` — Brave Search;
  needs the `brave` secret
- `current_time.py` — current local date and time;
  single `get_time` tool (wire `current-time-source__get_time`)
- `references.py` — the core reference docs as ready-made instances:
  one `FileSource` per doc,
  `environment` over `bro/prompts/environment.md` and `template` / `conditions` / `ride` / `trails` / `dive-in` / `extending` / `llm-providers` / `mu` and the three permission pages over the same-named `bro/reference/*.md`.
  A bro declares whichever shape fits in `tools`, as `source(<doc>)` or `man(<doc>)`;
  `bro-dev` contributes its development-style source separately
- `file.py` — `FileSource(name, summary, path, render=True)`:
  surface a static reference file as a single `read` tool (wire `<name>-source__read`) whose description carries the summary.
  One rendering is read by every harness, so the body must be surface-neutral
  — `read` renders with no facts and a `#harness` directive raises;
  `render=False` serves the file verbatim, for a doc whose payload is the directive syntax itself.
  Use for canonical docs the bro consults on demand;
  the ready-made instances live in `references.py`
- `man.py` — `ManSource(name, summary, pages)`:
  a roster of `FileSource` pages served as one `read(topic)` tool (wire `<name>-source__read`), the unix `man` shape
  — a doc is declared once and served either as its own dedicated tool or as a topic here.
  `bro.mcp.man(<page>)` is the declaration-side entry a bro lists in `tools`, one per page, with the page's name as its topic;
  any module can declare a page, and `BaseBro` folds every page its class hierarchy declares into a single `ManSource` via `manual(...)`, so classes across an MRO contribute pages to one manual instead of colliding on its namespace.
  The tool description carries the roster with each page's summary and the `topic` parameter its enum, so a surface seeing only the tool listing knows what can be read;
  lookup is case- and whitespace-tolerant and a miss raises with the topics listed.
  A page reaches the model whole, whatever its length, since its `read` replies whole (`bro/AGENTS.md`, "Kept results").
