"""Narration for the Rinsewise promo: ElevenLabs text-to-speech with per-character timestamps.

Reads ELEVENLABS_API_KEY from ../.env (never printed). Writes <out>/voice.mp3 and <out>/alignment.json.
Run:  python3 video/tts.py                          (the 30-second promo: SCRIPT below, into build/)
      python3 video/tts.py v2/script.txt v2/build   (another script file, into another folder)
"""
import sys
import base64
import json
import pathlib
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent
VOICE_ID = 'EXAVITQu4vr4xnSDxMaL'   # Sarah (premade)
MODEL = 'eleven_multilingual_v2'

# One take, so the read flows naturally. Breaks give each scene room to breathe.
SCRIPT = (
    'Every clean in your plant tells a story. <break time="0.5s" /> '
    'Most of it goes unread. <break time="0.9s" /> '
    'Meet Rinsewise. <break time="0.7s" /> '
    'It watches every clean-in-place run, live. Step by step, tank by tank. <break time="0.4s" /> '
    'The moment a step runs over its validated limit, your team knows. <break time="0.4s" /> '
    'Review it in one click, with a full audit trail, ready for your next inspection. <break time="0.4s" /> '
    'And see exactly how much water every clean uses. <break time="0.9s" /> '
    'Rinsewise. <break time="0.4s" /> Every clean, checked as it happens.'
)


def api_key() -> str:
    for line in (ROOT.parent / '.env').read_text().splitlines():
        if line.startswith('ELEVENLABS_API_KEY='):
            return line.split('=', 1)[1].strip().strip('"\'')
    raise SystemExit('ELEVENLABS_API_KEY missing from .env')


def main() -> None:
    script = (ROOT / sys.argv[1]).read_text().strip() if len(sys.argv) > 1 else SCRIPT
    body = {
        'text': script,
        'model_id': MODEL,
        'voice_settings': {'stability': 0.5, 'similarity_boost': 0.8, 'style': 0.15, 'use_speaker_boost': True},
    }
    req = urllib.request.Request(
        f'https://api.elevenlabs.io/v1/text-to-speech/{VOICE_ID}/with-timestamps?output_format=mp3_44100_128',
        data=json.dumps(body).encode(), method='POST',
        headers={'xi-api-key': api_key(), 'Content-Type': 'application/json', 'Accept': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:   # show the API's reason, never the key
        raise SystemExit(f'HTTP {e.code}: {e.read().decode()[:400]}')
    out = ROOT / (sys.argv[2] if len(sys.argv) > 2 else 'build')
    out.mkdir(exist_ok=True)
    (out / 'voice.mp3').write_bytes(base64.b64decode(data['audio_base64']))
    (out / 'alignment.json').write_text(json.dumps(data.get('normalized_alignment') or data['alignment']))
    print('characters billed ~', len(script), '| wrote', out / 'voice.mp3')


if __name__ == '__main__':
    main()
