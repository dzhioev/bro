-- floor: 1
CREATE TABLE trails (
  id             text COLLATE "C" PRIMARY KEY,
  record_format  text NOT NULL,
  record_version numeric NOT NULL CHECK (record_version >= 0 AND scale(record_version) = 0),
  record_id      bytea NOT NULL,
  forked_from_id text COLLATE "C",
  forked_from    json,
  summoned_by    json,
  harness        bytea NOT NULL,
  bro            bytea,
  run            json NOT NULL,
  started_at     text COLLATE "C" NOT NULL,
  last_alive_at  text COLLATE "C" NOT NULL,
  "end"          json,
  extent         integer NOT NULL CHECK (extent >= 0),
  importing      json
);
CREATE INDEX trails_newest ON trails (started_at DESC, id DESC);
CREATE INDEX trails_by_harness ON trails (sha256(harness), started_at DESC, id DESC);
CREATE INDEX trails_by_bro ON trails (sha256(bro), started_at DESC, id DESC) WHERE bro IS NOT NULL;
CREATE INDEX trails_by_fork_parent ON trails (forked_from_id, started_at DESC, id DESC)
  WHERE forked_from_id IS NOT NULL;

CREATE TABLE rows (
  trail_id text COLLATE "C" NOT NULL REFERENCES trails (id) ON DELETE CASCADE,
  step     integer NOT NULL CHECK (step >= 0),
  sha256   bytea NOT NULL,
  record   bytea NOT NULL,
  PRIMARY KEY (trail_id, step)
);

CREATE TABLE tools (
  digest text COLLATE "C" PRIMARY KEY,
  list   text NOT NULL
);
CREATE TABLE trail_tools (
  trail_id text COLLATE "C" NOT NULL REFERENCES trails (id) ON DELETE CASCADE,
  position integer NOT NULL,
  digest   text COLLATE "C" NOT NULL REFERENCES tools (digest),
  PRIMARY KEY (trail_id, digest)
);

CREATE TABLE trail_index (
  trail_id text COLLATE "C" PRIMARY KEY REFERENCES trails (id) ON DELETE CASCADE,
  by       text NOT NULL,
  through  integer NOT NULL,
  summary  json NOT NULL
);
CREATE TABLE row_index (
  trail_id text COLLATE "C" NOT NULL REFERENCES trail_index (trail_id) ON DELETE CASCADE,
  step     integer NOT NULL,
  entry    json NOT NULL,
  PRIMARY KEY (trail_id, step)
);
