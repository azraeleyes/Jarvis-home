@echo off
echo A instalar dependencias do Jarvis Casa com Python 3.11...
py -3.11 -m pip install --upgrade requests paho-mqtt pycryptodome cryptography pyOpenSSL certifi pillow edge-tts
if errorlevel 1 (
  echo.
  echo Python 3.11 nao encontrado ou pip falhou. Instala o Python 3.11 de python.org e volta a correr.
  pause
  exit /b 1
)
echo.
echo Dependencias base instaladas.
echo Voz local Kokoro (opcional, offline): corre instalar_voz_local.bat
pause
