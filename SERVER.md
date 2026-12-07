# Interlace 服务器

Interlace 既是这个项目，也是跑这个项目的那台机器（主机名 `Interlace`，`ssh interlace`）。它接在电视上：Incandenza 的 iPhone 和 Apple Watch 客户端通过 API 控制 aria2 下载，再用 Kodi 在电视上播放；Apple Watch 的请求通过 iPhone 转发。项目功能见 [README.md](README.md)，这份文档记录**机器本身**：硬件、服务，以及仓库以外在系统上加过的东西和原因。

## 硬件与系统

- **MacBook Air 2020 Intel（MacBookAir9,1，带 T2 芯片）**，最后一代 Intel 款。一直插着电源，没有智能插座或定时断电。
- **必须用 65 W 的笔记本充电器**：之前插的是一个单口手机充电器，上面标着 10 W 和 20 W。插到 m4p 上读出来，它只有 5 V/3 A 和 9 V/2.77 A 两档，最多 25 W（`ioreg -rn AppleSmartBattery` 里的 `AdapterDetails`），m4p 插着它也在掉电。在这之前它一直撑得住，电池停在 97% 不动；2026-10-19 00:15 左右开始供电跟不上，电池以约 1.4 W 一直掉电。那一刻前后没有装软件，没有新服务启动，CPU 负载也一直在 1% 左右。2026-10-19 22:15 电量耗光后关机，内核和 journal 都没留下记录。表现和死机一样：插着它长按电源键也开不了机，换上 65 W 的充电器后马上就能开机充电。要确认是不是这个原因，看 `upower -i /org/freedesktop/UPower/devices/battery_macsmc_battery`：插着电时 `state` 应该是 `charging` 或 `fully-charged`。没有 typec，读不到 PD 协商出的功率。
- Ubuntu 26.04 + t2linux 内核（`linux-t2`，来自 AdityaGarg8/t2-ubuntu-repo），2026-12-07 起是 7.3.8，7.0.10 留在 GRUB 的 Advanced 菜单里备用。从 7.3 起 T2 驱动换了名字：`apple-bce` 拆成 `t2bce_*`（键盘、触控板、内置音频），`applesmc` 换成 `macsmc_*`，电源从 `BAT0`、`ADP1` 变成 `macsmc-battery`、`macsmc-ac`。它们都按 PCI alias 自动加载，`/etc/modules-load.d/` 里不用写。
- 电视通过 USB-C 转 HDMI 连接，插哪个 USB-C 口决定它在 DRM 里是 **DP-2**（TC1）还是 **DP-3**（TC2），2026-12-07 起在 DP-2。转接头只给 DP 2 lane，最高 3840x2160@30。`HDMI-A-1` 永远是 disconnected，这是正常的。
- 项目目录：`/home/ding/Interlace`。与 Mac、GitHub 之间用 `npm run sync` 同步（见 `scripts/sync.sh`）。

## 服务

| 服务 | 类型 | 作用 |
|---|---|---|
| `interlace.service` | 用户服务（开启了 linger） | 后端，uvicorn :8000 |
| `aria2.service` | 用户服务 | 下载 |
| `interlace-kodi-desktop.service` | 用户服务，挂在 `graphical-session.target` 上 | Kodi（Wayland，全屏在电视上），Web/JSON-RPC 在 :8080 |
| GDM 自动登录 `ding` | `/etc/gdm3/custom.conf` | 开机后自动进 GNOME，Kodi 才会跟着启动 |
| `interlace-uptime-reboot.timer` | 系统服务 | 见下文“定时重启” |
| `interlace-local-rescue.service` | 系统服务 | 本机按 Ctrl+Alt+K 显示/隐藏 Kodi，断网时也能用 |
| `interlace-tv-mode-guard.timer` | 系统服务 | 电视掉出 4K30 时自动拉回，见下文“电视固定 4K30” |

重启后端：`XDG_RUNTIME_DIR=/run/user/1000 systemctl --user restart interlace`

### 谁能访问

后端监听所有网卡，家里 LAN 可直接访问，也接受主机名。除 Kodi 回环 relay 外，每个 API（包括 `/api/health`）都要求 `Authorization: Bearer <key>`；有效设备密钥即可访问，不再检查来源网络、Host 或 `X-Incandenza`。缺少、未知或已撤销的密钥统一返回 401 和 `{"detail": "device key required"}`。

设备表默认是 `~/.config/incandenza/devices.toml`，可用 `INCANDENZA_DEVICES` 指定路径。只存设备名、密钥的 SHA-256 和 admin 标记，由 Incandenza hub 的 add/revoke 命令管理。后端启动时读取，文件 mtime 改变后重读；移除设备后，下一个请求即被拒绝。设备表缺失或无效时拒绝所有密钥。本机 `doctor.py` 不持有密钥，探测 `/api/health` 收到 401 也视为服务存活。

Kodi 获取的 `GET` / `HEAD /api/stream/relay/{token}` 不需要设备密钥，但只接受回环地址连接；`STREAM_RELAY_BASE_URL` 保持 `http://127.0.0.1:8000`。

## 片库数据、TMDB token 和 ffprobe

- **数据**：`DATA_DIR` 默认 `~/.local/share/interlace`，里面是 `library.db`（TMDB 匹配、季、集、进度、媒体探测、手动匹配、已看书架）和 `art/`（海报、背景图、logo、人物头像、剧照，拉过一次就缓存）。
- **看过和删除**：后端从不自己删文件，只有客户端调 `DELETE /api/catalog/title` 才删。删掉看过的片子后，记录留在 `library.db` 的 `watched` 表里，海报等图片也留着。删了什么看 `journalctl --user -u interlace | grep Deleted`。
- **TMDB**：`TMDB_TOKEN`（TMDB API Read Access Token）在 `~/Interlace/.env`；没有它片库照样返回解析出的名字，只是没有图。`TMDB_LANGUAGE` 默认 `en-US`。客户端从不直连 TMDB。
- **ffprobe**：后端用的是 `backend/.runtime/ffmpeg/usr/bin/` 里的 ffprobe，`LD_LIBRARY_PATH` 由后端自己设到那个 runtime 的库；探测在后台跑，同时两个，按路径、大小和 mtime 缓存。
- **部署后端改动**：在 interlace 的 `~/Interlace` 里 `git pull --ff-only`，然后 `systemctl --user restart interlace.service`；改动碰到 `library.db` 的 schema 时，先备份它。

## 定时重启（`interlace-uptime-reboot`）

**为什么需要这个看起来很奇怪的重启：** 这台 T2 MacBook Air 在 Linux 下只要连续开机满 **5 天（432000 秒）** 就会被硬复位。重启前的 journal 里没有关机记录，也没有 kernel panic，pstore 是空的，下次开机 fsck 要修复文件系统日志。2026 年 9 月的记录显示，每次重启前的开机时长都在 431693 到 431984 秒之间，一次都没漏过。

- 原因（2026-12 查明）：T2 每 432000 秒复位一次内置键盘/触控板的 USB 设备（VHCI port 5），复位不止一次，10 天时还会再来。旧驱动 `apple-bce` 在原子上下文里同步等 bridgeOS 取消 URB，于是跟 T2 失步（`bce-vhci: Possible desync, cmd cancel timed out`），接着 T2 把整机断电。不是 SMC 看门狗：`OSWD`/`NATi` 是 16 位秒数，装不下 5 天；也不是计数器回绕。Boot Camp 下同样有这个事件，只是表现成键盘触控板失灵。来源：[doemefu/homelab#102](https://github.com/doemefu/homelab/issues/102)、[t2linux/kernel#38](https://github.com/t2linux/kernel/issues/38)、[t2linux/T2-Debian-and-Ubuntu-Kernel#241](https://github.com/t2linux/T2-Debian-and-Ubuntu-Kernel/issues/241)。
- 新驱动 `t2bce`（7.3 内核起替代 `apple-bce`）把这次复位当成一次普通的重新识别处理掉。MacBookPro15,1 上有人用它连过了两次 5 天；MacBook Air 9,1 还没人报告过。interlace 的旧日志里没留下最后几行：journald 默认 5 分钟才落一次盘，最后一条停在复位前一两分钟。
- 被这个复位断电后，机器停在开机选择界面，要有人在跟前选启动盘才会开机（2026-09 两次都停了好几天）。

**做法：** 每天 04:30 检查一次，开机超过 3.5 天（302400 秒）就执行一次正常的 `systemctl reboot`。这样重启总落在开机后第 4 天的凌晨，永远到不了 5 天的硬复位。重启后，自动登录、Kodi、后端和 aria2 都会自己起来。

- 脚本：`scripts/interlace-uptime-reboot.sh`，安装后在 `/usr/local/bin/`。支持 `DRYRUN=1` 和 `THRESHOLD=` 两个环境变量。
- 安装：`sudo scripts/install-uptime-reboot.sh`
- 查看：`systemctl list-timers interlace-uptime-reboot.timer`、`journalctl -t interlace-uptime-reboot`
- **进行中的实验（2026-12-08 起）**：验证 `t2bce` 能不能连过 5 天和 10 天两个关口。12-08 04:30 手动重启一次，两个关口分别落在 12-13 和 12-18 的 04:30 左右。实验期间两个临时 drop-in：`/etc/systemd/system/interlace-uptime-reboot.service.d/t2bce-test.conf`（`THRESHOLD=950400`，11 天兜底）和 `/etc/systemd/journald.conf.d/t2bce-test.conf`（`SyncIntervalSec=15s`）。看结果：`uptime` 超过 432000 秒就是过了第一关；`journalctl -k -b | grep -i -E "port 5|t2bce|vhci"` 看复位那一刻；如果出现新的一次开机并且上一次没有正常关机，就是没扛住。实验结束删掉这两个 drop-in。
- 确认 `t2bce` 能连过 5 天和 10 天两个关口之后，这套定时重启就整个拆掉：`sudo systemctl disable --now interlace-uptime-reboot.timer`，再删掉脚本、安装脚本和这一节。

## 其它系统改动

- **显示管理器只能是 gdm**：自动登录 `ding` 写在 `/etc/gdm3/custom.conf`，Kodi 跟着 GNOME 会话起来。debconf 的 `shared/default-x-display-manager` 钉在 `gdm3`，机器上不装别的显示管理器。
  - 起因：2026-05-26 试装过 lightdm，debconf 一直记着它。2026-12-05 unattended-upgrade 升级 gdm3 时，安装脚本按这条记录把 `display-manager.service` 指向了 lightdm；12-07 04:30 定时重启后停在 lightdm 登录界面，Kodi 没起来，也没有任何东西报错。12-07 切回 gdm 并卸掉 lightdm。Incandenza hub 现在会在登记过的端口连续两次检查都不在时推送提醒。
- **旧的独占 GBM Kodi**（系统服务 `kodi.service`、`scripts/install-display-fix.sh`、`kodi-wait-for-display.sh`、`kodi-display-heal.sh`，以及 udev 规则 `99-kodi-display-hotplug.rules`）：已经停用，现在改用 GNOME 桌面里的 Kodi。`kodi.service` 和 `gdm.service` 互斥，别同时启用。
- **充电上限 80%**：`/etc/udev/rules.d/90-interlace-charge-limit.rules` 在 `macsmc-battery` 出现时往 `charge_control_end_threshold` 写 80（7.3 内核起才有这个接口，SMC 接受 1–100）。电池过了 1000 次循环，健康度 78.5%（2026-12-07，1047 次），一直插着电停在高电量最伤电池。高于上限时 SMC 只停充，不放电，所以 hub 的掉电告警不会误报。安装：`sudo scripts/install-charge-limit.sh`（`LIMIT=` 可改）。
- **休眠被禁用**：`sleep` / `suspend` / `hibernate` / `suspend-then-hibernate` 这几个 target 都已 mask。
- **合盖熄屏**：`lid-monitor.service`（`/usr/local/bin/lid-backlight-monitor.sh`），合盖时把内屏背光关掉。
- **电视固定 4K30**：`~/.config/monitors.xml`（仓库副本 `scripts/monitors.xml`）给 DP-2、DP-3 各写了两份配置（合盖时只有电视；开盖时电视加上关掉的内屏），都是 3840x2160@30、缩放 1。GNOME 只在登录时读这个文件。
  - 起因：2026-11-01 04:30 重启时 DP 链路训练失败（内核报 `Can't reduce link training parameters after failure`，最近 11 次开机里有 5 次）。i915 把链路上限一路降到最低档，并把装不下的模式从列表里删掉，GNOME 只能选 1024x768。这个上限只有物理重插转接头、或往 debugfs 的 `i915_dp_force_link_rate` 写 `auto` 才会恢复；恢复之后 GNOME 也不会自己换回来。
  - `interlace-tv-mode-guard.timer`（`scripts/interlace-tv-mode-guard.py`，装在 `/usr/local/libexec/`）开机 90 秒后起每 2 分钟检查一次。电视不在 monitors.xml 写的模式时，它写 `auto` 解除降速，在 sysfs 里把接口 off 再 detect（单写 detect 不发 hotplug，GNOME 不会重读模式列表），再让 GNOME 切回这个模式。没拉回来的话，下次间隔 4、8、10 分钟。
  - 安装：`sudo scripts/install-tv-mode-guard.sh`。日志：`journalctl -t interlace-tv-mode-guard`。模拟一次降速：往 `/sys/kernel/debug/dri/1/<DP-n>/i915_dp_force_link_training_failure` 写 `2`，再让 GNOME 换一次分辨率。
  - 要换分辨率就改 monitors.xml 里的每一份配置，否则守护会改回去。用 D-Bus 的 persistent 方式改会弹确认框，没人点的话 20 秒后就退回去。
- **内置喇叭**：`alsa_output.pci-0000_74_00.3.HiFi__Speaker__sink` 已取消静音、音量 100%，WirePlumber 按节点名记住。7.3 内核和 `apple-t2-audio-config` 0.5 之前它叫 `alsa_output.pci-0000_74_00.3.Speakers`；节点名变了，Bourne 配置里的 `[speech].sink` 要跟着改，不然 `pw-play` 会退回默认 sink（电视）。Bourne 用它播报布防状态；Kodi 走 HDMI，互不干扰。
- **T2 Wi-Fi 自愈**：`t2-wifi-selfheal.service`、`t2-wifi-selfheal-resume.service`（`/usr/local/sbin/t2-wifi-selfheal.sh`），用来修复 brcmfmac 网卡掉线。
- **avahi 只走 IPv4**：`/etc/avahi/avahi-daemon.conf` 里 `use-ipv6=no`、`publish-aaaa-on-ipv4=no`，`Interlace.local` 只解析到 `192.168.1.103`。
  - 起因：2026-11-13 22:15:45，网卡上的 IPv6 地址被撤掉又加回的同一秒，avahi 报 `Host name conflict, retrying with Interlace-2`，主机名变成 `Interlace-2.local`。局域网里没有第二台叫 Interlace 的机器；Bourne 的 HomeKit 广播用的是自己的主机名。Samba 广播的 `INTERLACE._smb._tcp` 仍指向 `Interlace.local`，iPad 上的 Infuse 从那以后连不上（`failed to open input stream`），服务本身都正常，直到 2026-11-16 重启 avahi。
  - 这块网卡的 IPv6 地址每周都会被撤掉再加回，临时地址每天轮换；avahi 现在不跟踪它们。
  - 再出现时：`journalctl -u avahi-daemon | grep "Host name"` 看当前名字，`sudo systemctl restart avahi-daemon` 恢复。
- **Kodi 本体**：自编译的 v21。JSON-RPC 不接受 `Player.Open {"item":{"file":…}}`，所以后端的 `kodi_client.play_file` 改用 playlist 按 position 播放。

## 电视没画面时的排查顺序

1. 长按电源键也开不了机：电池被耗光了，确认插的是 65 W 充电器（见“硬件与系统”），等几分钟再开机。能 ssh 时，用 `upower` 看插着电是不是还在掉电。
2. `uptime` / `journalctl --list-boots`：是不是刚被重启过？
3. `loginctl list-sessions`：seat0 上应该有 `ding` 的会话。只有 `gdm-greeter` 的话，说明卡在登录界面了，要检查自动登录。
4. `systemctl --user status interlace-kodi-desktop`
5. 上面都正常，再去看 `/sys/class/drm/card1-DP-*/status` 和 `~/.kodi/temp/kodi.log`。
6. 有画面但分辨率低：`journalctl -t interlace-tv-mode-guard` 看守护有没有动作、拉没拉回来；`journalctl -k -b | grep "link training"`；`sudo cat /sys/kernel/debug/dri/1/<DP-n>/i915_dp_force_link_rate`，带 `*` 的是当前链路速率。见“电视固定 4K30”。
