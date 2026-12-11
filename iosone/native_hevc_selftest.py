"""Isolated CPU/GPU HEVC probes using synthetic streams; no USB or Tk."""
from pathlib import Path
import argparse
import json
import struct
import subprocess
import sys
import time
from .native_video import NativeHEVCDecoder, native_hevc_backends
from .hevc import hvcc_nals, nal_type, PARAM_TYPES, RANDOM_ACCESS

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "Utilities" / "Video" / "video_hevc_main.hvcc"
FULL_FIXTURE = ROOT / "Utilities" / "Video" / "video_hevc_750x1334.hvcc"
SIZE = (128, 224)
FULL_SIZE = (750, 1334)
BACKENDS = ("cpu", "d3d11va", "cuda", "qsv", "dxva2")

def packets(fixture=FIXTURE):
    data = Path(fixture).read_bytes()
    pos = 0
    while pos < len(data):
        if len(data)-pos < 4:
            raise ValueError("truncated fixture header")
        length = struct.unpack_from(">I", data, pos)[0]
        pos += 4
        if not length or length > len(data)-pos:
            raise ValueError("invalid fixture packet")
        yield data[pos:pos+length]
        pos += length

def probe(backend="cpu", fixture=FIXTURE, size=SIZE):
    dec = NativeHEVCDecoder(backend)
    try:
        count = 0
        data = list(packets(fixture))
        for packet in data:
            image = dec.decode(packet)
            if image is not None:
                if image.size != size:
                    raise RuntimeError("Invalid HEVC image dimensions")
                count += 1
        if count != len(data) or not dec.confirmed:
            raise RuntimeError(f"Insufficient HEVC pictures: {count}/{len(data)}")
        dec.flush()
        after = dec.decode(data[0])
        if after is None or after.size != size:
            raise RuntimeError("HEVC keyframe recovery failed")
        return count
    finally:
        dec.close()

def isolated_probe(backend, runtime=None, timeout=45):
    cmd = [sys.executable, "-m", "iosone.native_hevc_selftest", "--one", backend]
    if runtime is not None:
        cmd += ["--runtime", str(Path(runtime).resolve())]
    try:
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
        try:
            result = json.loads(proc.stdout.strip().splitlines()[-1])
            if not isinstance(result, dict):
                raise ValueError("not an object")
        except (ValueError, IndexError):
            result = {"ok": False, "error": "No valid result from decoder process"}
        result["exit_code"] = proc.returncode
        result["ok"] = bool(result.get("ok") and proc.returncode == 0)
        result["gpu_confirmed"] = bool(result["ok"] and backend != "cpu" and result.get("gpu_confirmed"))
        result["ffmpeg_log"] = proc.stderr[-12000:]
        return result
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {"ok": False, "gpu_confirmed": False, "error": str(exc)}

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--all", action="store_true", help="Test CPU and all GPU routes independently")
    mode.add_argument("--one", choices=BACKENDS)
    parser.add_argument("--runtime", type=Path, help="Explicit staged DLL directory")
    parser.add_argument("--report", type=Path, default=ROOT/"Utilities/Video/Native_HEVC_Selftest_Result.json")
    parser.add_argument("--require-gpu", choices=BACKENDS[1:])
    args = parser.parse_args(argv)
    if args.require_gpu and not args.all:
        parser.error("--require-gpu requires --all")
    if args.runtime:
        from . import native_video
        native_video.RUNTIME = args.runtime.resolve()
    if args.one:
        try:
            started = time.perf_counter()
            count = probe(args.one, FULL_FIXTURE, FULL_SIZE)
            print(json.dumps({"ok": True, "backend": args.one, "decoded": count,
                              "size": list(FULL_SIZE), "gpu_confirmed": args.one != "cpu",
                              "seconds": round(time.perf_counter()-started, 4)}))
            return 0
        except Exception as exc:
            print(json.dumps({"ok": False, "gpu_confirmed": False, "error": str(exc)}))
            return 1
    if args.all:
        report = {"scope": "Synthetic HEVC Main 750x1334, 24 frames; no USB or iPhone",
                  "compiled_gpu": list(native_hevc_backends()), "tests": {}}
        for backend in BACKENDS:
            result = isolated_probe(backend, args.runtime)
            report["tests"][backend] = result
            print(backend, "PASS" if result["ok"] else "FAIL", flush=True)
        args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("Result:", args.report)
        return 0 if report["tests"]["cpu"]["ok"] and (
            not args.require_gpu or report["tests"][args.require_gpu]["gpu_confirmed"]) else 1
    print("Native HEVC CPU smoke test:", probe(), "frames")
    print("Native HEVC CPU full-size test:", probe("cpu", FULL_FIXTURE, FULL_SIZE), "frames")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
