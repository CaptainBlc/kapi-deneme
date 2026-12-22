<!-- Başlık: tip(kapsam): Türkçe açıklama  — ör. feat(yukleme): PDF belge yükleme eklendi -->
<!-- Bu PR'ı SEN (insan) açtıysan alttaki "Dilim" ve "Ajan" satırlarını sil: "Ajan" satırı PR'ı ajan PR'ı yapar. -->
Dilim: D03
Ajan: holding-uretim

## Ne yapıldı
(plan dilimi ve 2-5 madde)

## Kanıt
(komut + çıktı özeti; her iddia için K seviyesi. Platform davranışı K2 ile "bitti" sayılmaz)

## Risk
- Dokunulan yollar:
- Dilim etiketi: (dusuk-risk / platform / hassas / yok)
- Kapı ön değerlendirmesi (kapi.py --yerel): TAMAM | İNSAN (neden) | RET (neden)

## İnceleme
- code-reviewer: Important: N · Minor: N — ne yapıldı
- verifier: testleri kendisi koştu mu, sonuç
- Beklenmedik keşifler:

## Onay (Batuhan için)
S1: "Files changed → Review changes → Approve". Kapı İNSAN dediyse onaydan sonra Checks → merge-gate → Re-run.
Yeni commit gelirse onay düşer, yeniden bakılır.

## Bu dilimde ne öğrenilir
(3-5 satır, sade dil, bir "kendin dene" komutu — tehlikesiz)

## Geri alma
`git revert <squash-commit-sha>` (Batuhan) — PR #N
