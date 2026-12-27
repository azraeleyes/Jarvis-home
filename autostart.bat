@echo off
rem Arranque automatico com o Windows (HKCU Run, sem admin)
reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v JarvisCasa /t REG_SZ /d "\"%~dp0iniciar_oculto.bat\"" /f
echo Autostart do Jarvis Casa registado. Reinicia o PC para testar.
pause
