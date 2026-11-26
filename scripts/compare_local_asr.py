"""Local-only ASR comparison. Separate processes isolate model memory; no API calls.

Usage: .venv/bin/python scripts/compare_local_asr.py --output benchmark-results/asr-comparison
Reference-free runs measure performance and agreement, not transcription accuracy.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
CASES = ['AudioTranscript2.wav', 'consultation_01.wav']
PROFILES = [
    {'name': 'large-v3-vad', 'model': 'large-v3', 'vad': True},
    {'name': 'turbo-vad', 'model': 'large-v3-turbo', 'vad': True},
    {'name': 'turbo-no-vad', 'model': 'large-v3-turbo', 'vad': False},
]

def save(path, data):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2))
    temp.replace(path)


def worker(profile, output, repeat):
    from importlib.metadata import version
    from app.core.config import settings
    from app.services.faster_whisper_provider import FasterWhisperProvider
    from app.services.resource_metrics import ResourceSampler
    settings.faster_whisper_device = 'cpu'
    settings.faster_whisper_compute_type = 'int8'
    settings.faster_whisper_cpu_threads = 4
    settings.faster_whisper_batch_size = 1
    settings.faster_whisper_beam_size = 5
    settings.faster_whisper_vad = profile['vad']
    settings.faster_whisper_language = ''
    settings.llm_max_attempts = 1
    model_path = ROOT / 'storage/models' / profile['model']
    settings.faster_whisper_model = str(model_path)
    engine = FasterWhisperProvider(model=str(model_path))
    import psutil
    report = {'hardware': {'logical_cpus':psutil.cpu_count(),'physical_cpus':psutil.cpu_count(logical=False),'total_ram_bytes':psutil.virtual_memory().total}, 'profile': profile, 'repeat': repeat, 'runs': [], 'settings': {
        k: v for k, v in settings.model_dump().items() if k.startswith('faster_whisper_')},
        'model_path': str(model_path), 'packages': {k: version(k) for k in ['faster-whisper','ctranslate2','av','onnxruntime']},
        'python': sys.version, 'platform': platform.platform(),
        'accuracy_note': 'No verified reference: WER and medical accuracy unavailable. Language is model prediction.'}
    dest = output / (profile['name'] + '.json')
    start = time.perf_counter()
    with ResourceSampler() as load_memory:
        engine._load()
    report['model_load_seconds'] = time.perf_counter()-start
    report['model_load_memory'] = load_memory.as_dict()
    save(dest, report)
    for iteration in range(repeat):
        # Reverse case order on alternate passes to reduce order bias.
        for case in (CASES if iteration % 2 == 0 else list(reversed(CASES))):
            audio = ROOT / 'examples_audio' / case
            row = {'case':case, 'iteration':iteration, 'sha256':hashlib.sha256(audio.read_bytes()).hexdigest(),
                   'first_inference': not report['runs'], 'wer':None, 'api_cost_usd':0}
            swap_before = psutil.swap_memory()
            row['available_ram_before_bytes'] = psutil.virtual_memory().available
            cpu_start = time.process_time()
            start = time.perf_counter()
            with ResourceSampler() as memory:
                try:
                    result = engine.transcribe(audio)
                    raw = json.loads(result.raw_json)
                    elapsed = time.perf_counter()-start
                    row.update(status='ok', asr_seconds=elapsed, audio_seconds=result.duration_seconds,
                        rtf=elapsed/result.duration_seconds, language=raw['language'], language_probability=raw['language_probability'],
                        duration_after_vad=raw['duration_after_vad'], segment_count=len(result.segments),
                        characters=len(result.text), timestamp_adjustments=raw.get('timestamp_adjustments',[]),
                        timestamps_in_bounds=all(0<=s.start<=s.end<=result.duration_seconds for s in result.segments),
                        timestamps_ordered=all(a.start<=b.start for a,b in zip(result.segments,result.segments[1:])),
                        text_sha256=hashlib.sha256(result.text.encode()).hexdigest())
                    save(output / f"{profile['name']}-{audio.stem}-{iteration}-transcript.json", raw)
                except Exception as exc:
                    row.update(status='failed', error=repr(exc), asr_seconds=time.perf_counter()-start)
            row.update(memory.as_dict())
            row['cpu_seconds'] = time.process_time() - cpu_start
            swap_after = psutil.swap_memory()
            row['system_swap_in_bytes'] = swap_after.sin - swap_before.sin
            row['system_swap_out_bytes'] = swap_after.sout - swap_before.sout
            report['runs'].append(row)
            save(dest, report)
            print(json.dumps({'profile':profile['name'], **row},ensure_ascii=False),flush=True)
    return report


def summarize(output):
    from app.services.benchmark_service import wer
    reports = [json.loads(p.read_text()) for p in [output/(x['name']+'.json') for x in PROFILES] if p.exists()]
    summary = {'profiles':[], 'pairwise_disagreement':[], 'limitations':[
        'No manually verified references; disagreement between models is NOT WER accuracy.',
        'CPU-only local comparison, not a comparison with Groq cloud latency.',
        'VRAM unavailable. API fees zero; electricity and hardware costs not estimated.',
        'No guaranteed Kazakh sample; detected language is not a human label.',
        'Small sample, two unique recordings; no claim of clinical validation.',
        'RSS is absolute per process and sampled at 0.2s; first inference may initialize additional caches.']}
    for report in reports:
        rows=report['runs']; groups=[]
        for case in CASES:
            items=[r for r in rows if r['case']==case and r['status']=='ok']
            if not items:continue
            groups.append({'case':case,'n':len(items),'median_seconds':statistics.median(r['asr_seconds'] for r in items),
                'min_seconds':min(r['asr_seconds'] for r in items),'max_seconds':max(r['asr_seconds'] for r in items),
                'median_rtf':statistics.median(r['rtf'] for r in items),
                'peak_rss_bytes':max(r['peak_rss_bytes'] for r in items),
                'removed_silence_seconds':items[0]['audio_seconds']-items[0]['duration_after_vad'],
                'language':items[0]['language'],'repeat_text_identical':len({r['text_sha256'] for r in items})==1})
        summary['profiles'].append({'profile':report['profile'],'model_load_seconds':report['model_load_seconds'],'cases':groups})
    for case in CASES:
        texts={}
        for profile in PROFILES:
            path=output/f"{profile['name']}-{Path(case).stem}-0-transcript.json"
            if path.exists():texts[profile['name']]=' '.join(s['text'] for s in json.loads(path.read_text())['segments'])
        if 'large-v3-vad' in texts and 'turbo-vad' in texts:
            summary['pairwise_disagreement'].append({'case':case,'a':'large-v3-vad','b':'turbo-vad',
                'word_edit_ratio_relative_to_a':wer(texts['large-v3-vad'],texts['turbo-vad'])})
        if 'turbo-vad' in texts and 'turbo-no-vad' in texts:
            summary['pairwise_disagreement'].append({'case':case,'a':'turbo-no-vad','b':'turbo-vad',
                'word_edit_ratio_relative_to_a':wer(texts['turbo-no-vad'],texts['turbo-vad'])})
    save(output/'summary.json',summary)


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--repeat',type=int,default=2)
    parser.add_argument('--worker',type=int)
    args=parser.parse_args()
    if args.repeat < 1:parser.error('repeat must be positive')
    if args.worker is not None:
        worker(PROFILES[args.worker],args.output,args.repeat)
    else:
        args.output.mkdir(parents=True,exist_ok=False,mode=0o700)
        for i in range(len(PROFILES)):
            subprocess.run([sys.executable,str(Path(__file__).resolve()),'--output',str(args.output),'--repeat',str(args.repeat),'--worker',str(i)],check=True)
            summarize(args.output)
        print('Completed:',args.output/'summary.json',flush=True)
