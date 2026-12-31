# GTA VI Live Radio

Bridge comunitária para PS5 Pro: Spotify Connect, oito rádios FM personalizáveis e áudio PCM estéreo 48 kHz. Código MIT. Este repositório fornece o serviço de bridge; o mod de PS5 e o Web Remote são componentes separados.

```text
PS5 Pro (mod) ⇄ :8790 Bridge (VPS/PC) ⇄ Spotify Connect (Soloist opcional)
                         │             ⇄ 8 streams FM (ffmpeg)
                         └──────────── ⇄ iPhone / AirPlay 1 (via captura de áudio externa)
Web Remote separado (:8788) ───────────⇄ API da Bridge (:8790)
```

## Início rápido (3 passos)

1. Clone o repositório. Para Docker: `cp .env.example data/.env && docker compose up -d --build`. Para Linux com systemd: `sudo ./install.sh` (exige Python 3.10+, ffmpeg, PulseAudio e acesso a pip). A bridge responde em `http://SEU_SERVIDOR:8790/api/status`.
2. Em `data/.env`, escolha **Zero-API** com `ZERO_API_MODE=1` e coloque seu binário Soloist autorizado em `bin/soloist` (Docker) ou `/opt/gta6-live-radio/bin/soloist` (systemd); conecte o dispositivo pelo app Spotify. Para **Full Web API**, use `ZERO_API_MODE=0`, preencha `SPOTIFY_CLIENT_ID`, `SPOTIFY_CLIENT_SECRET` e `SPOTIFY_REDIRECT_URI`, e registre exatamente esse URI no painel Spotify. O renderer Soloist continua necessário para áudio Spotify. Reinicie a bridge após editar. Nunca publique o arquivo `.env` ou credenciais do renderer.
3. Edite os oito slots em `data/stations.json`, criado na primeira execução a partir de `bridge/stations.default.json`. O Web Remote complementar em `:8788`, quando instalado, usa `/api/radio/config` e `/api/radio/slots/{slot}` para editar slots e enviar logos; `:8788` não é servido por este pacote. Imagens personalizadas para PS5 precisam do encoder `bc7_icon` em `bin/`; PNG da interface pode ser gerado sem ele. Proteja a API antes de expor a bridge na Internet: configure `PS5_STREAM_TOKEN` e use proxy HTTPS ou rede privada.

`docker compose` monta `./data` em `/app/data`; o instalador usa `/opt/gta6-live-radio/data`. Logs: `docker compose logs -f` ou `journalctl -u gta6-live-radio -f`. Portas: 8790 HTTP/PCM; 8791 callback OAuth local. Oito URLs padrão são exemplos públicos de emissoras e podem mudar. Respeite os termos de cada serviço e emissora.

## Extensões

`bridge/providers/base.py` define `StreamProvider`: identificador, capacidades, metadados, capa, PCM 48 kHz e saúde. É um contrato de extensão; os fluxos atuais ainda usam a implementação legada da bridge. Integração e registro de novos providers fazem parte do roadmap.

## Roadmap público

- [ ] YouTube Music, Apple Music e SoundCloud
- [ ] TuneIn e navegador RadioBrowser
- [ ] Podcasts / RSS
- [ ] AirPlay 2
- [ ] AI DJ em PT-BR
- [ ] Novo tile nativo no iFruit
- [ ] Interface Web Remote integrada e registro de providers

## English

A community bridge for PS5 Pro with Spotify Connect and eight configurable live FM slots. Run `cp .env.example data/.env && docker compose up -d --build`, or `sudo ./install.sh` on Linux. Choose Zero-API or Full Web API in `data/.env`; Spotify audio requires your own authorized Soloist renderer. Edit `data/stations.json` after first boot. The companion Web Remote on port 8788 and the PS5 mod are separate components. Keep credentials private and protect port 8790 before Internet exposure.

Run checks with `python3 -m unittest discover -s bridge/tests -v` and `python3 -m py_compile bridge/*.py bridge/providers/*.py`.
