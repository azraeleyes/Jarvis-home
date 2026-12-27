#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Modulo PS5 do Jarvis Casa — descoberta e despertar por rede local.

Protocolo "second screen" da PlayStation (o mesmo do ps4-waker e do
playactor, projetos open-source):
  - descoberta: broadcast UDP — PS5 porta 9302 / protocolo 00030010;
    PS4 porta 987 / protocolo 00020020 (enviamos os dois)
        SRCH * HTTP/1.1
        device-discovery-protocol-version:<protocolo>
    A consola responde com cabecalhos tipo HTTP: host-name, host-type
    (PS5), system-version, host-request-port e o estado na linha de
    estado (200 = ligada, 620 = modo de repouso/standby).
  - despertar: unicast UDP porta 9302 na PS5 (987 na PS4)
        WAKEUP * HTTP/1.1
        client-type:vr
        auth-type:R
        model:w
        app-type:r
        user-credential:<hex>
        device-discovery-protocol-version:<protocolo>

HONESTIDADE: o WAKEUP so e aceite com a "user-credential" certa — e o
PSN account ID (hexadecimal) obtido no emparelhamento second-screen
da consola com a conta. Sem credencial a PS5 ignora o WAKEUP em
silencio; este modulo NAO finge que acordou. O emparelhamento completo
(troca do codigo de 8 digitos) esta fora do ambito: a credencial e
fornecida manualmente na seccao "ps5" do config.json (ver LEIAME).

Pre-requisitos na PS5 (modo de repouso):
  Definicoes > Sistema > Poupanca de energia > Funcionalidades
  disponiveis no modo de repouso > "Manter ligacao a Internet" E
  "Ativar ligar a PS5 a partir da rede" ligados. Sem isto a consola
  nem responde a descoberta em repouso.

Config (config.json, seccao "ps5", tudo opcional):
  {"user_credential": "<hex>", "ip": ""}
  ip fixo: se preenchido, a descoberta tambem pergunta diretamente
  a esse IP (util se o broadcast for filtrado pelo router/AP).
Sem shell, so biblioteca padrao, timeouts curtos, erros graciosos.
A credencial nunca e devolvida nas respostas nem escrita em logs.
"""
import json
import os
import re
import socket
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
PORTA_PS4 = 987
PORTA_PS5 = 9302
PORTA_PS = PORTA_PS5  # compatibilidade
VERSAO_PS5 = "1.3-ps5-wake"
PROTO_PS4 = "00020020"
PROTO_PS5 = "00030010"
PROTO = PROTO_PS5
# (porta, protocolo) por tipo de consola
CANAIS = ((PORTA_PS5, PROTO_PS5), (PORTA_PS4, PROTO_PS4))

_lock = threading.Lock()

def _msg_srch(proto):
    return ("SRCH * HTTP/1.1\n"
            f"device-discovery-protocol-version:{proto}\n").encode()


_MSG_SRCH = _msg_srch(PROTO_PS5)


def _config():
    try:
        with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        seccao = cfg.get("ps5")
        return seccao if isinstance(seccao, dict) else {}
    except (OSError, ValueError):
        return {}


def _credencial():
    """User-credential validada (hex) ou '' se ausente/invalida."""
    cred = str(_config().get("user_credential") or "").strip()
    if cred and re.fullmatch(r"[0-9a-fA-F]+", cred):
        return cred
    return ""


def configurada():
    """True se ha credencial valida para tentar acordar a PS5."""
    return bool(_credencial())


def _ip_local():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    finally:
        s.close()


def _analisar_resposta(dados, ip, porta=None):
    """Resposta SRCH (cabecalhos tipo HTTP) -> dict, ou None."""
    try:
        texto = dados.decode("utf-8", "replace")
    except Exception:
        return None
    linhas = [l.strip() for l in texto.replace("\r", "").split("\n")
              if l.strip()]
    if not linhas:
        return None
    m = re.match(r"HTTP/1\.1\s+(\d+)\s*(.*)", linhas[0])
    if not m:
        return None
    codigo = int(m.group(1))
    cab = {}
    for linha in linhas[1:]:
        if ":" in linha:
            chave, valor = linha.split(":", 1)
            cab[chave.strip().lower()] = valor.strip()
    if codigo == 200:
        estado = "ligada"
    elif codigo == 620:
        estado = "repouso"
    else:
        estado = "desconhecido"
    return {"ip": ip,
            "nome": cab.get("host-name"),
            "tipo": cab.get("host-type"),
            "estado": estado,
            "codigo_estado": codigo,
            "versao_sistema": cab.get("system-version"),
            "porta_pedido": cab.get("host-request-port"),
            "versao_protocolo": cab.get(
                "device-discovery-protocol-version"),
            "porta_descoberta": porta}


def _descobrir_detalhe(timeout=2.5):
    """Broadcast SRCH; devolve (lista de consolas, diagnostico).

    Windows: um UDP para porta fechada/inalcancavel gera ICMP
    port-unreachable e o recv seguinte levanta ConnectionResetError
    (10054). Isso NAO e fatal — ignorar e continuar ate ao fim da
    janela, senao a descoberta sai em ~0,3 s sem ouvir a PS5.
    O SRCH e reenviado a 0 / 0,8 / 1,6 s (UDP perde-se).
    """
    destinos = {"255.255.255.255"}
    meu_ip = None
    try:
        meu_ip = _ip_local()
        destinos.add(".".join(meu_ip.split(".")[:3]) + ".255")
    except OSError:
        pass
    ip_fixo = str(_config().get("ip") or "").strip()
    if ip_fixo:
        destinos.add(ip_fixo)
    diag = {"destinos": sorted(destinos),
            "ip_fixo": ip_fixo or None,
            "ip_local": meu_ip,
            "erros_recv": 0,
            "erros_envio": 0,
            "envios": 0,
            "portas": [porta for porta, _ in CANAIS]}
    encontradas = {}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        # Windows: desligar o 10054 (SIO_UDP_CONNRESET) se der.
        if hasattr(socket, "SIO_UDP_CONNRESET"):
            try:
                sock.ioctl(socket.SIO_UDP_CONNRESET, False)
            except OSError:
                pass
        # Ligar a origem ao IP da LAN ajuda em PC multi-homed
        # (ex.: Tailscale presente); sem isto, fallback sem bind.
        if meu_ip:
            try:
                sock.bind((meu_ip, 0))
            except OSError:
                pass
        inicio = time.time()
        fim = inicio + timeout
        proximos_envios = [inicio + d for d in (0.0, 0.8, 1.6)
                           if d < timeout]
        while time.time() < fim:
            agora = time.time()
            while proximos_envios and proximos_envios[0] <= agora:
                proximos_envios.pop(0)
                for destino in destinos:
                    for porta, proto in CANAIS:
                        try:
                            sock.sendto(_msg_srch(proto), (destino, porta))
                            diag["envios"] += 1
                        except OSError:
                            diag["erros_envio"] += 1
            espera = min(0.2, fim - time.time())
            if proximos_envios:
                espera = min(espera,
                             max(0.01, proximos_envios[0] - time.time()))
            if espera <= 0:
                break
            sock.settimeout(espera)
            try:
                dados, endereco = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                # 10054 e afins: contar, respirar e continuar a ouvir.
                diag["erros_recv"] += 1
                time.sleep(0.05)
                continue
            consola = _analisar_resposta(dados, endereco[0], endereco[1])
            if consola and endereco[0] not in encontradas:
                encontradas[endereco[0]] = consola
        diag["duracao_s"] = round(time.time() - inicio, 2)
    finally:
        sock.close()
    lista = list(encontradas.values())
    # PS5 primeiro, depois o resto (PS4 tambem responde a este protocolo)
    lista.sort(key=lambda c: 0 if (c.get("tipo") or "").upper() == "PS5"
               else 1)
    return lista, diag


def descobrir(timeout=2.5):
    """Broadcast SRCH; devolve lista de consolas PlayStation encontradas."""
    return _descobrir_detalhe(timeout)[0]


def _escolher(lista):
    for consola in lista:
        if (consola.get("tipo") or "").upper() == "PS5":
            return consola
    return lista[0] if lista else None


def estado():
    with _lock:
        lista, diag = _descobrir_detalhe()
        consola = _escolher(lista)
        if not consola:
            return {"ok": False, "encontrada": False,
                    "credencial_configurada": configurada(),
                    "diagnostico": diag,
                    "erro": "PS5 nao encontrada na rede (confirma: mesma "
                            "rede que o PC; em repouso, 'Manter ligacao a "
                            "Internet' + 'Ativar ligar a PS5 a partir da "
                            "rede' ligados nas definicoes de poupanca de "
                            "energia)"}
        return {"ok": True, "encontrada": True,
                "credencial_configurada": configurada(), **consola}


def _canais_para(tipo):
    tipo = (tipo or "").upper()
    if tipo == "PS5":
        return ((PORTA_PS5, PROTO_PS5),)
    if tipo == "PS4":
        return ((PORTA_PS4, PROTO_PS4),)
    return CANAIS


def _enviar_wakeup(ip, credencial, tipo=None):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _ in range(3):  # UDP perde-se; 3 tentativas como o ps4-waker
            for porta, proto in _canais_para(tipo):
                mensagem = ("WAKEUP * HTTP/1.1\n"
                            "client-type:vr\n"
                            "auth-type:R\n"
                            "model:w\n"
                            "app-type:r\n"
                            f"user-credential:{credencial}\n"
                            "device-discovery-protocol-version:"
                            f"{proto}\n").encode()
                sock.sendto(mensagem, (ip, porta))
            time.sleep(0.4)
    finally:
        sock.close()


def ligar():
    """Acorda a PS5 do modo de repouso. Exige user-credential no config."""
    with _lock:
        lista, diag = _descobrir_detalhe()
        consola = _escolher(lista)
        if not consola:
            return {"ok": False, "encontrada": False,
                    "diagnostico": diag,
                    "erro": "PS5 nao encontrada na rede — nao da para "
                            "acordar o que nao responde. Confirma as "
                            "opcoes de rede no modo de repouso (ver "
                            "LEIAME, seccao PS5)."}
        if consola["estado"] == "ligada":
            return {"ok": True, "encontrada": True, "ja_ligada": True,
                    **consola}
        credencial = _credencial()
        if not credencial:
            return {"ok": False, "encontrada": True,
                    "credencial_configurada": False, **consola,
                    "erro": "falta a user-credential no config.json "
                            "(seccao \"ps5\"): sem ela a PS5 ignora o "
                            "WAKEUP. E o PSN account ID em hexadecimal, "
                            "obtido no emparelhamento second-screen — "
                            "passos no LEIAME, seccao PS5."}
        try:
            _enviar_wakeup(consola["ip"], credencial, consola.get("tipo"))
        except OSError as ex:
            return {"ok": False, "encontrada": True, **consola,
                    "erro": f"falha a enviar WAKEUP: {ex}"}
        # Confirmar: a consola deve passar de 620 (repouso) a 200.
        # Na PS5 real (2026-12-27) demorou mais de 5 s a confirmar;
        # sondar durante ~25 s antes de declarar falha.
        depois = None
        for _ in range(6):
            time.sleep(2.0)
            depois = _escolher(descobrir(timeout=2.0))
            if depois and depois["estado"] == "ligada":
                break
        acordou = bool(depois and depois["estado"] == "ligada")
        return {"ok": acordou, "encontrada": True,
                "wakeup_enviado": True, "acordou": acordou,
                **(depois or consola),
                **({} if acordou else
                   {"erro": "WAKEUP enviado mas a PS5 nao confirmou "
                            "ligada — credencial errada ou opcoes de "
                            "rede no repouso desligadas"})}
