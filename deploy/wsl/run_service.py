#!/usr/bin/env python3
"""运行独立 WSL 正式实例；不使用或覆盖仓内开发数据库。"""

import argparse
import getpass
import json
import os
import re
import stat
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

SOURCE_ROOT = Path(__file__).resolve().parents[2]
RUN_ROOT = Path.home() / ".local/share/etf-quant-lab"
CONFIG = Path.home() / ".config/etf-quant-lab/runtime.json"
PG_BIN = Path(os.environ.get("ETF_PG_BIN", "/usr/lib/postgresql/16/bin"))
PG_ISREADY = Path("/usr/bin/pg_isready")
PG_DATA = RUN_ROOT / "data/postgres"
JAVA = Path(os.environ.get("ETF_JAVA_BIN", "/usr/bin/java"))
PYTHON = SOURCE_ROOT / ".venv/bin/python"


def initialize_database():
    """仅创建独立空集群，保留源库 C 排序规则；已有集群不覆盖。"""
    os.umask(0o077)
    for name in ("", "data", "logs", "socket", "models", "releases"):
        path = RUN_ROOT / name
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise RuntimeError(
                "ETF runtime directory must be private and not a symlink"
            )
    version = PG_DATA / "PG_VERSION"
    if version.exists():
        if version.read_text().strip() != "16":
            raise RuntimeError("Existing ETF cluster is not PostgreSQL 16")
        print("Independent ETF PostgreSQL 16 cluster already exists")
        return
    if PG_DATA.exists() and any(PG_DATA.iterdir()):
        raise RuntimeError(
            "ETF database directory is not empty; initialization refused"
        )
    subprocess.run(
        [
            str(PG_BIN / "initdb"),
            "-D",
            str(PG_DATA),
            "-U",
            "etf_owner",
            "--encoding=UTF8",
            "--locale=C",
            "--auth-local=trust",
            "--auth-host=scram-sha-256",
        ],
        check=True,
    )


def read_configuration():
    """只读当前用户的保护配置，不在日志、命令行或输出中展开凭据。"""
    descriptor = os.open(CONFIG, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(descriptor, encoding="utf-8-sig") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise RuntimeError(
                "ETF runtime.json must be owned by this user with mode 0600"
            )
        configuration = json.load(handle)
    if not isinstance(configuration, dict):
        raise TypeError("ETF runtime.json must contain an environment object")
    environment = {}
    for key, value in configuration.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key) or not isinstance(
            value, (str, bool, int, float)
        ):
            raise RuntimeError(
                "ETF runtime.json contains an unsupported environment entry"
            )
        environment[key] = str(value).lower() if isinstance(value, bool) else str(value)
    for key in ("ETF_DB_PASSWORD", "ETF_ADMIN_PASSWORD_HASH", "ETF_INTERNAL_TOKEN"):
        if not environment.get(key):
            raise RuntimeError(
                "ETF runtime.json is missing required application credentials"
            )
    return environment


def current_release():
    """发布指针只能选择 releases 的直接子目录，禁止路径逃逸。"""
    pointer = json.loads((RUN_ROOT / "current.json").read_text())
    release_id = pointer.get("id", "")
    if not isinstance(release_id, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]*", release_id
    ):
        raise RuntimeError("Invalid ETF release identifier")
    release = RUN_ROOT / "releases" / release_id
    if release.resolve().parent != (RUN_ROOT / "releases").resolve():
        raise RuntimeError("ETF release is outside the release directory")
    for relative in (
        "backend.jar",
        "release.json",
        "quant-engine/src",
        "ai-analysis-service/src",
    ):
        if not (release / relative).exists():
            raise RuntimeError("ETF release is incomplete")
    return release, json.loads((release / "release.json").read_text())


def process_environment(configuration, release, metadata, component):
    """固定正式实例的隔离端口与路径，功能开关和预算保持来自保护配置。"""
    environment = {
        "HOME": str(Path.home()),
        "USER": getpass.getuser(),
        "LOGNAME": getpass.getuser(),
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "TZ": "UTC",
    }
    environment.update(configuration)
    environment.update(
        ETF_DB_URL="jdbc:postgresql://127.0.0.1:55433/etf_quant_lab",
        ETF_DB_USER="etf_app",
        ETF_BIND_ADDRESS="127.0.0.1",
        ETF_PORT="18180",
        ETF_QUANT_URL="http://127.0.0.1:18181",
        ETF_MODEL_DIR=str(RUN_ROOT / "models"),
        ETF_LOG_DIR=str(RUN_ROOT / "logs"),
        ETF_CODE_VERSION=str(metadata["commit"]),
        PYTHONPATH=os.pathsep.join(
            str(release / name)
            for name in ("quant-engine/src", "ai-analysis-service/src")
        ),
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        OMP_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
        MKL_NUM_THREADS="1",
    )
    if component == "engine" and environment.get("ETF_SGE_POWERSHELL"):
        # WSL 自身维护 1_interop 别名；每次启动重新解析，绝不固化上次启动的 PID socket。
        candidates = [os.environ.get("WSL_INTEROP", ""), "/run/WSL/1_interop"]
        for candidate in candidates:
            if candidate and Path(candidate).is_socket():
                environment["WSL_INTEROP"] = str(Path(candidate).resolve())
                break
        else:
            raise RuntimeError("Current WSL interoperability socket is unavailable")
        if not Path(environment["ETF_SGE_POWERSHELL"]).is_file():
            raise RuntimeError(
                "Configured ETF Windows native HTTP client is unavailable"
            )
    return environment


def wait_ready(component, seconds=90):
    """以真实就绪探测等待依赖，超时失败而非固定长时间休眠。"""
    deadline = time.monotonic() + seconds
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    while time.monotonic() < deadline:
        if component == "database":
            result = subprocess.run(
                [
                    str(PG_ISREADY),
                    "-h",
                    "127.0.0.1",
                    "-p",
                    "55433",
                    "-U",
                    "etf_app",
                    "-d",
                    "etf_quant_lab",
                ],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            if result.returncode == 0:
                return
        else:
            try:
                with opener.open(
                    "http://127.0.0.1:18181/health", timeout=3
                ) as response:
                    if json.load(response).get("status") == "UP":
                        return
            except (OSError, ValueError):
                pass
        time.sleep(1)
    raise RuntimeError("ETF dependency readiness timed out")


def main():
    """显式初始化、离线检查或前台启动指定组件，由 systemd 管理进程生命周期。"""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "component", choices=("init-db", "check", "postgres", "engine", "backend")
    )
    args = parser.parse_args()
    os.umask(0o077)
    if args.component == "init-db":
        initialize_database()
        return
    if args.component == "postgres":
        if (PG_DATA / "PG_VERSION").read_text().strip() != "16":
            raise RuntimeError(
                "Initialize the independent ETF PostgreSQL 16 cluster first"
            )
        command = [
            str(PG_BIN / "postgres"),
            "-D",
            str(PG_DATA),
            "-p",
            "55433",
            "-h",
            "127.0.0.1",
            "-k",
            str(RUN_ROOT / "socket"),
            "-c",
            "timezone=UTC",
            "-c",
            "shared_buffers=128MB",
            "-c",
            "max_connections=25",
            # 精简 PostgreSQL 发行包可能不含 LLVM，此实例不启用可选的 JIT。
            "-c",
            "jit=off",
        ]
        os.execv(command[0], command)
    release, metadata = current_release()
    configuration = read_configuration()
    environment = process_environment(
        configuration,
        release,
        metadata,
        "engine" if args.component == "check" else args.component,
    )
    if args.component == "check":
        if (
            not JAVA.is_file()
            or not PYTHON.is_file()
            or not (PG_BIN / "postgres").is_file()
            or not PG_ISREADY.is_file()
        ):
            raise RuntimeError("Required dedicated ETF runtime is missing")
        print(
            json.dumps(
                {
                    "checked": True,
                    "release": release.name,
                    "database_port": 55433,
                    "backend_port": 18180,
                    "engine_port": 18181,
                }
            )
        )
        return
    wait_ready("database")
    if args.component == "engine":
        command = [
            str(PYTHON),
            "-m",
            "uvicorn",
            "etf_quant.api:app",
            "--host",
            "127.0.0.1",
            "--port",
            "18181",
            "--workers",
            "1",
        ]
    else:
        wait_ready("engine")
        command = [
            str(JAVA),
            "-Xms128m",
            "-Xmx768m",
            "-XX:ActiveProcessorCount=2",
            "-Dfile.encoding=UTF-8",
            "-Duser.timezone=UTC",
            "-jar",
            str(release / "backend.jar"),
        ]
    os.chdir(RUN_ROOT)
    os.execve(command[0], command, environment)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1)
    except (
        OSError,
        TypeError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        # 第三方异常可能含配置值，只记录异常类型，实际配置由管理员在保护目录检查。
        print("ETF WSL startup failed: " + type(error).__name__, file=sys.stderr)
        raise SystemExit(1)
