"""
Engelsiz TV - Tüm tunable parametreler tek yerde.

Hackathon temposunda eşikleri sürekli oynayacağız. Burası tek doğruluk kaynağı.
"""

import os
import logging
from pathlib import Path

from dotenv import load_dotenv

# backend/.env — shell'de export edilmiş değişkenler önceliklidir
load_dotenv(Path(__file__).parent / ".env")

# ============================================================
# Servis URL'leri
# ============================================================

# VLM: OpenAI-uyumlu herhangi bir endpoint (Ollama, vLLM, ücretsiz bulut API'leri).
# Varsayılan = yerel Ollama, GPU sunucusu gerektirmez.
VLLM_URL = os.getenv("VLLM_URL", "http://localhost:11434/v1")
VLLM_MODEL = os.getenv("VLLM_MODEL", "gemma3:4b")
VLLM_API_KEY = os.getenv("VLLM_API_KEY", "dummy")

# TTS motoru:
#   piper = süreç içinde, CPU'da, offline (varsayılan)
#   xtts  = TTS_URL'deki XTTS-v2 sunucusu (GPU)
#   mock  = sinüs tonu
TTS_BACKEND = os.getenv("TTS_BACKEND", "piper")
if TTS_BACKEND not in ("piper", "xtts", "mock"):
    raise ValueError(f"Bilinmeyen TTS_BACKEND: {TTS_BACKEND!r} (piper | xtts | mock)")
# Piper ses modeli — ilk kullanımda backend/voices/ altına iner
TTS_VOICE = os.getenv("TTS_VOICE", "tr_TR-dfki-medium")

# XTTS-v2 sunucusu (sadece TTS_BACKEND=xtts)
TTS_URL = os.getenv("TTS_URL", "http://localhost:8020")
TTS_LANGUAGE = os.getenv("TTS_LANGUAGE", "tr")
TTS_SPEAKER_WAV = None  # None = default ses; ileride ses klonlama için referans WAV

# ============================================================
# Video / Audio kaynağı
# ============================================================

# Audio: Silero VAD 16kHz mono ister
AUDIO_SAMPLE_RATE = 16000
AUDIO_CHANNELS = 1

# Audio chunk'ları kaç ms'lik parçalarla okuyalım
# 100ms küçük yeterli; VAD bunlar üzerinde sliding window çalıştıracak
AUDIO_CHUNK_MS = 100

# Look-ahead: audio stream'i kaç saniye ileriden okuyalım?
# VAD boşluğu önceden görsün, VLM+TTS yetişsin diye.
# 2sn pragmatik — VLM ~1sn + TTS ~0.6sn = ~1.6sn, biraz pay var.
AUDIO_LOOKAHEAD_SEC = 2.0

# Video frame örnekleme: VAD bir boşluk bildirdiğinde
# o boşluğun ORTASINA denk gelen frame'i (ve etrafından 2 frame) VLM'e göndereceğiz.
# test_vllm.py'daki gibi: t-0.5, t, t+0.5
FRAME_WINDOW_OFFSETS = [-0.5, 0.0, 0.5]

# VLM'e gönderilen JPEG kalitesi ve boyut sınırı
FRAME_MAX_DIM = 512
FRAME_JPEG_QUALITY = 80

# ============================================================
# VAD (Silero) parametreleri
# ============================================================

VAD_THRESHOLD = 0.5
VAD_MIN_SILENCE_MS = 300
VAD_MIN_SPEECH_MS = 250

# Minimum kullanılabilir boşluk — bundan kısa TTS sığmaz
MIN_GAP_SEC = 2.5

# Çok uzun boşlukları parçalara böl (örn. 30sn'lik boşluğa tek betimleme yetmez)
MAX_GAP_CHUNK_SEC = 5.0

# VAD ne sıklıkla audio buffer üzerinde çalışsın?
# Audio buffer'a yeni chunk geldikçe değil, periyodik:
VAD_INTERVAL_SEC = 1.0

# VAD penceresi: son kaç saniyelik audio üzerinden çalışsın?
# Look-ahead + biraz geçmiş yeterli
VAD_BUFFER_SEC = 5.0

# ============================================================
# Sahne galerisi (HSV histogram + Bhattacharyya)
# ============================================================

# Bu eşik altındaki mesafe = "aynı sahne, betimleme tekrarlama"
# test_vllm.py'da 0.25 oldu, A-B-A-B kamera açılarında iyi çalıştı
SCENE_CHANGE_THRESHOLD = float(os.getenv("SCENE_CHANGE_THRESHOLD", "0.25"))

# HSV histogram bin sayıları (test_vllm.py ile aynı)
HSV_HIST_BINS = (50, 60)

# ============================================================
# VLM (Qwen2.5-VL) parametreleri
# ============================================================

# Kelime bütçesi: boşluğa kaç kelime sığar
# Piper Türkçe ölçülen ~2.1 kelime/saniye (XTTS-v2 için 3.0 yap)
WORDS_PER_SECOND = float(os.getenv("WORDS_PER_SECOND", "2.1"))
MIN_WORD_BUDGET = 4
MAX_WORD_BUDGET = 15

# Türkçe kelime ~2 token, payı bırak
TOKENS_PER_WORD = 3

# Bağlam: son N betimleme prompt'a geri beslenir ("farklı bir şey söyle")
CONTEXT_WINDOW = 2

# VLM çağrısı timeout. L40S'te 5sn yetiyordu; yerel model / ücretsiz API daha yavaş.
VLM_TIMEOUT_SEC = float(os.getenv("VLM_TIMEOUT_SEC", "60"))
VLM_TEMPERATURE = 0.2

# Aynı anda kaç VLM çağrısı. Yerel model istekleri sırayla işler (fazlası kuyrukta
# timeout yer), ücretsiz API'lerde de dakika limiti var — GPU sunucusunda 5 yap.
VLM_MAX_CONCURRENCY = int(os.getenv("VLM_MAX_CONCURRENCY", "1"))

# Jaccard tekrar filtresi eşiği (0-1)
# İki cümlenin kelime setleri bu oranda kesişiyorsa "tekrar" say
JACCARD_REPEAT_THRESHOLD = 0.35

# ============================================================
# TTS (XTTS-v2) parametreleri
# ============================================================

TTS_TIMEOUT_SEC = 30.0
TTS_SAMPLE_RATE = 24000  # XTTS-v2 default

# Ses boşluktan uzunsa konuşma en fazla bu kat hızlandırılır (yalnızca Piper);
# o da yetmezse modelden daha kısa cümle istenir. 1.0 = hızlandırma kapalı.
TTS_MAX_SPEED = float(os.getenv("TTS_MAX_SPEED", "1.6"))

# ============================================================
# Mixer (ducking + crossfade)
# ============================================================

# Orijinal sesi TTS sırasında kaç dB alçaltalım
# -12 çok agresif (1/4'e düşürür), -8 dB daha doğal: orijinal ~%40
DUCKING_DB = -8.0

# Ducking giriş/çıkışta crossfade (ms)
DUCKING_FADE_MS = 150

# TTS ses seviyesi (dB). 0 = olduğu gibi, negatif = kıs.
# XTTS çıkışı normalize edilmiş ve yüksek peak'li, orijinalden gür çıkıyor.
# -3 dB ile dengeye yakınlaştır.
TTS_GAIN_DB = -3.0

# Mixer hangi sample rate ile çalışsın?
# Orijinal video sesi muhtemelen 44.1k/48k, TTS 24k.
# Mixer içinde 48k'ya resample edelim, çıkış 48k.
MIXER_SAMPLE_RATE = 48000

# ============================================================
# Queue boyutları (bounded — backpressure için)
# ============================================================

# Audio look-ahead chunk'ları; küçük tut, bellek için
AUDIO_QUEUE_SIZE = 50

# Frame queue: VLM yetişmezse eskiyi at, taze frame VLM'e gitsin
FRAME_QUEUE_SIZE = 4

# Gap queue: VAD'in bulduğu boşluklar VLM'i bekliyor
GAP_QUEUE_SIZE = 50

# Description queue: VLM çıktıları TTS'i bekliyor
DESC_QUEUE_SIZE = 50

# Audio queue: TTS çıktıları mixer'ı bekliyor
TTS_AUDIO_QUEUE_SIZE = 50

# ============================================================
# Stale audio: TTS bittiğinde boşluk geçtiyse atla
# ============================================================

# Bir AudioItem üretildikten N saniye sonra hâlâ çalınmadıysa, çöpe at.
# Boşluk geçti, konuşmanın üstüne binmesin.
MAX_AUDIO_AGE_SEC = 5.0

# ============================================================
# Logging
# ============================================================

LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
LOG_DATEFMT = "%H:%M:%S"

# Debug: monitor worker queue uzunluklarını kaç saniyede bir bassın
MONITOR_INTERVAL_SEC = 3.0