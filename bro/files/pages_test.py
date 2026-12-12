import pytest

from bro.files.pages import PageBeyondBound, parse_pages, select_pages


@pytest.mark.parametrize(
  ('pages', 'expected'),
  [
    ('3', [3]),
    ('1-3,7', [1, 2, 3, 7]),
    ('7,1', [1, 7]),
    ('1-3,2-5', [1, 2, 3, 4, 5]),
    (None, list(range(1, 10))),
    ('9,9-9', [9]),
  ],
)
def test_page_selection_table(pages, expected):
  parsed = parse_pages(pages, max_pages=5000)
  assert select_pages(parsed, page_count=9, max_pages=5000) == expected


@pytest.mark.parametrize(
  'pages',
  [
    '0',
    '3-1',
    '1-',
    '-3',
    '01',
    '1 - 3',
    '',
    '1,',
    ',1',
    '1,,2',
    '+3',
    '1-03',
    '1\n',
    '１',
    '١',
    '1-2-3',
    ' 1',
    '1\t',
  ],
)
def test_invalid_page_grammar(pages):
  with pytest.raises(ValueError) as error:
    parse_pages(pages, max_pages=5000)
  assert not isinstance(error.value, PageBeyondBound)


@pytest.mark.parametrize('pages', ['1-99999', '5001', '9' * 10000, '1-2,5001'])
def test_bound_checked_before_expansion_or_integer_conversion(pages):
  with pytest.raises(PageBeyondBound, match='limit of 5000'):
    parse_pages(pages, max_pages=5000)


def test_zero_bound_refuses_every_page():
  with pytest.raises(PageBeyondBound):
    parse_pages('1', max_pages=0)


@pytest.mark.parametrize('max_pages', [-1, True])
@pytest.mark.parametrize('pages', [None, '1'])
def test_bound_must_be_a_nonnegative_integer(pages, max_pages):
  with pytest.raises(ValueError, match='max_pages must be a nonnegative integer'):
    parse_pages(pages, max_pages=max_pages)


def test_page_beyond_count_names_count():
  parsed = parse_pages('10', max_pages=5000)
  with pytest.raises(ValueError, match='document has 9 pages'):
    select_pages(parsed, page_count=9, max_pages=5000)


@pytest.mark.parametrize(('count', 'message'), [(0, 'no pages'), (5001, 'above the limit')])
def test_document_page_count_is_bounded(count, message):
  with pytest.raises(ValueError, match=message):
    select_pages(None, page_count=count, max_pages=5000)
