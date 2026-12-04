"""Camera vision: bed-clear check (P3), failure watch (P4). numpy + Pillow only, both optional at run time.

Numbers lead, the local vision model only breaks ties and is always logged. Every public function degrades to
"unavailable / unknown" instead of raising: a vision problem must never stop a print or a queue start.
"""
from __future__ import annotations

import io


def numpy_mod():
    """numpy, or None when it is not installed (the checks then report 'unavailable')."""
    try:
        import numpy
        return numpy
    except Exception:
        return None


def available():
    return numpy_mod() is not None and decode(None, probe=True)


def decode(jpeg, probe=False):
    """JPEG bytes -> PIL RGB image, or None (no Pillow, bad data). probe=True only tests that Pillow is importable."""
    try:
        from PIL import Image
    except Exception:
        return None
    if probe:
        return True
    try:
        im = Image.open(io.BytesIO(jpeg))
        im.load()
        return im.convert("RGB")
    except Exception:
        return None


def encode(im, quality=85):
    b = io.BytesIO()
    im.save(b, "JPEG", quality=quality)
    return b.getvalue()
