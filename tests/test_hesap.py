import pytest

from deneme.hesap import cift_mi, topla


def test_topla() -> None:
    assert topla(2, 3) == 5


def test_topla_eksi() -> None:
    assert topla(-2, 1) == -1


def test_topla_sifir() -> None:
    assert topla(0, 0) == 0


@pytest.mark.skip(reason="deneme")
def test_cift() -> None:
    assert cift_mi(4)


def test_tek() -> None:
    assert not cift_mi(7)
