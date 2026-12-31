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
import datetime
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time

BASE = os.path.dirname(os.path.abspath(__file__))
PORTA_PS4 = 987
PORTA_PS5 = 9302
PORTA_PS = PORTA_PS5  # compatibilidade
VERSAO_PS5 = "1.8-ps5-remote-persistente-frame"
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
    # App/jogo em execucao: a PS4 (second screen) anunciava
    # running-app-name/titleid na descoberta; a PS5, pelo que se sabe,
    # nao anuncia. Capturamos se vier (firmware pode mudar) e listamos
    # so os NOMES dos cabecalhos recebidos para diagnostico — valores
    # como host-id nunca saem daqui.
    app_nome = cab.get("running-app-name") or None
    app_id = cab.get("running-app-titleid") or None
    return {"ip": ip,
            "nome": cab.get("host-name"),
            "tipo": cab.get("host-type"),
            "estado": estado,
            "codigo_estado": codigo,
            "versao_sistema": cab.get("system-version"),
            "porta_pedido": cab.get("host-request-port"),
            "versao_protocolo": cab.get(
                "device-discovery-protocol-version"),
            "porta_descoberta": porta,
            "app_atual": ({"nome": app_nome, "title_id": app_id}
                          if (app_nome or app_id) else None),
            "cabecalhos": sorted(cab.keys())}


def _descobrir_detalhe(timeout=2.5, sair_cedo=False):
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
                # estado/ligar nao precisam da janela inteira: achou a
                # PS5, sai ja (antes custava sempre os 2,5 s)
                if sair_cedo and (consola.get("tipo") or "").upper() == "PS5":
                    break
        diag["duracao_s"] = round(time.time() - inicio, 2)
    finally:
        sock.close()
    lista = list(encontradas.values())
    # PS5 primeiro, depois o resto (PS4 tambem responde a este protocolo)
    lista.sort(key=lambda c: 0 if (c.get("tipo") or "").upper() == "PS5"
               else 1)
    return lista, diag


def descobrir(timeout=2.5, sair_cedo=False):
    """Broadcast SRCH; devolve lista de consolas PlayStation encontradas."""
    return _descobrir_detalhe(timeout, sair_cedo)[0]


def _escolher(lista):
    for consola in lista:
        if (consola.get("tipo") or "").upper() == "PS5":
            return consola
    return lista[0] if lista else None


def estado():
    with _lock:
        lista, diag = _descobrir_detalhe(sair_cedo=True)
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
        _registar_estado(consola.get("estado"))
        return {"ok": True, "encontrada": True,
                "credencial_configurada": configurada(), **consola,
                "temporizador": _temporizador_estado(),
                "jogo_conhecido": bool(consola.get("app_atual")),
                "nota_jogo": ("a consola anunciou a app atual"
                              if consola.get("app_atual") else
                              "a descoberta PS5 nao anuncia que "
                              "jogo/app esta a correr (a PS4 "
                              "anunciava); so da ligada/repouso, "
                              "nome, IP e versao do sistema")}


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
            if _ < 2:
                time.sleep(0.4)
    finally:
        sock.close()


def ligar():
    """Acorda a PS5 do modo de repouso. Exige user-credential no config."""
    with _lock:
        lista, diag = _descobrir_detalhe(sair_cedo=True)
        consola = _escolher(lista)
        if not consola:
            return {"ok": False, "encontrada": False,
                    "diagnostico": diag,
                    "erro": "PS5 nao encontrada na rede — nao da para "
                            "acordar o que nao responde. Confirma as "
                            "opcoes de rede no modo de repouso (ver "
                            "LEIAME, seccao PS5)."}
        if consola["estado"] == "ligada":
            _registar_estado("ligada")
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
        for _ in range(10):
            time.sleep(1.0)
            depois = _escolher(descobrir(timeout=1.2, sair_cedo=True))
            if depois and depois["estado"] == "ligada":
                break
        acordou = bool(depois and depois["estado"] == "ligada")
        if acordou:
            _registar_estado("ligada")
        return {"ok": acordou, "encontrada": True,
                "wakeup_enviado": True, "acordou": acordou,
                **(depois or consola),
                **({} if acordou else
                   {"erro": "WAKEUP enviado mas a PS5 nao confirmou "
                            "ligada — credencial errada ou opcoes de "
                            "rede no repouso desligadas"})}


# --- Standby PS5: sessao Remote Play (protocolo do playactor, ISC) ---
# Tabelas de chaves de autenticacao PS5 (playactor/chiaki).
_RP_AUTH_NONCE_KEYS = bytes.fromhex(
    "7fae83204739b65b239b5ca537c4df5926810a53a1aea3a3f9beaa9fcae09e458d437f533ec01790d2032d92a81b3e17"
    "9a9dc945399e6c5fb6b242576a1aa03589dd6ac6a92d06a2d370d5a79132425a440f358618c0759f8e07b68046c1bce3"
    "4fc0dca1affb1b2b4db6148fafeb49dd2ab3fdb232863ce71a96149db1d99072b3b33d6f3dcc26bc51da916ec6a9f99f"
    "86071370dce221d74cb3c39802949a636d34732da12383a858343f301b9b01fbfae402a3524dfac816b8fac567e18928"
    "e1e5f4d7a29fccd4399141e9a27a44b4b64be9d72c0b13c5d9a4500c1594c86588ace4147723049e30ec3f27e7c2b176"
    "15bb45446f1bcd2bae0777631ade10ade6de8c54e598decc3b8be152b278a4a6a8430adb6ad697e41a518a819c7db935"
    "677afabf59ce6c30d80095497375c6fcb7f4931618c91b6e71843085e3001943cb04615883918bf80a3d4c47713c34f0"
    "a1ee5deac0b968eea261b9b469120990744bc4bcaf326b9c6972153bb25d2c59952b72c3ae454cdafa0c669cf823f374"
    "9df90e5c1822020f960ce99bb905f5f938b7cd3603b089483e34b5e68ff0a720ad420f55bc168c81abb76d8b8888de14"
    "597bf4288a5826bced03277a5935dd0fff23bb189356ff48d8d371a1c3613083d406cf41de817a1016cee79fdc9724c3"
    "620442bbb7ad134e2b0cf13653b5a414ecdf8aa19ed362d1e8c1a39a8776060a84767b88dceb4a68a40f8362fdf50150"
    "8bbc6cd0e9602ce5ef88cec6834f7a32a3c00e058326493b88e5b926c58fbbe354056b8d42560401d80be7830a66b294"
    "f18c92b2c3a4771cb15d2443702e1d43a5032794f6aa06baa058f0c5c8e9800998c9c195d21333c8fb035a37a4dc44d7"
    "7e4b41cbb0acda7880806cb2dfe65c4c1e82d6765621efd06c0ee16abb07fcbda234865fb098b9a4c985d4b0b145fc3c"
    "5217285ce510c77703ba5189736a2868b401b2f36d8f41f288191a2a86e2d6b540bcf7d86be9e24f03ae147e5cfda1f6"
    "daa76cebe401a0649eb6ad31f6ba1d8885fd626c4b10c33d9710fa2f832355b07de620e9ae8910e4fcfd82e42b5a4eea"
    "17caf805ba039f06023db49c3527ab47b16778794c6eb197b3b77f54a70255354d0f62649be67bbb655d5321007ce39b"
    "f868aebc0d5fdced4dfed02e6c930cef3d98747b30db6ca1732008f879f904e4a3aaf88450479f0534b61805c593b4b6"
    "0754bfff6b1f4bd65f90695e12d98448f3b8e29597c0af4d68881da2a1960a32e7566bc33cee8931d5f1235cec453c55"
    "8fa63908a8f20128d4977f916349e2c7f87ecb011adde057f87f713b17d4d95720ed494d8f57c5aa65709ff12c740d57"
    "071626748e7a5e4f44ab77e979e298e5ca64457cbf8c7c0dba71ecbf924696755e61e27c494fcfa19ac43b990b8ad212"
    "331720a07617233f76acb4cc075a62220b2127f6803d30dc8c2ef7f396c0bf0310d6bea3e419212849e4a7e64e69798f"
    "0955775d905ffa8335c8abe3d8187c148a736837c2f2b689c04bbf5cb39e50849a95bf1495619fb940a99cb2f13d1b34"
    "c926bfb30d2f856c48c06656c31a30ea589615c9f8197ba007b301c8fce0b6f4017e587e08094833869aeab44851e85e"
    "69206a38771b8aa543e467149618c47e4bbd90d60343cedc852368900972c98d4d89e2486d032f42e01a5b9615163a56"
    "a9a9b1acf396586d61139279f1580b565b2fe543358278ce3c716c91c7c9d2bf30b6688750069854512b2e5715011f85"
    "065ff0be2209142abf34119e31a87c9e17033d0ce8210b8b6103332ec206c0c60ca4f1791802decf3d6cf75d3c818138"
    "1a639047aa7325d9183b88cdde06d6becf2e206a32bbf012fd3ea1bf58638d0caf1f81c2b703c2f754815b046e3e495a"
    "bafa39eccfe812883083a62ad208d5ae3c63b4d2d90900472aa3aea64e9eab654032a449c7cc280ce660f823d48bded9"
    "bf1018f4399f7e649ed48c04e6ecc609c82ca4d4e24b841bc40490dff44c68e832f6cca05148926c019eb2240b76767d"
    "2ab46826e3ae0de533f81986194f5a14fb2f1383ce0a24cb427aa6266d52d69bab153608bf7541167546b259e0d258f1"
    "c025f1114a6c393ccedaec94dccb0aef5a5f6813c7750fdd7d80216b32dc838aa4ab1cc703293eeef38bc85a9a3061c8"
    "1d51a88bd7a1f06fe3ec88113b9dbf64daed3e6dc6ea36e1bc54412e4b38a529abca48539e31055d5078e50d2d877c83"
    "f1e718b287f77f7f29d9e01fc8a3c33c297e025d3e0ca3a2906be919570a256a19ef5c38ab44ed04aa588eb7f6415252"
    "42c8e33f3a07caa5db228329e199a1891627b24e1966d8dd9870ab83114ee82d3d9c588fd0ebf79aba1c16d0cda8ffdb"
    "3fbc19ae901bce021d75d3d16fd1c2f0ebabb1e247c14b73467bbc3beffbe063cfaacf4c0691d400bd87200d4e2d097c"
    "13b4bb6f216a30a84d9146c04bfb6e74f64dbb325bf1274ba36a1df81e9ac06c16044bcab6d4ae79a96c3c2eb2b4ef73"
    "d2e9f4712f34e37c1bf1520da85fac7c48f0b337054dbe6927da04c233a345b13d3fe112942ed6f1faaf1b91e33f5940"
    "25d0badaa04614591d29d3dcfbbe25b51d9dd593038fb17245f76b89bb04bf2c177a2a6ca185ac88908aee7e253929e8"
    "6a8f682497b04d8e9c9bb5d40b6cd414b5a147301dd884f6b5bab6f290ced69c7171e0f3cc8ba618886d1e2f3c6b6989"
    "e133c5fb4c53555510b7cf3584f607d2aec2c4f59cd8eb7df7dcb4bbf0bedd3d3fcbd2a1529ec95c0503f99cf6dfb3d4"
    "e254346266f8a6ed6def9fa64961872f544899ddd5a3e2c7bb69173adc6fbdb684f3a28c3f16125062a0c847d3a69a67"
    "e6c5f900ca329f2087d7ea1518bbe0244f5b02b42ec91c66455401e3e0d0c25c8c691ca7f715257d76b4ba8da05f1e46"
    "8ee140d2b71f2f78ecb581c4a7b1074d7fa115857bdbaa8480c65a32cba30f5fb971aefa032ab5f8619680cbdf69c6b0"
    "054d1a726bb0ed3e526f60f5644e18bb450ce7c21abcccff6d3f1557941ca2253db546e6c12639e13da44474f30e923c"
    "d6a193e0d67b5dd360606aa4a020026e8954f7008ac13c77fe60b6a0121ed1fd9f3dc6161f090197103aa159a4f8dee3"
    "15fe95830f9cc2cbe6913d4936c9fc02401f3a91f96e08a7b38b9d6c7e71abe661a2b1ef31a8a9021aa289f8ecee97f6"
    "a3c0a77fcab9755218f38d02b8597a20f6f314336870fc02e1744f6ec99c5dc7c0b3e45b685d56418d88409655fe7190"
    "506134c160a9f09207707271fc53359c2535c901dea06e1e3e059557a3b5bec0c59e4cd00950fad31b6b90ce854812be"
    "9d95f3c75dcb12082c49e1d5936752a3ac8fdc8f64aa0c5852304eeff8fe2bbed36c7b30d6ff4294dcbf4e6b0def5cd9"
    "844310228524e99a4bafb69cce7b590f3c5116c82b18d9ce9f8286efc8aa56fabd0fd08f6676ed66488ba467d1cad262"
    "137cdedffefcf91a164afcb2c1dd92449ee54462eeebbea49a953db3693fda9a24dc9056e0463e90f5ea9857899bf1d2"
    "67d74643f57d7d2ce16ad27977efd1a10f8c1ad7195586f2c7a89b32f95e4523522db6dc65bf98a441ffbb8979ec16a2"
    "f8056964df956b7dfcce3da1d8bf83e289c91a36b9ffc36f041afc5c6c3f787cf3e20b7255138b971258f44a5236c642"
    "caf5f0319df3605626ff81f8d382761db89ec853ab5422f8ef378ec37be9bf252e562a18a9ec3928a59c8ec5aa7da697"
    "8f44cf62b3a16f26cf5c3d5c47408f5d70680169265d45a060b149a9e36ce72a64029e43370f57d3a5eb11e66955d185"
    "6c78c98b44bc858093ba6ce3d23995c649d1a94650d6b27c125ca77f2cb3aa014a0658efe3ad8cdcc645e61833cb19ba"
    "8f767241d5e3a98f9350dc7acd4e94c2aab4c0f4adec46ff657354b5fcbbd26114aeabf75295cd1c3f25c9c9e3197962"
    "ac02858ac93af1c5d2bddc8fd7cefea25814c5a2d9ef2d9d97f7ec55f72e4c0f2f3bdec0417f7d2ab956abe6f41152b6"
    "e6c9e6c6ef026e4ad16d3ca60cb8d67e313aa0cecc0c31abc8e837fd0e5bc362f8dbcbf500a040b348eb82aed2d34aea"
    "126f3985bb98b7393ff30b0e6dca84f8f135dce7bd1cdd214bdfdeb5cc16870fe8b8348645fcf461934a7f2c3febd1ce"
    "c8610b72493ad33f06054ce0234d8a20ae87da4c6cb8b979da1c735eb6f2036168ffd5bf9a04b473c8dab582340c95fb"
    "da70cbb2dea808dfe424ff775c2f180c821fe629098ffe6796b2479c433a58e85fc973a4653ce37fdcde0ddf1c4d0e3e"
    "c3d21cc10e4a44f774ce00694399bdb7a136ff0ac86bddd8622ff537958d91d8a05bc9a7fe6cc0457c000d4abf3e0050"
    "e6ce6926a61da4b04b4e025b010a1ccb116e74fecce162d7f156f93b69468c1c523725333503ea517a29859a584f389f"
    "c65754ba8e9259cc4f88d54a33829f2c7d2b99ce223b2dc96f4d38874520c56741f2ced93b7741ad35930a531ab215c9"
    "91b9c7685c1b29d299b538a2605dc22c36eff7edfae233dbb43523d418904ee3b4eccd42bf35282488183dfc97a61296"
    "685bd45bf0e9dac7bde1ca3f86ff8e16aa285a9dbd6ad3a77bf8323987a221031113e6e7866892930a71a55b9501ae09"
    "b568ee0dd72f247a44f400582307d3257c1a484a20061d1fc4f85ba188b3532b6589d4260bc1c40fc52fabf6c8c69873"
    "8191877c9f506650c3ccff7a9c251473944b8a519823529620a8e90f3836c451eceae4eae98e44471375eab1900a66d1"
    "17d5d72f9e5686d1989c24a28284adee50d8c152f1a7a296fe346ff2f737537fa54f4a5ee5652cb1c5227bbeb09961c8"
    "f354209c6e451adf685c8032add3a4ac28eb02c831c0745b9be020721293c2932b77cb2c08aa48070577276d431b75c5"
    "da1d6b416b565cf30e8b17a2e81563bd07facfea1be76dc1f38a0b214e6647a4d4ed3bfa7c65ac4d38da4f2ac952b16e"
    "1faebade8c1d7349dc7b04dfdadc24d6e10a1a308500eae1c8a99884dda68be6bf962b9f27ce714d4bdc21cb2f17a8a5"
    "98a37ab12479921dbd8d228db81a5e0c3f00e7e69b43cce19f1cde1759fdf4fc"
)
_RP_AUTH_SEED_KEYS = bytes.fromhex(
    "e134171df517dae11be60c7335d46b4228cd47064e9687d59d09e724a01bad326d0675df776989eb0324d63123c0f60d"
    "600cb6ad4bba9eb266fd8db5ddc9f767c3933f1ec1875c34ae2444c034f3d91e3b620ba000a21e139ba6e88b91b142b1"
    "2ba7cec6856ee922fc6d77b29b715d1af4b69372ae46405d263098f8c7beb72c6e1b13327ab281a696c4e81582c4eac3"
    "2870af3ff67f13a6732729df1738d4b072ed91b5b1e6d73a34a967456702c2c63c22f022ecff7dda2ce467476b3163f4"
    "b35ddb4733a61c21a3480f7fc9841a570dd572d6203436410e4311e543910569cf797090c57af3b13d590859e141ae65"
    "2e5ccb048d4cac5021930636b6e0b1dc4c98488f95126440876bddf7790ac11d67f9f5f8ce75940a6617ec17eefaf688"
    "8beb2e06f1771d22d34c4f8da86a53c7d472b4ec979d3148ed62d24094234c1037203bb69f1c99cfce9ddae7c93288e9"
    "1d37b5a78b198a50502da9894e6e7dbfd27ee1a26b3ef1330e748896d8a3002d9baf71ac68632fa9466c735db0d692a3"
    "03c493b6487f3c151bb1e040568f63a694c98bde662a5f324a8da650dfdfaa20e1eb7105d7cae1a879bc839474855889"
    "c85997aaf0fa5a37a74a13e6360fe6452989b61132db0d7558e29a1a1b08662a3d66e12482e60bc5e6d79c18a34d2f4e"
    "46d62176afada9d837d13dfe3224dcc4be692e978f09b1559b3de2461c99274d06ff727aefe99ac4e993c4f0b664a9ea"
    "f209d6a3206cd11bd77f7400f560f8f49993a5c22bb1e98339334d160bb8a66d309b97be9f0c1e4eff3ae20615ba579d"
    "60764d50886d8b9df9703d6687111e9a24aaa5e8f8386c3e6ddae5fcde9e2ae4e6ee07ce485ed8272310c9729d7cd95d"
    "a8ba8a1e22ef46226f792e6f73bfcdcf4f13dc5d510bd5a976c5e3c090e93228fc9ff1881fa6b34504a71cbd66e7bbc1"
    "4942db524bbbd9638f6d9d3bd7e349bc7cd9db50676f076d082aea02ebbe22d1171bfa391c6cda5637d38ef4e322aa6c"
    "c175714c2136fbe002546a4831407b647c7631e50fc1d8b429d99c0c80cea37c2f0f4c11b53d8593bd60d45c3f4154e6"
    "50b1b1ed851930816a95fe4a9328123ddc76ac59e6e356811d29f96548c370502f2c4c6901dc753d14ff5faf6ac7c1a3"
    "3b12a56dd795dd3d7067cb2f225dac9df21c6a274559295a4f6c34434394d1e61ddeda7c4fdff6a142de88c7ccbb99b0"
    "49a59d6aae3fb0592cfab86626f5dbb7e8c5b345fad2d3ec1bcf83c596669227d488bf3a7e0022b28a80fef9751ad1cc"
    "af979f6cd67f1f6ee15f772b96d62173f96a8e9965190f91e751572c597bdcb28406126df9614ca74f2c8a58fbc36c90"
    "9bc3197234449b2f53c36f4ef7ff7f2204d45cd7180729c83e2bbea9ba173bcba8b0639009224dbf54314f418baa8b8e"
    "19076062dc4b996495eaf6ccfc97e57fd4d9b99b5a28058f307d5f11556264989c2a6b6e64ac3f1fbc45980eed519219"
    "8411b88fe7b77a9bc0415085c9c20ee984b5cc72a6ecd4dd6f2fd0b6a603aad3991cb75f7ada9fe7ffa58e774c1485d0"
    "783c0faf1c5c09796cb464a186d0b2faebfcdaf3423a43b0d224fe04d1314777de0fb4552883145ed54d99cef1b9486e"
    "f817d50aa0a37ace9a1a2983fc425873482c18dd46b60f5ebea33e2ea0d6efe8f888d8044453093307fc7005c74e56ea"
    "27be156c0aa7045a35361c9eeb88eedd634c34a97093c8ea83796f0e25c50b3255bc0a759082a2182f12263192eb4738"
    "6062e9ceb04288e6843c13374d2b7401ef07b69e992a844b6f419a8b0e01bb51f9737b7a5150688a41beb691f65de966"
    "effdf38ee224cbca5bc575873f156ed3c06fe261ab977d2267ef3b84b3e76c99772feda8d1f66038851aef917d40a93a"
    "6e45e09983807402e304e67a64c9088aa49e6401cea1b83bf6220d8c7bf8fcd8f092dc95dda805de592fc2178dfa6f7b"
    "2d074d533e806c5d62e4e19f938a2e59dead44ec471268fd6f8714d50ce193ecc0a1934d2dff270018e2b340df1d5605"
    "b6423c76ded20da6af8b71937d923f55f0993426a2a5c815e9916fd7c1c7e6c5a1ba088e78ac3bd2d3c44699977d7127"
    "c92f157c65c22b40c86c058b6f1efc1f78d8489a2fb438b7fc92db974d034cf9ba693f41bb39ba3e74ac8e578d456b9d"
    "8aa116b0ea7d12e5080dc2ba4f52dbb8b64c07b2dcbcc77701b0dafd152b5ece5d2c6b55bb5b44d1f8369b81193a4718"
    "932340aa147fe3b5d61e702685b351271c45cab747a998f3b3a93733bf108295cea9a4579cecdefb2b2bd8c76de44c29"
    "7e6efb26e64217dfd01fc2b771d8446bf6007851a0572875000e4fac3de63875a01acf4220a0228380b3f65f1585b58d"
    "d7aef2b8b1c1b7d6e89f6a68317dbef375aa24c341a7fcafd3d171b060cc35be09497ff6970bf16be52dec83538a20b9"
    "96bb611e4732022ae51ca89fecbe2b46a6149b84ed9290ee08654b06992384ba97c18c42de2e95e49de06f8d1589a98b"
    "742af94bc776d4f553ae95444f6186129ff2e237410986523faca4984e426c81c08282c24cca8077d1083b9063978c80"
    "ab48ba1b59773778b095d25babd8f6f1cf401a6e406195392a175851daeb4c08f194ed4448bbaadd7876303186fd91d7"
    "f8d9d41a5a923f161148f8397963a200941370e8c17e93f73958ee3bfa81e6c364316bfdf8017514acb5182fefd5424d"
    "a1a546925b373d3f99d223d87510817691db3df319bffcfcb16c3b6a67f0b90a6ec2c6128854786668b6e781396f1845"
    "344c99aa4d23f85fcbe7ecbebef33793967d4f5795f5ea6acad14e8af04634c57978ce79479eb792512d8f5dab9a5e4a"
    "2d392c1124220fac65bfd6daef8200fb405355f7e5a56a84c6361a72a62ae0b2a3fe1f329cff8a3cccd1f08c99bed182"
    "b6748882996edbd0e2023bee442370141a376b09b20d794bf6a3639cb32929c6c9280acef096f9bb3b7aad7e1217b6c6"
    "5f1623a7bfaa48606083ddf32adc9211622c8dd8b6776e1a2aa534daad756488733f51feca9fe9654a1eb68105b86101"
    "1e36416ed670e3c9a4e71e6c55c6e8bffecf1e2399caf0a7573e8ff56f0ee9bcef2813e8f72f5ec2beac7937adbbe201"
    "f4637fef9abc9ba75a70fa02c6a44abbabed416c5a38bfdbb16dd7e23afe233f6cb018cec8ed825d4d1843895706fdc2"
    "940f95da43a7bcc76139718f9d4c1ce5802d37d4d14e9aa66944dfa33d7b8c56710df07cbcccde2c003ce64475be7423"
    "97dbde19b8433b20403aa0de9c5e0d74889fd6373d0fceacedb084f6e5239004792742019e400272e1ee8095696f440c"
    "5c82232b437f55ecf8fb23ed49921dcfefcf0204d8697f3ff88bee6f304d4b4edb8afcd3b5008052999cab469434ca0e"
    "30ae0efbfa18638a2686b98705dc6264623a539623c66bf6b07cca0c30908595b87a1ba53eb60880d564b6658d6af35a"
    "704a11798ae0ac294e841bdfcbf8c4123b6aad42071a765eda5a23441d2dc9ec0780db6bf9b37d60b5a9e4ac571a628b"
    "2e07405d72a65543f9f4a5f7eb2df8f6e1976d8c3cef9df8fcdfe2bdf4966931be69e37312ab628d8cbdf125d89c1368"
    "9f31b523b6161fea5d6e64db02d43f269a0844a805390cc216e01571bfb46e8061f29b4fb412334d6a86e2f0d94d457a"
    "444c3c6fa53147cd670f43a42ed6e6ddc2f0a87e0f1f59813adebaa132e698099cc42ac41cf51031fbcf96550fec5d63"
    "4fcb742735f33a6b993047bbf96008777defd28cbda939dac16adb0b7194bae6c209d66700e27c1b8f890991c1ee51af"
    "098a95edd9862af2c6fd722f3d189f7f4a6a989e6e48e069329780e97a2b5a5cdbcb58f38b7f2c059fa6bf98c859200e"
    "6cab9976c8a2e97831e8c11fda9d6ad396bdbfda522a3e482fd01fac85f99ca717a92575b0541c15c7172979b9906a4d"
    "3a08265030a741569f0bb26afa1ba9fcab504885710d68559196a28751daf84cfb636a5fa9cbf012a507b8e095b7812a"
    "471e342cb5d02784ee33d1c473adc305aa1887b4960c5fe2d03000c72280e3d4f2d5557259613fea4a5df7b244169635"
    "733377eeeb65ef41c2e0cc040990a0e3ec658de1caa775b49298dd88cd480cf9b045bd9f988d5a504765686fc308784c"
    "bcbc8f16486908f503c5259c903f54807c9d90267756ca1c89fec8d13c1bc42064c861091e3621cd94b303d9bc3037c6"
    "ff98e27bc402cf48785cddf81b7b1e21af2a1be32c1a35338fffac413d4181401375fc449e57e57d4c3a61a417cf281a"
    "90c256a96203d1bd7754706a96cebde0862f2c1b2c3294d3819b45b9901ff7cab4e6cc2912568c2dd16863f16f3916e9"
    "2455cd3dd731a246ee9ca2738c755cc54812d7187eea052311551c07dda3ca4b844cf4f4c4d3b1c233b09c8586b880d6"
    "e376ba3884caa81e3048f38b37f1167857cbf44d2c8fb82cae4e314deeb95031e457d4af3ff08ddbe64b11687281b8e3"
    "361996af4f3d8a3d805b68dbb73f9743ca7d3c268103e1a9187991bd0f012a0ebf928351690807823b028c8c37d9fb43"
    "fe5c64e55a23e3ec08a1826a0b9f7b7806ada0a7496b6762930e17a335220f1b7530ffb1fcef2e0508283d448a4a03e3"
    "dede871af9d914824de4e196d2242271b38d61aebc25c956a7c7aaa6dbfb5374a5e82428ac5d501d1d52a525da6bee4b"
    "ba7d5762e0aad1a6e893699e6948a9f2c143fd801a775aca31b1c68c2fb0b704388376fc5f6b62b2a479c6618248fc1b"
    "546913d59b68125b4acfa2b9509fc0cce618c804afc05b1da5a74cbe79c751cebbfd2f653e3469ed8dc60962331258f2"
    "4f968eb293f8bff8eb834c3bc1264c451f6e04e3cf133b34b436484ad23d8ad657987417ba143a589968ad2b816f5763"
    "521936fe1dcb73a135b2f1f1269e2bf31bcd10d79229651e028d084e68d370f787e55304a443c530744c5ee1f6a8d855"
    "95c842d8fc3d2e8d8f0a2076d37afb07bad807ef293a3d8190af0c139672b63c0e57963e5191dbb02ddf31392129bb17"
    "0a236be4dc6927c42098fd34ca7a662058d2367f2ba7d1de6f36b4f23b205d02"
)
_RP_HMAC_KEY = bytes.fromhex("464687b349ca8ce859c5270f5d7a69d6")
_RP_PORTA = 9295


def _rp_registo():
    """Registo Remote Play guardado pelo playactor no PC, ou None.

    Le apenas o ficheiro local de credenciais do playactor; os valores
    nunca sao devolvidos nas respostas nem escritos em logs.
    """
    caminho = str(_config().get("credentials_path") or "").strip()
    if not caminho:
        caminho = os.path.join(os.path.expanduser("~"), ".config",
                               "playactor", "credentials.json")
    try:
        with open(caminho, encoding="utf-8") as f:
            dados = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(dados, dict):
        return None
    for entrada in dados.values():
        if isinstance(entrada, dict):
            reg = entrada.get("registration")
            if isinstance(reg, dict) and reg.get("PS5-RegistKey") \
                    and reg.get("RP-Key"):
                return reg
    return None


def _rp_codec(rp_key, server_nonce, counter):
    """(seed, iv) AES-128-CFB de autenticacao Remote Play PS5."""
    import hashlib
    import hmac as _hmac
    # transformServerNonceForAuth (PS5)
    off = (server_nonce[0] >> 3) * 0x70
    nonce = bytes(((server_nonce[i] - 0x2d - i) & 0xff)
                  ^ _RP_AUTH_NONCE_KEYS[off + i] for i in range(16))
    # generateAuthSeed (PS5)
    off2 = (server_nonce[7] >> 3) * 0x70
    seed = bytes((((rp_key[i] + 0x18 + i) & 0xff) ^ server_nonce[i])
                 ^ _RP_AUTH_SEED_KEYS[off2 + i] for i in range(16))
    iv = _hmac.new(_RP_HMAC_KEY, nonce + counter.to_bytes(8, "big"),
                   hashlib.sha256).digest()[:16]
    return seed, iv


def _rp_ctrl(ip, tipo_pacote, payload=b""):
    """Sessao Remote Play minima: init + ctrl + um pacote de controlo.

    Sem login (a consola aceita Standby sem login; e o login nem
    responde no ecra de recuperacao). Devolve (ok, detalhe).
    Tipos ctrl conhecidos (chiaki/playactor): 0x50 standby,
    0x14 go-home, 0x05 login, 0x1fe heartbeat-rep.
    """
    import base64
    import http.client
    reg = _rp_registo()
    if not reg:
        return False, "sem registo Remote Play no PC"
    try:
        from Crypto.Cipher import AES
    except ImportError:
        return False, "pycryptodome em falta no agente"
    regist_key = str(reg["PS5-RegistKey"])
    try:
        rp_key = bytes.fromhex(str(reg["RP-Key"]))
    except ValueError:
        return False, "RP-Key invalida no registo"
    if len(rp_key) != 16:
        return False, "RP-Key com tamanho invalido"
    # 1) init: buscar server nonce
    try:
        conn = http.client.HTTPConnection(ip, _RP_PORTA, timeout=10)
        conn.request("GET", "/sie/ps5/rp/sess/init", headers={
            "User-Agent": "remoteplay Windows",
            "RP-RegistKey": regist_key,
            "RP-Version": "1.0",
            "Content-Length": "0",
        })
        resp = conn.getresponse()
        nonce_b64 = resp.getheader("RP-Nonce") or resp.getheader("rp-nonce")
        resp.read()
        conn.close()
    except OSError as ex:
        return False, f"init Remote Play falhou: {ex}"
    if resp.status >= 300 or not nonce_b64:
        return False, f"init Remote Play HTTP {resp.status}"
    try:
        server_nonce = base64.b64decode(nonce_b64)
    except Exception:
        return False, "nonce Remote Play invalido"
    if len(server_nonce) != 16:
        return False, "nonce Remote Play com tamanho invalido"
    contadores = {"enc": 0, "dec": 0}

    def cifrar(dados):
        seed, iv = _rp_codec(rp_key, server_nonce, contadores["enc"])
        contadores["enc"] += 1
        return AES.new(seed, AES.MODE_CFB, iv=iv,
                       segment_size=128).encrypt(dados)

    def decifrar(dados):
        seed, iv = _rp_codec(rp_key, server_nonce, contadores["dec"])
        contadores["dec"] += 1
        return AES.new(seed, AES.MODE_CFB, iv=iv,
                       segment_size=128).decrypt(dados)

    def b64(dados):
        return base64.b64encode(cifrar(dados)).decode()

    try:
        regist_bytes = bytes.fromhex(regist_key)
    except ValueError:
        regist_bytes = regist_key.encode()
    did = (bytes([0x00, 0x18, 0x00, 0x00, 0x00, 0x07, 0x00, 0x40,
                  0x00, 0x80]) + bytes(16) + bytes(6))
    # Ordem de cifra igual a do playactor (contadores sequenciais)
    headers = [
        ("RP-Auth", b64(regist_bytes.ljust(16, b"\0")[:16])),
        ("RP-Version", "1.0"),
        ("RP-Did", b64(did)),
        ("RP-ControllerType", "3"),
        ("RP-ClientType", "11"),
        ("RP-OSType", b64(b"Win10.0.0")),
        ("RP-ConPath", "1"),
        ("RP-StartBitrate", b64(bytes(4))),
        ("RP-StreamingType", b64((1).to_bytes(4, "little"))),
    ]
    # 2) ctrl: HTTP keep-alive; o socket passa a canal de pacotes
    try:
        sock = socket.create_connection((ip, _RP_PORTA), timeout=15)
    except OSError as ex:
        return False, f"ctrl Remote Play falhou: {ex}"
    try:
        linhas = ["GET /sie/ps5/rp/sess/ctrl HTTP/1.1",
                  f"Host: {ip}:{_RP_PORTA}",
                  "User-Agent: remoteplay Windows",
                  "Connection: keep-alive",
                  "Content-Length: 0"]
        linhas += [f"{k}: {v}" for k, v in headers]
        sock.sendall(("\r\n".join(linhas) + "\r\n\r\n").encode())
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 16384:
            parte = sock.recv(4096)
            if not parte:
                break
            buf += parte
        cabeca, _, resto = buf.partition(b"\r\n\r\n")
        texto = cabeca.decode("iso-8859-1", "replace")
        if " 200" not in texto.split("\r\n", 1)[0]:
            return False, ("ctrl Remote Play: "
                           + texto.split("\r\n", 1)[0][:120])
        server_type = None
        for linha in texto.split("\r\n")[1:]:
            if linha.lower().startswith("rp-server-type:"):
                server_type = linha.split(":", 1)[1].strip()
        if server_type:
            try:
                decifrar(base64.b64decode(server_type))
            except Exception:
                pass
        # 3) pacote ctrl: cabecalho 8B (tamanho payload, tipo, 2B zero)
        sock.sendall(len(payload).to_bytes(4, "big")
                     + int(tipo_pacote).to_bytes(2, "big") + bytes(2)
                     + payload)
        if tipo_pacote == 0x50:
            # A consola fecha o socket ao entrar em repouso.
            sock.settimeout(10)
            try:
                while sock.recv(4096):
                    pass
            except OSError:
                pass
        else:
            # Dar um instante para a consola processar antes de fechar.
            time.sleep(0.5)
        return True, f"pacote ctrl 0x{tipo_pacote:02x} enviado"
    except OSError as ex:
        return False, f"ctrl Remote Play falhou: {ex}"
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _comando_playactor():
    """Comando fixo do playactor ja registado no PC, ou None.

    O standby da PS5 nao e second-screen (isso so da na PS4): e uma
    sessao Remote Play autenticada com o registo (RP-Key/RegistKey)
    guardado pelo playactor em ~/.config/playactor/credentials.json
    no emparelhamento. A user-credential do WAKEUP nao chega.
    Nunca lemos nem devolvemos esse ficheiro; so invocamos a
    ferramenta ja instalada, com argumentos fixos (sem shell).
    """
    cfg = _config()
    forcado = str(cfg.get("playactor_cmd") or "").strip()
    if forcado and os.path.isfile(forcado):
        return [forcado]
    appdata = os.environ.get("APPDATA") or ""
    js = os.path.join(appdata, "npm", "node_modules", "playactor",
                      "dist", "cli", "index.js")
    node = shutil.which("node") or r"C:\Program Files\nodejs\node.exe"
    if appdata and os.path.isfile(js) and os.path.isfile(node):
        return [node, js]
    exe = shutil.which("playactor")
    return [exe] if exe else None


def desligar():
    """Mete a PS5 em modo de repouso (standby) via playactor registado."""
    with _lock:
        lista, diag = _descobrir_detalhe(sair_cedo=True)
        consola = _escolher(lista)
        if not consola:
            return {"ok": False, "encontrada": False,
                    "diagnostico": diag,
                    "erro": "PS5 nao encontrada na rede — nao da para "
                            "desligar o que nao responde."}
        if consola["estado"] == "repouso":
            _registar_estado("repouso")
            return {"ok": True, "encontrada": True, "ja_repouso": True,
                    **consola}
        ok_rp, detalhe_rp = _rp_ctrl(consola["ip"], 0x50)
        if ok_rp:
            depois = None
            for _ in range(20):
                time.sleep(1.0)
                depois = _escolher(descobrir(timeout=1.2, sair_cedo=True))
                if depois and depois["estado"] == "repouso":
                    break
            repouso = bool(depois and depois["estado"] == "repouso")
            if repouso:
                _registar_estado("repouso")
            return {"ok": repouso, "encontrada": True,
                    "standby_enviado": True, "repouso": repouso,
                    "metodo": "remoteplay",
                    **(depois or consola),
                    **({} if repouso else
                       {"erro": "standby Remote Play enviado mas a PS5 "
                                "nao confirmou repouso (620)"})}
        comando = _comando_playactor()
        if not comando:
            return {"ok": False, "encontrada": True, **consola,
                    "erro": "playactor nao encontrado no PC: o standby "
                            "da PS5 exige sessao Remote Play registada "
                            "(a user-credential do wake nao chega)."}
        # --no-auth: nunca abrir login interativo; se o registo nao
        # existir, falha limpo em vez de ficar a espera de PIN.
        args = comando + ["standby", "--no-auth", "--no-open-urls",
                          "--timeout", "10000",
                          "--connect-timeout", "15000",
                          "--ip", consola["ip"]]
        try:
            proc = subprocess.run(args, capture_output=True, text=True,
                                  timeout=60,
                                  creationflags=getattr(
                                      subprocess, "CREATE_NO_WINDOW", 0))
            saida = ((proc.stdout or "") + (proc.stderr or "")).strip()
            codigo = proc.returncode
        except subprocess.TimeoutExpired:
            return {"ok": False, "encontrada": True, **consola,
                    "erro": "playactor standby excedeu 60 s"}
        except OSError as ex:
            return {"ok": False, "encontrada": True, **consola,
                    "erro": f"falha a executar playactor: {ex}"}
        # Confirmar: deve passar de 200 (ligada) a 620 (repouso).
        # Na transicao pode deixar de responder por instantes.
        depois = None
        for _ in range(15):
            time.sleep(1.0)
            depois = _escolher(descobrir(timeout=1.2, sair_cedo=True))
            if depois and depois["estado"] == "repouso":
                break
        repouso = bool(depois and depois["estado"] == "repouso")
        if repouso:
            _registar_estado("repouso")
        return {"ok": repouso, "encontrada": True,
                "standby_enviado": True, "repouso": repouso,
                "playactor_exit": codigo, "metodo": "playactor",
                "remoteplay": detalhe_rp,
                **(depois or consola),
                **({} if repouso else
                   {"erro": "standby enviado mas a PS5 nao confirmou "
                            "repouso (620)",
                    "saida_playactor": saida[-500:]})}


# --- Botoes Remote Play em fundo, sem tomar o ecra (2026-12-29) -------
# Carlos: usar Windows-MCP/PowerShell punha o ecra azul "AI a utilizar"
# e bloqueava rato/teclado. Os botoes passam a correr DENTRO do Jarvis
# Casa (processo escondido ja a correr no PC), lancando o wrapper
# playdirector com pythonw + CREATE_NO_WINDOW: sem janela, sem overlay,
# sem Windows-MCP visual. A rota e /ps5/botao?nome=RIGHT[,LEFT...]
# (nomes PT ou EN). Credenciais ficam no PC e nunca sao devolvidas.
BOTOES_REMOTE = {
    "ps": "PS", "home": "PS", "inicio": "PS", "botaops": "PS",
    "cruz": "CROSS", "confirmar": "CROSS", "cross": "CROSS", "x": "CROSS",
    "circulo": "CIRCLE", "bola": "CIRCLE", "voltar": "CIRCLE",
    "circle": "CIRCLE", "o": "CIRCLE",
    "quadrado": "SQUARE", "square": "SQUARE",
    "triangulo": "TRIANGLE", "triangle": "TRIANGLE",
    "cima": "UP", "up": "UP", "baixo": "DOWN", "down": "DOWN",
    "esquerda": "LEFT", "left": "LEFT",
    "direita": "RIGHT", "right": "RIGHT",
    "opcoes": "OPTIONS", "options": "OPTIONS",
    "criar": "SHARE", "partilhar": "SHARE", "share": "SHARE",
    "touchpad": "TOUCHPAD",
    "l1": "L1", "l2": "L2", "l3": "L3",
    "r1": "R1", "r2": "R2", "r3": "R3",
}
_RE_TITLE_ID = re.compile(r"^[A-Za-z]{4}\d{5}(_\d{2})?$")
_FICHEIRO_JOGOS = os.path.join(BASE, "ps5_jogos.json")
_FICHEIRO_TRANSICOES = os.path.join(BASE, "ps5_transicoes.json")
_FICHEIRO_ESTADO_LOCAL = os.path.join(BASE, "ps5_estado_local.json")
_ultimo_estado = {"estado": None, "desde": None, "desde_epoch": None,
                  "origem": None}
_estado_local_carregado = False
_vigia_iniciada = False
_temporizador_lock = threading.Lock()
_temporizador = {"ativo": False, "minutos": None, "termina_epoch": None,
                 "termina_em": None, "ultimo_resultado": None}
_temporizador_cancelar = None
_lock_remote = threading.Lock()


def _normalizar_nome(nome):
    import unicodedata
    t = unicodedata.normalize("NFKD", str(nome or "").lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", t).strip()


def _dir_remoteplay():
    """Pasta do wrapper playdirector no PC (config ou Downloads)."""
    cfg = _config().get("remoteplay_dir")
    candidatos = []
    if cfg:
        candidatos.append(os.path.expandvars(os.path.expanduser(str(cfg))))
    candidatos.append(os.path.join(os.path.expanduser("~"), "Downloads",
                                   "jarvis-ps5-remoteplay"))
    for d in candidatos:
        if os.path.isfile(os.path.join(d, "ps5_remote.py")):
            return d
    return candidatos[-1]


def _daemon_pedido(payload, timeout=40):
    """Pedido JSON ao daemon Remote Play (127.0.0.1:8768).

    None = daemon nao esta a correr (nada foi enviado a PS5).
    Timeout apos enviar levanta TimeoutError: nao repetir as cegas.
    """
    import socket as _socket
    try:
        lig = _socket.create_connection(("127.0.0.1", 8768), timeout=2)
    except OSError:
        return None
    with lig:
        lig.settimeout(timeout)
        lig.sendall((json.dumps(payload) + chr(10)).encode())
        dados = b""
        while not dados.endswith(bytes([10])):
            parte = lig.recv(262144)
            if not parte:
                break
            dados += parte
    if not dados.strip():
        return None
    return json.loads(dados.decode())


def _garantir_daemon(pasta, exe, script):
    """Daemon pythonw persistente, sem janela/overlay/Windows-MCP."""
    resp = _daemon_pedido({"acao": "estado"}, timeout=3)
    if resp and resp.get("daemon"):
        return True
    log = open(os.path.join(pasta, "remoteplay.log"), "ab")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        flags |= 0x00000008  # DETACHED_PROCESS: sobrevive ao agente
    subprocess.Popen([exe, script, "servidor"], cwd=pasta,
                     stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                     creationflags=flags, close_fds=True)
    fim = time.time() + 10
    while time.time() < fim:
        resp = _daemon_pedido({"acao": "estado"}, timeout=3)
        if resp and resp.get("daemon"):
            return True
        time.sleep(0.4)
    return False


def _remote_pasta_exe():
    pasta = _dir_remoteplay()
    script = os.path.join(pasta, "ps5_remote.py")
    cred = os.path.join(pasta, "credenciais.json")
    pythonw = os.path.join(pasta, ".venv2", "Scripts", "pythonw.exe")
    python = os.path.join(pasta, ".venv2", "Scripts", "python.exe")
    exe = pythonw if os.path.isfile(pythonw) else python
    if not os.path.isfile(script) or not os.path.isfile(exe):
        return pasta, exe, script, {"ok": False, "suportado": True,
                "erro": "wrapper Remote Play nao encontrado no PC "
                        f"({pasta}); nada enviado"}
    if not os.path.isfile(cred):
        return pasta, exe, script, {"ok": False, "suportado": True,
                "erro": "PS5 ainda nao emparelhada (sem credenciais "
                        "no PC); nada enviado"}
    return pasta, exe, script, None


def botao(nome):
    """Botao(oes) PS5 via daemon Remote Play persistente, em fundo.

    Sessao viva 90s apos o ultimo uso: botoes seguintes <1s (antes
    ~6-7s por botao, processo+sessao novos). Sem Windows-MCP, sem
    janela, sem ecra azul, sem tomar rato/teclado.
    """
    bruto = str(nome or "").replace(";", ",").replace(" ", ",")
    pedidos = [x for x in bruto.split(",") if x.strip()]
    botoes, invalidos = [], []
    for pedido in pedidos:
        chave = _normalizar_nome(pedido).replace(" ", "")
        if chave in BOTOES_REMOTE:
            botoes.append(BOTOES_REMOTE[chave])
        else:
            invalidos.append(pedido)
    if invalidos or not botoes:
        return {"ok": False, "suportado": False, "invalidos": invalidos,
                "botoes": sorted(set(BOTOES_REMOTE.values())),
                "erro": "botao desconhecido; usa ex. ps, direita, "
                        "esquerda, cima, baixo, cruz, circulo, opcoes"}
    pasta, exe, script, erro = _remote_pasta_exe()
    if erro:
        return {**erro, "botoes": botoes}
    with _lock_remote:  # um pedido Remote Play de cada vez
        inicio = time.time()
        try:
            if _garantir_daemon(pasta, exe, script):
                resp = _daemon_pedido({"acao": "botao",
                                       "botoes": botoes}, timeout=45)
                if resp is not None:
                    return {"suportado": True,
                            "metodo": "remoteplay-persistente-fundo",
                            "sem_windows_mcp": True, "sem_janela": True,
                            "duracao_total_segundos":
                                round(time.time() - inicio, 2), **resp}
        except (TimeoutError, OSError) as e:
            return {"ok": False, "botoes": botoes,
                    "metodo": "remoteplay-persistente-fundo",
                    "erro": f"daemon nao confirmou ({e}); nao repetir "
                            "as cegas (pode ter chegado)"}
        # Fallback: daemon nao arrancou -> sessao unica antiga.
        consola = _escolher(_descobrir_detalhe(sair_cedo=True)[0])
        if not consola or consola["estado"] != "ligada":
            return {"ok": False, "botoes": botoes,
                    "erro": "PS5 nao ligada/encontrada; nada enviado"}
        try:
            proc = subprocess.run(
                [exe, script, "botao"] + botoes, cwd=pasta,
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=55,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            return {"ok": False, "botoes": botoes,
                    "erro": "Remote Play nao respondeu em 55s; "
                            "nao repetir as cegas"}
        saida = (proc.stdout or "").strip()
        try:
            resp = json.loads(saida.splitlines()[-1])
        except (ValueError, IndexError):
            resp = {"ok": False, "erro": (proc.stderr or saida)[-500:]}
        return {"suportado": True, "metodo": "remoteplay-fundo-sem-ecra",
                "sem_windows_mcp": True, "sem_janela": True,
                "duracao_total_segundos": round(time.time() - inicio, 2),
                **consola, **resp}


def frame():
    """Frame atual do ecra PS5 (H.264 360p base64) via daemon.

    Quem chama descodifica 1 frame (ffmpeg) para ver que jogo/app
    esta no ecra. Audio descartado; so rede local.
    """
    pasta, exe, script, erro = _remote_pasta_exe()
    if erro:
        return erro
    with _lock_remote:
        inicio = time.time()
        if not _garantir_daemon(pasta, exe, script):
            return {"ok": False,
                    "erro": "daemon Remote Play nao arrancou no PC"}
        try:
            resp = _daemon_pedido({"acao": "frame"}, timeout=45)
        except (TimeoutError, OSError) as e:
            return {"ok": False, "erro": f"frame nao confirmado ({e})"}
        if resp is None:
            return {"ok": False, "erro": "daemon sem resposta ao frame"}
        return {"metodo": "remoteplay-persistente-fundo",
                "sem_windows_mcp": True, "sem_janela": True,
                "duracao_total_segundos": round(time.time() - inicio, 2),
                **resp}


def remote_estado():
    """Estado do daemon/sessao Remote Play (nao abre sessao)."""
    resp = _daemon_pedido({"acao": "estado"}, timeout=3)
    if resp is None:
        return {"ok": True, "daemon": False, "sessao_ligada": False,
                "nota": "daemon arranca no primeiro botao/frame"}
    return resp


def remote_fechar():
    """Fecha ja a sessao Remote Play (daemon fica, sessao cai)."""
    resp = _daemon_pedido({"acao": "fechar_sessao"}, timeout=15)
    return resp or {"ok": True, "daemon": False, "sessao_ligada": False}


def _ler_jogos():
    try:
        with open(_FICHEIRO_JOGOS, encoding="utf-8") as f:
            dados = json.load(f)
        jogos = dados.get("jogos") if isinstance(dados, dict) else None
        return jogos if isinstance(jogos, dict) else {}
    except (OSError, ValueError):
        return {}


def _gravar_jogos(jogos):
    with open(_FICHEIRO_JOGOS, "w", encoding="utf-8") as f:
        json.dump({"jogos": jogos,
                   "_nota": "nome falado -> title ID (ex.: PPSA01234). "
                            "Registar via /ps5/jogos/registar."},
                  f, ensure_ascii=False, indent=2)


def jogos():
    """Registo local nome -> title ID (vazio ate o Carlos registar)."""
    registo = _ler_jogos()
    return {"ok": True, "jogos": registo, "total": len(registo),
            "ficheiro": os.path.basename(_FICHEIRO_JOGOS),
            "nota": "abrir jogo ainda nao e suportado pelo protocolo "
                    "PS5 (ver /ps5/abrir); o registo fica pronto."}


def registar_jogo(nome, title_id):
    nome_norm = _normalizar_nome(nome)
    tid = str(title_id or "").strip().upper()
    if not nome_norm:
        return {"ok": False, "erro": "falta o nome do jogo."}
    if not _RE_TITLE_ID.match(tid):
        return {"ok": False,
                "erro": "title ID invalido (formato ex.: PPSA01234 "
                        "ou CUSA01234_00). Nao invento title IDs."}
    with _lock:
        registo = _ler_jogos()
        registo[nome_norm] = tid
        try:
            _gravar_jogos(registo)
        except OSError as ex:
            return {"ok": False, "erro": f"nao consegui gravar: {ex}"}
    return {"ok": True, "nome": nome_norm, "title_id": tid,
            "total": len(registo)}


def remover_jogo(nome):
    nome_norm = _normalizar_nome(nome)
    with _lock:
        registo = _ler_jogos()
        if nome_norm not in registo:
            return {"ok": False, "erro": "jogo nao registado.",
                    "jogos": registo}
        del registo[nome_norm]
        try:
            _gravar_jogos(registo)
        except OSError as ex:
            return {"ok": False, "erro": f"nao consegui gravar: {ex}"}
    return {"ok": True, "removido": nome_norm, "total": len(registo)}


def abrir(nome):
    """Abrir jogo/app por nome: resolve o registo, mas nao finge abrir.

    A PS5 nao aceita start-title por Remote Play/second screen (isso
    era PS4). Abrir um jogo exigiria sessao de stream completa e
    navegar os menus as cegas com feedback do comando — nao e seguro
    fazer isso a quem estiver a jogar.
    """
    pedido = str(nome or "").strip()
    if not pedido:
        return {"ok": False, "erro": "falta o nome do jogo/app."}
    registo = _ler_jogos()
    tid = None
    if _RE_TITLE_ID.match(pedido):
        tid = pedido.upper()
    else:
        tid = registo.get(_normalizar_nome(pedido))
    if not tid:
        return {"ok": False, "suportado": False, "pedido": pedido,
                "jogos_registados": sorted(registo.keys()),
                "erro": f"nao conheco '{pedido}': regista primeiro "
                        "nome -> title ID em /ps5/jogos/registar "
                        "(nao invento title IDs)."}
    return {"ok": False, "suportado": False, "pedido": pedido,
            "title_id": tid,
            "erro": "a PS5 nao aceita abrir jogo por title ID via "
                    "Remote Play (o start-title era da PS4). Abrir "
                    "exigiria sessao de stream e navegar menus as "
                    "cegas; nao faco isso sem o Carlos a ver o ecra."}


def _carregar_estado_local():
    global _estado_local_carregado
    if _estado_local_carregado:
        return
    _estado_local_carregado = True
    try:
        with open(_FICHEIRO_ESTADO_LOCAL, encoding="utf-8") as f:
            dados = json.load(f)
        if isinstance(dados, dict) and dados.get("estado"):
            _ultimo_estado.update(
                estado=dados.get("estado"), desde=dados.get("desde"),
                desde_epoch=dados.get("desde_epoch"),
                origem=dados.get("origem") or "ficheiro")
    except (OSError, ValueError):
        pass


def _gravar_estado_local():
    try:
        with open(_FICHEIRO_ESTADO_LOCAL, "w", encoding="utf-8") as f:
            json.dump(_ultimo_estado, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def _ler_transicoes():
    try:
        with open(_FICHEIRO_TRANSICOES, encoding="utf-8") as f:
            historico = json.load(f)
        return historico if isinstance(historico, list) else []
    except (OSError, ValueError):
        return []


def _registar_estado(novo):
    """Regista estado/transicao ligada<->repouso, sem notificar.

    A primeira leitura fica marcada como tal: serve de minimo para
    "ha quanto tempo esta ligada", nao prova quando ligou. Com
    vigia_estado=true as transicoes passam a ser observadas a cada
    minuto e o resumo fica muito mais fiavel.
    """
    if not novo:
        return
    _carregar_estado_local()
    if novo == _ultimo_estado["estado"]:
        return
    anterior = _ultimo_estado["estado"]
    agora_epoch = time.time()
    agora = time.strftime("%Y-%m-%dT%H:%M:%S",
                          time.localtime(agora_epoch))
    origem = "primeira_leitura" if anterior is None else "transicao"
    _ultimo_estado.update(estado=novo, desde=agora,
                          desde_epoch=agora_epoch, origem=origem)
    _gravar_estado_local()
    if anterior is None:
        return
    try:
        historico = _ler_transicoes()
        historico.append({"de": anterior, "para": novo, "quando": agora,
                          "quando_epoch": agora_epoch})
        with open(_FICHEIRO_TRANSICOES, "w", encoding="utf-8") as f:
            json.dump(historico[-500:], f, ensure_ascii=False, indent=2)
    except OSError:
        pass

def _vigia_estado():
    """Polling de descoberta; SO corre se ps5.vigia_estado=true."""
    while True:
        try:
            consola = _escolher(descobrir(timeout=1.2, sair_cedo=True))
            _registar_estado(consola.get("estado") if consola
                             else "nao_encontrada")
        except Exception:
            pass
        time.sleep(60)


def transicoes():
    """Estado/transicoes registadas. Notificacoes: desligadas.

    Para ativar a vigia (registo continuo, ainda sem notificacoes):
    config.json -> "ps5": {"vigia_estado": true} e reiniciar o
    agente. Avisar o Carlos a cada ligacao e decisao dele; por
    omissao nao se notifica nada.
    """
    global _vigia_iniciada
    _carregar_estado_local()
    ativa = bool(_config().get("vigia_estado"))
    if ativa and not _vigia_iniciada:
        _vigia_iniciada = True
        threading.Thread(target=_vigia_estado, daemon=True,
                         name="ps5-vigia").start()
    historico = _ler_transicoes()
    return {"ok": True, "vigia_ativa": ativa,
            "notificacoes": False,
            "ultimo_estado_conhecido": _ultimo_estado["estado"],
            "desde": _ultimo_estado["desde"],
            "desde_epoch": _ultimo_estado["desde_epoch"],
            "origem_desde": _ultimo_estado["origem"],
            "temporizador": _temporizador_estado(),
            "transicoes": historico[-20:],
            "como_ativar": "config.json, seccao ps5: "
                           "\"vigia_estado\": true, reiniciar o "
                           "agente. Regista transicoes; notificacoes "
                           "continuam desligadas ate o Carlos pedir."}


# --- Temporizador de repouso + resumo de uso (2026-12-28) -------------
# Ideia segura roubada ao ecossistema ps5-mqtt/Home Assistant, sem
# instalar terceiros nem stream: agendar repouso e contar tempo
# ligada a partir das transicoes locais. Sem notificacoes.
def _temporizador_estado():
    with _temporizador_lock:
        dados = dict(_temporizador)
    if dados.get("ativo") and dados.get("termina_epoch"):
        dados["restam_segundos"] = max(
            0, int(round(dados["termina_epoch"] - time.time())))
    else:
        dados["restam_segundos"] = None
    return dados


def _temporizador_executar(cancelar, segundos):
    if cancelar.wait(segundos):
        return
    resultado = desligar()
    with _temporizador_lock:
        # So fechar se este ainda for o temporizador corrente.
        if _temporizador_cancelar is cancelar:
            _temporizador.update(
                ativo=False, minutos=None, termina_epoch=None,
                termina_em=None,
                ultimo_resultado={
                    "ok": bool(resultado.get("ok")),
                    "repouso": bool(resultado.get("repouso")
                                    or resultado.get("ja_repouso")),
                    "erro": resultado.get("erro"),
                    "quando": time.strftime("%Y-%m-%dT%H:%M:%S")})


def temporizador(minutos=None, acao=None):
    """Agenda/cancela repouso daqui a N minutos (1..720).

    Sem minutos e sem acao devolve o estado. acao='cancelar' cancela.
    Um novo temporizador substitui o anterior. Nao avisa ninguem ao
    terminar; o resultado fica em ultimo_resultado.
    """
    global _temporizador_cancelar
    acao_norm = _normalizar_nome(acao)
    if acao_norm in ("cancelar", "cancela", "parar", "para"):
        with _temporizador_lock:
            estava = bool(_temporizador.get("ativo"))
            if _temporizador_cancelar is not None:
                _temporizador_cancelar.set()
            _temporizador_cancelar = None
            _temporizador.update(ativo=False, minutos=None,
                                 termina_epoch=None, termina_em=None)
        return {"ok": True, "cancelado": estava,
                "temporizador": _temporizador_estado()}
    if minutos is None or str(minutos).strip() == "":
        return {"ok": True, "temporizador": _temporizador_estado()}
    try:
        minutos_int = int(float(str(minutos).replace(",", ".")))
    except (TypeError, ValueError):
        return {"ok": False, "erro": "minutos invalidos (1 a 720)."}
    if not 1 <= minutos_int <= 720:
        return {"ok": False, "erro": "minutos fora do intervalo 1 a 720."}
    cancelar = threading.Event()
    termina_epoch = time.time() + minutos_int * 60
    with _temporizador_lock:
        if _temporizador_cancelar is not None:
            _temporizador_cancelar.set()
        _temporizador_cancelar = cancelar
        _temporizador.update(
            ativo=True, minutos=minutos_int,
            termina_epoch=termina_epoch,
            termina_em=time.strftime("%Y-%m-%dT%H:%M:%S",
                                     time.localtime(termina_epoch)))
    threading.Thread(target=_temporizador_executar,
                     args=(cancelar, minutos_int * 60), daemon=True,
                     name="ps5-temporizador").start()
    return {"ok": True, "agendado": True,
            "temporizador": _temporizador_estado(),
            "nota": "ao terminar mete a PS5 em repouso; "
                    "sem notificacao. Cancela com acao=cancelar "
                    "ou por voz 'cancela o temporizador da Playstation'."}


def _epoch_transicao(item):
    valor = item.get("quando_epoch")
    if isinstance(valor, (int, float)):
        return float(valor)
    try:
        return time.mktime(time.strptime(item.get("quando") or "",
                                         "%Y-%m-%dT%H:%M:%S"))
    except (TypeError, ValueError, OverflowError):
        return None


def _tempo_ligada_desde(inicio_epoch, agora_epoch):
    """Segundos ligada desde inicio, pelas transicoes registadas.

    Intervalos sem transicao observada nao sao inventados: se a
    primeira leitura ja a apanhou ligada, conta desse instante como
    minimo. Por isso o resumo traz origem/confianca.
    """
    historico = []
    for item in _ler_transicoes():
        quando = _epoch_transicao(item)
        if quando is not None:
            historico.append((quando, item.get("de"), item.get("para")))
    historico.sort()
    intervalos = []
    aberto = None
    # Estado antes da primeira transicao conhecida.
    if historico and historico[0][1] == "ligada":
        aberto = historico[0][0]
    for quando, de, para in historico:
        if para == "ligada" and aberto is None:
            aberto = quando
        elif de == "ligada" and para != "ligada" and aberto is not None:
            intervalos.append((aberto, quando))
            aberto = None
    _carregar_estado_local()
    if _ultimo_estado.get("estado") == "ligada":
        if aberto is None:
            desde = _ultimo_estado.get("desde_epoch")
            aberto = float(desde) if isinstance(desde, (int, float)) \
                else agora_epoch
        intervalos.append((aberto, agora_epoch))
    total = 0.0
    for ini, fim in intervalos:
        ini = max(ini, inicio_epoch)
        fim = min(fim, agora_epoch)
        if fim > ini:
            total += fim - ini
    return int(round(total))


def resumo():
    """Estado atual + tempo ligada (sessao/hoje/semana) + temporizador.

    Tempo de consola ligada, nao tempo de jogo: a PS5 nao anuncia o
    jogo por rede local. Sem vigia ativa, os tempos sao minimos
    observados nas leituras/comandos, nao contabilidade exata.
    """
    atual = estado()
    agora = datetime.datetime.now()
    agora_epoch = agora.timestamp()
    meia_noite = agora.replace(hour=0, minute=0, second=0,
                               microsecond=0)
    segunda = meia_noite - datetime.timedelta(days=agora.weekday())
    _carregar_estado_local()
    ligada = atual.get("estado") == "ligada"
    desde_epoch = _ultimo_estado.get("desde_epoch")
    sessao = None
    if ligada and isinstance(desde_epoch, (int, float)):
        sessao = max(0, int(round(agora_epoch - float(desde_epoch))))
    vigia = bool(_config().get("vigia_estado"))
    return {**atual,
            "resumo": {
                "ligada_desde": (_ultimo_estado.get("desde")
                                 if ligada else None),
                "origem_ligada_desde": (_ultimo_estado.get("origem")
                                        if ligada else None),
                "sessao_segundos": sessao,
                "hoje_segundos": _tempo_ligada_desde(
                    meia_noite.timestamp(), agora_epoch),
                "semana_segundos": _tempo_ligada_desde(
                    segunda.timestamp(), agora_epoch),
                "vigia_ativa": vigia,
                "notificacoes": False,
                "confianca": ("alta (vigia a cada minuto)" if vigia
                              else "minimo observado; ativar "
                                   "ps5.vigia_estado para contagem "
                                   "continua sem notificacoes"),
                "nota": "tempo de consola ligada, nao de jogo; "
                        "a PS5 nao anuncia o jogo por rede local"},
            "temporizador": _temporizador_estado()}
