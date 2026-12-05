#!/usr/bin/env python3
"""Deterministic adversarial regression tests for the production package validator.

The suite builds ZIP archives with Python's standard library, runs
``tools/validate-packages.py`` in a subprocess, and asserts both acceptances
and rejections. Every rejected archive must fail with a non-zero exit code, a
category diagnostic, and — for central-directory rejections — before any
extraction. No test may write outside its isolated temporary root.
"""

import binascii
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VALIDATOR = os.path.join(REPO_ROOT, "tools", "validate_packages.py")
sys.path.insert(0, os.path.join(REPO_ROOT, "tools"))

import validate_packages  # noqa: E402  (local module under tools/)

SOURCE_DIRS = {
    "parsian-music": os.path.join(REPO_ROOT, "parsian-music"),
    "parsian-assistant": os.path.join(REPO_ROOT, "parsian-assistant"),
}
EXCLUDE_NAMES = {".git", ".gitignore", "node_modules", ".DS_Store"}
FILE_MODE = 0o100644
DIR_MODE = 0o40755
SYMLINK_MODE = 0o120777
FIFO_MODE = 0o010644
CHAR_DEVICE_MODE = 0o020644
REQUIRED_FILES = validate_packages.REQUIRED_FILES


def _dir_info(arc, unix_attrs=True):
    info = zipfile.ZipInfo(arc)
    if unix_attrs:
        info.create_system = 3
        info.external_attr = DIR_MODE << 16
    else:
        info.create_system = 0
        info.external_attr = 0
    info.compress_type = zipfile.ZIP_STORED
    return info


def _file_info(arc, unix_attrs=True, mode=FILE_MODE):
    info = zipfile.ZipInfo(arc)
    if unix_attrs and mode is not None:
        info.create_system = 3
        info.external_attr = mode << 16
    else:
        info.create_system = 0
        info.external_attr = 0
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def _entry(name, data=b"x", mode=FILE_MODE, compress=zipfile.ZIP_DEFLATED, flag=0):
    return (name, data, mode, compress, flag)


def build_from_tree(src, arc_root, dst, unix_attrs=True):
    """Build an archive with directory and file entries from a source tree."""
    with zipfile.ZipFile(dst, "w") as zf:
        for dirpath, dirnames, filenames in os.walk(src):
            dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDE_NAMES)
            rel = os.path.relpath(dirpath, src).replace(os.sep, "/")
            arc = arc_root if rel == "." else f"{arc_root}/{rel}"
            zf.writestr(_dir_info(arc + "/", unix_attrs), b"")
            for filename in sorted(filenames):
                if filename in EXCLUDE_NAMES:
                    continue
                with open(os.path.join(dirpath, filename), "rb") as handle:
                    data = handle.read()
                zf.writestr(_file_info(f"{arc}/{filename}", unix_attrs), data)


def _patch_central_field(data, entry_name, field_offset, value):
    """Patch a 32-bit field in the central directory record of one entry."""
    marker = b"PK\x01\x02"
    start = 0
    while True:
        index = data.find(marker, start)
        if index < 0:
            raise AssertionError(
                f"central directory record for {entry_name} not found"
            )
        record = data[index : index + 46]
        name_len = int.from_bytes(record[28:30], "little")
        entry = data[index + 46 : index + 46 + name_len].decode("utf-8", "replace")
        if entry == entry_name:
            patched = bytearray(data)
            patched[index + field_offset : index + field_offset + 4] = (
                value.to_bytes(4, "little")
            )
            return bytes(patched)
        start = index + 1


def _patch_entry_name_nul(data, entry_name):
    """Inject a NUL byte into the central and local name of one entry."""
    marker = b"PK\x01\x02"
    index = data.find(marker, 0)
    while index >= 0:
        record = data[index : index + 46]
        name_len = int.from_bytes(record[28:30], "little")
        name_start = index + 46
        entry = data[name_start : name_start + name_len].decode("utf-8", "replace")
        if entry == entry_name:
            break
        index = data.find(marker, index + 1)
    if index < 0:
        raise AssertionError(f"central directory record for {entry_name} not found")
    patched = bytearray(data)
    patched[index + 46 + len(entry_name) - 3] = 0
    local_start = 0
    while True:
        local = data.find(b"PK\x03\x04", local_start)
        if local < 0:
            break
        local_len = int.from_bytes(data[local + 26 : local + 28], "little")
        local_name = data[local + 30 : local + 30 + local_len].decode(
            "utf-8", "replace"
        )
        if local_name == entry_name:
            patched[local + 30 + len(entry_name) - 3] = 0
            break
        local_start = local + 1
    return bytes(patched)


def _relative_files(src):
    files = set()
    for dirpath, dirnames, filenames in os.walk(src):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDE_NAMES)
        for filename in filenames:
            if filename in EXCLUDE_NAMES:
                continue
            rel = os.path.relpath(os.path.join(dirpath, filename), src)
            files.add(rel.replace(os.sep, "/"))
    return files


def _read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def _write_bytes(path, data):
    with open(path, "wb") as handle:
        handle.write(data)


def _get16(data, offset):
    return int.from_bytes(data[offset : offset + 2], "little")


def _get32(data, offset):
    return int.from_bytes(data[offset : offset + 4], "little")


def _put16(data, offset, value):
    data[offset : offset + 2] = value.to_bytes(2, "little")


def _put32(data, offset, value):
    data[offset : offset + 4] = value.to_bytes(4, "little")


def _eocd_pos(data):
    return data.rfind(b"PK\x05\x06")


def _central_records(data):
    """Return (eocd position, central-directory offset, record dictionaries)."""
    eocd = _eocd_pos(data)
    cd_offset = _get32(data, eocd + 16)
    total = _get16(data, eocd + 10)
    records = []
    offset = cd_offset
    for _ in range(total):
        name_len = _get16(data, offset + 28)
        extra_len = _get16(data, offset + 30)
        comment_len = _get16(data, offset + 32)
        raw_name = data[offset + 46 : offset + 46 + name_len]
        records.append(
            {
                "pos": offset,
                "raw_name": raw_name,
                "name": raw_name.decode("utf-8", "replace"),
                "name_len": name_len,
                "extra_len": extra_len,
                "comment_len": comment_len,
                "local_offset": _get32(data, offset + 42),
                "flags": _get16(data, offset + 8),
                "method": _get16(data, offset + 10),
                "crc": _get32(data, offset + 16),
                "comp_size": _get32(data, offset + 20),
                "uncomp_size": _get32(data, offset + 24),
                "end": offset + 46 + name_len + extra_len + comment_len,
            }
        )
        offset = records[-1]["end"]
    return eocd, cd_offset, records


def _record(data, name):
    for record in _central_records(data)[2]:
        if record["name"] == name:
            return record
    raise AssertionError(f"central directory record for {name} not found")


def _insert_and_shift(data, position, blob):
    """Insert bytes and shift the EOCD and any later local-header offsets."""
    new = bytearray(data[:position] + blob + data[position:])
    delta = len(blob)
    eocd = _eocd_pos(new)
    cd_offset = _get32(new, eocd + 16)
    if position <= cd_offset:
        _put32(new, eocd + 16, cd_offset + delta)
        offset = cd_offset + delta
        total = _get16(new, eocd + 10)
        for _ in range(total):
            local_offset = _get32(new, offset + 42)
            if local_offset >= position:
                _put32(new, offset + 42, local_offset + delta)
            name_len = _get16(new, offset + 28)
            extra_len = _get16(new, offset + 30)
            comment_len = _get16(new, offset + 32)
            offset += 46 + name_len + extra_len + comment_len
    return bytes(new)


def _patch_local(data, name, field_offset, value, width=4):
    record = _record(data, name)
    local = record["local_offset"]
    if width == 2:
        _put16(data, local + field_offset, value)
    else:
        _put32(data, local + field_offset, value)


def _patch_central(data, name, field_offset, value, width=4):
    record = _record(data, name)
    if width == 2:
        _put16(data, record["pos"] + field_offset, value)
    else:
        _put32(data, record["pos"] + field_offset, value)


def _patch_eocd(data, field_offset, value, width=2):
    eocd = _eocd_pos(data)
    if width == 2:
        _put16(data, eocd + field_offset, value)
    else:
        _put32(data, eocd + field_offset, value)


class PackageValidatorTests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.base = tempfile.TemporaryDirectory()
        self.addCleanup(self.base.cleanup)
        self.dist = os.path.join(self.base.name, "dist")
        self.workdir = os.path.join(self.base.name, "workdir")
        self.tmpdir = os.path.join(self.base.name, "tmp")
        os.makedirs(self.dist, exist_ok=True)
        os.makedirs(self.workdir, exist_ok=True)
        os.makedirs(self.tmpdir, exist_ok=True)

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _build_valid(self, roots=None, unix_attrs=True):
        roots = roots or ("parsian-music", "parsian-assistant")
        os.makedirs(self.dist, exist_ok=True)
        for root_name in roots:
            build_from_tree(
                SOURCE_DIRS[root_name],
                root_name,
                os.path.join(self.dist, root_name + ".zip"),
                unix_attrs,
            )
        return self.dist

    def _theme_path(self):
        return os.path.join(self.dist, "parsian-music.zip")

    def _assistant_path(self):
        return os.path.join(self.dist, "parsian-assistant.zip")

    def _rewrite(self, src, dst, skip=(), add=()):
        tmp = dst + ".rewrite.tmp"
        with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w") as zout:
            for info in zin.infolist():
                if info.filename in skip:
                    continue
                zout.writestr(info, zin.read(info.filename))
            for name, data, mode, compress, flag in add:
                info = _file_info(name, unix_attrs=True, mode=mode)
                info.compress_type = compress
                if flag:
                    info.flag_bits |= flag
                zout.writestr(info, data)
        os.replace(tmp, dst)

    def _stream_add(self, src, dst, adds):
        """adds: tuples of (name, size, fill). fill=None uses NUL padding."""
        tmp = dst + ".stream.tmp"
        with zipfile.ZipFile(src) as zin, zipfile.ZipFile(tmp, "w") as zout:
            for info in zin.infolist():
                zout.writestr(info, zin.read(info.filename))
            for add in adds:
                name, size = add[0], add[1]
                fill = add[2] if len(add) > 2 else b"\x00" * (1 << 20)
                info = _file_info(name)
                with zout.open(info, "w") as out:
                    remaining = size
                    while remaining > 0:
                        length = min(remaining, len(fill))
                        out.write(fill[:length])
                        remaining -= length
        os.replace(tmp, dst)

    def _run_validator(self, dist):
        env = dict(os.environ)
        env["TMPDIR"] = self.tmpdir
        result = subprocess.run(
            [sys.executable, VALIDATOR, dist],
            cwd=self.workdir,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
        )
        output = result.stdout + result.stderr
        return result.returncode, output

    def _assert_contained(self):
        for dirpath, dirnames, filenames in os.walk(self.tmpdir):
            for name in dirnames + filenames:
                path = os.path.join(dirpath, name)
                self.assertFalse(
                    os.path.islink(path), msg=f"symlink escaped sandbox: {path}"
                )
                entry_stat = os.lstat(path)
                self.assertTrue(
                    stat.S_ISDIR(entry_stat.st_mode)
                    or stat.S_ISREG(entry_stat.st_mode),
                    msg=f"special file in sandbox: {path}",
                )
        self.assertEqual(
            [],
            os.listdir(self.workdir),
            msg="validator wrote outside its temporary directory",
        )
        self.assertEqual(
            [],
            os.listdir(self.tmpdir),
            msg="validator left files in the shared temporary root",
        )

    def _assert_pass(self, dist=None):
        dist = dist or self.dist
        returncode, output = self._run_validator(dist)
        self.assertEqual(returncode, 0, msg=output)
        self.assertIn("OK:", output, msg=output)
        self._assert_contained()
        return output

    def _assert_reject(self, category, dist=None, *, also=()):
        dist = dist or self.dist
        returncode, output = self._run_validator(dist)
        self.assertNotEqual(returncode, 0, msg=output)
        self.assertIn(category, output, msg=output)
        for needle in also:
            self.assertIn(needle, output, msg=output)
        self.assertNotIn("replace", output, msg="interactive prompt leaked")
        self.assertNotIn("password", output, msg="interactive prompt leaked")
        self._assert_contained()
        return output

    def _assert_reject_any(self, categories, dist=None):
        dist = dist or self.dist
        returncode, output = self._run_validator(dist)
        self.assertNotEqual(returncode, 0, msg=output)
        self.assertTrue(
            any(category in output for category in categories), msg=output
        )
        self.assertIn("::error::", output, msg=output)
        self.assertNotIn("replace", output, msg="interactive prompt leaked")
        self.assertNotIn("password", output, msg="interactive prompt leaked")
        self._assert_contained()
        return output

    def _add_entry(self, zip_path, name, data=b"x", extra=b""):
        with zipfile.ZipFile(zip_path, "a") as zf:
            info = _file_info(name)
            info.extra = extra
            zf.writestr(info, data)

    def _add_entries(self, zip_path, entries):
        with zipfile.ZipFile(zip_path, "a") as zf:
            for name, extra in entries:
                info = _file_info(name)
                info.extra = extra
                zf.writestr(info, b"x")

    def _theme_data(self):
        return bytearray(_read_bytes(self._theme_path()))

    def _save_theme(self, data):
        _write_bytes(self._theme_path(), bytes(data))

    # ------------------------------------------------------------------ #
    # positive compatibility
    # ------------------------------------------------------------------ #
    def test_valid_plugin_archive(self):
        self._build_valid()
        self._assert_pass()

    def test_valid_theme_archive(self):
        self._build_valid()
        self._assert_pass()

    def test_valid_both_archives(self):
        self._build_valid()
        self._assert_pass()

    def test_valid_archive_without_unix_attrs(self):
        self._build_valid(unix_attrs=False)
        self._assert_pass()

    def test_exactly_two_expected_archives_accepted(self):
        self._build_valid()
        self.assertEqual(
            sorted(os.listdir(self.dist)),
            ["parsian-assistant.zip", "parsian-music.zip"],
        )
        self._assert_pass()

    def test_unexpected_zip_in_dist_rejected(self):
        self._build_valid()
        _write_bytes(os.path.join(self.dist, "unexpected.zip"), b"PK\x05\x06")
        self._assert_reject("unexpected ZIP", self.dist)

    @unittest.skipIf(shutil.which("zip") is None, "Info-ZIP zip binary unavailable")
    def test_ci_style_rebuild_removes_stale_archive_and_entries(self):
        self._build_valid()
        self._add_entry(
            self._theme_path(), "parsian-music/stale.php", data=b"stale"
        )
        with zipfile.ZipFile(self._theme_path()) as zf:
            self.assertIn("parsian-music/stale.php", zf.namelist())

        shutil.rmtree(self.dist)
        os.makedirs(self.dist)
        for root_name in ("parsian-music", "parsian-assistant"):
            subprocess.run(
                [
                    "zip",
                    "-qr",
                    os.path.join(self.dist, root_name + ".zip"),
                    root_name,
                    "-x",
                    f"{root_name}/.git/*",
                    f"{root_name}/.gitignore",
                    f"{root_name}/node_modules/*",
                    "*.DS_Store",
                ],
                cwd=REPO_ROOT,
                check=True,
            )

        self.assertEqual(
            sorted(os.listdir(self.dist)),
            ["parsian-assistant.zip", "parsian-music.zip"],
        )
        with zipfile.ZipFile(self._theme_path()) as zf:
            self.assertNotIn("parsian-music/stale.php", zf.namelist())
        self._assert_pass()

    @unittest.skipIf(shutil.which("zip") is None, "Info-ZIP zip binary unavailable")
    def test_info_zip_built_production_archives(self):
        dist = self.dist
        os.makedirs(os.path.join(dist, "out"), exist_ok=True)
        subprocess.run(
            [
                "zip", "-qr", os.path.join(dist, "out", "parsian-music.zip"),
                "parsian-music",
                "-x", "parsian-music/.git/*", "parsian-music/.gitignore",
                "parsian-music/node_modules/*", "*.DS_Store",
            ],
            cwd=REPO_ROOT,
            check=True,
        )
        subprocess.run(
            [
                "zip", "-qr", os.path.join(dist, "out", "parsian-assistant.zip"),
                "parsian-assistant",
                "-x", "parsian-assistant/.git/*", "parsian-assistant/.gitignore",
                "parsian-assistant/node_modules/*", "*.DS_Store",
            ],
            cwd=REPO_ROOT,
            check=True,
        )
        self._assert_pass(os.path.join(dist, "out"))

    def test_extracted_content_matches_source(self):
        self._build_valid()
        extract = os.path.join(self.base.name, "extract")
        os.makedirs(extract, exist_ok=True)
        for root_name in SOURCE_DIRS:
            with zipfile.ZipFile(os.path.join(self.dist, root_name + ".zip")) as zf:
                zf.extractall(extract)
            expected = _relative_files(SOURCE_DIRS[root_name])
            actual = set()
            for dirpath, dirnames, filenames in os.walk(
                os.path.join(extract, root_name)
            ):
                dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDE_NAMES)
                for filename in filenames:
                    rel = os.path.relpath(
                        os.path.join(dirpath, filename),
                        os.path.join(extract, root_name),
                    )
                    actual.add(rel.replace(os.sep, "/"))
            self.assertEqual(expected, actual, msg=root_name)
            for rel in actual:
                with open(
                    os.path.join(SOURCE_DIRS[root_name], *rel.split("/")), "rb"
                ) as left, open(
                    os.path.join(extract, root_name, *rel.split("/")), "rb"
                ) as right:
                    self.assertEqual(left.read(), right.read(), msg=rel)

    # ------------------------------------------------------------------ #
    # structure rejections
    # ------------------------------------------------------------------ #
    def test_old_root_level_package(self):
        self._build_valid()
        theme = self._theme_path()
        with zipfile.ZipFile(theme, "w") as zf:
            for rel in sorted(_relative_files(SOURCE_DIRS["parsian-music"])):
                with open(
                    os.path.join(SOURCE_DIRS["parsian-music"], *rel.split("/")), "rb"
                ) as handle:
                    zf.writestr(rel, handle.read())
        self._assert_reject("root-level file", self.dist)

    def test_unexpected_second_top_level(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("other/evil.txt", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("outside the expected package directory", self.dist)

    def test_absolute_posix_path(self):
        self._build_valid()
        target = os.path.join(self.tmpdir, "abs-target", "evil.txt")
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[(f"/{target}", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("absolute POSIX path", self.dist)

    def test_drive_root_path(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("C:/evil.txt", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("contains a colon", self.dist)

    def test_drive_nested_path(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("parsian-music/C:/evil.txt", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("colon", self.dist)

    def test_unc_path(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[(r"\\server\share\evil.txt", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("backslash", self.dist)

    def test_dot_traversal(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("../evil.txt", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("path traversal component", self.dist)

    def test_dot_traversal_nested(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("parsian-music/../../evil.txt", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("path traversal component", self.dist)

    def test_backslash_traversal(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[
                (
                    r"parsian-music/..\..\evil.txt",
                    b"x",
                    FILE_MODE,
                    zipfile.ZIP_DEFLATED,
                    0,
                )
            ],
        )
        self._assert_reject("backslash", self.dist)

    def test_empty_path_component(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("parsian-music//evil.txt", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("empty path component", self.dist)

    def test_dot_path_component(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("parsian-music/./evil.txt", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("dot path component", self.dist)

    def test_windows_unsafe_path_components_rejected(self):
        unsafe_names = (
            "parsian-music/.. /evil.txt",
            "parsian-music/.. ./evil.txt",
            "parsian-music/... /evil.txt",
            "parsian-music/foo.",
            "parsian-music/foo ",
            "parsian-music/wp-config.php.",
            "parsian-music/.env ",
            "parsian-music/backup.sql.",
        )
        for name in unsafe_names:
            with self.subTest(name=name):
                self._build_valid()
                self._add_entry(self._theme_path(), name)
                self._assert_reject("Windows", self.dist)

    def test_windows_reserved_device_names_rejected(self):
        reserved_names = (
            "parsian-music/CON",
            "parsian-music/con.txt",
            "parsian-music/NUL",
            "parsian-music/COM1",
            "parsian-music/COM1.log",
            "parsian-music/LPT1",
            "parsian-music/lpt9.txt",
            "parsian-music/AUX",
            "parsian-music/CONIN$",
            "parsian-music/CONOUT$",
        )
        for name in reserved_names:
            with self.subTest(name=name):
                self._build_valid()
                self._add_entry(self._theme_path(), name)
                self._assert_reject("Windows reserved", self.dist)

    def test_windows_safe_names_accepted(self):
        self._build_valid()
        self._add_entries(
            self._theme_path(),
            [
                ("parsian-music/ordinary.txt", b""),
                ("parsian-music/foo.bar.txt", b""),
                ("parsian-music/notes v1.txt", b""),
                ("parsian-music/.hiddenfile", b""),
                ("parsian-music/CONSOLE.txt", b""),
                ("parsian-music/LPT10.txt", b""),
            ],
        )
        self._assert_pass()

    def test_windows_unsafe_original_hidden_by_safe_rename_rejected(self):
        original = "parsian-music/.. /evil.txt"
        self._build_valid()
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/safe.txt"
            ),
        )
        self._assert_reject("Windows", self.dist)

    # ------------------------------------------------------------------ #
    # duplicate / collision rejections
    # ------------------------------------------------------------------ #
    def test_duplicate_entry(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[
                (
                    "parsian-music/style.css",
                    b"/* duplicate payload */",
                    FILE_MODE,
                    zipfile.ZIP_DEFLATED,
                    0,
                )
            ],
        )
        output = self._assert_reject("duplicate entry", self.dist)
        self.assertNotIn("replace", output)

    def test_case_collision(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[
                (
                    "parsian-music/Style.css",
                    b"/* case collision */",
                    FILE_MODE,
                    zipfile.ZIP_DEFLATED,
                    0,
                )
            ],
        )
        self._assert_reject("case-insensitive collision", self.dist)

    def test_unicode_normalization_collision(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[
                (
                    "parsian-music/caf\u00e9.css",
                    b"/* nfc */",
                    FILE_MODE,
                    zipfile.ZIP_DEFLATED,
                    0,
                ),
                (
                    "parsian-music/cafe\u0301.css",
                    b"/* nfd */",
                    FILE_MODE,
                    zipfile.ZIP_DEFLATED,
                    0,
                ),
            ],
        )
        self._assert_reject("Unicode normalization", self.dist)

    def test_file_dir_collision(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("parsian-music/assets", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("duplicate entry", self.dist)

    def test_file_used_as_parent_directory(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            skip={"parsian-music/inc/"},
            add=[("parsian-music/inc", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("parent directory", self.dist)

    # ------------------------------------------------------------------ #
    # entry type / mode rejections
    # ------------------------------------------------------------------ #
    def test_symlink_entry_alone(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[
                (
                    "parsian-music/link",
                    str(self.tmpdir).encode(),
                    SYMLINK_MODE,
                    zipfile.ZIP_STORED,
                    0,
                )
            ],
        )
        self._assert_reject("symbolic link", self.dist)

    def test_symlink_entry_with_child(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[
                (
                    "parsian-music/link",
                    str(self.tmpdir).encode(),
                    SYMLINK_MODE,
                    zipfile.ZIP_STORED,
                    0,
                ),
                ("parsian-music/link/pwned.txt", b"PWNED", None, zipfile.ZIP_STORED, 0),
            ],
        )
        self._assert_reject("symbolic link", self.dist)

    def test_fifo_entry(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("parsian-music/pipe", b"", FIFO_MODE, zipfile.ZIP_STORED, 0)],
        )
        self._assert_reject("FIFO", self.dist)

    def test_char_device_entry(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("parsian-music/dev", b"", CHAR_DEVICE_MODE, zipfile.ZIP_STORED, 0)],
        )
        self._assert_reject("character device", self.dist)

    # ------------------------------------------------------------------ #
    # encryption / malformed names
    # ------------------------------------------------------------------ #
    def test_encrypted_entry(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[
                (
                    "parsian-music/secret.txt",
                    b"secret",
                    FILE_MODE,
                    zipfile.ZIP_STORED,
                    0,
                )
            ],
        )
        with open(self._theme_path(), "rb") as handle:
            data = handle.read()
        # The ZIP writer clears the encryption bit, so patch the central
        # directory flags to inject it without changing any length.
        patched = _patch_central_field(
            data, "parsian-music/secret.txt", 8, 0x1
        )
        with open(self._theme_path(), "wb") as handle:
            handle.write(patched)
        output = self._assert_reject("encrypted", self.dist)
        self.assertNotIn("password", output)

    def test_nul_in_name(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("parsian-music/badname", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        with open(self._theme_path(), "rb") as handle:
            data = handle.read()
        # The ZIP writer sanitizes NUL, so patch central and local name
        # bytes to inject one without changing the entry length.
        patched = _patch_entry_name_nul(data, "parsian-music/badname")
        with open(self._theme_path(), "wb") as handle:
            handle.write(patched)
        self._assert_reject("NUL byte", self.dist)

    def test_control_char_in_name(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[
                (
                    "parsian-music/bad\x01name",
                    b"x",
                    FILE_MODE,
                    zipfile.ZIP_DEFLATED,
                    0,
                )
            ],
        )
        self._assert_reject("contains a control character", self.dist)

    # ------------------------------------------------------------------ #
    # resource-limit rejections
    # ------------------------------------------------------------------ #
    def test_zero_compressed_size(self):
        self._build_valid()
        with open(self._theme_path(), "rb") as handle:
            data = handle.read()
        patched = _patch_central_field(
            data, "parsian-music/style.css", 20, 0
        )
        with open(self._theme_path(), "wb") as handle:
            handle.write(patched)
        self._assert_reject("zero compressed size", self.dist)

    def test_excessive_compression_ratio(self):
        self._build_valid()
        self._stream_add(
            self._theme_path(),
            self._theme_path(),
            adds=[("parsian-music/bomb.bin", 1_000_000)],
        )
        self._assert_reject("compression ratio", self.dist)

    def test_excessive_single_file_size(self):
        self._build_valid()
        self._stream_add(
            self._theme_path(),
            self._theme_path(),
            adds=[("parsian-music/bomb.bin", 60_000_000)],
        )
        self._assert_reject("uncompressed size", self.dist)

    def test_excessive_total_size(self):
        self._build_valid()
        fill = os.urandom(1 << 20)
        self._stream_add(
            self._theme_path(),
            self._theme_path(),
            adds=[
                ("parsian-music/bomb1.bin", 40_000_000, fill),
                ("parsian-music/bomb2.bin", 40_000_000, fill),
                ("parsian-music/bomb3.bin", 40_000_000, fill),
            ],
        )
        self._assert_reject("total uncompressed size", self.dist)

    def test_excessive_entry_count(self):
        self._build_valid()
        adds = [
            (
                f"parsian-music/pad-{index:05d}.txt",
                b"x",
                FILE_MODE,
                zipfile.ZIP_DEFLATED,
                0,
            )
            for index in range(validate_packages.MAX_ENTRIES + 1)
        ]
        self._rewrite(self._theme_path(), self._theme_path(), add=adds)
        self._assert_reject("entry count", self.dist)

    # ------------------------------------------------------------------ #
    # required-path rejections (regex bypass regression)
    # ------------------------------------------------------------------ #
    def test_required_file_missing(self):
        for root_name, required in REQUIRED_FILES.items():
            for path in required:
                with self.subTest(path=path):
                    self._build_valid()
                    target = os.path.join(self.dist, root_name + ".zip")
                    self._rewrite(target, target, skip={path})
                    self._assert_reject("required", self.dist)

    def test_required_file_dot_variant(self):
        for root_name, required in REQUIRED_FILES.items():
            for path in required:
                with self.subTest(path=path):
                    self._build_valid()
                    target = os.path.join(self.dist, root_name + ".zip")
                    dot_index = path.rfind(".")
                    variant = path[: dot_index] + "X" + path[dot_index + 1 :]
                    with open(target, "rb") as handle:
                        data = handle.read()
                    with zipfile.ZipFile(target) as zf:
                        payload = zf.read(path)
                    self._rewrite(
                        target,
                        target,
                        skip={path},
                        add=[(variant, payload, FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
                    )
                    self._assert_reject("required", self.dist)

    # ------------------------------------------------------------------ #
    # forbidden content
    # ------------------------------------------------------------------ #
    def test_forbidden_env_file(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[("parsian-music/.env", b"SECRET=1", FILE_MODE, zipfile.ZIP_DEFLATED, 0)],
        )
        self._assert_reject("forbidden path component", self.dist)

    def test_hidden_dev_dirs(self):
        self._build_valid()
        self._rewrite(
            self._theme_path(),
            self._theme_path(),
            add=[
                ("parsian-music/.github/x", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0),
                ("parsian-music/.agents/x", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0),
                ("parsian-music/wp-local/x", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0),
                ("parsian-music/tests/x", b"x", FILE_MODE, zipfile.ZIP_DEFLATED, 0),
            ],
        )
        self._assert_reject("forbidden path component", self.dist)

    # ------------------------------------------------------------------ #
    # integrity
    # ------------------------------------------------------------------ #
    def test_corrupt_crc(self):
        self._build_valid()
        with open(self._theme_path(), "rb") as handle:
            data = handle.read()
        patched = _patch_central_field(data, "parsian-music/style.css", 16, 0)
        with open(self._theme_path(), "wb") as handle:
            handle.write(patched)
        self._assert_reject("CRC", self.dist)

    def test_malformed_central_directory(self):
        self._build_valid()
        with open(self._theme_path(), "rb") as handle:
            data = handle.read()
        with open(self._theme_path(), "wb") as handle:
            handle.write(data[: len(data) - 22])
        self._assert_reject("end-of-central-directory", self.dist)

    # ------------------------------------------------------------------ #
    # filename encodings and Unicode Path extra fields
    # ------------------------------------------------------------------ #
    def test_invalid_utf8_filename_rejected(self):
        self._build_valid()
        name = "parsian-music/bad.txt"
        self._add_entry(self._theme_path(), name)
        data = self._theme_data()
        record = _record(data, name)
        local = record["local_offset"]
        _put16(data, record["pos"] + 8, record["flags"] | 0x800)
        _put16(data, local + 6, _get16(data, local + 6) | 0x800)
        data[record["pos"] + 46 + 16] = 0xFF
        data[local + 30 + 16] = 0xFF
        self._save_theme(data)
        output = self._assert_reject("Invalid UTF-8 filename", self.dist)
        self.assertNotIn("Traceback", output)

    def test_valid_cp437_filename_accepted(self):
        self._build_valid()
        name = "parsian-music/cafe.txt"
        self._add_entry(self._theme_path(), name)
        data = self._theme_data()
        record = _record(data, name)
        local = record["local_offset"]
        # 0x82 is CP437 'é'; the UTF-8 flag stays clear.
        data[record["pos"] + 46 + 17] = 0x82
        data[local + 30 + 17] = 0x82
        self._save_theme(data)
        self._assert_pass()

    def test_valid_utf8_filename_accepted(self):
        self._build_valid()
        self._add_entry(self._theme_path(), "parsian-music/caf\u00e9.txt")
        self._assert_pass()

    def test_confusable_distinct_unicode_path_accepted(self):
        self._build_valid()
        self._add_entry(self._theme_path(), "parsian-music/\u0430ssets.js")
        self._assert_pass()

    def _unicode_path_extra(
        self, original, replacement, version=1, crc=None
    ):
        payload = replacement.encode("utf-8")
        if crc is None:
            crc = binascii.crc32(original.encode("utf-8")) & 0xFFFFFFFF
        return (
            struct.pack("<HH", 0x7075, 1 + 4 + len(payload))
            + bytes([version])
            + struct.pack("<I", crc)
            + payload
        )

    def _entry_extra_offsets(self, data, name):
        record = _record(data, name)
        local = record["local_offset"]
        local_name_len = _get16(data, local + 26)
        return (
            record,
            local + 30 + local_name_len,
            record["pos"] + 46 + record["name_len"],
        )

    def _replace_extra_field_id(self, data, extra_start, field_id=0x9999):
        _put16(data, extra_start, field_id)

    def _replace_extra_name(self, data, extra_start, replacement):
        payload_len = _get16(data, extra_start + 2)
        old_name_len = payload_len - 5
        new_name = replacement.encode("utf-8")
        self.assertEqual(len(new_name), old_name_len)
        start = extra_start + 4 + 5
        data[start : start + old_name_len] = new_name

    def test_valid_unicode_path_extra_accepted(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/renamed.txt"
            ),
        )
        self._assert_pass()

    def test_unicode_path_crc_uses_original_bytes_cp437(self):
        self._build_valid()
        original = "parsian-music/cafe.txt"
        raw_cp437 = b"parsian-music/caf\x82.txt"
        crc = binascii.crc32(raw_cp437) & 0xFFFFFFFF
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/renamed.txt", crc=crc
            ),
        )
        data = self._theme_data()
        record = _record(data, original)
        local = record["local_offset"]
        data[record["pos"] + 46 + 17] = 0x82
        data[local + 30 + 17] = 0x82
        self._save_theme(data)
        self._assert_pass()

    def test_unicode_path_extra_traversal_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(original, "../evil.txt"),
        )
        self._assert_reject("path traversal component", self.dist)

    def test_local_unicode_path_extra_traversal_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        replacement = "parsian-music/renamed.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(original, replacement),
        )
        data = self._theme_data()
        record = _record(data, original)
        local = record["local_offset"]
        name_len = _get16(data, local + 26)
        rename_start = local + 30 + name_len + 4 + 1 + 4
        malicious = ("../evil.txt" + "A" * (len(replacement) - 11)).encode()
        self.assertEqual(len(malicious), len(replacement.encode()))
        data[rename_start : rename_start + len(malicious)] = malicious
        self._save_theme(data)
        self._assert_reject("path traversal component", self.dist)

    def test_safe_unicode_path_rename_does_not_hide_unsafe_original(self):
        self._build_valid()
        original = "../evil.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/safe.txt"
            ),
        )
        self._assert_reject("path traversal component", self.dist)

    def test_safe_unicode_path_rename_does_not_hide_forbidden_original(self):
        self._build_valid()
        original = "parsian-music/.env"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/safe.txt"
            ),
        )
        self._assert_reject("forbidden path component", self.dist)

    def test_original_name_casefold_collision_with_renames_rejected(self):
        self._build_valid()
        first = "parsian-music/Foo.txt"
        second = "parsian-music/foo.txt"
        self._add_entries(
            self._theme_path(),
            [
                (
                    first,
                    self._unicode_path_extra(
                        first, "parsian-music/one.txt"
                    ),
                ),
                (
                    second,
                    self._unicode_path_extra(
                        second, "parsian-music/two.txt"
                    ),
                ),
            ],
        )
        self._assert_reject("original names", self.dist)

    def test_original_name_duplicate_with_renames_rejected(self):
        self._build_valid()
        original = "parsian-music/dup.txt"
        self._add_entries(
            self._theme_path(),
            [
                (
                    original,
                    self._unicode_path_extra(
                        original, "parsian-music/one.txt"
                    ),
                ),
                (
                    original,
                    self._unicode_path_extra(
                        original, "parsian-music/two.txt"
                    ),
                ),
            ],
        )
        self._assert_reject("duplicate original entry", self.dist)

    def test_original_file_used_as_parent_with_renames_rejected(self):
        self._build_valid()
        parent = "parsian-music/origfile"
        child = "parsian-music/origfile/child.txt"
        self._add_entries(
            self._theme_path(),
            [
                (
                    parent,
                    self._unicode_path_extra(
                        parent, "parsian-music/one.txt"
                    ),
                ),
                (
                    child,
                    self._unicode_path_extra(
                        child, "parsian-music/two.txt"
                    ),
                ),
            ],
        )
        self._assert_reject("original file entry", self.dist)

    def test_malformed_unicode_path_extra_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        # declared payload length exceeds the bytes actually present
        extra = struct.pack("<HH", 0x7075, 10) + b"\x01\x00\x00\x00\x00"
        self._add_entry(self._theme_path(), original, extra=extra)
        self._assert_reject("malformed ZIP extra field", self.dist)

    def test_invalid_utf8_unicode_path_extra_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        bad = b"\xff\xfe"
        crc = binascii.crc32(original.encode("utf-8")) & 0xFFFFFFFF
        extra = (
            struct.pack("<HH", 0x7075, 1 + 4 + len(bad))
            + b"\x01"
            + struct.pack("<I", crc)
            + bad
        )
        self._add_entry(self._theme_path(), original, extra=extra)
        output = self._assert_reject_any(
            ["0x7075", "malformed or corrupt", "Invalid UTF-8"], self.dist
        )
        self.assertNotIn("Traceback", output)

    def test_unicode_path_version_zero_malicious_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "../wp-config.php", version=0
            ),
        )
        self._assert_reject("unsupported Unicode Path", self.dist)

    def test_unicode_path_version_zero_central_only_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "../wp-config.php", version=0
            ),
        )
        data = self._theme_data()
        _, local_extra, _ = self._entry_extra_offsets(data, original)
        self._replace_extra_field_id(data, local_extra)
        self._save_theme(data)
        self._assert_reject("unsupported Unicode Path", self.dist)

    def test_unicode_path_version_zero_local_only_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "../wp-config.php", version=0
            ),
        )
        data = self._theme_data()
        _, _, central_extra = self._entry_extra_offsets(data, original)
        self._replace_extra_field_id(data, central_extra)
        self._save_theme(data)
        self._assert_reject("unsupported Unicode Path", self.dist)

    def test_unicode_path_version_zero_benign_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/renamed.txt", version=0
            ),
        )
        self._assert_reject("unsupported Unicode Path", self.dist)

    def test_unicode_path_version_two_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "../wp-config.php", version=2
            ),
        )
        self._assert_reject("unsupported Unicode Path", self.dist)

    def test_unicode_path_unknown_high_version_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/renamed.txt", version=255
            ),
        )
        self._assert_reject("unsupported Unicode Path", self.dist)

    def test_unicode_path_version_one_invalid_crc_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/renamed.txt", crc=0xDEADBEEF
            ),
        )
        self._assert_reject("CRC does not match", self.dist)

    def test_unicode_path_version_one_absolute_path_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(original, "/tmp/evil.txt"),
        )
        self._assert_reject("absolute POSIX path", self.dist)

    def test_unicode_path_local_central_mismatch_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/renamed.txt"
            ),
        )
        data = self._theme_data()
        _, local_extra, _ = self._entry_extra_offsets(data, original)
        self._replace_extra_name(
            data, local_extra, "parsian-music/safeone.txt"
        )
        self._save_theme(data)
        self._assert_reject("differs between local and central", self.dist)

    def test_unicode_path_present_only_in_local_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/renamed.txt"
            ),
        )
        data = self._theme_data()
        _, _, central_extra = self._entry_extra_offsets(data, original)
        self._replace_extra_field_id(data, central_extra)
        self._save_theme(data)
        self._assert_reject("presence differs", self.dist)

    def test_unicode_path_present_only_in_central_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(
                original, "parsian-music/renamed.txt"
            ),
        )
        data = self._theme_data()
        _, local_extra, _ = self._entry_extra_offsets(data, original)
        self._replace_extra_field_id(data, local_extra)
        self._save_theme(data)
        self._assert_reject("presence differs", self.dist)

    def test_duplicate_unicode_path_fields_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        field = self._unicode_path_extra(
            original, "parsian-music/renamed.txt"
        )
        self._add_entry(self._theme_path(), original, extra=field + field)
        self._assert_reject("duplicate Unicode Path", self.dist)

    def test_truncated_unicode_path_payload_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        extra = struct.pack("<HH", 0x7075, 4) + b"\x01\x00\x00\x00"
        self._add_entry(self._theme_path(), original, extra=extra)
        self._assert_reject("malformed Unicode Path", self.dist)

    def test_empty_unicode_path_name_rejected(self):
        self._build_valid()
        original = "parsian-music/plain.txt"
        self._add_entry(
            self._theme_path(),
            original,
            extra=self._unicode_path_extra(original, ""),
        )
        self._assert_reject("empty Unicode Path", self.dist)

    # ------------------------------------------------------------------ #
    # ZIP64, multi-disk, and EOCD boundary policy
    # ------------------------------------------------------------------ #
    def _insert_zip64_metadata(self, locator=True, disk_number=0):
        data = self._theme_data()
        eocd = _eocd_pos(data)
        eocd64 = b"PK\x06\x06" + struct.pack("<Q", 44) + b"\x00" * 44
        blob = eocd64
        if locator:
            blob += (
                b"PK\x06\x07"
                + struct.pack("<II", disk_number, eocd)
                + struct.pack("<I", 1)
            )
        new = bytearray(_insert_and_shift(bytes(data), eocd, blob))
        ne = _eocd_pos(new)
        _put16(new, ne + 8, 0xFFFF)
        _put16(new, ne + 10, 0xFFFF)
        _put32(new, ne + 12, 0xFFFFFFFF)
        _put32(new, ne + 16, 0xFFFFFFFF)
        self._save_theme(new)

    def test_zip64_archive_rejected(self):
        self._build_valid()
        self._insert_zip64_metadata(locator=True)
        self._assert_reject("ZIP64", self.dist)

    def test_malformed_zip64_archive_rejected(self):
        self._build_valid()
        self._insert_zip64_metadata(locator=False)
        self._assert_reject("ZIP64", self.dist)

    def test_multi_disk_zip64_metadata_rejected(self):
        self._build_valid()
        self._insert_zip64_metadata(locator=True, disk_number=1)
        self._assert_reject("ZIP64", self.dist)

    def test_multi_disk_eocd_rejected(self):
        self._build_valid()
        data = self._theme_data()
        _patch_eocd(data, 4, 1, width=2)
        self._save_theme(data)
        self._assert_reject("multi-disk", self.dist)

    def test_multi_disk_central_start_rejected(self):
        self._build_valid()
        data = self._theme_data()
        _patch_eocd(data, 6, 1, width=2)
        self._save_theme(data)
        self._assert_reject("multi-disk", self.dist)

    def test_per_entry_disk_number_rejected(self):
        for disk_start in (1, 0xFFFF):
            with self.subTest(disk_start=disk_start):
                self._build_valid()
                data = self._theme_data()
                record = _record(data, "parsian-music/style.css")
                _put16(data, record["pos"] + 34, disk_start)
                self._save_theme(data)
                self._assert_reject("multi-disk", self.dist)

    def test_inconsistent_eocd_counts_rejected(self):
        self._build_valid()
        data = self._theme_data()
        total = _get16(data, _eocd_pos(data) + 10)
        _patch_eocd(data, 8, total - 1, width=2)
        self._save_theme(data)
        self._assert_reject("inconsistent", self.dist)

    def test_valid_eocd_comment_accepted(self):
        self._build_valid()
        data = self._theme_data()
        comment = b"release-notes"
        data.extend(comment)
        _patch_eocd(data, 20, len(comment), width=2)
        self._save_theme(data)
        self._assert_pass()

    def test_trailing_junk_rejected(self):
        self._build_valid()
        data = self._theme_data()
        data.extend(b"JUNK")
        self._save_theme(data)
        self._assert_reject("trailing data", self.dist)

    def test_incorrect_eocd_comment_length_rejected(self):
        self._build_valid()
        data = self._theme_data()
        _patch_eocd(data, 20, 5, width=2)
        self._save_theme(data)
        self._assert_reject("end-of-central-directory", self.dist)

    def test_multiple_eocd_signatures_rejected(self):
        self._build_valid()
        data = self._theme_data()
        eocd = _eocd_pos(data)
        fake = b"PK\x05\x06" + b"\x00" * 18
        prefix = b"X" * 10
        suffix = b"Y" * 5
        comment = bytearray(prefix + fake + suffix)
        _put16(comment, len(prefix) + 20, len(suffix))
        data.extend(comment)
        _put16(data, eocd + 20, len(comment))
        self._save_theme(data)
        self._assert_reject("multiple end-of-central-directory", self.dist)

    def test_many_eocd_signatures_in_prefix_are_not_accumulated(self):
        prefix = b"PK\x05\x06" * 100000
        padding = b"A" * 70000
        eocd = b"PK\x05\x06" + b"\x00" * 18
        data = prefix + padding + eocd
        positions = validate_packages._eocd_candidate_positions(data)
        self.assertEqual(positions, [len(data) - 22])
        self.assertLessEqual(
            len(positions),
            validate_packages.EOCD_SEARCH_WINDOW // 4 + 1,
        )
        self.assertEqual(validate_packages._find_eocd(data), len(data) - 22)

    def test_prepended_data_rejected(self):
        self._build_valid()
        data = self._theme_data()
        self._save_theme(b"SFX" + bytes(data))
        self._assert_reject("inconsistent", self.dist)

    def test_prepended_data_with_adjusted_offsets_rejected(self):
        self._build_valid()
        data = self._theme_data()
        new = _insert_and_shift(bytes(data), 0, b"SFX")
        self._save_theme(new)
        self._assert_reject("prepended data", self.dist)

    def test_concatenated_archive_rejected(self):
        self._build_valid()
        data = self._theme_data()
        self._save_theme(bytes(data) + bytes(data))
        self._assert_reject("inconsistent", self.dist)

    def test_central_directory_count_overrun_rejected(self):
        self._build_valid()
        data = self._theme_data()
        total = _get16(data, _eocd_pos(data) + 10)
        _patch_eocd(data, 8, total + 1, width=2)
        _patch_eocd(data, 10, total + 1, width=2)
        self._save_theme(data)
        self._assert_reject_any(
            ["malformed central directory", "inconsistent"], self.dist
        )

    def test_central_directory_count_underrun_rejected(self):
        self._build_valid()
        data = self._theme_data()
        total = _get16(data, _eocd_pos(data) + 10)
        _patch_eocd(data, 8, total - 1, width=2)
        _patch_eocd(data, 10, total - 1, width=2)
        self._save_theme(data)
        self._assert_reject("inconsistent", self.dist)

    def test_central_directory_digital_signature_rejected(self):
        self._build_valid()
        data = self._theme_data()
        eocd, cd_offset, records = _central_records(data)
        blob = b"PK\x05\x05" + struct.pack("<I", 0)
        new = bytearray(_insert_and_shift(bytes(data), records[-1]["end"], blob))
        ne = _eocd_pos(new)
        _put32(new, ne + 12, _get32(new, ne + 12) + len(blob))
        self._save_theme(new)
        self._assert_reject("digital signature", self.dist)

    def test_central_record_overlapping_eocd_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = _central_records(data)[2][-1]
        _put16(data, record["pos"] + 28, 0xFFFF)
        self._save_theme(data)
        self._assert_reject("extends past", self.dist)

    # ------------------------------------------------------------------ #
    # local/central record consistency
    # ------------------------------------------------------------------ #
    def _file_record(self, data):
        return next(
            record
            for record in _central_records(data)[2]
            if record["name"].endswith(".css")
        )

    def test_local_central_name_mismatch_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = self._file_record(data)
        local = record["local_offset"]
        data[local + 30] = ord("X")
        self._save_theme(data)
        self._assert_reject("local file header name", self.dist)

    def test_compression_method_mismatch_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = self._file_record(data)
        _patch_local(data, record["name"], 8, 0, width=2)
        self._save_theme(data)
        self._assert_reject("compression method", self.dist)

    def test_local_crc_mismatch_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = self._file_record(data)
        _patch_local(
            data, record["name"], 14, record["crc"] ^ 0xFFFFFFFF
        )
        self._save_theme(data)
        self._assert_reject("CRC or size", self.dist)

    def test_local_size_mismatch_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = self._file_record(data)
        _patch_local(
            data, record["name"], 22, record["uncomp_size"] + 1
        )
        self._save_theme(data)
        self._assert_reject("CRC or size", self.dist)

    def test_local_offset_into_another_entry_rejected(self):
        self._build_valid()
        data = self._theme_data()
        records = _central_records(data)[2]
        first, second = records[0], records[1]
        _put32(data, second["pos"] + 42, first["local_offset"])
        self._save_theme(data)
        self._assert_reject("same local header", self.dist)

    def test_multiple_central_entries_same_local_header_rejected(self):
        self._build_valid()
        data = self._theme_data()
        eocd, cd_offset, records = _central_records(data)
        blob = bytes(data[records[0]["pos"] : records[0]["end"]])
        new = bytearray(_insert_and_shift(bytes(data), records[-1]["end"], blob))
        ne = _eocd_pos(new)
        _put16(new, ne + 8, _get16(new, ne + 8) + 1)
        _put16(new, ne + 10, _get16(new, ne + 10) + 1)
        _put32(new, ne + 12, _get32(new, ne + 12) + len(blob))
        self._save_theme(new)
        self._assert_reject("same local header", self.dist)

    def test_truncated_local_header_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = self._file_record(data)
        cd_offset = _central_records(data)[1]
        _put32(data, record["pos"] + 42, cd_offset - 10)
        self._save_theme(data)
        self._assert_reject("truncated local file header", self.dist)

    # ------------------------------------------------------------------ #
    # data descriptors
    # ------------------------------------------------------------------ #
    def _make_descriptor_archive(self, signed=True, corrupt=None, truncated=False):
        self._build_valid()
        data = bytearray(_read_bytes(self._theme_path()))
        eocd, cd_offset, records = _central_records(data)
        record = max(
            (item for item in records if item["comp_size"] > 0),
            key=lambda item: item["local_offset"],
        )
        local = record["local_offset"]
        name_len = _get16(data, local + 26)
        extra_len = _get16(data, local + 28)
        data_start = local + 30 + name_len + extra_len
        data_end = data_start + record["comp_size"]
        _put16(data, record["pos"] + 8, record["flags"] | 0x8)
        _put16(data, local + 6, _get16(data, local + 6) | 0x8)
        data[local + 14 : local + 26] = b"\x00" * 12
        descriptor = (
            (b"PK\x07\x08" if signed else b"")
            + struct.pack(
                "<LLL",
                record["crc"],
                record["comp_size"],
                record["uncomp_size"],
            )
        )
        if truncated:
            descriptor = descriptor[:-4]
        new = bytearray(_insert_and_shift(bytes(data), data_end, descriptor))
        if corrupt:
            position = data_end + (4 if signed else 0)
            if corrupt == "crc":
                _put32(new, position, record["crc"] ^ 1)
            elif corrupt == "comp":
                _put32(new, position + 4, record["comp_size"] + 1)
            elif corrupt == "uncomp":
                _put32(new, position + 8, record["uncomp_size"] + 1)
        self._save_theme(new)
        return record

    def test_data_descriptor_with_signature_accepted(self):
        self._make_descriptor_archive(signed=True)
        self._assert_pass()

    def test_data_descriptor_without_signature_accepted(self):
        self._make_descriptor_archive(signed=False)
        self._assert_pass()

    def test_data_descriptor_crc_mismatch_rejected(self):
        self._make_descriptor_archive(signed=True, corrupt="crc")
        self._assert_reject("data descriptor", self.dist)

    def test_data_descriptor_size_mismatch_rejected(self):
        self._make_descriptor_archive(signed=True, corrupt="comp")
        self._assert_reject("data descriptor", self.dist)

    def test_truncated_data_descriptor_rejected(self):
        self._make_descriptor_archive(signed=True, truncated=True)
        self._assert_reject("truncated data descriptor", self.dist)

    # ------------------------------------------------------------------ #
    # compression and integrity
    # ------------------------------------------------------------------ #
    def test_unsupported_compression_method_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = self._file_record(data)
        _put16(data, record["pos"] + 10, 12)
        _put16(data, record["local_offset"] + 8, 12)
        self._save_theme(data)
        self._assert_reject("unsupported compression method", self.dist)

    def test_invalid_deflate_stream_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = self._file_record(data)
        local = record["local_offset"]
        data_start = (
            local
            + 30
            + _get16(data, local + 26)
            + _get16(data, local + 28)
        )
        data[data_start] ^= 0xFF
        data[data_start + 1] ^= 0xFF
        self._save_theme(data)
        self._assert_reject_any(
            ["archive validation failed", "malformed or corrupt", "CRC"],
            self.dist,
        )

    def test_declared_size_mismatch_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = self._file_record(data)
        _put32(data, record["pos"] + 24, record["uncomp_size"] + 1)
        _put32(data, record["local_offset"] + 22, record["uncomp_size"] + 1)
        self._save_theme(data)
        self._assert_reject("inconsistent entry metadata", self.dist)

    def test_truncated_compressed_content_rejected(self):
        self._build_valid()
        data = self._theme_data()
        records = _central_records(data)[2]
        record = max(
            (item for item in records if item["comp_size"] > 2),
            key=lambda item: item["local_offset"],
        )
        truncated_size = max(1, record["comp_size"] // 2)
        _put32(data, record["pos"] + 20, truncated_size)
        _put32(data, record["local_offset"] + 18, truncated_size)
        self._save_theme(data)
        self._assert_reject_any(
            ["archive validation failed", "malformed or corrupt", "CRC",
             "inconsistent entry metadata"],
            self.dist,
        )

    def test_overlapping_data_ranges_rejected(self):
        self._build_valid()
        data = self._theme_data()
        records = sorted(
            _central_records(data)[2], key=lambda item: item["local_offset"]
        )
        target, following = records[0], records[1]
        local = target["local_offset"]
        data_start = (
            local
            + 30
            + _get16(data, local + 26)
            + _get16(data, local + 28)
        )
        overlapping_size = (following["local_offset"] - data_start) + 40
        _put32(data, target["pos"] + 20, overlapping_size)
        _put32(data, local + 18, overlapping_size)
        self._save_theme(data)
        self._assert_reject("overlapping", self.dist)

    def test_data_range_overlapping_central_directory_rejected(self):
        self._build_valid()
        data = self._theme_data()
        record = self._file_record(data)
        local = record["local_offset"]
        data_start = (
            local
            + 30
            + _get16(data, local + 26)
            + _get16(data, local + 28)
        )
        cd_offset = _central_records(data)[1]
        oversized = (cd_offset - data_start) + 10
        _put32(data, record["pos"] + 20, oversized)
        _put32(data, local + 18, oversized)
        self._save_theme(data)
        self._assert_reject("extends beyond", self.dist)

    # ------------------------------------------------------------------ #
    # physical input-size limit
    # ------------------------------------------------------------------ #
    def test_input_size_exactly_at_limit_accepted(self):
        self._build_valid(roots=("parsian-music",))
        path = self._theme_path()
        archive_size = os.path.getsize(path)
        limit = archive_size  # archive size == limit
        self.assertEqual(os.path.getsize(path), limit)
        validate_packages.validate_package(
            path, "parsian-music", max_input_bytes=limit
        )

    def test_input_size_limit_plus_one_archive_rejected(self):
        self._build_valid(roots=("parsian-music",))
        path = self._theme_path()
        archive_size = os.path.getsize(path)
        limit = archive_size - 1  # archive size == limit + 1
        self.assertEqual(os.path.getsize(path), limit + 1)
        with self.assertRaises(validate_packages.ValidationError) as caught:
            validate_packages.validate_package(
                path, "parsian-music", max_input_bytes=limit
            )
        self.assertIn("maximum input size", str(caught.exception))

    def test_input_size_limit_minus_one_archive_accepted(self):
        self._build_valid(roots=("parsian-music",))
        path = self._theme_path()
        archive_size = os.path.getsize(path)
        limit = archive_size + 1  # archive size == limit - 1
        self.assertEqual(os.path.getsize(path), limit - 1)
        validate_packages.validate_package(
            path, "parsian-music", max_input_bytes=limit
        )

    def test_oversized_sparse_archive_rejected_before_read(self):
        self._build_valid(roots=("parsian-music",))
        path = self._theme_path()
        with open(path, "wb") as handle:
            handle.truncate(validate_packages.MAX_INPUT_BYTES + 1)
        with mock.patch(
            "builtins.open", side_effect=AssertionError("archive was read")
        ), mock.patch.object(
            validate_packages.zipfile,
            "ZipFile",
            side_effect=AssertionError("ZIP parser ran"),
        ):
            with self.assertRaises(validate_packages.ValidationError) as caught:
                validate_packages.validate_package(path, "parsian-music")
        self.assertIn("maximum input size", str(caught.exception))

    def test_sparse_archive_over_default_limit_rejected_by_cli(self):
        self._build_valid()
        path = self._theme_path()
        with open(path, "wb") as handle:
            handle.truncate(validate_packages.MAX_INPUT_BYTES + 1)
        returncode, output = self._run_validator(self.dist)
        self.assertEqual(returncode, 1, msg=output)
        self.assertIn("maximum input size", output)
        self._assert_contained()

    def test_missing_archive_rejected(self):
        self._build_valid()
        os.remove(self._theme_path())
        self._assert_reject("cannot read archive metadata", self.dist)

    @unittest.skipIf(os.geteuid() == 0, "root can read mode-000 files")
    def test_unreadable_archive_rejected(self):
        self._build_valid()
        path = self._theme_path()
        os.chmod(path, 0)
        self.addCleanup(os.chmod, path, 0o600)
        self._assert_reject("cannot read archive", self.dist)

    def test_archive_size_lookup_failure_handled(self):
        with mock.patch.object(
            validate_packages.os, "stat", side_effect=OSError("stat failed")
        ):
            with self.assertRaises(validate_packages.ValidationError) as caught:
                validate_packages.validate_package(
                    self._theme_path(), "parsian-music"
                )
        self.assertIn("cannot read archive metadata", str(caught.exception))

    def test_archive_path_not_regular_file_rejected(self):
        with self.assertRaises(validate_packages.ValidationError) as caught:
            validate_packages.validate_package(self.dist, "parsian-music")
        self.assertIn("not a regular file", str(caught.exception))


def _patch_central_field(data, entry_name, field_offset, value):
    """Patch a 32-bit field in the central directory record of one entry."""
    marker = b"PK\x01\x02"
    start = 0
    while True:
        index = data.find(marker, start)
        if index < 0:
            raise AssertionError(f"central directory record for {entry_name} not found")
        record = data[index : index + 46]
        name_len = int.from_bytes(record[28:30], "little")
        entry = data[index + 46 : index + 46 + name_len].decode("utf-8", "replace")
        if entry == entry_name:
            patched = bytearray(data)
            patched[index + field_offset : index + field_offset + 4] = value.to_bytes(
                4, "little"
            )
            return bytes(patched)
        start = index + 1


if __name__ == "__main__":
    unittest.main()
