#!/usr/bin/env python3
"""Strict, deterministic validator for the production WordPress archives.

Validates ``parsian-assistant.zip`` and ``parsian-music.zip`` from a dist
directory **before** extracting anything:

- entry names: absolute POSIX paths, Windows drive/colon/UNC components,
  backslashes, NUL and control characters, traversal, empty and dot
  components, non-NFC Unicode, package-root membership, root-level files,
  UTF-8-flagged names, CP437 names, and 0x7075 Unicode Path metadata. Only
  version 1 is supported; local and central fields must be present together,
  match exactly, carry a CRC over the original name bytes, and resolve to a
  safe path. Unknown versions and duplicates are rejected; when a rename is
  present, both the original-name and effective-name views are checked for
  collisions and file/directory conflicts;
- entry types and Unix modes: only regular files and directories are
  accepted (symlinks, FIFOs, character/block devices and sockets are
  rejected); ordinary entries without Unix attributes are treated as
  regular files;
- ZIP metadata: encryption flag, compression methods, declared sizes,
  zero-compressed-size inconsistency, compression ratio, duplicate names,
  case-insensitive collisions, Unicode normalization collisions,
  file/directory collisions;
- physical archive boundaries: an EOCD record found within the final 65,557
  bytes with a matching comment length, single-disk metadata, a consistent
  central-directory offset/size, local/central name, method, CRC and size
  agreement, data descriptors, and non-overlapping local-header/data/central-
  directory regions. ZIP64, multi-disk, prepended, concatenated, trailing-
  data, central-directory digital-signature and archive-extra-data archives
  are deliberately rejected;
- a physical input-size cap checked from filesystem metadata before the
  archive is buffered, with a bounded read and a post-open re-check;
- rejection of unexpected ZIP archives in the supplied distribution directory;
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
import io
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
# Physical archive input limit. Production archives are ~80 KB and ~2.4 MB;
# 20,000 entries add only a few MB of headers. 256 MiB leaves >100x headroom
# for legitimate future growth while preventing multi-GB buffering before the
# central-directory checks can run.
MAX_INPUT_BYTES = 256 * 1024 * 1024
# A valid EOCD record is 22 bytes and its comment is at most 65,535 bytes.
# Candidate discovery therefore never needs to inspect earlier bytes.
EOCD_SEARCH_WINDOW = 22 + 0xFFFF
EXTRACTION_TIMEOUT_SECONDS = 120
STREAM_CHUNK_SIZE = 1024 * 1024

_WINDOWS_RESERVED_STEMS = (
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)}
)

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
    for part in parts:
        if part in (".", ".."):
            continue
        normalized = part.rstrip(" .")
        if normalized != part and normalized in ("", ".", ".."):
            _reject(
                f"entry name '{name}' contains a Windows-normalized "
                f"traversal component '{part}'"
            )
        if part.endswith(" ") or part.endswith("."):
            _reject(
                f"entry name '{name}' contains a Windows-unsafe path "
                f"component '{part}' ending in a space or period"
            )
        if normalized.split(".", 1)[0].upper() in _WINDOWS_RESERVED_STEMS:
            _reject(
                f"entry name '{name}' contains a Windows reserved device "
                f"name '{part}'"
            )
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
    original_paths = {}
    original_seen_casefold = {}
    original_file_paths = set()
    original_dir_paths = set()
    original_parent_dirs = set()
    has_unicode_rename = any(
        info.orig_filename != info.filename for info in infos
    )
    total_uncompressed = 0

    for info in infos:
        name = info.filename
        mode = _unix_mode(info)
        is_dir_entry = _is_dir_entry(info, mode)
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

        # Tools that ignore 0x7075 see orig_filename. When any rename is
        # present, validate that alternate view completely too: a safe
        # effective view must not hide collisions, forbidden paths, or
        # file/directory conflicts in the original-name view.
        if has_unicode_rename:
            original = info.orig_filename
            original_is_dir = original.endswith("/") or (
                mode is not None and stat.S_ISDIR(mode)
            )
            _validate_name(original, expected_root, original_is_dir)
            original_canon = _canonical(original)
            _validate_forbidden(original, original_canon)
            if original_canon in original_paths:
                _reject(
                    f"duplicate original entry '{original_canon}' (first "
                    f"occurrence was '{original_paths[original_canon]}')"
                )
            original_paths[original_canon] = original

            original_lowered = original_canon.casefold()
            first = original_seen_casefold.get(original_lowered)
            if first is not None:
                _reject(
                    "case-insensitive collision between original names "
                    f"'{original}' and '{first}'"
                )
            original_seen_casefold[original_lowered] = original

            if original_is_dir:
                original_dir_paths.add(original_canon)
            else:
                original_file_paths.add(original_canon)
            original_parent_dirs.add(os.path.dirname(original_canon))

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

    for file_path in sorted(original_file_paths):
        if file_path in original_dir_paths:
            _reject(
                f"original directory/file collision on '{file_path}' "
                "(the same original path is both a directory and a file)"
            )
        if file_path in original_parent_dirs:
            _reject(
                f"original file entry '{file_path}' is used as a parent "
                "directory by another entry"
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


_EOCD_SIG = b"PK\x05\x06"
_CENTRAL_SIG = b"PK\x01\x02"
_LOCAL_SIG = b"PK\x03\x04"
_DESCRIPTOR_SIG = b"PK\x07\x08"
_ZIP64_LOCATOR_SIG = b"PK\x06\x07"
_ARCHIVE_EXTRA_SIG = b"PK\x06\x08"
_DIGITAL_SIGNATURE_SIG = b"PK\x05\x05"


def _u16(data, offset):
    return int.from_bytes(data[offset : offset + 2], "little")


def _u32(data, offset):
    return int.from_bytes(data[offset : offset + 4], "little")


def _read_archive(zip_path, max_bytes):
    """Read the physical archive, refusing anything larger than ``max_bytes``.

    The size is checked from filesystem metadata before the file is opened,
    re-checked with ``fstat`` after opening (to narrow the stat/open race),
    and the read itself is bounded by ``max_bytes + 1`` so a file that grows
    after the check can never be buffered without limit.
    """
    try:
        initial = os.stat(zip_path)
    except OSError as exc:
        _reject(f"cannot read archive metadata: {exc}")
    if not stat.S_ISREG(initial.st_mode):
        _reject("archive path is not a regular file")
    if initial.st_size > max_bytes:
        _reject(
            f"archive size {initial.st_size} bytes exceeds the maximum input "
            f"size {max_bytes} (checked before reading)"
        )
    try:
        with open(zip_path, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if opened.st_size > max_bytes:
                _reject(
                    f"archive size {opened.st_size} bytes exceeds the maximum "
                    f"input size {max_bytes} (checked after opening)"
                )
            data = handle.read(max_bytes + 1)
    except OSError as exc:
        _reject(f"cannot read archive: {exc}")
    if len(data) > max_bytes:
        _reject(
            f"archive size exceeds the maximum input size {max_bytes} "
            "after opening"
        )
    return data


def _eocd_candidate_positions(data):
    """Return EOCD signature offsets only from the permitted final window."""
    if not data:
        return []
    start = max(0, len(data) - EOCD_SEARCH_WINDOW)
    positions = []
    while True:
        index = data.find(_EOCD_SIG, start)
        if index < 0:
            break
        positions.append(index)
        start = index + 1
    return positions


def _find_eocd(data):
    """Locate the single end-of-central-directory record whose declared
    comment length ends exactly at the physical end of the file."""
    if not data:
        _reject("archive has no end-of-central-directory record")
    positions = _eocd_candidate_positions(data)
    if not positions:
        _reject("archive has no end-of-central-directory record")
    candidates = []
    trailing = False
    truncated = False
    for index in positions:
        if index + 22 > len(data):
            truncated = True
            continue
        comment_len = _u16(data, index + 20)
        expected_end = index + 22 + comment_len
        if expected_end == len(data):
            candidates.append(index)
        elif expected_end < len(data):
            trailing = True
        else:
            truncated = True
    if len(candidates) > 1:
        _reject("archive contains multiple end-of-central-directory records")
    if candidates:
        return candidates[0]
    if trailing:
        _reject("trailing data after the end-of-central-directory record")
    if truncated:
        _reject("truncated end-of-central-directory record")
    _reject("archive has no end-of-central-directory record")


def _parse_eocd_header(data, eocd):
    """Validate the EOCD record and return its single-disk central-directory
    geometry. ZIP64 and multi-disk archives are deliberately unsupported."""
    disk = _u16(data, eocd + 4)
    cd_disk = _u16(data, eocd + 6)
    entries_on_disk = _u16(data, eocd + 8)
    total_entries = _u16(data, eocd + 10)
    cd_size = _u32(data, eocd + 12)
    cd_offset = _u32(data, eocd + 16)
    if (
        disk == 0xFFFF
        or cd_disk == 0xFFFF
        or entries_on_disk == 0xFFFF
        or total_entries == 0xFFFF
        or cd_size == 0xFFFFFFFF
        or cd_offset == 0xFFFFFFFF
    ):
        _reject(
            "ZIP64 archives are not supported (ZIP64 EOCD metadata present)"
        )
    if eocd >= 20 and data[eocd - 20 : eocd - 16] == _ZIP64_LOCATOR_SIG:
        _reject("ZIP64 archives are not supported (ZIP64 locator present)")
    if disk != 0:
        _reject(
            f"multi-disk ZIP archives are not supported (current disk {disk})"
        )
    if cd_disk != 0:
        _reject(
            "multi-disk ZIP archives are not supported "
            f"(central directory start disk {cd_disk})"
        )
    if entries_on_disk != total_entries:
        _reject(
            "inconsistent end-of-central-directory entry counts "
            f"({entries_on_disk} on this disk, {total_entries} total)"
        )
    if total_entries > MAX_ENTRIES:
        _reject(
            f"archive entry count {total_entries} exceeds the maximum "
            f"{MAX_ENTRIES}"
        )
    cd_start = eocd - cd_size
    if cd_start < 0:
        _reject(
            f"central directory size {cd_size} extends before the start of "
            "the archive"
        )
    if cd_offset != cd_start:
        _reject(
            f"central directory offset {cd_offset} is inconsistent with the "
            f"end-of-central-directory record (expected {cd_start}); "
            "prepended data, trailing data, or a concatenated archive is not "
            "supported"
        )
    return {
        "cd_start": cd_start,
        "cd_end": eocd,
        "total_entries": total_entries,
    }


def _parse_extra_fields(extra):
    """Parse the ZIP extra-field list, rejecting truncated metadata and any
    ZIP64 entry extension (unsupported by this validator)."""
    fields = []
    offset = 0
    while offset < len(extra):
        if offset + 4 > len(extra):
            _reject("malformed ZIP extra field (truncated header)")
        field_id = _u16(extra, offset)
        size = _u16(extra, offset + 2)
        end = offset + 4 + size
        if end > len(extra):
            _reject("malformed ZIP extra field (truncated payload)")
        if field_id == 0x0001:
            _reject("ZIP64 entry metadata is not supported")
        fields.append((field_id, extra[offset + 4 : end]))
        offset = end
    return fields


def _validate_raw_name(raw_name, flags):
    """Check the name bytes before Python can truncate or re-encode them."""
    if b"\x00" in raw_name:
        _reject("central directory entry name contains a NUL byte")
    if any(byte < 0x20 or byte == 0x7F for byte in raw_name):
        _reject("central directory entry name contains a control character")
    if b"\\" in raw_name:
        _reject("central directory entry name contains a backslash")
    if b":" in raw_name:
        _reject("central directory entry name contains a colon")
    if flags & 0x800:
        try:
            raw_name.decode("utf-8")
        except UnicodeDecodeError:
            _reject("Invalid UTF-8 filename in ZIP archive")


def _display_name(raw_name):
    return raw_name.decode("utf-8", "replace")


def _decode_original_name(raw_name, flags):
    if flags & 0x800:
        try:
            return raw_name.decode("utf-8")
        except UnicodeDecodeError:
            _reject("Invalid UTF-8 filename in ZIP archive")
    return raw_name.decode("cp437")


def _unicode_path_metadata(
    fields, raw_name, expected_root, location, flags
):
    """Parse one 0x7075 Unicode Path field, requiring exactly version 1, a
    CRC over the original filename bytes, strict UTF-8 and a safe path.

    Unknown or malformed versions are rejected rather than ignored, because
    common extractors disagree about how to interpret them. The original
    name is validated too, so a safe rename cannot hide an unsafe path from
    extractors that ignore Unicode Path metadata.
    """
    matches = [payload for field_id, payload in fields if field_id == 0x7075]
    if not matches:
        return None
    if len(matches) > 1:
        _reject(
            f"duplicate Unicode Path extra field (0x7075) in {location} "
            "metadata"
        )
    payload = matches[0]
    if len(payload) < 5:
        _reject(
            f"malformed Unicode Path extra field (0x7075) in {location} "
            "metadata"
        )
    version = payload[0]
    if version != 1:
        _reject(
            f"unsupported Unicode Path extra field (0x7075) version "
            f"{version} in {location} metadata"
        )
    crc = _u32(payload, 1)
    expected_crc = binascii.crc32(raw_name) & 0xFFFFFFFF
    if crc != expected_crc:
        _reject(
            f"Unicode Path extra field (0x7075) CRC does not match the "
            f"entry name in {location} metadata"
        )
    original = _decode_original_name(raw_name, flags)
    _validate_name(original, expected_root, original.endswith("/"))
    _validate_forbidden(original, _canonical(original))
    try:
        renamed = payload[5:].decode("utf-8")
    except UnicodeDecodeError:
        _reject("Invalid UTF-8 filename in ZIP archive")
    if not renamed:
        _reject(
            f"empty Unicode Path extra field (0x7075) name in {location} "
            "metadata"
        )
    _validate_name(renamed, expected_root, renamed.endswith("/"))
    return {"version": version, "crc": crc, "name": renamed}


def _validate_local_records(data, entries, cd_start, expected_root):
    """Cross-check every central-directory record against its local header,
    data descriptor, and physical data range."""
    seen_offsets = set()
    intervals = []
    for entry in entries:
        name = _display_name(entry["raw_name"])
        local_offset = entry["local_offset"]
        if local_offset in seen_offsets:
            _reject(
                "multiple central directory entries reference the same local "
                f"header (offset {local_offset})"
            )
        seen_offsets.add(local_offset)
        if local_offset + 30 > cd_start:
            _reject(f"truncated local file header for entry '{name}'")
        if data[local_offset : local_offset + 4] != _LOCAL_SIG:
            _reject(
                "central directory entry does not point to a local file "
                f"header for '{name}'"
            )
        local_flags = _u16(data, local_offset + 6)
        local_method = _u16(data, local_offset + 8)
        local_crc = _u32(data, local_offset + 14)
        local_comp_size = _u32(data, local_offset + 18)
        local_uncomp_size = _u32(data, local_offset + 22)
        local_name_len = _u16(data, local_offset + 26)
        local_extra_len = _u16(data, local_offset + 28)
        local_header_end = local_offset + 30 + local_name_len + local_extra_len
        if local_header_end > cd_start:
            _reject(f"truncated local file header for entry '{name}'")
        local_name = data[
            local_offset + 30 : local_offset + 30 + local_name_len
        ]
        if local_name != entry["raw_name"]:
            _reject(
                "local file header name does not match the central directory "
                f"for entry '{name}'"
            )
        if local_method != entry["method"]:
            _reject(
                "local file header compression method does not match the "
                f"central directory for entry '{name}'"
            )
        if (local_flags & 0x1) != (entry["flags"] & 0x1):
            _reject(
                "local file header and central directory disagree on the "
                f"encrypted flag for entry '{name}'"
            )
        if (local_flags & 0x8) != (entry["flags"] & 0x8):
            _reject(
                "local file header and central directory disagree on the "
                f"data descriptor flag for entry '{name}'"
            )
        local_fields = _parse_extra_fields(
            data[
                local_offset + 30 + local_name_len : local_header_end
            ]
        )
        local_unicode = _unicode_path_metadata(
            local_fields, local_name, expected_root, "local header", local_flags
        )
        central_unicode = entry["unicode_path"]
        if (central_unicode is None) != (local_unicode is None):
            _reject(
                "Unicode Path extra field (0x7075) presence differs between "
                f"local and central metadata for entry '{name}'"
            )
        if central_unicode is not None and (
            central_unicode["version"],
            central_unicode["crc"],
            central_unicode["name"],
        ) != (
            local_unicode["version"],
            local_unicode["crc"],
            local_unicode["name"],
        ):
            _reject(
                "Unicode Path extra field (0x7075) differs between local and "
                f"central metadata for entry '{name}'"
            )
        if not (entry["flags"] & 0x8):
            if entry["comp_size"] == 0 and local_comp_size != 0:
                _reject(
                    "entry declares zero compressed size with non-empty "
                    f"uncompressed data for '{name}'"
                )
            if (
                local_crc,
                local_comp_size,
                local_uncomp_size,
            ) != (
                entry["crc"],
                entry["comp_size"],
                entry["uncomp_size"],
            ):
                _reject(
                    "local file header CRC or size does not match the "
                    f"central directory for entry '{name}'"
                )
        data_start = local_header_end
        data_end = data_start + entry["comp_size"]
        if data_end > cd_start:
            _reject(
                f"entry data for '{name}' extends beyond the start of the "
                "central directory"
            )
        intervals.append((local_offset, local_header_end, "local header"))
        intervals.append((data_start, data_end, "entry data"))
        if entry["flags"] & 0x8:
            descriptor_start = data_end
            if data[descriptor_start : descriptor_start + 4] == _DESCRIPTOR_SIG:
                descriptor_start += 4
            if descriptor_start + 12 > cd_start:
                _reject(f"truncated data descriptor for entry '{name}'")
            descriptor_crc = _u32(data, descriptor_start)
            descriptor_comp = _u32(data, descriptor_start + 4)
            descriptor_uncomp = _u32(data, descriptor_start + 8)
            if (
                descriptor_crc,
                descriptor_comp,
                descriptor_uncomp,
            ) != (
                entry["crc"],
                entry["comp_size"],
                entry["uncomp_size"],
            ):
                _reject(
                    "data descriptor does not match the central directory "
                    f"for entry '{name}'"
                )
            intervals.append(
                (data_end, descriptor_start + 12, "data descriptor")
            )
        elif data[data_end : data_end + 4] == _DESCRIPTOR_SIG:
            _reject(
                "unexpected data descriptor without the data descriptor flag "
                f"for entry '{name}'"
            )
    if entries and min(entry["local_offset"] for entry in entries) != 0:
        _reject(
            "archive does not start at offset 0; prepended data or a "
            "concatenated archive is not supported"
        )
    intervals.sort()
    previous_end = 0
    for start, end, label in intervals:
        if start < previous_end:
            _reject(f"overlapping ZIP structural records ({label})")
        previous_end = max(previous_end, end)


def _validate_raw_central_directory(
    zip_path, expected_root, max_input_bytes
):
    """Parse and cross-check the physical ZIP structure before Python's
    reader is allowed to interpret it. Returns the raw entry count and the
    exact bytes that were validated."""
    data = _read_archive(zip_path, max_input_bytes)
    eocd = _find_eocd(data)
    header = _parse_eocd_header(data, eocd)
    cd_start = header["cd_start"]
    cd_end = header["cd_end"]
    entries = []
    offset = cd_start
    for _ in range(header["total_entries"]):
        if offset + 46 > cd_end or data[offset : offset + 4] != _CENTRAL_SIG:
            _reject("malformed central directory record")
        flags = _u16(data, offset + 8)
        method = _u16(data, offset + 10)
        crc = _u32(data, offset + 16)
        comp_size = _u32(data, offset + 20)
        uncomp_size = _u32(data, offset + 24)
        name_len = _u16(data, offset + 28)
        extra_len = _u16(data, offset + 30)
        comment_len = _u16(data, offset + 32)
        disk_start = _u16(data, offset + 34)
        local_offset = _u32(data, offset + 42)
        if disk_start != 0:
            _reject(
                "multi-disk ZIP archives are not supported "
                f"(per-entry disk number start {disk_start})"
            )
        record_end = offset + 46 + name_len + extra_len + comment_len
        if record_end > cd_end:
            _reject(
                "central directory record extends past the declared end of "
                "the central directory"
            )
        raw_name = data[offset + 46 : offset + 46 + name_len]
        _validate_raw_name(raw_name, flags)
        central_fields = _parse_extra_fields(
            data[offset + 46 + name_len : offset + 46 + name_len + extra_len]
        )
        central_unicode = _unicode_path_metadata(
            central_fields, raw_name, expected_root, "central directory", flags
        )
        if (
            comp_size == 0xFFFFFFFF
            or uncomp_size == 0xFFFFFFFF
            or local_offset == 0xFFFFFFFF
        ):
            _reject("ZIP64 entry metadata is not supported")
        entries.append(
            {
                "raw_name": raw_name,
                "flags": flags,
                "method": method,
                "crc": crc,
                "comp_size": comp_size,
                "uncomp_size": uncomp_size,
                "local_offset": local_offset,
                "unicode_path": central_unicode,
            }
        )
        offset = record_end
    if offset < cd_end:
        following = data[offset : offset + 4]
        if following == _DIGITAL_SIGNATURE_SIG:
            _reject(
                "central directory digital signature records are not supported"
            )
        if following == _ARCHIVE_EXTRA_SIG:
            _reject("archive extra data records are not supported")
        _reject("central directory size or entry count is inconsistent")
    _validate_local_records(data, entries, cd_start, expected_root)
    return len(entries), data


def validate_package(zip_path, expected_root, max_input_bytes=MAX_INPUT_BYTES):
    raw_entry_count, data = _validate_raw_central_directory(
        zip_path, expected_root, max_input_bytes
    )
    # Parse the exact bytes that were structurally validated, so replacing
    # the file between validation and parsing cannot introduce a second,
    # unvalidated archive.
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except UnicodeDecodeError:
        _reject("Invalid UTF-8 filename in ZIP archive")
    with zf:
        infos = _validate_central_directory(zf, expected_root)
        if len(infos) != raw_entry_count:
            _reject(
                f"central directory metadata is inconsistent "
                f"({raw_entry_count} raw records, {len(infos)} parsed entries)"
            )
        _extract(zf, infos, expected_root)


def main(argv):
    dist_dir = argv[1] if len(argv) > 1 else "dist"
    try:
        dist_entries = os.listdir(dist_dir)
    except OSError as exc:
        print(
            f"::error::cannot list distribution directory '{dist_dir}': {exc}",
            file=sys.stderr,
        )
        return 1
    expected_archives = {root_name + ".zip" for root_name in PACKAGE_ROOTS}
    unexpected_archives = sorted(
        name
        for name in dist_entries
        if name.lower().endswith(".zip") and name not in expected_archives
    )
    if unexpected_archives:
        print(
            "::error::unexpected ZIP archive(s) in distribution directory: "
            + ", ".join(unexpected_archives),
            file=sys.stderr,
        )
        return 1
    failed = False
    for root_name in PACKAGE_ROOTS:
        zip_path = os.path.join(dist_dir, root_name + ".zip")
        try:
            validate_package(zip_path, root_name)
        except ValidationError as exc:
            print(f"::error::{root_name}.zip: {exc}", file=sys.stderr)
            failed = True
        except UnicodeDecodeError:
            print(
                f"::error::{root_name}.zip: Invalid UTF-8 filename in ZIP archive",
                file=sys.stderr,
            )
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
