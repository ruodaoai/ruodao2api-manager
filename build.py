"""Build the Ruodao2API backend and Windows desktop executables."""

import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
VENV = BASE / ".build" / "venv"
VENV_PY = VENV / "Scripts" / "python.exe"
ELECTRON = BASE / "electron"
DIST = BASE / "dist"
DIST_ELECTRON = BASE / "dist-electron"
BACKEND_DIR = DIST / "Ruodao2API-backend"
BACKEND = BACKEND_DIR / "Ruodao2API-backend.exe"
PAYLOAD_DIR = ELECTRON / "backend-payload"
PAYLOAD_GZ = PAYLOAD_DIR / "backend-payload.zip.gz"
ARTIFACTS = []


def log(message):
    print(message, flush=True)


def run(args, cwd=None, env=None):
    log("> " + subprocess.list2cmdline([str(item) for item in args]))
    subprocess.run([str(item) for item in args], cwd=str(cwd or BASE),
                   check=True, env=env)


def prepare_python():
    if not VENV_PY.exists():
        log("创建独立打包环境...")
        run([sys.executable, "-m", "venv", str(VENV)])
        run([VENV_PY, "-m", "pip", "install", "--upgrade", "pip"])
    probe = subprocess.run(
        [str(VENV_PY), "-c", "import PyInstaller"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if probe.returncode != 0:
        run([VENV_PY, "-m", "pip", "install", "pyinstaller"])
    return VENV_PY


def ensure_backend_unlocked():
    if not BACKEND.exists():
        return
    # onedir 模式下真正被占用的是 _internal 里的 DLL，逐个尝试打开。
    locked = []
    for item in [BACKEND] + sorted(BACKEND_DIR.rglob("*.dll")):
        try:
            with open(str(item), "r+b"):
                pass
        except OSError:
            locked.append(item.name)
    if not locked:
        return
    log("")
    log("后端文件正被占用，无法覆盖：%s" % "、".join(locked[:5]))
    log("正在运行的 Ruodao2API 进程：")
    result = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq Ruodao2API-backend.exe", "/FO", "LIST"],
        capture_output=True)
    try:
        log(result.stdout.decode("mbcs", errors="replace"))
    except LookupError:
        log(result.stdout.decode("utf-8", errors="replace"))
    log("请先退出 Ruodao2API 桌面端后重试。")
    raise SystemExit(1)


def build_backend():
    python = prepare_python()
    ensure_backend_unlocked()
    log("构建后端 dist\\Ruodao2API-backend\\（onedir）...")
    # onefile 每次启动都要解压 python312.dll 到系统临时目录，安全软件扫描
    # 或重复启动都会造成「另一个程序正在使用此文件」。onedir 直接携带
    # 依赖目录启动，不再解压，从根上避开这类问题。
    run([
        python, "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir",
        "--windowed", "--name", "Ruodao2API-backend", "--icon", "app.ico",
        "--hidden-import", "ruodao.gui",
        "--add-data", "static;static",
        "--add-data", r"ruodao\qoder\baseprompt.json;ruodao\qoder",
        "--add-data", r"ruodao\qoder\catalog_cn.json;ruodao\qoder",
        "--add-data", r"ruodao\qoder\catalog_intl.json;ruodao\qoder",
        "app.py",
    ])


def build_payload():
    """把后端压缩一份塞进 app.asar，作为运行时自愈用的副本。

    便携版整个应用会被解压到系统临时目录，安全软件清理、系统清理或重复
    启动都可能删掉里面的后端 exe；有这份副本，界面启动时会自己把它释放
    到用户数据目录，不会直接报“内置后端文件不存在”。
    """
    if not BACKEND.exists():
        raise SystemExit("未找到后端程序：%s" % BACKEND)
    PAYLOAD_DIR.mkdir(parents=True, exist_ok=True)
    log("生成自愈副本 electron\\backend-payload\\...")
    # onedir 的 exe 依赖旁边的 _internal，所以要把整个目录打进压缩包。
    import io
    import zipfile
    buffer = io.BytesIO()
    files = [p for p in BACKEND_DIR.rglob("*") if p.is_file()]
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for item in files:
            zf.write(str(item), str(item.relative_to(BACKEND_DIR)).replace("\\", "/"))
    raw = buffer.getvalue()
    with gzip.GzipFile(filename="", mode="wb", fileobj=open(str(PAYLOAD_GZ), "wb"),
                       compresslevel=6, mtime=0) as handle:
        handle.write(raw)
    log("自愈副本 %d 个文件 %.1f MB -> %.1f MB" % (
        len(files), len(raw) / 1048576.0,
        PAYLOAD_GZ.stat().st_size / 1048576.0))


def verify_desktop(out):
    """确认打出来的桌面端里确实带着后端 exe。"""
    unpacked = out / "win-unpacked"
    packaged = unpacked / "resources" / "backend" / BACKEND.name
    if not unpacked.exists():
        log("跳过产物校验：未找到 %s" % unpacked)
        return
    internal = unpacked / "resources" / "backend" / "_internal"
    if not packaged.exists() or not internal.is_dir():
        raise SystemExit(
            "产物校验失败：%s 里没有完整的后端目录（exe + _internal）。"
            "请检查 electron/package.json 的 extraResources。" % packaged)
    if packaged.stat().st_size != BACKEND.stat().st_size:
        raise SystemExit(
            "产物校验失败：内置后端大小不一致（%s vs %s）。"
            % (packaged.stat().st_size, BACKEND.stat().st_size))
    dlls = list(internal.glob("*.dll"))
    if not dlls:
        raise SystemExit("产物校验失败：%s 里没有运行时 DLL。" % internal)
    log("产物校验通过：%s（%.1f MB）+ %d 个运行时文件" % (
        packaged, packaged.stat().st_size / 1048576.0, len(list(internal.rglob("*")))))


def ensure_node():
    if not shutil.which("node"):
        raise SystemExit("未找到 Node.js，请安装 Node.js 18 或更高版本后重试。")
    electron_exe = ELECTRON / "node_modules" / "electron" / "dist" / "electron.exe"
    if not electron_exe.exists():
        if not shutil.which("npm"):
            raise SystemExit("未找到 npm，请重新安装 Node.js 后重试。")
        log("安装 Electron 构建依赖，首次可能需要几分钟...")
        subprocess.run("npm install", cwd=str(ELECTRON), shell=True, check=True)


def build_desktop(target):
    ensure_node()
    out = Path(tempfile.gettempdir()) / ("ruodao2api-desktop-" + target)
    if out.exists():
        shutil.rmtree(out, ignore_errors=True)
    if out.exists():
        # 上次构建残留文件被安全软件占用时，换一个全新目录继续
        out = out.with_name(out.name + "-" + str(int(time.time())))
    log("打包桌面端（%s）..." % ("便携版" if target == "portable" else "安装包"))
    env = None
    if target == "installer":
        # 360 等安全软件会独占扫描新写入的 exe，NSIS 紧随其后的
        # 归档与卸载器嵌入会失败；留出扫描窗口（见 build-retry.js）。
        env = dict(os.environ)
        env.setdefault("RUDAO_SCAN_DELAY_MS", "15000")
    run([
        "node", "-r", "./build-retry.js", "./node_modules/electron-builder/cli.js",
        "--win", "portable" if target == "portable" else "nsis",
        "--config.directories.output=" + str(out),
    ], cwd=ELECTRON, env=env)
    verify_desktop(out)
    DIST_ELECTRON.mkdir(parents=True, exist_ok=True)
    if target == "portable":
        source = out / "Ruodao2API.exe"
        if not source.exists():
            raise SystemExit("未找到便携版产物：%s" % source)
        destination = DIST_ELECTRON / "Ruodao2API.exe"
    else:
        matches = sorted(out.glob("Ruodao2API-Setup-*.exe"))
        if not matches:
            raise SystemExit("未找到安装包产物：%s" % out)
        source = matches[-1]
        destination = DIST_ELECTRON / source.name
    try:
        shutil.copy2(str(source), str(destination))
    except OSError:
        # 用户正在运行桌面端时，原来的 Ruodao2API.exe 会被独占；
        # 换个带版本号的文件名继续交付，不要因为文件锁丢掉整个构建结果。
        try:
            version = json.loads(
                (ELECTRON / "package.json").read_text(encoding="utf-8"))["version"]
        except Exception:
            version = str(int(time.time()))
        fallback = DIST_ELECTRON / ("Ruodao2API-%s.exe" % version)
        log("默认文件名被占用，改为：%s" % fallback)
        shutil.copy2(str(source), str(fallback))
        destination = fallback
    if destination not in ARTIFACTS:
        ARTIFACTS.append(destination)
    log("已生成：%s" % destination)


def cleanup_legacy():
    for path in [DIST / "Ruodao2API.exe", BASE / "Ruodao2API.spec"]:
        try:
            if path.exists():
                path.unlink()
                log("已清理旧文件：%s" % path)
        except OSError:
            pass
    for path in DIST_ELECTRON.glob("Ruodao2API-Desktop-*.exe"):
        try:
            if path.exists():
                path.unlink()
                log("已清理旧文件：%s" % path)
        except OSError:
            pass


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(
        description="构建 Ruodao2API 后端与 Windows 桌面端 EXE")
    parser.add_argument(
        "target", nargs="?", default="all",
        choices=("portable", "installer", "all"),
        help="portable=便携版 EXE，installer=安装包，all=两者都构建（默认）")
    args = parser.parse_args()
    try:
        build_backend()
        build_payload()
        if args.target in ("portable", "all"):
            build_desktop("portable")
        if args.target in ("installer", "all"):
            build_desktop("installer")
        cleanup_legacy()
    except subprocess.CalledProcessError as exc:
        log("")
        log("构建失败：命令退出码 %s" % exc.returncode)
        return 1
    except KeyboardInterrupt:
        return 130
    log("")
    log("构建完成：")
    produced = [BACKEND_DIR] + ARTIFACTS
    for path in produced:
        if path.exists():
            log("  %s（%.1f MB）" % (path, path.stat().st_size / 1048576.0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
