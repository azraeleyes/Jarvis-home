#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Modulo robo do Jarvis Casa (Dreame L10s Ultra Gen 3) — controlo limitado do Dreame L10s Ultra Gen 3
via cloud Dreamehome (protocolo da comunidade Tasshack/dreame-vacuum, MIT).

Corre no PC Windows, porta 8768, alcancavel via Tailscale/LAN.
Sem shell arbitrario: so endpoints nomeados. Token em token.txt (header
X-Token ou ?token=). Credenciais Dreamehome em config.json (local, nunca
partilhar). Ver LEIAME.txt.

v2.3: corrige regressao da v2.2 -- o envelope de mapas guardados
  {"curr_id":0,"mapstr":[{"id":0,"name":"Casa","map":"<b64>"}]} era
  tratado como uma divisao nomeada ("Casa":0) e a descodificacao
  parava antes de abrir o conteudo. Entradas de envelope nunca sao
  divisoes; o campo de dados interno e sempre descodificado e os
  segmentos reais fundidos de todas as fontes.
v2.2: extracao de nomes tolerante. A v2.1 lia os ids mas os nomes
  vinham vazios apos editar/renomear na app: parava na primeira
  estrutura/fonte com segmentos (seg_inf sem nomes, cleanset so com
  ids, primeiro JSON do blob, primeiro download). Agora recolhe
  divisoes de todas as estruturas (seg_inf/cleanset/rooms/rism/
  genericas) e de todas as fontes (inline, downloads, request_map,
  MQTT), funde por id preferindo nomes definidos, e so para quando
  houver nomes. Diagnostico estrutural quando os nomes faltarem.
v2.1: descodificador do mapa tolerante + diagnostico seguro
  (a v2.0 falhou no blob real do r501h sem dizer porquê).
v2: le as divisoes reais do mapa (segmentos) do robo/cloud:
  - acao REQUEST_MAP (siid 6, aiid 1) + propriedades siid 6
    (1=MAP_DATA inline, 3=OBJECT_NAME, 8=pointer/map list)
  - pushes MQTT das mesmas propriedades (capturados em memoria)
  - download do blob do mapa na cloud (get_interim_file_url/get_file_url
    + get_file do protocolo vendorizado)
  - descodificacao do envelope: base64 url-safe -> AES-256-CBC opcional
    (chave apos a virgula no object_name; IV por modelo, com o IV por
    omissao dos modelos recentes) -> zlib -> header de 27 bytes + grelha
    de pixeis + JSON final com "seg_inf" (id -> {name base64, type, ...})
  - fallback gracioso para as divisoes do config.json se a leitura falhar
"""
import base64
import hashlib
import json
import os
import struct
import sys
import threading
import time
import unicodedata
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

VERSAO_ROBO = "2.3-mapa-divisoes (modulo robo)"
BASE = os.path.dirname(os.path.abspath(__file__))
INICIO = time.time()

# Acoes/propriedades MIoT Dreame (Tasshack types.py)
ACAO = {  # nome: (siid, aiid)
    "limpar": (2, 1),        # START
    "pausar": (2, 2),        # PAUSE
    "base": (3, 1),          # CHARGE
    "parar": (4, 2),         # STOP
    "localizar": (7, 1),     # LOCATE
    "custom": (4, 1),        # START_CUSTOM (divisoes)
    "pedir_mapa": (6, 1),    # REQUEST_MAP
}
PROP = {  # nome: (siid, piid)
    "estado": (2, 1), "erro": (2, 2), "bateria": (3, 1), "a_carregar": (3, 2),
    "status": (4, 1), "tempo_limpeza": (4, 2), "area_limpa": (4, 3),
    "succao": (4, 4), "agua": (4, 5), "modo_limpeza": (4, 23),
    "humidade_mopa": (28, 1),  # wetness level (modelos com base de lavagem)
}
# Consumiveis (MIoT): servicos 9/10/11 nos modelos recentes
# (escova principal/lateral/filtro: piid tempo-restante + vida %),
# 26/27/28 nos antigos. Sondamos ambos e validamos intervalos;
# so leitura, nunca reset sem o Carlos pedir.
CONSUMIVEIS = {  # nome: [(siid, piid_vida, piid_horas), ...]
    "escova_principal": [(9, 2, 1), (26, 2, 1)],
    "escova_lateral": [(10, 2, 1), (28, 2, 1)],
    "filtro": [(11, 1, 2), (27, 1, 2)],
}
# Propriedades do mapa (siid 6): 1 MAP_DATA, 3 OBJECT_NAME/PATH,
# 8 pointer JSON / lista de mapas guardados, 13 OLD_MAP_DATA
PROP_MAPA = (1, 3, 8, 13)
SUCCAO = {"silencioso": 0, "normal": 1, "forte": 2, "turbo": 3,
          "maximo": 3, "maxima": 3, "max": 3,
          "quiet": 0, "standard": 1, "strong": 2}
HUMIDADE = {"baixa": 1, "media": 2, "alta": 3, "low": 1, "medium": 2, "high": 3}
# IVs AES do mapa por familia de modelo (tabela DEVICE_INFO do Tasshack).
# Modelos nao listados (incl. os recentes r5xxx) usam o primeiro, o IV
# por omissao. Tentamos cada um e validamos pelo header zlib, por isso
# um IV errado nunca produz divisoes falsas. Pode ser forcado com
# "map_iv" no config.json.
IVS_MAPA = (
    "NRwnBj5FsNPgBNbT",  # por omissao (modelos recentes/nao listados)
    "3F0ji4ufBMaH1ThM",
    "FmnfaI2pbem0k75t",
    "4sCv3Q2BtbWVBIB2",
    "6PFiLPYMHLylp7RR",
    "8qnS9dqgT3CppGe1",
    "OFULk9To37qRdXY3",
    "RNO4p35b2QKaovHC",
    "dndRQ3z8ACjDdDMo",
    "nf3Zi2Mq8jD5AAOm",
    "ojxGnogHfVuefVfx",
    "qFKhvoAqRFTPfKN6",
    "wRy05fYLQJMRH6Mj",
)


def _norm(s):
    s = unicodedata.normalize("NFKD", str(s or "").strip().lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def ler_token():
    try:
        with open(os.path.join(BASE, "token.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def ler_config():
    """Config unico do Jarvis Casa: seccao "dreame" (ou formato antigo plano)."""
    try:
        with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return {}
    seccao = cfg.get("dreame")
    return seccao if isinstance(seccao, dict) else cfg


def deps_estado():
    faltam = []
    for mod, pip in (("requests", "requests"), ("paho.mqtt", "paho-mqtt"),
                     ("Crypto", "pycryptodome"), ("cryptography", "cryptography"),
                     ("OpenSSL", "pyOpenSSL"), ("certifi", "certifi")):
        try:
            __import__(mod)
        except Exception:
            faltam.append(pip)
    return faltam


# ---------------------------------------------------------------- mapa ----
# v2.1: descodificador tolerante + diagnostico seguro. O blob real do
# r501h (5608 bytes via download) nao descodificou na v2.0 e o
# diagnostico nao dizia porquê. Causas provaveis tratadas aqui:
#  - IV AES fora da lista curta da v2.0 (upstream tem 13 IVs conhecidos)
#  - chave AES em campo separado do object_name (piid 8 / lista de mapas)
#    em vez de sufixo ",chave"
#  - seg_inf/cleanset/rism como string JSON dentro do JSON do mapa
#  - envelope JSON {"data": "<base64>"} ou base64 com chave apos virgula
#    dentro do proprio ficheiro descarregado
#  - gzip/deflate cru em vez de zlib, ou prefixo antes do stream zlib
#  - JSON do mapa em qualquer offset, nao so apos header+pixeis
# Em caso de falha, o diagnostico reporta metadados seguros do blob
# (tamanho, tipo aparente, primeiros 32 bytes em hex, presenca de chave,
# resultado das tentativas, nomes das chaves de topo do JSON) para se
# poder iterar sem adivinhar. Nunca inclui object_name, uid, did, URL
# nem o valor da chave.

_CHAVES_SEGMENTOS = ("seg_inf", "segInfo", "segment_info", "segments",
                     "rooms", "room_info", "cleanset", "clean_set")
# Envelope de mapas guardados: {"curr_id":0,"mapstr":[{"id":0,
# "name":"Casa","map":"<base64 zlib ...>"}]}. As entradas de mapstr
# sao MAPAS (id 0, nome do mapa), nunca divisoes; as divisoes estao
# dentro do campo de dados de cada entrada, que tem de ser sempre
# descodificado. (Regressao v2.2: a fusao tratou "Casa":0 como a
# unica divisao e parou antes de descodificar o conteudo.)
_CHAVES_ENVELOPE_MAPAS = ("mapstr", "maps", "map_list", "mapList",
                          "saved_maps", "savedMaps", "map_infos")
_CAMPOS_DADOS_MAPA = ("map", "data", "map_data", "mapData", "content",
                      "blob", "rism", "mapstr")
_CAMPOS_NOME_OBJECTO = ("object_name", "obj_name", "objectName", "objName",
                        "filename", "file_name", "fileName", "name", "path",
                        "oss_path", "file_path", "map_path")
_CAMPOS_CHAVE = ("key", "enc_key", "encrypt_key", "encryption_key",
                 "aes_key", "map_key", "enckey", "encKey")


def _diag(diag, msg):
    if diag is not None and len(diag) < 60:
        diag.append(str(msg)[:400])


def _b64_loose(texto, min_len=8):
    """Base64 url-safe ou normal, com ou sem padding. None se invalido."""
    s = "".join(str(texto).split()).replace("-", "+").replace("_", "/")
    if len(s) < min_len or len(s) % 4 == 1:
        return None
    corpo = s.rstrip("=")
    if any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
           for c in corpo):
        return None
    s = corpo + "=" * (-len(corpo) % 4)
    try:
        return base64.b64decode(s, validate=True)
    except Exception:
        return None


def _parece_b64(texto):
    s = "".join(str(texto).split())
    if len(s) < 16:
        return False
    corpo = s.rstrip("=")
    return all(c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
                    "0123456789+/-_" for c in corpo)


def _tipo_blob(dados):
    if not dados:
        return "vazio"
    inicio = dados[:64].lstrip(b"\xef\xbb\xbf \r\n\t")
    if inicio[:1] in (b"{", b"["):
        return "json"
    if dados[:2] == b"\x1f\x8b":
        return "gzip"
    if dados[:1] == b"\x78" and len(dados) > 1 and (dados[0] * 256 + dados[1]) % 31 == 0:
        return "zlib"
    try:
        texto = dados.decode("utf-8")
    except Exception:
        return "binario"
    if _parece_b64(texto.strip().split(",", 1)[0]):
        return "base64"
    if all(9 <= b <= 13 or 32 <= b < 127 for b in dados[:256]):
        return "texto"
    return "binario"


def _forma_segura(valor, _prof=0):
    """Estrutura de um valor sem revelar conteudo (para diagnostico)."""
    if isinstance(valor, dict):
        return "dict chaves=" + ",".join(sorted(str(k) for k in valor)[:20])
    if isinstance(valor, (list, tuple)):
        extra = ""
        if valor and _prof < 2:
            extra = " primeiro=" + _forma_segura(valor[0], _prof + 1)
        return f"lista[{len(valor)}]{extra}"
    if isinstance(valor, str):
        texto = valor.strip()
        if texto.startswith(("{", "[")):
            try:
                return f"str-json[{len(valor)}] " + _forma_segura(json.loads(texto), _prof + 1)
            except Exception:
                return f"str[{len(valor)}] parece-json-invalido"
        if _parece_b64(texto.split(",", 1)[0]):
            return f"str-base64[{len(valor)}] virgula={'sim' if ',' in texto else 'nao'}"
        return f"str[{len(valor)}] barras={texto.count('/')} virgula={'sim' if ',' in texto else 'nao'}"
    if isinstance(valor, bytes):
        return f"bytes[{len(valor)}] tipo={_tipo_blob(valor)}"
    return type(valor).__name__


def _normalizar_obj(obj, _prof=0):
    """Parseia strings JSON aninhadas (seg_inf/cleanset/rism como string)."""
    if _prof > 6:
        return obj
    if isinstance(obj, str):
        texto = obj.strip()
        if texto.startswith(("{", "[")):
            try:
                return _normalizar_obj(json.loads(texto), _prof + 1)
            except Exception:
                return obj
        return obj
    if isinstance(obj, dict):
        return {k: _normalizar_obj(v, _prof + 1) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_normalizar_obj(v, _prof + 1) for v in obj]
    return obj


def _json_de_bytes(bruto):
    """Extrai o JSON do mapa de bytes descodificados, em qualquer offset.

    Formato classico: header de 27 bytes + grelha de pixeis + JSON final.
    Tambem aceita JSON puro e JSON embebido apos prefixos variaveis.
    Prefere um dict que contenha segmentos; senao o primeiro dict com
    chaves conhecidas do mapa; senao o primeiro dict encontrado.
    """
    if not bruto:
        return None
    bruto = bruto.rstrip(b"\x00")
    dec = json.JSONDecoder()
    # JSON puro (ou string JSON dupla)
    try:
        obj = json.loads(bruto.decode("utf-8"))
        obj = _normalizar_obj(obj)
        if isinstance(obj, (dict, list)):
            return obj
    except Exception:
        pass
    candidatos = []
    if len(bruto) > 27:
        try:
            campos = struct.unpack("<hhb11h", bruto[:27])
            largura, altura = campos[10], campos[11]
            if 0 < largura <= 4000 and 0 < altura <= 4000:
                candidatos.append(27 + largura * altura)
        except Exception:
            pass
    candidatos.append(27)
    # offsets de todos os '{"' (limitado; o blob e pequeno). Pode haver
    # mais do que um JSON no blob (mapa guardado vs frame) e o primeiro
    # com segmentos pode ser o que nao tem nomes: pontuar todos e ficar
    # com o melhor (mais nomes, depois mais divisoes).
    pos = bruto.find(b'{"')
    tentativas = 0
    while pos >= 0 and tentativas < 800:
        if pos not in candidatos:
            candidatos.append(pos)
        tentativas += 1
        pos = bruto.find(b'{"', pos + 1)
    primeiro = None
    primeiro_conhecido = None
    melhor = None
    melhor_pontos = (-1, -1)
    for inicio in candidatos:
        if inicio >= len(bruto):
            continue
        texto = bruto[inicio:inicio + 262144].decode("utf-8", "ignore") \
            .lstrip("\x00 \r\n")
        if not texto.startswith("{"):
            continue
        try:
            obj, _ = dec.raw_decode(texto)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        obj = _normalizar_obj(obj)
        divs = extrair_divisoes(obj)
        if divs:
            pontos = _pontuar_divisoes(divs)
            if pontos > melhor_pontos:
                melhor, melhor_pontos = obj, pontos
                if pontos[0] == pontos[1] and inicio in candidatos[:2]:
                    return obj  # offset classico e tudo nomeado
            continue
        if primeiro is None:
            primeiro = obj
        if primeiro_conhecido is None and any(
                k in obj for k in _CHAVES_SEGMENTOS + ("rism", "vw", "tr", "ai_obstacle")):
            primeiro_conhecido = obj
    return melhor or primeiro_conhecido or primeiro


def _tentar_descomprimir(dados):
    """zlib/gzip/deflate cru, com lixo no fim ou pequeno prefixo.

    Devolve (nome_do_formato, bytes) ou (None, None)."""
    if not dados:
        return None, None
    for nome, wbits in (("zlib", zlib.MAX_WBITS), ("gzip", zlib.MAX_WBITS | 32),
                        ("deflate", -zlib.MAX_WBITS)):
        try:
            obj = zlib.decompressobj(wbits)
            saida = obj.decompress(dados) + obj.flush()
            # deflate cru nao tem checksum: exigir JSON plausivel la dentro
            if saida and (nome != "deflate" or b"{" in saida):
                return nome, saida
        except Exception:
            pass
    # prefixo antes do stream (ex.: cabecalho proprio): procurar magic
    for inicio in range(1, min(65, len(dados))):
        trecho = dados[inicio:]
        if trecho[:1] == b"\x78" or trecho[:2] == b"\x1f\x8b":
            nome, saida = _tentar_descomprimir(trecho) if inicio < 64 else (None, None)
            if saida:
                return f"{nome}@+{inicio}", saida
    return None, None


def _aes_decrypt(cifrado, chave_bytes, iv_bytes, modo):
    try:
        from Crypto.Cipher import AES
        if modo == "ECB":
            return AES.new(chave_bytes, AES.MODE_ECB).decrypt(cifrado)
        return AES.new(chave_bytes, AES.MODE_CBC, iv_bytes).decrypt(cifrado)
    except Exception:
        pass
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        m = modes.ECB() if modo == "ECB" else modes.CBC(iv_bytes)
        dec = Cipher(algorithms.AES(chave_bytes), m).decryptor()
        return dec.update(cifrado) + dec.finalize()
    except Exception:
        return None


def _chaves_aes(chave):
    """Derivacoes plausiveis da chave do object_name (a 1a e a documentada)."""
    texto = str(chave)
    bruto = texto.encode("utf-8")
    saida = [("sha256hex32", hashlib.sha256(bruto).hexdigest()[:32].encode("utf-8")),
             ("sha256raw", hashlib.sha256(bruto).digest())]
    if len(bruto) in (16, 24, 32):
        saida.append(("direta", bruto))
    saida.append(("md5hex", hashlib.md5(bruto).hexdigest().encode("utf-8")))
    return saida


def _descodificar_blob(dados, chave=None, ivs=IVS_MAPA, diag=None, rotulo="blob"):
    """bytes (envelope variado) -> JSON do mapa ou None, com diagnostico."""
    if not dados:
        _diag(diag, f"{rotulo}: vazio")
        return None
    if isinstance(dados, str):
        dados = dados.encode("utf-8")
    tipo = _tipo_blob(dados)
    _diag(diag, f"{rotulo}: {len(dados)}B tipo={tipo} "
                f"hex32={dados[:32].hex()} chave={'sim' if chave else 'nao'}")

    # Melhor JSON com segmentos encontrado (mais nomes ganha); nao parar
    # no primeiro, que pode ser a estrutura sem nomes.
    melhor = [None, (-1, -1)]

    def registar(obj):
        """True se obj tem segmentos todos nomeados (podemos parar)."""
        if not isinstance(obj, dict):
            return False
        divs = extrair_divisoes(obj)
        if not divs:
            return False
        pontos = _pontuar_divisoes(divs)
        if pontos > melhor[1]:
            melhor[0], melhor[1] = obj, pontos
        return pontos[0] == pontos[1] and pontos[1] > 0

    # Candidatos a bytes do mapa: crus, base64 descodificado, JSON envelope
    candidatos = [("cru", dados)]
    chave_ef = chave
    try:
        texto = dados.decode("utf-8").strip().lstrip("\ufeff")
    except Exception:
        texto = None
    if texto:
        if texto.startswith(("{", "[")):
            try:
                obj = _normalizar_obj(json.loads(texto))
                if isinstance(obj, dict):
                    _diag(diag, f"{rotulo}: json chaves=" +
                          ",".join(sorted(str(k) for k in obj)[:20]))
                resultado = descodificar_mapa(obj, chave_ef, ivs, diag=diag)
                if registar(resultado):
                    return resultado
                if isinstance(obj, dict) and obj:
                    # guardar para o chamador poder ver as chaves no diag
                    candidatos.append(("json-sem-segmentos", dados))
            except Exception:
                _diag(diag, f"{rotulo}: json invalido")
        corpo, sep, resto = texto.partition(",")
        if sep and resto.strip() and len(resto.strip()) <= 64 \
                and " " not in resto.strip() and _parece_b64(corpo):
            chave_ef = chave_ef or resto.strip()
            _diag(diag, f"{rotulo}: chave apos virgula no ficheiro=sim")
            texto_b64 = corpo
        else:
            texto_b64 = texto
        dec_b64 = _b64_loose(texto_b64)
        if dec_b64:
            candidatos.append(("base64", dec_b64))
            _diag(diag, f"{rotulo}: base64->{len(dec_b64)}B tipo={_tipo_blob(dec_b64)} "
                        f"hex16={dec_b64[:16].hex()}")
        elif tipo in ("base64", "texto"):
            _diag(diag, f"{rotulo}: base64 nao descodificou")

    vistos = set()
    aes_tentativas = aes_descomp_ok = 0
    json_chaves = None
    for nome_cand, cand in candidatos:
        if not cand or cand in vistos:
            continue
        vistos.add(cand)
        obj = _json_de_bytes(cand)
        if obj is not None:
            if registar(obj):
                _diag(diag, f"{rotulo}: json com segmentos nomeados via {nome_cand}")
                return obj
            if isinstance(obj, dict) and json_chaves is None and not _tem_segmentos(obj):
                json_chaves = sorted(str(k) for k in obj)[:20]
        formato, bruto = _tentar_descomprimir(cand)
        if bruto:
            obj = _json_de_bytes(bruto)
            if registar(obj):
                _diag(diag, f"{rotulo}: {formato} via {nome_cand} -> segmentos nomeados")
                return obj
            if isinstance(obj, dict) and json_chaves is None and not _tem_segmentos(obj):
                json_chaves = sorted(str(k) for k in obj)[:20]
            if not _tem_segmentos(obj):
                _diag(diag, f"{rotulo}: {formato} via {nome_cand} -> {len(bruto)}B "
                            f"json={'sim' if obj else 'nao'} segmentos=nao")
            # o descomprimido pode ser outro envelope (base64/JSON)
            resultado = descodificar_mapa(bruto, chave_ef, ivs, diag=None)
            if registar(resultado):
                return resultado
        if chave_ef:
            cifrado = cand[:len(cand) - (len(cand) % 16)]
            variantes = [(nome_cand, cifrado, None)]
            if len(cand) > 32:  # IV prefixado nos primeiros 16 bytes
                resto = cand[16:]
                variantes.append((nome_cand + "+ivprefixo",
                                  resto[:len(resto) - (len(resto) % 16)], cand[:16]))
            for nome_var, cif, iv_prefixo in variantes:
                if not cif:
                    continue
                for nome_chave, chave_bytes in _chaves_aes(chave_ef):
                    modos = [("CBC", iv) for iv in ivs] + [("ECB", None)]
                    if iv_prefixo:
                        modos = [("CBC", iv_prefixo)]
                    for modo, iv in modos:
                        ivb = iv if isinstance(iv, bytes) else \
                            (str(iv).encode("utf-8")[:16] if iv else None)
                        if modo == "CBC" and (not ivb or len(ivb) != 16):
                            continue
                        aes_tentativas += 1
                        claro = _aes_decrypt(cif, chave_bytes, ivb, modo)
                        if not claro:
                            continue
                        formato2, bruto2 = _tentar_descomprimir(claro)
                        if bruto2:
                            aes_descomp_ok += 1
                            obj = _json_de_bytes(bruto2)
                            if registar(obj):
                                _diag(diag, f"{rotulo}: AES {modo} ({nome_chave}) "
                                            f"via {nome_var} + {formato2} -> segmentos nomeados")
                                return obj
                            if isinstance(obj, dict) and json_chaves is None \
                                    and not _tem_segmentos(obj):
                                json_chaves = sorted(str(k) for k in obj)[:20]
                        else:
                            obj = _json_de_bytes(claro)
                            if registar(obj):
                                _diag(diag, f"{rotulo}: AES {modo} ({nome_chave}) "
                                            f"via {nome_var} -> json segmentos nomeados")
                                return obj
        elif len(cand) % 16 == 0 and tipo == "binario":
            _diag(diag, f"{rotulo}: candidato {nome_cand} multiplo de 16B "
                        f"mas sem chave AES disponivel")
    if chave_ef:
        _diag(diag, f"{rotulo}: AES tentativas={aes_tentativas} "
                    f"descompressao_ok={aes_descomp_ok}")
    if json_chaves is not None:
        _diag(diag, f"{rotulo}: json encontrado sem segmentos chaves=" +
              ",".join(json_chaves))
    if melhor[0] is not None:
        _diag(diag, f"{rotulo}: segmentos {melhor[1][0]}/{melhor[1][1]} com nome")
    return melhor[0]


def descodificar_mapa(valor, chave=None, ivs=IVS_MAPA, _prof=0, diag=None):
    """Envelope do mapa (str base64[,chave] / bytes / JSON) -> dict ou None.

    Trata envelopes guardados (JSON com strings base64 la dentro, ex.:
    campo "rism"/"data" com o mapa embutido) e seg_inf/cleanset como
    string JSON.
    """
    if valor is None or _prof > 4:
        return None
    if isinstance(valor, dict):
        obj = _normalizar_obj(valor)
        divs = extrair_divisoes(obj)
        pontos = _pontuar_divisoes(divs)
        # Envelope de mapas guardados (mapstr/curr_id): as entradas
        # sao mapas, nao divisoes, e o conteudo interno tem sempre de
        # ser descodificado -- nunca parar aqui, mesmo que algo no
        # envelope pareca uma divisao nomeada (regressao v2.2 "Casa":0).
        envelope = any(k in obj for k in _CHAVES_ENVELOPE_MAPAS) \
            or "curr_id" in obj
        if divs and pontos[0] == pontos[1] and not envelope:
            return obj
        # Sem nomes (ou sem segmentos) no topo: os nomes podem estar
        # numa estrutura aninhada/envelope la dentro (rism, data, outro
        # mapa em base64). Procurar e fundir com o que ja temos.
        ordem = [k for k in ("rism", "data", "map", "map_data", "mapData",
                             "mapstr", "maps") if k in obj]
        ordem += [k for k in obj if k not in ordem
                  and k not in _CHAVES_SEGMENTOS]
        chave_local = chave
        for campo in _CAMPOS_CHAVE:
            v = obj.get(campo)
            if isinstance(v, str) and v.strip() and len(v.strip()) <= 64:
                chave_local = chave_local or v.strip()
        melhor, melhor_pontos = None, pontos
        for k in ordem:
            v = obj[k]
            if isinstance(v, str) and len(v) < 50 \
                    and not v.strip().startswith(("{", "[")):
                continue  # nomes/codigos curtos nao sao envelopes de mapa
            if not isinstance(v, (dict, list, str, bytes)):
                continue
            resultado = descodificar_mapa(v, chave_local, ivs, _prof + 1, diag)
            if resultado is None:
                continue
            pontos_r = _pontuar_divisoes(extrair_divisoes(resultado))
            if pontos_r > melhor_pontos:
                melhor, melhor_pontos = resultado, pontos_r
                if pontos_r[0] == pontos_r[1] and pontos_r[1] > 0:
                    break
        if melhor is not None:
            if envelope:
                # so o conteudo descodificado conta; o envelope em si
                # nao traz divisoes (id 0/nome do mapa nao sao divisoes)
                return melhor
            # fundir topo + aninhado (extrair_divisoes percorre os dois)
            return {"_fontes_mapa": [obj, melhor]} if divs else melhor
        if divs:
            return obj
        if _prof == 0:
            _diag(diag, "dict sem segmentos chaves=" +
                  ",".join(sorted(str(k) for k in obj)[:20]))
        return obj
    if isinstance(valor, (list, tuple)):
        # a lista em si pode ser a lista de divisoes (rooms); entradas
        # de envelope de mapas sao excluidas por extrair_divisoes
        divs_lista = extrair_divisoes(list(valor))
        if any(_eh_entrada_envelope_mapa(v) for v in valor):
            divs_lista = []  # lista de mapas guardados, nao de divisoes
        pontos_lista = _pontuar_divisoes(divs_lista)
        if divs_lista and pontos_lista[0] == pontos_lista[1]:
            return list(valor)
        melhor, melhor_pontos = None, pontos_lista
        for v in valor:
            resultado = descodificar_mapa(v, chave, ivs, _prof + 1, diag)
            if resultado is None:
                continue
            pontos = _pontuar_divisoes(extrair_divisoes(resultado))
            if pontos[1] > 0 and pontos > melhor_pontos:
                melhor, melhor_pontos = resultado, pontos
                if pontos[0] == pontos[1]:
                    break
        if melhor is not None and divs_lista:
            return {"_fontes_mapa": [list(valor), melhor]}
        return melhor if melhor is not None else (list(valor) if divs_lista else None)
    if isinstance(valor, bytes):
        obj = _descodificar_blob(valor, chave, ivs, diag, rotulo="blob")
        if obj is not None:
            return descodificar_mapa(obj, chave, ivs, _prof + 1, diag) or obj
        return None
    texto = str(valor).strip()
    if not texto:
        return None
    if texto.startswith(("{", "[")):
        try:
            return descodificar_mapa(json.loads(texto), chave, ivs, _prof + 1, diag)
        except Exception:
            pass
    return _descodificar_blob(texto.encode("utf-8"), chave, ivs, diag,
                              rotulo="texto")


def _tem_segmentos(obj):
    if not isinstance(obj, dict):
        return False
    obj = _normalizar_obj(obj)
    for campo in _CHAVES_SEGMENTOS:
        v = obj.get(campo)
        if isinstance(v, dict) and v:
            return True
        if isinstance(v, list) and v and any(isinstance(i, dict) for i in v):
            return True
    rism = obj.get("rism")
    if isinstance(rism, dict) and _tem_segmentos(rism):
        return True
    return False


_CAMPOS_NOME_DIVISAO = ("name", "custom_name", "customName", "roomName",
                        "room_name", "nome", "label", "title")


def _pontuar_divisoes(divs):
    """(com_nome, total): mais nomes ganha, depois mais divisoes."""
    return (sum(1 for d in divs if d.get("nome_definido")), len(divs))


def _fundir_divisoes(listas):
    """Funde listas de divisoes por id; nome definido ganha sempre."""
    por_id = {}
    for lista in listas:
        for d in lista or []:
            atual = por_id.get(d["id"])
            if atual is None:
                por_id[d["id"]] = dict(d)
                continue
            if d.get("nome_definido") and not atual.get("nome_definido"):
                atual["nome"] = d["nome"]
                atual["nome_definido"] = True
            for campo in ("tipo", "vizinhos"):
                if atual.get(campo) is None and d.get(campo) is not None:
                    atual[campo] = d[campo]
    return [por_id[k] for k in sorted(por_id)]


def _nome_segmento(bruto):
    """Nome de divisao: base64 UTF-8 (padrao), mas tolerante.

    Aceita texto simples, base64 normal/url-safe com/sem padding,
    base64 de UTF-16, hex (UTF-8/UTF-16) e string JSON. A validacao
    por re-codificacao evita transformar texto simples em lixo.
    """
    if bruto is None:
        return ""
    if isinstance(bruto, dict):
        bruto = _normalizar_obj(bruto)
        for campo in _CAMPOS_NOME_DIVISAO:
            if bruto.get(campo):
                return _nome_segmento(bruto[campo])
        return ""
    if isinstance(bruto, (list, tuple)):
        for item in bruto:
            if isinstance(item, str) and any(c.isalpha() for c in item):
                nome = _nome_segmento(item)
                if nome:
                    return nome
        return ""
    texto = str(bruto).strip()
    if not texto:
        return ""
    if texto[:1] in ('"', "{", "["):
        try:
            parsed = json.loads(texto)
        except Exception:
            parsed = None
        if isinstance(parsed, (str, dict, list)):
            nome = _nome_segmento(parsed)
            if nome:
                return nome
    # hex (com pelo menos um digito, para nao apanhar palavras como "deed")
    if len(texto) >= 6 and len(texto) % 2 == 0 \
            and all(c in "0123456789abcdefABCDEF" for c in texto) \
            and any(c.isdigit() for c in texto):
        try:
            dados_hex = bytes.fromhex(texto)
        except Exception:
            dados_hex = None
        if dados_hex:
            for enc in ("utf-8", "utf-16-le", "utf-16-be"):
                try:
                    dec = dados_hex.decode(enc).strip("\x00 ").strip()
                except Exception:
                    continue
                if dec and dec.isprintable() and dec.encode(enc).hex() == texto.lower():
                    return dec
    dados = _b64_loose(texto, min_len=4)
    if dados:
        variantes = {base64.b64encode(dados).decode().rstrip("="),
                     base64.urlsafe_b64encode(dados).decode().rstrip("=")}
        if texto.rstrip("=") in variantes:
            for enc in ("utf-8", "utf-16-le", "utf-16-be"):
                try:
                    dec = dados.decode(enc).strip("\x00 ").strip()
                except Exception:
                    continue
                if dec and dec.isprintable() and dec.encode(enc) == dados:
                    return dec
    return texto


def _divisoes_de_mapa_id_nome(mapa):
    """dict id->{name,...} / id->nome / id->[definicoes] -> divisoes."""
    saida = []
    for sid, info in mapa.items():
        info = _normalizar_obj(info)
        seg_id = None
        for candidato in (sid, info.get("roomID") if isinstance(info, dict) else None,
                          info.get("id") if isinstance(info, dict) else None):
            try:
                seg_id = int(candidato)
                break
            except (TypeError, ValueError):
                continue
        if seg_id is None:
            continue
        nome = ""
        if isinstance(info, dict):
            for campo in _CAMPOS_NOME_DIVISAO:
                if info.get(campo):
                    nome = _nome_segmento(info[campo])
                    if nome:
                        break
        elif isinstance(info, (str, list)):
            nome = _nome_segmento(info)
        item = {"id": seg_id, "nome": nome or f"Divisão {seg_id}",
                "nome_definido": bool(nome)}
        if isinstance(info, dict):
            tipo = info.get("type", info.get("roomType"))
            if tipo is not None:
                item["tipo"] = tipo
            vizinhos = info.get("nei_id", info.get("neighbors"))
            if isinstance(vizinhos, list):
                item["vizinhos"] = vizinhos
        saida.append(item)
    return saida


def _eh_entrada_envelope_mapa(item):
    """Entrada de envelope de mapas guardados, nao uma divisao.

    Ex.: {"id":0,"name":"Casa","map":"<base64...>"} dentro de mapstr.
    Sinais: campo de dados do mapa com string longa, ou id 0 com nome
    e sem marcadores de segmento (roomID/nei_id/type de divisao).
    """
    if not isinstance(item, dict):
        return False
    for campo in _CAMPOS_DADOS_MAPA:
        v = item.get(campo)
        if isinstance(v, str) and len(v) > 40:
            return True
        if isinstance(v, (dict, list)) and campo in _CHAVES_ENVELOPE_MAPAS:
            return True
    try:
        sid = int(item.get("id"))
    except (TypeError, ValueError):
        return False
    if sid == 0 and any(c in item for c in _CAMPOS_NOME_DIVISAO) \
            and not any(c in item for c in ("roomID", "segment_id",
                                            "seg_id", "nei_id")):
        return True
    return False


def _divisoes_de_lista(v):
    mapa = {}
    for i, item in enumerate(v):
        item = _normalizar_obj(item)
        if _eh_entrada_envelope_mapa(item):
            continue  # mapa guardado (id 0/nome do mapa), nao divisao
        if isinstance(item, dict):
            sid = item.get("id", item.get("roomID",
                           item.get("segment_id", item.get("seg_id", i))))
            mapa[sid] = item
        else:
            try:
                mapa[int(item)] = {}
            except (TypeError, ValueError):
                continue
    return _divisoes_de_mapa_id_nome(mapa)


def _parece_mapa_segmentos(no):
    """dict com chaves-id e valores de segmento (estrutura desconhecida)."""
    if not isinstance(no, dict) or not no:
        return False
    for k, v in no.items():
        try:
            int(k)
        except (TypeError, ValueError):
            return False
        if isinstance(v, dict):
            if _eh_entrada_envelope_mapa(v):
                return False
            if not any(c in v for c in _CAMPOS_NOME_DIVISAO +
                       ("type", "roomType", "nei_id", "roomID", "index")):
                return False
        elif not isinstance(v, (list, str)):
            return False
    return True


def extrair_divisoes(obj):
    """JSON do mapa -> [{id, nome, tipo, vizinhos}], fundindo tudo.

    Recolhe de TODAS as estruturas plausiveis (seg_inf, cleanset,
    segments, rooms, rism aninhado, dicts genericos id->info, listas)
    em vez de parar na primeira: apos editar/renomear na app, uma
    estrutura pode trazer so ids e outra os nomes. Funde por id,
    nome definido ganha.
    """
    recolhidas = []

    def visitar(no, prof=0, envelope=False):
        if prof > 8 or no is None:
            return
        if isinstance(no, str):
            no = _normalizar_obj(no)
            if isinstance(no, str):
                return
        if isinstance(no, dict):
            for campo in _CHAVES_SEGMENTOS:
                v = _normalizar_obj(no.get(campo))
                if isinstance(v, dict) and v:
                    recolhidas.append(_divisoes_de_mapa_id_nome(v))
                elif isinstance(v, list) and v:
                    recolhidas.append(_divisoes_de_lista(v))
            if not envelope and _parece_mapa_segmentos(no):
                recolhidas.append(_divisoes_de_mapa_id_nome(no))
            for k, v in no.items():
                # mapstr/maps: entradas sao mapas guardados, nunca
                # divisoes; mas o conteudo la dentro pode ter segmentos
                visitar(v, prof + 1, k in _CHAVES_ENVELOPE_MAPAS)
        elif isinstance(no, list):
            if not envelope and no and any(
                    isinstance(i, dict) and not _eh_entrada_envelope_mapa(i)
                    and any(c in i for c in ("roomID", "segment_id", "nei_id") +
                            _CAMPOS_NOME_DIVISAO) for i in no):
                recolhidas.append(_divisoes_de_lista(no))
            for v in no:
                visitar(v, prof + 1, False)

    visitar(obj)
    return _fundir_divisoes(recolhidas)


def _diag_estrutura_nomes(obj, diag):
    """Quando os nomes faltam: estrutura das fontes de segmentos.

    So nomes de chaves, tipos/tamanhos e o valor do campo de nome
    (nome da divisao, truncado). Nunca object_name/uid/did/URLs/chaves.
    """
    vistos = set()
    topos_vistos = set()
    linhas = [0]

    def visitar(no, prof=0):
        if prof > 8 or linhas[0] >= 16 or no is None:
            return
        if isinstance(no, str):
            no = _normalizar_obj(no)
            if isinstance(no, str):
                return
        if isinstance(no, dict):
            if id(no) in vistos:
                return
            vistos.add(id(no))
            # chaves de topo de cada JSON com segmentos/envelope (o
            # interno descodificado, nao so um wrapper de fusao)
            if any(c in no for c in _CHAVES_SEGMENTOS +
                   _CHAVES_ENVELOPE_MAPAS + ("rism", "curr_id")):
                chaves = tuple(sorted(str(k) for k in no)[:25])
                if chaves not in topos_vistos:
                    topos_vistos.add(chaves)
                    _diag(diag, "estrutura topo: chaves=" + ",".join(chaves))
                    linhas[0] += 1
            for campo in _CHAVES_SEGMENTOS:
                v = _normalizar_obj(no.get(campo))
                if isinstance(v, dict) and v:
                    partes = []
                    for sid, info in list(v.items())[:12]:
                        info_n = _normalizar_obj(info)
                        if isinstance(info_n, dict):
                            nome_bruto = next(
                                (info_n[c] for c in _CAMPOS_NOME_DIVISAO
                                 if c in info_n), None)
                            partes.append(
                                f"{sid}:chaves={','.join(sorted(str(k) for k in info_n)[:12])} "
                                f"name={type(nome_bruto).__name__}"
                                f"[{len(nome_bruto) if isinstance(nome_bruto, str) else '-'}]"
                                f"={str(nome_bruto)[:60]!r}")
                        else:
                            partes.append(f"{sid}:{type(info_n).__name__}"
                                          f"[{len(info_n) if isinstance(info_n, (str, list)) else '-'}]"
                                          f"={str(info_n)[:60]!r}")
                    _diag(diag, f"estrutura {campo}: " + " | ".join(partes))
                    linhas[0] += 1
                elif isinstance(v, list) and v:
                    _diag(diag, f"estrutura {campo}: lista[{len(v)}] "
                                f"primeiro={_forma_segura(v[0])}")
                    linhas[0] += 1
            for v in no.values():
                visitar(v, prof + 1)
        elif isinstance(no, list):
            for v in no:
                visitar(v, prof + 1)

    if isinstance(obj, dict) and "_fontes_mapa" not in obj:
        _diag(diag, "estrutura topo: chaves=" +
              ",".join(sorted(str(k) for k in obj)[:25]))
        topos_vistos.add(tuple(sorted(str(k) for k in obj)[:25]))
    visitar(obj)


def _object_names_de(valor):
    """Extrai candidatos a object_name (com chave opcional) de um valor.

    A chave AES pode vir como sufixo ",chave" do object_name ou em campo
    separado do mesmo dict (key/enc_key/...); nesse caso combinamos.
    """
    achados = []
    if isinstance(valor, dict):
        chave_local = None
        for campo in _CAMPOS_CHAVE:
            v = valor.get(campo)
            if isinstance(v, str) and v.strip() and len(v.strip()) <= 64 \
                    and " " not in v.strip():
                chave_local = v.strip()
                break
        for campo in _CAMPOS_NOME_OBJECTO:
            v = valor.get(campo)
            if isinstance(v, str) and "/" in v.split(",", 1)[0] and " " not in v:
                achados.append(v if "," in v or not chave_local
                               else f"{v},{chave_local}")
        for v in valor.values():
            achados.extend(_object_names_de(v))
    elif isinstance(valor, (list, tuple)):
        for v in valor:
            achados.extend(_object_names_de(v))
    elif isinstance(valor, str):
        texto = valor.strip()
        if texto.startswith(("{", "[")):
            try:
                return _object_names_de(json.loads(texto))
            except Exception:
                return []
        corpo = texto.split(",", 1)[0]
        if "/" in corpo and " " not in corpo and len(corpo) < 300:
            achados.append(texto)
    # dedup; se o mesmo objecto aparece com e sem chave, fica o com chave
    com_chave = {a.split(",", 1)[0] for a in achados if "," in a}
    vistos, unicos = set(), []
    for a in achados:
        if "," not in a and a in com_chave:
            continue
        if a not in vistos:
            vistos.add(a)
            unicos.append(a)
    return unicos



class Robo:
    """Ligacao preguiçosa a cloud Dreamehome; reutiliza sessao."""

    def __init__(self):
        self.proto = None
        self.info = None
        self.erro = None
        self.lock = threading.Lock()
        self.props_mqtt = {}          # (siid, piid) -> (valor, timestamp)
        self._mqtt_lock = threading.Lock()
        self._cache_divisoes = None   # (timestamp, resultado dict)

    # -- MQTT: guardar pushes de propriedades (mapa incluido) --
    def _mqtt_msg(self, dados):
        try:
            pilha = [dados]
            while pilha:
                item = pilha.pop()
                if isinstance(item, dict):
                    if "siid" in item and "piid" in item and "value" in item:
                        with self._mqtt_lock:
                            self.props_mqtt[(int(item["siid"]), int(item["piid"]))] = \
                                (item["value"], time.time())
                    pilha.extend(item.values())
                elif isinstance(item, (list, tuple)):
                    pilha.extend(item)
        except Exception:
            pass

    def ligar(self):
        cfg = ler_config()
        email = (cfg.get("email") or "").strip()
        senha = cfg.get("password") or ""
        if not email or not senha or "O_TEU" in email:
            self.erro = "config.json por preencher (email/password Dreamehome)"
            return False
        faltam = deps_estado()
        if faltam:
            self.erro = "dependencias em falta: " + ", ".join(faltam) + " (ver LEIAME)"
            return False
        try:
            from dreame_protocol import DreameVacuumProtocol
            proto = DreameVacuumProtocol(
                username=email, password=senha,
                country=(cfg.get("country") or "eu").strip().lower(),
                account_type="dreame",
                device_id=(str(cfg["did"]) if cfg.get("did") else None),
            )
            if not proto.cloud.login():
                self.erro = ("login Dreamehome falhou (password errada? conta bloqueia "
                             "apos 5 tentativas; 2FA/captcha na app?)")
                return False
            # Descobrir o robo se did nao estiver no config
            if not cfg.get("did"):
                dados = proto.cloud.get_devices() or {}
                registos = ((dados.get("page") or {}).get("records")) or []
                robos = [d for d in registos if ".vacuum." in str(d.get("model", ""))]
                if not robos:
                    self.erro = "nenhum aspirador na conta Dreamehome (emparelha na app primeiro)"
                    return False
                escolhido = next(
                    (d for d in robos if "r501" in str(d.get("model", "")))
                    or next((d for d in robos if "r5023" in str(d.get("model", ""))), None)
                    or robos[0])
                proto.cloud._did = escolhido.get("did")
            # Com callback, o protocolo liga o MQTT e recebemos pushes
            # (incl. mapa); sem callback era so RPC. Falha de MQTT nao
            # impede o resto (o protocolo trata-a internamente).
            info = proto.connect(self._mqtt_msg, lambda: None)
            self.proto = proto
            self.info = info if isinstance(info, dict) else {}
            self.erro = None
            return True
        except Exception as ex:  # nunca rebentar o agente
            self.erro = f"{type(ex).__name__}: {ex}"
            self.proto = None
            return False

    def garantir(self):
        with self.lock:
            if self.proto is not None:
                return True
            return self.ligar()

    def propriedades(self):
        params = [{"did": str(self.proto.cloud.device_id), "siid": s, "piid": p}
                  for s, p in PROP.values()]
        res = self.proto.get_properties(params)
        out = {}
        if isinstance(res, list):
            chaves = list(PROP.keys())
            for i, item in enumerate(res):
                if isinstance(item, dict) and "value" in item and i < len(chaves):
                    out[chaves[i]] = item["value"]
        return out

    def consumiveis(self):
        """Vida util dos consumiveis (so leitura). {} se nao expuser."""
        pedidos, chaves = [], []
        for nome, candidatos in CONSUMIVEIS.items():
            for siid, p_vida, p_horas in candidatos:
                for piid, campo in ((p_vida, "vida_pct"), (p_horas, "horas")):
                    pedidos.append({"did": str(self.proto.cloud.device_id),
                                    "siid": siid, "piid": piid})
                    chaves.append((nome, siid, campo))
        res = self.proto.get_properties(pedidos)
        out = {}
        if isinstance(res, list):
            for (nome, siid, campo), item in zip(chaves, res):
                if not isinstance(item, dict) or "value" not in item:
                    continue
                if item.get("code") not in (0, None):
                    continue
                v = item["value"]
                if not isinstance(v, (int, float)):
                    continue
                if campo == "vida_pct" and not (0 <= v <= 100):
                    continue
                if campo == "horas" and not (0 <= v <= 1000):
                    continue
                atual = out.setdefault(nome, {})
                # prefere o servico recente (siid menor) se ambos responderem
                if campo not in atual or siid < atual.get("_siid", 99):
                    atual[campo] = v
                    atual["_siid"] = siid
        for dados in out.values():
            dados.pop("_siid", None)
        return out

    def acao(self, nome, parametros=None):
        siid, aiid = ACAO[nome]
        res = self.proto.action(siid, aiid, parametros or [])
        if isinstance(res, list):
            res = res[0] if res else None
        return res

    def definir(self, prop, valor):
        siid, piid = PROP[prop]
        res = self.proto.set_property(siid, piid, valor)
        if isinstance(res, list):
            res = res[0] if res else None
        return res

    # -- divisoes reais do mapa --
    def _props_mapa_rpc(self, diagnostico):
        valores = {}
        params = [{"did": str(self.proto.cloud.device_id), "siid": 6, "piid": p}
                  for p in PROP_MAPA]
        try:
            res = self.proto.get_properties(params)
        except Exception as ex:
            diagnostico.append(f"rpc 6.x: {type(ex).__name__}")
            return valores
        if isinstance(res, list):
            for item in res:
                if isinstance(item, dict) and item.get("piid") in PROP_MAPA \
                        and item.get("value") not in (None, ""):
                    valores[int(item["piid"])] = item["value"]
        diagnostico.append("rpc 6.x: piids " + (",".join(str(p) for p in sorted(valores)) or "nenhum"))
        return valores

    def _baixar_objecto(self, object_name, diagnostico):
        """object_name[,chave] -> bytes do blob do mapa ou None."""
        nome, _, chave = str(object_name).partition(",")
        nome, chave = nome.strip(), (chave.strip() or None)
        cloud = self.proto.cloud
        for metodo in ("get_interim_file_url", "get_file_url"):
            try:
                url = getattr(cloud, metodo)(nome)
            except Exception as ex:
                diagnostico.append(f"{metodo}: {type(ex).__name__}")
                continue
            if isinstance(url, dict):  # algumas respostas vem embrulhadas
                url = url.get("url") or url.get("data")
            if not isinstance(url, str) or not url.startswith("http"):
                diagnostico.append(f"{metodo}: sem url")
                continue
            try:
                dados = cloud.get_file(url)
            except Exception as ex:
                diagnostico.append(f"get_file: {type(ex).__name__}")
                continue
            if dados:
                diagnostico.append(f"download via {metodo}: {len(dados)} bytes "
                                   f"chave={'sim' if chave else 'nao'}")
                return dados, chave
            diagnostico.append(f"get_file via {metodo}: vazio")
        return None, chave

    def divisoes_reais(self, forcar=False):
        """Le os segmentos do mapa. Devolve dict com divisoes ou erro.

        Nunca inclui object_names/uid/did/chaves no diagnostico.
        """
        agora = time.time()
        if not forcar and self._cache_divisoes and agora - self._cache_divisoes[0] < 600:
            return self._cache_divisoes[1]
        diagnostico = []
        cfg = ler_config()
        ivs = IVS_MAPA
        if cfg.get("map_iv"):
            ivs = (str(cfg["map_iv"]),) + IVS_MAPA
        resultado = {"ok": False, "fonte": None, "divisoes": [],
                     "diagnostico": diagnostico}
        if not self.garantir():
            resultado["erro"] = self.erro
            return resultado

        candidatos = []   # (fonte, valor) valores inline p/ descodificar
        objectos = []     # object_names p/ download

        def recolher(fonte, valores):
            for piid, valor in valores.items():
                _diag(diagnostico, f"{fonte} piid{piid}: {_forma_segura(valor)}")
                if piid == 1:
                    candidatos.append((f"{fonte} 6.1", valor))
                objectos.extend(_object_names_de(valor))

        # 1) pushes MQTT ja recebidos
        with self._mqtt_lock:
            mqtt = {p: v for (s, p), (v, _ts) in self.props_mqtt.items() if s == 6}
        if mqtt:
            diagnostico.append("mqtt 6.x: piids " + ",".join(str(p) for p in sorted(mqtt)))
            recolher("mqtt", mqtt)
        # 2) leitura RPC das propriedades do mapa
        recolher("rpc", self._props_mapa_rpc(diagnostico))

        # Recolher divisoes de TODAS as fontes e fundir por id (nome
        # definido ganha). Nao parar na primeira fonte com segmentos:
        # apos editar/renomear na app, uma fonte pode trazer so ids e
        # outra os nomes (mapa guardado vs frame, cleanset vs seg_inf).
        recolhidas = []   # (fonte, divs, obj)
        candidatos_vistos = set()
        objectos_tentados = set()
        downloads = [0]

        def registar(fonte, obj):
            divs = extrair_divisoes(obj) if obj else []
            if divs:
                recolhidas.append((fonte, divs, obj))
                nomeadas, total = _pontuar_divisoes(divs)
                _diag(diagnostico, f"{fonte}: {total} divisoes, {nomeadas} com nome")

        def tem_nomes():
            return any(d.get("nome_definido")
                       for _f, divs, _o in recolhidas for d in divs)

        def tem_divisoes():
            return bool(recolhidas)

        def tentar_candidatos():
            for fonte, valor in list(candidatos):
                chave_cand = hashlib.md5(
                    repr(valor).encode("utf-8", "ignore")).hexdigest()
                if chave_cand in candidatos_vistos:
                    continue
                candidatos_vistos.add(chave_cand)
                registar(fonte, descodificar_mapa(valor, ivs=ivs,
                                                  diag=diagnostico))

        def tentar_download():
            for objecto in list(objectos):
                if objecto in objectos_tentados or downloads[0] >= 8:
                    continue
                objectos_tentados.add(objecto)
                downloads[0] += 1
                dados, chave = self._baixar_objecto(objecto, diagnostico)
                if not dados:
                    continue
                obj = descodificar_mapa(dados, chave=chave, ivs=ivs,
                                        diag=diagnostico)
                antes = len(recolhidas)
                registar("download cloud", obj)
                if len(recolhidas) == antes:
                    diagnostico.append("download: sem segmentos descodificaveis "
                                       f"(chave={'sim' if chave else 'nao'})")

        tentar_candidatos()
        tentar_download()
        if not tem_nomes():
            # 3) pedir mapa novo (I-frame) e voltar a ler: renomear na
            # app com o robo na base pode nao estar no mapa guardado
            try:
                frame = json.dumps({"req_type": 1, "frame_type": "I", "force_type": 1},
                                   separators=(",", ":"))
                res = self.proto.action(6, 1, [{"piid": 2, "value": frame}])
                itens = res if isinstance(res, list) else \
                    (res.get("out") if isinstance(res, dict) else None)
                codigo = res.get("code") if isinstance(res, dict) else None
                diagnostico.append("request_map: " +
                                   (f"ok itens={len(itens)}" if itens else
                                    f"sem itens codigo={codigo} tipo={type(res).__name__}"))
                if isinstance(itens, list):
                    recolher("request_map",
                             {int(i["piid"]): i["value"] for i in itens
                              if isinstance(i, dict) and i.get("piid") in PROP_MAPA
                              and i.get("value") not in (None, "")})
                # o object_name (6.3) pode so aparecer apos o pedido
                recolher("rpc-apos-request", self._props_mapa_rpc(diagnostico))
            except Exception as ex:
                diagnostico.append(f"request_map: {type(ex).__name__}")
            tentar_candidatos()
            tentar_download()
        if not tem_nomes():
            # dar tempo ao push MQTT do mapa pedido
            limite = time.time() + 6
            while time.time() < limite and not tem_nomes():
                time.sleep(0.5)
                with self._mqtt_lock:
                    mqtt = {p: v for (s, p), (v, ts) in self.props_mqtt.items()
                            if s == 6 and ts >= agora - 5}
                if mqtt:
                    recolher("mqtt", mqtt)
                    tentar_candidatos()
                    tentar_download()
            if tem_nomes():
                diagnostico.append("nomes via push mqtt apos request_map")
        if not tem_nomes():
            recolher("rpc2", self._props_mapa_rpc(diagnostico))
            tentar_candidatos()
            tentar_download()

        divs = _fundir_divisoes([d for _f, d, _o in recolhidas])
        if divs:
            fonte = max(recolhidas,
                        key=lambda r: _pontuar_divisoes(r[1]))[0]
            nomeadas, total = _pontuar_divisoes(divs)
            if nomeadas < total:
                _diag(diagnostico, f"nomes: {nomeadas}/{total} divisoes nomeadas")
                # estrutura da melhor fonte, para iterar sem adivinhar
                melhor_obj = max(recolhidas,
                                 key=lambda r: _pontuar_divisoes(r[1]))[2]
                _diag_estrutura_nomes(melhor_obj, diagnostico)
            resultado.update({"ok": True, "fonte": fonte, "divisoes": divs,
                              "modelo": (self.info or {}).get("model")})
            self._cache_divisoes = (time.time(), resultado)
        else:
            resultado["erro"] = ("nao consegui ler os segmentos do mapa "
                                 "(ver diagnostico); a usar config se existir")
        return resultado



ROBO = Robo()


def resultado_ok(res):
    return isinstance(res, dict) and res.get("code") == 0


def divisoes_config():
    cfg = ler_config()
    out = {}
    for nome, seg in (cfg.get("divisoes") or {}).items():
        try:
            out[str(nome)] = int(seg)
        except (TypeError, ValueError):
            continue
    return out


