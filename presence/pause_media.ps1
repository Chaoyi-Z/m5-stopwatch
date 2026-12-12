# Pause every media session that is currently PLAYING (Spotify, browser video, ...),
# using Windows' media-session API. Never touches Zoom. Nothing playing -> nothing
# happens (unlike the play/pause key, which would start playback).
#   powershell -File pause_media.ps1          pause
#   powershell -File pause_media.ps1 -List    only list sessions
param([switch]$List)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
    $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' } | Select-Object -First 1
function Wait-Op($op, [type]$type) {
    $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
    $null = $t.Wait(5000)
    $t.Result
}
$null = [Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager, Windows.Media.Control, ContentType = WindowsRuntime]
$mgr = Wait-Op ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) `
               ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
foreach ($s in $mgr.GetSessions()) {
    $app = $s.SourceAppUserModelId
    $status = $s.GetPlaybackInfo().PlaybackStatus
    if ($List) { "$app : $status"; continue }
    if ($app -match 'zoom') { continue }
    if ("$status" -eq 'Playing') {
        $ok = Wait-Op ($s.TryPauseAsync()) ([bool])
        "paused $app ($ok)"
    }
}
