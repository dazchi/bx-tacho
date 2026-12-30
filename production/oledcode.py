# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Darren Chi
"""Read the 6-digit code of the Bluetooth console off BX Tacho's display, in a
camera picture (Load calibration tab, loadcal.py).

The firmware draws the code ("123 456") in its 5x7 font, three times enlarged
(main.c, draw_console_code()), so nothing is guessed about the lettering:

1. bright blobs are found at several thresholds (an OLED may be faint or
   glaring in the picture) and picture sizes (close up, the camera sees the
   gaps between the OLED's pixels, and a digit falls apart into dots);
2. six of them in a row, as far apart as the digits are drawn, with the gap
   in the middle, are taken for the code, in any direction;
3. each is compared with the font's ten digits; the worst match decides.

A wrong reading does no harm: BX Tacho refuses it and shows a new code.
"""

from dataclasses import dataclass

import cv2
import numpy as np

# The firmware's digits (font5x7.c): 5 columns each, bit 0 at the top
GLYPHS = {
    '0': (0x3E, 0x51, 0x49, 0x45, 0x3E), '1': (0x00, 0x42, 0x7F, 0x40, 0x00),
    '2': (0x72, 0x49, 0x49, 0x49, 0x46), '3': (0x21, 0x41, 0x49, 0x4D, 0x33),
    '4': (0x18, 0x14, 0x12, 0x7F, 0x10), '5': (0x27, 0x45, 0x45, 0x45, 0x39),
    '6': (0x3C, 0x4A, 0x49, 0x49, 0x31), '7': (0x41, 0x21, 0x11, 0x09, 0x07),
    '8': (0x36, 0x49, 0x49, 0x49, 0x36), '9': (0x46, 0x49, 0x49, 0x29, 0x1E),
}
DIGITS = ''.join(GLYPHS)
COLS, ROWS = 5, 7
FONT_SCALE = 3                       # display_text(..., code, 3)
ADVANCE = (COLS + 1) * FONT_SCALE    # from one character to the next, in display pixels
DIGIT_W, DIGIT_H = COLS * FONT_SCALE, ROWS * FONT_SCALE
SLOTS = (0, 1, 2, 4, 5, 6)           # "123 456": the space is slot 3

MAX_SIDE = 1280           # larger pictures are scaled down to this
SIZES = (1, 2, 4)         # looked at whole, and shrunk by these
SOFTEN = 0.8              # blur before thresholding (pixels at each size)
MIN_DIGIT_PX = 12         # smaller digits can't be told apart
MAX_BLOBS = 150           # per threshold, the largest: more is a busy background
ASPECT = ADVANCE / DIGIT_H            # the digits' spacing over their height...
ASPECT_TOL = (0.7, 1.35)  # ...as seen by a camera at an angle
HEIGHT_TOL = 0.3          # between the six digits
POSITION_TOL = 0.25       # of the spacing
MAX_ROWS_TRIED = 8        # per picture size, the most regular first

RES = 4                   # picture pixels per display pixel in the straightened strip
MARGIN = 5                # display pixels around it
SEARCH = 3                # display pixels a digit may be off its place
MIN_SCORE = 0.70          # correlation of the worst digit
MIN_LEAD = 0.05           # over the next best digit


@dataclass
class Reading:
    code: str        # '123456'
    score: float     # 0..1, the worst digit's match
    corners: list    # [[x, y] * 4] around the code, as fractions of the picture


def _templates():
    """{digit: [picture, ...]}, one with thin strokes and one glaring"""
    out = {}
    for d, cols in GLYPHS.items():
        cells = np.array([[(c >> r) & 1 for c in cols] for r in range(ROWS)], np.float32)
        img = np.kron(cells, np.ones((FONT_SCALE * RES,) * 2, np.float32))
        img = cv2.copyMakeBorder(img, *(RES,) * 4, cv2.BORDER_CONSTANT)
        glare = cv2.dilate(img, np.ones((RES + 1,) * 2, np.uint8))
        out[d] = [cv2.GaussianBlur(i, (0, 0), RES * 0.8) for i in (img, glare)]
    return out


TEMPLATES = _templates()


def _binaries(gray):
    """The picture's bright parts, at several thresholds"""
    for level in (90, 130, 170, 205, 235):
        yield (gray > level).astype(np.uint8)
    for block, above in ((31, 12), (71, 15), (141, 25)):
        yield cv2.adaptiveThreshold(gray, 1, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, block, -above)


def _blobs(binary):
    """Centre x, y and size w, h of each blob that may be a digit"""
    _, _, st, _ = cv2.connectedComponentsWithStats(binary, connectivity=8)
    st = st[1:]
    x, y, w, h, area = st.T.astype(np.float32)
    size = np.maximum(w, h)
    keep = (size >= MIN_DIGIT_PX) & (size < max(binary.shape) / 4) & (area > 0.12 * w * h)
    b = np.stack([x + w / 2, y + h / 2, w, h], 1)[keep]
    if len(b) > MAX_BLOBS:
        b = b[np.argsort(-b[:, 2] * b[:, 3])[:MAX_BLOBS]]
    return b


def _rows(b):
    """Rows of six blobs spaced like the code: [(irregularity, first, last,
    height)], first and last being the outer digits' centres"""
    if len(b) < len(SLOTS):
        return []
    c = b[:, :2]
    d = c[None] - c[:, None]                       # d[i, j]: from blob i to blob j
    # Along the row; a digit's height is across it
    height = np.where(np.abs(d[..., 0]) >= np.abs(d[..., 1]), b[:, None, 3], b[:, None, 2])
    height_j = np.where(np.abs(d[..., 0]) >= np.abs(d[..., 1]), b[None, :, 3], b[None, :, 2])
    advance = np.hypot(d[..., 0], d[..., 1]) / SLOTS[-1]
    with np.errstate(divide='ignore', invalid='ignore'):
        aspect = advance / height / ASPECT
        ok = (aspect > ASPECT_TOL[0]) & (aspect < ASPECT_TOL[1]) & (np.abs(height_j / height - 1) < HEIGHT_TOL)
    out = []
    for i, j in np.argwhere(ok):
        adv, h = advance[i, j], height[i, j]
        want = c[i] + d[i, j] * (np.array(SLOTS[1:-1]) / SLOTS[-1])[:, None]
        off = np.hypot(*(want[:, None] - c[None]).transpose(2, 0, 1))      # 4 places x blobs
        at = off.argmin(1)
        off = off[np.arange(len(at)), at]
        if len(set(at) | {i, j}) < len(SLOTS) or off.max() > POSITION_TOL * adv:
            continue
        across = 3 if abs(d[i, j, 0]) >= abs(d[i, j, 1]) else 2
        hs = b[[i, *at, j], across]
        if hs.max() / hs.min() > 1 + HEIGHT_TOL:
            continue
        out.append((float(off.max() / adv + hs.std() / hs.mean()), c[i], c[j], float(np.median(hs))))
    return out


def _straighten(gray, first, last, height):
    """The code as a strip, RES picture pixels per display pixel, MARGIN around"""
    along = (last - first) / (SLOTS[-1] * ADVANCE)               # one display pixel to the right
    down = np.array([-along[1], along[0]]) / np.hypot(*along) * height / DIGIT_H
    x0 = (MARGIN + DIGIT_W / 2) * RES
    y0 = (MARGIN + DIGIT_H / 2) * RES
    m = np.array([[along[0] / RES, down[0] / RES, 0], [along[1] / RES, down[1] / RES, 0]], np.float64)
    m[:, 2] = first - m[:, :2] @ (x0, y0)
    w = (SLOTS[-1] * ADVANCE + DIGIT_W + 2 * MARGIN) * RES
    h = (DIGIT_H + 2 * MARGIN) * RES
    strip = cv2.warpAffine(gray, m, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)
    corners = [(m[:, :2] @ p + m[:, 2]).tolist() for p in ((0, 0), (w, 0), (w, h), (0, h))]
    return strip.astype(np.float32), corners


def _match(strip):
    """(code, the worst digit's score, its lead over the next best digit)"""
    code, worst, lead = '', 1.0, 1.0
    for slot in SLOTS:
        x = (MARGIN - 1 - SEARCH + slot * ADVANCE) * RES
        patch = strip[(MARGIN - 1 - SEARCH) * RES:(MARGIN + DIGIT_H + 1 + SEARCH) * RES,
                      x:x + (DIGIT_W + 2 + 2 * SEARCH) * RES]
        scores = [max(cv2.matchTemplate(patch, t, cv2.TM_CCOEFF_NORMED).max() for t in TEMPLATES[d]) for d in DIGITS]
        order = np.argsort(scores)[::-1]
        code += DIGITS[order[0]]
        worst = min(worst, scores[order[0]])
        lead = min(lead, scores[order[0]] - scores[order[1]])
    return code, float(worst), float(lead)


def _read_size(gray):
    """read() at one size: the best Reading, or None"""
    soft = cv2.GaussianBlur(gray, (0, 0), SOFTEN)
    rows = [r for b in _binaries(soft) for r in _rows(_blobs(b))]
    rows.sort(key=lambda r: r[0])
    # The same row is found at several thresholds: try it once in each direction
    tried, best = [], None
    for _, first, last, height in rows:
        if any(np.hypot(*(first - f)) + np.hypot(*(last - l)) < height * 0.3 for f, l in tried):
            continue
        if len(tried) == MAX_ROWS_TRIED:
            break
        tried.append((first, last))
        strip, corners = _straighten(soft, first, last, height)
        code, score, lead = _match(strip)
        if score >= MIN_SCORE and lead >= MIN_LEAD and (best is None or score > best.score):
            size = np.array(gray.shape[::-1], float)
            best = Reading(code, round(score, 3), (np.array(corners) / size).round(4).tolist())
    return best


def read(image):
    """The code in a picture (BGR or grey), as a Reading, or None"""
    gray = image if image.ndim == 2 else cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
    if max(gray.shape) > MAX_SIDE:
        k = MAX_SIDE / max(gray.shape)
        gray = cv2.resize(gray, None, fx=k, fy=k, interpolation=cv2.INTER_AREA)
    # Smallest first: it's the quickest, and enough for a display that fills
    # a good part of the picture
    for k in sorted(SIZES, reverse=True):
        small = gray if k == 1 else cv2.resize(gray, None, fx=1 / k, fy=1 / k, interpolation=cv2.INTER_AREA)
        found = _read_size(small)
        if found:
            return found
    return None


def read_jpeg(data):
    """read() of an encoded picture. Raises ValueError if it isn't one."""
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE) if data else None
    if img is None:
        raise ValueError('not a picture')
    return read(img)
