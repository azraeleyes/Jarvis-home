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


VERSAO_TV = "2.1-volume-rapido (modulo tv)"
TVS_CONHECIDAS = {
    "sala": {"ip": "", "mac": "",
             "macs": [""], "nome": "TV utilizador",
             "modelo": "QE55Q65AAUXXC"},
    "quarto": {"ip": "", "mac": "",
              "macs": [""], "nome": "TV Quarto",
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
            chave = "quarto" if "quarto" in (cfg.get("nome") or "").lower() \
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
                chave = "quarto" if "quarto" in (dev.get("name") or "").lower() \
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


def enviar_teclas(cfg, teclas, cfg_total=None, intervalo=0.3):
    """Envia varias teclas numa so ligacao websocket a TV.

    Antes, cada tecla abria uma ligacao nova (handshake + espera), o que
    tornava o volume absoluto (30x descer + Nx subir) muito lento.
    Aqui o handshake/emparelhamento faz-se uma vez e as teclas seguem
    com um intervalo curto entre elas.
    """
    ip = cfg.get("ip")
    if not ip:
        return {"ok": False, "erro": "TV nao descoberta. Abre /descobrir com a TV ligada."}
    teclas = list(teclas)
    intervalo = max(0.05, min(float(intervalo), 0.5))
    sock, buffer = ws_ligar(ip, cfg.get("token"))
    try:
        # Primeira ligacao: a TV mostra "Permitir?" e devolve um token.
        # Da tempo para ir buscar o comando; se ninguem aceitar, avisa
        # em vez de rebentar com timeout.
        try:
            mensagens, buffer = ws_receber(
                sock, buffer, timeout=60 if not cfg.get("token") else 8)
        except (TimeoutError, socket.timeout):
            if not cfg.get("token"):
                return {"ok": False,
                        "erro": "A TV deve estar a mostrar 'Permitir?'. "
                                "Aceita com o comando e tenta outra vez."}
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
        inicio = time.time()
        for i, tecla in enumerate(teclas):
            comando = {"method": "ms.remote.control",
                       "params": {"Cmd": "Click", "DataOfCmd": tecla,
                                  "Option": "false",
                                  "TypeOfRemote": "SendRemoteKey"}}
            ws_enviar(sock, json.dumps(comando))
            if i < len(teclas) - 1:
                time.sleep(intervalo)
        time.sleep(0.4)
        return {"ok": True, "teclas": teclas, "enviadas": len(teclas),
                "intervalo_ms": int(intervalo * 1000),
                "duracao_segundos": round(time.time() - inicio, 2)}
    finally:
        try:
            sock.close()
        except Exception:
            pass


def enviar_tecla(cfg, tecla, cfg_total=None):
    resultado = enviar_teclas(cfg, [tecla], cfg_total)
    if resultado.get("ok"):
        return {"ok": True, "tecla": tecla}
    return resultado


def definir_volume(cfg, nivel, cfg_total=None, intervalo=0.3):
    """Volume absoluto: desce 25 (ate zero) e sobe ate ao nivel pedido.

    A TV nao reporta o nivel atual, por isso a referencia e o zero.
    Tudo numa so ligacao websocket (ver enviar_teclas).
    """
    nivel = int(nivel)
    if not 0 <= nivel <= 50:
        return {"ok": False, "erro": "nivel fora do limite 0-50"}
    teclas = ["KEY_VOLDOWN"] * 25 + ["KEY_VOLUP"] * nivel
    resultado = enviar_teclas(cfg, teclas, cfg_total, intervalo=intervalo)
    if resultado.get("ok"):
        resultado = {"ok": True, "tv": cfg.get("_nome"), "nivel": nivel,
                     "teclas_enviadas": resultado["enviadas"],
                     "intervalo_ms": resultado["intervalo_ms"],
                     "duracao_segundos": resultado["duracao_segundos"]}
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
