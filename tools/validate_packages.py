#!/usr/bin/env python3
"""Strict, deterministic validator for the production WordPress archives.

Validates ``parsian-assistant.zip`` and ``parsian-music.zip`` from a dist
directory **before** extracting anything:

- entry names: absolute POSIX paths, Windows drive/colon/UNC components,
  backslashes, NUL and control characters, traversal, empty and dot
  components, non-NFC Unicode, package-root membership, root-level files;
- entry types and Unix modes: only regular files and directories are
  accepted (symlinks, FIFOs, character/block devices and sockets are
  rejected); ordinary entries without Unix attributes are treated as
  regular files;
- ZIP metadata: encryption flag, compression methods, declared sizes,
  zero-compressed-size inconsistency, compression ratio, duplicate names,
  case-insensitive collisions, Unicode normalization collisions,
  file/directory collisions;
- required package paths (exact, literal matching, no regex wildcards) and
  forbidden development/sensitive paths;
- conservative resource limits (entry count, total and per-file
  uncompressed size, compression ratio) with an extraction wall-clock
  deadline;
- streamed extraction into a private temporary directory with bounded
  reads, exclusive file creation, CRC verification, symlink checks and
  post-extraction structure verification.

Diagnostics are emitted as ``::error::`` lines on stderr. The process exits
0 only when both production archives pass every check. The validator never
prompts and never writes outside its own temporary directory.
"""

import binascii
import os
import re
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
import zipfile
import zlib
from pathlib import Path

PACKAGE_ROOTS = ("parsian-assistant", "parsian-music")

REQUIRED_ENTRY_FILE = {
    "parsian-assistant": "parsian-assistant/parsian-assistant.php",
    "parsian-music": "parsian-music/style.css",
}
REQUIRED_FILES = {
    "parsian-assistant": (
        "parsian-assistant/parsian-assistant.php",
        "parsian-assistant/inc/store.php",
        "parsian-assistant/inc/privacy.php",
        "parsian-assistant/assets/pa-popup.js",
    ),
    "parsian-music": (
        "parsian-music/style.css",
        "parsian-music/functions.php",
        "parsian-music/index.php",
        "parsian-music/inc/enqueue.php",
    ),
}
REQUIRED_DIRS = {
    "parsian-assistant": (
        "parsian-assistant/inc",
        "parsian-assistant/assets",
        "parsian-assistant/docs",
    ),
    "parsian-music": (
        "parsian-music/inc",
        "parsian-music/assets",
        "parsian-music/template-parts",
    ),
}

# Resource limits. Current production packages are ~80 KB (plugin) and
# ~2.4 MB (theme) with compression ratios around 2-3:1, so these caps leave
# very generous headroom while still bounding a decompression bomb.
MAX_ENTRIES = 20000
MAX_TOTAL_UNCOMPRESSED = 100 * 1024 * 1024
MAX_FILE_UNCOMPRESSED = 50 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
EXTRACTION_TIMEOUT_SECONDS = 120
STREAM_CHUNK_SIZE = 1024 * 1024

_FORBIDDEN_COMPONENTS = {
    ".env",
    ".git",
    ".gitignore",
    "node_modules",
    ".github",
    ".agents",
    "wp-local",
    "test",
    "tests",
    "fixtures",
    "fixture",
    "__tests__",
    ".ds_store",
    "thumbs.db",
    "wp-config.php",
    "credentials",
    "secrets",
}
_FORBIDDEN_COMPONENT_PREFIXES = (".env.",)
_FORBIDDEN_EXTENSIONS = (
    ".sql", ".sqlite", ".sqlite3", ".db", ".dump", ".log", ".bak",
    ".backup", ".old", ".orig", ".tmp", ".temp", ".swp", ".tar", ".tgz",
    ".zip", ".pem", ".key", ".p12", ".pfx", ".crt",
)
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class ValidationError(Exception):
    """Raised with a diagnostic identifying the invalid entry and category."""


def _reject(message):
    raise ValidationError(message)


def _canonical(name):
    """Canonical archive path (directory entries lose their trailing slash)."""
    return name[:-1] if name.endswith("/") else name


def _validate_name(name, expected_root, is_dir_entry):
    if "\x00" in name:
        _reject(f"entry name '{name}' contains a NUL byte")
    if _CONTROL_RE.search(name) or any(
        unicodedata.category(char) in ("Cc", "Cf") for char in name
    ):
        _reject(f"entry name '{name}' contains a control or format character")
    if unicodedata.normalize("NFC", name) != name:
        _reject(
            f"entry name '{name}' is not in NFC Unicode normalization "
            "(Unicode normalization collision)"
        )
    if "\\" in name:
        _reject(f"entry name '{name}' contains a backslash")
    if name.startswith("/"):
        _reject(f"entry name '{name}' is an absolute POSIX path")
    if _DRIVE_RE.match(name):
        _reject(f"entry name '{name}' is a Windows drive-qualified path")
    if ":" in name:
        _reject(
            f"entry name '{name}' contains a colon (drive or "
            "alternate-stream component)"
        )
    core = _canonical(name)
    parts = core.split("/")
    if any(part == "" for part in parts):
        _reject(f"entry name '{name}' contains an empty path component")
    if any(part == "." for part in parts):
        _reject(f"entry name '{name}' contains a dot path component ('.')")
    if any(part == ".." for part in parts):
        _reject(f"entry name '{name}' contains a path traversal component ('..')")
    if len(parts) == 1 and not is_dir_entry:
        _reject(
            f"entry '{name}' is a root-level file; expected only the "
            f"'{expected_root}/' directory and its contents"
        )
    if parts[0] != expected_root:
        _reject(
            f"entry '{name}' is outside the expected package directory "
            f"'{expected_root}/'"
        )


def _unix_mode(info):
    """Return the stored Unix mode, or None when the entry omits it."""
    if info.create_system != 3:
        return None
    mode = info.external_attr >> 16
    if mode == 0:
        return None
    return mode


def _is_dir_entry(info, mode):
    if info.is_dir():
        return True
    return mode is not None and stat.S_ISDIR(mode)


def _validate_entry_metadata(info, canon, expected_root, is_dir_entry):
    mode = _unix_mode(info)
    if mode is not None:
        file_type = stat.S_IFMT(mode)
        if file_type == 0:
            # Permission-only Unix mode: the ZIP writer omitted the file
            # type. Treat directory entries as directories and everything
            # else as a regular file.
            pass
        elif stat.S_ISLNK(mode):
            _reject(f"entry '{canon}' is a symbolic link")
        elif stat.S_ISFIFO(mode):
            _reject(f"entry '{canon}' is a FIFO (named pipe)")
        elif stat.S_ISCHR(mode):
            _reject(f"entry '{canon}' is a character device")
        elif stat.S_ISBLK(mode):
            _reject(f"entry '{canon}' is a block device")
        elif stat.S_ISSOCK(mode):
            _reject(f"entry '{canon}' is a socket")
        elif not stat.S_ISDIR(mode) and not stat.S_ISREG(mode):
            _reject(
                f"entry '{canon}' is not a regular file (Unix mode "
                f"{file_type:#o})"
            )
    if info.flag_bits & 0x1:
        _reject(f"entry '{canon}' is encrypted (ZIP encryption flag set)")
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        _reject(
            f"entry '{canon}' uses unsupported compression method "
            f"{info.compress_type}"
        )
    if info.compress_size == 0 and info.file_size > 0:
        _reject(
            f"entry '{canon}' declares zero compressed size with non-empty "
            "uncompressed data"
        )
    if info.file_size > MAX_FILE_UNCOMPRESSED:
        _reject(
            f"entry '{canon}' uncompressed size {info.file_size} exceeds the "
            f"maximum single-file size {MAX_FILE_UNCOMPRESSED}"
        )
    if not is_dir_entry and info.file_size > 0 and info.compress_size > 0:
        ratio = info.file_size / info.compress_size
        if ratio > MAX_COMPRESSION_RATIO:
            _reject(
                f"entry '{canon}' compression ratio {ratio:.0f}:1 exceeds "
                f"the maximum {MAX_COMPRESSION_RATIO}:1"
            )


def _validate_forbidden(name, canon):
    core = _canonical(name)
    for part in core.split("/"):
        low = part.lower()
        if low in _FORBIDDEN_COMPONENTS:
            _reject(f"entry '{canon}' contains forbidden path component '{part}'")
        if any(low.startswith(prefix) for prefix in _FORBIDDEN_COMPONENT_PREFIXES):
            _reject(f"entry '{canon}' contains forbidden path component '{part}'")
    if core.lower().endswith(_FORBIDDEN_EXTENSIONS):
        _reject(
            f"entry '{canon}' has a forbidden file type "
            "(database, log, backup, temporary, or credential)"
        )


def _validate_central_directory(zf, expected_root):
    infos = zf.infolist()
    if len(infos) > MAX_ENTRIES:
        _reject(
            f"archive entry count {len(infos)} exceeds the maximum "
            f"{MAX_ENTRIES}"
        )
    paths = {}
    seen_casefold = {}
    file_paths = set()
    dir_paths = set()
    parent_dirs = set()
    total_uncompressed = 0

    for info in infos:
        name = info.filename
        is_dir_entry = _is_dir_entry(info, _unix_mode(info))
        _validate_name(name, expected_root, is_dir_entry)
        canon = _canonical(name)
        _validate_entry_metadata(info, canon, expected_root, is_dir_entry)
        _validate_forbidden(name, canon)

        if canon in paths:
            _reject(
                f"duplicate entry '{canon}' (first occurrence was "
                f"'{paths[canon]}')"
            )
        paths[canon] = name

        lowered = canon.casefold()
        first = seen_casefold.get(lowered)
        if first is not None:
            _reject(
                f"case-insensitive collision between '{name}' and '{first}'"
            )
        seen_casefold[lowered] = name

        if is_dir_entry:
            dir_paths.add(canon)
        else:
            file_paths.add(canon)
        parent_dirs.add(os.path.dirname(canon))
        total_uncompressed += info.file_size

    if total_uncompressed > MAX_TOTAL_UNCOMPRESSED:
        _reject(
            f"archive total uncompressed size {total_uncompressed} exceeds "
            f"the maximum {MAX_TOTAL_UNCOMPRESSED}"
        )

    for file_path in sorted(file_paths):
        if file_path in dir_paths:
            _reject(
                f"directory/file collision on '{file_path}' "
                "(the same path is both a directory and a file)"
            )
        if file_path in parent_dirs:
            _reject(
                f"file entry '{file_path}' is used as a parent directory "
                "by another entry"
            )

    if REQUIRED_ENTRY_FILE[expected_root] not in paths:
        _reject(
            f"archive is missing the required entry file "
            f"'{REQUIRED_ENTRY_FILE[expected_root]}'"
        )
    for required in REQUIRED_FILES[expected_root]:
        if required not in paths:
            _reject(f"archive is missing the required production file '{required}'")
    for required_dir in REQUIRED_DIRS[expected_root]:
        if required_dir in paths:
            continue
        if any(path.startswith(required_dir + "/") for path in paths):
            continue
        _reject(
            f"archive is missing the required package directory "
            f"'{required_dir}/'"
        )
    return infos


def _extract(zf, infos, expected_root):
    root = Path(tempfile.mkdtemp(prefix="package-validate-"))
    try:
        deadline = time.monotonic() + EXTRACTION_TIMEOUT_SECONDS
        real_root = os.path.realpath(root)
        streamed_total = 0

        for info in infos:
            if time.monotonic() > deadline:
                _reject("extraction exceeded the time limit")
            canon = _canonical(info.filename)
            dest = root.joinpath(*canon.split("/"))
            is_dir_entry = _is_dir_entry(info, _unix_mode(info))

            if is_dir_entry:
                os.makedirs(dest, exist_ok=True)
                if os.path.islink(dest):
                    _reject(f"symbolic link detected at extracted directory '{dest}'")
                continue

            os.makedirs(dest.parent, exist_ok=True)
            if os.path.islink(dest.parent):
                _reject(
                    f"symbolic link detected at extracted directory "
                    f"'{dest.parent}'"
                )
            if os.path.lexists(dest):
                _reject(f"extraction destination '{canon}' already exists")
            real_dest = os.path.realpath(dest, strict=False)
            if real_dest != real_root and not real_dest.startswith(
                real_root + os.sep
            ):
                _reject(
                    f"extraction destination '{canon}' resolves outside the "
                    "extraction root"
                )

            crc = 0
            streamed = 0
            try:
                with zf.open(info) as src, open(dest, "xb") as out:
                    while True:
                        if time.monotonic() > deadline:
                            _reject("extraction exceeded the time limit")
                        chunk = src.read(STREAM_CHUNK_SIZE)
                        if not chunk:
                            break
                        streamed += len(chunk)
                        if streamed > MAX_FILE_UNCOMPRESSED:
                            _reject(
                                f"entry '{canon}' streamed size exceeds the "
                                "maximum single-file size"
                            )
                        streamed_total += len(chunk)
                        if streamed_total > MAX_TOTAL_UNCOMPRESSED:
                            _reject(
                                "streamed total uncompressed size exceeds the "
                                "maximum"
                            )
                        crc = binascii.crc32(chunk, crc)
                        out.write(chunk)
            except OSError as exc:
                _reject(f"extraction of '{canon}' failed: {exc}")

            if streamed != info.file_size:
                _reject(
                    f"entry '{canon}' has inconsistent entry metadata "
                    f"(declared {info.file_size} bytes, streamed {streamed})"
                )
            if crc != info.CRC:
                _reject(f"entry '{canon}' CRC mismatch")

        for dirpath, dirnames, filenames in os.walk(root):
            for name in dirnames + filenames:
                extracted = os.path.join(dirpath, name)
                if os.path.islink(extracted):
                    _reject(f"symbolic link detected after extraction: {extracted}")
                entry_stat = os.lstat(extracted)
                if not (
                    stat.S_ISREG(entry_stat.st_mode)
                    or stat.S_ISDIR(entry_stat.st_mode)
                ):
                    _reject(f"special file detected after extraction: {extracted}")

        top = sorted(entry.name for entry in root.iterdir())
        if top != [expected_root]:
            _reject(
                f"extracted tree must contain exactly one top-level directory "
                f"'{expected_root}/' (found: {', '.join(top) or 'none'})"
            )

        for required in REQUIRED_FILES[expected_root]:
            if not (root / required).is_file():
                _reject(
                    f"required production file '{required}' is missing after "
                    "extraction"
                )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _validate_raw_central_directory(zip_path):
    """Scan the raw central directory for names that ZIP readers may
    truncate or re-encode (NUL, control characters, backslashes, colons).
    Returns the declared entry count for cross-checking."""
    with open(zip_path, "rb") as handle:
        data = handle.read()
    eocd = data.rfind(b"PK\x05\x06")
    if eocd < 0:
        _reject("archive has no end-of-central-directory record")
    if len(data) - eocd < 22:
        _reject("truncated end-of-central-directory record")
    total_entries = int.from_bytes(data[eocd + 10 : eocd + 12], "little")
    offset = int.from_bytes(data[eocd + 16 : eocd + 20], "little")
    for _ in range(total_entries):
        if offset + 46 > len(data) or data[offset : offset + 4] != b"PK\x01\x02":
            _reject("malformed central directory record")
        name_len = int.from_bytes(data[offset + 28 : offset + 30], "little")
        extra_len = int.from_bytes(data[offset + 30 : offset + 32], "little")
        comment_len = int.from_bytes(data[offset + 32 : offset + 34], "little")
        raw_name = data[offset + 46 : offset + 46 + name_len]
        if b"\x00" in raw_name:
            _reject("central directory entry name contains a NUL byte")
        if any(byte < 0x20 or byte == 0x7F for byte in raw_name):
            _reject("central directory entry name contains a control character")
        if b"\\" in raw_name:
            _reject("central directory entry name contains a backslash")
        if b":" in raw_name:
            _reject("central directory entry name contains a colon")
        offset += 46 + name_len + extra_len + comment_len
    return total_entries


def validate_package(zip_path, expected_root):
    raw_entry_count = _validate_raw_central_directory(zip_path)
    with zipfile.ZipFile(zip_path) as zf:
        infos = _validate_central_directory(zf, expected_root)
        if len(infos) != raw_entry_count:
            _reject(
                f"central directory metadata is inconsistent "
                f"({raw_entry_count} raw records, {len(infos)} parsed entries)"
            )
        _extract(zf, infos, expected_root)


def main(argv):
    dist_dir = argv[1] if len(argv) > 1 else "dist"
    failed = False
    for root_name in PACKAGE_ROOTS:
        zip_path = os.path.join(dist_dir, root_name + ".zip")
        try:
            validate_package(zip_path, root_name)
        except ValidationError as exc:
            print(f"::error::{root_name}.zip: {exc}", file=sys.stderr)
            failed = True
        except zipfile.BadZipFile as exc:
            print(
                f"::error::{root_name}.zip: malformed or corrupt ZIP archive: {exc}",
                file=sys.stderr,
            )
            failed = True
        except (OSError, NotImplementedError, zlib.error) as exc:
            print(
                f"::error::{root_name}.zip: archive validation failed: {exc}",
                file=sys.stderr,
            )
            failed = True
        else:
            print(f"OK: {zip_path} -> {root_name}/")
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
