"""How well the worker finds the borders of real phrases, on recordings with known turns.

    python scripts/measure-vad.py ../AI-Manager/apps/web/public ../AI-Manager/apps/web/lib/demo-audio.generated.json

Each turn is played alone, as the worker hears a caller, in telephone conditions. Needs ffmpeg and
requirements-voice.txt. Synthetic demo voices: the numbers compare settings, they are not a field result."""

import json
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from voice_gateway import audio  # noqa: E402

PHONE = "highpass=f=300,lowpass=f=3400,aresample=8000"
CONDITIONS = (("чистый звук", "", 8, 1.0), ("8 кГц", PHONE, 40, 1.0), ("8 кГц, тихо", PHONE, 40, 0.3), ("8 кГц, шумно", PHONE, 200, 1.0))


def phrases(pcm, silence_ms):
    """The same start and end rules as CallSession._listen."""
    vad, found, run, silent, start, last = audio.make_vad("webrtc"), [], 0, 0, None, 0
    for i in range(0, len(pcm) - audio.FRAME_BYTES, audio.FRAME_BYTES):
        voiced, now = vad(pcm[i:i + audio.FRAME_BYTES]), audio.duration_ms(pcm[:i])
        if start is None:
            run = run + 1 if voiced else 0
            if run >= 3:
                start, silent, last = now - 40, 0, now
        elif voiced:
            silent, last = 0, now + audio.FRAME_MS
        else:
            silent += audio.FRAME_MS
            if silent >= silence_ms:
                found.append((start, last))
                start, run = None, 0
    return found + ([(start, last)] if start is not None else [])


def main(public, meta):
    recordings, noise = json.loads(Path(meta).read_text()), np.random.default_rng(1)
    for label, chain, level, gain in CONDITIONS:
        for silence in (500, 700):
            whole = split = missed = total = 0
            for item in recordings.values():
                command = ["ffmpeg", "-v", "error", "-i", str(Path(public) / item["audioUrl"].lstrip("/")), *(["-af", chain] if chain else []),
                           "-ac", "1", "-ar", str(audio.RATE), "-f", "s16le", "-"]
                sound = np.frombuffer(subprocess.run(command, capture_output=True, check=True).stdout, np.int16).astype(float) * gain
                for turn in item["turns"]:
                    part = sound[turn["startMs"] * 16:turn["endMs"] * 16]
                    line = np.concatenate([np.zeros(audio.RATE), part, np.zeros(audio.RATE * 3 // 2)])
                    line = np.clip(line + noise.normal(0, level, len(line)), -32000, 32000).astype(np.int16).tobytes()
                    count = len(phrases(line, silence))
                    total, whole, missed, split = total + 1, whole + (count == 1), missed + (count == 0), split + max(0, count - 1)
            print(f"{label:14} пауза {silence} мс: целых реплик {whole}/{total}, лишних разрывов {split}, пропущено {missed}")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    main(*sys.argv[1:])
