#!/usr/bin/env python3
"""Русская озвучка фильма по субтитрам: SRT -> временная аудиодорожка -> (опц.) mux в видео.

Бэкенды (полностью бесплатные, локальные):
  silero — Silero TTS v5_ru (torch), голоса aidar/baya/kseniya/eugene/xenia;
           автоакцентёр + словарь правок ударений (stress_overrides.txt,
           формат `слово=слово+с_ударением`, акцентёр уважает '+').
  mms    — facebook/mms-tts-rus (transformers), один голос, ударения текстом
           не правятся (его токенизатор выбрасывает '+').

Запуск воркером из server.py (отдельный интерпретатор с torch, см. TTS_PYTHON в config.py):
  <tts_python> tts_dub.py --srt film.srt --video film.mkv --job-dir dub_output/<id> \
      [--backend silero] [--voice xenia] [--stress-file stress_overrides.txt] [--no-mux]
Статус пишется в <job-dir>/job.json, результат — audio.m4a и <stem>_dub_<backend>.<ext>.

Таймлайн/atempo-fit — по мотивам movie_dub/dub_all.py.
"""
import argparse
import contextlib
import hashlib
import json
import re
import subprocess
import time
import traceback
import wave
from pathlib import Path

import numpy as np

BACKENDS = ("silero", "mms")
SAMPLE_RATE = 24000  # дорожка собирается на 24 кГц, как в movie_dub


# --- словарь ударений -------------------------------------------------------

def load_stress_overrides(path=None):
    """Файл строк `слово=разметка` ('#' — комментарий). Ключи — lower-case."""
    overrides = {}
    if not path:
        return overrides
    p = Path(path)
    if not p.exists():
        return overrides
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        word, marked = line.split("=", 1)
        overrides[word.strip().lower()] = marked.strip()
    return overrides


_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё]+")


def apply_stress_overrides(text, overrides):
    if not overrides:
        return text

    def repl(m):
        word = m.group(0)
        marked = overrides.get(word.lower())
        if marked is None:
            return word
        if word[:1].isupper():
            marked = marked[:1].upper() + marked[1:]
        return marked

    return _WORD_RE.sub(repl, text)


# --- SRT --------------------------------------------------------------------

def parse_srt(path: Path):
    raw = path.read_text(encoding="utf-8-sig")
    pat = re.compile(
        r"(\d+)\s*\n(\d{2}):(\d{2}):(\d{2}),(\d{1,3})\s*-->\s*"
        r"(\d{2}):(\d{2}):(\d{2}),(\d{1,3})\s*\n(.*?)(?=\n\n|\Z)", re.S)

    def ts(h, m, s, ms):
        return (int(h) * 3600 + int(m) * 60 + int(s)) * 1000 + int(ms.ljust(3, "0"))

    out = []
    for cid, h1, m1, s1, ms1, h2, m2, s2, ms2, txt in pat.findall(raw):
        lines = [ln.strip() for ln in txt.strip().split("\n")]
        txt_clean = re.sub(r"<[^>]+>", " ", txt)
        lines = [re.sub(r"\s+", " ", ln).strip(" -–") for ln in txt_clean.split("\n")]
        lines = [ln for ln in lines if ln and re.search(r"[A-Za-zА-Яа-я0-9]", ln)]
        if lines:
            out.append({"id": int(cid),
                        "start": ts(h1, m1, s1, ms1), "end": ts(h2, m2, s2, ms2),
                        "lines": lines})
    return out


def split_cue(c):
    txt = " ".join(c["lines"])
    parts = [ln.strip(" -–.").strip() for ln in c["lines"] if ln.strip(" -–.")]
    if len(parts) >= 2 and ("-" in txt or "–" in txt):
        half = len(parts) // 2
        chunks = [("a", " ".join(parts[:half])), ("b", " ".join(parts[half:]))]
    else:
        chunks = [("s", " ".join(parts))]
    total_chars = sum(len(t) for _, t in chunks) or 1
    dur = c["end"] - c["start"]
    done_chars = 0
    for sub, t in chunks:
        t = t.strip()
        if not t:
            continue
        if t[-1].isalnum():
            t += "."
        s = c["start"] + int(dur * done_chars / total_chars)
        done_chars += len(t)
        e = c["start"] + int(dur * done_chars / total_chars) \
            if len(chunks) > 1 else c["end"]
        yield f"{c['id']}{sub}", t, s, e


# --- бэкенды (ленивые импорты torch/transformers) ---------------------------

def _write_wav(path: Path, audio_f32: np.ndarray, sr: int):
    try:
        import soundfile as sf
        sf.write(str(path), audio_f32, sr, subtype="PCM_16")
        return
    except ImportError:
        pcm = (np.clip(audio_f32, -1.0, 1.0) * 32767).astype(np.int16)
        with contextlib.closing(wave.open(str(path), "w")) as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            w.writeframes(pcm.tobytes())


class SileroBackend:
    name = "silero"

    def __init__(self, voice="xenia"):
        self.voice = voice
        self._model = None

    def _load(self):
        if self._model is None:
            import torch
            self._model, _ = torch.hub.load(
                repo_or_dir="snakers4/silero-models", model="silero_tts",
                language="ru", speaker="v5_ru", trust_repo=True)
        return self._model

    def synth(self, text, out_wav: Path, overrides=None):
        # '+' в разметке акцентёр уважает; без правок — его собственная разметка.
        text = apply_stress_overrides(text, overrides or {})
        audio = self._load().apply_tts(text=text, speaker=self.voice,
                                        sample_rate=48000,
                                        put_accent=True, put_yo=True)
        if isinstance(audio, (list, tuple)):
            audio = audio[0]
        _write_wav(out_wav, audio.detach().cpu().numpy(), 48000)


class MmsBackend:
    name = "mms"

    def __init__(self, voice=""):
        self.voice = voice  # у MMS один голос, параметр игнорируется
        self._model = None
        self._tokenizer = None

    def _load(self):
        if self._model is None:
            from transformers import AutoTokenizer, VitsModel
            self._model = VitsModel.from_pretrained("facebook/mms-tts-rus")
            self._tokenizer = AutoTokenizer.from_pretrained("facebook/mms-tts-rus")
        return self._model, self._tokenizer

    def synth(self, text, out_wav: Path, overrides=None):
        # overrides намеренно не применяем: токенизатор MMS их выбрасывает.
        import torch
        model, tokenizer = self._load()
        inputs = tokenizer(text, return_tensors="pt")
        with torch.no_grad():
            waveform = model(**inputs).waveform
        _write_wav(out_wav, waveform.squeeze().float().numpy(),
                   model.config.sampling_rate)


def make_backend(name, voice):
    if name == "silero":
        return SileroBackend(voice or "xenia")
    if name == "mms":
        return MmsBackend(voice)
    raise ValueError(f"неизвестный бэкенд: {name} (доступны: {', '.join(BACKENDS)})")


# --- сборка дорожки ---------------------------------------------------------

def _to_24k(src: Path, dst: Path):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src),
                    "-ar", str(SAMPLE_RATE), "-ac", "1", str(dst)], check=True)


def _read_pcm16(p: Path):
    with contextlib.closing(wave.open(str(p))) as w:
        return w.getframerate(), np.frombuffer(w.readframes(w.getnframes()),
                                                dtype=np.int16)


def build_track(srt_path: Path, work_dir: Path, backend, overrides=None,
                progress=None) -> Path:
    """SRT -> work_dir/audio.m4a. Кэш реплик — work_dir/cues/."""
    cues_dir = work_dir / "cues"
    cues_dir.mkdir(parents=True, exist_ok=True)
    overrides_hash = hashlib.sha1(
        json.dumps(overrides or {}, sort_keys=True).encode()).hexdigest()[:8]
    key_extra = f"{backend.name}|{getattr(backend, 'voice', '')}|{overrides_hash}"

    lines = [(key, t, s, e) for c in parse_srt(srt_path) for key, t, s, e in split_cue(c)]
    if not lines:
        raise RuntimeError("в субтитрах не нашлось реплик")
    if progress:
        progress(0, len(lines))

    for n, (key, text, s, e) in enumerate(lines, 1):
        h = hashlib.sha1(f"{key_extra}|{text}".encode()).hexdigest()[:16]
        out = cues_dir / f"{h}.wav"
        if not (out.exists() and out.stat().st_size > 1000):
            raw = cues_dir / f"{h}.raw.wav"
            last_err = None
            for att in range(3):
                try:
                    backend.synth(text, raw, overrides)
                    break
                except Exception as exc:  # noqa: BLE001 - воркер должен дожить до лога
                    last_err = exc
                    time.sleep(1 + att)
            else:
                raise RuntimeError(f"синтез упал на реплике {key}: {last_err}")
            _to_24k(raw, out)
            raw.unlink(missing_ok=True)
        if progress:
            progress(n, len(lines))

    total_ms = max(e for _, _, _, e in lines) + 2000
    base = np.zeros(total_ms * SAMPLE_RATE // 1000 + SAMPLE_RATE, dtype=np.float32)
    for key, text, s, e in lines:
        h = hashlib.sha1(f"{key_extra}|{text}".encode()).hexdigest()[:16]
        cand = cues_dir / f"{h}.wav"
        sr, raw_pcm = _read_pcm16(cand)
        assert sr == SAMPLE_RATE, cand
        seg = raw_pcm.astype(np.float32) / 32768
        win = e - s - 80
        if len(seg) / SAMPLE_RATE * 1000 > win > 0:
            ratio = min(len(seg) / SAMPLE_RATE * 1000 / win, 1.35)
            if ratio > 1.01:
                fix = cues_dir / f"{h}.fit.wav"
                if not fix.exists():
                    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(cand),
                                    "-filter:a", f"atempo={ratio:.3f}", str(fix)],
                                   check=True)
                _, raw_pcm = _read_pcm16(fix)
                seg = raw_pcm.astype(np.float32) / 32768
        pos = int(s) * SAMPLE_RATE // 1000
        end = min(len(base), pos + len(seg))
        if end > pos:
            base[pos:end] += seg[:end - pos]

    base = np.clip(base, -1.0, 1.0)[:total_ms * SAMPLE_RATE // 1000]
    tmp_wav = work_dir / "track.tmp.wav"
    with contextlib.closing(wave.open(str(tmp_wav), "w")) as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((base * 32767).astype(np.int16).tobytes())
    audio = work_dir / "audio.m4a"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(tmp_wav),
                    "-c:a", "aac", "-b:a", "128k", str(audio)], check=True)
    tmp_wav.unlink(missing_ok=True)
    return audio


def mux(video_path: Path, audio_path: Path, out_path: Path):
    subprocess.run(["ffmpeg", "-y", "-v", "error",
                    "-i", str(video_path), "-i", str(audio_path),
                    "-map", "0:v:0", "-map", "1:a:0",
                    "-c:v", "copy", "-c:a", "copy", str(out_path)], check=True)
    return out_path


# --- воркер -----------------------------------------------------------------

def _write_job(job_dir: Path, **fields):
    (job_dir / "job.json").write_text(
        json.dumps({"updated_at": time.time(), **fields}, ensure_ascii=False, indent=2),
        encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="SRT (+видео) -> русская озвучка")
    ap.add_argument("--srt", required=True)
    ap.add_argument("--job-dir", required=True)
    ap.add_argument("--video", default=None, help="если задан — после аудио делается mux")
    ap.add_argument("--backend", default="silero", choices=BACKENDS)
    ap.add_argument("--voice", default="")
    ap.add_argument("--stress-file", default=None)
    ap.add_argument("--no-mux", action="store_true")
    a = ap.parse_args()

    job_dir = Path(a.job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    base = {"backend": a.backend, "voice": a.voice,
            "srt": str(a.srt), "video": a.video}
    try:
        _write_job(job_dir, status="synth", stage="synth", done_cues=0,
                   total_cues=0, **base)
        overrides = load_stress_overrides(a.stress_file)

        def progress(done, total):
            _write_job(job_dir, status="synth", stage="synth",
                       done_cues=done, total_cues=total, **base)

        backend = make_backend(a.backend, a.voice)
        if a.backend == "silero" and not a.voice:
            a.voice = backend.voice
            base["voice"] = a.voice
        audio = build_track(Path(a.srt), job_dir, backend, overrides, progress)
        base["audio"] = audio.name

        dubbed = None
        if a.video and not a.no_mux:
            _write_job(job_dir, status="mux", stage="mux", **base)
            video = Path(a.video)
            ext = ".mp4" if video.suffix.lower() in (".mp4", ".m4v", ".mov") else ".mkv"
            dubbed = job_dir / f"{video.stem}_dub_{a.backend}{ext}"
            mux(video, audio, dubbed)
            base["video_dubbed"] = dubbed.name

        _write_job(job_dir, status="done", stage="done", **base)
        print("DONE", audio, dubbed or "")
    except Exception:
        _write_job(job_dir, status="error", stage="error",
                   error=traceback.format_exc()[-3000:], **base)
        raise


if __name__ == "__main__":
    main()
