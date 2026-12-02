#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unified Pipeline for Diler Hobi Shorts Production
Orchestrates transcript generation, AI improvement, analysis, and rendering.

Usage: python pipeline.py <video_path> <count> [options]
Example: python pipeline.py data/files/my_video.mp4 3
"""

import os
import sys
import re
import glob
import json
import argparse
import shutil
import subprocess
import sqlite3
import time
from datetime import date, datetime, timedelta
import xml.etree.ElementTree as ET
from urllib.request import urlopen
from urllib.error import URLError
from pathlib import Path

from lib.transcript_elevenlabs import generate_elevenlabs_transcript
from lib.transcript_improver import improve_elevenlabs_transcript
from lib.long_analysis import generate_long_analysis
from lib.telegram_notifier import (
    notify_download_done, notify_transcript_done,
    notify_analysis_done, notify_clip_done, notify_schedule_done,
)


# Script directories
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
BASE_DIR = os.path.join(SCRIPT_DIR, "data")
FILES_DIR = os.path.join(BASE_DIR, "files")
TEMP_DIR = os.path.join(BASE_DIR, "temp")
DB_PATH = os.path.join(BASE_DIR, "media_schedule.db")
PRODUCTS_PATH = os.path.join(SCRIPT_DIR, "data", "asset", "products.json")
SITEMAP_INDEX_URL = "https://dilerhobi.com/sitemap.xml"
PRODUCTS_MAX_AGE_SECONDS = 86400  # 24 hours

# fal.ai Scribe v2 sabit STT süre sınırı (konfigüre edilemiyor) — bunu aşan videolar
# parçalara bölünüp her parça bağımsız bir video gibi işleniyor (bkz. process_long_video_via_chunks)
LONG_VIDEO_CHUNK_THRESHOLD = 1200
LONG_VIDEO_CHUNK_DURATION = 1150  # güvenlik marjıyla parça uzunluğu

# instagram_downloader.py'deki indirme-zamanı barajıyla aynı değer (shorts üretmeye
# değer mi kararı) — bir uzun video parçası da bu barajın altına düşerse aynı
# muameleyi görür (transcript/analiz denenmeden atlanır).
SHORT_VIDEO_THRESHOLD = 180


def extract_video_id(video_path):
    """
    Extract video ID from file path.

    Examples:
        "data/files/12345.mp4" -> "12345"
        "/abs/path/to/video_name.mp4" -> "video_name"
        "test_video.mp4" -> "test_video"

    Args:
        video_path: Path to video file

    Returns:
        str: Video ID (filename without extension)
    """
    basename = os.path.basename(video_path)
    video_id, _ = os.path.splitext(basename)
    return video_id


def validate_video_exists(video_path):
    """
    Check if video file exists.

    Args:
        video_path: Path to video file

    Returns:
        bool: True if file exists, False otherwise
    """
    return os.path.exists(video_path)


def validate_count(count):
    """
    Validate that count is a positive integer.

    Args:
        count: Number of shorts to produce

    Returns:
        bool: True if valid, False otherwise
    """
    return isinstance(count, int) and count > 0


def parse_args(argv=None):
    """
    Parse command line arguments.

    Args:
        argv: Command line arguments (for testing)

    Returns:
        argparse.Namespace: Parsed arguments
    """
    parser = argparse.ArgumentParser(
        description='Unified Pipeline for Diler Hobi Shorts Production',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python pipeline.py --download
  python pipeline.py --transcript
  python pipeline.py --analysis-long
  python pipeline.py --clip
  python pipeline.py --schedule
  python pipeline.py --upload
  python pipeline.py --upload --dryrun
  python pipeline.py 12345 --add
  python pipeline.py 12345 3
  python pipeline.py 12345 --transcript-only
  python pipeline.py 12345 --analysis-only
  python pipeline.py 12345 3 --render-only
  python pipeline.py 12345 3 --dry-run
        """
    )

    # Positional arguments (both optional when using --download)
    parser.add_argument('video_path', type=str, nargs='?', default=None,
                        help='Path to video file or bare video ID (e.g. 12345 → data/files/12345.mp4)')
    parser.add_argument('count', type=int, nargs='?', default=1,
                        help='Number of shorts to produce (default: 1; not required for --transcript-only / --analysis-only)')

    # Optional flags for step control
    parser.add_argument('--transcript-only', action='store_true',
                        help='Run transcript generation only, then exit')
    parser.add_argument('--analysis-only', action='store_true',
                        help='Run transcript and analysis only, skip render')
    parser.add_argument('--render-only', action='store_true',
                        help='Run render only (requires existing analysis)')

    # Pipeline options
    parser.add_argument('--no-improve', action='store_true',
                        help='Skip transcript improvement step')

    # Debugging and testing
    parser.add_argument('--dry-run', action='store_true',
                        help='Show execution plan without running commands')
    parser.add_argument('--show-cutpoints', action='store_true',
                        help='Show sentence boundary analysis for each clip without rendering')
    parser.add_argument('--verbose', action='store_true',
                        help='Enable detailed logging')

    # Instagram download
    parser.add_argument('--download', action='store_true',
                        help='Download new videos from Instagram (no video_path required)')
    parser.add_argument('--transcript', action='store_true',
                        help='Run transcript-only for all PENDING DB entries, mark successful as TRANSCRIPTED')
    parser.add_argument('--analysis-long', action='store_true',
                        help='Generate YouTube title/description for all TRANSCRIPTED DB entries, mark as LONG_ANALYZED')
    parser.add_argument('--clip', action='store_true',
                        help='Run analysis+render for all LONG_ANALYZED DB entries, produces 3 shorts per ID, marks as READY')
    parser.add_argument('--add', action='store_true',
                        help='Manually add a video ID to DB as PENDING (requires video_path)')
    parser.add_argument('--schedule', action='store_true',
                        help='Schedule READY videos for today based on case rules (run daily at 17:50)')
    parser.add_argument('--upload', action='store_true',
                        help='Upload READY videos whose post_slot is within rolling window')
    parser.add_argument('--dryrun', action='store_true',
                        help='Preview --upload without uploading (use with --upload)')

    return parser.parse_args(argv)


# --- PRODUCTS REFRESH ---

def refresh_products_if_stale():
    """
    Check if data/asset/products.json exists and is younger than 24 hours.
    If stale or missing, fetch fresh product list from dilerhobi.com sitemap.
    """
    if os.path.exists(PRODUCTS_PATH):
        age = time.time() - os.path.getmtime(PRODUCTS_PATH)
        if age < PRODUCTS_MAX_AGE_SECONDS:
            print(f"Products list up to date ({age / 3600:.1f}h old), skipping refresh.")
            return

        print(f"Products list is stale ({age / 3600:.1f}h old), refreshing from sitemap...")
    else:
        print("Products list not found, downloading from sitemap...")

    try:
        with urlopen(SITEMAP_INDEX_URL, timeout=10) as r:
            content = r.read()
        root = ET.fromstring(content)
        ns = {"ns": "http://www.sitemaps.org/schemas/sitemap/0.9"}
        locs = root.findall('.//ns:loc', ns)
        product_sitemap_url = next((l.text for l in locs if l.text and "sitemap_products_1.xml" in l.text), None)

        if not product_sitemap_url:
            print("  UYARI: sitemap_products_1.xml bulunamadı, products güncellenmedi.")
            return

        with urlopen(product_sitemap_url, timeout=10) as r:
            content = r.read()
        root = ET.fromstring(content)
        img_ns = {
            'ns': 'http://www.sitemaps.org/schemas/sitemap/0.9',
            'image': 'http://www.google.com/schemas/sitemap-image/1.1'
        }
        titles = root.findall('.//image:title', img_ns)
        products = list(set([t.text.strip() for t in titles if t.text and t.text.strip()]))

        os.makedirs(os.path.dirname(PRODUCTS_PATH), exist_ok=True)
        with open(PRODUCTS_PATH, 'w', encoding='utf-8') as f:
            json.dump(products, f, ensure_ascii=False, indent=4)

        print(f"  Products updated: {len(products)} ürün kaydedildi.")

    except (URLError, ET.ParseError, Exception) as e:
        print(f"  UYARI: Products güncellenemedi: {e}")
        print("  Pipeline mevcut liste ile devam ediyor...")


# --- CACHING AND DETECTION FUNCTIONS ---

def check_transcript_cache(video_id, files_dir=TEMP_DIR):
    """
    Check if transcript files exist and return cache status.

    Returns:
        'improved': If improved transcript exists
        'raw': If only raw transcript exists
        None: If no transcript exists
    """
    improved_path = os.path.join(files_dir, f"{video_id}_ozet_elevenlabs_improved.txt")
    raw_path = os.path.join(files_dir, f"{video_id}_ozet_elevenlabs.txt")

    if os.path.exists(improved_path):
        return 'improved'
    elif os.path.exists(raw_path):
        return 'raw'
    else:
        return None


def check_analysis_cache(video_id, files_dir=TEMP_DIR):
    """
    Check if analysis cache exists.

    Returns:
        bool: True if cache exists, False otherwise
    """
    analysis_path = os.path.join(files_dir, f"{video_id}_analysis.json")
    return os.path.exists(analysis_path)


# --- COMMAND BUILDERS ---

SHORTS_PRODUCER = os.path.join(SCRIPT_DIR, 'tools', 'shorts_producer.py')


def build_analysis_command(video_id, count):
    """Build command for analysis"""
    return [sys.executable, SHORTS_PRODUCER, video_id, str(count), '--analysis-only']


def build_render_command(video_id, count):
    """Build command for rendering"""
    return [sys.executable, SHORTS_PRODUCER, video_id, str(count)]


# --- STEP DETERMINATION ---

def determine_steps(args, transcript_cache, analysis_cache, analysis_exists):
    """
    Determine which steps to execute based on flags and cache status.

    Returns:
        list: Steps to execute
    """
    steps = []

    # --render-only: Only render, requires analysis to exist
    if args.render_only:
        if not analysis_exists:
            print("Error: --render-only requires existing analysis")
            sys.exit(1)
        steps.append('render')
        return steps

    # --transcript-only: Transcript + optional improvement
    if args.transcript_only:
        if transcript_cache != 'improved':
            if transcript_cache != 'raw':
                steps.append('transcript')
            if not args.no_improve:
                steps.append('improve')
        return steps

    # --analysis-only: Transcript + improvement + analysis
    if args.analysis_only:
        if transcript_cache != 'improved':
            if transcript_cache != 'raw':
                steps.append('transcript')
            if not args.no_improve:
                steps.append('improve')
        if not analysis_cache:
            steps.append('analysis')
        return steps

    # Full pipeline: All steps
    if transcript_cache != 'improved':
        if transcript_cache != 'raw':
            steps.append('transcript')
        if not args.no_improve:
            steps.append('improve')

    if not analysis_cache:
        steps.append('analysis')

    steps.append('render')

    return steps


# --- CUTPOINT ANALYSIS ---

_SENTENCE_ENDERS = {'.', '!', '?'}


def _cp_is_sentence_end(word_text):
    t = word_text.strip().rstrip('"\'»)')
    return bool(t) and t[-1] in _SENTENCE_ENDERS


def _cp_snap_start(words, t, max_snap=5.0):
    only = [w for w in words if w.get('type') == 'word']
    candidates = []
    for i, w in enumerate(only):
        is_start = (i == 0) or _cp_is_sentence_end(only[i - 1]['text'])
        if is_start and abs(w['start'] - t) <= max_snap:
            candidates.append((w['start'], w['text']))
    if not candidates:
        return t, None
    return min(candidates, key=lambda x: abs(x[0] - t))


def _cp_snap_end(words, t, max_snap=5.0):
    only = [w for w in words if w.get('type') == 'word']
    candidates = [(w['end'], w['text']) for w in only
                  if _cp_is_sentence_end(w['text']) and abs(w['end'] - t) <= max_snap]
    if not candidates:
        return t, None
    return min(candidates, key=lambda x: abs(x[0] - t))


def show_cutpoints(video_id, count=3):
    """
    Load analysis JSON and transcript JSON, then show sentence boundary
    analysis for each clip: current boundaries, nearby words, and snapped values.
    """
    analysis_path = os.path.join(TEMP_DIR, f"{video_id}_analysis.json")
    if not os.path.exists(analysis_path):
        print(f"No analysis cache found: {analysis_path}")
        print("Run pipeline first to generate analysis.")
        return

    transcript_path = os.path.join(TEMP_DIR, f"{video_id}_transcript_elevenlabs.json")
    if not os.path.exists(transcript_path):
        print(f"No transcript JSON found: {transcript_path}")
        return

    with open(analysis_path, 'r', encoding='utf-8') as f:
        analysis = json.load(f)
    with open(transcript_path, 'r', encoding='utf-8') as f:
        transcript = json.load(f)

    words = transcript.get('raw_response', {}).get('words', [])
    only_words = [w for w in words if w.get('type') == 'word']

    candidates = sorted(analysis.get('candidates', []),
                        key=lambda x: x['viral_score'], reverse=True)[:count]

    print(f"\n{'='*65}")
    print(f"CUTPOINT ANALYSIS  —  {video_id}  (top {len(candidates)} clips)")
    print(f"{'='*65}")

    def words_near(t, window=3.0):
        return [w for w in only_words if abs(w['start'] - t) <= window]

    for idx, clip in enumerate(candidates, 1):
        start = clip['start_sec']
        end = clip.get('end_sec', start + clip.get('duration', 60))
        snap_start, start_word = _cp_snap_start(words, start)
        snap_end, end_word = _cp_snap_end(words, end)

        start_ok = abs(snap_start - start) < 0.1
        end_ok = abs(snap_end - end) < 0.1

        print(f"\n--- Clip {idx}  (score {clip['viral_score']})  \"{clip['title'][:50]}\"")

        # START
        tag = "OK" if start_ok else f"-> {snap_start:.2f}s ('{start_word}')"
        print(f"  START  {start}s  [{tag}]")
        for w in words_near(start):
            arrow = " <--" if abs(w['start'] - start) < 0.5 else ""
            snap_arrow = " [sentence start]" if _cp_is_sentence_end(only_words[only_words.index(w) - 1]['text'] if only_words.index(w) > 0 else '') or only_words.index(w) == 0 else ""
            print(f"    [{w['start']:.2f}] {w['text']}{arrow}{snap_arrow}")

        # END
        tag = "OK" if end_ok else f"-> {snap_end:.2f}s ('{end_word}')"
        print(f"  END    {end}s  [{tag}]")
        for w in words_near(end):
            arrow = " <--" if abs(w['start'] - end) < 0.5 else ""
            sent_end = " [sentence end]" if _cp_is_sentence_end(w['text']) else ""
            print(f"    [{w['start']:.2f}] {w['text']}{arrow}{sent_end}")

    print(f"\n{'='*65}\n")


# --- DB HELPERS ---

def get_pending_media_ids():
    """DB'deki post_status = 'PENDING' olan tüm media_id'leri döner."""
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT media_id FROM media_items WHERE post_status = 'PENDING'")
    rows = cursor.fetchall()
    conn.close()
    return [row[0] for row in rows]


def get_transcripted_media_ids():
    """DB'deki post_status = 'TRANSCRIPTED' olan (media_id, download_timestamp) çiftlerini döner."""
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT media_id, download_timestamp FROM media_items WHERE post_status = 'TRANSCRIPTED'"
    )
    rows = cursor.fetchall()
    conn.close()
    return rows  # list of (media_id, download_timestamp)


def update_media_status(media_id, status):
    """Belirtilen media_id'nin post_status'unu günceller."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE media_items SET post_status = ? WHERE media_id = ?",
        (status, media_id)
    )
    conn.commit()
    conn.close()


def bank_media(media_id):
    """
    Bir kaydı BANK'a düşürür VE post_slot/notification'ı temizler.

    update_media_status(id, 'BANK') tek başına slot'u temizlemiyordu — daha önce
    bir schedule çalışmasında slot almış bir short, sonraki bir çalışmada (ör.
    Case 1'den Case 2'ye geçişte daha az slot kalınca) BANK'a düşünce eski
    post_slot değeri DB'de öylece kalıyordu (BANK + dolu post_slot gibi tutarsız
    bir durum). Fonksiyonel bir hataya yol açmıyordu ama kirli/yanıltıcı durum.
    """
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "UPDATE media_items SET post_status = 'BANK', post_slot = NULL, notification = NULL "
        "WHERE media_id = ?",
        (media_id,)
    )
    conn.commit()
    conn.close()


def get_long_analyzed_media_ids():
    """DB'deki post_status = 'LONG_ANALYZED' olan (media_id, download_timestamp) çiftlerini döner."""
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT media_id, download_timestamp FROM media_items WHERE post_status = 'LONG_ANALYZED'"
    )
    rows = cursor.fetchall()
    conn.close()
    return rows


def get_media_timestamp(media_id):
    """Belirtilen media_id'nin download_timestamp değerini döner; bulunamazsa None."""
    if not os.path.exists(DB_PATH):
        return None
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT download_timestamp FROM media_items WHERE media_id = ?", (media_id,))
    row = cursor.fetchone()
    conn.close()
    return row[0] if row else None


def insert_short_record(short_id, download_timestamp, viral_score=None):
    """_sh kaydını DB'ye READY statüsüyle ekler; kayıt varsa atlar."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO media_items (media_id, download_timestamp, viral_score, post_status) VALUES (?, ?, ?, 'READY')",
            (short_id, download_timestamp, viral_score)
        )
        conn.commit()
    except sqlite3.IntegrityError:
        pass
    finally:
        conn.close()


# --- UZUN VİDEO PARÇALAMA (fal.ai 1200s STT sınırı için) ---

def split_video_into_chunks(media_id):
    """
    {media_id}.mp4'ü LONG_VIDEO_CHUNK_DURATION'lık parçalara böler:
    {media_id}_1.mp4, {media_id}_2.mp4, ...

    Her parça, mevcut tek-video pipeline'ında (transcript/analiz/render) bağımsız
    bir video_id gibi davranır — render_shorts_clip() zaten "{video_id}_sh{n}"
    üretiyor, bu yüzden "{media_id}_1" verildiğinde otomatik "{media_id}_1_sh1" gibi
    isimler çıkıyor ve youtube_uploader.py'nin is_shorts_video() regex'i bunları
    doğru şekilde Shorts olarak tanıyor. Sıfırdan kod yazmaya gerek yok.

    Caption dosyası her parça için kopyalanır çünkü generate_long_analysis()
    bunu video_id'ye göre arıyor. Thumbnail kopyalanmıyor — youtube_uploader.py
    thumbnail'ı yalnızca uzun videolar için gönderiyor (bkz. upload_video(),
    "Thumbnail (long videos only)"), Shorts'a hiç thumbnail göndermiyor; ne
    chunk'ın kendisi ne de ürettiği _shN'ler bunu okuyor.

    Returns: [chunk_id, ...] süre sırasına göre, örn. ["X_1", "X_2"]
    """
    video_path = os.path.join(FILES_DIR, f"{media_id}.mp4")
    out_pattern = os.path.join(FILES_DIR, f"{media_id}_raw%03d.mp4")
    subprocess.run(
        ['ffmpeg', '-y', '-i', video_path,
         '-f', 'segment', '-segment_time', str(LONG_VIDEO_CHUNK_DURATION),
         '-reset_timestamps', '1', '-c', 'copy', out_pattern],
        capture_output=True, timeout=300
    )

    raw_chunks = sorted(glob.glob(os.path.join(FILES_DIR, f"{media_id}_raw*.mp4")))
    chunk_ids = []
    src_caption = os.path.join(TEMP_DIR, f"{media_id}_caption.txt")

    for i, raw_path in enumerate(raw_chunks, start=1):
        chunk_id = f"{media_id}_{i}"
        os.rename(raw_path, os.path.join(FILES_DIR, f"{chunk_id}.mp4"))
        chunk_ids.append(chunk_id)

        if os.path.exists(src_caption):
            shutil.copy(src_caption, os.path.join(TEMP_DIR, f"{chunk_id}_caption.txt"))

    return chunk_ids


def process_long_video_via_chunks(media_id, download_timestamp, count=3):
    """
    fal.ai STT'nin 1200s sınırını aşan videolar için tüm işleme akışını yönetir.

    Ana video (media_id) kendisi ASLA transcript edilmez/parçalanmış olarak
    YouTube'a gitmez — olduğu gibi (tam süresiyle) uzun video olarak yüklenmeye
    devam eder. Sadece başlık/açıklaması ilk parçanın (index 0) analizinden
    devralınır ("trick" — kullanıcı kararı). Parçaların kendisi (media_id_1,
    media_id_2, ...) DB'ye HİÇ kayıt olarak girmez, dolayısıyla scheduler/uploader
    onları asla görmez; sadece ürettikleri {chunk_id}_shN kısa videoları normal
    short akışıyla (clip_single) DB'ye eklenir. clip_single() var olmayan bir
    media_id için update_media_status çağırsa da bu zararsız bir no-op'tur
    (UPDATE ... WHERE media_id=? hiçbir satırı etkilemez).
    """
    chunk_ids = split_video_into_chunks(media_id)
    if not chunk_ids:
        print(f"  [{media_id}] Video parçalara bölünemedi.")
        return False

    print(f"  [{media_id}] {len(chunk_ids)} parçaya bölündü: {', '.join(chunk_ids)}")

    for i, chunk_id in enumerate(chunk_ids):
        print(f"\n  --- [{chunk_id}] ---")

        chunk_duration = get_video_duration_seconds(os.path.join(FILES_DIR, f"{chunk_id}.mp4"))
        if chunk_duration < SHORT_VIDEO_THRESHOLD:
            print(f"  [{chunk_id}] {chunk_duration:.1f}s < {SHORT_VIDEO_THRESHOLD}s — "
                  f"normal videolarla aynı barajın altında, atlanıyor.")
            try:
                os.remove(os.path.join(FILES_DIR, f"{chunk_id}.mp4"))
            except OSError:
                pass
            continue

        if not generate_elevenlabs_transcript(chunk_id):
            print(f"  [{chunk_id}] Transcript başarısız, bu parça atlanıyor.")
            continue
        if not improve_elevenlabs_transcript(chunk_id):
            print(f"  [{chunk_id}] Transcript iyileştirme başarısız, bu parça atlanıyor.")
            continue

        if i == 0:
            if generate_long_analysis(chunk_id, download_timestamp):
                src = os.path.join(TEMP_DIR, f"{chunk_id}_title.txt")
                dst = os.path.join(TEMP_DIR, f"{media_id}_title.txt")
                if os.path.exists(src):
                    shutil.copy(src, dst)
                    print(f"  [{media_id}] Başlık/açıklama {chunk_id}'den devralındı.")

        clip_single(chunk_id, download_timestamp, count=count)

        # Parça video dosyasının kendisi artık gerekmiyor, shortlar zaten kesildi.
        try:
            os.remove(os.path.join(FILES_DIR, f"{chunk_id}.mp4"))
        except OSError:
            pass

    if not os.path.exists(os.path.join(TEMP_DIR, f"{media_id}_title.txt")):
        print(f"  [{media_id}] Hiçbir parçadan başlık/açıklama üretilemedi.")
        return False

    return True


def add_media_record(media_id, download_timestamp):
    """Yeni bir video kaydını DB'ye PENDING statüsüyle ekler; zaten varsa raporlar."""
    # DB ve tablo yoksa oluştur
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS media_items (
            media_id           TEXT PRIMARY KEY,
            download_timestamp INTEGER NOT NULL,
            viral_score        REAL    DEFAULT NULL,
            post_slot          TEXT,
            notification       INTEGER DEFAULT NULL,
            post_status        TEXT    DEFAULT 'PENDING'
        )
    ''')
    try:
        cursor.execute(
            "INSERT INTO media_items (media_id, download_timestamp, post_status) VALUES (?, ?, 'PENDING')",
            (media_id, download_timestamp)
        )
        conn.commit()
        conn.close()
        return True
    except sqlite3.IntegrityError:
        conn.close()
        return False  # zaten var


def read_viral_scores(video_id, count):
    """Analysis cache'inden ilk N clip'in viral_score değerlerini döner."""
    cache_path = os.path.join(TEMP_DIR, f"{video_id}_analysis.json")
    try:
        with open(cache_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        candidates = data.get('candidates', [])
        return [c.get('viral_score') for c in candidates[:count]]
    except Exception:
        return []


def read_analysis_candidates(video_id, count=3):
    """Analysis cache'inden ilk N clip'in detaylarını döner."""
    cache_path = os.path.join(TEMP_DIR, f"{video_id}_analysis.json")
    try:
        with open(cache_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        candidates = data.get('candidates', [])
        return candidates[:count]
    except Exception:
        return []


def is_valid_video(path):
    """
    Dosyanın bozuk olmadığını kontrol eder.
    - Dosya var mı?
    - Boyutu > 0 mu?
    - ffprobe ile okunabilir + süre > 0 mu?
    """
    if not os.path.exists(path):
        return False
    if os.path.getsize(path) < 10_000:  # 10 KB altı kesinlikle geçersiz
        return False
    try:
        cmd = [
            'ffprobe', '-v', 'error',
            '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        duration = float(result.stdout.strip())
        return duration > 0
    except Exception:
        return False


def get_video_duration_seconds(path):
    """ffprobe ile video süresini saniye cinsinden döner; hata varsa 0.0."""
    try:
        cmd = [
            'ffprobe', '-v', 'error',
            '-show_entries', 'format=duration',
            '-of', 'default=noprint_wrappers=1:nokey=1',
            path
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return float(result.stdout.strip())
    except Exception:
        return 0.0


# --- SCHEDULE HELPERS ---

def migrate_db_notification():
    """DB'de notification kolonu yoksa ekler (mevcut tablolar için migration)."""
    if not os.path.exists(DB_PATH):
        return
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("PRAGMA table_info(media_items)")
    columns = {row[1] for row in cursor.fetchall()}
    if 'notification' not in columns:
        cursor.execute("ALTER TABLE media_items ADD COLUMN notification INTEGER DEFAULT NULL")
        conn.commit()
        print("[schedule] DB migration: 'notification' kolonu eklendi.")
    conn.close()


def _is_short(media_id):
    return bool(re.search(r'_sh\d+$', media_id))


def get_ready_long_videos():
    """READY statüsündeki uzun videoları (non-_shXX) media_id sırasıyla döner."""
    if not os.path.exists(DB_PATH):
        return []
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("SELECT media_id, download_timestamp FROM media_items WHERE post_status = 'READY'")
    rows = cursor.fetchall()
    conn.close()
    longs = [(mid, ts) for mid, ts in rows if not _is_short(mid)]
    def _sort_key(item):
        try:
            return (0, int(item[0]))
        except ValueError:
            return (1, item[0])
    return sorted(longs, key=_sort_key)


def get_shorts_for_video(media_id):
    """
    Bir uzun videoya ait READY _sh kayıtlarını viral_score DESC sırasıyla döner.
    Hem doğrudan {media_id}_shN hem de parçalı üretimden gelen {media_id}_N_shN
    (bkz. process_long_video_via_chunks) eşleşir.
    """
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT media_id, viral_score FROM media_items "
        "WHERE (media_id LIKE ? OR media_id LIKE ?) AND post_status = 'READY' "
        "ORDER BY COALESCE(viral_score, 0) DESC",
        (f"{media_id}_sh%", f"{media_id}_%_sh%")
    )
    rows = cursor.fetchall()
    conn.close()
    return rows  # [(media_id, viral_score), ...]


def get_bank_shorts(limit=3):
    """BANK statüsündeki _sh kayıtlarını viral_score DESC ile döner."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT media_id, viral_score FROM media_items "
        "WHERE post_status = 'BANK' "
        "ORDER BY COALESCE(viral_score, 0) DESC"
    )
    rows = cursor.fetchall()
    conn.close()
    # Python tarafında _sh filtresi (LIKE '%_sh%' yetersiz olabilir)
    shorts = [(mid, score) for mid, score in rows if _is_short(mid)]
    return shorts[:limit]


def get_orphaned_ready_shorts():
    """
    Parent'ı artık READY olmayan (PUBLISHED, ERROR vb.) ama kendisi hâlâ
    READY + post_slot NULL olan short'ları viral_score DESC ile döner.

    Normal Case 1/2/3 akışı bunları hiç ele almaz — get_shorts_for_video()
    sadece parent hâlâ READY iken çağrılıyor; parent yayınlandıktan sonra
    şort'ları süresiz "sahipsiz" kalabiliyordu.
    """
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT media_id, viral_score FROM media_items "
        "WHERE post_status = 'READY' AND post_slot IS NULL "
        "ORDER BY COALESCE(viral_score, 0) DESC"
    )
    rows = cursor.fetchall()

    orphaned = []
    for mid, score in rows:
        if not _is_short(mid):
            continue
        parent_id = re.sub(r'_sh\d+$', '', mid)
        cursor.execute("SELECT post_status FROM media_items WHERE media_id = ?", (parent_id,))
        parent_row = cursor.fetchone()
        parent_status = parent_row[0] if parent_row else None
        if parent_status != 'READY':
            orphaned.append((mid, score))

    conn.close()
    return orphaned


def set_slot(media_id, slot_dt, notification, new_status=None):
    """post_slot ve notification günceller; new_status verilmişse post_status'u da günceller."""
    slot_str = slot_dt.strftime("%Y-%m-%d %H:%M")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    if new_status:
        cursor.execute(
            "UPDATE media_items SET post_slot=?, notification=?, post_status=? WHERE media_id=?",
            (slot_str, 1 if notification else 0, new_status, media_id)
        )
    else:
        cursor.execute(
            "UPDATE media_items SET post_slot=?, notification=? WHERE media_id=?",
            (slot_str, 1 if notification else 0, media_id)
        )
    conn.commit()
    conn.close()


def _make_slot(base_date, hour, minute):
    """
    (base_date, hour, minute) için datetime döner. Bu an şu ana göre zaten
    geçmişse, aynı saat için ertesi güne (gerekirse tekrar) kayar — sabit slot
    menüsü (19:00, 19:45, ...) hiç değişmez, sadece hangi güne denk geldiği
    kayar. run_schedule() olağan dışı geç çalıştırılsa bile (örn. render
    adımları uzun sürüp saatler ilerlemişse) hiçbir slot geçmişte kalmaz.
    """
    slot = datetime(base_date.year, base_date.month, base_date.day, hour, minute)
    now = datetime.now()
    while slot <= now:
        slot += timedelta(days=1)
    return slot


def _next_sunday(from_date):
    """Bir sonraki Pazar gününü döner (bugün Pazar olsa bile önümüzdeki Pazar)."""
    days_ahead = (6 - from_date.weekday()) % 7
    if days_ahead == 0:
        days_ahead = 7
    return from_date + timedelta(days=days_ahead)


def _fmt(dt):
    return dt.strftime("%Y-%m-%d %H:%M")


def _schedule_three_shorts(shorts, base_date, slots_hm, bank_remaining=True):
    """
    Verilen shorts listesinden ilk N'ini slots_hm zamanlarına atar,
    kalanları BANK yapar.
    """
    for i, (h, m, notif) in enumerate(slots_hm):
        if i < len(shorts):
            sh_id, score = shorts[i]
            slot_dt = _make_slot(base_date, h, m)
            set_slot(sh_id, slot_dt, notification=notif)
            print(f"    {sh_id}: {_fmt(slot_dt)} "
                  f"bildirim={'açık' if notif else 'kapalı'} score={score}")
    if bank_remaining:
        for sh_id, score in shorts[len(slots_hm):]:
            bank_media(sh_id)
            print(f"    {sh_id}: → BANK")


def run_schedule():
    """
    READY uzun video sayısına göre günlük yayın planı oluşturur.

    Case 1: 1 READY uzun video → bugün 19:00, shorts aynı gün
    Case 2: 2 READY uzun video → A=18:00, B=20:00 ve paylaşılan shortlar
    Case 3: _c ile biten video → ertesi Pazar'a atılır
    Case 4: READY uzun video yok → BANK'tan en iyi 3 short seçilir
    Case 5: 3+ READY uzun video → ilk 2 işlenir, geri kalan READY bırakılır

    Returns:
        bool: Bugün fiilen bir şey planlandıysa True, hiçbir şey yapılmadıysa False
              (run_daily.sh'ın boş günlerde Telegram'ı susturması için kullanılır).
    """
    today = date.today()
    migrate_db_notification()

    did_something = False

    all_longs = get_ready_long_videos()

    # _c videolarını ayır
    c_videos   = [(mid, ts) for mid, ts in all_longs if mid.endswith('_c')]
    reg_videos = [(mid, ts) for mid, ts in all_longs if not mid.endswith('_c')]

    # --- Case 3: _c videosu → önümüzdeki Pazar ---
    for c_id, _ in c_videos[:1]:
        did_something = True
        sunday = _next_sunday(today)
        print(f"\n[schedule] CASE 3 — _c videosu: {c_id} → Pazar {sunday}")
        set_slot(c_id, _make_slot(sunday, 19, 0), notification=True)
        print(f"  {c_id}: {_fmt(_make_slot(sunday, 19, 0))} bildirim=açık")
        shorts = get_shorts_for_video(c_id)
        _schedule_three_shorts(
            shorts,
            sunday,
            [(19, 45, False), (20, 30, False), (21, 15, False)],
            bank_remaining=True
        )

    # --- Case 4: READY uzun video yok → sahipsiz short + BANK'tan seç ---
    if len(reg_videos) == 0:
        print(f"\n[schedule] CASE 4 — READY uzun video yok → sahipsiz short + BANK seçiliyor...")
        orphaned = get_orphaned_ready_shorts()
        bank = get_bank_shorts(10)
        pool = sorted(orphaned + bank, key=lambda x: x[1] or 0, reverse=True)
        if not pool:
            print("  Sahipsiz short veya BANK'ta uygun içerik bulunamadı. İşlem yapılmadı.")
            return did_something
        did_something = True
        slots = [(19, 45, True), (20, 30, False), (21, 15, False)]
        for i, (h, m, notif) in enumerate(slots):
            if i < len(pool):
                sh_id, score = pool[i]
                slot_dt = _make_slot(today, h, m)
                set_slot(sh_id, slot_dt, notification=notif, new_status='READY')
                print(f"  {sh_id}: {_fmt(slot_dt)} "
                      f"bildirim={'açık' if notif else 'kapalı'} score={score}")
        # Seçilmeyenleri BANK'a al (kararsız kalınan/sahipsiz olanlar için güvenli fallback)
        for sh_id, score in pool[len(slots):]:
            bank_media(sh_id)
            print(f"  {sh_id}: → BANK")

    # --- Case 1: 1 READY uzun video ---
    elif len(reg_videos) == 1:
        did_something = True
        a_id, _ = reg_videos[0]
        print(f"\n[schedule] CASE 1 — 1 uzun video: {a_id}")
        a_slot = _make_slot(today, 19, 0)
        set_slot(a_id, a_slot, notification=True)
        print(f"  {a_id}: {_fmt(a_slot)} bildirim=açık")
        shorts = get_shorts_for_video(a_id)
        _schedule_three_shorts(
            shorts,
            today,
            [(19, 45, False), (20, 30, False), (21, 15, False)],
            bank_remaining=True
        )

    # --- Case 2 (+Case 5): 2+ READY uzun video ---
    else:
        did_something = True
        a_id, _ = reg_videos[0]
        b_id, _ = reg_videos[1]
        print(f"\n[schedule] CASE 2 — A={a_id}, B={b_id}")

        # A → 18:00, bildirim kapalı
        a_slot = _make_slot(today, 18, 0)
        set_slot(a_id, a_slot, notification=False)
        print(f"  {a_id}: {_fmt(a_slot)} bildirim=kapalı")

        # A'nın en iyi _sh → 19:00, bildirim kapalı
        a_shorts = get_shorts_for_video(a_id)
        if a_shorts:
            a_short_slot = _make_slot(today, 19, 0)
            set_slot(a_shorts[0][0], a_short_slot, notification=False)
            print(f"  {a_shorts[0][0]}: {_fmt(a_short_slot)} "
                  f"bildirim=kapalı score={a_shorts[0][1]}")
        for sh_id, score in a_shorts[1:]:
            bank_media(sh_id)
            print(f"  {sh_id}: → BANK")

        # B → 20:00, bildirim açık
        b_slot = _make_slot(today, 20, 0)
        set_slot(b_id, b_slot, notification=True)
        print(f"  {b_id}: {_fmt(b_slot)} bildirim=açık")

        # B'nin en iyi 2 _sh → 20:45, 21:30; kalan → BANK
        b_shorts = get_shorts_for_video(b_id)
        _schedule_three_shorts(
            b_shorts,
            today,
            [(20, 45, False), (21, 30, False)],
            bank_remaining=True
        )

        # Case 5: 3+ video → geri kalan READY bırakılır
        if len(reg_videos) > 2:
            leftover = [v[0] for v in reg_videos[2:]]
            print(f"  [Case 5] {len(leftover)} video READY bırakıldı: {', '.join(leftover)}")

    print(f"\n[schedule] Tamamlandı — {today}")
    return did_something


def run_batch_transcript():
    """DB'deki tüm PENDING ID'ler için transcript-only pipeline çalıştırır."""
    pending_ids = get_pending_media_ids()
    if not pending_ids:
        print("DB'de PENDING kayıt bulunamadı.")
        return 0, 0

    print(f"{len(pending_ids)} PENDING kayıt bulundu.\n")
    success_ids = []
    fail_ids = []

    for i, media_id in enumerate(pending_ids, 1):
        print(f"\n{'='*60}")
        print(f"[{i}/{len(pending_ids)}] {media_id} — transcript başlatılıyor...")

        duration = get_video_duration_seconds(os.path.join(FILES_DIR, f"{media_id}.mp4"))
        if duration > LONG_VIDEO_CHUNK_THRESHOLD:
            print(f"[{media_id}] Video {duration / 60:.0f} dk — fal.ai STT sınırını (20dk) aşıyor, "
                  f"parçalı işleme geçiliyor...")
            download_timestamp = get_media_timestamp(media_id)
            if process_long_video_via_chunks(media_id, download_timestamp, count=3):
                update_media_status(media_id, 'READY')
                print(f"[{media_id}] BAŞARILI → READY (parçalı işleme; transcript/analiz/clip adımları atlandı)")
                success_ids.append(media_id)
            else:
                print(f"[{media_id}] BAŞARISIZ (parçalı işleme) → PENDING kaldı")
                fail_ids.append(media_id)
            continue

        cmd = [sys.executable, __file__, media_id, '--transcript-only']
        result = subprocess.run(cmd)
        if result.returncode == 0:
            update_media_status(media_id, 'TRANSCRIPTED')
            print(f"[{media_id}] BAŞARILI → TRANSCRIPTED")
            success_ids.append(media_id)
        else:
            print(f"[{media_id}] BAŞARISIZ → PENDING kaldı")
            fail_ids.append(media_id)

    print(f"\n{'='*60}")
    print(f"Batch tamamlandı: {len(success_ids)} başarılı, {len(fail_ids)} başarısız.")
    return success_ids, fail_ids


def run_batch_long_analysis():
    """DB'deki tüm TRANSCRIPTED ID'ler için YouTube başlığı/açıklaması üretir."""
    items = get_transcripted_media_ids()
    if not items:
        print("DB'de TRANSCRIPTED kayıt bulunamadı.")
        return 0, 0

    print(f"{len(items)} TRANSCRIPTED kayıt bulundu.\n")
    success_ids = []
    fail_ids = []

    for i, (media_id, download_timestamp) in enumerate(items, 1):
        print(f"\n{'='*60}")
        print(f"[{i}/{len(items)}] {media_id} — başlık/açıklama üretiliyor...")
        ok = generate_long_analysis(media_id, download_timestamp)
        if ok:
            update_media_status(media_id, 'LONG_ANALYZED')
            print(f"[{media_id}] BAŞARILI → LONG_ANALYZED")
            success_ids.append(media_id)
        else:
            print(f"[{media_id}] BAŞARISIZ → TRANSCRIPTED kaldı")
            fail_ids.append(media_id)

    print(f"\n{'='*60}")
    print(f"Batch tamamlandı: {len(success_ids)} başarılı, {len(fail_ids)} başarısız.")
    return success_ids, fail_ids


def clip_single(media_id, download_timestamp, count=3):
    """
    Tek bir ID için tam pipeline (analiz + render) çalıştırır ve DB'yi günceller.

    Başarı durumunda:
      - Ana kayıt:  post_status = 'READY'  (short üretimi tamamen başarısız olsa bile —
        ana videonun YouTube'a yüklenmesi short üretimine bağlı değildir)
      - Yeni kayıt: {media_id}_sh1 ... _shN  post_status = 'READY', viral_score dolu
        (N = AI'ın gerçekten üretebildiği short sayısı, 0 olabilir)

    Returns:
        False sadece ana video dosyası fiilen yoksa/bozuksa (short üretimi başarısız
        olsa da True döner — ana video yine de READY yapılır).
    """
    video_path = os.path.join(FILES_DIR, f"{media_id}.mp4")
    if not is_valid_video(video_path):
        print(f"  [{media_id}] Ana video dosyası bulunamadı/bozuk: {video_path}")
        return False

    # Video zaten shorts boyutundaysa (instagram_downloader.py'nin indirme-zamanı
    # barajıyla aynı eşik) short üretimi hiç denenmez — ana video kendisi zaten
    # kısa, doğrudan ana video olarak READY yapılır.
    duration = get_video_duration_seconds(video_path)
    if duration < SHORT_VIDEO_THRESHOLD:
        print(f"  [{media_id}] {duration:.1f}s < {SHORT_VIDEO_THRESHOLD}s — zaten shorts boyutunda, "
              f"short üretimi denenmeden ana video READY yapılıyor.")
        update_media_status(media_id, 'READY')
        return True

    # Tüm short dosyaları var ve geçerliyse render'ı atla
    existing = []
    missing = []
    for n in range(1, count + 1):
        path = os.path.join(FILES_DIR, f"{media_id}_sh{n}.mp4")
        if is_valid_video(path):
            existing.append(n)
        else:
            missing.append(n)

    if missing:
        if existing:
            print(f"  [{media_id}] Eksik/bozuk short'lar: _sh{missing} → tüm pipeline çalıştırılıyor...")
        cmd = [sys.executable, __file__, media_id, str(count)]
        result = subprocess.run(cmd)
        if result.returncode != 0:
            print(f"  [{media_id}] Short üretimi başarısız (ör. AI geçerli klip bulamadı) — "
                  f"ana video yine de READY yapılacak, short'suz.")
    else:
        print(f"  [{media_id}] {count} short zaten mevcut ve geçerli → render atlanıyor.")

    # Render sonrası fiilen üretilmiş short'ları tespit et (0 olabilir)
    produced = [
        n for n in range(1, count + 1)
        if is_valid_video(os.path.join(FILES_DIR, f"{media_id}_sh{n}.mp4"))
    ]
    if not produced:
        print(f"  [{media_id}] Hiç short üretilemedi, ana video short'suz READY yapılıyor.")
    elif len(produced) < count:
        print(f"  [{media_id}] {len(produced)}/{count} short üretildi, DB kaydı buna göre açılacak.")

    # Analysis cache'inden detayları oku ve bildir
    candidates = read_analysis_candidates(media_id, count)
    if candidates:
        from lib.telegram_notifier import notify_analysis_details
        notify_analysis_details(media_id, candidates)

    # Ana kaydı READY yap
    update_media_status(media_id, 'READY')

    # Sadece fiilen üretilmiş short'lar için DB kaydı ekle
    scores = [c.get('viral_score') for c in candidates]
    for n in produced:
        viral_score = scores[n - 1] if n - 1 < len(scores) else None
        insert_short_record(f"{media_id}_sh{n}", download_timestamp, viral_score=viral_score)

    return True


def run_batch_clip(count=3):
    """DB'deki tüm LONG_ANALYZED ID'ler için analiz+render çalıştırır."""
    items = get_long_analyzed_media_ids()
    if not items:
        print("DB'de LONG_ANALYZED kayıt bulunamadı.")
        return 0, 0, 0

    print(f"{len(items)} LONG_ANALYZED kayıt bulundu.\n")
    from lib.telegram_notifier import notify_clip_start
    notify_clip_start(len(items))

    success_ids = []
    fail_ids = []
    produced_total = 0

    for i, (media_id, download_ts) in enumerate(items, 1):
        print(f"\n{'='*60}")
        print(f"[{i}/{len(items)}] {media_id} — {count} short üretiliyor...")
        ok = clip_single(media_id, download_ts, count=count)
        if ok:
            produced_total += sum(
                1 for n in range(1, count + 1)
                if is_valid_video(os.path.join(FILES_DIR, f"{media_id}_sh{n}.mp4"))
            )
            print(f"[{media_id}] BAŞARILI → READY (üretilen short sayısı 0-{count} arası olabilir)")
            success_ids.append(media_id)
        else:
            print(f"[{media_id}] BAŞARISIZ → LONG_ANALYZED kaldı")
            fail_ids.append(media_id)

    print(f"\n{'='*60}")
    print(f"Batch tamamlandı: {len(success_ids)} başarılı, {len(fail_ids)} başarısız.")
    return success_ids, fail_ids, produced_total


# --- PIPELINE EXECUTION ---

def run_pipeline(video_id, args):
    """
    Execute the pipeline based on arguments and cache status.
    """
    start_time = time.time()

    # Create files and temp directories if needed
    os.makedirs(FILES_DIR, exist_ok=True)
    os.makedirs(TEMP_DIR, exist_ok=True)

    # Refresh products list if stale (used by transcript improver for context)
    refresh_products_if_stale()

    # Check cache status with verbose output
    if args.verbose:
        print("Checking cache status...")
        print(f"  Checking: {os.path.join(TEMP_DIR, f'{video_id}_ozet_elevenlabs_improved.txt')}")
        print(f"  Checking: {os.path.join(TEMP_DIR, f'{video_id}_ozet_elevenlabs.txt')}")
        print(f"  Checking: {os.path.join(TEMP_DIR, f'{video_id}_analysis.json')}")

    transcript_cache = check_transcript_cache(video_id)
    analysis_cache = check_analysis_cache(video_id)

    # Determine steps to execute
    steps = determine_steps(args, transcript_cache, analysis_cache, analysis_cache)

    # Print execution plan
    print(f"\n{'='*70}")
    print(f"PIPELINE EXECUTION PLAN")
    print(f"{'='*70}")
    print(f"Video ID: {video_id}")
    print(f"LLM: fal.ai (openrouter/router, anthropic/claude-haiku-5.5)")
    if not args.transcript_only and not args.analysis_only:
        print(f"Shorts Count: {args.count}")
    print(f"\nCache Status:")
    print(f"  Transcript: {transcript_cache or 'None'}")
    print(f"  Analysis: {'Cached' if analysis_cache else 'None'}")
    print(f"\nSteps to execute: {', '.join(steps) if steps else 'None (all cached)'}")
    print(f"{'='*70}\n")

    # Dry-run mode: show what would be executed
    if args.dry_run:
        print("[DRY RUN MODE] Commands that would be executed:\n")

        for i, step in enumerate(steps, 1):
            if step == 'transcript':
                print(f"[{i}] Transcript Generation:")
                print(f"    Function: generate_elevenlabs_transcript('{video_id}')")
                print(f"    Output: {TEMP_DIR}/{video_id}_ozet_elevenlabs.txt")

            elif step == 'improve':
                print(f"\n[{i}] Transcript Improvement:")
                print(f"    Function: improve_elevenlabs_transcript('{video_id}')")
                print(f"    Output: {TEMP_DIR}/{video_id}_ozet_elevenlabs_improved.txt")

            elif step == 'analysis':
                cmd = build_analysis_command(video_id, args.count)
                print(f"\n[{i}] AI Analysis:")
                print(f"    Command: {' '.join(cmd)}")
                print(f"    Output: {TEMP_DIR}/{video_id}_analysis.json")

            elif step == 'render':
                cmd = build_render_command(video_id, args.count)
                print(f"\n[{i}] Video Rendering:")
                print(f"    Command: {' '.join(cmd)}")
                print(f"    Output: {FILES_DIR}/{video_id}_sh1.mp4 ... {video_id}_sh{args.count}.mp4")

        print(f"\n{'='*70}")
        print("[DRY RUN] No commands were executed. Remove --dry-run to proceed.")
        print(f"{'='*70}\n")
        return

    # Execute steps with timing
    step_times = {}

    for step in steps:
        step_start = time.time()

        if step == 'transcript':
            print("Step 1/4: Generating transcript...")
            try:
                success = generate_elevenlabs_transcript(video_id)
                step_time = time.time() - step_start
                step_times['transcript'] = step_time
                if not success:
                    print(f"  Error: Transcript generation failed")
                    sys.exit(1)
                print(f"  Transcript generation complete ({step_time:.1f}s)")
            except Exception as e:
                print(f"  Error: Transcript generation failed: {e}")
                sys.exit(1)

        elif step == 'improve':
            print("\nStep 2/4: Improving transcript...")
            try:
                success = improve_elevenlabs_transcript(video_id)
                step_time = time.time() - step_start
                step_times['improve'] = step_time
                if not success:
                    print(f"  Error: Transcript improvement failed")
                    sys.exit(1)
                print(f"  Transcript improvement complete ({step_time:.1f}s)")
            except Exception as e:
                print(f"  Error: Transcript improvement failed: {e}")
                sys.exit(1)

        elif step == 'analysis':
            print("\nStep 3/4: Running AI analysis...")
            cmd = build_analysis_command(video_id, args.count)
            if args.verbose:
                print(f"  Command: {' '.join(cmd)}")
            try:
                subprocess.run(cmd, check=True)
                step_time = time.time() - step_start
                step_times['analysis'] = step_time
                print(f"  AI analysis complete ({step_time:.1f}s)")
            except subprocess.CalledProcessError as e:
                print(f"  Error: AI analysis failed (exit code {e.returncode})")
                sys.exit(1)

        elif step == 'render':
            print("\nStep 4/4: Rendering shorts...")
            cmd = build_render_command(video_id, args.count)
            if args.verbose:
                print(f"  Command: {' '.join(cmd)}")
            try:
                subprocess.run(cmd, check=True)
                step_time = time.time() - step_start
                step_times['render'] = step_time
                print(f"  Rendering complete ({step_time:.1f}s)")
            except subprocess.CalledProcessError as e:
                print(f"  Error: Rendering failed (exit code {e.returncode})")
                sys.exit(1)

    # Print final statistics
    elapsed_time = time.time() - start_time
    print(f"\n{'='*70}")
    print(f"PIPELINE COMPLETE")
    print(f"{'='*70}")
    print(f"Total time: {elapsed_time:.1f}s")
    print(f"Steps executed: {len(steps)}")
    print(f"Steps skipped (cached): {4 - len(steps)}")

    # Print step timing if verbose
    if args.verbose and step_times:
        print(f"\nStep Timing:")
        for step_name, step_time in step_times.items():
            print(f"  {step_name}: {step_time:.1f}s")

    # Print output files
    print(f"\nOutput files:")
    if transcript_cache == 'improved' or 'improve' in steps or 'transcript' in steps:
        improved_file = f"{video_id}_ozet_elevenlabs_improved.txt"
        if os.path.exists(os.path.join(TEMP_DIR, improved_file)):
            print(f"  {improved_file}")
        else:
            raw_file = f"{video_id}_ozet_elevenlabs.txt"
            if os.path.exists(os.path.join(TEMP_DIR, raw_file)):
                print(f"  {raw_file}")

    if analysis_cache or 'analysis' in steps:
        analysis_file = f"{video_id}_analysis.json"
        if os.path.exists(os.path.join(TEMP_DIR, analysis_file)):
            print(f"  {analysis_file}")

    if 'render' in steps:
        for i in range(1, args.count + 1):
            render_file = f"{video_id}_sh{i}.mp4"
            if os.path.exists(os.path.join(FILES_DIR, render_file)):
                print(f"  {render_file}")

    print(f"{'='*70}\n")


def main():
    """Main entry point"""
    args = parse_args()

    # --download: Instagram'dan video indir ve çık
    if args.download:
        sys.path.insert(0, os.path.join(SCRIPT_DIR, "tools"))
        from instagram_downloader import run_download
        new_count = run_download()
        if new_count > 0:
            notify_download_done(new_count)
        sys.exit(0)

    # --transcript: DB'deki tüm PENDING ID'ler için batch transcript
    if args.transcript:
        s_ids, f_ids = run_batch_transcript()
        notify_transcript_done(s_ids, f_ids)
        sys.exit(0)

    # --analysis-long: DB'deki tüm TRANSCRIPTED ID'ler için YouTube başlığı/açıklaması
    if args.analysis_long:
        s_ids, f_ids = run_batch_long_analysis()
        notify_analysis_done(s_ids, f_ids)
        sys.exit(0)

    # --clip: DB'deki tüm LONG_ANALYZED ID'ler için analiz+render (3 short/ID)
    if args.clip:
        s_ids, f_ids, produced_total = run_batch_clip()
        notify_clip_done(s_ids, f_ids, produced_total)
        sys.exit(0)

    # --schedule: READY videoları için günlük yayın planı
    if args.schedule:
        did_something = run_schedule()
        if did_something:
            notify_schedule_done()
        sys.exit(0)

    # --upload: rolling window ile yüklenecek videoları YouTube'a yükle
    if args.upload:
        uploader_path = os.path.join(SCRIPT_DIR, "tools", "youtube_uploader.py")
        cmd = [sys.executable, uploader_path]
        if args.dryrun or args.dry_run:
            cmd.append("--dryrun")
        result = subprocess.run(cmd)
        sys.exit(result.returncode)

    # video_path zorunlu (--download ve --transcript yoksa)
    if not args.video_path:
        print("Error: video_path gerekli. Kullanım: python pipeline.py <ID|path> [count]")
        print("       Batch indirme:    python pipeline.py --download")
        print("       Batch transcript: python pipeline.py --transcript")
        print("       Batch başlık:     python pipeline.py --analysis-long")
        print("       Batch short üret: python pipeline.py --clip")
        print("       Yayın planla:     python pipeline.py --schedule")
        print("       YouTube yükle:    python pipeline.py --upload")
        sys.exit(1)

    # Resolve bare ID → full path (e.g. "12345" → "data/files/12345.mp4")
    if ('/' not in args.video_path and os.sep not in args.video_path
            and not args.video_path.endswith('.mp4')):
        args.video_path = os.path.join(FILES_DIR, f"{args.video_path}.mp4")

    # Validate video file exists (skip in dry-run mode)
    if not args.dry_run and not validate_video_exists(args.video_path):
        print(f"Error: Video file not found: {args.video_path}")
        sys.exit(1)

    # Validate count
    if not validate_count(args.count):
        print(f"Error: Count must be a positive integer, got: {args.count}")
        sys.exit(1)

    # Extract video ID
    video_id = extract_video_id(args.video_path)

    # --add: video ID'yi manuel olarak DB'ye PENDING statüsüyle ekle
    if args.add:
        ts = int(time.time())
        inserted = add_media_record(video_id, ts)
        if inserted:
            print(f"[{video_id}] DB'ye eklendi → post_status = PENDING")
        else:
            print(f"[{video_id}] Zaten DB'de kayıtlı.")
        sys.exit(0)

    # --show-cutpoints: diagnostic only, no pipeline execution
    if args.show_cutpoints:
        show_cutpoints(video_id, count=args.count)
        sys.exit(0)

    # Copy video to data/files/ if not already there (skip in dry-run)
    if not args.dry_run:
        target_video_path = os.path.join(FILES_DIR, f"{video_id}.mp4")
        if os.path.abspath(args.video_path) != os.path.abspath(target_video_path):
            os.makedirs(FILES_DIR, exist_ok=True)
            if args.verbose:
                print(f"Copying video to {target_video_path}")
            shutil.copy2(args.video_path, target_video_path)

    # Run the pipeline
    run_pipeline(video_id, args)


if __name__ == '__main__':
    main()
