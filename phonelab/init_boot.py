"""Offline v4 init_boot overlay builder. Never flash, sign or invoke host tools."""
from __future__ import annotations

import base64
import gzip
import hashlib
import struct
from pathlib import Path

_PAGE = 4096
_HEADER_SIZE = 1584
_LZ4_LEGACY = b"\x02\x21\x4c\x18"
_LZ4_FRAME = b"\x04\x22\x4d\x18"

# Requires an overlay.d consumer that substitutes MAGISKTMP and loads this
# action before adbd starts. init's exec is synchronous (unlike exec_background).
_RC = b"""on post-fs-data
    exec -- /system/bin/sh ${MAGISKTMP}/phonelab_seed_adb.sh ${MAGISKTMP}/phonelab_adb_keys
"""
_SCRIPT = b"""#!/system/bin/sh
set -eu
umask 077
mkdir -p /data/misc/adb
chown system:shell /data/misc/adb
chmod 02750 /data/misc/adb
tmp=$(mktemp /data/misc/adb/.phonelab.XXXXXX)
trap 'rm -f "$tmp"' EXIT
cat "$1" > "$tmp"
chown system:shell "$tmp"
chmod 0640 "$tmp"
mv -f "$tmp" /data/misc/adb/adb_keys
/system/bin/restorecon -RF /data/misc/adb
/system/bin/setprop persist.sys.usb.config mtp,adb
"""


def _public_keys(paths: list[Path]) -> tuple[bytes, list[str]]:
    # Key identity excludes host comments. Never copy comments or unparsed text.
    keys = {}
    for path in paths:
        lines = path.read_bytes().splitlines()
        if any(b"PRIVATE KEY" in line.upper() for line in lines):
            raise ValueError("private keys are forbidden; supply ADB public keys only")
        if not any(line.strip() for line in lines):
            raise ValueError("empty ADB public key file")
        for line in lines:
            fields = line.split()
            if not fields:
                continue
            tagged = fields[0] == b"ssh-ed25519"
            try:
                blob = base64.b64decode(fields[int(tagged)], validate=True)
            except (IndexError, ValueError):
                raise ValueError("invalid ADB public key encoding") from None
            # Android RSA public key: word count, n0inv, modulus, rr, exponent.
            rsa = (len(blob) == 524 and blob[:4] == struct.pack("<I", 64)
                   and int.from_bytes(blob[-4:], "little") in (3, 65537))
            ed = len(blob) == 51 and blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20")
            if not (ed or (rsa and not tagged)):
                raise ValueError("expected an Android RSA or Ed25519 public key")
            keys[blob] = (b"ssh-ed25519 " if ed else b"") + base64.b64encode(blob) + b"\n"
    if not keys:
        raise ValueError("at least one --adb-pubkey is required")
    return b"".join(keys.values()), [hashlib.sha256(key).hexdigest() for key in keys]


def _align(size: int, multiple: int) -> int:
    return (size + multiple - 1) // multiple * multiple


def _overlay(keys: bytes) -> bytes:
    entries = (
        ("overlay.d", 0o40750, b""),
        ("overlay.d/sbin", 0o40750, b""),
        ("overlay.d/init.phonelab_adb.rc", 0o100644, _RC),
        ("overlay.d/sbin/phonelab_seed_adb.sh", 0o100750, _SCRIPT),
        ("overlay.d/sbin/phonelab_adb_keys", 0o100640, keys),
        ("TRAILER!!!", 0, b""),
    )
    archive = bytearray()
    for ino, (name, mode, data) in enumerate(entries, 1):
        filename = name.encode("ascii") + b"\0"
        fields = (ino, mode, 0, 0, 1, 0, len(data), 0, 0, 0, 0, len(filename), 0)
        archive.extend(b"070701" + b"".join(b"%08x" % field for field in fields))
        for part in (filename, data):
            archive.extend(part)
            archive.extend(bytes(-len(archive) % 4))
    return bytes(archive)


def _codec(ramdisk: bytes) -> str:
    if ramdisk.startswith(b"\x1f\x8b\x08"):
        return "gzip"
    if ramdisk.startswith(_LZ4_LEGACY):
        return "lz4-legacy"
    if ramdisk.startswith(_LZ4_FRAME):
        return "lz4-frame"
    raise ValueError("unsupported ramdisk codec; expected gzip or LZ4")


def _append_archive(ramdisk: bytes, codec: str, archive: bytes) -> bytes:
    # Linux initramfs accepts successive newc archives. Never recompress the
    # original bytes. LZ4 has a stored-block representation in both variants.
    if codec == "gzip":
        return ramdisk + gzip.compress(archive, mtime=0)
    if codec == "lz4-frame":
        # Independent 64 KiB blocks, no content size/checksums; fixed descriptor HC.
        frame = bytearray(_LZ4_FRAME + b"\x60\x40\x82")
        for start in range(0, len(archive), 65536):
            block = archive[start:start + 65536]
            frame.extend(struct.pack("<I", 0x80000000 | len(block)) + block)
        return ramdisk + frame + bytes(4)
    # Legacy frames end at EOF. Reject trailers rather than appending a block
    # behind a size footer or end marker where a decompressor would miss it.
    pos = 4
    while pos + 4 <= len(ramdisk):
        size, = struct.unpack_from("<I", ramdisk, pos)
        if not size:
            raise ValueError("unsupported LZ4 legacy end marker")
        pos += 4 + size
    if pos != len(ramdisk) or pos == 4 or len(archive) > 8 * 1024 * 1024:
        raise ValueError("invalid or unsupported LZ4 legacy block layout")
    # One literal-only sequence: high nibble 15, then the extended length.
    count, remainder = divmod(len(archive) - 15, 255)
    block = b"\xf0" + b"\xff" * count + bytes([remainder]) + archive
    return ramdisk + struct.pack("<I", len(block)) + block


def patch_init_boot(source: Path, output: Path | None, pubkeys: list[Path], *,
                    inspect: bool = False, dry_run: bool = False) -> dict:
    image = source.read_bytes()
    if len(image) < _PAGE or not image.startswith(b"ANDROID!"):
        raise ValueError("invalid Android boot image header")
    kernel_size, size, _, header_size = struct.unpack_from("<4I", image, 8)
    version, = struct.unpack_from("<I", image, 40)
    if version != 4 or header_size != _HEADER_SIZE:
        raise ValueError("expected Android boot header version 4 (1584 bytes)")
    start = _PAGE + _align(kernel_size, _PAGE)
    end = start + _align(size, _PAGE)
    signature_size, = struct.unpack_from("<I", image, 1580)
    if not size or end + signature_size > len(image):
        raise ValueError("empty or truncated v4 ramdisk or signature")
    ramdisk = image[start:start + size]
    codec = _codec(ramdisk)
    receipt = {"header_version": version, "codec": codec, "input_sha256": hashlib.sha256(image).hexdigest(),
               "ramdisk_size": size, "signature_size": signature_size}
    if inspect:
        return receipt
    if signature_size or any(image[start + size:]):
        raise ValueError("signed image or nonzero trailer; supply an unsigned image and sign separately")
    if not dry_run and output is None:
        raise ValueError("--output is required to write a patched image")
    keys, fingerprints = _public_keys(pubkeys)
    patched = _append_archive(ramdisk, codec, _overlay(keys))
    result = bytearray(image[:start])
    struct.pack_into("<I", result, 12, len(patched))
    result.extend(patched)
    result.extend(bytes(-len(result) % _PAGE))
    if len(image) > end:
        if len(result) > len(image):
            raise ValueError("overlay exceeds padded input partition size")
        result.extend(bytes(len(image) - len(result)))
    if not dry_run:
        with output.open("xb") as stream:
            stream.write(result)
    return {**receipt, "output_sha256": hashlib.sha256(result).hexdigest(),
            "patched_ramdisk_size": len(patched), "key_count": len(fingerprints),
            "key_fingerprints_sha256": fingerprints}
