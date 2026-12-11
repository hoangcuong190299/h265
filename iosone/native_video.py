"""Optional Windows x64 FFmpeg decoder (ABI 2); no native renderer."""
from __future__ import annotations
import ctypes as C
import os
import struct
import threading
from pathlib import Path
from PIL import Image
from .video import avcc_to_annexb, is_plain_baseline, DECODER_OPTIONS

RUNTIME = Path(__file__).resolve().parent.parent / 'native_runtime'
_LOCK = threading.Lock()
_LIB = None
_DIR = None

def _sig(lib, name, result, *args):
    f = getattr(lib, name)
    f.restype, f.argtypes = result, list(args)

def decoder_library():
    global _LIB, _DIR
    with _LOCK:
        if _LIB is not None:
            return _LIB
        if os.name != 'nt' or struct.calcsize('P') != 8:
            raise RuntimeError('Native decoder requires Windows x64')
        path = (RUNTIME / 'iosone_decode.dll').resolve()
        if not path.is_file():
            raise RuntimeError('Thiếu iosone_decode.dll; chạy Utilities/Build/Build_Full_Native.cmd')
        directory = os.add_dll_directory(str(path.parent))
        try:
            # Restrict DLL lookup to this directory and normal trusted DLL locations.
            lib = C.CDLL(str(path), winmode=0x1100)
            _sig(lib, 'iosone_decoder_abi', C.c_int)
            if lib.iosone_decoder_abi() != 2:
                raise RuntimeError('Native DLL cũ (cần ABI 2); chạy Utilities/Build/Build_Full_Native.cmd')
            _sig(lib, 'iosone_decoder_supports', C.c_int, C.c_char_p)
            _sig(lib, 'iosone_decoder_create', C.c_void_p, C.c_char_p, C.c_int, C.POINTER(C.c_int))
            # Optional extension; ABI-2 H.264-only DLLs remain usable.
            if hasattr(lib, 'iosone_decoder_supports_codec') and hasattr(lib, 'iosone_decoder_create_codec'):
                _sig(lib, 'iosone_decoder_supports_codec', C.c_int, C.c_char_p, C.c_int)
                _sig(lib, 'iosone_decoder_create_codec', C.c_void_p, C.c_char_p, C.c_int, C.c_int, C.POINTER(C.c_int))
            _sig(lib, 'iosone_decoder_destroy', None, C.c_void_p)
            _sig(lib, 'iosone_decoder_flush', None, C.c_void_p)
            _sig(lib, 'iosone_decoder_feed', C.c_int, C.c_void_p, C.c_void_p, C.c_int)
            _sig(lib, 'iosone_decoder_rgb', C.c_int, C.c_void_p, C.POINTER(C.c_void_p),
                 C.POINTER(C.c_int), C.POINTER(C.c_int), C.POINTER(C.c_int))
            _sig(lib, 'iosone_decoder_error', C.c_int, C.c_int, C.c_void_p, C.c_int)
        except Exception:
            directory.close()
            raise
        _DIR, _LIB = directory, lib
        return lib

def native_backends():
    try:
        lib = decoder_library()
        return tuple(b for b in DECODER_OPTIONS[1:-1] if lib.iosone_decoder_supports(b.encode('ascii')))
    except Exception:
        return ()

def native_available():
    decoder = None
    try:
        decoder = NativeH264Decoder('cpu')
        return True, ''
    except Exception as exc:
        return False, str(exc)
    finally:
        if decoder is not None:
            decoder.close()

def native_routes(preference, native_ok, pyav_ok, native_gpu, pyav_gpu):
    """Try the requested GPU via Native, then PyAV on the same GPU.
    CPU only comes last; selecting CPU must never try a GPU."""
    if preference == 'cpu':
        order = ('cpu',)
    else:
        available = tuple(dict.fromkeys((*native_gpu, *pyav_gpu)))
        order = tuple(dict.fromkeys((*( () if preference == 'auto' else (preference,)), *available, 'cpu')))
    result = []
    for backend in order:
        for engine, ok, gpu in (('native', native_ok, native_gpu), ('pyav', pyav_ok, pyav_gpu)):
            if ok and (backend == 'cpu' or backend in gpu):
                result.append((engine, backend))
    return tuple(result)

class NativeH264Decoder:
    """One decoder per video worker. Only its owner thread calls into C++.
    The latest retained frame is converted when the stream worker publishes.
    """
    def __init__(self, backend='cpu', *, config=None, size=None):
        self.handle = None
        self.lib = decoder_library()
        self.backend = backend
        self.confirmed = False
        self._submitted = False
        self._relaxed = False
        self._allow_relaxed = backend == 'd3d11va' and is_plain_baseline(config)
        self.d3d11_profile = 'native-inband' if backend == 'd3d11va' else None
        self._open(False)

    def _error(self, code):
        buf = C.create_string_buffer(256)
        self.lib.iosone_decoder_error(code, buf, len(buf))
        return f'{code}: {buf.value.decode("utf-8", "replace")}'

    def _open(self, relaxed):
        err = C.c_int()
        self.handle = self.lib.iosone_decoder_create(self.backend.encode('ascii'), int(relaxed), C.byref(err))
        if not self.handle:
            raise RuntimeError('Native H.264 init: ' + self._error(err.value))
        self._relaxed = relaxed
        if relaxed:
            self.d3d11_profile = 'native-inband-relaxed'

    def decode_frames(self, data):
        if not self.handle or not 0 < len(data) <= 32*1024*1024:
            raise ValueError('Invalid Native video packet or closed decoder')
        ptr = C.cast(C.c_char_p(data), C.c_void_p)
        ret = self.lib.iosone_decoder_feed(self.handle, ptr, len(data))
        # Only replay the initial complete IDR, not dependent P frames.
        if ret < 0 and not self._submitted and self._allow_relaxed and not self._relaxed:
            self.close()
            self._open(True)
            ret = self.lib.iosone_decoder_feed(self.handle, ptr, len(data))
        if ret < 0:
            raise RuntimeError('Native video decode: ' + self._error(ret))
        self._submitted = True
        if ret:
            self.confirmed = True
            return [True]  # marker for latest retained C++ AVFrame, not a borrowed pixel pointer
        return []

    def frame_image(self, marker):
        if not self.handle or not marker:
            raise ValueError('No Native frame')
        ptr = C.c_void_p()
        w, h, stride = C.c_int(), C.c_int(), C.c_int()
        ret = self.lib.iosone_decoder_rgb(self.handle, C.byref(ptr), C.byref(w), C.byref(h), C.byref(stride))
        if ret < 0:
            raise RuntimeError('Native RGB: ' + self._error(ret))
        if not ptr.value or not (1 <= w.value <= 4096 and 1 <= h.value <= 4096 and w.value*3 <= stride.value <= w.value*3+31):
            raise RuntimeError('Native invalid RGB frame')
        return Image.frombytes('RGB', (w.value,h.value), C.string_at(ptr, stride.value*h.value),
                               'raw','RGB',stride.value,1)

    def decode_annexb(self, data):
        frames = self.decode_frames(data)
        return self.frame_image(frames[-1]) if frames else None

    def decode(self, access_unit):
        return self.decode_annexb(avcc_to_annexb(access_unit))

    def flush(self):
        if not self.handle:
            raise RuntimeError('Native decoder closed')
        self.lib.iosone_decoder_flush(self.handle)

    def close(self):
        if getattr(self, 'handle', None):
            self.lib.iosone_decoder_destroy(self.handle)
            self.handle = None

    def __del__(self):
        self.close()


def native_hevc_backends():
    try:
        lib = decoder_library()
        return tuple(b for b in DECODER_OPTIONS[1:-1]
                     if lib.iosone_decoder_supports_codec(b.encode('ascii'), 265))
    except Exception:
        return ()

def native_hevc_available():
    decoder = None
    try:
        decoder = NativeHEVCDecoder('cpu')
        return True, ''
    except Exception as exc:
        return False, str(exc)
    finally:
        if decoder is not None:
            decoder.close()

class NativeHEVCDecoder(NativeH264Decoder):
    """HEVC extension requires a freshly built native DLL."""
    def __init__(self, backend='cpu', *, config=None, size=None):
        super().__init__(backend, config=None, size=size)
        self._allow_relaxed = False

    def _open(self, relaxed):
        if not hasattr(self.lib, 'iosone_decoder_create_codec') or not hasattr(self.lib, 'iosone_decoder_supports_codec'):
            raise RuntimeError('DLL hiện tại chỉ có H.264; cần build Native H.265')
        err = C.c_int()
        self.handle = self.lib.iosone_decoder_create_codec(self.backend.encode('ascii'), 0, 265, C.byref(err))
        if not self.handle:
            raise RuntimeError('Native H.265 init: ' + self._error(err.value))
        self._relaxed = False
        self.d3d11_profile = 'native-hevc' if self.backend == 'd3d11va' else None

    def decode(self, access_unit):
        from .hevc import hvcc_nals
        from .video import annexb
        return self.decode_annexb(annexb(hvcc_nals(access_unit)))
