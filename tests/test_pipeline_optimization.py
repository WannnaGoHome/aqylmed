import json
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.core.database import SessionLocal
from app.core.errors import AIResponseError
from app.models import UsageRecord
from app.schemas.transcript_segment import SpeakerTranscriptSegment
from app.services.consultation_service import ConsultationService
from app.services.faster_whisper_provider import FasterWhisperProvider
from app.services.gemini_ai_service import GeminiAIService
from tests.conftest import FakeAI, FakeSTT
from tests.test_services import FakeGeminiClient, GOOD


def segments():
    return [SpeakerTranscriptSegment(start=0, end=1, speaker="S0", text="Аллергии есть?"),
            SpeakerTranscriptSegment(start=12, end=12.3, speaker="S1", text="Нет.")]


def test_single_structured_call_and_original_data():
    data = json.loads(GOOD) | {"roles": ["doctor", "patient"]}
    client = FakeGeminiClient([json.dumps(data)])
    output, usage = GeminiAIService(client=client).generate_audio_output(segments())
    assert output.roles == ["doctor", "patient"]
    assert len(client.calls) == 1
    call = client.calls[0]
    assert "Аллергии есть?" in call["contents"] and "Нет." in call["contents"]
    assert "cleaned_text" not in call["contents"]
    assert call["config"].response_schema is not None
    assert call["config"].max_output_tokens == settings.llm_max_output_tokens


@pytest.mark.parametrize("roles", [[], ["doctor"], ["doctor", "patient", "unknown"]])
def test_role_count_mismatch_preserves_draft_without_guessing(roles):
    data = json.loads(GOOD) | {"roles": roles}
    data["medical_document"]["complaints"] = "Кашель"
    client = FakeGeminiClient([json.dumps(data)])
    output, usage = GeminiAIService(client=client).generate_audio_output(segments())
    assert output.roles == ["unknown", "unknown"]
    assert output.medical_document.complaints == "Кашель"
    assert any("соответствие ролей" in note for note in output.medical_document.missing_information)
    assert len(client.calls) == 1
    schema = client.calls[0]["config"].response_schema.model_json_schema()
    assert schema["properties"]["roles"]["minItems"] == 2
    assert schema["properties"]["roles"]["maxItems"] == 2
    assert '"segment_index":1' in client.calls[0]["contents"]


def test_context_overflow_does_not_silently_truncate(monkeypatch):
    monkeypatch.setattr(settings, "llm_max_input_chars", 1000)
    client = FakeGeminiClient([])
    with pytest.raises(AIResponseError, match="не был обрезан"):
        GeminiAIService(client=client).generate_consultation_output("медицинский факт " * 200)
    assert not client.calls


def test_truncated_output_is_not_accepted():
    client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **kw: SimpleNamespace(
        candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")], text=GOOD, usage_metadata=None)))
    with pytest.raises(AIResponseError, match="неполный документ"):
        GeminiAIService(client=client).generate_consultation_output("Нет аллергий")


def test_new_audio_never_saves_model_rewritten_transcript(tmp_path):
    path = tmp_path / "a.wav"
    path.touch()
    ai = FakeAI()
    with SessionLocal() as db:
        svc = ConsultationService(db, ai_service=ai, stt_service=FakeSTT(), diarization_resolved=True)
        for _ in range(3):
            c, _, transcript, doc, _ = svc.process_audio_consultation("P", "D", "d", str(path))
            assert transcript.cleaned_text is None
            assert c.raw_dialogue_text == transcript.full_text == "Здравствуйте что беспокоит Кашель три дня"
            assert transcript.role_separated_text.endswith("Пациент: Кашель три дня")
            assert "38,5" not in transcript.role_separated_text
            # Unsupported numeric dosage from fake output remains flagged, not grounded in an LLM rewrite.
            assert "500" in doc.validation_warnings
            assert svc.last_metrics["asr_seconds"] > 0
            assert svc.last_metrics["llm_seconds"] > 0
            assert svc.last_metrics["save_seconds"] > 0
            assert db.query(UsageRecord).filter_by(consultation_id=c.id, kind="llm").count() == 1
    assert ai.dialogue_calls == 0 and ai.output_calls == 3


def test_unknown_roles_preserve_text(tmp_path):
    path = tmp_path / "a.wav"
    path.touch()
    class Ambiguous(FakeAI):
        def generate_audio_output(self, segments, **kw):
            output, usage = super().generate_audio_output(segments, **kw)
            output.roles = ["unknown"] * len(segments)
            return output, usage
    with SessionLocal() as db:
        c, _, t, _, _ = ConsultationService(db, ai_service=Ambiguous(), stt_service=FakeSTT(),
                                            diarization_resolved=True).process_audio_consultation("P", "D", "d", str(path))
        assert t.role_separated_text.startswith("Не определено:")
        assert "1, 2" in t.cleanup_notes


def test_local_vad_parameters_and_original_timestamps(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "faster_whisper_batch_size", 1)
    monkeypatch.setattr(settings, "faster_whisper_vad", True)
    calls = []
    class Engine:
        def transcribe(self, path, **options):
            calls.append(options)
            return iter([SimpleNamespace(start=12.0, end=12.3, text=" Нет. ")]), SimpleNamespace(
                language="ru", language_probability=.98, duration=15., duration_after_vad=.9)
    path = tmp_path / "a.wav"
    path.touch()
    result = FasterWhisperProvider(engine=Engine()).transcribe(path)
    assert result.segments[0].start == 12.0 and result.segments[0].end == 12.3
    assert result.text == "Нет." and result.duration_seconds == 15
    assert calls[0]["vad_parameters"]["min_speech_duration_ms"] == 0
    assert calls[0]["vad_parameters"]["speech_pad_ms"] >= 400
    assert calls[0]["vad_filter"] is True
    assert json.loads(result.raw_json)["duration_after_vad"] == .9


def test_local_asr_has_no_api_charge():
    from app.services.usage_service import UsageService
    with SessionLocal() as db:
        assert UsageService(db).record_stt(None, "faster-whisper", "whisper-large-v3", 60) == 0


def test_manifest_checks_inputs_before_starting_paid_work(tmp_path):
    from app.services.pipeline_benchmark import run_comparison
    manifest = tmp_path / "m.json"
    manifest.write_text(json.dumps(dict(cases=[dict(audio="absent.wav", language="ru")],
                                       profiles=[dict(pipeline="optimized", stt="groq")])) )
    with pytest.raises(FileNotFoundError):
        run_comparison(manifest, tmp_path / "report")
    assert not (tmp_path / "report").exists()


def test_legacy_is_explicit_and_keeps_two_calls_for_comparison(tmp_path):
    path = tmp_path / "a.wav"
    path.touch()
    ai = FakeAI()
    with SessionLocal() as db:
        svc = ConsultationService(db, ai_service=ai, stt_service=FakeSTT(), diarization_resolved=True,
                                  benchmark_legacy=True)
        _, _, transcript, _, _ = svc.process_audio_consultation("P", "D", "d", str(path))
        assert transcript.cleaned_text is not None
        assert ai.dialogue_calls == 1 and ai.output_calls == 1
        assert svc.last_metrics["llm_seconds"] > 0


def test_benchmark_worker_collects_repeated_pipeline_results(tmp_path, monkeypatch):
    import os
    for key in ("DATABASE_URL", "DELETE_AUDIO_AFTER_PROCESSING", "EMAIL_NOTIFICATIONS_ENABLED",
                "MONTHLY_API_BUDGET_USD", "DIARIZATION_ENABLED"):
        monkeypatch.setenv(key, os.environ.get(key, ""))
    monkeypatch.setattr(settings, "diarization_enabled", False)
    import app.services.audio_transcription_service as asr
    import app.services.gemini_ai_service as llm
    from app.services.pipeline_benchmark import worker
    import app.services.resource_metrics as resources
    class Sampler:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            self.elapsed = .01
        def as_dict(self):
            return dict(peak_rss_bytes=100, peak_vram_bytes=None)
    monkeypatch.setattr(resources, "ResourceSampler", Sampler)
    monkeypatch.setattr(asr, "build_stt_provider", lambda *a: None)
    monkeypatch.setattr(asr, "AudioTranscriptionService", lambda *a: FakeSTT())
    monkeypatch.setattr(llm, "GeminiAIService", lambda **kw: FakeAI())
    monkeypatch.setattr(FakeAI, "model", "test-model", raising=False)
    path = tmp_path / "a.wav"
    path.touch()
    ref = tmp_path / "reference.txt"
    ref.write_text("Здравствуйте что беспокоит Кашель три дня")
    report = tmp_path / "profile.json"
    worker(dict(profile=dict(pipeline="optimized", stt="groq"), diarization=False, repeat=3,
                cases=[dict(audio=str(path), reference=str(ref), language="ru", terms=["кашель"])]), report)
    runs = json.loads(report.read_text())["runs"]
    assert len(runs) == 3 and all(r["status"] == "draft_created" for r in runs)
    assert all(r["llm_logical_calls"] == 1 and r["wer"] == 0 for r in runs)
    assert all(r["api_cost_usd"] > 0 and r["peak_vram_bytes"] is None for r in runs)
    assert runs[0]["cold_start"] and not runs[1]["cold_start"]
    assert len(list(tmp_path.glob("profile-review-*.json"))) == 3


def test_benchmark_metrics_keep_decimal_and_word_boundaries():
    from app.services.benchmark_service import wer, terms_recall
    assert wer("Жөтел. Температура 38,5!", "жөтел температура 38.5") == 0
    assert terms_recall(["5 мг", "500 мг", "боль"], "500 мг, больной") == (1, 3)


def test_resource_sampler_smoke():
    pytest.importorskip("psutil")
    from app.services.resource_metrics import ResourceSampler
    with ResourceSampler() as sampler:
        buffer = bytearray(1024 * 1024)
    assert len(buffer) > 0 and sampler.peak_rss_bytes > 0
    assert sampler.samples >= 2 and sampler.elapsed >= 0


def test_batched_provider_consumes_generator_under_lock(tmp_path, monkeypatch):
    import sys
    class Batch:
        def __init__(self, model):
            self.model = model
        def transcribe(self, path, **kw):
            assert kw["batch_size"] == 4 and kw["without_timestamps"] is False
            def generate():
                assert provider._lock.locked()
                yield SimpleNamespace(start=22.0, end=22.2, text="Иә.")
            return generate(), SimpleNamespace(language="kk", language_probability=.9,
                                               duration=30., duration_after_vad=2.)
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(BatchedInferencePipeline=Batch))
    monkeypatch.setattr(settings, "faster_whisper_batch_size", 4)
    monkeypatch.setattr(settings, "faster_whisper_vad", True)
    provider = FasterWhisperProvider(engine=object())
    path = tmp_path / "audio.wav"
    path.touch()
    for _ in range(2):
        result = provider.transcribe(path)
        assert result.segments[0].start == 22 and result.text == "Иә."
    monkeypatch.setattr(settings, "faster_whisper_vad", False)
    from app.core.errors import ConfigurationError
    with pytest.raises(ConfigurationError, match="требует VAD"):
        provider.transcribe(path)


def test_local_asr_admin_status_does_not_require_api_key(monkeypatch, tmp_path):
    from app.api.admin import system_info
    import importlib.util
    monkeypatch.setattr(settings, 'stt_provider', 'faster-whisper')
    monkeypatch.setattr(settings, 'faster_whisper_model', str(tmp_path))
    monkeypatch.setattr(importlib.util, 'find_spec', lambda name: object())
    assert system_info()['stt_configured'] is False
    (tmp_path / 'model.bin').touch()
    status = system_info()
    assert status['stt_configured'] is True
    assert status['stt_key_configured'] is False
    assert status['stt_model'] == str(tmp_path)


def test_local_asr_bounds_padded_final_segment_and_preserves_text(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "faster_whisper_batch_size", 1)
    class Engine:
        def transcribe(self, path, **options):
            return iter([SimpleNamespace(start=171.96, end=201.94, text="Конец фразы.")]), SimpleNamespace(
                language="ru", language_probability=.99, duration=172.8426875, duration_after_vad=150.)
    path = tmp_path / "a.wav"
    path.touch()
    result = FasterWhisperProvider(engine=Engine()).transcribe(path)
    assert result.segments[0].start == 171.96
    assert result.segments[0].end == result.duration_seconds
    assert result.text == "Конец фразы."
    assert json.loads(result.raw_json)["timestamp_adjustments"][0]["original_end"] == 201.94


def test_mismatched_roles_finish_as_reviewable_draft(tmp_path):
    path = tmp_path / 'phone.wav'
    path.touch()
    client = FakeGeminiClient([json.dumps(json.loads(GOOD) | {'roles': ['doctor']})])
    with SessionLocal() as db:
        service = ConsultationService(db, ai_service=GeminiAIService(client=client),
                                      stt_service=FakeSTT(), diarization_resolved=True)
        c, _, transcript, doc, memo = service.process_audio_consultation('P', 'D', 'd', str(path))
        assert c.status == 'draft_created'
        assert c.confirmed_at is None
        assert transcript.full_text == 'Здравствуйте что беспокоит Кашель три дня'
        assert transcript.role_separated_text == 'Не определено: Здравствуйте, что беспокоит?\nНе определено: Кашель три дня'
        assert '1, 2' in transcript.cleanup_notes
        assert 'неопределённой ролью' in doc.validation_warnings
        assert memo is not None
        assert len(client.calls) == 1
