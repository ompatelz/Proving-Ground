import pytest
from util import Scale, clamp, neg


def test_neg():
    assert neg(1) == -1


@pytest.mark.parametrize("x,expected", [(0, 0), (5, 5), (99, 10)])
def test_clamp(x, expected):
    assert clamp(x, 0, 10) == expected


class TestScale:
    def test_double(self):
        assert Scale().double(4) == 8


@pytest.mark.skip(reason="shows that a skipped test is reported as skipped, never as passed")
def test_not_run():
    raise AssertionError()
