"""Music bed and sound cues for the promo, synthesised with the standard library (no samples, no licences).

v2 (long film). Writes v2/build/music.wav (stereo, 44.1 kHz). Cue times are video times and match comp/index.html.
"""
import array
import json
import math
import pathlib
import random
import wave

ROOT = pathlib.Path(__file__).resolve().parent
SR = 44100
DUR = 90.0
N = int(SR * DUR)
TAU = 2 * math.pi
words = json.loads((ROOT / 'comp' / 'timings.js').read_text().split('window.WORDS = ')[1].split(';\n')[0])

L = array.array('f', bytes(4 * N))
R = array.array('f', bytes(4 * N))


def hz(note: str) -> float:
    names = {'C': -9, 'C#': -8, 'D': -7, 'D#': -6, 'E': -5, 'F': -4, 'F#': -3, 'G': -2, 'G#': -1, 'A': 0, 'A#': 1, 'B': 2}
    name, octave = note[:-1], int(note[-1])
    return 440.0 * 2 ** ((names[name] + 12 * (octave - 4)) / 12)


def add(i: int, l: float, r: float) -> None:
    if 0 <= i < N:
        L[i] += l
        R[i] += r


# ---- pad: one chord per scene, slow swells, slight detune for width ----
A9 = ['A2', 'E3', 'B3', 'C#4', 'G#4']
FM = ['F#2', 'C#3', 'A3', 'E4', 'G#4']
D9 = ['D2', 'A2', 'F#3', 'C#4', 'E4']
E69 = ['E2', 'B2', 'G#3', 'C#4', 'F#4']
# chord changes on chapter boundaries (word starts), one chord per section
CUTS = [0.0] + [words[i]['s'] - 0.4 for i in (18, 46, 55, 76, 96, 117, 130, 146, 160, 178, 189)] + [DUR]
SEQ = [A9, FM, D9, A9, E69, FM, D9, A9, E69, D9, E69, ['A2', 'E3', 'B3', 'C#4', 'E4']]
CHORDS = [(CUTS[k] - (0.1 if k else 0), CUTS[k + 1] + 0.1 if k + 1 < len(SEQ) else DUR, SEQ[k]) for k in range(len(SEQ))]
CHORD_AT = lambda t: next(k for k in range(len(SEQ)) if t < CUTS[k + 1])
for start, end, notes in CHORDS:
    a, b = int(start * SR), min(N, int(end * SR))
    fade = int(0.7 * SR)
    for k, note in enumerate(notes):
        f = hz(note)
        pan = (k / (len(notes) - 1)) * 0.6 + 0.2
        amp = 0.05 if f < 120 else 0.034
        ph = [random.random() * TAU for _ in range(3)]
        det = (1.0, 1.0016, 0.9984)
        for i in range(a, b):
            t = (i - a) / SR
            env = min(1.0, (i - a) / fade, (b - i) / fade if end < DUR else 1.0)
            if start == 0.0:
                env *= min(1.0, i / (1.6 * SR))                    # first swell from silence
            if end >= DUR:
                env *= max(0.0, min(1.0, (N - i) / (2.8 * SR)))    # final fade
            trem = 0.85 + 0.15 * math.sin(TAU * 0.23 * t + k)
            s = 0.0
            for d, p in zip(det, ph):
                s += math.sin(TAU * f * d * (i / SR) + p)
            s = s / 3 + 0.12 * math.sin(TAU * 2 * f * (i / SR))
            v = s * amp * env * trem
            L[i] += v * (1 - pan)
            R[i] += v * pan


def pluck(t0: float, f: float, amp: float, decay: float = 5.0, pan: float = 0.5, dur: float = 0.9) -> None:
    a = int(t0 * SR)
    for j in range(int(dur * SR)):
        t = j / SR
        env = math.exp(-t * decay) * min(1.0, t / 0.004)
        v = amp * env * (math.sin(TAU * f * t) + 0.25 * math.sin(TAU * 2 * f * t) * math.exp(-t * 9))
        add(a + j, v * (1 - pan), v * pan)


# ---- arpeggio from the logo reveal to the end of the features: 96 bpm eighths ----
logo = words[47]['s']
ARPN = {id(A9): ['A4', 'C#5', 'E5', 'B5'], id(FM): ['F#4', 'A4', 'C#5', 'E5'], id(D9): ['D5', 'F#5', 'A5', 'C#6'], id(E69): ['E5', 'G#5', 'B5', 'C#6']}
ARP_END = words[189]['s'] - 0.5
step = 60 / 96 / 2
t = logo - 0.05
n = 0
while t < ARP_END:
    notes = ARPN.get(id(SEQ[CHORD_AT(t)]), ARPN[id(A9)])
    pattern = [0, 2, 1, 3, 2, 1, 3, 2]
    swell = min(1.0, (t - logo) / 2.0, (ARP_END - t) / 1.5)
    pluck(t, hz(notes[pattern[n % 8]]), 0.024 * swell + 0.006, decay=6.5, pan=0.3 + 0.4 * ((n % 4) / 3))
    t += step
    n += 1

# ---- soft pulse (felt more than heard) while the product is on screen ----
t = words[55]['s'] - 0.6
while t < words[178]['s'] - 0.6:
    a = int(t * SR)
    for j in range(int(0.32 * SR)):
        tt = j / SR
        f = 48 + 40 * math.exp(-tt * 30)
        v = 0.085 * math.exp(-tt * 11) * math.sin(TAU * f * tt)
        add(a + j, v, v)
    t += 60 / 96 * 2

# ---- cues ----
# whoosh as the product rises (filtered noise swell)
a, b = int((words[55]['s'] - 1.05) * SR), int((words[55]['s'] + 0.25) * SR)
y = 0.0
for i in range(a, b):
    p = (i - a) / (b - a)
    cut = 0.02 + 0.18 * math.sin(math.pi * p)
    y += cut * ((random.random() * 2 - 1) - y)
    v = y * 0.22 * math.sin(math.pi * p) ** 1.5
    add(i, v * (1.2 - p), v * (0.2 + p))
# notification chime with the toast
toast = words[100]['s'] - 0.1
pluck(toast + 0.05, hz('E6'), 0.07, decay=7, pan=0.62, dur=1.2)
pluck(toast + 0.16, hz('B6'), 0.06, decay=7, pan=0.62, dur=1.2)
# click on "click"
for clk in (words[123]['s'] + 0.02, words[158]['s'] + 0.02):
    for j in range(int(0.03 * SR)):
        tt = j / SR
        v = (0.2 * (random.random() * 2 - 1) * math.exp(-tt * 260) + 0.12 * math.sin(TAU * 2400 * tt) * math.exp(-tt * 180))
        add(int(clk * SR) + j, v, v)
    pluck(clk + 0.08, hz('C#6'), 0.03, decay=8, pan=0.55)   # tiny confirm tone
# end-card chord bloom on the final "Rinsewise"
end_logo = words[189]['s'] - 0.1
for k, note in enumerate(['A4', 'E5', 'C#6', 'B5']):
    pluck(end_logo + k * 0.07, hz(note), 0.035, decay=1.6, pan=0.25 + k * 0.17, dur=3.5)

# ---- write (soft clip, 16-bit) ----
peak = max(max(abs(x) for x in L), max(abs(x) for x in R)) or 1.0
gain = 0.8 / peak
out = array.array('h', bytes(4 * N))
for i in range(N):
    out[2 * i] = int(32767 * math.tanh(L[i] * gain))
    out[2 * i + 1] = int(32767 * math.tanh(R[i] * gain))
with wave.open(str(ROOT / 'build' / 'music.wav'), 'wb') as w:
    w.setnchannels(2)
    w.setsampwidth(2)
    w.setframerate(SR)
    w.writeframes(out.tobytes())
print('music.wav written, peak before gain', round(peak, 3))
