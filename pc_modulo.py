#!/usr/bin/env python3
# Modulo PC do Jarvis Casa (reutilizado do pc_agente v2.7): abrir programas/ficheiros, listar pastas,
# volume. A Muse alcanca-o pela rede privada Tailscale, com token.
# Sem endpoint de comandos arbitrarios: so as acoes abaixo.
import json
import os
import platform
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

# Nunca abrir janela de consola (DOS) a piscar nos subprocessos.
SEM_JANELA = getattr(subprocess, "CREATE_NO_WINDOW", 0)

INICIO = time.time()
VERSAO_PC = "3.2-monitor-hibernar (modulo pc)"
CAPACIDADES = ["abrir", "listar", "volume", "desligar_pc", "reiniciar_pc",
               "monitor_hibernar",
               "ecra", "clicar", "mover", "rolar", "tecla", "escrever",
               "camara", "falar", "chamada_jarvis", "olhar_ecra",
               "olhar_continuo", "pausa_input_fisico"]

# Programas conhecidos: nome amigavel -> executavel/comando
PROGRAMAS = {
    "bloco de notas": "notepad.exe",
    "notepad": "notepad.exe",
    "calculadora": "calc.exe",
    "explorador": "explorer.exe",
    "ficheiros": "explorer.exe",
    "chrome": "chrome.exe",
    "edge": "msedge.exe",
    "steam": "steam.exe",
    "spotify": "spotify.exe",
    "discord": "discord.exe",
    "vscode": "code.cmd",
    "code": "code.cmd",
    "paint": "mspaint.exe",
    "word": "winword.exe",
    "excel": "excel.exe",
    "powershell": "powershell.exe",
    "terminal": "wt.exe",
    "definicoes": "ms-settings:",
    "configuracoes": "ms-settings:",
    "muse": "Muse.exe",
    "jarvis": "Muse.exe",
}

PASTAS = {
    "casa": os.path.expanduser("~"),
    "ambiente de trabalho": os.path.join(os.path.expanduser("~"), "Desktop"),
    "desktop": os.path.join(os.path.expanduser("~"), "Desktop"),
    "documentos": os.path.join(os.path.expanduser("~"), "Documents"),
    "transferencias": os.path.join(os.path.expanduser("~"), "Downloads"),
    "downloads": os.path.join(os.path.expanduser("~"), "Downloads"),
    "imagens": os.path.join(os.path.expanduser("~"), "Pictures"),
    "musica": os.path.join(os.path.expanduser("~"), "Music"),
    "videos": os.path.join(os.path.expanduser("~"), "Videos"),
}


# Caminhos habituais quando o executavel nao esta no PATH
CAMINHOS = {
    "steam.exe": [r"C:\Program Files (x86)\Steam\steam.exe",
                  r"C:\Program Files\Steam\steam.exe"],
    "chrome.exe": [r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                   r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"],
    "spotify.exe": [os.path.expandvars(r"%APPDATA%\Spotify\Spotify.exe")],
    "code.cmd": [os.path.expandvars(
        r"%LOCALAPPDATA%\Programs\Microsoft VS Code\Code.exe")],
    "discord.exe": [os.path.expandvars(r"%LOCALAPPDATA%\Discord\Update.exe")],
    "Muse.exe": [os.path.expandvars(r"%LOCALAPPDATA%\Programs\Muse\Muse.exe"),
                 os.path.expandvars(r"%LOCALAPPDATA%\Muse\Muse.exe"),
                 r"C:\Program Files\Muse\Muse.exe",
                 r"C:\Program Files (x86)\Muse\Muse.exe"],
}

# Jogos Steam: nome -> appid (abre via steam://run/<appid>)
JOGOS_STEAM = {
    "dota 2": 570, "dota": 570,
    "counter-strike 2": 730, "cs2": 730, "csgo": 730,
    "apex legends": 1172470, "apex": 1172470,
    "pubg": 578080,
    "gta v": 271590, "gta 5": 271590,
    "red dead redemption 2": 1174180, "rdr2": 1174180,
    "forza horizon 5": 1551360,
    "beamng": 284160, "beamng.drive": 284160,
    "euro truck simulator 2": 227300, "ets2": 227300,
    "hogwarts legacy": 990080,
    "the isle": 376210,
    "icarus": 1149460,
}


# --- Procura da app Muse (o "abre o Jarvis") -------------------------------
# O instalador pode por a app em sitios variados (incl. Microsoft Store).
# Ordem: cache -> caminhos habituais -> atalhos .lnk -> procura recursiva
# limitada -> AppsFolder (MSIX). O caminho encontrado fica em cache local.
_CACHE_MUSE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "muse_caminho.txt")


def _resolver_lnk(caminho_lnk):
    """Destino de um .lnk: win32com se existir, senao PowerShell fixo."""
    try:
        import win32com.client  # type: ignore
        shell = win32com.client.Dispatch("WScript.Shell")
        destino = shell.CreateShortcut(caminho_lnk).TargetPath
        return destino or None
    except Exception:
        pass
    try:
        # Script fixo; o caminho vai por variavel de ambiente, sem injecao.
        env = dict(os.environ, JARVIS_LNK=caminho_lnk)
        saida = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "(New-Object -ComObject WScript.Shell).CreateShortcut("
             "$env:JARVIS_LNK).TargetPath"],
            capture_output=True, text=True, timeout=15, env=env,
            creationflags=SEM_JANELA)
        destino = (saida.stdout or "").strip()
        return destino or None
    except Exception:
        return None


def _pastas_atalhos():
    return [
        os.path.join(os.path.expanduser("~"), "Desktop"),
        os.path.join(os.path.expanduser("~"), "OneDrive", "Desktop"),
        os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs"),
        os.path.expandvars(r"%ProgramData%\Microsoft\Windows\Start Menu\Programs"),
        os.path.expandvars(
            r"%APPDATA%\Microsoft\Internet Explorer\Quick Launch"
            r"\User Pinned\TaskBar"),
        os.path.expandvars(r"%PUBLIC%\Desktop"),
    ]


def _procurar_muse():
    """Devolve (comando_para_abrir, via, onde_procurou)."""
    onde = []
    # 1) cache
    try:
        with open(_CACHE_MUSE, encoding="utf-8") as f:
            guardado = f.read().strip()
        if guardado and (os.path.exists(guardado)
                         or guardado.startswith("shell:")):
            return guardado, "cache", onde
    except OSError:
        pass
    # 2) caminhos habituais
    onde.append("caminhos habituais")
    for caminho in CAMINHOS.get("Muse.exe", []):
        if os.path.exists(caminho):
            return caminho, "caminho habitual", onde
    # 3) atalhos .lnk com "muse" no nome
    onde.append("atalhos (Desktop/Menu Iniciar/barra de tarefas)")
    for base in _pastas_atalhos():
        if not os.path.isdir(base):
            continue
        for raiz, _dirs, ficheiros in os.walk(base):
            for nome in ficheiros:
                if nome.lower().endswith(".lnk") and "muse" in nome.lower():
                    lnk = os.path.join(raiz, nome)
                    destino = _resolver_lnk(lnk)
                    if destino and os.path.exists(destino):
                        return destino, f"atalho {nome}", onde
                    # Mesmo sem resolver, abrir o .lnk funciona.
                    return lnk, f"atalho {nome}", onde
    # 4) procura recursiva limitada de Muse.exe
    onde.append("procura em AppData/Program Files (profundidade 4)")
    bases = [os.path.expandvars(r"%LOCALAPPDATA%"),
             os.path.expandvars(r"%APPDATA%"),
             r"C:\Program Files", r"C:\Program Files (x86)"]
    for base in bases:
        if not os.path.isdir(base):
            continue
        for raiz, dirs, ficheiros in os.walk(base):
            profundidade = raiz[len(base):].count(os.sep)
            if profundidade >= 4:
                dirs[:] = []
            # Evitar pastas enormes/irrelevantes
            dirs[:] = [d for d in dirs if d.lower() not in
                       ("temp", "cache", "caches", "node_modules")]
            for nome in ficheiros:
                if nome.lower() == "muse.exe":
                    return os.path.join(raiz, nome), "procura recursiva", onde
    # 5) Microsoft Store / MSIX via Get-StartApps
    onde.append("Microsoft Store (Get-StartApps)")
    try:
        saida = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
             "Get-StartApps | Where-Object { $_.Name -match 'Muse' -or "
             "$_.AppID -match 'Muse' } | Select-Object -First 1 "
             "-ExpandProperty AppID"],
            capture_output=True, text=True, timeout=20,
            creationflags=SEM_JANELA)
        appid = (saida.stdout or "").strip()
        if appid:
            return f"shell:AppsFolder\\{appid}", "Microsoft Store", onde
    except Exception:
        pass
    return None, None, onde


def _abrir_muse(alvo):
    comando, via, onde = _procurar_muse()
    if not comando:
        return {"ok": False,
                "erro": "Nao encontrei a app Muse. Procurei em: "
                        + "; ".join(onde) + "."}
    try:
        with open(_CACHE_MUSE, "w", encoding="utf-8") as f:
            f.write(comando)
    except OSError:
        pass
    if comando.startswith("shell:") or comando.lower().endswith(".lnk"):
        os.startfile(comando)
    else:
        subprocess.Popen([comando], shell=False, creationflags=SEM_JANELA)
    return {"ok": True, "abriu": alvo, "via": via, "caminho": comando}


def abrir(alvo):
    """Abre e verifica pos-acao (roubado a Opensky, 2026-12-28):
    espera ate 4s que a janela da frente mude; devolve verificado
    True/False para nao declarar sucesso as cegas."""
    try:
        antes = _titulo_janela_frente()
    except Exception:
        antes = None
    res = _abrir_sem_verificar(alvo)
    if not res.get("ok") or antes is None:
        return res
    limite = time.time() + 4.0
    while time.time() < limite:
        time.sleep(0.4)
        try:
            agora = _titulo_janela_frente()
        except Exception:
            break
        if agora and agora != antes:
            res["verificado"] = True
            res["janela_frente"] = agora
            return res
    res["verificado"] = False
    return res


def _abrir_sem_verificar(alvo):
    alvo = alvo.strip()
    chave = alvo.lower()
    if chave in JOGOS_STEAM:
        os.startfile(f"steam://run/{JOGOS_STEAM[chave]}")
        return {"ok": True, "abriu": alvo, "via": "Steam"}
    if chave in PROGRAMAS:
        destino = PROGRAMAS[chave]
        if destino.endswith(":"):
            os.startfile(destino)
            return {"ok": True, "abriu": alvo}
        if destino == "Muse.exe":
            return _abrir_muse(alvo)
        for caminho in CAMINHOS.get(destino, []):
            if os.path.exists(caminho):
                args = [caminho]
                if destino == "discord.exe":
                    args += ["--processStart", "Discord.exe"]
                subprocess.Popen(args, shell=False, creationflags=SEM_JANELA)
                return {"ok": True, "abriu": alvo}
        try:
            subprocess.Popen([destino], shell=False,
                             creationflags=SEM_JANELA)
        except OSError:
            return {"ok": False,
                    "erro": f"Nao encontrei o executavel de '{alvo}' "
                            f"({destino}) nos caminhos habituais nem no PATH."}
        return {"ok": True, "abriu": alvo}
    if chave in PASTAS:
        os.startfile(PASTAS[chave])
        return {"ok": True, "abriu": PASTAS[chave]}
    if alvo.startswith(("https://", "http://", "steam://")):
        os.startfile(alvo)
        return {"ok": True, "abriu": alvo}
    caminho = os.path.expandvars(os.path.expanduser(alvo))
    if os.path.exists(caminho):
        os.startfile(caminho)
        return {"ok": True, "abriu": caminho}
    # Ultimo recurso: procurar na pasta do utilizador por nome exato
    for pasta in PASTAS.values():
        candidato = os.path.join(pasta, alvo)
        if os.path.exists(candidato):
            os.startfile(candidato)
            return {"ok": True, "abriu": candidato}
    return {"ok": False, "erro": f"Nao encontrei '{alvo}'. Programas conhecidos: "
            + ", ".join(sorted(set(PROGRAMAS)))}


def listar(pasta):
    chave = (pasta or "casa").strip().lower()
    caminho = PASTAS.get(chave) or os.path.expandvars(os.path.expanduser(pasta))
    if not os.path.isdir(caminho):
        return {"ok": False, "erro": f"Pasta nao encontrada: {pasta}"}
    itens = []
    for nome in sorted(os.listdir(caminho))[:200]:
        completo = os.path.join(caminho, nome)
        itens.append({"nome": nome, "pasta": os.path.isdir(completo)})
    return {"ok": True, "pasta": caminho, "itens": itens}


def volume(acao, vezes=1):
    # Teclas multimédia do Windows via user32, sem instalar nada.
    import ctypes
    codigos = {"subir": 0xAF, "descer": 0xAE, "mudo": 0xAD}
    codigo = codigos.get(acao)
    if not codigo:
        return {"ok": False, "erro": "acao: subir, descer ou mudo"}
    for _ in range(max(1, min(vezes, 50))):
        ctypes.windll.user32.keybd_event(codigo, 0, 0, 0)
        ctypes.windll.user32.keybd_event(codigo, 0, 2, 0)
        time.sleep(0.05)
    return {"ok": True, "volume": acao, "vezes": vezes}


# --- Ecra e rato/teclado (v2) ---
# Captura com Pillow (pip install pillow). Rato/teclado via user32 (ctypes),
# sem instalar mais nada. Coordenadas em pixeis reais do ecra principal.

def tamanho_ecra():
    import ctypes
    u = ctypes.windll.user32
    return u.GetSystemMetrics(0), u.GetSystemMetrics(1)


def captura_ecra(largura_max=1280, qualidade=70):
    """Devolve (bytes_jpeg, largura_real, altura_real, largura_img, altura_img)."""
    try:
        from PIL import ImageGrab
    except ImportError:
        raise RuntimeError("Falta o Pillow no PC: corre 'pip install pillow' "
                           "num terminal e reinicia o agente.")
    import io
    imagem = ImageGrab.grab(all_screens=False).convert("RGB")
    largura_real, altura_real = imagem.size
    if largura_real > largura_max:
        nova_altura = int(altura_real * largura_max / largura_real)
        imagem = imagem.resize((largura_max, nova_altura))
    buffer = io.BytesIO()
    imagem.save(buffer, format="JPEG", quality=qualidade)
    return (buffer.getvalue(), largura_real, altura_real,
            imagem.size[0], imagem.size[1])


# Pausa por input fisico (ideia roubada ao DeskDive, adaptada
# 2026-12-29; takeover de cursor ja vinha de 2026-12-28 mas nunca era
# ativado e ignorava o teclado). Regra: se o Carlos mexer no rato ou
# teclado DURANTE uma automacao (ou nos 3 s seguintes, entre passos de
# uma sequencia feita por varias chamadas), a automacao para e fica em
# pausa 5 s: sequencias abortam a meio e passos seguintes sao recusados
# com erro "pausa_input_fisico" (forcar=1 passa por cima, a pedido
# explicito). Input fisico fora de automacao nunca bloqueia nada: o
# primeiro comando a seguir a ele executa na mesma. Nunca bloqueia o
# Carlos: os hooks so observam (CallNextHookEx sempre), nao consomem
# eventos, e falham abertos (sem hook, resta o desvio do cursor).
# Detecao: hooks WH_MOUSE_LL/WH_KEYBOARD_LL distinguem input fisico de
# input injetado por nos (flags LLMHF_INJECTED/LLKHF_INJECTED), por
# isso os nossos cliques/teclas nunca disparam a pausa.
_JANELA_AUTOMACAO_SEG = 3.0   # apos cada passo, ainda conta como sequencia
_PAUSA_INPUT_SEG = 5.0        # tempo de pausa apos takeover
_TOLERANCIA_RATO_PX = 60      # mover menos que isto nao conta (tremor)
_ULTIMA_POS_AUTO = {"pos": None, "quando": 0.0}
_INPUT = {"em_automacao": 0, "janela_ate": 0.0, "pausa_ate": 0.0,
          "ultimo_fisico": 0.0, "ultimo_tipo": None, "baseline_rato": None,
          "hook_ativo": False, "hook_erro": None, "hook_arrancado": False}
_INPUT_LOCK = threading.RLock()  # _erro_pausa le estado dentro do lock
_HOOK_REFS = []  # callbacks/hooks vivos (evitar GC no Windows)

def posicao_rato():
    import ctypes
    class _P(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    p = _P()
    ctypes.windll.user32.GetCursorPos(ctypes.byref(p))
    return (p.x, p.y)

def _takeover_detetado(tolerancia=_TOLERANCIA_RATO_PX, janela_seg=10.0):
    """Fallback sem hook: cursor longe da ultima posicao automatica."""
    pos, quando = _ULTIMA_POS_AUTO["pos"], _ULTIMA_POS_AUTO["quando"]
    if pos is None or time.time() - quando > janela_seg:
        return False
    try:
        x, y = posicao_rato()
    except Exception:
        return False
    return abs(x - pos[0]) > tolerancia or abs(y - pos[1]) > tolerancia

def _registar_pos_auto(x, y):
    _ULTIMA_POS_AUTO.update(pos=(int(x), int(y)), quando=time.time())
    with _INPUT_LOCK:
        _INPUT["baseline_rato"] = (int(x), int(y))

def registar_input_fisico(tipo, x=None, y=None, agora=None):
    """Regista input fisico; True se pos a automacao em pausa.

    Puro/testavel: `agora` injetavel. So pausa se houver automacao a
    decorrer ou janela de sequencia aberta. Movimento de rato pequeno
    (<= tolerancia face a ultima posicao automatica/baseline) ignora.
    """
    agora = time.time() if agora is None else agora
    with _INPUT_LOCK:
        _INPUT["ultimo_fisico"] = agora
        _INPUT["ultimo_tipo"] = tipo
        if _INPUT["em_automacao"] <= 0 and agora > _INPUT["janela_ate"]:
            return False
        if tipo == "rato_mover" and x is not None and y is not None:
            ref = _ULTIMA_POS_AUTO["pos"] or _INPUT["baseline_rato"]
            if ref is not None and abs(x - ref[0]) <= _TOLERANCIA_RATO_PX \
                    and abs(y - ref[1]) <= _TOLERANCIA_RATO_PX:
                return False
        _INPUT["pausa_ate"] = max(_INPUT["pausa_ate"],
                                 agora + _PAUSA_INPUT_SEG)
        return True

def _pausa_restante(agora=None):
    agora = time.time() if agora is None else agora
    with _INPUT_LOCK:
        return max(0.0, _INPUT["pausa_ate"] - agora)

def _erro_pausa():
    restante = _pausa_restante()
    return {"ok": False, "erro": "pausa_input_fisico: o Carlos mexeu no "
            "rato/teclado durante a automacao; parei para nao lutar com "
            "ele", "parado_input_fisico": True,
            "retoma_em_seg": round(restante, 1),
            "ultimo_tipo": _INPUT["ultimo_tipo"]}

def _inicio_automacao(forcar=False):
    """Abre passo de automacao. Devolve (inicio, erro|None)."""
    _garantir_hook_input()
    agora = time.time()
    with _INPUT_LOCK:
        if _INPUT["pausa_ate"] > agora and not forcar:
            return agora, _erro_pausa()
        if forcar:
            _INPUT["pausa_ate"] = 0.0
        _INPUT["em_automacao"] += 1
        _INPUT["janela_ate"] = agora + _JANELA_AUTOMACAO_SEG
    try:
        with _INPUT_LOCK:
            _INPUT["baseline_rato"] = posicao_rato()
    except Exception:
        pass
    return agora, None

def _fim_automacao():
    with _INPUT_LOCK:
        _INPUT["em_automacao"] = max(0, _INPUT["em_automacao"] - 1)
        _INPUT["janela_ate"] = time.time() + _JANELA_AUTOMACAO_SEG

def _deve_parar(inicio):
    """True se houve input fisico depois do inicio deste passo."""
    with _INPUT_LOCK:
        if _INPUT["ultimo_fisico"] > inicio and \
                _INPUT["pausa_ate"] > time.time():
            return True
    return _takeover_detetado()

def estado_input_fisico(acao="estado"):
    _garantir_hook_input()
    # Dar um instante a thread do hook para reportar ativo/erro.
    limite = time.time() + 0.6
    while not _INPUT["hook_ativo"] and not _INPUT["hook_erro"] \
            and time.time() < limite:
        time.sleep(0.05)
    if acao in ("limpar", "retomar", "clear"):
        with _INPUT_LOCK:
            _INPUT["pausa_ate"] = 0.0
    restante = _pausa_restante()
    return {"ok": True, "hook_ativo": _INPUT["hook_ativo"],
            "hook_erro": _INPUT["hook_erro"],
            "em_pausa": restante > 0, "retoma_em_seg": round(restante, 1),
            "em_automacao": _INPUT["em_automacao"],
            "ultimo_tipo": _INPUT["ultimo_tipo"],
            "janela_seg": _JANELA_AUTOMACAO_SEG,
            "pausa_seg": _PAUSA_INPUT_SEG}

def _garantir_hook_input():
    """DESATIVADO 2026-12-29: Carlos perdeu controlo rato/teclado apos
    deploy dos hooks LL. Nao arrancar hooks ate correcao+teste fisico."""
    with _INPUT_LOCK:
        _INPUT["hook_arrancado"] = True
        _INPUT["hook_ativo"] = False
        _INPUT["hook_erro"] = "desativado 2026-12-29 (bloqueou rato/teclado)"
    return
    """Arranca (uma vez, so Windows) os hooks de observacao. Fail-open."""
    with _INPUT_LOCK:
        if _INPUT["hook_arrancado"]:
            return
        _INPUT["hook_arrancado"] = True
    if os.name != "nt":
        with _INPUT_LOCK:
            _INPUT["hook_erro"] = "sem hook fora do Windows"
        return
    threading.Thread(target=_thread_hook_input, daemon=True,
                     name="pausa-input-fisico").start()

def _thread_hook_input():
    try:
        import ctypes
        from ctypes import wintypes
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32

        class _MSLL(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long),
                        ("mouseData", wintypes.DWORD),
                        ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_void_p)]

        class _KBDLL(ctypes.Structure):
            _fields_ = [("vkCode", wintypes.DWORD),
                        ("scanCode", wintypes.DWORD),
                        ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD),
                        ("dwExtraInfo", ctypes.c_void_p)]

        proc_tipo = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                       wintypes.WPARAM, wintypes.LPARAM)
        u.CallNextHookEx.restype = ctypes.c_ssize_t
        u.SetWindowsHookExW.restype = ctypes.c_void_p
        u.SetWindowsHookExW.argtypes = [ctypes.c_int, proc_tipo,
                                        wintypes.HINSTANCE,
                                        wintypes.DWORD]

        def _rato(codigo, wparam, lparam):
            try:
                if codigo >= 0:
                    ev = ctypes.cast(lparam, ctypes.POINTER(_MSLL)).contents
                    if not ev.flags & 0x03:  # LLMHF_INJECTED(_LOWER_IL)
                        tipo = {0x0200: "rato_mover", 0x0201: "rato_botao",
                                0x0204: "rato_botao", 0x0207: "rato_botao",
                                0x020A: "rato_roda"}.get(wparam)
                        if tipo:
                            registar_input_fisico(tipo, ev.x, ev.y)
            except Exception:
                pass
            return u.CallNextHookEx(None, codigo, wparam, lparam)

        def _teclado(codigo, wparam, lparam):
            try:
                if codigo >= 0 and wparam in (0x0100, 0x0104):
                    ev = ctypes.cast(lparam,
                                     ctypes.POINTER(_KBDLL)).contents
                    if not ev.flags & 0x30:  # LLKHF_INJECTED(_LOWER_IL)
                        registar_input_fisico("tecla")
            except Exception:
                pass
            return u.CallNextHookEx(None, codigo, wparam, lparam)

        cb_rato, cb_teclado = proc_tipo(_rato), proc_tipo(_teclado)
        # Sem restype, o handle vem truncado a int e o hook falha
        # (provado no PC 2026-12-29).
        k.GetModuleHandleW.restype = wintypes.HINSTANCE
        k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        inst = k.GetModuleHandleW(None)
        h_rato = u.SetWindowsHookExW(14, cb_rato, inst, 0)    # WH_MOUSE_LL
        h_teclado = u.SetWindowsHookExW(13, cb_teclado, inst, 0)
        _HOOK_REFS.extend([cb_rato, cb_teclado, h_rato, h_teclado])
        with _INPUT_LOCK:
            _INPUT["hook_ativo"] = bool(h_rato and h_teclado)
            if not _INPUT["hook_ativo"]:
                _INPUT["hook_erro"] = ("SetWindowsHookEx falhou "
                                       f"(rato={bool(h_rato)} "
                                       f"teclado={bool(h_teclado)}); "
                                       "fallback: desvio do cursor")
        if not _INPUT["hook_ativo"]:
            return
        msg = wintypes.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
    except Exception as e:  # nunca derrubar o agente por causa disto
        with _INPUT_LOCK:
            _INPUT["hook_ativo"] = False
            _INPUT["hook_erro"] = f"{type(e).__name__}: {e}"


def mover_rato(x, y, forcar=False):
    import ctypes
    _inicio, erro = _inicio_automacao(forcar)
    if erro:
        return erro
    try:
        ctypes.windll.user32.SetCursorPos(int(x), int(y))
        _registar_pos_auto(x, y)
        return {"ok": True, "rato_em": [int(x), int(y)]}
    finally:
        _fim_automacao()


def clicar(x, y, botao="esquerdo", vezes=1, verificar_takeover=True,
           forcar=False):
    import ctypes
    eventos = {"esquerdo": (0x0002, 0x0004), "direito": (0x0008, 0x0010),
               "meio": (0x0020, 0x0040)}
    if botao not in eventos:
        return {"ok": False, "erro": "botao: esquerdo, direito ou meio"}
    inicio, erro = _inicio_automacao(forcar)
    if erro:
        return erro
    try:
        u = ctypes.windll.user32
        baixo, cima = eventos[botao]
        u.SetCursorPos(int(x), int(y))
        _registar_pos_auto(x, y)
        time.sleep(0.05)
        feitos = 0
        for _ in range(max(1, min(int(vezes), 3))):
            if feitos and verificar_takeover and _deve_parar(inicio):
                return {**_erro_pausa(), "clicou_parcial": feitos}
            u.mouse_event(baixo, 0, 0, 0, 0)
            time.sleep(0.05)
            u.mouse_event(cima, 0, 0, 0, 0)
            feitos += 1
            time.sleep(0.12)
        return {"ok": True, "clicou": [int(x), int(y)], "botao": botao,
                "vezes": feitos}
    finally:
        _fim_automacao()


def rolar(x, y, passos=-3, forcar=False):
    import ctypes
    _inicio, erro = _inicio_automacao(forcar)
    if erro:
        return erro
    try:
        u = ctypes.windll.user32
        u.SetCursorPos(int(x), int(y))
        _registar_pos_auto(x, y)
        # MOUSEEVENTF_WHEEL = 0x0800; 120 por passo, positivo = cima
        u.mouse_event(0x0800, 0, 0, int(passos) * 120, 0)
        return {"ok": True, "rolou_passos": int(passos)}
    finally:
        _fim_automacao()


TECLAS = {
    "enter": 0x0D, "esc": 0x1B, "escape": 0x1B, "tab": 0x09,
    "espaco": 0x20, "space": 0x20, "backspace": 0x08, "delete": 0x2E,
    "del": 0x2E, "home": 0x24, "end": 0x23, "pageup": 0x21,
    "pagedown": 0x22, "cima": 0x26, "baixo": 0x28, "esquerda": 0x25,
    "direita": 0x27, "up": 0x26, "down": 0x28, "left": 0x25,
    "right": 0x27, "ctrl": 0x11, "control": 0x11, "alt": 0x12,
    "shift": 0x10, "win": 0x5B, "windows": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74,
    "f6": 0x75, "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79,
    "f11": 0x7A, "f12": 0x7B,
}


def codigo_tecla(nome):
    nome = nome.strip().lower()
    if nome in TECLAS:
        return TECLAS[nome]
    if len(nome) == 1 and nome.isalnum():
        return ord(nome.upper())
    return None


def premir_teclas(combinacao, forcar=False):
    """Ex.: 'enter', 'ctrl+c', 'alt+tab', 'win+d'."""
    import ctypes
    partes = [p for p in combinacao.lower().split("+") if p.strip()]
    codigos = []
    for parte in partes:
        codigo = codigo_tecla(parte)
        if codigo is None:
            return {"ok": False, "erro": f"tecla desconhecida: {parte}"}
        codigos.append(codigo)
    _inicio, erro = _inicio_automacao(forcar)
    if erro:
        return erro
    try:
        u = ctypes.windll.user32
        for codigo in codigos:
            u.keybd_event(codigo, 0, 0, 0)
            time.sleep(0.03)
        for codigo in reversed(codigos):
            u.keybd_event(codigo, 0, 2, 0)
            time.sleep(0.03)
        return {"ok": True, "teclas": combinacao}
    finally:
        _fim_automacao()


def escrever_texto(texto, forcar=False):
    """Escreve tecla a tecla; aborta se o Carlos mexer no rato/teclado."""
    import ctypes
    inicio, erro = _inicio_automacao(forcar)
    if erro:
        return erro
    try:
        return _escrever_texto(texto, inicio)
    finally:
        _fim_automacao()

def _escrever_texto(texto, inicio):
    import ctypes
    u = ctypes.windll.user32
    u.VkKeyScanW.restype = ctypes.c_short
    escritos = 0
    for caractere in texto[:2000]:
        if _deve_parar(inicio):
            return {**_erro_pausa(), "escreveu_caracteres": escritos}
        if caractere == "\n":
            r = premir_teclas("enter")
            if not r.get("ok"):
                return {**r, "escreveu_caracteres": escritos}
            escritos += 1
            continue
        resultado = u.VkKeyScanW(caractere)
        if resultado == -1:
            continue
        codigo = resultado & 0xFF
        modificadores = (resultado >> 8) & 0xFF
        teclas_mod = []
        if modificadores & 1:
            teclas_mod.append(0x10)  # shift
        if modificadores & 2:
            teclas_mod.append(0x11)  # ctrl
        if modificadores & 4:
            teclas_mod.append(0x12)  # alt
        for mod in teclas_mod:
            u.keybd_event(mod, 0, 0, 0)
        u.keybd_event(codigo, 0, 0, 0)
        time.sleep(0.02)
        u.keybd_event(codigo, 0, 2, 0)
        for mod in reversed(teclas_mod):
            u.keybd_event(mod, 0, 2, 0)
        escritos += 1
        time.sleep(0.01)
    return {"ok": True, "escreveu_caracteres": escritos}


def captura_camara(indice=0):
    """Um fotograma da webcam como JPEG. Requer opencv-python."""
    try:
        import cv2
    except ImportError:
        raise RuntimeError("Falta o OpenCV no PC: corre "
                           "'pip install opencv-python' e reinicia o agente.")
    camara = cv2.VideoCapture(indice, cv2.CAP_DSHOW)
    try:
        if not camara.isOpened():
            raise RuntimeError("Webcam nao encontrada ou ocupada por outra app.")
        # Primeiros fotogramas costumam vir escuros: descartar alguns.
        fotograma = None
        for _ in range(10):
            ok, fotograma = camara.read()
            if not ok:
                raise RuntimeError("Webcam nao devolveu imagem.")
            time.sleep(0.05)
        ok, jpeg = cv2.imencode(".jpg", fotograma,
                                [cv2.IMWRITE_JPEG_QUALITY, 75])
        if not ok:
            raise RuntimeError("Falha a codificar a imagem da webcam.")
        altura, largura = fotograma.shape[:2]
        return jpeg.tobytes(), largura, altura
    finally:
        camara.release()


import queue as _queue
import threading as _threading

_fila_voz = _queue.Queue()
_voz_estado = {"ultimo_motor": None, "erros": []}


def _trabalhador_voz():
    # Pre-aquecer o Kokoro em segundo plano: a 1a frase nao paga a
    # carga do modelo. Falha em silencio (fallback trata na hora).
    try:
        pasta = os.path.join(os.path.expanduser("~"), "muse-voz")
        if os.path.exists(os.path.join(pasta, "kokoro-v1.0.onnx")):
            _garantir_proc_voz()
    except Exception:
        pass
    while True:
        texto = _fila_voz.get()
        try:
            _falar_sync(texto)
        except Exception:
            pass
        _fila_voz.task_done()




def falar(texto):
    """Enfileira a fala e responde ja; a voz sai em segundo plano."""
    texto = texto.strip()[:600]
    if not texto:
        return {"ok": False, "erro": "texto vazio"}
    _fila_voz.put(texto)
    return {"ok": True, "enfileirou": texto, "na_fila": _fila_voz.qsize()}


_proc_voz = None


def _garantir_proc_voz():
    global _proc_voz
    if _proc_voz is not None and _proc_voz.poll() is None:
        return _proc_voz
    script_local = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "voz_local.py")
    _proc_voz = subprocess.Popen(
        ["pyw", "-3.11", script_local, "--servidor"],
        shell=False, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        creationflags=SEM_JANELA)
    pronto = ""
    for _ in range(20):  # ignorar ruido de arranque das libs
        pronto = _proc_voz.stdout.readline().strip()
        if pronto == "PRONTO" or not pronto:
            break
    if pronto != "PRONTO":
        _proc_voz.kill()
        _proc_voz = None
        raise RuntimeError(f"voz_local nao arrancou: {pronto!r}")
    return _proc_voz


def _falar_kokoro_persistente(texto):
    global _proc_voz
    for tentativa in (1, 2):  # 2a tentativa = respawn se o processo morreu
        _garantir_proc_voz()
        try:
            _proc_voz.stdin.write(texto.replace("\n", " ") + "\n")
            _proc_voz.stdin.flush()
            resposta = _proc_voz.stdout.readline().strip()
        except (OSError, ValueError):
            resposta = ""
        if resposta == "OK":
            return
        # processo morto/erro: deitar fora e tentar uma vez com um novo
        try:
            _proc_voz.kill()
        except Exception:
            pass
        _proc_voz = None
        if tentativa == 2:
            raise RuntimeError(f"voz_local respondeu: {resposta!r}")


_threading.Thread(target=_trabalhador_voz, daemon=True).start()


def _falar_sync(texto):
    """Fala pelos altifalantes do PC.

    1a escolha: edge-tts (pip install edge-tts), voz neural pt-PT
    Raquel, precisa de internet. 2a: Kokoro local, se instalado.
    Ultimo recurso: voz do Windows (SAPI).
    """
    texto = texto.strip()[:600]
    if not texto:
        return {"ok": False, "erro": "texto vazio"}
    # 1a escolha: Kokoro ONNX local (offline, rapido), se o modelo existir
    try:
        pasta_modelo = os.path.join(os.path.expanduser("~"), "muse-voz")
        caminho_modelo = os.path.join(pasta_modelo, "kokoro-v1.0.onnx")
        caminho_vozes = os.path.join(pasta_modelo, "voices-v1.0.bin")
        if os.path.exists(caminho_modelo) and os.path.exists(caminho_vozes):
            # onnxruntime nao tem wheel p/ Python 3.15: corre em 3.11.
            # Processo persistente: o modelo Kokoro carrega uma vez,
            # nao em cada frase (era o maior atraso da resposta falada).
            _falar_kokoro_persistente(texto)
            _voz_estado["ultimo_motor"] = "kokoro-onnx/pm_alex"
            return {"ok": True, "falou": texto, "motor": "kokoro-onnx/pm_alex"}
    except Exception as e:
        _voz_estado["erros"].append(f"kokoro-onnx: {e}")
        _voz_estado["erros"] = _voz_estado["erros"][-5:]
    try:
        import asyncio
        import tempfile
        import edge_tts

        async def gerar(caminho):
            comunicador = edge_tts.Communicate(
                texto, "pt-PT-DuarteNeural", rate="+5%")
            await comunicador.save(caminho)

        import hashlib
        pasta_cache = os.path.join(tempfile.gettempdir(), "muse_voz_cache")
        os.makedirs(pasta_cache, exist_ok=True)
        chave = hashlib.sha1(texto.encode()).hexdigest()[:16]
        ficheiro = os.path.join(pasta_cache, chave + ".mp3")
        if not os.path.exists(ficheiro) or os.path.getsize(ficheiro) < 1000:
            asyncio.run(gerar(ficheiro))
        if os.path.getsize(ficheiro) < 1000:
            raise RuntimeError("edge-tts gerou ficheiro vazio")
        script = (
            "Add-Type -AssemblyName PresentationCore; "
            "$p = New-Object System.Windows.Media.MediaPlayer; "
            "$p.Open([uri]$env:MUSE_AUDIO); $p.Play(); "
            "Start-Sleep -Milliseconds 700; "
            "while ($p.NaturalDuration.HasTimeSpan -and "
            "$p.Position -lt $p.NaturalDuration.TimeSpan) { "
            "Start-Sleep -Milliseconds 200 }; $p.Close()"
        )
        ambiente = dict(os.environ, MUSE_AUDIO=ficheiro)
        subprocess.run(["powershell", "-NoProfile", "-Command", script],
                       shell=False, env=ambiente, timeout=120,
                       creationflags=SEM_JANELA)
        _voz_estado["ultimo_motor"] = "edge-tts/Duarte"
        return {"ok": True, "falou": texto, "motor": "edge-tts/Duarte"}
    except Exception as e:
        _voz_estado["erros"].append(f"edge-tts: {e}")
        _voz_estado["erros"] = _voz_estado["erros"][-5:]
    try:
        from kokoro import KPipeline
        import sounddevice as sd
        global _pipeline_kokoro
        try:
            pipeline = _pipeline_kokoro
        except NameError:
            pipeline = _pipeline_kokoro = KPipeline(lang_code="p")
        for _, _, audio in pipeline(texto, voice="pf_dora"):
            sd.play(audio, 24000)
            sd.wait()
        return {"ok": True, "falou": texto, "motor": "kokoro/pf_dora"}
    except Exception:
        pass  # cai para a voz do Windows
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$voz = $s.GetInstalledVoices() | Where-Object { "
        "$_.VoiceInfo.Culture.Name -like 'pt*' } | Select-Object -First 1; "
        "if ($voz) { $s.SelectVoice($voz.VoiceInfo.Name) }; "
        "$s.Rate = 0; $s.Speak($env:MUSE_TEXTO)"
    )
    ambiente = dict(os.environ, MUSE_TEXTO=texto)
    subprocess.Popen(["powershell", "-NoProfile", "-Command", script],
                     shell=False, env=ambiente, creationflags=SEM_JANELA)
    return {"ok": True, "falou": texto, "motor": "windows-sapi"}



# --- Chamada de voz para o Jarvis (app Muse) ------------------------------
# FRAGIL por natureza: a app nao tem API para iniciar chamada, por isso
# abrimos/trazemos a janela a frente, maximizamos e clicamos no botao de
# voz por coordenadas RELATIVAS ao ecra (fracao 0..1). Se a interface
# mudar ou a janela nao estiver maximizada, o clique pode falhar — nesse
# caso calibrar "chamada_x"/"chamada_y" no config.json do agente, seccao
# "pc" (ou chaves soltas no topo). Valores iniciais estimados das capturas
# do Carlos (app maximizada 2560x1440, botao junto a caixa de mensagem).
_CHAMADA_PADRAO = {"chamada_x": 0.585, "chamada_y": 0.925,
                   "chamada_espera": 2.5,
                   # caixa "Mensagem" do painel Muse (Edge/Chrome, 2026-12-27)
                   "olhar_x": 0.887, "olhar_y": 0.91}
_ultima_chamada = 0.0


def _config_pc():
    cfg = dict(_CHAMADA_PADRAO)
    caminho = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "config.json")
    try:
        with open(caminho, encoding="utf-8") as f:
            total = json.load(f)
        for fonte in (total, total.get("pc") or {}):
            for chave in _CHAMADA_PADRAO:
                if chave in fonte:
                    cfg[chave] = fonte[chave]
    except (OSError, ValueError):
        pass
    return cfg


def _janela_muse():
    """Handle da janela principal da app Muse, ou None."""
    import ctypes
    from ctypes import wintypes
    u = ctypes.windll.user32
    achados = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _cb(hwnd, _lp):
        if not u.IsWindowVisible(hwnd):
            return True
        n = u.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        u.GetWindowTextW(hwnd, buf, n + 1)
        titulo = buf.value.lower()
        if ("muse" in titulo or titulo.strip() == "jarvis") and \
                "explorador" not in titulo:
            achados.append(hwnd)
        return True

    u.EnumWindows(_cb, 0)
    return achados[0] if achados else None


def _trazer_muse_a_frente(espera):
    """Abre a app se preciso, espera a janela, maximiza e foca. (ok, via)"""
    import ctypes
    u = ctypes.windll.user32
    hwnd = _janela_muse()
    via = "ja aberta"
    if not hwnd:
        res = _abrir_muse("jarvis")
        if not res.get("ok"):
            return False, res.get("erro", "nao consegui abrir a app Muse")
        via = res.get("via", "aberta agora")
        limite = time.time() + max(3.0, espera + 5)
        while time.time() < limite:
            hwnd = _janela_muse()
            if hwnd:
                break
            time.sleep(0.4)
        if not hwnd:
            return False, "a app abriu mas a janela nao apareceu a tempo"
    # SW_RESTORE=9 (desminimiza), SW_MAXIMIZE=3, depois foco.
    u.ShowWindow(hwnd, 9)
    u.ShowWindow(hwnd, 3)
    u.SetForegroundWindow(hwnd)
    # Espera por elemento/estado, nao sleep fixo (2026-12-28): poll
    # ate a janela Muse ser mesmo a da frente; teto = espera pedida.
    # Se o Windows recusar o foco, sai pelo teto como antes.
    limite = time.time() + max(0.5, espera)
    while time.time() < limite:
        if u.GetForegroundWindow() == hwnd:
            time.sleep(0.15)  # assentar o redesenho antes de clicar
            break
        u.SetForegroundWindow(hwnd)
        time.sleep(0.1)
    return True, via


def chamada_jarvis():
    """Abre a app Muse e clica no botao de chamada de voz.

    Nao da para detetar com fiabilidade se ja esta em chamada; para nao
    clicar duas vezes (o 2o clique podia desligar), pedidos repetidos em
    menos de 60 s sao ignorados com aviso.
    """
    global _ultima_chamada
    agora = time.time()
    if agora - _ultima_chamada < 60:
        return {"ok": True, "chamada": "ignorada",
                "aviso": "pedido repetido em menos de 60s; se ja estas "
                         "em chamada, nao cliquei outra vez"}
    cfg = _config_pc()
    try:
        fx = min(0.99, max(0.01, float(cfg["chamada_x"])))
        fy = min(0.99, max(0.01, float(cfg["chamada_y"])))
        espera = min(10.0, max(0.5, float(cfg["chamada_espera"])))
    except (TypeError, ValueError):
        return {"ok": False,
                "erro": "chamada_x/chamada_y invalidos no config do agente"}
    ok, via = _trazer_muse_a_frente(espera)
    if not ok:
        return {"ok": False, "erro": via}
    largura, altura = tamanho_ecra()
    x, y = int(largura * fx), int(altura * fy)
    r = clicar(x, y)
    if not r.get("ok"):
        return r
    _ultima_chamada = agora
    return {"ok": True, "chamada": "clique enviado", "via": via,
            "clicou": [x, y], "ecra": [largura, altura],
            "fracao": [fx, fy],
            "aviso": "coordenadas frageis: se nao ligou, calibra "
                     "chamada_x/chamada_y no config.json do agente"}


# --- Olhar para o ecra (tipo Osmodive/Skydive, so a pedido) -----------------
# Captura UMA vez quando o Carlos pede por voz, guarda em
# Pictures\JarvisEcra, copia a imagem para a area de transferencia, traz o
# Muse a frente, clica na caixa de mensagem, cola imagem + pergunta e
# envia. Nunca captura em continuo. Se a entrega falhar, a imagem fica
# guardada e na area de transferencia para colar a mao (Ctrl+V).

def _titulo_janela_frente():
    import ctypes
    u = ctypes.windll.user32
    hwnd = u.GetForegroundWindow()
    n = u.GetWindowTextLengthW(hwnd)
    if n <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(n + 1)
    u.GetWindowTextW(hwnd, buf, n + 1)
    return buf.value


def _copiar_imagem_clipboard(caminho):
    script = ("Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
              "$img = [System.Drawing.Image]::FromFile($env:MUSE_IMG); "
              "[System.Windows.Forms.Clipboard]::SetImage($img); $img.Dispose()")
    ambiente = dict(os.environ, MUSE_IMG=caminho)
    r = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script],
                       shell=False, env=ambiente, capture_output=True,
                       text=True, timeout=20, creationflags=SEM_JANELA)
    return r.returncode == 0


def olhar_ecra(pergunta="", enviar=True):
    jpeg, *_ = captura_ecra(1600, 75)
    pasta = os.path.join(os.path.expanduser("~"), "Pictures", "JarvisEcra")
    os.makedirs(pasta, exist_ok=True)
    nome = time.strftime("ecra-%Y%m%d-%H%M%S.jpg")
    caminho = os.path.join(pasta, nome)
    with open(caminho, "wb") as f:
        f.write(jpeg)
    # manter so as ultimas 20 capturas
    try:
        antigas = sorted((os.path.join(pasta, x) for x in os.listdir(pasta)
                          if x.startswith("ecra-")), key=os.path.getmtime)
        for velha in antigas[:-20]:
            os.remove(velha)
    except OSError:
        pass
    if not _copiar_imagem_clipboard(caminho):
        return {"ok": False, "ficheiro": caminho,
                "erro": "captura guardada mas nao consegui copiar para a "
                        "area de transferencia"}
    # Trazer o Muse a frente. Se o browser com o painel Muse ja estiver
    # a frente, nao mexer (a captura ja foi feita antes disto).
    titulo = _titulo_janela_frente().lower()
    # So confiar sem mexer se for mesmo o browser com o painel Muse.
    # (Um titulo com "jarvis" pode ser o Explorador na pasta jarvis-voz!)
    if not any(p in titulo for p in ("edge", "chrome")):
        ok, via = _trazer_muse_a_frente(1.5)
        if not ok:
            return {"ok": False, "ficheiro": caminho, "na_clipboard": True,
                    "erro": f"captura pronta a colar (Ctrl+V), mas {via}"}
        titulo = _titulo_janela_frente().lower()
        if not any(p in titulo for p in ("muse", "edge", "chrome")) or \
                "explorador" in titulo:
            return {"ok": False, "ficheiro": caminho, "na_clipboard": True,
                    "erro": "captura pronta a colar (Ctrl+V); nao confirmei "
                            "a janela do Muse a frente, nao colei"}
    cfg = _config_pc()
    try:
        fx = min(0.99, max(0.01, float(cfg["olhar_x"])))
        fy = min(0.99, max(0.01, float(cfg["olhar_y"])))
    except (TypeError, ValueError):
        fx, fy = 0.887, 0.91
    largura, altura = tamanho_ecra()
    r = clicar(int(largura * fx), int(altura * fy))
    if not r.get("ok"):
        return {**r, "ficheiro": caminho, "na_clipboard": True,
                "erro": "captura pronta a colar (Ctrl+V); parei porque "
                        "mexeste no rato/teclado"}
    time.sleep(0.25)
    # Espera por mudanca visivel apos colar (miniatura 64x36, como no
    # olhar continuo) em vez de sleep fixo de 1 s: sai assim que a
    # imagem aparece na caixa; teto 1,5 s se nada mudar (cola na mesma
    # e o texto segue, comportamento anterior).
    try:
        antes = _miniatura(captura_ecra(320, 50)[0])
    except Exception:
        antes = None
    r = premir_teclas("ctrl+v")
    if not r.get("ok"):
        return {**r, "ficheiro": caminho, "na_clipboard": True,
                "erro": "captura pronta a colar (Ctrl+V); parei porque "
                        "mexeste no rato/teclado"}
    if antes:
        limite = time.time() + 1.5
        while time.time() < limite:
            time.sleep(0.15)
            try:
                if _diferenca(antes, _miniatura(
                        captura_ecra(320, 50)[0])) > 0.5:
                    break
            except Exception:
                break
    else:
        time.sleep(1.0)
    texto = (pergunta or "").strip() or "O que e isto? Ajuda-me com o que esta no ecra."
    r = escrever_texto(" " + texto[:300])
    if not r.get("ok"):
        return {**r, "ficheiro": caminho, "enviado": False,
                "erro": "parei a meio de escrever porque mexeste no "
                        "rato/teclado; nao enviei"}
    time.sleep(0.25)
    enviado = False
    if enviar:
        r = premir_teclas("enter")
        if not r.get("ok"):
            return {**r, "ficheiro": caminho, "enviado": False,
                    "erro": "texto escrito mas nao enviei: mexeste no "
                            "rato/teclado"}
        enviado = True
    return {"ok": True, "ficheiro": caminho, "enviado": enviado,
            "pergunta": texto,
            "aviso": "coordenadas frageis: se nao colou na caixa certa, "
                     "calibra olhar_x/olhar_y no config.json do agente"}



# --- Olhar continuo (opt-in, tipo Skydive mas honesto) ----------------------
# So ligado por comando explicito do Carlos ("olha continuo"); NUNCA no
# arranque. Tira uma captura cada N segundos (omissao 8, 3..60), compara
# com a anterior (diferenca media em miniatura 64x36) e guarda so as
# ultimas 5 imagens em Pictures\JarvisEcra\continuo + ultima em memoria.
# Nao e video nem visao em tempo real: o Muse le a ultima captura/mudanca
# quando o Carlos pergunta. Auto-desliga ao fim de 30 min (configuravel
# ate 120) para nunca ficar esquecido ligado. Pre-filtro local com modelo
# de visao (Ollama/RTX) avaliado e descartado por agora: ocuparia VRAM
# (Whisper ja usa 2-3 GB dos 8) e latencia por captura sem ganho claro
# face a diferenca de imagem simples para detetar mudanca.
_olhar = {"ativo": False, "intervalo": 8, "desde": None, "ate": None,
          "capturas": 0, "mudancas": 0, "ultima_mudanca": None,
          "ultima_diferenca": None, "ultimo_erro": None}
_olhar_lock = threading.Lock()
_olhar_parar = threading.Event()
_olhar_thread = None
_olhar_ultima_jpeg = None
_olhar_miniatura = None


def _miniatura(jpeg):
    import io
    from PIL import Image
    img = Image.open(io.BytesIO(jpeg)).convert("L").resize((64, 36))
    return list(img.getdata())


def _diferenca(a, b):
    if not a or not b or len(a) != len(b):
        return 100.0
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a) / 255.0 * 100.0


def _olhar_loop():
    global _olhar_ultima_jpeg, _olhar_miniatura
    pasta = os.path.join(os.path.expanduser("~"), "Pictures",
                         "JarvisEcra", "continuo")
    os.makedirs(pasta, exist_ok=True)
    while not _olhar_parar.is_set():
        with _olhar_lock:
            if _olhar["ate"] and time.time() > _olhar["ate"]:
                _olhar["ativo"] = False
                break
            intervalo = _olhar["intervalo"]
        try:
            jpeg, *_ = captura_ecra(1280, 70)
            mini = _miniatura(jpeg)
            dif = _diferenca(_olhar_miniatura, mini)
            mudou = dif >= 2.0  # % media; relogio/cursor nao disparam
            caminho = os.path.join(
                pasta, time.strftime("continuo-%Y%m%d-%H%M%S.jpg"))
            with open(caminho, "wb") as f:
                f.write(jpeg)
            antigas = sorted((os.path.join(pasta, x)
                              for x in os.listdir(pasta)
                              if x.startswith("continuo-")),
                             key=os.path.getmtime)
            for velha in antigas[:-5]:
                os.remove(velha)
            with _olhar_lock:
                _olhar_ultima_jpeg = jpeg
                _olhar_miniatura = mini
                _olhar["capturas"] += 1
                _olhar["ultima_diferenca"] = round(dif, 2)
                _olhar["ultimo_erro"] = None
                if mudou:
                    _olhar["mudancas"] += 1
                    _olhar["ultima_mudanca"] = time.strftime(
                        "%Y-%m-%d %H:%M:%S")
        except Exception as e:  # nunca derrubar o agente
            with _olhar_lock:
                _olhar["ultimo_erro"] = str(e)[:200]
        _olhar_parar.wait(intervalo)


def olhar_continuo(acao="estado", intervalo=8, minutos=30):
    global _olhar_thread
    acao = (acao or "estado").lower()
    if acao in ("ligar", "iniciar", "comecar", "on"):
        intervalo = max(3, min(int(intervalo or 8), 60))
        minutos = max(1, min(int(minutos or 30), 120))
        with _olhar_lock:
            if _olhar["ativo"]:
                return {"ok": True, "ja_estava": True, **_olhar_estado()}
            _olhar.update(ativo=True, intervalo=intervalo,
                          desde=time.strftime("%Y-%m-%d %H:%M:%S"),
                          ate=time.time() + minutos * 60,
                          capturas=0, mudancas=0, ultima_mudanca=None,
                          ultimo_erro=None)
        _olhar_parar.clear()
        _olhar_thread = threading.Thread(target=_olhar_loop, daemon=True,
                                         name="olhar-continuo")
        _olhar_thread.start()
        return {"ok": True, "ligado": True, **_olhar_estado()}
    if acao in ("desligar", "parar", "off"):
        _olhar_parar.set()
        with _olhar_lock:
            _olhar["ativo"] = False
        return {"ok": True, "desligado": True, **_olhar_estado()}
    return {"ok": True, **_olhar_estado()}


def _olhar_estado():
    with _olhar_lock:
        e = dict(_olhar)
    if e.get("ate"):
        e["restam_seg"] = max(0, int(e["ate"] - time.time()))
        del e["ate"]
    e["tem_ultima"] = _olhar_ultima_jpeg is not None
    return e


def olhar_continuo_ultima():
    """(jpeg, estado) da captura mais recente, ou (None, estado)."""
    return _olhar_ultima_jpeg, _olhar_estado()


def estado_pc():
    return {"ok": True, "pc": socket.gethostname(),
            "utilizador": os.environ.get("USERNAME"),
            "sistema": platform.platform(), "versao_modulo": VERSAO_PC,
            "voz": dict(_voz_estado), "capacidades": CAPACIDADES,
            "programas": sorted(set(PROGRAMAS)), "pastas": sorted(set(PASTAS)),
            "pausa_input_fisico": estado_input_fisico(),
            "olhar_continuo": _olhar_estado()}

def desligar_pc(segundos=30, reiniciar=False):
    segundos = max(5, min(int(segundos), 600))
    acao = "/r" if reiniciar else "/s"
    verbo = "reiniciar" if reiniciar else "desligar"
    subprocess.Popen(["shutdown", acao, "/t", str(segundos), "/c",
                      f"O Jarvis vai {verbo} o PC. Para cancelar: shutdown /a"],
                     shell=False, creationflags=SEM_JANELA)
    return {"ok": True, f"{'reinicia' if reiniciar else 'desliga'}_em_seg": segundos,
            "cancelar": "/pc/cancelar_desligar"}

def cancelar_desligar():
    r = subprocess.run(["shutdown", "/a"], shell=False,
                       capture_output=True, text=True,
                       creationflags=SEM_JANELA)
    return {"ok": r.returncode == 0, "detalhe": (r.stdout or r.stderr).strip()}

def monitor_hibernar():
    """Poe os monitores em standby sem desligar/suspender o PC.

    WM_SYSCOMMAND/SC_MONITORPOWER com lParam=2. Broadcast nao toma o
    ecra nem mexe em rato/teclado; qualquer input fisico acorda o monitor.
    """
    import ctypes
    HWND_BROADCAST = 0xFFFF
    WM_SYSCOMMAND = 0x0112
    SC_MONITORPOWER = 0xF170
    MONITOR_OFF = 2
    user32 = ctypes.windll.user32
    # SendMessageTimeout evita ficar preso num processo que nao responda.
    resultado = ctypes.c_ulong(0)
    ok = user32.SendMessageTimeoutW(
        HWND_BROADCAST, WM_SYSCOMMAND, SC_MONITORPOWER, MONITOR_OFF,
        0x0002, 3000, ctypes.byref(resultado))  # SMTO_ABORTIFHUNG
    return {"ok": bool(ok), "monitor": "standby" if ok else "sem_confirmacao",
            "pc": "ligado", "metodo": "SC_MONITORPOWER"}
