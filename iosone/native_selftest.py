"""Native-only staged CPU smoke test and isolated hardware tests. No USB/Macro."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from .native_video import NativeH264Decoder, native_backends, RUNTIME
from .video import avcc_nals, annexb
from Utilities.Video.test_d3d11va import packets, PROFILES, SIZE

def probe(backend, profile):
    data = list(packets(profile))
    config = annexb([n for n in avcc_nals(data[0]) if n[0]&31 in (7,8)])
    decoder = NativeH264Decoder(backend, config=config, size=SIZE)
    try:
        start = time.perf_counter()
        count = 0
        for au in data:
            image = decoder.decode(au)
            if image is not None:
                if image.size != SIZE:
                    raise RuntimeError(f'Wrong dimensions: {image.size}')
                count += 1
        elapsed = time.perf_counter()-start
        if count != len(data) or not decoder.confirmed:
            raise RuntimeError(f'Insufficient output: {count}/{len(data)}')
        return dict(ok=True, backend=backend, profile=profile, decoded=count,
                    submitted=len(data), size=list(SIZE), gpu_confirmed=backend!='cpu',
                    mode=decoder.d3d11_profile, seconds=round(elapsed,4))
    finally:
        decoder.close()

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--cpu-only',action='store_true')
    p.add_argument('--decoder',action='store_true',help='Compatibility; decoder is always tested')
    p.add_argument('--gpu',action='store_true',help='Compatibility; GPU probes are default')
    p.add_argument('--one',nargs=2,metavar=('BACKEND','PROFILE'))
    args=p.parse_args()
    if args.one:
        try:
            print(json.dumps(probe(*args.one)))
            return 0
        except Exception as exc:
            print(json.dumps(dict(ok=False,error=str(exc))))
            return 1
    if args.cpu_only:
        # Build helper sets staged runtime explicitly in this process.
        report={}
        for profile in PROFILES:
            try: report[profile]=probe('cpu',profile)
            except Exception as exc: report[profile]=dict(ok=False,error=str(exc))
        print(json.dumps(report,ensure_ascii=True,indent=2))
        return 0 if all(r['ok'] for r in report.values()) else 1
    report=dict(scope='Synthetic H.264 750x1334; no USB, Macro or Tk display',compiled_gpu=list(native_backends()),tests={})
    for backend in ('cpu','d3d11va','cuda','qsv','dxva2'):
        for profile in PROFILES if backend in ('cpu','d3d11va','cuda') else ('baseline',):
            key=backend+'/'+profile
            try:
                proc=subprocess.run([sys.executable,'-m','iosone.native_selftest','--one',backend,profile],
                                    cwd=Path(__file__).resolve().parent.parent,capture_output=True,text=True,errors='replace',timeout=45)
                try: result=json.loads(proc.stdout.strip().splitlines()[-1])
                except (ValueError,IndexError): result=dict(ok=False,error='No result from isolated decoder process')
                result['exit_code']=proc.returncode
                result['ok']=bool(result.get('ok') and proc.returncode==0)
                result['ffmpeg_log']=proc.stderr[-12000:]
            except subprocess.TimeoutExpired: result=dict(ok=False,error='Decoder timed out (45s)')
            report['tests'][key]=result
            print(key,'PASS' if result['ok'] else 'FAIL',flush=True)
    path=Path(__file__).resolve().parent.parent/'Utilities'/'Video'/'Native_Selftest_Result.json'
    path.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('Result:',path)
    return 0 if all(report['tests']['cpu/'+p]['ok'] for p in PROFILES) else 1

if __name__=='__main__':
    sys.exit(main())
