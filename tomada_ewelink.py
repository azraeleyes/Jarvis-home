#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modulo tomada SONOFF/eWeLink do Jarvis Casa (cloud eWeLink v2).

Login com email/password da seccao "ewelink" do config.json (so no PC).
Regiao EU por omissao. Token guardado em ewelink_token.json e reutilizado
ate expirar; login falhado tem cooldown de 5 min para nunca martelar a
conta (rate limit / bloqueio). Descobre os dispositivos da conta e escolhe
a tomada (SONOFF S26 ou a primeira com switch); pode ser forcada com
"device_id" no config.
"""
import base64
import hashlib
import hmac
import json
import os
import threading
import time
import urllib.request
import urllib.error

BASE = os.path.dirname(os.path.abspath(__file__))
FICHEIRO_TOKEN = os.path.join(BASE, "ewelink_token.json")
VERSAO_TOMADA = "1.0-ewelink-cloud"
# Credenciais publicas da app eWeLink (as mesmas que a comunidade usa:
# Home Assistant/SonoffLAN). Nao sao credenciais pessoais.
# Credenciais da app eWeLink: preenche "app_id"/"app_secret" na seccao
# "ewelink" do config.json (as da app oficial/comunidade SonoffLAN).
def _app_id():
    return (_config().get("app_id") or "").strip()

def _app_secret():
    return (_config().get("app_secret") or "").strip()
COOLDOWN_LOGIN = 300  # segundos apos login falhado

_lock = threading.Lock()
_estado = {"token": None, "regiao": "eu", "dispositivo": None,
           "ultimo_login_falhado": 0, "erro": None}


def _config():
    try:
        with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        seccao = cfg.get("ewelink")
        return seccao if isinstance(seccao, dict) else {}
    except (OSError, ValueError):
        return {}


def configurada():
    cfg = _config()
    email = (cfg.get("email") or "").strip()
    return bool(email and cfg.get("password") and "O_TEU" not in email
                and cfg.get("app_id") and cfg.get("app_secret"))


def _assinar(corpo_bytes):
    return base64.b64encode(
        hmac.new(_app_secret().encode(), corpo_bytes, hashlib.sha256).digest()
    ).decode()


def _pedido(metodo, caminho, corpo=None, token=None, regiao="eu", timeout=15):
    url = f"https://{regiao}-apia.coolkit.cc{caminho}"
    dados = json.dumps(corpo).encode() if corpo is not None else None
    req = urllib.request.Request(url, data=dados, method=metodo)
    req.add_header("Content-Type", "application/json")
    req.add_header("X-CK-Appid", _app_id())
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    elif dados:
        req.add_header("Authorization", f"Sign {_assinar(dados)}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return {"error": e.code, "msg": str(e)}
    except Exception as e:
        return {"error": -1, "msg": f"{type(e).__name__}: {e}"}


def _guardar_token(token, regiao):
    _estado["token"], _estado["regiao"] = token, regiao
    try:
        with open(FICHEIRO_TOKEN, "w", encoding="utf-8") as f:
            json.dump({"token": token, "regiao": regiao,
                       "guardado_em": int(time.time())}, f)
    except OSError:
        pass


def _token_guardado():
    if _estado["token"]:
        return _estado["token"], _estado["regiao"]
    try:
        with open(FICHEIRO_TOKEN, encoding="utf-8") as f:
            dados = json.load(f)
        if dados.get("token"):
            _estado["token"] = dados["token"]
            _estado["regiao"] = dados.get("regiao") or "eu"
            return _estado["token"], _estado["regiao"]
    except (OSError, ValueError):
        pass
    return None, _config().get("regiao") or "eu"


def _login():
    cfg = _config()
    if not configurada():
        _estado["erro"] = "config.json por preencher (seccao ewelink)"
        return False
    agora = time.time()
    if agora - _estado["ultimo_login_falhado"] < COOLDOWN_LOGIN:
        _estado["erro"] = ("login eWeLink em cooldown apos falha "
                           "(para nao bloquear a conta); tenta mais tarde")
        return False
    regiao = (cfg.get("regiao") or "eu").strip().lower()
    corpo = {"email": cfg["email"].strip(), "password": cfg["password"],
             "countryCode": "+351"}
    resposta = _pedido("POST", "/v2/user/login", corpo, regiao=regiao)
    dados = resposta.get("data") or {}
    # a conta pode viver noutra regiao: a API diz qual
    nova_regiao = dados.get("region")
    if resposta.get("error") == 10004 and nova_regiao and nova_regiao != regiao:
        resposta = _pedido("POST", "/v2/user/login", corpo, regiao=nova_regiao)
        dados = resposta.get("data") or {}
        regiao = nova_regiao
    token = dados.get("at")
    if resposta.get("error") != 0 or not token:
        _estado["ultimo_login_falhado"] = agora
        _estado["erro"] = (f"login eWeLink falhou (erro {resposta.get('error')}: "
                           f"{resposta.get('msg')}); confirma email/password "
                           "na app eWeLink. Nao vou repetir ja para nao "
                           "bloquear a conta.")
        return False
    _guardar_token(token, regiao)
    _estado["erro"] = None
    return True


def _com_token(funcao):
    """Executa funcao(token, regiao); se o token expirou, reloga 1 vez."""
    token, regiao = _token_guardado()
    if not token:
        if not _login():
            return None
        token, regiao = _estado["token"], _estado["regiao"]
    resposta = funcao(token, regiao)
    if isinstance(resposta, dict) and resposta.get("error") in (401, 402, 406):
        _estado["token"] = None
        try:
            os.remove(FICHEIRO_TOKEN)
        except OSError:
            pass
        if not _login():
            return None
        resposta = funcao(_estado["token"], _estado["regiao"])
    return resposta


def _descobrir_dispositivo():
    if _estado["dispositivo"]:
        return _estado["dispositivo"]
    cfg = _config()
    resposta = _com_token(lambda t, r: _pedido(
        "GET", "/v2/device/thing?num=0", token=t, regiao=r))
    if not resposta or resposta.get("error") != 0:
        _estado["erro"] = _estado["erro"] or \
            f"nao consegui listar dispositivos eWeLink: {resposta}"
        return None
    itens = ((resposta.get("data") or {}).get("thingList")) or []
    dispositivos = []
    for item in itens:
        dados = item.get("itemData") or {}
        if dados.get("deviceid"):
            dispositivos.append(dados)
    if not dispositivos:
        _estado["erro"] = "nenhum dispositivo na conta eWeLink"
        return None
    alvo = str(cfg.get("device_id") or "").strip()
    escolhido = None
    if alvo:
        escolhido = next((d for d in dispositivos
                          if d.get("deviceid") == alvo), None)
    if escolhido is None:
        # preferir tomada SONOFF (S26) / com switch
        def pontos(d):
            texto = f"{d.get('name','')} {d.get('productModel','')}".lower()
            p = 0
            if "aquecedor" in texto:
                p += 4
            if "s26" in texto:
                p += 3
            if "switch" in (d.get("params") or {}):
                p += 2
            if d.get("online"):
                p += 1
            return p
        escolhido = max(dispositivos, key=pontos)
    _estado["dispositivo"] = escolhido
    return escolhido


def estado():
    with _lock:
        if not configurada():
            return {"ok": False, "erro": "sem config (seccao ewelink do config.json)"}
        disp = _descobrir_dispositivo()
        if not disp:
            return {"ok": False, "erro": _estado["erro"]}
        # refrescar estado do dispositivo escolhido
        resposta = _com_token(lambda t, r: _pedido(
            "GET", "/v2/device/thing?num=0", token=t, regiao=r))
        if resposta and resposta.get("error") == 0:
            for item in ((resposta.get("data") or {}).get("thingList")) or []:
                dados = item.get("itemData") or {}
                if dados.get("deviceid") == disp.get("deviceid"):
                    disp = dados
                    _estado["dispositivo"] = dados
                    break
        params = disp.get("params") or {}
        return {"ok": True, "nome": disp.get("name"),
                "modelo": disp.get("productModel"),
                "online": bool(disp.get("online")),
                "ligada": params.get("switch") == "on"}


def definir(ligada):
    with _lock:
        if not configurada():
            return {"ok": False, "erro": "sem config (seccao ewelink do config.json)"}
        disp = _descobrir_dispositivo()
        if not disp:
            return {"ok": False, "erro": _estado["erro"]}
        corpo = {"type": 1, "id": disp["deviceid"],
                 "params": {"switch": "on" if ligada else "off"}}
        resposta = _com_token(lambda t, r: _pedido(
            "POST", "/v2/device/thing/status", corpo, token=t, regiao=r))
        if not resposta or resposta.get("error") != 0:
            return {"ok": False,
                    "erro": f"eWeLink recusou: {resposta}"}
        return {"ok": True, "nome": disp.get("name"), "ligada": bool(ligada)}
