#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jarvis Casa — agente unico no PC do utilizador (porta 8769).

Junta num so processo: PC (programas/ecra/rato/teclado/voz), TVs Samsung,
robo Dreame, luz WiZ (local) e tomada SONOFF/eWeLink. Token obrigatorio
(token.txt), sem shell arbitrario: so endpoints nomeados.

Rotas:
  /estado                     resumo de todos os subsistemas
  /pc/estado /pc/abrir /pc/listar /pc/volume /pc/desligar /pc/reiniciar
  /pc/cancelar_desligar /pc/ecra /pc/stream /pc/camara /pc/clicar
  /pc/mover /pc/rolar /pc/tecla /pc/escrever /pc/falar
  /pc/chamada_jarvis  abre a app Muse e clica no botao de voz
                      (coordenadas frageis, calibrar no config)
  /tv/estado /tv/descobrir /tv/ligar /tv/desligar /tv/tecla/KEY_...
  /tv/volume?tv=sala&nivel=5   volume absoluto numa so ligacao a TV
  /robo/estado /robo/limpar /robo/limpar_divisao /robo/pausar /robo/parar
  /robo/base /robo/localizar /robo/succao /robo/humidade /robo/divisoes
  /luz/estado /luz/descobrir /luz/ligar /luz/desligar /luz/definir
  /tomada/estado /tomada/ligar /tomada/desligar
  /ps5/estado /ps5/descobrir /ps5/ligar /ps5/desligar
                      acordar / meter a PS5 em repouso
                      (exige user-credential no config; ver LEIAME)
  /ps5/botao?nome=ps  botao PS (go-home ctrl); outros botoes nao dao
  /ps5/jogos /ps5/jogos/registar?nome=&title_id= /ps5/jogos/remover?nome=
  /ps5/abrir?nome=    resolve registo; abrir nao e suportado na PS5
  /ps5/transicoes     ligou/repouso registados (sem notificacoes)
  /golo               pisca luz WC + aquario e repoe estado anterior
                      (?vezes=5&intervalo_ms=450&luz=1&aquario=1)
"""
import json
import os
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
VERSAO = "1.0-jarvis-casa"
PORTA = 8769
INICIO = time.time()

# Subsistemas isolados: se um modulo falhar a importar, os outros vivem.
SUBS = {}
for _nome, _modulo in (("pc", "pc_modulo"), ("tv", "tv_modulo"),
                       ("robo", "robo_modulo"), ("luz", "luz_wiz"),
                       ("tomada", "tomada_ewelink"), ("ps5", "ps5_modulo"),
                       ("golo", "golo_modulo")):
    try:
        SUBS[_nome] = __import__(_modulo)
    except Exception as _ex:  # nunca impedir o arranque
        SUBS[_nome] = None
        print(f"[jarvis] subsistema {_nome} indisponivel: {_ex}")


def ler_token():
    try:
        with open(os.path.join(BASE, "token.txt"), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


TOKEN = ler_token()
_lock_tv = threading.Lock()


def _norm(s):
    s = unicodedata.normalize("NFKD", str(s or "").strip().lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def _seguro(funcao, *args, **kwargs):
    try:
        return funcao(*args, **kwargs)
    except Exception as ex:
        return {"ok": False, "erro": f"{type(ex).__name__}: {ex}"}


def _estado_robo(rapido=False):
    robo = SUBS.get("robo")
    if not robo:
        return {"ok": False, "erro": "modulo robo indisponivel"}
    cfg = robo.ler_config()
    info = {"ok": True, "versao_modulo": robo.VERSAO_ROBO,
            "dependencias_em_falta": robo.deps_estado(),
            "config_preenchida": bool(cfg.get("email") and cfg.get("password")
                                      and "O_TEU" not in str(cfg.get("email"))),
            "ligado_cloud": robo.ROBO.proto is not None,
            "ultimo_erro": robo.ROBO.erro,
            "divisoes_mapa": ([d["nome"] for d in robo.ROBO._cache_divisoes[1]["divisoes"]]
                              if robo.ROBO._cache_divisoes else None)}
    if not rapido and info["config_preenchida"]:
        if robo.ROBO.garantir():
            try:
                info["robo"] = robo.ROBO.propriedades()
                info["modelo"] = (robo.ROBO.info or {}).get("model")
            except Exception as ex:
                info["robo_erro"] = f"{type(ex).__name__}: {ex}"
        else:
            info["robo_erro"] = robo.ROBO.erro
    return info


def estado_geral(rapido=False):
    # Subsistemas independentes sondados em paralelo: antes era em serie
    # e /estado custava a soma de todos (medido 11 s em 2026-12-27).
    tarefas = {}
    pc, tv, luz = SUBS.get("pc"), SUBS.get("tv"), SUBS.get("luz")
    tomada, ps5 = SUBS.get("tomada"), SUBS.get("ps5")
    tarefas["pc"] = (lambda: _seguro(pc.estado_pc)) if pc else \
        (lambda: {"ok": False, "erro": "modulo pc indisponivel"})
    tarefas["tv"] = (lambda: _seguro(tv.estado_todas)) if tv else \
        (lambda: {"ok": False, "erro": "modulo tv indisponivel"})
    tarefas["robo"] = lambda: _seguro(_estado_robo, rapido)
    tarefas["luz"] = (lambda: _seguro(luz.estado)) if luz and not rapido else \
        (lambda: {"ok": bool(luz),
                  "versao_modulo": getattr(luz, "VERSAO_LUZ", None)})
    if tomada:
        tarefas["tomada"] = (lambda: _seguro(tomada.estado)) if not rapido else \
            (lambda: {"ok": True, "configurada": tomada.configurada(),
                      "versao_modulo": tomada.VERSAO_TOMADA})
    else:
        tarefas["tomada"] = lambda: {"ok": False,
                                     "erro": "modulo tomada indisponivel"}
    if ps5:
        # descoberta e broadcast UDP: no modo rapido so o resumo
        tarefas["ps5"] = (lambda: _seguro(ps5.estado)) if not rapido else \
            (lambda: {"ok": True, "configurada": ps5.configurada(),
                      "versao_modulo": ps5.VERSAO_PS5})
    else:
        tarefas["ps5"] = lambda: {"ok": False,
                                  "erro": "modulo ps5 indisponivel"}
    with ThreadPoolExecutor(max_workers=len(tarefas)) as ex:
        futuros = {nome: ex.submit(fn) for nome, fn in tarefas.items()}
        subs = {nome: f.result() for nome, f in futuros.items()}
    return {"ok": True, "agente": "jarvis-casa", "versao": VERSAO,
            "python": sys.version.split()[0],
            "ativo_ha_segundos": int(time.time() - INICIO),
            "subsistemas": subs}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, codigo=200):
        corpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(corpo)))
        self.end_headers()
        self.wfile.write(corpo)

    def _jpeg(self, jpeg, cabecalhos=None):
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(jpeg)))
        for k, v in (cabecalhos or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(jpeg)

    # ---------------- subsistemas ----------------
    def _pc(self, rota, q):
        pc = SUBS.get("pc")
        if not pc:
            return self._json({"ok": False, "erro": "modulo pc indisponivel"}, 503)
        if rota in ("/pc", "/pc/estado"):
            return self._json(pc.estado_pc())
        if rota == "/pc/abrir":
            alvo = unquote(q.get("alvo") or "")
            return self._json(pc.abrir(alvo) if alvo else
                              {"ok": False, "erro": "falta ?alvo="},
                              200 if alvo else 400)
        if rota == "/pc/listar":
            return self._json(pc.listar(q.get("pasta") or "casa"))
        if rota == "/pc/volume":
            return self._json(pc.volume(q.get("acao") or "",
                                        int(q.get("vezes", 1))))
        if rota == "/pc/desligar":
            return self._json(pc.desligar_pc(int(q.get("segundos", 30))))
        if rota == "/pc/reiniciar":
            return self._json(pc.desligar_pc(int(q.get("segundos", 30)),
                                             reiniciar=True))
        if rota == "/pc/cancelar_desligar":
            return self._json(pc.cancelar_desligar())
        if rota == "/pc/ecra":
            largura = max(320, min(int(q.get("largura", 1280)), 2560))
            qualidade = max(20, min(int(q.get("qualidade", 70)), 95))
            jpeg, lr, ar, li, ai = pc.captura_ecra(largura, qualidade)
            return self._jpeg(jpeg, {"X-Ecra-Real": f"{lr}x{ar}",
                                     "X-Ecra-Imagem": f"{li}x{ai}"})
        if rota == "/pc/stream":
            largura = max(320, min(int(q.get("largura", 960)), 1920))
            fps = max(1, min(int(q.get("fps", 5)), 15))
            self.send_response(200)
            self.send_header("Content-Type",
                             "multipart/x-mixed-replace; boundary=fotograma")
            self.end_headers()
            try:
                while True:
                    jpeg, *_ = pc.captura_ecra(largura, 55)
                    self.wfile.write(b"--fotograma\r\nContent-Type: image/jpeg\r\n")
                    self.wfile.write(f"Content-Length: {len(jpeg)}\r\n\r\n".encode())
                    self.wfile.write(jpeg + b"\r\n")
                    time.sleep(1.0 / fps)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        if rota == "/pc/camara":
            jpeg, largura, altura = pc.captura_camara(int(q.get("indice", 0)))
            return self._jpeg(jpeg, {"X-Camara": f"{largura}x{altura}"})
        if rota == "/pc/clicar":
            return self._json(pc.clicar(int(q.get("x", 0)), int(q.get("y", 0)),
                                        q.get("botao") or "esquerdo",
                                        int(q.get("vezes", 1))))
        if rota == "/pc/mover":
            return self._json(pc.mover_rato(int(q.get("x", 0)), int(q.get("y", 0))))
        if rota == "/pc/rolar":
            return self._json(pc.rolar(int(q.get("x", 0)), int(q.get("y", 0)),
                                       int(q.get("passos", -3))))
        if rota == "/pc/tecla":
            combinacao = unquote(q.get("teclas") or "")
            return self._json(pc.premir_teclas(combinacao) if combinacao else
                              {"ok": False, "erro": "falta ?teclas="},
                              200 if combinacao else 400)
        if rota == "/pc/escrever":
            texto = unquote(q.get("texto") or "")
            return self._json(pc.escrever_texto(texto) if texto else
                              {"ok": False, "erro": "falta ?texto="},
                              200 if texto else 400)
        if rota == "/pc/chamada_jarvis":
            return self._json(_seguro(pc.chamada_jarvis))
        if rota == "/pc/olhar_ecra":
            pergunta = unquote(q.get("pergunta") or "")
            enviar = (q.get("enviar") or "1") not in ("0", "nao", "false")
            return self._json(_seguro(lambda: pc.olhar_ecra(pergunta, enviar)))
        if rota == "/pc/olhar_continuo":
            return self._json(_seguro(lambda: pc.olhar_continuo(
                q.get("acao") or "estado",
                int(q.get("intervalo", 8)), int(q.get("minutos", 30)))))
        if rota == "/pc/olhar_continuo/ultima":
            jpeg, estado = pc.olhar_continuo_ultima()
            if not jpeg:
                return self._json({"ok": False,
                                   "erro": "sem captura; liga o olhar "
                                           "continuo primeiro",
                                   **estado}, 404)
            return self._jpeg(jpeg, {
                "X-Olhar-Ativo": str(estado["ativo"]).lower(),
                "X-Olhar-Mudancas": str(estado["mudancas"]),
                "X-Olhar-Ultima-Mudanca": estado["ultima_mudanca"] or ""})
        if rota == "/pc/falar":
            texto = unquote(q.get("texto") or "")
            return self._json(pc.falar(texto) if texto else
                              {"ok": False, "erro": "falta ?texto="},
                              200 if texto else 400)
        return self._json({"ok": False, "erro": "rota pc desconhecida"}, 404)

    def _tv(self, rota, q):
        tv = SUBS.get("tv")
        if not tv:
            return self._json({"ok": False, "erro": "modulo tv indisponivel"}, 503)
        cfg_total = tv.carregar_config()
        cfg = tv.cfg_tv(cfg_total, q.get("tv") or "sala")
        # Leituras sem lock: um volume/ligar demorado nao bloqueia o estado
        if rota in ("/tv", "/tv/estado"):
            if q.get("tv"):
                return self._json(tv.estado_tv(cfg))
            return self._json(tv.estado_todas())
        if rota == "/tv/descobrir":
            return self._json(tv.descobrir())
        with _lock_tv:
            if rota == "/tv/ligar":
                return self._json(tv.ligar_tv(cfg, cfg_total))
            if rota == "/tv/desligar":
                return self._json(tv.desligar_tv(cfg, cfg_total))
            if rota.startswith("/tv/tecla/"):
                tecla = rota.split("/", 3)[3].upper()
                if not tecla.startswith("KEY_"):
                    tecla = "KEY_" + tecla
                return self._json(tv.enviar_tecla(cfg, tecla, cfg_total))
            if rota == "/tv/volume":
                try:
                    nivel = int(q.get("nivel"))
                except (TypeError, ValueError):
                    return self._json(
                        {"ok": False,
                         "erro": "usa ?tv=sala|quarto&nivel=0-50"}, 400)
                if not 0 <= nivel <= 50:
                    return self._json(
                        {"ok": False, "erro": "nivel fora do limite 0-50"},
                        400)
                try:
                    intervalo = float(q.get("intervalo_ms", 300)) / 1000
                except (TypeError, ValueError):
                    intervalo = 0.3
                return self._json(tv.definir_volume(
                    cfg, nivel, cfg_total, intervalo=intervalo))
        return self._json({"ok": False, "erro": "rota tv desconhecida"}, 404)

    def _robo(self, rota, q):
        robo = SUBS.get("robo")
        if not robo:
            return self._json({"ok": False, "erro": "modulo robo indisponivel"}, 503)
        ROBO = robo.ROBO
        if rota in ("/robo", "/robo/estado"):
            return self._json(_estado_robo(rapido=q.get("rapido") == "1"))
        if rota in ("/robo/divisoes", "/robo/mapa"):
            if q.get("config") == "1":
                cfg = robo.divisoes_config()
                return self._json({"ok": bool(cfg), "fonte": "config",
                                   "divisoes": cfg})
            reais = ROBO.divisoes_reais(forcar=q.get("atualizar") == "1")
            if reais.get("ok"):
                return self._json({"ok": True, "fonte": "mapa",
                                   "via": reais.get("fonte"),
                                   "modelo": reais.get("modelo"),
                                   "divisoes": {d["nome"]: d["id"]
                                                for d in reais["divisoes"]},
                                   "detalhe": reais["divisoes"],
                                   "diagnostico": reais.get("diagnostico")})
            cfg = robo.divisoes_config()
            return self._json({"ok": bool(cfg),
                               "fonte": "config" if cfg else None,
                               "divisoes": cfg, "erro_mapa": reais.get("erro"),
                               "diagnostico": reais.get("diagnostico")})
        if not ROBO.garantir():
            return self._json({"ok": False, "erro": ROBO.erro}, 503)
        try:
            simples = {"/robo/limpar": "limpar", "/robo/pausar": "pausar",
                       "/robo/parar": "parar", "/robo/base": "base",
                       "/robo/localizar": "localizar"}
            if rota in simples:
                res = ROBO.acao(simples[rota])
                return self._json({"ok": robo.resultado_ok(res),
                                   "acao": simples[rota], "resposta": res})
            if rota == "/robo/limpar_divisao":
                reais = ROBO.divisoes_reais()
                if reais.get("ok"):
                    mapa_nomes = {_norm(d["nome"]): d["id"]
                                  for d in reais["divisoes"]}
                    fonte = "mapa"
                else:
                    mapa_nomes = {_norm(k): v
                                  for k, v in robo.divisoes_config().items()}
                    fonte = "config"
                pedidos = [p.strip() for p in str(q.get("nome") or "").split(",")
                           if p.strip()]
                if q.get("id"):
                    pedidos += [p.strip() for p in str(q["id"]).split(",")
                                if p.strip()]
                if not pedidos:
                    return self._json({"ok": False,
                                       "erro": "usa ?nome=<divisao> ou ?id=<segmento>",
                                       "conhecidas": sorted(mapa_nomes),
                                       "fonte": fonte}, 400)
                segmentos, nomes = [], []
                for pedido in pedidos:
                    seg = mapa_nomes.get(_norm(pedido))
                    if seg is None and pedido.isdigit():
                        seg = int(pedido)
                    if seg is None:
                        return self._json({"ok": False,
                                           "erro": f"divisao '{pedido}' nao encontrada",
                                           "conhecidas": sorted(mapa_nomes),
                                           "fonte": fonte}, 400)
                    segmentos.append(int(seg))
                    nomes.append(pedido)
                vezes = max(1, min(3, int(q.get("vezes", 1))))
                succao = int(q.get("succao", 1))
                agua = int(q.get("agua", 2))
                dados = {"selects": [[seg, vezes, succao, agua, 1]
                                     for seg in segmentos]}
                params = [{"piid": robo.PROP["status"][1], "value": 18},
                          {"piid": 10,
                           "value": json.dumps(dados, separators=(",", ":"))}]
                res = ROBO.acao("custom", params)
                return self._json({"ok": robo.resultado_ok(res),
                                   "divisoes": nomes, "segmentos": segmentos,
                                   "fonte": fonte, "resposta": res})
            if rota in ("/robo/succao", "/robo/sucao"):
                nivel = _norm(q.get("nivel"))
                valor = robo.SUCCAO.get(nivel)
                if valor is None and nivel.isdigit() and 0 <= int(nivel) <= 3:
                    valor = int(nivel)
                if valor is None:
                    return self._json({"ok": False, "erro":
                                       "nivel: silencioso|normal|forte|turbo ou 0-3"}, 400)
                res = ROBO.definir("succao", valor)
                return self._json({"ok": robo.resultado_ok(res),
                                   "succao": valor, "resposta": res})
            if rota == "/robo/humidade":
                nivel = _norm(q.get("nivel"))
                valor = robo.HUMIDADE.get(nivel)
                if valor is None and nivel.isdigit() and 1 <= int(nivel) <= 32:
                    valor = int(nivel)
                if valor is None:
                    return self._json({"ok": False, "erro":
                                       "nivel: baixa|media|alta ou 1-32"}, 400)
                mapa = {1: 8, 2: 16, 3: 24}
                res = ROBO.definir("humidade_mopa", mapa.get(valor, valor))
                return self._json({"ok": robo.resultado_ok(res),
                                   "humidade": valor, "resposta": res})
        except Exception as ex:
            ROBO.proto = None
            return self._json({"ok": False,
                               "erro": f"{type(ex).__name__}: {ex}"}, 502)
        return self._json({"ok": False, "erro": "rota robo desconhecida"}, 404)

    def _luz(self, rota, q):
        luz = SUBS.get("luz")
        if not luz:
            return self._json({"ok": False, "erro": "modulo luz indisponivel"}, 503)
        if rota in ("/luz", "/luz/estado"):
            return self._json(luz.estado())
        if rota == "/luz/descobrir":
            encontradas = luz.descobrir()
            return self._json({"ok": bool(encontradas),
                               "lampadas": encontradas})
        if rota == "/luz/ligar":
            return self._json(luz.definir({"state": True}))
        if rota == "/luz/desligar":
            return self._json(luz.definir({"state": False}))
        if rota == "/luz/definir":
            params = {}
            if q.get("ligada") is not None:
                params["state"] = q["ligada"] in ("1", "true", "sim", "on")
            if q.get("brilho"):
                params["state"] = True
                params["dimming"] = max(10, min(int(q["brilho"]), 100))
            if q.get("cor"):
                partes = [int(p) for p in q["cor"].split(",")]
                if len(partes) != 3:
                    return self._json({"ok": False,
                                       "erro": "cor: r,g,b (0-255)"}, 400)
                params["state"] = True
                params["r"], params["g"], params["b"] = \
                    [max(0, min(p, 255)) for p in partes]
            if q.get("temperatura"):
                params["state"] = True
                params["temp"] = max(2200, min(int(q["temperatura"]), 6500))
            if q.get("cena"):
                params["state"] = True
                params["sceneId"] = int(q["cena"])
            if not params:
                return self._json({"ok": False, "erro":
                                   "usa ?ligada=1|0 ?brilho=10-100 ?cor=r,g,b "
                                   "?temperatura=2200-6500 ?cena=N"}, 400)
            return self._json(luz.definir(params))
        return self._json({"ok": False, "erro": "rota luz desconhecida"}, 404)

    def _tomada(self, rota, q):
        tomada = SUBS.get("tomada")
        if not tomada:
            return self._json({"ok": False,
                               "erro": "modulo tomada indisponivel"}, 503)
        if rota in ("/tomada", "/tomada/estado"):
            return self._json(tomada.estado())
        if rota == "/tomada/ligar":
            return self._json(tomada.definir(True))
        if rota == "/tomada/desligar":
            return self._json(tomada.definir(False))
        return self._json({"ok": False, "erro": "rota tomada desconhecida"}, 404)

    def _ps5(self, rota, q):
        ps5 = SUBS.get("ps5")
        if not ps5:
            return self._json({"ok": False,
                               "erro": "modulo ps5 indisponivel"}, 503)
        if rota in ("/ps5", "/ps5/estado"):
            return self._json(_seguro(ps5.estado))
        if rota == "/ps5/descobrir":
            encontradas = _seguro(ps5.descobrir)
            if isinstance(encontradas, dict):  # erro do _seguro
                return self._json(encontradas)
            return self._json({"ok": bool(encontradas),
                               "consolas": encontradas})
        if rota == "/ps5/ligar":
            return self._json(_seguro(ps5.ligar))
        if rota == "/ps5/desligar":
            return self._json(_seguro(ps5.desligar))
        if rota == "/ps5/botao":
            return self._json(_seguro(lambda: ps5.botao(q.get("nome"))))
        if rota == "/ps5/jogos":
            return self._json(_seguro(ps5.jogos))
        if rota == "/ps5/jogos/registar":
            return self._json(_seguro(lambda: ps5.registar_jogo(
                q.get("nome"), q.get("title_id"))))
        if rota == "/ps5/jogos/remover":
            return self._json(_seguro(
                lambda: ps5.remover_jogo(q.get("nome"))))
        if rota == "/ps5/abrir":
            return self._json(_seguro(lambda: ps5.abrir(q.get("nome"))))
        if rota == "/ps5/transicoes":
            return self._json(_seguro(ps5.transicoes))
        return self._json({"ok": False, "erro": "rota ps5 desconhecida"}, 404)

    def _golo(self, rota, q):
        golo = SUBS.get("golo")
        if not golo:
            return self._json({"ok": False, "erro": "modulo golo indisponivel"}, 503)
        def _bool(nome, omissao=True):
            v = q.get(nome)
            return omissao if v is None else v not in ("0", "nao", "false")
        try:
            vezes = int(q.get("vezes", 5))
            intervalo = float(q.get("intervalo_ms", 450)) / 1000
        except (TypeError, ValueError):
            return self._json({"ok": False, "erro": "vezes/intervalo_ms invalidos"}, 400)
        return self._json(_seguro(lambda: golo.efeito(
            luz=SUBS.get("luz"), tomada=SUBS.get("tomada"), vezes=vezes,
            intervalo=intervalo, usar_luz=_bool("luz"),
            usar_aquario=_bool("aquario"))))

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        rota = _norm(unquote(u.path)).rstrip("/") or "/"
        token = q.get("token") or self.headers.get("X-Token")
        if not TOKEN or token != TOKEN:
            return self._json({"ok": False, "erro": "token invalido"}, 401)
        try:
            if rota in ("/", "/estado"):
                return self._json(estado_geral(rapido=q.get("rapido") == "1"))
            if rota == "/pc" or rota.startswith("/pc/"):
                return self._pc(rota, q)
            if rota == "/tv" or rota.startswith("/tv/"):
                return self._tv(rota, q)
            if rota == "/robo" or rota.startswith("/robo/"):
                return self._robo(rota, q)
            if rota == "/luz" or rota.startswith("/luz/"):
                return self._luz(rota, q)
            if rota == "/tomada" or rota.startswith("/tomada/"):
                return self._tomada(rota, q)
            if rota == "/ps5" or rota.startswith("/ps5/"):
                return self._ps5(rota, q)
            if rota == "/golo":
                return self._golo(rota, q)
            return self._json({"ok": False, "erro": "rota desconhecida",
                               "rotas": ["/estado", "/pc/...", "/tv/...",
                                         "/robo/...", "/luz/...",
                                         "/tomada/...", "/ps5/..."]}, 404)
        except Exception as ex:
            return self._json({"ok": False,
                               "erro": f"{type(ex).__name__}: {ex}"}, 500)


if __name__ == "__main__":
    print(f"Jarvis Casa {VERSAO} na porta {PORTA} "
          f"(token {'ok' if TOKEN else 'EM FALTA'}; subsistemas: "
          + ", ".join(n for n, m in SUBS.items() if m) + ")")
    ThreadingHTTPServer(("0.0.0.0", PORTA), Handler).serve_forever()
