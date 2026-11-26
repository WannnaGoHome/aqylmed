"""Optional local ASR. Integrated VAD maps results back onto ORIGINAL audio time."""
import json
import threading
from pathlib import Path

from app.core.config import settings
from app.core.errors import ConfigurationError
from app.schemas.transcript_segment import TranscriptSegment
from app.services.audio_transcription_service import SpeechToTextProvider, STTResult


class FasterWhisperProvider(SpeechToTextProvider):
    name = "faster-whisper"
    supports_segments = True

    def __init__(self, model=None, *, engine=None):
        self.model = model or settings.faster_whisper_model
        self._engine = engine
        self._lock = threading.Lock()
        self.batch_size = settings.faster_whisper_batch_size
        self._batched = None

    def _load(self):
        if self._engine is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as exc:
                raise ConfigurationError("Установите requirements-whisper.txt для локального ASR.") from exc
            self._engine = WhisperModel(
                self.model, device=settings.faster_whisper_device,
                compute_type=settings.faster_whisper_compute_type,
                cpu_threads=settings.faster_whisper_cpu_threads, num_workers=1,
            )
        if self.batch_size > 1 and self._batched is None:
            from faster_whisper import BatchedInferencePipeline
            self._batched = BatchedInferencePipeline(model=self._engine)

    def _transcribe_once(self, path: Path) -> STTResult:
        # Keep lazy loading AND generator consumption under the same lock: shared GPU memory.
        with self._lock:
            self._load()
            options = dict(
                language=settings.faster_whisper_language or None,
                beam_size=settings.faster_whisper_beam_size,
                vad_filter=settings.faster_whisper_vad,
                vad_parameters=dict(
                    threshold=settings.faster_whisper_vad_threshold,
                    min_speech_duration_ms=0,
                    min_silence_duration_ms=settings.faster_whisper_min_silence_ms,
                    speech_pad_ms=settings.faster_whisper_speech_pad_ms,
                ),
                condition_on_previous_text=False,
                without_timestamps=False,
            )
            if self._batched is not None:
                if not settings.faster_whisper_vad:
                    raise ConfigurationError("Пакетный ASR требует VAD. Для сравнения без VAD задайте batch_size=1.")
                options["batch_size"] = self.batch_size
            iterator, info = (self._batched or self._engine).transcribe(str(path), **options)
            segments = []
            timestamp_adjustments = []
            for segment in iterator:
                if not segment.text.strip():
                    continue
                # Whisper can extend the last segment into its padded 30-second window.
                # Bound playback to the real recording; preserve text and diagnostic times.
                start = min(max(0.0, segment.start), info.duration)
                end = min(max(start, segment.end), info.duration)
                if (start, end) != (segment.start, segment.end):
                    timestamp_adjustments.append(dict(
                        segment_index=len(segments), original_start=segment.start,
                        original_end=segment.end, start=start, end=end))
                segments.append(TranscriptSegment(start=start, end=end, text=segment.text.strip()))
            # faster-whisper restores timestamps after VAD; never concatenate/reslice here.
            raw = dict(segments=[s.model_dump() for s in segments],
                       timestamp_adjustments=timestamp_adjustments, language=info.language,
                       language_probability=info.language_probability, duration=info.duration,
                       duration_after_vad=info.duration_after_vad,
                       device=settings.faster_whisper_device,
                       compute_type=settings.faster_whisper_compute_type, batch_size=self.batch_size)
            return STTResult(" ".join(s.text for s in segments), segments,
                             json.dumps(raw, ensure_ascii=False), info.duration, self.name, self.model)
