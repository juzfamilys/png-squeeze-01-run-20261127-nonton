#!/usr/bin/env python3
"""png-squeeze: squeeze screenshots into the smallest valid PNG.

Pure Python standard library (zlib, struct, os only). Reads every PNG in
MAKEFUN_INPUT_DIR, re-encodes each one losslessly -- the decoded pixels
are byte-identical -- with the smallest representation it can find, and
writes it to MAKEFUN_OUTPUT_DIR under the same relative name. Non-PNG
files are copied through unchanged. If a file cannot be decoded, or no
re-encoding beats the original, the original bytes are written instead,
so the run always produces a complete, valid output tree.

Strategies, all lossless:
  * colour reduction: RGB -> palette (<=256 colours, 1/2/4/8-bit),
    RGB -> grayscale where R == G == B, RGBA -> RGB where fully opaque,
    16-bit -> 8-bit where every sample's high byte equals its low byte,
    grayscale -> 1/2/4-bit where the largest sample fits;
  * filter search: per-scanline adaptive choice over all five PNG
    filters (small images), or the best single filter picked from
    evenly sampled scanlines (large images);
  * zlib search: level 9 with several memLevel / strategy settings,
    keeping the smallest stream;
  * ancillary chunks are dropped (IHDR, PLTE, tRNS, IDAT, IEND only).

Deterministic: the same input bytes always give the same output bytes.
No wall clock, no randomness, no unordered iteration; files are visited
in sorted order and every search is a function of the input pixels only
(the effort tier depends on pixel counts, never on timing).
"""

import os
import struct
import sys
import zlib
from collections import Counter

INPUT_DIR = os.environ.get("MAKEFUN_INPUT_DIR", "/input")
OUTPUT_DIR = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")

PNG_SIG = b"\x89PNG\r\n\x1a\n"
# abs() of a filter byte read as a signed byte, for filter costing.
_ABS = bytes((256 - b) if b >= 128 else b for b in range(256))
# Bit-expansion tables: one input byte -> the samples it holds, MSB first.
_EXPAND1 = [bytes(((v >> k) & 1) for k in range(7, -1, -1))
            for v in range(256)]
_EXPAND2 = [bytes(((v >> k) & 3) for k in (6, 4, 2, 0))
            for v in range(256)]
_EXPAND4 = [bytes(((v >> 4) & 15, v & 15)) for v in range(256)]
# Adam7 passes: (x0, y0, dx, dy).
_PASSES = [(0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4),
           (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2)]
_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


# --------------------------------------------------------------------------
# PNG parsing
# --------------------------------------------------------------------------

def _chunk(typ, data):
    return (struct.pack(">I", len(data)) + typ + data +
            struct.pack(">I", zlib.crc32(typ + data) & 0xFFFFFFFF))


def _parse(data):
    """Return (width, height, bit_depth, color_type, interlace, plte, trns,
    idat_bytes). Raises ValueError on malformed input."""
    if data[:8] != PNG_SIG:
        raise ValueError("not a PNG")
    pos = 8
    ihdr = plte = trns = None
    idat = bytearray()
    while pos + 8 <= len(data):
        (ln,) = struct.unpack(">I", data[pos:pos + 4])
        typ = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + ln]
        if len(body) != ln:
            raise ValueError("truncated chunk")
        if typ == b"IHDR":
            ihdr = body
        elif typ == b"PLTE":
            plte = body
        elif typ == b"tRNS":
            trns = body
        elif typ == b"IDAT":
            idat += body
        elif typ == b"IEND":
            break
        pos += 12 + ln
    if ihdr is None or len(ihdr) != 13:
        raise ValueError("no IHDR")
    w, h, bd, ct, comp, filt, inter = struct.unpack(">IIBBBBB", ihdr)
    if comp != 0 or filt != 0 or ct not in _CHANNELS:
        raise ValueError("unsupported PNG")
    if bd not in (1, 2, 4, 8, 16):
        raise ValueError("bad bit depth")
    if ct == 3 and plte is None:
        raise ValueError("palette image without PLTE")
    if w == 0 or h == 0:
        raise ValueError("empty image")
    return w, h, bd, ct, inter, plte, trns, bytes(idat)


def _png_dimensions(data):
    """(width, height) from the first bytes of a PNG, or None."""
    try:
        if data[:8] != PNG_SIG or len(data) < 33:
            return None
        w, h = struct.unpack(">II", data[16:24])
        return (w, h) if w and h else None
    except Exception:
        return None


# --------------------------------------------------------------------------
# Filtering (byte level; bpp = filter bytes per pixel, min 1)
# --------------------------------------------------------------------------

def _unfilter(ftype, raw, prev, bpp):
    n = len(raw)
    if ftype == 0:
        return bytearray(raw)
    out = bytearray(n)
    if ftype == 1:
        for i in range(n):
            a = out[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] + a) & 255
    elif ftype == 2:
        for i in range(n):
            out[i] = (raw[i] + prev[i]) & 255
    elif ftype == 3:
        for i in range(n):
            a = out[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] + ((a + prev[i]) >> 1)) & 255
    elif ftype == 4:
        for i in range(n):
            a = out[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            p = a + b - c
            pa = p - a if p >= a else a - p
            pb = p - b if p >= b else b - p
            pc = p - c if p >= c else c - p
            pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
            out[i] = (raw[i] + pr) & 255
    else:
        raise ValueError("bad filter type")
    return out


def _filter_one(ftype, raw, prev, bpp):
    n = len(raw)
    if ftype == 0:
        return raw
    out = bytearray(n)
    if ftype == 1:
        for i in range(n):
            a = raw[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] - a) & 255
    elif ftype == 2:
        for i in range(n):
            out[i] = (raw[i] - prev[i]) & 255
    elif ftype == 3:
        for i in range(n):
            a = raw[i - bpp] if i >= bpp else 0
            out[i] = (raw[i] - ((a + prev[i]) >> 1)) & 255
    elif ftype == 4:
        for i in range(n):
            a = raw[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            p = a + b - c
            pa = p - a if p >= a else a - p
            pb = p - b if p >= b else b - p
            pc = p - c if p >= c else c - p
            pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
            out[i] = (raw[i] - pr) & 255
    else:
        raise ValueError("bad filter type")
    return bytes(out)


def _cost(buf):
    return sum(buf.translate(_ABS))


# --------------------------------------------------------------------------
# Decoding to canonical RGBA rows (4 samples per pixel, sb bytes each)
# --------------------------------------------------------------------------

def _expand_subbyte(row, width, depth):
    if depth == 8:
        return row
    tab = _EXPAND1 if depth == 1 else _EXPAND2 if depth == 2 else _EXPAND4
    out = b"".join(tab[b] for b in row)
    return out[:width]


def _canonical_row(orow, width, bd, ct, plte, trns):
    """One unfiltered input-format row -> canonical RGBA row bytes."""
    ch = _CHANNELS[ct]
    if ct == 3:
        idx = _expand_subbyte(orow, width, bd)
        npal = len(plte) // 3
        # bytes.translate needs a full 256-byte table: pad short palettes.
        rt = (bytes(plte[i * 3] for i in range(npal)) + b"\x00" * 256)[:256]
        gt = (bytes(plte[i * 3 + 1] for i in range(npal)) + b"\x00" * 256)[:256]
        bt = (bytes(plte[i * 3 + 2] for i in range(npal)) + b"\x00" * 256)[:256]
        if trns:
            at = (bytes(trns[i] if i < len(trns) else 255
                        for i in range(npal)) + b"\x00" * 256)[:256]
        else:
            at = b"\xff" * 256
        out = bytearray(4 * width)
        out[0::4] = idx.translate(rt)
        out[1::4] = idx.translate(gt)
        out[2::4] = idx.translate(bt)
        out[3::4] = idx.translate(at)
        return bytes(out)
    if bd == 16:
        sb2 = 2 * width
        out = bytearray(8 * width)
        if ct == 0:
            g = orow
            out[0::8] = g[0::2]
            out[1::8] = g[1::2]
            out[2::8] = g[0::2]
            out[3::8] = g[1::2]
            out[4::8] = g[0::2]
            out[5::8] = g[1::2]
            if trns and len(trns) == 2:
                tv = trns
                alpha = bytearray(2 * width)
                for i in range(width):
                    s = orow[2 * i:2 * i + 2]
                    alpha[2 * i:2 * i + 2] = b"\x00\x00" if s == tv \
                        else b"\xff\xff"
                out[6::8] = bytes(alpha[0::2])
                out[7::8] = bytes(alpha[1::2])
            else:
                out[6::8] = b"\xff" * width
                out[7::8] = b"\xff" * width
        elif ct == 2:
            out[0::8] = orow[0::6]
            out[1::8] = orow[1::6]
            out[2::8] = orow[2::6]
            out[3::8] = orow[3::6]
            out[4::8] = orow[4::6]
            out[5::8] = orow[5::6]
            if trns and len(trns) == 6:
                alpha = bytearray(2 * width)
                for i in range(width):
                    s = orow[6 * i:6 * i + 6]
                    alpha[2 * i:2 * i + 2] = b"\x00\x00" if s == trns \
                        else b"\xff\xff"
                out[6::8] = bytes(alpha[0::2])
                out[7::8] = bytes(alpha[1::2])
            else:
                out[6::8] = b"\xff" * width
                out[7::8] = b"\xff" * width
        elif ct == 4:
            out[0::8] = orow[0::4]
            out[1::8] = orow[1::4]
            out[2::8] = orow[0::4]
            out[3::8] = orow[1::4]
            out[4::8] = orow[0::4]
            out[5::8] = orow[1::4]
            out[6::8] = orow[2::4]
            out[7::8] = orow[3::4]
        elif ct == 6:
            return bytes(orow)
        return bytes(out)
    # 8-bit or sub-byte input.
    if ct == 0:
        g = _expand_subbyte(orow, width, bd)
        out = bytearray(4 * width)
        out[0::4] = g
        out[1::4] = g
        out[2::4] = g
        out[3::4] = b"\xff" * width
        return bytes(out)
    if ct == 2:
        out = bytearray(4 * width)
        out[0::4] = orow[0::3]
        out[1::4] = orow[1::3]
        out[2::4] = orow[2::3]
        out[3::4] = b"\xff" * width
        return bytes(out)
    if ct == 4:
        out = bytearray(4 * width)
        out[0::4] = orow[0::2]
        out[1::4] = orow[0::2]
        out[2::4] = orow[0::2]
        out[3::4] = orow[1::2]
        return bytes(out)
    if ct == 6:
        return bytes(orow)
    raise ValueError("unsupported colour type")


def _decode(data):
    """Decode a PNG to canonical RGBA rows.

    Returns dict with w, h, sb (sample bytes, 1 or 2), rows (list of bytes,
    4*sb*w each), rows_orig (list of unfiltered input-format rows, or None
    for interlaced input), orig_size."""
    w, h, bd, ct, inter, plte, trns, idat = _parse(data)
    ch = _CHANNELS[ct]
    bpp = max(1, (ch * bd + 7) // 8)
    raw = zlib.decompress(bytes(idat))
    sb = 2 if bd == 16 else 1
    rows = []
    rows_orig = None
    if inter == 0:
        rb = (w * ch * bd + 7) // 8
        if len(raw) != h * (1 + rb):
            raise ValueError("IDAT size mismatch")
        pos = 0
        prev = bytes(rb)
        rows_orig = []
        for _ in range(h):
            ft = raw[pos]
            pos += 1
            orow = _unfilter(ft, raw[pos:pos + rb], prev, bpp)
            pos += rb
            prev = bytes(orow)
            rows_orig.append(prev)
            rows.append(_canonical_row(prev, w, bd, ct, plte, trns))
    elif inter == 1:
        buf = bytearray(4 * sb * w * h)
        pos = 0
        for (x0, y0, dx, dy) in _PASSES:
            pw = (w - x0 + dx - 1) // dx if w > x0 else 0
            ph = (h - y0 + dy - 1) // dy if h > y0 else 0
            if pw == 0 or ph == 0:
                continue
            rb = (pw * ch * bd + 7) // 8
            prev = bytes(rb)
            for j in range(ph):
                ft = raw[pos]
                pos += 1
                orow = _unfilter(ft, raw[pos:pos + rb], prev, bpp)
                pos += rb
                prev = bytes(orow)
                crow = _canonical_row(prev, pw, bd, ct, plte, trns)
                yy = y0 + j * dy
                for i in range(pw):
                    xx = x0 + i * dx
                    o = (yy * w + xx) * 4 * sb
                    buf[o:o + 4 * sb] = crow[i * 4 * sb:(i + 1) * 4 * sb]
        if pos != len(raw):
            raise ValueError("IDAT size mismatch")
        step = 4 * sb * w
        rows = [bytes(buf[i * step:(i + 1) * step]) for i in range(h)]
    else:
        raise ValueError("bad interlace method")
    # 16-bit images whose samples are all 8-bit values (hi == lo) drop to
    # 8-bit: the pixels are identical and every later step gets cheaper.
    if sb == 2:
        ok = True
        for row in rows:
            if (row[0::8] != row[1::8] or row[2::8] != row[3::8] or
                    row[4::8] != row[5::8] or row[6::8] != row[7::8]):
                ok = False
                break
        if ok:
            rows = [bytes(_reduce16(row)) for row in rows]
            sb = 1
    return {"w": w, "h": h, "sb": sb, "rows": rows, "rows_orig": rows_orig,
            "orig_size": len(data), "ct": ct, "bd": bd}


def _reduce16(row):
    out = bytearray(4 * (len(row) // 8))
    out[0::4] = row[0::8]
    out[1::4] = row[2::8]
    out[2::4] = row[4::8]
    out[3::4] = row[6::8]
    return out


# --------------------------------------------------------------------------
# Image statistics (from canonical rows; slice ops run in C)
# --------------------------------------------------------------------------

def _stats(img):
    w, sb, rows = img["w"], img["sb"], img["rows"]
    opaque = True
    gray = True
    maxv = 0
    distinct = set()  # distinct RGBA quads; None once over 256 colours
    eight = b"\xff" * w
    for row in rows:
        if sb == 1:
            r, g, b, a = row[0::4], row[1::4], row[2::4], row[3::4]
            if gray and (r != g or g != b):
                gray = False
            if opaque and a != eight:
                opaque = False
            if gray:
                m = max(r)
                if m > maxv:
                    maxv = m
            if distinct is not None:
                distinct.update(zip(r, g, b, a))
                if len(distinct) > 256:
                    distinct = None
        else:
            if gray and (row[0::8] != row[2::8] or row[1::8] != row[3::8]
                         or row[2::8] != row[4::8]
                         or row[3::8] != row[5::8]):
                gray = False
            if opaque and (row[6::8] != eight or row[7::8] != eight):
                opaque = False
    return {"opaque": opaque, "gray": gray, "maxv": maxv,
            "distinct": distinct}


# --------------------------------------------------------------------------
# Building candidate raw scanlines from canonical rows
# --------------------------------------------------------------------------

def _rows_rgb(img):
    w, sb, rows = img["w"], img["sb"], img["rows"]
    out = []
    if sb == 1:
        for row in rows:
            o = bytearray(3 * w)
            o[0::3] = row[0::4]
            o[1::3] = row[1::4]
            o[2::3] = row[2::4]
            out.append(bytes(o))
    else:
        for row in rows:
            o = bytearray(6 * w)
            o[0::6] = row[0::8]
            o[1::6] = row[1::8]
            o[2::6] = row[2::8]
            o[3::6] = row[3::8]
            o[4::6] = row[4::8]
            o[5::6] = row[5::8]
            out.append(bytes(o))
    return out


def _rows_gray(img):
    w, sb, rows = img["w"], img["sb"], img["rows"]
    if sb == 1:
        return [row[0::4] for row in rows]
    out = []
    for row in rows:
        o = bytearray(2 * w)
        o[0::2] = row[0::8]
        o[1::2] = row[1::8]
        out.append(bytes(o))
    return out


def _rows_gray_alpha(img):
    w, sb, rows = img["w"], img["sb"], img["rows"]
    out = []
    if sb == 1:
        for row in rows:
            o = bytearray(2 * w)
            o[0::2] = row[0::4]
            o[1::2] = row[3::4]
            out.append(bytes(o))
    else:
        for row in rows:
            o = bytearray(4 * w)
            o[0::4] = row[0::8]
            o[1::4] = row[1::8]
            o[2::4] = row[6::8]
            o[3::4] = row[7::8]
            out.append(bytes(o))
    return out


def _rows_palette(img, index_of):
    w, rows = img["w"], img["rows"]
    out = []
    for row in rows:
        out.append(bytes([index_of[c]
                          for c in zip(row[0::4], row[1::4],
                                       row[2::4], row[3::4])]))
    return out


def _pack(samples, depth, width):
    """Pack sample bytes (values 0..2**depth-1) to depth bits per sample."""
    if depth == 8:
        return samples
    per = 8 // depth
    pad = (-width) % per
    if pad:
        samples = samples + b"\x00" * pad
    n = len(samples) // per
    if depth == 4:
        hi = int.from_bytes(samples[0::2], "big")
        lo = int.from_bytes(samples[1::2], "big")
        mask = int.from_bytes(b"\xf0" * n, "big")
        return (((hi << 4) & mask) | lo).to_bytes(n, "big")
    if depth == 2:
        s0 = int.from_bytes(samples[0::4], "big")
        s1 = int.from_bytes(samples[1::4], "big")
        s2 = int.from_bytes(samples[2::4], "big")
        s3 = int.from_bytes(samples[3::4], "big")
        m_c0 = int.from_bytes(b"\xc0" * n, "big")
        m_30 = int.from_bytes(b"\x30" * n, "big")
        m_0c = int.from_bytes(b"\x0c" * n, "big")
        return (((s0 << 6) & m_c0) | ((s1 << 4) & m_30) |
                ((s2 << 2) & m_0c) | s3).to_bytes(n, "big")
    # depth == 1
    parts = []
    for k in range(8):
        parts.append(int.from_bytes(samples[k::8], "big"))
    masks = [0x80, 0x40, 0x20, 0x10, 0x08, 0x04, 0x02, 0x01]
    val = 0
    for k in range(8):
        mask = int.from_bytes(bytes([masks[k]]) * n, "big")
        val |= (parts[k] << (7 - k)) & mask
    return val.to_bytes(n, "big")


# --------------------------------------------------------------------------
# Filter search + zlib search for one candidate encoding
# --------------------------------------------------------------------------

def _filter_all(raw_rows, bpp, ftype):
    out = bytearray()
    prev = bytes(len(raw_rows[0])) if raw_rows else b""
    for row in raw_rows:
        out.append(ftype)
        out += _filter_one(ftype, row, prev, bpp)
        prev = row
    return bytes(out)


def _filter_adaptive(raw_rows, bpp):
    out = bytearray()
    prev = bytes(len(raw_rows[0])) if raw_rows else b""
    for row in raw_rows:
        best_c = None
        best_f = 0
        best_b = row
        for f in range(5):
            fb = _filter_one(f, row, prev, bpp)
            c = _cost(fb)
            if best_c is None or c < best_c:
                best_c, best_f, best_b = c, f, fb
        out.append(best_f)
        out += best_b
        prev = row
    return bytes(out)


def _best_single(raw_rows, bpp, sample_n=48):
    h = len(raw_rows)
    if h == 0:
        return 0
    step = max(1, h // sample_n)
    idxs = list(range(0, h, step))[:sample_n]
    costs = [0] * 5
    for idx in idxs:
        row = raw_rows[idx]
        prev = raw_rows[idx - 1] if idx > 0 else bytes(len(row))
        for f in range(5):
            costs[f] += _cost(_filter_one(f, row, prev, bpp))
    best_f = 0
    for f in range(1, 5):
        if costs[f] < costs[best_f]:
            best_f = f
    return best_f


def _compress_variants(data, variants):
    best = None
    for level, mem, strat in variants:
        co = zlib.compressobj(level, zlib.DEFLATED, 15, mem, strat)
        c = co.compress(data) + co.flush()
        if best is None or len(c) < len(best):
            best = c
    return best


def _encode(w, h, bd, ct, plte, trns, raw_rows, tier):
    """Filter + compress one candidate; return (png_size, png_bytes)."""
    if not raw_rows:
        raise ValueError("no rows")
    ch = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ct]
    bpp = max(1, (ch * bd + 7) // 8)
    streams = []
    if tier == 0:
        for f in range(5):
            streams.append(_filter_all(raw_rows, bpp, f))
        streams.append(_filter_adaptive(raw_rows, bpp))
        variants = [(9, 9, zlib.Z_DEFAULT_STRATEGY),
                    (9, 9, zlib.Z_FILTERED),
                    (9, 8, zlib.Z_DEFAULT_STRATEGY),
                    (6, 9, zlib.Z_DEFAULT_STRATEGY),
                    (9, 9, zlib.Z_FIXED)]
    elif tier == 1:
        streams.append(_filter_adaptive(raw_rows, bpp))
        streams.append(_filter_all(raw_rows, bpp,
                                   _best_single(raw_rows, bpp)))
        variants = [(9, 9, zlib.Z_DEFAULT_STRATEGY),
                    (9, 9, zlib.Z_FILTERED)]
    else:
        streams.append(_filter_all(raw_rows, bpp,
                                   _best_single(raw_rows, bpp)))
        variants = [(9, 9, zlib.Z_DEFAULT_STRATEGY)]
    best_idat = None
    for data in streams:
        c = _compress_variants(data, variants)
        if best_idat is None or len(c) < len(best_idat):
            best_idat = c
    ihdr = struct.pack(">IIBBBBB", w, h, bd, ct, 0, 0, 0)
    parts = [PNG_SIG, _chunk(b"IHDR", ihdr)]
    if plte:
        parts.append(_chunk(b"PLTE", plte))
    if trns:
        parts.append(_chunk(b"tRNS", trns))
    parts.append(_chunk(b"IDAT", best_idat))
    parts.append(_chunk(b"IEND", b""))
    png = b"".join(parts)
    return len(png), png


# --------------------------------------------------------------------------
# Per-image squeeze
# --------------------------------------------------------------------------

def _gray_depth(maxv):
    if maxv <= 1:
        return 1
    if maxv <= 3:
        return 2
    if maxv <= 15:
        return 4
    return 8


def _palette_depth(n):
    if n <= 2:
        return 1
    if n <= 4:
        return 2
    if n <= 16:
        return 4
    return 8


def _squeeze(data, total_px):
    img = _decode(data)
    w, h, sb = img["w"], img["h"], img["sb"]
    px = w * h
    if total_px > 4000000:
        tier = 2
    elif px <= 250000:
        tier = 0
    elif px <= 1500000:
        tier = 1
    else:
        tier = 2
    st = _stats(img)
    best = (img["orig_size"], None)  # (size, png); None means keep original

    def consider(size_png):
        nonlocal best
        size, png = size_png
        if size < best[0]:
            best = (size, png)

    if st["gray"]:
        if st["opaque"]:
            bd = _gray_depth(st["maxv"]) if sb == 1 else 16
            raw_rows = _rows_gray(img)
            if bd < 8:
                raw_rows = [_pack(r, bd, w) for r in raw_rows]
            consider(_encode(w, h, bd, 0, None, None, raw_rows, tier))
        else:
            bd = 16 if sb == 2 else 8
            consider(_encode(w, h, bd, 4, None, None,
                             _rows_gray_alpha(img), tier))
    elif st["distinct"] is not None and sb == 1:
        # Palette: try first-seen order, and frequency order on small
        # images (it usually filters better).
        quads = sorted(st["distinct"])
        orders = [quads]
        if tier <= 1:
            freq = Counter()
            for row in img["rows"]:
                freq.update(zip(row[0::4], row[1::4], row[2::4], row[3::4]))
            orders.append(sorted(quads, key=lambda c: (-freq[c], c)))
        seen_orders = set()
        for order in orders:
            key = tuple(order)
            if key in seen_orders:
                continue
            seen_orders.add(key)
            index_of = {c: i for i, c in enumerate(order)}
            plte = b"".join(bytes(c[:3]) for c in order)
            alphas = bytes(c[3] for c in order)
            trns = alphas if any(a != 255 for a in alphas) else None
            if trns is not None:
                while trns.endswith(b"\xff"):
                    trns = trns[:-1]
            bd = _palette_depth(len(order))
            raw_rows = _rows_palette(img, index_of)
            if bd < 8:
                raw_rows = [_pack(r, bd, w) for r in raw_rows]
            consider(_encode(w, h, bd, 3, plte, trns, raw_rows, tier))
        if tier == 0:
            # RGB(A) fallback: palette is not always the smallest.
            if st["opaque"]:
                consider(_encode(w, h, 8, 2, None, None,
                                 _rows_rgb(img), tier))
            else:
                consider(_encode(w, h, 8, 6, None, None,
                                 img["rows"], tier))
    else:
        if st["opaque"]:
            if (img["ct"] == 2 and img["bd"] == 8
                    and img["rows_orig"] is not None and sb == 1):
                # Input was already 8-bit RGB: reuse its unfiltered rows.
                consider(_encode(w, h, 8, 2, None, None,
                                 img["rows_orig"], tier))
            else:
                consider(_encode(w, h, 8 if sb == 1 else 16, 2, None,
                                 None, _rows_rgb(img), tier))
        else:
            consider(_encode(w, h, 8 if sb == 1 else 16, 6, None, None,
                             img["rows"], tier))
    if best[1] is None:
        return data
    return best[1]


# --------------------------------------------------------------------------
# Driver
# --------------------------------------------------------------------------

def main():
    in_dir = INPUT_DIR
    out_dir = OUTPUT_DIR
    os.makedirs(out_dir, exist_ok=True)
    entries = []
    if os.path.isdir(in_dir):
        for root, dirs, files in os.walk(in_dir):
            dirs.sort()
            for name in sorted(files):
                full = os.path.join(root, name)
                entries.append((os.path.relpath(full, in_dir), full))
    total_px = 0
    for rel, full in entries:
        if rel.lower().endswith(".png"):
            try:
                with open(full, "rb") as fh:
                    head = fh.read(33)
                dim = _png_dimensions(head)
                if dim:
                    total_px += dim[0] * dim[1]
            except OSError:
                pass
    for rel, full in entries:
        dest = os.path.join(out_dir, rel)
        parent = os.path.dirname(dest)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            with open(full, "rb") as fh:
                data = fh.read()
        except OSError:
            continue
        if not rel.lower().endswith(".png"):
            out = data
        else:
            try:
                out = _squeeze(data, total_px)
            except Exception:
                out = data
            if len(out) >= len(data):
                out = data
        with open(dest, "wb") as fh:
            fh.write(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
