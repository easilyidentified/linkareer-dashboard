@echo off
chcp 65001 > nul
schtasks /Delete /TN "Linkareer\watch" /F
schtasks /Delete /TN "Linkareer\sweep" /F
schtasks /Delete /TN "Linkareer\daily" /F
echo 해제 완료.
pause
