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
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

INICIO = time.time()
VERSAO_PC = "2.7-ecra-rapido (modulo pc)"
CAPACIDADES = ["abrir", "listar", "volume", "desligar_pc", "reiniciar_pc",
               "ecra", "clicar", "mover", "rolar", "tecla", "escrever",
               "camara", "falar"]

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


def abrir(alvo):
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
        for caminho in CAMINHOS.get(destino, []):
            if os.path.exists(caminho):
                args = [caminho]
                if destino == "discord.exe":
                    args += ["--processStart", "Discord.exe"]
                subprocess.Popen(args, shell=False)
                return {"ok": True, "abriu": alvo}
        subprocess.Popen([destino], shell=False)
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


def mover_rato(x, y):
    import ctypes
    ctypes.windll.user32.SetCursorPos(int(x), int(y))
    return {"ok": True, "rato_em": [int(x), int(y)]}


def clicar(x, y, botao="esquerdo", vezes=1):
    import ctypes
    u = ctypes.windll.user32
    eventos = {"esquerdo": (0x0002, 0x0004), "direito": (0x0008, 0x0010),
               "meio": (0x0020, 0x0040)}
    if botao not in eventos:
        return {"ok": False, "erro": "botao: esquerdo, direito ou meio"}
    baixo, cima = eventos[botao]
    u.SetCursorPos(int(x), int(y))
    time.sleep(0.05)
    for _ in range(max(1, min(int(vezes), 3))):
        u.mouse_event(baixo, 0, 0, 0, 0)
        time.sleep(0.05)
        u.mouse_event(cima, 0, 0, 0, 0)
        time.sleep(0.12)
    return {"ok": True, "clicou": [int(x), int(y)], "botao": botao,
            "vezes": vezes}


def rolar(x, y, passos=-3):
    import ctypes
    u = ctypes.windll.user32
    u.SetCursorPos(int(x), int(y))
    # MOUSEEVENTF_WHEEL = 0x0800; 120 por passo, positivo = para cima
    u.mouse_event(0x0800, 0, 0, int(passos) * 120, 0)
    return {"ok": True, "rolou_passos": int(passos)}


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


def premir_teclas(combinacao):
    """Ex.: 'enter', 'ctrl+c', 'alt+tab', 'win+d'."""
    import ctypes
    u = ctypes.windll.user32
    partes = [p for p in combinacao.lower().split("+") if p.strip()]
    codigos = []
    for parte in partes:
        codigo = codigo_tecla(parte)
        if codigo is None:
            return {"ok": False, "erro": f"tecla desconhecida: {parte}"}
        codigos.append(codigo)
    for codigo in codigos:
        u.keybd_event(codigo, 0, 0, 0)
        time.sleep(0.03)
    for codigo in reversed(codigos):
        u.keybd_event(codigo, 0, 2, 0)
        time.sleep(0.03)
    return {"ok": True, "teclas": combinacao}


def escrever_texto(texto):
    """Escreve texto tecla a tecla via VkKeyScanW + keybd_event."""
    import ctypes
    u = ctypes.windll.user32
    u.VkKeyScanW.restype = ctypes.c_short
    escritos = 0
    for caractere in texto[:2000]:
        if caractere == "\n":
            premir_teclas("enter")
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
    while True:
        texto = _fila_voz.get()
        try:
            _falar_sync(texto)
        except Exception:
            pass
        _fila_voz.task_done()


_threading.Thread(target=_trabalhador_voz, daemon=True).start()


def falar(texto):
    """Enfileira a fala e responde ja; a voz sai em segundo plano."""
    texto = texto.strip()[:600]
    if not texto:
        return {"ok": False, "erro": "texto vazio"}
    _fila_voz.put(texto)
    return {"ok": True, "enfileirou": texto, "na_fila": _fila_voz.qsize()}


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
            # onnxruntime nao tem wheel p/ Python 3.15: corre em 3.11
            script_local = os.path.join(
                os.path.dirname(os.path.abspath(__file__)), "voz_local.py")
            resultado = subprocess.run(
                ["py", "-3.11", script_local, texto],
                shell=False, capture_output=True, text=True, timeout=180)
            if resultado.returncode != 0:
                raise RuntimeError(
                    (resultado.stderr or resultado.stdout).strip()[-300:])
            _voz_estado["ultimo_motor"] = "kokoro-onnx/pf_dora"
            return {"ok": True, "falou": texto, "motor": "kokoro-onnx/pf_dora"}
    except Exception as e:
        _voz_estado["erros"].append(f"kokoro-onnx: {e}")
        _voz_estado["erros"] = _voz_estado["erros"][-5:]
    try:
        import asyncio
        import tempfile
        import edge_tts

        async def gerar(caminho):
            comunicador = edge_tts.Communicate(
                texto, "pt-PT-RaquelNeural", rate="+5%")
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
                       shell=False, env=ambiente, timeout=120)
        _voz_estado["ultimo_motor"] = "edge-tts/Raquel"
        return {"ok": True, "falou": texto, "motor": "edge-tts/Raquel"}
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
                     shell=False, env=ambiente)
    return {"ok": True, "falou": texto, "motor": "windows-sapi"}



def estado_pc():
    return {"ok": True, "pc": socket.gethostname(),
            "utilizador": os.environ.get("USERNAME"),
            "sistema": platform.platform(), "versao_modulo": VERSAO_PC,
            "voz": dict(_voz_estado), "capacidades": CAPACIDADES,
            "programas": sorted(set(PROGRAMAS)), "pastas": sorted(set(PASTAS))}

def desligar_pc(segundos=30, reiniciar=False):
    segundos = max(5, min(int(segundos), 600))
    acao = "/r" if reiniciar else "/s"
    verbo = "reiniciar" if reiniciar else "desligar"
    subprocess.Popen(["shutdown", acao, "/t", str(segundos), "/c",
                      f"O Jarvis vai {verbo} o PC. Para cancelar: shutdown /a"],
                     shell=False)
    return {"ok": True, f"{'reinicia' if reiniciar else 'desliga'}_em_seg": segundos,
            "cancelar": "/pc/cancelar_desligar"}

def cancelar_desligar():
    r = subprocess.run(["shutdown", "/a"], shell=False,
                       capture_output=True, text=True)
    return {"ok": r.returncode == 0, "detalhe": (r.stdout or r.stderr).strip()}
