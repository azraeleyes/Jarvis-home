#!/usr/bin/env python3
# Voz local Kokoro ONNX. Corre com Python 3.11 (py -3.11 voz_local.py "texto")
# porque onnxruntime nao tem wheel para Python 3.15.
import os
import sys

from kokoro_onnx import Kokoro
import sounddevice as sd

texto = sys.argv[1] if len(sys.argv) > 1 else "Olá"
pasta = os.path.join(os.path.expanduser("~"), "muse-voz")
kokoro = Kokoro(os.path.join(pasta, "kokoro-v1.0.onnx"),
                os.path.join(pasta, "voices-v1.0.bin"))
amostras, taxa = kokoro.create(texto, voice="pf_dora", speed=1.05, lang="pt-br")
sd.play(amostras, taxa)
sd.wait()
