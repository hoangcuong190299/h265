"""Build optional native Windows decoder, test staging, then activate.
No downloads, package installation, or silent configuration changes.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def sdk_errors(sdk: Path) -> list[str]:
    required = ['include/libavcodec/avcodec.h', 'include/libavutil/hwcontext.h',
                'include/libswscale/swscale.h', 'lib/avcodec.lib',
                'lib/avutil.lib', 'lib/swscale.lib']
    missing = [x for x in required if not (sdk / x).is_file()]
    for name in ('avcodec', 'avutil', 'swscale'):
        if not any((sdk / 'bin').glob(name + '*.dll')):
            missing.append('bin/' + name + '*.dll')
    return missing


def is_x64_dll(path: Path) -> bool:
    try:
        with path.open('rb') as f:
            if f.read(2) != b'MZ': return False
            f.seek(0x3c)
            offset = struct.unpack('<I', f.read(4))[0]
            f.seek(offset)
            if f.read(4) != b'PE\0\0': return False
            hdr = f.read(20)
            return len(hdr) == 20 and struct.unpack_from('<H', hdr)[0] == 0x8664 and bool(struct.unpack_from('<H', hdr, 18)[0] & 0x2000)
    except (OSError, struct.error):
        return False


def cmake_path(explicit=None):
    if explicit: return str(Path(explicit).resolve())
    found = shutil.which('cmake')
    if found: return found
    pf = Path(os.environ.get('ProgramFiles', r'C:\Program Files'))
    pf86 = Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'))
    candidates = [pf / 'CMake/bin/cmake.exe']
    vswhere = pf86 / 'Microsoft Visual Studio/Installer/vswhere.exe'
    if vswhere.is_file():
        r = subprocess.run([str(vswhere), '-latest', '-products', '*', '-requires',
                            'Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
                            '-property', 'installationPath'], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            candidates.append(Path(r.stdout.strip().splitlines()[0]) / 'Common7/IDE/CommonExtensions/Microsoft/CMake/CMake/bin/cmake.exe')
    for p in candidates:
        if p.is_file(): return str(p)
    raise RuntimeError('CMake not found. Install CMake and Visual Studio Build Tools with Windows SDK.')


def select_sdk(explicit=None):
    paths = []
    if explicit: paths.append(Path(explicit))
    else:
        if os.environ.get('FFMPEG_ROOT'): paths.append(Path(os.environ['FFMPEG_ROOT']))
        paths.append(ROOT / 'ffmpeg_sdk')
        if os.environ.get('VCPKG_ROOT'):
            paths.append(Path(os.environ['VCPKG_ROOT']) / 'installed/x64-windows')
    for p in paths:
        if not sdk_errors(p): return p.resolve()
    if explicit:
        raise RuntimeError('Invalid FFmpeg SDK: ' + ', '.join(sdk_errors(paths[0])))
    print('FFmpeg SDK x64 is required (include, lib, bin). No download will be performed.')
    val = input('Enter FFmpeg SDK directory, or Enter to cancel: ').strip().strip('"')
    if not val: raise RuntimeError('Cancelled: no SDK selected.')
    return select_sdk(val)


def run(cmd, log, env=None):
    print('>', ' '.join(str(x) for x in cmd), flush=True)
    with log.open('ab') as f:
        f.write(('\n> ' + subprocess.list2cmdline(list(map(str,cmd))) + '\n').encode('utf-8'))
        f.flush()
        p = subprocess.run(list(map(str, cmd)), cwd=ROOT, stdout=f, stderr=subprocess.STDOUT, env=env)
    if p.returncode:
        # Surface the actual compiler/test failure in CI, not just the exit code.
        with log.open('rb') as f:
            f.seek(max(0, log.stat().st_size - 24000))
            tail = f.read().decode('utf-8', errors='replace')
        print(tail, flush=True)
        raise RuntimeError(f'Command failed ({p.returncode}). See {log.name}.')


@contextmanager
def diagnostic_work(log: Path):
    work = Path(tempfile.mkdtemp(prefix='native-build-', dir=ROOT))
    try:
        yield work
    except BaseException:
        diag = HERE / 'Native_Build_Diagnostics.txt'
        try:
            with diag.open('w', encoding='utf-8') as out:
                out.write('Preserved build directory: ' + str(work) + '\n')
                for name in ('CMakeConfigureLog.yaml', 'CMakeError.log', 'CMakeOutput.log'):
                    for item in (work / 'build').rglob(name):
                        out.write('\n===== ' + str(item.relative_to(work)) + ' =====\n')
                        out.write(item.read_text(encoding='utf-8', errors='replace'))
                cache = work / 'build' / 'CMakeCache.txt'
                if cache.exists():
                    out.write('\n===== CMake toolchain settings =====\n')
                    for line in cache.read_text(encoding='utf-8', errors='replace').splitlines():
                        if line.startswith(('CMAKE_CXX_COMPILER:', 'CMAKE_MAKE_PROGRAM:', 'CMAKE_GENERATOR:', 'CMAKE_GENERATOR_INSTANCE:', 'CMAKE_VS_WINDOWS_TARGET_PLATFORM_VERSION:')):
                            out.write(line + '\n')
            print('Diagnostic report:', diag, flush=True)
        except OSError as exc:
            print('Could not collect diagnostics:', exc, flush=True)
        print('Build files retained:', work, flush=True)
        raise
    else:
        shutil.rmtree(work, ignore_errors=True)


def activate(staged: Path, target: Path):
    # Decoder DLL was tested in the staged directory. Keep the previous set.
    backup = target.with_name(target.name + '.previous')
    if backup.exists():
        backup = target.with_name(target.name + '.previous-' + uuid.uuid4().hex[:8])
    if target.exists(): target.rename(backup)
    try:
        staged.rename(target)
    except OSError:
        if backup.exists(): backup.rename(target)
        raise


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--sdk', help='FFmpeg x64 development SDK root')
    p.add_argument('--cmake', help='Path to cmake.exe')
    p.add_argument('--generator', help='Optional CMake Visual Studio generator')
    p.add_argument('--check', action='store_true', help='Only check prerequisites, do not build')
    p.add_argument('--require-hevc-gpu', choices=('d3d11va','cuda','qsv','dxva2'),
                   help='Do not activate new DLL unless this HEVC GPU passes the isolated test')
    args = p.parse_args()
    if os.name != 'nt' or struct.calcsize('P') != 8:
        print('This build helper requires Windows x64 and 64-bit Python.'); return 1
    log = HERE / 'Native_Build.log'
    try:
        cmake = cmake_path(args.cmake)
        sdk = select_sdk(args.sdk)
        print('CMake:', cmake, '\nFFmpeg SDK:', sdk)
        if args.check:
            print('Paths verified. A real build and GPU test are still required.'); return 0
        log.write_text('iOS One Manager V3.4.4 native local build\n', encoding='utf-8')
        with diagnostic_work(log) as work:
            stage = work / 'runtime'; stage.mkdir()
            cfg = [cmake, '--debug-trycompile', '-S', HERE / 'native_video', '-B', work / 'build', '-A', 'x64', '-DFFMPEG_ROOT=' + str(sdk)]
            if args.generator: cfg += ['-G', args.generator]
            print('Building native decoder...', flush=True)
            run(cfg, log)
            run([cmake, '--build', work / 'build', '--config', 'Release'], log)
            run([cmake, '--install', work / 'build', '--config', 'Release', '--prefix', stage], log)
            for dll in (sdk / 'bin').glob('*.dll'):
                if not is_x64_dll(dll): raise RuntimeError('Not an x64 DLL: ' + dll.name)
                if (stage / dll.name).exists(): raise RuntimeError('Runtime DLL name collision: ' + dll.name)
                shutil.copy2(dll, stage / dll.name)
            # Keep source/provenance and license files accompanying third-party binaries.
            licenses = stage / 'ffmpeg_notices'; licenses.mkdir()
            for item in sdk.iterdir():
                if item.is_file() and (item.name.lower().startswith(('license','copying','readme','source'))):
                    shutil.copy2(item, licenses / item.name)
            for name in ('iosone_decode.dll',):
                if not is_x64_dll(stage / name): raise RuntimeError('Missing or invalid output: ' + name)
            # Child process gets explicit staged path, not PATH/cwd DLL lookup.
            env = dict(os.environ)
            env.update(TCL_LIBRARY=str(ROOT/'python_runtime/tcl/tcl8.6'),
                       TK_LIBRARY=str(ROOT/'python_runtime/tcl/tk8.6'), PYTHONNOUSERSITE='1', PYTHONUTF8='1')
            code = ('import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); '
                    'import iosone.native_video as n; n.RUNTIME=Path(sys.argv[2]); '
                    'from iosone.native_selftest import main; sys.argv=["native_selftest","--cpu-only"]; sys.exit(main())')
            print('Testing staged native CPU H.264 decoder...', flush=True)
            run([sys.executable, '-c', code, ROOT, stage], log, env)
            print('Testing staged native CPU H.265 decoder...', flush=True)
            hevc_code = ('import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); '
                         'import iosone.native_video as n; n.RUNTIME=Path(sys.argv[2]); '
                         'from iosone.native_hevc_selftest import main; sys.exit(main([]))')
            run([sys.executable, '-c', hevc_code, ROOT, stage], log, env)
            print('Testing staged HEVC GPU routes (each in a separate process)...', flush=True)
            gpu_cmd = [sys.executable, '-m', 'iosone.native_hevc_selftest', '--all',
                       '--runtime', stage, '--report', ROOT/'Utilities/Video/Native_HEVC_Selftest_Result.json']
            if args.require_hevc_gpu:
                gpu_cmd += ['--require-gpu', args.require_hevc_gpu]
            run(gpu_cmd, log, env)
            activate(stage, ROOT/'native_runtime')
        print('Build and staged smoke tests passed. Previous DLLs (if any) are in native_runtime.previous* folders.')
        print('Open Start.cmd. Select Native H.264 or H.265, apply and reconnect. H.265 requires updated ioscpy on iPhone.')
        print('GPU decode with real iPhones and 40-device load still require separate verification.')
        return 0
    except (RuntimeError, OSError, EOFError) as e:
        print('FAILED:', e)
        print('Existing application settings are unchanged. Use PyAV/Tk fallback if needed.')
        return 1

if __name__ == '__main__':
    sys.exit(main())
