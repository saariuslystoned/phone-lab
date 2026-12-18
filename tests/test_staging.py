"""Unit tests for phonelab.staging: ELF32/64 alignment, Zip-Slip scan, APK verify, stage_driver, check_maps."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import stat
import struct
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from phonelab.__main__ import main
from phonelab.adb import AdbError
from phonelab.staging import (
    StagingError,
    _validate_zip_entry,
    check_elf_alignment,
    check_maps,
    handle_staging_cli,
    register_staging_cli,
    rm_staged,
    scan_archive_elf_alignment,
    stage_driver,
    verify_installed_apk,
)


def make_elf(elf_class: int, alignments: list[int], *, endian: str = "<") -> bytes:
    """Build a minimal valid ELF32 (1) or ELF64 (2) binary with PT_LOAD segments."""
    ei_data = 1 if endian == "<" else 2
    ident = b"\x7fELF" + bytes([elf_class, ei_data, 1, 0]) + b"\x00" * 8
    if elf_class == 1:
        ehdr_size = 52
        phentsize = 32
        ehdr = ident + struct.pack(
            f"{endian}HHIIIIIHHHHHH",
            3, 40, 1, 0, ehdr_size, 0, 0, ehdr_size, phentsize, len(alignments), 0, 0, 0,
        )
        phdrs = b"".join(
            struct.pack(f"{endian}IIIIIIII", 1, 0, 0, 0, 0x1000, 0x1000, 5, align)
            for align in alignments
        )
    else:
        ehdr_size = 64
        phentsize = 56
        ehdr = ident + struct.pack(
            f"{endian}HHIQQQIHHHHHH",
            3, 183, 1, 0, ehdr_size, 0, 0, ehdr_size, phentsize, len(alignments), 0, 0, 0,
        )
        phdrs = b"".join(
            struct.pack(f"{endian}IIQQQQQQ", 1, 5, 0, 0, 0, 0x1000, 0x1000, align)
            for align in alignments
        )
    return ehdr + phdrs


class FakeAdb:
    def __init__(self) -> None:
        self.serial = "STAGING_SERIAL"
        self.calls: list[tuple[str, ...]] = []
        self.push_calls: list[tuple[str, str]] = []
        self.push_fail = False
        self.files: dict[str, bytes] = {}
        self.pm_paths: dict[str, list[str]] = {}
        self.sha_overrides: dict[str, str] = {}
        self.pidof_map: dict[str, str] = {}
        self.maps_by_method: dict[str, str] = {}
        self.run_as_error: str | None = None

    def redact(self, text: str) -> str:
        return text.replace(self.serial, "<serial>")

    def _prefix(self) -> list[str]:
        return ["adb", "-s", self.serial]

    def _run(self, argv: list[str], timeout: float) -> subprocess.CompletedProcess:
        if "push" in argv:
            idx = argv.index("push")
            local, remote = argv[idx + 1], argv[idx + 2]
            self.push_calls.append((local, remote))
            if self.push_fail:
                return subprocess.CompletedProcess(argv, 1, "", f"push failed on {self.serial}")
            self.files[remote] = Path(local).read_bytes()
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def shell(self, *args: str, timeout: float = 15) -> str:
        self.calls.append(tuple(args))
        if args[0] == "pm" and args[1] == "path":
            pkg = args[2]
            paths = self.pm_paths.get(pkg, [])
            return "".join(f"package:{p}\n" for p in paths)
        if args[0] == "sha256sum":
            target = args[1].strip("'\"")
            if target in self.sha_overrides:
                return f"{self.sha_overrides[target]}  {target}\n"
            if target in self.files:
                h = hashlib.sha256(self.files[target]).hexdigest()
                return f"{h}  {target}\n"
            raise AdbError(f"sha256sum: {target}: No such file")
        if args[0] == "run-as":
            if self.run_as_error:
                raise AdbError(self.run_as_error)
            if args[2] == "cat":
                if "run-as" in self.maps_by_method:
                    val = self.maps_by_method["run-as"]
                    if val.startswith("ERR:"):
                        raise AdbError(val[4:])
                    return val
                raise AdbError("run-as: package not debuggable")
            if args[2] == "sha256sum":
                rel = args[3]
                key = f"/data/data/{args[1]}/{rel}"
                if key in self.sha_overrides:
                    return f"{self.sha_overrides[key]}  {rel}\n"
                if key in self.files:
                    return f"{hashlib.sha256(self.files[key]).hexdigest()}  {rel}\n"
                raise AdbError("missing file")
            # sh -c "mkdir -p files && cp <tmp> files/<name>"
            for remote_path, data in list(self.files.items()):
                if remote_path.startswith("/data/local/tmp/"):
                    self.files[f"/data/data/{args[1]}/files/{Path(remote_path).name.split('_', 3)[-1]}"] = data
            return ""
        if args[0] == "rm":
            for target in args[1:]:
                self.files.pop(target, None)
            return ""
        if args[0] == "pidof":
            return self.pidof_map.get(args[1], "")
        if args[0] == "cat" and args[1].startswith("/proc/"):
            val = self.maps_by_method.get("shell", "ERR:Permission denied")
            if val.startswith("ERR:"):
                raise AdbError(val[4:])
            return val
        if args[0] == "su":
            val = self.maps_by_method.get("su", "ERR:Permission denied")
            if val.startswith("ERR:"):
                raise AdbError(val[4:])
            return val
        return ""


class StagingUnitTests(unittest.TestCase):
    def test_check_elf_alignment_32_and_64(self):
        with tempfile.TemporaryDirectory() as tmp:
            p64_ok = Path(tmp) / "lib64_ok.so"
            p64_ok.write_bytes(make_elf(2, [16384, 65536]))
            r1 = check_elf_alignment(p64_ok)
            self.assertTrue(r1["aligned"])
            self.assertEqual(r1["elf_class"], 64)
            self.assertEqual(r1["min_pt_load_align"], 16384)

            p32_bad = Path(tmp) / "lib32_bad.so"
            p32_bad.write_bytes(make_elf(1, [16384, 4096], endian=">"))
            r2 = check_elf_alignment(p32_bad)
            self.assertFalse(r2["aligned"])
            self.assertEqual(r2["elf_class"], 32)
            self.assertEqual(r2["endian"], "big")
            self.assertEqual(r2["min_pt_load_align"], 4096)

            bad = Path(tmp) / "not_elf.so"
            bad.write_bytes(b"hello")
            with self.assertRaises(StagingError):
                check_elf_alignment(bad)

    def test_scan_archive_elf_alignment_and_zip_slip_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            good_apk = Path(tmp) / "good.apk"
            with zipfile.ZipFile(good_apk, "w") as zf:
                zf.writestr("lib/arm64-v8a/libdrv.so", make_elf(2, [16384]))
            res = scan_archive_elf_alignment(good_apk)
            self.assertTrue(res["aligned"])
            self.assertEqual(res["so_count"], 1)

            bad_apk = Path(tmp) / "unaligned.adpkg.zip"
            with zipfile.ZipFile(bad_apk, "w") as zf:
                zf.writestr("lib/arm64-v8a/libdrv.so", make_elf(2, [4096]))
            res_bad = scan_archive_elf_alignment(bad_apk)
            self.assertFalse(res_bad["aligned"])
            self.assertEqual(len(res_bad["unaligned"]), 1)

            for evil_name in ("../evil.so", "/etc/passwd", "lib\\evil.so"):
                evil_zip = Path(tmp) / "evil.zip"
                with zipfile.ZipFile(evil_zip, "w") as zf:
                    zf.writestr(evil_name, b"data")
                with self.assertRaises(StagingError) as ctx:
                    scan_archive_elf_alignment(evil_zip)
                self.assertIn("zip-slip", str(ctx.exception))

            # CPython ZipFile strips NULs at read/write time; verify _validate_zip_entry rejects NUL bytes directly
            nul_info = zipfile.ZipInfo("lib/a.so")
            nul_info.filename = "lib/a\x00.so"
            with self.assertRaises(StagingError) as ctx:
                _validate_zip_entry(nul_info)
            self.assertIn("zip-slip", str(ctx.exception))

            sym_zip = Path(tmp) / "symlink.zip"
            with zipfile.ZipFile(sym_zip, "w") as zf:
                info = zipfile.ZipInfo("lib/arm64-v8a/link.so")
                info.external_attr = (stat.S_IFLNK | 0o777) << 16
                zf.writestr(info, "/data/local/tmp/target")
            with self.assertRaises(StagingError) as ctx:
                scan_archive_elf_alignment(sym_zip)
            self.assertIn("symlink", str(ctx.exception))

    def test_verify_installed_apk(self):
        adb = FakeAdb()
        adb.pm_paths["com.example.app"] = ["/data/app/~~abc/base.apk"]
        expected = "a" * 64
        adb.sha_overrides["/data/app/~~abc/base.apk"] = expected

        res_ok = verify_installed_apk(adb, "com.example.app", expected_sha256=expected.upper())
        self.assertTrue(res_ok["ok"])
        self.assertEqual(res_ok["sha256"], expected)

        res_bad = verify_installed_apk(adb, "com.example.app", expected_sha256="b" * 64)
        self.assertFalse(res_bad["ok"])

        with self.assertRaises(StagingError):
            verify_installed_apk(adb, "com.missing.app")

    def test_stage_driver_download_run_as_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            so_ok = Path(tmp) / "libcustom.so"
            so_ok.write_bytes(make_elf(2, [16384]))

            so_bad = Path(tmp) / "libbad.so"
            so_bad.write_bytes(make_elf(2, [4096]))

            adb = FakeAdb()
            # Unaligned rejected before push
            with self.assertRaises(StagingError) as ctx:
                stage_driver(adb, so_bad, dest="download")
            self.assertEqual(ctx.exception.code, "ELF_ALIGNMENT_FAILED")
            self.assertEqual(adb.push_calls, [])

            # Download staging
            res_dl = stage_driver(adb, so_ok, dest="download")
            self.assertTrue(res_dl["ok"])
            self.assertEqual(res_dl["remote_path"], "/sdcard/Download/libcustom.so")
            self.assertTrue(res_dl["verified_sha256"])

            # run-as staging cleans /data/local/tmp/ in finally
            res_ra = stage_driver(adb, so_ok, dest="run-as", package="com.example.debug")
            self.assertTrue(res_ra["ok"])
            self.assertEqual(res_ra["remote_path"], "/data/data/com.example.debug/files/libcustom.so")
            self.assertFalse(any(k.startswith("/data/local/tmp/") for k in adb.files))

            # PACKAGE_NOT_DEBUGGABLE error + temp cleanup
            adb.run_as_error = "run-as: package not debuggable: com.example.release"
            with self.assertRaises(StagingError) as ctx2:
                stage_driver(adb, so_ok, dest="run-as", package="com.example.release")
            self.assertEqual(ctx2.exception.code, "PACKAGE_NOT_DEBUGGABLE")
            self.assertFalse(any(k.startswith("/data/local/tmp/") for k in adb.files))

            # EACCES error
            adb.run_as_error = "cp: /data/local/tmp/x: Permission denied (EACCES)"
            with self.assertRaises(StagingError) as ctx3:
                stage_driver(adb, so_ok, dest="run-as", package="com.example.debug")
            self.assertEqual(ctx3.exception.code, "EACCES")

    def test_check_maps_fallback_chain_and_warnings(self):
        adb = FakeAdb()
        adb.pidof_map["com.example.app"] = "4321"
        maps_clean = (
            "7f00000000-7f00010000 r-xp 00000000 fd:00 123 /data/data/com.example.app/files/libvulkan_custom.so\n"
            "7f00020000-7f00030000 r-xp 00000000 fd:00 124 /system/lib64/libc.so\n"
        )
        # run-as fails -> shell succeeds
        adb.maps_by_method["run-as"] = "ERR:run-as: package not debuggable"
        adb.maps_by_method["shell"] = maps_clean
        res_clean = check_maps(adb, "com.example.app", r"libvulkan_custom\.so")
        self.assertTrue(res_clean["ok"])
        self.assertTrue(res_clean["loaded"])
        self.assertFalse(res_clean["fallback_detected"])
        self.assertEqual(res_clean["access_method"], "shell")

        # Fallback libraries flagged
        adb.maps_by_method["shell"] = "ERR:Permission denied"
        adb.maps_by_method["su"] = (
            "7f00000000-7f00010000 r-xp 0 0 1 /vendor/lib64/hw/vulkan.adreno.so\n"
            "7f00020000-7f00030000 r-xp 0 0 2 /data/local/tmp/libvulkan_swiftshader.so\n"
            "7f00040000-7f00050000 r-xp 0 0 3 /system/lib64/libvulkan_pastel.so\n"
        )
        res_fb = check_maps(adb, "com.example.app", r"libvulkan_custom\.so")
        self.assertFalse(res_fb["ok"])
        self.assertFalse(res_fb["loaded"])
        self.assertTrue(res_fb["fallback_detected"])
        self.assertEqual(len(res_fb["fallback_libraries"]), 3)
        self.assertEqual(res_fb["access_method"], "su")

        # All denied -> MAPS_ACCESS_DENIED
        adb.maps_by_method["su"] = "ERR:Permission denied"
        with self.assertRaises(StagingError) as ctx:
            check_maps(adb, "com.example.app", "libvulkan")
        self.assertEqual(ctx.exception.code, "MAPS_ACCESS_DENIED")

    def test_staging_cli_registration(self):
        parser = argparse.ArgumentParser(prog="phonelab")
        sub = parser.add_subparsers(dest="command", required=True)
        dev = argparse.ArgumentParser(add_help=False)
        register_staging_cli(sub, dev)

        adb = FakeAdb()
        adb.pm_paths["com.example.app"] = ["/data/app/base.apk"]
        sha = "c" * 64
        adb.sha_overrides["/data/app/base.apk"] = sha

        buf = io.StringIO()
        with redirect_stdout(buf):
            args = parser.parse_args(["verify-apk", "com.example.app", "--expected-sha256", sha, "--json"])
            rc = handle_staging_cli(args, adb)
        self.assertEqual(rc, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])


class FileCommandTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.local = self.root / "driver.so"
        self.data = make_elf(2, [16384])
        self.local.write_bytes(self.data)
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.remote = "/sdcard/Download/driver.so"
        self.adb = FakeAdb()
        self.adb.tag = "test-device"
        self.enterContext(patch("phonelab.__main__._resolve_adb", return_value=self.adb))

    def cli(self, *args, status=0):
        out = io.StringIO()
        with redirect_stdout(out):
            rc = main([*args, "--lock-dir", str(self.root / "locks"), "--json"])
        self.assertEqual(rc, status, out.getvalue())
        self.assertNotIn(self.adb.serial, out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(result["ok"], rc == 0)
        return result

    def test_pin_fails_before_push_for_invalid_mismatched_or_disabled_verification(self):
        cmd = ("stage-driver", str(self.local), "--expected-sha256")
        for invalid in ("", "b" * 63, "a" * 65, "x" * 64, " " + self.sha):
            self.assertEqual(self.cli(*cmd, invalid, status=1)["code"], "INVALID_SHA256")
        self.assertEqual(self.cli(*cmd, "b" * 64, status=1)["code"], "SHA256_MISMATCH")
        self.cli(*cmd, self.sha, "--no-verify-sha256", status=1)
        self.assertEqual(self.adb.push_calls, [])

    def test_pin_aliases_verify_final_download_and_run_as_targets(self):
        for dest, flag in (("download", "--expected-sha256"), ("run-as", "--verified-sha256")):
            cmd = ("stage-driver", str(self.local), "--dest", dest, "--package", "com.example.app", flag, self.sha.upper())
            result = self.cli(*cmd)
            self.assertTrue(result["verified_sha256"])
            self.assertEqual(result["expected_sha256"], self.sha)
            self.assertEqual(result["remote_sha256"], self.sha)
            self.adb.sha_overrides[result["remote_path"]] = "d" * 64
            self.assertEqual(self.cli(*cmd, status=1)["code"], "SHA256_MISMATCH")
            self.assertFalse(any(path.startswith("/data/local/tmp/") for path in self.adb.files))

    def test_pinned_push_does_not_reopen_replaced_source(self):
        def push(local, remote):
            self.local.write_bytes(b"replacement")
            self.adb.files[remote] = Path(local).read_bytes()

        self.adb.push = push
        stage_driver(self.adb, self.local, expected_sha256=self.sha)
        self.assertEqual(self.adb.files[self.remote], self.data)

    def test_pull_reports_binary_digest_and_preserves_existing_copy_on_failure(self):
        dest = self.root / "copy"
        remote = "/sdcard/Download/test file.zip"

        def transfer(argv, timeout):
            self.assertEqual(argv[:-1], self.adb._prefix() + ["pull", remote])
            Path(argv[-1]).write_bytes(self.data)
            return subprocess.CompletedProcess(argv, 0)

        with patch.object(self.adb, "_run", side_effect=transfer):
            result = self.cli("pull", remote, str(dest))
        self.assertIn(("test", "-f", f"'{remote}'"), self.adb.calls)
        self.assertEqual(result["bytes"], len(self.data))
        self.assertEqual(result["sha256"], self.sha)
        self.assertEqual(dest.read_bytes(), self.data)
        for rc in (0, 1):  # Even a zero exit without a fresh file must fail.
            with patch.object(self.adb, "_run", return_value=subprocess.CompletedProcess([], rc)):
                self.cli("pull", remote, str(dest), status=1)
            self.assertEqual(dest.read_bytes(), self.data)
        with patch.object(self.adb, "_run") as run:
            self.cli("pull", "relative/file", str(dest), status=1)
            run.assert_not_called()

    def test_rm_staged_rejects_unsafe_paths_before_shell(self):
        for path in ("/data/local/tmp/a", "/sdcard/Downloads/a", "/sdcard/Download/../a",
                     "/sdcard/Download/", "/sdcard/Download//a", "/sdcard/Download/.",
                     "./driver.so", self.remote + "/a", self.remote + "..zip", self.remote + "\n",
                     self.remote + "*", self.remote + "?", self.remote + "[1]", self.remote + ";id"):
            with self.subTest(path=path), self.assertRaises(StagingError):
                rm_staged(self.adb, path)
        with self.assertRaises(StagingError):
            rm_staged(self.adb, self.remote, expected_sha256="")
        self.assertEqual(self.adb.calls, [])

    def test_rm_staged_only_removes_after_successful_checks(self):
        cmd = ("rm-staged", self.remote, "--expected-sha256")
        self.adb.files[self.remote] = self.data
        self.assertEqual(self.cli(*cmd, "f" * 64, status=1)["code"], "SHA256_MISMATCH")
        self.adb.sha_overrides[self.remote] = "invalid " + self.sha
        self.cli(*cmd, self.sha, status=1)
        self.assertNotIn("rm", [args[0] for args in self.adb.calls])
        self.adb.sha_overrides.clear()
        self.assertEqual(self.cli(*cmd, self.sha.upper())["sha256"], self.sha)
        self.assertEqual(self.adb.calls[-2:], [("sha256sum", self.remote), ("rm", self.remote)])
        self.assertNotIn(self.remote, self.adb.files)
        self.adb.files[self.remote] = self.data
        self.cli("rm-staged", self.remote)
        self.assertEqual(self.adb.calls[-1], ("rm", self.remote))
        with patch.object(self.adb, "shell", side_effect=AdbError("not a regular file")) as shell:
            with self.assertRaises(AdbError):
                rm_staged(self.adb, self.remote)
            self.assertEqual(shell.call_count, 1)
            self.assertIn("-L", shell.call_args.args)


if __name__ == "__main__":
    unittest.main()
