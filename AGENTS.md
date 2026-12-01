# pdf-to-markdown: guia para quem mantém

Leia antes de mudar qualquer coisa. Vale para pessoas e para agentes de IA. O README explica o conversor e as
heurísticas; `docs/decisoes.md` (PM-001 em diante) registra por que cada coisa é como é.

## O que é e quem usa

Normalizador de documentos: PDF entra, sai Markdown (para pessoas) ou `NormalizedDocument v1` (para sistemas). Não
interpreta edital (PM-007) e não chama LLM (PM-009).

- **Automation Core (Radar):** o consumidor de produção. Roda como o serviço `normalizador` do compose do Core, só na rede
  interna, e chama `POST /api/normalized-document`. A imagem é `pdf-to-markdown:<sha do commit>`.
- **Interface web** em `/` e rotas de Markdown (`/api/convert` e afins), para uso manual.

## Regras de mudança

1. **`CONVERTER_VERSION` sobe sempre que o mesmo PDF puder sair diferente** (`app/normalized/builder.py`). O Core
   reaproveita conversões pelo hash do PDF e por essa versão (PM-003): esquecer de subir faz ele servir a conversão antiga.
   Mudança que não altera saída (como a PM-011) mantém a versão, e isso se prova pelo `normalized_content_hash` igual.
2. **O schema v1 é contrato** (`schemas/normalized-document.v1.schema.json`). Campo novo opcional pode; remover, renomear
   ou mudar o sentido de um campo é v2, numa rota nova, com o Core avisado.
3. **Códigos de resposta também são contrato com o Core:** 400 (`file_too_large`, `not_a_pdf`...) e 422 são definitivos,
   o Core não repete; 500, 503 e 504 são transitórios, ele repete com espera. Não troque um pelo outro.
4. **Toda mudança passa por `ruff check .` e `pytest`.** O CI (GitHub Actions, gratuito em repositório público) roda os
   dois em Linux com tesseract, monta a imagem e prova o tempo-limite sob as restrições do Core
   (`scripts/smoke_timeout.sh`). Os testes de `/proc` e de OCR só rodam em Linux com tesseract.
5. **Decisão nova vira PM-xxx em `docs/decisoes.md`.** Decisão não se apaga: a nova revoga a antiga.

## Dependências

`requirements.txt` lista o que o serviço usa; `constraints.txt` trava todas as dependências, diretas e indiretas, nas
versões que o CI testou. Sem a trava, remontar a imagem traria outro pdfminer.six, pypdfium2 ou Pillow, e o mesmo PDF
poderia sair diferente sem `CONVERTER_VERSION` nova. A base da imagem fica presa ao Debian trixie pelo mesmo motivo (o
tesseract vem dele).

Para atualizar:

1. Mude a versão em `requirements.txt` e em `constraints.txt` (e as indiretas que ela exigir).
2. Rode a bateria e o benchmark (`scripts/benchmark_editais.py`, com os PDFs reais) e compare o `normalized_content_hash`
   de antes e de depois. Igual: a versão fica. Diferente: suba `CONVERTER_VERSION` e registre a PM.
3. `pypdf` só os testes usam, em `requirements-dev.txt`. Ele não entra na imagem.

## Publicar no Core

O runbook é do Core (`docs/radar/modo-sombra.md` e `docs/deploy.md` do automation-core). Em resumo:

1. Imagem a partir de um commit revisado da `main`: `git archive <sha> | docker build -t pdf-to-markdown:<sha> -`, fora
   do servidor, e `docker save | ssh | docker load`.
2. `NORMALIZADOR_TAG=<sha>` no `.env` do Core e recriar só o serviço `normalizador`. A imagem anterior fica no servidor
   para voltar.
3. Limites no `.env` do Core, com o prefixo `NORMALIZADOR_` (`NORMALIZADOR_MAX_UPLOAD_BYTES`,
   `NORMALIZADOR_CONVERSION_TIMEOUT_SECONDS`...). O Core desiste em `Normalizador__TimeoutSeconds`, que precisa ficar 60 s
   acima do `CONVERSION_TIMEOUT_SECONDS`: mudou um, muda o outro.

A referência ao repositório no runbook do Core (`lucas-goncalves-cav/pdf-to-markdown`) muda com a transferência; o
GitHub redireciona o endereço antigo, mas o texto deve ser atualizado.

## Operação

- **Medir uma conversão por vez.** Em paralelo, cada uma sai até 2,5 vezes mais lenta e a medida engana.
- **Custo de referência** (1,5 CPU): edital de texto, segundos; relação de candidatos de 300 páginas, 130 a 200 s e cerca
  de 120 MB; página escaneada com OCR, 13 a 20 s cada.
- **Conversões simultâneas:** `MAX_CONCURRENT_CONVERSIONS` (padrão 2). Passou disso, a resposta é 503 `server_busy`.
  Cada conversão é um processo com o PDF inteiro: aumentar pede memória. No Core a fila do Radar tem um executor só, então
  ele nunca passa de uma.
- **Sem autenticação nem limite por cliente.** Não exponha à internet sem um proxy na frente que autentique e limite. O
  `docker-compose.yml` publica a porta em todas as interfaces do host; para uso local, prefira `127.0.0.1:8000:8000`.

## Onde ele vai mal

Na seção "Where this does badly" do README: tabelas escaneadas, várias colunas, tabelas sem borda, imagens, conteúdo
girado. Antes de prometer algo a partir do conversor, confira lá.
