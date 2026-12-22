"""Yol adı tuzakları (Ö3; spec §8.1; GZ-20; SP-O7).

SAF STRING (stdlib `re` dışında içe aktarma yok; os.path/ntpath/pathlib KULLANILMAZ): Windows ve Linux'ta aynı sonuç
verir, `/` ve `\\` ayraçlarını eşit sayar. IO yok. Kapıda (D3a `kapi.py`) her tuzak → İNSAN; D3a.2 hook'unda → ENGEL.

`tuzak(yol) -> kod | None` (kod = ilk bulunan; sıra: DENETIM-KARAKTERI, GORUNMEZ, ADS, SON-NOKTA-BOSLUK,
AYRILMIS-AD, KISA-AD, HASSAS-AD-VARYANTI). `None` = temiz. Tam yazımla eşleşen hassas ad (`CLAUDE.md`) bu kodu
ALMAZ: o zaten HASSAS-YOL'dur ve başka kuralla İNSAN olur.
"""

from __future__ import annotations

import re

_SURUCU = re.compile(r"[A-Za-z]:")
_KISA = re.compile(r"~[0-9]")
_DENETIM = re.compile(r"[\x00-\x1f\x7f]")
# Microsoft "naming files" listesi: COM0-9, LPT0-9, üst simgeli COM/LPT¹²³ ve CONIN$/CONOUT$ (D-6)
_AYRILMIS = frozenset({
    "con", "prn", "aux", "nul", "conin$", "conout$",
    *(f"com{i}" for i in range(0, 10)), *(f"lpt{i}" for i in range(0, 10)),
    *(f"com{s}" for s in "\u00b9\u00b2\u00b3"), *(f"lpt{s}" for s in "\u00b9\u00b2\u00b3"),
})
# Ana spec §6.3 kural 22: yön (bidi) karakterleri + sıfır genişlikli karakterler (dosya adında U+FEFF de)
_GORUNMEZ = frozenset(
    chr(k) for k in (
        *range(0x202A, 0x202F), *range(0x2066, 0x206A), 0x200E, 0x200F, 0x061C,
        *range(0x200B, 0x200E), 0x2060, 0xFEFF,
    )
)
# Tam yazımlar (kanonik); casefold eşleşip tam yazım farklıysa HASSAS-AD-VARYANTI (Windows NTFS harf duyarsızdır)
_HASSAS = frozenset({"CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", ".mcp.json", "settings.json", "settings.local.json"})
_HASSAS_KATLI = frozenset(ad.casefold() for ad in _HASSAS)
_KLASOR = ".claude"  # klasör adı: Claude Code altındaki `.claude/` ayarları yükler; harf varyantı da tuzak (O-5)


def tuzak(yol: str, *, git_yolu: bool = False) -> str | None:
    """Yol adındaki Windows/Unicode tuzağının kodu; temizse None. Dize olmayan girdi TypeError (fail-closed).
    `git_yolu=True`: kapıya gelen git yolu; baştaki `X:` öneki de ADS sayılır (git yolunda sürücü öneki meşru değil)."""
    if not isinstance(yol, str):
        raise TypeError("yol dize olmalı")
    if _DENETIM.search(yol):
        return "DENETIM-KARAKTERI"
    if any(k in _GORUNMEZ for k in yol):
        return "GORUNMEZ"
    govde = yol[2:] if _SURUCU.match(yol) and not git_yolu else yol  # yalnız BAŞTAKİ `X:` sürücü önekidir
    if ":" in govde:
        return "ADS"  # alternatif veri akışı: `CLAUDE.md::$DATA`
    parcalar = govde.replace("\\", "/").split("/")
    if any(p.endswith((".", " ")) for p in parcalar):
        return "SON-NOKTA-BOSLUK"  # `.` ve `..` parçaları da buraya düşer
    if any(p.split(".", 1)[0].rstrip(" ").casefold() in _AYRILMIS for p in parcalar):
        return "AYRILMIS-AD"
    if any(_KISA.search(p) for p in parcalar):
        return "KISA-AD"  # 8.3 kısa ad: `GITHUB~1`
    if any(p.casefold() in _HASSAS_KATLI and p not in _HASSAS for p in parcalar):
        return "HASSAS-AD-VARYANTI"
    if any(p.casefold() == _KLASOR and p != _KLASOR for p in parcalar):
        return "HASSAS-AD-VARYANTI"
    return None
