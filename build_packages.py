#!/usr/bin/env python3
"""Build deterministic TOS Deb packages for Storage Lens.

The same Python application is packaged for x86_64 (Debian amd64) and
aarch64 (Debian arm64).  Archive metadata is fixed so rebuilding the same
sources produces byte-identical .deb files and stable SHA-256 digests.
"""

from __future__ import annotations

import argparse
import bz2
import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

APP_ID = "storage-lens-fe2131art"
VERSION = "1.0.0"
PUBLISHER = "fe2131-art"
REPO_URL = "https://github.com/fe2131-art/tos-storage-lens"
PLATFORMS = {
    "x86_64": "amd64",
    "aarch64": "arm64",
}

ROOT = Path(__file__).resolve().parent


def config_ini(platform: str) -> bytes:
    config = {
        "id": APP_ID,
        "icon": f"/images/icons/{APP_ID}.svg",
        "publisher": PUBLISHER,
        "path": f"/{APP_ID}/",
        "exec": True,
        "open_path": False,
        "type": "iframe",
        "resize": True,
        "maxmin": True,
        "width": 1280,
        "height": 800,
        "help": REPO_URL,
        "version": VERSION,
        "beta": False,
        "low_version": "TOS7.0",
        "category": ["Utilities"],
        "depend": [],
        "relation": [],
        "platform": platform,
        "official": REPO_URL,
        "application_type": "deb",
        "system_id": APP_ID,
        "package": APP_ID,
        "compose_project": "",
        "user": APP_ID,
        "allow_open_in_mobile": False,
    }
    return (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()


def tar_bytes(files: dict[str, tuple[bytes, int]], compress: str) -> bytes:
    raw = io.BytesIO()
    if compress == "gzip":
        stream = gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0)
    elif compress == "bzip2":
        stream = bz2.BZ2File(raw, mode="wb", compresslevel=9)
    else:
        raise ValueError(compress)

    with stream, tarfile.open(fileobj=stream, mode="w", format=tarfile.GNU_FORMAT) as tar:
        directories = set()
        for name in files:
            parts = Path(name).parts[:-1]
            for index in range(1, len(parts) + 1):
                directories.add("/".join(parts[:index]) + "/")
        for name in sorted(directories):
            info = tarfile.TarInfo(name)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            tar.addfile(info)
        for name in sorted(files):
            data, mode = files[name]
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            tar.addfile(info, io.BytesIO(data))
    return raw.getvalue()


def ar_member(name: str, data: bytes) -> bytes:
    header = (
        f"{name + '/':<16}"
        f"{0:<12}"
        f"{0:<6}"
        f"{0:<6}"
        f"{0o100644:<8o}"
        f"{len(data):<10}"
        "`\n"
    ).encode("ascii")
    padding = b"\n" if len(data) % 2 else b""
    return header + data + padding


def webui_archive() -> bytes:
    files = {}
    for name in ("index.html", "styles.css", "app.js"):
        files[name] = ((ROOT / "webui" / name).read_bytes(), 0o644)
    return tar_bytes(files, "bzip2")


def payload_files(platform: str) -> dict[str, tuple[bytes, int]]:
    base = f"./usr/local/{APP_ID}"
    lang = (ROOT / "packaging" / "storage-lens.lang").read_bytes()
    lang = lang.replace(b"__PUBLISHER__", PUBLISHER.encode())
    return {
        f"{base}/config.ini": (config_ini(platform), 0o644),
        f"{base}/{APP_ID}.lang": (lang, 0o644),
        f"{base}/images/icons/{APP_ID}.svg": (
            (ROOT / "packaging" / "storage-lens.svg").read_bytes(),
            0o644,
        ),
        f"{base}/bin/storage-lens": (
            (ROOT / "app" / "storage_lens.py").read_bytes(),
            0o755,
        ),
        f"{base}/init.d/{APP_ID}.service": (
            (ROOT / "packaging" / "storage-lens.service").read_bytes(),
            0o644,
        ),
        f"{base}/webui.bz2": (webui_archive(), 0o644),
        f"{base}/data/.keep": (b"", 0o644),
        f"{base}/logs/.keep": (b"", 0o644),
        f"./usr/share/doc/{APP_ID}/README.md": (
            (ROOT / "README.md").read_bytes(),
            0o644,
        ),
        f"./usr/share/doc/{APP_ID}/copyright": (
            (ROOT / "LICENSE").read_bytes(),
            0o644,
        ),
    }


def control_files(platform: str, installed_size_kib: int) -> dict[str, tuple[bytes, int]]:
    architecture = PLATFORMS[platform]
    control = f"""Package: {APP_ID}
Version: {VERSION}
Section: utils
Priority: optional
Architecture: {architecture}
Depends: python3 (>= 3.10), bzip2, systemd
Installed-Size: {installed_size_kib}
Maintainer: {PUBLISHER} <fe2131@gmail.com>
Homepage: {REPO_URL}
Description: Read-only storage usage analyzer for TerraMaster TOS
 Storage Lens scans shared folders authorized by the NAS administrator,
 shows folder usage in a treemap, lists the largest files, keeps scan
 history, and ranks folders that grew since the previous scan. It never
 deletes, moves, or modifies scanned files.
"""
    files = {"./control": (control.encode(), 0o644)}
    for name in ("preinst", "postinst", "prerm", "postrm"):
        files[f"./{name}"] = ((ROOT / "packaging" / name).read_bytes(), 0o755)
    return files


def build_package(platform: str, output_dir: Path) -> Path:
    payload = payload_files(platform)
    installed_size = max(
        1, sum(len(data) for data, _ in payload.values()) // 1024 + 1
    )
    control_tar = tar_bytes(control_files(platform, installed_size), "gzip")
    data_tar = tar_bytes(payload, "gzip")
    package = b"!<arch>\n"
    package += ar_member("debian-binary", b"2.0\n")
    package += ar_member("control.tar.gz", control_tar)
    package += ar_member("data.tar.gz", data_tar)

    output_dir.mkdir(parents=True, exist_ok=True)
    output = output_dir / f"{APP_ID}_{platform}.deb"
    output.write_bytes(package)
    digest = hashlib.sha256(package).hexdigest()
    (output_dir / f"{output.name}.sha256").write_text(
        f"{digest}  {output.name}\n", encoding="utf-8"
    )
    print(f"built {output} sha256={digest}")
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "dist")
    args = parser.parse_args()
    for platform in PLATFORMS:
        build_package(platform, args.output_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
