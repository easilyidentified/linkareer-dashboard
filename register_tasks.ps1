# 자동 갱신 3개를 작업 스케줄러에 등록한다. 관리자 권한은 필요 없다.
# 더블클릭하려면 register_tasks.bat 를 쓰라.

$dir = Split-Path -Parent $MyInvocation.MyCommand.Path

# 기본값 그대로 두면 노트북에서 안 돈다.
#   DisallowStartIfOnBatteries  기본 True → 배터리로 쓰는 동안 아예 실행 안 됨
#   StopIfGoingOnBatteries      기본 True → 돌던 중 전원 빠지면 중단
#   StartWhenAvailable          기본 False → PC 꺼져 있어 놓친 실행을 건너뜀
$set = New-ScheduledTaskSettingsSet `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

$jobs = @(
    @{ Name = "watch"; Bat = "run_watch.bat"
       Trig = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
                -RepetitionInterval (New-TimeSpan -Minutes 15) }
    @{ Name = "sweep"; Bat = "run_sweep.bat"
       Trig = New-ScheduledTaskTrigger -Once -At (Get-Date).Date `
                -RepetitionInterval (New-TimeSpan -Hours 3) }
    @{ Name = "daily"; Bat = "run_daily.bat"
       Trig = New-ScheduledTaskTrigger -Daily -At 7am }
)

foreach ($j in $jobs) {
    $action = New-ScheduledTaskAction -Execute "$dir\$($j.Bat)" -WorkingDirectory $dir
    Register-ScheduledTask -TaskPath "\Linkareer\" -TaskName $j.Name `
        -Action $action -Trigger $j.Trig -Settings $set -Force | Out-Null
    $t = Get-ScheduledTask -TaskPath "\Linkareer\" -TaskName $j.Name
    "  등록: Linkareer\$($j.Name)  (배터리에서도 실행: $(-not $t.Settings.DisallowStartIfOnBatteries))"
}

""
"등록 완료. 확인:  Get-ScheduledTask -TaskPath '\Linkareer\'"
"해제:            unregister_tasks.bat"
