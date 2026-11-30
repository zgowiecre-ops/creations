# GTA 6 Clipper

Transforma VODs de streamers de GTA 6 (em inglês) em Shorts de 60–90s: facecam em cima, gameplay embaixo, gancho de 5s (texto + narração) e legenda palavra a palavra. Você aprova num painel local e o vídeo é agendado no YouTube.

## Fluxo diário (~5 min seu)
1. **Baixe 1 VOD por dia** com sua ferramenta e salve em `inbox/` com o nome `CHAVE__qualquer.mp4` (ex: `xqc__2026-11-30.mp4`). As chaves estão em `config.yaml`.
2. Às 3h o **Agendador de Tarefas** roda `rodar_diario.bat`, que gera 4 cortes em `output/`.
3. Abra `painel.bat`, assista, ajuste o título se quiser e clique **Aprovar** em 2. Eles entram nos horários 12:00 e 19:00 do próximo dia livre.

## O que acontece por dentro
| Etapa | Custo |
|---|---|
| Detecta os 8 trechos mais "barulhentos" (gritos, risadas, picos) só pelo áudio | grátis |
| Transcreve só esses 8 trechos de 2,5 min (~20 min por VOD) com o ElevenLabs Scribe | baixo |
| 1 chamada ao Claude Haiku escolhe 4 cortes e escreve gancho, narração, título e tags | ~US$0,01 |
| ffmpeg monta o vídeo 1080x1920, legendas, gancho, narração TTS e áudio normalizado em -14 LUFS | grátis |
| YouTube API faz o upload como privado com `publishAt` | grátis |

## Instalação (uma vez, Windows)
1. Instale o Python 3.11+ (marque "Add to PATH").
2. Dê dois cliques em `instalar.bat` (instala o ffmpeg e as dependências).
3. Edite o `.env` com as chaves da ElevenLabs e da Anthropic.
4. **YouTube:**
   - No Google Cloud Console, crie um projeto e ative a **YouTube Data API v3**.
   - Crie uma credencial OAuth do tipo **App para computador**, baixe o arquivo e salve como `client_secret.json` nesta pasta.
   - Na tela de consentimento OAuth, adicione seu e-mail como usuário de teste.
   - Rode `.venv\Scripts\python clipper.py auth` e faça login no canal.
   - Os uploads de projetos que não passaram pela auditoria da API ficam travados como privados. Peça a auditoria (é grátis) em https://support.google.com/youtube/contact/yt_api_form. Até ela sair, aprove no painel e agende pelo YouTube Studio.
5. **Facecam de cada streamer** (cada um usa uma posição diferente):
   - Rode `.venv\Scripts\python clipper.py frame inbox\xqc__vod.mp4 --at 900`.
   - Abra o `frame.png` gerado, meça o retângulo da webcam (o Paint mostra os pixels no rodapé) e preencha `facecam: {x, y, w, h}` em `config.yaml`.
   - Isso é feito uma vez por streamer. Se o streamer mudar o layout, meça de novo.
6. **Agendador de Tarefas:** crie uma tarefa diária às 03:00 que execute `rodar_diario.bat`.

## Ajustes comuns (`config.yaml`)
- `clip.per_vod`: quantos cortes gerar por VOD.
- `render.narration: false`: deixa só o texto, sem a voz da IA.
- `render.facecam_height`: aumenta ou diminui a área da facecam.
- `youtube.slots`: horários de postagem.
- `prompt_select.txt`: critérios de escolha dos cortes e estilo do gancho.

## Rotina semanal (adaptada do post da Virlo, sem custo)
Crie mais 2 tarefas no Agendador de Tarefas:
- **Segunda 08:00, `pesquisa_segunda.bat`:** busca Shorts de GTA 6 dos últimos 7 dias que fizeram muito mais views que a média do próprio canal ("outliers"). Gera o `relatorio_pesquisa.md` (com links para assistir) e o `hooks_semana.txt`, que a IA passa a usar como referência de estilo ao escrever ganchos e títulos. Gasta cerca de 500 de 10.000 unidades da cota diária gratuita.
- **Sexta 20:00, `revisao_sexta.bat`:** faz um ranking dos seus cortes publicados por views e por streamer (`relatorio_semana.md`). Os ganchos acima da média vão para o `meus_melhores.txt`, e a IA repete o que funcionou.
- Na sexta, leia o relatório e suba em `config.yaml` a prioridade dos streamers que mais renderam.

**Chave da API:** no mesmo projeto do Google Cloud, crie uma credencial do tipo **Chave de API** e cole no `.env` como `YOUTUBE_API_KEY`.

**Limite em relação ao Virlo:** a API do YouTube não mostra o texto na tela nem o roteiro dos vídeos de outros canais, então usamos o título como indicador do gancho. Se depois você assinar o Virlo, dá para trocar essa fonte.

## Avisos
- Só corte streamers que autorizam cortes, e guarde a prova.
- Revise cada corte antes de aprovar: a IA pode errar o contexto.
