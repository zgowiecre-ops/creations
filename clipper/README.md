# GTA Clipper

App para Windows que transforma lives de GTA 6 em Shorts e agenda no YouTube. Ele faz sozinho tudo, menos a sua aprovação.

## Instalação (5 minutos, uma vez)
1. Baixe o **`GTAClipper-Setup.exe`** na página de *Releases* do repositório (ou em *Actions*, último build, seção *Artifacts*) e execute. Não precisa de administrador.
2. O painel abre no navegador (`http://localhost:8765`) e mostra uma lista de configuração. Faça cada item:
   - **Claude Code:** botões *Instalar* e *Fazer login*. O app usa a sua assinatura do Claude, não a API.
   - **ElevenLabs:** cole a chave em *Configurações*.
   - **YouTube:** cole o `client_secret.json` (OAuth do Google Cloud) e clique em *Conectar*. Opcionalmente, cole a chave de API para a pesquisa semanal.
   - **GPU NVIDIA (opcional):** o botão *Ativar* baixa as bibliotecas CUDA (~1 GB). Com elas, o Whisper transcreve a live inteira.
3. Pronto. Por padrão o app inicia junto com o Windows e trabalha em segundo plano.

## O que acontece sozinho
| Quando | O quê |
|---|---|
| Todo dia, 04:00 | Escolhe o streamer da vez (rodízio por prioridade), acha o VOD mais recente de GTA 6 e gera 4 cortes |
| Arquivo novo em `inbox` | Processa na hora (nome: `chave__qualquer.mp4`, ex.: `xqc__live.mp4`) |
| Link colado no painel | Processa na hora |
| Segunda, 08:00 | Pesquisa os Shorts de GTA 6 que bombaram na semana |
| Domingo, 08:00 | Monta um **ranking #3 → #1** com os melhores cortes da semana (formato dos canais que mais crescem) |
| Sexta, 08:00 | Ranking dos seus cortes; o Sonnet reescreve o *playbook* de seleção com base no que funcionou |
| Você clica *Aprovar* | Upload agendado no próximo horário livre (12:00 / 19:00) |

## Formato dos cortes (baseado em 920 vídeos analisados pelo Virlo)
- **15–35s**, um momento só, começando direto na fala mais forte do streamer.
- **PIP**: jogo em tela cheia + facecam grande sobreposta (formato dominante nos outliers; a tela dividida era o menos comum).
- Gancho em texto nos primeiros 3s (story tease ou pergunta), legenda palavra a palavra, sem narração de IA.
- Prioridade de momentos: reações a finais da história → comédia com NPC → azar/perdas → aparições/easter eggs → rádio/música.

## Como cada corte é feito (e onde roda)
| Etapa | Onde | Custo |
|---|---|---|
| Baixar **só o áudio** da live (~10x menor que o vídeo) | seu PC (yt-dlp) | grátis |
| Medir volume e picos de grito/risada | seu PC | grátis |
| Transcrever 24 trechos candidatos (ou a live inteira, com GPU) | seu PC (Whisper local) | grátis |
| Pontuar fala + volume e enviar os 12 melhores trechos | seu PC | grátis |
| Escolher os 4 cortes e escrever gancho, título e tags | **Claude Sonnet (assinatura)**, 1 chamada por live | ~poucos mil tokens |
| Baixar **só os ~50s de cada corte** em 1080p | seu PC (yt-dlp) | grátis |
| Detectar onde está a webcam (aprende a posição de cada streamer; cena sem webcam vira tela cheia) | seu PC (YuNet/OpenCV) | grátis |
| Cortes rápidos (remove pausas) + zoom no rosto no pico da reação | seu PC | grátis |
| Legenda palavra a palavra precisa | **ElevenLabs Scribe**, só os ~30s finais | centavos |
| Render 1080x1920 (NVENC/QuickSync/AMF se houver GPU) | seu PC (ffmpeg) | grátis |

Se a ElevenLabs falhar, a legenda vem do Whisper local. Se o limite do Claude acabar, o VOD fica na fila e é processado no ciclo seguinte.

## Configurações úteis
- **Painel → Configurações:** chaves e lista de streamers. Se a detecção automática da webcam errar para algum streamer, troque `facecam: auto` por `{x, y, w, h}`.
- **`%LOCALAPPDATA%\GTAClipper\config.yaml`:** horários, duração dos cortes (20–45s), quantos cortes por live, aprovação automática (`auto_approve_min_score`).
- **`insights.txt`:** o playbook que a IA segue. Ele é atualizado toda sexta automaticamente.

## Desenvolvimento
```
pip install -r requirements.txt
python launcher.py            # painel + agendador
python launcher.py run        # um ciclo e sai
python launcher.py selftest   # verifica ffmpeg, Whisper, detector de rosto e render
```
O `.github/workflows/build-windows.yml` gera o instalador num Windows real, roda o autoteste dentro do `.exe` empacotado e publica o `GTAClipper-Setup.exe`.

## Avisos
- Corte apenas streamers que autorizam cortes, com crédito (a descrição já leva o crédito automaticamente).
- Revise cada corte antes de aprovar: a IA pode errar o contexto.
- O app chama o Claude Code no seu PC para uso pessoal, dentro dos limites da sua assinatura.
