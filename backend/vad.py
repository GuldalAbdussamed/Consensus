"""
vad.py — Silero VAD + sahne galerisi + GapItem üretici.

Mantık:
1. audio_q_lookahead'den (2sn ileride) AudioChunk'ları alıp ring buffer'da tut
2. Periyodik olarak (VAD_INTERVAL_SEC) son VAD_BUFFER_SEC'lik audio üzerinde
   Silero VAD çalıştır → konuşma segmentleri
3. Konuşma segmentlerini buffer'ın kendi zaman penceresine göre boşluklara çevir
4. Yeni bulunan, yeterince uzun boşluk için frame penceresi topla
5. Sahne galerisinde aramada eşleşme yoksa GapItem üret

Frame penceresi: vad kendi içinde son ~5sn'lik frame'leri saklar (dict[video_time→frame]).
Boşluk merkezi belli olunca o civardan FRAME_WINDOW_OFFSETS'e göre 3 frame seçer.

Önemli: VAD audio'yu look-ahead ile aldığı için, frame'lerin "şimdiki an"da olması
TAMAM — VAD'in boşluk dediği video_time aslında 2sn sonraki an. O ana ait frame
henüz frame_queue'ya gelmemiş olabilir. Çözüm: vad frame'leri biriktirir ve
yeterince frame gelene kadar GapItem'ı tutar. Bu basit yaklaşım hackathon için yeter.

Daha akıllı yol: gap'i hemen üret, frame'leri ileride al — ama bu vlm worker'ı
karmaşıklaştırır. Hackathon için kabul edilebilir gecikme.
"""

import asyncio
import logging
import time
from collections import deque
from typing import Optional

import cv2
import numpy as np

import config
from messages import FrameItem, AudioChunk, GapItem, StreamEnded

log = logging.getLogger("vad")


# ============================================================
# Sahne galerisi (HSV histogram + Bhattacharyya mesafesi)
# ============================================================

def _compute_hsv_histogram(frame_bgr: np.ndarray) -> np.ndarray:
    """HSV histogram — test_vllm.py ile birebir aynı."""
    mean_val = np.mean(frame_bgr)
    log.debug("Histogram: frame mean=%.2f", mean_val)
    hsv = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2HSV)
    bins = config.HSV_HIST_BINS
    hist = cv2.calcHist([hsv], [0, 1], None, list(bins), [0, 180, 0, 256])
    cv2.normalize(hist, hist, 0, 1, cv2.NORM_MINMAX)
    return hist


class SceneGallery:
    """Bilinen sahneler. Yeni frame'i karşılaştırır, eşleşme varsa indeks döner.

    Galeriye ekleme VLM çağrısı BAŞARILI olduktan sonra yapılır
    (vlm worker tarafından). Bu yüzden burada sadece "eşleşme var mı" kontrolü.
    """
    def __init__(self):
        # list[tuple[hist, description_text]]
        self._items: list[tuple[np.ndarray, str]] = []
        self._lock = asyncio.Lock()

    async def match(self, frame_bgr: np.ndarray) -> tuple[Optional[int], float, Optional[str]]:
        """Bu frame galeride var mı? (index, min_dist, known_text) döner."""
        hist = _compute_hsv_histogram(frame_bgr)
        async with self._lock:
            if not self._items:
                return None, float("inf"), None
            distances = [
                cv2.compareHist(known, hist, cv2.HISTCMP_BHATTACHARYYA)
                for known, _ in self._items
            ]
            min_idx = int(np.argmin(distances))
            min_dist = float(distances[min_idx])
            log.debug("Match: min_idx=%d, dist=%.4f (gallery_size=%d)", min_idx, min_dist, len(self._items))
            if min_dist < config.SCENE_CHANGE_THRESHOLD:
                return min_idx, min_dist, self._items[min_idx][1]
            return None, min_dist, None

    async def add(self, frame_bgr: np.ndarray, text: str):
        hist = _compute_hsv_histogram(frame_bgr)
        async with self._lock:
            self._items.append((hist, text))
            log.info("Sahne galerisine eklendi (#%d): %s", len(self._items) - 1, text[:50])

    async def size(self) -> int:
        async with self._lock:
            return len(self._items)


# ============================================================
# Context paylaşımı (vad ↔ vlm)
# ============================================================

class ContextRef:
    """Son N betimleme. vlm worker yazar, vad worker GapItem üretirken snapshot alır.

    Neden ayrı sınıf: vad ve vlm arasında shared state. Önceki tasarım
    fonksiyon attribute (vad.run.context_ref) idi — fragile. Bu açık sözleşme.
    """
    def __init__(self):
        self._items: deque[str] = deque(maxlen=config.CONTEXT_WINDOW)
        self._lock = asyncio.Lock()

    async def append(self, text: str):
        async with self._lock:
            # Aynı metin üst üste eklenmesin
            if not self._items or self._items[-1] != text:
                self._items.append(text)

    async def snapshot(self) -> list[str]:
        async with self._lock:
            return list(self._items)


# ============================================================
# Silero VAD wrapper (lazy load)
# ============================================================

_vad_model = None

def _load_vad_model():
    global _vad_model
    if _vad_model is None:
        from silero_vad import load_silero_vad
        log.info("Silero VAD yükleniyor...")
        _vad_model = load_silero_vad()
        log.info("Silero VAD hazır")
    return _vad_model


def _detect_speech_segments(audio_np: np.ndarray, sample_rate: int) -> list[tuple[float, float]]:
    """Audio array üzerinde Silero VAD çalıştır, konuşma segmentleri döner.
    Senkron (CPU'da hızlı), executor'a atılacak.
    """
    import torch
    from silero_vad import get_speech_timestamps

    model = _load_vad_model()
    audio_t = torch.from_numpy(audio_np)
    ts = get_speech_timestamps(
        audio_t, model,
        sampling_rate=sample_rate,
        return_seconds=True,
        threshold=config.VAD_THRESHOLD,
        min_silence_duration_ms=config.VAD_MIN_SILENCE_MS,
        min_speech_duration_ms=config.VAD_MIN_SPEECH_MS,
    )
    return [(t["start"], t["end"]) for t in ts]


# ============================================================
# Frame history: son ~5sn frame'leri tut
# ============================================================

class FrameHistory:
    """Frame'leri video_time'a göre sakla. Boşluk merkezi belli olunca
    o noktanın çevresinden frame penceresi çıkar.
    """
    def __init__(self, max_age_sec: float = 300.0):
        self.max_age_sec = max_age_sec
        # deque[(video_time, frame)] — sıralı (eklenme sırası ≈ video sırası)
        self._frames: deque[tuple[float, np.ndarray]] = deque()
        self._lock = asyncio.Lock()
        self._latest_video_time = 0.0

    async def add(self, item: FrameItem):
        async with self._lock:
            self._frames.append((item.video_time, item.image))
            self._latest_video_time = item.video_time
            # Eski frame'leri at
            cutoff = item.video_time - self.max_age_sec
            while self._frames and self._frames[0][0] < cutoff:
                self._frames.popleft()

    async def latest_video_time(self) -> float:
        async with self._lock:
            return self._latest_video_time

    async def get_window(self, center_video_time: float, offsets: list[float]) -> list[np.ndarray]:
        """Verilen merkez zamanın çevresinden en yakın frame'leri seç.
        offsets'in her biri için, target = center + offset, en yakın frame'i bul.
        """
        async with self._lock:
            if not self._frames:
                return []
            frames_list = list(self._frames)
            result = []
            picked_times = []
            for off in offsets:
                target = center_video_time + off
                # En yakın frame
                closest = min(frames_list, key=lambda x: abs(x[0] - target))
                result.append(closest[1])
                picked_times.append(closest[0])
            
            log.debug("get_window(center=%.2f): range=[%.2f-%.2f], picked=%s", 
                      center_video_time, frames_list[0][0], frames_list[-1][0], picked_times)
            return result


# ============================================================
# Audio ring buffer
# ============================================================

class AudioRingBuffer:
    """Son N saniyelik audio'yu birleşik bir array olarak tut.
    VAD bunun üzerinde sliding window çalıştırır.
    """
    def __init__(self, max_sec: float, sample_rate: int):
        self.max_samples = int(max_sec * sample_rate)
        self.sample_rate = sample_rate
        self._buf = np.zeros(0, dtype=np.float32)
        self._start_video_time = 0.0  # buffer'ın başındaki sample'ın video_time'ı
        self._lock = asyncio.Lock()

    async def append(self, chunk: AudioChunk):
        async with self._lock:
            self._buf = np.concatenate([self._buf, chunk.pcm])
            if len(self._buf) > self.max_samples:
                # Eski kısmı at
                drop = len(self._buf) - self.max_samples
                self._buf = self._buf[drop:]
                self._start_video_time += drop / self.sample_rate
            # Eğer ilk chunk ise start_video_time'ı set et
            if self._start_video_time == 0.0 and len(self._buf) == len(chunk.pcm):
                self._start_video_time = chunk.video_time_start

    async def snapshot(self) -> tuple[np.ndarray, float, float]:
        """(audio_array, video_time_start, video_time_end) döner."""
        async with self._lock:
            arr = self._buf.copy()
            start = self._start_video_time
            end = start + len(arr) / self.sample_rate
            return arr, start, end


# ============================================================
# Boşluk planlayıcı
# ============================================================

def _gaps_from_speech(speech: list[tuple[float, float]],
                      window_start: float, window_end: float,
                      min_gap: float) -> list[tuple[float, float]]:
    """Konuşma segmentlerinin tersini al = boşluklar. Buffer penceresine göre."""
    gaps = []
    cursor = window_start
    for s, e in speech:
        if s - cursor >= min_gap:
            gaps.append((cursor, s))
        cursor = max(cursor, e)
    if window_end - cursor >= min_gap:
        gaps.append((cursor, window_end))
    return gaps


def _split_long_gap(start: float, end: float, max_chunk: float) -> list[tuple[float, float]]:
    """Uzun boşluğu chunk'lara böl (float taşmalarına karşı 50ms tolerans)."""
    duration = end - start
    if duration <= max_chunk + 0.05:
        return [(start, end)]
    n = int(np.ceil((duration - 0.05) / max_chunk))
    step = duration / n
    return [(start + step * i, start + step * (i + 1)) for i in range(n)]


# ============================================================
# Worker
# ============================================================

async def run(
    audio_q_lookahead: asyncio.Queue,
    frame_queue: asyncio.Queue,
    gap_queue: asyncio.Queue,
    scene_gallery: SceneGallery,
    context_ref: ContextRef,
    stop_event: asyncio.Event,
    realtime: bool = True,
):
    """VAD worker — audio lookahead'i tüketir, boşlukları gap_queue'ya basar."""
    log.info("VAD worker başlıyor (lookahead=%.1fs, realtime=%s)", 
             config.AUDIO_LOOKAHEAD_SEC, realtime)

    # Boşluk merkezi her zaman VAD penceresinin içinde; daha eski frame gerekmez.
    # (Ham frame'ler büyük: 720p'de saniyesi ~70MB.)
    frame_hist = FrameHistory(max_age_sec=2 * config.VAD_BUFFER_SEC)

    audio_buf = AudioRingBuffer(
        max_sec=config.VAD_BUFFER_SEC,
        sample_rate=config.AUDIO_SAMPLE_RATE,
    )

    # Daha önce GapItem üretilmiş boşlukları tekrar üretme
    # (audio buffer kayarken aynı boşluğu yeniden görebiliriz)
    emitted_gaps: list[tuple[float, float]] = []
    last_emitted_end: float = 0.0

    audio_done = False
    frame_done = False
    audio_time = 0.0  # tüketilen son audio chunk'ın video_time'ı
    frame_time = 0.0  # tüketilen son frame'in video_time'ı
    last_vad_at = 0.0
    chunks_since_vad = 0
    # Batch modda chunk sayacıyla VAD tetikle (0.5s = 5 chunk @ 100ms)
    vad_chunk_interval = max(1, int(config.VAD_INTERVAL_SEC / (config.AUDIO_CHUNK_MS / 1000.0)))
    loop = asyncio.get_running_loop()

    # İlk betimleme bayrağı — galeri boş olduğu sürece is_first=True
    while not stop_event.is_set() or not audio_q_lookahead.empty() or not frame_queue.empty():
        # === Frame queue'dan al (birikmiş her şeyi çek) ===
        any_frame = False
        while True:
            try:
                f_item = frame_queue.get_nowait()
                any_frame = True
                if isinstance(f_item, StreamEnded):
                    frame_done = True
                    log.info("Frame stream bitti")
                else:
                    await frame_hist.add(f_item)
                    frame_time = f_item.video_time
            except asyncio.QueueEmpty:
                break

        # === Audio queue'dan al (birikmiş her şeyi çek) ===
        any_audio = False
        while True:
            # Batch modda tüm dosya elimizde: audio'nun frame'lerin önüne geçmesine gerek yok.
            # (2sn look-ahead bırakılınca 5sn'lik sessiz pencerede center+0.5 = win_end-2.00
            # olup latest_frame = win_end-2.06'yı 60ms aşıyor ve tüm boşluklar düşüyordu.)
            if not realtime and not frame_done and audio_time > frame_time:
                break
            try:
                audio_item = audio_q_lookahead.get_nowait()
                any_audio = True
                if isinstance(audio_item, StreamEnded):
                    audio_done = True
                    log.info("Audio lookahead bitti")
                else:
                    await audio_buf.append(audio_item)
                    audio_time = audio_item.video_time_end
                    chunks_since_vad += 1
            except asyncio.QueueEmpty:
                break

        # İşlem yapılmadıysa kısa bekle (CPU yakma)
        if not any_audio and not any_frame and not (audio_done and frame_done):
            await asyncio.sleep(0.01)

        # === Periyodik VAD ===
        now = time.time()
        should_run_vad = False
        if realtime:
            if now - last_vad_at >= config.VAD_INTERVAL_SEC:
                should_run_vad = True
        else:
            # Batch mod: chunk sayacına göre tetikle
            if chunks_since_vad >= vad_chunk_interval:
                should_run_vad = True

        if should_run_vad:
            last_vad_at = now
            chunks_since_vad = 0
            audio_arr, win_start, win_end = await audio_buf.snapshot()
            if len(audio_arr) >= config.AUDIO_SAMPLE_RATE * 1.0:
                # En az 1sn audio biriktiyse VAD çalıştır
                try:
                    speech = await loop.run_in_executor(
                        None, _detect_speech_segments, audio_arr, config.AUDIO_SAMPLE_RATE,
                    )
                    # Mutlak (video) zamana çevir; daha önce işlenmiş zamanın öncesine sarkma
                    speech_abs = [(s + win_start, e + win_start) for s, e in speech]
                    effective_start = max(win_start, last_emitted_end)
                    raw_gaps = _gaps_from_speech(speech_abs, effective_start, win_end,
                                                  config.MIN_GAP_SEC)
                    # Uzun boşlukları parçala; pencerenin sağ ucunda hâlâ açık (büyümekte olan)
                    # kısa boşlukları tam MAX_GAP_CHUNK_SEC dolana veya konuşma bitirene kadar beklet
                    all_gaps = []
                    for gs, ge in raw_gaps:
                        is_open_at_end = ge >= win_end - 0.15
                        if is_open_at_end and (ge - gs) < config.MAX_GAP_CHUNK_SEC - 0.05:
                            continue
                        all_gaps.extend(_split_long_gap(gs, ge, config.MAX_GAP_CHUNK_SEC))

                    log.debug("VAD tarama: pencere=[%.2f-%.2f], %d konuşma, %d ham boşluk, %d chunk",
                              win_start, win_end, len(speech), len(raw_gaps), len(all_gaps))

                    # Sondan bir tane bırak
                    safe_cutoff = win_end - 0.5
                    candidate_gaps = [
                        (gs, ge) for gs, ge in all_gaps if (gs + ge) / 2 <= safe_cutoff
                    ]

                    # Daha önce emit edilmiş mi?
                    for gs, ge in candidate_gaps:
                        gap_dur = ge - gs
                        # Overlap kontrolü: daha önceki boşlukla kesişmesin
                        already = any(
                            max(0, min(ge, eg[1]) - max(gs, eg[0])) > 0.1
                            for eg in emitted_gaps
                        )
                        if already:
                            continue

                        center = (gs + ge) / 2
                        available = ge - gs

                        # Frame penceresi yeterli mi? (realtime'da chunk adımı için 150ms tolerans)
                        latest_video_time = await frame_hist.latest_video_time()
                        max_offset = max(config.FRAME_WINDOW_OFFSETS)
                        tol = 0.15 if realtime else 0.0
                        if center + max_offset > latest_video_time + tol:
                            continue

                        frames = await frame_hist.get_window(center, config.FRAME_WINDOW_OFFSETS)
                        if not frames:
                            continue

                        # Sahne galerisi kontrolü
                        keyframe = frames[len(frames) // 2]
                        matched_idx, dist, known_text = await scene_gallery.match(keyframe)
                        if matched_idx is not None:
                            log.info("Bilinen sahne #%d (Δ=%.2f) @ %.2fs → SUS: '%s'",
                                     matched_idx, dist, center, known_text[:40])
                            emitted_gaps.append((gs, ge))
                            last_emitted_end = max(last_emitted_end, ge)
                            await context_ref.append(known_text)
                            continue

                        # Context snapshot
                        ctx_snapshot = await context_ref.snapshot()
                        is_first = (await scene_gallery.size()) == 0

                        gap_item = GapItem(
                            video_time_start=gs,
                            video_time_end=ge,
                            video_time_center=center,
                            available_seconds=available,
                            frames=frames,
                            is_first=is_first,
                            context=ctx_snapshot,
                            wall_time=time.time(),
                        )

                        # Backpressure (sadece canlı modda eski boşluğu at; batch modda beklet)
                        if realtime and gap_queue.full():
                            try:
                                gap_queue.get_nowait()
                            except asyncio.QueueEmpty:
                                pass

                        await gap_queue.put(gap_item)
                        emitted_gaps.append((gs, ge))
                        last_emitted_end = max(last_emitted_end, ge)
                        log.info("Boşluk → VLM: [%.2f-%.2f] (%.1fs), Δ_min=%.2f, first=%s",
                                 gs, ge, available, dist, is_first)

                    # emitted_gaps'i temizle
                    emitted_gaps = [
                        (gs, ge) for gs, ge in emitted_gaps if ge > win_start
                    ]

                except Exception as e:
                    log.error("VAD hata: %s", e)

        # === Çıkış koşulu ===
        if audio_done and frame_done:
            break

    # Son bir VAD pass yap
    log.info("VAD worker: tüm kaynaklar bitti, son VAD pass yapılıyor")
    audio_arr, win_start, win_end = await audio_buf.snapshot()
    if len(audio_arr) >= config.AUDIO_SAMPLE_RATE * 1.0:
        try:
            speech = await loop.run_in_executor(
                None, _detect_speech_segments, audio_arr, config.AUDIO_SAMPLE_RATE,
            )
            speech_abs = [(s + win_start, e + win_start) for s, e in speech]
            effective_start = max(win_start, last_emitted_end)
            raw_gaps = _gaps_from_speech(speech_abs, effective_start, win_end,
                                          config.MIN_GAP_SEC)
            all_gaps = []
            for gs, ge in raw_gaps:
                all_gaps.extend(_split_long_gap(gs, ge, config.MAX_GAP_CHUNK_SEC))

            # Son pass'ta safe_cutoff uygulamıyoruz — tüm boşluklar geçerli
            for gs, ge in all_gaps:
                gap_dur = ge - gs
                already = any(
                    max(0, min(ge, eg[1]) - max(gs, eg[0])) > 0.1
                    for eg in emitted_gaps
                )
                if already:
                    continue

                center = (gs + ge) / 2
                available = ge - gs

                frames = await frame_hist.get_window(center, config.FRAME_WINDOW_OFFSETS)
                if not frames:
                    continue

                keyframe = frames[len(frames) // 2]
                matched_idx, dist, known_text = await scene_gallery.match(keyframe)
                if matched_idx is not None:
                    log.info("Bilinen sahne #%d (Δ=%.2f) @ %.2fs → SUS: '%s'",
                             matched_idx, dist, center, known_text[:40])
                    emitted_gaps.append((gs, ge))
                    await context_ref.append(known_text)
                    continue

                ctx_snapshot = await context_ref.snapshot()
                is_first = (await scene_gallery.size()) == 0

                gap_item = GapItem(
                    video_time_start=gs,
                    video_time_end=ge,
                    video_time_center=center,
                    available_seconds=available,
                    frames=frames,
                    is_first=is_first,
                    context=ctx_snapshot,
                    wall_time=time.time(),
                )

                if gap_queue.full():
                    try:
                        dropped = gap_queue.get_nowait()
                        log.warning("Gap queue full, eski GapItem atıldı: t=%.2f",
                                    getattr(dropped, "video_time_center", 0))
                    except asyncio.QueueEmpty:
                        pass

                await gap_queue.put(gap_item)
                emitted_gaps.append((gs, ge))
                log.info("Boşluk → VLM (son pass): [%.2f-%.2f] (%.1fs), Δ_min=%.2f, first=%s",
                         gs, ge, available, dist, is_first)

        except Exception as e:
            log.error("VAD son pass hata: %s", e)

    await gap_queue.put(StreamEnded(reason="vad_eof"))
    log.info("VAD worker durdu")
