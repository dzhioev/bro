import pytest

from bro.trails.model import InvalidRequest
from bro.trails.pattern import Pattern
from bro.trails.pattern_test_helper import PATTERN_CASES


@pytest.mark.parametrize(('source', 'ignore_case', 'matches', 'misses'), PATTERN_CASES)
def test_python_pattern(
  source: str, ignore_case: bool, matches: tuple[str, ...], misses: tuple[str, ...]
) -> None:
  compiled = Pattern(source, ignore_case=ignore_case).compile_python()
  for text in matches:
    assert compiled.search(text, timeout=2) is not None, repr(text)
  for text in misses:
    assert compiled.search(text, timeout=2) is None, repr(text)


@pytest.mark.parametrize(
  ('source', 'construct'),
  [
    ('a\0b', 'U+0000'),
    ('\ud800', 'Unicode surrogate'),
    (r'(a)\1', 'backreference'),
    (r'\g<name>', 'backreference'),
    (r'\k<name>', 'backreference'),
    (r'(?P=name)', 'backreference'),
    (r'(?=a)', 'lookaround'),
    (r'(?!a)', 'lookaround'),
    (r'(?<=a)', 'lookaround'),
    (r'(?<!a)', 'lookaround'),
    (r'(?P<name>a)', 'named group'),
    (r'(?<name>a)', 'named group'),
    (r"(?'name'a)", 'named group'),
    (r'(?i)a', 'inline flags'),
    (r'(?-i:a)', 'inline flags'),
    (r'(?>a)', 'atomic group'),
    (r'(?#a)', 'comment group'),
    (r'(?(1)a|b)', 'conditional group'),
    (r'(?|a|b)', 'branch reset group'),
    (r'(?R)', 'subroutine group'),
    (r'a*?', 'lazy quantifier'),
    (r'a??', 'lazy quantifier'),
    (r'a{2}?', 'lazy quantifier'),
    (r'a++', 'possessive quantifier'),
    (r'a{2,}+', 'possessive quantifier'),
    (r'\A', r'\A'),
    (r'\Z', r'\Z'),
    (r'\B', r'\B'),
    (r'\x20', r'\x'),
    (r'\z', r'\z'),
    (r'\p{Letter}', 'Unicode property escape'),
    (r'\P{Letter}', 'Unicode property escape'),
    (r'[[:alpha:]]', 'POSIX character class'),
    (r'[[.a.]]', 'POSIX collating element'),
    (r'[[=a=]]', 'POSIX equivalence class'),
    (r'[a[b]]', 'nested bracket class'),
    (r'[\b]', 'word boundary'),
    (r'[a-\w]', 'range endpoints'),
    (r'[\w-a]', 'range endpoints'),
    (r'[z-a]', 'reversed character range'),
    (r'[]', 'empty bracket class'),
    (r'[a', 'unclosed bracket class'),
    (r'a{256}', 'bounded repetition exceeds'),
    (r'a{0,256}', 'bounded repetition exceeds'),
    (r'a{256,}', 'bounded repetition exceeds'),
    ('a{' + '9' * 5000 + '}', 'bounded repetition exceeds'),
    (r'a{2,1}', 'reversed repetition bounds'),
    (r'a{,1}', 'decimal bound'),
    (r'a{٣}', 'decimal bound'),
    (r'a{2', 'malformed bounded repetition'),
    (r'*a', 'quantifier without an operand'),
    (r'a**', 'quantifier without an operand'),
    (r'(a', 'unclosed group'),
    (r'a)', 'unmatched closing parenthesis'),
    ('a\\', 'trailing backslash'),
  ],
)
def test_invalid_pattern_names_its_construct(source: str, construct: str) -> None:
  with pytest.raises(InvalidRequest) as failure:
    Pattern(source)
  assert construct in str(failure.value)


def test_python_reports_its_compilation_failure(monkeypatch: pytest.MonkeyPatch) -> None:
  import regex

  def fail(*_args: object) -> None:
    raise regex.error('expression too large')

  monkeypatch.setattr(regex, 'compile', fail)
  with pytest.raises(InvalidRequest, match='expression too large'):
    Pattern('valid').compile_python()
