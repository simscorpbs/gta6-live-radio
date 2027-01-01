# Roadmap técnico de novos streams

Este roadmap parte do [rádio ao vivo existente](LIVE_RADIO_GUIDE.md). As fases abaixo são **planejadas**; não indicam provedores já integrados. O objetivo é encaixar novas fontes no bridge sem alterar a roda de rádio, o mixer do carro ou o contrato consumido pelo iFruit e pelo Web Remote.

## Contrato modular `StreamProvider`

Cada provedor implementará o mesmo ciclo: `probe(config)`, `start(selection)`, `read_pcm()`, `metadata()`, `health()` e `stop()`. O adaptador entrega **PCM estéreo 48 kHz**, em blocos com sequência e carimbo de tempo; decodificação, remuestreamento, reconexão e buffer ficam no bridge. Metadados usam campos estáveis (`source_id`, estação/faixa, artista, título, duração quando conhecida, URL canônica e instante da atualização). A arte vira **PNG 256 × 256** para a interface e **BC7/BC1** para as texturas PS5. `health()` expõe estado, última amostra recebida, latência, falhas consecutivas e erro sanitizado, sem tokens ou URLs privadas.

O seletor de fonte gerencia um provedor ativo por sessão, cancela o anterior ao trocar de estação e preserva o último estado válido durante reconexões curtas. O normalizador de volume e o rastreador de BPM operam depois da conversão para PCM, de forma comum a todos os provedores. Cada integração deve ter testes de stream indisponível, metadados ausentes, troca rápida, atraso e recuperação.

## Fase A — descoberta e cobertura de rádios

**YouTube Music:** prototipar um adaptador com `yt-dlp`/Innertube para seleção, metadados e áudio; validar estabilidade, limites de serviço e direitos de uso antes da distribuição. A implementação deve isolar mudanças do serviço, cachear metadados e recusar URLs expiradas sem bloquear o mixer.

**TuneIn / RadioBrowser:** indexar a busca de **30.000+ rádios do mundo** diretamente no Web Remote, com filtros por país, idioma, gênero e codec. Após selecionar uma emissora, testar o stream, mostrar saúde e permitir fixá-la em um dos oito slots. Normalizar URLs/redirects, deduplicar resultados e manter fallback para catálogos indisponíveis. Entrega da fase: busca utilizável, áudio PCM no carro e atualização de capa/logo sem regressão dos oito slots atuais.

## Fase B — bibliotecas e áudio pessoal

Adicionar **SoundCloud**, **Podcasts/RSS** e **Apple Music / AirPlay 2** como provedores separados. SoundCloud e Apple Music exigem revisão das APIs e autorizações disponíveis; o adaptador não deve embutir credenciais de terceiros. Podcasts precisam de parser RSS, download progressivo, retomada de episódio, duração e arte. AirPlay 2 requer estudo de descoberta, sincronização e compatibilidade com o receptor atual de AirPlay 1. Entrega da fase: autenticação isolada por provedor, retomada confiável e controles consistentes no iFruit.

## Fase C — DJ IA em português

Gerar locuções curtas em português com **edge-tts** ou **ElevenLabs** (opção configurável). O roteiro pode anunciar faixas, clima e trânsito de Vice City, desde que esses dados tenham fonte verificável no jogo ou em serviço autorizado. O mixer aplica **ducking de −8 dB** somente durante a fala, com rampas de entrada/saída, limite de frequência das chamadas e botão para desligar. Cache local de falas evita atrasos; falha do TTS nunca interrompe a música. Entrega da fase: voz inteligível, medição de latência e ausência de cliques na transição.

## Fase D — tiles nativos e textura

Investigar **append de tiles 100% novos** em `_homeScreenDynamicAppList` do iFruit, sem substituir nenhum app original. Mapear a estrutura, ciclo de vida, índices, foco e persistência; só então criar tiles próprios para Spotify e Rádio com restauração segura ao sair do mod. Em paralelo, diagnosticar o **`TexHdr` de 1 KB**: comparar cabeçalho, formato, tamanho, alinhamento e referências de textura com assets válidos e verificar re-streaming. Entrega da fase: tiles novos estáveis após abrir/fechar o telefone e carregar save, com documentação do layout `TexHdr` e testes de regressão dos apps originais.

## Critérios para avançar

Uma fase fica pronta quando o stream toca no carro, para ao sair salvo **Fone a Pé**, mantém metadados/capa coerentes, recupera falhas sem travar os 60 FPS do iFruit e não expõe credenciais no Web Remote ou em logs. Medir tempo até áudio, latência, taxa de reconexão e uso de CPU/memória no PS5 e no bridge antes de habilitar novos provedores por padrão.
