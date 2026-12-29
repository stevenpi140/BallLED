"""文字轉語音：用 Windows 內建的台灣中文語音（離線，不會把文字傳出去），輸出 24kHz、16-bit、單聲道 PCM。"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

SAMPLE_RATE = 24000  # 看板播放時再補成 48kHz，下載量少一半

# 用 Windows 內建的 PowerShell 5 呼叫系統語音；文字和參數都從檔案 / 環境變數讀，不拼進指令
SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.SpeechSynthesis.SpeechSynthesizer, Windows.Media.SpeechSynthesis, ContentType = WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
$s = New-Object Windows.Media.SpeechSynthesis.SpeechSynthesizer
$all = [Windows.Media.SpeechSynthesis.SpeechSynthesizer]::AllVoices | Where-Object { $_.Language -eq 'zh-TW' }
$v = $all | Where-Object { $_.DisplayName -like "*$env:TTS_VOICE*" } | Select-Object -First 1
if (-not $v) { $v = $all | Select-Object -First 1 }
if (-not $v) { throw 'no zh-TW voice installed' }
$s.Voice = $v
$s.Options.SpeakingRate = [double]::Parse($env:TTS_RATE, [Globalization.CultureInfo]::InvariantCulture)
$text = [IO.File]::ReadAllText($env:TTS_IN, [Text.Encoding]::UTF8)
$task = $asTask.MakeGenericMethod([Windows.Media.SpeechSynthesis.SpeechSynthesisStream]).Invoke($null, @($s.SynthesizeTextToStreamAsync($text)))
$task.Wait()
$in = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($task.Result)
$out = [IO.File]::Create($env:TTS_OUT)
$in.CopyTo($out)
$out.Close()
"""


def synthesize(text: str, voice: str = "Zhiwei", rate: float = 1.1) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("語音播報目前只支援跑在 Windows 上的伺服器")
    import os

    with tempfile.TemporaryDirectory(prefix="ballled-tts-") as tmp:
        src, wav, ps1 = Path(tmp) / "in.txt", Path(tmp) / "out.wav", Path(tmp) / "tts.ps1"
        src.write_text(text, encoding="utf-8")
        ps1.write_text(SCRIPT, encoding="utf-8")
        env = {**os.environ, "TTS_IN": str(src), "TTS_OUT": str(wav), "TTS_VOICE": voice, "TTS_RATE": f"{rate:.2f}"}
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
                           env=env, capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode != 0 or not wav.exists():
            raise RuntimeError(r.stderr.decode(errors="replace").strip()[:300] or "語音合成失敗")
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", str(wav), "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-"],
                           capture_output=True, timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode(errors="replace").strip()[:300])
        return r.stdout
