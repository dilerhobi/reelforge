#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ElevenLabs Transcript AI Improvement (library module)

Functions:
    improve_elevenlabs_transcript(video_id) -> bool
"""

import json
import os
import re
import warnings

warnings.filterwarnings('ignore', message='Core Pydantic V1 functionality')

from dotenv import load_dotenv
load_dotenv()

from lib.fal_client_helpers import call_fal_llm

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES_DIR = os.path.join(PROJECT_DIR, "data", "files")
TEMP_DIR = os.path.join(PROJECT_DIR, "data", "temp")


def load_context_data():
    """Load product and word lists for prompt context."""
    products_path = os.path.join(PROJECT_DIR, "data", "asset", "products.json")
    product_keywords = []
    if os.path.exists(products_path):
        try:
            with open(products_path, 'r', encoding='utf-8') as f:
                products = json.load(f)
            keywords = set()
            brand_names = ['Gazzal', 'Alpaka', 'Ispie', 'Tulip', 'NAS', 'Artisan', 'Hakiki Deri']
            for product in products:
                for brand in brand_names:
                    if brand in product:
                        keywords.add(brand)
                words = product.split()
                if len(words) >= 2 and 'Gazzal' in words[0]:
                    keywords.add(' '.join(words[:2]))
            product_keywords = sorted(list(keywords))
        except Exception:
            pass

    words_path = os.path.join(PROJECT_DIR, "data", "asset", "words.json")
    words_dict = {}
    if os.path.exists(words_path):
        try:
            with open(words_path, 'r', encoding='utf-8') as f:
                words_dict = json.load(f)
        except Exception:
            pass

    return product_keywords, words_dict


def build_elevenlabs_prompt(transcript_text, product_keywords, words_dict):
    """Build improvement prompt for ElevenLabs transcripts."""
    all_words = []
    if words_dict:
        for category, words in words_dict.items():
            all_words.extend(words)

    product_list = ', '.join(product_keywords) if product_keywords else "Gazzal, Alpaka Air, Exclusive"
    words_list = ', '.join(all_words) if all_words else "astar, örgü, tığ, Diler Hobi, Diloş"

    prompt = f"""Sen bir Türkçe transcript düzeltme uzmanısın. Bu bir örgü ve el işi yayınının ElevenLabs Scribe v2 tarafından üretilmiş transcript'i.

TRANSCRIPT:
{transcript_text}

GÖREV:
Transcript'teki hatalı kelimeleri tespit et ve SADECE değişiklikleri JSON formatında döndür.

ÖZEL KELİMELER (Her yayında geçebilir):
{words_list}

ÜRÜN VE MARKA İSİMLERİ:
{product_list}

TÜRKÇE SES YUTMA PATTERNLERİ (ElevenLabs sık hata yapar):
- "dübi" → "da bir" (örn: "bayağı dübi" → "bayağı da bir")
- "debi" → "de bir"
- "dın" → "da ın" veya "dı in"
- "din" → "de in"
- "tır" → "ta ır" veya "tı ir"
- "tun" → "ta un" veya "tu un"
- Kelimelerin sonunda beklenmedik "-i", "-ı", "-u", "-ü" varsa eksik hece olabilir

ÖZEL DÜZELTMELER (MUTLAKA YAP):
- "Dilaş", "Dilaşım", "Dilaşlarım" → "Diloş", "Diloşum", "Diloşlarım" (kanal ismi)
- "Alfaba Air", "Alpaga Air" → "Alpaka Air"
- "gazlan", "Gazlan", "Gazal" → "Gazzal" (marka ismi)
- "Warm" → "Warm" (iplik ismi, doğru yazılmış)
- "Süper Kid Mohair", "Super Kid Mohair" → "Süper Kid Mohair"
- "Güllüz abla", "Gülüz abla" → "Güliz abla"
- "Şelbenizinci", "Şel Benzincisi" → "Shell Benzinci"
- "Leyla abla", "Layla abla" → "Leyla abla"
- "Nermin", "Neriman" → "Neriman"

MARKA VE İPLİK İSİMLERİ (BÜYÜK-KÜÇÜK HARF DİKKAT):
- Gazzal (marka)
- Alpaka Air (iplik)
- Süper Kid Mohair (iplik)
- Warm (Gazzal Warm iplik serisi)
- Exclusive (iplik)
- Ispie (marka)
- Artisan (marka)
- Diler Hobi (mağaza)

ÇIKTI FORMATI:
Sadece JSON döndür. Düzeltilmiş transcript'i DÖNDÜRME!
JSON içinde tek tırnak (') varsa ESCAPE ET veya çift tırnak kullan.

```json
{{
  "changes": [
    {{"time": "00:00", "old": "Dilaşlarım", "new": "Diloşlarım"}},
    {{"time": "00:15", "old": "dübi", "new": "da bir"}},
    {{"time": "01:23", "old": "gazlan", "new": "Gazzal"}}
  ]
}}
```

ÖNEMLİ:
- "time": O satırın zaman damgası (mm:ss formatında)
- "old": Yanlış yazılmış kelime (tam eşleşme için)
- "new": Doğru kelime
- Sadece DEĞİŞEN kelimeleri ekle
- Boş JSON döndürme, mutlaka değişiklik listesi oluştur

Şimdi sadece değişiklikleri JSON olarak döndür:"""

    return prompt


def parse_ai_response(response_text):
    """Parse AI JSON response into a list of changes."""
    json_match = re.search(r'```json\s*(\{.*\})\s*```', response_text, re.DOTALL)
    if not json_match:
        json_match = re.search(r'(\{[^`]+\})', response_text, re.DOTALL)

    changes = []
    if json_match:
        try:
            json_str = json_match.group(1)
            json_str = json_str.replace("\\'", "'").replace("'", "\\'")
            changes_data = json.loads(json_str)
            changes = changes_data.get('changes', [])
            print(f"  [improver] {len(changes)} changes parsed")
        except json.JSONDecodeError as e:
            print(f"  [improver] JSON parse error: {e}, trying manual parse...")
            pattern = r'"time":\s*"([^"]+)",\s*"old":\s*"([^"]+)",\s*"new":\s*"([^"]+)"'
            matches = re.findall(pattern, response_text)
            if matches:
                changes = [{"time": m[0], "old": m[1], "new": m[2]} for m in matches]
                print(f"  [improver] Manual parse: {len(changes)} changes")

    return changes


def apply_changes_to_transcript_json(transcript_json_path, changes_list, output_path):
    """Apply changes to word-level transcript JSON."""
    if not changes_list:
        return False
    try:
        with open(transcript_json_path, 'r', encoding='utf-8') as f:
            transcript_data = json.load(f)

        words_data = transcript_data.get('raw_response', {}).get('words', [])
        if not words_data:
            return False

        changes_by_time = {}
        for change in changes_list:
            time_str = change.get('time', '')
            old_word = change.get('old', '').lower().strip()
            new_word = change.get('new', '').strip()
            if not all([time_str, old_word, new_word]):
                continue
            try:
                parts = time_str.split(':')
                if len(parts) == 2:
                    minutes, seconds = map(int, parts)
                    time_sec = minutes * 60 + seconds
                    changes_by_time.setdefault(time_sec, []).append({'old': old_word, 'new': new_word})
            except Exception:
                continue

        changes_applied = 0
        for word_obj in words_data:
            if word_obj.get('type') != 'word':
                continue
            word_start = word_obj.get('start', 0)
            word_text = word_obj.get('text', '').strip()
            for time_sec, change_list in changes_by_time.items():
                if abs(word_start - time_sec) <= 2:
                    for change in change_list:
                        word_clean = word_text.lower().strip('.,!?;:')
                        old_clean = change['old'].lower().strip('.,!?;:')
                        if word_clean == old_clean:
                            prefix = word_text[:len(word_text) - len(word_text.lstrip('.,!?;:'))]
                            suffix = word_text[len(word_text.rstrip('.,!?;:')):]
                            word_obj['text'] = prefix + change['new'] + suffix
                            changes_applied += 1
                            change_list.remove(change)
                            break

        with open(output_path, 'w', encoding='utf-8') as f:
            json.dump(transcript_data, f, indent=2, ensure_ascii=False)

        print(f"  [improver] {changes_applied} changes applied to JSON")
        return changes_applied

    except Exception as e:
        print(f"  [improver] JSON apply error: {e}")
        return 0


def create_segments_from_json(json_path, output_txt_path, segment_duration=3):
    """Create segment-based TXT from word-level JSON."""
    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            data = json.load(f)

        words = data.get('raw_response', {}).get('words', [])
        if not words:
            return False

        segments = []
        current_segment = []
        segment_start = 0

        for word in words:
            if word.get('type') != 'word':
                continue
            word_start = word.get('start', 0)
            word_text = word.get('text', '').strip()
            if not word_text:
                continue
            if not current_segment:
                segment_start = word_start
            current_segment.append(word_text)
            if word_start - segment_start >= segment_duration:
                time_str = f"{int(segment_start // 60):02d}:{int(segment_start % 60):02d}"
                segments.append(f"{time_str}: {' '.join(current_segment)}")
                current_segment = []

        if current_segment:
            time_str = f"{int(segment_start // 60):02d}:{int(segment_start % 60):02d}"
            segments.append(f"{time_str}: {' '.join(current_segment)}")

        with open(output_txt_path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(segments))

        return True

    except Exception as e:
        print(f"  [improver] Segment create error: {e}")
        return False


def improve_with_fal(transcript_text, product_keywords, words_dict):
    """Improve transcript via fal.ai (openrouter/router). Returns None on API error, [] if no changes."""
    print("  [improver] fal.ai (openrouter/router) kullanılıyor...")
    prompt = build_elevenlabs_prompt(transcript_text, product_keywords, words_dict)
    response_text = call_fal_llm(prompt, temperature=0.3, max_tokens=4000, json_mode=True)
    if response_text is None:
        return None
    return parse_ai_response(response_text)


def improve_elevenlabs_transcript(video_id):
    """
    Improve an ElevenLabs transcript using AI (fal.ai openrouter/router).

    Args:
        video_id: Video ID (filename without extension)

    Returns:
        bool: True on success
    """
    input_file = os.path.join(TEMP_DIR, f"{video_id}_ozet_elevenlabs.txt")
    json_input = os.path.join(TEMP_DIR, f"{video_id}_transcript_elevenlabs.json")
    output_changes_file = os.path.join(TEMP_DIR, f"{video_id}_changes.json")
    json_output = os.path.join(TEMP_DIR, f"{video_id}_transcript_elevenlabs_improved.json")
    output_txt_improved = os.path.join(TEMP_DIR, f"{video_id}_ozet_elevenlabs_improved.txt")

    if not os.path.exists(input_file):
        print(f"  [improver] ERROR: Transcript not found: {input_file}")
        return False
    if not os.path.exists(json_input):
        print(f"  [improver] ERROR: JSON transcript not found: {json_input}")
        return False

    with open(input_file, 'r', encoding='utf-8') as f:
        transcript_text = f.read()

    print(f"  [improver] Transcript size: {len(transcript_text)} chars")

    product_keywords, words_dict = load_context_data()
    changes = improve_with_fal(transcript_text, product_keywords, words_dict)
    if changes is None:
        changes = []

    if not changes:
        print("  [improver] No changes found")
        return True  # Not an error — transcript may already be clean

    # Save changes JSON
    changes_data = {
        "video_id": video_id,
        "model": "fal-openrouter-claude-haiku-5.5",
        "total_changes": len(changes),
        "changes": changes
    }
    with open(output_changes_file, 'w', encoding='utf-8') as f:
        json.dump(changes_data, f, ensure_ascii=False, indent=2)

    # Apply changes to word-level JSON
    changed_count = apply_changes_to_transcript_json(json_input, changes, json_output)

    if changed_count:
        create_segments_from_json(json_output, output_txt_improved)
        print(f"  [improver] Improved transcript saved: {os.path.basename(output_txt_improved)}")
    else:
        # No word-level matches found, still create improved txt from original JSON
        create_segments_from_json(json_input, output_txt_improved)
        print(f"  [improver] No word-level matches; saved original segments to improved txt")

    return True
