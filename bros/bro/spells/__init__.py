from pathlib import Path

from bro.spells import SpellFile

_DIRECTORY = Path(__file__).parent

ask = SpellFile(_DIRECTORY / 'ask.md')
proxy = SpellFile(_DIRECTORY / 'proxy.md', requires=('ask',))
watch = SpellFile(_DIRECTORY / 'watch.md')
