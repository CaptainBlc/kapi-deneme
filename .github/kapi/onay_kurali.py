"""OnayKurali tipi ve ruleset yanıtı okuyucusu.

YALNIZ standart kütüphane (`json`, `urllib`): A6 kararı (spec §6.1). Neden: adım 0'ın O1
denetimi (on_kontrol.py) bu okuyucuyu kullanır ve venv'siz, PyYAML'sız çalışmak zorundadır.
kapi.py (D3a) PyYAML kullanır ama bu modülü içe aktarır; ürün deposuna kapi.py ile BİRLİKTE
kopyalanır. Bu dosya `kapi.py`'yi ya da PyYAML'ı hiçbir yolla içe aktarmaz.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

API = "https://api.github.com"
# Kota dolduğunda (x-ratelimit-remaining: 0 ile 403, ikincil sınırda Retry-After'lı 403, her 429)
# github_json_al durum olarak bunu döner: çağıranlar "okunamadı"dan AYIRIR ve DURDURUR (K3).
KOTA_KODU = 429
_DEPO = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class OnayKurali:
    """Ana dalın etkin ruleset onay kuralı (spec §6.2). Okunamazsa okundu=False."""

    okundu: bool
    onay_sayisi: int
    bayat_onayi_dusur: bool
    son_push_onayi: bool
    kota_bitti: bool = False  # True ise okundu=False ama "bilinmiyor" DEĞİL: GitHub kotası doldu


BILINMIYOR = OnayKurali(False, 0, False, False)
KOTA_BITTI = OnayKurali(False, 0, False, False, True)


def kapali_mi(kural: OnayKurali) -> bool:
    """O1'in "onay kuralı kapalı" ölçütü (Y-1 prosedürünün 4. adımı unutulmuş olabilir).

    Okunamayan kural "kapalı" sayılmaz ("bilinmiyor" ayrı bir durumdur).
    """
    return kural.okundu and (
        kural.onay_sayisi < 1 or not kural.bayat_onayi_dusur or not kural.son_push_onayi
    )


def _tam_sayi(deger: Any) -> bool:
    return isinstance(deger, int) and not isinstance(deger, bool)


def ruleset_yanitindan(durum_kodu: int, yanit: Any) -> OnayKurali:
    """`GET /repos/{o}/{r}/rules/branches/main` yanıtından OnayKurali üretir.

    - durum_kodu KOTA_KODU (429) → KOTA_BITTI (okunamadı ama çağıran DURDURUR).
    - durum_kodu 200 değil ya da yanıt liste değil → okundu=False (okunamadı).
    - 200 ama hiç `pull_request` kuralı yok → okundu=True, onay_sayisi=0 (R3-06: ruleset
      silinmiş, devre dışı ya da "Evaluate" modunda; "bilinmiyor" DEĞİL, kapalıdır).
    - Birden çok ruleset'ten birden çok `pull_request` kuralı gelirse en sıkısı geçerlidir:
      en büyük onay sayısı, bayat onay ve son push onayından herhangi biri açıksa açık.
    - Biçimi beklenmedik bir `pull_request` kuralı (tip hatası) → okundu=False.
    """
    if durum_kodu == KOTA_KODU:
        return KOTA_BITTI
    if durum_kodu != 200 or not isinstance(yanit, list):
        return BILINMIYOR
    sayi, bayat, son_push = 0, False, False
    for kural in yanit:
        if not isinstance(kural, dict) or kural.get("type") != "pull_request":
            continue
        param = kural.get("parameters", {})
        if not isinstance(param, dict):
            return BILINMIYOR
        n = param.get("required_approving_review_count", 0)
        b = param.get("dismiss_stale_reviews_on_push", False)
        s = param.get("require_last_push_approval", False)
        if not _tam_sayi(n) or not isinstance(b, bool) or not isinstance(s, bool):
            return BILINMIYOR
        sayi, bayat, son_push = max(sayi, n), bayat or b, son_push or s
    return OnayKurali(True, sayi, bayat, son_push)


def _baslik(basliklar: Any, ad: str) -> str | None:
    """HTTPError.headers (HTTPMessage ya da sözlük) içinde harf duyarsız başlık değeri."""
    try:
        for anahtar, deger in basliklar.items():
            if str(anahtar).casefold() == ad:
                return str(deger).strip()
    except (AttributeError, TypeError):
        pass
    return None


def _kota_mi(kod: int, basliklar: Any) -> bool:
    if kod == 429:
        return True
    return kod == 403 and (
        _baslik(basliklar, "x-ratelimit-remaining") == "0" or _baslik(basliklar, "retry-after") is not None
    )


def github_json_al(
    yol: str,
    token: str | None = None,
    acici: Callable[..., Any] | None = None,
    zaman_asimi: int = 20,
) -> tuple[int, Any]:
    """GitHub API'den bir JSON okur (yalnız GET). (durum_kodu, veri) döner.

    Ağ/ayrıştırma hatasında (0, None). Kota dolu ise (x-ratelimit-remaining: 0 ile 403,
    Retry-After'lı 403 ya da 429) (KOTA_KODU, None). `token` verilmezse kimliksiz istek yapılır (açık
    depolar için yeterli). Bu modül hiçbir yerden token OKUMAZ: hangi kimlikle
    okunacağı D9'da (C28) kararlaşır; çağıran verir.
    """
    acici = acici or urllib.request.urlopen
    basliklar = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "holding-on-kontrol",
    }
    if token:
        basliklar["Authorization"] = f"Bearer {token}"
    istek = urllib.request.Request(API + yol, headers=basliklar, method="GET")
    try:
        with acici(istek, timeout=zaman_asimi) as yanit:
            kod = int(getattr(yanit, "status", 200))
            ham = yanit.read()
    except urllib.error.HTTPError as hata:
        kod = int(hata.code)
        if _kota_mi(kod, getattr(hata, "headers", None)):
            return KOTA_KODU, None
        return kod, None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None
    try:
        return kod, json.loads(ham.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return kod, None


def github_oku(
    depo: str,
    token: str | None = None,
    acici: Callable[..., Any] | None = None,
) -> OnayKurali:
    """Ürün deposunun ana dal onay kuralını okur. `depo` = `sahip/ad`."""
    if not _DEPO.match(depo):
        return BILINMIYOR
    kod, veri = github_json_al(f"/repos/{depo}/rules/branches/main", token, acici)
    return ruleset_yanitindan(kod, veri)
