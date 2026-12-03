#!/usr/bin/env python3
"""Build the plugin and emit the exact archive and optional private repository manifest."""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parent
DLL = "Jellyfin.Plugin.MetadataEditor.dll"
GUID = "b25fe03d-875b-4cb3-83de-b4b026207a65"
NAME = "Metadata Editor"
ABI = "12.2.0.0"
OVERVIEW = "Let Jellyfin users edit metadata in the libraries you choose, with review and undo."
DESCRIPTION = (
    "Grant ordinary Jellyfin users viewer, editor or reviewer access to selected libraries. "
    "Edits are audited, can require review and can be reverted. Requires Jellyfin 12.2 on Linux and HTTPS. "
    "Restart Jellyfin after installing or updating, then open the plugin's settings page: its setup check "
    "detects HTTPS and reverse proxy problems and fixes the common ones for you.")
CHANGELOG = (
    "Setup check on the plugin settings page that detects HTTP, HTTPS and reverse proxy problems, "
    "offers to trust the proxy and restart Jellyfin, and lists the remaining steps. "
    "Readable HTTPS notice instead of a JSON error. Catalog icon.")
TIMESTAMP = "2026-12-03T00:00:00Z"
ZIP_DATE = (2026, 12, 3, 0, 0, 0)


def args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--base-url", help="HTTPS directory URL where the zip and manifest will be served")
    parser.add_argument("--image-url", help="HTTPS URL of the catalog image to list in the generated manifest")
    parser.add_argument("--build-version", help="override the next four-component version for local upgrade testing")
    parser.add_argument("--dotnet", default=os.getenv("DOTNET", "dotnet"))
    parsed = parser.parse_args()
    if parsed.build_version and not re.fullmatch(r"(?:[0-9]{1,4}\.){3}[0-9]{1,4}", parsed.build_version):
        parser.error("--build-version must have four numeric components")
    if parsed.base_url:
        url = urlsplit(parsed.base_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
            parser.error("--base-url must be an HTTPS directory URL without credentials, query or fragment")
    if parsed.image_url and urlsplit(parsed.image_url).scheme != "https":
        parser.error("--image-url must be an HTTPS URL")
    return parsed


def main():
    options = args()
    version = options.build_version or next(line.split('"')[1] for line in (ROOT / "build.yaml").read_text().splitlines() if line.startswith("version:"))
    filename = f"metadata-editor_{version}.zip"
    options.output.mkdir(parents=True, exist_ok=True)
    archive = options.output / filename
    metadata = {
        "guid": GUID, "name": NAME, "version": version, "targetAbi": ABI,
        "description": DESCRIPTION, "overview": OVERVIEW, "owner": "Jellyfin Metadata Editor",
        "category": "Metadata", "timestamp": TIMESTAMP, "status": "Active", "autoUpdate": False,
        "changelog": CHANGELOG,
    }
    with tempfile.TemporaryDirectory(prefix="jme-build-") as tmp:
        subprocess.run([options.dotnet, "build", str(ROOT / "MetadataEditor.csproj"), "-c", "Release",
                        "-o", tmp, f"-p:Version={version}", "-p:ContinuousIntegrationBuild=true", "-p:DebugType=none",
                        "-p:DebugSymbols=false", "-p:EnableSourceLink=false", f"-p:PathMap={ROOT.parent}=/source"], check=True)
        entries = {DLL: (Path(tmp) / DLL).read_bytes(), "meta.json": (json.dumps(metadata, indent=2) + "\n").encode()}
        with ZipFile(archive, "w", ZIP_DEFLATED, compresslevel=9) as zip_file:
            for name, contents in entries.items():
                info = ZipInfo(name, ZIP_DATE)
                info.compress_type = ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                zip_file.writestr(info, contents, compresslevel=9)
    payload = archive.read_bytes()
    sha = hashlib.sha256(payload).hexdigest()
    (options.output / (filename + ".sha256")).write_text(f"{sha}  {filename}\n")
    if options.base_url:
        manifest = {key: metadata[key] for key in ("guid", "name", "description", "overview", "owner", "category")}
        if options.image_url:
            manifest["imageUrl"] = options.image_url
        manifest["versions"] = [{
            "version": version, "targetAbi": ABI, "timestamp": TIMESTAMP,
            "sourceUrl": options.base_url.rstrip("/") + "/" + filename,
            "checksum": hashlib.md5(payload, usedforsecurity=False).hexdigest(), "changelog": metadata["changelog"],
        }]
        (options.output / "manifest.json").write_text(json.dumps([manifest], indent=2) + "\n")
    print(f"{sha}  {archive}")


if __name__ == "__main__":
    main()
