# Decisões

Registro das decisões deste repositório que valem para quem integra com ele. A arquitetura
da automação do Esquematiza está no Google Drive (pasta "11 - Automação Inteligente e
Distribuição"): o doc 14 (Edital Analyzer e Content Diff) define o papel deste serviço, e o
doc 22 (Roadmap, adendo 19) pede o benchmark que motivou estas decisões. Se algo aqui
contradisser o Drive, vale o Drive.

## PM-001. NormalizedDocument v1 é o contrato entre sistemas; Markdown fica para pessoas

**Data:** 22/10/2026

O Edital Analyzer (no Automation Core) precisa apontar cada fato para a página e o trecho do
PDF oficial (doc 14, seções 4 e 13). Markdown perde página, posição, origem do texto e o que
não foi lido. Por isso o contrato máquina a máquina é o `NormalizedDocument v1`, JSON com
schema canônico em `schemas/normalized-document.v1.schema.json`, servido em
`POST /api/normalized-document` e pela linha de comando `python -m app.normalized`.

As rotas de Markdown continuam iguais e servem leitura humana.

## PM-002. Evidência por linha e por linha de tabela, em pontos, com origem no topo

Cada bloco traz `spans`: um por linha de texto, com página, caixa `[x0, top, x1, bottom]` e o
intervalo `[start, end)` do texto do bloco que veio daquela linha. Um trecho citado pelo
Analyzer (bloco e intervalo de caracteres) chega assim à linha exata, mesmo num parágrafo que
atravessa páginas. Tabelas trazem a página e a caixa de cada linha. Coordenadas em pontos do
PDF, origem no canto superior esquerdo, as mesmas do pdfplumber.

## PM-003. Identidade determinística; cache é do chamador

`document_id` deriva do SHA-256 do PDF, da versão do conversor e das opções que tiveram
efeito: limite de páginas não atingido e OCR num documento sem página escaneada não contam.
`normalized_content_hash` cobre páginas, blocos, tabelas e seções em JSON canônico e não
inclui `generated_at`. O mesmo PDF convertido do mesmo jeito tem o mesmo id e o mesmo hash.

O serviço não guarda estado. Quem chama (o adapter do Core) consulta o próprio armazenamento
pelo hash do PDF e pela versão do conversor antes de pedir conversão: parse once (doc 14,
seção 13). `CONVERTER_VERSION` sobe sempre que uma mudança puder alterar a saída do mesmo
PDF.

## PM-004. Quality gate documental dentro do contrato

Para cada página com camada de texto, o conversor conta letras e dígitos disponíveis e
emitidos (tabelas, linhas, rodapés removidos de propósito e carimbos girados contam como
lidos). A razão é a `coverage`. Abaixo de 0,98 a página recebe `LOW_TEXT_COVERAGE`, acima
de 1,02 recebe `TEXT_DUPLICATED`.

`quality.status`:

- `ok`: tudo lido da camada de texto com cobertura completa;
- `degraded`: OCR, truncamento, página não lida, cobertura baixa ou conteúdo girado;
- `unreadable`: nada saiu.

`quality.fallback_pages` lista as páginas que o consumidor deve ler do PDF se precisar delas
(doc 14: fallback só das páginas necessárias). A contagem por letras e dígitos, e não por
palavras, faz a junção de palavra hifenizada não parecer perda.

## PM-005. Texto girado

Carimbo de assinatura digital na margem (TCE-SP: "Documento assinado digitalmente...") é
texto girado. Agrupado por altura, virava uma letra por linha no meio dos parágrafos (22% de
texto espúrio no benchmark). Regra: texto girado fora de tabela em até 4 colunas é carimbo,
fica fora das linhas e gera `SIDEWAYS_TEXT_SKIPPED`. Com mais colunas é conteúdo (anexo em
paisagem desenhado girado): é mantido, sai fora de ordem e a página entra em
`fallback_pages` com `SIDEWAYS_CONTENT`. Ler conteúdo girado em ordem fica como gap.

## PM-006. Correções no conversor: refactor localizado, não substituição

O benchmark (`docs/benchmark-editais.md`) classificou o ativo como **REUSE WITH ADAPTER com
REFACTOR localizado** (doc 05, item 4): a extração é boa (perda abaixo de 0,25% em todos os
editais depois das correções), e os defeitos achados eram pontuais:

- letra de alínea (`a)`, `b)`) descartada em item de lista;
- item de lista quebrado em duas linhas virava item mais parágrafo solto;
- título numerado em caixa alta no corpo (`1. DAS DISPOSIÇÕES PRELIMINARES`) virava item de
  lista, sem seção;
- rodapé terminado em número de página sem marcador (`... | CONCURSO PÚBLICO 37`) não era
  removido e partia frases ao meio;
- texto dentro da área de uma tabela mas fora de qualquer célula (rodapé do SEI sob tabela
  que passa da página) se perdia.

Cada correção tem teste. Nenhuma reescreve o pipeline.

## PM-007. Este serviço não interpreta edital

Cargo, vagas, remuneração, banca, datas, etapas, requisitos e conteúdo programático são do
Edital Analyzer, no Automation Core (doc 03, seção 7.1; WORKSPACE.md). Aqui só existem
estrutura documental (página, bloco, título, parágrafo, lista, tabela, seção) e evidência.
Nenhuma regra deste repositório conhece concursos.

## PM-008. OCR continua reservado a página sem texto

Nenhum dos cinco editais oficiais do benchmark tinha página escaneada. O OCR foi medido com
páginas reais rasterizadas, comparando o texto do OCR com a camada de texto original do
mesmo PDF. Páginas lidas por OCR saem com `text_source: "ocr"`, confiança média e aviso
`OCR_USED`, e o documento fica `degraded`.

## PM-009. Sem LLM

Nada neste repositório chama modelo de linguagem. Conversão e quality gate são
determinísticos.

## PM-010. Tempo-limite por conversão, em processo próprio

**Data:** 25/10/2026

O Core desiste depois de `Normalizador__TimeoutSeconds` (300 s), mas a conversão rodava numa
thread, que o Python não sabe interromper: o trabalho seguia gastando CPU e memória sem
ninguém esperando. Agora cada conversão roda num processo filho, em sessão nova; o filho e
os `tesseract` que ele inicia formam um grupo de processos. Em `CONVERSION_TIMEOUT_SECONDS`
(padrão 240) o grupo inteiro leva `SIGKILL`, todo processo dele é colhido (o servidor é PID 1
no container e se registra como subreaper fora dele), o diretório temporário próprio do
filho em `/tmp` é apagado e a resposta é `504` com `code: conversion_timeout`. Filho que
morre sem responder (OOM, bug) vira `500` com `code: conversion_failed`.

- **240 s:** o normalizador precisa responder antes de o Core desistir; os 60 s de folga
  cobrem upload de até 30 MB, partida do filho, serialização do documento e volta. O pior
  edital do benchmark levou 35 s sem OCR. OCR nem sempre cabe: com 1,5 CPU uma página
  escaneada levou de 13 a 20 s, então um escaneado de mais de uma dúzia de páginas não termina
  em 240 s, e um de 30 páginas (`OCR_MAX_PAGES` padrão) pediria até dez minutos. Ele passa a
  receber 504 em 240 s, onde antes o Core desistia em 300 s e a conversão seguia. Fazê-lo
  terminar é questão de `OCR_MAX_PAGES` ou de CPU, não deste limite.
- **504, não 422:** conversão que não terminou não diz nada sobre o arquivo; noutro momento
  ela pode terminar. O Core trata 5xx como falha transitória, com backoff, até o máximo de
  tentativas. O contrato do NormalizedDocument não muda e `CONVERTER_VERSION` continua 1.1.0.
- **Resposta em JSON, não pickle:** o filho é quem lê o arquivo não confiável, e o que ele
  devolve não pode executar código no servidor.
- **Custo:** de meio a um segundo por conversão, para iniciar o Python e importar o
  pdfplumber. A linha de comando (`python -m app.normalized`) continua sem limite.

## PM-011. Cada página é fechada assim que é lida

**Data:** 17/11/2026

O pdfplumber guarda tudo o que leu de uma página (caracteres, réguas, caixas) até a página ser
fechada, e só fecha todas quando o arquivo fecha. Num edital, de algumas dezenas de páginas, isso
nunca apareceu. Numa relação de candidatos da FGV, com milhares de objetos por página, as 300
páginas que o Core converte chegaram a 3,2 e 3,8 GB, acima dos 2 GB do container no Core: o kernel
matava a conversão (`500`, `conversion_failed`, os três achados do pmespsoldado25 em 15 e 16/11),
e onde ela não morria antes, o limite de tempo cortava (`504`, mpu2025, tcepe e tjms25).

- **O que mudou:** o extrator fecha cada página logo depois de lê-la, num `finally`, com OCR ou
  sem, com erro ou sem. Nada lê a página de novo depois que a seguinte começa. O teste
  `test_closes_each_page_before_reading_the_next` reprova se a página anterior ainda segura os
  objetos quando a próxima começa (visto reprovando sem a mudança).
- **Medido** com os PDFs oficiais, 300 páginas convertidas, nos limites do compose do Core: o MPU
  (517 páginas) de 3.186 MB para 120 MB de pico, o TCE-PE (399 páginas) de 3.776 MB para 117 MB, e
  o local de prova da PM-SP (173 páginas), que morria com 4 GB na página 100, termina com 113 MB. A
  página lida por OCR também é fechada: um resultado do TJMS de 15 páginas escaneadas foi de 1.745 MB
  para 296 MB.
  O tempo fica praticamente igual: quase tudo é o pdfplumber interpretando cada página.
- **A saída não muda:** dois editais reais (TJPR, 118 páginas; MPU, 111) saem com o mesmo
  `normalized_content_hash` que o Core guardou deles antes. `CONVERTER_VERSION` continua 1.1.0,
  e o Core reaproveita o que já converteu.
- **O tempo continua do chamador:** uma relação de 300 páginas leva minutos. Quanto ela pode levar
  é o `CONVERSION_TIMEOUT_SECONDS` do deploy (no Core, `NORMALIZADOR_CONVERSION_TIMEOUT_SECONDS`).

## PM-012. Limite de conversões simultâneas e upload grande recusado antes de ser lido

**Data:** 01/12/2026

Cada conversão é um processo com o PDF inteiro, e nada limitava quantos rodavam juntos: dez uploads
ao mesmo tempo eram dez processos, cada um podendo passar de 100 MB, num serviço sem autenticação
cujo compose publica a porta. E um upload de qualquer tamanho era gravado inteiro em `/tmp` (tmpfs de
512 MB no Core, memória do container) e depois lido inteiro para a memória, antes de o limite ser
conferido.

- **`MAX_CONCURRENT_CONVERSIONS`** (padrão 2): passou disso, `503` com `code: server_busy` e
  `Retry-After: 30`, sem fila. O Core trata 5xx como transitório e repete; a fila do Radar tem um
  executor só, então em produção ele nunca chega ao limite.
- **Corpo grande:** acima de `MAX_UPLOAD_BYTES` mais 64 KiB de formulário, o `Content-Length` já basta
  para responder o mesmo `400 file_too_large`, antes de ler o corpo. Sem `Content-Length` (upload em
  partes), a leitura para um byte depois do limite.
- A saída não muda: `CONVERTER_VERSION` continua 1.1.0.

## PM-013. Dependências travadas e pypdf fora da imagem

**Data:** 01/12/2026

`requirements.txt` fixava só as dependências diretas. Remontar a imagem trazia o pdfminer.six, o
pypdfium2 e o Pillow mais novos, que podem mudar a saída do mesmo PDF sem `CONVERTER_VERSION` nova, e
a base `python:3.13-slim` pode trocar de Debian e, com ele, de tesseract.

- `constraints.txt` trava todas, diretas e indiretas, nas versões que o CI testou na `25a5d5b`
  (17/11/2026), a que roda no Core. A base passa a `python:3.13-slim-trixie`.
- `pypdf` 6.19.0 ia na imagem com 18 vulnerabilidades conhecidas e o serviço não o importa: só os
  testes o usam. Foi para `requirements-dev.txt`, na 6.21.4, que corrige todas.
- Como atualizar uma dependência está em `AGENTS.md`.
