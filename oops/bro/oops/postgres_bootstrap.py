"""Statements for provisioning a PostgreSQL login for RDS IAM authentication."""

import re


def bootstrap_statements(role: str) -> tuple[str, str, str]:
  if not re.fullmatch(r'[a-z_][a-z_0-9]{0,62}', role) or role in {'rds_iam', 'trails_bootstrap'}:
    raise ValueError(f'invalid bootstrap login role: {role!r}')
  # PostgreSQL 16+ makes the creator a member of every role it creates.
  return (
    f'''DO $bootstrap$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{role}') THEN
    CREATE ROLE trails_bootstrap NOLOGIN CREATEROLE;
    GRANT trails_bootstrap TO CURRENT_USER WITH SET TRUE;
    SET LOCAL ROLE trails_bootstrap;
    CREATE ROLE "{role}" LOGIN;
    RESET ROLE;
    DROP ROLE trails_bootstrap;
  END IF;
END
$bootstrap$;''',
    f'GRANT rds_iam TO "{role}";',
    f'GRANT CREATE ON SCHEMA public TO "{role}";',
  )
