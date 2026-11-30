"""Install local APKs and XAPK bundles, including split APKs and OBB data."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
import shutil
import stat
import tempfile
from typing import Callable
from zipfile import BadZipFile, ZipFile, ZipInfo
import zlib

from .adb import AdbClient, AdbError


def _archive_parts(member: ZipInfo) -> tuple[str, ...]:
    name = member.orig_filename.replace("\\", "/")
    parts = tuple(name.rstrip("/").split("/"))
    if name.startswith("/") or any(part in ("", ".", "..") for part in parts) or "\0" in name:
        raise AdbError(f"XAPK 含有不安全的檔案路徑：{member.orig_filename!r}")
    kind = stat.S_IFMT(member.external_attr >> 16)
    if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
        raise AdbError(f"XAPK 含有符號連結或特殊檔案：{name!r}")
    return parts


def _copy_member(archive: ZipFile, member: ZipInfo, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(member) as source, destination.open("wb") as target:
        shutil.copyfileobj(source, target, length=1024 * 1024)


def _stage_xapk(source: Path, staging: Path) -> tuple[list[str], list[tuple[str, str]]]:
    apks: list[str] = []
    obbs: list[tuple[str, str]] = []
    seen: set[str] = set()
    try:
        with ZipFile(source) as archive:
            for member in archive.infolist():
                parts = _archive_parts(member)
                if member.is_dir():
                    continue
                key = "/".join(parts).casefold()
                if key in seen:
                    raise AdbError(f"XAPK 含有重複的檔案路徑：{member.filename!r}")
                seen.add(key)
                # Controlled local names avoid host path rules (especially on
                # Windows); archive paths only determine validated OBB targets.
                if len(parts) >= 4 and key.startswith("android/obb/"):
                    local = staging / f"obb-{len(obbs):04d}.obb"
                    remote = str(PurePosixPath("/sdcard/Android/obb", *parts[2:]))
                    _copy_member(archive, member, local)
                    obbs.append((str(local), remote))
                elif parts[-1].lower().endswith(".apk"):
                    local = staging / f"package-{len(apks):04d}.apk"
                    _copy_member(archive, member, local)
                    apks.append(str(local))
    except AdbError:
        raise
    except (BadZipFile, RuntimeError, EOFError, zlib.error) as error:
        raise AdbError(f"無法讀取 XAPK 內容：{error}") from error
    if not apks:
        raise AdbError("XAPK 中找不到 APK 檔案。")
    return apks, obbs


def install(
    client: AdbClient,
    source: str | Path,
    *,
    replace: bool = False,
    stage: Callable[[str], None] | None = None,
) -> str:
    """Install source APK/XAPK using client; optionally replace and report stages.

    Return ADB's installation output after any OBB copies succeed. APKs and OBBs
    are staged and checked before the device changes; temporary files are removed
    on success, failure and cancellation.
    """
    package = Path(source).resolve()
    if not package.is_file():
        raise FileNotFoundError(f"找不到安裝檔：{package}")
    extension = package.suffix.lower()
    if extension not in (".apk", ".xapk"):
        raise AdbError("僅支援 .apk 與 .xapk 安裝檔。")
    if extension == ".apk":
        if stage:
            stage("正在安裝 APK…")
        return client.install_apks([str(package)], replace=replace) or "安裝成功。"

    with tempfile.TemporaryDirectory(prefix="adbx-install-") as temporary:
        if stage:
            stage("正在解壓並檢查 XAPK…")
        apks, obbs = _stage_xapk(package, Path(temporary))
        if stage:
            stage(f"正在安裝 {len(apks)} 個 APK…")
        output = client.install_apks(apks, replace=replace)
        for local, remote in obbs:
            if stage:
                stage(f"正在複製擴充資料：{remote}")
            try:
                client.make_directory(str(PurePosixPath(remote).parent))
                client.push_file(local, remote)
            except (AdbError, OSError) as error:
                raise AdbError(f"APK 已安裝，但擴充資料複製失敗：{error}") from error
        return output or "安裝成功。"
