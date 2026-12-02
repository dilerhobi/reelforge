#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ElevenLabs Scribe v2 Transcript Generator (library module)

Functions:
    generate_elevenlabs_transcript(video_id, force=False) -> bool
"""

import json
import os
import subprocess
import warnings

warnings.filterwarnings('ignore', message='Core Pydantic V1 functionality')

from dotenv import load_dotenv
load_dotenv()

from lib.fal_client_helpers import transcribe_audio as fal_transcribe_audio

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES_DIR = os.path.join(PROJECT_DIR, "data", "files")
TEMP_DIR = os.path.join(PROJECT_DIR, "data", "temp")

AUDIO_CONFIG = {
    'sample_rate': 16000,
    'channels': 1,
    'bitrate': '32k',
    'codec': 'libmp3lame'
}


def extract_audio(video_path, audio_path, use_cached=True):
    """Extract audio from video file."""
    if use_cached and os.path.exists(audio_path):
        print(f"  [transcript] Audio cached: {os.path.basename(audio_path)}")
        return True

    print(f"  [transcript] Extracting audio: {os.path.basename(video_path)}")
    try:
        cmd = [
            'ffmpeg', '-i', video_path,
            '-ar', str(AUDIO_CONFIG['sample_rate']),
            '-ac', str(AUDIO_CONFIG['channels']),
            '-b:a', AUDIO_CONFIG['bitrate'],
            '-acodec', AUDIO_CONFIG['codec'],
            audio_path, '-y'
        ]
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode == 0 and os.path.exists(audio_path):
            file_size = os.path.getsize(audio_path) / (1024 * 1024)
            print(f"  [transcript] Audio extracted: {file_size:.1f} MB")
            return True
        else:
            print(f"  [transcript] ffmpeg error: {result.stderr}")
            return False
    except FileNotFoundError:
        print("  [transcript] ERROR: ffmpeg not found.")
        return False
    except Exception as e:
        print(f"  [transcript] Audio extraction error: {e}")
        return False


def load_keyterms():
    """Load keyterms from words.json."""
    words_json_path = os.path.join(PROJECT_DIR, "data", "asset", "words.json")
    if not os.path.exists(words_json_path):
        return []
    try:
        with open(words_json_path, 'r', encoding='utf-8') as f:
            words_data = json.load(f)
        keyterms = []
        for category, items in words_data.items():
            if isinstance(items, list):
                keyterms.extend(items)
            elif isinstance(items, dict):
                keyterms.extend(items.values())
        keyterms = [k.strip() for k in keyterms if k and len(k.strip()) <= 50]
        if len(keyterms) > 100:
            keyterms = keyterms[:100]
        if keyterms:
            print(f"  [transcript] {len(keyterms)} keyterms loaded")
        return keyterms
    except Exception as e:
        print(f"  [transcript] words.json load error: {e}")
        return []


def transcribe_with_elevenlabs(audio_path):
    """Transcribe audio using fal.ai (fal-ai/elevenlabs/speech-to-text/scribe-v2)."""
    print("  [transcript] Starting fal.ai Scribe v2...")
    keyterms = load_keyterms()
    result = fal_transcribe_audio(audio_path, language_code="tur", keyterms=keyterms)
    if result is None:
        print("  [transcript] Transcription error.")
        return None

    print("  [transcript] Transcription complete.")
    return result


def format_timestamp(seconds):
    """Convert seconds to mm:ss format."""
    minutes = int(seconds // 60)
    secs = int(seconds % 60)
    return f"{minutes:02d}:{secs:02d}"


def elevenlabs_to_segments(transcript_data):
    """Convert ElevenLabs word-level timestamps to segments (~3s each)."""
    segments = []
    words_data = transcript_data.get('raw_response', {}).get('words', [])
    if not words_data:
        full_text = transcript_data.get('text', '')
        if full_text:
            segments.append({'start': 0, 'text': full_text})
        return segments

    SEGMENT_DURATION = 3
    current_segment_words = []
    segment_start = 0
    segment_end_time = SEGMENT_DURATION

    for word_obj in words_data:
        if word_obj.get('type') != 'word':
            continue
        word = word_obj.get('text', '').strip()
        start = word_obj.get('start', 0)
        if not word:
            continue
        if not current_segment_words:
            segment_start = start
            segment_end_time = start + SEGMENT_DURATION
        current_segment_words.append(word)
        if start >= segment_end_time and len(current_segment_words) >= 3:
            segments.append({'start': segment_start, 'text': ' '.join(current_segment_words)})
            current_segment_words = []

    if current_segment_words:
        segments.append({'start': segment_start, 'text': ' '.join(current_segment_words)})

    return segments


def save_transcript_txt(transcript_data, output_path):
    """Save transcript in mm:ss: text format."""
    try:
        segments = elevenlabs_to_segments(transcript_data)
        with open(output_path, 'w', encoding='utf-8') as f:
            for segment in segments:
                timestamp = format_timestamp(segment['start'])
                text = segment['text'].strip()
                if text:
                    f.write(f"{timestamp}: {text}\n")
        print(f"  [transcript] Saved: {os.path.basename(output_path)}")
        return True
    except Exception as e:
        print(f"  [transcript] Save error: {e}")
        import traceback
        traceback.print_exc()
        return False


def save_transcript_json(transcript_data, output_path):
    """Save raw API response as JSON."""
    try:
        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(transcript_data, f, indent=2, ensure_ascii=False)
        print(f"  [transcript] JSON saved: {os.path.basename(output_path)}")
        return True
    except Exception as e:
        print(f"  [transcript] JSON save error: {e}")
        return False


def cleanup_temp_files(audio_path):
    """Delete temporary audio file."""
    try:
        if os.path.exists(audio_path):
            os.remove(audio_path)
    except Exception:
        pass


def generate_elevenlabs_transcript(video_id, force=False):
    """
    Generate ElevenLabs transcript for a video.

    Args:
        video_id: Video ID (filename without extension)
        force: Re-generate even if output exists

    Returns:
        bool: True on success
    """
    video_path = os.path.join(FILES_DIR, f"{video_id}.mp4")
    audio_path = os.path.join(TEMP_DIR, f"{video_id}.mp3")
    txt_output = os.path.join(TEMP_DIR, f"{video_id}_ozet_elevenlabs.txt")
    json_output = os.path.join(TEMP_DIR, f"{video_id}_transcript_elevenlabs.json")

    if not os.path.exists(video_path):
        print(f"  [transcript] ERROR: Video not found: {video_path}")
        return False

    os.makedirs(TEMP_DIR, exist_ok=True)

    if not force and os.path.exists(txt_output):
        print(f"  [transcript] Already exists: {os.path.basename(txt_output)}")
        return True

    if not extract_audio(video_path, audio_path, use_cached=not force):
        return False

    transcript_data = transcribe_with_elevenlabs(audio_path)
    if not transcript_data:
        cleanup_temp_files(audio_path)
        return False

    save_transcript_json(transcript_data, json_output)

    if not save_transcript_txt(transcript_data, txt_output):
        cleanup_temp_files(audio_path)
        return False

    cleanup_temp_files(audio_path)
    return True
