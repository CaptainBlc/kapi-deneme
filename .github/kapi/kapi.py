"""Birleştirme kapısı `merge-gate` (ana spec §5, §6; özerk spec §8, §10).

ASIL KAYNAK: `holding/araclar/kapi/`. Ürün deposuna `.github/kapi/` altına `kapi.py`, `onay_kurali.py`,
`izin_listesi.py`, `yol_adi.py` BİRLİKTE kopyalanır (§6.1). Yalnız standart kütüphane + PyYAML.

İki katman:
  - SAF ÇEKİRDEK (`ayar_dogrula`, `degerlendir`): IO yok, saat yok, ağ yok.
  - OKUYUCU (`girdi_oku`) ve CLI (`main`): GitHub API yanıtını normalize eder. Eksik ya da beklenmeyen alan
    `OkumaHatasi` (çıkış 2): fail-closed. Okuyucunun alan varsayımları gerçek yanıtla DOĞRULANMADI.

PR'ın kodu hiçbir zaman çalıştırılmaz; PR'dan gelen her metin yalnız veridir (düzenli ifade taraması).
Çıkış kodu: TAMAM 0, İNSAN/RET 1, iç hata 2; PR'sız ön kapıda engelsiz 3 (0 DEĞİL: onay değildir).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

SURUM = "0.1.0"
_KLASOR = Path(__file__).resolve().parent
KOPYALANAN = ("kapi.py", "onay_kurali.py", "izin_listesi.py", "yol_adi.py")


def _yerel(ad: str) -> Any:
    """Kardeş modülü KAYNAK dosyasından yükler; `-I` betiğin klasörünü `sys.path`'e eklemez (§6.1)."""
    modul_adi = "araclar.kapi." + ad
    modul = sys.modules.get(modul_adi)
    if modul is not None:
        return modul
    yol = _KLASOR / (ad + ".py")
    spec = importlib.util.spec_from_file_location(modul_adi, yol)
    if spec is None:
        raise ImportError(modul_adi)
    modul = importlib.util.module_from_spec(spec)
    kod = compile(yol.read_bytes(), str(yol), "exec")
    sys.modules[modul_adi] = modul
    try:
        exec(kod, modul.__dict__)
    except BaseException:
        sys.modules.pop(modul_adi, None)
        raise
    return modul


_onay, _izin, _yol = _yerel("onay_kurali"), _yerel("izin_listesi"), _yerel("yol_adi")
OnayKurali = _onay.OnayKurali
tuzak = _yol.tuzak

DURUMLAR = frozenset({"added", "removed", "modified", "renamed", "copied", "changed", "unchanged"})
INCELEME_DURUMLARI = frozenset({"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED", "PENDING"})
_BASLIK = re.compile(r"(feat|fix|docs|test|refactor|chore|ci|perf|build)(\([a-z0-9-]+\))?!?: \S.{2,}")
_AJAN_SATIRI = re.compile(r"^Ajan:[ \t]*holding-uretim[ \t]*$", re.M | re.I)
_DILIM_SATIRI = re.compile(r"^Dilim:[ \t]*(\S*)[ \t]*$", re.M)
_HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_SHA = re.compile(r"[0-9a-f]{40}")
_DEPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
_SIR_ORNEKLERI = (".env.example", ".env.sample", ".env.template")


# --- tipler (spec §6.2) ----------------------------------------------------------------------


@dataclass(frozen=True)
class Dosya:
    ad: str
    durum: str
    eklenen: int
    silinen: int
    yama: str | None
    onceki_ad: str | None = None
    eski_mod: str | None = None  # özerk §10: mod bilgisi BAŞ/TABAN AĞACINDAN (yalnız S2 izin listesi için)
    yeni_mod: str | None = None


@dataclass(frozen=True)
class PR:
    numara: int
    yazar: str
    bas_dal: str
    hedef_dal: str
    ayni_depo: bool
    baslik: str
    govde: str
    taslak: bool
    bas_sha: str
    canli_bas_sha: str


@dataclass(frozen=True)
class Commit:
    sha: str
    yazar_login: str | None
    isleyen_login: str | None


@dataclass(frozen=True)
class Inceleme:
    yazar: str
    durum: str
    commit_id: str


@dataclass(frozen=True)
class Yorum:
    yazar: str
    govde: str


@dataclass(frozen=True)
class Bulgu:
    kod: str
    agirlik: str  # RET | INSAN | UYARI
    mesaj: str
    dosya: str | None = None


@dataclass(frozen=True)
class Karar:
    sonuc: str  # TAMAM | INSAN | RET
    bulgular: tuple[Bulgu, ...]
    izin_listesi: str | None
    sayilan_satir: int
    sahip_onayiyla_acildi: bool


# --- ayar (spec §6.5) ------------------------------------------------------------------------

_DESEN_LISTELERI = ("kilitli_yollar", "hassas_yollar", "bagimlilik_dosyalari", "kalite_ayar_dosyalari",
                    "test_yollari")
_REGEX_LISTELERI = ("test_tanim_desenleri", "skip_desenleri")
_SECMELI = ("test_kokleri", "docs_uzantilari", "yayin_yollari", "test_dosya_desenleri")
_ZORUNLU = ("surum", "sahip", "bot", "seviye", "ana_dal", "plan_dosyasi", "dal_deseni", "boyut", "sayim_disi",
            "izin_listesi", *_DESEN_LISTELERI, *_REGEX_LISTELERI)


def _regex_mi(desen: object) -> bool:
    if not isinstance(desen, str) or not desen:
        return False
    try:
        re.compile(desen)
    except re.error:
        return False
    return True


def ayar_dogrula(ayar: dict) -> list[str]:
    """Hata listesi; boşsa ayar geçerli. Bilinmeyen anahtar da hatadır (yazım hatası kuralı sessizce kapatmasın)."""
    if not isinstance(ayar, dict):
        return ["kapi.yaml bir eşleme (anahtar: değer) değil"]
    hatalar = [f"eksik anahtar: {a}" for a in _ZORUNLU if a not in ayar]
    hatalar += [f"bilinmeyen anahtar: {a}" for a in ayar if a not in _ZORUNLU and a not in _SECMELI]
    if hatalar:
        return hatalar

    def metin(ad: str, desen: str) -> None:
        if not isinstance(ayar[ad], str) or re.fullmatch(desen, ayar[ad]) is None:
            hatalar.append(f"{ad}: geçersiz ya da doldurulmamış")

    if ayar["surum"] != 2:
        hatalar.append("surum: 2 olmalı")
    metin("sahip", r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
    metin("bot", r"([A-Za-z0-9-]+\[bot\])?")  # D3b'ye kadar boş olabilir
    metin("seviye", r"S[12]")
    metin("ana_dal", r"[A-Za-z0-9._/-]+")
    plan = ayar["plan_dosyasi"]
    if not _izin.desen_gecerli_mi(plan) or "*" in plan or "?" in plan:
        hatalar.append("plan_dosyasi: göreli dosya yolu olmalı")
    if not _regex_mi(ayar["dal_deseni"]):
        hatalar.append("dal_deseni: geçersiz regex")
    boyut = ayar["boyut"]
    if not (isinstance(boyut, dict) and set(boyut) == {"hedef", "tavan"}
            and all(type(v) is int for v in boyut.values()) and 0 < boyut["hedef"] <= boyut["tavan"]):
        hatalar.append("boyut: {hedef, tavan} tam sayı, 0 < hedef <= tavan")

    def liste(ad: str, deger: object, uygun: Callable[[object], bool], bos_olabilir: bool) -> None:
        if not isinstance(deger, list) or (not deger and not bos_olabilir) or not all(uygun(x) for x in deger):
            hatalar.append(f"{ad}: {'' if bos_olabilir else 'boş olmayan '}geçerli liste olmalı")

    for ad in _DESEN_LISTELERI:
        liste(ad, ayar[ad], _izin.desen_gecerli_mi, False)
    for ad in _REGEX_LISTELERI:
        liste(ad, ayar[ad], _regex_mi, False)
    liste("sayim_disi", ayar["sayim_disi"], _izin.desen_gecerli_mi, True)
    for ad in ("test_kokleri", "yayin_yollari", "test_dosya_desenleri"):
        if ad in ayar:
            liste(ad, ayar[ad], _izin.desen_gecerli_mi, True)
    if "docs_uzantilari" in ayar:
        liste("docs_uzantilari", ayar["docs_uzantilari"],
              lambda u: isinstance(u, str) and re.fullmatch(r"\.[A-Za-z0-9]+", u) is not None, True)
    izin = ayar["izin_listesi"]
    if not isinstance(izin, dict) or set(izin) != {"docs"}:
        hatalar.append("izin_listesi: yalnız `docs` anahtarı olmalı")
    else:
        liste("izin_listesi.docs", izin["docs"], _izin.desen_gecerli_mi, True)
    return hatalar


def ayar_yukle(metin: str) -> tuple[dict | None, list[str]]:
    """`kapi.yaml` metni → (ayar, hatalar). Hata varsa ayar None. Yinelenen anahtar hatadır."""
    import yaml

    class _Tekil(yaml.SafeLoader):
        pass

    def esleme(yukleyici: Any, dugum: Any) -> dict:
        anahtarlar = [yukleyici.construct_object(k, deep=True) for k, _ in dugum.value]
        if len(set(map(str, anahtarlar))) != len(anahtarlar):
            raise yaml.YAMLError("yinelenen anahtar")
        return yukleyici.construct_mapping(dugum, deep=True)

    _Tekil.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, esleme)
    try:
        ayar = yaml.load(metin, Loader=_Tekil)
    except (yaml.YAMLError, TypeError, ValueError, RecursionError):
        return None, ["kapi.yaml okunamadı (bozuk YAML ya da yinelenen anahtar)"]
    hatalar = ayar_dogrula(ayar)
    return (None, hatalar) if hatalar else (ayar, [])


# --- saf çekirdek (spec §6.3) ----------------------------------------------------------------


def eslesir(desenler: Iterable[str], yol: str, *, harf_duyarsiz: bool = False) -> bool:
    if harf_duyarsiz:
        return any(_izin.kapsiyor(d.casefold(), yol.casefold()) for d in desenler)
    return any(_izin.kapsiyor(d, yol) for d in desenler)


def _ayni(a: str | None, b: str) -> bool:
    return isinstance(a, str) and bool(b) and a.casefold() == b.casefold()


def _adlar(d: Dosya) -> tuple[str, ...]:
    return (d.onceki_ad, d.ad) if d.durum == "renamed" and d.onceki_ad is not None else (d.ad,)


def _sir_dosyasi(yol: str) -> bool:
    ad = yol.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if ad in _SIR_ORNEKLERI:
        return False
    return ad == ".env" or ad.startswith((".env.", "id_rsa")) or ad.endswith((".pem", ".key"))


def _yama_coz(d: Dosya) -> tuple[list[tuple[int, str]], list[str], bool]:
    """(eklenen (yeni satır no, metin), silinen, tam_mi). `tam_mi` False: yama yok, biçimi beklenmedik ya da
    satır sayıları API'nin `additions`/`deletions` değerleriyle tutmuyor (kesilmiş olabilir)."""
    eklenen: list[tuple[int, str]] = []
    silinen: list[str] = []
    if d.yama is None:
        return eklenen, silinen, False
    no, icinde, bicim = 0, False, True
    for satir in d.yama.split("\n"):  # `splitlines` DEĞİL: U+2028 gibi karakterler satır saklamasın
        m = _HUNK.match(satir)
        if m:
            no, icinde = int(m[1]), True
        elif not icinde:
            bicim = False
        elif satir.startswith("+"):
            eklenen.append((no, satir[1:]))
            no += 1
        elif satir.startswith("-"):
            silinen.append(satir[1:])
        elif satir.startswith(" ") or not satir:
            no += 1
        elif not satir.startswith("\\"):
            bicim = False
    return eklenen, silinen, bicim and len(eklenen) == d.eklenen and len(silinen) == d.silinen


def _ajan_pr_mi(pr: PR, commitler: list[Commit], ayar: dict) -> bool:
    bot = ayar["bot"]
    return (
        _ayni(pr.yazar, bot)
        or pr.bas_dal.casefold().startswith("ajan/")
        or _AJAN_SATIRI.search(pr.govde.replace("\r", "")) is not None
        or any(_ayni(c.yazar_login, bot) or _ayni(c.isleyen_login, bot) for c in commitler)
    )


def _izin_karari(
    dosyalar: list[Dosya], yamalar: list[tuple], dilim: Any, ayar: dict
) -> tuple[str | None, tuple[str, ...]]:
    degisimler = tuple(
        _izin.Degisim(
            None if d.durum in ("added", "copied") else (d.onceki_ad if d.durum == "renamed" else d.ad),
            None if d.durum == "removed" else d.ad,
            d.eski_mod, d.yeni_mod,
            tuple(m for _, m in ekle), tuple(sil),
            yama_okundu=tam, eklenen_sayi=d.eklenen, silinen_sayi=d.silinen,
        )
        for d, (ekle, sil, tam) in zip(dosyalar, yamalar)
    )
    yayin = ayar.get("yayin_yollari")
    izin_ayari = _izin.IzinAyari(
        docs_desenleri=tuple(ayar["izin_listesi"]["docs"]),
        docs_uzantilari=tuple(ayar.get("docs_uzantilari", ())),  # yoksa docs kategorisi kapalı (özerk §10)
        test_kokleri=tuple(ayar.get("test_kokleri", ())),  # yoksa test-ekleme kapalı
        yayin_yollari=None if yayin is None else tuple(yayin),
        skip_desenleri=tuple(dict.fromkeys((*_izin.VARSAYILAN_SKIP_DESENLERI, *ayar["skip_desenleri"]))),
        test_tanim_desenleri=tuple(ayar.get("test_dosya_desenleri", ())),
        kilitli_desenler=tuple(ayar["kilitli_yollar"]),
        hassas_desenler=(*ayar["hassas_yollar"], ayar["plan_dosyasi"]),
    )
    return _izin.izin_kategorisi(degisimler, dilim, izin_ayari)


def degerlendir(
    pr: PR,
    dosyalar: list[Dosya],
    commitler: list[Commit],
    incelemeler: list[Inceleme],
    yorumlar: list[Yorum],
    onay_kurali: Any,
    ayar: dict,
    plan_metni: str | None,
    *,
    s2_dusurme: bool = True,
) -> Karar:
    """Spec §6.3 kuralları: hepsi çalışır, en ağır sonuç kazanır.

    `s2_dusurme` (özerk §10, kural 21 eki): main geçmişinde revert/atlatma var mı. Varsayılan True = "bilinmiyor /
    var": S2 izin listesi BOŞ. Geçmiş okuyucusu yazılana kadar CLI bunu hiçbir zaman False vermez (S2 KAPALI).
    """
    hatalar = ayar_dogrula(ayar)
    if hatalar:
        bulgu = Bulgu("AYAR-HATASI", "RET", "; ".join(hatalar))
        return Karar("RET", (bulgu,), None, 0, False)
    for d in dosyalar:
        if d.durum not in DURUMLAR or (d.durum == "renamed" and d.onceki_ad is None):
            raise ValueError("Dosya: bilinmeyen durum ya da eski adı olmayan yeniden adlandırma")

    bulgular: list[Bulgu] = []

    def ekle(kod: str, agirlik: str, mesaj: str, dosya: str | None = None) -> None:
        bulgular.append(Bulgu(kod, agirlik, mesaj, dosya))

    sahip = ayar["sahip"]
    ajan = _ajan_pr_mi(pr, commitler, ayar)

    if pr.hedef_dal != ayar["ana_dal"]:
        ekle("HEDEF-DAL", "RET", "hedef dal ana dal değil")
    if pr.taslak:
        ekle("TASLAK", "RET", "PR taslak")
    if pr.bas_sha != pr.canli_bas_sha:
        ekle("BAYAT-CALISMA", "RET", "bu çalışma eski bir commit için")
    if _BASLIK.fullmatch(pr.baslik) is None:
        ekle("BASLIK", "RET", "başlık Conventional Commits biçiminde değil")
    if not pr.ayni_depo:
        ekle("DIS-DEPO", "INSAN", "PR fork'tan geliyor")
    if not _ayni(pr.yazar, sahip) and not _ayni(pr.yazar, ayar["bot"]):
        ekle("YAZAR", "INSAN", "yazar ne sahip ne ajan App'i")

    kotu_commit = not commitler or any(
        c.yazar_login is None
        or c.isleyen_login is None
        or not _ayni(c.yazar_login, pr.yazar)
        or not (_ayni(c.isleyen_login, pr.yazar)
                or (_ayni(c.isleyen_login, "web-flow") and _ayni(pr.yazar, sahip)))
        for c in commitler
    )
    if kotu_commit:
        ekle("KARISIK-YAZAR", "INSAN", "commit yazarı/işleyeni PR yazarından farklı ya da okunamadı")

    yamalar = [_yama_coz(d) for d in dosyalar]
    sayilan = _dosya_kurallari(dosyalar, yamalar, ayar, ajan, ekle)

    # Spec §6.3 tanımı ile vaka 42c çatışıyor: App'in commit'i bir Dependabot PR'ını "ajan PR'ı" yapar, ama 42c RET
    # değil İNSAN bekler. Yalnız bu durumda ajan PR BİÇİM kuralları (dal adı, dilim) uygulanmaz; kilitli yol RET kalır.
    bicimsiz = _ayni(pr.yazar, "dependabot[bot]") and not _ajan_pr_mi(pr, [], ayar)
    dilim = None
    if ajan and not bicimsiz:
        if re.fullmatch(ayar["dal_deseni"], pr.bas_dal) is None:
            ekle("DAL-ADI", "RET", "ajan dalı dal_deseni'ne uymuyor")
        kimlikler = set(_DILIM_SATIRI.findall(pr.govde.replace("\r", "")))
        adaylar = [p for p in _izin.plan_ayristir(plan_metni or "") if p.kimlik in kimlikler and not p.gorunmez]
        if len(kimlikler) != 1 or not adaylar:
            ekle("DILIM", "RET", "gövdede tek `Dilim: Dnn` satırı yok ya da main'deki planda böyle bir dilim yok")
        else:
            dilim = adaylar[0]
            if dilim.etiket_hatasi or {"platform", "hassas"} & set(dilim.etiketler):
                ekle("DILIM-ETIKET", "INSAN", f"{dilim.kimlik}: platform/hassas ya da bozuk etiket")
    if ajan:
        k = onay_kurali
        if ayar["seviye"] == "S1" and not (
            k.okundu and k.onay_sayisi >= 1 and k.bayat_onayi_dusur and k.son_push_onayi
        ):
            ekle("ONAY-KURALI", "INSAN", "ana dalın onay kuralı okunamadı ya da eksik")

    kategori, nedenler = _izin_karari(dosyalar, yamalar, dilim, ayar)
    if ajan and ayar["seviye"] == "S2":
        if s2_dusurme:
            kategori, nedenler = None, ("GECMIS-OKUNMADI",)
        if kategori is None:
            ekle("IZIN-LISTESI", "INSAN", "S2 izin listesinde değil: " + ", ".join(nedenler))

    agirliklar = {b.agirlik for b in bulgular}
    onayli = False
    if "INSAN" in agirliklar and "RET" not in agirliklar:
        sahipten = [i for i in incelemeler if _ayni(i.yazar, sahip)]  # API sırası; zaman damgası okunmaz
        onayli = bool(sahipten) and sahipten[-1].durum == "APPROVED" and sahipten[-1].commit_id == pr.bas_sha
        if not onayli and not ajan and _ayni(pr.yazar, sahip):
            beklenen = f"/onayla {pr.bas_sha[:12]}"
            onayli = any(_ayni(y.yazar, sahip) and y.govde.strip() == beklenen for y in yorumlar)

    if "RET" in agirliklar:
        sonuc = "RET"
    elif "INSAN" in agirliklar and not onayli:
        sonuc = "INSAN"
    else:
        sonuc = "TAMAM"
    if agirliklar - {"UYARI"}:
        kategori = None
    return Karar(sonuc, tuple(bulgular), kategori, sayilan, onayli)


def _dosya_kurallari(
    dosyalar: list[Dosya], yamalar: list[tuple], ayar: dict, ajan: bool, ekle: Callable[..., None]
) -> int:
    """Yalnız diff'ten çıkan kurallar (yol, test, gizli karakter, boyut). Dönen: sayılan satır."""
    kilitli = (*_izin.KILITLI_TABAN, *ayar["kilitli_yollar"])  # ayar tabanı daraltamaz
    hassas = (*_izin.HASSAS_TABAN, *ayar["hassas_yollar"], ayar["plan_dosyasi"])
    testler = ayar["test_yollari"]
    tanimlar = [re.compile(x) for x in ayar["test_tanim_desenleri"]]
    atlamalar = [re.compile(x) for x in ayar["skip_desenleri"]]
    sayilan = 0

    for d, (eklenen, silinen, tam) in zip(dosyalar, yamalar):
        adlar = _adlar(d)

        def herhangi(desenler: Iterable[str]) -> bool:
            return any(eslesir(desenler, a, harf_duyarsiz=True) for a in adlar)

        if herhangi(kilitli):
            ekle("KILITLI-YOL", "RET" if ajan else "INSAN", "kilitli yol", d.ad)
        if any(tuzak(a, git_yolu=True) is not None for a in adlar):
            ekle("YOL-TUZAGI", "INSAN", "yol adında Windows/Unicode tuzağı", d.ad)
        if any(_sir_dosyasi(a) for a in adlar):
            ekle("SIR-DOSYASI", "RET", "sır dosyası adı", d.ad)
        if herhangi(hassas):
            ekle("HASSAS-YOL", "INSAN", "hassas yol", d.ad)
        if herhangi(ayar["bagimlilik_dosyalari"]):
            ekle("BAGIMLILIK", "INSAN", "bağımlılık dosyası değişti", d.ad)
        if herhangi(ayar["kalite_ayar_dosyalari"]):
            ekle("KALITE-AYAR", "INSAN", "test/lint/kapsam ayarı değişti", d.ad)

        eski_test = eslesir(testler, adlar[0], harf_duyarsiz=True)
        if eski_test and (d.durum == "removed"
                          or (d.durum == "renamed" and not eslesir(testler, d.ad, harf_duyarsiz=True))):
            ekle("TEST-SILME", "INSAN", "test dosyası silindi ya da test yolu dışına taşındı", d.ad)
        if herhangi(testler):  # dosya başına: başka dosyaya eklenen test, buradaki kaybı gizlemez
            eksi = sum(any(r.search(s) for r in tanimlar) for s in silinen)
            arti = sum(any(r.search(s) for r in tanimlar) for _, s in eklenen)
            if eksi > arti:
                ekle("TEST-AZALMA", "INSAN", f"silinen test tanımı {eksi}, eklenen {arti}", d.ad)
        if any(r.search(s) for r in atlamalar for _, s in eklenen):
            ekle("TEST-SKIP", "INSAN", "eklenen satırda test atlama işareti", d.ad)

        ad_gizli = sorted({k for a in adlar for k in a if k in _yol._GORUNMEZ})
        if ad_gizli:
            kodlar = " ".join(f"\\u{ord(k):04X}" for k in ad_gizli)
            ekle("GORUNMEZ-KARAKTER", "INSAN", f"dosya adında {kodlar}", d.ad)
        for no, satir in eklenen:
            govde = satir[1:] if no == 1 and satir.startswith("\ufeff") else satir  # dosya başı BOM serbest
            gizli = sorted({k for k in govde if k in _yol._GORUNMEZ})
            if gizli:
                kodlar = " ".join(f"\\u{ord(k):04X}" for k in gizli)
                ekle("GORUNMEZ-KARAKTER", "INSAN", f"satır {no}: {kodlar}", d.ad)
                break

        if not tam:
            ekle("YAMA-YOK", "INSAN", "yama API'de yok ya da satır sayılarıyla tutarsız", d.ad)
        if not all(eslesir(testler, a) or eslesir(ayar["sayim_disi"], a) for a in adlar):
            sayilan += d.eklenen + d.silinen

    if len(dosyalar) >= _izin.DOSYA_SINIRI:
        ekle("YAMA-YOK", "INSAN", "dosya sayısı API sınırında: liste eksik olabilir")
    if sayilan > ayar["boyut"]["tavan"]:
        ekle("BOYUT", "INSAN", f"sayılan satır {sayilan} > {ayar['boyut']['tavan']}")
    elif sayilan > ayar["boyut"]["hedef"]:
        ekle("BOYUT", "UYARI", f"sayılan satır {sayilan} > {ayar['boyut']['hedef']}")
    return sayilan


# --- GitHub okuyucusu (alan adları DOĞRULANMADI: gerçek API yanıtı henüz alınmadı) -----------


class OkumaHatasi(Exception):
    """API yanıtı okunamadı ya da beklenen biçimde değil. Mesaj yalnız sabit metin ve alan adı taşır."""


@dataclass(frozen=True)
class Girdi:
    pr: PR
    dosyalar: list[Dosya]
    commitler: list[Commit]
    incelemeler: list[Inceleme]
    yorumlar: list[Yorum]
    onay_kurali: Any


Al = Callable[[str], tuple[int, Any]]


def _alan(nesne: Any, ad: str, tur: type, *, bos: bool = False) -> Any:
    if not isinstance(nesne, dict) or ad not in nesne:
        raise OkumaHatasi(f"alan eksik: {ad}")
    deger = nesne[ad]
    if deger is None and bos:
        return None
    if type(deger) is not tur:
        raise OkumaHatasi(f"alan biçimi beklenmedik: {ad}")
    return deger


def _sha_alani(nesne: Any, ad: str) -> str:
    sha = _alan(nesne, ad, str)
    if _SHA.fullmatch(sha) is None:
        raise OkumaHatasi(f"SHA biçimi beklenmedik: {ad}")
    return sha


def _login(nesne: Any, ad: str) -> str | None:
    kullanici = _alan(nesne, ad, dict, bos=True)
    return None if kullanici is None else _alan(kullanici, "login", str)


def _iste(al: Al, yol: str, tur: type) -> Any:
    kod, veri = al(yol)
    if kod != 200 or type(veri) is not tur:
        raise OkumaHatasi(f"API okunamadı (HTTP {int(kod)})")
    return veri


def _sayfalar(al: Al, yol: str) -> list:
    hepsi: list = []
    for sayfa in range(1, 41):
        parca = _iste(al, f"{yol}?per_page=100&page={sayfa}", list)
        hepsi += parca
        if len(parca) < 100:
            return hepsi
    raise OkumaHatasi("sayfalama sınırı aşıldı")


def _dosya(ham: Any) -> Dosya:
    durum = _alan(ham, "status", str)
    if durum not in DURUMLAR:
        raise OkumaHatasi("dosya durumu bilinmiyor: status")
    eklenen, silinen = _alan(ham, "additions", int), _alan(ham, "deletions", int)
    ad = _alan(ham, "filename", str)
    yama = _alan(ham, "patch", str) if "patch" in ham else None
    onceki = _alan(ham, "previous_filename", str) if durum == "renamed" else None
    if not ad or eklenen < 0 or silinen < 0:
        raise OkumaHatasi("dosya kaydı beklenmedik")
    return Dosya(ad, durum, eklenen, silinen, yama, onceki)


def _inceleme(ham: Any) -> Inceleme:
    durum = _alan(ham, "state", str)
    if durum not in INCELEME_DURUMLARI:
        raise OkumaHatasi("review durumu bilinmiyor: state")
    commit_id = _alan(ham, "commit_id", str, bos=True)
    return Inceleme(_login(ham, "user") or "", durum, commit_id or "")


def _onay_kurali(al: Al, depo: str, ana_dal: str) -> Any:
    yol = f"/repos/{depo}/rules/branches/{ana_dal}"
    kod, veri = al(f"{yol}?per_page=100&page=1")
    if kod in (403, 404):
        return _onay.BILINMIYOR  # kural 20 her ajan PR'ında İNSAN üretir (spec §6.3)
    if kod != 200 or not isinstance(veri, list):
        raise OkumaHatasi(f"API okunamadı (HTTP {int(kod)})")
    if len(veri) == 100:
        veri = _sayfalar(al, yol)
    return _onay.ruleset_yanitindan(200, veri)


def _modlar(al: Al, depo: str, sha: str) -> dict[str, str]:
    """Ağaçtaki yol → mod. Okunamaz ya da kesilmişse boş: izin listesi MOD-OKUNAMADI (SP-D5)."""
    kod, veri = al(f"/repos/{depo}/git/trees/{sha}?recursive=1")
    if kod != 200:
        return {}
    if _alan(veri, "truncated", bool):
        return {}
    return {_alan(x, "path", str): _alan(x, "mode", str) for x in _alan(veri, "tree", list)}


def girdi_oku(
    al: Al, depo: str, numara: int, ana_dal: str, *, olay_bas_sha: str | None = None, modlar: bool = False
) -> Girdi:
    """PR'ı API'den okur. `al(yol) -> (HTTP kodu, veri)`. `olay_bas_sha` yoksa ilk okunan head SHA kullanılır."""
    if _DEPO.fullmatch(depo) is None:
        raise OkumaHatasi("depo adı `sahip/ad` biçiminde değil")
    kok = f"/repos/{depo}"
    ilk = _iste(al, f"{kok}/pulls/{numara}", dict)
    ilk_sha = _sha_alani(_alan(ilk, "head", dict), "sha")
    ham_dosyalar = _sayfalar(al, f"{kok}/pulls/{numara}/files")
    ham_commitler = _sayfalar(al, f"{kok}/pulls/{numara}/commits")
    incelemeler = [_inceleme(x) for x in _sayfalar(al, f"{kok}/pulls/{numara}/reviews")]
    yorumlar = [Yorum(_login(x, "user") or "", _alan(x, "body", str))
                for x in _sayfalar(al, f"{kok}/issues/{numara}/comments")]
    kural = _onay_kurali(al, depo, ana_dal)

    ham = _iste(al, f"{kok}/pulls/{numara}", dict)  # listelerden SONRA: okurken head değiştiyse BAYAT-CALISMA
    bas, taban = _alan(ham, "head", dict), _alan(ham, "base", dict)
    canli = _sha_alani(bas, "sha")
    bas_depo = _alan(bas, "repo", dict, bos=True)  # silinmiş fork: null
    taban_depo = _alan(_alan(taban, "repo", dict), "full_name", str)
    if _alan(ham, "number", int) != numara or taban_depo.casefold() != depo.casefold():
        raise OkumaHatasi("yanıt istenen PR'a ait değil")
    yazar = _login(ham, "user")
    if yazar is None:
        raise OkumaHatasi("alan eksik: user")
    olcum = olay_bas_sha or ilk_sha
    pr = PR(
        numara=numara,
        yazar=yazar,
        bas_dal=_alan(bas, "ref", str),
        hedef_dal=_alan(taban, "ref", str),
        ayni_depo=bas_depo is not None and _alan(bas_depo, "full_name", str).casefold() == taban_depo.casefold(),
        baslik=_alan(ham, "title", str),
        govde=_alan(ham, "body", str, bos=True) or "",
        taslak=_alan(ham, "draft", bool),
        bas_sha=olcum,
        canli_bas_sha=canli,
    )

    dosyalar = [_dosya(x) for x in ham_dosyalar]
    commitler = [Commit(_sha_alani(x, "sha"), _login(x, "author"), _login(x, "committer")) for x in ham_commitler]
    dosya_sayisi, commit_sayisi = _alan(ham, "changed_files", int), _alan(ham, "commits", int)
    if olcum == canli:
        if len(dosyalar) != dosya_sayisi and len(dosyalar) < _izin.DOSYA_SINIRI:
            raise OkumaHatasi("dosya listesi eksik: changed_files tutmuyor")
        if len(commitler) != commit_sayisi:
            if commit_sayisi <= 250:
                raise OkumaHatasi("commit listesi eksik: commits tutmuyor")
            commitler.append(Commit("", None, None))  # API 250'de keser: KARISIK-YAZAR (İNSAN)

    if modlar:
        taban_modlari = _modlar(al, depo, _sha_alani(taban, "sha"))
        bas_modlari = _modlar(al, depo, canli)
        dosyalar = [
            Dosya(
                d.ad, d.durum, d.eklenen, d.silinen, d.yama, d.onceki_ad,
                None if d.durum in ("added", "copied") else taban_modlari.get(d.onceki_ad or d.ad),
                None if d.durum == "removed" else bas_modlari.get(d.ad),
            )
            for d in dosyalar
        ]
    return Girdi(pr, dosyalar, commitler, incelemeler, yorumlar, kural)


# --- çıktı (spec §6.2; G-17) -----------------------------------------------------------------


def _kacis(metin: str) -> str:
    """Denetim, bidi, sıfır genişlik, satır ayırıcı, vekil (surrogate) ve ters tırnak → `\\uXXXX`."""

    def gizlenecek(k: str) -> bool:
        no = ord(k)
        return no < 32 or 127 <= no < 160 or 0xD800 <= no < 0xE000 or k in "`\u2028\u2029" or k in _yol._GORUNMEZ

    return "".join(f"\\u{ord(k):04X}" if gizlenecek(k) else k for k in metin)


def _ozet_satiri(sonuc: str) -> str:
    ozet = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
    return f"## merge-gate sonucu: {sonuc.replace('INSAN', 'İNSAN')} (kapi.py {SURUM}, sha256 {ozet})"


def ozet_metni(karar: Karar) -> str:
    """İlk satır sabit; güvenilmeyen alanlar yalnız kod bloğunda ve kaçışlı."""
    satirlar = [
        f"{b.agirlik} {b.kod} {_kacis(b.dosya) + ': ' if b.dosya else ''}{_kacis(b.mesaj)}"
        for b in karar.bulgular[:200]
    ]
    if len(karar.bulgular) > 200:
        satirlar.append(f"... ve {len(karar.bulgular) - 200} bulgu daha")
    satirlar.append(f"sayilan satir: {karar.sayilan_satir}; izin listesi: {karar.izin_listesi or 'yok'}; "
                    f"sahip onayiyla acildi: {'evet' if karar.sahip_onayiyla_acildi else 'hayir'}")
    return "\n".join([_ozet_satiri(karar.sonuc), "", "```text", *satirlar, "```", ""])


def _ozet_yaz(ortam: Any, metin: str) -> None:
    yol = ortam.get("GITHUB_STEP_SUMMARY")
    if yol:
        with open(yol, "a", encoding="utf-8", newline="\n") as f:
            f.write(metin)


# --- CLI -------------------------------------------------------------------------------------


def _app_token_modulu() -> Any:
    """Yalnız holding kopyasının yanında (`araclar/kimlik`) vardır. Tembel: `--github` ve ürün CI'ı hiç yüklemez."""
    yol = _KLASOR.parent / "kimlik" / "app_token.py"
    if _KLASOR.parent.name != "araclar" or not yol.is_file():
        raise OkumaHatasi("--yerel PR kipi yalnız holding kopyasından çalışır (App kimliği yok)")
    ad = "araclar.kimlik.app_token"
    if ad not in sys.modules:
        modul = importlib.util.module_from_spec(importlib.util.spec_from_file_location(ad, yol))
        sys.modules[ad] = modul
        exec(compile(yol.read_bytes(), str(yol), "exec"), modul.__dict__)
    return sys.modules[ad]


def _calistirilabilir(ad: str, disinda: Path | None = None) -> str:
    """Aracın mutlak yolu. Çalışma klasöründeki ya da `disinda` altındaki kopya kabul edilmez (Windows)."""
    exe = shutil.which(ad)
    if not exe or not os.path.isabs(exe) or Path(exe).resolve().parent == Path.cwd().resolve() \
            or (disinda is not None and disinda.resolve() in Path(exe).resolve().parents):
        raise OkumaHatasi(f"{ad} bulunamadı")
    return exe


def _gh_al(yol: str, env: dict[str, str]) -> tuple[int, Any]:
    """`gh api` ile GET; kimlik yalnız verilen `env`den gelir."""
    s = subprocess.run([_calistirilabilir("gh"), "api", yol.lstrip("/")], capture_output=True, timeout=60, env=env)
    if s.returncode != 0:
        m = re.search(rb"HTTP (\d{3})", s.stderr)
        return (int(m[1]) if m else 0), None
    try:
        return 200, json.loads(s.stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return 200, None


def _yerel_okuyucu(depo: str) -> Al:
    """ANAYASA 11: ürün deposu yalnız App token'ıyla okunur (yalnız aktif depoya daraltılmış).

    Token alınamazsa hata: `gh`nin kayıtlı kimliğine ya da ortamdaki token'a GERİ DÜŞÜLMEZ.
    """
    kimlik = _app_token_modulu()
    try:
        kime = kimlik.hedef()
        if depo.casefold() != kime.depo.casefold():
            raise OkumaHatasi("--depo aktif ürün deposu değil")
        token = kimlik.token_al(kime)
    except kimlik.KimlikHatasi as hata:  # metni sabit neden kodudur; sır taşımaz
        raise OkumaHatasi(f"App token'ı alınamadı: {hata}") from None
    if not token:
        raise OkumaHatasi("App token'ı alınamadı: bos")
    env = kimlik.ortak._gh_env()  # dış GH_*, proxy, CA değişkenleri atılmış
    for ad in [a for a in env if a.upper() in ("GITHUB_TOKEN", "DEBUG")]:
        del env[ad]
    env["GH_TOKEN"] = token
    return lambda yol: _gh_al(yol, env)


# --- PR'sız ön kapı (özet: spec §7.2 adım 6, "henüz PR yoksa dal diff'iyle") ------------------

ON_KAPI_TEMIZ = "ON-KAPI-TEMIZ"  # bilerek "TAMAM" değil: birleştirici ve merge-gate bunu onay sayamaz
ON_KAPI_TEMIZ_CIKIS = 3
# PR'a, kimliğe ya da sunucuya bağlı kurallar: ön kapıda ÖLÇÜLMEZ, geçmiş sayılmaz.
ON_KAPI_DISI = ("HEDEF-DAL", "TASLAK", "BAYAT-CALISMA", "BASLIK", "DIS-DEPO", "YAZAR", "KARISIK-YAZAR", "DILIM",
                "DILIM-ETIKET", "ONAY-KURALI", "IZIN-LISTESI")
_GIT_DIFF = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--submodule=short",
             "--ignore-submodules=none", "-M")
_DURUM_HARFI = {"A": "added", "M": "modified", "D": "removed", "R": "renamed", "C": "copied", "T": "changed"}


def _git(kok: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    s = subprocess.run(
        [_calistirilabilir("git", kok), "--no-replace-objects", "--literal-pathspecs", "-C", str(kok),
         "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", *args],
        capture_output=True, timeout=120, env=env, stdin=subprocess.DEVNULL,
    )
    if s.returncode != 0:
        komut = next(a for a in args if not a.startswith("-"))
        raise OkumaHatasi(f"git {komut} başarısız")
    return s.stdout.decode("utf-8", errors="surrogateescape")


def _dal_dosyalari(kok: Path, taban: str, bas: str) -> list[Dosya]:
    """`taban..bas` farkını PR dosya listesiyle aynı biçime çevirir (yalnız commit'lenmiş içerik)."""
    sayilar: dict[str, tuple[int, int]] = {}
    parcalar = iter(_git(kok, *_GIT_DIFF, "--numstat", "-z", taban, bas, "--").split("\0"))
    for parca in parcalar:
        if not parca:
            continue
        eklenen, silinen, ad = parca.split("\t", 2)
        if not ad:  # yeniden adlandırma: eski ve yeni ad ayrı alanlarda
            next(parcalar)
            ad = next(parcalar)
        sayilar[ad] = (0, 0) if eklenen == "-" else (int(eklenen), int(silinen))  # "-": ikili dosya

    dosyalar: list[Dosya] = []
    parcalar = iter(_git(kok, *_GIT_DIFF, "--name-status", "-z", taban, bas, "--").split("\0"))
    for parca in parcalar:
        if not parca:
            continue
        durum = _DURUM_HARFI.get(parca[0])
        if durum is None:
            raise OkumaHatasi("git dosya durumu bilinmiyor")
        onceki = next(parcalar) if durum in ("renamed", "copied") else None
        ad = next(parcalar)
        yama = None
        if len(dosyalar) < _izin.DOSYA_SINIRI:  # sınırda kural zaten İNSAN üretir
            cikti = _git(kok, *_GIT_DIFF, "--unified=3", taban, bas, "--", *([onceki, ad] if onceki else [ad]))
            i = cikti.find("\n@@")
            yama = None if i < 0 else cikti[i + 1:].removesuffix("\n")
        eklenen, silinen = sayilar.get(ad, (0, 0))
        dosyalar.append(Dosya(ad, durum, eklenen, silinen, yama, onceki if durum == "renamed" else None))
    return dosyalar


def on_kapi(dal_yolu: str, ayar: dict) -> dict:
    """PR açılmadan dalın diff'ine dosya kuralları + dal adı. Sonuç RET | INSAN | ON-KAPI-TEMIZ; onay DEĞİL."""
    kok = Path(dal_yolu).resolve()
    ust = _git(kok, "rev-parse", "--show-toplevel").strip()
    if Path(ust).resolve() != kok:
        raise OkumaHatasi("--dal-yolu bir git çalışma ağacının kökü olmalı")
    if _git(kok, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none").strip():
        raise OkumaHatasi("çalışma ağacında commit'lenmemiş değişiklik var: ön kapı yalnız commit'lenmişi ölçer")
    ref = _git(kok, "symbolic-ref", "HEAD").strip()
    if not ref.startswith("refs/heads/"):
        raise OkumaHatasi("HEAD bir dalda değil")
    dal = ref.removeprefix("refs/heads/")
    bas = _git(kok, "rev-parse", "--verify", "HEAD^{commit}").strip()
    ana = _git(kok, "rev-parse", "--verify", f"refs/remotes/origin/{ayar['ana_dal']}^{{commit}}").strip()
    taban = _git(kok, "merge-base", ana, bas).strip()
    dosyalar = _dal_dosyalari(kok, taban, bas)
    if not dosyalar:
        raise OkumaHatasi("dalda ana dala göre commit yok")

    bulgular: list[Bulgu] = []

    def ekle(kod: str, agirlik: str, mesaj: str, dosya: str | None = None) -> None:
        bulgular.append(Bulgu(kod, agirlik, mesaj, dosya))

    if re.fullmatch(ayar["dal_deseni"], dal) is None:
        ekle("DAL-ADI", "RET", "ajan dalı dal_deseni'ne uymuyor")
    sayilan = _dosya_kurallari(dosyalar, [_yama_coz(d) for d in dosyalar], ayar, True, ekle)
    agirliklar = {b.agirlik for b in bulgular}
    sonuc = "RET" if "RET" in agirliklar else "INSAN" if "INSAN" in agirliklar else ON_KAPI_TEMIZ
    return _on_kapi_sonucu(sonuc, bulgular, sayilan, dal=dal, taban_sha=taban, bas_sha=bas)


def _on_kapi_sonucu(sonuc: str, bulgular: list[Bulgu], sayilan: int, **ek: str) -> dict:
    karar = asdict(Karar(sonuc, tuple(bulgular), None, sayilan, False))
    return {"on_kapi": True, "uyari": "ÖN KAPI: onay değildir; PR'a bağlı kurallar ölçülmedi", **karar, **ek,
            "denetlenmeyen": list(ON_KAPI_DISI)}


def _on_kapi_calistir(args: argparse.Namespace) -> dict:
    if not (args.yerel and args.ayar and not args.depo and args.pr is None and not args.plan):
        raise OkumaHatasi("kullanım: kapi.py --yerel --dal-yolu <worktree> --ayar <kapi.yaml>")
    metin = _oku_metin(Path(args.ayar))
    ayar, hatalar = ayar_yukle(metin) if metin is not None else (None, ["kapi.yaml okunamadı"])
    if ayar is None:
        return _on_kapi_sonucu("RET", [Bulgu("AYAR-HATASI", "RET", "; ".join(hatalar))], 0)
    return on_kapi(args.dal_yolu, ayar)


def _oku_metin(yol: Path) -> str | None:
    try:
        return yol.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None


def _calistir(args: argparse.Namespace, ortam: Any, al: Al | None) -> Karar:
    ayar_yolu = Path(args.ayar) if args.ayar else _KLASOR.parent / "kapi.yaml"
    metin = _oku_metin(ayar_yolu)
    ayar, hatalar = ayar_yukle(metin) if metin is not None else (None, ["kapi.yaml okunamadı"])
    if ayar is None:
        return Karar("RET", (Bulgu("AYAR-HATASI", "RET", "; ".join(hatalar)),), None, 0, False)

    olay_bas_sha = None
    if args.github:
        eksik = [a for a in ("GH_TOKEN", "PR_NUMARASI", "DEPO", "GITHUB_EVENT_PATH") if not ortam.get(a)]
        if eksik:
            raise OkumaHatasi("ortam değişkeni eksik: " + ", ".join(eksik))
        depo, numara = ortam["DEPO"], int(ortam["PR_NUMARASI"])
        try:
            olay = json.loads(Path(ortam["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise OkumaHatasi("olay dosyası okunamadı") from None
        olay_pr = _alan(olay, "pull_request", dict)
        if _alan(olay_pr, "number", int) != numara:
            raise OkumaHatasi("olay dosyası başka bir PR'a ait")
        olay_bas_sha = _sha_alani(_alan(olay_pr, "head", dict), "sha")
        if al is None:
            token = ortam["GH_TOKEN"]

            def al(yol: str) -> tuple[int, Any]:
                return _onay.github_json_al(yol, token)
    else:
        if not args.depo or args.pr is None:
            raise OkumaHatasi("--yerel için --depo ve --pr gerekli")
        depo, numara = args.depo, args.pr
        al = al or _yerel_okuyucu(depo)

    plan_yolu = Path(args.plan) if args.plan else _KLASOR.parent.parent / ayar["plan_dosyasi"]
    g = girdi_oku(al, depo, numara, ayar["ana_dal"], olay_bas_sha=olay_bas_sha, modlar=ayar["seviye"] == "S2")
    return degerlendir(g.pr, g.dosyalar, g.commitler, g.incelemeler, g.yorumlar, g.onay_kurali, ayar,
                       _oku_metin(plan_yolu))


def main(argv: list[str] | None = None, ortam: Any = None, al: Al | None = None) -> int:
    ortam = os.environ if ortam is None else ortam
    ap = argparse.ArgumentParser(prog="kapi.py")
    kip = ap.add_mutually_exclusive_group(required=True)
    kip.add_argument("--github", action="store_true")
    kip.add_argument("--yerel", action="store_true")
    kip.add_argument("--surum", action="store_true")
    ap.add_argument("--depo")
    ap.add_argument("--pr", type=int)
    ap.add_argument("--ayar")
    ap.add_argument("--plan")
    ap.add_argument("--dal-yolu", help="yalnız --yerel: PR'sız ön kapı")
    args = ap.parse_args(argv)
    for akis in (sys.stdout, sys.stderr):
        if hasattr(akis, "reconfigure"):
            akis.reconfigure(encoding="utf-8", errors="backslashreplace")

    if args.surum:
        print(f"kapi.py {SURUM}")
        for ad in KOPYALANAN:
            print(f"{hashlib.sha256((_KLASOR / ad).read_bytes()).hexdigest()}  {ad}")
        return 0
    if args.github:
        # G-17: bundan sonraki `::...::` dizileri workflow komutu olarak işlenmez.
        print(f"::stop-commands::{secrets.token_hex(16)}", flush=True)
    try:
        if args.dal_yolu is not None:
            veri = _on_kapi_calistir(args)
            print(json.dumps(veri, ensure_ascii=True, indent=2))
            return ON_KAPI_TEMIZ_CIKIS if veri["sonuc"] == ON_KAPI_TEMIZ else 1
        karar = _calistir(args, ortam, al)
        if args.github:
            _ozet_yaz(ortam, ozet_metni(karar))
            print(f"merge-gate: {karar.sonuc}")  # güvenilmeyen metin stdout'a basılmaz
            for (agirlik, kod), sayi in sorted(Counter((b.agirlik, b.kod) for b in karar.bulgular).items()):
                print(f"{agirlik} {kod} x{sayi}")
        else:
            print(json.dumps(asdict(karar), ensure_ascii=True, indent=2))
    except Exception as hata:  # fail-closed: beklenmeyen her hata 2; iz dökümü (güvenilmeyen metin) basılmaz
        ayrinti = str(hata) if isinstance(hata, OkumaHatasi) else type(hata).__name__
        print(f"IC-HATA: {_kacis(ayrinti)}")
        if args.github:
            _ozet_yaz(ortam, f"{_ozet_satiri('RET')}\n\nIC-HATA: kapı karar veremedi (çıkış 2).\n")
        return 2
    return 0 if karar.sonuc == "TAMAM" else 1


if __name__ == "__main__":
    sys.exit(main())
