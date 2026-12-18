#!/bin/bash
# Voice (delayed 0.8 s) over the music bed, which ducks under the voice; loudness-normalised to -16 LUFS; then encode.
set -e
cd "$(dirname "$0")"
ffmpeg -v error -y -i build/voice.mp3 -i build/music.wav -filter_complex "\
[0:a]aresample=44100,aformat=channel_layouts=stereo,highpass=f=70,acompressor=threshold=0.12:ratio=2.5:attack=8:release=180:makeup=1.6,adelay=800|800,apad=whole_dur=90,asplit=2[v][key];\
[1:a]volume=${MUSIC_GAIN:-0.78}[m];[m][key]sidechaincompress=threshold=0.03:ratio=9:attack=35:release=500:makeup=1[mduck];\
[v][mduck]amix=inputs=2:normalize=0:duration=longest,loudnorm=I=-16:TP=-1.5:LRA=11,atrim=0:90[a]" -map "[a]" -ar 48000 build/mix.wav
ffmpeg -v error -y -framerate 30 -i build/frames/%05d.jpg -i build/mix.wav -c:v libx264 -preset slow -crf 17 -profile:v high \
  -pix_fmt yuv420p -c:a aac -b:a 192k -movflags +faststart -shortest out/rinsewise-promo-long.mp4
