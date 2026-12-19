# aliyuncdt · 管理端 + 节点端

Debian 13 / systemd，1 台独立管理机 + 最多 10 台业务节点。管理端统一操作 DNSPod；节点本地保护不依赖管理端发关机指令。无需为业务节点分发腾讯云密钥。

**先试一台。服务启动后，节点连续 3 次上报失败也会自行关机，管理端中断可能导致所有节点停机。** 使用独占、固定、入站与出站相同的公网 IPv4。不要用共享 NAT、代理或把管理机加入业务池。网卡 TX 不是阿里云账单，不提供硬额度保证。

## 1. 管理端一键安装

先将管理机 TCP 8443 入站限定为业务节点公网 IP，确保端口空闲。管理端要能连接腾讯云 API。使用仅授权目标域名 DescribeRecordList、CreateRecord、DeleteRecord 的腾讯云子账号。确认 DNSPod 套餐支持所需的同名 A 记录数量和 TTL。

使用 root Bash。替换末尾的管理端公网 IPv4、主域名、主机记录（根域填 @）、SecretId、SecretKey、TTL 秒。示例 IP 是文档占位符，必须替换。密钥和节点命令均需保密，请先单独执行 `set +o history`，避免在有会话录制的终端中粘贴。

```bash
(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -qO "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/d11434b62bffda0645e3e0a2b14bd45831e5aba4/manager.sh && echo "b330fd2ed8fe9106abe853e73425a27172c72491f5b3ef609205e773ca98494d  $f" | sha256sum -c - && bash "$f") <<< '203.0.113.10 example.com cdn YOUR_SECRET_ID YOUR_SECRET_KEY 60'
```

## 2. 节点端一键安装

管理端会打印 10 条带独立令牌、管理端证书指纹、固定脚本版本和 SHA256 校验的安装命令。每台节点复制不同编号的一整行到 root Bash。末尾 0 是本月已用十进制 GB，非新机请先改为实际值（应小于 180）。首次成功心跳绑定连接来源 IP；不接受相同编号换 IP 或同 IP 重复注册。无需手动添加 A 记录。

- 管理端：`cdt-manager commands` 重新显示私密命令；`cdt-manager status` 显示流量、上报时间及 DNS 状态；`journalctl -u cdt-manager -n 30` 查看日志。
- 节点：`cdt-node status` 查看最近保存的统计；`journalctl -u cdt-node -n 30` 查看日志。
- 安装完成不代表 DNS 已确认。请在管理机核对来源 IP 和“已加入”状态，再核对 DNSPod 控制台。冲突记录请人工处理，不要同时运行其他 DDNS 客户端。

## Web 管理面板

新装管理端自动安装只读面板。已有集群管理机以 root 执行以下命令加装，不用重填密钥、重启管理端或更改节点。请勿在业务节点执行。

```bash
(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -qO "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/d11434b62bffda0645e3e0a2b14bd45831e5aba4/manager.sh && echo "b330fd2ed8fe9106abe853e73425a27172c72491f5b3ef609205e773ca98494d  $f" | sha256sum -c - && bash "$f" --panel-only)
```

1. 管理机执行 `cat /etc/cdt-panel.password` 查看随机密码，用户名为 `admin`。
2. 在自己的电脑打开终端，运行 `ssh -N -L 127.0.0.1:8787:127.0.0.1:8787 root@管理端公网IP`，按实际 SSH 用户、地址和端口调整，保持连接。
3. 浏览器打开 [节点监控](http://127.0.0.1:8787/)。不要对公网开放 8787。面板与节点心跳端口 8443 独立。

页面每 15 秒刷新。每行显示 IP、在线状态、最近上报的本月 TX、距 190 GB 关机线的剩余量、DNS 巡检状态和最后心跳。进度条黄线是 180 GB 退解析线。失联节点保留其同月最后已知流量；跨月未上报显示未知，不纳入合计。DNS 数据超过 150 秒显示过期，不能代表所有递归 DNS 缓存的实时结果。

诊断：`systemctl status cdt-panel`、`journalctl -u cdt-panel -n 30`。只停面板：`systemctl disable --now cdt-panel`。独立面板不发起 DNS 操作或关机请求。

## 运行规则

- 节点约每秒检查出口网卡 TX，每 10 秒及退出时保存状态，按北京时间自然月累计。正常每 30 秒上报一次；达到 180 GB 唤醒上报，启动 15 分钟本地倒计时。达到 190 GB 或倒计时结束，先到者请求关机；采样失败也请求关机，关机请求每 5 秒重试。超限后同月开机可能再次关机，下月需云端启动。
- 管理端每约 2 秒检查上报状态，失联 180 秒或已用达到 180 GB 即尝试清理该节点默认线路 A 记录。正常每 60 秒巡检 DNS；增删后回查，失败间隔 15 秒重试。节点下次收到连续 3 次 DNS 异常或巡检过期的反馈会请求关机。即使节点已停，管理端也继续尝试清理。
- 节点上报失败后间隔 15 秒重试，连续 3 次失败或心跳线程异常会请求关机。网络故障、缓存、计数器重置和系统关机延迟均可能造成偏差。首次安装预检失败时尚未启用保护。
- 妥善备份管理端 /etc/cdt-manager.json 与 /var/lib/cdt-manager（含证书私钥和记录归属）。节点配置为 /etc/cdt-node.json，状态为 /var/lib/cdt-node。切勿公开备份或命令。计划维护时先停止业务并处理节点，再停管理端；停止节点服务会同时关闭本地保护。
- 旧单机版不会自动迁移。安装器拒绝覆盖现有配置。旧机请先停业务，记下当月用量并备份，停用旧服务并确认移除旧记录，再在干净系统部署。不要通过清零状态规避当月阈值。

---

## 旧版独立安装（与管理端模式二选一）

Debian 13 / systemd 单节点出网流量监控与 DNSPod A 记录管理。每台机器独立安装，使用相同的域名和不同的固定公网 IPv4。

**关机优先**：服务启用后，增删记录会回查。DNS 同步连续 3 次失败（包括查询失败，每次失败后等 15 秒）或网卡计数读取失败会提前请求关机。达到 190 GB 或退出满 15 分钟不等待 DNS。关机请求每 5 秒重试。DNS 故障可能导致多台同时停机和记录残留；安装预检失败则不会启用服务。仅适用于可接受自动停机的机器，不能保证账单不超额。

## 无人值守安装（Debian 13，root Bash）

替换引号内的四项。新节点默认已用 0 GB，TTL 60 秒。可在密钥后追加两个数字，例如 12.5 600 表示本月已用 12.5 GB、TTL 600 秒。请按套餐填写。仅用于独占固定公网 IPv4 且出口和入站地址相同的机器。运行即同意启用自动解析及自动关机，不再询问。

```bash
(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -O "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/main/install.sh && echo "f55b8aaa115618ffc58922f60262ab47e881f9bdb3d16ee923210fc4a7737dc2  $f" | sha256sum -c - && bash "$f" --auto) <<< 'example.com cdn YOUR_SECRET_ID YOUR_SECRET_KEY'
```

密钥通过标准输入传递，但整行仍可能被终端历史或会话日志记录。请先关闭历史记录或改用下方交互方式。勿提交真实密钥。自动模式不支持把安装脚本本身通过管道传给 Bash。

## 交互安装

在交互式 root 终端执行（需 wget）。建议先在一台测试节点确认解析、统计和关机行为。

```bash
(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -O "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/main/install.sh && echo "f55b8aaa115618ffc58922f60262ab47e881f9bdb3d16ee923210fc4a7737dc2  $f" | sha256sum -c - && bash "$f")
```

- 输入托管主域名和主机记录，例如 example.com 和 cdn。确认 ipify 返回的地址就是独占公网 IPv4，非共享 NAT。套餐需支持相应轮询数量和 TTL。
- 首次安装必须填写本月已用 GB（不足 180），不接管已存在的同 IP 默认 A 记录。
- 使用限于目标域名的腾讯云子账号 SecretId 和 SecretKey，权限为 DescribeRecordList、CreateRecord、DeleteRecord。凭据保存在本机 /etc/cdt-node.json，请勿分享该文件。
- 输入 YES 后启用开机自启。约每秒采样，常规 DNS 巡检间隔 60 秒；北京时间自然月累计。达到 180 GB 尝试退解析并开始计时；达到 190 GB 或计时满 15 分钟即请求关机，以较早者为准。DNS 同步失败仍会关机，可能需要手动清理残留记录。
- 同月重启保留累计值和倒计时，超限重启可能再次关机。下月需从云端开机。网卡 TX 包括内网流量，重启、采样间隔和 DNS 缓存均会影响效果，不是官方账单或硬限额。

## 管理

```bash
/usr/local/sbin/cdt-node
journalctl -u cdt-node -n 30
systemctl disable --now cdt-node
```

最后一条停止并禁用自动管理，不会删除已有解析。请在 DNSPod 单独核对本机记录。
