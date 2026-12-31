#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IA local privada (Ollama) para o Jarvis Casa.

Seguranca:
- Ollama so escuta em 127.0.0.1:11434 (OLLAMA_HOST forcado ao arrancar
  e gravado no ambiente do utilizador). Nunca 0.0.0.0, nunca LAN.
- O acesso de fora do PC e so pelas rotas /ia/* do Jarvis Casa, que
  exigem o token do agente e chegam pela Tailscale/LAN de casa.
- Sem shell arbitrario: so endpoints nomeados. Descarregar modelos
  so da lista legitima abaixo (sem modelos abliterated/uncensored).
- Arranca o servidor escondido (CREATE_NO_WINDOW): sem janela, sem
  overlay, sem tomar rato/teclado/ecra.
"""
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request

VERSAO_IA = "1.0-ollama-localhost"
BASE = "http://127.0.0.1:11434"
HOST = "127.0.0.1:11434"
# Modelo principal para RTX 5060 8 GB (Q4_K_M ~5,2 GB, cabe na VRAM).
MODELO_OMISSAO = "qwen3:8b"
# Ja instalados no PC (2026-12-30): qwen2.5:3b, qwen3-vl:4b, qwen3.5:4b.
# Fallback enquanto o principal nao estiver descarregado.
FALLBACKS = ("qwen3.5:4b", "qwen2.5:3b", "qwen3-vl:4b")
# So modelos legitimos/oficiais da biblioteca Ollama, tamanho p/ 8 GB.
MODELOS_PERMITIDOS = {
    "qwen3:8b", "qwen3:4b", "qwen3.5:4b", "qwen2.5:7b", "qwen2.5:3b",
    "qwen2.5-coder:7b", "llama3.1:8b", "llama3.2:3b", "gemma3:4b",
    "qwen3-vl:4b",
}
SISTEMA_OMISSAO = ("Es o Jarvis, assistente local do Carlos. Responde em "
                   "portugues de Portugal, direto e curto, sem inventar.")
_lock = threading.Lock()
_pull = {"ativo": False, "modelo": None, "estado": None, "erro": None,
         "inicio": None, "fim": None}


def _exe():
    candidatos = [
        os.path.join(os.environ.get("LOCALAPPDATA", ""),
                     "Programs", "Ollama", "ollama.exe"),
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Ollama\ollama.exe"),
    ]
    for c in candidatos:
        if c and os.path.isfile(c):
            return c
    return None


def _pedido(caminho, dados=None, timeout=10):
    corpo = json.dumps(dados).encode("utf-8") if dados is not None else None
    req = urllib.request.Request(
        BASE + caminho, data=corpo,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _a_correr():
    try:
        return _pedido("/api/version", timeout=3).get("version")
    except Exception:
        return None


def garantir(timeout=30):
    """Arranca o Ollama escondido se nao estiver a correr. So localhost."""
    versao = _a_correr()
    if versao:
        return {"ok": True, "versao": versao, "arrancou_agora": False}
    exe = _exe()
    if not exe:
        return {"ok": False, "erro": "ollama.exe nao encontrado no PC"}
    env = dict(os.environ)
    env["OLLAMA_HOST"] = HOST
    env.setdefault("OLLAMA_KEEP_ALIVE", "30m")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen([exe, "serve"], env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=flags)
    except Exception as ex:
        return {"ok": False, "erro": f"arrancar ollama: {ex}"}
    limite = time.time() + timeout
    while time.time() < limite:
        versao = _a_correr()
        if versao:
            return {"ok": True, "versao": versao, "arrancou_agora": True}
        time.sleep(0.5)
    return {"ok": False, "erro": "ollama nao respondeu apos arrancar"}


def modelos():
    g = garantir()
    if not g.get("ok"):
        return g
    try:
        tags = _pedido("/api/tags", timeout=10).get("models", [])
    except Exception as ex:
        return {"ok": False, "erro": f"api/tags: {ex}"}
    lista = [{"nome": m.get("name"),
              "gb": round((m.get("size") or 0) / 1e9, 2),
              "familia": (m.get("details") or {}).get("family"),
              "parametros": (m.get("details") or {}).get("parameter_size"),
              "quantizacao": (m.get("details") or {}).get("quantization_level")}
             for m in tags]
    return {"ok": True, "versao": g.get("versao"), "modelos": lista,
            "modelo_omissao": _modelo_omissao([m["nome"] for m in lista])}


def _modelo_omissao(nomes):
    if MODELO_OMISSAO in nomes:
        return MODELO_OMISSAO
    for f in FALLBACKS:
        if f in nomes:
            return f
    return nomes[0] if nomes else MODELO_OMISSAO


def estado():
    versao = _a_correr()
    exe = _exe()
    info = {"ok": bool(versao), "versao_modulo": VERSAO_IA,
            "instalado": bool(exe), "a_correr": bool(versao),
            "versao_ollama": versao, "bind": HOST,
            "exposicao": "so localhost; fora do PC so via /ia/* com token",
            "modelo_omissao": MODELO_OMISSAO, "pull": dict(_pull)}
    if versao:
        try:
            tags = _pedido("/api/tags", timeout=10).get("models", [])
            nomes = [m.get("name") for m in tags]
            info["modelos"] = nomes
            info["modelo_omissao"] = _modelo_omissao(nomes)
        except Exception as ex:
            info["erro_tags"] = str(ex)
        try:
            ps = _pedido("/api/ps", timeout=10).get("models", [])
            info["carregados"] = [
                {"nome": m.get("name"),
                 "vram_gb": round((m.get("size_vram") or 0) / 1e9, 2),
                 "total_gb": round((m.get("size") or 0) / 1e9, 2)}
                for m in ps]
        except Exception:
            info["carregados"] = []
    return info


def perguntar(texto, modelo=None, sistema=None):
    texto = (texto or "").strip()
    if not texto:
        return {"ok": False, "erro": "texto em falta (?texto=...)"}
    g = garantir()
    if not g.get("ok"):
        return g
    if not modelo:
        try:
            nomes = [m.get("name") for m in
                     _pedido("/api/tags", timeout=10).get("models", [])]
        except Exception:
            nomes = []
        modelo = _modelo_omissao(nomes)
    if modelo not in MODELOS_PERMITIDOS:
        return {"ok": False,
                "erro": f"modelo nao permitido: {modelo}",
                "permitidos": sorted(MODELOS_PERMITIDOS)}
    dados = {"model": modelo, "stream": False, "think": False,
             "keep_alive": "30m",
             "options": {"num_ctx": 8192, "temperature": 0.6},
             "messages": [
                 {"role": "system",
                  "content": (sistema or SISTEMA_OMISSAO).strip()},
                 {"role": "user", "content": texto}]}
    inicio = time.time()
    try:
        r = _pedido("/api/chat", dados, timeout=240)
    except urllib.error.HTTPError as ex:
        detalhe = ex.read().decode("utf-8", "replace")[:300]
        return {"ok": False, "erro": f"ollama HTTP {ex.code}: {detalhe}",
                "modelo": modelo}
    except Exception as ex:
        return {"ok": False, "erro": f"ollama chat: {ex}", "modelo": modelo}
    resposta = ((r.get("message") or {}).get("content") or "").strip()
    eval_n = r.get("eval_count") or 0
    eval_s = (r.get("eval_duration") or 0) / 1e9
    return {"ok": bool(resposta), "modelo": modelo, "resposta": resposta,
            "duracao_segundos": round(time.time() - inicio, 2),
            "tokens": eval_n,
            "tokens_por_segundo": round(eval_n / eval_s, 1) if eval_s else None,
            "local": True, "bind": HOST}


def _pull_thread(modelo):
    try:
        req = urllib.request.Request(
            BASE + "/api/pull",
            data=json.dumps({"model": modelo, "stream": True}).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3600) as r:
            for linha in r:
                try:
                    d = json.loads(linha.decode("utf-8", "replace"))
                except Exception:
                    continue
                with _lock:
                    _pull["estado"] = d.get("status")
                    if d.get("total"):
                        _pull["pct"] = round(
                            100 * (d.get("completed") or 0) / d["total"], 1)
                if d.get("error"):
                    raise RuntimeError(d["error"])
        with _lock:
            _pull.update(ativo=False, estado="success", erro=None,
                         fim=time.strftime("%H:%M:%S"))
    except Exception as ex:
        with _lock:
            _pull.update(ativo=False, erro=str(ex),
                         fim=time.strftime("%H:%M:%S"))


def descarregar(modelo=None):
    modelo = (modelo or MODELO_OMISSAO).strip()
    if modelo not in MODELOS_PERMITIDOS:
        return {"ok": False, "erro": f"modelo nao permitido: {modelo}",
                "permitidos": sorted(MODELOS_PERMITIDOS)}
    g = garantir()
    if not g.get("ok"):
        return g
    with _lock:
        if _pull["ativo"]:
            return {"ok": True, "ja_a_descarregar": _pull["modelo"],
                    "pull": dict(_pull)}
        _pull.update(ativo=True, modelo=modelo, estado="a comecar",
                     erro=None, pct=None,
                     inicio=time.strftime("%H:%M:%S"), fim=None)
    threading.Thread(target=_pull_thread, args=(modelo,),
                     daemon=True).start()
    return {"ok": True, "a_descarregar": modelo,
            "nota": "fundo; ver /ia/estado (pull.pct)"}
