"""Isolated baseline/optimized experiments; outputs never touch the application database.

Run via `python -m app.cli benchmark-pipeline --manifest ... --output ...`.
Each profile runs in a fresh process, reuses its ASR model for subsequent consultations,
and writes real drafts for clinical review alongside machine-readable measurements.
"""
import json
import os
import platform
import subprocess
import sys
import tempfile
import statistics
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def run_comparison(manifest_path: Path, output_dir: Path):
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not manifest.get("cases") or not manifest.get("profiles"):
        raise ValueError("Manifest requires nonempty cases and profiles")
    repeat = manifest.get("repeat", 3)
    if not isinstance(repeat, int) or not 1 <= repeat <= 100:
        raise ValueError("repeat must be between 1 and 100")
    base = manifest_path.resolve().parent
    # Validate every file before making any billable call.
    for case in manifest["cases"]:
        if not case.get("audio"):
            raise ValueError("case.audio is required")
        if case.get("language") not in {"ru", "kk", "mixed"}:
            raise ValueError("case.language must be ru, kk or mixed")
        for key in ("audio", "reference"):
            if case.get(key):
                case[key] = str((base / case[key]).resolve())
                if not Path(case[key]).is_file():
                    raise FileNotFoundError(case[key])
    for profile in manifest["profiles"]:
        if profile["pipeline"] not in {"baseline", "optimized"}:
            raise ValueError("pipeline must be baseline or optimized")
        if profile["stt"].split(":", 1)[0] not in {"groq", "openai", "faster-whisper"}:
            raise ValueError("Unsupported STT provider")
        overrides = profile.get("settings", {})
        if any(not key.startswith("faster_whisper_") for key in overrides):
            raise ValueError("Only faster_whisper_* settings can be overridden")
    output_dir.mkdir(parents=True, exist_ok=False, mode=0o700)
    results = []
    for index, profile in enumerate(manifest["profiles"]):
        # New interpreter isolates memory peaks and model caches between profiles.
        job = dict(profile=profile, cases=manifest["cases"], repeat=repeat,
                   diarization=manifest.get("diarization", False))
        job_path = output_dir / f"job-{index}.json"
        job_path.write_text(json.dumps(job, ensure_ascii=False), encoding="utf-8")
        report = output_dir / f"profile-{index}.json"
        process = subprocess.run([sys.executable, "-m", __name__, str(job_path), str(report)], check=False)
        if report.exists():
            results.append(json.loads(report.read_text(encoding="utf-8")))
        else:
            results.append(dict(profile=profile, error=f"Worker exited {process.returncode}"))
    (output_dir / "comparison.json").write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return results


def worker(job, report_path):
    # Set BEFORE importing config/database; never modify the user's DB or delete input audio.
    with tempfile.TemporaryDirectory(prefix="aqyl_benchmark_") as tmp:
        os.environ.update(DATABASE_URL=f"sqlite:///{tmp}/benchmark.db", DELETE_AUDIO_AFTER_PROCESSING="false",
                          EMAIL_NOTIFICATIONS_ENABLED="false", MONTHLY_API_BUDGET_USD="0",
                          DIARIZATION_ENABLED=str(bool(job["diarization"])).lower())
        from app.core.config import settings
        for key, value in job["profile"].get("settings", {}).items():
            if key not in type(settings).model_fields or not key.startswith("faster_whisper_"):
                raise ValueError(f"Unsupported setting {key}")
        validated = type(settings)(**(settings.model_dump() | job["profile"].get("settings", {})))
        for key in job["profile"].get("settings", {}):
            setattr(settings, key, getattr(validated, key))
        from app.core.database import Base, SessionLocal, engine
        from app.models import UsageRecord
        from app.services.audio_transcription_service import AudioTranscriptionService, build_stt_provider
        from app.services.benchmark_service import wer, terms_recall
        from app.services.consultation_service import ConsultationService
        from app.services.gemini_ai_service import GeminiAIService
        from app.services.resource_metrics import ResourceSampler
        Base.metadata.create_all(engine)
        profile = job["profile"]
        provider, _, model = profile["stt"].partition(":")
        stt = AudioTranscriptionService(build_stt_provider(provider, model or None))
        legacy = profile["pipeline"] == "baseline"
        ai = GeminiAIService(benchmark_legacy=legacy)
        packages = {}
        for name in ("faster-whisper", "ctranslate2", "google-genai", "psutil"):
            try:
                packages[name] = version(name)
            except PackageNotFoundError:
                packages[name] = None
        report = dict(profile=profile, environment=dict(python=sys.version, platform=platform.platform(),
                      cpu=platform.processor(), packages=packages, llm_model=ai.model,
                      diarization=job["diarization"], local_asr={k: v for k, v in settings.model_dump().items()
                                                            if k.startswith("faster_whisper_")}), runs=[])
        for iteration in range(job["repeat"]):
            for case_index, case in enumerate(job["cases"]):
                row = dict(case=case.get("id", str(case_index)), language=case["language"],
                           iteration=iteration, cold_start=(iteration == 0 and case_index == 0))
                with SessionLocal() as db:
                    svc = ConsultationService(db, ai_service=ai, stt_service=stt, benchmark_legacy=legacy)
                    with ResourceSampler() as memory:
                        try:
                            c, _, transcript, doc, memo = svc.process_audio_consultation(
                                "Benchmark", "Benchmark", "benchmark", case["audio"])
                            row["status"] = c.status
                            row["wer"] = wer(Path(case["reference"]).read_text(encoding="utf-8"), transcript.full_text) if case.get("reference") else None
                            row["terms"] = terms_recall(case.get("terms", []), transcript.full_text)
                            records = db.query(UsageRecord).filter_by(consultation_id=c.id).all()
                            row["api_cost_usd"] = sum(r.cost_usd for r in records)
                            row["llm_logical_calls"] = sum(r.kind == "llm" for r in records)
                            row["input_tokens"] = sum(r.input_tokens or 0 for r in records)
                            row["output_tokens"] = sum(r.output_tokens or 0 for r in records)
                            # Separate review artifact; reports contain no patient transcript.
                            review = dict(transcript=transcript.full_text, roles=transcript.role_separated_text,
                                          document={key: getattr(doc, key) for key in (
                                              "complaints", "anamnesis", "symptoms_duration", "examination",
                                              "diagnosis", "treatment_plan", "recommendations", "missing_information")},
                                          memo=memo.memo_text, raw_asr=json.loads(transcript.raw_response_json or "{}"),
                                          notes=transcript.cleanup_notes, human_review=None)
                            review_path = report_path.with_name(f"{report_path.stem}-review-{iteration}-{case_index}.json")
                            review_path.write_text(json.dumps(review, ensure_ascii=False, indent=2), encoding="utf-8")
                        except Exception as exc:
                            row.update(status="failed", error_type=type(exc).__name__)
                        finally:
                            row.update(svc.last_metrics)
                    row.update(memory.as_dict())
                    row["wall_seconds"] = memory.elapsed
                report["runs"].append(row)
                report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        warm = [r for r in report["runs"] if r.get("status") == "draft_created" and not r["cold_start"]]
        report["warm_summary"] = {
            "successful_runs": len(warm),
            "failed_runs": sum(r.get("status") != "draft_created" for r in report["runs"]),
            "median_seconds": {key: statistics.median(r[key] for r in warm) if warm else None
                               for key in ("asr_seconds", "llm_seconds", "save_seconds", "total_seconds")},
        }
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        engine.dispose()


if __name__ == "__main__":
    worker(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")), Path(sys.argv[2]))
