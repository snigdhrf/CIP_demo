"""Word timings for the animation (comp/timings.js) and the subtitle file (out/rinsewise.srt).

Times are video times: the narration starts VOICE_OFFSET seconds into the video.
"""
import json
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent
VOICE_OFFSET = 0.8
DURATION = 34.5

# (first word index, last word index, caption text, burned into the picture?)
# Hook and end-card lines are already on screen as big type, so they are only in the .srt file.
PHRASES = [
    (0, 7, 'Every clean in your plant tells a story.', False),
    (8, 12, 'Most of it goes unread.', False),
    (13, 14, 'Meet Rinsewise.', False),
    (15, 20, 'It watches every clean-in-place run, live.', True),
    (21, 26, 'Step by step, tank by tank.', True),
    (27, 35, 'The moment a step runs over its validated limit,', True),
    (36, 38, 'your team knows.', True),
    (39, 43, 'Review it in one click,', True),
    (44, 53, 'with a full audit trail, ready for your next inspection.', True),
    (54, 62, 'And see exactly how much water every clean uses.', True),
    (63, 63, 'Rinsewise.', False),
    (64, 69, 'Every clean, checked as it happens.', False),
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
    assert len(w) == 70, len(w)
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
