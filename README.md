# Sadeem Video Editor (محرر فيديو سديم)

Fast, native **GTK4 + Libadwaita** non-linear video editor backed by **FFmpeg**, designed for **Sadeem OS** and compatible with **Fedora Silverblue (GNOME)**, **Fedora Kinoite (KDE)**, and standard Fedora systems.

## Features

- Multi-window editing (`org.sadeem.VideoEditor`) with timeline zoom, splitting, and undo/redo
- Fast lossless stream-copy trimming for unmodified single segments
- Per-segment playback speed (`0.5x–4.0x`) with chained FFmpeg `atempo` filters
- Aspect-ratio presets (`Free`, `16:9`, `9:16`, `1:1`, `4:3`) and timed Cairo vector annotations
- Temporal privacy blur styles (`Pixelate`, `Frosted Glass`, `Solid Fill`)
- External audio mixing/replacement with fade-in/out, mute ranges, and video/GIF export

## Installation on Fedora

```bash
sudo dnf install https://github.com/saifdiv432/sadeem-video-editor/releases/latest/download/sadeem-video-editor-latest.noarch.rpm
```

Or pin `v1.0.0`:

```bash
sudo dnf install https://github.com/saifdiv432/sadeem-video-editor/releases/download/v1.0.0/sadeem-video-editor-1.0.0-1.noarch.rpm
```

## License

GNU General Public License v3.0 or later — see [LICENSE](LICENSE).
