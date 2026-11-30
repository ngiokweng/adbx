"""Provide the Traditional Chinese adbx command line interface."""

from __future__ import annotations

import argparse
import sys
import time

from .adb import AdbClient, AdbError, hash_label
from .install import install
from .push import DirectoryPushResult, push
from .transfer import DirectoryPullResult, pull


def _size(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.2f} {unit}"
        amount /= 1024
    raise AssertionError("unreachable")


class _Progress:
    def __init__(self) -> None:
        self.started = time.monotonic()
        self.last_update = 0.0
        self.active = False

    def stage(self, message: str) -> None:
        """Print a phase message and restart the transfer speed timer."""
        self.finish()
        print(message, file=sys.stderr, flush=True)
        self.started = time.monotonic()

    def update(self, copied: int, total: int) -> None:
        """Display byte counts, completion percentage, and average speed."""
        now = time.monotonic()
        if copied != total and now - self.last_update < 0.25:
            return
        self.last_update = now
        speed = copied / max(now - self.started, 0.001)
        amount = (f"{copied / total * 100:6.2f}%  {_size(copied)} / {_size(total)}"
                  if total else f"已傳輸 {_size(copied)}")
        print(
            f"\r{amount}  {_size(int(speed))}/s",
            end="",
            file=sys.stderr,
            flush=True,
        )
        self.active = True

    def finish(self) -> None:
        """Terminate an active progress line before subsequent messages."""
        if self.active:
            print(file=sys.stderr, flush=True)
            self.active = False


def main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and return 0 on success, 1 on failure, or 130 on cancel."""
    parser = argparse.ArgumentParser(
        prog="adbx",
        description="透過 ADB 安裝 APK，或以 su root 拉取、推送 Android 檔案與資料夾。",
    )
    parser.add_argument("--adb", default="adb", help="adb 執行檔路徑（預設：PATH 中的 adb）")
    parser.add_argument("-s", "--serial", help="裝置序號；多台裝置時請指定")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("devices", help="列出 ADB 裝置")
    install_parser = commands.add_parser("install", help="安裝本機 .apk 或 .xapk 套件")
    install_parser.add_argument("package", help="本機 .apk 或 .xapk 檔案")
    install_parser.add_argument("-r", "--replace", action="store_true", help="更新已安裝的應用程式並保留資料")
    pull_parser = commands.add_parser("pull", help="拉取檔案或整個資料夾（保留手機來源）")
    pull_parser.add_argument("remote", help="手機上的檔案或資料夾絕對路徑")
    pull_parser.add_argument("local", nargs="?", help="本機目的路徑（已存在目錄下保留來源名稱；預設：目前目錄）")
    pull_parser.add_argument("--overwrite", action="store_true", help="驗證成功後覆寫；目錄則整批驗證後合併內容")
    pull_parser.add_argument(
        "--jobs", type=int, choices=range(1, 9), default=4, metavar="1-8",
        help="單檔傳輸與 CRC-32 校驗的平行區段數（預設：4；目錄使用一條打包串流）",
    )
    pull_parser.add_argument(
        "--compression", choices=("auto", "gzip", "none"), default="auto",
        help="串流壓縮（預設：auto；單檔取樣決定，目錄有 gzip 即壓縮）",
    )
    push_parser = commands.add_parser("push", help="推送檔案或整個資料夾至任意手機目錄（透過 su root）")
    push_parser.add_argument("local", help="本機來源檔案或資料夾")
    push_parser.add_argument("remote", help="手機目的絕對路徑（目錄內保留來源名稱；結尾 / 可建立目錄）")
    push_parser.add_argument("--overwrite", action="store_true", help="驗證成功後覆寫；目錄則整批驗證後合併內容")
    args = parser.parse_args(argv)
    client = AdbClient(
        args.adb, args.serial,
        jobs=getattr(args, "jobs", 4), compression=getattr(args, "compression", "auto"),
    )
    progress = _Progress()
    try:
        if args.command == "devices":
            print(client.devices(), end="")
        elif args.command == "install":
            print(install(client, args.package, replace=args.replace, stage=progress.stage))
        else:
            transfer = push if args.command == "push" else pull
            source, destination = ((args.local, args.remote) if args.command == "push"
                                   else (args.remote, args.local))
            result = transfer(
                client,
                source,
                destination,
                overwrite=args.overwrite,
                progress=progress.update,
                stage=progress.stage,
            )
            progress.finish()
            if isinstance(result, (DirectoryPullResult, DirectoryPushResult)):
                verified = "目錄內所有檔案" if isinstance(result, DirectoryPushResult) else "目錄打包串流"
                print(f"完成：{result.destination}\n檔案數：{result.file_count}\n"
                      f"總大小：{result.size} bytes\n"
                      f"{verified}已通過 {hash_label(result.algorithm)} 驗證。")
            else:
                print(f"完成：{result.destination}\n大小：{result.size} bytes\n"
                      f"{hash_label(result.algorithm)}：{result.digest}")
        return 0
    except KeyboardInterrupt:
        progress.finish()
        message = ("已取消安裝，本機暫存檔已清除；請確認手機上的安裝狀態。"
                   if args.command == "install" else "已取消傳輸，暫存檔已清除。")
        print(message, file=sys.stderr)
        return 130
    except (AdbError, OSError) as error:
        progress.finish()
        print(f"錯誤：{error}", file=sys.stderr)
        return 1
