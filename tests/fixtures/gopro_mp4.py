"""Synthesise GoPro-shaped MP4 side tracks (``tmcd``, ``gpmd``, ``fdsc``).

Why this module exists
----------------------
ffmpeg 9.0.1 cannot *create* these tracks from scratch:

* the raw ``data`` demuxer yields ``codec_id=none``, so ``-c copy -tag:d gpmd``
  is rejected with ``Tag gpmd incompatible with output codec id '0'``;
* ``tmcd`` and ``fdsc`` are ``codec_id=none`` even when read back out of real
  footage, which is exactly why ``-map 0 -c copy -copy_unknown`` fails
  (see ``docs/ffmpeg-invariants.md`` #1).

So we let ffmpeg mux the video + audio, and then splice the data tracks into
the ``moov`` ourselves.  ffmpeg's own mp4 output puts ``moov`` last, so we can
keep every existing byte -- and therefore every existing chunk offset -- at its
original position, append a second ``mdat`` holding the new samples, and
rewrite only the trailing ``moov``.

The resulting ``gpmd`` track probes as ``codec_name=bin_data``,
``codec_tag_string=gpmd``, ``handler_name='GoPro MET'`` -- the same triple the
real cameras produce.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

# --------------------------------------------------------------------------
# GPMF (GoPro Metadata Format) -- key / type / structure-size / repeat / value
# --------------------------------------------------------------------------


def klv(key: bytes, typ: bytes, structsize: int, repeat: int, payload: bytes) -> bytes:
    """One GPMF KLV record, payload zero-padded to a 4-byte boundary."""
    assert len(key) == 4 and len(typ) == 1
    return key + typ + bytes([structsize]) + struct.pack(">H", repeat) + payload + b"\x00" * (
        -len(payload) % 4
    )


def nest(key: bytes, inner: bytes) -> bytes:
    """A nested GPMF container (type ``\\0``); repeat is the inner byte length."""
    return key + b"\x00" + b"\x01" + struct.pack(">H", len(inner)) + inner + b"\x00" * (
        -len(inner) % 4
    )


def gpmf_payload(index: int, device_name: bytes = b"Fixture HERO", samples: int = 200) -> bytes:
    """One second of plausible GPMF: a DEVC holding an ACCL stream.

    Structurally faithful (walkable by a GPMF parser); the sample values are
    synthetic and carry no real telemetry.
    """
    strm = b""
    strm += klv(b"STMP", b"J", 8, 1, struct.pack(">Q", index * 1_001_000))
    strm += klv(b"TSMP", b"L", 4, 1, struct.pack(">L", samples))
    strm += klv(b"STNM", b"c", 1, 24, b"Accelerometer (up/bck/l)")
    strm += klv(b"SIUN", b"c", 1, 4, b"m/s\xb2")
    strm += klv(b"SCAL", b"s", 2, 1, struct.pack(">h", 418))
    accl = b"".join(
        struct.pack(">hhh", (i * 7) % 2048 - 1024, (i * 13) % 2048 - 1024, (i * 29) % 2048 - 1024)
        for i in range(samples)
    )
    strm += klv(b"ACCL", b"s", 6, samples, accl)

    devc = klv(b"DVID", b"L", 4, 1, struct.pack(">L", 0x1001))
    devc += klv(b"DVNM", b"c", 1, len(device_name), device_name)
    devc += nest(b"STRM", strm)
    return nest(b"DEVC", devc)


# --------------------------------------------------------------------------
# ISO BMFF box construction
# --------------------------------------------------------------------------

MATRIX = struct.pack(">9i", 0x10000, 0, 0, 0, 0x10000, 0, 0, 0, 0x40000000)
LANG_ENG = 0x15C7


def box(typ: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body) + 8) + typ + body


def full_box(typ: bytes, version_flags: int, body: bytes) -> bytes:
    return box(typ, struct.pack(">I", version_flags) + body)


# ``gmhd`` as ffmpeg's mov muxer emits it for a gpmd/fdsc style track.
_GMHD = box(
    b"gmhd",
    box(b"gmin", b"\x00" * 4 + struct.pack(">HHHHHH", 0x40, 0x8000, 0x8000, 0x8000, 0, 0))
    + box(b"text", struct.pack(">HHHH", 1, 0, 0, 0) + MATRIX + b"\x00" * 8),
)
_NMHD = full_box(b"nmhd", 0, b"")
_DINF = box(b"dinf", full_box(b"dref", 0, struct.pack(">I", 1) + full_box(b"url ", 1, b"")))


def _hdlr(handler_type: bytes, name: str) -> bytes:
    return full_box(
        b"hdlr", 0, b"\x00" * 4 + handler_type + b"\x00" * 12 + name.encode("ascii") + b"\x00"
    )


@dataclass
class DataTrack:
    """A side track to splice into an existing MP4."""

    tag: bytes  # 4CC written into the stsd sample entry, e.g. b"gpmd"
    handler_type: bytes  # b"meta" or b"tmcd"
    handler_name: str  # e.g. "GoPro MET"
    timescale: int  # media timescale
    samples: list[bytes]  # one entry per sample
    sample_duration: int  # in media timescale units, constant
    sample_entry: bytes  # the stsd entry body after the 4CC (see builders below)
    media_header: bytes  # _NMHD or _GMHD

    @property
    def duration(self) -> int:
        return self.sample_duration * len(self.samples)


def gpmd_track(payloads: list[bytes], handler_name: str = "GoPro MET") -> DataTrack:
    """A ``gpmd`` GPMF track, one sample per 1.001 s, media timescale 1000."""
    return DataTrack(
        tag=b"gpmd",
        handler_type=b"meta",
        handler_name=handler_name,
        timescale=1000,
        samples=payloads,
        sample_duration=1001,
        sample_entry=b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 4,
        media_header=_GMHD,
    )


def fdsc_track(n_samples: int, timescale: int = 60000, sample_duration: int = 1001) -> DataTrack:
    """A HERO8-only ``fdsc`` track. Content is opaque in the real cameras too."""
    return DataTrack(
        tag=b"fdsc",
        handler_type=b"meta",
        handler_name="GoPro SOS",
        timescale=timescale,
        samples=[struct.pack(">I", i) + b"FDSC" for i in range(n_samples)],
        sample_duration=sample_duration,
        sample_entry=b"\x00" * 6 + struct.pack(">H", 1) + b"\x00" * 4,
        media_header=_GMHD,
    )


def tmcd_track(n_frames: int, start_frame: int, timescale: int = 60000,
               frame_duration: int = 1001, fps_rounded: int = 60) -> DataTrack:
    """A QuickTime timecode track -- one sample holding the start frame number.

    The real cameras carry one of these; it is the reason
    ``-map 0 -c copy -copy_unknown`` fails, so the fixtures must have it.
    """
    entry = (
        b"\x00" * 6
        + struct.pack(">H", 1)  # data_reference_index
        + struct.pack(">I", 0)  # reserved
        + struct.pack(">I", 0)  # flags (0 = non-drop-frame)
        + struct.pack(">I", timescale)
        + struct.pack(">I", frame_duration)
        + bytes([fps_rounded])
        + b"\x00" * 3
    )
    return DataTrack(
        tag=b"tmcd",
        handler_type=b"tmcd",
        handler_name="GoPro TCD",
        timescale=timescale,
        samples=[struct.pack(">I", start_frame)],
        sample_duration=n_frames * frame_duration,
        sample_entry=entry,
        media_header=_NMHD,
    )


def _build_trak(track: DataTrack, track_id: int, chunk_offset: int, movie_timescale: int) -> bytes:
    n = len(track.samples)
    stsd = full_box(
        b"stsd",
        0,
        struct.pack(">I", 1)
        + box(track.tag, track.sample_entry),
    )
    stts = full_box(b"stts", 0, struct.pack(">III", 1, n, track.sample_duration))
    stsc = full_box(b"stsc", 0, struct.pack(">IIII", 1, 1, n, 1))
    stsz = full_box(
        b"stsz",
        0,
        struct.pack(">II", 0, n) + b"".join(struct.pack(">I", len(s)) for s in track.samples),
    )
    stco = full_box(b"stco", 0, struct.pack(">II", 1, chunk_offset))
    stbl = box(b"stbl", stsd + stts + stsc + stsz + stco)
    minf = box(b"minf", track.media_header + _DINF + stbl)
    mdhd = full_box(
        b"mdhd", 0, struct.pack(">IIIIHH", 0, 0, track.timescale, track.duration, LANG_ENG, 0)
    )
    mdia = box(b"mdia", mdhd + _hdlr(track.handler_type, track.handler_name) + minf)

    movie_duration = round(track.duration * movie_timescale / track.timescale)
    tkhd = full_box(
        b"tkhd",
        3,  # enabled | in-movie
        struct.pack(">IIII", 0, 0, track_id, 0)
        + struct.pack(">I", movie_duration)
        + b"\x00" * 8
        + struct.pack(">HHHH", 0, 0, 0, 0)
        + MATRIX
        + struct.pack(">II", 0, 0),
    )
    elst = full_box(b"elst", 0, struct.pack(">IIiI", 1, movie_duration, 0, 0x10000))
    return box(b"trak", tkhd + box(b"edts", elst) + mdia)


# --------------------------------------------------------------------------
# Splicing
# --------------------------------------------------------------------------


def _top_level_boxes(data: bytes) -> list[tuple[bytes, int, int]]:
    out, off = [], 0
    while off < len(data):
        (size,) = struct.unpack_from(">I", data, off)
        typ = data[off + 4 : off + 8]
        if size == 0:
            size = len(data) - off
        if size < 8:
            raise ValueError(f"bad box size {size} at {off}")
        out.append((typ, off, size))
        off += size
    return out


def _moov_children(data: bytes, moov_off: int, moov_size: int) -> list[tuple[bytes, int, int]]:
    out, off, end = [], moov_off + 8, moov_off + moov_size
    while off < end:
        (size,) = struct.unpack_from(">I", data, off)
        out.append((data[off + 4 : off + 8], off, size))
        off += size
    return out


def add_data_tracks(mp4: bytes, tracks: list[DataTrack]) -> bytes:
    """Return ``mp4`` with ``tracks`` appended after its existing tracks.

    Requires ``moov`` to be the last top-level box (true of ffmpeg output
    without ``+faststart``).  Existing chunk offsets are untouched.
    """
    boxes = _top_level_boxes(mp4)
    if boxes[-1][0] != b"moov":
        raise ValueError("moov must be the last top-level box (do not use +faststart)")
    _, moov_off, moov_size = boxes[-1]

    children = _moov_children(mp4, moov_off, moov_size)
    mvhd = next(c for c in children if c[0] == b"mvhd")
    movie_timescale, next_track_id = struct.unpack_from(">I", mp4, mvhd[1] + 8 + 12)[0], None
    (next_track_id,) = struct.unpack_from(">I", mp4, mvhd[1] + mvhd[2] - 4)

    head = mp4[:moov_off]
    new_mdat_payload = b"".join(s for t in tracks for s in t.samples)
    mdat_start = len(head) + 8

    new_traks, cursor, tid = [], mdat_start, next_track_id
    for t in tracks:
        new_traks.append(_build_trak(t, tid, cursor, movie_timescale))
        cursor += sum(len(s) for s in t.samples)
        tid += 1

    # rebuild moov: mvhd (next_track_id bumped), existing traks, new traks, rest
    mvhd_bytes = bytearray(mp4[mvhd[1] : mvhd[1] + mvhd[2]])
    mvhd_bytes[-4:] = struct.pack(">I", tid)
    existing = [mp4[o : o + s] for typ, o, s in children if typ == b"trak"]
    trailing = [mp4[o : o + s] for typ, o, s in children if typ not in (b"mvhd", b"trak")]
    moov = box(
        b"moov",
        bytes(mvhd_bytes) + b"".join(existing) + b"".join(new_traks) + b"".join(trailing),
    )

    mdat = struct.pack(">I", len(new_mdat_payload) + 8) + b"mdat" + new_mdat_payload
    return head + mdat + moov
