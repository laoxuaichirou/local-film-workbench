"""Regenerate the small original pattern and tone used for offline testing."""

import subprocess
from pathlib import Path


if __name__ == '__main__':
    target = Path(__file__).resolve().parent / 'public_site' / 'sample.mp4'
    subprocess.run([
        'ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
        '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=24:duration=2.5',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=2.5',
        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-af', 'volume=0.08',
        '-movflags', '+faststart', str(target),
    ], check=True)
