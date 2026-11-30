#!/usr/bin/env python3
"""Back up or restore Metadata Editor files with Jellyfin stopped."""
import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
import tempfile
import uuid

GUID = uuid.UUID("b25fe03d-875b-4cb3-83de-b4b026207a65")
DLL = "Jellyfin.Plugin.MetadataEditor.dll"
STATE = Path("metadata-editor")
CONFIG = Path("plugins/configurations/Jellyfin.Plugin.MetadataEditor.xml")


def file_index(root):
    index = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError(f"Expected a regular file or directory at {path}.")
        if path.is_file():
            with path.open("rb") as file:
                index[path.relative_to(root).as_posix()] = hashlib.file_digest(file, "sha256").hexdigest()
    return index


def plugin_version(folder):
    manifest = json.loads((folder / "meta.json").read_text())
    version = manifest["version"]
    if uuid.UUID(manifest["guid"]) != GUID or not re.fullmatch(r"(?:[0-9]{1,5}\.){3}[0-9]{1,5}", version):
        raise ValueError(f"Invalid Metadata Editor manifest in {folder}.")
    return version, manifest


def installed(data):
    plugins = data / "plugins"
    if plugins.is_symlink() or (plugins / "configurations").is_symlink():
        raise ValueError("Expected real plugin and configuration directories.")
    return [folder for folder in plugins.iterdir() if folder.is_dir() and (folder / DLL).exists()]


def check_stopped(directory):
    if directory.is_symlink():
        raise ValueError("Expected a real editor state directory.")
    database = directory / "editor.sqlite3"
    if any(database.with_name(database.name + suffix).exists() for suffix in ("-journal", "-wal", "-shm")):
        raise ValueError("SQLite sidecars exist. Stop Jellyfin cleanly before continuing.")
    return database


def check_database(directory):
    database = check_stopped(directory)
    if not database.is_file() or not (directory / "artwork-history").is_dir():
        raise ValueError("Expected initialized editor state with its artwork directory.")
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as conn:
        conn.execute("PRAGMA trusted_schema=OFF")
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("The editor database failed its SQLite integrity check.")


def copy(source, target):
    if source.is_symlink() or not (source.is_dir() or source.is_file()):
        raise ValueError(f"Expected a regular source at {source}.")
    target.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        file_index(source)
        shutil.copytree(source, target)
    else:
        shutil.copy2(source, target)


@contextmanager
def staging(parent, prefix):
    with tempfile.TemporaryDirectory(dir=parent, prefix=prefix) as temp:
        yield Path(temp)


def backup(data, destination, version):
    if destination.exists() or destination.is_symlink() or destination.is_relative_to(data):
        raise ValueError("Choose a new backup directory outside the program data path.")
    candidates = [folder for folder in installed(data) if plugin_version(folder)[0] == version]
    if len(candidates) != 1:
        raise ValueError("Expected exactly one installed directory for that plugin version.")
    with staging(destination.parent, ".jme-backup-") as temp:
        snapshot = temp / "snapshot"
        payload = snapshot / "payload"
        copy(candidates[0], payload / "plugin")
        copy(data / STATE, payload / STATE)
        if (data / CONFIG).exists() or (data / CONFIG).is_symlink():
            copy(data / CONFIG, payload / CONFIG)
        check_database(payload / STATE)
        (snapshot / "backup.json").write_text(json.dumps({
            "format": 1, "version": version, "files": file_index(payload),
        }, indent=2) + "\n")
        snapshot.rename(destination)


def restore(data, source, apply):
    if source.is_relative_to(data) or source.is_symlink():
        raise ValueError("Use a backup outside the program data directory.")
    manifest = json.loads((source / "backup.json").read_text())
    payload = source / "payload"
    if payload.is_symlink() or manifest["format"] != 1 or file_index(payload) != manifest["files"]:
        raise ValueError("The backup does not pass file verification.")
    version, plugin_meta = plugin_version(payload / "plugin")
    if version != manifest["version"] or not (payload / "plugin" / DLL).is_file():
        raise ValueError("The backed-up plugin is missing or has a different version.")
    check_database(payload / STATE)
    old = [folder.relative_to(data) for folder in installed(data)]
    for folder in old:
        if (data / folder).is_symlink():
            raise ValueError("Move symlinked plugin installations before restoring.")
        plugin_version(data / folder)
    check_stopped(data / STATE)
    target = Path("plugins") / f"Metadata Editor_{version}"
    if ((data / target).exists() or (data / target).is_symlink()) and target not in old:
        raise ValueError("The restored plugin directory would overwrite an unrelated installation.")
    if not apply:
        print(f"Backup verified for Metadata Editor {version}. Run again with --apply to restore.")
        return

    recovery = Path(tempfile.mkdtemp(dir=data, prefix=".metadata-editor-before-restore-"))
    parked, activated = [], []
    try:
        incoming = recovery / "incoming"
        copy(payload / "plugin", incoming / target)
        copy(payload / STATE, incoming / STATE)
        if (payload / CONFIG).exists():
            copy(payload / CONFIG, incoming / CONFIG)
        plugin_meta["status"] = "Active"
        (incoming / target / "meta.json").write_text(json.dumps(plugin_meta, indent=2) + "\n")
        for path in [*old, STATE, CONFIG]:
            live = data / path
            if live.exists() or live.is_symlink():
                retired = recovery / "previous" / path
                retired.parent.mkdir(parents=True, exist_ok=True)
                live.rename(retired)
                parked.append((live, retired))
        for path in (target, STATE, CONFIG):
            staged = incoming / path
            if staged.exists():
                live = data / path
                live.parent.mkdir(parents=True, exist_ok=True)
                staged.rename(live)
                activated.append((live, staged))
    except BaseException:
        print(f"Rollback interrupted. Recovery files: {recovery}", file=sys.stderr)
        for live, staged in reversed(activated):
            live.rename(staged)
        for live, retired in reversed(parked):
            retired.rename(live)
        raise
    print(f"Restored Metadata Editor {version}. Previous files: {recovery / 'previous'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--program-data", required=True, type=Path)
    parser.add_argument("--server-stopped", required=True, action="store_true",
                        help="confirm Jellyfin is fully stopped")
    commands = parser.add_subparsers(dest="command", required=True)
    save = commands.add_parser("backup")
    save.add_argument("directory", type=Path)
    save.add_argument("--version", required=True)
    load = commands.add_parser("restore")
    load.add_argument("directory", type=Path)
    load.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    try:
        data = args.program_data.resolve(strict=True)
        directory = args.directory.absolute()
        if directory.resolve() != directory:
            raise ValueError("Choose a canonical backup path without symlinks.")
        if args.command == "backup":
            backup(data, directory, args.version)
            print(f"Saved private backup: {directory}")
        else:
            restore(data, directory, args.apply)
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
        parser.exit(1, f"Rollback tool: {error}\n")


if __name__ == "__main__":
    main()
