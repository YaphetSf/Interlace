# Interlace 服务器

Interlace 既是这个项目，也是跑这个项目的那台机器（主机名 `Interlace`，`ssh interlace`）。它接在电视上：Incandenza 的 iPhone 和 Apple Watch 客户端通过 API 控制 aria2 下载，再用 Kodi 在电视上播放；Apple Watch 的请求通过 iPhone 转发。项目功能见 [README.md](README.md)，这份文档记录**机器本身**：硬件、服务，以及仓库以外在系统上加过的东西和原因。

## 硬件与系统

- **MacBook Air 2020 Intel（MacBookAir9,1，带 T2 芯片）**，最后一代 Intel 款。一直插着电源，没有智能插座或定时断电。
- **必须用 65 W 的笔记本充电器**：之前插的是一个单口手机充电器，上面标着 10 W 和 20 W。插到 m4p 上读出来，它只有 5 V/3 A 和 9 V/2.77 A 两档，最多 25 W（`ioreg -rn AppleSmartBattery` 里的 `AdapterDetails`），m4p 插着它也在掉电。在这之前它一直撑得住，电池停在 97% 不动；2026-10-19 00:15 左右开始供电跟不上，电池以约 1.4 W 一直掉电。那一刻前后没有装软件，没有新服务启动，CPU 负载也一直在 1% 左右。2026-10-19 22:15 电量耗光后关机，内核和 journal 都没留下记录。表现和死机一样：插着它长按电源键也开不了机，换上 65 W 的充电器后马上就能开机充电。要确认是不是这个原因，看 `upower -i /org/freedesktop/UPower/devices/battery_macsmc_battery`：插着电时 `state` 应该是 `charging` 或 `fully-charged`。没有 typec，读不到 PD 协商出的功率。
- Ubuntu 26.04 + t2linux 内核（`linux-t2`，来自 AdityaGarg8/t2-ubuntu-repo），2026-12-07 起是 7.3.8，7.0.10 留在 GRUB 的 Advanced 菜单里备用。从 7.3 起 T2 驱动换了名字：`apple-bce` 拆成 `t2bce_*`（键盘、触控板、内置音频），`applesmc` 换成 `macsmc_*`，电源从 `BAT0`、`ADP1` 变成 `macsmc-battery`、`macsmc-ac`。它们都按 PCI alias 自动加载，`/etc/modules-load.d/` 里不用写。
- **T2 每 5 天复位一次键盘口**：每 432000 秒复位一次内置键盘/触控板的 USB 设备（VHCI port 5）。7.0 内核的 `apple-bce` 会因此跟 T2 失步，T2 随即把整机断电，机器停在开机选择界面，等人选启动盘（2026-09 两次都停了好几天）。`t2bce` 把它当成一次重新识别：2026-12-08 04:30 起连续开机 10 天，12-13 和 12-18 的 04:30:35 两次复位都只是 `usb 5-5` 重新枚举。所以 12-18 起不再定时重启。退回 7.0.10 的话断电会回来，当时每 3.5 天重启一次的脚本在提交 `73ef8f8` 里。来源：[t2linux/kernel#38](https://github.com/t2linux/kernel/issues/38)、[doemefu/homelab#102](https://github.com/doemefu/homelab/issues/102)。
- 电视通过 USB-C 转 HDMI 连接，插哪个 USB-C 口决定它在 DRM 里是 **DP-2**（TC1）还是 **DP-3**（TC2），2026-12-07 起在 DP-2。转接头只给 DP 2 lane，最高 3840x2160@30。`HDMI-A-1` 永远是 disconnected，这是正常的。
- 项目目录：`/home/ding/Interlace`，用 `scripts/deploy.sh` 部署，见“片库数据、TMDB token 和 ffprobe”。

## 服务

| 服务 | 类型 | 作用 |
|---|---|---|
| `interlace.service` | 用户服务（开启了 linger） | 后端，uvicorn :8000 |
| `aria2.service` | 用户服务 | 下载 |
| `interlace-kodi-desktop.service` | 用户服务，挂在 `graphical-session.target` 上 | Kodi（Wayland，全屏在电视上），JSON-RPC 在 127.0.0.1:9090 |
| GDM 自动登录 `ding` | `/etc/gdm3/custom.conf` | 开机后自动进 GNOME，Kodi 才会跟着启动 |
| `interlace-local-rescue.service` | 系统服务 | 本机按 Ctrl+Alt+K 显示/隐藏 Kodi，断网时也能用 |
| `interlace-tv-mode-guard.timer` | 系统服务 | 电视掉出 4K30 时自动拉回，见下文“电视固定 4K30” |

重启后端：`XDG_RUNTIME_DIR=/run/user/1000 systemctl --user restart interlace`

aria2 的配置是 `~/.aria2/aria2.conf`。`bt-save-metadata=true` 和 `bt-load-saved-metadata=true` 让它把磁力链接查到的种子存进下载目录，重启后直接读回来。没有这两行，aria2 重启后要重新去查，查到之前那个下载没有名字也没有文件，片子会先从片库里消失。

`aria2.service` 的 `RestrictAddressFamilies` 里要有 `AF_NETLINK`，aria2 解析域名要用它。
- 起因：2026-12-24 之前没有这一项，aria2 一个域名都解析不了（日志里是 `Name resolution for … failed:No address returned`）。磁力链接问不到 tracker，只能靠 DHT 碰，几分钟都没有名字；普通网址的下载直接失败。加上以后，磁力链接 2 秒就有名字。
- aria2 平时不记日志。要看它在做什么，用 RPC 的 `aria2.changeGlobalOption` 设 `log`（写到 `~/.aria2/` 下，它看不到 `/tmp`）和 `log-level=debug`，看完把 `log` 设回空的。

### 谁能访问

后端监听所有网卡，家里 LAN 可直接访问，也接受主机名。除 Kodi 回环 relay 外，每个 API（包括 `/api/health`）都要求 `Authorization: Bearer <key>`；有效设备密钥即可访问，不再检查来源网络、Host 或 `X-Incandenza`。缺少、未知或已撤销的密钥统一返回 401 和 `{"detail": "device key required"}`；认识的密钥既不是 admin、`services` 里也没有 `media` 时，返回 403 和 `{"detail": "service not granted"}`。

设备表默认是 `~/.config/incandenza/devices.toml`，可用 `INCANDENZA_DEVICES` 指定路径。只存设备名、密钥的 SHA-256、admin 标记、`services` 清单和这把钥匙是谁的（`person`），由 Incandenza hub 的 add/grant/revoke 命令管理。后端启动时读取，文件 mtime 改变后重读；移除设备后，下一个请求即被拒绝。设备表缺失或无效时拒绝所有密钥。本机 `doctor.py` 不持有密钥，探测 `/api/health` 收到 401 也视为服务存活。

Kodi 获取的 `GET` / `HEAD /api/stream/relay/{token}` 不需要设备密钥，但只接受回环地址连接；`STREAM_RELAY_BASE_URL` 保持 `http://127.0.0.1:8000`。

## 片库数据、TMDB token 和 ffprobe

- **数据**：`DATA_DIR` 默认 `~/.local/share/interlace`，里面是 `library.db`（TMDB 匹配、季、集、媒体探测、中文字幕从哪来是全家共用的；书签、字幕选择、上次和谁一起看按人存，人的 id 就是设备表里的钥匙名）和 `art/`（海报、背景图、logo、人物头像、剧照的缓存，可以随时清空，后端会重新拉）。`frames/` 是从视频里截的单张画面，留最近 200 张；`strips/` 是每个视频一张的预览图（60 格），电视和手机都没人在看时后台慢慢做，视频删了它跟着删。电视上正在看什么、谁在看也是 `library.db` 里的一行（`sitting`），后端或 Kodi 重启后接着记书签。
- **看过和删除**：后端从不自己删文件，只有客户端调 `DELETE /api/catalog/title`（整部）、`DELETE /api/catalog/file`（一个文件）或 `DELETE /api/catalog/subtitle`（一个字幕），或者取消一个还没下完的下载（`DELETE /api/downloads/{gid}`，连已经下到的一起删）才删。删掉片子后，每个看完过它的人在 `library.db` 的 `watched` 表里各留一条，海报等图片也留着。删了什么看 `journalctl --user -u interlace | grep Deleted`。
- **人**：设备表里带 `person` 的钥匙各是一个人，去掉 `person` 或删掉钥匙，那个人就不再出现，记录还在。分人之前的共用记录在 2026-12-22 归到了 `ding`。
- **TMDB**：`TMDB_TOKEN`（TMDB API Read Access Token）在 `~/Interlace/.env`；没有它片库照样返回解析出的名字，只是没有图。`TMDB_LANGUAGE` 默认 `en-US`。客户端从不直连 TMDB。后端在后台拉：启动时、有新文件时、以及每小时补一次没拉到的；正在播的季每天最多再问一次。
- **ffprobe 和 ffmpeg**：Ubuntu 的 `ffmpeg` 包（`sudo apt install ffmpeg`），跟系统一起更新；探测在后台跑，同时两个，按路径、大小和 mtime 缓存。
- **中文字幕**：视频下完、探测过以后，后台一个一个地给它们配中文字幕，先做最新的片子，有人在看也照做，费力的活都用 `nice` 19。中文先用片子自带的，再用跟它一起来的；都没有就到迅雷字幕库里找对得上的字幕组版本，再没有就让 Claude 翻译片子的原文台词（片子自己没有文本的，从迅雷字幕库或 OpenSubtitles 找；没标语言的，按 TMDB 的原始语言算）。做出来的都是双语，中文在上，原文在下，电视上中文大、原文小；中文漏掉的台词由 Claude 补上。文件是视频旁边的 `<视频名>.zh.srt`，这个名字被片子带来的字幕占了就用 `<视频名>.zh-Hans.srt`，从不覆盖别的文件。自带的中文已经是双语、是图形字幕，或者哪里都找不到原文的，就照原样显示。
  - 翻译经过 Incandenza hub：`~/Interlace/.env` 里的 `HUB_URL` 是它的地址，`HUB_KEY` 是这台机器的设备钥匙，`services` 里要有 `translate`。缺一个就不翻译，没有字幕组版本的片子一直等着。
  - `library.db` 的 `chinese` 表里每个视频一行：来源（`source`）、谁做的（`maker`）、哪个文件、什么时候做的、用的是片子自带的哪条中文（`own`，轨道号或文件）、为什么没有（`error`）、试过几次、哪些来源的被人删过（`refused`）。字幕组的删掉后换成翻译，翻译的删掉后就不再做，用自带中文做的删掉后照原样显示自带的。`subtitle_files` 表记着每个字幕文件是不是中文、是不是双语。
  - 字幕库或 hub 没应答，10 分钟后再试，字幕库三次都没应答就直接翻译；Claude 的额度用完，等到它恢复；没有台词可翻或者出了错，一天后再试，之后每次间隔翻倍。想马上再试，或者重做一个做好的：删掉 `chinese` 表里那一行（做好的连字幕文件一起删），再重启后端。
  - 做到哪了：`journalctl --user -u interlace -f | grep -E 'interlace\.(chinese|dialogue|fansubs|translator)'`。每个视频依次记下开始找、台词有几行、字幕组有没有对得上的、要翻几行，最后是来源和用时，或者为什么没有、推迟到几点。
  - 全部结果：`cd ~/.local/share/interlace && ~/Interlace/backend/.venv/bin/python -c 'import sqlite3; [print(*row, sep=" | ") for row in sqlite3.connect("file:library.db?mode=ro", uri=True).execute("SELECT source, maker, error, tries, refused, path FROM chinese")]'`
- **部署后端改动**：push 之后在 Mac 上跑 `scripts/deploy.sh`。它在 interlace 上 `git pull --ff-only`，按 `backend/uv.lock` 装依赖，装 `systemd/interlace.service`，重启后端，最后核对装好的包和锁文件一致。改动碰到 `library.db` 的 schema 时先备份它，两个人的书签只有这一份：
  `cd ~/.local/share/interlace && ~/Interlace/backend/.venv/bin/python -c 'import sqlite3, sys; sqlite3.connect("library.db").execute("VACUUM INTO ?", sys.argv[1:])' library.db.bak-$(date +%Y%m%d-%H%M%S)`

## 其它系统改动

- **显示管理器只能是 gdm**：自动登录 `ding` 写在 `/etc/gdm3/custom.conf`，Kodi 跟着 GNOME 会话起来。debconf 的 `shared/default-x-display-manager` 钉在 `gdm3`，机器上不装别的显示管理器。
  - 起因：2026-05-26 试装过 lightdm，debconf 一直记着它。2026-12-05 unattended-upgrade 升级 gdm3 时，安装脚本按这条记录把 `display-manager.service` 指向了 lightdm；12-07 04:30 定时重启后停在 lightdm 登录界面，Kodi 没起来，也没有任何东西报错。12-07 切回 gdm 并卸掉 lightdm。Incandenza hub 现在会在登记过的端口连续两次检查都不在时推送提醒。
- **充电上限 80%**：`interlace-charge-limit.service`（`scripts/interlace-charge-limit`，装在 `/usr/local/libexec/`）每分钟看一次 `macsmc-battery` 的 `charge_control_end_threshold`，不是 80 就写回去（7.3 内核起才有这个接口，SMC 接受 1–100）。电池过了 1000 次循环，健康度 78.5%（2026-12-07，1047 次），一直插着电停在高电量最伤电池。高于上限时 SMC 只停充，不放电，所以 hub 的掉电告警不会误报。安装：`sudo scripts/install-charge-limit.sh`（`LIMIT=` 可改）。
  - 起因：原来只在开机时由 udev 规则写一次。12-08 开机后它不知什么时候变回了 0，12-16 电池从 95% 充到 100%，日志里什么都没有；12-23 才发现。T2 每 5 天的复位不会动它（12-23 04:30:35 前后都是 80）。现在每次写回去都有记录：`journalctl -u interlace-charge-limit`。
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
- **Kodi 本体**：Ubuntu 的 `kodi` 包（21.3），跟系统一起更新。后端用一条到 127.0.0.1:9090 的连接发命令，也从它听 Kodi 播报的事件。这个端口由 Kodi 的设置打开：Settings > Services > Control > Allow remote control from applications on this system（`services.esenabled`）；对其它机器开放的那一项（`services.esallinterfaces`）保持关。后端不用 Kodi 的 Web 服务器。
  - 倍速：Kodi 只在“将播放同步到显示”（`videoplayer.usedisplayasclock`）打开时才肯变速。这一项由后端管，只在变速时打开，不要手动开着：开着时打开的片子会改用显示器的时钟。

## 电视没画面时的排查顺序

1. 长按电源键也开不了机：电池被耗光了，确认插的是 65 W 充电器（见“硬件与系统”），等几分钟再开机。能 ssh 时，用 `upower` 看插着电是不是还在掉电。
2. `uptime` / `journalctl --list-boots`：是不是刚被重启过？
3. `loginctl list-sessions`：seat0 上应该有 `ding` 的会话。只有 `gdm-greeter` 的话，说明卡在登录界面了，要检查自动登录。
4. `systemctl --user status interlace-kodi-desktop`
5. 上面都正常，再去看 `/sys/class/drm/card1-DP-*/status` 和 `~/.kodi/temp/kodi.log`。
6. 有画面但分辨率低：`journalctl -t interlace-tv-mode-guard` 看守护有没有动作、拉没拉回来；`journalctl -k -b | grep "link training"`；`sudo cat /sys/kernel/debug/dri/1/<DP-n>/i915_dp_force_link_rate`，带 `*` 的是当前链路速率。见“电视固定 4K30”。
