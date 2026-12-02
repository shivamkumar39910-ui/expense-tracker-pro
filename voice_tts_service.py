# -*- coding: utf-8 -*-
"""
Neural Indian Girl Voice TTS Service for Finly AI
=================================================
Synthesizes warm, natural human-sounding MP3 audio across Hindi, Hinglish, and English:
1. Primary Neural Engine: Microsoft Edge Neural TTS
   - Hindi & Hinglish -> hi-IN-SwaraNeural (warm, bilingual Indian female)
   - English -> en-IN-NeerjaExpressiveNeural -> en-IN-NeerjaNeural
2. Resilient Server Fallback: gTTS with Indian English (tld="co.in") / Hindi.
3. Thread-safe in-memory LRU MP3 cache for 0ms repeat playback.
"""

from collections import OrderedDict
import io
import threading
import time
from typing import Optional, Tuple

import ai_mentor_service

try:
    import edge_tts  # type: ignore
except Exception:  # pragma: no cover - optional runtime guard
    edge_tts = None

try:
    from gtts import gTTS  # type: ignore
except Exception:  # pragma: no cover - optional runtime guard
    gTTS = None


_VOICE_CANDIDATES = {
    "hi": ("hi-IN-SwaraNeural",),
    "hinglish": ("hi-IN-SwaraNeural",),
    "en": ("en-IN-NeerjaExpressiveNeural", "en-IN-NeerjaNeural"),
}

_TTS_CACHE_LOCK = threading.Lock()
_TTS_CACHE: "OrderedDict[Tuple[str, str], Tuple[bytes, str, str]]" = OrderedDict()
_TTS_CACHE_MAX_ITEMS = 96
_TTS_CACHE_MAX_BYTES = 180 * 1024
_EDGE_COOLDOWN_UNTIL = 0.0


def _normalize_lang_mode(raw_text: str, lang_mode: Optional[str]) -> str:
    if lang_mode in ("hi", "hinglish", "en"):
        return str(lang_mode)
    return ai_mentor_service._detect_language_mode(raw_text, [])


def _synthesize_edge_neural(tts_script: str, lang_mode: str) -> Tuple[bytes, str]:
    global _EDGE_COOLDOWN_UNTIL
    if edge_tts is None or time.time() < _EDGE_COOLDOWN_UNTIL:
        return b"", ""

    voices = _VOICE_CANDIDATES.get(lang_mode, _VOICE_CANDIDATES["en"])
    for voice_name in voices:
        try:
            comm = edge_tts.Communicate(
                tts_script,
                voice=voice_name,
                rate="-2%",
                connect_timeout=4,
                receive_timeout=10,
                max_retries=1,
            )
            chunks = [
                ch["data"]
                for ch in comm.stream_sync()
                if ch.get("type") == "audio" and ch.get("data")
            ]
            audio_bytes = b"".join(chunks)
            if audio_bytes:
                return audio_bytes, voice_name
        except Exception as exc:
            err_l = str(exc).lower()
            if "403" in err_l or "429" in err_l or "wsserverhandshakeerror" in err_l:
                _EDGE_COOLDOWN_UNTIL = time.time() + 120.0
                break
    return b"", ""


def _synthesize_gtts_fallback(tts_script: str, lang_mode: str) -> Tuple[bytes, str]:
    if gTTS is None:
        return b"", ""
    try:
        buf = io.BytesIO()
        if lang_mode in ("hi", "hinglish"):
            tts_obj = gTTS(text=tts_script, lang="hi", slow=False)
            voice_lbl = "gtts-hi-IN"
        else:
            tts_obj = gTTS(text=tts_script, lang="en", tld="co.in", slow=False)
            voice_lbl = "gtts-en-IN"
        tts_obj.write_to_fp(buf)
        audio_bytes = buf.getvalue()
        return (audio_bytes, voice_lbl) if audio_bytes else (b"", "")
    except Exception:
        return b"", ""


def synthesize_speech_audio(raw_text: str, lang_mode: Optional[str] = None) -> Tuple[bytes, str, str]:
    """
    Converts Finly message text into natural human Indian female MP3 audio.
    Returns (mp3_bytes, engine_tag, voice_name).
    """
    norm_lang = _normalize_lang_mode(raw_text, lang_mode)
    tts_script = ai_mentor_service.prepare_tts_script(raw_text, norm_lang)
    if not tts_script:
        return b"", "empty", ""

    cache_key = (norm_lang, tts_script)
    with _TTS_CACHE_LOCK:
        cached = _TTS_CACHE.get(cache_key)
        if cached is not None:
            _TTS_CACHE.move_to_end(cache_key)
            return cached[0], f"{cached[1]}_cache", cached[2]

    audio_bytes, voice_name = _synthesize_edge_neural(tts_script, norm_lang)
    engine_tag = "edge_neural"
    if not audio_bytes:
        audio_bytes, voice_name = _synthesize_gtts_fallback(tts_script, norm_lang)
        engine_tag = "gtts_indian"

    if not audio_bytes:
        return b"", "unavailable", ""

    if len(audio_bytes) <= _TTS_CACHE_MAX_BYTES:
        with _TTS_CACHE_LOCK:
            _TTS_CACHE[cache_key] = (audio_bytes, engine_tag, voice_name)
            while len(_TTS_CACHE) > _TTS_CACHE_MAX_ITEMS:
                _TTS_CACHE.popitem(last=False)

    return audio_bytes, engine_tag, voice_name
