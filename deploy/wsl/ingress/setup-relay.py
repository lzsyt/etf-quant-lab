#!/usr/bin/env python3
"""使用管理员提供的专用凭据文件配置 ETF 的 FRP 客户端。"""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess

BASE = Path.home() / ".config/etf-quant-lab"
CONFIG = BASE / "frpc-etf.toml"
UNIT = Path.home() / ".config/systemd/user/etf-wsl-relay.service"


def create_private(path, content):
    """以当前用户私有权限创建新文件，拒绝覆盖已有配置。"""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        handle.write(content)


def main():
    """验证认证文件与客户端配置，仅在显式选择启动时安装并启用服务。"""
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", required=True, help="FRP 服务端的主机名或地址")
    parser.add_argument("--token-file", required=True, type=Path, help="仅当前用户可读写的专用认证文件")
    parser.add_argument("--frpc", default=shutil.which("frpc"), help="frpc 的可执行文件路径")
    parser.add_argument("--start", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    executable = Path(args.frpc or "").absolute()
    if not executable.is_file() or not os.access(executable, os.X_OK) or not re.fullmatch(r"/[a-zA-Z0-9_/.-]+", str(executable)):
        raise RuntimeError("请提供有效的 frpc 可执行文件路径")
    if any(p.exists() or p.is_symlink() for p in (CONFIG, UNIT)):
        raise RuntimeError("ETF 隧道文件已存在，拒绝覆盖")

    token_file = args.token_file.expanduser().absolute()
    info = token_file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or not info.st_size:
        raise RuntimeError("专用认证文件必须由当前用户持有，且仅允许当前用户访问")

    text = f'''serverAddr = {json.dumps(args.server, ensure_ascii=False)}
serverPort = 7000
loginFailExit = false
transport.tls.enable = true
auth.method = "token"
auth.tokenSource.type = "file"
auth.tokenSource.file.path = {json.dumps(str(token_file), ensure_ascii=False)}
log.to = "console"
log.level = "warn"

[[proxies]]
name = "etf-quant-lab-wsl"
type = "tcp"
localIP = "127.0.0.1"
localPort = 18180
remotePort = 19441
'''
    create_private(CONFIG, text)
    try:
        checked = subprocess.run([str(executable), "verify", "-c", str(CONFIG)], capture_output=True)
        if checked.returncode:
            raise RuntimeError("ETF FRPC 配置校验失败")
        create_private(UNIT, f'''[Unit]
Description=ETF WSL outbound website relay
After=network-online.target etf-wsl-backend.service
Wants=network-online.target

[Service]
Type=simple
ExecStart={executable} -c "%h/.config/etf-quant-lab/frpc-etf.toml"
Restart=always
RestartSec=5
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=default.target
''')
    except (OSError, RuntimeError):
        CONFIG.unlink()
        raise
    if args.start:
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
        subprocess.run(["systemctl", "--user", "enable", "--now", UNIT.name], check=True)
    print(json.dumps({"configured": True, "started": args.start, "remote_port": 19441, "local_port": 18180}))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print(str(error) if isinstance(error, RuntimeError) else "ETF 隧道配置失败，请检查文件权限和依赖。")
        raise SystemExit(1)
