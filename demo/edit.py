"""Make the two demo videos from the raw recording: a straight MP4 copy, and an edited cut where the
stretches demo/story.py marked as machine work (detection, investigation, sync, verify) play faster.

  python demo/edit.py RAW.mkv MARKS.start MARKS FFMPEG.exe
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def winpath(p: Path) -> str:
    return subprocess.run(["wslpath", "-w", str(p)], capture_output=True, text=True, check=True).stdout.strip()


def segments(start: float, marks: list[tuple[float, float]], total: float) -> list[tuple[float, float, float]]:
    """(from, to, speed) over the recording, from marks [(epoch, speed)], merged where the speed repeats."""
    points = [(0.0, 1.0)] + [(max(0.0, t - start), s) for t, s in marks]
    out: list[tuple[float, float, float]] = []
    for (a, s), (b, _) in zip(points, points[1:] + [(total, 1.0)]):
        b = min(b, total)
        if b - a < 0.2:
            continue
        if out and out[-1][2] == s and abs(out[-1][1] - a) < 0.01:
            out[-1] = (out[-1][0], b, s)
        else:
            out.append((a, b, s))
    return out


def duration(ffmpeg: str, video: str) -> float:
    probe = str(Path(ffmpeg).with_name("ffprobe.exe"))
    out = subprocess.run([probe, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", video],
                         capture_output=True, text=True, cwd="/mnt/c").stdout.strip()
    return float(out)


def main() -> None:
    raw, start_file, marks_file, ffmpeg = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    start = float(start_file.read_text().split()[0])
    marks = [(float(t), float(s)) for t, s, *_ in (ln.split() for ln in marks_file.read_text().splitlines() if ln.strip())]
    raw_w = winpath(raw)
    mp4 = raw.with_suffix(".mp4")
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", raw_w, "-c", "copy",
                    "-movflags", "+faststart", winpath(mp4.parent) + "\\" + mp4.name], check=True, cwd="/mnt/c")
    total = duration(ffmpeg, raw_w)
    segs = segments(start, marks, total)
    parts = [f"[0:v]trim=start={a:.2f}:end={b:.2f},setpts=(PTS-STARTPTS)/{s}[v{i}]" for i, (a, b, s) in enumerate(segs)]
    graph = ";".join(parts) + ";" + "".join(f"[v{i}]" for i in range(len(segs))) + f"concat=n={len(segs)}:v=1:a=0[out]"
    script = raw.with_name(raw.stem + "-filter.txt")
    script.write_text(graph)
    edited = raw.with_name(raw.name.replace("-raw.mkv", "-edited.mp4"))
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", raw_w, "-/filter_complex",
                    winpath(script), "-map", "[out]", "-r", "24", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
                    "-pix_fmt", "yuv420p", "-movflags", "+faststart", winpath(edited.parent) + "\\" + edited.name],
                   check=True, cwd="/mnt/c")
    script.unlink()
    raw.unlink()  # the MP4 copy above has the same frames
    kept = sum((b - a) / s for a, b, s in segs)
    print(f"    raw    {mp4.name}  {total / 60:.1f} min")
    print(f"    edited {edited.name}  {kept / 60:.1f} min ({len(segs)} segments)")


if __name__ == "__main__":
    main()
