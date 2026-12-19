#!/usr/bin/env python3
"""Версия локального видео без мата: аудиодорожка -> Whisper (word-timestamps)
-> интервалы матных слов -> ffmpeg volume-mute только этих мест -> mux (*_clean).

Зачем не по субтитрам: в сабах мат часто уже запикан/переведен эвфемизмами,
а соседнего .srt может не быть вовсе. Поэтому источник правды — сама
аудиодорожка: транскрибируем выбранную (русскую) дорожку Whisper'ом
с таймингами по словам и глушим только совпавшие по словарю слова.
SRT — лишь fallback, если Whisper недоступен.

Бэкенды распознавания (ленивые импорты, воркер запускается на CENSOR_PYTHON,
по умолчанию — том же интерпретаторе с torch, что и TTS: transformers):
  faster-whisper — если установлен (быстрее на CPU, int8);
  transformers   — openai/whisper-<model> через pipeline, torch CPU.

Запуск воркером из server.py:
  <censor_python> censor.py --video film.mkv --job-dir censor_output/<id> \
      [--model small] [--language ru] [--backend auto] [--pad 0.15] \
      [--srt film.srt] [--profanity-file profanity.txt] [--no-whisper]

Статус пишется в <job-dir>/job.json (stages: transcribe/mux/done/error),
рядом лежат words.json (вся транскрипция по словам), hits.json (только мат)
и intervals.json (смердженные интервалы мьюта) — родителям/себе на проверку.
Результат: <stem>_clean.<ext> (видео copy, аудио перекодировано в AAC с мьютами).
"""
import argparse
import json
import re
import subprocess
import time
import traceback
from pathlib import Path

# --- словарь мата -----------------------------------------------------------
# Паттерны — fullmatch по нормализованному токену (lower-case, ё->е, только буквы).
# Русские корни перечислены с допустимыми окончаниями там, где стем цепляет
# безобидные слова (мудрый ≠ мудак, хулиган не начинается с «хуй»).
DEFAULT_PATTERNS = [
    # RU
    r"(?:на|по)?хуй\w*",                # хуй, хуйня, нахуй, похуй
    r"(?:за|на|рас|о)?хуя\w*",          # хуячить, захуярить
    r"охуе\w*|ахуе\w*",                 # охуеть/охуел, ахуеть
    r"(?:с|ис|на|за|по|от|вы|рас)?пизд\w*",  # спиздить, распиздяй...
    r"(?:на|за|по|об|рас|от|при|съ|пере)?еб\w*",  # ебать, наеб..., заебал, еблан
    r"бля\w*",                          # блядь, бляха, блядство
    r"сука|суки|суку|сукой|сукин\w*|суч\w*",      # сука..., сучка, сучонок
    r"муд(?:ак\w*|а|а\w*|я|ю|е|и|ей|ям|ями|ё|е\w*)",  # мудак, муда (но НЕ мудрый)
    r"долбо\w*",                        # долбоёб, долбоящер
    r"пидор\w*|пидр\w*|педер\w*",       # оскорбление
    r"шлю\w*",                          # шлюха
    # EN (оригинальные дорожки)
    r"fuck\w*|motherfuck\w*",
    r"shit(?:s|ty|ting|ted)?",
    r"bitch\w*",
    r"asshole\w*",
    r"dick(?:s|head\w*|)?",
    r"pussy\w*",
    r"bastard\w*",
    r"whore\w*|slut\w*",
    r"nigger\w*|nigga\w*",
]

_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё]+")


_DEVOICE = str.maketrans("бвгджз", "пфктшс")


def normalize_token(word):
    """lower-case, ё->е и оглушение звонких согласных (б->п, д->т, з->с...):
    Whisper в шуме/под музыку часто пишет мат оглушённым — напр. «спиздили»
    как «спистили» (05:08 в «Большом куше», дубляж Гоблина). Паттерны
    прогоняются через то же оглушение в compile_patterns, так что матч
    с обеих сторон симметричен."""
    return word.strip().lower().replace("ё", "е").translate(_DEVOICE)


def compile_patterns(extra_file=None):
    """Встроенные паттерны + строки из profanity.txt (regex на токен, '#'-комментарии)."""
    pats = list(DEFAULT_PATTERNS)
    if extra_file:
        p = Path(extra_file)
        if p.exists():
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    pats.append(line)
    return [re.compile(p.translate(_DEVOICE)) for p in pats]


def is_profane(token, compiled):
    t = normalize_token(token)
    return any(p.fullmatch(t) for p in compiled)


# --- интервалы --------------------------------------------------------------

def merge_intervals(intervals, pad=0.15, gap=0.3):
    """[(start,end)] -> с паддингом и склейкой близких в один мьют."""
    ivs = sorted((max(0.0, s - pad), e + pad) for s, e in intervals)
    out = []
    for s, e in ivs:
        if out and s <= out[-1][1] + gap:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out


def profanity_hits(words, compiled):
    """words: [{'word','start','end'}] -> только матные с таймингами."""
    hits = []
    for w in words:
        for tok in _WORD_RE.findall(w["word"]):
            if is_profane(tok, compiled):
                hits.append({"word": tok, "start": round(float(w["start"]), 3),
                             "end": round(float(w["end"]), 3)})
                break
    return hits


# --- SRT fallback -----------------------------------------------------------

def parse_srt(path: Path):
    raw = path.read_text(encoding="utf-8-sig")
    pat = re.compile(
        r"(\d+)\s*\n(\d{2}):(\d{2}):(\d{2}),(\d{1,3})\s*-->\s*"
        r"(\d{2}):(\d{2}):(\d{2}),(\d{1,3})\s*\n(.*?)(?=\n\n|\Z)", re.S)

    def ts(h, m, s, ms):
        return ((int(h) * 3600 + int(m) * 60 + int(s)) * 1000 + int(ms.ljust(3, "0"))) / 1000.0

    out = []
    for cid, h1, m1, s1, ms1, h2, m2, s2, ms2, txt in pat.findall(raw):
        clean = re.sub(r"<[^>]+>", " ", txt)
        out.append({"id": int(cid), "start": ts(h1, m1, s1, ms1),
                    "end": ts(h2, m2, s2, ms2), "text": " ".join(clean.split())})
    return out


def srt_intervals(srt_path, compiled):
    """Матная РЕПЛИКА целиком (SRT не знает позицию слова внутри реплики)."""
    words, ivs = [], []
    for cue in parse_srt(Path(srt_path)):
        toks = _WORD_RE.findall(cue["text"])
        words.extend({"word": t, "start": cue["start"], "end": cue["end"]} for t in toks)
        if any(is_profane(t, compiled) for t in toks):
            ivs.append((cue["start"], cue["end"]))
    return words, ivs


# --- аудио / выбор дорожки --------------------------------------------------

def probe_audio_streams(video: Path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(video)],
        check=True, capture_output=True, text=True).stdout
    streams = [s for s in json.loads(out).get("streams", []) if s.get("codec_type") == "audio"]
    if not streams:
        raise RuntimeError(f"в {video} нет аудиодорожек")
    for s in streams:
        lang = str((s.get("tags") or {}).get("language", "")).lower()
        if lang in ("rus", "russian", "ru"):
            return s
    return streams[0]


def extract_asr_wav(video: Path, stream_index: int, dst: Path):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(video),
                    "-map", f"0:{stream_index}", "-ac", "1", "-ar", "16000", str(dst)],
                   check=True)
    return dst


def video_duration(video: Path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(video)], check=True, capture_output=True, text=True).stdout
    return float(out.strip() or 0)


# --- Whisper ----------------------------------------------------------------

def transcribe_fw(wav: Path, model_name, language, progress=None):
    from faster_whisper import WhisperModel
    model = WhisperModel(model_name, device="cpu", compute_type="int8")
    segments, _info = model.transcribe(
        str(wav), language=language or None, word_timestamps=True, vad_filter=False)
    words = []
    for seg in segments:
        for w in (seg.words or []):
            words.append({"word": w.word.strip(), "start": float(w.start), "end": float(w.end)})
        if progress:
            progress(seg.end)
    return words


def transcribe_tf(wav: Path, model_name, language, progress=None):
    import torch
    from transformers import pipeline
    repo = model_name if "/" in model_name else f"openai/whisper-{model_name}"
    pipe = pipeline("automatic-speech-recognition", model=repo,
                    torch_dtype=torch.float32, device=-1)
    kwargs = {"chunk_length_s": 30, "stride_length_s": 5, "return_timestamps": "word"}
    if language:
        kwargs["generate_kwargs"] = {"language": language}
    result = pipe(str(wav), **kwargs)
    words = []
    for ch in result.get("chunks", []):
        start, end = ch.get("timestamp") or (0.0, 0.0)
        for tok in str(ch.get("text", "")).split() or [""]:
            words.append({"word": tok, "start": float(start or 0.0), "end": float(end or 0.0)})
    return words


def transcribe(wav: Path, model_name, language, backend, progress=None):
    """-> (words, used_backend, errors). Пробуем по порядку, падаем в SRT у вызывающего."""
    errors = []
    order = []
    if backend in ("auto", "faster-whisper"):
        order.append(("faster-whisper", transcribe_fw))
    if backend in ("auto", "transformers"):
        order.append(("transformers", transcribe_tf))
    for name, fn in order:
        try:
            return fn(wav, model_name, language, progress), name, errors
        except Exception as exc:  # noqa: BLE001 - пробуем следующий бэкенд
            errors.append(f"{name}: {exc.__class__.__name__}: {str(exc)[:300]}")
    return None, None, errors


# --- mux --------------------------------------------------------------------

def mute_expression(intervals):
    """ffmpeg volume-выражение: 0 внутри интервалов, 1 везде. Капсулируем запятые для парсера фильтров."""
    terms = "+".join(f"between(t\\,{s:.3f}\\,{e:.3f})" for s, e in intervals)
    return f"if({terms}\\,0\\,1)"


def mux_censored(video: Path, audio_index: int, intervals, out_path: Path):
    filt = f"[0:{audio_index}]volume=volume='{mute_expression(intervals)}':eval=frame[aout]"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(video),
           "-filter_complex", filt, "-map", "0:v:0", "-map", "[aout]",
           "-c:v", "copy", "-c:a", "aac", "-b:a", "160k"]
    if out_path.suffix.lower() == ".mp4":
        cmd += ["-movflags", "+faststart"]
    cmd.append(str(out_path))
    subprocess.run(cmd, check=True)


# --- воркер -----------------------------------------------------------------

def _write_job(job_dir: Path, **fields):
    (job_dir / "job.json").write_text(
        json.dumps({"updated_at": time.time(), **fields}, ensure_ascii=False, indent=2),
        encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="Локальное видео -> версия без мата (Whisper-цензор)")
    ap.add_argument("--video", required=True)
    ap.add_argument("--job-dir", required=True)
    ap.add_argument("--model", default="small")
    ap.add_argument("--language", default="")
    ap.add_argument("--backend", default="auto", choices=["auto", "faster-whisper", "transformers"])
    ap.add_argument("--pad", type=float, default=0.15)
    ap.add_argument("--srt", default=None)
    ap.add_argument("--profanity-file", default=None)
    ap.add_argument("--no-whisper", action="store_true", help="только SRT-fallback (тесты)")
    a = ap.parse_args()

    video = Path(a.video)
    job_dir = Path(a.job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    base = {"video": str(video), "model": a.model, "language": a.language or None,
            "srt": a.srt}
    try:
        compiled = compile_patterns(a.profanity_file)
        stream = probe_audio_streams(video)
        audio_index = int(stream["index"])
        base["audio_stream"] = audio_index
        base["audio_language"] = (stream.get("tags") or {}).get("language")

        words, source, intervals = None, None, None
        errors = []
        if not a.no_whisper:
            _write_job(job_dir, status="transcribe", stage="transcribe", **base)
            wav = extract_asr_wav(video, audio_index, job_dir / "asr.wav")
            dur = video_duration(video) or 0

            def progress(pos):
                _write_job(job_dir, status="transcribe", stage="transcribe",
                           done_sec=round(pos, 1), total_sec=round(dur, 1) if dur else None, **base)

            words, used_backend, errors = transcribe(wav, a.model, a.language, a.backend, progress)
            wav.unlink(missing_ok=True)
            if words is not None:
                source = f"whisper:{used_backend}"
                hits = profanity_hits(words, compiled)
                intervals = merge_intervals([(h["start"], h["end"]) for h in hits], a.pad)
            else:
                base["whisper_errors"] = errors
        if intervals is None:
            if not a.srt:
                raise RuntimeError(f"Whisper недоступен ({errors}), а SRT не задан")
            words, raw_ivs = srt_intervals(a.srt, compiled)
            hits = profanity_hits(
                [{"word": w["word"], "start": w["start"], "end": w["end"]} for w in words], compiled)
            # SRT знает только реплику целиком: глушим её целиком.
            intervals = merge_intervals(raw_ivs, a.pad)
            source = "srt"
        else:
            hits = profanity_hits(words, compiled)

        (job_dir / "words.json").write_text(
            json.dumps(words, ensure_ascii=False, indent=1), encoding="utf-8")
        (job_dir / "hits.json").write_text(
            json.dumps(hits, ensure_ascii=False, indent=2), encoding="utf-8")
        (job_dir / "intervals.json").write_text(
            json.dumps([[round(s, 3), round(e, 3)] for s, e in intervals], indent=2),
            encoding="utf-8")
        base.update({"source": source, "total_words": len(words),
                     "hits": len(hits), "mutes": len(intervals)})

        ext = video.suffix.lower()
        if ext not in (".mp4", ".mkv", ".m4v", ".mov"):
            ext = ".mkv"
        censored = job_dir / f"{video.stem}_clean{ext}"
        _write_job(job_dir, status="mux", stage="mux", **base)
        if intervals:
            mux_censored(video, audio_index, intervals, censored)
        else:
            import shutil
            shutil.copy2(video, censored)
        base["video_clean"] = censored.name
        _write_job(job_dir, status="done", stage="done", **base)
        print("DONE", censored, f"hits={len(hits)} mutes={len(intervals)} source={source}")
    except Exception:
        _write_job(job_dir, status="error", stage="error",
                   error=traceback.format_exc()[-3000:], **base)
        raise


if __name__ == "__main__":
    main()
