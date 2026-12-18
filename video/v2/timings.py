"""Word timings for the animation (comp/timings.js) and the subtitle file (out/rinsewise.srt).

Times are video times: the narration starts VOICE_OFFSET seconds into the video.
"""
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent
VOICE_OFFSET = 0.8
DURATION = 90.0

# (first word index, last word index, caption text, burned into the picture?)
# Hook and end-card lines are already on screen as big type, so they are only in the .srt file.
PHRASES = [
    (0, 7, 'Every day, your plant runs dozens of cleans.', False),
    (8, 17, 'Each one protects your product, your brand, and your customers.', False),
    (18, 30, 'But the data behind them sits in logs nobody has time to read.', False),
    (31, 33, 'Overruns go unnoticed.', False),
    (34, 38, 'Water goes down the drain.', False),
    (39, 45, 'And every audit means days of digging.', False),
    (46, 47, 'Meet Rinsewise.', False),
    (48, 54, 'CIP intelligence for food and beverage plants.', False),
    (55, 63, 'One screen shows how your cleaning is really performing.', True),
    (64, 75, 'Right first time, hours lost to overruns, and what still needs review.', True),
    (76, 84, 'The plant floor shows every tank and line, live.', True),
    (85, 95, 'See what is cleaning now, and which assets keep running over.', True),
    (96, 108, 'The moment a step runs over its validated limit, the right people know,', True),
    (109, 116, 'with the temperature, flow and conductivity behind it.', True),
    (117, 123, 'Quality teams review it in one click.', True),
    (124, 129, 'Every decision is signed and time-stamped.', True),
    (130, 134, 'Run history keeps every clean,', True),
    (135, 145, 'so you can fix the root cause, not just the symptom.', True),
    (146, 155, 'And when the auditor arrives, the evidence is already there.', True),
    (156, 159, 'Export it in seconds.', True),
    (160, 168, 'Every minute of overrun costs water, chemicals and energy.', True),
    (169, 177, 'Rinsewise tracks every litre, against the targets you set.', True),
    (178, 180, 'Quality gets proof.', False),
    (181, 184, 'Operations gets time back.', False),
    (185, 188, 'Sustainability gets the numbers.', False),
    (189, 189, 'Rinsewise.', False),
    (190, 195, 'Every clean, checked as it happens.', False),
]


def words():
    a = json.loads((ROOT / 'build' / 'alignment.json').read_text())
    text = ''.join(a['characters'])
    s, e = a['character_start_times_seconds'], a['character_end_times_seconds']
    return [{'w': m.group(), 's': round(s[m.start()] + VOICE_OFFSET, 3), 'e': round(e[m.end() - 1] + VOICE_OFFSET, 3)}
            for m in re.finditer(r"[A-Za-z'-]+", text)]


def srt_time(t):
    ms = int(round(t * 1000))
    return f'{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}'


def main():
    w = words()
    assert len(w) == 196, len(w)
    caps, srt = [], []
    for n, (a, b, text, burn) in enumerate(PHRASES, 1):
        assert len(text.split()) == b - a + 1, text
        start, end = w[a]['s'] - 0.12, w[b]['e'] + 0.35
        if burn:
            caps.append({'from': a, 'to': b, 'text': text, 'start': round(start, 3), 'end': round(end, 3)})
        srt.append(f'{n}\n{srt_time(start)} --> {srt_time(end)}\n{text}\n')
    # A caption never overlaps the next one.
    for c, d in zip(caps, caps[1:]):
        c['end'] = min(c['end'], d['start'] - 0.05)
    (ROOT / 'comp' / 'timings.js').write_text(
        f'window.DURATION = {DURATION};\nwindow.WORDS = {json.dumps(w)};\nwindow.CAPTIONS = {json.dumps(caps)};\n')
    (ROOT / 'out').mkdir(exist_ok=True)
    (ROOT / 'out' / 'rinsewise.srt').write_text('\n'.join(srt))
    print('words', len(w), 'captions', len(caps))


if __name__ == '__main__':
    main()
