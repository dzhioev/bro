-- floor: 1
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE SEQUENCE trail_build;
ALTER TABLE trail_index
  ADD COLUMN build bigint NOT NULL DEFAULT nextval('trail_build'),
  ADD COLUMN failed json;

CREATE TABLE search_stamps (
  trail_id text COLLATE "C" PRIMARY KEY REFERENCES trails (id) ON DELETE CASCADE,
  by       text NOT NULL,
  through  integer NOT NULL,
  build    bigint NOT NULL DEFAULT nextval('trail_build'),
  failed   json
);

CREATE TABLE search_entries (
  trail_id  text COLLATE "C" NOT NULL REFERENCES trails (id) ON DELETE CASCADE,
  step      integer NOT NULL CHECK (step >= 0),
  position  integer NOT NULL CHECK (position >= 0),
  type      text NOT NULL,
  tool_name bytea,
  call_id   bytea,
  event     bytea,
  ts        text COLLATE "C",
  text      text NOT NULL,
  PRIMARY KEY (trail_id, step, position)
);
CREATE INDEX search_entries_trigram ON search_entries USING gin (text gin_trgm_ops);
CREATE INDEX search_entries_calls ON search_entries (trail_id, sha256(call_id))
  WHERE type = 'tool_call';

CREATE TABLE reindexer_progress (
  singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
  holder text,
  trail_id text COLLATE "C",
  rebuilt bigint NOT NULL DEFAULT 0,
  rows_processed bigint NOT NULL DEFAULT 0,
  started_at timestamptz
);
INSERT INTO reindexer_progress DEFAULT VALUES;
