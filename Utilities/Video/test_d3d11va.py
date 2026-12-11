"""Isolated hardware probe. No USB, Macro or app configuration is changed."""
import json
import struct
import subprocess
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from iosone.video import H264Decoder, avcc_nals, annexb, load_av

ROOT = Path(__file__).resolve().parent
SIZE = (750, 1334)
PROFILES = ('baseline', 'high', 'baseline_unconstrained')

def packets(profile):
    fixture = 'baseline' if profile == 'baseline_unconstrained' else profile
    data = (ROOT / f'video_d3d11_{fixture}.avcc').read_bytes()
    offset = 0
    while offset < len(data):
        if len(data) - offset < 4:
            raise ValueError('Incomplete fixture length')
        size = struct.unpack_from('>I', data, offset)[0]
        offset += 4
        if size == 0 or offset + size > len(data):
            raise ValueError('Invalid fixture access unit')
        packet = data[offset:offset + size]
        if profile == 'baseline_unconstrained':
            # Synthetic fixture only: the known Constrained Baseline sample
            # also conforms to Baseline. Remove its narrower declaration to
            # exercise the FFmpeg profile check seen on the live iPhone.
            # Never apply this transformation to live video.
            nals = avcc_nals(packet)
            adjusted = [n[:2] + bytes([0]) + n[3:]
                        if (n[0] & 31) == 7 and len(n) >= 4 and n[1] == 66
                        else n for n in nals]
            packet = b''.join(struct.pack('>I', len(n)) + n for n in adjusted)
        yield packet
        offset += size

def probe(backend, profile):
    av = load_av()
    # This process is isolated from the GUI and other decode threads.
    # Native logging includes HRESULT/adapter/pixel-format failures.
    av.logging.restore_default_callback()
    av.logging.set_libav_level(av.logging.VERBOSE)
    frames = list(packets(profile))
    config = annexb([n for n in avcc_nals(frames[0]) if n[0] & 31 in (7, 8)])
    decoder = H264Decoder(backend, config=config, size=SIZE)
    decoded = 0
    for packet in frames:
        image = decoder.decode(packet)
        if image is not None:
            if image.size != SIZE:
                raise RuntimeError(f'Wrong decoded dimensions: {image.size}')
            decoded += 1
    if decoded < 20 or not decoder.confirmed:
        raise RuntimeError(f'Insufficient output: {decoded}/{len(frames)}')
    return {'ok': True, 'backend': backend, 'profile': profile,
            'sps': [{'profile_idc': n[1], 'constraints': n[2], 'level_idc': n[3]} for n in avcc_nals(frames[0]) if (n[0] & 31) == 7 and len(n) >= 4],
            'size': list(SIZE), 'submitted': len(frames), 'decoded': decoded,
            'gpu_confirmed': backend != 'cpu' and bool(decoder.context.is_hwaccel),
            'startup_mode': getattr(decoder, 'd3d11_profile', None),
            'startup_errors': getattr(decoder, '_d3d11_errors', []),
            'pyav': av.__version__,
            'ffmpeg_libraries': {k: list(v) for k, v in av.library_versions.items()}}

def main():
    if len(sys.argv) == 4 and sys.argv[1] == '--one':
        try:
            print(json.dumps(probe(sys.argv[2], sys.argv[3])))
            return 0
        except Exception as exc:
            print(json.dumps({'ok': False, 'error': str(exc)}))
            return 1
    report = {'scope': 'Synthetic H.264, 750x1334, baseline/high/baseline_unconstrained (synthetic SPS declaration), 24 access units per test; no USB or Macro',
              'tests': {}}
    for backend in ('cpu', 'd3d11va', 'cuda'):
        for profile in PROFILES:
            key = backend + '/' + profile
            print('Testing', key, flush=True)
            try:
                result = subprocess.run([sys.executable, str(Path(__file__).resolve()),
                                         '--one', backend, profile], capture_output=True,
                                        text=True, errors='replace', timeout=45)
                try:
                    status = json.loads(result.stdout.strip().splitlines()[-1])
                except (ValueError, IndexError):
                    status = {'ok': False, 'error': 'No result from decoder process'}
                status['exit_code'] = result.returncode
                status['ffmpeg_log'] = result.stderr[-16000:]
            except subprocess.TimeoutExpired:
                status = {'ok': False, 'error': 'Decoder process timed out (45s)'}
            report['tests'][key] = status
            print(key, 'PASS' if status.get('ok') else 'FAIL', flush=True)
    path = ROOT / 'D3D11VA_Selftest_Result.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print('Result:', path)
    return 0 if all(report['tests']['d3d11va/'+p].get('ok') for p in PROFILES) else 1

if __name__ == '__main__':
    sys.exit(main())
