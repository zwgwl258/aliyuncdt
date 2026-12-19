# aliyuncdt v2 · 公网探针管理端

Linux / systemd，HTTPS 登录面板、共用接入命令、独立节点身份、候补队列、DNSPod 轮换与本地流量保护。面板和节点上报共用 **TCP 8787**，不用 SSH 转发。v2 不使用旧版的 8443 协议。

列表按北京时间注册日升序、同日已用流量降序、注册时间及编号升序分页。预计到期时间为注册时间顺延一个月（月底取次月最后可用日期），不代表云厂商实际到期时间。

节点凭独立令牌和心跳来源 IPv4 自动换址，请勿复制节点身份。候补只更新地址，在线节点按原 RecordId 修改并回查，DNSPod 需有 ModifyRecord 权限。换址连续失败 3 次后请求关机，清理确认后释放名额，本月暂停该节点。

IP 状态是节点出站抽测，不是国内入站证明。正常每 300 秒检测，100% 丢包后每 30 秒复检，恢复后回到 300 秒。检测命令： `ping -c 5 -W 2 -i 0.2 baidu.com`，连续三轮 100% 丢包则停止托管 NY、退出解析并锁定原 IP。手动换公网出口后重新检测，正常才恢复排队。检测错误或旧节点显示未知，不新增解析。请先升级管理端，再升级候补和在用节点；建议先小批量验证。

## 已有 V2 管理端和节点升级 NY 联动

1. **管理端**执行下面一行。将校验旧版和下载文件，备份、短暂重启管理服务，不改节点凭据。升级后重新登录。NY 默认关闭。

```bash
(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -qO "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/b9d25faf294a6bd4b06b282c321490869f3bb133/v2/upgrade-ny.sh && echo "565bacb3c544d79e969d9e48f04c6635f30da904abd656d82184063e1de25cdf  $f" | sha256sum -c - && bash "$f")
```

2. **已有节点**逐台升级，先试一台。适用于上一版官方 V2 节点，保留身份与流量。安装器拒绝覆盖已有默认 nyanpass 服务及未知版本；自定义名称的旧 NY 也需自行排查并避免重复连接。全新节点直接使用面板「接入节点」生成的命令，不要执行 --upgrade。

```bash
(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -qO "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/3aa122a2373d140249a209806393fc3a48810952/v2/node.sh && echo "fb1c6636b06281a56096e1047a5fafa576a7e4a3cb27e5287af23f3ac7f881d1  $f" | sha256sum -c - && bash "$f" --upgrade)
```

3. **先升级节点，再启用 NY**。在管理端「NY 后端」粘贴官方 rel_nodeclient 安装命令（-t UUID，-u HTTPS 面板地址），勾选启用并保存。仅提取经校验的参数，不执行网页输入的 Shell，不回显令牌。所有参与调度的节点共用该 NY 身份，请确认服务端支持并发连接。启用后旧节点、未完成安装或异常的节点将退出解析，已有业务请安排维护窗口。

### NY 生命周期和 BBR

- 开启联动后复用已安装的客户端；缺失时校验 NY 官方安装脚本和下载脚本的 SHA256，使用官方架构检测和下载解压流程，不执行自启和立即启动步骤。动态版本包不固定 SHA256。失败约 5 分钟后重试。候补可安装但不启动，DNS 回查确认后才启动。已有 NY 管理端仅需在更新通用安装命令时升级。
- 管理端在 DNSPod 确认记录后通过认证心跳返回启动参数。节点启动独立的 cdt-ny.service，不设开机自启，启动参数文件只放在 /run/cdt-node。DNS 已加入到 NY 真正就绪有时间差，且服务运行状态不等于 NY 服务端业务健康。
- 删除解析或关闭联动不主动停止运行中的 NY，等节点关机；再次开机后只在获得有效解析时启动。更新密钥不会立即替换已启动进程。缩小名额后，已退解析但仍运行的进程也可能继续消耗流量。
- 保管好注册口令，持有者能注册候补机器并在获得名额后接收共享 NY 凭据。仅在受信任的专用机器上使用，接入结束建议轮换注册口令。NY 参数存储在管理端受限数据库中并可能在节点进程参数中可见。不要公开密钥、进程详情或数据库。
- 安装或升级节点时尝试启用本机内核支持的 BBR 和 fq，配置写入 /etc/sysctl.d/99-cdt-bbr.conf。若内核不支持则跳过，不换内核、不改转发和连接限制。查看实际状态：sysctl net.ipv4.tcp_congestion_control 。BBR 与 NY 状态均由节点心跳上报。
- 登录面板 → 修改密码，填写旧密码和两次新密码。保存后重新登录。

## 新管理机一键安装

安装器不再限制 Debian 13。需 root、systemd 作为 PID 1、wget 和 APT/DNF/YUM。推荐 Debian 12/13、Ubuntu 22.04/24.04。管理端需 Python 3.9+，RPM 系统在默认解释器过旧时尝试安装 Python 3.11，并用独立 venv 从 PyPI 安装依赖，取决于软件源和网络。节点需系统 Python 3.8+。未在所有发行版上实测。

请用干净的独立管理机，在 root Bash 直接复制执行，无须填写 IP。安装器通过 ipify 获取出口公网 IPv4，失败则尝试 AWS Check IP；两者都失败时停止。需确保出口地址与入站固定公网 IPv4 一致，否则请在下方命令的 bash "$f" 后追加实际公网 IPv4。允许管理员和节点访问 TCP 8787；按条件在云安全组收窄来源。必须直连，不使用会改写源地址的代理。先用一台业务机试运行。

```bash
(f=$(mktemp) || exit 1; trap 'rm -f "$f"' EXIT; wget -qO "$f" https://raw.githubusercontent.com/zwgwl258/aliyuncdt/b9d25faf294a6bd4b06b282c321490869f3bb133/v2/manager.sh && echo "db0c5ebeef907afcd4f5c1e696f6998e8fa2a8de2bcac87fe9ee4a44224e3772  $f" | sha256sum -c - && bash "$f")
```

1. 保存安装终端输出的 admin 初始随机密码及证书 SHA256 指纹。浏览器直连 `https://管理机公网IP:8787/`。默认自签 IP 证书，有效期 365 天；先在可信管理终端核对指纹并配置本地信任，再输入密码或密钥。不要把密钥交给未验证的页面。节点绑定证书指纹，换证需同步更新节点配置。
2. 在 **DNSPod 设置** 中输入主域名、主机记录、TTL、SecretId 和 SecretKey。只给专用子账号目标域名的 DescribeRecordList、CreateRecord、DeleteRecord 权限。主机记录必须独立使用，无其他默认线路 A 记录。套餐需支持目标记录数及 TTL。设置保存只验证查询权限，写权限在真实同步时验证。后续留空密钥即可沿用。
3. 在 **接入节点** 复制一条命令，在所有符合依赖要求的新 Linux 节点分别执行。要求独占固定公网 IPv4，出入口一致。末尾 0 是本月已用 GB，非新机先修正。命令含私密注册口令，不要发布、记录终端历史或提交仓库。批量接入后可轮换口令，旧命令失效，已注册节点继续使用独立凭据。不要复制已注册节点磁盘镜像。
4. 在 **节点总览** 观察已解析、在线候补、流量、最后心跳和错误。15 秒刷新，50 条一页，可按 IP、编号和状态筛选。在线只代表心跳，不能代替业务健康检查。查看 DNS 异常可悬停状态。

### 调度与故障行为

- 管理端用 SQLite WAL 保存节点和配置，统一巡检该主机记录，不为每个候补节点调用 DNS API。在线、当月未到 180 GB 的节点按北京时间注册日期从早到晚补位。同一天注册的，优先使用本月已用流量多的节点；流量相同则按注册时间、ID 升序。面板选择「在线候补」查看队列。仅补空位，不抢占已有解析，每月 1 日仍按北京时间清零；默认同时解析 10 台，可设 0–10。仅移除已记录的匹配 ID 和 IP。删除未确认时保留名额，DNS 索引延迟、解析缓存及冲突记录可能延迟补位。若新增响应丢失产生未知 ID，请到 DNSPod 核对，不自动接管。
- 节点约 30 秒心跳，每秒本地检查。180 GB 起退出并计时，190 GB 或满 15 分钟先到即请求关机。失联 180 秒管理端尝试清理。上报连续 3 次失败、收到连续 3 次 DNS 同步错误、巡检过期或本地统计失败也可能提前关机。**管理端故障可能导致所有节点停机，含候补。** 计划维护前妥善安排业务与节点。
- 候补机保持运行，必须预先部署好业务。系统不创建、购买、开机或销毁云主机；需自行持续提供新节点。已失联记录保留，同月同 IP 再注册不能降低已上报用量。北京时间跨月重计。200 GB 是预期额度，余量按 190 GB 关机线算。网卡 TX、缓存、关机延迟和云计费差异意味着不能保证账单不超额。
- 保存前确认密钥、域名与额度。修改主机名或 TTL 前先将目标调为 0 并等待清退，再更改配置。设为 0 会移除解析，不会停止业务进程。
- 已用 5000 条模拟登记数据测试队列和 10 条解析上限；并非 5000 台真实并发压测或生产容量承诺。建议分批接入并观察负载、心跳延时与 DNSPod 配额。

### 运维与旧版

管理端日志：`journalctl -u cdt-hub -n 50`。节点状态：`cdt-node status`。备份 /var/lib/cdt-hub（含明文 DNS 凭据、数据库、证书私钥、登录哈希），按敏感数据保护，运行中数据库请使用 SQLite 一致性备份。重置登录密码并使原会话失效：

```bash
cd /var/lib/cdt-hub && runuser -u cdt-hub -- "$(if test -x /opt/cdt-hub/venv/bin/python; then echo /opt/cdt-hub/venv/bin/python; else echo /usr/bin/python3; fi)" -B /opt/cdt-hub/hub.py reset && systemctl restart cdt-hub
```

**旧版不原地覆盖**：已有 v1 用户请保持旧管理端运行，在另一台干净管理机用独立测试主机记录部署 v2。旧节点不能直接连 v2。切换前备份、记录用量、安排旧节点退出，确认旧 DNS 已清理后再启用原域名；旧节点重装时补录实际已用量。不要同时管理同一主机记录。

源码：[管理端安装器](v2/manager.sh) · [节点安装器](v2/node.sh) · [调度逻辑](v2/dispatch.py) · [模拟测试](v2/test_pool.py)

---

<details><summary>历史版本：v1 固定 10 节点与单机版（旧协议）</summary>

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

</details>
