# WSL 独立运行

这套 systemd 用户服务将 PostgreSQL 16、量化引擎和 Java 后端部署在同一台 WSL 主机上。服务监听回环地址。请先安装 Java 17、PostgreSQL 16、pg_isready，以及包含本项目依赖的仓内 Python 虚拟环境 `.venv`。示例单元假设仓库位于 `~/projects/etf-quant-lab`，其他目录需相应调整各单元的 ExecStart。PostgreSQL 和 Java 的程序位置可通过单元环境变量 `ETF_PG_BIN`、`ETF_JAVA_BIN` 指定。

| 内容 | 路径或端口 |
|---|---|
| 运行目录 | `~/.local/share/etf-quant-lab`，仅当前用户访问 |
| 运行配置 | `~/.config/etf-quant-lab/runtime.json`，当前用户持有、权限 0600 |
| 发布内容 | `releases/<id>/backend.jar`、`release.json`、`quant-engine/src`、`ai-analysis-service/src`，均位于运行目录下 |
| 发布指针 | 运行目录下的 `current.json`，包含字符串字段 `id`；对应的 `release.json` 包含源码版本 `commit` |
| 模型 | 运行目录下的 `models/` |
| 本机连接 | 数据库 55433、后端 18180、量化引擎 18181 |

## 准备和启动

1. 在目标用户下运行 `python3 deploy/wsl/run_service.py init-db` 创建独立空集群。已经初始化的同版本集群会被保留。Unix socket 位于仅当前用户可访问的私有目录，TCP 使用 SCRAM 验证。
2. 将三个服务单元安装到 `~/.config/systemd/user/`，执行 `systemctl --user daemon-reload`，启动 `etf-wsl-postgresql.service`。准备 `etf_app` 应用角色和 `etf_quant_lab` 数据库。迁移已有实例时先完成所需的导入及完整性核对。
3. 将应用所需的环境变量写入受保护的 JSON 对象。需要设置 `ETF_DB_PASSWORD`、`ETF_ADMIN_PASSWORD_HASH`、`ETF_INTERNAL_TOKEN`。按部署需要设置模型开关、预算和代理。可选 Windows 原生传输由管理员在启动前显式选择 `ETF_SGE_POWERSHELL`，路径及 WSL 互操作套接字会在启动时验证。
4. 准备发布内容和指针，执行 `python3 deploy/wsl/run_service.py check` 验证布局。随后启动 `etf-wsl-engine.service`、`etf-wsl-backend.service`，通过 `http://127.0.0.1:18180/actuator/health` 检查本机后端健康。
5. 迁移时仅允许一个实例消费任务。新实例初验应关闭调度、正向模拟和收费调用，并将工作线程延迟设置为足够长；完成源实例停用与数据核对后，再恢复既定调度、工作线程延迟和预算。按需启用对应 systemd 用户单元。

WSL 或宿主机挂起时，服务和调度均会暂停。需要对外提供网站时可参考[独立 HTTPS 入口](ingress/README.md)。
