#!/usr/bin/env python3
# Modulo TVs do Jarvis Casa (reutilizado da ponte tv_sala v2.0).
# Corre no PC (rede de casa). A Muse alcanca este programa pela rede
# privada Tailscale; o programa fala com a TV pela rede local:
#   - estado/info: REST http://TV:8001/api/v2/
#   - teclas:      websocket wss://TV:8002 (token de emparelhamento)
#   - ligar:       Wake-on-LAN para o MAC da TV (+ KEY_POWER se preciso)
# Sem SmartThings, sem cloud, sem mensalidade.
import base64
import concurrent.futures
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

PASTA = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(PASTA, "tv_config.json")
lock = threading.Lock()


VERSAO_TV = "2.2-upnp-ip-ws-persistente (modulo tv)"
TVS_CONHECIDAS = {
    "sala": {"ip": "192.168.1.XXX", "mac": "AA:BB:CC:DD:EE:FF",
             "macs": ["AA:BB:CC:DD:EE:FF"], "nome": "TV sala",
             "modelo": "QE55Q65AAUXXC"},
    "luana": {"ip": "192.168.1.XXX", "mac": "AA:BB:CC:DD:EE:FF",
              "macs": ["AA:BB:CC:DD:EE:FF"], "nome": "TV Luana",
              "modelo": "UE55AU7105KXXC"},
}


def carregar_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except Exception:
        cfg = {}
    if "tvs" not in cfg:
        # migra formato antigo (uma TV) preservando token de emparelhamento
        tvs = {nome: dict(dados) for nome, dados in TVS_CONHECIDAS.items()}
        if cfg.get("ip"):
            chave = "luana" if "luana" in (cfg.get("nome") or "").lower() \
                else "sala"
            tvs[chave].update({k: cfg[k] for k in
                               ("ip", "mac", "macs", "nome", "modelo", "token")
                               if cfg.get(k)})
        cfg = {"tvs": tvs}
    for nome, dados in TVS_CONHECIDAS.items():
        cfg["tvs"].setdefault(nome, dict(dados))
    return cfg


def cfg_tv(cfg, nome):
    nome = (nome or "sala").strip().lower()
    if nome not in cfg["tvs"]:
        nome = "sala"
    resultado = cfg["tvs"][nome]
    resultado["_nome"] = nome
    return resultado


def guardar_config(cfg):
    limpo = json.loads(json.dumps(cfg))
    for dados in limpo.get("tvs", {}).values():
        dados.pop("_nome", None)
    with open(CONFIG, "w", encoding="utf-8") as f:
        json.dump(limpo, f, indent=2, ensure_ascii=False)


def rest_info(ip, timeout=2):
    req = urllib.request.Request(f"http://{ip}:8001/api/v2/")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def estado_tv(cfg, timeout=3):
    ip = cfg.get("ip")
    if not ip:
        return {"ok": False, "erro": "TV ainda nao descoberta. Abre /descobrir."}
    try:
        info = rest_info(ip, timeout=timeout)
        dev = info.get("device", {})
        return {
            "ok": True,
            "ip": ip,
            "nome": dev.get("name"),
            "modelo": dev.get("modelName"),
            "estado": dev.get("PowerState"),
            "mac": cfg.get("mac"),
        }
    except Exception as e:
        return {"ok": True, "ip": ip, "estado": "off/inacessivel", "detalhe": str(e)}


def ip_local():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    finally:
        s.close()


def descobrir():
    base = ".".join(ip_local().split(".")[:3])
    candidatos = [f"{base}.{i}" for i in range(1, 255)]

    def testar(ip):
        try:
            info = rest_info(ip, timeout=1)
            dev = info.get("device", {})
            if dev:
                return ip, dev
        except Exception:
            pass
        return None

    encontradas = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        for resultado in ex.map(testar, candidatos):
            if resultado:
                ip, dev = resultado
                mac = dev.get("ethernetMac") or dev.get("mac") or dev.get("wifiMac")
                macs = [m for m in (dev.get("ethernetMac"), dev.get("mac"),
                                    dev.get("wifiMac")) if m]
                chave = "luana" if "luana" in (dev.get("name") or "").lower() \
                    else "sala"
                cfg = carregar_config()
                cfg["tvs"][chave].update(
                    {"ip": ip, "mac": mac,
                     "macs": list(dict.fromkeys(macs)),
                     "nome": dev.get("name"), "modelo": dev.get("modelName")})
                guardar_config(cfg)
                encontradas.append({"tv": chave, "ip": ip,
                                    "nome": dev.get("name"),
                                    "modelo": dev.get("modelName"),
                                    "mac": mac,
                                    "estado": dev.get("PowerState")})
    if encontradas:
        return {"ok": True, "tvs": encontradas}
    return {"ok": False, "erro": "Nenhuma TV Samsung encontrada na rede local. "
            "Confirma que a TV esta ligada e na mesma rede que o PC."}


def wake_on_lan(mac):
    if not mac:
        return False
    limpo = mac.replace(":", "").replace("-", "")
    pacote = b"\xff" * 6 + bytes.fromhex(limpo) * 16
    base = ".".join(ip_local().split(".")[:3]) + ".255"
    for destino in (base, "255.255.255.255"):
        for porta in (9, 7):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            try:
                for _ in range(3):
                    s.sendto(pacote, (destino, porta))
            finally:
                s.close()
    return True


# --- cliente websocket minimo (stdlib) para wss://TV:8002 ---
def ws_ligar(ip, token):
    ctx = ssl._create_unverified_context()
    sock = ctx.wrap_socket(socket.create_connection((ip, 8002), timeout=8),
                           server_hostname=ip)
    nome = base64.b64encode("Muse".encode()).decode()
    caminho = f"/api/v2/channels/samsung.remote.control?name={nome}"
    if token:
        caminho += f"&token={token}"
    chave = base64.b64encode(os.urandom(16)).decode()
    pedido = (
        f"GET {caminho} HTTP/1.1\r\nHost: {ip}:8002\r\n"
        "Upgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {chave}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    sock.sendall(pedido.encode())
    resposta = b""
    while b"\r\n\r\n" not in resposta:
        parte = sock.recv(4096)
        if not parte:
            raise ConnectionError("TV fechou a ligacao no handshake")
        resposta += parte
    if b" 101" not in resposta.split(b"\r\n", 1)[0]:
        raise ConnectionError("Handshake recusado: " +
                              resposta.split(b"\r\n", 1)[0].decode("utf-8", "replace"))
    resto = resposta.split(b"\r\n\r\n", 1)[1]
    return sock, resto


def ws_enviar(sock, texto):
    dados = texto.encode()
    mascara = os.urandom(4)
    cab = bytearray([0x81])
    if len(dados) < 126:
        cab.append(0x80 | len(dados))
    elif len(dados) < 65536:
        cab.append(0x80 | 126)
        cab += struct.pack(">H", len(dados))
    else:
        cab.append(0x80 | 127)
        cab += struct.pack(">Q", len(dados))
    cab += mascara
    mascarado = bytes(b ^ mascara[i % 4] for i, b in enumerate(dados))
    sock.sendall(bytes(cab) + mascarado)


def ws_receber(sock, buffer, timeout=10):
    sock.settimeout(timeout)
    mensagens = []
    fim = time.time() + timeout
    while time.time() < fim:
        while len(buffer) < 2:
            parte = sock.recv(4096)
            if not parte:
                return mensagens, buffer
            buffer += parte
        opcode = buffer[0] & 0x0F
        tamanho = buffer[1] & 0x7F
        pos = 2
        if tamanho == 126:
            while len(buffer) < pos + 2:
                buffer += sock.recv(4096)
            tamanho = struct.unpack(">H", buffer[pos:pos + 2])[0]
            pos += 2
        elif tamanho == 127:
            while len(buffer) < pos + 8:
                buffer += sock.recv(4096)
            tamanho = struct.unpack(">Q", buffer[pos:pos + 8])[0]
            pos += 8
        while len(buffer) < pos + tamanho:
            parte = sock.recv(4096)
            if not parte:
                return mensagens, buffer
            buffer += parte
        payload = buffer[pos:pos + tamanho]
        buffer = buffer[pos + tamanho:]
        if opcode == 1:
            mensagens.append(payload.decode("utf-8", "replace"))
            return mensagens, buffer
        if opcode == 8:
            return mensagens, buffer
    return mensagens, buffer


# --- pool websocket persistente (2026-12-29) ---
# Uma ligacao wss://TV:8002 reutilizada entre comandos: toques seguidos
# (volume/canal +/-) nao pagam handshake+emparelhamento de cada vez.
# O _lock_tv do jarvis_agente serializa os comandos, por isso o pool
# nao precisa de lock proprio alem de proteger o dicionario.
_ws_pool = {}
_ws_pool_lock = threading.Lock()
_WS_IDLE_MAX = 90  # segundos; depois disso reconecta antes de enviar


def _ws_fechar(nome):
    with _ws_pool_lock:
        entrada = _ws_pool.pop(nome, None)
    if entrada:
        try:
            entrada["sock"].close()
        except Exception:
            pass


def _ws_obter(cfg, cfg_total=None):
    """Devolve (sock, buffer, reutilizada). Abre+emparelha se preciso."""
    nome = cfg.get("_nome") or cfg.get("ip")
    with _ws_pool_lock:
        entrada = _ws_pool.get(nome)
    if entrada and time.time() - entrada["usada"] < _WS_IDLE_MAX \
            and entrada.get("ip") == cfg.get("ip"):
        return entrada["sock"], entrada["buffer"], True
    if entrada:
        _ws_fechar(nome)
    ip = cfg.get("ip")
    if not ip:
        raise ConnectionError("TV nao descoberta. Abre /descobrir com a TV ligada.")
    sock, buffer = ws_ligar(ip, cfg.get("token"))
    try:
        mensagens, buffer = ws_receber(
            sock, buffer, timeout=60 if not cfg.get("token") else 8)
    except (TimeoutError, socket.timeout):
        if not cfg.get("token"):
            sock.close()
            raise ConnectionError(
                "A TV deve estar a mostrar 'Permitir?'. "
                "Aceita com o comando e tenta outra vez.")
        mensagens = []
    for m in mensagens:
        try:
            evento = json.loads(m)
        except Exception:
            continue
        novo = (evento.get("data") or {}).get("token")
        if novo and novo != cfg.get("token"):
            cfg["token"] = novo
            if cfg_total is not None:
                guardar_config(cfg_total)
    with _ws_pool_lock:
        _ws_pool[nome] = {"sock": sock, "buffer": buffer,
                          "usada": time.time(), "ip": ip}
    return sock, buffer, False


def _ws_guardar(cfg, sock, buffer):
    nome = cfg.get("_nome") or cfg.get("ip")
    with _ws_pool_lock:
        if nome in _ws_pool and _ws_pool[nome]["sock"] is sock:
            _ws_pool[nome]["buffer"] = buffer
            _ws_pool[nome]["usada"] = time.time()


def enviar_teclas(cfg, teclas, cfg_total=None, intervalo=0.3):
    """Envia teclas pela ligacao websocket persistente do pool.

    Se a ligacao reutilizada tiver morrido, reconecta e reenvia uma vez
    -- exceto teclas toggle (POWER/MUTE), onde um reenvio podia desfazer
    o efeito se a primeira tiver chegado.
    """
    if not cfg.get("ip"):
        return {"ok": False, "erro": "TV nao descoberta. Abre /descobrir com a TV ligada."}
    teclas = list(teclas)
    intervalo = max(0.02, min(float(intervalo), 0.5))
    toggle = any(t in ("KEY_POWER", "KEY_MUTE") for t in teclas)
    for tentativa in (1, 2):
        try:
            sock, buffer, reutilizada = _ws_obter(cfg, cfg_total)
        except Exception as e:
            return {"ok": False, "erro": str(e)}
        inicio = time.time()
        try:
            for i, tecla in enumerate(teclas):
                comando = {"method": "ms.remote.control",
                           "params": {"Cmd": "Click", "DataOfCmd": tecla,
                                      "Option": "false",
                                      "TypeOfRemote": "SendRemoteKey"}}
                ws_enviar(sock, json.dumps(comando))
                if i < len(teclas) - 1:
                    time.sleep(intervalo)
            _ws_guardar(cfg, sock, buffer)
            return {"ok": True, "teclas": teclas, "enviadas": len(teclas),
                    "intervalo_ms": int(intervalo * 1000),
                    "ws_reutilizada": reutilizada,
                    "duracao_segundos": round(time.time() - inicio, 3)}
        except Exception as e:
            _ws_fechar(cfg.get("_nome") or cfg.get("ip"))
            if tentativa == 1 and reutilizada and not toggle:
                continue
            return {"ok": False, "erro": str(e)}

def enviar_tecla(cfg, tecla, cfg_total=None):
    resultado = enviar_teclas(cfg, [tecla], cfg_total)
    if resultado.get("ok"):
        return {"ok": True, "tecla": tecla}
    return resultado


# --- UPnP RenderingControl 9197 + IP Control 1516 (2026-12-29) ---
# Provado ao vivo na TV sala (QE55Q65AAUXXC): /dmr anuncia
# /upnp/control/RenderingControl1; GetVolume=14 em 19 ms, GetMute em
# 9 ms. IP Control ja emparelhado (ip_token na config): getTVStates,
# directChannelControl (dtv/air/8), muteControl, directVolumeControl,
# inputSourceControl e powerControl responderam ~100 ms.
# Nota: GetMute UPnP devolveu 1 com IP muteOff -- o mudo do renderer
# nao e o mudo da TV; para mudo manda o IP Control.
_upnp_url_cache = {}


def _upnp_control_url(cfg):
    ip = cfg.get("ip")
    if ip in _upnp_url_cache:
        return _upnp_url_cache[ip]
    url = f"http://{ip}:9197/upnp/control/RenderingControl1"
    try:
        with urllib.request.urlopen(f"http://{ip}:9197/dmr", timeout=2) as r:
            txt = r.read().decode("utf-8", "replace")
        m = re.search(r"<controlURL>([^<]*RenderingControl[^<]*)</controlURL>", txt)
        if m:
            caminho = m.group(1).strip()
            url = caminho if caminho.startswith("http") else \
                f"http://{ip}:9197" + (caminho if caminho.startswith("/")
                                       else "/" + caminho)
    except Exception:
        pass
    _upnp_url_cache[ip] = url
    return url


def _upnp_soap(cfg, acao, args, timeout=2.5):
    corpo = ('<?xml version="1.0" encoding="utf-8"?>'
             '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
             's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
             '<s:Body>'
             f'<u:{acao} xmlns:u="urn:schemas-upnp-org:service:RenderingControl:1">'
             + "".join(f"<{k}>{v}</{k}>" for k, v in args.items()) +
             f'</u:{acao}></s:Body></s:Envelope>')
    req = urllib.request.Request(
        _upnp_control_url(cfg), data=corpo.encode(), method="POST",
        headers={"Content-Type": 'text/xml; charset="utf-8"',
                 "SOAPACTION":
                     f'"urn:schemas-upnp-org:service:RenderingControl:1#{acao}"'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def ler_volume_upnp(cfg):
    txt = _upnp_soap(cfg, "GetVolume", {"InstanceID": 0, "Channel": "Master"})
    m = re.search(r"<CurrentVolume>(\d+)</CurrentVolume>", txt)
    if not m:
        raise ConnectionError(f"GetVolume sem CurrentVolume: {txt[:200]}")
    return int(m.group(1))


def definir_volume_upnp(cfg, nivel):
    _upnp_soap(cfg, "SetVolume",
               {"InstanceID": 0, "Channel": "Master", "DesiredVolume": nivel})
    return ler_volume_upnp(cfg)


def ler_mudo_upnp(cfg):
    txt = _upnp_soap(cfg, "GetMute", {"InstanceID": 0, "Channel": "Master"})
    m = re.search(r"<CurrentMute>(\d+)</CurrentMute>", txt)
    return bool(int(m.group(1))) if m else None


def _ip_chamar(cfg, metodo, extra=None, timeout=6):
    """IP Control com token guardado. Nao emparelha sozinho: sem token
    devolve erro claro (emparelhar mostra prompt na TV, so a pedido)."""
    token = cfg.get("ip_token")
    if not token:
        raise ConnectionError(
            "sem token IP Control: ativa IP Remote na TV "
            "(Definicoes > Ligacao > Rede > Definicoes de especialista > "
            "IP Remote) e emparelha uma vez")
    params = {"AccessToken": token}
    params.update(extra or {})
    r = _ip_control(cfg, metodo, params, timeout=timeout)
    if r.get("error"):
        raise ConnectionError(f"{metodo}: {r['error']}")
    return r.get("result") or {}


def detalhe_tv(cfg, cfg_total=None):
    """Estado rico: UPnP volume + IP fonte/canal/mudo (best effort)."""
    saida = {"ok": True, "tv": cfg.get("_nome"), "ip": cfg.get("ip")}
    inicio = time.time()
    try:
        saida["volume"] = ler_volume_upnp(cfg)
        saida["volume_via"] = "UPnP 9197"
    except Exception as e:
        saida["volume_erro"] = str(e)
    try:
        estados = _ip_chamar(cfg, "getTVStates")
        saida["fonte"] = estados.get("inputSource")
        saida["mudo"] = estados.get("mute") == "muteOn"
        saida["volume_ip"] = estados.get("volume")
        saida["modo_imagem"] = estados.get("pictureMode")
        saida["modo_som"] = estados.get("soundMode")
    except Exception as e:
        saida["ip_erro"] = str(e)
    try:
        canal = _ip_chamar(cfg, "directChannelControl")
        saida["canal"] = {"numero": canal.get("channelNum"),
                          "tipo": canal.get("atvDtv"),
                          "rede": canal.get("airCable")}
    except Exception as e:
        saida["canal_erro"] = str(e)
    saida["duracao_segundos"] = round(time.time() - inicio, 3)
    return saida


def definir_mudo(cfg, ligado, cfg_total=None):
    """Mudo real via IP Control muteControl (UPnP nao e fiavel aqui)."""
    try:
        r = _ip_chamar(cfg, "muteControl",
                       {"mute": "muteOn" if ligado else "muteOff"})
        leitura = _ip_chamar(cfg, "muteControl")
        return {"ok": True, "tv": cfg.get("_nome"),
                "mudo": leitura.get("mute") == "muteOn",
                "via": "IP Control muteControl", "resposta": r}
    except Exception as e:
        return {"ok": False, "erro": str(e)}


def definir_fonte(cfg, nome, cfg_total=None):
    """Fonte direta via IP Control inputSourceControl (TV/HDMI1...)."""
    nome = (nome or "").strip().upper().replace(" ", "")
    if nome in ("HDMI",):
        nome = "HDMI1"
    if nome not in ("TV", "HDMI1", "HDMI2", "HDMI3", "HDMI4"):
        return {"ok": False, "erro": f"fonte desconhecida: {nome}",
                "conhecidas": ["TV", "HDMI1", "HDMI2", "HDMI3", "HDMI4"]}
    try:
        r = _ip_chamar(cfg, "inputSourceControl", {"inputSource": nome})
        leitura = _ip_chamar(cfg, "inputSourceControl")
        return {"ok": True, "tv": cfg.get("_nome"), "fonte": nome,
                "fonte_lida": leitura.get("inputSource"),
                "via": "IP Control inputSourceControl", "resposta": r}
    except Exception as e:
        return {"ok": False, "erro": str(e)}


def canal_direto(cfg, numero, cfg_total=None):
    """Canal digital direto via IP Control; fallback teclas."""
    numero = int(numero)
    try:
        atual = {}
        try:
            atual = _ip_chamar(cfg, "directChannelControl")
        except Exception:
            pass
        rede = atual.get("airCable") or "air"
        r = _ip_chamar(cfg, "directChannelControl",
                       {"atvDtv": "dtv", "airCable": rede,
                        "channelNum": str(numero)})
        time.sleep(0.4)
        leitura = _ip_chamar(cfg, "directChannelControl")
        return {"ok": True, "tv": cfg.get("_nome"), "numero": numero,
                "canal_lido": leitura, "via": "IP Control directChannelControl",
                "resposta": r}
    except Exception as e_ip:
        teclas = ["KEY_TV"] + [f"KEY_{d}" for d in str(numero)] + ["KEY_ENTER"]
        r = enviar_teclas(cfg, teclas, cfg_total, intervalo=0.25)
        r.update({"numero": numero, "via": "teclas (fallback)",
                  "ip_erro": str(e_ip)})
        return r


def definir_volume(cfg, nivel, cfg_total=None, intervalo=0.3):
    """Volume absoluto real via UPnP SetVolume + leitura de confirmacao.

    Fallback antigo (descer 25 + subir N teclas) so se UPnP nao responder.
    Escala da TV 0-100 (leitura provada: 14).
    """
    nivel = int(nivel)
    if not 0 <= nivel <= 100:
        return {"ok": False, "erro": "nivel fora do limite 0-100"}
    inicio = time.time()
    try:
        antes = ler_volume_upnp(cfg)
        depois = definir_volume_upnp(cfg, nivel)
        return {"ok": depois == nivel, "tv": cfg.get("_nome"),
                "nivel": nivel, "volume_antes": antes,
                "volume_lido": depois, "via": "UPnP 9197 SetVolume",
                "duracao_segundos": round(time.time() - inicio, 3)}
    except Exception as e_upnp:
        pass
    nivel_teclas = min(nivel, 50)
    teclas = ["KEY_VOLDOWN"] * 25 + ["KEY_VOLUP"] * nivel_teclas
    resultado = enviar_teclas(cfg, teclas, cfg_total, intervalo=intervalo)
    if resultado.get("ok"):
        resultado = {"ok": True, "tv": cfg.get("_nome"), "nivel": nivel,
                     "via": "teclas (fallback, UPnP falhou)",
                     "upnp_erro": str(e_upnp),
                     "teclas_enviadas": resultado["enviadas"],
                     "duracao_segundos": round(time.time() - inicio, 3)}
    return resultado

def ligar_tv(cfg, cfg_total=None):
    est = estado_tv(cfg)
    if est.get("estado") == "on":
        return {"ok": True, "estado": "on", "nota": "Ja estava ligada."}
    macs = cfg.get("macs") or ([cfg["mac"]] if cfg.get("mac") else [])
    if not macs:
        return {"ok": False, "erro": "MAC desconhecido. Liga a TV uma vez e abre /descobrir."}
    for mac in macs:
        wake_on_lan(mac)
    for i in range(25):
        time.sleep(2)
        if i and i % 5 == 0:
            for mac in macs:
                wake_on_lan(mac)
        est = estado_tv(cfg, timeout=1)
        if est.get("estado") == "on":
            return {"ok": True, "estado": "on"}
        if est.get("estado") == "standby":
            try:
                enviar_tecla(cfg, "KEY_POWER", cfg_total)
            except Exception:
                pass
            time.sleep(3)
            est = estado_tv(cfg, timeout=1)
            if est.get("estado") == "on":
                return {"ok": True, "estado": "on"}
    return {"ok": False, "estado": est.get("estado"),
            "erro": "Wake-on-LAN enviado mas a TV nao acordou. Confirma na TV: "
                    "Definicoes > Geral > Rede > Definicoes de especialista > "
                    "Ligar com dispositivo movel (Power On with Mobile) ativo."}


def desligar_tv(cfg, cfg_total=None):
    est = estado_tv(cfg)
    if est.get("estado") != "on":
        return {"ok": True, "estado": est.get("estado"), "nota": "Nao estava ligada."}
    enviar_tecla(cfg, "KEY_POWER", cfg_total)
    for _ in range(8):
        time.sleep(2)
        est = estado_tv(cfg)
        if est.get("estado") != "on":
            return {"ok": True, "estado": est.get("estado")}
    return {"ok": False, "estado": est.get("estado"),
            "erro": "Tecla de power enviada mas a TV continua ligada."}



def estado_todas():
    cfg = carregar_config()
    from concurrent.futures import ThreadPoolExecutor
    itens = list(cfg["tvs"].items())
    with ThreadPoolExecutor(max_workers=max(1, len(itens))) as ex:
        futuros = {n: ex.submit(estado_tv, d, 1.2) for n, d in itens}
        tvs = {n: f.result() for n, f in futuros.items()}
    return {"ok": True, "versao_modulo": VERSAO_TV, "tvs": tvs}


# --- apps, texto, browser, canal por nome (2026-12-28) -------------------
# IDs conhecidos Samsung Tizen; a lista real da TV (ed.installedApp.get)
# tem prioridade quando responde, para nao depender de IDs decorados.
APPS_CONHECIDAS = {
    "netflix": ("Netflix", "11101200001"),
    "youtube": ("YouTube", "111299001912"),
    "you tube": ("YouTube", "111299001912"),
    "prime video": ("Prime Video", "3201512006785"),
    "amazon prime": ("Prime Video", "3201512006785"),
    "prime": ("Prime Video", "3201512006785"),
    "disney plus": ("Disney+", "3201901017640"),
    "disney": ("Disney+", "3201901017640"),
    "spotify": ("Spotify", "3201606009684"),
    "apple tv": ("Apple TV", "3201807016597"),
    "max": ("Max", "3201601007230"),
    "hbo": ("Max", "3201601007230"),
    "browser": ("Browser", "org.tizen.browser"),
    "navegador": ("Browser", "org.tizen.browser"),
    "internet": ("Browser", "org.tizen.browser"),
}
# MEO RF sem box (Hollywood=61 confirmado por Carlos 2026-12-28)
CANAIS_NOME = {
    "rtp 1": 1, "rtp um": 1, "rtp1": 1, "rtp 2": 2, "rtp2": 2,
    "sic": 3, "tvi": 4, "sic noticias": 5, "rtp 3": 6, "rtp3": 6,
    "cinemundo": 60, "hollywood": 61, "canal hollywood": 61,
    "cmtv": 8, "cm tv": 8,
}


def _norm_nome(s):
    import unicodedata
    s = unicodedata.normalize("NFKD", (s or "").lower())
    return "".join(c for c in s if not unicodedata.combining(c)).strip()


def _ws_sessao(cfg, cfg_total=None):
    """Compat: devolve (sock, buffer) da ligacao persistente."""
    sock, buffer, _ = _ws_obter(cfg, cfg_total)
    return sock, buffer


def _ws_comandos(cfg, comandos, cfg_total=None, esperar=0.6):
    for tentativa in (1, 2):
        sock, buffer, reutilizada = _ws_obter(cfg, cfg_total)
        try:
            for c in comandos:
                ws_enviar(sock, json.dumps(c))
                time.sleep(0.1)
            respostas = []
            if esperar:
                fim = time.time() + esperar
                while time.time() < fim:
                    try:
                        novas, buffer = ws_receber(
                            sock, buffer, timeout=max(0.2, fim - time.time()))
                    except Exception:
                        break
                    if not novas:
                        break
                    respostas += novas
                    if any("installedApp" in r for r in respostas):
                        break
            _ws_guardar(cfg, sock, buffer)
            return respostas
        except Exception:
            _ws_fechar(cfg.get("_nome") or cfg.get("ip"))
            if tentativa == 1 and reutilizada:
                continue
            raise

def listar_apps(cfg, cfg_total=None):
    """Apps instaladas via ed.installedApp.get (best effort)."""
    try:
        respostas = _ws_comandos(cfg, [{
            "method": "ms.channel.emit",
            "params": {"data": "", "event": "ed.installedApp.get", "to": "host"}}],
            cfg_total, esperar=6)
    except Exception as e:
        return {"ok": False, "erro": str(e)}
    for m in respostas:
        try:
            ev = json.loads(m)
        except Exception:
            continue
        dados = (ev.get("data") or {}).get("data") or []
        if dados:
            apps = [{"nome": a.get("name"), "app_id": a.get("appId"),
                     "tipo": a.get("app_type")} for a in dados]
            return {"ok": True, "apps": apps, "total": len(apps)}
    return {"ok": False, "erro": "TV nao devolveu lista de apps",
            "respostas": respostas[:2]}


def _resolver_app(cfg, nome, cfg_total=None):
    chave = _norm_nome(nome)
    lista = listar_apps(cfg, cfg_total)
    if lista.get("ok"):
        for a in lista["apps"]:
            if _norm_nome(a.get("nome")) == chave or \
                    chave in _norm_nome(a.get("nome")):
                return a["nome"], a["app_id"], "lista da TV"
    if chave in APPS_CONHECIDAS:
        n, i = APPS_CONHECIDAS[chave]
        return n, i, "id conhecido"
    for k, (n, i) in APPS_CONHECIDAS.items():
        if k in chave or chave in k:
            return n, i, "id conhecido"
    return None, None, None


def abrir_app(cfg, nome, cfg_total=None, url=None):
    nome_real, app_id, fonte = _resolver_app(cfg, nome, cfg_total)
    if not app_id:
        return {"ok": False, "erro": f"app desconhecida: {nome}",
                "conhecidas": sorted({v[0] for v in APPS_CONHECIDAS.values()})}
    if app_id == "org.tizen.browser":
        return abrir_browser(cfg, url or "https://www.google.com", cfg_total)
    # 1) REST launch
    try:
        req = urllib.request.Request(
            f"http://{cfg['ip']}:8001/api/v2/applications/{app_id}",
            data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            return {"ok": True, "app": nome_real, "app_id": app_id,
                    "via": "REST 8001", "fonte_id": fonte,
                    "http": r.status}
    except Exception as e_rest:
        pass
    # 2) WS ed.apps.launch
    try:
        _ws_comandos(cfg, [{
            "method": "ms.channel.emit",
            "params": {"event": "ed.apps.launch", "to": "host",
                       "data": {"appId": app_id,
                                "action_type": "NATIVE_LAUNCH"}}}],
            cfg_total, esperar=2)
        return {"ok": True, "app": nome_real, "app_id": app_id,
                "via": "WS ed.apps.launch", "fonte_id": fonte}
    except Exception as e:
        return {"ok": False, "app": nome_real, "erro": str(e)}


def _estado_app_rest(cfg, app_id):
    try:
        req = urllib.request.Request(
            f"http://{cfg['ip']}:8001/api/v2/applications/{app_id}")
        with urllib.request.urlopen(req, timeout=4) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"erro": str(e)}


def _ip_control(cfg, metodo, params=None, timeout=10):
    """IP Control JSON-RPC https://TV:1516 (IP Remote)."""
    import ssl as _ssl
    corpo = {"jsonrpc": "2.0", "id": 1, "method": metodo}
    if params is not None:
        corpo["params"] = params
    req = urllib.request.Request(
        f"https://{cfg['ip']}:1516/",
        data=json.dumps(corpo).encode(), method="POST",
        headers={"Accept": "application/json",
                 "Content-Type": "application/json"})
    ctx = _ssl._create_unverified_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _browser_ip_control(cfg, url, cfg_total=None):
    """directAccessControl webBrowser+url: unica via que navega mesmo
    nesta geracao (metaTag WS e ignorado, confirmado 2026-12-28).
    Sem token, emparelha: a TV mostra prompt, Carlos aceita."""
    token = cfg.get("ip_token")
    if not token:
        r = _ip_control(cfg, "createAccessToken", None, timeout=60)
        token = ((r.get("result") or {}).get("AccessToken"))
        if not token:
            raise ConnectionError(f"emparelhamento IP recusado: {r}")
        cfg["ip_token"] = token
        if cfg_total is not None:
            guardar_config(cfg_total)
    r = _ip_control(cfg, "directAccessControl",
                    {"AccessToken": token,
                     "applicationName": "webBrowser", "url": url},
                    timeout=15)
    if r.get("error"):
        raise ConnectionError(str(r["error"]))
    return r


def abrir_browser(cfg, url, cfg_total=None):
    # Browser Tizen: launch correto e NATIVE_LAUNCH com URL no metaTag.
    # DEEP_LINK foi ignorado ao vivo 2026-12-28 (aceite, nada no ecra).
    # Verificar via REST applications/<id> antes de dizer que abriu.
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    tentativas = []

    def verificar():
        # ID real do Browser nesta geracao (2021): 3202010022079.
        # org.tizen.browser da 404 no REST (confirmado ao vivo
        # 2026-12-28) e fazia o agente tentar vias a mais = atraso.
        est = {}
        for _ in range(6):
            time.sleep(2)
            est = _estado_app_rest(cfg, "3202010022079")
            if est.get("visible"):
                return est, True
        return est, bool(est.get("visible"))

    def ws_launch(data):
        _ws_comandos(cfg, [{
            "method": "ms.channel.emit",
            "params": {"event": "ed.apps.launch", "to": "host",
                       "data": data}}], cfg_total, esperar=2)

    # 0) IP Control directAccessControl (navega para o URL)
    try:
        _browser_ip_control(cfg, url, cfg_total)
        est, aberto = verificar()
        tentativas.append({"via": "IP Control directAccessControl",
                           "estado_app": est})
        if aberto:
            return {"ok": True, "app": "Browser", "url": url,
                    "via": "IP Control directAccessControl webBrowser",
                    "verificado": True, "estado_app": est,
                    "nota": "TV nao reporta o URL aberto"}
    except Exception as e:
        tentativas.append({"via": "IP Control directAccessControl",
                           "erro": str(e)})
    # 1) WS NATIVE_LAUNCH + metaTag URL
    try:
        ws_launch({"appId": "org.tizen.browser",
                   "action_type": "NATIVE_LAUNCH", "metaTag": url})
        est, aberto = verificar()
        tentativas.append({"via": "WS NATIVE_LAUNCH+metaTag", "estado_app": est})
        if aberto:
            return {"ok": True, "app": "Browser", "url": url,
                    "via": "WS ed.apps.launch NATIVE_LAUNCH+metaTag",
                    "verificado": True, "estado_app": est, "tentativas": tentativas}
    except Exception as e:
        tentativas.append({"via": "WS NATIVE_LAUNCH+metaTag", "erro": str(e)})
    # 2) REST launch
    try:
        req = urllib.request.Request(
            f"http://{cfg['ip']}:8001/api/v2/applications/3202010022079",
            data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=5) as r:
            http = r.status
        est, aberto = verificar()
        tentativas.append({"via": "REST 8001", "http": http, "estado_app": est})
        if aberto:
            return {"ok": True, "app": "Browser", "url": url,
                    "via": "REST 8001 3202010022079", "verificado": True, "tentativas": tentativas,
                    "estado_app": est,
                    "nota": "URL pode nao ter sido aplicada"}
    except Exception as e:
        tentativas.append({"via": "REST 8001", "erro": str(e)})
    # 3) WS NATIVE_LAUNCH sem metaTag
    try:
        ws_launch({"appId": "org.tizen.browser",
                   "action_type": "NATIVE_LAUNCH"})
        est, aberto = verificar()
        tentativas.append({"via": "WS NATIVE_LAUNCH sem metaTag",
                           "estado_app": est})
        if aberto:
            return {"ok": True, "app": "Browser", "url": url,
                    "via": "WS NATIVE_LAUNCH sem metaTag",
                    "verificado": True, "estado_app": est,
                    "nota": "browser abriu, URL pode nao ter sido aplicada"}
    except Exception as e:
        tentativas.append({"via": "WS NATIVE_LAUNCH sem metaTag",
                           "erro": str(e)})
    return {"ok": False, "app": "Browser", "url": url,
            "erro": "nenhuma tentativa confirmou o browser aberto",
            "tentativas": tentativas}


def escrever_texto(cfg, texto, cfg_total=None):
    """SendInputString: escreve no campo focado (teclado nativo Tizen)."""
    cod = base64.b64encode(texto.encode()).decode()
    try:
        _ws_comandos(cfg, [{
            "method": "ms.remote.control",
            "params": {"Cmd": cod, "DataOfCmd": cod, "Option": "false",
                       "TypeOfRemote": "SendInputString"}}],
            cfg_total, esperar=1)
        return {"ok": True, "texto": texto,
                "nota": "so campos com teclado nativo Tizen; "
                        "Netflix/YouTube podem ignorar"}
    except Exception as e:
        return {"ok": False, "erro": str(e)}


def canal_por_nome(cfg, nome, cfg_total=None):
    chave = _norm_nome(nome)
    n = CANAIS_NOME.get(chave)
    if n is None and chave.isdigit():
        n = int(chave)
    if n is None:
        return {"ok": False, "erro": f"canal desconhecido: {nome}",
                "conhecidos": CANAIS_NOME}
    r = canal_direto(cfg, n, cfg_total)
    r.update({"canal": nome})
    return r
