"""Native Windows PowerShell launchers for reusable device registration."""
from __future__ import annotations

import base64
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent
COMMAND_LIMIT = 8000
SCRIPT_END = "# DeviceBridge bootstrap EOF"


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def windows_launcher_script(install_url: str) -> str:
    """Elevate before downloading code into an atomically protected directory."""
    parsed = urlsplit(install_url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Windows installation requires a trusted HTTPS URL")
    # The elevated stage runs only in Windows PowerShell 5.1/.NET Framework.
    # CreateDirectory(path, DirectorySecurity) applies the private DACL at creation.
    body = (
        "$ErrorActionPreference='Stop';$ProgressPreference='SilentlyContinue';"
        "$env:ProgramData=[Environment]::GetFolderPath('CommonApplicationData');"
        "$env:WINDIR=[Environment]::GetFolderPath('Windows');"
        "[Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12;"
        "function Assert-BridgeBootstrapComplete($f){"
        f"if(-not [IO.File]::ReadAllText($f).TrimEnd().EndsWith({_literal(SCRIPT_END)}))"
        "{throw 'DeviceBridge received an incomplete installation script.'}};"
        "$a=New-Object Security.AccessControl.DirectorySecurity;$a.SetAccessRuleProtection($true,$false);"
        "$o=New-Object Security.Principal.SecurityIdentifier('S-1-5-32-544');$a.SetOwner($o);"
        "foreach($s in 'S-1-5-18','S-1-5-32-544'){"
        "$i=New-Object Security.Principal.SecurityIdentifier($s);"
        "$a.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($i,'FullControl','ContainerInherit,ObjectInherit','None','Allow')))};"
        "$d=Join-Path $env:ProgramData ('DeviceBridgeLaunch-'+[Guid]::NewGuid().ToString('N'));"
        "[IO.Directory]::CreateDirectory($d,$a)|Out-Null;"
        "try{$f=Join-Path $d 'install.ps1';$c=New-Object Net.WebClient;"
        f"try{{$c.DownloadFile({_literal(install_url)},$f)}}finally{{$c.Dispose()}};"
        "Assert-BridgeBootstrapComplete $f;"
        "& (Join-Path $PSHOME 'powershell.exe') -NoLogo -NoProfile -ExecutionPolicy Bypass -File $f -Elevated;"
        "if($LASTEXITCODE -ne 0){throw ('DeviceBridge installation failed (exit '+$LASTEXITCODE+'). Run the same command to retry.')}"
        "}finally{Remove-Item -LiteralPath $d -Recurse -Force}"
    )
    return (
        "$ErrorActionPreference='Stop';"
        "if(-not [Environment]::Is64BitOperatingSystem){throw 'DeviceBridge requires 64-bit Windows.'};"
        "$w=[Environment]::GetFolderPath('Windows');"
        "$e=Join-Path $w 'System32\\WindowsPowerShell\\v1.0\\powershell.exe';"
        "if(-not [Environment]::Is64BitProcess){$e=Join-Path $w 'Sysnative\\WindowsPowerShell\\v1.0\\powershell.exe'};"
        f"$s={_literal(body)};"
        "$b=[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($s));"
        "$p=New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent());"
        "if($p.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)){"
        "& $e -NoLogo -NoProfile -ExecutionPolicy Bypass -EncodedCommand $b;exit $LASTEXITCODE};"
        "$r=Start-Process -FilePath $e -ArgumentList ('-NoLogo -NoProfile -ExecutionPolicy Bypass -EncodedCommand '+$b) -Verb RunAs -Wait -PassThru;"
        "if($r.ExitCode -ne 0){throw ('DeviceBridge installation failed (exit '+$r.ExitCode+'). Run the same command to retry.')};exit $r.ExitCode"
    )


def windows_command(install_url: str) -> str:
    encoded = base64.b64encode(windows_launcher_script(install_url).encode("utf-16le")).decode("ascii")
    command = "powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -EncodedCommand " + encoded
    if len(command) > COMMAND_LIMIT:
        raise ValueError("Windows installation command exceeds the cmd.exe line limit")
    return command


def windows_script(config: dict) -> bytes:
    register = f"{config['public_url']}/{config['token']}/register"
    template = (ROOT / "windows" / "Bootstrap-Windows.ps1").read_text()
    text = template.replace("'@REGISTER_URL@'", _literal(register)).replace(
        "$false # @ADMIN_ACCESS@", "$true" if config["admin"] else "$false")
    # Windows PowerShell 5.1 requires a BOM to unambiguously read UTF-8 script files.
    return text.encode("utf-8-sig")
