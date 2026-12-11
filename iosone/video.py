"""Video decode helpers. H.264 access units use 4-byte AVCC lengths (ioscpy v4)."""
from __future__ import annotations
import io
import struct
import re
from pathlib import Path
import sys
import os
import threading
from PIL import Image

DECODER_DIR = Path(__file__).resolve().parent.parent / 'video_runtime'
FPS_OPTIONS = (15, 20, 30, 45)
CODEC_OPTIONS = ('auto', 'h264', 'h265', 'mjpeg')
DECODER_OPTIONS = ('auto', 'd3d11va', 'cuda', 'qsv', 'dxva2', 'cpu')
ENGINE_OPTIONS = ('pyav', 'native', 'off')


def engine_value(value):
    return value if value in ENGINE_OPTIONS else 'pyav'


VIDEO_MODES = ('native', 'native_hevc', 'pyav', 'mjpeg')
DEFAULT_VIDEO = {"video_codec": "h264", "video_engine": "native",
                 "video_decoder": "auto", "video_fps": 30}


def video_mode(data):
    """Read older settings without changing an explicit MJPEG or PyAV choice."""
    if data.get("video_codec") == "mjpeg" or data.get("video_engine") == "off":
        return "mjpeg"
    if data.get("video_codec") == "h265":
        return "native_hevc"
    engine = data.get("video_engine")
    return engine if engine in ("native", "pyav") else "native"


def mode_settings(mode, decoder="auto", fps=30):
    if mode not in VIDEO_MODES:
        mode = "native"
    return {"video_codec": "mjpeg" if mode == "mjpeg" else "h265" if mode == "native_hevc" else "h264",
            "video_engine": "off" if mode == "mjpeg" else "native" if mode == "native_hevc" else mode,
            "video_decoder": "cpu" if mode == "mjpeg" else decoder_value(decoder),
            "video_fps": fps_value(fps)}


def normalized_video(data):
    return mode_settings(video_mode(data), data.get("video_decoder", "auto"),
                         data.get("video_fps", 30))


def mode_backends(mode, native_ok, native_gpu, pyav_ok, pyav_gpu):
    if mode == "mjpeg":
        return ("cpu",)
    if mode == "native_hevc":
        return ("auto", *(b for b in DECODER_OPTIONS[1:-1] if b in native_gpu), "cpu")
    # If Native is not installed, its Auto fallback can still use PyAV.
    gpu = (native_gpu if native_ok else pyav_gpu if pyav_ok else ()) if mode == "native" else (
        pyav_gpu if pyav_ok else ())
    return ("auto", *(b for b in DECODER_OPTIONS[1:-1] if b in gpu), "cpu")


def decoder_value(value):
    return value if value in DECODER_OPTIONS else 'auto'


def hardware_backends():
    # Compiled-in backends, not proof that a physical GPU is available.
    try:
        load_av()
        from av.codec.hwaccel import hwdevices_available
        return tuple(name for name in DECODER_OPTIONS[1:-1] if name in hwdevices_available())
    except Exception:
        return ()


def fps_value(value):
    try:
        value = int(value)
    except (ValueError, TypeError):
        return 30
    return value if value in FPS_OPTIONS else 30


def codec_value(value):
    return value if value in CODEC_OPTIONS else 'mjpeg'


def avcc_nals(data: bytes):
    """Validate the wire format before it reaches FFmpeg."""
    result = []
    pos = 0
    while pos < len(data):
        if len(data) - pos < 4:
            raise ValueError('AVCC: thiếu độ dài NAL')
        length = struct.unpack_from('>I', data, pos)[0]
        pos += 4
        if not length or length > len(data) - pos:
            raise ValueError('AVCC: độ dài NAL không hợp lệ')
        nal = data[pos:pos + length]
        if nal[0] & 0x80 or not (1 <= (nal[0] & 31) <= 23):
            raise ValueError('AVCC: NAL header không hợp lệ')
        result.append(nal)
        pos += length
    if not result:
        raise ValueError('AVCC: khung rỗng')
    return result


def annexb(nals):
    return b''.join(b'\x00\x00\x00\x01' + nal for nal in nals)


def avcc_to_annexb(data: bytes) -> bytes:
    return annexb(avcc_nals(data))


def load_av():
    if DECODER_DIR.is_dir() and str(DECODER_DIR) not in sys.path:
        sys.path.insert(0, str(DECODER_DIR))
    import av
    return av


class D3D11StartupError(RuntimeError):
    """All bounded D3D11 startup configurations failed before a picture."""


_D3D11_LOCK = threading.Lock()
_D3D11_SUCCESS = {}
# Default adapter and explicit DXGI adapter indices. The default can refer to
# a different GPU on hybrid systems. In-band mode lets FFmpeg parse SPS/PPS
# before allocating hardware surfaces, without imposing display dimensions.
_D3D11_PROFILES = (
    (None, 'inband'),
    (None, 'legacy'),
    ('0', 'inband'),
    ('1', 'inband'),
    ('2', 'inband'),
)


def is_plain_baseline(config):
    """Annex-B SPS: profile 66 without constraint_set1 (not Constrained Baseline).
    Never rewrite a live bitstream or claim compatibility merely from this flag.
    """
    if not config:
        return False
    sps = [n for n in re.split(rb'\x00\x00(?:\x00)?\x01', config)
           if n and (n[0] & 31) == 7]
    return bool(sps) and all(len(n) >= 4 and n[1] == 66 and not (n[2] & 0x40)
                             for n in sps)


def _d3d11_cache_key(size, plain_baseline=False):
    return (size, 'plain-baseline') if plain_baseline else size


def d3d11_profiles(size, plain_baseline=False):
    override = os.getenv('IOSONE_D3D11_ADAPTER', '').strip()
    if override:
        if not override.isdecimal() or int(override) > 31:
            raise ValueError('IOSONE_D3D11_ADAPTER must be a DXGI adapter index 0..31')
        profiles = ((str(int(override)), 'inband'), (str(int(override)), 'legacy'))
    else:
        profiles = _D3D11_PROFILES
    # The FFmpeg DXVA mode table excludes ordinary Baseline. Only for
    # that SPS declaration, try its documented opt-in profile mismatch flag.
    # All other decoder/device compatibility checks remain active.
    if plain_baseline:
        profiles = tuple(p for device, mode in profiles
                         for p in (((device, mode), (device, 'inband-relaxed'))
                                   if mode == 'inband' else ((device, mode),)))
    with _D3D11_LOCK:
        preferred = _D3D11_SUCCESS.get(_d3d11_cache_key(size, plain_baseline))
    if preferred not in profiles:
        preferred = None
    return tuple(dict.fromkeys(((preferred,) if preferred else ()) + profiles))


def d3d11_label(profile):
    device, mode = profile
    return f'adapter={device if device is not None else "default"}, {mode}'


class H264Decoder:
    """One decoder per USB session, not shared across phones. Feed all NALs in order."""
    def __init__(self, backend='cpu', *, config=None, size=None):
        self.av = load_av()
        self.backend = backend
        self.confirmed = False
        if backend == 'd3d11va':
            self.context = None
            self._d3d11_config = config
            self._d3d11_size = tuple(size) if size is not None else None
            self._d3d11_plain_baseline = is_plain_baseline(config)
            self._d3d11_profiles = iter(d3d11_profiles(
                self._d3d11_size, self._d3d11_plain_baseline))
            self._d3d11_errors = []
            self.d3d11_profile = None
            self._d3d11_submitted = False
            self._d3d11_open_next()
            return
        if backend == 'cpu':
            self.context = self.av.CodecContext.create('h264', 'r')
        else:
            from av.codec.hwaccel import HWAccel
            hw = HWAccel(device_type=backend, allow_software_fallback=False)
            self.context = self.av.CodecContext.create('h264', 'r', hwaccel=hw)
        # Slice threads avoid frame-thread buffering and oversubscription on 10+ phones.
        self.context.thread_count = 1
        # Hardware decoders manage their own surfaces and threading.
        if backend == 'cpu':
            self.context.thread_type = 'SLICE'
        if size is not None:
            self.context.width, self.context.height = size
        if config:
            self.context.extradata = config
        self.context.open()

    def _d3d11_open_next(self):
        from av.codec.hwaccel import HWAccel
        self.context = None
        for profile in self._d3d11_profiles:
            device, mode = profile
            self.d3d11_profile = d3d11_label(profile)
            self._d3d11_current = profile
            try:
                hw = HWAccel(device_type='d3d11va', device=device,
                             allow_software_fallback=False)
                ctx = self.av.CodecContext.create('h264', 'r', hwaccel=hw)
                ctx.thread_count = 1
                ctx.thread_type = 'NONE'
                if mode == 'inband-relaxed':
                    # AVCodecContext option, NOT HWAccel.flags (device flags).
                    ctx.options = {'hwaccel_flags': '+allow_profile_mismatch'}
                if mode == 'legacy':
                    if self._d3d11_size:
                        ctx.width, ctx.height = self._d3d11_size
                    if self._d3d11_config:
                        ctx.extradata = self._d3d11_config
                ctx.open()
                if not ctx.is_hwaccel:
                    raise RuntimeError('D3D11VA hardware context not available')
                self.context = ctx
                return
            except Exception as exc:
                self._d3d11_errors.append(f'{self.d3d11_profile}: {exc}')
        raise D3D11StartupError('D3D11VA startup failed: ' + ' | '.join(self._d3d11_errors))

    def _decode_d3d11_frames(self, data):
        # Only retry the first access unit if it raised an exception. Once
        # accepted, subsequent packets may depend on it; never replay a P-frame
        # into a fresh decoder. The stream worker handles recovery at IDR.
        while True:
            try:
                frames = self.context.decode(self.av.Packet(data))
                if frames and not self.context.is_hwaccel:
                    raise RuntimeError('D3D11VA hardware decoder was not activated')
            except Exception as exc:
                if self._d3d11_submitted:
                    raise
                self._d3d11_errors.append(f'{self.d3d11_profile}: {exc}')
                self._d3d11_open_next()
                continue
            self._d3d11_submitted = True
            if frames:
                if not self.confirmed:
                    with _D3D11_LOCK:
                        _D3D11_SUCCESS[_d3d11_cache_key(
                            self._d3d11_size, self._d3d11_plain_baseline)] = self._d3d11_current
                self.confirmed = True
            return frames

    def decode(self, access_unit: bytes):
        # Each wire packet is a complete access unit, including SPS/PPS on IDR.
        return self.decode_annexb(avcc_to_annexb(access_unit))

    def flush(self):
        """Recover at an IDR without destroying the hardware context."""
        self.context.flush_buffers()

    def decode_frames(self, data):
        if self.backend == 'd3d11va':
            return self._decode_d3d11_frames(data)
        frames = self.context.decode(self.av.Packet(data))
        if frames:
            if self.backend != 'cpu' and not self.context.is_hwaccel:
                raise RuntimeError('Hardware decoder was not activated')
            self.confirmed = True
        return frames

    @staticmethod
    def frame_image(frame):
        result = frame.to_image()
        return result if result.mode == 'RGB' else result.convert('RGB')

    def decode_annexb(self, data):
        frames = self.decode_frames(data)
        return self.frame_image(frames[-1]) if frames else None


def decoder_available():
    try:
        H264Decoder()
        return True, ''
    except Exception as exc:
        return False, str(exc)


def decode_jpeg(data):
    with Image.open(io.BytesIO(data)) as src:
        return src.convert('RGB')


def raw_image(data):
    # Published PIL frames are read-only by convention. Copy before handing to callers.
    if isinstance(data, Image.Image):
        return data.copy()
    return decode_jpeg(data)


def upright_image(frame):
    _, _, orientation, data = frame
    img = raw_image(data)
    turns = {1: 0, 2: 180, 3: 270, 4: 90}.get(orientation, 0)
    return img.rotate(turns, expand=True) if turns else img
