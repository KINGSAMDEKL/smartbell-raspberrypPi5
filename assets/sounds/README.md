# Bell sounds

Drop your `.wav` (preferred) or `.mp3` bell sounds into the **event subfolder**
below. The bell player (`src/bell_player`) reads `sounds.json`, looks up the
folder for each ring pattern, and plays a file from it (a random one if you add
several). If a folder is empty and `fallback_synth` is true, the player
synthesises a tone instead, so the system still rings before you add audio.

| Folder | SmartBell pattern | Used for | Suggested sound |
|--------|-------------------|----------|-----------------|
| `period/`    | `SINGLE`     | Period start / end | short electric school bell (~3 s) |
| `break/`     | `DOUBLE`     | Break | double ring |
| `lunch/`     | `LONG`       | Lunch | longer bell / buzzer (~5 s) |
| `assembly/`  | `MELODY`     | Assembly | chime melody (~8 s) |
| `emergency/` | `CONTINUOUS` | Emergency (loops until stopped) | distinct alarm / klaxon |

## Preparing files (recommended)
Normalise to mono, 44.1 kHz, 16-bit WAV for the cleanest playback on the Pi:

```bash
ffmpeg -i raw.mp3 -ac 1 -ar 44100 -sample_fmt s16 -af "loudnorm" period/single.wav
```

Royalty-free sources: Pixabay SFX, Mixkit, Freesound (CC0), BBC Sound Effects.

## Test without hardware
```bash
python -m bell_player --simulate --play SINGLE   # logs the file it WOULD play
```
