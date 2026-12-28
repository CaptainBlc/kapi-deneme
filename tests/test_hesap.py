from deneme.hesap import cift_mi, cikar, topla


def test_topla() -> None:
    assert topla(2, 3) == 5


def test_topla_eksi() -> None:
    assert topla(-2, 1) == -1


def test_topla_sifir() -> None:
    assert topla(0, 0) == 0


def test_cift() -> None:
    assert cift_mi(4)


def test_tek() -> None:
    assert not cift_mi(7)


def test_cikar() -> None:
    assert cikar(5, 3) == 2
