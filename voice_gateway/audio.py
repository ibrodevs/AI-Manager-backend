"""PCM helpers. Inside the worker all audio is mono, 16-bit, 16 kHz, in 20 ms frames.

LiveKit converts to and from the SIP codec; providers are asked for exactly this format, so no stage
guesses a sample rate."""

import json
import os
import re
import wave
from collections import deque
from pathlib import Path

import numpy as np

RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = RATE * FRAME_MS // 1000
FRAME_BYTES = FRAME_SAMPLES * 2
MP3_KBPS = 48


def samples(pcm):
    return np.frombuffer(pcm, dtype=np.int16)


def rms(pcm):
    data = samples(pcm).astype(np.float32)
    return float(np.sqrt(np.mean(data * data))) if len(data) else 0.0


def duration_ms(pcm):
    return len(pcm) // 2 * 1000 // RATE


class EnergyVad:
    """Loudness above the noise floor: the quiet end of the last two seconds, whatever was in them.

    Speech has gaps between syllables, so its own quiet frames keep the floor low; steady noise raises it."""

    def __init__(self, minimum=250.0, ratio=3.0):
        self.levels, self.minimum, self.ratio = deque(maxlen=2000 // FRAME_MS), minimum, ratio

    def __call__(self, frame):
        level = rms(frame)
        self.levels.append(level)
        ordered = sorted(self.levels)
        return level > max(self.minimum, ordered[len(ordered) // 8] * self.ratio)


class WebRtcVad:
    """WebRTC detector plus a loudness gate: line noise must not start or hold a phrase."""

    def __init__(self, aggressiveness=2):
        import webrtcvad

        self.vad = webrtcvad.Vad(aggressiveness)
        self.energy = EnergyVad(minimum=80.0, ratio=1.6)  # quiet callers on 8 kHz lines

    def __call__(self, frame):
        loud = self.energy(frame)
        return loud and self.vad.is_speech(frame, RATE)


def make_vad(name):
    return WebRtcVad() if name == "webrtc" else EnergyVad()


_UNFINISHED = re.compile(
    r"(?:[,\-–—…]|\.{2,}|\b(?:на|в|во|к|ко|с|со|у|о|об|по|за|для|от|до|из|и|а|но|или|что|чтобы|если|когда|ну|вот|э+|мм+|"
    r"это|мне|меня|мой|номер|плюс|жана|менен|үчүн|бирок)\.?)\s*$", re.IGNORECASE)
_DIGIT_TAIL = re.compile(r"\d[\s\-]*$|(?:ноль|один|два|три|четыре|пять|шесть|семь|восемь|девять)\s*$", re.IGNORECASE)


def endpoint_delay_ms(partial, finished_ms, unsure_ms, unfinished_ms):
    """How long a silence ends the phrase, by its text so far (TZ 5). A pause after «мне бы на…» or in the
    middle of a phone number is not the end; a sentence with a full stop is; everything else is in between."""
    text = (partial or "").strip()
    if not text:
        return unsure_ms
    digits = len(re.sub(r"\D", "", text))
    if _UNFINISHED.search(text) or (_DIGIT_TAIL.search(text) and 0 < digits < 9):
        return unfinished_ms
    return finished_ms if text[-1] in ".?!" else unsure_ms


class StereoRecorder:
    """Two channels on one timeline: left is the caller, right is the AI or a staff member.

    Samples go straight to disk at the position where they were heard. After a crash the files hold
    everything up to the last frame, and the next start uploads them."""

    def __init__(self, directory, name, meta):
        self.base = Path(directory) / name
        self.base.parent.mkdir(parents=True, exist_ok=True)
        self.meta = meta
        self.files = []
        for side in ("left", "right"):
            path = self._raw(side)
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
            self.files.append(os.fdopen(fd, "r+b", buffering=0))
        self._write_meta()

    def _raw(self, side):
        return self.base.with_suffix(f".{side}.raw")

    def _write_meta(self):
        path = self.base.with_suffix(".json")
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.meta))
        os.chmod(temporary, 0o600)
        temporary.replace(path)

    def write(self, channel, start_sample, pcm):
        if self.files and start_sample >= 0:
            self.files[channel].seek(start_sample * 2)
            self.files[channel].write(pcm)

    def cut(self, channel, start_sample):
        """Speech that was queued but never played (barge-in) is not part of the recording."""
        if self.files:
            self.files[channel].truncate(max(0, start_sample) * 2)

    def close(self):
        for handle in self.files:
            handle.close()
        self.files = []
        self.meta["closed"] = True
        self._write_meta()


def encode_mp3(base):
    """Joins the two raw channels into one stereo MP3. Returns (path, duration in ms), or None for silence-only files."""
    import lameenc

    base = Path(base)
    left, right = base.with_suffix(".left.raw"), base.with_suffix(".right.raw")
    total = max(left.stat().st_size, right.stat().st_size) // 2
    if total < RATE // 2:
        return None
    encoder = lameenc.Encoder()
    encoder.silence()
    encoder.set_bit_rate(MP3_KBPS)
    encoder.set_in_sample_rate(RATE)
    encoder.set_channels(2)
    encoder.set_quality(5)
    target = base.with_suffix(".mp3")
    with open(left, "rb") as a, open(right, "rb") as b, open(target, "wb") as out:
        os.chmod(target, 0o600)
        done = 0
        while done < total:
            count = min(RATE * 10, total - done)
            frame = np.zeros((count, 2), dtype=np.int16)
            for index, source in enumerate((a, b)):
                part = np.frombuffer(source.read(count * 2), dtype=np.int16)
                frame[: len(part), index] = part
            out.write(encoder.encode(frame.tobytes()))
            done += count
        out.write(encoder.flush())
    return target, total * 1000 // RATE


# ---- tones for the labelled test mode -----------------------------------------------------

def tone(frequency, ms, level=9000):
    t = np.arange(RATE * ms // 1000)
    wave_ = level * np.sin(2 * np.pi * frequency * t / RATE)
    edge = min(len(t) // 4, RATE // 100)
    if edge:
        ramp = np.linspace(0, 1, edge)
        wave_[:edge] *= ramp
        wave_[-edge:] *= ramp[::-1]
    return wave_.astype(np.int16).tobytes()


def dominant_frequency(pcm, rate=RATE):
    data = samples(pcm).astype(np.float64)
    if len(data) < rate // 20:
        return 0.0
    data = data * np.hanning(len(data))
    spectrum = np.abs(np.fft.rfft(data, n=max(len(data), rate)))
    low = int(200 * max(len(data), rate) / rate)
    return float((np.argmax(spectrum[low:]) + low) * rate / max(len(data), rate))


def write_wav(path, pcm, rate=RATE):
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm)
