"""Erzeugt die Sounds fuer die League-Spell-Timer (2.7.2-dev3): assets/sounds/lol-tick-1..5.wav und
lol-ready.wav. Reine Sinus-Synthese (keine fremden Samples, keine Lizenzfrage), leise gemischt.
Ticks: kurzes weiches "Tock", von 5 nach 1 leicht hoeher. Bereit: zwei sanfte Glockentoene (C6 -> G6).
Aufruf: python setup/make_lol_sounds.py"""
import math
import os
import struct
import wave

RATE = 44100
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "assets", "sounds")


def _env(t, attack, tau):
    a = 0.5 - 0.5 * math.cos(math.pi * min(1.0, t / attack)) if attack > 0 else 1.0
    return a * math.exp(-max(0.0, t - attack) / tau)


def _write(name, samples, peak):
    top = max(abs(s) for s in samples) or 1.0
    k = peak / top
    n = len(samples)
    fade = int(RATE * 0.012)
    with wave.open(os.path.join(OUT, name), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        frames = bytearray()
        for i, s in enumerate(samples):
            if i >= n - fade:
                s *= (n - i) / float(fade)          # sauber auf 0 auslaufen lassen, kein Knacken
            frames += struct.pack("<h", int(max(-1.0, min(1.0, s * k)) * 32767))
        w.writeframes(bytes(frames))


def tick(freq):
    n = int(RATE * 0.075)
    out = []
    for i in range(n):
        t = i / RATE
        s = math.sin(2 * math.pi * freq * t) * _env(t, 0.0015, 0.016)
        s += 0.22 * math.sin(2 * math.pi * freq * 2.0 * t) * _env(t, 0.001, 0.007)
        s += 0.10 * math.sin(2 * math.pi * freq * 0.5 * t) * _env(t, 0.002, 0.022)
        out.append(s)
    return out


def bell(freq, t, tau):
    s = math.sin(2 * math.pi * freq * t)
    s += 0.16 * math.sin(2 * math.pi * freq * 2.0 * t) * math.exp(-t / (tau * 0.5))
    s += 0.06 * math.sin(2 * math.pi * freq * 2.76 * t) * math.exp(-t / (tau * 0.3))
    return s * _env(t, 0.004, tau)


def ready():
    n = int(RATE * 0.95)
    lag = 0.09
    out = []
    for i in range(n):
        t = i / RATE
        s = 0.85 * bell(1046.5, t, 0.20)
        if t >= lag:
            s += bell(1568.0, t - lag, 0.30)
        out.append(s)
    return out


def main():
    os.makedirs(OUT, exist_ok=True)
    for sec, f in ((5, 980.0), (4, 1040.0), (3, 1100.0), (2, 1170.0), (1, 1240.0)):
        _write("lol-tick-%d.wav" % sec, tick(f), 0.20)
    _write("lol-ready.wav", ready(), 0.30)


if __name__ == "__main__":
    main()
