#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Telegram notification library.

Import usage:
    from lib.telegram_notifier import notify_download_done, ...

CLI usage (from run_daily.sh):
    python lib/telegram_notifier.py step_failed "clip" "error message"
"""

import os
import sys
import datetime

import requests
from dotenv import load_dotenv

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID")


# ---------------------------------------------------------------------------
# BASE
# ---------------------------------------------------------------------------

def send_telegram(message: str):
    """Send a Telegram message. Silently skips if credentials not configured."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"},
            timeout=10
        )
    except Exception as e:
        print(f"  [telegram] Gönderme hatası: {type(e).__name__}")  # e URL (bot token) içerir, basılmaz


# ---------------------------------------------------------------------------
# PIPELINE (run_daily.sh)
# ---------------------------------------------------------------------------

def notify_step_failed(step_name: str, error: str = ""):
    msg = f"❌ <b>Pipeline Adımı Başarısız</b>\nAdım: <b>{step_name}</b>"
    if error:
        msg += f"\n<code>{str(error)[:300]}</code>"
    send_telegram(msg)


# ---------------------------------------------------------------------------
# BATCH STEPS (pipeline.py)
# ---------------------------------------------------------------------------

def notify_download_done(count: int):
    now = datetime.datetime.now().strftime("%H:%M")
    send_telegram(f"📥 <b>İndirme Tamamlandı</b>\n{count} yeni video DB'ye kaydedildi — {now}")


def notify_transcript_done(success_ids: list, fail_ids: list):
    if not success_ids and not fail_ids:
        return
    msg = "📝 <b>Transcript Tamamlandı</b>\n"
    if success_ids:
        msg += f"✅ {len(success_ids)} başarılı: <code>{', '.join(success_ids)}</code>\n"
    if fail_ids:
        msg += f"❌ {len(fail_ids)} başarısız: <code>{', '.join(fail_ids)}</code>"
    send_telegram(msg)


def notify_analysis_done(success_ids: list, fail_ids: list):
    if not success_ids and not fail_ids:
        return
    msg = "📊 <b>Analiz Tamamlandı</b>\n"
    if success_ids:
        msg += f"✅ {len(success_ids)} başarılı: <code>{', '.join(success_ids)}</code>\n"
    if fail_ids:
        msg += f"❌ {len(fail_ids)} başarısız: <code>{', '.join(fail_ids)}</code>"
    send_telegram(msg)


def notify_clip_start(total_count: int):
    send_telegram(f"🎬 <b>Clip İşlemi Başladı</b>\n{total_count} video işlenecek.")


def notify_analysis_no_candidates(media_id: str):
    send_telegram(
        f"🛑 <b>Klip Analizi Durduruldu</b>\n<code>{media_id}</code>\n"
        f"AI, tekrar denemeye rağmen 60-90s kriterine uyan geçerli klip bulamadı."
    )


def notify_analysis_details(media_id: str, candidates: list):
    """
    Analiz sonrası adayları bildirir.
    candidates: [{'title': ..., 'viral_score': ...}, ...]
    """
    msg = f"🔍 <b>Adaylar Belirlendi: {media_id}</b>\n\n"
    for i, c in enumerate(candidates, 1):
        title = c.get('title', 'Başlıksız')
        score = c.get('viral_score', 0)
        msg += f"<b>{i}. {title}</b>\n🔥 Skor: <code>{score}</code>\n\n"
    send_telegram(msg)


def notify_clip_done(success_ids: list, fail_ids: list, total_shorts: int = 0):
    if not success_ids and not fail_ids:
        return
    msg = f"✂️ <b>Clip Tamamlandı</b>\n"
    if success_ids:
        msg += f"✅ {len(success_ids)} video → {total_shorts} short üretildi\nIDs: <code>{', '.join(success_ids)}</code>\n"
    if fail_ids:
        msg += f"❌ {len(fail_ids)} başarısız: <code>{', '.join(fail_ids)}</code>"
    send_telegram(msg)


def notify_schedule_done():
    now = datetime.datetime.now().strftime("%H:%M")
    send_telegram(f"📅 <b>Yayın Planı Oluşturuldu</b>\n{now}")


# ---------------------------------------------------------------------------
# UPLOADER (youtube_uploader.py)
# ---------------------------------------------------------------------------

def notify_upload_success(title: str, yt_id: str, scheduled_slot: str = None):
    when = f"\n⏰ Yayın zamanı: {scheduled_slot}" if scheduled_slot else ""
    send_telegram(
        f"✅ <b>Video Yüklendi</b>\n"
        f"<b>{title}</b>\n"
        f"https://youtu.be/{yt_id}{when}"
    )


def notify_upload_failed(media_id: str, error):
    send_telegram(f"❌ <b>Yükleme Başarısız</b>\n<code>{media_id}</code>\n{error}")


def notify_metadata_missing(media_id: str):
    send_telegram(f"❌ <b>Metadata Eksik</b>\n<code>{media_id}</code>")


def notify_file_missing(media_id: str):
    send_telegram(f"⚠️ <b>Dosya Eksik</b>\n<code>{media_id}</code>\nVideo dosyası bulunamadı, yükleme atlandı.")


def notify_upload_critical(media_id: str, error):
    send_telegram(f"❌ <b>Kritik Hata</b>\n<code>{media_id}</code>\n{error}")


# ---------------------------------------------------------------------------
# CLI (for run_daily.sh)
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Kullanım: telegram_notifier.py <tip> [args...]")
        print("  step_failed <step_name> [error_message]")
        sys.exit(1)

    cmd = sys.argv[1]

    if cmd == "step_failed":
        step = sys.argv[2] if len(sys.argv) > 2 else "?"
        err  = sys.argv[3] if len(sys.argv) > 3 else ""
        notify_step_failed(step, err)
    else:
        print(f"Bilinmeyen komut: {cmd}")
        sys.exit(1)
