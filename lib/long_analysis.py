#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YouTube Long-Form Title & Description Generator

Functions:
    generate_long_analysis(video_id, download_timestamp) -> bool
"""

import os
import re
import datetime
import warnings

warnings.filterwarnings('ignore', message='Core Pydantic V1 functionality')

from dotenv import load_dotenv
load_dotenv()

from lib.fal_client_helpers import call_fal_llm

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEMP_DIR = os.path.join(PROJECT_DIR, "data", "temp")

BOILERPLATE_TEXT = """DİLER HOBİ HAKKINDA
Videomuzda kullanılan tüm malzemelere ve çok daha fazlasına Diler Hobi'den ulaşabilirsiniz.
Online Alışveriş: https://www.dilerhobi.com/
Instagram: https://instagram.com/dilerhobi
Adresimiz: Bostancı Mah. Tayyareci Resmi Sokak 28/1 Kadıköy, İstanbul

Daha fazla proje ve ilham için kanalımıza abone olmayın!"""

PROMPT_TEMPLATE = """Sen deneyimli bir YouTube İçerik Üreticisisin. Aşağıdaki instagramda yayınlanmış olan videonun orijinal açıklaması ve sadeleştirilmiş konuşma transkriptini incele.
KRİTİK BİLGİ: Videonun orijinal yayınlanma tarihi: {post_date_string}
KURALLAR:\\
1. **TITLE (Başlık):** EN FAZLA 70 karakter olmalı (boşluk ve emoji dahil). Yazdıktan sonra karakter sayısını kontrol et; 70'i aşıyorsa kısalt. Vurucu, duygusal ve merak uyandıran bir başlık üret. Başlıkta konu (örgü/proje) ve duygu birleşmelidir.
2. **DESCRIPTION (Açıklama):** Aşağıdaki formatı kullanmalısın:
   a. Giriş: Videonun ana temasını özetleyen 4-5 cümle yaz. **Yukarıda 'KRİTİK BİLGİ' olarak verilen yayınlanma tarihini mutlaka giriş metninde belirtiyor ol.** Orijinal metinde bir duygu varsa onu da buraya taşı. Bir yerinde bu videonun aslen instagramda yayınladığı bilgisini de ver, arkasından bir satır boşluk ver
   b. Zaman Damgaları: Transkriptin en önemli 5-10 arası ana konu değişimini/bölümünü belirle. Format: '00:00 Giriş', '01:30 Teknik Başlangıç', vb. olmalı, bunları alt alta ekle.
   c. Boş Satır: **~ işareti koy ve altında bir satır boş bırak.** Bu işaret, kodda Diler Hobi bilgilerine dönüştürülecektir.
   d. Hashtagler: İçerikle ilgili, SEO amaçlı olan, en az 5, en fazla 8 adet alakalı Türkçe hashtag tek satırda boşluk ile ayırarak ekle.

Cevabını sadece şu formatta ver; başka HİÇBİR ek metin kullanma:
Başlık: [Metin]
Açıklama: [Metin]

ORİJİNAL AÇIKLAMA: '{raw_caption}'
SADELEŞTİRİLMİŞ TRANSKRİPT:
{simplified_transcript_text}"""

MONTHS_TR = {
    1: 'Ocak', 2: 'Şubat', 3: 'Mart', 4: 'Nisan',
    5: 'Mayıs', 6: 'Haziran', 7: 'Temmuz', 8: 'Ağustos',
    9: 'Eylül', 10: 'Ekim', 11: 'Kasım', 12: 'Aralık'
}


# --- HELPERS ---

def format_post_date(download_timestamp):
    """Unix timestamp → '15 Ocak 2024' formatı."""
    dt = datetime.datetime.fromtimestamp(download_timestamp)
    return f"{dt.day} {MONTHS_TR[dt.month]} {dt.year}"


def load_transcript(video_id):
    """İyileştirilmiş transcript varsa onu, yoksa ham olanı döner."""
    improved = os.path.join(TEMP_DIR, f"{video_id}_ozet_elevenlabs_improved.txt")
    raw      = os.path.join(TEMP_DIR, f"{video_id}_ozet_elevenlabs.txt")
    for path in (improved, raw):
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as f:
                return f.read().strip()
    return None


def load_caption(video_id):
    """data/temp/{video_id}_caption.txt içeriğini döner; yoksa boş string."""
    caption_path = os.path.join(TEMP_DIR, f"{video_id}_caption.txt")
    if os.path.exists(caption_path):
        with open(caption_path, 'r', encoding='utf-8') as f:
            return f.read().strip()
    return ""


def apply_boilerplate(description):
    """Açıklamadaki ~ işaretini BOILERPLATE_TEXT ile değiştirir."""
    return re.sub(r'~[ \t]*\n?', BOILERPLATE_TEXT + '\n\n', description)


def parse_llm_response(response_text):
    """LLM yanıtından başlık ve açıklama metnini ayıklar."""
    title_match = re.search(r'^Başlık:\s*(.+)$', response_text, re.MULTILINE)
    desc_match  = re.search(r'^Açıklama:\s*(.+)', response_text, re.MULTILINE | re.DOTALL)
    title       = title_match.group(1).strip() if title_match else ""
    description = desc_match.group(1).strip()  if desc_match  else ""
    return title, description


# --- LLM CALLS ---

def _call_fal(prompt):
    return call_fal_llm(prompt, temperature=1.0)


# --- MAIN ENTRY ---

def generate_long_analysis(video_id, download_timestamp):
    """
    Verilen video için YouTube başlığı ve açıklaması üretir.
    Çıktı: data/temp/{video_id}_title.txt

    Returns:
        True  → başarılı
        False → hata
    """
    output_path = os.path.join(TEMP_DIR, f"{video_id}_title.txt")

    if os.path.exists(output_path):
        print(f"  [long-analysis] Zaten mevcut, atlanıyor: {os.path.basename(output_path)}")
        return True

    transcript = load_transcript(video_id)
    caption    = load_caption(video_id)

    if not transcript:
        if not caption:
            print(f"  [long-analysis] Ne transcript ne caption var: {video_id}")
            return False
        print(f"  [long-analysis] Transcript boş (konuşma tespit edilemedi) — "
              f"sadece Instagram caption'ı ile devam ediliyor: {video_id}")
        transcript = ("(Bu videoda konuşma tespit edilemedi — sadece görsel/müzik içerik var. "
                       "Sadece yukarıdaki ORİJİNAL AÇIKLAMA'ya dayanarak üret, zaman damgası "
                       "bölümü ekleme.)")

    post_date_str   = format_post_date(download_timestamp)
    print(f"  [long-analysis] Tarih: {post_date_str}")

    prompt = PROMPT_TEMPLATE.format(
        post_date_string=post_date_str,
        raw_caption=caption,
        simplified_transcript_text=transcript
    )

    #print(prompt,flush=True)

    raw_response = _call_fal(prompt)

    #print("********", flush=True)
    #print(raw_response,flush=True)
    if not raw_response:
        print(f"  [long-analysis] LLM yanıt vermedi")
        return False

    title, description = parse_llm_response(raw_response)
    if not title or not description:
        print(f"  [long-analysis] Yanıt ayrıştırılamadı")
        print(f"  Ham yanıt: {raw_response[:300]}")
        return False

    description = apply_boilerplate(description)

    output = f"Başlık: {title}\n\nAçıklama:\n{description}"
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write(output)

    print(f"  [long-analysis] Kaydedildi: {os.path.basename(output_path)}")
    #print(f"  Başlık: {title}")
    return True
