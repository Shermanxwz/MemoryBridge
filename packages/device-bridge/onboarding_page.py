"""Private, dependency-free browser instructions for device owners."""
from __future__ import annotations

import base64
import hashlib
from html import escape


STYLE = """body{font:16px/1.6 system-ui,sans-serif;background:#f4f6fa;color:#172033;margin:0}
main{max-width:780px;margin:40px auto;padding:24px}section{background:white;padding:24px;border-radius:16px;margin:20px 0}
h1,h2{line-height:1.25}textarea{box-sizing:border-box;width:100%;height:90px;margin:12px 0;padding:12px;font:13px/1.5 monospace;resize:vertical}
button,.download{display:inline-block;border:0;border-radius:8px;background:#2255cc;color:white;padding:12px 18px;font:inherit;cursor:pointer;text-decoration:none}
.note{color:#4b5563;font-size:14px}.status{min-height:1.6em}details{margin-top:16px}a{color:#2255cc}
@media(max-width:600px){main{margin:0;padding:16px}section{padding:18px}}"""
SCRIPT = """document.querySelectorAll('[data-copy]').forEach(function(button){button.addEventListener('click',async function(){
var field=document.getElementById(button.dataset.copy),status=button.parentElement.querySelector('.status');
try{await navigator.clipboard.writeText(field.value);status.textContent='已复制。在目标设备的终端中粘贴整行并运行。';}
catch(error){field.focus();field.select();status.textContent='请复制已选中的完整命令，再粘贴到目标设备终端。';}
});});"""


def _hash(text: str) -> str:
    return base64.b64encode(hashlib.sha256(text.encode()).digest()).decode()


def render(commands: dict, windows_mode: str) -> tuple[bytes, str]:
    permission = ("此入口授权控制端以管理员权限管理整台设备。请只在你有权管理的设备上运行。"
                  if commands["admin_access"] else "此入口创建一个普通专用账号，用于远程运行命令和传输文件。")
    windows_note = {
        "auto": "自动使用完整且版本一致的系统 OpenSSH；不可用时安装微软独立预览版。",
        "system": "此入口使用 Windows 系统 OpenSSH；缺失时安装可选功能，需要 Windows Update 可用。",
        "standalone": "此入口安装经过校验的微软独立预览版 OpenSSH，无需 Windows Update。",
    }[windows_mode]
    body = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>安装 DeviceBridge</title><style>{STYLE}</style></head>
<body><main><h1>把这台设备连接到控制端</h1><p>{permission}</p>
<p class="note">这是私有安装入口，请妥善保管链接。打开页面或下载安装文件不会登记设备，运行安装程序后才会开始接入。</p>
<section><h2>Windows</h2><p>下载后打开安装文件，允许管理员提示，等待安装完成。</p>
<a class="download" href="{escape(commands['windows_setup_cmd_url'], quote=True)}" download="DeviceBridge-Setup.cmd">下载安装文件</a>
<p class="note">{windows_note} 安装过程不会自动重启电脑。</p>
<details><summary>也可以复制一条命令安装</summary><p>把完整命令粘贴到 PowerShell 或命令提示符中运行。</p>
<textarea id="windows-command" readonly spellcheck="false" aria-label="Windows 安装命令">{escape(commands['windows_admin_powershell'])}</textarea>
<button type="button" data-copy="windows-command">复制 Windows 命令</button><p class="status" role="status"></p></details></section>
<section><h2>Linux</h2><p>复制整条命令，粘贴到目标设备终端中运行。根据提示输入 sudo 密码即可。</p>
<textarea id="linux-command" readonly spellcheck="false" aria-label="Linux 安装命令">{escape(commands['linux_shell'])}</textarea>
<button type="button" data-copy="linux-command">复制 Linux 命令</button><p class="status" role="status"></p>
<p class="note">自动补齐 bash、curl 和证书。需要使用 systemd 的 Linux。请粘贴命令，不要把本页网址当作命令。</p></section>
<section><h2>安装之后</h2><p>保持设备开机联网。启动项安装完成后可以关闭安装窗口，控制端会检查设备是否真正连通。</p>
<p>如果安装失败，重新运行同一个安装入口即可重试；请保留错误提示。需要重启时，按提示重启后再运行。</p></section>
</main><script>{SCRIPT}</script></body></html>"""
    csp = ("default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
           f"style-src 'sha256-{_hash(STYLE)}'; script-src 'sha256-{_hash(SCRIPT)}'")
    return body.encode(), csp
