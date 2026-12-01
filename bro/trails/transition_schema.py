"""Statements for provisioning and removing the transition tables."""

CREATE_TRANSITION = (
  """
  CREATE TABLE IF NOT EXISTS public.transition (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    frozen boolean NOT NULL DEFAULT false,
    serving text NOT NULL DEFAULT 'legacy' CHECK (serving IN ('legacy', 'postgres')),
    final boolean NOT NULL DEFAULT false CHECK (NOT final OR serving = 'postgres')
  )
  """,
  'INSERT INTO public.transition (singleton) VALUES (true) ON CONFLICT DO NOTHING',
  """
  CREATE TABLE IF NOT EXISTS public.transition_starts (
    trail_id text COLLATE "C" PRIMARY KEY,
    start_sha256 text NOT NULL CHECK (start_sha256 ~ '^[0-9a-f]{64}$')
  )
  """,
  """
  CREATE TABLE IF NOT EXISTS public.transition_pointers (
    trail_id text COLLATE "C" PRIMARY KEY,
    step bigint NOT NULL CHECK (step >= 0),
    index bigint NOT NULL CHECK (index >= 0)
  )
  """,
)

DROP_TRANSITION = (
  'DROP TABLE IF EXISTS public.transition, public.transition_starts, public.transition_pointers',
)
