#!/usr/bin/env python3
"""Deterministic adversarial regression tests for the production package validator.

The suite builds ZIP archives with Python's standard library, runs
``tools/validate-packages.py`` in a subprocess, and asserts both acceptances
and rejections. Every rejected archive must fail with a non-zero exit code, a
category diagnostic, and — for central-directory rejections — before any
extraction. No test may write outside its isolated temporary root.
"""

import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile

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
