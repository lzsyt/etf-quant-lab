# WSL 网站 HTTPS 入口

在自己管理的 Linux 服务器上运行 FRPS、Nginx 和 Certbot。WSL 的 FRPC 将后端 `127.0.0.1:18180` 映射到服务器端口 19441。入口脚本安装 IPv4 和 IPv6 规则，仅允许通过服务器回环地址访问该端口；用户通过独立域名的 HTTPS 网站访问。示例域名为 `etf.example.org`，FRP 服务端示例为 `relay.example.org`。

## 入口服务器

1. 准备实际域名、DNS 和覆盖该域名的有效 TLS 证书。将证书链和私钥存入 `/etc/nginx/ssl/<实际域名>/fullchain.pem` 和 `privkey.pem`，目录权限 0700，文件权限 0600，所有者 root。
2. 确认 Nginx 和 FRPS 正常运行、管理员已为 ETF 分配端口 19441、本机支持 iptables 和 ip6tables。执行 `sudo sh install-server.sh etf.example.org`，将示例域名换成自己的域名。安装器先启用端口保护，再检查 Nginx 配置并平滑重载。已有同名站点或单元需要先人工检查。
3. 使用 HTTP-01 完成该域名的证书续期。定时器每日检查，证书剩余有效期不足 30 天时才调用 Certbot。脚本检查新证书、保存上一组文件，检查 Nginx 配置并重载，失败时恢复上一组文件。

## WSL 客户端

安装支持文件认证源的 FRPC，准备仅当前用户可访问的 ETF 专用令牌文件，并由管理员在 FRPS 上配置相应认证。执行以下命令以生成配置并进行离线校验。

~~~sh
python3 setup-relay.py --server relay.example.org --token-file ~/.config/etf-quant-lab/frp-token
~~~

默认使用 PATH 中的 frpc，可通过 `--frpc` 指定可执行文件。客户端配置和 systemd 用户单元使用 0600 权限创建，生成的 TOML 仅引用令牌文件路径。首次生成时增加 `--start` 可直接启动。需要在校验后启动时运行 `systemctl --user daemon-reload` 和 `systemctl --user enable --now etf-wsl-relay.service`。

## 检查

从外部用正常 TLS 校验访问站点，检查登录、Secure Cookie 与页面。公网直接连接端口 19441 应失败，入口的 `/actuator/health` 应返回 404。服务器上检查 `nginx -t`、端口保护单元和续期定时器。本机健康探针使用 WSL 回环地址。
