#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Efeito "golo" do Jarvis Casa: pisca luz WiZ do WC e/ou luzes do
aquario (tomada SONOFF) durante poucos segundos e repoe o estado anterior.

Seguranca:
- cooldown anti-spam entre efeitos;
- duracao total limitada;
- repoe sempre o estado anterior (luz: ligada/brilho/cor/temperatura/cena;
  aquario: ligada/desligada) mesmo se algo falhar a meio — o horario
  eWeLink do aquario (18:00-23:59) nao e tocado: isto e so ligar/desligar
  manual temporario, e o estado final e o que estava antes.
"""
import threading
import time

VERSAO_GOLO = "1.0-golo"
_lock = threading.Lock()
_ultimo = {"quando": 0.0}
COOLDOWN_SEG = 20


def _repor_luz(luz, antes):
    if not antes or not antes.get("ok"):
        return
    if not antes.get("ligada"):
        luz.definir({"state": False})
        return
    params = {"state": True}
    if antes.get("cena"):
        params["sceneId"] = antes["cena"]
    elif antes.get("cor_rgb") and all(v is not None for v in antes["cor_rgb"]):
        params["r"], params["g"], params["b"] = antes["cor_rgb"]
    elif antes.get("temperatura_k"):
        params["temp"] = antes["temperatura_k"]
    if antes.get("brilho"):
        params["dimming"] = antes["brilho"]
    luz.definir(params)


def efeito(luz=None, tomada=None, vezes=5, intervalo=0.45,
           usar_luz=True, usar_aquario=True):
    """Pisca e repoe. Devolve dict com o que fez; nao bloqueia o chamador
    alem da duracao do efeito (poucos segundos)."""
    vezes = max(1, min(int(vezes), 10))
    intervalo = max(0.2, min(float(intervalo), 1.0))
    with _lock:
        agora = time.time()
        if agora - _ultimo["quando"] < COOLDOWN_SEG:
            return {"ok": False, "erro": "cooldown anti-spam",
                    "esperar_seg": round(COOLDOWN_SEG - (agora - _ultimo["quando"]), 1)}
        _ultimo["quando"] = agora
        resultado = {"ok": True, "vezes": vezes, "luz": None, "aquario": None}
        antes_luz = antes_tomada = None
        try:
            if usar_luz and luz:
                antes_luz = luz.estado()
            if usar_aquario and tomada:
                antes_tomada = tomada.estado()
            for _ in range(vezes):
                if usar_luz and luz and antes_luz and antes_luz.get("ok"):
                    # azul/branco Porto a alternar com apagado
                    luz.definir({"state": True, "r": 0, "g": 70, "b": 255,
                                 "dimming": 100})
                if usar_aquario and tomada and antes_tomada and antes_tomada.get("ok"):
                    tomada.definir(True)
                time.sleep(intervalo)
                if usar_luz and luz and antes_luz and antes_luz.get("ok"):
                    luz.definir({"state": True, "r": 255, "g": 255, "b": 255,
                                 "dimming": 100})
                if usar_aquario and tomada and antes_tomada and antes_tomada.get("ok"):
                    tomada.definir(False)
                time.sleep(intervalo)
        except Exception as ex:
            resultado = {"ok": False, "erro": f"{type(ex).__name__}: {ex}"}
        finally:
            # Repor sempre, mesmo com erro a meio.
            try:
                if usar_luz and luz:
                    _repor_luz(luz, antes_luz)
                    resultado["luz"] = {"antes_ligada": bool(antes_luz and antes_luz.get("ligada")),
                                        "reposta": True}
            except Exception as ex:
                resultado["luz"] = {"reposta": False, "erro": str(ex)}
            try:
                if usar_aquario and tomada and antes_tomada and antes_tomada.get("ok"):
                    tomada.definir(bool(antes_tomada.get("ligada")))
                    resultado["aquario"] = {"antes_ligada": bool(antes_tomada.get("ligada")),
                                            "reposta": True}
            except Exception as ex:
                resultado["aquario"] = {"reposta": False, "erro": str(ex)}
        return resultado
