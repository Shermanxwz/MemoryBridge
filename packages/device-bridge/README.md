# Device Bridge

一键接入自有设备的工具（Windows / Linux），接入的设备会自动登记到 MemoryBridge 凭据库：**AI 留在 中继主机；设备只运行原生 OpenSSH 和一个专用守护单元。** 不需要在每台设备安装 Codex、Claude Code、ChatGPT、Python、Node 或 WSL。

版本：0.5.0。目标：

- Windows：Windows 10 1809+ / Windows 11 / Windows Server 2019+，64 位 Windows PowerShell 5.1。
- Linux：正在运行 systemd 的发行版（Debian/Ubuntu、RHEL/Fedora、openSUSE、Arch 等；默认 Alpine/OpenRC 不适用），以 root 或 sudo 运行安装器。
- 控制端：Python 3.10+、OpenSSH、iproute2、systemd、openssl。

此版本不实现桌面点击/截图、自动唤醒或全机代理。

CLI 名称为 `device-bridge`（`/usr/local/bin/device-bridge` 指向 `/opt/device-bridge/bridge.py`）；`windows-bridge` 作为兼容别名保留，两者行为相同。下文统一使用 `device-bridge`。

## 统一 MCP 和多模态桌面

[主项目配置](../../README.zh-CN.md)介绍如何在同一个 MCP 服务中使用设备与记忆。
已接入设备先运行 `device-bridge status NAME` 验证隧道。使用 `device-bridge gui-enable NAME`
启用固定版本的 cua-driver，再用 `device-bridge gui-status NAME` 检查桌面端点。
通过 `export-mcp-catalog` 刷新无密钥目录，`export-gui-registry` 生成受保护的 GUI 注册表。
`device_gui_list` 检查在线状态，`device_gui_screenshot` 返回图像，`device_gui_state` 读取界面，
`device_gui_tools` 显示设备允许的动作，`device_gui_call` 执行所选动作。
`device-bridge gui-disable NAME` 可单独关闭桌面通道，SSH 接入继续保留。

## 新设备直接接入（Linux / Windows，无需登录 中继主机）

控制端配置好固定入口后，新设备只需运行相应平台的固定私有命令。它会自动登记独立身份、安装原生 OpenSSH 和启动服务，并主动回连 中继主机；设备上不需要 GitHub 账号、Python、Node 或 AI 客户端。

在控制端用 `sudo device-bridge bootstrap-command` 获取 `setup_url`，在浏览器打开这个私有安装页面。页面提供 **Windows 下载安装文件** 和 **Linux 复制安装命令**，无需设备所有者登录控制端。把入口保存到自己的密码管理器；地址本身是接入凭证，可安装多台设备，不会因下载一次而失效。原来的 `.cmd`、脚本和命令文本地址继续可用。

**这里的链接请在浏览器地址栏打开，不要把裸网址粘贴到 Bash 或 PowerShell。** Linux 打开后复制其中完整的一行命令到终端；Windows 下载得到 `DeviceBridge-Setup.cmd`，打开文件并确认管理员提示即可。浏览器下载文件不会自动执行程序。

- **Linux**：打开 `linux_command_url` 复制其中一整行，或直接复制 `linux_shell` 字段，粘贴到新设备终端即可。普通用户会自动通过 sudo 提权，root 直接安装；缺少 bash、curl 或 CA 证书时，会自动通过 apt、dnf、yum、zypper、pacman 或 apk 补齐；命令本身从系统 sh 启动。管理员接入模式缺 sudo/visudo 时，也会在创建设备账号前自动安装。已有依赖不会重复安装。引导脚本完整下载到私有临时文件后才执行，下载和安装失败会返回错误；不要截取其中的 curl 管道部分。`linux_root_shell` / `linux_sudo_shell` 是兼容字段，均返回这条自动提权命令。
- **Windows**：打开 `windows_setup_cmd_url` 下载 `.cmd` 文件，双击并确认管理员提示即可。也可把 `windows_admin_powershell` 整行粘贴到 cmd、Windows PowerShell 或 PowerShell 7；命令统一使用系统自带的 64 位 Windows PowerShell，无需 curl、GitHub 登录或手动解压。默认自动沿用完整、签名有效且组件版本一致的系统 OpenSSH；缺失、版本不一致或首次配置检查失败时，自动安装项目固定版本的微软独立 OpenSSH，无需修复 Windows Update 或 WSUS。安装过程不会主动重启电脑。

Windows 独立包目前固定为微软 **10.4.0.0p1-Preview**（x64，约 6 MB），仍是预览版，不能据此承诺与系统稳定版完全相同。安装器校验固定 ZIP SHA-256、全部文件哈希及微软签名，完整保留辅助进程和 DLL，并存放于专用的 Program Files 目录。普通/管理员接入权限不因使用独立包而改变，已有安装默认保留原来的运行方式。独立版本的安全更新由项目维护，不随 Windows Update 自动升级。

控制端可用 `bootstrap-configure --windows-openssh system` 禁用独立版，只使用系统可选功能；`--windows-openssh standalone` 则强制独立版，默认 `auto`。手动 `prepare` 也支持这个选项。调整时保留原来的 `--public-url` 和 `--admin` 权限设置。独立包仅支持 x64；其他架构须有可用的系统 OpenSSH。

可重复入口会通过控制端的 `/device-bridge/packages/openssh.zip` 提供固定哈希的微软公共组件，设备无需访问 GitHub。控制端首次按需下载并校验后缓存，只提供这一固定软件包，下载地址不包含接入凭证。离线生成的接入 ZIP 默认从微软 GitHub 下载该组件，也可在 `prepare` 时用 `--openssh-download-url https://YOUR_DOMAIN/openssh.zip` 指定同一文件的 HTTPS 镜像；哈希校验仍强制执行。

Windows 的 `.cmd` 下载和通用脚本下载均不登记设备；提权、完整下载及本机状态检查完成后才申请专用 ZIP。未完成安装的请求 ID 保存在受 SYSTEM / Administrators ACL 保护的 `%ProgramData%\DeviceBridgeBootstrap`，失败后清理临时 ZIP 和解压的密钥，并保留 ID 用于重试。之前失败的 Windows 登记重试时会取得新版安装脚本，保留设备密钥、账号、权限和原七天安装期限，不重复登记或延长旧凭据。安装完成须同时具有项目安装记录和匹配的 SYSTEM 启动任务。

首次部署仅由控制端管理员操作一次：

```bash
# 控制端已完成下文的 init-relay；使用自己已有的 HTTPS 域名。
sudo device-bridge bootstrap-configure --public-url https://YOUR_DOMAIN/device-bridge
# 若确实授权 中继主机 管理整台设备，在上面这一条显式加 --admin。

sudo install -m 644 /opt/device-bridge/deploy/device-bridge-bootstrap.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now device-bridge-bootstrap.service
```

将 `deploy/nginx-bootstrap.conf` 的 location 配置加入该域名已有的 HTTPS server 块，先 `sudo nginx -t`，成功后 `sudo systemctl reload nginx`。该服务只监听 `127.0.0.1:24500`，外部通过正常校验证书的 HTTPS 443 访问；无需开放 24400–24499 下载端口。该 nginx 配置关闭接入路径的访问日志，避免记录凭证。

默认普通权限；显式 `--admin` 会使**以后经此入口接入的新设备**获得管理员权限（Linux 免密 sudo / Windows Administrators 组），相当于远程完全控制。配置变更不会提升已经安装的账号。更改权限模式会自动轮换接入凭证，请换用新命令；旧的未完成身份也不能使用新权限模式取回安装包。`--rotate` 可以在权限不变时主动轮换。

Linux 安装器先检查 root、正在运行的 systemd 和所需工具，再申请设备身份。失败重试会通过本机 root 私有的 `/var/lib/device-bridge-bootstrap` 请求记录取回同一份安装包；两平台的已安装设备均不会登记第二个身份。每台设备仍有独立密钥和端口，可以分别 `revoke`。请勿把未完成安装的系统镜像连同请求记录克隆到另一台电脑。

管理固定入口（在控制端执行）：

```bash
sudo device-bridge bootstrap-command
# 轮换私有安装命令，现有设备不受影响；保留当前需要的 --admin 权限选项。
sudo device-bridge bootstrap-configure --public-url https://YOUR_DOMAIN/device-bridge --rotate
# 停止新设备接入；现有设备继续工作。
sudo device-bridge bootstrap-disable
sudo systemctl stop device-bridge-bootstrap.service
```

自动接入默认以控制端 100 条设备记录为上限（包含手动接入和已吊销但未 forget 的设备），可用 `--max-devices` 设置上限。固定入口是持续运行的私有接入服务；原来的每设备一次性链接与离线包仍可按下面流程使用。

## 按设备签发 Linux 一次性安装命令

### 1. 控制端：生成并签发一次性链接

```bash
sudo device-bridge prepare lab-1 --platform linux            # 普通模式：专用账号，无 sudo
sudo device-bridge prepare lab-1 --platform linux --admin    # 管理员模式：专用账号获得免密 sudo
sudo device-bridge enroll lab-1 --ttl 1800
```

- `--admin` 表示授予该专用账号免密 sudo，等同于授权远程完全控制该设备，不是沙箱。
- `enroll` 启动一个一次性的 HTTPS 下载服务，并输出 JSON。Linux 字段为 `linux_root_shell`，形如 `curl -fsSk --pinnedpubkey 'sha256//…' 'https://<中继主机>:<端口>/<随机路径>' | sudo bash`。Windows 字段为 `windows_admin_powershell`（见下文 Windows 一节）。两条命令共用同一链接，只能使用其中一条。
- 链接特性：单次使用（下载一次后服务即退出）；TLS 固定公钥（pinned SPKI，`curl --pinnedpubkey`）；路径为随机 token；到 TTL 过期（60–3600 秒，默认 1800 秒）后自动失效；端口位于控制端 24400–24499。
- 把 `linux_root_shell` 整行粘贴到目标设备上，由具有 sudo 权限的普通用户执行。**链接即凭据，视同密钥保管**：谁拿到链接且在有效期内下载，谁就能把该设备接入为这个专用账号。

### 2. 备选：离线拷贝安装器

若目标设备不能访问控制端的 24400–24499 端口，可改用离线安装器：

```bash
# 控制端：安装器位于状态目录的 bundles 下
/var/lib/device-bridge-controller/bundles/lab-1-linux-onboarding.sh

# 设备：拷贝到本机后以 root 执行，完成后立即删除
sudo bash lab-1-linux-onboarding.sh
rm -f lab-1-linux-onboarding.sh
```

安装器内含该设备的私钥，应通过可信私有渠道传送，用完即删。

### 3. 验证与日常使用

```bash
sudo device-bridge status lab-1
sudo device-bridge exec lab-1 --script 'uname -a; id; systemctl is-active device-bridge-tunnel'
sudo device-bridge push lab-1 ./hello.txt /var/lib/device-bridge/home/workspaces/hello.txt
sudo device-bridge pull lab-1 ./result.txt /var/lib/device-bridge/home/workspaces/result.txt
```

`status` 分别报告隧道是否监听、是否收到 SSH 响应、是否通过登录并运行探针。只有 `command_verified` 为 true 才表示端到端可用。控制端状态目录为 root 私有，因此命令需要 sudo。

### 4. 设备端做了什么

- 创建专用的锁定账号 `wdb<10 位十六进制>`，主目录 `/var/lib/device-bridge/home`，工作区 `/var/lib/device-bridge/home/workspaces`。
- 启动专用 sshd，**只监听 127.0.0.1:22122**，只允许该专用账号，禁用密码、转发和 root 登录。
- 两个 systemd 单元：`device-bridge-sshd.service`、`device-bridge-tunnel.service`。隧道主动反向连接 中继主机 的 `wdb-relay` 账号，在控制端 127.0.0.1:23000–23999 中分配一个专属端口。
- 若系统未安装 OpenSSH 服务端，则通过发行版包管理器安装 `openssh-server`；若是新装的，安装器会禁用系统 `ssh`/`sshd` 服务，不开放任何公网端口。原本已有的系统 sshd 保持原样。
- **不修改**系统 `sshd_config`、防火墙、路由、代理、睡眠设置、PAM、已有用户和已有 `authorized_keys`。

### 5. 卸载与吊销

```bash
# 控制端：立即切断访问
sudo device-bridge revoke lab-1
# 设备端：删除服务、账号、密钥和程序
sudo /opt/device-bridge/uninstall.sh [--yes] [--purge-workspaces]
# 控制端：删除该设备的控制端状态，之后可复用同一名称
sudo device-bridge forget lab-1
```

- `revoke` 会拒绝未来连接，并关闭该设备当前的监听进程；必须先 revoke，才能 forget。
- 卸载默认保留工作区（`/var/lib/device-bridge/home`），加 `--purge-workspaces` 才删除。卸载不会卸载 OpenSSH 软件包。若安装时禁用了新装的系统 SSH，卸载后保持禁用，并会打印提示。
- 设备端诊断（只读，不输出私钥）：`sudo /opt/device-bridge/diagnose.sh`。

### 6. 环境要求

- 设备：systemd（需存在 `/run/systemd/system`）、root 或 sudo、可访问 中继主机 的出站 TCP 22 端口（隧道）；首次注册还需出站 TCP 24400–24499（一键链接下载）。
- 控制端：Python 3.10+、OpenSSH、iproute2、systemd、openssl。

## 无脑使用：Windows 端只有三步

1. 向控制端管理员索取**这台设备专属的接入 ZIP**，解压到本地磁盘。
2. 双击 `Setup-Windows.cmd`，允许 Windows 的管理员提示。
3. 保持电脑开机联网，让控制端执行 `device-bridge status 设备名` 做端到端验证。

Windows 也可以使用一键链接：控制端执行 `sudo device-bridge enroll 设备名` 后，把输出的 `windows_admin_powershell` 整行粘贴到 cmd、Windows PowerShell 或 PowerShell 7（Windows Terminal）中运行，安装器会先下载并校验该设备的 ZIP，再启动 `Setup-Windows.cmd`（会出现 UAC 提示）。该行形如 `powershell.exe ... -EncodedCommand <Base64>`，无论粘贴到哪个 shell，都在 Windows PowerShell 5.1 中执行：证书固定校验依赖它，PowerShell 7 无法运行该回调。要审阅脚本内容，可在 PowerShell 中执行 `[Text.Encoding]::Unicode.GetString([Convert]::FromBase64String('<Base64>'))`。链接同样是一次性的，并受过期时间限制。

安装器会等待提权后的安装进程结束，并检查退出码。成功后才删除本次解压目录；失败时会报告并保留私有安装文件供重试，处理后应及时删除其中的设备密钥。双击 `.cmd` 时仍保留结束暂停；一键链接使用 `--no-pause`，不会无人值守卡在“按任意键”。

修复不追溯修改已经导出的旧 ZIP；请使用 0.2.2 或更新版本生成的接入包。不要为了更新安装器而擅自吊销正在使用的设备身份。

安装后不用保持终端打开；无需在 Windows 登录 GitHub 或 AI 账号。OpenSSH 依赖默认按上述 auto 策略处理。显式选择 system 模式才会通过 Windows 可选功能补齐缺失组件，这种模式需要 Windows Update 可用；要求重启时，重启后再次运行同一安装器。

**GitHub 的源码 ZIP 不是设备接入包。** 源码不包含任何接入凭据，直接运行会明确提示缺少 `device.json`。每台设备必须分别生成包；不要把同一个包安装到两台电脑。

Windows 端当前仍使用 `%ProgramData%\WindowsDeviceBridge`、计划任务 `WindowsDeviceBridge` 与标记 `WindowsDeviceBridge:v1`；Linux 端使用标记 `DeviceBridge:v1`。两者互不影响。

## 首次准备 中继控制端

先通过已认证的 GitHub 下载本私有仓库到 `/opt/device-bridge`，再执行：

```bash
sudo python3 /opt/device-bridge/bridge.py init-relay --host 192.0.2.20 --configure-sshd
sudo device-bridge prepare windows-main \
  --output $HOME/windows-main-onboarding.zip
```

`init-relay` 创建专用 `wdb-relay` 系统账号和受限公钥目录。显式加 `--configure-sshd` 时，在 sshd 配置末尾追加**只匹配此专用账号**的策略：仅公钥认证、仅反向转发、禁止本地转发/代理/PTY/隧道设备，`ForceCommand /usr/sbin/nologin`，并启用 ClientAlive 保活。它会先校验配置、对比 root/ubuntu 的有效策略未变、保存回滚文件，然后 reload SSH；**不 restart SSH、不改已有账号密钥、不关闭现有隧道**。策略已经就绪时不重复修改；不加此参数则只检查并拒绝不安全的现有策略。

若已有 Match 规则冲突、GatewayPorts 不是 `no`、配置是符号链接、没有可 reload 的 systemd SSH 服务，程序会拒绝继续，不擅自放宽。回滚原件保存在控制端状态目录 `/var/lib/device-bridge-controller` 的 `sshd_config.before-device-bridge`，它是安全回滚文件，不应随普通缓存删除。此文件是历史原件，之后若有其他 SSH 改动，不要直接覆盖恢复，应只移除项目标记块并再次校验/reload。

可选便捷入口（仅创建指向该脚本的链接，`windows-bridge` 为兼容别名）：

```bash
sudo chmod 755 /opt/device-bridge/bridge.py
sudo ln -s /opt/device-bridge/bridge.py /usr/local/bin/device-bridge
sudo ln -s /opt/device-bridge/bridge.py /usr/local/bin/windows-bridge   # 兼容别名，可选
```

默认使用普通 Windows 专用账号；它能读写项目工作区并运行开发任务，但不能管理所有系统设置。**确实需要系统管理员权限时**，生成包时显式加 `--admin`：

```bash
sudo device-bridge prepare windows-admin \
  --admin --output $HOME/windows-admin-onboarding.zip
```

普通模式不会隐式提升。管理员模式相当于授权远程控制该电脑，不是沙箱。包会明确标注该权限；首次运行 Setup 仍需用户批准 UAC。修改已安装身份的权限模式需要显式卸载/重新配对。

## 架构与隔离

```text
ChatGPT / Claude / Codex Web
        │  已授权的 MemoryBridge ssh_exec / 中继主机 终端
        ▼
中继主机：device-bridge（设备目录、控制密钥、固定主机公钥）
        │  127.0.0.1:23000–23999，每台独立端口
        ▼
设备主动建立反向 SSH → 本机 127.0.0.1:22122
        │
        └─ 设备原生 SSH → 原生 shell / PowerShell / 编译器 / 本地文件
```

- 三套独立身份：设备隧道密钥、设备 SSH 主机密钥、中继控制端登录密钥。
- 控制端登录私钥**绝不放进设备包**；设备包不含 GitHub/MCP/OAuth 凭据。
- 双向校验 SSH 主机公钥，禁止 `StrictHostKeyChecking=no` 和自动接受未知主机。
- 每个隧道密钥只能监听一个指定的 中继主机 回环端口，不能开 shell、代理、PTY、其他反向端口或本地转发。
- 设备端使用独立的 sshd 配置，不覆盖系统 sshd 配置、默认 shell、已有 authorized_keys、RDP、防火墙策略、代理或路由。
- 若 Windows 安装 Microsoft 可选功能新建了默认入站 22 端口防火墙规则，安装器会禁用**新建的那一条**；已有规则不动。Linux 端若新装了系统 sshd，则禁用该服务而不开放端口。
- Windows 新增一个 SYSTEM 计划任务、一个专用账号及 `%ProgramData%\WindowsDeviceBridge`；使用独立版时另有按设备隔离的 `%ProgramFiles%\DeviceBridgeOpenSSH` 程序目录，卸载只清理本设备拥有的副本；Linux 只新增两个 systemd 单元、一个专用账号及 `/etc/device-bridge`、`/opt/device-bridge`、`/var/lib/device-bridge`。SYSTEM 守护进程不是默认远程登录身份；登录权限由普通/管理员模式决定。
- 不修改休眠设置。关机、休眠、断网期间不可用；重启后计划任务或 systemd 单元启动并重连。

## 日常管理

```bash
device-bridge list
device-bridge status windows-main
device-bridge exec windows-main --script 'Get-ComputerInfo | Select-Object WindowsProductName,OsVersion'
device-bridge exec windows-main --script 'Get-Service | Where-Object Status -eq Running | Select-Object -First 20'
device-bridge exec windows-main --script-file ./job.ps1 --timeout 300
device-bridge push windows-main ./hello.txt C:/ProgramData/WindowsDeviceBridge/workspaces/hello.txt
device-bridge pull windows-main ./result.txt C:/ProgramData/WindowsDeviceBridge/workspaces/result.txt
```

命令确实在设备本机执行，消耗设备的 CPU/内存；不是在 中继主机 的挂载目录里假装远程执行。Windows 计划任务以正常优先级运行（不是任务计划程序默认的“低于正常”），远程命令继承该优先级。开发依赖仍需按任务安装到设备。SSH 会话与交互桌面环境可能不同，Visual Studio 开发环境、用户目录、PATH 需显式选择。

Windows 的 `push`/`pull` 远端路径写 `C:/...` 或 `C:\...` 均可，控制端会转换成 Win32-OpenSSH SFTP 所需的 `/C:/...` 绝对路径；不带盘符的路径相对于该专用账号的用户目录。

PowerShell 使用 UTF-16LE `EncodedCommand`，输出采用 UTF-8，适配中文和引号。命令带 `-OutputFormat Text` 并关闭进度显示，警告和进度不会以 `#< CLIXML` 形式混入 stderr；警告出现在 stdout 中，以 `WARNING:` 开头。超过 Windows `cmd.exe` 安全命令行长度的脚本会被拒绝：用 `push` 上传 `.ps1` 后调用其路径。Linux 设备的 `exec` 以 bash 执行脚本。默认超时 120 秒，最长 3600 秒；输出最多 1MiB，超时返回 124，超量返回 125。**超时断开 SSH 不保证设备上的所有后代进程都停止**，长任务请使用显式计划任务/systemd 单元并记录进程状态。

`status` 分开报告：①端口是否监听；②是否收到 SSH 响应；③是否通过登录并成功运行专用探针。不把“端口通”说成“登录成功”，也不把“认证失败”直接说成“设备离线”。SSH 退出码 255 既可能是连接错误，也可能是远端程序主动返回，需结合探针判断。

## 接入 MemoryBridge 凭据库：所有 MCP 客户端都能维护设备

`prepare` 成功后会**自动**把这台设备登记为 MemoryBridge 凭据库里的一条 `ssh_exec` 凭据，别名为 `device-<名字>-<linux|windows>`。凭据内容是 controller 的专属登录私钥、回环端口和固定的设备主机指纹，不会暴露给客户端。之后，任何已授权使用你 MemoryBridge 的客户端（claude.ai、ChatGPT、Codex、Claude Code……）都可以直接操作这台设备：

```json
{"alias": "device-lab-1-linux", "parameters": {"command": "uname -a; df -h /"}}
```

- Linux 设备上命令由 bash 执行。Windows 设备默认 shell 是 cmd.exe，要运行 PowerShell 请写成 `powershell -NoProfile -Command "..."`。
- MemoryBridge 容器使用 host 网络，与 controller 一样经 `127.0.0.1:<反向端口>` 连接设备，不需要重启或修改 MemoryBridge。
- 单条命令最长 16 KiB，输出有上限；传大文件仍请使用 `device-bridge push/pull`。
- 手动管理：`device-bridge vault-register NAME`（补登记，或重新登记）、`device-bridge vault-unregister NAME`。不想登记就在 prepare 时加 `--no-vault`。
- `revoke` 会同时删除这条凭据，`forget` 也会确认它已删除。`device-bridge list` 会显示每台设备对应的凭据别名。
- 凭据库所在容器默认是 `memorybridge`，可以用环境变量 `DEVICE_BRIDGE_VAULT_CONTAINER` 改。

也可以经由 `relay-ssh` 凭据调用 controller 本身，例如 `/usr/local/bin/device-bridge exec NAME --encoded-script BASE64`（BASE64 是脚本的 UTF-8 编码）。

## 可选：独立 MCP 设备入口与短 Skill

Device-Bridge 可在控制端额外提供独立 MCP，帮助新会话发现设备，无需重装 Windows/Linux 设备，也不改变 MemoryBridge。它只有两个只读工具：

- `device_bridge_list(query, platform)`：按名称、凭据别名或 Windows/Linux 筛选已登记设备。
- `device_bridge_usage(device_name)`：返回准确的 MemoryBridge 别名、`credential_use` / `ssh_exec` 示例和平台 shell 指引。

实际命令仍由已授权的 MemoryBridge `credential_use` 执行；Windows 默认是 cmd.exe，PowerShell 需显式调用。列表只表示登记状态，`connection_state: not_checked` **不表示在线**。已取得准确别名时无需读取整个凭据列表；别名失效时再用 `credential_list` 核对。

控制端只需配置一次。`device_mcp_server.py` 以专用非 root 用户运行，只读取 `/var/lib/device-bridge-mcp/catalog.json` 的脱敏快照，不读取控制器状态、设备密钥或 MemoryBridge 凭据库。控制器在登记、撤销和凭据变更后原子刷新快照，也可手动执行 `sudo device-bridge export-mcp-catalog`；没有导出配置时，原有控制器行为不变。

部署使用 [systemd 单元](deploy/device-bridge-mcp.service)、[nginx 路由](deploy/nginx-mcp.conf) 和可选的 [OAuth 配置脚本](deploy/provision-mcp-auth.py)：

1. 创建不可登录的系统用户 `device-bridge-mcp`，把 `device_mcp_server.py`、`device_catalog.py`、`requirements-mcp.txt` 放在 root 拥有、该用户可读的 `/opt/device-bridge-mcp`。以 root 设置 `umask 022`，再用 `python3 -m venv /opt/device-bridge-mcp/venv` 创建环境，并用该环境的 `python -m pip install -r /opt/device-bridge-mcp/requirements-mcp.txt` 安装可选依赖。所用 Python 的真实路径也必须允许服务用户访问，不能位于 `/root`；运行目录保持 root 可写、服务用户可读和遍历。设备安装器与标准库控制器无需这些依赖。
2. 创建 `/var/lib/device-bridge-mcp`，属主 `root:device-bridge-mcp`、权限 `0750`。在 root 私有控制器目录创建 `0600` 的 `mcp-export.json`，内容为 `{"output":"/var/lib/device-bridge-mcp/catalog.json"}`，然后执行 `sudo device-bridge export-mcp-catalog`。
3. 配置 `/etc/device-bridge-mcp/config.json`（root 拥有、`0600`），包含 `public_url`、`issuer`、`introspection_endpoint`、`introspection_client_id`、`introspection_client_secret`、非空 `allowed_subjects`、`catalog_path`；默认仅监听 `127.0.0.1:18767`。`public_url` 和 `issuer` 必须为 HTTPS，内部 introspection 可用明确的回环 HTTP 地址。不要把真实密钥放进仓库或客户端配置。

使用 Keycloak 时，可在**验证 OAuth 数据库的原生备份后**，运行下面的适配脚本生成该配置。它新增独立的 `devices` 可选 scope、资源 audience 和 introspection 客户端，不修改 MemoryBridge 服务或已有客户端的权限。其他部署应按自己的 OAuth 服务配置，不直接套用脚本中的容器和 realm 名称。

```bash
sudo python3 deploy/provision-mcp-auth.py --public-url https://YOUR_DOMAIN/device-bridge/mcp
sudo install -m 644 deploy/device-bridge-mcp.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now device-bridge-mcp.service
```

在已有 HTTPS server 块加入 `deploy/nginx-mcp.conf`，通过 `nginx -t` 后 reload。精确路径 `/device-bridge/mcp` 和 `/.well-known/oauth-protected-resource/device-bridge/mcp` 与私有安装入口并存。服务用 systemd `LoadCredential` 读取秘密，OAuth 同时校验 issuer、资源 audience、`devices` scope、有效期和允许的用户；没有匿名或静态 token 降级模式。

客户端还需连接并启用这个 MCP、完成 OAuth，同时启用 MemoryBridge。仓库的 [轻量插件](plugin/device-bridge) 将 MCP 声明与一份 [短 Skill](plugin/device-bridge/skills/device-bridge/SKILL.md) 放在一起；自部署时修改其中的服务 URL。Skill 只说明何时发现设备、如何复用准确别名，不要求重复添加长篇全局规则。入口能改善发现与正确调用，不能保证每个客户端或每次会话都自动调用。

## 诊断、卸载和吊销

- Windows：双击 `Diagnose-Windows.cmd`，输出本地任务状态、监听状态和最近日志，不输出私钥。
- Windows：双击 `Uninstall-Windows.cmd` 并输入 `YES`，只移除本项目任务、带匹配标记/SID 的账号、密钥、程序和日志。**保留 workspaces、用户配置文件和 Microsoft OpenSSH**。卸载会停止该专用账号的残留进程。
- Linux：`sudo /opt/device-bridge/diagnose.sh` 输出安装记录、单元状态、回环端口监听情况和最近日志，不输出私钥。`sudo /opt/device-bridge/uninstall.sh [--yes] [--purge-workspaces]` 卸载，细节见上文“接管新 Linux 设备”。
- 中继主机：`device-bridge revoke 设备名` 删除此设备的隧道授权，并尝试关闭此设备当前监听的 sshd 会话；其他设备不受影响。确认设备已卸载后，再执行 `device-bridge forget 设备名` 删除控制端状态，名称方可复用。不要只删 ZIP 或安装器就认为凭据已吊销。

若一次卸载涉及远程工作区，先取回资料：删除专用账号不会删除工作区，但原账号 SID 的权限需由管理员重新分配。无需继续使用 OpenSSH 时，可在确认无其他用途后自行卸载 Windows 可选功能；本卸载器不会擅自处理它。

## 密钥包与数据保留

运行数据：`/var/lib/device-bridge-controller`，root 私有权限；不要放进仓库。设备包（Windows ZIP、Linux 安装器）含此设备的私钥，应通过可信私有渠道发送，安装后及时从下载目录、聊天附件和控制端导出目录清除；不要上传到 GitHub（即使私有）或公开下载站。

包的“七天内安装”检查只是安装器的防误用限制，**不是服务器侧密钥到期**。已经拿到包的人仍可能使用其密钥，所以包泄露后必须 `revoke` 并换新身份。删除旧包不会断开已安装设备，吊销密钥则会。一键链接同样视为凭据：它在过期或被下载一次后失效，但在此之前应只发给设备的所有者。

Windows 守护日志按约 1MiB、3 份轮转；OpenSSH 日志在对应子进程重新启动前轮转，不为日志轮转强行断开活跃命令。长期不重启时，OpenSSH 日志可能超过此阈值，需在首台 Windows 实机观察。控制端不持久保存远程命令内容或输出。

## 验证与 CI

```bash
python3 -m venv .venv-mcp
.venv-mcp/bin/python -m pip install -r requirements-mcp.txt
.venv-mcp/bin/python -m unittest discover -s tests -v
# 未安装可选 MCP 依赖时仍可验证控制器；MCP 测试会明确跳过。
python3 -m unittest discover -s tests -v
python3 -m py_compile bridge.py bootstrap.py launchers.py windows_bootstrap.py device_catalog.py device_mcp_server.py deploy/provision-mcp-auth.py
ruff check bridge.py bootstrap.py launchers.py windows_bootstrap.py tests
shellcheck -x linux/*.sh
pwsh -NoProfile -File scripts/Parse-PowerShell.ps1
```

Linux 上可通过 `DEVICE_BRIDGE_TEST_PWSH=/path/to/pwsh` 启用 PowerShell 真实语法解析和隔离 mock 行为测试。这不等于 Windows UAC、ACL、可选功能和计划任务的实机验收。

仓库根目录的 CI 同时覆盖 Linux 和 Windows。

测试可在 Linux 上验证控制端、包完整性、密钥隔离、输入校验、超时/输出上限。以 root 运行时，额外启动仅监听回环地址的临时 sshd，验证真实反向转发、受限隧道身份、主机公钥拒绝和在线吊销；不修改真实 SSH 配置/账号/授权。非 root 或缺少 sshd/ss 时，这些集成测试会明确跳过。

PowerShell 语法解析和 shellcheck 不等于设备安装成功；UAC、ACL、LocalAccounts、OpenSSH foreground、断网/休眠/重启恢复，以及 Linux 各发行版的包安装与 systemd 行为，都需在真实设备上验收后才能确认。不得以本地测试冒充这些验收。

## 官方参考

- [Microsoft OpenSSH for Windows](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_install_firstuse)
- [Windows OpenSSH 配置](https://learn.microsoft.com/en-us/windows-server/administration/openssh/openssh_server_configuration)
- [OpenSSH authorized_keys 限制](https://man.openbsd.org/sshd.8#AUTHORIZED_KEYS_FILE_FORMAT)
- [systemd.service(5)](https://www.freedesktop.org/software/systemd/man/systemd.service.html)
