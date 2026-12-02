# Trails

A trail records what one lifetime of a harness wrote to one record file.
It consists of a header and an ordered stream of rows.
A lifetime that continues earlier history records a new trail rather than reopening its predecessor.
See [Ride session recording](ride.md#session-recording) for how managed sessions start, monitor and settle their recorders.

## Records, headers and indexes

A row holds its `trail_id`, a zero-based `step`, the `record` as text, and the `sha256` of that text's UTF-8 bytes.
The recorder sends the line as written, without the file's terminating newline.
The store checks order and integrity without parsing the record or requiring it to be JSON.
The row returned by a store also carries an `index` entry, or `null` if it has none.

The header separates three kinds of information:

| Owner | Members |
|---|---|
| Recorder | `record` declares the file's format, version and id; `run` describes the lifetime, including the harness, persona, hold, recipe and any managed launch facts. Optional `forked_from` names the parent trail, its last included step and the kind of continuation. Optional `summoned_by` names the summoner's trail and, when known, the row and tool call id that summoned it. |
| Store | `id`, the layout `schema`, `started_at`, `last_alive_at`, `end`, the row count `extent`, the attached tool-list digests `tools`, and `importing` while an import is in progress. Tool lists are stored separately and shared by content digest. |
| Projector | The rebuildable `index`, or `null`. Its `by` stamp names the projector and revision, and `through` counts the rows it covers. Its summary includes provider-raw usage by model, counts by kind, user turns and a subject where the records supply one. |

An open trail has no stored outcome.
If it stops reporting for long enough, a read can show `end.inference: unreported` without marking the trail as failed or closed.
A later keepalive or append makes it read as open again.

| Record format | Record file | Version |
|---|---|---|
| `bro` | Native run log. Only step lines become rows; the opening entry supplies the declaration, and tool lists and the ending travel separately. | The run log's own version, `2` |
| `claude` | Claude Code transcript. Each recorded transcript line becomes a row. | `1`; the Claude Code release is declared separately as `run.harness_version` |

A projector reads the header's record format and version.
It folds the records in step order to compute the header summary and row entries,
which include the record's timestamp and kind where available and can carry billable usage.
It turns records into conversation messages on read; those messages are not stored.
One row can yield several messages, and several messages can share a source position.
The store layout, record format and projector revision are independent.

Recording does not require a projector.
A list returns the saved indexes without refreshing them;
a read of a single trail tries to bring its index current if the store has the projector.
Compare `index.through` with `extent` to see how much of the trail the index covers, and check `index.by` for its revision.
If the service has no projector but `rewind` does, it computes the conversation from the rows locally.
If neither can project the records, `rewind show` labels the segment and displays the raw records.

### Example

This native recording ran two turns with the diagnostic echo model.
The excerpt omits the managed launch line and location from `run`.

```json
{
  "id": "01m8v6448z-p9m8pejy-w84yhxaq",
  "schema": 1,
  "record": {"format": "bro", "version": 2, "id": "example"},
  "run": {"bro": "bro", "harness": "bro", "hold": "guided", "interactive": true,
          "recipe": {"model": "echo", "type": "echo"}, "surface": "call", "version": "0.1.0"},
  "started_at": "2026-12-02T10:52:06.317666Z",
  "last_alive_at": "2026-12-02T10:52:06.363382Z",
  "end": {"at": "2026-12-02T10:52:06.363382Z", "reason": "ok"},
  "extent": 5,
  "tools": ["4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945"],
  "index": {"by": "bro@2", "through": 5, "kinds": {"llm_call": 2, "system_prompt": 1, "user_input": 2},
            "turns": 2, "usage": {}}
}
```

The header's index covers all five rows.
The two user input rows account for its two turns; the other rows hold the system prompt and model calls.
In each row, the JSON string under `record` decodes to the original line, including the timestamp the projector copied into the row's index entry.

```json
[
  {"trail_id": "01m8v6448z-p9m8pejy-w84yhxaq", "step": 1,
   "sha256": "517dbe67bb3ea9c8eda847bb467b57a8c26c3918a20590c7fa0d496d9426e751",
   "record": "{\"turn_index\":0,\"body\":\"Show me a trail\",\"kind\":\"user_input\",\"at\":\"2026-12-02T10:52:06.283623Z\"}",
   "index": {"kind": "user_input", "ts": "2026-12-02T10:52:06.283623Z"}},
  {"trail_id": "01m8v6448z-p9m8pejy-w84yhxaq", "step": 3,
   "sha256": "b5b29a0525c69dd0356d60c290e2410ccfe6385424894a3dc1f3e2d3be36e08a",
   "record": "{\"turn_index\":1,\"body\":\"And its next turn\",\"kind\":\"user_input\",\"at\":\"2026-12-02T10:52:06.286871Z\"}",
   "index": {"kind": "user_input", "ts": "2026-12-02T10:52:06.286871Z"}}
]
```

## Choosing a store

The process's selected `trails` credential chooses the backend.
Use [Ride's credential selection rules](ride.md#session-permissions-and-credentials) to give a session or command the intended instance.
A selected credential must resolve; a broken selection does not fall back to the filesystem.

- **Local.** With no `trails` credential, or with `{"backend":"local"}`, the store is `store/` under the trails root.
  On the host this is `<runtime-root>/trails/store/`; a boxed session sees it at `/var/ride/trails/store/`.
  The directory contains `layout.json`, a directory per trail under `trails/` with its header, JSON Lines rows and any index, and tool lists under `tools/`.
- **Service.** `{"base_url":"https://trails.example.net","token":"<token>"}` uses the trails service over `/v2`.
  `"backend":"service"` is optional.
  Give the service's base URL without the `/v2` suffix; the client adds it.
  The URL must use HTTPS except on loopback.
- **PostgreSQL.** `"backend":"postgres"` and a `connection` object of libpq keywords select a database directly.
  Normally clients use a service credential and only `trails-server` gets the database login.

## Running your own PostgreSQL store

The store has been run against PostgreSQL 14 through 18.
Install the `trails-server` extra of `bro` on the server.
Install the projector distributions for the formats it should serve as conversations:
`bro-native-trails` for native runs and `bro-claude-trails` for Claude Code, with the wire decoders for the records they read.

Create a database and a login role that can create and use tables in its `public` schema.
As a database administrator, run the following in `psql`:

```sql
CREATE ROLE trails LOGIN;
CREATE DATABASE trails;
\connect trails
GRANT USAGE, CREATE ON SCHEMA public TO trails;
```

Use the same role on subsequent opens so it owns the objects it migrates.
The store creates its own tables on first open and applies schema revisions at startup;
it refuses to run against a newer schema if that schema's compatibility floor is above the server's revision.
Provisioning, backups and failover are the operator's responsibility.
The store connects directly through libpq; a connection proxy is outside this setup.

### Database credentials

Set the role's password with `\password trails` in `psql` for password authentication.
For a password login over TLS using the system CA store:

```json
{"backend":"postgres","connection":{"host":"db.example.net","port":5432,"dbname":"trails","user":"trails","password":"<password>","sslmode":"verify-full","sslrootcert":"system"}}
```

For client certificate authentication, configure the database's `pg_hba.conf` to accept client certificates and map the certificate identity to the login role.
Keep the client key private:

```json
{"backend":"postgres","connection":{"host":"db.example.net","dbname":"trails","user":"trails","sslmode":"verify-full","sslrootcert":"system","sslcert":"/path/to/client.crt","sslkey":"/path/to/client.key"}}
```

For a database server certificate issued by your own CA, set `sslrootcert` to its trust bundle instead of `system`.
This can be used with either login method; for example, with a password:

```json
{"backend":"postgres","connection":{"host":"db.example.net","dbname":"trails","user":"trails","password":"<password>","sslmode":"verify-full","sslrootcert":"/path/to/ca.crt"}}
```

`host`, `dbname` and `user` are required; an absolute directory for `host` uses a Unix-domain socket.
For RDS IAM authentication, set `iam_region` beside `connection` and install the `aws` extra.
Use `sslmode: verify-full` and omit `password`;
the store uses the process's AWS credentials to mint a login token for each new connection.

### Starting the HTTP service

Prepare a private directory for plain-file credentials, with restrictive permissions on the files:

```text
/path/to/store/
  creds/
    trails.cred         PostgreSQL configuration from above
    trails_tokens.cred  server-side bearer token table
```

The empty instance of each kind is used directly; no `creds.json` is needed.
For example, put independently generated secrets into the token table in place of the placeholders:

```json
{
  "tokens": {
    "recorder": {"token": "<write-token>", "permissions": ["write"]},
    "reader": {"token": "<read-token>", "permissions": ["read"]},
    "operator": {"token": "<operator-token>", "permissions": ["read", "admin"]}
  }
}
```

| Permission | Allows |
|---|---|
| `read` | List and read trails, rows, messages and tool lists; export a copy. |
| `write` | Start a trail, append records, send keepalives and report its end. |
| `admin` | Import, delete, reindex and check trails. |

The permissions are independent: `admin` does not grant `read` or `write`.
Give each client only its own token in a service credential, not the token table or database login.

```bash
BRO_STORE=/path/to/store trails-server --host 127.0.0.1
```

The server speaks HTTP to the reverse proxy;
put it behind a TLS-terminating proxy and give remote clients that proxy's HTTPS URL.
The proxy's TLS configuration and certificates are the operator's responsibility.
`GET /health` tests liveness without a token and does not query the store.
For the framework repository's managed AWS deployment, see [Trails service](../../oops/README.md#trails-service).

## Reading trails

`rewind` uses the storage selection of the process that runs it.
On a service, its commands need a `read` token.

| Command | What it shows |
|---|---|
| `rewind list` | Newest trails first. Filter by `--harness`, `--bro`, `--since`, `--until` or `--forked-from`. |
| `rewind show ID` | Projected conversation, including fork ancestry through each fork's inclusive step. `rewind ID` is shorthand. |
| `rewind steps ID` | One trail's record lines, with timestamps and kinds where available. |
| `rewind grep PATTERN [ID…]` | Search rendered conversations with a regular expression. With no ids, search the store. |
| `rewind tree ID` | The fork hierarchy reachable from the trail, with the fork steps and edge kinds. |

`rewind show ID --follow` and `rewind steps ID --follow` follow a live trail as more rows arrive.

## Administering trails

`export` needs `read` on a service.
`import`, `reindex` and `check` use a service credential with `admin`;
`delete` also needs `admin` when run through a service.

| Command | What it does |
|---|---|
| `trails export -o DIR ID…` | Write the named trails and their fork ancestry into an empty store directory. Use `--all` instead of ids for the whole store. |
| `trails import DIR` | Import a store directory, parents first. Rerun against the same directory to verify and resume an interrupted import. |
| `trails delete ID…` | Delete the named trails in passes. A trail cannot be deleted while a fork still points to it; shared tool lists are not deleted. |
| `trails reindex [ID…]` | Rebuild indexes from the records. With no ids, rebuild all; use `--stale` on its own to rebuild only absent or stale indexes for supported formats. |
| `trails check [ID…]` | Verify row order, extent and record digests. Add `--against DIR` to compare the extents and trail digests with another store directory. With no ids it checks all trails and also compares inventories when given a directory. |

Use `--jobs N` on `export` or `import` to transfer multiple trails concurrently.
Exports omit derived indexes; the destination computes its own.
On a service, avoid deleting and re-importing the same id during an export:
the separate header and row requests can otherwise mix two lifetimes.

Use `trails import --replace DIR` only to discard and replace existing trails under their ids.
A replacement refuses to truncate a trail whose extent exceeds the incoming extent.
If a replacing begin loses its reply, first rerun a plain `trails import DIR`;
only request replacement again if the old trail is still there.

## Extending

Distributions register projectors under `bro.trail_projectors`.
See [Entry-point groups](extending.md#entry-point-groups) for the registration contract.
