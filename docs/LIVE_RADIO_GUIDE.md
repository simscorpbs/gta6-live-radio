# Guia de Rádio ao Vivo no GTA VI (PS5 Pro)

O sistema reúne Spotify, oito slots de rádio ao vivo, AirPlay 1 do iPhone, dois apps no iFruit e controle pelo Web Remote. O áudio chega ao jogo pelo bridge em PCM estéreo a 48 kHz. Para começar, deixe o mod e o bridge ativos, conecte o PS5 e o dispositivo de controle à rede adequada e abra `http://<PS5_IP>:8788` no navegador. Se o bridge estiver em outra máquina, configure o endereço dele no ambiente de instalação com `<VPS_IP>` ou o host local correspondente; não publique credenciais no Web Remote.

## Roda de rádio e carro

1. Entre em um carro e abra a roda de rádio. Escolha **Spotify** ou um dos oito slots brasileiros. A estação padrão configurada no Web Remote também é sintonizada automaticamente ao entrar no veículo.
2. O Spotify mostra a capa da faixa em execução na roda: imagem de 256 × 256 convertida para BC7. Os oito slots usam logos de 256 × 256 em BC7/BC1. A apresentação depende dos assets e da estação estarem carregados no jogo.
3. O áudio acompanha o carro. A pé, ele fica desligado por padrão; habilite **Fone a Pé** no menu se quiser continuar ouvindo fora do veículo.
4. Na estação Spotify, segure a roda (**Esquerda** no direcional): **R2** avança, **L2** volta e **Triângulo** alterna reprodução/pausa. A dança no BPM usa a batida estimada do áudio quando disponível.

Os slots iniciais são **Metropolitana FM**, **Jovem Pan FM**, **Alpha FM**, **89 FM Rádio Rock**, **Mix FM**, **Antena 1**, **Band FM** e **FM O Dia**. Cada um pode ser renomeado, desativado ou trocado por outra rádio; frequência e gênero são rótulos editáveis. Os logos iniciais são os assets das emissoras incluídos no bridge. A disponibilidade do áudio depende do stream público de cada emissora.

## Dois apps no iFruit (60 FPS)

Abra o iFruit com **Seta para Cima** e selecione o app. Com o telefone aberto, **R3** é o atalho para abrir/sair da interface integrada.

- **Spotify:** telas **Tocando**, **Playlists** (até 60 itens carregados), **Faixas** e **Áudio/AirPlay**; mostra capa, estado e controles de reprodução. Navegar pelas playlists e faixas requer o modo Web API Completa.
- **Rádio:** dial das oito emissoras ao vivo, indicação da estação ativa e controles relacionados ao rádio do carro. Sintonize um slot pelo Web Remote ou pela roda para abrir o contexto dessa emissora.

A interface do telefone é renderizada localmente a 60 FPS; capas, metadados e disponibilidade dos streams ainda dependem da rede.

## AirPlay 1 nativo do iPhone

1. Coloque iPhone e PS5 na mesma rede Wi-Fi local e mantenha o mod ativo.
2. No iPhone, reproduza áudio em YouTube, Apple Music, Reels ou outro app com saída AirPlay. Abra o seletor de áudio/AirPlay e escolha **GTA VI Car Radio**.
3. Entre no carro para ouvir no sistema de rádio. O Web Remote mostra o estado da conexão e, quando o app de origem permite, comandos de reprodução.

O recebimento é **AirPlay 1**. A descoberta local e a reprodução dependem da rede, do app emissor e de suas permissões; AirPlay 2 está no [roadmap](ROADMAP_STREAMS.md).

## Editor visual dos oito slots (`:8788`)

No navegador, abra `http://<PS5_IP>:8788`, entre em **Rádios Brasileiras ao Vivo (FM)** e clique **Configurar 8 Slots**. Escolha o slot e:

1. Ajuste **Slot Ativo**, **Nome na Roda**, **Frequência**, **Cidade**, **Gênero** e **Cor da Marca**.
2. Cole a **URL do Stream Principal** e, se houver, uma **URL Fallback**. Use links diretos Icecast, HLS, MP3 ou AAC aceitos pelo bridge. Clique **Testar Stream** para checar a URL antes de salvar; um teste bem-sucedido não garante que a emissora ficará online continuamente.
3. Para o logo, cole a URL de uma imagem PNG/JPG em **Aplicar URL** ou escolha um arquivo PNG/JPEG/WebP do celular ou PC e clique **Enviar imagem**. O bridge prepara PNG 256 × 256 e texturas de 256 × 256 **BC7 (64 KB)** e **BC1 (32 KB)** para o PS5.
4. Clique **Salvar Slot**. Em **Preferências das Rádios & Normalizador**, selecione a estação padrão ao entrar no carro, ative **Normalizador de Volume (AGC)** e escolha o nível (**−16 dB**, **−14 dB** ou **−11 dB**); clique **Salvar preferências**.

O AGC reduz diferenças de volume entre emissoras. Comece pelo padrão de −14 dB e ajuste conforme a fonte; ganho excessivo pode alterar a dinâmica percebida. O editor também exibe saúde dos streams e permite voltar ao Spotify.

## Spotify: Zero-API ou Web API Completa

| Modo | Configuração | O que aparece |
| --- | --- | --- |
| **Zero-API** | Sem credenciais do Spotify Developer Dashboard; conecte pelo app Spotify ao dispositivo **GTA VI Radio** via Spotify Connect. | Reprodução, faixa atual e capa obtida por oEmbed quando disponível. As listas de playlists e busca não são oferecidas nesse modo. |
| **Web API Completa** | Configure suas próprias credenciais OAuth do Spotify no bridge, fora do repositório, e conclua a autorização da conta. | Além da reprodução, navegação em playlists e faixas no iFruit e no Web Remote, conforme permissões da conta. |

Zero-API significa **sem chave de desenvolvedor para o Web API**, não ausência de autenticação ou de conexão com o Spotify. A disponibilidade do Spotify Connect e do catálogo depende da conta, da região e do serviço. Nunca coloque client secret, token ou arquivo de sessão na documentação ou no repositório.

## Se algo não tocar

- Confirme que o bridge e o mod estão ativos e que `http://<PS5_IP>:8788` abre na rede usada pelo navegador.
- Confira a estação padrão, o estado **Slot Ativo** e **Testar Stream**; experimente a URL fallback se a principal falhar.
- Para Spotify, confirme o dispositivo **GTA VI Radio** no app Spotify e o modo de autenticação escolhido. No Zero-API, a ausência de playlists é esperada.
- Para AirPlay, confirme que o iPhone encontra **GTA VI Car Radio** na rede local e que o app de origem envia áudio por AirPlay.
