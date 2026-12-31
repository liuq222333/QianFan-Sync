"""本地启动已安装的后端和 Vite。启动前自动关闭占用端口的旧进程，确保加载最新代码。"""
import argparse
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import time
from urllib.request import ProxyHandler, build_opener
import webbrowser


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data"
API_PORT = 5409
WEB_PORT = 5173
HTTP = build_opener(ProxyHandler({}))


def listening(port):
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=0.4):
                return True
        except OSError:
            continue
    return False


def check(url, frontend=False):
    with HTTP.open(url + "/api/health", timeout=2) as response:
        health = json.load(response)
    if not isinstance(health, dict) or not health.get("base_dir"):
        raise RuntimeError(f"{url} 不是千帆后端")
    if Path(health["base_dir"]).resolve() != DATA.resolve():
        raise RuntimeError(f"{url} 正在使用其他数据目录，已保留原进程")
    if not health.get("db_ok"):
        raise RuntimeError(f"数据库检查失败，{health.get('db_error', '请检查后端日志')}")
    if frontend:
        with HTTP.open(url + "/api/tags", timeout=3) as response:
            tags = json.load(response)
        if not isinstance(tags, dict) or tags.get("code") != 200:
            raise RuntimeError("标签接口未返回成功状态")


def _find_pids_on_port(port):
    """查找正在监听指定端口的进程 PID 列表。"""
    pids = set()
    my_pid = os.getpid()
    if os.name == "nt":
        try:
            out = subprocess.check_output(
                ["netstat", "-ano", "-p", "TCP"],
                text=True,
                encoding="utf-8",
                errors="ignore",
            )
            suffix = f":{port}"
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[3].upper() == "LISTENING":
                    local_addr = parts[1]
                    if local_addr.endswith(suffix):
                        try:
                            pid = int(parts[4])
                            if pid > 0 and pid != my_pid:
                                pids.add(pid)
                        except ValueError:
                            pass
        except Exception as exc:
            print(f"查询端口 {port} 占用进程失败: {exc}")
    else:
        try:
            out = subprocess.check_output(
                ["lsof", "-ti", f":{port}"],
                text=True,
                errors="ignore",
            )
            for line in out.splitlines():
                line = line.strip()
                if line.isdigit():
                    pid = int(line)
                    if pid > 0 and pid != my_pid:
                        pids.add(pid)
        except Exception:
            pass
    return sorted(pids)


def stop_existing(port, name):
    """关闭占用指定端口的旧进程并等待端口释放。"""
    pids = _find_pids_on_port(port)
    if not pids:
        return
    print(f"检测到旧{name}正在占用端口 {port} (PID: {', '.join(map(str, pids))})，正在关闭...")
    for pid in pids:
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            else:
                os.kill(pid, 15)
        except Exception as exc:
            print(f"关闭旧{name}进程 {pid} 失败: {exc}")
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if not listening(port):
            print(f"旧{name}已关闭，端口 {port} 已释放")
            return
        time.sleep(0.3)
    print(f"警告：端口 {port} 在 8 秒后仍处于占用状态")


def start(name, cwd, command, url, port, env, children, frontend=False):
    if listening(port):
        stop_existing(port, name)
    if listening(port):
        raise RuntimeError(f"端口 {port} 仍被占用，无法启动{name}")

    log = DATA / "logs" / f"local-{cwd}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    print(f"正在启动{name}，日志见 {log}")
    with log.open("ab") as output:
        proc = subprocess.Popen(command, cwd=ROOT / cwd, env=env,
                                stdout=output, stderr=subprocess.STDOUT)
    children.append(proc)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"{name}已退出，请查看 {log}")
        try:
            check(url, frontend)
            print(f"{name}就绪 {url}")
            return
        except OSError as exc:
            error = exc
            time.sleep(0.5)
    raise RuntimeError(f"{name}启动超时，{error}，请查看 {log}")


def run(children, no_open):
    api = f"http://127.0.0.1:{API_PORT}"
    web = f"http://127.0.0.1:{WEB_PORT}"
    env = dict(os.environ, SAU_DATA_DIR=str(DATA), SAU_PORT=str(API_PORT),
               SAU_LOCAL_ONLY=os.environ.get("SAU_LOCAL_ONLY", "1"), BROWSER="none", PYTHONUTF8="1")
    browser = ROOT / "dependency/cloakbrowser/chrome.exe"
    if browser.is_file():
        env["CLOAKBROWSER_BINARY_PATH"] = str(browser)
    for program in ("ffmpeg", "ffprobe"):
        if not shutil.which(program):
            print(f"未找到 {program}，部分视频功能不可用")
    vite = ROOT / "frontend/node_modules/vite/bin/vite.js"
    node = shutil.which("node")
    if not node or not vite.is_file():
        raise RuntimeError("缺少 Node.js 或 Vite，请检查 frontend 下的依赖")

    start("后端", "backend", [sys.executable, "-u", "app.py"], api, API_PORT, env, children)
    start("前端", "frontend", [node, "--dns-result-order=ipv4first", str(vite),
          "--host", "127.0.0.1", "--port", str(WEB_PORT), "--strictPort"], web, WEB_PORT, env, children, frontend=True)
    print(f"数据库和标签接口检查通过，请访问 {web}")
    if not no_open:
        webbrowser.open(web)
    if children:
        print("请保留此窗口。按 Ctrl+C 停止本次启动的服务。")
        while all(proc.poll() is None for proc in children):
            time.sleep(1)
        raise RuntimeError(f"服务已退出，请查看 {DATA / 'logs'} 下的 local-*.log")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--no-open", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args()
    children = []
    try:
        run(children, args.no_open)
    except KeyboardInterrupt:
        print("已停止本地启动器")
    except (OSError, ValueError, RuntimeError) as exc:
        sys.exit(f"启动失败，{exc}")
    finally:
        for proc in reversed(children):
            if proc.poll() is None:
                proc.terminate()
                proc.wait()
