#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fal.ai Entegrasyon Katmanı

Tüm STT ve LLM çağrıları bu modül üzerinden fal.ai'ye gidiyor.
- STT:  fal-ai/elevenlabs/speech-to-text/scribe-v2
- LLM:  openrouter/router (model: anthropic/claude-haiku-5.5)

Fallback yok — tek sağlayıcı, tek model. Basit retry (2 deneme + backoff)
her iki çağrı tipinde de ortak kullanılıyor.
"""

import json
import os
import time
import warnings
from datetime import datetime

warnings.filterwarnings('ignore', message='Core Pydantic V1 functionality')

from dotenv import load_dotenv
load_dotenv()

import fal_client

FAL_API_KEY = os.getenv("FAL_KEY")

STT_MODEL = "fal-ai/elevenlabs/speech-to-text/scribe-v2"
LLM_MODEL = "openrouter/router"
DEFAULT_LLM_MODEL_NAME = "anthropic/claude-haiku-5.5"

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(PROJECT_DIR, "data", "logs")
FAL_DEBUG_LOG_PATH = os.path.join(LOG_DIR, "fal_debug.jsonl")


def _log_fal_call(kind, arguments, result):
    """
    Her fal.ai çağrısının tam ham request/response'unu data/logs/fal_debug.jsonl'a
    tek satır JSON olarak ekler. response_format gibi belirsiz davranışları test
    ederken gerçekte ne döndüğünü görmek için kullanılır.
    """
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        entry = {
            "ts": datetime.now().isoformat(),
            "kind": kind,
            "arguments": {k: v for k, v in arguments.items() if k != "audio_url"},
            "result": result,
        }
        with open(FAL_DEBUG_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
    except Exception as e:
        print(f"  [fal-debug-log] Yazılamadı: {e}")


def _with_retry(fn, max_attempts=2, base_delay=2, label="fal"):
    """
    fn: parametresiz callable. Başarısız olursa exception fırlatır.
    max_attempts kere dener, denemeler arasında base_delay*attempt saniye bekler.
    Son denemede de başarısız olursa None döner (exception yutulur, çağıran None-check yapar).
    """
    last_exc = None
    for attempt in range(1, max_attempts + 1):
        try:
            return fn()
        except Exception as e:
            last_exc = e
            print(f"  [{label}] Deneme {attempt}/{max_attempts} başarısız: {e}")
            if attempt < max_attempts:
                wait = base_delay * attempt
                print(f"  [{label}] {wait}s bekleniyor...")
                time.sleep(wait)
    print(f"  [{label}] Tüm denemeler başarısız: {last_exc}")
    return None


def normalize_fal_words(words):
    """
    fal STT yanıtındaki kelime listesini ElevenLabs SDK formatıyla bit-uyumlu hale getirir.
    Her elemana 'type' alanı yoksa 'word' eklenir; text/start/end aynen korunur.
    """
    normalized = []
    for w in words or []:
        item = dict(w)
        if 'type' not in item:
            item['type'] = 'word'
        normalized.append(item)
    return normalized


def transcribe_audio(audio_path, language_code="tur", keyterms=None,
                      tag_audio_events=False, diarize=False):
    """
    fal-ai/elevenlabs/speech-to-text/scribe-v2 ile ses dosyasını transkript eder.

    Returns:
        {'text': str, 'raw_response': {..., 'words': [normalized...]}}  başarılıysa
        None  hata durumunda
    """
    if not FAL_API_KEY:
        print("  [fal-stt] ERROR: FAL_KEY bulunamadı.")
        return None

    audio_url = _with_retry(
        lambda: fal_client.upload_file(audio_path),
        label="fal-stt-upload"
    )
    if not audio_url:
        return None

    arguments = {
        "audio_url": audio_url,
        "language_code": language_code,
        "tag_audio_events": tag_audio_events,
        "diarize": diarize,
    }
    if keyterms:
        arguments["keyterms"] = keyterms

    result = _with_retry(
        lambda: fal_client.run(STT_MODEL, arguments=arguments),
        label="fal-stt"
    )
    if result is None:
        return None

    _log_fal_call("stt", arguments, result)
    print(f"  [fal-stt] Yanıt alanları: {list(result.keys())} | "
          f"kelime sayısı: {len(result.get('words', []))} | "
          f"metin uzunluğu: {len(result.get('text', ''))}")

    words = normalize_fal_words(result.get('words', []))
    raw_response = dict(result)
    raw_response['words'] = words

    return {
        'text': result.get('text', ''),
        'raw_response': raw_response,
    }


def call_fal_llm(prompt, system_prompt=None, temperature=1.0, max_tokens=None,
                  json_mode=False, reasoning=False, model=DEFAULT_LLM_MODEL_NAME):
    """
    fal.ai openrouter/router üzerinden LLM çağrısı yapar.

    json_mode=True ise response_format={"type": "json_object"} opportunistic olarak
    denenir (fal'ın openrouter wrapper'ında dokümante değil, garantisi yok — asıl
    güvenlik ağı çağıran tarafın prompt-içi JSON talimatı + manuel parse fallback'i).

    reasoning=True ise modele cevap vermeden önce muhakeme adımı yaptırılır —
    özellikle sayısal/zamansal tutarlılık gerektiren görevlerde (klip süresi,
    zaman damgası sınırları) halüsinasyonu azaltması bekleniyor.

    Returns:
        str  (LLM'in ürettiği metin) başarılıysa
        None  hata durumunda
    """
    if not FAL_API_KEY:
        print("  [fal-llm] ERROR: FAL_KEY bulunamadı.")
        return None

    arguments = {
        "prompt": prompt,
        "model": model,
        "temperature": temperature,
    }
    if system_prompt:
        arguments["system_prompt"] = system_prompt
    if max_tokens:
        arguments["max_tokens"] = max_tokens
    if json_mode:
        arguments["response_format"] = {"type": "json_object"}
    if reasoning:
        arguments["reasoning"] = True

    result = _with_retry(
        lambda: fal_client.run(LLM_MODEL, arguments=arguments),
        label="fal-llm"
    )
    if result is None:
        return None

    _log_fal_call("llm", arguments, result)
    print(f"  [fal-llm] Yanıt alanları: {list(result.keys())} | "
          f"json_mode={json_mode} | model={model}")
    print(f"  [fal-llm] Ham yanıt:\n{json.dumps(result, ensure_ascii=False, indent=2, default=str)[:3000]}")

    output = result.get('output', '')
    return output.strip() if output else None
