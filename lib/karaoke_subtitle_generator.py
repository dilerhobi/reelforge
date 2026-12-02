#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ASS Karaoke Subtitle Generator

Generates ASS subtitle files with inline color tags for karaoke-style highlighting.
Uses ElevenLabs word-level timestamps to create phrase-based subtitles where the
currently spoken word appears in yellow while other words remain white.

Key features:
- Word-level timestamp loading from ElevenLabs JSON
- Phrase grouping (3-6 words with temporal proximity)
- ASS Dialogue line generation with inline color tags
- Clip-relative timing conversion
- FFmpeg-compatible ASS format output
"""

import json
import os
from typing import List, Dict, Optional


# Project paths
_LIB_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(_LIB_DIR)
TIKTOK_SANS_DIR = os.path.join(PROJECT_DIR, "fonts", "TikTok_Sans", "static")

# ASS color codes (BGR format) - must include curly braces for ASS format
COLOR_YELLOW = r'{\c&H00E5FF&}'  # Active word highlight (yellow #FFE500 in BGR)
COLOR_WHITE = r'{\c&HFFFFFF&}'   # Neutral words (white)


def load_words_from_json(json_path: str) -> List[Dict]:
    """
    Load word-level data from ElevenLabs transcript JSON.

    Filters to only include entries with type="word", excluding spacing and punctuation.

    Args:
        json_path: Path to ElevenLabs transcript JSON file

    Returns:
        List of word objects with text, start, end, type fields
    """
    if not os.path.exists(json_path):
        return []

    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        # Extract words array from raw_response
        words_data = data.get('raw_response', {}).get('words', [])

        # Filter to only "word" type entries (exclude spacing, punctuation)
        words = [w for w in words_data if w.get('type') == 'word']

        return words

    except (json.JSONDecodeError, KeyError, IOError):
        return []


def group_into_phrases(words: List[Dict], max_words: int = 3, max_gap: float = 3.0) -> List[Dict]:
    """
    Group words into phrases for subtitle display.

    Creates phrases of 3-6 words, respecting temporal proximity.
    Long pauses (>3 seconds) force phrase boundaries.

    Args:
        words: List of word objects with text, start, end fields
        max_words: Maximum words per phrase (default: 6)
        max_gap: Maximum time gap between words before starting new phrase (default: 3.0s)

    Returns:
        List of phrase objects with 'words', 'start', 'end' fields
    """
    if not words:
        return []

    phrases = []
    current_phrase_words = []
    phrase_start = 0

    for i, word in enumerate(words):
        word_start = word.get('start', 0)

        # Start new phrase if:
        # 1. First word
        # 2. Max words reached
        # 3. Long pause detected
        if not current_phrase_words:
            # Starting new phrase
            current_phrase_words = [word]
            phrase_start = word_start
        elif len(current_phrase_words) >= max_words:
            # Save current phrase and start new one
            phrase_end = current_phrase_words[-1].get('end', word_start)
            phrases.append({
                'words': current_phrase_words,
                'start': phrase_start,
                'end': phrase_end
            })
            current_phrase_words = [word]
            phrase_start = word_start
        elif i > 0:
            # Check for long pause
            prev_word = words[i - 1]
            prev_end = prev_word.get('end', 0)
            gap = word_start - prev_end

            if gap > max_gap and len(current_phrase_words) >= 3:
                # Long pause and enough words - save phrase
                phrase_end = current_phrase_words[-1].get('end', word_start)
                phrases.append({
                    'words': current_phrase_words,
                    'start': phrase_start,
                    'end': phrase_end
                })
                current_phrase_words = [word]
                phrase_start = word_start
            else:
                # Continue current phrase
                current_phrase_words.append(word)
        else:
            current_phrase_words.append(word)

    # Add remaining words as final phrase
    if current_phrase_words:
        phrase_end = current_phrase_words[-1].get('end', phrase_start + 1)
        phrases.append({
            'words': current_phrase_words,
            'start': phrase_start,
            'end': phrase_end
        })

    return phrases


def format_ass_time(seconds: float) -> str:
    """
    Convert seconds to ASS time format (H:MM:SS.CS).

    Args:
        seconds: Time in seconds (can be float)

    Returns:
        ASS time string (e.g., "0:00:05.50")
    """
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    centiseconds = int((seconds % 1) * 100)

    return f"{hours}:{minutes:02d}:{secs:02d}.{centiseconds:02d}"


def generate_dialogue_line(phrase: Dict, active_word_index: int, clip_start_sec: float) -> str:
    """
    Generate ASS Dialogue line for a phrase with one word highlighted.

    Creates inline color tags: active word in yellow, others in white.

    Args:
        phrase: Phrase object with 'words', 'start', 'end' fields
        active_word_index: Index of the currently active word (0-based)
        clip_start_sec: Clip start time for relative timing conversion

    Returns:
        ASS Dialogue line string
    """
    words = phrase['words']

    # Calculate timing for this word's active state
    # Start: when this word starts
    # End: when next word starts (or phrase ends for last word)
    active_word = words[active_word_index]
    start_time = active_word.get('start', 0) - clip_start_sec

    if active_word_index + 1 < len(words):
        end_time = words[active_word_index + 1].get('start', 0) - clip_start_sec
    else:
        end_time = active_word.get('end', start_time + 1) - clip_start_sec

    # Build text with inline color tags
    text_parts = []
    for i, word in enumerate(words):
        word_text = word.get('text', '').strip()
        if i == active_word_index:
            # Active word - yellow
            text_parts.append(f"{COLOR_YELLOW}{word_text}")
        else:
            # Inactive word - white
            text_parts.append(f"{COLOR_WHITE}{word_text}")

    # Join words with spaces
    full_text = ' '.join(text_parts)

    # Format: Dialogue: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
    dialogue_line = f"Dialogue: 0,{format_ass_time(start_time)},{format_ass_time(end_time)},Default,,0,0,0,,{full_text}"

    return dialogue_line


def generate_ass_header() -> str:
    """
    Generate ASS file header with Script Info, V4+ Styles, and Events format.

    Uses TikTok Sans SemiBold at Y:0.70 with glow outline effect.
    MarginV=548 positions text center at ~70% of 1920px frame height.
    Fontsize=92 (61px * 1.5 for +50% increase).
    Outline=8 creates glow (20% less shadow — 10 * 0.8) for readability on any background.

    Returns:
        ASS header string
    """
    header = """[Script Info]
Title: Karaoke Subtitles
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,TikTok Sans SemiBold,92,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,8,0,2,10,10,548,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    return header


def create_karaoke_ass_for_clip(clip_start_sec: float, transcript_json_path: str, output_ass_path: str, clip_end_sec: float = None) -> bool:
    """
    Generate ASS karaoke subtitle file from ElevenLabs transcript with word-level timestamps.

    Creates one Dialogue event per word per phrase, with the active word highlighted in yellow
    and other words in white. Timing is clip-relative (subtracts clip_start_sec).

    Args:
        clip_start_sec: Clip start time in source video (for relative timing)
        transcript_json_path: Path to ElevenLabs transcript JSON file
        output_ass_path: Path where ASS file should be written
        clip_end_sec: Clip end time in source video (words at/after this time are excluded)

    Returns:
        True if ASS file created successfully, False otherwise
    """
    try:
        # Load words from JSON
        words = load_words_from_json(transcript_json_path)

        if not words:
            # Empty transcript - create empty ASS file
            with open(output_ass_path, 'w', encoding='utf-8') as f:
                f.write(generate_ass_header())
            return True

        # Filter to words within the clip boundaries
        words = [w for w in words if w.get('start', 0) >= clip_start_sec]
        if clip_end_sec is not None:
            words = [w for w in words if w.get('start', 0) < clip_end_sec]

        # Group into phrases
        phrases = group_into_phrases(words)

        if not phrases:
            # No phrases - create empty ASS file
            with open(output_ass_path, 'w', encoding='utf-8') as f:
                f.write(generate_ass_header())
            return True

        # Generate ASS content
        ass_content = generate_ass_header()

        # Generate Dialogue lines for each phrase and each word
        for phrase in phrases:
            num_words = len(phrase['words'])
            for word_index in range(num_words):
                dialogue_line = generate_dialogue_line(phrase, word_index, clip_start_sec)
                ass_content += dialogue_line + "\n"

        # Write ASS file
        with open(output_ass_path, 'w', encoding='utf-8') as f:
            f.write(ass_content)

        return True

    except Exception as e:
        print(f"Error creating ASS file: {e}")
        return False
