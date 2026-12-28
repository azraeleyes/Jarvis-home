#!/usr/bin/env python3
# Voz local Kokoro ONNX. Corre com Python 3.11 (py -3.11 voz_local.py "texto")
# porque onnxruntime nao tem wheel para Python 3.15.
#
# Modo servidor (--servidor): processo persistente usado pelo pc_modulo.
# Carrega o modelo UMA vez e le frases do stdin (uma por linha, utf-8),
# respondendo "OK" ou "ERRO ..." por linha no stdout. Antes cada frase
# pagava arranque do Python + carga do modelo ONNX (segundos).
# Frases curtas repetidas ("Feito.", confirmacoes) ficam em cache de audio.
import os
import re
import sys

from kokoro_onnx import Kokoro
import sounddevice as sd

PASTA = os.path.join(os.path.expanduser("~"), "muse-voz")
_cache = {}  # texto curto -> (amostras, taxa)
_CACHE_MAX = 24


def _carregar():
    return Kokoro(os.path.join(PASTA, "kokoro-v1.0.onnx"),
                  os.path.join(PASTA, "voices-v1.0.bin"))


def _frases(texto):
    # Sintetizar frase a frase: o primeiro som sai sem esperar pelo
    # texto inteiro (o Kokoro nao faz streaming dentro da frase).
    partes = [p.strip() for p in re.split(r"(?<=[.!?;:])\s+", texto) if p.strip()]
    return partes or [texto]


def falar(kokoro, texto):
    if len(texto) <= 90 and texto in _cache:
        amostras, taxa = _cache[texto]
        sd.play(amostras, taxa)
        sd.wait()
        return
    for frase in _frases(texto):
        amostras, taxa = kokoro.create(frase, voice="pm_alex",
                                       speed=1.05, lang="pt-br")
        if len(texto) <= 90 and len(_frases(texto)) == 1:
            if len(_cache) >= _CACHE_MAX:
                _cache.pop(next(iter(_cache)))
            _cache[texto] = (amostras, taxa)
        sd.play(amostras, taxa)
        sd.wait()


def servidor():
    kokoro = _carregar()
    print("PRONTO", flush=True)
    for linha in sys.stdin:
        texto = linha.strip()
        if not texto:
            print("OK", flush=True)
            continue
        try:
            falar(kokoro, texto)
            print("OK", flush=True)
        except Exception as ex:  # nao morrer por uma frase
            print(f"ERRO {type(ex).__name__}: {ex}", flush=True)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--servidor":
        servidor()
    else:
        texto = sys.argv[1] if len(sys.argv) > 1 else "Olá"
        falar(_carregar(), texto)
