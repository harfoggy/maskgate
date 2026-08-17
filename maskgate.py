# -*- coding: utf-8 -*-
"""
REOTA — M1 Yerel Maskeleme Çekirdeği (maske_pipeline.py)
=========================================================
Amaç: Reçete fotoğrafındaki hasta kimlik bilgilerini (TC metni, ad-soyad,
doğum tarihi/yeri, TC içeren QR/karekod/barkod) ECZANE PC'SİNDE karartmak.
Maskeli görüntü sunucuya gider; kimlik verisi eczaneden ÇIKMAZ.

Tasarım ilkeleri (17 Tem kararları):
  * ÇAPA TABANLI, format-bağımsız: sabit koordinat YOK. Üç çapa:
    (1) rakam dizileri (checksum'a BAĞLI DEĞİL — yanlış okunmuş TC de
        maskelenir; checksum yalnız istatistik), (2) basılı ETİKETLER
    ("HASTA", "T.C. KİMLİK NO", "DOĞUM TARİHİ"... + negatif bağlam
    korumaları: "DOKTOR ADI", "HASTANE ADI" maskelenMEZ),
    (3) çözülen sembol içerikleri (QR/karekod/1D).
  * Kısmi maskeli TC ("238******70") de maskelenir.
  * Çözülemeyen semboller BIRAKILIR (kullanıcı kararı, 17 Tem) — zbar'da
    tespit=çözme aynı adım olduğu için çözülemeyeni listelemek de mümkün değil.
  * FAIL-CLOSED: kimlik sinyali güvenle bulunamazsa GONDERME kararı döner.
  * Doğrulama: maske sonrası yeniden OCR; hâlâ TC izi varsa otomatik ek
    maske + tekrar doğrulama (en çok DOGRULAMA_TURU tur), yine de temiz
    değilse GONDERME.
  * KVKK log disiplini: bu modül TC/ad DEĞERLERİNİ hiçbir çıktıya,
    loga, rapora YAZMAZ. Yalnız tür/uzunluk/koordinat/sayı raporlanır.
  * EXIF/thumbnail sıyrılır (gömülü önizleme orijinali sızdırabilir);
    maske OPAK SİYAH (blur geri çevrilebilir).

İki giriş noktası:
  maskele(foto_bytes)      -> dict (PC tarafı — mobil_sunucu.py entegrasyonu)
  tc_izi_var_mi(foto_bytes)-> (bool, dict) (SUNUCU tripwire kapısı — api.py)

Bağımlılıklar: pillow, pytesseract (+tesseract.exe & tur dili),
isteğe bağlı: pyzbar (+libzbar), pylibdmtx (+libdmtx).
Sembol kütüphaneleri yoksa modül yine çalışır; sembol katmanı kapalı
olarak raporlanır.
"""

import hashlib
import io
import json
import os
import re
import sys
import threading
import time
import shutil
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher

from PIL import Image, ImageDraw, ImageOps

import pytesseract


# ── (v3.12, 30 Tem) TESSERACT KONSOL PENCERESİ PARLAMASI ─────────────────
# Saha raporu: penceresiz (--noconsole) üründe her yeniden başlatma sonrası
# İLK reçetede 4-5 cmd penceresi ~0.1 sn parlıyordu. Kök neden:
# pytesseract.image_to_data ilk çağrıda get_tesseract_version() koşar; o yol
# subprocess_args()'ın SW_HIDE gizlemesini KULLANMAZ ve run_once önbelleği
# ilk çağrı bitene dek boş olduğundan doğrulama OCR'ının paralel şeritleri
# (ThreadPoolExecutor) yarışıp her biri kendi görünür --version konsolunu
# açıyordu. Penceresiz üst süreçte SW_HIDE tek başına da yetmiyor (pythonw
# deneyiyle kanıtlı); güvenilir çözüm CREATE_NO_WINDOW. Kabuk, pytesseract'ın
# KENDİ ad alanındaki subprocess'i sardığından bugünkü ve gelecekteki tüm
# çağrı yolları (Popen/run/check_output) kapsanır; OCR çıktısına etkisi yok.
class _GizliAltSurec:
    """subprocess'e delege eden kabuk; süreç açan çağrılara CREATE_NO_WINDOW
    enjekte eder. Yalnız pytesseract'ın modül ad alanına takılır — global
    subprocess davranışı değişmez."""

    def __init__(self, gercek):
        self._gercek = gercek

    def __getattr__(self, ad):
        return getattr(self._gercek, ad)

    def _bayrakli(self, kw):
        kw["creationflags"] = (kw.get("creationflags", 0)
                               | self._gercek.CREATE_NO_WINDOW)
        return kw

    def Popen(self, *a, **kw):
        return self._gercek.Popen(*a, **self._bayrakli(kw))

    def run(self, *a, **kw):
        return self._gercek.run(*a, **self._bayrakli(kw))

    def check_output(self, *a, **kw):
        return self._gercek.check_output(*a, **self._bayrakli(kw))


if os.name == "nt":
    import subprocess as _gercek_subprocess
    pytesseract.pytesseract.subprocess = _GizliAltSurec(_gercek_subprocess)


SURUM = "M1 v3.12 (30 Tem — tesseract konsol parlamasi: pytesseract alt-surec kabugu CREATE_NO_WINDOW · taban v3.11 paralel dogrulama OCR · v3.10 deskew · v3.9 is1/is2 · v3.8 K1/K2/K3 + Y1-Y5)"

# Sembol katmanı: isteğe bağlı importlar (yoksa katman kapalı çalışır)
try:
    from pyzbar import pyzbar as _pyzbar
    _ZBAR_VAR = True
except Exception:
    _pyzbar, _ZBAR_VAR = None, False
try:
    from pylibdmtx import pylibdmtx as _dmtx
    _DMTX_VAR = True
except Exception:
    _dmtx, _DMTX_VAR = None, False

# (v3.10) Eğim düzeltme (deskew) için numpy — SAVUNMACI import: yoksa deskew
# sessizce no-op'a düşer, boru hattı KIRILMAZ (deskew bir güvenlik mekanizması
# DEĞİL, doğruluk iyileştirmesidir; kimlik maskesi deskew olmadan da tam çizilir).
# numpy v4.3 exe'sinde zaten gömülü (OpenBLAS); build'e açık hidden-import eklendi.
try:
    import numpy as _np
    _NUMPY_VAR = True
except Exception:
    _np, _NUMPY_VAR = None, False

# Sembol katmanı TAM kullanılabilir mi? QR/1D → pyzbar, karekod → pylibdmtx.
# Türk reçetelerinde ikisi de görülebilir; TC'li sembolü kaçırmamak için
# İKİSİ DE gerekir. Biri eksikse katman "tam" değildir.
_SEMBOL_KULLANILABILIR = _ZBAR_VAR and _DMTX_VAR

# (v3.7 R1/R2) Paralel sembol düzeni yalnız ≥4 çekirdekte: dmtx bütçesi
# DUVAR-SAATİ tabanlı — zayıf makinede 3. eşzamanlı iş dmtx'in efektif
# tarama derinliğini düşürebilir (fail-open yönü). <4 çekirdekte eski
# seri düzen (zbar→dmtx tek worker, doğrulamadan önce join) aynen korunur.
_PARALEL_SEMBOL = (os.cpu_count() or 1) >= 4

# ── Girdi sınırları (decompression-bomb koruması) ─────────────────
# Hazırlanmış dev görüntü PC'yi kilitleyebilir/çökertebilir; sınır aşımı
# istisnaya, istisna fail-closed GONDERME'ye çevrilir (karar mantığında).
_MAX_PIKSEL = 50_000_000     # decode edilecek en fazla piksel (12MP fotonun ~4 katı)
_MAX_FOTO_BAYT = 30_000_000  # decode ÖNCESİ ham bayt kapısı
Image.MAX_IMAGE_PIXELS = _MAX_PIKSEL  # PIL tavanı (2× aşımı DecompressionBombError)


# ══════════════════════════════════════════════════════════════════
# AYAR — KALİBRASYON DÜĞMELERİ (arşiv koşusunda buradan oynanır)
# ══════════════════════════════════════════════════════════════════
AYAR = {
    # --- Tesseract ---
    "TESSERACT_YOL": None,      # None = otomatik bul (env REOTA_TESSERACT > bilinen yollar > PATH)
    "DIL": "tur",               # tesseract dil paketi
    "TESSDATA_TESPIT": None,    # (Paket C, 22 Tem) TESPİT BİRLEŞİMİ anahtarı: doluysa tespit
                               #  HEM sistem tessdata'sı (fast) HEM bu dizindeki best modeliyle
                               #  koşar, maske = İKİSİNİN BİRLEŞİMİ (kaplama_teshis -38: iki
                               #  motor aynı sayfada FARKLI kimlik bölgeleri görebiliyor —
                               #  120946 çapraz-açık vakası; tek motor yetmiyor).
                               #  None = kapalı (yalnız fast, v3.6/v3.7 davranışı birebir).
                               #  Doğrulama geçişi HER ZAMAN sistem/fast'ta kalır (-29 dersi).
                               #  env REOTA_TESSDATA_TESPIT ile de verilebilir. Yol geçersiz/
                               #  boşlukluysa YOK SAYILIR ve sebeplere not düşülür (fail-safe:
                               #  kanıtlı motorla devam; pytesseract boşluklu yolu taşıyamıyor).
    "PSM": "3",                 # sayfa segmentasyonu (3=otomatik). Sorunlu formda "6" dene.
    "OSD_DENE": False,          # yön tespiti KAPALI: VisionKit + sunucu yonu_duzelt zaten
                               #  yapıyor, PC'de üçüncü kez ~2sn boşa gider. Açmak gerekirse True.
    "OCR_MAX_BOYUT": 2400,      # OCR/tespit bu boyuta küçültülmüş KOPYADA yapılır; maske
                               #  ORİJİNALE çizilir (çıktı tam çözünürlük). 12MP fotoda ana kazanç.
    "DOGRULAMA_MAX_BOYUT": None,  # (M1 FIX-K2) None = doğrulama/tripwire OCR'ı TAM
                               #  çözünürlükte koşar. "Temiz" hükmü tespitin (2400px)
                               #  görebildiğine kör olamaz: küçük punto TC tespit
                               #  kopyasında okunamıyorsa doğrulama tam boyda yakalar
                               #  (sentetik E kanıtı). Sayısal değer verilirse bile
                               #  OCR_MAX_BOYUT altına İNDİRİLEMEZ (fail-closed
                               #  invaryant, _dogrulama_tavani normalize eder).
    "MIN_GUVEN": 25,            # bu güvenin altındaki OCR kelimeleri yok sayılır
                               #  (kalibrasyon 1. tur: silik değer kelimeleri düşüyordu → 30'dan indirildi)

    # --- Eğim düzeltme / deskew (v3.10, 25 Tem — bükük kâğıtta AŞIRI maskeleme) ---
    # Bükük/eğik çekilen fotoğrafta metin eksene hizalı olmayınca (a) OCR
    # zayıflayıp durdurucu etiketi ("Protokol No") kaçırıyor → değer bölgesi
    # tavana kadar uzuyor, (b) eğik metnin eksene-hizalı kutusu şişiyor →
    # maske komşu alanı (protokol/tanı/doktor) yutuyor. Deskew, TESPİTTEN ÖNCE
    # görüntüyü düzleştirerek kök nedeni çözer; kimlik kapsamını DÜŞÜRMEZ (tam
    # tersine OCR'ı iyileştirir). Ölü bölge altında (düz görüntü) NO-OP → çıktı
    # bit-birebir korunur. numpy yoksa da no-op (savunmacı).
    "DESKEW_ACIK": True,
    "DESKEW_MAKS_ACI": 8.0,     # yalnız ±bu dereceye kadar düzeltilir (aşırı dönüş = yanlış tespit)
    "DESKEW_OLU_BOLGE": 1.0,    # |açı| < bu (derece) ise DOKUNULMAZ (düz/near-düz görüntü bit-parite
                               #  korunur). 1.0° eşiği: aşırı-maskeleme ancak ~2°+ eğimde anlamlı
                               #  olur; <1° dönüşün faydası yok ama sınırdaki bir tespiti perturbe
                               #  edebilir (korpus 144143: 0.5° dönüş bir TC tespitini deviriyordu).
    "DESKEW_ARAMA_PX": 700,     # açı tahmini bu boyuta küçültülmüş gri kopyada yapılır (hız)

    # --- Fail-closed ---
    "MIN_KELIME": 12,           # sayfada bundan az kelime okunursa GONDERME (dejenere okuma)

    # --- Etiket → değer bölgesi maskesi (CÖMERTLİK AYARLARI) ---
    # Kullanıcı uyarısı (17 Tem): fazla cömert olursa gereken veri de karalanır.
    # Birimler satır yüksekliği (lh) oranıdır — piksel değil, ölçekten bağımsız.
    "PAD_X_ORAN": 0.45,         # maske kutusuna yatay pay (± lh × oran)
    "PAD_Y_ORAN": 0.30,         # maske kutusuna dikey pay
    "DEGER_BOSLUK_ORAN": 0.25,  # etiket bitişi ile değer maskesi başlangıcı arası boşluk
    "MAX_DEGER_TOKEN": 6,       # etiketten sonra en çok kaç kelime değer sayılır (8→6, taşma freni)
    "SUTUN_BOSLUK_ORAN": 4.0,   # DEĞER İÇİNDE kelimeler arası boşluk bunu (× lh) aşarsa SÜTUN
                               #  sınırı sayılır, bölge DURUR (iki sütunlu form kanaması freni)
    "ILK_DEGER_BOSLUK_ORAN": 10.0,  # etiket→İLK değer arası izin verilen boşluk (× lh) — ':'süz
                               #  sütunlu formlarda (2. tur: kolonsuz sütun düzeni) etiketle değer arası geniş
    "AD_KUYRUK_ORAN": 1.5,      # ad maskesinin sağ ucuna ek pay (× lh) — OCR'ın düşürdüğü
                               #  son isim kelimesi açık kalmasın (kalibrasyon 1. tur).
                               #  (v3.9 KAT5) Bu oran artık TABAN: fiili pay
                               #  max(oran×lh, okunan son/en-geniş isim kelimesi
                               #  genişliği) — sabit pay, tamamen düşen soluk soyad
                               #  kuyruğunu kapatamıyordu (sentetik F: son ~2 harf
                               #  açıktı). Pay yalnız büyür (fail-closed süperset).
    "ALT_MOD_ACIK": True,       # etiketin sağı boşsa ALTINI maskele (tablo düzenleri)
    "ALT_SATIR_YUK_ORAN": 1.6,  # alt-mod maske yüksekliği (lh × oran)
    "ALT_MOD_GENISLIK_ORAN": 2.4,  # alt-mod maske genişliği (etiket genişliği × oran)
    "SAG_BANT_ORAN": 9.0,       # etiketin sağında DEĞER OKUNAMADIYSA (silik/düşük güven)
                               #  o hizada bu genişlikte (× lh) kör bant maskelenir —
                               #  1. tur: silik değerler düşünce isim/TC açık kalıyordu
    "ADRES_MASKELE": True,      # "ADRES" etiketi de kimlik ailesine dahil (kapat: False)

    # --- Rakam dizisi (TC) kuralı — CHECKSUM'A BAĞLI DEĞİL ---
    "TC_MIN_HANE": 10,          # bu aralıktaki rakam dizileri maskelenir
    "TC_MAX_HANE": 12,          # (M1 FIX-K1) ÜST SINIR ARTIK MUAFİYET DEĞİL: ≥13 haneli
                               #  zincirler de MASKELENİR ("uzun_zincir" türüyle; karar
                               #  sinyali sayılmaz — GONDERME'yi GONDER'e çeviremez).
                               #  İlaç barkodu METNİ muafiyeti yalnız _ilac_barkodu_mu
                               #  pozitif-kanıt kapısından geçen zincirlere uygulanır.
    "TC_HARF_TOLERANS": 2,      # dizide en çok bu kadar rakam-dışı karakter (OCR bozması)
    "ZINCIR_BOSLUK_KATSAYI": 2.2,  # aynı satırda rakam gruplarını birleştirme eşiği (ort. karakter genişliği ×)

    # --- İlaç barkodu METNİ koruması (24 Tem) ---
    # Sorun: EAN-13 muafiyeti (yukarıda) YALNIZ kusursuz 13 haneli okumada
    #  çalışır. OCR barkodun altındaki rakamı 12 hane okursa ya da bir harf
    #  artefaktı üretirse dizi TC penceresine (10-12) düşüp maskelenir; ilaç
    #  kesin eşleşme anahtarı kaybolur, isimden bulanık eşleşmeye düşülür
    #  (24 Tem sahada: 3 ilaç barkodu maskelendi, SEF eşleşmesi 64.8 skora indi).
    # Çözüm: GEVŞETME DEĞİL, POZİTİF KANIT. Bir zincir yalnızca (a) pyzbar'ın
    #  ÇÖZDÜĞÜ, (b) payload'ında TC benzeri dizi BULUNMAYAN bir EAN-13'ün
    #  komşuluğundaysa ve (c) rakamları o payload'la eşleşiyorsa korunur.
    #  pyzbar yoksa / barkod çözülemediyse bölge listesi BOŞ olur → davranış
    #  bugünküyle birebir aynı kalır (fail-closed yönü korunur).
    "ILAC_BARKOD_KORU": True,   # False = eski davranış (barkod metni de maskelenir)
    "BARKOD_KOMSU_PAY": 1.6,    # barkod kutusu dikeyde bu oranda (× yükseklik) genişletilir
                               #  (insan-okur rakamlar çubukların ALTINDA basılır; pyzbar
                               #   rect'i çoğu zaman yalnız çubukları kapsar)
    "BARKOD_HANE_TOLERANS": 2,  # OCR zinciri ↔ çözülmüş payload arası en çok bu kadar
                               #  düzenleme (ekle/sil/değiştir) farkına izin verilir

    # --- Sembol katmanı ---
    "SEMBOL_ACIK": True,
    "SEMBOL_ZORUNLU": True,     # pyzbar+pylibdmtx yoksa HİÇBİR görüntü gönderilmez
                               #  (okuyucu olmadan TC'li QR/karekod yokluğu kanıtlanamaz)
    "DMTX_ACIK": True,          # karekod (DataMatrix) taraması. Arşiv koşusu patient-TC'nin
                               #  karekodda HİÇ görünmediğini gösterirse False → ~1.5s kazanç.
    "DMTX_ZAMANASIMI_MS": 1000,
    "DMTX_KUCULT_PX": 1400,     # dmtx için görüntü bu boyuta küçültülerek taranır (hız)
    "DMTX_TAM_BANT_ORAN": 0.20, # (22 Tem, kullanıcı önerisi + ölçüm) Tam-çözünürlük dmtx
                               #  geçişi yalnız sayfanın ÜST bu-oranını tarar. Ölçüm: bütçeli
                               #  tüm-sayfa taraması üst bandı HİÇ gezmiyordu (sonda 0/4);
                               #  aynı bütçe banda odaklanınca 9/12 bulundu. 0 veya None =
                               #  eski tüm-sayfa davranışı. Bant da bütçede bitmeyebilir →
                               #  DMTX_TAMAMLANMADI raporu aynen yazılır (dürüstlük korunur).
    "DMTX_TAM_ZAMANASIMI_MS": 1500,  # (#1) TAM-ÇÖZÜNÜRLÜK dmtx geçişi zaman bütçesi.
                               #  Deney (19 Tem): 12MP fotoda 1400px kapağı karekodu
                               #  HİÇ çözemiyor (36-108px kodların tümü kaçtı); tam boy
                               #  tarama 500ms'de bile buluyor. dmtx süreyi tavana kadar
                               #  kullanır → bu değer ≈ ek maliyet/görüntü.
    "SEMBOL_PAY_ORAN": 0.18,    # sembol maskesine pay (sembol boyutu × oran)
    "DMTX_EKSIK_BLOKE": False,  # (M1 FIX-Y4) dmtx bütçesi dolup tarama KISMİ kaldığında
                               #  karar politikası: True = fail-closed GONDERME.
                               #  Varsayılan False ÖLÇÜMLE sabit: 19-dosyalık korpusta
                               #  bütçe HER dosyada doluyor (DMTX_TAMAMLANMADI 19/19) —
                               #  True olsaydı tüm meşru reçeteler bloke olurdu.
                               #  "dmtx_tamam" sinyali sunucuya gider; pilot verisiyle
                               #  bu anahtar kanıta dayalı açılabilir (bkz. CELISKI_M1).

    # --- Çıktı / doğrulama ---
    "JPEG_KALITE": 88,
    "DOGRULAMA_TURU": 2,        # maske→doğrula→(iz varsa ek maske)→doğrula ... en çok N tur
    # (29 Tem) Duvar-saati bütçesi: bu süreyi aşan görüntüde EK doğrulama turu
    # açılmaz. Fail-closed yönü korunur (temiz sayılmaz, GONDERME olur) — bütçe
    # yalnız BEKLEMEYİ sınırlar. Ölçüm: korpus medyanı 4,5 sn, 18/19 dosya
    # 11 sn altında, tek patolojik 12 MP dosya 46,1 sn sürüyordu.
    # 0 = sınırsız (eski davranış). env: REOTA_MASKE_SURE_BUTCESI
    "SURE_BUTCESI_SN": float(os.getenv("REOTA_MASKE_SURE_BUTCESI", "20") or 0),
    "DOGRULAMA_MIN_GUVEN": 10,  # (#14) doğrulama/tripwire OCR güven eşiği — tespitteki
                               #  MIN_GUVEN'den DUYARLI (fail-safe): kaçak ARAYAN geçişte
                               #  düşük güvenli kelimeyi elemek fail-open'dır; yanlış
                               #  pozitifin maliyeti yalnız fazladan maske/GONDERME.
}

# Rakam-dışı karakter toleransı içinde sayılmayan ayraçlar (temizlenir)
_AYRAC_RE = re.compile(r"[\s\.\,\:\;\-\/_]")

# OCR'ın rakamları karıştırdığı harfler → rakam eşlemesi (yalnız dizi analizi için)
_KARISTIRILAN = str.maketrans({
    "O": "0", "o": "0", "Q": "0", "D": "0",
    "I": "1", "İ": "1", "ı": "1", "l": "1", "|": "1", "i": "1",
    "S": "5", "s": "5",
    "B": "8",
    "Z": "2", "z": "2",
    "G": "6",
})

# Türkçe katlama (etiket karşılaştırması için)
_TR_KATLA = str.maketrans({
    "ç": "c", "Ç": "C", "ğ": "g", "Ğ": "G", "ı": "i", "İ": "I",
    "ö": "o", "Ö": "O", "ş": "s", "Ş": "S", "ü": "u", "Ü": "U",
})

# ── Etiket aileleri ────────────────────────────────────────────────
# Her dizi, satırdaki ardışık kelimelerin NORM anahtarlarıyla eşleşir.
# UZUNDAN KISAYA denenir ("HASTA ADI SOYADI" > "ADI").
_AILE_AD = [
    ("HASTA", "ADI", "SOYADI"), ("HASTANIN", "ADI", "SOYADI"),
    ("HASTA", "AD", "SOYAD"), ("HASTA", "ADI"), ("HASTANIN", "ADI"),
    ("ADI", "SOYADI"), ("AD", "SOYAD"), ("ADISOYADI",),
    ("HASTA",), ("ADI",), ("SOYADI",),
    ("HASTA", "BILGILERI"),             # e-reçete: altındaki "TC / AD SOYAD" satırı alt-modla örtülür
    ("ANNE", "ADI"), ("BABA", "ADI"),   # ebeveyn adı da hasta kimliğidir
]
_AILE_TC = [
    ("TC", "KIMLIK", "NUMARASI"), ("TC", "KIMLIK", "NO"),
    ("KIMLIK", "NUMARASI"), ("KIMLIK", "NO"),
    ("TC", "NO"), ("TCKN",), ("TCNO",), ("TC",), ("T", "C"),
    ("VATANDASLIK", "NO"),
]
_AILE_DOGUM = [
    ("DOGUM", "TARIHI"), ("DOGUM", "TARIH"), ("DOG", "TARIHI"),
    ("DOGUM", "YERI"), ("DTARIHI",), ("DOGUMTARIHI",),
]
_AILE_ADRES = [("ADRES",), ("ADRESI",), ("HASTA", "ADRESI")]

# Negatif bağlam: etiketin hemen ÖNÜNDE (≤2 kelime) bunlardan biri varsa
# eşleşme İPTAL (ör. "DOKTOR ADI SOYADI", "TESİS ADI" maskelenmez).
_NEGATIF_ONCUL = {
    "DOKTOR", "DR", "HEKIM", "UZM", "UZMAN", "PROF", "DOC", "ASIST",
    "KURUM", "TESIS", "HASTANE", "HASTANESI", "ECZANE", "ECZANESI",
    "ILAC", "FIRMA", "SAGLIK", "POLIKLINIK", "SERVIS", "BOLUM", "BIRIM",
}
# Bu kelimeler benzerlik (fuzzy) yoluyla asla etiket sayılmaz
# (örn. HASTANE ~ HASTA %83, TARIHI ~ DTARIHI %92 — tuzaklar).
_FUZZY_YASAK = {
    "HASTANE", "HASTANESI", "HASTALIK", "HASTALIGI", "HASTALIKLARI",
    "ADINA", "ADET", "TARIF", "SOYAGACI",
    "TARIH", "TARIHI", "TURU", "HAST", "RECETE", "RECETESI",
}
# Rakam zinciri ÖNCÜL yasakları: zincirden hemen önce (≤3 kelime) bunlardan
# biri varsa TC sayılmaz — bunlar LAZIM olan numaralar (kalibrasyon 1. tur:
# diploma/tescil ve tesis kodu yanlışlıkla maskelenmişti).
# NOT: TEL/TELEFON bilerek YOK — telefonlar maskelenmeye devam eder
# (kaybı sıfır, olası hasta telefonu korunmuş olur).
_ZINCIR_ONCUL_YASAK = {
    "DIPLOMA", "TESCIL", "TESIS", "KURUM", "PROTOKOL", "TAKIP",
    "DOSYA", "BARKOD", "LOT", "SERI", "SIRA", "KOD", "KODU", "GLN",
}
# Değer bölgesini SONLANDIRAN kelimeler (bir sonraki alanın etiketi):
# maske buraya gelince durur → "fazla cömertlik" freni.
_DEGER_DURDUR = {
    "PROTOKOL", "TARIH", "TARIHI", "TESIS", "KURUM", "DOKTOR", "DR",
    "HEKIM", "DIPLOMA", "TEL", "TELEFON", "FAKS", "TANI", "ICD",
    "BARKOD", "ILAC", "ILACLAR", "RECETE", "RECETENIN", "SIRA",
    "CINSIYET", "YAS", "BOLUM", "POLIKLINIK", "SERVIS", "KODU", "KOD",
    "SGK", "MEDULA", "SAYFA", "TAKIP", "ERECETE", "TURU", "DOSYA",
    "KULLANIM", "RECETESI", "ACIKLAMA",
    "RECETESI", "KULLANIM", "SEKLI", "DOZ", "MIKTAR", "ACIKLAMA", "KEZ",
}

_TUM_AILELER = None  # (tur, dizi) listesi — modül yüklenirken kurulur


def _aileleri_kur():
    global _TUM_AILELER
    aileler = []
    for dizi in _AILE_AD:
        aileler.append(("etiket:ad", dizi))
    for dizi in _AILE_TC:
        aileler.append(("etiket:tc", dizi))
    for dizi in _AILE_DOGUM:
        aileler.append(("etiket:dogum", dizi))
    if AYAR["ADRES_MASKELE"]:
        for dizi in _AILE_ADRES:
            aileler.append(("etiket:adres", dizi))
    # Uzun diziler önce denenmeli
    aileler.sort(key=lambda t: -len(t[1]))
    _TUM_AILELER = aileler


_aileleri_kur()


# ══════════════════════════════════════════════════════════════════
# Yardımcılar
# ══════════════════════════════════════════════════════════════════
def tesseract_ayarla():
    """tesseract.exe / tesseract yolunu bulur ve pytesseract'e tanıtır."""
    aday = AYAR["TESSERACT_YOL"] or os.environ.get("REOTA_TESSERACT")
    if not aday:
        for p in (
            r"C:\Program Files\Tesseract-OCR\tesseract.exe",
            r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
        ):
            if os.path.exists(p):
                aday = p
                break
    if not aday:
        aday = shutil.which("tesseract")
    if aday:
        pytesseract.pytesseract.tesseract_cmd = aday
    return aday


# v3.5.1: modül yüklenirken BİR KEZ otomatik ayarla — maskele() ve
# tc_izi_var_mi() dahil her çağıran kapsanır. Önceden yalnız __main__
# çağırıyordu; PC'de PATH oturumluk eklenince "tesseract not installed"
# ile fail-closed'a düşülüyordu (18 Tem keşfi). Bulunamazsa None döner,
# fail-closed davranışı aynen korunur.
tesseract_ayarla()


def _norm_anahtar(kelime: str) -> str:
    """Etiket karşılaştırma anahtarı: Unicode NFKD ayrıştır + birleşik
    işaretleri at + BÜYÜT + harf/rakam dışını at. Böylece OCR'ın ürettiği
    VARYANT aksanlar da (Doǧum'daki ǧ, birleşik breve vb.) düzgün katlanır —
    v3.2: 'Doǧum' eski yolda 'DOUM' kalıp tüm doğum çapalarını ıskalatıyordu.
    'T.C.' -> 'TC', 'Kimlik' -> 'KIMLIK', 'Doǧum' -> 'DOGUM'."""
    import unicodedata
    ayrik = unicodedata.normalize("NFKD", kelime)
    duz = "".join(c for c in ayrik if unicodedata.category(c) != "Mn")
    duz = duz.translate(_TR_KATLA).upper()
    return re.sub(r"[^A-Z0-9]", "", duz)


def _rakam_temizle(metin: str) -> str:
    """Dizi analizi için: karıştırılan harfleri rakama çevir, ayraçları at."""
    s = _AYRAC_RE.sub("", metin)
    return s.translate(_KARISTIRILAN)


def tc_checksum_gecerli(tc: str) -> bool:
    """SADECE İSTATİSTİK için (karar mekanizmasında KULLANILMAZ — 17 Tem kararı)."""
    if len(tc) != 11 or not tc.isdigit() or tc[0] == "0":
        return False
    h = [int(x) for x in tc]
    if ((sum(h[0:10:2]) * 7 - sum(h[1:9:2])) % 10) != h[9]:
        return False
    return sum(h[:10]) % 10 == h[10]


def _ayar_ozeti() -> str:
    """(M1, A5-O8) Etkin emniyet zarfının kanonik özeti. Görüntüyle birlikte
    sunucuya gider; zayıflatılmış AYAR ile üretilmiş çıktı sunucuda ayırt
    edilebilir. Değer içermez, yalnız sha256 kısaltması."""
    return hashlib.sha256(
        json.dumps({k: AYAR[k] for k in sorted(AYAR)},
                   ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()[:16]


def _dogrulama_tavani():
    """(M1 FIX-K2) Doğrulama/tripwire çözünürlük tavanı. None = tam çözünürlük.
    Sayısal değer verilse bile tespit tavanının (OCR_MAX_BOYUT) ALTINA inemez —
    'temiz' hükmü tespitin görebildiğine kör olamaz (fail-closed invaryant)."""
    tavan = AYAR["DOGRULAMA_MAX_BOYUT"]
    if not tavan:
        return None
    return max(int(tavan), int(AYAR["OCR_MAX_BOYUT"]))


def _cs11_pencere_var(rakamlar: str) -> bool:
    """Rakam dizisi içinde TC checksum'ı GEÇEN 11 haneli alt-pencere var mı?
    (M1) Checksum burada maskeyi/vetoyu yalnız GENİŞLETİR, asla daraltmaz
    (17 Tem ilkesi korunur)."""
    return any(tc_checksum_gecerli(rakamlar[i:i + 11])
               for i in range(max(0, len(rakamlar) - 10)))


def _token_fuzzy_esit(aday_norm: str, hedef: str) -> bool:
    if aday_norm == hedef:
        return True
    if not aday_norm or aday_norm in _FUZZY_YASAK:
        return False
    if abs(len(aday_norm) - len(hedef)) > 2 or len(hedef) < 3:
        return False  # kısa etiketlerde (TC, ADI...) fuzzy yok — tam eşleşme şart
    return SequenceMatcher(None, aday_norm, hedef).ratio() >= 0.82


# ══════════════════════════════════════════════════════════════════
# OCR katmanı
# ══════════════════════════════════════════════════════════════════
def _egim_acisi(img: Image.Image) -> float:
    """Görüntünün baskın eğim açısını (derece) projeksiyon-profili ile tahmin
    eder. Dönüş = DÜZELTME açısı (img.rotate'e verilir). numpy yoksa 0.0 → deskew
    no-op. Yalnız açı için küçültülmüş gri kopyada çalışır (hız). Yöntem: aday
    açıda döndür, satır-bazlı koyu-piksel profilinin komşu-fark enerjisini ölç;
    metin satırları hizalıyken (doğru açı) enerji tepe yapar."""
    if not _NUMPY_VAR:
        return 0.0
    try:
        maks = float(AYAR["DESKEW_MAKS_ACI"])
        hedef = int(AYAR["DESKEW_ARAMA_PX"])
        g = img.convert("L")
        b = max(g.size)
        if b > hedef:
            o = hedef / b
            g = g.resize((max(1, int(g.width * o)), max(1, int(g.height * o))))

        def _skor(aci):
            r = g.rotate(aci, resample=Image.BILINEAR, fillcolor=255)
            a = _np.asarray(r, dtype=_np.float32)
            koyu = (a < a.mean()).sum(axis=1).astype(_np.float32)
            return float(_np.square(_np.diff(koyu)).sum())

        kaba = list(range(-int(maks), int(maks) + 1))          # 1° adım
        en_iyi = max(kaba, key=_skor)
        ince = [round(en_iyi + d * 0.25, 2) for d in range(-3, 4)]  # ±0.75°, 0.25° adım
        en_iyi = max(ince, key=_skor)
        return 0.0 if abs(en_iyi) > maks else float(en_iyi)
    except Exception as e:
        print(f"[maske] deskew açı tahmini atlandı ({type(e).__name__}: {e})", flush=True)
        return 0.0


def _egim_duzelt(img: Image.Image) -> Image.Image:
    """Bükük/eğik görüntüyü baskın açıdan düzleştirir (v3.10). Ölü bölge altında
    (düz görüntü) AYNEN döner → çıktı bit-birebir korunur. Döndürme tam
    çözünürlükte, beyaz (kâğıt) dolgu, boyut sabit (expand yok). Her hata yolunda
    orijinal döner: deskew bir DOĞRULUK katmanıdır, güvenlik değil — kırılırsa
    kimlik maskesi yine tam çizilir."""
    if not AYAR.get("DESKEW_ACIK"):
        return img
    try:
        aci = _egim_acisi(img)
        if abs(aci) < float(AYAR["DESKEW_OLU_BOLGE"]):
            return img
        return img.rotate(aci, resample=Image.BICUBIC, expand=False,
                          fillcolor=(255, 255, 255))
    except Exception as e:
        print(f"[maske] deskew atlandı ({type(e).__name__}: {e})", flush=True)
        return img


def _goruntu_hazirla(foto_bytes: bytes) -> Image.Image:
    # Decompression-bomb kapıları: decode ÖNCESİ bayt sınırı + decode
    # başlığından piksel sınırı. Aşım istisna fırlatır; çağıran katman
    # (maskele/tc_izi_var_mi) bunu fail-closed'a çevirir.
    if len(foto_bytes) > _MAX_FOTO_BAYT:
        raise ValueError(f"girdi cok buyuk: {len(foto_bytes)} bayt > {_MAX_FOTO_BAYT}")
    img = Image.open(io.BytesIO(foto_bytes))
    if img.width * img.height > _MAX_PIKSEL:
        raise Image.DecompressionBombError(
            f"piksel siniri asildi: {img.width}x{img.height} > {_MAX_PIKSEL}")
    img = ImageOps.exif_transpose(img)  # telefon EXIF yönü uygula
    if img.mode != "RGB":
        img = img.convert("RGB")
    if AYAR["OSD_DENE"]:
        try:
            osd = pytesseract.image_to_osd(img)
            m = re.search(r"Rotate:\s*(\d+)", osd)
            aci = int(m.group(1)) if m else 0
            if aci in (90, 180, 270):
                img = img.rotate(-aci, expand=True)
        except Exception:
            pass  # OSD başarısızsa görüntü olduğu gibi kalır (VisionKit zaten normalize)
    # (v3.10) İnce eğim düzeltme: OSD kaba yönü (90/180/270) ele aldı; bu katman
    # bükük kâğıttan gelen ±birkaç derecelik eğimi giderir (aşırı-maskeleme kök
    # nedeni). Düz görüntüde no-op (bit-parite). TESPİTTEN ÖNCE, çünkü hem OCR
    # hem sembol taraması düz görüntüde daha isabetli.
    img = _egim_duzelt(img)
    return img


def _tespit_tessdata():
    """(Paket B) Tespit OCR'ı için ayrı tessdata dizinini çözer.
    Dönen: (dizin|None, uyari|None). Geçersiz değer motoru KIRMAZ: None'a
    düşülür (kanıtlı sistem tessdata'sı) ve uyarı sebeplere eklenir."""
    aday = AYAR["TESSDATA_TESPIT"] or os.environ.get("REOTA_TESSDATA_TESPIT")
    if not aday:
        return None, None
    if " " in aday:
        return None, ("TESSDATA_TESPIT yok sayildi (yol bosluk iceriyor — "
                      "pytesseract tasiyamiyor); sistem tessdata ile devam")
    if not os.path.isfile(os.path.join(aday, f"{AYAR['DIL']}.traineddata")):
        return None, (f"TESSDATA_TESPIT yok sayildi ({AYAR['DIL']}.traineddata "
                      "bulunamadi); sistem tessdata ile devam")
    return aday, None


# ── (28 Tem) OCR MOTORU ANAHTARI — WinOCR pilotu ─────────────────────────────
# "tesseract" (varsayılan, kanıtlı) | "winocr" (Windows.Media.Ocr, PİLOT)
# Ölçüm (aynı korpus sayfası, 2982x4397): WinOCR 1.02 sn / Tesseract 4.28 sn
# → 4.2x hızlı, kelime sayısı benzer (101 / 109), Türkçe motoru kurulu (tr),
# kutu şeması birebir uyumlu, PyInstaller onedir içinde ÇALIŞTIĞI doğrulandı
# (+2.6 MB). Ayrıca satırları TEMİZ ayırıyor: Tesseract iki sütunu tek satırda
# birleştiriyordu ("Hasta Adı So  protokol No SR)") — 28 Tem KVKK ad kaçağının
# kök nedeni tam da buydu.
# (28 Tem) VARSAYILAN AÇILDI — 19 dosyalık korpus sınavı sonrası:
#   medyan 11.7 sn -> 3.8 sn (3.1x) · gerileme 0 · fail-open 0 ·
#   3 reçete KURTULDU (Tesseract kimlik okuyamayıp reddediyordu, WinOCR adı
#   bulup maskeliyor). Sapmaların tamamı iyileşme yönünde.
# GERİ ALMA: REOTA_OCR_MOTOR=tesseract (tek env değişkeni, kod değişikliği yok).
_OCR_MOTOR = os.getenv("REOTA_OCR_MOTOR", "winocr").strip().lower()
# (28 Tem canlı bulgu) Bir OcrEngine ÖRNEĞİ aynı anda TEK tanıma yapabiliyor:
# paralel doğrulama şeritlerinde "Another RecognizeAsync operation is already
# running!" hatası verdi. Bu yüzden motor İŞ-PARÇACIĞI YEREL tutulur; her
# thread kendi örneğini kurar, paralellik (v3.11 kazancı) korunur.
_WINOCR_YEREL = threading.local()
_WINOCR_HATA = None


def _winocr_hazir():
    """Bu iş parçacığının WinOCR motorunu (tembel) kurar. Yoksa None → Tesseract."""
    global _WINOCR_HATA
    m = getattr(_WINOCR_YEREL, "motor", None)
    if m is not None:
        return m
    if _WINOCR_HATA is not None:
        return None
    try:
        import winrt.windows.media.ocr as _ocr
        m = _ocr.OcrEngine.try_create_from_user_profile_languages()
        if m is None:
            _WINOCR_HATA = "kullanıcı dillerinde OCR motoru yok"
            return None
        _WINOCR_YEREL.motor = m
        return m
    except Exception as e:
        _WINOCR_HATA = f"{type(e).__name__}: {e}"
        return None


def _ocr_kelimeler_winocr(img: Image.Image, esik: float, guven_yoksa_tut: bool):
    """WinOCR ile kelime kutuları — _ocr_kelimeler ile AYNI sözleşme.

    GÜVEN MODELİ (kritik fark): Windows OCR kelime başına güven puanı VERMEZ.
    Bugünkü fail-closed eşikleri (MIN_GUVEN / DOGRULAMA_MIN_GUVEN) buna dayanır.
    Karar: her kelimeye eşiğin ÜSTÜNDE sabit güven verilir → HİÇBİR kelime
    güven yüzünden ELENMEZ. Yön FAIL-SAFE'tir (kaçak arayan doğrulama geçişi
    daha çok kelime görür); bedeli, tespit geçişinde çöp kelimenin elenmemesi —
    ama WinOCR çıktısı Tesseract'a göre belirgin biçimde temiz (ölçümde
    "İDoğum", "SR)" türü çöp yok), o yüzden bu bedel küçük.
    """
    import asyncio, io as _io
    motor = _winocr_hazir()
    if motor is None:
        raise RuntimeError(f"WinOCR kullanılamıyor ({_WINOCR_HATA})")
    from winrt.windows.graphics.imaging import BitmapDecoder
    from winrt.windows.storage.streams import InMemoryRandomAccessStream, DataWriter

    async def _tani(pil_img):
        b = _io.BytesIO()
        pil_img.convert("RGB").save(b, "BMP")
        ak = InMemoryRandomAccessStream()
        dw = DataWriter(ak.get_output_stream_at(0))
        dw.write_bytes(b.getvalue())
        await dw.store_async()
        await dw.flush_async()
        dec = await BitmapDecoder.create_async(ak)
        return await motor.recognize_async(await dec.get_software_bitmap_async())

    sonuc = asyncio.run(_tani(img))
    kelimeler = []
    for li, satir in enumerate(sonuc.lines):
        for kelime in satir.words:
            metin = (kelime.text or "").strip()
            if not metin:
                continue
            r = kelime.bounding_rect
            kelimeler.append({
                "metin": metin,
                "norm": _norm_anahtar(metin),
                "x": int(r.x), "y": int(r.y),
                "w": int(r.width), "h": int(r.height),
                # WinOCR satırı YERLİ olarak verir; yine de _satir_grupla görsel
                # gruplamayı uygular (etiket-değer kopmasını tamir eden fren).
                "satir": (0, 0, li),
                "guven": max(esik, 100.0),
            })
    return kelimeler, _satir_grupla(kelimeler)


def _ocr_kelimeler(img: Image.Image, psm: str = None, min_guven: float = None,
                   tessdata_dir: str = None, guven_yoksa_tut: bool = False,
                   motor_zorla: str = None):
    """Tesseract'ten kelime kutuları. Dönen: kelime listesi + satır sözlüğü.
    psm: None → AYAR['PSM'] (ana geçiş, satır yapısı gerekir). Doğrulama
    geçişi '11' (seyrek metin) kullanır — büyük siyah maske blokları tam-sayfa
    segmentasyonu bozup komşu metni atlatabiliyor; psm 11 düzen varsaymadan
    her kelimeyi arar, kaçak TC'yi ıskalamaz.
    min_guven: None → AYAR['MIN_GUVEN'] (tespit geçişi). Doğrulama/tripwire
    geçişleri DOGRULAMA_MIN_GUVEN ile çağırır (#14): kaçak arayan geçiş
    tespitten DAHA duyarlı olmalı — silik TC her iki geçişte de aynı eşiğe
    takılırsa yapısal kör nokta oluşur."""
    esik = AYAR["MIN_GUVEN"] if min_guven is None else min_guven
    # (28 Tem) Motor anahtarı — WinOCR pilotu. Hata olursa SESSİZCE Tesseract'a
    # düşülür: motor değişimi bir HIZLANDIRMADIR, maskelemenin şartı değildir;
    # yeni bağımlılık yüzünden hiçbir reçete işlenemez hale gelemez.
    #
    # ⚠️ (29 Tem — K2 REGRESYONU) motor_zorla="tesseract": DOĞRULAMA geçişi bu
    # anahtarı kullanır ve WinOCR'a ASLA düşmez. Gerekçe ölçüldü: WinOCR küçük
    # puntolu (20px) TC satırını tam-çözünürlük şeritte bile okuyamıyor
    # (sentetik E: kucuk_tc_okunur_tam 11 → 0). Tespit VE doğrulama aynı anda
    # WinOCR olunca kaçak hiçbir kapıya yakalanmıyordu: kucuk_tc_maskeli
    # true→FALSE, kaplama 0.976→0.00, karar yine GONDER, dogrulama_temiz yine
    # true → küçük puntolu TC AÇIK gidiyordu (fail-OPEN, KVKK).
    # Bu, projenin kendi 2. dersidir: "aynı motor kendi hatasını göremez".
    # Kural: TESPİT hızlı motorla yapılabilir, DOĞRULAMA kanıtlı motorla yapılır.
    _motor = motor_zorla or _OCR_MOTOR
    if _motor == "winocr":
        try:
            return _ocr_kelimeler_winocr(img, esik, guven_yoksa_tut)
        except Exception as _we:
            print(f"[MASKE] [UYARI] WinOCR başarısız ({_we}) — Tesseract'a düşülüyor.",
                  flush=True)
    cfg = f"--psm {psm or AYAR['PSM']}"
    if tessdata_dir:
        cfg += f" --tessdata-dir {tessdata_dir}"
    veri = pytesseract.image_to_data(
        img, lang=AYAR["DIL"], config=cfg, output_type=pytesseract.Output.DICT
    )
    kelimeler = []
    n = len(veri["text"])
    for i in range(n):
        metin = (veri["text"][i] or "").strip()
        if not metin:
            continue
        try:
            guven = float(veri["conf"][i])
        except (ValueError, TypeError):
            # (M1, A5-O1) Güveni AYRIŞTIRILAMAYAN kelime geçişe göre yorumlanır:
            # tespitte elenir (eski davranış); kaçak ARAYAN doğrulama/tripwire
            # geçişinde (guven_yoksa_tut=True) TUTULUR — belirsizlik orada
            # lehte değil aleyhte yorumlanmalı (fail-closed, #14 ilkesi).
            if not guven_yoksa_tut:
                continue
            guven = esik
        if guven < esik:
            continue
        kelimeler.append({
            "metin": metin,
            "norm": _norm_anahtar(metin),
            "x": int(veri["left"][i]), "y": int(veri["top"][i]),
            "w": int(veri["width"][i]), "h": int(veri["height"][i]),
            "satir": (veri["block_num"][i], veri["par_num"][i], veri["line_num"][i]),
            "guven": guven,
        })
    return kelimeler, _satir_grupla(kelimeler)


def _ilac_barkodu_ean13(metin: str) -> bool:
    """(28 Tem) MATBU İLAÇ BARKODU MUAFİYETİ — yazıyla basılmış barkod numarası.

    SORUN (canlı, eczacı bildirdi): reçetenin "Barkodu" sütunundaki 13 haneli
    numara `uzun_zincir` (olası kaynaşık TC) sayılıp MASKELENİYOR, üstüne
    `ad_uzantisi` kutuyu sağa genişletip "Kullanım/Şekli" sütununu da yutuyor.
    Sonuç: sunucu barkodu OKUYAMIYOR → reçete doğru dolmuyor. (İki motorda da
    aynı; WinOCR'a özgü DEĞİL, eski davranış.)

    NEDEN MEVCUT MUAFİYET YETMİYOR: Y1 barkod muafiyeti pyzbar'ın barkodu
    GÖRÜNTÜDEN ÇÖZMESİNE bağlı (_ilac_barkod_bolgeleri). Matbu reçetede o
    sütunda çoğu zaman çizgili barkod YOK, sadece rakam yazıyor → çözülemiyor →
    muafiyet hiç ateşlenmiyor (korpusta ilac_barkod_korundu=0/19).

    KURAL (dar ve kanıta dayalı): tam 13 hane + GEÇERLİ EAN-13 sağlama +
    GS1 Türkiye öneki (868/869). TC 11 hanedir, EAN-13 olamaz.
    ⚠️ FAIL-CLOSED FRENİ: zincir içinde TC sağlamasını geçen 11 haneli bir
    pencere VARSA muafiyet UYGULANMAZ — maskeleme kazanır. Yani "hem geçerli
    ilaç barkodu hem içinde geçerli TC" durumunda güvenli taraf seçilir."""
    r = "".join(c for c in _rakam_temizle(metin) if c.isdigit())
    if len(r) < 13:
        return False
    # PENCERE TARAMASI: zincir tam 13 hane olmayabilir — OCR bitişik rakamları
    # (kutu adedi "2", doz "1" vb.) barkoda KAYNAŞTIRABİLİR. Sentetik ölçümde
    # tam-13 şartı yüzünden "2 8699717010093" (14 hane) muafiyet dışı kalıp
    # maskeleniyordu. Bu yüzden zincir içinde GEÇERLİ bir EAN-13 penceresi aranır.
    def _ean13(p):
        if not p.startswith(("868", "869")):
            return False
        toplam = sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(p[:12]))
        return (10 - (toplam % 10)) % 10 == int(p[12])
    if not any(_ean13(r[i:i + 13]) for i in range(len(r) - 12)):
        return False
    try:
        if _cs11_pencere_var(r):      # içinde geçerli TC penceresi → maskele
            return False
    except Exception:
        return False                  # şüphede maskeleme yönü
    return True


def _satir_grupla(kelimeler):
    """GÖRSEL satır gruplama (tesseract'ın satırı DEĞİL): psm3 geniş boşluğu
    ayrı sütun bloğu sayıp aynı hizadaki etiket-değeri koparabiliyor
    (2. tur: kolonsuz "Hasta   MELEK ÖZKAN"). Y-merkezine göre kümele;
    sütun kanaması zaten SUTUN_BOSLUK freniyle engelli.
    (M1) _ocr_kelimeler'den ayrıldı — şerit-birleşimli doğrulama OCR'ı
    (_dogrulama_ocr) birleşik kelime listesini aynı kuralla gruplayabilsin."""
    satirlar = {}
    for k in sorted(kelimeler, key=lambda t: (t["y"] + t["h"] / 2, t["x"])):
        yc, hh = k["y"] + k["h"] / 2, k["h"]
        yerlesti = False
        for anahtar, liste in satirlar.items():
            ort_yc = sum(t["y"] + t["h"] / 2 for t in liste) / len(liste)
            ort_h = sum(t["h"] for t in liste) / len(liste)
            if abs(yc - ort_yc) <= 0.6 * max(hh, ort_h):
                liste.append(k)
                yerlesti = True
                break
        if not yerlesti:
            satirlar[len(satirlar)] = [k]
    for liste in satirlar.values():
        liste.sort(key=lambda t: t["x"])
    return satirlar


# (M1 FIX-K2) Doğrulama şerit parametreleri: tesseract'ın TAM-SAYFA düzen
# analizi büyük sayfada küçük puntolu izole satırı ATLIYOR (sentetik E ölçümü:
# 4800px sayfada 20px'lik TC satırı tam-sayfa geçişte hiç kelime üretmedi,
# aynı satır tam-genişlik şeritte %89-96 güvenle okundu). Doğrulama bu yüzden
# tam çözünürlükte YATAY ŞERİT BİRLEŞİMİ olarak koşar. Şeritler örtüşür ki
# şerit sınırına denk gelen satır en az bir şeritte bütün görünsün.
_DOGRULAMA_SERIT_YUK = 1200
_DOGRULAMA_SERIT_ADIM = 900     # örtüşme = YUK - ADIM = 300 px

# (29 Tem) DOĞRULAMA MOTORU — TESPİTTEN BAĞIMSIZ, BİLİNÇLİ SABİT.
# Tespit hızlı motorla (WinOCR) koşabilir; doğrulama/tripwire ise küçük puntoyu
# okuduğu ÖLÇÜLMÜŞ motorla koşar. Aksi halde iki katman aynı körlüğü paylaşır ve
# kaçak hiçbir kapıya takılmaz (28 Tem'de tam olarak bu oldu; bkz. _ocr_kelimeler
# içindeki K2 REGRESYONU notu). Bu, "farklı-model çapraz doğrulama" ilkesinin
# aynısıdır (karma2400 gerekçesi, madde -35 ③).
# ⚠️ Bunu "hız için" WinOCR'a çevirmek fail-closed zarfını deler — çevirme.
# Ölçüm gerektiren bir değişiklik yapılacaksa sentetik E vakası (kucuk_tc_deger
# kaplaması) ve korpus kararları KANIT olarak sunulmalıdır.
_DOGRULAMA_MOTORU = os.getenv("REOTA_DOGRULAMA_MOTORU", "tesseract").strip().lower()


def _dogrulama_ocr(img: Image.Image, psm: str = "11", min_guven: float = None):
    """(M1 FIX-K2) Doğrulama/tripwire OCR'ı — tam çözünürlük + şerit birleşimi.
    Dönen: (kelimeler, satirlar) — _ocr_kelimeler ile aynı biçim.
    Küçük sayfada (tek şeride sığan) davranış tek geçiştir. Büyük sayfada
    örtüşen yatay şeritler ayrı ayrı OCR'lanır, kelime kutuları sayfa uzayına
    ofsetlenir, örtüşme bölgesindeki çift okumalar (aynı metin ≈ aynı kutu)
    ayıklanır ve satır gruplaması birleşik liste üzerinde yeniden yapılır.
    Güveni ayrıştırılamayan kelime bu geçişte TUTULUR (A5-O1, fail-closed)."""
    esik = AYAR["DOGRULAMA_MIN_GUVEN"] if min_guven is None else min_guven
    W, H = img.size
    if H <= _DOGRULAMA_SERIT_YUK + _DOGRULAMA_SERIT_ADIM // 2:
        return _ocr_kelimeler(img, psm=psm, min_guven=esik,
                              guven_yoksa_tut=True,
                              motor_zorla=_DOGRULAMA_MOTORU)
    # Şerit ofsetlerini önceden hesapla — üst→alt sıra DEĞİŞMEZ.
    ofsetler = []
    y0 = 0
    while True:
        y1 = min(H, y0 + _DOGRULAMA_SERIT_YUK)
        ofsetler.append((y0, y1))
        if y1 >= H:
            break
        y0 += _DOGRULAMA_SERIT_ADIM

    def _serit_ocr(oy):
        _y0, _y1 = oy
        kel, _ = _ocr_kelimeler(img.crop((0, _y0, W, _y1)), psm=psm,
                                min_guven=esik, guven_yoksa_tut=True,
                                motor_zorla=_DOGRULAMA_MOTORU)
        for k in kel:
            k["y"] += _y0
        return kel

    # (M1 v3.11 hız) Şeritler BAĞIMSIZ → çok çekirdekli makinede PARALEL OCR.
    # pytesseract her çağrıda ayrı tesseract süreci (benzersiz temp) kurar →
    # thread-güvenli; _ocr_kelimeler paylaşılan durum tutmaz. Çıktı BİT-BİREBİR:
    # sonuçlar şerit sırasında (üst→alt) birleştirilir, dedup sırası seri
    # sürümle AYNI (üstteki şerit kelimeyi önce sahiplenir). Aynı çözünürlük,
    # aynı şeritler, aynı sonuç — yalnızca duvar-saati kısalır (fail-closed zarf
    # DEĞİŞMEZ; K2 tam-çözünürlük şerit güvencesi aynen korunur).
    if len(ofsetler) > 1 and _PARALEL_SEMBOL:
        # (thread-güvenlik) Eş-zamanlı img.crop() PIL'de self.load() tetikler;
        # görüntü henüz materialize edilmemişse paralel lazy-load YARIŞI olabilir.
        # Bugünkü çağıranlar (maskele → _maskeleri_ciz/img.copy, tc_izi_var_mi →
        # _goruntu_hazirla) görüntüyü zaten yüklüyor → yarış tetiklenmiyor; bu
        # satır o bağımlılığı ÇAĞIRANDAN BAĞIMSIZ kesin kapatır. Idempotent:
        # yüklüyse no-op, çıktı bit-birebir (adversarial inceleme, kenar-durum).
        img.load()
        with ThreadPoolExecutor(
                max_workers=min(len(ofsetler), os.cpu_count() or 1)) as _sh:
            serit_sonuc = list(_sh.map(_serit_ocr, ofsetler))
    else:
        serit_sonuc = [_serit_ocr(oy) for oy in ofsetler]

    kelimeler, gorulen = [], set()
    for kel in serit_sonuc:
        for k in kel:
            # çift okuma ayıklama: aynı norm + ~aynı kutu (8px kovası)
            anahtar = (k["norm"], k["x"] // 8, k["y"] // 8, k["w"] // 8)
            if anahtar in gorulen:
                continue
            gorulen.add(anahtar)
            kelimeler.append(k)
    return kelimeler, _satir_grupla(kelimeler)


def _satir_yuksekligi(satir_kelimeleri) -> float:
    yl = sorted(k["h"] for k in satir_kelimeleri)
    return float(yl[len(yl) // 2]) if yl else 20.0


# ══════════════════════════════════════════════════════════════════
# Detektör 1 — rakam dizileri (checksum'suz) + kısmi TC
# ══════════════════════════════════════════════════════════════════
_TARIH_SAAT_RE = re.compile(
    r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}(\s+\d{1,2}[:.]\d{2}(:\d{2})?)?$"
)


def _tarih_saat_mi(metin: str) -> bool:
    """'01.07.2026' / '01.07.2026 14:52' tarzı tarih(+saat) mi?
    Kalibrasyon 1. tur: tarih+saat 12 haneye ulaşıp TC sanılıyordu."""
    return bool(_TARIH_SAAT_RE.fullmatch(metin.strip()))


def _stop_mu(norm_kelime: str) -> bool:
    """Değer bölgesini durduran kelime mi? OCR bozması için bulanık da bakar
    ('Reçete'→'Regete' okununca durdurucu kaçmasın — sütun kanaması freni)."""
    if not norm_kelime:
        return False
    if norm_kelime in _DEGER_DURDUR:
        return True
    if len(norm_kelime) >= 5:
        for s in _DEGER_DURDUR:
            if len(s) >= 5 and abs(len(s) - len(norm_kelime)) <= 2 and \
               SequenceMatcher(None, norm_kelime, s).ratio() >= 0.86:
                return True
    return False


def _rakamimsi(k) -> bool:
    t = _rakam_temizle(k["metin"])
    if not t:
        return False
    r = sum(c.isdigit() for c in t)
    return (r / len(t)) >= 0.6


def _dizi_tc_mi(zincir_metin: str, coklu_token: bool = False):
    """Birleşik zincir metni TC adayı mı? Dönen 4'lü:
    (aday_mi, rakam_sayisi, checksum_istatistigi, uzun_mu).
    coklu_token: zincir birden çok kelimeden mi birleştirildi? (#4)

    (M1 FIX-K1) ≥13 haneli zincirler artık MUAF DEĞİL, MASKELENİR:
    13/14 haneli kimlik zincirleri (TC + kaynaşık yaş/sıra/protokol hanesi,
    OCR artefaktlı 13'lük) eski kuralda hiç maskelenmiyordu ve doğrulama da
    aynı yük fonksiyonunu kullandığı için karar GONDER kalıyordu (A5-K1).
    Yeni kural: uzunluk penceresi 10+ (üst sınır yok). ≥13'lük zincir
    "uzun_zincir" olarak işaretlenir:
      * MASKELENİR (fail-closed — kimlik olabilir),
      * ama tek başına GONDER kararını AÇAMAZ (tc_dizisi sinyali sayılmaz;
        GONDERME→GONDER dönüşü yasağı — korpus regresyon güvencesi),
      * ilaç barkodu METNİ ise _ilac_barkodu_mu pozitif-kanıt kapısı
        (çözülmüş TC'siz EAN-13 komşuluğu + payload eşleşmesi) onu maske
        listesinden ayıklar — 24 Tem yapısı aynen korunur, yalnız
        "hangi uzunluk bu kapıya girer" genişledi (10-12 → 10+).
    Eski #4 istisnası (çok-tokenli 13'lük + checksum penceresi → tc_dizisi)
    BİREBİR korunur: o zincirler sinyal sayılmaya devam eder."""
    t = _rakam_temizle(zincir_metin)
    rakamlar = "".join(c for c in t if c.isdigit())
    L = len(rakamlar)
    fazla = len(t) - L
    if L == 13 and fazla == 0 and coklu_token and \
            any(tc_checksum_gecerli(rakamlar[i:i + 11]) for i in range(3)):
        # (#4, eski yol) Birleştirilmiş 13'lük + checksum penceresi → TC.
        return True, L, True, False
    if AYAR["TC_MIN_HANE"] <= L <= AYAR["TC_MAX_HANE"] and fazla <= AYAR["TC_HARF_TOLERANS"]:
        return True, L, (L == 11 and tc_checksum_gecerli(rakamlar)), False
    if L > AYAR["TC_MAX_HANE"] and fazla <= AYAR["TC_HARF_TOLERANS"]:
        # (M1 FIX-K1) ≥13 hane: fail-closed maskele ("uzun_zincir").
        return True, L, _cs11_pencere_var(rakamlar), True
    return False, L, False, False


_YILDIZ_KAR = "*xX×•·∗✱"
_YILDIZ_DIZI = re.compile(r"[\*xX×•·∗✱]{2,}")


def _kismi_tc_mi(zincir_metin: str) -> bool:
    """'238******70' tarzı kısmen yıldızlı TC. Yıldız/nokta karışımı +
    başta/sonda rakam grubu.

    ⚠️ (29 Tem 2026) YILDIZLAR BİTİŞİK OLMALI — sahada yakalanan aşırı-maskeleme:
    eski ilk kural yalnız SAYIYORDU (≥2 yıldız + ≥2 rakam + toplam ≥6). OCR iki
    komşu DOZ değerini tek zincirde birleştirdiğinde ("2x1" + "2x1" → "2x12x1")
    x=2, rakam=4, toplam=6 çıkıyor ve kural "kısmi TC" sanıp ilacın KULLANIM
    ŞEKLİ SATIRINI maskeliyordu. Kullanıcı iki reçete üst üste bunu bildirdi
    (log: kismi_tc@(391,1007,321,40), 3. ilacın doz satırı).
    Gerçek kısmi TC'de yıldızlar BİTİŞİK bir blok oluşturur ('238******70');
    dozda ise x'ler rakamlarla ayrılır ('2x12x1'). Ayrım buraya yazıldı.
    Bu bir GEVŞETME DEĞİL nişan düzeltmesidir: bitişik yıldız bloğu şartı
    gerçek kısmi-TC desenini aynen yakalar, dozu artık yakalamaz.
    """
    s = zincir_metin.replace(" ", "")
    if not _YILDIZ_DIZI.search(s):
        return False                      # bitişik yıldız bloğu yok → kısmi TC değil
    yildiz = sum(1 for c in s if c in _YILDIZ_KAR)
    rakam = sum(1 for c in s if c.isdigit())
    if yildiz >= 2 and rakam >= 2 and (yildiz + rakam) >= 6:
        return True
    return bool(re.search(r"\d{2,4}\s*[\*xX×•·∗✱]{2,}\s*\d{1,4}", zincir_metin))


def _x_yildizli(metin: str) -> bool:
    """(#13) '238xxxxxx70' / 'xxxxxx' tarzı, OCR'ın '*'ı x/X okuduğu kısmi-TC
    parçası mı? SIKI şartlar — doz/serbest metin yanlış tetiklenmesin:
    ≥2 x/X, x dışında HİÇ harf yok, ve (≥1 rakam VEYA ≥3 x). 'exp', 'Rx',
    'xx' elenir; '2x1' zaten _rakamimsi ile zincire girer (davranış değişmez)."""
    x = sum(1 for c in metin if c in "xX")
    if x < 2:
        return False
    if any(c.isalpha() and c not in "xX" for c in metin):
        return False
    # (29 Tem) BİTİŞİKLİK ŞARTI — _kismi_tc_mi ile aynı gerekçe: gerçek kısmi
    # TC'de x'ler bitişik blok ('238xxxxxx70'), dozda rakamla ayrık ('2x1x1').
    # Bu şart olmadan '2x1x1' gibi doz yazımları kısmi-TC sanılıp maskeleniyordu.
    if not re.search(r"[xX]{2,}", metin):
        return False
    rakam = sum(1 for c in metin if c.isdigit())
    return rakam > 0 or x >= 3


def _zincir_uygun(k) -> bool:
    return _rakamimsi(k) or any(c in "*×•·∗✱" for c in k["metin"]) \
        or _x_yildizli(k["metin"])


def _yildiz_kalinti(v_satirlar_):
    """Maske sonrası hâlâ görünen '**'li+rakamlı kelimeler (yarım kalmış
    kısmi-TC). Serbest 'x' hariç ('2x1' dozu tetiklemesin) ama x-maskeli
    kısmi-TC deseni (_x_yildizli, #13) dahil.
    (M1, A5-O7) maskele() içindeki kapanıştan MODÜL seviyesine taşındı —
    davranış birebir; artık sunucu tripwire'ı (tc_izi_var_mi) ve ölçüm
    betikleri de aynı denetimi koşabiliyor."""
    bul = []
    for kl in v_satirlar_.values():
        for t in kl:
            yil = sum(1 for c in t["metin"] if c in "*×•·∗✱")
            if (yil >= 2 and any(c.isdigit() for c in t["metin"])) \
                    or _x_yildizli(t["metin"]):
                bul.append({"kutu": (t["x"], t["y"], t["w"], t["h"]),
                            "tur": "kismi_tc"})
    return bul


def _rakam_zincirleri(satirlar):
    """Aynı satırdaki bitişik rakamımsı/yıldızlı kelimeleri zincirle; TC /
    kısmi-TC kurallarından geçir. Kalibrasyon 1. tur düzeltmeleri:
    (a) tarih+saat zinciri TC sayılmaz, (b) DIPLOMA/TESIS/PROTOKOL... öncüllü
    zincirler atlanır (lazım olan numaralar), (c) TC'den sonra aynı satırda
    harfli kelimeler varsa (e-reçete '12345678901 / AD SOYAD' düzeni) maske
    isme UZATILIR — 1. turun en kritik kaçağı buydu."""
    bulunanlar = []
    for kel in satirlar.values():
        lh = _satir_yuksekligi(kel)
        n = len(kel)
        i = 0
        while i < n:
            if not _zincir_uygun(kel[i]):
                i += 1
                continue
            # zinciri büyüt
            j = i
            while j + 1 < n and _zincir_uygun(kel[j + 1]):
                onceki = kel[j]
                ort_kar = max(onceki["w"] / max(len(onceki["metin"]), 1), 6)
                if kel[j + 1]["x"] - (onceki["x"] + onceki["w"]) > \
                   AYAR["ZINCIR_BOSLUK_KATSAYI"] * ort_kar:
                    break
                j += 1
            zincir = kel[i:j + 1]
            metin = " ".join(t["metin"] for t in zincir)

            oncul_yasak = any(kel[p]["norm"] in _ZINCIR_ONCUL_YASAK
                              for p in range(max(0, i - 3), i))
            if oncul_yasak:
                # (#5) Hastane/MEDULA pratiğinde 'Dosya/Protokol/Takip No'
                # alanına HASTANIN TC'si basılabiliyor. TC checksum'ı geçen
                # 11 haneli ALT-PENCERE içeren dizi öncül yasağından MUAF
                # tutulur ve maskelenir — checksum maskeyi yalnız GENİŞLETİR,
                # daraltmaz. (M1: eski kural yalnız tam-11 diziye bakıyordu;
                # K1 ile ≥13'lük kaynaşık TC de yakalansın diye pencere
                # taramasına genişletildi. Diploma/tescil/tesis numaraları
                # checksum'lu değildir; kalibrasyon 1. tur koruması bozulmaz.)
                r11 = "".join(c for c in _rakam_temizle(metin) if c.isdigit())
                if _cs11_pencere_var(r11):
                    oncul_yasak = False
            if not oncul_yasak and not _tarih_saat_mi(metin):
                aday, L, cs, uzun = _dizi_tc_mi(metin, coklu_token=(len(zincir) > 1))
                kismi = (not aday) and _kismi_tc_mi(metin)
                # (28 Tem) Matbu ilaç barkodu (13 hane + EAN-13 sağlama + 868/869)
                # maskelenmez: iş verisidir, sunucu MEDULA'ya yazmak için okur.
                # İçinde geçerli TC penceresi varsa muafiyet düşer (yukarı bak).
                if (aday or kismi) and _ilac_barkodu_ean13(metin):
                    aday = kismi = False
                if aday or kismi:
                    x1 = min(t["x"] for t in zincir)
                    y1 = min(t["y"] for t in zincir)
                    x2 = max(t["x"] + t["w"] for t in zincir)
                    y2 = max(t["y"] + t["h"] for t in zincir)
                    # (M1 FIX-K1) uzun_zincir: maskelenir ama tc_dizisi
                    # SİNYALİ sayılmaz (GONDERME→GONDER dönüşü yasağı).
                    tur = ("uzun_zincir" if uzun else "tc_dizisi") if aday else "kismi_tc"

                    # ── AD UZANTISI: TC'den sonra aynı satırda isim varsa ──
                    uzanti, q, prev = [], j + 1, zincir[-1]
                    while q < n and len(uzanti) < 5:
                        t = kel[q]
                        if t["x"] - (prev["x"] + prev["w"]) > AYAR["SUTUN_BOSLUK_ORAN"] * lh:
                            break  # sütun sınırı
                        nk = t["norm"]
                        if _stop_mu(nk):
                            break
                        harf = sum(c.isalpha() for c in t["metin"])
                        if t["metin"].strip() in ("/", "-", "|") or harf >= 2:
                            uzanti.append(t)
                            prev = t
                            q += 1
                            continue
                        break
                    if any(sum(c.isalpha() for c in t["metin"]) >= 2 for t in uzanti):
                        # (v3.9 KAT5 iş-1) Ad-uzantısı kuyruk payı da son-kelime
                        # genişliğine bağlı (gerekçe: _etiket_maskeleri'ndeki
                        # etiket:ad notu): soluk soyad kuyruğu sabit 1.5×lh payı
                        # aşabiliyor (sentetik F2 kaplama 0.37). En geniş harfli
                        # uzantı kelimesi taban alınır; max() yalnız genişletir.
                        ad_w = max(t["w"] for t in uzanti
                                   if sum(c.isalpha() for c in t["metin"]) >= 2)
                        x2 = max(x2, max(t["x"] + t["w"] for t in uzanti)) \
                            + max(AYAR["AD_KUYRUK_ORAN"] * lh, ad_w)
                        y1 = min(y1, min(t["y"] for t in uzanti))
                        y2 = max(y2, max(t["y"] + t["h"] for t in uzanti))
                        tur += "+ad_uzantisi"

                    # "rakamlar": zincirin ham rakamları — ilaç barkodu metni
                    # koruması (_ilac_barkodu_mu) çözülmüş EAN-13 payload'ıyla
                    # KARŞILAŞTIRMAK için kullanır. Maske kararına etkisi yoktur.
                    bulunanlar.append({"kutu": (x1, y1, x2 - x1, y2 - y1),
                                       "tur": tur, "hane": L, "checksum": cs,
                                       "rakamlar": "".join(
                                           c for c in _rakam_temizle(metin)
                                           if c.isdigit())})
            i = j + 1
    return bulunanlar


_TARIH_TOKEN_RE = re.compile(r"\d{1,2}[./-]\d{1,2}[./-]\d{2,4}")
_DOGUM_SONRASI_DUR = _DEGER_DURDUR - {"TARIH", "TARIHI", "TURU"}


_ESKI_TARIH_YIL_PAYI = 5     # bugünden bu kadar yıl öncesi "doğum tarihi" sayılır
_TARIH_DESEN = re.compile(r"\b(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{4})\b")


def _eski_tarih_maskeleri(satirlar):
    """(28 Tem) ETİKETTEN BAĞIMSIZ DOĞUM TARİHİ AĞI.

    KAÇAK (canlı, eczacı bildirdi): "Doğum Tarihi" etiketinin ÜZERİNDEN kâğıt
    kırışığı/çizgi geçince OCR etiketi bozuk okuyor → _dogum_tarih_maskeleri'nin
    çapası da, konum yedeği de düşüyor → doğum tarihi AÇIK gidiyor ve reçete
    GÖNDERİLİYOR (sentetik olarak yeniden üretildi: 'cizgi' vakası).
    Etiket okunamadığında bugün hiçbir yedek YOK.

    KURAL: gg.aa.yyyy biçimli tarihlerde YIL bugünden ≥5 yıl eskiyse maskele.
    Gerekçe: reçete/düzenleme/rapor tarihleri GÜNCELdir (bu yıl veya geçen yıl);
    5+ yıl eski bir tarih matbu reçetede pratikte DOĞUM TARİHİDİR. Reçete
    tarihi (ör. 11.07.2026) bu ağa TAKILMAZ.
    Fazladan maskeleme yönü KVKK'da güvenli taraftır; iş verisi kaybı riski
    yıl payıyla (5) sınırlanmıştır."""
    try:
        bu_yil = time.localtime().tm_year
    except Exception:
        return []
    esik = bu_yil - _ESKI_TARIH_YIL_PAYI
    bul = []
    for kel in satirlar.values():
        for t in kel:
            m = _TARIH_DESEN.search(t["metin"] or "")
            if not m:
                continue
            try:
                gun, ay, yil = int(m.group(1)), int(m.group(2)), int(m.group(3))
            except Exception:
                continue
            if not (1 <= gun <= 31 and 1 <= ay <= 12):
                continue
            if not (1900 <= yil <= esik):
                continue          # güncel tarih (reçete/rapor) → DOKUNMA
            p = 0.25 * max(t["h"], 1)
            bul.append({"kutu": (t["x"] - p, t["y"] - p,
                                 t["w"] + 2 * p, t["h"] + 2 * p),
                        "tur": "eski_tarih"})
    return bul


def _dogum_tarih_maskeleri(satirlar):
    """v3.2 — BÖLGE tabanlı doğum ağı: satırda doğum çapası bulunduysa
    (exact / DOG* önek / fuzzy / "DO*+Tarihi" çifti), çapa zincirinin
    (etiket + Tarihi/Yeri + ':') SAĞINDAKİ DEĞER BÖLGESİNİN TAMAMI maskelenir
    — tarih deseninin OCR'da nasıl bozulduğundan bağımsız. Sınırlar:
    durdurucu kelime (sağ sütun 'Reçete/Protokol...') veya 12×lh tavanı.
    'Düzenleme Tarihi' (DU*) ve 'Reçete Tarihi' (R*) kapsam dışı."""
    bul = []
    for kel in satirlar.values():
        lh = _satir_yuksekligi(kel)
        n = len(kel)
        d_idx = None
        for idx, t in enumerate(kel):
            nk = t["norm"]
            if nk in ("DOGUM", "DOG", "DGM", "DOGUMTARIHI"):
                d_idx = idx
                break
            if nk.startswith("DOG") and nk not in ("DOGRU", "DOGRULAMA") and len(nk) <= 8:
                d_idx = idx
                break
            if len(nk) >= 4 and nk not in _FUZZY_YASAK and \
               SequenceMatcher(None, nk, "DOGUM").ratio() >= 0.78:
                d_idx = idx
                break
        if d_idx is None:
            # "DO* + Tarihi" çifti — 'Doğum' ağır bozulsa bile yakalar
            for idx in range(n - 1):
                a, b = kel[idx]["norm"], kel[idx + 1]["norm"]
                if a.startswith("DO") and 2 <= len(a) <= 7 and a not in ("DOZ",) and \
                   len(b) >= 5 and SequenceMatcher(None, b, "TARIHI").ratio() >= 0.8:
                    d_idx = idx
                    break
        if d_idx is None:
            continue

        capa = kel[d_idx]
        lh_gap = max(lh, float(capa["h"]))
        # çapa zinciri: etiketin devamı (Tarihi/Yeri/Tarih + noktalama)
        j = d_idx + 1
        zincir_son = capa
        while j < n:
            nk = kel[j]["norm"]
            devam = (nk == "") or nk in ("YERI", "TARIH") or \
                (len(nk) >= 4 and SequenceMatcher(None, nk, "TARIHI").ratio() >= 0.75)
            if not devam:
                break
            zincir_son = kel[j]
            j += 1
        # değer bölgesi sınırı: durdurucu ya da 12×lh tavanı
        x1 = zincir_son["x"] + zincir_son["w"] + 0.25 * lh_gap
        x2_tavan = x1 + 12 * lh_gap
        x2 = x2_tavan
        # (M1, A5-D4) kel.index(t) DEĞER eşitliğine bakıyordu; değer-eş iki
        # kelime varsa yanlış indeks incelenirdi. enumerate ile kimlik doğru.
        for t_idx, t in enumerate(kel[j:], start=j):
            if _stop_mu(t["norm"]) or _aile_baslangici_mi(kel, t_idx):
                x2 = min(x2, t["x"] - 0.25 * lh_gap)
                break
        # v3.4: değer bölgesinde gerçekten tarih/rakam var mı? Yoksa (boş alan /
        # sonraki etikete kadar metin yok) GENİŞ bant BASMA — yanlış-pozitif önle.
        deger_var = any(
            (t["x"] >= x1 - lh_gap) and (t["x"] <= x2 + lh_gap) and
            (any(c.isdigit() for c in t["metin"]))
            for kk in satirlar.values() for t in kk
            if abs((t["y"] + t["h"] / 2) - (capa["y"] + capa["h"] / 2)) <= 0.8 * lh_gap
        )
        if not deger_var:
            continue
        p = 0.35 * lh_gap
        bul.append({"kutu": (x1, capa["y"] - p, max(x2 - x1, lh_gap),
                             capa["h"] + 2 * p),
                    "tur": "dogum_tarih"})
    return bul


def _konum_dogum_maskeleri(satirlar, tc_kutulari):
    """v3.3 — KONUM tabanlı doğum ağı: 'Doğum' kelimesi OCR'dan düşse bile
    çalışır. Matbu kimlik bloğunda sıra sabittir: Ad → TC → DOĞUM → Kurum.
    Bir TC satırının (tam VEYA kısmi) HEMEN ALTINDAKİ (≈1 satır) ve onunla
    X-HİZASI tutan satır doğum satırıdır. O satırdaki tarih deseni maskelenir;
    tarih OCR'dan düşmüşse aynı hizaya kör bant. Sağ sütun 'Reçete Tarihi'
    x-hizası tutmadığı için doğal olarak dışarıda kalır."""
    if not tc_kutulari:
        return []
    # satırları y-merkezine göre sırala
    sat_list = []
    for liste in satirlar.values():
        if liste:
            yc = sum(t["y"] + t["h"] / 2 for t in liste) / len(liste)
            sat_list.append((yc, liste))
    sat_list.sort(key=lambda p: p[0])

    bul = []
    for tk in tc_kutulari:
        tx, ty, tw, th = tk["kutu"]
        tc_yc = ty + th / 2
        tc_sol = tx
        # TC'nin hemen altındaki ilk satırı bul (y farkı 0.5–2.5 satır)
        for yc, liste in sat_list:
            df = yc - tc_yc
            if df <= 0.4 * th:
                continue
            if df > 3.0 * th:
                break
            # bu satır TC ile hizalı mı? (satırın bir tokeni TC sol-x'ine yakın başlıyor)
            sat_sol = min(t["x"] for t in liste)
            hizali = abs(sat_sol - tc_sol) <= 3.0 * th or \
                any(abs(t["x"] - tc_sol) <= 2.5 * th for t in liste)
            if not hizali:
                continue
            # durdurucu: satır bir sonraki alan etiketiyle başlıyorsa (Kurum/SG) yine de
            # tarih ararız ama kör bant basmayız
            lh = _satir_yuksekligi(liste)
            # Kör bant KALDIRILDI (v3.4): altında tarih OLMAYAN
            # satırlarda boş yere karalıyordu. Artık YALNIZ gerçek tarih deseni
            # maskelenir. Tarih hiç okunamadıysa (aşırı silik) maske de yok —
            # zaten OCR/model/insan da okuyamaz; panel katmanı yedek (Parça 3).
            tarih_tok = [t for t in liste
                         if _TARIH_TOKEN_RE.search(t["metin"])
                         and abs(t["x"] - tc_sol) <= 6.0 * th]  # sağ sütunu ele
            for t in tarih_tok:
                p = 0.3 * lh
                bul.append({"kutu": (t["x"] - p, t["y"] - p,
                                     t["w"] + 2 * p, t["h"] + 2 * p),
                            "tur": "dogum_konum"})
            if tarih_tok:
                break  # bu TC için sadece ilk (tarihli) alt-satır
    return bul


# ══════════════════════════════════════════════════════════════════
# Detektör 2 — etiket → değer bölgesi
# ══════════════════════════════════════════════════════════════════
def _aile_baslangici_mi(kelimeler, i) -> bool:
    """i indeksindeki kelime herhangi bir ailenin başlangıcıyla eşleşiyor mu?
    (değer bölgesini durdurmak için kullanılır)."""
    for _, dizi in _TUM_AILELER:
        if i + len(dizi) <= len(kelimeler):
            if all(_token_fuzzy_esit(kelimeler[i + j]["norm"], dizi[j])
                   for j in range(len(dizi))):
                return True
    return False


# İki-nokta ŞARTI olan tek-kelimelik riskli etiketler (kalibrasyon 1. tur:
# "HASTA REÇETESİ" başlığı, "Hasta Tanı", "Hasta Bilgileri"... hepsi bunlar
# yüzünden yanlış ateşliyordu). "Hasta :" gibi gerçek etikette ':' vardır.
_TEK_RISKLI = {"HASTA", "ADI", "SOYADI", "TC", "ADRES", "ADRESI"}
# ':'süz de ateşleyebilenler (2. tur, kolonsuz sütunlu formlar) — ama yalnız
# değer GERÇEK bir isim/adres gibi görünüyorsa (aşağıdaki sıkı şartlarla).
# TC bilerek dışarıda: rakam zinciri onu zaten yakalar, "T.C. SAĞLIK" tuzağı kalksın.
_KOLONSUZ_IZINLI = {"HASTA", "ADI", "SOYADI", "ADRES", "ADRESI"}


def _iki_nokta_var(kel, i_son, n):
    """Etiketin son kelimesinde ':' var mı ya da hemen sonraki kelime ':' ile
    mi başlıyor?"""
    if any(c in ":：;" for c in kel[i_son]["metin"]):
        return True
    if i_son + 1 < n and kel[i_son + 1]["metin"].strip()[:1] in (":", "：", ";"):
        return True
    return False


def _etiket_maskeleri(satirlar):
    bulunanlar = []
    for kel in satirlar.values():
        lh = _satir_yuksekligi(kel)
        n = len(kel)
        i = 0
        while i < n:
            eslesen = None
            for tur, dizi in _TUM_AILELER:
                if i + len(dizi) > n:
                    continue
                if all(_token_fuzzy_esit(kel[i + j]["norm"], dizi[j])
                       for j in range(len(dizi))):
                    eslesen = (tur, len(dizi))
                    break
            if not eslesen:
                i += 1
                continue

            tur, uzunluk = eslesen
            # Negatif bağlam: etiketin ≤2 kelime öncesinde koruma kelimesi var mı?
            # (28 Tem KVKK FIX) Dizi zaten "HASTA"/"HASTANIN" ile BAŞLIYORSA
            # negatif-öncül UYGULANMAZ: ayırt edici kelime elimizde, öncüle
            # ihtiyaç yok. Kuralın varlık sebebi "Doktor Adı Soyadı"nı korumak
            # ("ADI","SOYADI" gibi ÖNEKSİZ dizilerde geçerli kalır).
            # KAÇAK: iki sütunlu matbu formda _satir_grupla yalnız y-merkezine
            # baktığı için SOLDAKİ kurum/doktor sütunu SAĞDAKİ hasta etiketinin
            # "öncülü" oluyordu → eşleşme iptal + `i += uzunluk` ile etiketin
            # ÜSTÜNDEN ATLANIYOR (ne maske, ne kör bant, ne sinyal) → hasta adı
            # AÇIK gidiyordu (28 Tem canlı kaçak; sentetik olarak yeniden üretildi).
            if dizi[0] not in ("HASTA", "HASTANIN") and \
               any(kel[j]["norm"] in _NEGATIF_ONCUL
                   for j in range(max(0, i - 2), i)):
                i += uzunluk
                continue
            # Tek-kelimelik riskli etiket: ':' varsa normal yol; ':' yoksa
            # yalnız _KOLONSUZ_IZINLI olanlar SIKI ŞARTLARLA devam eder
            # (2. tur: kolonsuz sütunlu formlar).
            kolonsuz_tek = False
            if uzunluk == 1 and dizi[0] in _TEK_RISKLI and \
               not _iki_nokta_var(kel, i + uzunluk - 1, n):
                if dizi[0] not in _KOLONSUZ_IZINLI:
                    i += uzunluk
                    continue
                kolonsuz_tek = True

            etiket_ilk, etiket_son = kel[i], kel[i + uzunluk - 1]
            # Boşluk sınırı için lh tabanı: küçük-harf ağırlıklı satırda medyan
            # yükseklik düşük çıkıp sınırı daraltıyordu (2. tur adres vakası) —
            # etiketin kendi glif yüksekliği taban alınır.
            lh_gap = max(lh, float(etiket_son["h"]))

            # Değer bölgesi: durdurucuya / aile başına / SÜTUN boşluğuna kadar.
            # İlk değere kadar geniş boşluk serbest (kolonsuz form), değer
            # İÇİNDE boşluk sıkı (sütun kanaması freni).
            j = i + uzunluk
            deger, onceki = [], etiket_son
            max_token = 10 if tur == "etiket:adres" else AYAR["MAX_DEGER_TOKEN"]
            while j < n and len(deger) < max_token:
                t = kel[j]
                ilk_deger = not any(d["norm"] for d in deger)
                if kolonsuz_tek and ilk_deger:
                    sinir = None   # kolonsuz düzenin doğası: solda yalnız etiket,
                                   # sağda değer bloğu — ilk sıçrama serbest.
                                   # Sütun koruması: durdurucular + değer-içi fren + tavan.
                else:
                    sinir = AYAR["ILK_DEGER_BOSLUK_ORAN"] if ilk_deger \
                        else AYAR["SUTUN_BOSLUK_ORAN"]
                if sinir is not None and \
                   t["x"] - (onceki["x"] + onceki["w"]) > sinir * lh_gap:
                    break  # sütun sınırı — sağdaki alana KANAMA yok (1. tur freni)
                nk = t["norm"]
                if _stop_mu(nk) or _aile_baslangici_mi(kel, j):
                    break
                deger.append(t)
                onceki = t
                j += 1
            deger_gercek = [d for d in deger if d["norm"]]

            # Kolonsuz tek-kelimelik etiket: değer GERÇEK isim/adres gibi
            # görünmüyorsa maske YOK (bant da yok) — "Hasta Tanı", başlıklar,
            # tablo sütunları böylece ölü kalır.
            if kolonsuz_tek:
                gecerli = False
                if deger_gercek:
                    ilk = deger_gercek[0]["metin"]
                    harf = sum(c.isalpha() for c in ilk)
                    rakam_var = any(c.isdigit() for c in ilk)
                    ilk_harf = next((c for c in ilk if c.isalpha()), "")
                    if harf >= 2 and not rakam_var:
                        if tur == "etiket:adres":
                            gecerli = True          # adres küçük harfle başlayabilir
                        elif ilk_harf and ilk_harf.isupper():
                            gecerli = True          # isimler büyük harfle başlar
                if not gecerli:
                    i = max(j, i + uzunluk)
                    continue

            # TC etiketi için DEĞERDE RAKAM ŞARTI: "T.C. SAĞLIK BAKANLIĞI"
            # gibi başlıklarda değer harf → maske yok (1. tur düzeltmesi).
            if tur == "etiket:tc" and deger_gercek and \
               not any(c.isdigit() or c in "*×•·∗✱" for d in deger_gercek for c in d["metin"]):
                i = max(j, i + uzunluk)
                continue

            px = AYAR["PAD_X_ORAN"] * lh
            py = AYAR["PAD_Y_ORAN"] * lh
            if deger_gercek:
                x1 = etiket_son["x"] + etiket_son["w"] + AYAR["DEGER_BOSLUK_ORAN"] * lh
                x2 = max(d["x"] + d["w"] for d in deger) + px
                if tur == "etiket:ad":
                    # (v3.9 KAT5 iş-1, task_a7a63c0d) Kuyruk payı SON-KELİME
                    # GENİŞLİĞİNE bağlandı: sabit 1.5×lh pay, OCR'ın TAMAMEN
                    # düşürdüğü (soluk basılmış) soyad kuyruğunu kapatamıyordu —
                    # sentetik F ölçümü: 113px kuyrukta son ~2 harf AÇIK
                    # (kaplama 0.47, son2harf 0.00 = kısmi kimlik sızıntısı).
                    # Düşen kelime tipik olarak okunan komşusu genişliğindedir;
                    # pay max() ile yalnız BÜYÜR (eski davranışın fail-closed
                    # süperseti), tavanı tek kelime genişliği. TC/barkod/ilaç
                    # alanına taşma yok (sentetik C barkod + F ilaç satırı kanıtı;
                    # korpus 19/19 karar+korunan_barkod değişmedi).
                    x2 += max(AYAR["AD_KUYRUK_ORAN"] * lh,
                              max(d["w"] for d in deger_gercek))
                y1 = min(min(d["y"] for d in deger), etiket_son["y"]) - py
                y2 = max(max(d["y"] + d["h"] for d in deger),
                         etiket_son["y"] + etiket_son["h"]) + py
                bulunanlar.append({"kutu": (int(x1), int(y1),
                                            int(x2 - x1), int(y2 - y1)),
                                   "tur": tur, "kip": "sag"})
            elif AYAR["ALT_MOD_ACIK"]:
                # Sağda OKUNABİLİR değer yok. İki ihtimal var ve hangisi
                # olduğunu bilemeyiz: (a) değer sağda ama silik/düşük güvenle
                # OCR'dan düştü (1. tur kaçağı), (b) tablo düzeni, değer altta.
                # → İKİSİNİ DE maskele: sağa kör bant + alt bant. Boş alanı
                # karalamak zararsız; kimliği açık bırakmak değil.
                y1s = etiket_son["y"] - py
                y2s = etiket_son["y"] + etiket_son["h"] + py
                x1s = etiket_son["x"] + etiket_son["w"] + AYAR["DEGER_BOSLUK_ORAN"] * lh
                bulunanlar.append({"kutu": (int(x1s), int(y1s),
                                            int(AYAR["SAG_BANT_ORAN"] * lh),
                                            int(y2s - y1s)),
                                   "tur": tur, "kip": "sag_bant"})
                gen = max((etiket_son["x"] + etiket_son["w"]) - etiket_ilk["x"], lh) \
                    * AYAR["ALT_MOD_GENISLIK_ORAN"]
                x1 = etiket_ilk["x"] - px
                y1 = etiket_son["y"] + etiket_son["h"] + py * 0.5
                bulunanlar.append({"kutu": (int(x1), int(y1), int(gen),
                                            int(AYAR["ALT_SATIR_YUK_ORAN"] * lh)),
                                   "tur": tur, "kip": "alt"})
            i = max(j, i + uzunluk)
    return bulunanlar


# ══════════════════════════════════════════════════════════════════
# Detektör 3 — semboller (QR / 1D / karekod)
# ══════════════════════════════════════════════════════════════════
def _payload_tc_iceriyor_mu(payload: str) -> bool:
    """Sembol içeriğinde TC izi var mı?
    (a) 10-12 haneli rakam koşusu (checksum'suz — eski kural, aynen korunur);
    (b) (M1 FIX-Y2) DAHA UZUN koşuların İÇİNDE alt-pencere TC: >12 haneli her
        koşu 11'lik kayan pencereyle taranır, TC checksum'ı geçen pencere
        varsa sembol TC'li sayılır. Eski kural maksimal-koşu eşleşmesiydi;
        'kurumkodu+TC+takipno' gibi ayraçsız birleşik yükte TC görünmez
        kalıyordu (A5-Y2, sentetik D1). Kural yalnız GENİŞLETİR: eski True
        dönen her yük yine True döner (fail-closed süperset).
        Not: 13 haneli EAN-13 yükleri checksum penceresi geçmedikçe False
        kalır → 'birak(ilac)' kararı artık gerçek bir kontrole dayanır."""
    temiz = _rakam_temizle(payload)
    for m in re.finditer(r"\d{9,14}", temiz):
        L = len(m.group(0))
        if AYAR["TC_MIN_HANE"] <= L <= AYAR["TC_MAX_HANE"]:
            return True
    for m in re.finditer(r"\d+", temiz):
        s = m.group(0)
        if len(s) > AYAR["TC_MAX_HANE"] and _cs11_pencere_var(s):
            return True
    return False


def _pyzbar_maskeleri(img: Image.Image):
    """Doğrulama için UCUZ sembol tekrarı — yalnız pyzbar (QR/1D), dmtx YOK.
    Dönen: (maske_adaylari, rapor). Maske sonrası hâlâ TC'li QR/1D okunuyorsa
    yakalar (dmtx pass-1'de okunamayan pass-2'de de okunmaz → gereksiz)."""
    maskeler, rapor = [], []
    if not (_ZBAR_VAR and AYAR["SEMBOL_ACIK"]):
        return maskeler, rapor
    pay = AYAR["SEMBOL_PAY_ORAN"]
    try:
        for s in _pyzbar.decode(img):
            try:
                icerik = s.data.decode("utf-8", "replace")
            except Exception:
                icerik = None  # (M1, A5-O2) "yükü okuyamadım" ≠ "yükte TC yok"
            if icerik is None or _payload_tc_iceriyor_mu(icerik):
                r = s.rect
                dx, dy = int(r.width * pay), int(r.height * pay)
                maskeler.append({"kutu": (r.left - dx, r.top - dy,
                                          r.width + 2 * dx, r.height + 2 * dy),
                                 "tur": f"sembol:{s.type}"})
    except Exception as e:
        # Sessiz yutma YOK: hata raporlanır, çağıran fail-closed sayar
        # (tarama hata verdiyse "TC'li sembol yok" kanıtlanamadı demektir).
        rapor.append({"tip": "ZBAR_HATA", "detay": str(e)[:80]})
    return maskeler, rapor


def _zbar_taramasi(img: Image.Image):
    """pyzbar (QR/1D) taraması — eski _sembol_taramasi'nın zbar yarısı,
    davranış birebir. Dönen: (maske_adaylari, rapor)."""
    maskeler, rapor = [], []
    if not AYAR["SEMBOL_ACIK"]:
        # (M1 FIX-K3) Kapalı katman SESSİZ kalmaz: rapor kaydı düşülür,
        # SEMBOL_ZORUNLU kapısı (maskele başı) zaten bloke eder.
        rapor.append({"tip": "SEMBOL_KAPALI",
                      "detay": "SEMBOL_ACIK=False — QR/1D katmani ayarla kapali"})
        return maskeler, rapor
    pay = AYAR["SEMBOL_PAY_ORAN"]

    if _ZBAR_VAR:
        try:
            for s in _pyzbar.decode(img):
                tip = s.type
                try:
                    icerik = s.data.decode("utf-8", "replace")
                except Exception:
                    icerik = None  # (M1, A5-O2) yük çözülemedi
                # (M1, A5-O2) "yükü okuyamadım" ≠ "yükte TC yok" → fail-closed:
                # çözülemeyen yük TC'li sayılır ve maskelenir.
                tcli = True if icerik is None else _payload_tc_iceriyor_mu(icerik)
                r = s.rect
                karar = "maskele" if tcli else "birak"
                if icerik is None:
                    karar = "maskele(yuk_cozulemedi)"
                elif tip == "EAN13" and not tcli:
                    karar = "birak(ilac)"
                kayit = {"tip": tip, "tc_icerik": tcli, "karar": karar}
                if karar == "birak(ilac)":
                    # TC'siz olduğu KANITLANMIŞ ilaç barkodu: kutusunu ve
                    # çözülmüş rakamlarını sakla — barkodun altındaki insan-okur
                    # rakamların metin katmanınca maskelenmesini önlemek için
                    # (_ilac_barkodu_mu) tek kanıt kaynağı budur. Buradaki
                    # rakamlar ilaç barkodudur, kişisel veri DEĞİLDİR.
                    kayit["kutu"] = (r.left, r.top, r.width, r.height)
                    kayit["rakamlar"] = "".join(c for c in icerik if c.isdigit())
                rapor.append(kayit)
                if tcli:
                    dx, dy = int(r.width * pay), int(r.height * pay)
                    maskeler.append({"kutu": (r.left - dx, r.top - dy,
                                              r.width + 2 * dx, r.height + 2 * dy),
                                     "tur": f"sembol:{tip}"})
        except Exception as e:
            rapor.append({"tip": "ZBAR_HATA", "detay": str(e)[:80]})
    else:
        rapor.append({"tip": "ZBAR_YOK", "detay": "pyzbar kurulu değil — 1D/QR katmanı kapalı"})
    return maskeler, rapor


def _dizi_yakin(a: str, b: str, tolerans: int) -> bool:
    """İki rakam dizisi en çok `tolerans` düzenlemeyle (ekle/sil/değiştir)
    eşitlenebiliyor mu? Diziler kısa (≤14) — sınırlı Levenshtein yeterli."""
    if abs(len(a) - len(b)) > tolerans:
        return False
    onceki = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        simdi = [i]
        for j, cb in enumerate(b, 1):
            simdi.append(min(onceki[j] + 1, simdi[j - 1] + 1,
                             onceki[j - 1] + (ca != cb)))
        if min(simdi) > tolerans:
            return False          # erken çıkış
        onceki = simdi
    return onceki[-1] <= tolerans


def _ilac_barkod_bolgeleri(sembol_rapor, olcek_fn=None):
    """Rapordan 'birak(ilac)' kayıtlarını (TC'siz EAN-13) çıkarır.
    olcek_fn: kutuyu ORİJİNAL uzaya taşıyan fonksiyon (küçük-kopya raporu için
    _kutu_geri; tam-geçiş raporu zaten orijinal uzayda → None)."""
    bolgeler = []
    for r in sembol_rapor:
        if r.get("karar") != "birak(ilac)" or not r.get("kutu"):
            continue
        if not r.get("rakamlar"):
            continue              # payload okunamadıysa kanıt yok → koruma yok
        k = olcek_fn(r["kutu"]) if olcek_fn else r["kutu"]
        bolgeler.append({"kutu": k, "rakamlar": r["rakamlar"]})
    return bolgeler


def _ilac_barkodu_mu(maske, bolgeler, olcek: float = 1.0,
                     siki: bool = False) -> bool:
    """Bu metin zinciri, çözülmüş bir ilaç barkodunun KENDİ rakamları mı?

    ÜÇ koşul da sağlanmalı (hepsi POZİTİF kanıt — hiçbiri TC ağını gevşetmez):
      (a) zincirde rakam var ve bölge listesi boş değil,
      (b) zincirin merkezi, TC'siz olduğu kanıtlanmış bir EAN-13'ün
          (dikeyde BARKOD_KOMSU_PAY kadar genişletilmiş) komşuluğunda,
      (c) zincirin rakamları o barkodun payload'ıyla eşleşiyor
          (≥12 haneli alt-dizi ya da ≤BARKOD_HANE_TOLERANS düzenleme farkı).
    Biri bile sağlanmazsa False → zincir eskisi gibi maskelenir.

    (M1 FIX-Y1) Muafiyet SERTLEŞTİRİLDİ — muafiyet yalnız "şu barkod
    bölgesini maskeleme" der, "tespit edilen kimlik izini yok say" DEMEZ:
      * checksum VETOSU: zincirde TC checksum'ı geçen 11'lik alt-pencere
        varsa muafiyet İPTAL (gerçek TC izi barkod komşuluğuna/toleransa
        sığınamaz; A5-Y1 düzeltme yönü).
      * '+ad_uzantisi' taşıyan maske HİÇ muaf tutulmaz: kanıt yalnız
        rakamlar hakkındadır, kutu isme kadar genişletilmiş olabilir.
      * alt-dizi eşleşmesi için asgari 12 hane (10 haneli zincir 13'lük
        payload'ın rastlantısal alt-dizisi olamaz).
      * siki=True (NİHAİ kontrol + sunucu tripwire): bulanık _dizi_yakin
        eşleşmesi de KAPALI — nihai temizlik hükmünü yalnız KESİN
        (alt-dizi) eşleşme geçebilir. Barkod muafiyeti nihai kontrolde bir
        GONDERME hükmünü GONDER'e çeviremez."""
    rakam = maske.get("rakamlar") or ""
    if not rakam or not bolgeler:
        return False
    if "ad_uzantisi" in str(maske.get("tur", "")):
        return False
    if _cs11_pencere_var(rakam):
        return False
    mx, my, mw, mh = (c * olcek for c in maske["kutu"])
    cx, cy = mx + mw / 2.0, my + mh / 2.0
    for b in bolgeler:
        bx, by, bw, bh = b["kutu"]
        pay_y = bh * AYAR["BARKOD_KOMSU_PAY"]
        pay_x = bw * 0.15
        if not (bx - pay_x <= cx <= bx + bw + pay_x and
                by - pay_y <= cy <= by + bh + pay_y):
            continue
        yuk = b["rakamlar"]
        if len(rakam) >= 12 and (rakam in yuk or yuk in rakam):
            return True
        if not siki and _dizi_yakin(rakam, yuk, AYAR["BARKOD_HANE_TOLERANS"]):
            return True
    return False


def _barkod_metinlerini_ele(maskeler, bolgeler, olcek: float = 1.0,
                            siki: bool = False):
    """Çözülmüş ilaç barkodunun kendi rakamları olan zincirleri maske
    listesinden ayıklar. Dönen: (kalan_maskeler, ayiklanan_sayisi).
    ILAC_BARKOD_KORU kapalıysa ya da bölge yoksa liste AYNEN döner.
    siki: nihai kontrol / tripwire kipi (bkz. _ilac_barkodu_mu, M1 FIX-Y1)."""
    if not AYAR.get("ILAC_BARKOD_KORU") or not bolgeler:
        return maskeler, 0
    kalan, ayiklanan = [], 0
    for m in maskeler:
        if _ilac_barkodu_mu(m, bolgeler, olcek, siki=siki):
            ayiklanan += 1
        else:
            kalan.append(m)
    return kalan, ayiklanan


def _dmtx_taramasi(img: Image.Image, dmtx_tam: bool = False):
    """pylibdmtx (karekod) taraması — eski _sembol_taramasi'nın dmtx yarısı,
    davranış ve BÜTÇELER birebir (-21 ⑦ⓑ kapanmadan bütçeye dokunulmaz).
    dmtx_tam=True (#1): DMTX_KUCULT_PX küçültmesi ATLANIR ve
    DMTX_TAM_ZAMANASIMI_MS bütçesi kullanılır. Dönen kutular her zaman
    IMG'NİN KENDİ piksel uzayındadır (iç küçültme geri çevrilir)."""
    maskeler, rapor = [], []
    if not AYAR["SEMBOL_ACIK"]:
        # (M1 FIX-K3) Kapalı katman SESSİZ kalmaz (bkz. _zbar_taramasi notu).
        rapor.append({"tip": "SEMBOL_KAPALI",
                      "detay": "SEMBOL_ACIK=False — karekod katmani ayarla kapali"})
        return maskeler, rapor
    if not AYAR["DMTX_ACIK"]:
        # (M1 FIX-K3) DMTX_ACIK=False eskiden ne kayıt ne kapı üretiyordu
        # (sessiz ölüm, A5-K3). Artık her koşuda rapora yazılır;
        # SEMBOL_ZORUNLU iken maskele() başındaki kapı bloke eder.
        rapor.append({"tip": "DMTX_KAPALI",
                      "detay": "DMTX_ACIK=False — karekod taramasi ayarla kapali"})
        return maskeler, rapor
    W, H = img.size
    pay = AYAR["SEMBOL_PAY_ORAN"]

    if _DMTX_VAR and AYAR["DMTX_ACIK"]:
        try:
            olcek = 1.0
            dimg = img
            buyuk = max(W, H)
            bant_orani = None
            if not dmtx_tam and buyuk > AYAR["DMTX_KUCULT_PX"]:
                olcek = AYAR["DMTX_KUCULT_PX"] / buyuk
                dimg = img.resize((int(W * olcek), int(H * olcek)))
            elif dmtx_tam and AYAR.get("DMTX_TAM_BANT_ORAN"):
                # (22 Tem) Tam geçiş ÜST BANDA odaklanır: aynı bütçe 5× küçük
                # alanda ≈ 5× tarama yoğunluğu. Bant sayfanın üstüne hizalı →
                # pylibdmtx alt-referanslı y düzeltmesi bant yüksekliğiyle
                # aynen doğru sayfa koordinatını verir (ofset gerekmez).
                bant_orani = float(AYAR["DMTX_TAM_BANT_ORAN"])
                dimg = img.crop((0, 0, W, max(1, int(H * bant_orani))))
            zaman = AYAR["DMTX_TAM_ZAMANASIMI_MS"] if dmtx_tam \
                else AYAR["DMTX_ZAMANASIMI_MS"]
            _t_dmtx = time.time()
            for s in _dmtx.decode(dimg, timeout=zaman):
                try:
                    icerik = s.data.decode("utf-8", "replace")
                except Exception:
                    icerik = None  # (M1, A5-O2) yük çözülemedi
                # (M1, A5-O2) çözülemeyen yük TC'li sayılır (fail-closed).
                tcli = True if icerik is None else _payload_tc_iceriyor_mu(icerik)
                rapor.append({"tip": "DATAMATRIX", "tc_icerik": tcli,
                              "karar": ("maskele(yuk_cozulemedi)" if icerik is None
                                        else ("maskele" if tcli else "birak"))})
                if tcli:
                    # pylibdmtx y eksenini ALTTAN sayar — düzelt
                    dh = dimg.size[1]
                    x1 = s.rect.left / olcek
                    y1 = (dh - s.rect.top - s.rect.height) / olcek
                    w = s.rect.width / olcek
                    h = s.rect.height / olcek
                    dx, dy = w * pay, h * pay
                    maskeler.append({"kutu": (int(x1 - dx), int(y1 - dy),
                                              int(w + 2 * dx), int(h + 2 * dy)),
                                     "tur": "sembol:DATAMATRIX"})
            # ── (-21 ⑦ⓑ, 22 Tem ölçümü) DÜRÜST RAPORLAMA: dmtx bütçeye
            # takıldıysa tarama KISMİ kalmıştır (dolu sayfada doğal tamamlanma
            # 8-12+ sn ölçüldü; bütçe 1-1,5 sn ≈ sayfanın ~%10'u). Karar
            # DEĞİŞMEZ (bilinen best-effort davranış) ama artık SESSİZ değil:
            # rapor kaydı sunucuya gider → pilot verisi birikince S2 kararı
            # (dmtx kaldırılsın mı / bütçe verilerle ayarlansın mı) kanıtla
            # verilir. Bütçe tamamlanmadan bitti = tarama TAM → güvenilir "yok".
            _gecen_ms = (time.time() - _t_dmtx) * 1000.0
            if _gecen_ms >= 0.95 * zaman:
                _alan = (f"ust-bant %{int(bant_orani * 100)}" if bant_orani
                         else "tum sayfa")
                rapor.append({"tip": "DMTX_TAMAMLANMADI",
                              "detay": f"butce doldu ({int(_gecen_ms)}/{zaman}ms), "
                                       f"tarama kismi kaldi ({_alan})",
                              "tam_gecis": bool(dmtx_tam)})
        except Exception as e:
            rapor.append({"tip": "DMTX_HATA", "detay": str(e)[:80]})
    elif AYAR["DMTX_ACIK"]:
        rapor.append({"tip": "DMTX_YOK", "detay": "pylibdmtx kurulu değil — karekod katmanı kapalı"})

    return maskeler, rapor


def _sembol_taramasi(img: Image.Image, dmtx_tam: bool = False):
    """(UYUMLULUK) zbar + dmtx birleşik tarama — eski çağıranlar ve testler
    için korunur; rapor sırası eski davranışla aynı (önce zbar, sonra dmtx).
    maskele() artık iki yarıyı AYRI worker'larda koşturur (v3.7 R1)."""
    m1, r1 = _zbar_taramasi(img)
    m2, r2 = _dmtx_taramasi(img, dmtx_tam=dmtx_tam)
    return m1 + m2, r1 + r2


# ══════════════════════════════════════════════════════════════════
# Maske çizimi + birleştirme
# ══════════════════════════════════════════════════════════════════
def _kutu_kirp(kutu, W, H):
    x, y, w, h = kutu
    x1, y1 = max(0, int(x)), max(0, int(y))
    x2, y2 = min(W, int(x + w)), min(H, int(y + h))
    if x2 <= x1 or y2 <= y1:
        return None
    return (x1, y1, x2 - x1, y2 - y1)


def _kutulari_birlestir(maskeler, W, H):
    """Kesişen/çok yakın kutuları birleştir (temiz görünüm, az dikdörtgen).
    (M1, A5-D3) Eski sürüm her birleşmede (0,0)'dan yeniden başlıyordu
    (O(n³) — iki motorlu birleşimde yüzlerce kutuda milyonlarca kıyas).
    Yeni sürüm: a kutusu kendi satırında yutabildiği her b'yi TEK geçişte
    yutar; herhangi bir birleşme olduysa tam geçiş tekrarlanır (fixpoint).
    Sonuç kümesi aynıdır (birleşme kapanışına kadar tekrar) — korpus
    bit-parite koşusuyla doğrulanır."""
    temiz = []
    for m in maskeler:
        k = _kutu_kirp(m["kutu"], W, H)
        if k:
            temiz.append({**m, "kutu": k})
    degisti = True
    while degisti:
        degisti = False
        a = 0
        while a < len(temiz):
            b = a + 1
            while b < len(temiz):
                ax, ay, aw, ah = temiz[a]["kutu"]
                bx, by, bw, bh = temiz[b]["kutu"]
                if ax < bx + bw + 4 and bx < ax + aw + 4 and \
                   ay < by + bh + 4 and by < ay + ah + 4:
                    x1, y1 = min(ax, bx), min(ay, by)
                    x2, y2 = max(ax + aw, bx + bw), max(ay + ah, by + bh)
                    temiz[a]["kutu"] = (x1, y1, x2 - x1, y2 - y1)
                    temiz[a]["tur"] = temiz[a]["tur"] if temiz[a]["tur"] == temiz[b]["tur"] \
                        else temiz[a]["tur"] + "+" + temiz[b]["tur"]
                    del temiz[b]
                    degisti = True
                    # b aynı indekste kalır (liste kaydı) — büyüyen a
                    # sonraki komşuları da aynı geçişte yutar.
                else:
                    b += 1
            a += 1
    return temiz


def _bolge_siyah_mi(img: Image.Image, kutu, esik=12) -> bool:
    """Maske sonrası: verilen kutu gerçekten opak-siyah mı? (koordinat/ölçek
    hatası kontrolü — dmtx'i yeniden koşmadan, ~0ms).
    (M1, A5-D1) Yalnız ortalama yetmez: kutunun ~%4,7'si bembeyaz kalsa bile
    ortalama 12 altında kalabiliyordu. Ek şart: parlaklığı 64'ü aşan piksel
    oranı %0,5'i geçemez (eşik üstü piksel oranı ölçütü — yalnız SIKILAŞTIRIR)."""
    x, y, w, h = (int(v) for v in kutu)
    kirp = _kutu_kirp((x, y, w, h), img.size[0], img.size[1])
    if not kirp:
        return True
    kx, ky, kw, kh = kirp
    bol = img.crop((kx, ky, kx + kw, ky + kh)).convert("L")
    hist = bol.histogram()
    toplam = sum(hist) or 1
    ort = sum(i * n for i, n in enumerate(hist)) / toplam
    parlak_oran = sum(hist[65:]) / toplam
    return ort <= esik and parlak_oran < 0.005


def _dmtx_hala_okunuyor(img: Image.Image, kutu, zaman_ms: int = 300) -> bool:
    """(M1 FIX-Y3) DataMatrix maskesi doğrulama turunda YENİDEN OKUNUR:
    maske bölgesi kırpılıp dmtx çözücüden geçirilir. Maske doğru yere
    düştüyse bölge opak siyahtır ve hiçbir şey çözülmez (~0 maliyet).
    Hâlâ TC'li karekod çözülüyorsa (koordinat/ölçek hatası) True döner →
    çağıran bölgeyi kaçak sayar (yeniden maske + tur). Kırpıntı taraması
    hata verirse de True (fail-closed: 'okuyamadım' ≠ 'temiz')."""
    if not (_DMTX_VAR and AYAR["SEMBOL_ACIK"] and AYAR["DMTX_ACIK"]):
        return False
    kirp = _kutu_kirp(tuple(int(v) for v in kutu), img.size[0], img.size[1])
    if not kirp:
        return False
    kx, ky, kw, kh = kirp
    try:
        for s in _dmtx.decode(img.crop((kx, ky, kx + kw, ky + kh)),
                              timeout=zaman_ms):
            try:
                icerik = s.data.decode("utf-8", "replace")
            except Exception:
                return True  # yük çözülemedi → fail-closed
            if _payload_tc_iceriyor_mu(icerik):
                return True
    except Exception:
        return True  # tarama hatası → fail-closed
    return False


def _maskeleri_ciz(img: Image.Image, maskeler) -> Image.Image:
    kopya = img.copy()
    ciz = ImageDraw.Draw(kopya)
    for m in maskeler:
        x, y, w, h = m["kutu"]
        ciz.rectangle([x, y, x + w, y + h], fill=(0, 0, 0))
    return kopya


def _jpeg_bytes(img: Image.Image) -> bytes:
    """EXIF/thumbnail + COM SIYRILMIŞ JPEG (gömülü önizleme sızıntısı önlenir).
    (M1 FIX-Y5) exif=b"" yalnız EXIF'i siler; Pillow JPEG yazıcısı COM
    (comment) segmentini kaynak img.info'dan MİRAS alıp geri yazıyordu —
    tarayıcı/HBYS yazılımları COM'a hasta adı/protokol yazabilir ve bu
    metadata hiçbir OCR/doğrulama turundan geçmez (A5-Y5). comment=b""
    encoder bilgisini boşaltır → çıktıda COM segmenti kalmaz (ICC/XMP
    Pillow 12'de zaten taşınmıyor — A5 temiz-doğrulanan listesi)."""
    tampon = io.BytesIO()
    img.save(tampon, "JPEG", quality=AYAR["JPEG_KALITE"], exif=b"", comment=b"")
    return tampon.getvalue()


# ══════════════════════════════════════════════════════════════════
# ANA GİRİŞLER
# ══════════════════════════════════════════════════════════════════
# ── (28 Tem) MELEZ MOTOR: WinOCR hızlı yol + Tesseract ikinci görüş ──────────
# Korpus ölçümü (19 dosya) altı ayrışma gösterdi ve HİÇBİRİ fail-open DEĞİLDİ:
#   • 3 dosya: Tesseract hiçbir kimlik etiketi okuyamayıp "bulamadıysak biz
#     kaçırdık" diye REDDETMİŞ; WinOCR adı BULUP maskeliyor → WinOCR daha iyi.
#   • 2 kaşe : WinOCR 0 kelime okuyup reddediyor (kaşe maskesi zaten kapalı).
#   • 1 dosya: WinOCR, Tesseract'ın bulduğu ad etiketini kaçırıp REDDEDİYOR →
#     kaçak değil ama reçete boşuna düşüyor. Melez tam bunu kapatır.
# KURAL: ikinci görüş YALNIZ "okuyamadım / bulamadım" gerekçelerinde alınır.
# "maske sonrası TC izi hâlâ okunuyor" (doğrulama başarısız) gerekçesi KANITLI
# KAÇAKTIR — oraya ikinci görüş sokmak fail-closed'ı gevşetmek olur, YAPILMAZ.
# (29 Tem) Kurtarma denemesi varsayılan KAPALI — gerekçe/ölçüm maskele()'de.
_IKINCI_GORUS_ACIK = os.getenv("REOTA_IKINCI_GORUS", "0").strip() not in ("", "0", "false", "hayir")
_IKINCI_GORUS_SEBEP = (
    "kimlik sinyali bulunamadı",
    "okuma yetersiz",
    "okuma dejenere",
)
_MOTOR_KILIDI = threading.Lock()


def maskele(foto_bytes: bytes, belge_turu: str = "recete") -> dict:
    """Melez sarmalayıcı: yapılandırılmış motorla koşar; WinOCR "okuyamadım"
    deyip REDDEDERSE Tesseract'a ikinci görüş sorar (bkz. üstteki not)."""
    global _OCR_MOTOR
    _t_bas = time.time()
    sonuc = _maskele_motorla(foto_bytes, belge_turu)
    # (29 Tem) Yan/ters çekim kurtarma — motordan BAĞIMSIZ, ilk fırsatta.
    sonuc = _yon_kurtarma_dene(foto_bytes, belge_turu, sonuc, _t_bas)
    if _OCR_MOTOR != "winocr" or sonuc.get("karar") != "GONDERME":
        return sonuc

    # ── (29 Tem) İKİNCİ GÖRÜŞ VARSAYILAN KAPALI — ürün sahibi kararı ────────
    # ÖLÇÜM: ikinci görüş (WinOCR kimlik bulamayınca TÜM boru hattını Tesseract
    # ile baştan koşturmak) korpusta 17 reçetenin 1'ini kurtarıyordu, ama
    # bedeli her seferinde ikinci bir tam geçişti.
    #     ikinci görüş AÇIK : medyan 4,60s · ort 6,62s · reddi 22,3s'de söylüyor
    #     ikinci görüş KAPALI: medyan 4,40s · ort 5,49s · reddi 3,2-5,2s'de söylüyor
    # Ürün sahibi kararı: "17'de 1 tekrar çek demek iyi bir oran; eczacı birkaç
    # saniyede yeniden çeker. Bunun için saniyelerce yavaşlamayalım."
    # Yani kurtarma denemesi yerine HIZLI RED tercih edildi.
    #
    # ⚠️ BU, TESSERACT'IN KALDIRILMASI DEĞİLDİR. Kapatılan yalnız KURTARMA
    # denemesidir. Tesseract iki kritik yerde AYNEN duruyor:
    #   1) DOĞRULAMA motoru (_DOGRULAMA_MOTORU) — küçük puntolu TC güvencesi.
    #      Kaldırılırsa 28 Tem'deki KVKK kaçağı geri gelir (ölçüldü).
    #   2) WinOCR çalışmazsa devreye giren satır-içi yedek (_ocr_kelimeler).
    # Geri açmak: REOTA_IKINCI_GORUS=1
    if not _IKINCI_GORUS_ACIK:
        return sonuc

    sebepler = sonuc.get("sebepler") or []
    if not any(a in s for s in sebepler for a in _IKINCI_GORUS_SEBEP):
        return sonuc          # kanıtlı kaçak → ikinci görüş YOK

    # ── (29 Tem) SÜRE BÜTÇESİ — ikinci görüş TÜM boru hattını yeniden koşar ──
    # ÖLÇÜM (profil, 12 MP patolojik dosya): sürenin kök nedeni doğrulama turu
    # DEĞİL, melez motorun boru hattını İKİ KEZ koşmasıydı (_maskele_motorla
    # 2 çağrı, _dogrulama_ocr 4 çağrı, 21 pytesseract çağrısı). Doğrulama
    # Tesseract'a sabitlenince ikinci koşu da pahalılaştı: 8,5s → 46,1s.
    # Kural: birinci koşu bütçeyi zaten yemişse ikinci görüş AÇILMAZ.
    # Yön güvenli — elde zaten GONDERME var, onu döndürüyoruz; hiçbir görüntü
    # "temiz" sayılmıyor. Eczacı 46 saniye yerine ~20 saniyede "tekrar çekin"
    # yanıtını alır.
    _butce = AYAR.get("SURE_BUTCESI_SN") or 0
    if _butce and (time.time() - _t_bas) > _butce:
        print(f"[MASKE] süre bütçesi doldu ({_butce}s) — Tesseract ikinci görüşü "
              f"AÇILMADI; karar GONDERME olarak kalıyor (fail-closed).", flush=True)
        sonuc.setdefault("sebepler", []).append(
            f"sure butcesi ({_butce}s) doldugu icin ikinci okuma denenmedi — "
            "daha net/duz bir fotograf gerekiyor")
        return sonuc
    return sonuc


def _yon_kurtarma_dene(foto_bytes, belge_turu, sonuc, t_bas):
    """Reddedilmiş sayfayı döndürüp bir kez daha dener (bkz. üstteki blok).
    Başarısızsa ORİJİNAL sonucu döndürür — karar gevşetilemez."""
    if not _YON_KURTAR or belge_turu != "recete":
        return sonuc
    if sonuc.get("karar") != "GONDERME":
        return sonuc
    sebepler = sonuc.get("sebepler") or []
    if not any(iz in s for s in sebepler for iz in _YON_SEBEP_IZLERI):
        return sonuc
    butce = AYAR.get("SURE_BUTCESI_SN") or 0
    for aci in _yon_adaylari(foto_bytes):
        if butce and (time.time() - t_bas) > butce:
            print(f"[MASKE] yön kurtarma: süre bütçesi doldu, denenmedi.", flush=True)
            break
        try:
            aday = _maskele_motorla(_dondur_bytes(foto_bytes, aci), belge_turu)
        except Exception as e:
            print(f"[MASKE] yön kurtarma {aci}° başarısız ({e})", flush=True)
            continue
        if aday.get("karar") == "GONDER":
            print(f"[MASKE] yön kurtarma BAŞARILI: sayfa {aci}° döndürülünce "
                  f"okundu ({aday.get('sinyaller',{}).get('kelime','?')} kelime).",
                  flush=True)
            aday.setdefault("sebepler", []).insert(
                0, f"fotograf yan/ters cekilmisti, {aci} derece dondurulerek okundu")
            aday.setdefault("sinyaller", {})["yon_duzeltme"] = aci
            return aday
    return sonuc
    # Kilit + geçici global: doğrulama şeritleri havuz thread'lerinde koştuğu
    # için thread-local override oralara ULAŞMAZ. Kilit süresince eşzamanlı bir
    # istek de Tesseract kullanır — bu YAVAŞ ama GÜVENLİ yöndür, yanlış değil.
    with _MOTOR_KILIDI:
        eski = _OCR_MOTOR
        _OCR_MOTOR = "tesseract"
        try:
            ikinci = _maskele_motorla(foto_bytes, belge_turu)
        except Exception as e:
            print(f"[MASKE] [UYARI] ikinci görüş (Tesseract) başarısız: {e}", flush=True)
            return sonuc
        finally:
            _OCR_MOTOR = eski
    if ikinci.get("karar") == "GONDER":
        ikinci.setdefault("sebepler", []).insert(
            0, "WinOCR kimlik bulamadı → Tesseract ikinci görüşü kullanıldı")
        return ikinci
    return ikinci if ikinci.get("karar") == "GONDERME" else sonuc


def _maskele_motorla(foto_bytes: bytes, belge_turu: str = "recete") -> dict:
    """PC tarafı ana fonksiyon.
    belge_turu:
      "recete" (varsayılan) — tam fail-closed: MIN_KELIME + kimlik-sinyali
                zorunlu (matbu reçetede kimlik olmak zorunda; bulamadıysak
                biz kaçırdık → GONDERME). v3.4 davranışıyla BİREBİR aynı.
      "kase"   — doktor kaşesi gibi kimlik İÇERMEMESİ normal görüntüler.
                MIN_KELIME ve kimlik-sinyali kuralları ATLANIR; ama
                "maske sonrası TC izi hâlâ okunuyor" (doğrulama) kuralı ve
                sembol-katmanı-zorunlu kuralı AYNEN kalır: kaşede TC
                bulunur da temizlenemezse yine GONDERME.
    Dönen dict:
      karar          : "GONDER" | "GONDERME"
      sebepler       : [str]  (insan-okur; TC değeri ASLA içermez)
      maskeler       : [{kutu,tur,...}]  (koordinat+tür; değer yok)
      sinyaller      : sayaçlar (fail-closed gerekçesi + istatistik)
      semboller      : sembol raporu
      maskeli_bytes  : JPEG bytes (GONDERME'de de önizleme için döner;
                       göndermeme kararını ÇAĞIRAN uygular)
      sure_sn        : toplam süre
    """
    t0 = time.time()
    sebepler, sinyaller = [], {}

    # ── belge_turu beyaz-liste: tanınmayan değer sessizce gevşek (kase)
    # moda DÜŞMESİN — bilinmeyende EN SIKI mod (recete) uygulanır. ──
    if belge_turu not in ("recete", "kase"):
        # (M1, A5-D5) çağırandan gelen ham değer sebep metnine YAZILMAZ
        # (sebepler sunucuya/panele gider; değer disiplini istisnasızdır).
        sebepler.append("belge_turu taninmadi — en siki mod (recete) uygulandi")
        belge_turu = "recete"

    # ── FAIL-CLOSED 0: sembol katmanı zorunluysa ve TAM çalışamıyorsa
    # hiçbir şey gitmez ──
    # Okuyucu (pyzbar/pylibdmtx) yoksa görüntüde TC'li QR/karekod olup
    # olmadığını tespit EDEMEYİZ → "yok" diye kabul etmek maskeyi deler.
    # (M1 FIX-K3) Kapı artık AYAR anahtarlarını da kapsar: SEMBOL_ACIK=False
    # ya da DMTX_ACIK=False iken katman(lar) SESSİZCE ölüyordu — ne kapı ne
    # kayıt vardı, karar GONDER kalıyordu (A5-K3). Kalibrasyondan kalan tek
    # satırlık ayar değişikliği artık ürün davranışına sızamaz: zorunlu
    # katman kapalıysa da TÜM görüntüler bloke edilir.
    if AYAR["SEMBOL_ZORUNLU"]:
        eksik = []
        if not AYAR["SEMBOL_ACIK"]:
            eksik.append("SEMBOL_ACIK=False (sembol katmani ayarla kapali)")
        else:
            if not _ZBAR_VAR:
                eksik.append("pyzbar (QR/1D)")
            if not AYAR["DMTX_ACIK"]:
                eksik.append("DMTX_ACIK=False (karekod taramasi ayarla kapali)")
            elif not _DMTX_VAR:
                eksik.append("pylibdmtx (karekod)")
        if eksik:
            return {
                "karar": "GONDERME",
                "sebepler": [f"sembol katmani eksik/kapali: {', '.join(eksik)} — "
                             "TC'li QR/karekod tespit edilemez, güvenlik için hiçbir "
                             "görüntü gönderilmez. Kurulumu/ayari düzeltin (bkz. OKUBENI §1)."],
                "maskeler": [],
                "sinyaller": {"sembol_katmani": "EKSİK", "eksik": eksik},
                "semboller": [],
                # Hiçbir detektör çalışmadı → elimizde MASKESİZ ham görüntü var;
                # onu "maskeli_bytes" adıyla döndürmek tek çağıran hatasında
                # sızıntı demektir. Blok kararında ham görüntü DÖNDÜRÜLMEZ.
                "maskeli_bytes": None,
                "boyut": None,
                "ayar_ozeti": _ayar_ozeti(),
                "sure_sn": round(time.time() - t0, 2),
            }

    try:
        orij = _goruntu_hazirla(foto_bytes)
    except Exception as e:
        # Sınır aşımı / bozuk girdi / decompression-bomb → kontrollü
        # fail-closed: hiçbir görüntü decode edilmeden bloke edilir.
        return {
            "karar": "GONDERME",
            "sebepler": sebepler + [
                f"goruntu guvenle decode edilemedi ({type(e).__name__}) — "
                "sinir asimi/bozuk girdi, guvenlik icin gonderilmez"],
            "maskeler": [],
            "sinyaller": {"girdi_hatasi": type(e).__name__, "belge_turu": belge_turu},
            "semboller": [],
            "maskeli_bytes": None,
            "boyut": None,
            "ayar_ozeti": _ayar_ozeti(),
            "sure_sn": round(time.time() - t0, 2),
        }
    W, H = orij.size
    # (#P1) Piksel verisini ŞİMDİ, tek thread'deyken çöz: birazdan orij ve
    # calisma iki thread'den OKUNACAK; PIL'in tembel (lazy) decode'u iki
    # thread'den aynı anda tetiklenirse decoder durumu yarışır. load()
    # idempotenttir, decode zaten kaçınılmazdı — ek maliyet yok.
    orij.load()

    # Tespit KÜÇÜLTÜLMÜŞ kopyada yapılır (hız); maske ORİJİNALE çizilir (kalite).
    s = min(1.0, AYAR["OCR_MAX_BOYUT"] / max(W, H))
    calisma = orij if s >= 0.999 else orij.resize((int(W * s), int(H * s)))
    olcek_geri = 1.0 / s

    def _kutu_geri(kutu):
        x, y, w, h = kutu
        return (x * olcek_geri, y * olcek_geri, w * olcek_geri, h * olcek_geri)

    # ── (#P1/R1) PARALEL PASS-1: OCR ∥ zbar ∥ dmtx ──
    # OCR (tesseract ALT SÜRECİ) ile sembol taramaları eş zamanlı koşar.
    # R1 (v3.7): pyzbar ve pylibdmtx İKİ FARKLI C kütüphanesi — AYRI
    # worker'larda koşar; HER BİRİNE hâlâ tek thread'den girilir (kütüphane
    # içi eşzamanlılık garantisi aranmaz). _PARALEL_SEMBOL False ise
    # (zayıf makine) tek worker'da eski SIRALI düzen: zbar → dmtx.
    # Worker'lar yalnız KENDİ yerel listelerine yazar; orij/calisma salt-okunur.
    # dmtx BÜTÇELERİ DEĞİŞMEDİ (-21 ⑦ⓑ kapanmadan bütçeye dokunulmaz).
    #
    # ÇOK-ÖLÇEKLİ sembol taraması (#1 düzeltmesi) aynen korunur: görüntü
    # küçültüldüyse orijinal de taranır (deney 19 Tem: 12MP'de 58-116px QR
    # yalnız tam boyda, karekod YALNIZ dmtx_tam ile çözülüyor).
    def _zbar_isi():
        m1, r1 = _zbar_taramasi(calisma)
        if s < 0.999:
            m2, r2 = _zbar_taramasi(orij)
        else:
            m2, r2 = [], []
        return m1, r1, m2, r2

    def _dmtx_isi():
        m1, r1 = _dmtx_taramasi(calisma)
        if s < 0.999:
            m2, r2 = _dmtx_taramasi(orij, dmtx_tam=True)
        else:
            m2, r2 = [], []
        return m1, r1, m2, r2

    def _dogrulama_kopya(im):
        # (M1 FIX-K2) tavan None = TAM çözünürlük; sayısal verilse bile
        # tespit tavanının altına inmez (_dogrulama_tavani normalize eder).
        tavan = _dogrulama_tavani()
        vs = 1.0 if tavan is None else min(1.0, tavan / max(im.size))
        return (im if vs >= 0.999 else im.resize((int(im.size[0] * vs), int(im.size[1] * vs)))), (1.0 / vs)

    # (_yildiz_kalinti M1'de modül seviyesine taşındı — A5-O7)

    # (Paket C) tespit birleşimi — kapalıysa None = eski yol (yalnız fast).
    _td_tespit, _td_uyari = _tespit_tessdata()
    if _td_uyari:
        sebepler.append(_td_uyari)

    def _best_tespit_isi():
        return _ocr_kelimeler(calisma, tessdata_dir=_td_tespit)

    # Worker sayısı: zbar + dmtx (+ best tespit OCR'ı, birleşim açıksa).
    # ≥4 çekirdekte best OCR fast ile PARALEL (ayrı tesseract SÜRECİ; OMP
    # izi yok — -21 ③, iki-süreç paraleli ölçüldü -35 ④). Zayıf makinede
    # tek worker: zbar → dmtx sırası korunur, best OCR main'de SIRALI koşar
    # (dmtx'in duvar-saati bütçesi ek eşzamanlılıkla incelmesin).
    _worker_n = (3 if _td_tespit else 2) if _PARALEL_SEMBOL else 1
    # try bloğunda doldurulur; doğrulama turları (finally'den SONRA) da okur —
    # erken çıkışta NameError/KeyError olmasın diye burada tanımlanır.
    ilac_bolgeleri = []
    sinyaller["ilac_barkod_korundu"] = 0
    _havuz = ThreadPoolExecutor(max_workers=_worker_n)
    try:
        # Tek worker düzeninde submit sırası eski akışla aynı: zbar → dmtx.
        _zbar_f = _havuz.submit(_zbar_isi)
        _dmtx_f = _havuz.submit(_dmtx_isi)
        _best_f = _havuz.submit(_best_tespit_isi) \
            if (_td_tespit and _PARALEL_SEMBOL) else None
        kelimeler, satirlar = _ocr_kelimeler(calisma)
        satirlar_b, kelimeler_b = None, []
        if _td_tespit:
            if _best_f is not None:
                kelimeler_b, satirlar_b = _best_f.result()
            else:
                kelimeler_b, satirlar_b = _ocr_kelimeler(
                    calisma, tessdata_dir=_td_tespit)
        # --- Detektörler (çalışma uzayında; OCR sonucuna bağlı, sembolden bağımsız) ---
        dizi_m = _rakam_zincirleri(satirlar)
        etiket_m = _etiket_maskeleri(satirlar)
        dogum_m = _dogum_tarih_maskeleri(satirlar)   # etiket-tabanlı doğum ağı
        # (28 Tem) 3. AĞ: etiket okunamasa bile eski-yıllı tarihi yakala
        # (kırışık/çizgi etiketi bozduğunda doğum tarihi açık gidiyordu).
        dogum_m += _eski_tarih_maskeleri(satirlar)
        tc_kutulari = [m for m in dizi_m if "tc" in m["tur"]]
        konum_m = _konum_dogum_maskeleri(satirlar, tc_kutulari)  # v3.3 konum-tabanlı
        if satirlar_b is not None:
            # BİRLEŞİM: best'in detektör çıktıları aynı listelere eklenir —
            # kutular _kutulari_birlestir'de doğal birleşir; her iki motorun
            # gördüğü HER kimlik bölgesi maskelenir. Sinyal sayaçları aynı
            # bölgeyi çifte sayabilir; karar eşikleri "var/yok" okuduğu için
            # davranış etkilenmez (fail-closed yönü değişmez).
            dizi_b = _rakam_zincirleri(satirlar_b)
            etiket_m += _etiket_maskeleri(satirlar_b)
            dogum_m += _dogum_tarih_maskeleri(satirlar_b)
            konum_m += _konum_dogum_maskeleri(
                satirlar_b, [m for m in dizi_b if "tc" in m["tur"]])
            dizi_m += dizi_b
            sinyaller["tespit_birlesim"] = True
            sinyaller["kelime_b"] = len(kelimeler_b)
        # zbar hızlı biter (~0,6 sn) — ön-maske için burada beklenir.
        zbar_kucuk_m, zbar_kucuk_r, zbar_tam_m, zbar_tam_r = _zbar_f.result()
        # Birleşimde okunabilirlik ölçüsü = iki motorun İYİSİ: biri sayfayı
        # okuyabiliyorsa sayfa okunabilirdir (MIN_KELIME/kase fail-closed
        # kuralları yine uygulanır; ikisi de dejenereyse yine bloke).
        sinyaller["kelime"] = len(kelimeler) if satirlar_b is None \
            else max(len(kelimeler), len(kelimeler_b))

        # koordinatları ORİJİNAL uzaya ölçekle — KÜÇÜK-kopya uzayında
        # üretilenler; tam-geçiş kutuları ZATEN orijinal uzayda (_kutu_geri
        # uygulanmaz — çift ölçekleme maskeyi yanlış konuma taşır).
        # dmtx kutuları JOIN'de aynı kurallarla ölçeklenir.
        for m in dizi_m + etiket_m + dogum_m + konum_m + zbar_kucuk_m:
            m["kutu"] = _kutu_geri(m["kutu"])
        zbar_m = zbar_kucuk_m + (zbar_tam_m if s < 0.999 else [])

        # ── (24 Tem) İLAÇ BARKODU METNİ KORUMASI ──
        # zbar, TC'siz EAN-13'leri zaten "birak(ilac)" diye işaretleyip
        # kutusunu + payload'ını rapora yazdı. Metin katmanı bundan habersizdi:
        # barkodun altındaki insan-okur rakamı OCR 12 hane okuyunca dizi TC
        # penceresine (10-12) düşüp maskeleniyordu → ilaç kesin eşleşme
        # anahtarı kayboluyor, bulanık isim eşleşmesine düşülüyordu.
        # Burada YALNIZ "o barkodun kendi rakamı olduğu kanıtlanan" zincirler
        # ayıklanır. Bölge yoksa (pyzbar yok / barkod çözülemedi) liste aynen
        # kalır → fail-closed davranış bugünküyle birebir aynı.
        # NOT: tc_kutulari/konum_m bu filtreden ÖNCE hesaplanır (zbar sonucu
        # oraya yetişmiyor). Barkod zinciri orada çapa sayılırsa fazladan
        # maske doğabilir — FAZLA maskeleme yönü, yani güvenli taraf; mevcut
        # davranışa göre gerileme değildir.
        ilac_bolgeleri = _ilac_barkod_bolgeleri(zbar_kucuk_r, _kutu_geri)
        if s < 0.999:
            ilac_bolgeleri += _ilac_barkod_bolgeleri(zbar_tam_r)
        dizi_m, _barkod_ayik = _barkod_metinlerini_ele(dizi_m, ilac_bolgeleri)
        sinyaller["ilac_barkod_korundu"] += _barkod_ayik
        if _barkod_ayik:
            sebepler.append(
                f"ilac barkod metni korundu: {_barkod_ayik} zincir maskelenmedi "
                "(cozulmus TC'siz EAN-13 payload'i ile eslesti)")

        # ── (R2) ÖN-MASKE + ERKEN DOĞRULAMA ──
        # Paralel düzende dmtx JOIN'i doğrulama turu-1'in SONRASINA bırakılır:
        # doğrulama OCR'ı dmtx kuyruğuyla paralel koşar. Erken tur, dmtx
        # maskesi HENÜZ YOKKEN (= daha AZ maskeli görüntüde) koşar; eksik
        # değil ancak FAZLA bulgu üretebilir (fail-safe yön). dmtx maske
        # eklerse kalan turlar + nihai kontrol FINAL görüntüde koşar —
        # temizlik hükmü her zaman NİHAİ yüklenecek görüntü üzerindendir.
        # Seri düzende (_PARALEL_SEMBOL False) dmtx burada zaten bitmiştir;
        # join şimdi yapılır ve erken tur dmtx maskeli görüntüyü görür =
        # eski davranışla birebir.
        # (28 Tem DENENDI ve GERI ALINDI) dmtx join'ini buraya çekmek —
        # "geç gelen dmtx maskesi fazladan bir doğrulama turu açıyor" teorisi —
        # 19 dosyalık korpusta ÖLÇÜLDÜ ve HEPSİNDE YAVAŞLATTI (medyan 6.1→7.9 sn,
        # toplam −45.7 sn). Sebep: dmtx bu korpusta 19/19 dosyada SIFIR maske
        # üretiyor → dmtx_gec_m hiç dolmuyor → fazladan tur ZATEN açılmıyordu.
        # Yani kazanç yokken ~2 sn'lik blokan bekleme ekleniyordu. Asıl fırsat
        # burada değil: dmtx sıfır maske üretmesine rağmen kritik yolda ~2.6 sn
        # yakıyor (tam-çözünürlük geçişi) — ama o bir GÜVENLİK katmanı, budaması
        # ayrı ve dikkatli bir karar.
        dmtx_hazir = not _PARALEL_SEMBOL
        dmtx_tum_m, dmtx_gec_m = [], []
        if dmtx_hazir:  # seri düzen: dmtx bitti, maskesi erken sete girer
            dmtx_kucuk_m, dmtx_kucuk_r, dmtx_tam_m, dmtx_tam_r = _dmtx_f.result()
            for m in dmtx_kucuk_m:
                m["kutu"] = _kutu_geri(m["kutu"])
            dmtx_tum_m = dmtx_kucuk_m + (dmtx_tam_m if s < 0.999 else [])

        # (M1 FIX-Y3) DÜRÜST SAYIM: kutusu tamamen kadraj DIŞINA düşen sembol
        # maskesi _kutu_kirp'te sessizce siliniyordu — sinyal sayacı "bulundu"
        # derken görüntüde ne maske ne siyahlık denetimi kalıyordu (A5-Y3).
        # Kadraj dışı sembol maskesi = koordinat hatası = fail-closed
        # (aşağıda sembol_hata üzerinden GONDERME).
        sembol_kadraj_disi = [m for m in (zbar_m + dmtx_tum_m)
                              if _kutu_kirp(m["kutu"], W, H) is None]
        # (M1 FIX-Y3) dmtx maske kutuları AYRICA izlenir: doğrulama turlarında
        # bölge yeniden dmtx'ten geçirilir (_dmtx_hala_okunuyor).
        dmtx_kutulari = [m["kutu"] for m in dmtx_tum_m]

        maskeler = _kutulari_birlestir(
            dizi_m + etiket_m + dogum_m + konum_m + zbar_m + dmtx_tum_m, W, H)
        maskeli = _maskeleri_ciz(orij, maskeler)
        sembol_kutulari = [m["kutu"] for m in maskeler if "sembol" in m["tur"]]

        # ── doğrulama turu 1 (erken): metin izi + pyzbar tekrarı ──
        # (#1) pyzbar tekrarı sembol bulgusundan BAĞIMSIZ koşar: pass-1 sıfır
        # sembol bulduysa bile nihai TAM BOY görüntüde okunabilir TC'li QR/1D
        # kalmadığı kanıtlanır. Havuzda zbar işi bitti → tekrar için slot
        # boş; pyzbar'a yine tek noktadan girilir.
        tur_no = 1
        vkop, vgeri = _dogrulama_kopya(maskeli)
        _pyzbar_f = _havuz.submit(_pyzbar_maskeleri, maskeli) if _ZBAR_VAR else None
        _, v_satirlar = _dogrulama_ocr(vkop)  # (M1 FIX-K2) tam çözünürlük + şerit
        kalanlar = _rakam_zincirleri(v_satirlar) + _yildiz_kalinti(v_satirlar)
        # Doğrulama turu da barkod metnini yeniden yakalar: aynı koruma burada
        # da uygulanmazsa hem maskelenir hem "temiz değil" sayılıp gereksiz tur
        # açılır. Kutular vkop uzayında → vgeri ile orijinale ölçeklenir.
        kalanlar, _bark_v = _barkod_metinlerini_ele(kalanlar, ilac_bolgeleri, vgeri)
        sinyaller["ilac_barkod_korundu"] += _bark_v
        v_sembol, sembol_hata_v = [], []
        if _pyzbar_f is not None:
            sm, srap = _pyzbar_f.result()
            v_sembol.extend(sm)
            sembol_hata_v += [r["tip"] + "(dogrulama)" for r in srap
                              if r.get("tip") == "ZBAR_HATA"]

        # ── dmtx JOIN (paralel düzende erken doğrulamayla eşzamanlı bitti) ──
        if not dmtx_hazir:
            dmtx_kucuk_m, dmtx_kucuk_r, dmtx_tam_m, dmtx_tam_r = _dmtx_f.result()
            for m in dmtx_kucuk_m:
                m["kutu"] = _kutu_geri(m["kutu"])
            dmtx_tum_m = dmtx_kucuk_m + (dmtx_tam_m if s < 0.999 else [])
            dmtx_gec_m = dmtx_tum_m  # erken sete girmedi → geç eklenecek
            # (M1 FIX-Y3) geç gelen dmtx maskeleri de dürüst sayım + yeniden
            # okuma listelerine girer.
            sembol_kadraj_disi += [m for m in dmtx_gec_m
                                   if _kutu_kirp(m["kutu"], W, H) is None]
            dmtx_kutulari += [m["kutu"] for m in dmtx_gec_m]
    finally:
        _havuz.shutdown(wait=True)

    # sembol raporu eski kanonik sırayla: küçük(zbar,dmtx) + tam(zbar,dmtx)
    sembol_rapor = zbar_kucuk_r + dmtx_kucuk_r
    if s < 0.999:
        sembol_rapor = sembol_rapor \
            + [{**r, "gecis": "tam"} for r in zbar_tam_r] \
            + [{**r, "gecis": "tam"} for r in dmtx_tam_r]

    # Fail-closed: tarama runtime hatası verdiyse sembol katmanı BU görüntü
    # için eksik çalışmıştır — "sembol yok" sayıp geçilmez (bkz. FAIL-CLOSED 0).
    sembol_hata = [r["tip"] for r in sembol_rapor
                   if r.get("tip") in ("ZBAR_HATA", "DMTX_HATA")]
    sembol_hata += sembol_hata_v
    if sembol_kadraj_disi:
        # (M1 FIX-Y3) kadraj dışına düşen sembol maskesi = koordinat hatası;
        # maske çizilemedi ama sayaç "bulundu" diyordu → fail-closed bloke.
        sembol_hata.append("SEMBOL_MASKE_KADRAJ_DISI")
    # (-21 ⑦ⓑ) dmtx tamamlanma sinyali — izlenebilirlik + (M1 FIX-Y4)
    # DMTX_EKSIK_BLOKE politika anahtarı AÇIKSA karara da yansır (aşağıda);
    # varsayılan kapalıyken eski davranış: yalnız sunucu kayıtlarında birikir.
    sinyaller["dmtx_tamam"] = not any(
        r.get("tip") == "DMTX_TAMAMLANMADI" for r in sembol_rapor)

    # --- Sinyal sayımı (fail-closed) ---
    # NOT: tür adları bileşik olabilir ("tc_dizisi+ad_uzantisi") → 'in' ile say
    sinyaller["tc_dizisi"] = sum(1 for m in dizi_m if "tc_dizisi" in m["tur"])
    sinyaller["kismi_tc"] = sum(1 for m in dizi_m if "kismi_tc" in m["tur"])
    # (M1 FIX-K1) uzun_zincir MASKELENİR ama tc_sinyali'ne SAYILMAZ:
    # tek başına bir GONDERME'yi GONDER'e çeviremez (fail-closed iki yönde de
    # korunur: zincir karartılır + belirsiz kanıt gönderim kapısını açamaz).
    # Sayaç yalnız zincir bulunduğunda yazılır (izlenebilirlik).
    _uzun_n = sum(1 for m in dizi_m if "uzun_zincir" in m["tur"])
    if _uzun_n:
        sinyaller["uzun_zincir"] = _uzun_n
    sinyaller["checksum_gecen"] = sum(1 for m in dizi_m if m.get("checksum"))  # yalnız istatistik
    aileler = {m["tur"] for m in etiket_m}
    sinyaller["etiket_aileleri"] = sorted(aileler)
    sinyaller["sembol_maskesi"] = len(zbar_m) + len(dmtx_tum_m)
    sinyaller["dogum_tarih"] = len(dogum_m)
    sinyaller["dogum_konum"] = len(konum_m)
    cekirdek_aile = len(aileler & {"etiket:ad", "etiket:tc", "etiket:dogum"})
    tc_sinyali = (sinyaller["tc_dizisi"] + sinyaller["kismi_tc"]
                  + sinyaller["sembol_maskesi"]) > 0 or ("etiket:tc" in aileler)
    ad_maskeli = "etiket:ad" in aileler

    # ── erken turun hükmü: temiz + dmtx-geç maskesi yoksa bitti; aksi
    # halde maskeler güncellenir ve kalan turlar FINAL görüntüde koşar ──
    sembol_kacak = [k for k in sembol_kutulari if not _bolge_siyah_mi(maskeli, k)]
    if dmtx_hazir:
        # (M1 FIX-Y3) dmtx maskeleri ÇİZİLDİYSE (seri düzen) bölge yeniden
        # dmtx'ten geçirilir; hâlâ TC'li karekod çözülüyorsa kaçaktır.
        # (Paralel düzende dmtx maskesi henüz çizilmedi — sonraki turlar ve
        # nihai kontrol, çizilmiş FINAL görüntüde aynı denetimi koşar.)
        sembol_kacak += [k for k in dmtx_kutulari
                         if _dmtx_hala_okunuyor(maskeli, k)]
    dogrulama_temiz = True
    if kalanlar or v_sembol or sembol_kacak or dmtx_gec_m:
        for m in kalanlar:
            m["kutu"] = tuple(c * vgeri for c in m["kutu"])
        ek = kalanlar + v_sembol + [{"kutu": k, "tur": "sembol:tekrar"} for k in sembol_kacak]
        maskeler = _kutulari_birlestir(maskeler + ek + dmtx_gec_m, W, H)
        maskeli = _maskeleri_ciz(orij, maskeler)
        dogrulama_temiz = False
        sebepler.append(f"dogrulama turu {tur_no}: {len(kalanlar)} metin + "
                        f"{len(v_sembol)} pyzbar + {len(sembol_kacak)} sembol-kaçak maskelendi")
        if dmtx_gec_m:
            sebepler.append(f"dmtx-geç maskesi eklendi ({len(dmtx_gec_m)}) — "
                            "final görüntüde tam doğrulama koşulacak")
        # sembol kutu listesi FINAL maske setinden tazelenir (dmtx dahil);
        # her kutu çizilen maskeler kümesinin elemanıdır → siyahlık denetimi
        # koordinat/çizim hatasını yakalamaya devam eder.
        sembol_kutulari = [m["kutu"] for m in maskeler if "sembol" in m["tur"]]

    # ── (29 Tem) SÜRE BÜTÇESİ — sınırsız bekleme yok ─────────────────────
    # ÖLÇÜM: 12 MP'lik zor bir sayfada doğrulama 3 tam-çözünürlük geçişi
    # koştu ve dosya 46,1 saniye sürdü (korpus medyanı 4,5 sn). Eczacı 46
    # saniye bekleyip sonunda "tekrar çekin" duyuyordu — kabul edilemez.
    # Bütçe dolunca EK TUR AÇILMAZ. Bu YÖNÜ GEVŞETMEZ: döngüden
    # dogrulama_temiz=False çıkıldığında aşağıdaki mevcut kural zaten
    # GONDERME veriyor. Yani bütçe yalnız beklemeyi sınırlar, hiçbir görüntüyü
    # "temiz" saymaz.
    _butce = AYAR.get("SURE_BUTCESI_SN") or 0
    _butce_doldu = False
    while not dogrulama_temiz and tur_no < AYAR["DOGRULAMA_TURU"]:
        if _butce and (time.time() - t0) > _butce:
            _butce_doldu = True
            print(f"[MASKE] süre bütçesi doldu ({_butce}s) — ek doğrulama turu "
                  f"açılmadı, görüntü GÖNDERİLMEYECEK (fail-closed).", flush=True)
            break
        tur_no += 1
        vkop, vgeri = _dogrulama_kopya(maskeli)
        # pyzbar tekrarı doğrulama OCR'ı ile paralel (tek worker → pyzbar'a
        # tek giriş); sonuçlar eski sıralamayla birleştirilir.
        with ThreadPoolExecutor(max_workers=1) as _vhavuz:
            _pyzbar_f = _vhavuz.submit(_pyzbar_maskeleri, maskeli) \
                if _ZBAR_VAR else None
            _, v_satirlar = _dogrulama_ocr(vkop)  # (M1 FIX-K2)
            kalanlar = _rakam_zincirleri(v_satirlar) + _yildiz_kalinti(v_satirlar)
            kalanlar, _bark_v = _barkod_metinlerini_ele(
                kalanlar, ilac_bolgeleri, vgeri)
            sinyaller["ilac_barkod_korundu"] += _bark_v
            v_sembol = []
            if _pyzbar_f is not None:
                sm, srap = _pyzbar_f.result()
                v_sembol.extend(sm)
                sembol_hata += [r["tip"] + "(dogrulama)" for r in srap
                                if r.get("tip") == "ZBAR_HATA"]
        sembol_kacak = [k for k in sembol_kutulari if not _bolge_siyah_mi(maskeli, k)]
        # (M1 FIX-Y3) dmtx maskeleri bu noktada FINAL görüntüde çizili —
        # bölgeler yeniden dmtx'ten geçirilir (yerinde-maske kanıtı).
        sembol_kacak += [k for k in dmtx_kutulari
                         if _dmtx_hala_okunuyor(maskeli, k)]
        if not kalanlar and not v_sembol and not sembol_kacak:
            dogrulama_temiz = True
            break
        for m in kalanlar:
            m["kutu"] = tuple(c * vgeri for c in m["kutu"])
        ek = kalanlar + v_sembol + [{"kutu": k, "tur": "sembol:tekrar"} for k in sembol_kacak]
        maskeler = _kutulari_birlestir(maskeler + ek, W, H)
        maskeli = _maskeleri_ciz(orij, maskeler)
        # (M1, A5-D2) sembol kutu listesi HER maske güncellemesinde tazelenir —
        # tur ≥2'de eklenen sembol maskeleri de siyahlık denetimine girer.
        sembol_kutulari = [m["kutu"] for m in maskeler if "sembol" in m["tur"]]
        sebepler.append(f"dogrulama turu {tur_no}: {len(kalanlar)} metin + "
                        f"{len(v_sembol)} pyzbar + {len(sembol_kacak)} sembol-kaçak maskelendi")
    if not dogrulama_temiz:
        # Nihai kontrol döngüdekiyle AYNI denetim setini kullanır (daha
        # zayıf olamaz): rakam zinciri + yıldız kalıntısı + pyzbar tekrarı
        # + sembol-kutu siyahlığı. Herhangi biri iz bulursa temiz DEĞİL.
        vkop, vgeri_son = _dogrulama_kopya(maskeli)
        _, v_satirlar = _dogrulama_ocr(vkop)  # (M1 FIX-K2)
        son_kalan = _rakam_zincirleri(v_satirlar) + _yildiz_kalinti(v_satirlar)
        # ⚠️ ZORUNLU: ilaç barkodu metnini KASTEN maskelemiyoruz; burada da
        # ayıklanmazsa nihai kontrol onu "maske sonrası kalan TC izi" sayar ve
        # karar GONDERME'ye döner — yani reçete tamamen bloke olurdu.
        # (M1 FIX-Y1) NİHAİ kontrol SIKI kiptedir: muafiyet yalnız KESİN
        # (≥12 hane alt-dizi) payload eşleşmesini geçirir; bulanık _dizi_yakin
        # kapalı, checksum vetosu ve ad_uzantisi reddi her kipte etkin.
        # Barkod muafiyeti bir GONDERME hükmünü GONDER'e ÇEVİREMEZ: tespit
        # edilen gerçek TC izi buraya düşerse muafiyete sığamaz, bloke edilir.
        son_kalan, _bark_s = _barkod_metinlerini_ele(
            son_kalan, ilac_bolgeleri, vgeri_son, siki=True)
        sinyaller["ilac_barkod_korundu"] += _bark_s
        son_sembol = []
        if _ZBAR_VAR:
            sm, srap = _pyzbar_maskeleri(maskeli)
            son_sembol = sm
            sembol_hata += [r["tip"] + "(son-dogrulama)" for r in srap
                            if r.get("tip") == "ZBAR_HATA"]
        kacak = [k for k in sembol_kutulari if not _bolge_siyah_mi(maskeli, k)]
        # (M1 FIX-Y3) nihai kontrolde dmtx maskeleri son kez yeniden okunur.
        kacak += [k for k in dmtx_kutulari if _dmtx_hala_okunuyor(maskeli, k)]
        dogrulama_temiz = (not son_kalan) and (not son_sembol) and (not kacak)
    sinyaller["dogrulama_temiz"] = dogrulama_temiz

    # --- Fail-closed karar ---
    karar = "GONDER"
    sinyaller["belge_turu"] = belge_turu
    if belge_turu == "recete":
        # Bu iki kural yalnız reçete için: kaşede az kelime ve kimlik
        # yokluğu NORMALDİR (v3.5 kase modu).
        if sinyaller["kelime"] < AYAR["MIN_KELIME"]:
            karar = "GONDERME"
            sebepler.append(f"okuma yetersiz ({sinyaller['kelime']} kelime < {AYAR['MIN_KELIME']})")
        if not (tc_sinyali or ad_maskeli or cekirdek_aile >= 2):
            # 2. tur: bazı özel-matbu formlarda TC HİÇ basılmıyor (s.3/9) —
            # ad güvenle maskelendiyse form geçer; hiçbir kimlik sinyali yoksa bloke.
            karar = "GONDERME"
            sebepler.append("kimlik sinyali bulunamadı (TC izi / ad etiketi / ≥2 kimlik etiketi yok) — "
                            "matbu reçetede kimlik olmak zorunda, bulamadıysak biz kaçırdık")
    else:
        # kase modu: kimlik YOKLUĞU normaldir ama "hiçbir şey okuyamadım"
        # ile "kimlik yok" aynı şey değildir — tam dejenere okumada
        # (0 kelime) yokluk KANITLANAMAZ → fail-closed.
        if sinyaller["kelime"] == 0:
            karar = "GONDERME"
            sebepler.append("okuma dejenere (0 kelime) — kimlik yoklugu dogrulanamadi")
    if not dogrulama_temiz:
        karar = "GONDERME"
        if _butce_doldu:
            # Eczacıya gösterilecek sebep: "sistem yavaş" değil, yapılacak iş.
            sebepler.append(
                f"okuma yetersiz: goruntu sure butcesinde ({_butce}s) guvenle "
                "dogrulanamadi — daha net/duz bir fotograf gerekiyor")
        else:
            sebepler.append("doğrulama başarısız: maske sonrası TC izi hâlâ okunuyor")
    if AYAR.get("DMTX_EKSIK_BLOKE") and not sinyaller["dmtx_tamam"]:
        # (M1 FIX-Y4) dmtx bütçesi doldu = tarama KISMİ = "TC'li karekod yok"
        # iddiası kanıtlanamadı. Politika anahtarı açıksa fail-closed bloke;
        # kapalıyken sinyal (dmtx_tamam) sunucuya gitmeye devam eder
        # (varsayılan kapalı — korpus kanıtı: bütçe 19/19 dosyada doluyor,
        # açık olsaydı tüm meşru reçeteler bloke olurdu; bkz. CELISKI_M1).
        karar = "GONDERME"
        sebepler.append("dmtx taramasi butcede tamamlanamadi (kismi tarama) — "
                        "DMTX_EKSIK_BLOKE politikasi geregi gonderilmiyor")
    # ── (29 Tem) KONUM KAPISI — maskenin VARLIĞI değil, YERİ ───────────────
    # 28 Tem'de bulanık gerçek reçetede maskeler YANLIŞ yerlere düştü (tanı
    # satırı, ilaç satırı), hasta adı AÇIK gitti ve kapı GEÇİRDİ; çünkü kapı
    # yalnız "ad/TC maskesi üretildi mi" diye soruyordu.
    if belge_turu == "recete" and karar == "GONDER":
        _kk_ok, _kk_sebep = _konum_kapisi(maskeler, H)
        sinyaller["konum_kapisi"] = _kk_ok
        if not _kk_ok:
            karar = "GONDERME"
            sebepler.append(_kk_sebep)

    if sembol_hata:
        # #FAIL-CLOSED: sembol taraması hata verdiyse o katman bu görüntüde
        # EKSİK taranmıştır — sessizce geçilmez, görüntü gönderilmez.
        karar = "GONDERME"
        sinyaller["sembol_hata"] = sorted(set(sembol_hata))
        sebepler.append("sembol taramasi calistirilamadi ("
                        + ", ".join(sorted(set(sembol_hata)))
                        + ") — TC'li sembol yoklugu dogrulanamadi")
    if karar == "GONDER":
        sebepler.append("kimlik sinyalleri bulundu, maskelendi ve doğrulandı")

    sinyaller["olcek"] = round(s, 3)
    return {
        "karar": karar,
        "sebepler": sebepler,
        "maskeler": [{"kutu": tuple(int(c) for c in m["kutu"]), "tur": m["tur"]} for m in maskeler],
        "sinyaller": sinyaller,
        "semboller": sembol_rapor,
        "maskeli_bytes": _jpeg_bytes(maskeli),
        "boyut": (W, H),
        # (M1, A5-O8) etkin emniyet zarfının kanonik özeti — sunucu,
        # zayıflatılmış AYAR ile üretilmiş çıktıyı ayırt edebilsin.
        "ayar_ozeti": _ayar_ozeti(),
        "sure_sn": round(time.time() - t0, 2),
    }


# ═════════════════════════════════════════════════════════════════════════
# (29 Tem 2026) KONUM KAPISI — "maske VAR mı" değil, "DOĞRU YERDE mi"
#
# ARIZA: 28 Tem'de bulanık gerçek reçetede maskeler yanlış yerlere düştü
# (etiket:ad tanı satırına, tc_dizisi ilaç satırına), hasta adı AÇIK gitti ve
# fail-closed kapısı GEÇİRDİ — çünkü kapı yalnız maskenin ÜRETİLDİĞİNİ
# doğruluyordu, nereye düştüğünü değil.
#
# EŞİK TAHMİNLE DEĞİL ÖLÇÜMLE KONDU (korpus, 14 dosya / 23 kimlik maskesi):
#   sağlıklı reçetelerde kimlik maskelerinin dikey merkezi (y/H):
#     min 0.088 · medyan 0.131 · dosya başına EN ÜSTTEKİ maskenin en kötüsü 0.233
#   arıza vakasında: ad 0.32 · TC 0.52  → hiçbir kimlik kanıtı üst bantta YOK
# Eşik 0.35: sağlıklı en-kötü (0.233) ile arasında ~%50 pay var, arıza vakası
# ise iki kuralın İKİNCİSİNE takılır (TC üst bantta değil).
#
# İKİ KURAL (ikisi de korpusun tamamında geçerli):
#   1) En az bir kimlik maskesi üst bantta olmalı (y < 0.35).
#   2) TC türü maske ÜRETİLDİYSE, en az biri üst bantta olmalı. TC'nin sayfanın
#      ortasında/altında "bulunması" tipik yanlış-yerleşim imzasıdır.
# Alt bantta EK maske olması sorun değildir (korpusta iki dosyada y=0.905'te
# meşru ikinci ad geçişi var) — kural VARLIK arar, yokluk dayatmaz.
#
# YÖN: bu kapı yalnızca GONDER→GONDERME yapabilir. Hiçbir reçeteyi
# gevşetmez; en kötü ihtimalle eczacıya "fotoğrafı tekrar çekin" dedirtir.
# ═════════════════════════════════════════════════════════════════════════
KONUM_UST_BANT = 0.35
_KIMLIK_TUR_IZLERI = ("etiket:ad", "ad_uzantisi", "etiket:tc", "tc_dizisi",
                      "kismi_tc", "etiket:dogum", "dogum_tarih")
_TC_TUR_IZLERI = ("etiket:tc", "tc_dizisi", "kismi_tc")


def _konum_kapisi(maskeler, yukseklik):
    """(ok, sebep) — kimlik maskeleri sayfanın DOĞRU yerinde mi?

    SAF fonksiyon (görüntüye dokunmaz) — birim testi kolay olsun diye ayrıldı.
    Kimlik maskesi HİÇ yoksa bu kapı karar vermez (o durumu 'kimlik sinyali
    bulunamadı' kuralı zaten yakalar) → (True, "").
    """
    try:
        H = float(yukseklik or 0)
    except (TypeError, ValueError):
        H = 0.0
    if H <= 0:
        return True, ""

    def _y_orani(m):
        kutu = m.get("kutu") or (0, 0, 0, 0)
        return (float(kutu[1]) + float(kutu[3]) / 2.0) / H

    def _tur(m):
        return str(m.get("tur") or "")

    kimlikler = [m for m in (maskeler or [])
                 if any(t in _tur(m) for t in _KIMLIK_TUR_IZLERI)]
    if not kimlikler:
        return True, ""

    if not any(_y_orani(m) < KONUM_UST_BANT for m in kimlikler):
        en_ust = min(_y_orani(m) for m in kimlikler)
        return False, (
            "konum kapisi: hicbir kimlik maskesi ust bantta degil "
            f"(en ustteki y={en_ust:.2f} > {KONUM_UST_BANT}) — maskeler yanlis "
            "yere dusmus olabilir (bulanik/egik fotograf); goruntu gonderilmedi")

    tc_maskeleri = [m for m in kimlikler if any(t in _tur(m) for t in _TC_TUR_IZLERI)]
    if tc_maskeleri and not any(_y_orani(m) < KONUM_UST_BANT for m in tc_maskeleri):
        en_ust_tc = min(_y_orani(m) for m in tc_maskeleri)
        return False, (
            "konum kapisi: TC maskesi ust bantta degil "
            f"(en ustteki TC y={en_ust_tc:.2f} > {KONUM_UST_BANT}) — TC'nin "
            "sayfa ortasinda bulunmasi yanlis-yerlesim imzasidir; "
            "goruntu gonderilmedi")

    return True, ""


# ═════════════════════════════════════════════════════════════════════════
# (29 Tem 2026) YAN/TERS ÇEKİM KURTARMA — "0 kelime" yolunda, YALNIZ orada
#
# SAHA VAKASI: kullanıcı reçeteyi yan çekti. Sayfa net olmasına rağmen OCR
# 0 kelime okudu → "okuma yetersiz (0 kelime < 12)" → reçete reddedildi ve
# eczacıya "fotoğraf yeterince net değil" dendi. Fotoğraf NETTİ; sorun YÖNDÜ.
#
# NEDEN BUGÜNE KADAR ÇALIŞIYORDU: AYAR["OSD_DENE"]=False, gerekçesi "VisionKit
# + sunucu yonu_duzelt zaten hallediyor". Ama sunucunun yön düzeltmesi
# MASKELEMEDEN SONRA koşuyor — PC'de maskeleme yan sayfayla yapılıyor.
#
# TASARIM: yön denemesi YALNIZ zaten reddedilmiş sayfada koşar → sağlıklı
# reçetenin süresine sıfır etki. Deneme başarısızsa ORİJİNAL sonuç döner, yani
# kurtarma bir kararı GONDER'den GONDERME'ye ÇEVİREMEZ; yalnız tersi mümkün.
# ═════════════════════════════════════════════════════════════════════════
_YON_KURTAR = os.getenv("REOTA_YON_KURTAR", "1").strip() not in ("0", "false", "hayir")
_YON_SEBEP_IZLERI = ("okuma yetersiz", "okuma dejenere", "kimlik sinyali bulunamadı")


def _yon_adaylari(foto_bytes: bytes):
    """Denenecek döndürme açıları — HEDEFE KİLİTLİ, kör deneme YOK.

    Neden dar tutuldu: her aday tam bir boru hattı koşusu demek. Körlemesine
    3 aday denemek, YÖNÜ DÜZGÜN ama başka sebeple reddedilen sayfaların
    "tekrar çekin" cevabını 5 sn'den 27 sn'ye çıkarıyordu (ölçüldü) — oysa
    ürün sahibi kararı hızlı red yönünde.

    Ayrım ölçüte bağlandı: reçete kâğıdı DİKEY bir belgedir; yan çekilmiş
    sayfa YATAY (genişlik > yükseklik) gelir. Bu imza varsa 90/270 denenir
    (OSD bir şey diyorsa o öne alınır). Dikey ama hiç okunamayan sayfada tek
    olasılık 180°'dir, yalnız o denenir.
    """
    try:
        img = Image.open(io.BytesIO(foto_bytes))
        img.load()
        img = ImageOps.exif_transpose(img)
        G, Y = img.size
    except Exception:
        return []

    if G > Y:                        # YATAY → yan çekim imzası
        adaylar = [270, 90]
        try:
            m = re.search(r"Rotate:\s*(\d+)", pytesseract.image_to_osd(img))
            aci = int(m.group(1)) % 360 if m else 0
            if aci in (90, 270):     # OSD'yi yalnız makul dediğinde öne al
                adaylar.remove(aci)
                adaylar.insert(0, aci)
        except Exception:
            pass
        return adaylar
    # DİKEY sayfada deneme YOK. 180° (baş aşağı) teorik olarak mümkün ama
    # ölçüldü: dikey sayfalara 180° denemesi eklemek, yönü DÜZGÜN olup başka
    # sebeple reddedilen reçetelerin "tekrar çekin" cevabını 3-5 sn'den
    # 7-12 sn'ye çıkarıyordu. Ürün sahibi kararı hızlı red yönünde; sahada
    # bildirilen vaka da yan çekimdi. Baş aşağı çekim görülürse burası açılır.
    return []


def _dondur_bytes(foto_bytes: bytes, aci: int) -> bytes:
    img = Image.open(io.BytesIO(foto_bytes))
    img.load()
    img = ImageOps.exif_transpose(img)
    cikti = io.BytesIO()
    img.rotate(-aci, expand=True).save(cikti, format="JPEG", quality=95)
    return cikti.getvalue()


def tc_izi_var_mi(foto_bytes: bytes):
    """SUNUCU tripwire kapısı (Parça 4'te api.py'ye girecek).
    Gelen görüntüde rakam dizisi (10+ hane, M1 FIX-K1) / kısmi-TC / yıldız
    kalıntısı izi arar; pyzbar varsa TC'li QR/1D sembolü de tarar (M1, A5-O7).
    Etiketlere BAKMAZ (maskeli görüntüde etiketler görünür kalır — normal).
    (M1 FIX-K2) OCR tespit çözünürlüğünün ALTINDA koşamaz; varsayılan tavan
    None = tam çözünürlük.
    Dönen: (bulundu: bool, detay: dict). Değer döndürmez, sadece sayı.
    FAIL-CLOSED: decode/OCR çalıştırılamazsa, HİÇ kelime okunamazsa veya
    sembol taraması hata verirse 'iz VAR' sayılır — "emin değilim" asla
    "temiz" anlamına gelmez."""
    t0 = time.time()
    try:
        img = _goruntu_hazirla(foto_bytes)
        tavan = _dogrulama_tavani()
        vs = 1.0 if tavan is None else min(1.0, tavan / max(img.size))
        if vs < 0.999:
            img = img.resize((int(img.size[0] * vs), int(img.size[1] * vs)))
        # sunucu kapısı: düzen varsaymadan, DUYARLI eşikle tara (#14; A5-O1:
        # güveni okunamayan kelime bu geçişte TUTULUR; M1 FIX-K2: tam
        # çözünürlük + şerit birleşimi — küçük punto kör noktası kapalı)
        kelimeler, satirlar = _dogrulama_ocr(img)
    except Exception as e:
        # Tespit koşamadı → temizlik KANITLANAMAZ → iz VAR say (fail-closed)
        return True, {
            "iz_sayisi": -1,
            "turler": ["tespit_hatasi"],
            "hata": type(e).__name__,
            "sure_sn": round(time.time() - t0, 2),
        }
    if not kelimeler:
        # Dejenere okuma: 0 kelime — "okuyamadım" ile "temiz" aynı değildir
        return True, {
            "iz_sayisi": 0,
            "kelime": 0,
            "turler": ["dejenere_okuma"],
            "sure_sn": round(time.time() - t0, 2),
        }
    izler = _rakam_zincirleri(satirlar) + _yildiz_kalinti(satirlar)
    # (M1, A5-O7) sembol katmanı: pyzbar varsa TC'li QR/1D da iz sayılır;
    # ilaç barkodu METNİ, PC kapısıyla aynı pozitif-kanıt muafiyetinden
    # (SIKI kip) geçer — meşru barkodlu maskeli reçete kapıda takılmaz.
    sembol_iz = 0
    sembol_katmani = "yok"
    if _ZBAR_VAR and AYAR["SEMBOL_ACIK"]:
        sembol_katmani = "pyzbar"
        zbar_m, zbar_r = _zbar_taramasi(img)
        if any(r.get("tip") == "ZBAR_HATA" for r in zbar_r):
            return True, {
                "iz_sayisi": -1,
                "kelime": len(kelimeler),
                "turler": ["sembol_hatasi"],
                "sembol_katmani": sembol_katmani,
                "sure_sn": round(time.time() - t0, 2),
            }
        bolgeler = _ilac_barkod_bolgeleri(zbar_r)
        izler, _ = _barkod_metinlerini_ele(izler, bolgeler, siki=True)
        sembol_iz = len(zbar_m)
    turler = sorted({i["tur"] for i in izler} |
                    ({"sembol"} if sembol_iz else set()))
    return (len(izler) + sembol_iz) > 0, {
        "iz_sayisi": len(izler) + sembol_iz,
        "kelime": len(kelimeler),
        "turler": turler,
        "sembol_katmani": sembol_katmani,
        "ayar_ozeti": _ayar_ozeti(),
        "sure_sn": round(time.time() - t0, 2),
    }


if __name__ == "__main__":
    yol = tesseract_ayarla()
    print(f"tesseract: {yol}")
    print(f"zbar: {'VAR' if _ZBAR_VAR else 'YOK'} | dmtx: {'VAR' if _DMTX_VAR else 'YOK'}")
    if len(sys.argv) > 1:
        with open(sys.argv[1], "rb") as f:
            s = maskele(f.read())
        print({k: v for k, v in s.items() if k != "maskeli_bytes"})
