$ErrorActionPreference='SilentlyContinue'
Remove-Item -LiteralPath "C:\Users\10575\Desktop\M-IUI.lnk" -Force
Remove-Item -LiteralPath "C:\Users\10575\AppData\Roaming\Microsoft\Windows\Start Menu\Programs\M-IUI.lnk" -Force
Remove-Item -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\M-IUI' -Recurse -Force
$dir = "D:\M-IUI"
Start-Process powershell -WindowStyle Hidden -ArgumentList '-NoProfile','-Command',"Start-Sleep -Milliseconds 1200; Remove-Item -LiteralPath '$dir' -Recurse -Force"
