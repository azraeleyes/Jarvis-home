#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modulo luz WiZ do Jarvis Casa — controlo LOCAL por UDP (porta 38899).

Protocolo WiZ (publico, usado pelo Home Assistant/pywizlight):
  - descoberta: broadcast UDP {"method":"registration",...} -> respostas
    com o MAC de cada lampada
  - estado:     {"method":"getPilot","params":{}} -> result {state,dimming,
                r,g,b,temp,sceneId,...}
  - definir:    {"method":"setPilot","params":{...}}
Sem cloud, sem contas. O IP descoberto fica guardado em luz_config.json
(ao lado do agente) e pode ser forcado na seccao "wiz" do config.json.
"""
import json
import os
import socket
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
FICHEIRO_IP = os.path.join(BASE, "luz_config.json")
PORTA_WIZ = 38899
VERSAO_LUZ = "1.0-wiz-local"

_lock = threading.Lock()
_cache = {"ip": None, "mac": None}


def _config_geral():
    try:
        with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        seccao = cfg.get("wiz")
        return seccao if isinstance(seccao, dict) else {}
    except (OSError, ValueError):
        return {}


def _ip_guardado():
    if _cache["ip"]:
        return _cache["ip"]
    cfg = _config_geral()
    if cfg.get("ip"):
        _cache["ip"] = str(cfg["ip"]).strip()
        return _cache["ip"]
    try:
        with open(FICHEIRO_IP, encoding="utf-8") as f:
            dados = json.load(f)
        _cache["ip"] = dados.get("ip")
        _cache["mac"] = dados.get("mac")
    except (OSError, ValueError):
        pass
    return _cache["ip"]


def _guardar_ip(ip, mac=None):
    _cache["ip"], _cache["mac"] = ip, mac or _cache["mac"]
    try:
        with open(FICHEIRO_IP, "w", encoding="utf-8") as f:
            json.dump({"ip": ip, "mac": _cache["mac"]}, f)
    except OSError:
        pass


def _ip_local():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    finally:
        s.close()


def _enviar(ip, mensagem, timeout=2.0, sock=None):
    """Envia JSON UDP e devolve a resposta JSON (ou None)."""
    proprio = sock is None
    if proprio:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
    try:
        sock.sendto(json.dumps(mensagem).encode(), (ip, PORTA_WIZ))
        dados, _ = sock.recvfrom(4096)
        return json.loads(dados.decode("utf-8", "replace"))
    except (OSError, ValueError):
        return None
    finally:
        if proprio:
            sock.close()


def descobrir(timeout=3.0):
    """Broadcast de registo WiZ; devolve lista de lampadas encontradas."""
    try:
        meu_ip = _ip_local()
    except OSError:
        meu_ip = "0.0.0.0"
    base = ".".join(meu_ip.split(".")[:3]) + ".255" if meu_ip != "0.0.0.0" \
        else "255.255.255.255"
    mensagem = {"method": "registration",
                "params": {"phoneMac": "AAAAAAAAAAAA", "register": False,
                           "phoneIp": meu_ip, "id": "1"}}
    encontradas = []
    mac_alvo = (_config_geral().get("mac") or "").replace(":", "").lower()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.5)
    try:
        for destino in {base, "255.255.255.255"}:
            try:
                sock.sendto(json.dumps(mensagem).encode(), (destino, PORTA_WIZ))
            except OSError:
                pass
        fim = time.time() + timeout
        while time.time() < fim:
            try:
                dados, endereco = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                resposta = json.loads(dados.decode("utf-8", "replace"))
            except ValueError:
                continue
            mac = (resposta.get("result") or {}).get("mac")
            if endereco[0] not in [e["ip"] for e in encontradas]:
                encontradas.append({"ip": endereco[0], "mac": mac})
            # achou a lampada conhecida: nao esperar a janela inteira
            if mac_alvo and (mac or "").lower() == mac_alvo:
                break
            if not mac_alvo and encontradas:
                fim = min(fim, time.time() + 0.4)
    finally:
        sock.close()
    if encontradas:
        # preferir a lampada "wc" conhecida (MAC do config, se houver)
        mac_alvo = (_config_geral().get("mac") or "").replace(":", "").lower()
        escolhida = next((e for e in encontradas
                          if mac_alvo and (e.get("mac") or "").lower() == mac_alvo),
                         encontradas[0])
        _guardar_ip(escolhida["ip"], escolhida.get("mac"))
    return encontradas


def _garantir_ip():
    """Devolve (ip, resposta_getPilot_ou_None) para nao sondar 2x."""
    ip = _ip_guardado()
    if ip:
        resposta = _enviar(ip, {"method": "getPilot", "params": {}},
                           timeout=0.7)
        if resposta:
            return ip, resposta
    encontradas = descobrir(timeout=1.5)
    return (encontradas[0]["ip"], None) if encontradas else (None, None)


def estado():
    with _lock:
        ip, resposta = _garantir_ip()
        if not ip:
            return {"ok": False, "erro": "lampada WiZ nao encontrada na rede "
                    "(confirma que esta ligada no interruptor e no Wi-Fi)"}
        if not resposta:
            resposta = _enviar(ip, {"method": "getPilot", "params": {}})
        if not resposta or "result" not in resposta:
            return {"ok": False, "ip": ip, "erro": "sem resposta da lampada"}
        r = resposta["result"]
        return {"ok": True, "ip": ip, "mac": r.get("mac") or _cache["mac"],
                "ligada": bool(r.get("state")), "brilho": r.get("dimming"),
                "cor_rgb": [r.get("r"), r.get("g"), r.get("b")],
                "temperatura_k": r.get("temp"), "cena": r.get("sceneId")}


def definir(params):
    """params WiZ setPilot ja validados pelo router."""
    with _lock:
        ip, _probe = _garantir_ip()
        if not ip:
            return {"ok": False, "erro": "lampada WiZ nao encontrada na rede"}
        resposta = _enviar(ip, {"method": "setPilot", "params": params})
        if not resposta:
            return {"ok": False, "ip": ip, "erro": "sem resposta da lampada"}
        sucesso = (resposta.get("result") or {}).get("success")
        return {"ok": bool(sucesso), "ip": ip, "aplicou": params}
