#!/usr/bin/env python3
"""Offline verification for Storage Lens TOS Deb packages."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import tarfile
import xml.etree.ElementTree as ET
from pathlib import Path

APP_ID = "storage-lens-fe2131art"
VERSION = "1.0.0"
LANGUAGES = [
    "zh-cn", "zh-hk", "en-us", "ko-kr", "ja-jp", "de-de", "fr-fr",
    "it-it", "es-es", "hu-hu", "pl-pl", "tr-tr", "ru-ru", "pt-pt",
    "cs-cz", "da-dk", "nl-nl", "nb-no", "sv-se", "el-gr", "ro-ro",
    "th-th", "vi-vn", "id-id", "ar-sa", "he-il",
]
PLATFORMS = {"x86_64": "amd64", "aarch64": "arm64"}


def parse_ar(data: bytes) -> dict[str, bytes]:
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("not a Debian ar archive")
    members = {}
    offset = 8
    while offset < len(data):
        header = data[offset : offset + 60]
        if len(header) != 60 or header[58:60] != b"`\n":
            raise ValueError("invalid ar member header")
        name = header[:16].decode("ascii").strip().rstrip("/")
        size = int(header[48:58].decode("ascii").strip())
        start = offset + 60
        members[name] = data[start : start + size]
        offset = start + size + (size % 2)
    return members


def parse_tar(data: bytes) -> dict[str, tuple[bytes, int]]:
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tar:
        for member in tar.getmembers():
            if member.isfile():
                extracted = tar.extractfile(member)
                files[member.name] = (extracted.read() if extracted else b"", member.mode)
    return files


def verify_package(path: Path, platform: str) -> list[str]:
    problems = []
    data = path.read_bytes()
    sidecar = path.with_name(path.name + ".sha256")
    if not sidecar.exists():
        problems.append(f"{path.name}: missing sha256 sidecar")
    else:
        expected = sidecar.read_text(encoding="utf-8").split()[0]
        actual = hashlib.sha256(data).hexdigest()
        if expected != actual:
            problems.append(f"{path.name}: sha256 sidecar mismatch")

    try:
        members = parse_ar(data)
    except ValueError as exc:
        return [f"{path.name}: {exc}"]
    if list(members) != ["debian-binary", "control.tar.gz", "data.tar.gz"]:
        problems.append(f"{path.name}: unexpected ar members {list(members)}")
    if members.get("debian-binary") != b"2.0\n":
        problems.append(f"{path.name}: debian-binary is not 2.0")

    control = parse_tar(members["control.tar.gz"])
    payload = parse_tar(members["data.tar.gz"])
    base = f"./usr/local/{APP_ID}"
    required_payload = {
        f"{base}/config.ini",
        f"{base}/{APP_ID}.lang",
        f"{base}/images/icons/{APP_ID}.svg",
        f"{base}/bin/storage-lens",
        f"{base}/init.d/{APP_ID}.service",
        f"{base}/webui.bz2",
    }
    missing = required_payload - set(payload)
    if missing:
        problems.append(f"{path.name}: missing payload {sorted(missing)}")
    if any("docker-compose" in name or "share_folders" in name for name in payload):
        problems.append(f"{path.name}: Docker/shared-folder declaration present")

    control_text = control.get("./control", (b"", 0))[0].decode("utf-8")
    for expected in (
        f"Package: {APP_ID}",
        f"Version: {VERSION}",
        f"Architecture: {PLATFORMS[platform]}",
        "Depends: python3 (>= 3.10), bzip2, systemd",
    ):
        if expected not in control_text:
            problems.append(f"{path.name}: control missing {expected!r}")
    for script in ("preinst", "postinst", "prerm", "postrm"):
        content, mode = control.get(f"./{script}", (b"", 0))
        if not content.startswith(b"#!/bin/sh\n") or b"\r" in content:
            problems.append(f"{path.name}: {script} is not LF shell script")
        if mode != 0o755:
            problems.append(f"{path.name}: {script} mode is {oct(mode)}")

    config = json.loads(payload[f"{base}/config.ini"][0].decode("utf-8"))
    expected_config = {
        "id": APP_ID,
        "icon": f"/images/icons/{APP_ID}.svg",
        "publisher": "fe2131-art",
        "path": f"/{APP_ID}/",
        "version": VERSION,
        "platform": platform,
        "application_type": "deb",
        "system_id": APP_ID,
        "package": APP_ID,
        "user": APP_ID,
        "open_path": False,
        "type": "iframe",
    }
    for key, expected in expected_config.items():
        if config.get(key) != expected:
            problems.append(
                f"{path.name}: config {key}={config.get(key)!r}, expected {expected!r}"
            )
    if config.get("category") != ["Utilities"]:
        problems.append(f"{path.name}: category is not Utilities")
    if "share_folders" in config:
        problems.append(f"{path.name}: config declares share_folders")

    lang = payload[f"{base}/{APP_ID}.lang"][0].decode("utf-8")
    sections = re.findall(r"^\[([^\]]+)\]$", lang, flags=re.MULTILINE)
    if sections != LANGUAGES:
        problems.append(f"{path.name}: lang sections differ: {sections}")
    for key in ("name", "auth", "descript"):
        if len(re.findall(rf"^{key} = ", lang, flags=re.MULTILINE)) != 26:
            problems.append(f"{path.name}: lang key {key} count is not 26")
    if "__PUBLISHER__" in lang or "fe2131-art" not in lang:
        problems.append(f"{path.name}: publisher not rendered in lang")

    icon = payload[f"{base}/images/icons/{APP_ID}.svg"][0]
    try:
        ET.fromstring(icon)
    except ET.ParseError as exc:
        problems.append(f"{path.name}: icon is not valid SVG/XML: {exc}")

    unit = payload[f"{base}/init.d/{APP_ID}.service"][0].decode("utf-8")
    for expected in (
        f"User={APP_ID}",
        f"ExecStart=/usr/local/{APP_ID}/bin/storage-lens",
        f"--socket /var/api/{APP_ID}.sock",
        "ProtectSystem=strict",
    ):
        if expected not in unit:
            problems.append(f"{path.name}: unit missing {expected!r}")
    if "Restart=" in unit or "PrivateTmp=true" in unit:
        problems.append(f"{path.name}: unit has forbidden Restart/PrivateTmp")
    if payload[f"{base}/bin/storage-lens"][1] != 0o755:
        problems.append(f"{path.name}: backend binary is not executable")

    webui = parse_tar(payload[f"{base}/webui.bz2"][0])
    if set(webui) != {"index.html", "styles.css", "app.js"}:
        problems.append(f"{path.name}: webui files are {sorted(webui)}")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path(__file__).parent / "dist")
    args = parser.parse_args()
    problems = []
    for platform in PLATFORMS:
        package = args.dist / f"{APP_ID}_{platform}.deb"
        if not package.exists():
            problems.append(f"missing {package}")
            continue
        problems.extend(verify_package(package, platform))
        digest = hashlib.sha256(package.read_bytes()).hexdigest()
        print(f"{platform}: {package.name} sha256={digest}")
    if problems:
        for problem in problems:
            print(f"verify FAILED: {problem}")
        return 1
    print("verify ok: both Deb packages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
