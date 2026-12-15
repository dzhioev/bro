import os
import subprocess
from pathlib import Path

PRELUDE = Path(__file__).parent / 'prelude.sh'


def test_here_is_the_executed_script_directory_from_any_sourcing_depth(tmp_path):
  real = tmp_path / 'real'
  (real / 'tool').mkdir(parents=True)
  (real / 'lib').mkdir()
  script = real / 'tool' / 'main.sh'
  script.write_text(
    f'#!/usr/bin/env -S bash -e\nsource "{PRELUDE}"\nsource "$HERE/../lib/outer.sh"\necho "$HERE"\n'
  )
  script.chmod(0o755)
  (real / 'lib' / 'outer.sh').write_text('source "$(dirname "${BASH_SOURCE[0]}")/inner.sh"\n')
  # re-sourced two levels down, where the immediate sourcer is not the executed script
  (real / 'lib' / 'inner.sh').write_text(f'source "{PRELUDE}"\necho "$HERE"\n')
  link = tmp_path / 'link'
  link.symlink_to('real')

  result = subprocess.run(
    [str(link / 'tool' / 'main.sh')], capture_output=True, text=True, check=False
  )

  assert result.returncode == 0, result.stderr
  assert result.stdout.splitlines() == [str((real / 'tool').resolve())] * 2


def test_relative_script_paths_resolve_against_the_working_directory_under_cdpath(tmp_path):
  (tmp_path / 'tool').mkdir()
  (tmp_path / 'shell').symlink_to(PRELUDE.parent)
  script = tmp_path / 'tool' / 'main.sh'
  script.write_text(
    '#!/usr/bin/env -S bash -e\n'
    'source "$(dirname "${BASH_SOURCE[0]}")/../shell/prelude.sh"\n'
    'echo "$HERE"\n'
  )
  script.chmod(0o755)
  # a CDPATH entry holding both directories the prelude changes into
  decoy = tmp_path / 'decoy'
  (decoy / 'tool').mkdir(parents=True)
  (decoy / 'shell').mkdir()

  result = subprocess.run(
    ['tool/main.sh'],
    cwd=tmp_path,
    env={**os.environ, 'CDPATH': str(decoy)},
    capture_output=True,
    text=True,
    check=False,
  )

  assert result.returncode == 0, result.stderr
  assert result.stdout.splitlines() == [str((tmp_path / 'tool').resolve())]
