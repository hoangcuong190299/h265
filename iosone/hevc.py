"""HEVC length-prefixed access units (4-byte big-endian lengths)."""
import struct

PARAM_TYPES = (32, 33, 34)  # VPS, SPS, PPS
RANDOM_ACCESS = frozenset(range(16, 22))  # BLA, IDR, CRA
LEADING = frozenset((6, 7, 8, 9))  # RADL/RASL after random access

def nal_type(nal):
    if len(nal) < 2 or nal[0] & 0x80 or not (nal[1] & 7):
        raise ValueError("HEVC: invalid NAL header")
    if ((nal[0] & 1) << 5) | (nal[1] >> 3):
        raise ValueError("HEVC: multilayer streams are not supported")
    return (nal[0] >> 1) & 63

def hvcc_nals(data):
    out = []
    pos = 0
    while pos < len(data):
        if len(data) - pos < 4:
            raise ValueError("HEVC: truncated NAL length")
        length = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        if length < 2 or length > len(data) - pos:
            raise ValueError("HEVC: invalid NAL length")
        nal = data[pos:pos+length]
        nal_type(nal)
        out.append(nal)
        pos += length
    if not out:
        raise ValueError("HEVC: empty access unit")
    return out
