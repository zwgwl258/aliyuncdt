# aliyuncdt

Debian 13 / systemd 单节点出网流量监控与 DNSPod A 记录管理。每台机器独立安装，使用相同的域名和不同的固定公网 IPv4。

## 无人值守安装（Debian 13，root Bash）

替换引号内的四项。新节点默认已用 0 GB，TTL 60 秒。可在密钥后追加两个数字，例如 12.5 600 表示本月已用 12.5 GB、TTL 600 秒。请按套餐填写。仅用于独占固定公网 IPv4 且出口和入站地址相同的机器。运行即同意启用自动解析及自动关机，不再询问。

```bash
(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -O "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/main/install.sh && echo "1b3f7339bb678048fc2c73c4a7308df74e081d60d36b24acce91ea3c1cd8965e  $f" | sha256sum -c - && bash "$f" --auto) <<< 'example.com cdn YOUR_SECRET_ID YOUR_SECRET_KEY'

密钥通过标准输入传递，但整行仍可能被终端历史或会话日志记录。请先关闭历史记录或改用下方交互方式。勿提交真实密钥。自动模式不支持把安装脚本本身通过管道传给 Bash。

## 交互安装

在交互式 root 终端执行（需 wget）。建议先在一台测试节点确认解析、统计和关机行为。

```bash
(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -O "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/main/install.sh && echo "1b3f7339bb678048fc2c73c4a7308df74e081d60d36b24acce91ea3c1cd8965e  $f" | sha256sum -c - && bash "$f")
```

- 输入托管主域名和主机记录，例如 example.com 和 cdn。确认 ipify 返回的地址就是独占公网 IPv4，非共享 NAT。套餐需支持相应轮询数量和 TTL。
- 首次安装必须填写本月已用 GB（不足 180），不接管已存在的同 IP 默认 A 记录。
- 使用限于目标域名的腾讯云子账号 SecretId 和 SecretKey，权限为 DescribeRecordList、CreateRecord、DeleteRecord。凭据保存在本机 /etc/cdt-node.json，请勿分享该文件。
- 输入 YES 后启用开机自启。每 60 秒采样；北京时间自然月累计。达到 180 GB 尝试退解析并开始计时；达到 190 GB 或计时满 15 分钟即请求关机，以较早者为准。DNS 同步失败仍会关机，可能需要手动清理残留记录。
- 同月重启保留累计值和倒计时，超限重启可能再次关机。下月需从云端开机。网卡 TX 包括内网流量，重启、采样间隔和 DNS 缓存均会影响效果，不是官方账单或硬限额。

## 管理

```bash
/usr/local/sbin/cdt-node
journalctl -u cdt-node -n 30
systemctl disable --now cdt-node
```

最后一条停止并禁用自动管理，不会删除已有解析。请在 DNSPod 单独核对本机记录。
