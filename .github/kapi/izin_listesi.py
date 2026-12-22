"""S2 izin listesi: plan ayrıştırıcı, etiket farkı, glob çevirisi (Ö4a; spec §5.4, §8.2; GZ-18, 19, 35).

Karar mantığı saf: dosya/ağ/ortam erişimi yok, yalnız standart kütüphane (tek istisna: `_yerel` kardeş modülü
`yol_adi.py`'yi KAYNAK dosyasından okuyup yükler). Glob çevirisi KENDİMİZİNDİR (harf duyarlı, `/` ayraçlı):
`fnmatch.fnmatch` Windows'ta harf duyarsızdır ve `os.path` platforma göre değişir; ikisi de kullanılmaz
(iki platformda aynı sonuç).
İzin listesi KARARI (`izin_kategorisi`, Ö4b) dosyanın sonundadır.

Plan biçimi (ürün `plan.md`):

    ### D07 — Kullanım kılavuzu [dusuk-risk]
    Dosyalar: docs/kilavuz.md, docs/gorsel/akis.png
    Bagimlilik: D05

Bozuk ya da belirsiz her şey FAIL-CLOSED: etiket hatası dilimi S2 dışı yapar; `Dosyalar:` hatası beyanı yok sayar
(dilim tek hatta, `dusuk-risk` olamaz); `Bagimlilik:` ya da `Dosyalar:` hatası (`Bagimlilik: yok` dahil) `beyan_hatasi`
işaretler: paralel başlatma kapanır VE `dusuk-risk` dilimin beyanı geçersiz sayılır (her değişim BEYAN-DISI).
"""

from __future__ import annotations

import importlib.util
import re
import sys
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

BILINEN_ETIKETLER = ("dusuk-risk", "platform", "hassas")
ETIKET_HATASI = "ETIKET-HATASI"

_BASLIK = re.compile(r"###[ \t]+(D[0-9]{2,3})[ \t]*[—–-][ \t]*(.*)")
_HERHANGI_BASLIK = re.compile(r"#{1,6}[ \t]")
_GIRINTILI_BASLIK = re.compile(r" {1,3}#{1,6}[ \t]")
_FENCE = re.compile(r"\s*(`{3,}|~{3,})")
_YORUM = re.compile(r"<!--|-->")
_KOD_ARALIGI = re.compile(r"`[^`]*`")
_GRUP = re.compile(r"\[[^\]]*\]")
_ETIKET = re.compile(r"[a-z-]+")
_KIMLIK = re.compile(r"D[0-9]{2,3}")
_ANAHTAR = re.compile(r"(Dosyalar|Bagimlilik):[ \t]*(.*)")
_YASAK_DESEN_KARAKTERI = frozenset("[]{}!\\:")


@dataclass(frozen=True)
class PlanDilimi:
    kimlik: str  # "D07"
    baslik: str  # etiket grupları çıkarılmış başlık metni
    etiketler: tuple[str, ...] = ()  # yalnız geçerli etiketler; hata varsa ()
    etiket_hatasi: str | None = None  # ETIKET_HATASI ya da None
    dosyalar: tuple[str, ...] | None = None  # None = beyan yok (ya da geçersiz)
    bagimlilik: tuple[str, ...] = ()
    beyan_hatasi: bool = False  # Dosyalar:/Bagimlilik: yinelenen ya da geçersiz
    gorunmez: bool = False  # başlık HTML yorumunun içinde: iptal edilmiş dilim, seçilmez

    @property
    def dusuk_risk(self) -> bool:
        """`dusuk-risk-dilim` adayı: geçerli etiketlerde `dusuk-risk` var; `platform`/`hassas` HER durumda kazanır."""
        return (
            not self.gorunmez and self.etiket_hatasi is None and "dusuk-risk" in self.etiketler
            and not {"platform", "hassas"} & set(self.etiketler)
        )


def _etiket_coz(ham: str) -> tuple[str, tuple[str, ...], str | None]:
    gruplar = _GRUP.findall(ham)
    kalan = _GRUP.sub("", ham)
    baslik = re.sub(r"\s+", " ", kalan).strip()
    if len(gruplar) > 1 or "[" in kalan or "]" in kalan:
        return baslik, (), ETIKET_HATASI
    if not gruplar or not gruplar[0][1:-1].strip():
        return baslik, (), None  # etiketsiz ya da boş `[]`
    parcalar = [p.strip() for p in gruplar[0][1:-1].split(",")]
    gecersiz = any(not _ETIKET.fullmatch(p) or p not in BILINEN_ETIKETLER for p in parcalar)
    if gecersiz or len(set(parcalar)) != len(parcalar):
        return baslik, (), ETIKET_HATASI
    return baslik, tuple(parcalar), None


def _beyan_coz(satirlar: list[str]) -> tuple[tuple[str, ...] | None, tuple[str, ...], bool]:
    bulunan: dict[str, list[str]] = {"Dosyalar": [], "Bagimlilik": []}
    for satir in satirlar:
        m = _ANAHTAR.fullmatch(satir)
        if m:
            bulunan[m.group(1)].append(m.group(2).strip())
    hata = len(bulunan["Dosyalar"]) > 1 or len(bulunan["Bagimlilik"]) > 1
    dosyalar: tuple[str, ...] | None = None
    if len(bulunan["Dosyalar"]) == 1 and bulunan["Dosyalar"][0]:
        parcalar = [p.strip() for p in bulunan["Dosyalar"][0].split(",")]
        if all(desen_gecerli_mi(p) for p in parcalar):
            dosyalar = tuple(parcalar)
        else:
            hata = True
    bagimlilik: tuple[str, ...] = ()
    if len(bulunan["Bagimlilik"]) == 1 and bulunan["Bagimlilik"][0]:
        parcalar = [p.strip() for p in bulunan["Bagimlilik"][0].split(",")]
        if all(_KIMLIK.fullmatch(p) for p in parcalar):
            bagimlilik = tuple(dict.fromkeys(parcalar))
        else:
            hata = True
    return dosyalar, bagimlilik, hata


def plan_ayristir(metin: str) -> tuple[PlanDilimi, ...]:
    """`### Dnn — başlık [etiketler]` dilimlerini sırayla verir. Kod bloğu (```) içi satırlar yok sayılır; her başlık
    (herhangi bir seviye) dilimi bitirir. Yinelenen dilim kimliği → ikisi de etiket+beyan hatalı (fail-closed)."""
    girdiler: list[tuple[str, str, list[str]]] = []
    mevcut: list[str] | None = None
    fence: str | None = None  # açık kod bloğunun açılış dizisi; yalnız aynı tür ve en az aynı uzunluk kapatır
    yorum = False  # HTML yorumu içinde miyiz (Markdown görüntüsünde GÖRÜNMEZ)
    supheli: set[int] = set()  # E10: görüntüyle metnin ayrıştığı dilimler → beyan_hatasi
    gorunmezler: set[int] = set()
    for satir in metin.split("\n"):
        satir = satir.rstrip("\r")
        m = _FENCE.match(satir)
        if fence is not None:
            if m and m.group(1).startswith(fence) and not satir[m.end():].strip():
                fence = None
            continue
        if m and not yorum:
            fence = m.group(1)
            continue
        bas_yorumda = yorum
        acik_metin = satir if yorum else _KOD_ARALIGI.sub("", satir)  # `<!--` kod aralığında yorum açmaz
        gizli = yorum or "<!--" in acik_metin
        for isaret in _YORUM.findall(acik_metin):
            yorum = isaret == "<!--"
        m = _BASLIK.fullmatch(satir)
        if m:
            mevcut = []
            girdiler.append((m.group(1), m.group(2), mevcut))
            if bas_yorumda:
                gorunmezler.add(len(girdiler) - 1)
        elif _HERHANGI_BASLIK.match(satir):
            mevcut = None
        elif _GIRINTILI_BASLIK.match(satir):
            if mevcut is not None:
                supheli.add(len(girdiler) - 1)
            mevcut = None
        elif mevcut is not None:
            mevcut.append(satir)
        if gizli and mevcut is not None:
            supheli.add(len(girdiler) - 1)
    sayim: dict[str, int] = {}
    for kimlik, _, _ in girdiler:
        sayim[kimlik] = sayim.get(kimlik, 0) + 1
    dilimler = []
    for sira, (kimlik, ham, satirlar) in enumerate(girdiler):
        baslik, etiketler, hata = _etiket_coz(ham)
        dosyalar, bagimlilik, beyan_hatasi = _beyan_coz(satirlar)
        dilim = PlanDilimi(kimlik, baslik, etiketler, hata, dosyalar, bagimlilik, beyan_hatasi)
        if sira in gorunmezler:
            dilim = replace(dilim, gorunmez=True)
        if sira in supheli:
            dilim = replace(dilim, dosyalar=None, beyan_hatasi=True)
        if sayim[kimlik] > 1:
            dilim = replace(dilim, etiketler=(), etiket_hatasi=ETIKET_HATASI, dosyalar=None, beyan_hatasi=True)
        dilimler.append(dilim)
    return tuple(dilimler)


def etiket_farki(eski_plan_metni: str, yeni_plan_metni: str) -> tuple[str, ...]:
    """Plan PR'ının etiket farkı: `("D07:+dusuk-risk",)`. Kaldırma `-`, bozuk etiket görünür `ETIKET-HATASI` olarak.
    Yeni dilimin bütün etiketleri eklenmiş, silinen dilim fark üretmez. Sıralı ve belirlenimli."""
    def etkin(metin: str) -> dict[str, frozenset[str]]:
        return {
            d.kimlik: frozenset({ETIKET_HATASI}) if d.etiket_hatasi else frozenset(d.etiketler)
            for d in plan_ayristir(metin)
        }

    eski, yeni = etkin(eski_plan_metni), etkin(yeni_plan_metni)
    fark: list[str] = []
    for kimlik, etiketler in yeni.items():
        onceki = eski.get(kimlik, frozenset())
        fark += [f"{kimlik}:+{t}" for t in etiketler - onceki]
        fark += [f"{kimlik}:-{t}" for t in onceki - etiketler]
    return tuple(sorted(fark))


def beyan_farki(eski_plan_metni: str, yeni_plan_metni: str) -> tuple[str, ...]:
    """`dusuk-risk` dilimin YETKİ kümesindeki değişiklik: `("D07:Dosyalar~", "D07:Bagimlilik~")`. Etiket değişmese de
    `Dosyalar:` genişlerse (`docs/a.md` → `src/**`) yetki genişler (GZ-19, O-6). Yeni `dusuk-risk` olan ya da yeni
    eklenen dilimin beyanı boş kümeden karşılaştırılır (etiketle birlikte yetki kazanır). Bozuk yeni beyan:
    `D07:BEYAN-HATASI`.
    Yetki kaybı (etiket kalktı) burada değil, `etiket_farki`nda görünür."""
    eski = {d.kimlik: d for d in plan_ayristir(eski_plan_metni)}
    fark: list[str] = []
    for d in plan_ayristir(yeni_plan_metni):
        if not d.dusuk_risk:
            continue
        if d.beyan_hatasi:
            fark.append(f"{d.kimlik}:BEYAN-HATASI")
            continue
        e = eski.get(d.kimlik)
        e = e if e is not None and e.dusuk_risk and not e.beyan_hatasi else None
        if frozenset(d.dosyalar or ()) != frozenset(e.dosyalar or () if e else ()):
            fark.append(f"{d.kimlik}:Dosyalar~")
        if frozenset(d.bagimlilik) != frozenset(e.bagimlilik if e else ()):
            fark.append(f"{d.kimlik}:Bagimlilik~")
    return tuple(sorted(fark))


def plan_farki(eski_plan_metni: str, yeni_plan_metni: str) -> tuple[str, ...]:
    """Plan PR'ının kuyruk satırı: etiket farkı + beyan farkı (sıralı, belirlenimli)."""
    return tuple(sorted(etiket_farki(eski_plan_metni, yeni_plan_metni) + beyan_farki(eski_plan_metni, yeni_plan_metni)))


# --- glob çevirisi (harf duyarlı, `/` ayraçlı) ----------------------------------------------


def desen_gecerli_mi(desen: str) -> bool:
    """Beyan edilebilir desen: göreli, `/` ayraçlı, boş/`.`/`..` parçası yok; `[ ] { } ! \\ :` ve denetim karakteri yok
    (karakter sınıfı/süslü genişleme/ADS yok: desteklenmeyen sözdizimi sessizce yanlış anlaşılmasın)."""
    if not isinstance(desen, str) or not desen or len(desen) > 200:
        return False
    if any(ord(c) < 32 or ord(c) == 127 or c in _YASAK_DESEN_KARAKTERI for c in desen):
        return False
    return all(p and p not in (".", "..") and p == p.strip() for p in desen.split("/"))


def _segmentler(desen: str) -> tuple[str, ...]:
    """`**` bir BÜTÜN parça ise "sıfır ya da daha çok klasör" demektir; parça içindeki `**` tek `*` olur. Sondaki `**`
    "en az bir parça" demektir (`a/**` = `a/` altındaki her şey, `a`nın kendisi değil): arkasına `?*` eklenir."""
    parcalar = [p if p == "**" else re.sub(r"\*{2,}", "*", p) for p in desen.split("/")]
    if parcalar[-1] == "**":
        parcalar.append("?*")
    return tuple(parcalar)


@lru_cache(maxsize=1024)
def glob_regex(desen: str) -> re.Pattern[str]:
    parcalar = _segmentler(desen)
    cikti = []
    for i, p in enumerate(parcalar):
        son = i == len(parcalar) - 1
        if p == "**":
            cikti.append("(?:[^/]+/)*")
        else:
            govde = "".join("[^/]*" if c == "*" else "[^/]" if c == "?" else re.escape(c) for c in p)
            cikti.append(govde if son else govde + "/")
    return re.compile("".join(cikti))


def kapsiyor(desen: str, yol: str) -> bool:
    """`yol` (git biçimi `/` ya da Windows `\\` ayraçlı) desene uyuyor mu. Boş yol/parça geçersizdir: False."""
    yol = yol.replace("\\", "/")
    if not yol or not all(yol.split("/")):
        return False
    return glob_regex(desen).fullmatch(yol) is not None


def _kesisim(p: tuple[str, ...], q: tuple[str, ...], yildiz: str, uyum: Callable[[str, str], bool]) -> bool:
    """İki yıldızlı dizi (karakter ya da parça düzeyinde) ortak bir dizi üretebilir mi? Tam (DP), sağlam."""
    n, m = len(p), len(q)

    @lru_cache(maxsize=None)
    def f(i: int, j: int) -> bool:
        if i == n and j == m:
            return True
        if i < n and p[i] == yildiz:
            return f(i + 1, j) or (j < m and f(i, j + 1))
        if j < m and q[j] == yildiz:
            return f(i, j + 1) or (i < n and f(i + 1, j))
        return i < n and j < m and uyum(p[i], q[j]) and f(i + 1, j + 1)

    return f(0, 0)


@lru_cache(maxsize=4096)
def _parca_kesisir(a: str, b: str) -> bool:
    return _kesisim(tuple(a), tuple(b), "*", lambda c, d: c == "?" or d == "?" or c == d)


def kesisir(a: str, b: str, *, harf_duyarsiz: bool = False) -> bool:
    """İki desenin ortak bir yolu olabilir mi? Spec kuralı ("bir desen ötekinin yolunu kapsıyorsa ayrık değil") bunun
    alt kümesidir; `a/*/x.md` ile `a/b/*.md` (ortak `a/b/x.md`) gibi kesişimleri de yakalar."""
    if harf_duyarsiz:
        a, b = a.casefold(), b.casefold()
    return _kesisim(_segmentler(a), _segmentler(b), "**", _parca_kesisir)


def ayrik_mi(kume_a: tuple[str, ...], kume_b: tuple[str, ...]) -> bool:
    """İki desen kümesi ayrık mı (hiçbir çift kesişmiyor). Harf DUYARSIZ (NTFS'te `docs/A.md` ile `docs/a.md` aynı
    dosyadır): muhafazakâr taraf, paralel başlatmayı yalnız kapatır (D-12)."""
    return not any(kesisir(a, b, harf_duyarsiz=True) for a in kume_a for b in kume_b)


# Paylaşılan dosyalar (spec §5.4 c; GZ-35): iki hat da bunlara dokunmamalı. `**/` kökte de eşleşir.
_PAYLASILAN_ADLAR = (
    "CHANGELOG*", "plan*.md", "package.json", "package-lock.json", "npm-shrinkwrap.json", "yarn.lock",
    "pnpm-lock.yaml", "*.lock", "requirements*.txt", "pyproject.toml", "Pipfile", "setup.py", "setup.cfg",
    "Cargo.toml", "go.mod", "go.sum", "Gemfile", "composer.json", "pubspec.yaml", "build.gradle*",
    "settings.gradle*", "gradle.properties", "libs.versions.toml", "app.json", "Podfile", "*.snap",
)
PAYLASILAN_DESENLER = (*("**/" + ad for ad in _PAYLASILAN_ADLAR), "**/__snapshots__/**")


def paylasilana_dokunuyor(desenler: tuple[str, ...]) -> bool:
    """Beyan edilen desenlerden biri paylaşılan dosyayla kesişebilir mi (harf duyarsız). Jokerli geniş beyanlar
    (`src/**`) paylaşılan dosyalarla kesişebileceği için paralel başlatmayı kapatır (muhafazakâr)."""
    return any(kesisir(d, p, harf_duyarsiz=True) for d in desenler for p in PAYLASILAN_DESENLER)


# --- Ö4b: izin listesi kararı (spec §8.2; GZ-13…17, 19) -------------------------------------


def _yerel(ad: str) -> Any:
    """Kardeş modülü (kapi/<ad>.py) KAYNAK dosyasından yükler; sys.path'e klasör eklenmez (B-1, `_yerel` kalıbı)."""
    modul_adi = "araclar.kapi." + ad
    modul = sys.modules.get(modul_adi)
    if modul is not None:
        return modul
    yol = Path(__file__).resolve().parent / (ad + ".py")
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


# Neden kodları spec §8.2 tablo sırasıyla (çıktı bu sırada, yinelensiz). Spec'te OLMAYAN üç kod: KATEGORI-YOK (hiçbir
# kategori adayı yok; boş liste "izin listesi boş"la karışmasın), YAMA-OKUNAMADI (O-4: yama/sayı/3000 dosya sınırı),
# KILITLI-YOL (O-5: kilitli yol izin listesinde de dışlanır).
NEDEN_SIRASI = (
    "ESKI-AD-DISARIDA", "IZIN-DISI-SILME", "TEST-SATIRI-DEGISTI", "SKIP-DESENI", "TEST-KOKU-DISI", "TEST-ALTYAPI",
    "MOD-OKUNAMADI", "MOD", "DOCS-UZANTI", "DOCS-YAYIN", "ETIKET-HATASI", "BEYAN-DISI", "YOL-TUZAGI", "KATEGORI-YOK",
    "YAMA-OKUNAMADI", "KILITLI-YOL", "HASSAS-YOL",
)
DOSYA_SINIRI = 3000  # GitHub PR dosya listesi kesme sınırı: ulaşıldıysa liste eksik olabilir (O-4)
# Ana spec §6.5 mevcutlar + spec §8.2 genişletmesi + O-2 (harf duyarsız aranır). Statik regex atlatılabilir; asıl
# savunma D3a'daki "test kimlikleri azalmadı" CI kuralıdır (spec §18).
VARSAYILAN_SKIP_DESENLERI = (
    r"pytest\.mark\.skip", r"pytest\.skip\(", r"xfail", r"unittest\.skip", r"\.skip\(", r"\bxit\(", r"\.only\(",
    r"importorskip", r"xdescribe\(", r"xtest\(", r"\.todo\(", r"\.fixme\(", r"expectedFailure",
    r"__test__\s*=\s*False",
    r"SkipTest", r"\.skip\.", r"\bx(?:it|test|describe)\.each", r"@skip\(", r"pytest\.exit", r"\bsys\.exit",
    r"\bos\._exit", r"process\.exit", r"collect_ignore",
)
# Test TANIM dosyaları (dosya adı globu; SP-O6). Not: ana spec §6.3 `test_tanim_desenleri` satır regex'idir, bu alan
# dosya adı globudur: D3a `kapi.yaml` yükleyicisi iki anahtarı ayrı adlandırmalı.
VARSAYILAN_TEST_TANIM_DESENLERI = (
    "**/test_*.py", "**/*_test.py", "**/*.test.js", "**/*.test.ts", "**/*.spec.js", "**/*.spec.ts",
)
_JS_UZANTI = ("js", "jsx", "ts", "tsx", "mjs", "cjs")
# O-3: kodda sabit TABAN; `kapi.yaml` yalnız genişletebilir. TANIM: test-ekleme kapsamı (harf duyarlı); İLGİLİ: değişim
# denetimi (harf duyarsız, daha geniş: anlık görüntü ve `__tests__` klasörü de).
TABAN_TANIM = (
    "**/test_*.py", "**/*_test.py", "**/tests.py",
    *(f"**/*.{tur}.{e}" for tur in ("test", "spec") for e in _JS_UZANTI),
)
_TABAN_ILGILI = (*TABAN_TANIM, "**/__tests__/**", "**/__snapshots__/**", "**/*.snap")
VARSAYILAN_DOCS_UZANTILARI = (".md", ".png", ".jpg")  # `.svg` bilerek YOK (betik taşıyabilir; yalnız açık kararla)
_DOCS_ASLA = frozenset({".py", ".js", ".ts", ".mjs", ".cjs", ".toml", ".yml", ".yaml", ".json", ".html", ".sh", ".ps1",
                        ".bat", ".cmd"})
# Test ayarı/altyapısı (her yerde, her kategoride İNSAN): `addopts = --ignore=tests` tek satırla bütün testleri kapatır.
_ALTYAPI_ADLARI = frozenset({"pytest.ini", "setup.cfg", "tox.ini", "pyproject.toml", "package.json"})
# E19: jest/vitest kurulum dosyaları, `setupTests.*`, mocha/karma/babel ayarı (global mock testleri boşa çıkarabilir)
_ALTYAPI_AD = re.compile(
    r"conftest.*|.+\.config\.[a-z0-9]+|(?:jest|vitest)\.config(?:\..*)?|(?:jest|vitest)\.setup(?:\..*)?"
    r"|setuptests(?:\..*)?|\.mocharc.*|karma\.conf\.[a-z0-9]+|\.babelrc.*|tsconfig.*\.json|vitest\.workspace(?:\..*)?"
)
# Ana spec §6.5 `kilitli_yollar` (rev. 3): izin listesi bunları KENDİSİ dışlar; D3a kilitli kuralına ek katman (O-5)
KILITLI_TABAN = (
    ".github/**", "**/.claude/**", "**/CLAUDE.md", "**/CLAUDE.local.md", "**/AGENTS.md", "**/.mcp.json",
    "**/CODEOWNERS", "**/.gitattributes", ".gitmodules", ".betterleaks.toml", ".gitleaks.toml",
    ".pre-commit-config.yaml", ".vscode/**", ".devcontainer/**", ".idea/**", "**/.npmrc", "**/sitecustomize.py",
    "**/usercustomize.py", "**/*.pth", "**/.envrc", "**/GEMINI.md", "**/.cursorrules", "**/.windsurfrules",
)
# E17 (güvenlik Y-1): HASSAS yollar (plan/spec/intent: etiketin ve yetkinin kaynağı) izin listesinde de dışlanır; kodda
# sabit TABAN, `IzinAyari.hassas_desenler` yalnız genişletir (portföy `plan` yolu, ör. `docs/plan.md`, D3a'dan gelir).
# Ana spec `hassas_yollar` desenleri köke bağlıydı (`plan*.md`): burada `**/` önekli, harf duyarsız eşleşir.
HASSAS_TABAN = ("**/plan*.md", "**/spec*.md", "**/intent/**")
_NORMAL_MOD = "100644"


@dataclass(frozen=True)
class Degisim:
    """Bir PR dosya değişimi. Ekleme: eski None; silme: yeni None. Modlar BAŞ AĞAÇTAN gelir (PR dosya API'sinden değil);
    `mod_okundu=False` baş ağaç yanıtı kesilmiş (`truncated`) ya da okunamamış demektir (SP-D5).
    `yama_okundu` varsayılanı FALSE'tur (fail-closed, O-4): D3a yamayı gerçekten okuduysa True verir; API `patch`
    vermediyse (büyük/ikili diff) False kalır. `eklenen_sayi`/`silinen_sayi` API'nin `additions`/`deletions`
    değerleridir; yamayla tutarsızsa karar verilmez."""

    eski_ad: str | None
    yeni_ad: str | None
    eski_mod: str | None
    yeni_mod: str | None
    eklenen: tuple[str, ...]
    silinen: tuple[str, ...]
    mod_okundu: bool = True
    yama_okundu: bool = False
    eklenen_sayi: int | None = None
    silinen_sayi: int | None = None


def _dizi_gerekli(alan: str, deger: object) -> tuple[str, ...]:
    if not isinstance(deger, tuple) or not all(isinstance(x, str) for x in deger):
        raise ValueError(f"{alan}: dize demeti (tuple) olmalı")
    return deger


@dataclass(frozen=True)
class IzinAyari:
    """`kapi.yaml` izin ayarı. Geçersiz desen ValueError (O-2: geçersiz `yayin_yollari` deseni hiçbir şeyle eşleşmeyip
    ret listesini boşaltıyordu, yani fail-open)."""

    docs_desenleri: tuple[str, ...]
    docs_uzantilari: tuple[str, ...]
    test_kokleri: tuple[str, ...]  # boş = test-ekleme kapalı
    yayin_yollari: tuple[str, ...] | None  # None = beyan yok: docs kapalı; () = "yayın yolu yok" beyanı
    skip_desenleri: tuple[str, ...]  # regex (geçersiz regex çalışma anında SKIP-DESENI: fail-closed)
    test_tanim_desenleri: tuple[str, ...]  # dosya adı globu; TABAN_TANIM'a EK
    kilitli_desenler: tuple[str, ...] = ()  # KILITLI_TABAN'a EK
    hassas_desenler: tuple[str, ...] = ()  # HASSAS_TABAN'a EK (E17; portföydeki ürün `plan` yolu dahil)

    def __post_init__(self) -> None:
        for alan in ("docs_desenleri", "test_kokleri", "test_tanim_desenleri", "kilitli_desenler", "hassas_desenler"):
            if not all(desen_gecerli_mi(d) for d in _dizi_gerekli(alan, getattr(self, alan))):
                raise ValueError(f"{alan}: geçersiz desen (göreli, `/` ayraçlı, `[]{{}}!\\:` yok)")
        if self.yayin_yollari is not None and not all(
            desen_gecerli_mi(d) for d in _dizi_gerekli("yayin_yollari", self.yayin_yollari)
        ):
            raise ValueError("yayin_yollari: geçersiz desen")
        _dizi_gerekli("skip_desenleri", self.skip_desenleri)
        if not all(re.fullmatch(r"\.[A-Za-z0-9]+", u) for u in _dizi_gerekli("docs_uzantilari", self.docs_uzantilari)):
            raise ValueError("docs_uzantilari: `.md` biçiminde olmalı")


@lru_cache(maxsize=256)
def _skip_regex(desen: str) -> re.Pattern[str] | None:
    try:
        return re.compile(desen, re.IGNORECASE)
    except re.error:
        return None


def _n(yol: str) -> str:
    return yol.replace("\\", "/")


def _adlar(d: Degisim) -> tuple[str, ...]:
    return tuple(_n(a) for a in (d.eski_ad, d.yeni_ad) if a is not None)


def _eslesir(desenler: tuple[str, ...], yol: str, *, harf_duyarsiz: bool = False) -> bool:
    if harf_duyarsiz:
        return any(kapsiyor(p.casefold(), yol.casefold()) for p in desenler)
    return any(kapsiyor(p, yol) for p in desenler)


def _altyapi_adi(yol: str) -> bool:
    ad = yol.rsplit("/", 1)[-1].casefold()
    if "__mocks__" in yol.casefold().split("/")[:-1]:  # jest otomatik mock
        return True
    return ad in _ALTYAPI_ADLARI or _ALTYAPI_AD.fullmatch(ad) is not None


def _tanim(ayar: IzinAyari, yol: str) -> bool:
    """test-ekleme kapsamındaki test TANIM dosyası (harf duyarlı: `Test_A.py` tanım sayılmaz → İNSAN)."""
    return _eslesir((*TABAN_TANIM, *ayar.test_tanim_desenleri), yol)


def _kokte(ayar: IzinAyari, yol: str) -> bool:
    return _eslesir(ayar.test_kokleri, yol)


def _test_ilgili(ayar: IzinAyari, yol: str) -> bool:
    """Değişimi denetlenecek test benzeri dosya (harf duyarsız, geniş)."""
    return _altyapi_adi(yol) or _eslesir(
        (*_TABAN_ILGILI, *ayar.test_tanim_desenleri, *ayar.test_kokleri), yol, harf_duyarsiz=True
    )


def _sayi_tutarsiz(sayi: object, satirlar: tuple[str, ...]) -> bool:
    return sayi is not None and (type(sayi) is not int or sayi < 0 or sayi != len(satirlar))


def _genel_nedenler(d: Degisim, ayar: IzinAyari) -> set[str]:
    """Kategoriden bağımsız (üç kategoride de geçerli) nedenler."""
    nedenler: set[str] = set()
    yol_adi = _yerel("yol_adi")
    adlar = _adlar(d)
    for ad in (d.eski_ad, d.yeni_ad):
        if ad is not None and yol_adi.tuzak(ad, git_yolu=True) is not None:
            nedenler.add("YOL-TUZAGI")
    if any(_eslesir((*KILITLI_TABAN, *ayar.kilitli_desenler), ad, harf_duyarsiz=True) for ad in adlar):
        nedenler.add("KILITLI-YOL")
    if any(_eslesir((*HASSAS_TABAN, *ayar.hassas_desenler), ad, harf_duyarsiz=True) for ad in adlar):
        nedenler.add("HASSAS-YOL")
    if not d.mod_okundu:
        nedenler.add("MOD-OKUNAMADI")
    else:
        for ad, mod in ((d.eski_ad, d.eski_mod), (d.yeni_ad, d.yeni_mod)):
            if ad is None:
                continue
            if mod is None:
                nedenler.add("MOD-OKUNAMADI")
            elif mod != _NORMAL_MOD:
                nedenler.add("MOD")
    if not d.yama_okundu or _sayi_tutarsiz(d.eklenen_sayi, d.eklenen) or _sayi_tutarsiz(d.silinen_sayi, d.silinen):
        nedenler.add("YAMA-OKUNAMADI")
    test_ilgili = False
    for ad in adlar:
        if _altyapi_adi(ad) or (_kokte(ayar, ad) and not _tanim(ayar, ad)):
            nedenler.add("TEST-ALTYAPI")
        test_ilgili = test_ilgili or _test_ilgili(ayar, ad)
    silinen_var = bool(d.silinen) or (type(d.silinen_sayi) is int and d.silinen_sayi > 0)
    # O-1 (vekil kararı, sıkı): var olan test dosyasında (eski ad dolu) HERHANGİ bir değişim İNSAN; yalnız YENİ dosya
    if test_ilgili and (d.eski_ad is not None or silinen_var):
        nedenler.add("TEST-SATIRI-DEGISTI")
    for desen in ayar.skip_desenleri:
        rx = _skip_regex(desen)
        if rx is None or any(rx.search(satir) for satir in d.eklenen):
            nedenler.add("SKIP-DESENI")
    return nedenler


def _kategori_nedenleri(
    degisimler: tuple[Degisim, ...], durum: Callable[[str], tuple[bool, tuple[str, ...]]]
) -> set[str]:
    """`durum(yol) -> (içinde, kodlar)`; kod yoksa ve içinde değilse yol kategorinin DIŞINDADIR: eski/yeni ad birlikte
    değerlendirilir (T-OZ05): eski ad dışarıda → ESKI-AD-DISARIDA; içerideki dosya dışarı taşındı ya da dışarıdaki dosya
    silindi → IZIN-DISI-SILME."""
    nedenler: set[str] = set()
    for d in degisimler:
        sonuc = {a: durum(_n(a)) for a in (d.eski_ad, d.yeni_ad) if a is not None}
        for _, kodlar in sonuc.values():
            nedenler.update(kodlar)
        dis = {a for a, (icinde, kodlar) in sonuc.items() if not icinde and not kodlar}
        if d.yeni_ad is None:
            if d.eski_ad in dis:
                nedenler.add("IZIN-DISI-SILME")
        elif d.eski_ad is None or d.eski_ad == d.yeni_ad:
            if d.yeni_ad in dis:
                nedenler.add("ESKI-AD-DISARIDA")
        elif d.eski_ad in dis:
            nedenler.add("ESKI-AD-DISARIDA")
        elif d.yeni_ad in dis:
            nedenler.add("IZIN-DISI-SILME")
    return nedenler


def _docs(degisimler: tuple[Degisim, ...], ayar: IzinAyari) -> set[str] | None:
    """None = aday değil (hiçbir ad docs desenlerinde değil)."""
    if not any(_eslesir(ayar.docs_desenleri, a) for d in degisimler for a in _adlar(d)):
        return None
    izinli = {u.casefold() for u in ayar.docs_uzantilari} - _DOCS_ASLA

    def durum(yol: str) -> tuple[bool, tuple[str, ...]]:
        if not _eslesir(ayar.docs_desenleri, yol):
            return False, ()
        ad = yol.rsplit("/", 1)[-1]
        nokta = ad.rfind(".")
        kodlar = []
        if nokta <= 0 or ad[nokta:].casefold() not in izinli:
            kodlar.append("DOCS-UZANTI")
        if ayar.yayin_yollari is None or _eslesir(ayar.yayin_yollari, yol, harf_duyarsiz=True):
            kodlar.append("DOCS-YAYIN")
        return True, tuple(kodlar)

    return _kategori_nedenleri(degisimler, durum)


def _test_ekleme(degisimler: tuple[Degisim, ...], ayar: IzinAyari) -> set[str] | None:
    if not any(_tanim(ayar, a) or _kokte(ayar, a) for d in degisimler for a in _adlar(d)):
        return None

    def durum(yol: str) -> tuple[bool, tuple[str, ...]]:
        tanim, kokte = _tanim(ayar, yol), _kokte(ayar, yol)
        if tanim and not kokte:
            return False, ("TEST-KOKU-DISI",)
        if kokte and not tanim:
            return False, ("TEST-ALTYAPI",)
        return kokte and tanim, ()

    return _kategori_nedenleri(degisimler, durum)


def _dilim(degisimler: tuple[Degisim, ...], dilim: PlanDilimi | None) -> set[str] | None:
    if dilim is None or not dilim.dusuk_risk:
        return None
    beyan = () if dilim.dosyalar is None or dilim.beyan_hatasi else dilim.dosyalar

    def durum(yol: str) -> tuple[bool, tuple[str, ...]]:
        return (True, ()) if any(kapsiyor(p, yol) for p in beyan) else (False, ("BEYAN-DISI",))

    return _kategori_nedenleri(degisimler, durum)


def izin_kategorisi(
    degisimler: tuple[Degisim, ...], dilim: PlanDilimi | None, ayar: IzinAyari
) -> tuple[str | None, tuple[str, ...]]:
    """S2 izin listesi kararı: `("docs" | "test-ekleme" | "dusuk-risk-dilim" | None, ret_nedenleri)`. Saf. Kategori
    yalnız kategoriden bağımsız hiçbir neden yokken VE kategorinin kendi nedeni yokken verilir; aksi `None` (İNSAN).
    Aday sırası: docs, test-ekleme, dusuk-risk-dilim (ilk temiz olan). Dosya listesi `DOSYA_SINIRI`'na ulaştıysa liste
    eksik olabilir: karar None (YAMA-OKUNAMADI)."""
    if not degisimler:
        return None, ("KATEGORI-YOK",)
    if len(degisimler) >= DOSYA_SINIRI:
        return None, ("YAMA-OKUNAMADI",)
    genel: set[str] = set()
    for d in degisimler:
        genel |= _genel_nedenler(d, ayar)
    if dilim is not None and dilim.etiket_hatasi is not None:
        genel.add("ETIKET-HATASI")
    adaylar = (
        ("docs", _docs(degisimler, ayar)),
        ("test-ekleme", _test_ekleme(degisimler, ayar)),
        ("dusuk-risk-dilim", _dilim(degisimler, dilim)),
    )
    nedenler = set(genel)
    secilen = None
    for kategori, neden in adaylar:
        if neden is None:
            continue
        if not neden and not genel and secilen is None:
            secilen = kategori
        nedenler |= neden
    if secilen is not None:
        return secilen, ()
    if not nedenler and all(n is None for _, n in adaylar):
        nedenler.add("KATEGORI-YOK")
    return None, tuple(n for n in NEDEN_SIRASI if n in nedenler)
