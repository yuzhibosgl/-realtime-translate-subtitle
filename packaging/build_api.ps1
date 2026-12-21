# 打包「实时翻译字幕 · 纯 API 版」为免安装目录
#
# 用法（在仓库根目录执行）：
#     powershell -ExecutionPolicy Bypass -File build/build_api.ps1
#
# 三个必须记住的坑（都踩过）：
#   1) _ctypes.pyd 依赖的是 ffi.dll，不是 ffi-8.dll / libffi-8.dll，少了会 ImportError
#   2) 缺 libssl-3-x64.dll 和 libcrypto-3-x64.dll 时，
#      http.client 会报 "module 'http.client' has no attribute 'HTTPSConnection'"
#   3) 别把 api_config.json 和 *.log 打进分发包
#
# 需要：Python 3.10 + PyInstaller（pip install pyinstaller）

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Py = "python"          # 换成你的解释器路径，例如 D:\Anaconda3\envs\xxx\python.exe
$LibBin = & $Py -c "import sysconfig; print(sysconfig.get_paths()['data'] + r'\Library\bin')"

& $Py -m PyInstaller --noconfirm --onedir --noconsole `
    --name "实时翻译API版" `
    --icon "$Root\app.ico" `
    --add-data "$Root\grok_geo.json;." `
    --add-binary "$LibBin\ffi.dll;." `
    --add-binary "$LibBin\libssl-3-x64.dll;." `
    --add-binary "$LibBin\libcrypto-3-x64.dll;." `
    --hidden-import sounddevice --hidden-import soundcard --hidden-import websockets `
    --hidden-import _ssl --hidden-import providers --hidden-import glass_dialog `
    --exclude-module torch --exclude-module transformers --exclude-module scipy `
    --exclude-module matplotlib --exclude-module PyQt5 --exclude-module PySide2 `
    --exclude-module IPython --exclude-module pytest --exclude-module tkinter `
    --distpath "$Root\dist" --workpath "$Root\build_tmp" `
    "$Root\live_translate_api.py"

Write-Host "打包完成：$Root\dist\实时翻译API版" -ForegroundColor Green
