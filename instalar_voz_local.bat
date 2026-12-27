@echo off
echo A instalar Kokoro ONNX com Python 3.11 (voz local, offline)...
py -3.11 -m pip install kokoro-onnx onnxruntime sounddevice
if errorlevel 1 (
  echo.
  echo Python 3.11 nao encontrado. Instala-o de python.org e volta a correr.
  pause
  exit /b 1
)
if not exist "%USERPROFILE%\muse-voz" mkdir "%USERPROFILE%\muse-voz"
echo A descarregar modelo (cerca de 310 MB) e vozes...
powershell -NoProfile -Command "Invoke-WebRequest -Uri 'https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx' -OutFile \"$env:USERPROFILE\muse-voz\kokoro-v1.0.onnx\""
powershell -NoProfile -Command "Invoke-WebRequest -Uri 'https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin' -OutFile \"$env:USERPROFILE\muse-voz\voices-v1.0.bin\""
echo.
echo Feito. Reinicia o agente (termina pythonw e abre iniciar_oculto.bat)
echo e diz a Muse: fala
pause
