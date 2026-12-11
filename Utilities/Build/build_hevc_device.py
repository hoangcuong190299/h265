"""Build local ioscpy HEVC packages with an existing Theos/iOS SDK.
No downloads, no device access. Publish only verified local build outputs.
Run using python3 on macOS/Linux/WSL, with THEOS set.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT/"vendor/ioscpy/device"
VAULT = ROOT/"installers/ioscpy"
VERSION = "0.1.5+hevc1"
ARCH = {"rootless": "iphoneos-arm64", "rootful": "iphoneos-arm"}

def check_environment(theos):
    if os.name == "nt":
        raise RuntimeError("Run this builder inside WSL/Linux or macOS, not Windows Python.")
    for tool in ("make", "dpkg-deb"):
        if not shutil.which(tool):
            raise RuntimeError("Missing tool: " + tool)
    if not (theos/"makefiles/common.mk").is_file():
        raise RuntimeError("Missing Theos; set THEOS to your installed Theos directory.")
    if not list((theos/"sdks").glob("iPhoneOS*.sdk")) and not os.environ.get("SDKROOT"):
        raise RuntimeError("No iPhoneOS SDK found in Theos/sdks; install a compatible SDK first.")

def run(*args, **kwargs):
    return subprocess.run([str(a) for a in args], check=True, **kwargs)

def verify_package(path, layout):
    def field(name):
        return run("dpkg-deb", "-f", path, name, capture_output=True, text=True).stdout.strip()
    if (field("Package"), field("Version"), field("Architecture")) != ("com.ioscpy.device", VERSION, ARCH[layout]):
        raise RuntimeError("Unexpected package identity/version/architecture: " + path.name)
    # Inspect actual payload, not only the control file. Do not execute scripts.
    listing = run("dpkg-deb", "-c", path, capture_output=True, text=True).stdout
    prefix = "var/jb/" if layout == "rootless" else ""
    for name in ("usr/bin/ioscpyd", "usr/bin/ioscpyctl",
                 "Library/MobileSubstrate/DynamicLibraries/ioscpyhook.dylib"):
        if not any(line.endswith(" " + prefix + name) or line.endswith(" ./" + prefix + name)
                   for line in listing.splitlines()):
            raise RuntimeError("Missing payload: " + prefix + name)

def publish(packages, vault=VAULT):
    manifest_path = vault/"manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    checksums = manifest.setdefault("sha256", {})
    # Verify every output before copying any of them.
    for layout, path in packages:
        verify_package(path, layout)
    for layout, path in packages:
        name = f"com.ioscpy.device_{VERSION}_{ARCH[layout]}.deb"
        dest = vault/layout/name
        dest.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if dest.exists() and hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
            raise RuntimeError("Different build already exists: " + str(dest))
        tmp = dest.with_suffix(".deb.tmp")
        shutil.copy2(path, tmp)
        tmp.replace(dest)
        checksums[f"{layout}/{name}"] = digest
        print("Local package:", dest)
    tmp = manifest_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    tmp.replace(manifest_path)

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--theos", type=Path, default=Path(os.environ.get("THEOS", "/opt/theos")))
    parser.add_argument("--layout", choices=("rootless","rootful","both"), default="both")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    try:
        theos = args.theos.expanduser().resolve()
        check_environment(theos)
        if args.check:
            print("Theos prerequisites found. No build or device test performed.")
            return 0
        env = dict(os.environ, THEOS=str(theos))
        # Each layout gets a fresh tree to prevent stale objects or packages.
        with tempfile.TemporaryDirectory(prefix="iosone-hevc-") as tmp:
            packages = []
            for layout in (tuple(ARCH) if args.layout == "both" else (args.layout,)):
                source = Path(tmp)/layout
                shutil.copytree(SOURCE, source, ignore=shutil.ignore_patterns(".theos","packages","__pycache__"))
                for script in (source/"layout/DEBIAN").glob("*"):
                    if script.is_file():
                        script.chmod(0o755)
                scheme = "rootless" if layout == "rootless" else ""
                run("make", "package", "FINALPACKAGE=1", f"THEOS_PACKAGE_SCHEME={scheme}",
                    f"THEOS_PACKAGE_ARCH={ARCH[layout]}", cwd=source, env=env)
                outputs = list((source/"packages").glob("*.deb"))
                if len(outputs) != 1:
                    raise RuntimeError("Expected exactly one fresh package for " + layout)
                packages.append((layout, outputs[0]))
            publish(packages)
        print("Packages imported. Install explicitly on one test device; respring and verify H265.")
        return 0
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print("FAILED:", exc, file=sys.stderr)
        return 1

if __name__ == "__main__":
    raise SystemExit(main())
