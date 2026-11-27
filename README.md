# MT5TradesMonitor

在 Windows 上监控多个 MT5 账户的浮动盈亏和保证金比，触及告警阈值时发送通知。不下单，不切换账户。

## 快速开始

1. 从 [最新正式版](https://github.com/NGbetrue/MT5TradesMonitor/releases/latest) 下载 Windows x64 压缩包，完整解压到独立目录。
2. 登录要监控的 MT5 账户，保持终端运行，在同一 Windows 会话中双击 `MT5TradesMonitor.exe`。
3. 在账户行设置浮亏上限和保证金比下限。在「通知设置」添加渠道，再回到账户行选择「通知目标」。

左下角显示本机名称和当前软件版本，方便在多台 VPS 间核对。已安装 2.9.1 或 2.9.2 的用户，可在「软件更新」中直接升级到正式版。

源码运行（Python 3.11 x64）：先执行 `py -3.11 -m pip install -r requirements.txt`，再执行 `py -3.11 run.py`。

[首次使用](docs/首次使用.md) · [软件更新](docs/自动更新.md) · [MIT 许可证](LICENSE)
