#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YouTube Uploader — slot'lu yükleme (publishAt)

Günlük run'da post_slot'u atanmış tüm READY videolar yüklenir. Slot gelecekteyse
video private yüklenir ve YouTube slot saatinde kendisi yayınlar (publishAt);
slot geçmişteyse hemen public yüklenir. YT_PRIVACY env'i verilirse (ör. test için
"private") zamanlama yapılmaz, video o gizlilikte kalır.

Dry-run mode: shows all READY videos with a post_slot set, no upload performed.

Usage:
    python youtube_uploader.py           # tüm READY+slot'lu videoları yükle
    python youtube_uploader.py --dryrun  # preview all scheduled uploads
"""

import os
import sys
import re
import sqlite3
import datetime
import time
import argparse

from dotenv import load_dotenv
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError

load_dotenv()

# lib is one level up from tools/
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lib.telegram_notifier import (
    notify_upload_success, notify_upload_failed,
    notify_metadata_missing, notify_file_missing, notify_upload_critical,
)

# --- PATHS ---

SCRIPT_DIR          = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR         = os.path.dirname(SCRIPT_DIR)
FILES_DIR           = os.path.join(PROJECT_DIR, "data", "files")
TEMP_DIR            = os.path.join(PROJECT_DIR, "data", "temp")
DB_PATH             = os.path.join(PROJECT_DIR, "data", "media_schedule.db")
TOKEN_FILE          = os.path.join(PROJECT_DIR, ".token.json")
CLIENT_SECRETS_FILE = os.path.join(PROJECT_DIR, ".client_secrets.json")

# --- YOUTUBE SETTINGS ---

SCOPES = ['https://www.googleapis.com/auth/youtube']

LONG_FORM_PLAYLIST_ID = os.getenv("YT_LONG_PLAYLIST_ID", "PLjnUtwy2WcGvXMMPxHtnRwRFwMi3vR37W")
SHORTS_PLAYLIST_ID    = os.getenv("YT_SHORTS_PLAYLIST_ID", "PLjnUtwy2WcGvJHTXuI0fJtIDbDmvXjWxz")

PUBLISH_LEAD_MINUTES = 2        # slot bundan yakınsa/geçmişse publishAt kullanılmaz, hemen yayınlanır

# Geçici (network vb.) yükleme hatalarında retry/erteleme davranışı
MAX_UPLOAD_RETRY_ATTEMPTS = 2   # aynı çalıştırmada deneme sayısı
UPLOAD_RETRY_DELAY_SECONDS = 10 # denemeler arası bekleme
MAX_SLOT_PUSHES = 3             # günlük toplam "bir sonraki slota it" hakkı
SLOT_PUSH_MINUTES = 15          # her itişte kaç dakika ileri atılsın

# ---------------------------------------------------------------------------
# HELPERS
# ---------------------------------------------------------------------------

def is_shorts_video(media_id: str) -> bool:
    """True if the media_id belongs to a Shorts clip (contains _sh{n})."""
    return bool(re.search(r'_sh\d+$', media_id))


def skip_playlist(media_id: str) -> bool:
    """
    True for _c (companion long videos) and _c_sh* (their shorts).
    These are special carry-over videos that should not be added to playlists.
    """
    return bool(re.search(r'(_c$|_c_sh\d+$)', media_id))


def get_parent_id(media_id: str) -> str:
    """For a shorts clip ID, strip _sh{n} to get the parent long video ID."""
    m = re.match(r'^(.+?)_sh\d+$', media_id)
    return m.group(1) if m else media_id


# ---------------------------------------------------------------------------
# DATABASE
# ---------------------------------------------------------------------------

def get_videos_to_upload():
    """Returns list of (media_id, post_slot, notification, viral_score) for all READY rows with a post_slot."""
    conn = sqlite3.connect(DB_PATH)
    cur  = conn.cursor()
    cur.execute("""
        SELECT media_id, post_slot, notification, viral_score
        FROM media_items
        WHERE post_status = 'READY'
          AND post_slot IS NOT NULL
        ORDER BY post_slot ASC
    """)
    rows = cur.fetchall()
    conn.close()
    return rows


def publish_at_utc(post_slot: str):
    """post_slot (yerel saat, "%Y-%m-%d %H:%M") → YouTube publishAt (UTC ISO). Slot yakın/geçmişse None."""
    slot = datetime.datetime.strptime(post_slot, "%Y-%m-%d %H:%M")
    if slot <= datetime.datetime.now() + datetime.timedelta(minutes=PUBLISH_LEAD_MINUTES):
        return None
    return slot.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def update_post_status(media_id: str, status: str):
    """Update post_status for a media_id."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE media_items SET post_status = ? WHERE media_id = ?", (status, media_id))
    conn.commit()
    conn.close()


def migrate_db_upload_retry():
    """DB'de upload_retry_count kolonu yoksa ekler (geçici hata erteleme sayacı için)."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(media_items)")
    columns = {row[1] for row in cur.fetchall()}
    if 'upload_retry_count' not in columns:
        cur.execute("ALTER TABLE media_items ADD COLUMN upload_retry_count INTEGER DEFAULT 0")
        conn.commit()
        print("[uploader] DB migration: 'upload_retry_count' kolonu eklendi.")
    conn.close()


def push_to_next_slot(media_id: str, minutes: int = SLOT_PUSH_MINUTES):
    """
    post_slot'u `minutes` ileri alır, upload_retry_count'u 1 artırır.
    Statüye dokunmaz (READY kalır, bir sonraki rolling-window tick'i tekrar dener).

    Returns:
        int:  Güncel upload_retry_count
        None: Kayıt bulunamadı / post_slot boş (ertelenemedi)
    """
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT post_slot, upload_retry_count FROM media_items WHERE media_id = ?", (media_id,))
    row = cur.fetchone()
    if not row or not row[0]:
        conn.close()
        return None

    post_slot_str, retry_count = row
    retry_count = (retry_count or 0) + 1
    new_slot = datetime.datetime.strptime(post_slot_str, "%Y-%m-%d %H:%M") + datetime.timedelta(minutes=minutes)
    new_slot_str = new_slot.strftime("%Y-%m-%d %H:%M")

    cur.execute(
        "UPDATE media_items SET post_slot = ?, upload_retry_count = ? WHERE media_id = ?",
        (new_slot_str, retry_count, media_id)
    )
    conn.commit()
    conn.close()
    return retry_count


# ---------------------------------------------------------------------------
# METADATA
# ---------------------------------------------------------------------------

def read_metadata(media_id: str):
    """
    Reads title, description, and tags from data/temp/.

    File formats:
      Long video:  {media_id}_title.txt
                   "Başlık: <title>\n\nAçıklama:\n<description>"

      Shorts clip: {media_id}_metadata.txt
                   "Title:\n<title>\n\nDescription:\n<description>\n\nTags:\n<tags>"

    Returns:
        (title, description, tags_list)  — any field may be empty string on parse failure
    """
    if is_shorts_video(media_id):
        path = os.path.join(TEMP_DIR, f"{media_id}_metadata.txt")
        if not os.path.exists(path):
            return "", "", []
        with open(path, 'r', encoding='utf-8') as f:
            content = f.read()

        title_m = re.search(r'^Title:\s*\n(.+?)(?:\n\n|\Z)', content, re.MULTILINE | re.DOTALL)
        desc_m  = re.search(r'^Description:\s*\n(.+?)(?:\nTags:|\Z)', content, re.MULTILINE | re.DOTALL)
        tags_m  = re.search(r'^Tags:\s*\n(.+)', content, re.MULTILINE | re.DOTALL)

        title       = title_m.group(1).strip() if title_m else ""
        description = desc_m.group(1).strip()  if desc_m  else ""
        tags_raw    = tags_m.group(1).strip()   if tags_m  else ""
        tags_list   = [t.lstrip('#').strip() for t in re.split(r'\s+', tags_raw) if t.startswith('#')]

    else:
        path = os.path.join(TEMP_DIR, f"{media_id}_title.txt")
        if not os.path.exists(path):
            return "", "", []
        with open(path, 'r', encoding='utf-8') as f:
            content = f.read()

        title_m = re.search(r'^Başlık:\s*(.+)$', content, re.MULTILINE)
        desc_m  = re.search(r'^Açıklama:\s*\n(.+)', content, re.MULTILINE | re.DOTALL)

        title       = title_m.group(1).strip() if title_m else ""
        description = desc_m.group(1).strip()  if desc_m  else ""
        # Extract hashtags from description for YouTube tags
        tags_list   = [t.lstrip('#').strip() for t in re.findall(r'#\w+', description)]

    return title, description, tags_list


# ---------------------------------------------------------------------------
# AUTHENTICATION
# ---------------------------------------------------------------------------

def get_authenticated_service():
    """OAuth 2.0 flow; refreshes expired token automatically."""
    credentials = None

    if os.path.exists(TOKEN_FILE):
        credentials = Credentials.from_authorized_user_file(TOKEN_FILE, SCOPES)

    if not credentials or not credentials.valid:
        if credentials and credentials.expired and credentials.refresh_token:
            print("  Token yenileniyor...")
            credentials.refresh(Request())
        else:
            print("\n--- Yeni Yetkilendirme Gerekli ---")
            if not os.path.exists(CLIENT_SECRETS_FILE):
                print(f"HATA: {CLIENT_SECRETS_FILE} bulunamadı.")
                sys.exit(1)
            if not sys.stdin.isatty():
                print("HATA: Token geçersiz/yok ve etkileşimli oturum yok (CI). Yeniden yetkilendir.")
                sys.exit(1)
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRETS_FILE, SCOPES)
            flow.redirect_uri = "http://localhost:8080"
            auth_url, _ = flow.authorization_url(prompt='consent')
            print(f"Tarayıcınızda açın:\n{auth_url}\n")
            code = input("'code=' değerini yapıştırın: ").strip()
            flow.fetch_token(code=code)
            credentials = flow.credentials

        with open(TOKEN_FILE, 'w') as f:
            f.write(credentials.to_json())

    return build('youtube', 'v3', credentials=credentials)


# ---------------------------------------------------------------------------
# UPLOAD
# ---------------------------------------------------------------------------

def upload_video(youtube, media_id: str, title: str, description: str,
                 tags: list, notify_subscribers: bool, post_slot: str):
    """
    Upload video to YouTube, set thumbnail, add to playlist.

    Returns YouTube video ID on success, None on failure.
    """
    video_path = os.path.join(FILES_DIR, f"{media_id}.mp4")
    if not os.path.exists(video_path):
        print(f"  [ERROR] Video bulunamadı: {video_path}")
        update_post_status(media_id, 'FILE_MISSING')
        notify_file_missing(media_id)
        return None, None

    is_short  = is_shorts_video(media_id)
    parent_id = get_parent_id(media_id)
    thumbnail_path = os.path.join(FILES_DIR, f"{parent_id}_tn.jpg")

    # --- 1. Upload ---
    print(f"  Yükleniyor: {media_id} ({'Shorts' if is_short else 'Long'})...")

    publish_at = publish_at_utc(post_slot)
    forced_privacy = os.getenv('YT_PRIVACY')
    if forced_privacy:
        publish_at, privacy = None, forced_privacy
    else:
        privacy = 'private' if publish_at else 'public'
    status = {'privacyStatus': privacy, 'selfDeclaredMadeForKids': False}
    if publish_at:
        status['publishAt'] = publish_at
        print(f"  Zamanlandı: {post_slot} (publishAt={publish_at})")

    body = {
        'snippet': {
            'title':       title[:100],
            'description': description,
            'tags':        tags[:500],   # YouTube limit
            'categoryId':  '26',         # Howto & Style
        },
        'status': status,
    }

    media_upload = MediaFileUpload(video_path, chunksize=-1, resumable=True)

    yt_id = None
    last_exc = None
    for attempt in range(1, MAX_UPLOAD_RETRY_ATTEMPTS + 1):
        try:
            insert_req = youtube.videos().insert(
                part='snippet,status',
                body=body,
                media_body=media_upload,
                notifySubscribers=notify_subscribers
            )
            response = insert_req.execute()
            yt_id    = response['id']
            break
        except HttpError as e:
            # YouTube API'nin kendisi reddetti (quota, geçersiz istek vb.) — retry etmenin anlamı yok
            print(f"  [ERROR] YouTube API yükleme hatası: {e}")
            update_post_status(media_id, 'UPLOAD_FAILED')
            notify_upload_failed(media_id, e)
            return None, None
        except Exception as e:
            # Muhtemelen geçici (ağ, SSL, timeout vb.) hata — kısa aralıkla tekrar dene
            last_exc = e
            print(f"  [WARN] Yükleme denemesi {attempt}/{MAX_UPLOAD_RETRY_ATTEMPTS} başarısız: {e}")
            if attempt < MAX_UPLOAD_RETRY_ATTEMPTS:
                time.sleep(UPLOAD_RETRY_DELAY_SECONDS)

    if yt_id is None:
        # Aynı çalıştırmadaki retry'lar da tükendi — bir sonraki rolling-window slotuna ertele
        retry_count = push_to_next_slot(media_id)
        if retry_count is not None and retry_count < MAX_SLOT_PUSHES:
            print(f"  [uploader] Geçici hata, bir sonraki slota ertelendi "
                  f"({retry_count}/{MAX_SLOT_PUSHES}): {last_exc}")
        else:
            print(f"  [uploader] Erteleme hakkı tükendi, pes ediliyor: {last_exc}")
            update_post_status(media_id, 'ERROR')
            notify_upload_critical(media_id, last_exc)
        return None, None

    print(f"  ✅ Yüklendi → https://youtu.be/{yt_id}")

    # --- 2. Thumbnail (long videos only) ---
    if not is_short:
        if os.path.exists(thumbnail_path):
            try:
                youtube.thumbnails().set(
                    videoId=yt_id,
                    media_body=MediaFileUpload(thumbnail_path, chunksize=-1, resumable=True)
                ).execute()
                print(f"  ✅ Thumbnail yüklendi.")
            except HttpError as e:
                print(f"  ⚠️  Thumbnail hatası: {e}")
        else:
            print(f"  ⚠️  Thumbnail bulunamadı: {os.path.basename(thumbnail_path)}")

    # --- 3. Playlist ---
    if skip_playlist(media_id):
        print(f"  ℹ️  Playlist atlandı (companion/carry-over video).")
    else:
        playlist_id    = SHORTS_PLAYLIST_ID if is_short else LONG_FORM_PLAYLIST_ID
        playlist_label = 'Shorts' if is_short else 'Long-form'
        try:
            youtube.playlistItems().insert(
                part="snippet",
                body={
                    'snippet': {
                        'playlistId': playlist_id,
                        'resourceId': {'kind': 'youtube#video', 'videoId': yt_id}
                    }
                }
            ).execute()
            print(f"  ✅ Playlist'e eklendi: {playlist_label}")
        except HttpError as e:
            print(f"  ⚠️  Playlist ekleme hatası ({playlist_label}): {e}")

    # --- 4. Save YouTube URL for long videos ---
    if not is_short:
        yt_url_path = os.path.join(TEMP_DIR, f"{media_id}_yturl.txt")
        try:
            with open(yt_url_path, 'w', encoding='utf-8') as f:
                f.write(f"https://www.youtube.com/watch?v={yt_id}")
        except Exception:
            pass

    return yt_id, publish_at


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description='YouTube uploader (publishAt scheduling) with Telegram notifications.'
    )
    parser.add_argument('--dryrun', action='store_true',
                        help='Preview all scheduled uploads without uploading')
    args = parser.parse_args()

    migrate_db_upload_retry()
    rows = get_videos_to_upload()

    # --- DRY-RUN MODE ---
    if args.dryrun:
        if not rows:
            print("Yüklenmeye hazır (READY + post_slot set) video bulunamadı.")
            return

        print(f"\n{'='*60}")
        print(f"DRYRUN — {len(rows)} video yüklenecek")
        print(f"{'='*60}\n")

        for media_id, post_slot, notification, viral_score in rows:
            title, description, tags = read_metadata(media_id)
            is_short = is_shorts_video(media_id)

            if skip_playlist(media_id):
                playlist_label = "SKIP (companion video)"
            else:
                playlist_label = "Shorts" if is_short else "Long-form"

            meta_file = f"{media_id}_metadata.txt" if is_short else f"{media_id}_title.txt"

            print(f"  {media_id}")
            print(f"    Slot:        {post_slot}")
            print(f"    Tür:         {'Shorts' if is_short else 'Long-form'}")
            if is_short and viral_score is not None:
                print(f"    Viral skor:  {viral_score:.1f}")
            print(f"    Başlık:      {title or '[metadata eksik!]'}")
            print(f"    Meta:        {meta_file}")
            print(f"    Playlist:    {playlist_label}")
            print(f"    Notify sub:  {bool(notification)}")
            if not is_short:
                print(f"    Thumbnail:   {get_parent_id(media_id)}_tn.jpg")
            print()

        return

    # --- NORMAL UPLOAD MODE ---
    if not rows:
        print("Yüklenecek video yok.")
        return

    print(f"\n{len(rows)} video yüklenecek.\n")

    youtube = get_authenticated_service()

    for media_id, post_slot, notification, viral_score in rows:
        print(f"\n{'='*50}")
        print(f"[{media_id}]  slot={post_slot}")
        print(f"{'='*50}")

        # Metadata
        title, description, tags = read_metadata(media_id)
        if not title:
            msg = f"Metadata bulunamadı: {media_id}"
            print(f"  [ERROR] {msg}")
            update_post_status(media_id, 'ANALYSIS_FAILED')
            notify_metadata_missing(media_id)
            continue

        notify_subscribers = bool(notification)

        # Upload
        try:
            yt_id, publish_at = upload_video(youtube, media_id, title, description, tags, notify_subscribers, post_slot)
        except Exception as e:
            print(f"  [CRITICAL] Beklenmeyen hata: {e}")
            update_post_status(media_id, 'ERROR')
            notify_upload_critical(media_id, e)
            continue

        # Update DB and notify
        if yt_id:
            update_post_status(media_id, 'PUBLISHED')
            print(f"  DB: {media_id} → PUBLISHED")
            notify_upload_success(title, yt_id, post_slot if publish_at else None)

    print(f"\n{'='*50}")
    print("Tamamlandı.")


if __name__ == "__main__":
    main()
