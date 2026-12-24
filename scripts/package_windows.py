"""使用目标 Windows 架构的 Python 3.13 生成离线 Web 服务包。"""

import argparse
import hashlib
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


def package(output: Path, wheelhouse: Path | None = None) -> None:
    """只收集运行源码、迁移、锁定依赖及构建产物，不打包工作数据库。"""
    if sys.platform != "win32" or sys.version_info[:2] != (3, 13):
        raise SystemExit("请在目标 Windows 架构上用 Python 3.13 打包")
    if output.exists() or output.suffix.lower() != ".zip" or not output.parent.is_dir():
        raise SystemExit("请在已存在的目录中指定新的 ZIP 输出路径")
    sources: list[str] = []
    if wheelhouse is not None:
        wheelhouse = wheelhouse.resolve()
        if not wheelhouse.is_dir() or wheelhouse.drive.startswith("\\\\"):
            raise SystemExit("请指定本地 wheel 目录")
        # 离线构建禁止回退到索引或缓存，锁文件决定打包的依赖集合。
        sources = ["--no-index", "--no-cache-dir", "--find-links", str(wheelhouse)]
    dist = ROOT / "frontend/dist"
    if not (dist / "index.html").is_file() or output.resolve().is_relative_to(dist.resolve()):
        raise SystemExit("请先构建前端，输出路径须位于 dist 之外")
    with TemporaryDirectory() as folder:
        stage = Path(folder)
        requirements = stage / "requirements.txt"
        subprocess.run(
            [
                "uv",
                "export",
                "--frozen",
                "--offline",
                "--no-dev",
                "--no-emit-project",
                "--no-header",
                "--output-file",
                str(requirements),
            ],
            cwd=BACKEND,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "--isolated",
                "download",
                "--disable-pip-version-check",
                "--require-hashes",
                "--only-binary=:all:",
                *sources,
                "-r",
                str(requirements),
                "-d",
                str(stage / "wheels"),
            ],
            check=True,
        )
        files = {"backend/alembic.ini": BACKEND / "alembic.ini", "requirements.txt": requirements}
        for group, pattern in (
            (BACKEND / "app", "*.py"),
            (BACKEND / "migrations", "*.py"),
            (BACKEND / "migrations", "*.sql"),
            (dist, "*"),
        ):
            for file in group.rglob(pattern):
                if (
                    file.is_file()
                    and not file.name.startswith(".")
                    and file.suffix.lower()
                    not in {".map", ".db", ".sqlite", ".sqlite3", ".pem", ".key", ".env"}
                ):
                    if not file.resolve().is_relative_to(group.resolve()):
                        raise SystemExit("部署资源不能指向目录之外")
                    files[file.relative_to(ROOT).as_posix()] = file
        for script in ("start.ps1", "install.ps1", "environment.example.ps1"):
            files[script] = ROOT / "deploy/windows" / script
        for wheel in (stage / "wheels").glob("*.whl"):
            files[f"wheels/{wheel.name}"] = wheel
        # Windows rename 同卷发布完整产物，目标已存在时会失败。
        with TemporaryDirectory(dir=output.parent, prefix=".anydoor-package-") as folder:
            pending = Path(folder) / output.name
            with ZipFile(pending, "x", ZIP_DEFLATED) as archive:
                for name, source in sorted(files.items()):
                    archive.write(source, name)
            with pending.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            try:
                pending.rename(output)
            except FileExistsError:
                raise SystemExit("打包期间输出已存在，请另选 ZIP 路径") from None
    sys.stdout.write(digest + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--wheelhouse", type=Path, help="仅从此本地目录选取锁定的 Windows wheel")
    args = parser.parse_args()
    package(args.output, args.wheelhouse)
