import sqlite3
import subprocess
import requests
import os
import datetime
import sys
from dotenv import load_dotenv
import re
import time

# --- AYARLAR ---
load_dotenv()

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(SCRIPT_DIR)          # tools/ → proje kökü
FILES_DIR   = os.path.join(PROJECT_DIR, "data", "files")
TEMP_DIR    = os.path.join(PROJECT_DIR, "data", "temp")
DB_PATH     = os.path.join(PROJECT_DIR, "data", "media_schedule.db")

ACCESS_TOKEN  = os.getenv("ACCESS_TOKEN")
USER_ID       = os.getenv("USER_ID")
API_VERSION   = os.getenv("API_VERSION", "v22.0")
START_DATE_STR = os.getenv("START_DATE_STR")       # opsiyonel; yoksa son LOOKBACK_DAYS gün

# "Bugünün başı" yerine geriye dönük sabit pencere: cron 17:40'ta çalıştığı için
# o saatten sonra atılan bir video, ertesi günün penceresi "bugünün başı"ndan
# başladığında bir daha hiç görünmüyordu (kalıcı kayıp). media_id PRIMARY KEY
# olduğu için aynı videoyu birden fazla gün görmek zararsız (DB'de zaten
# varsa atlanıyor), bu yüzden pencereyi genişletmek güvenli.
LOOKBACK_DAYS = 10

BASE_URL = f"https://graph.instagram.com/{API_VERSION}/"

# --- DB FONKSİYONLARI ---

def initialize_db():
    """Veritabanı ve tabloyu oluşturur (yoksa)."""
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
    conn.commit()
    conn.close()


def media_exists(media_id):
    """Video DB'de kayıtlıysa True (dosya diskte olmasa bile — runner stateless)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute("SELECT 1 FROM media_items WHERE media_id = ?", (media_id,)).fetchone() is not None
    finally:
        conn.close()


def insert_media_record(media_id, download_timestamp):
    """İndirilen videonun kaydını DB'ye ekler; kayıt varsa False döner."""
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO media_items (media_id, download_timestamp) VALUES (?, ?)",
            (media_id, download_timestamp)
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False   # zaten var
    finally:
        conn.close()


# --- YARDIMCI FONKSİYONLAR ---

def calculate_start_timestamp(date_string):
    """Tarih dizgisini Unix zaman damgasına çevirir; yoksa son LOOKBACK_DAYS gün."""
    if date_string and date_string.strip():
        try:
            dt = datetime.datetime.strptime(date_string.strip(), "%Y-%m-%d %H:%M:%S")
            return int(dt.timestamp())
        except ValueError:
            print(f"UYARI: START_DATE_STR formatı hatalı (%Y-%m-%d %H:%M:%S). Son {LOOKBACK_DAYS} günden itibaren başlatılıyor.")
    cutoff = datetime.datetime.now() - datetime.timedelta(days=LOOKBACK_DAYS)
    return int(cutoff.timestamp())


def clean_caption(caption):
    """Ham caption metnini tek satıra çeker."""
    if not caption:
        return ""
    cleaned = caption.replace('\n', ' ').replace('\r', ' ')
    return re.sub(r' +', ' ', cleaned).strip()


def get_video_duration(video_path):
    """ffprobe ile video süresini saniye cinsinden döner; hata varsa None."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                video_path
            ],
            capture_output=True, text=True, timeout=30
        )
        return float(result.stdout.strip())
    except Exception:
        return None


def download_file(url, dest_path):
    """URL'den dosya indirir. Dosya zaten varsa atlar."""
    if os.path.exists(dest_path):
        print(f"  Zaten mevcut: {os.path.basename(dest_path)}")
        return True
    try:
        print(f"  İndiriliyor: {os.path.basename(dest_path)} ...")
        with requests.get(url, stream=True, timeout=60) as r:
            r.raise_for_status()
            with open(dest_path, 'wb') as f:
                for chunk in r.iter_content(chunk_size=8192):
                    f.write(chunk)
        return True
    except Exception as e:
        print(f"  HATA: {os.path.basename(dest_path)} indirilemedi → {e}")
        return False


# --- API ---

def get_media_list_from_api():
    """START_DATE_STR sonrasındaki tüm medyayı çeker (sadece VIDEO filtreleme akışta yapılır)."""
    start_timestamp = calculate_start_timestamp(START_DATE_STR)
    fields = "id,media_type,media_url,caption,timestamp,thumbnail_url"
    endpoint = (
        f"{BASE_URL}{USER_ID}/media?"
        f"fields={fields}&access_token={ACCESS_TOKEN}&since={start_timestamp}"
    )
    all_media = []
    while endpoint:
        try:
            response = requests.get(endpoint, timeout=30).json()
        except requests.exceptions.RequestException as e:
            print(f"HATA: API bağlantı hatası → {type(e).__name__}")  # e URL (access_token) içerir, basılmaz
            break
        if 'error' in response:
            print(f"API hatası: {response['error']['message']}")
            break
        if 'data' in response:
            all_media.extend(response['data'])
        endpoint = response.get('paging', {}).get('next')
    return all_media


# --- ANA İNDİRME AKIŞI ---

def download_content(media_item):
    """
    Tek bir medya öğesini işler.
    Kural:
      - Sadece VIDEO tipi işlenir.
      - Süre < 180s olsa bile normal bir video gibi işlenir — pipeline.py clip
        aşamasında bu videolar için short üretimi denenmez (zaten shorts boyutunda),
        doğrudan "ana video" olarak transcript alıp YouTube'a Long yüklenir.
      - thumbnail → FILES_DIR, caption → TEMP_DIR, DB kaydı.
    """
    media_id   = media_item['id']
    media_type = media_item['media_type']
    media_url  = media_item.get('media_url')

    if media_type != "VIDEO" or not media_url:
        return False

    if media_exists(media_id):
        return False   # LOOKBACK_DAYS penceresi aynı videoyu tekrar listeler; indirme/işleme yok

    print(f"\n[{media_id}] İşleniyor...")

    # 1. Video → data/files/
    video_path = os.path.join(FILES_DIR, f"{media_id}.mp4")
    if not download_file(media_url, video_path):
        return False

    # 2. Süre kontrolü
    duration = get_video_duration(video_path)
    if duration is None:
        print(f"[{media_id}] ATLANDI: Süre okunamadı.")
        return False

    # 3. Thumbnail → data/files/
    thumbnail_url = media_item.get('thumbnail_url')
    if thumbnail_url:
        tn_path = os.path.join(FILES_DIR, f"{media_id}_tn.jpg")
        download_file(thumbnail_url, tn_path)

    # 4. Caption → data/temp/
    caption = media_item.get('caption', '')
    if caption:
        caption_path = os.path.join(TEMP_DIR, f"{media_id}_caption.txt")
        if not os.path.exists(caption_path):
            with open(caption_path, 'w', encoding='utf-8') as f:
                f.write(clean_caption(caption))
            print(f"  Caption kaydedildi → {os.path.basename(caption_path)}")

    # 5. DB kaydı
    dt = datetime.datetime.fromisoformat(media_item['timestamp'].replace('Z', '+00:00'))
    insert_media_record(media_id, int(dt.timestamp()))
    print(f"[{media_id}] BAŞARILI — {duration:.1f}s, DB'ye kaydedildi.")
    return True


def run_download():
    """Pipeline veya doğrudan çağrı için ana indirme akışı."""
    if not all([ACCESS_TOKEN, USER_ID]):
        print("HATA: .env dosyasında ACCESS_TOKEN veya USER_ID eksik.")
        sys.exit(1)

    os.makedirs(FILES_DIR, exist_ok=True)
    os.makedirs(TEMP_DIR, exist_ok=True)
    initialize_db()

    print("Instagram API'den medya listesi çekiliyor...")
    media_list = get_media_list_from_api()
    video_items = [m for m in media_list if m.get('media_type') == 'VIDEO']
    print(f"Toplam {len(media_list)} gönderi bulundu, {len(video_items)} video.")

    success_count = 0
    for item in video_items:
        if download_content(item):
            success_count += 1
        time.sleep(0.5)

    if success_count > 0:
        print("\nİndirme tamamlandı.")
    else:
        print("\nYeni içerik bulunamadı.")
    
    return success_count


if __name__ == "__main__":
    run_download()
