#!/bin/sh
# 在管理者控制的入口服务器运行；源站有效证书须先放入指定受保护目录。
set -eu
umask 077
[ "$(id -u)" -eq 0 ] || { echo 'Requires root.' >&2; exit 1; }
etf_source=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
etf_domain=${1:-}
case "$etf_domain" in
    ''|*[!a-z0-9.-]*) echo 'Supply a DNS hostname as the first argument.' >&2; exit 1 ;;
esac
echo "$etf_domain" | grep -Eq '^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]([a-z0-9-]*[a-z0-9])?$' || exit 1
etf_tls=/etc/nginx/ssl/$etf_domain

systemctl is-active --quiet nginx
systemctl is-active --quiet frps
command -v certbot >/dev/null
[ -f "$etf_tls/fullchain.pem" ]
[ -f "$etf_tls/privkey.pem" ]
/usr/bin/openssl x509 -in "$etf_tls/fullchain.pem" -noout -checkhost "$etf_domain" >/dev/null
/usr/bin/openssl x509 -in "$etf_tls/fullchain.pem" -noout -checkend 86400 >/dev/null

# 首次安装拒绝覆盖任何同名站点或服务；失败后由操作者检查精确文件再继续。
for etf_target in /etc/nginx/sites-available/etf-wsl /etc/nginx/sites-enabled/etf-wsl \
    /usr/local/sbin/etf-port-guard /usr/local/sbin/etf-cert-renew \
    /etc/systemd/system/etf-port-guard.service \
    /etc/systemd/system/etf-cert-renew.service /etc/systemd/system/etf-cert-renew.timer; do
    [ ! -e "$etf_target" ] && [ ! -L "$etf_target" ] || {
        echo 'ETF ingress target already exists; review before reinstalling.' >&2
        exit 1
    }
done

install -m 0755 "$etf_source/etf-port-guard" /usr/local/sbin/etf-port-guard
install -m 0644 "$etf_source/etf-port-guard.service" /etc/systemd/system/etf-port-guard.service
sed "s/ETF_PUBLIC_DOMAIN/$etf_domain/g" "$etf_source/etf-cert-renew" > /usr/local/sbin/etf-cert-renew
chmod 0755 /usr/local/sbin/etf-cert-renew
install -m 0644 "$etf_source/etf-cert-renew.service" /etc/systemd/system/etf-cert-renew.service
install -m 0644 "$etf_source/etf-cert-renew.timer" /etc/systemd/system/etf-cert-renew.timer
install -d -m 0755 /var/lib/letsencrypt-etf/webroot
install -d -m 0700 /etc/letsencrypt-etf /var/lib/letsencrypt-etf/work /var/log/letsencrypt-etf
sed "s/ETF_PUBLIC_DOMAIN/$etf_domain/g" "$etf_source/nginx-etf.conf" > /etc/nginx/sites-available/etf-wsl
chmod 0644 /etc/nginx/sites-available/etf-wsl

# 先限制 FRP 上游端口再启用站点；不重启共享 FRPS，不改变已有端口规则。
systemctl daemon-reload
systemctl enable --now etf-port-guard.service
ln -s /etc/nginx/sites-available/etf-wsl /etc/nginx/sites-enabled/etf-wsl
if ! /usr/sbin/nginx -t; then
    unlink /etc/nginx/sites-enabled/etf-wsl
    exit 1
fi
systemctl reload nginx
systemctl enable --now etf-cert-renew.timer
echo 'ETF ingress installed; ready for the ETF relay.'
