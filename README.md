# Jarvis Casa

Um agente único, a correr num PC Windows na rede de casa, que expõe uma API HTTP local (porta **8769**, token obrigatório, **sem shell arbitrário** — só endpoints nomeados) para um assistente de IA controlar a casa:

| Subsistema | O que faz | Como fala |
|---|---|---|
| **PC** | abrir programas/ficheiros/jogos Steam, volume, captura/stream de ecrã, rato/teclado, webcam, voz local (Kokoro), desligar/reiniciar com aviso de 30 s | local |
| **TVs Samsung** (2) | estado, ligar (Wake-on-LAN), desligar, teclas do comando | LAN: REST `:8001` + websocket `wss://TV:8002` |
| **Robô Dreame** | estado/bateria, limpar, limpar por divisão pelo nome, pausar/parar/base, sucção, humidade das mopas, mapa/divisões | cloud Dreamehome (EU) + MQTT |
| **Luz WiZ** | ligar/desligar, brilho, cor RGB, temperatura, cenas | LAN: UDP `38899`, sem cloud |
| **Tomada SONOFF** | estado, ligar/desligar | cloud eWeLink v2 (EU) |
| **PlayStation 5** | estado, acordar do repouso (WAKEUP), pôr em repouso e botão PS via Remote Play, registo de jogos, transições ligada/repouso | LAN: descoberta UDP 9302 + sessão Remote Play registada (playactor) |
| **Efeito golo** | pisca a luz WiZ azul/branco + tomada e repõe o estado anterior | local |

Cada subsistema é um módulo isolado: se um falhar ou estiver desligado, os outros continuam e o `/estado` reporta o problema. Pensado para ser alcançado por uma rede privada (ex.: Tailscale) — **não exponhas a porta à internet**.

## Instalação (Windows)

Requer Python 3.11 (`py -3.11`).

1. Clona ou descarrega este repositório para uma pasta local.
2. Corre `instalar_dependencias.bat` (uma vez; é seguro repetir).
3. Copia `config.example.json` para `config.json` e preenche:
   - `dreame`: email/password da app Dreamehome, região (`country`), divisões opcionais.
   - `ewelink`: email/password da app eWeLink, região, `app_id`/`app_secret` da app eWeLink, `device_id` opcional para forçar uma tomada.
   - `ps5`: `user_credential` obtida uma vez com playactor (login --no-open-urls) e `ip` opcional da consola. Nunca partilhes a credencial.
   - `wiz`: deixa vazio para descoberta automática na LAN, ou força `ip`/`mac`.
4. Corre `iniciar_oculto.bat`. No primeiro arranque é gerado um `token.txt` aleatório — é a chave de acesso, não o partilhes.
5. Testa: `http://localhost:8769/estado?token=O_TEU_TOKEN`
6. `autostart.bat` regista o arranque automático com o Windows (HKCU Run, sem admin).

Voz local Kokoro (opcional): `instalar_voz_local.bat` descarrega o modelo para `%USERPROFILE%\muse-voz`. Sem ela, a voz cai para edge-tts/SAPI.

As TVs são descobertas com `/tv/descobrir` (a primeira fica `sala`, a segunda `quarto`) e guardadas em `tv_config.json`. Na primeira tecla, a TV mostra "Permitir?" no ecrã — aceita com o comando.

## Endpoints

Todos exigem `?token=...` ou header `X-Token`. Respostas JSON.

```
/estado                         resumo dos 5 subsistemas (?rapido=1)
/pc/estado|abrir?alvo=|listar?pasta=|volume?acao=subir|descer|mudo
/pc/desligar|reiniciar|cancelar_desligar        (aviso de 30 s)
/pc/ecra|stream|camara|clicar|mover|rolar|tecla?teclas=ctrl+c|escrever?texto=
/pc/falar?texto=
/tv/estado?tv=sala|quarto|descobrir|ligar|desligar|tecla/KEY_MUTE?tv=sala
/robo/estado|limpar|limpar_divisao?nome=Cozinha&succao=3&agua=1&vezes=1
/robo/pausar|parar|base|localizar|succao?nivel=turbo|humidade?nivel=media
/robo/divisoes (?atualizar=1)
/luz/estado|descobrir|ligar|desligar|definir?brilho=50|cor=255,0,0|temperatura=3000|cena=N
/tomada/estado|ligar|desligar
/ps5/estado|descobrir|ligar|desligar|botao?nome=ps|jogos|abrir?nome=|transicoes
/golo (?vezes=5&intervalo_ms=450&luz=1&aquario=1)
```

## Segurança

- Token aleatório obrigatório em todos os endpoints; sem endpoint de shell/comandos arbitrários.
- Credenciais ficam só no `config.json` local. `config.json`, `token.txt`, `tv_config.json`, `luz_config.json` e `ewelink_token.json` estão no `.gitignore` — nunca os commites.
- Login eWeLink com cache de token e cooldown de 5 min após falha, para nunca bloquear a conta. Atenção: passwords erradas repetidas podem bloquear contas Dreamehome/eWeLink — confirma-as nas apps antes.
- Usa por trás de uma rede privada (Tailscale/WireGuard/LAN). Não faças port-forward da 8769.

## Limitações

- Sem API oficial Dreame: usa a cloud Dreamehome como a app; se a Dreame mudar o protocolo, pode partir. Limpeza por divisão depende dos nomes definidos no mapa da app.
- TVs: só Samsung com a API local (`:8001`/`:8002`); ligar depende de Wake-on-LAN e da TV aceitar.
- PS5: pôr em repouso/botão PS exige sessão Remote Play registada no PC (playactor, `~/.config/playactor/credentials.json`); a PS5 não anuncia o jogo atual na descoberta (só ligada/repouso, nome e IP), e abrir jogo por nome não é suportado por este protocolo — o registo nome→title ID (`ps5_jogos.json`) fica pronto para uma via futura. Vigia de transições só com `"vigia_estado": true` na secção `ps5` do config.
- WiZ: o PC tem de estar na mesma rede que a lâmpada.
- eWeLink: cloud, região EU por omissão; precisas de `app_id`/`app_secret` válidos no config.
- Windows apenas (batch files, `py -3.11`, voz/SAPI). Testado em uso doméstico real, sem garantias.

## Créditos

- Protocolo Dreame vendored de [Tasshack/dreame-vacuum](https://github.com/Tasshack/dreame-vacuum) (MIT, ver `LICENSE-tasshack.txt`), com stubs locais em vez de Home Assistant/python-miio.
- Voz local: [kokoro-onnx](https://github.com/thewh1teagle/kokoro-onnx).

Projeto pessoal, partilhado como está. Issues e forks bem-vindos.

## Novidades (dez 2026)

- **TV Samsung**: volume real por UPnP com leitura, IP Control (canal digital direto, fonte, mudo, detalhe), WebSocket persistente para teclas/apps/texto.
- **PS5**: botões Remote Play em fundo (sem janela/overlay, daemon local com sessão reutilizada), captura de frame do stream, wake/repouso e timer.
- **PC**: monitor em standby sem desligar o PC (`/pc/monitor`).
- **IA local** (`ia_modulo.py`): rotas `/ia/*` para Ollama só em localhost (estado, modelos, perguntar, descarregar), lista de modelos permitidos.
- **Robô**: sucção máxima, limpeza por divisão pelo nome, estado atual.
