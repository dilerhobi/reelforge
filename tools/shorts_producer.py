#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Instagram Shorts Üretici - AI Destekli Video Analiz ve Render Motoru
Diler Hobi Instagram kanalı için örgü elbise ve çanta videoları işler.

Kullanım: python shorts_producer.py <long_video_id> <shorts_count>
Örnek: python shorts_producer.py 18064420325624903 3
"""

import os
import sys
import re
import json
import random
import subprocess
import time
from datetime import datetime
from dotenv import load_dotenv
from PIL import Image, ImageFont, ImageDraw
from pilmoji import Pilmoji

# Ensure project root is on sys.path so lib/ imports work when running from tools/
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.metadata_formatter import save_metadata_file
from lib.karaoke_subtitle_generator import create_karaoke_ass_for_clip
from lib.fal_client_helpers import call_fal_llm, FAL_API_KEY
from lib.telegram_notifier import notify_analysis_no_candidates

# --- AYARLAR VE SABİTLER ---

# .env dosyasını yükle
load_dotenv()

# Script'in bulunduğu dizini tespit et ve çalışma klasörünü ayarla
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)  # project root (one level above tools/)
BASE_DIR = os.path.join(PROJECT_DIR, "data")
DOWNLOAD_DIR = os.path.join(BASE_DIR, "files")  # Video ve transcript dosyaları buraya kaydedilir
TEMP_DIR = os.path.join(BASE_DIR, "temp")        # Geçici ve yardımcı dosyalar buraya kaydedilir

# Font paths (bundled with project)
BEBAS_FONT_PATH = os.path.join(PROJECT_DIR, "data", "asset", "fonts", "Bebas_Neue", "BebasNeue-Regular.ttf")
BEBAS_FONT_DIR = os.path.join(PROJECT_DIR, "data", "asset", "fonts", "Bebas_Neue")
TIKTOK_SANS_FONT_FILE = os.path.join(PROJECT_DIR, "data", "asset", "fonts", "TikTok_Sans", "static", "TikTokSans-SemiBold.ttf")
TIKTOK_SANS_FONT_DIR = os.path.join(PROJECT_DIR, "data", "asset", "fonts", "TikTok_Sans", "static")

# Frame dimensions and dead zone (UI elements below 75% are hidden by platform chrome)
FRAME_WIDTH = 1080
FRAME_HEIGHT = 1920
DEAD_ZONE_RATIO = 0.75

# Shorts süre kısıtlamaları
# Hedef aralık (prompt'ta AI'a bu istenir): 60-90s
# Kabul aralığı (kod tarafında fiili filtre): 40-120s — AI süreyi biraz kaçırsa da
# (örn. 95-110s'lik doğal bir hikaye bloğu) klip tamamen reddedilmesin diye geniş tutulur.
MIN_CLIP_DURATION = 60
MAX_CLIP_DURATION = 90
MIN_CLIP_DURATION_ACCEPT = 40
MAX_CLIP_DURATION_ACCEPT = 120  # ideal üst sınır
MAX_CLIP_DURATION_HARD = 180    # YouTube Shorts mutlak üst sınırı — sadece aday yetmezse kullanılır

# Emoji overlay constants (must stay in sync with karaoke_subtitle_generator.py style values)
ASS_MARGIN_V = 548      # MarginV in ASS style (pixels from bottom)
ASS_FONT_SIZE = 92      # Fontsize in ASS style
EMOJI_SIZE = 92         # emoji PNG canvas size
FLUENT_MAP_PATH = os.path.join(PROJECT_DIR, "data", "asset", "fluentui-emoji", "emoji_map.json")
EMOJI_OVERLAY_Y = FRAME_HEIGHT - ASS_MARGIN_V - ASS_FONT_SIZE - EMOJI_SIZE - 10 - 1 * int(ASS_FONT_SIZE * 1.2)  # 3 subtitle lines above subtitle

# --- AI ANALİZ MOTORU (fal.ai) ---


def _coerce_seconds(value):
    """
    Modelin start_sec/end_sec için döndürdüğü değeri saniyeye çevirir.
    fal.ai üzerinden response_schema (tip zorlaması) olmadığı için model bazen
    "1:49" gibi mm:ss string'i döndürebiliyor; bu durumu da saniyeye çevirir.
    Geçersiz/dönüştürülemeyen değerlerde None döner.
    """
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        value = value.strip()
        if ':' in value:
            parts = value.split(':')
            try:
                parts = [int(p) for p in parts]
            except ValueError:
                return None
            seconds = 0
            for p in parts:
                seconds = seconds * 60 + p
            return seconds
        try:
            return int(float(value))
        except ValueError:
            return None
    return None


def rank_key(clip):
    """İdeal süreli (<=120s) klipler önce, kendi içinde skora göre. Uzun (120-180s) klipler sadece boşluk doldurur."""
    return (bool(clip.get('over_ideal')), -clip['viral_score'])


def merge_candidates(first, second):
    """İki deneme sonucunu birleştirir; zamanca %50'den fazla çakışanlardan rank'i iyi olanı tutar."""
    kept = []
    for c in sorted(first + second, key=rank_key):
        c_len = c['end_sec'] - c['start_sec']
        overlaps = False
        for k in kept:
            inter = min(c['end_sec'], k['end_sec']) - max(c['start_sec'], k['start_sec'])
            if inter > 0.5 * min(c_len, k['end_sec'] - k['start_sec']):
                overlaps = True
                break
        if not overlaps:
            kept.append(c)
    return kept


def analyze_all_clips_with_ai(video_id, full_transcript_text, total_duration):
    """
    Tüm altyazı metnini tek bir çağrıda gönderir ve potansiyel klip listesini JSON olarak alır.
    fal.ai (openrouter/router) kullanılıyor — fallback yok, JSON parse hatalarında aynı
    çağrı MAX_JSON_RETRIES kadar tekrarlanır.

    Süre kontrolü (MIN/MAX_CLIP_DURATION), AI'ın ham start_sec/end_sec değerleri yerine
    cümle sınırına SNAP EDİLMİŞ değerlerle yapılır — render sırasında zaten uygulanan snap
    ±10s'e kadar süreyi değiştirebildiği için, ham süreyle erken eleme yanlış negatif/pozitif
    sonuçlara yol açıyordu.
    """
    MAX_JSON_RETRIES = 3
    words = load_word_timestamps(video_id)

    raw_text = ""
    json_attempt = 0

    #print(prompt, flush=True)  # Prompt'u konsola yazdır (isteğe bağlı, debug için)

    while json_attempt < MAX_JSON_RETRIES:
        if json_attempt == 0:
            print(f"   -> Yapay Zeka ile TOPLU Analiz Başlatıldı (fal.ai / anthropic/claude-haiku-5.5 kullanılıyor)...")
        try:
            # Kullanıcının sağladığı, bağlam içeren Prompt kullanıldı.
            prompt = (
                f"Sen bir video içerik uzmanısın. Sana Diler Hobi YouTube Shorts kanalında yayınlanacak videoları göndereceğim.\n"
                f"Bu videolar Diler Hobi dükkanındaki örgü elbise ve örgü çanta üzerine olan sohbetleri içeriyor. YouTube Shorts için optimize edilmiş dikey (9:16) kısa videolar üretiyoruz.\n"
                f"Aşağıdaki {total_duration} saniyelik Long-form videonun tamamının transkripti ektedir. Video süresinin tamamı için analiz yap ve en viral olma potansiyeli yüksek, anlamlı başlangıç ve bitiş noktalarına sahip kesitler bul.\n\n"
                f"YouTube Shorts viral faktörleri:\n"
                f"- İlk 3 saniyede güçlü hook (dikkat çekici başlangıç)\n"
                f"- 60 saniye maksimum izlenme süresi hedefi\n"
                f"- Dikey formatda görsel olarak ilgi çekici anlar\n"
                f"- Merak uyandıran veya duygusal zirve içeren kesitler\n"
                f"- Başlık ve açıklama YouTube Shorts için optimize edilmeli\n\n"
                f"KRİTİK KURALLAR:\n"
                f"1. Her klip {MIN_CLIP_DURATION} ile {MAX_CLIP_DURATION} saniye arasında olmalıdır.\n"
                f"2. Her klip, duygusal zirve, önemli bir bilgi veya merak uyandıran bir olayın başladığı ve bittiği yerleri içermelidir.\n"
                f"3. Toplamda en az 3, en fazla 10 klip adayı üret.\n"
                f"4. Başlangıç ve bitiş saniyeleri (start_sec, end_sec) transkriptteki zaman damgalarıyla eşleşmelidir.\n"
                f"5. start_sec ve end_sec KESİNLİKLE 0 ile {total_duration} (videonun toplam süresi, saniye) "
                f"arasında olmalıdır — bu videoda {total_duration} saniyeden sonrası YOKTUR, transkriptte yer "
                f"almayan veya {total_duration}'ı aşan bir zaman damgası ASLA üretme.\n"
                f"6. Gereksiz '...' ve çift tırnak işaretlerini metinlerden sil.\n\n"
                f"7. Başlıklar yeterince kısa, vurucu ve merak uyandırıcı olmalıdır.\n"
                f"8. Başlıklarda gerektiğinde emoji kullanılmalıdır.\n"
                f"9. Başlıklarda ASLA zaman damgası vb. kullanma!\n"
                f"10. Açıklamalar samimi, içten ve izleyiciyi etkileşimde bulunmaya teşvik edici bir tonda yazılmalıdır.\n\n"
                f"Transkript (mm:ss: Konuşma Metni):\n"
                f"--- TRANSKRİPT BAŞLANGIÇ ---\n"
                f"{full_transcript_text}\n"
                f"--- TRANSKRİPT SONU ---\n\n"
                f"Cevabını **sadece** şu JSON formatında ver. Başında veya sonunda ek metinler, açıklamalar veya kod blokları kullanma:\n"
                f'{{"clips": [\n'
                f' {{"start_sec": [BAŞLANGIÇ_SANİYE], "end_sec": [BİTİŞ_SANİYE], "viral_score": [1.0-10.0 ARASI PUAN], "title": "[VURUCU BAŞLIK, MAX 70 KARAKTER]", "description": "[AÇIKLAMA METNİ, SAMİMİ VE İÇTEN TONDA]", "tags": "[HASTAGLER, # ile ayrılmış]"}},\n'
                f' ...\n'
                f']}}'
            )

            raw_text = call_fal_llm(prompt, temperature=0.7, max_tokens=8192, json_mode=True, reasoning=True)
            if raw_text is None:
                json_attempt += 1
                print(f"   ❌ fal.ai API Hatası (Deneme {json_attempt}/{MAX_JSON_RETRIES})")
                if json_attempt < MAX_JSON_RETRIES:
                    wait_time = 2 ** (json_attempt - 1)
                    print(f"   -> Bekleniyor... ({wait_time}s)")
                    time.sleep(wait_time)
                continue

            # JSON temizleme ve parse
            raw_text = re.sub(r'```json|```', '', raw_text, flags=re.IGNORECASE).strip()
            # Fix invalid escape sequences (e.g. \. \, in Turkish text) before parsing
            raw_text = re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', raw_text)

            # JSON parse deneme
            ai_output = None
            try:
                ai_output = json.loads(raw_text)
            except json.JSONDecodeError as parse_error:
                # Hata varsa manuel temizlik yap
                print(f"   ⚠️  JSON parse hatası, manuel parsing deneniyor...")

                # Manuel parsing: satır satır oku ve JSON objeleri oluştur
                clips = []
                lines = raw_text.split('\n')
                current_clip = {}
                in_clips_array = False
                in_clip_object = False
                in_transcript_array = False
                transcript_items = []
                current_key = None
                current_value = ""

                for line in lines:
                    line = line.strip()

                    if '"clips"' in line:
                        in_clips_array = True
                        continue

                    if in_clips_array and line.startswith('{'):
                        in_clip_object = True
                        current_clip = {}
                        continue

                    if in_clip_object and line.startswith('}'):
                        if current_key and current_value:
                            current_clip[current_key] = current_value.strip('"').strip()
                        if current_clip:
                            # Sayısal alanları dönüştür
                            try:
                                if 'start_sec' in current_clip:
                                    current_clip['start_sec'] = int(float(current_clip['start_sec']))
                                if 'end_sec' in current_clip:
                                    current_clip['end_sec'] = int(float(current_clip['end_sec']))
                                if 'viral_score' in current_clip:
                                    current_clip['viral_score'] = float(current_clip['viral_score'])
                            except:
                                pass
                            if 'transcript' not in current_clip:
                                current_clip['transcript'] = transcript_items if transcript_items else []
                            clips.append(current_clip)
                        in_clip_object = False
                        transcript_items = []
                        current_key = None
                        current_value = ""
                        continue

                    if in_clip_object:
                        # Key-value parse et
                        if '":' in line and not in_transcript_array:
                            if current_key and current_value:
                                current_clip[current_key] = current_value.strip('"').strip()
                                current_key = None
                                current_value = ""

                            parts = line.split('":', 1)
                            if len(parts) == 2:
                                current_key = parts[0].strip().strip('"')
                                current_value = parts[1].strip().rstrip(',').strip()

                                if current_key == 'transcript':
                                    in_transcript_array = True
                                    transcript_items = []
                                    continue
                        elif current_key and current_value and not in_transcript_array:
                            # Multi-line value
                            current_value += " " + line.rstrip(',').strip()

                    if in_transcript_array:
                        if line.startswith(']'):
                            in_transcript_array = False
                            current_clip['transcript'] = transcript_items
                            transcript_items = []
                        elif line.strip() and line.strip() != '[':
                            # Transcript item ekle
                            item = line.strip().rstrip(',').strip('"')
                            if item:
                                transcript_items.append(item)

                if clips:
                    print(f"   ✅ Manuel parsing başarılı: {len(clips)} klip bulundu")
                    ai_output = {'clips': clips}
                else:
                    print(f"   ❌ Manuel parsing başarısız")
                    raise parse_error

            if not ai_output:
                print(f"   ❌ JSON parse tamamen başarısız")
                return []

            clips = ai_output.get('clips', [])

            # Puanı ve süreyi kontrol et
            validated_clips = []
            for clip in clips:
                start = _coerce_seconds(clip.get('start_sec', 0))
                end = _coerce_seconds(clip.get('end_sec', 0))
                if start is None or end is None:
                    print(f"   ⚠️  Geçersiz start_sec/end_sec, klip atlanıyor: "
                          f"{clip.get('start_sec')!r} / {clip.get('end_sec')!r}")
                    continue

                # AI bazen video süresinin ötesinde bir zaman damgası halüsinasyon
                # görebiliyor (örn. 312s'lik videoda 399-490s önerebiliyor) — ffmpeg
                # bu durumda neredeyse boş bir dosya üretir, o yüzden burada eleriz.
                if start < 0 or end > total_duration:
                    print(f"   ⚠️  Zaman damgası video süresini ({total_duration}s) aşıyor, "
                          f"klip atlanıyor: {start}-{end}s")
                    continue

                # Süre kontrolünden önce cümle sınırına snap et — render sırasında zaten
                # uygulanacak olan bu kaymayı erken hesaba katmazsak, snap sonrası aslında
                # geçerli olacak bir klip ham süreyle haksız yere elenebilir (ya da tersi).
                if words:
                    start, _ = snap_to_sentence_start(words, start)
                    end, _ = snap_to_sentence_end(words, end)

                clip['start_sec'] = start
                clip['end_sec'] = end
                duration = round(end - start, 2)

                if 'transcript' not in clip or not isinstance(clip['transcript'], list):
                    clip['transcript'] = []  # Karaoke uses ElevenLabs JSON directly; LLM transcript not required

                if not clip.get('tags'):
                    clip['tags'] = ''  # Hashtag üretimi zorunlu değil, boş bırakılabilir

                if not clip.get('description', '').strip():
                    print(f"   ⚠️  Açıklama (caption) eksik, klip atlanıyor: \"{clip.get('title', '')[:50]}\"")
                    continue

                if MIN_CLIP_DURATION_ACCEPT <= duration <= MAX_CLIP_DURATION_HARD:
                    clip['duration'] = duration
                    clip['over_ideal'] = duration > MAX_CLIP_DURATION_ACCEPT
                    clip['viral_score'] = max(1.0, min(10.0, clip.get('viral_score', 5.0)))
                    validated_clips.append(clip)
                else:
                    print(f"   ⚠️  Süre kabul aralığı ({MIN_CLIP_DURATION_ACCEPT}-{MAX_CLIP_DURATION_HARD}s) "
                          f"dışında, klip atlanıyor: {duration}s — \"{clip.get('title', '')[:50]}\"")

            print(f"   -> AI Toplu Sonuç: {len(validated_clips)} adet geçerli klip bulundu.")
            return validated_clips

        except (json.JSONDecodeError, AttributeError, ValueError) as e:
            # JSON parse hatası: aynı modelle yeniden dene
            json_attempt += 1
            print(f"   ❌ JSON Format/Parse Hatası (Deneme {json_attempt}/{MAX_JSON_RETRIES}, {model_name}): {e}")
            print(f"      Ham Çıktı: {raw_text[:200]}...")
            if json_attempt < MAX_JSON_RETRIES:
                wait_time = 2 ** (json_attempt - 1)
                print(f"   -> Bekleniyor... ({wait_time}s)")
                time.sleep(wait_time)

        except Exception as e:
            error_type = 'API Hatası'
            if '504' in str(e) or 'Deadline Exceeded' in str(e) or 'timeout' in str(e).lower():
                error_type = 'Zaman Aşımı'
            print(f"   ❌ {error_type}: {e}")
            break

    return []


# --- VİDEO İŞLEME YARDIMCI FONKSİYONLAR ---

def get_video_duration(video_path):
    """FFprobe kullanarak video süresini saniye cinsinden bulur."""
    try:
        cmd = [
            'ffprobe', '-v', 'error', '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1', video_path
        ]
        duration = float(subprocess.check_output(cmd).decode('utf-8').strip())
        return int(duration)
    except:
        return 0


def get_video_dimensions(video_path):
    """FFprobe kullanarak video genişlik/yükseklik döner; hata varsa (0, 0)."""
    try:
        cmd = [
            'ffprobe', '-v', 'error', '-select_streams', 'v:0',
            '-show_entries', 'stream=width,height',
            '-of', 'csv=p=0:s=x', video_path
        ]
        output = subprocess.check_output(cmd).decode('utf-8').strip()
        width, height = output.split('x')
        return int(width), int(height)
    except Exception:
        return (0, 0)


def find_transcript_file(video_id):
    """
    Video ID'ye göre mevcut transcript dosyasını bulur.
    Öncelik sırasına göre arama yapar, birden fazla varsa uyarı verir.
    """
    # Tercih sırasına göre olası dosya formatları
    possible_files = [
        f"{video_id}_ozet_elevenlabs_improved.txt",        # ElevenLabs AI düzeltmeli (segment-based)
        f"{video_id}_ozet_elevenlabs.txt",                  # ElevenLabs segments
        f"{video_id}_ozet_deepgram_hybrid.txt",             # LLM düzeltmeli (en güncel)
        f"{video_id}_ozet_deepgram.txt",                    # Sadece Deepgram
        f"{video_id}_ozet.txt",                             # Eski format
    ]

    found_files = []
    for filename in possible_files:
        full_path = os.path.join(TEMP_DIR, filename)
        if os.path.exists(full_path):
            found_files.append((filename, full_path))

    if not found_files:
        return None

    if len(found_files) > 1:
        print(f"\n💁🏼 Birden fazla transcript dosyası bulundu:")
        for i, (name, _) in enumerate(found_files):
            print(f"   {i+1}. {name}")
        print(f"   → En yüksek öncelikli dosya seçildi: {found_files[0][0]}")

    return found_files[0][1]  # İlk bulunan (en yüksek öncelikli) dosyayı döndür


def load_transcript(file_path):
    """Basit satır formatında altyazı dosyasını yükler ve tam metni döndürür."""
    if not os.path.exists(file_path):
        return ""

    with open(file_path, 'r', encoding='utf-8') as f:
        return f.read()


def extract_transcript_segments(media_id):
    """
    ai_scheduler.py'nin ürettiği _transcript.json dosyasından tam segmentleri çeker.
    Bu, FFMPEG için altyazı dosyası (SRT) oluşturmak için kullanılır.
    """
    candidates = [
        os.path.join(TEMP_DIR, f"{media_id}_transcript_elevenlabs_improved.json"),
        os.path.join(TEMP_DIR, f"{media_id}_transcript_elevenlabs.json"),
        os.path.join(TEMP_DIR, f"{media_id}_transcript.json"),  # legacy fallback
    ]
    json_path = next((p for p in candidates if os.path.exists(p)), None)

    if not json_path:
        print(f"UYARI: Tam transkript JSON dosyası bulunamadı ({media_id}_transcript_elevenlabs[_improved].json).")
        return None

    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        print(f"HATA: Transkript JSON ayrıştırma başarısız: {e}")
        return None


def mmss_to_seconds(time_str):
    """mm:ss formatını saniyeye çevirir."""
    try:
        parts = time_str.split(':')
        if len(parts) == 2:
            m, s = map(int, parts)
            return m * 60 + s
        return 0
    except:
        return 0


def create_srt_for_clip(clip_start_sec, clip_transcript_list, output_srt_path):
    """
    LLM'den gelen mutlak zamanlı (absolute) transkript listesini alır,
    klip başlangıcına göre relatif zamana çevirir ve SRT dosyasını oluşturur.

    clip_transcript_list: [{"time": "s_01:19", "text": "..."}, ...]
    """
    srt_content = []
    srt_index = 1

    def seconds_to_srt_time(seconds):
        """Saniyeyi SRT zaman formatına çevirir (HH:MM:SS,mmm)"""
        ms = int((seconds - int(seconds)) * 1000)
        h = int(seconds // 3600)
        m = int((seconds % 3600) // 60)
        s = int(seconds % 60)
        return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"

    # 1. Mutlak zaman damgalarını saniye ve metin çiftleri olarak listele
    absolute_segments = []
    for segment in clip_transcript_list:
        time_str = segment.get('time', '').replace('s_', '')  # s_01:19 -> 01:19
        text = segment.get('text', '')
        abs_sec = mmss_to_seconds(time_str)
        absolute_segments.append({'start': abs_sec, 'text': text})

    # Başlangıç zamanlarına göre sırala
    absolute_segments.sort(key=lambda x: x['start'])

    # 2. Relatif zaman hesaplaması ve SRT oluşturma
    for i in range(len(absolute_segments)):
        current_segment = absolute_segments[i]

        start_abs = current_segment['start']
        start_relative = start_abs - clip_start_sec

        # Göreceli bitiş saniyesini belirle
        if i + 1 < len(absolute_segments):
            next_start_abs = absolute_segments[i+1]['start']
            end_relative = next_start_abs - clip_start_sec
        else:
            end_relative = start_relative + 3  # Son konuşma bloğuna varsayılan 3 saniye

        # Geçersiz zaman aralıklarını atla
        if end_relative <= start_relative + 0.1 or start_relative < 0:
            continue

        # SRT bloğunu oluştur
        srt_content.append(str(srt_index))
        srt_content.append(f"{seconds_to_srt_time(start_relative)} --> {seconds_to_srt_time(end_relative)}")

        clean_text = re.sub(r'\s+', ' ', current_segment['text'].strip())
        srt_content.append(clean_text)
        srt_content.append("")
        srt_index += 1

    if srt_content:
        with open(output_srt_path, 'w', encoding='utf-8') as f:
            f.write("\n".join(srt_content))
        return True

    return False


# --- VIDEO RENDER İŞLEMİ ---

def turkish_upper(text):
    """Uppercase with correct Turkish dotted/dotless i handling.
    i -> İ (dotted lowercase -> dotted uppercase)
    ı -> I (dotless lowercase -> dotless uppercase)
    """
    return text.replace('i', 'İ').replace('ı', 'I').upper()


def wrap_headline_to_lines(text, max_lines=3, fontsize=38, char_width_ratio=0.35):
    """Wrap headline to minimum lines needed, calculated from frame width and font size."""
    words = text.split()
    if not words:
        return text, len(text), 1

    max_chars_per_line = int(FRAME_WIDTH * 0.9 / (fontsize * char_width_ratio))

    lines = []
    current_line = []

    for word in words:
        test_line = ' '.join(current_line + [word])

        if len(test_line) <= max_chars_per_line:
            current_line.append(word)
        else:
            if current_line:
                lines.append(' '.join(current_line))
                current_line = [word]
            else:
                lines.append(word)

            if len(lines) >= max_lines:
                break

    if current_line and len(lines) < max_lines:
        lines.append(' '.join(current_line))

    wrapped_text = '\n'.join(lines)
    longest_line_len = max((len(line) for line in lines), default=1)
    num_lines = len(lines)

    return wrapped_text, longest_line_len, num_lines




def get_emoji_offset(pilmoji, font, text):
    """Calculate vertical offset to align emoji with text baseline."""
    ascii_only = ''.join(ch for ch in text if ch.isascii())
    if not ascii_only:
        ascii_only = "A"

    _, h_text = pilmoji.getsize(ascii_only, font=font)
    _, h_emoji = pilmoji.getsize(text, font=font)

    diff = h_emoji - h_text
    return -int(diff * 0.45)


def create_headline_png(headline_text, output_png_path, y_ratio=0.20, base_fontsize=61):
    """
    Render headline as a transparent RGBA PNG using PIL+Pilmoji.

    Uses Bebas Neue font. Draws a white semi-transparent background box
    and centered text with proper emoji rendering.
    """
    try:
        wrapped_text, _, _ = wrap_headline_to_lines(
            headline_text, max_lines=4, fontsize=base_fontsize
        )

        try:
            font = ImageFont.truetype(BEBAS_FONT_PATH, base_fontsize)
        except Exception:
            font = ImageFont.load_default()

        img = Image.new('RGBA', (FRAME_WIDTH, FRAME_HEIGHT), (0, 0, 0, 0))
        lines = wrapped_text.splitlines()

        ascent, descent = font.getmetrics()
        cell_height = int((ascent + descent) * 1.12)

        with Pilmoji(img, emoji_scale_factor=0.82) as pilmoji:
            line_widths = [pilmoji.getsize(line, font=font)[0] for line in lines]
            max_w = max(line_widths)

            padding_h = 30
            padding_v = 22

            box_w = int((max_w + padding_h * 2) * 1.32)
            text_block_h = (len(lines) - 1) * cell_height + (ascent + descent)
            box_h = text_block_h + padding_v * 2

            start_x = (FRAME_WIDTH - box_w) // 2
            start_y = int(FRAME_HEIGHT * y_ratio)

            draw = ImageDraw.Draw(img)
            draw.rectangle(
                [start_x, start_y, start_x + box_w, start_y + box_h],
                fill=(255, 255, 255, 180)
            )

            for i, line in enumerate(lines):
                line_x = start_x + (box_w - line_widths[i]) // 2
                target_y = start_y + padding_v + (i * cell_height)
                offset_y = get_emoji_offset(pilmoji, font, line)

                pilmoji.text(
                    (line_x, target_y),
                    line,
                    font=font,
                    fill=(0, 0, 0, 255),
                    emoji_position_offset=(0, offset_y)
                )

        img.save(output_png_path)
        return True

    except Exception as e:
        print(f"Error creating headline PNG: {e}")
        import traceback
        traceback.print_exc()
        return False


def compute_bounded_fontsize(base_size, y_ratio, char_count, num_lines=1, char_width_ratio=0.52):
    """
    Scale down fontsize so text doesn't enter the UI dead zone (Y > 0.75 of frame).

    Iterates at 0.9x steps until both constraints pass:
    - text bottom (center_y + height/2) stays above dead zone
    - text width (char_count * size * ratio) fits within 92% of frame width

    Args:
        base_size: Starting fontsize in pixels
        y_ratio: Vertical center position as fraction of frame height (e.g. 0.20)
        char_count: Number of characters in the text
        num_lines: Number of lines in the text (default 1)
        char_width_ratio: Approximate width/height ratio per character (default 0.52)

    Returns:
        Final fontsize (int), guaranteed >= 10
    """
    dead_zone_px = DEAD_ZONE_RATIO * FRAME_HEIGHT
    max_text_width = FRAME_WIDTH * 0.92
    size = base_size
    y_center = y_ratio * FRAME_HEIGHT

    for _ in range(10):
        # For centered text (Alignment=5), calculate text bounds from center
        text_height = size * num_lines * 1.2
        text_bottom = y_center + (text_height / 2)
        text_width = char_count * size * char_width_ratio

        if text_bottom > dead_zone_px or text_width > max_text_width:
            size = int(size * 0.9)
        else:
            break
    return max(size, 10)


# --- SENTENCE BOUNDARY SNAPPING ---

SENTENCE_ENDERS = {'.', '!', '?'}


def _is_sentence_end(word_text):
    """True if the word ends a sentence (last char is . ! ?)"""
    t = word_text.strip().rstrip('"\'»)')
    return bool(t) and t[-1] in SENTENCE_ENDERS


def load_word_timestamps(video_id):
    """Load word-level timestamps from ElevenLabs transcript JSON."""
    path = os.path.join(TEMP_DIR, f"{video_id}_transcript_elevenlabs.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data.get('raw_response', {}).get('words', [])
    except Exception:
        return []


def snap_to_sentence_start(words, t, max_snap=5.0):
    """
    Find the nearest sentence-start timestamp within [t-max_snap, t+max_snap].
    A sentence starts at the first word of the transcript, or any word that
    immediately follows a sentence-ending word (. ! ?).
    Returns (snapped_t, word_text) or (t, None) if no boundary found.
    """
    only_words = [w for w in words if w.get('type') == 'word']
    candidates = []
    for i, w in enumerate(only_words):
        is_start = (i == 0) or _is_sentence_end(only_words[i - 1]['text'])
        if is_start and abs(w['start'] - t) <= max_snap:
            candidates.append((w['start'], w['text']))
    if not candidates:
        return t, None
    best = min(candidates, key=lambda x: abs(x[0] - t))
    return best[0], best[1]


def snap_to_sentence_end(words, t, max_snap=5.0):
    """
    Find the nearest sentence-end timestamp within [t-max_snap, t+max_snap].
    A sentence ends at the END time of a word whose text finishes with . ! ?
    Returns (snapped_t, word_text) or (t, None) if no boundary found.
    """
    only_words = [w for w in words if w.get('type') == 'word']
    candidates = []
    for w in only_words:
        if _is_sentence_end(w['text']) and abs(w['end'] - t) <= max_snap:
            candidates.append((w['end'], w['text']))
    if not candidates:
        return t, None
    best = min(candidates, key=lambda x: abs(x[0] - t))
    return best[0], best[1]


# ---------------------------------------------------------------------------
# EMOJI OVERLAY HELPERS
# ---------------------------------------------------------------------------

def get_clip_transcript_text(words, clip_start_sec, clip_end_sec):
    """Build MM:SS-stamped text lines from word timestamps for a clip range.

    Groups words into ~4-second buckets so the LLM gets the same MM:SS format
    as the ozet file and can return valid, in-range timestamps.
    """
    clip_words = [
        w for w in words
        if w.get('type') == 'word'
        and w.get('start', 0) >= clip_start_sec
        and w.get('start', 0) < clip_end_sec
    ]
    if not clip_words:
        return ""

    BUCKET_SIZE = 4  # seconds per line
    lines = []
    bucket_start = None
    bucket_words = []

    for w in clip_words:
        t = w.get('start', 0)
        bucket = int(t // BUCKET_SIZE) * BUCKET_SIZE

        if bucket_start is None:
            bucket_start = bucket
            bucket_words = [w.get('text', '')]
        elif bucket != bucket_start:
            mins = bucket_start // 60
            secs = bucket_start % 60
            lines.append(f"{mins:02d}:{secs:02d}: {' '.join(bucket_words)}")
            bucket_start = bucket
            bucket_words = [w.get('text', '')]
        else:
            bucket_words.append(w.get('text', ''))

    if bucket_words and bucket_start is not None:
        mins = bucket_start // 60
        secs = bucket_start % 60
        lines.append(f"{mins:02d}:{secs:02d}: {' '.join(bucket_words)}")

    return '\n'.join(lines)


def get_clip_ozet_text(video_id, clip_start_sec, clip_end_sec):
    """
    Load ozet_elevenlabs.txt lines that fall within the clip window.
    Each line has the format  MM:SS: <text>  — timestamps are preserved
    so the LLM can reference them directly in its response.
    """
    ozet_path = os.path.join(TEMP_DIR, f"{video_id}_ozet_elevenlabs.txt")
    if not os.path.exists(ozet_path):
        return ""

    lines = []
    with open(ozet_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            m = re.match(r'^(\d+):(\d+):', line)
            if m:
                t = int(m.group(1)) * 60 + int(m.group(2))
                if clip_start_sec - 8 <= t < clip_end_sec + 1:
                    lines.append(line)
    return '\n'.join(lines)


def run_emoji_analysis(clip_text, video_id, clip_index):
    emoji_path = os.path.join(TEMP_DIR, f"{video_id}_sh{clip_index}_emojis.json")

    if os.path.exists(emoji_path):
        try:
            with open(emoji_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception:
            pass

    if not clip_text.strip():
        return []

    prompt = (
        "Aşağıda bir video klibinin transkripsiyon metni var. "
        "Her satırın başında MM:SS formatında zaman damgası bulunuyor.\n"
        "Konuşmacının duygusal, etkili veya ilginç bir şey söylediği 0-10 anı tespit et.\n\n"
        "Her an için:\n"
        "- timestamp: Konuşmanın geçtiği satırın zaman damgası (MM:SS, transkriptten kopyala)\n"
        "- phrase: Söylenen tam ifade (2-6 kelime, orijinal dilde)\n"
        "- emoji: Tek bir uygun emoji karakteri\n\n"
        "Kurallar:\n"
        "- Anlar birbirinden en az 5 saniye uzakta olmalı\n"
        "- Sadece güçlü, belirgin anları seç — mecbur değilsin\n"
        "- Güçlü an yoksa boş array döndür []\n\n"
        f"Transkript:\n{clip_text}\n\n"
        "Yalnızca JSON array olarak cevap ver:\n"
        '[{"timestamp":"MM:SS","phrase":"...","emoji":"..."}]'
    )

    #print(prompt, flush=True)

    try:
        raw_text = call_fal_llm(prompt, temperature=1.0, max_tokens=4096, json_mode=True)
        if raw_text is None:
            print(f"  Emoji analizi başarısız: fal.ai API hatası")
            return []

        # Save raw LLM response for debugging (always, before any cleaning)
        raw_debug_path = emoji_path.replace('_emojis.json', '_emojis_raw.txt')
        with open(raw_debug_path, 'w', encoding='utf-8') as f:
            f.write(raw_text)

        # Clean: strip code fences, fix invalid backslash escapes
        raw_text = re.sub(r'```json|```', '', raw_text, flags=re.IGNORECASE).strip()
        raw_text = re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', raw_text)

        # Extract JSON array if wrapped in extra text
        m = re.search(r'\[.*\]', raw_text, re.DOTALL)
        if m:
            raw_text = m.group(0)

        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError as e:
            print(f"  Emoji JSON parse hatası: {e}")
            print(f"  Ham yanıt ({raw_debug_path}):\n  {raw_text[:300]}")
            return []

        # openrouter/router bare array'i obje içine sarabilir; unwrap
        if isinstance(parsed, dict):
            for v in parsed.values():
                if isinstance(v, list):
                    parsed = v
                    break
        if not isinstance(parsed, list):
            parsed = []

        with open(emoji_path, 'w', encoding='utf-8') as f:
            json.dump(parsed, f, ensure_ascii=False, indent=2)

        return parsed

    except Exception as e:
        print(f"  Emoji analizi başarısız: {e}")
        return []

# ---------------------------------------------------------------------------
# Fluent Emoji 3D map (loaded once at import time)
# ---------------------------------------------------------------------------

def _load_fluent_map() -> dict:
    """Load emoji_map.json and return {emoji_char: absolute_png_path}."""
    if not os.path.exists(FLUENT_MAP_PATH):
        return {}
    with open(FLUENT_MAP_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    return {
        char: os.path.join(PROJECT_DIR, rel_path)
        for char, rel_path in data.get("map", {}).items()
    }


FLUENT_MAP = _load_fluent_map()
if FLUENT_MAP:
    print(f"[fluent] {len(FLUENT_MAP)} emoji yüklendi (emoji_map.json)")
else:
    print("[fluent] emoji_map.json bulunamadı — Pilmoji fallback kullanılacak")


def _fluent_emoji_path(emoji_char: str) -> str | None:
    """Return the Fluent 3D PNG path for emoji_char, or None if not in map."""
    path = FLUENT_MAP.get(emoji_char)
    if path:
        return path
    # Retry with variation selector U+FE0F stripped
    return FLUENT_MAP.get(emoji_char.replace('\uFE0F', ''))


def render_single_emoji_png(emoji_char, output_path):
    """Render a single emoji as a transparent RGBA PNG at EMOJI_SIZE × EMOJI_SIZE.

    Tries Fluent Emoji 3D PNG first (from emoji_map.json), falls back to
    Pilmoji font renderer if not found.

    Renders onto an oversized canvas so the emoji (whose actual pixel size is
    much larger than Pilmoji's getsize() cursor-advance value) is fully captured.
    Then crops to the non-transparent bounding box and resizes to EMOJI_SIZE.
    """
    # --- Fluent 3D path ---
    fluent_path = _fluent_emoji_path(emoji_char)
    if fluent_path:
        try:
            with Image.open(fluent_path) as src:
                src = src.convert('RGBA')
            w, h = src.size
            sq = max(w, h)
            canvas = Image.new('RGBA', (sq, sq), (0, 0, 0, 0))
            canvas.paste(src, ((sq - w) // 2, (sq - h) // 2), src)
            canvas = canvas.resize((EMOJI_SIZE, EMOJI_SIZE), Image.LANCZOS)
            canvas.save(output_path)
            return True
        except Exception as e:
            print(f"  [fluent] Emoji yüklenemedi ({emoji_char}): {e}")
            # fall through to Pilmoji

    # --- Pilmoji fallback ---
    size = EMOJI_SIZE
    # Pilmoji downloads emoji PNGs that are typically 200-400px tall regardless
    # of font size; use a generous canvas so nothing gets clipped.
    render_size = max(size * 8, 512)
    font_size = render_size // 4
    try:
        font = ImageFont.truetype(BEBAS_FONT_PATH, font_size)
    except Exception:
        font = ImageFont.load_default()

    try:
        img = Image.new('RGBA', (render_size, render_size), (0, 0, 0, 0))
        with Pilmoji(img, emoji_scale_factor=1.0) as pilmoji:
            # Draw near top-left corner; oversized canvas guarantees no clipping
            pilmoji.text((0, 0), emoji_char,
                         font=font, fill=(255, 255, 255, 255))

        # Crop to bounding box of non-transparent pixels
        bbox = img.getbbox()
        if bbox:
            img = img.crop(bbox)

        # Pad to square to preserve aspect ratio before resizing
        w, h = img.size
        square = max(w, h)
        square_img = Image.new('RGBA', (square, square), (0, 0, 0, 0))
        square_img.paste(img, ((square - w) // 2, (square - h) // 2))
        square_img = square_img.resize((size, size), Image.LANCZOS)
        square_img.save(output_path)
        return True
    except Exception as e:
        print(f"  Emoji PNG oluşturulamadı ({emoji_char}): {e}")
        return False


def build_emoji_filter_chain(emoji_overlays, input_start_idx, prev_label):
    """
    Build FFmpeg filter_complex fragments for emoji overlays.

    Animation types (random per emoji):
      static  — no motion
      shake   — horizontal oscillation (~6 Hz, ±12 px)
      rotate  — slow wobble (±20°, ~1 Hz loop) with transparent padding

    Returns (list_of_filter_strings, final_output_label).
    """
    PAD = max(6, EMOJI_SIZE // 5)
    CS = EMOJI_SIZE + 2 * PAD   # padded canvas size for rotate

    parts = []
    current = prev_label

    for i, em in enumerate(emoji_overlays):
        idx = input_start_idx + i
        T1 = em['clip_rel_sec']
        T2 = T1 + 2.0
        S = EMOJI_SIZE
        anim = em['animation']
        next_label = f'emo{i}'

        if anim == 'static':
            parts.append(f"[{idx}:v]scale={S}:{S}[ei{i}]")
            parts.append(
                f"[{current}][ei{i}]overlay=(W-w)/2:{EMOJI_OVERLAY_Y}"
                f":enable='between(t,{T1:.2f},{T2:.2f})'[{next_label}]"
            )
        elif anim == 'shake':
            parts.append(f"[{idx}:v]scale={S}:{S}[ei{i}]")
            parts.append(
                f"[{current}][ei{i}]overlay=(W-w)/2+12*sin((t-{T1:.2f})*10):{EMOJI_OVERLAY_Y}"
                f":enable='between(t,{T1:.2f},{T2:.2f})'[{next_label}]"
            )
        elif anim == 'rotate':
            parts.append(
                f"[{idx}:v]scale={S}:{S},"
                f"pad={CS}:{CS}:{PAD}:{PAD}:0x00000000,"
                f"rotate=0.35*sin((t-{T1:.2f})*3):c=0x00000000[ei{i}]"
            )
            parts.append(
                f"[{current}][ei{i}]overlay=(W-w)/2:{EMOJI_OVERLAY_Y - PAD}"
                f":enable='between(t,{T1:.2f},{T2:.2f})'[{next_label}]"
            )

        current = next_label

    return parts, current


def render_shorts_clip(video_id, clip_data, clip_index, full_transcript_segments):
    """
    FFMPEG kullanarak videoyu keser, Vizard stilinde altyazı/başlık ekler ve SRT dosyasını kullanır.
    """
    title = clip_data['title']
    description = clip_data['description']
    tags = clip_data.get('tags', '')
    clip_transcript_list = clip_data.get('transcript', [])

    start_sec = clip_data['start_sec']
    duration = clip_data['duration']

    # Snap start/end to nearest sentence boundaries using word timestamps
    words = load_word_timestamps(video_id)
    if words:
        orig_end = start_sec + duration
        new_start, start_word = snap_to_sentence_start(words, start_sec)
        new_end, end_word = snap_to_sentence_end(words, orig_end)
        if new_start != start_sec:
            print(f"[snap] Start: {start_sec}s -> {new_start:.2f}s (at '{start_word}')")
            start_sec = new_start
        if new_end != orig_end:
            print(f"[snap] End:   {orig_end}s -> {new_end:.2f}s (at '{end_word}')")
        duration = round(new_end - start_sec, 2)

    input_path = os.path.join(DOWNLOAD_DIR, f"{video_id}.mp4")
    output_id = f"{video_id}_sh{clip_index}"
    output_path = os.path.join(DOWNLOAD_DIR, f"{output_id}.mp4")
    png_headline_path = os.path.join(TEMP_DIR, f"{output_id}_headline.png")
    ass_karaoke_path = os.path.join(TEMP_DIR, f"{output_id}_karaoke.ass")

    # --- 1. Create Headline PNG (Bebas Neue via PIL+Pilmoji) ---
    headline_text = turkish_upper(title)
    if not create_headline_png(headline_text, png_headline_path, y_ratio=0.10):
        print(f"[{output_id}] UYARI: Headline PNG oluşturulamadı.")
        use_headline_filter = False
    else:
        print(f"[{output_id}] ✅ Headline PNG oluşturuldu: {os.path.basename(png_headline_path)}")
        use_headline_filter = True

    # --- 2. ASS Karaoke Altyazı Dosyasını Oluştur ---
    transcript_json_path = os.path.join(TEMP_DIR, f"{video_id}_transcript_elevenlabs.json")

    if not os.path.exists(transcript_json_path):
        print(f"[{output_id}] UYARI: ElevenLabs transcript JSON bulunamadı. Altyazısız render ediliyor.")
        use_subtitle_filter = False
    elif not create_karaoke_ass_for_clip(start_sec, transcript_json_path, ass_karaoke_path, clip_end_sec=start_sec + duration):
        print(f"[{output_id}] UYARI: ASS karaoke dosyası oluşturulamadı. Altyazısız render ediliyor.")
        use_subtitle_filter = False
    else:
        print(f"[{output_id}] ✅ ASS karaoke dosyası oluşturuldu: {os.path.basename(ass_karaoke_path)}")
        use_subtitle_filter = True

    # --- 3. Emoji Overlay Analysis (separate LLM call) ---
    emoji_overlays = []
    clip_text = get_clip_ozet_text(video_id, start_sec, start_sec + duration)
    if not clip_text:
        clip_text = get_clip_transcript_text(words, start_sec, start_sec + duration)
    emoji_moments = run_emoji_analysis(clip_text, video_id, clip_index)
    if emoji_moments:
        print(f"[{output_id}] 🔍 {len(emoji_moments)} emoji anı tespit edildi.")
        for mom in emoji_moments:
            emoji_char = mom.get('emoji', '')
            phrase = mom.get('phrase', '')
            ts_str = mom.get('timestamp', '')
            if not emoji_char:
                continue
            # Parse MM:SS → absolute seconds → clip-relative seconds
            t_rel = None
            m = re.match(r'^(\d+):(\d+)$', ts_str.strip())
            if m:
                t_abs = int(m.group(1)) * 60 + int(m.group(2))
                t_rel = t_abs - start_sec
            if t_rel is None or t_rel < 0 or t_rel > duration:
                print(f"  - '{phrase}' için geçersiz timestamp '{ts_str}', atlanıyor.")
                continue
            emoji_png = os.path.join(TEMP_DIR, f"{output_id}_emoji{len(emoji_overlays)}.png")
            if render_single_emoji_png(emoji_char, emoji_png):
                anim = random.choice(['static', 'shake', 'rotate'])
                emoji_overlays.append({
                    'emoji': emoji_char,
                    'phrase': phrase,
                    'clip_rel_sec': round(t_rel, 2),
                    'png_path': emoji_png,
                    'animation': anim,
                })
                print(f"  - {emoji_char} @ {t_rel:.1f}s [{anim}]: '{phrase}'")

    print(f"\n[FFMPEG] Renderlama Başladı ({output_id}). Süre: {duration}s")

    # Kaynak dikey (Instagram Reels gibi, 9:16 veya daha uzun) ise mevcut davranış
    # aynen kalır. Kaynak yatay/kare ise (ör. manuel eklenen bir TV kaydı) "scale
    # sonra crop" 1920px yüksekliğe hiç ulaşamayıp ffmpeg'i çökertiyordu — bunun
    # yerine ortadan 9:16 oranında dikey bir şerit kırpılıp öyle ölçekleniyor.
    src_width, src_height = get_video_dimensions(input_path)
    if src_width and src_height and (src_width / src_height) > (9 / 16):
        print(f"[{output_id}] Kaynak yatay/kare ({src_width}x{src_height}) — ortadan dikey kırpılıyor.")
        base_video_filter = "crop=ih*9/16:ih,scale=1080:1920"
    else:
        base_video_filter = "scale=1080:-2,crop=1080:1920"

    # --- Build filter_complex (headline → subtitle → emojis) ---
    filter_parts = [f"[0:v]{base_video_filter}[scaled]"]
    current = 'scaled'

    if use_headline_filter:
        filter_parts.append(
            f"[{current}][1:v]overlay=0:0:enable='between(t,0,3)'[headlined]"
        )
        current = 'headlined'
        emoji_input_start = 2
    else:
        emoji_input_start = 1

    if use_subtitle_filter:
        filter_parts.append(
            f"[{current}]subtitles='{ass_karaoke_path}':fontsdir={TIKTOK_SANS_FONT_DIR}[subbed]"
        )
        current = 'subbed'

    if emoji_overlays:
        emoji_parts, current = build_emoji_filter_chain(emoji_overlays, emoji_input_start, current)
        filter_parts.extend(emoji_parts)

    # Rename last output label → [out]
    suffix = f'[{current}]'
    if filter_parts[-1].endswith(suffix):
        filter_parts[-1] = filter_parts[-1][:-len(suffix)] + '[out]'

    filter_complex = ';'.join(filter_parts)

    # --- Assemble FFmpeg command ---
    if use_headline_filter or use_subtitle_filter or emoji_overlays:
        ffmpeg_cmd = ['ffmpeg', '-ss', str(start_sec), '-i', input_path]
        if use_headline_filter:
            ffmpeg_cmd += ['-i', png_headline_path]
        for em in emoji_overlays:
            ffmpeg_cmd += ['-loop', '1', '-i', em['png_path']]
        ffmpeg_cmd += [
            '-t', str(duration),
            '-filter_complex', filter_complex,
            '-map', '[out]',
            '-map', '0:a?',
            '-c:v', 'libx264', '-crf', '23', '-preset', 'fast',
            '-c:a', 'aac', '-b:a', '128k',
            '-y', output_path,
        ]
    else:
        ffmpeg_cmd = [
            'ffmpeg',
            '-ss', str(start_sec),
            '-i', input_path,
            '-t', str(duration),
            '-vf', base_video_filter,
            '-c:v', 'libx264', '-crf', '23', '-preset', 'fast',
            '-c:a', 'aac', '-b:a', '128k',
            output_path, '-y',
        ]

    try:
        subprocess.run(ffmpeg_cmd, check=True, capture_output=True)
        print(f"✅ FFMPEG Renderlama Başarılı: {output_id}")

        # Generate YouTube-ready metadata file
        metadata_path = save_metadata_file(
            output_id=output_id,
            title=title,
            description=description,
            tags=tags,
            output_dir=TEMP_DIR
        )
        print(f"   📝 Metadata saved: {os.path.basename(metadata_path)}")

        return output_id
    except subprocess.CalledProcessError as e:
        print(f"❌ FFMPEG Renderlama Hatası: Komut çalıştırılamadı.")
        print(f"Çıktı (STDERR): {e.stderr.decode('utf-8')}")
        return None
    except FileNotFoundError:
        print("❌ HATA: FFMPEG veya FFPROBE bulunamadı. Lütfen sistem PATH'inizi kontrol edin.")
        return None


# --- ANA AKIŞ ---

def main():

    # Gerekli klasörleri oluştur
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    os.makedirs(TEMP_DIR, exist_ok=True)
    print(f"✅ Çalışma klasörü: {DOWNLOAD_DIR}")

    # Parametre kontrolü
    if len(sys.argv) < 3:
        print("Kullanım: python shorts_producer.py <long_video_id> <shorts_count> [--analysis-only]")
        print("Örn: python shorts_producer.py 18064420325624903 3")
        print("     python shorts_producer.py 18064420325624903 3 --analysis-only")
        sys.exit(1)

    # Parametreleri parse et
    analysis_only = False

    # --analysis-only kontrolü
    if '--analysis-only' in sys.argv:
        analysis_only = True
        print("📊 ANALİZ MODU: Sadece AI analizi yapılacak, video render edilmeyecek.\n")

    print(f"🤖 LLM: fal.ai (openrouter/router, anthropic/claude-haiku-5.5)\n")

    video_id = sys.argv[1]
    try:
        shorts_count = int(sys.argv[2])
    except ValueError:
        print("HATA: <shorts_count> sayı olmalıdır.")
        sys.exit(1)

    # --- 0. Dosya Kontrolleri ve AI Başlatma ---
    video_path = os.path.join(DOWNLOAD_DIR, f"{video_id}.mp4")
    transcript_path = find_transcript_file(video_id)

    if not os.path.exists(video_path):
        print(f"HATA: Video dosyası ({video_path}) bulunamadı.")
        sys.exit(1)

    if not transcript_path:
        print(f"HATA: Hiçbir transcript dosyası bulunamadı. Beklenen formatlar:")
        print(f"   - {video_id}_ozet_elevenlabs_improved.txt (ElevenLabs AI düzeltmeli)")
        print(f"   - {video_id}_ozet_elevenlabs.txt (ElevenLabs segments)")
        sys.exit(1)

    print(f"✅ Transcript dosyası bulundu: {os.path.basename(transcript_path)}")

    if not FAL_API_KEY:
        print("UYARI: FAL_KEY bulunamadı (.env). Üretim durduruldu.")
        sys.exit(1)

    # --- 1. Analiz ve Puanlama ---

    # Transcript'i her durumda yükle (render için gerekli)
    full_transcript_text = load_transcript(transcript_path)
    full_transcript_segments = extract_transcript_segments(video_id)

    if not full_transcript_text:
        print("UYARI: Altyazı dosyası boş.")
        sys.exit(1)

    # Cache dosya yolu
    analysis_cache_file = os.path.join(TEMP_DIR, f"{video_id}_analysis.json")

    # Cache kontrol et
    candidates = None
    if os.path.exists(analysis_cache_file):
        try:
            with open(analysis_cache_file, 'r', encoding='utf-8') as f:
                cache_data = json.load(f)
            candidates = cache_data.get('candidates', [])
            if candidates:
                print(f"\n✅ Analiz cache bulundu: {len(candidates)} klip")
                print(f"   📄 {os.path.basename(analysis_cache_file)}")
                print(f"   ⏭️  AI analizi atlanıyor, cache kullanılıyor...\n")
        except:
            print(f"⚠️  Cache okunamadı, yeniden analiz yapılacak...")
            candidates = None

    # Cache yoksa veya okunamadıysa AI analizi yap
    if not candidates:
        print(f"\n====================== ANALİZ BAŞLIYOR: {video_id} ======================")
        total_duration = get_video_duration(video_path)
        if total_duration < MAX_CLIP_DURATION:
            print(f"UYARI: Video süresi ({total_duration}s) Shorts üretimi için çok kısa. En az {MAX_CLIP_DURATION}s olmalı.")
            sys.exit(1)

        # Tüm transkripti gönder ve LLM'den toplu analiz iste
        candidates = analyze_all_clips_with_ai(video_id, full_transcript_text, total_duration)

        # İstenen short sayısından az klip bulunduysa bir kez daha dene ve sonuçları birleştir
        if len(candidates) < shorts_count:
            print(f"⚠️  İlk denemede sadece {len(candidates)}/{shorts_count} geçerli klip bulundu, tekrar deneniyor...")
            candidates = merge_candidates(
                candidates,
                analyze_all_clips_with_ai(video_id, full_transcript_text, total_duration)
            )

        if not candidates:
            print("❌ AI analizi tekrar denemeye rağmen geçerli klip bulamadı. Durduruluyor.")
            notify_analysis_no_candidates(video_id)
            sys.exit(1)

        # Skora göre sırala — render sırası (aşağıda sorted_candidates) ile aynı sırayı
        # cache'e yazıyoruz ki pipeline.py::read_analysis_candidates() farklı bir sırada
        # okuyup DB'ye yanlış _shN <-> viral_score eşlemesi yapmasın.
        candidates = sorted(candidates, key=rank_key)

        # Cache'e kaydet
        cache_data = {
            "video_id": video_id,
            "model": "fal-openrouter-claude-haiku-5.5",
            "timestamp": datetime.now().isoformat(),
            "total_candidates": len(candidates),
            "candidates": candidates
        }
        with open(analysis_cache_file, 'w', encoding='utf-8') as f:
            json.dump(cache_data, f, ensure_ascii=False, indent=2)
        print(f"💾 Analiz sonuçları cache'lendi: {os.path.basename(analysis_cache_file)}\n")

    if not candidates:
        print("UYARI: Yapay zeka analizi sonuç vermedi veya geçerli klip adayı bulunamadı.")
        sys.exit(1)

    print(f"Toplam {len(candidates)} potansiyel klip adayı bulundu.")

    # 2. Puana göre sırala ve en iyileri seç
    sorted_candidates = sorted(candidates, key=rank_key)
    best_candidates = sorted_candidates[:shorts_count]

    print("\n📋 EN İYİ KLİP ADAYLARI:")
    for i, c in enumerate(best_candidates):
        print(f"  {i+1}. Sırada | Puan: {c['viral_score']:.2f} | Başlangıç: {c['start_sec']}s | Süre: {c['duration']}s")
        print(f"      Başlık: {c['title']}")
        print(f"      Açıklama: {c['description'][:100]}...")
        print(f"      Etiketler: {c.get('tags', '')}")
        print(f"      Transcript Satır Sayısı: {len(c['transcript'])}")
        print()

    # Eğer sadece analiz modu aktifse, burada dur
    if analysis_only:
        print("✅ ANALİZ TAMAMLANDI. Render işlemi atlandı (--analysis-only modu aktif).")
        return
    print("\n========================= ÜRETİM BAŞLIYOR =========================")

    produced_clips = []
    for i, clip in enumerate(best_candidates):
        clip_index = i + 1

        output_id = render_shorts_clip(
            video_id,
            clip,
            clip_index,
            full_transcript_segments,
        )

        if output_id:
            produced_clips.append(output_id)

    print(f"\n--- ÜRETİM ÖZETİ ---")
    print(f"İstenen: {shorts_count} | Üretilen: {len(produced_clips)}")
    print(f"Üretilen ID'ler: {', '.join(produced_clips)}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(f"\n❌ BEKLENMEYEN HATA: {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
