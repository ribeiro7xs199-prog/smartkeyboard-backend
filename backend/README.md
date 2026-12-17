# SmartKeyboard AI — Backend

Backend do SmartKeyboard AI: sessões, créditos, IA real via Gemini Interactions API ou provedor compatível com OpenAI,
histórico (ledger) e validação de compras do Google Play. Usa SQLite apenas em desenvolvimento/testes locais.
Em produção, quando `DATABASE_URL` está definida, utiliza PostgreSQL do Supabase por meio de `psycopg`
(arquivo `requirements.txt`). As bibliotecas `google-auth` e `google-api-python-client` são opcionais e
usadas somente na validação de compras do Google Play.

O aplicativo Android **não contém chave de API alguma**. Ele só fala com este backend pela URL
HTTPS configurada pelo usuário em *Ajustes › Serviço de IA e backend*.

> Sem credenciais de IA configuradas, o backend responde `503 ai_not_configured` — nada é simulado.
> Sem a conta de serviço do Google Play, o backend responde `503 purchases_not_configured` — nenhuma
> compra é aceita ou creditada.

---

## 1. Requisitos

- Python 3.9 ou superior (testado com Python 3.14).
- Para PostgreSQL/Supabase: `pip install -r backend/requirements.txt`.
- Para compras: `pip install google-auth google-api-python-client` (o servidor inicia e funciona sem
  elas; apenas a validação de compras fica indisponível e a rota responde `503 purchases_not_configured`).
- Para produção: um proxy reverso com HTTPS (Caddy, Nginx, Traefik) na frente do servidor. O servidor
  embutido é HTTP/1.1 e não termina TLS.

## 2. Início rápido

```bash
# Opção recomendada: Gemini Interactions API
export GEMINI_API_KEY="sua-chave-gemini"
export GEMINI_MODEL="gemini-4-hydrogen"

# Alternativa: provedor compatível com OpenAI
export AI_API_KEY="sua-chave-do-provedor"
export AI_API_BASE_URL="https://api.openai.com/v1"   # sem /chat/completions no final
export AI_MODEL="gpt-4o-mini"
export AI_PROVIDER_NAME="openai"                     # opcional, só informativo em /v1/config

# 2) Opcional: caminho do banco SQLite (padrão: backend/data/smartkeyboard.db)
export SMARTKEYBOARD_DB="/var/lib/smartkeyboard/smartkeyboard.db"

# 3) Executar
python3 backend/server.py
```

O servidor escuta por padrão em `0.0.0.0:8000` (`HOST` e `PORT` alteram). Verifique:

```bash
curl -s http://127.0.0.1:8000/v1/health
curl -s http://127.0.0.1:8000/v1/config
```

Depois, no aplicativo: *Ajustes › Serviço de IA e backend* → informe a URL base HTTPS (ex.:
`https://api.seu-dominio.com`, **sem** `/v1` no final) → **Salvar e testar**.

### Exemplo de proxy reverso (Caddy)

```
api.seu-dominio.com {
    reverse_proxy 127.0.0.1:8000
}
```

O Caddy emite e renova o certificado TLS automaticamente. Se usar Nginx, repasse também
`Authorization`, `Idempotency-Key` e desative buffering na rota `/v1/ai/execute` para o streaming
NDJSON chegar ao cliente em tempo real (`proxy_buffering off;`).

### Variáveis de ambiente

| Variável | Obrigatória | Descrição |
|---|---|---|
| `HOST` | não | Interface de escuta (padrão `0.0.0.0`). |
| `PORT` | não | Porta (padrão `8000`). |
| `SMARTKEYBOARD_DB` | não | Caminho do arquivo SQLite (padrão `backend/data/smartkeyboard.db`). |
| `SMARTKEYBOARD_CONFIG` | não | Caminho de um `config.json` alternativo (padrão `backend/config.json`). |
| `GEMINI_API_KEY` | para Gemini | Chave da Gemini API. Tem prioridade sobre o provedor OpenAI-compatible e nunca vai para o app. |
| `GEMINI_MODEL` | não | Modelo Gemini (padrão: `gemini-4-hydrogen`). |
| `AI_API_KEY` | para IA alternativa | Chave do provedor compatível com OpenAI. Nunca vai para o app. |
| `AI_API_BASE_URL` | para IA | Base da API compatível com OpenAI (o backend chama `POST {base}/chat/completions`). |
| `AI_MODEL` | para IA | Nome do modelo. |
| `AI_PROVIDER_NAME` | não | Nome exibido em `/v1/config` (padrão do `config.json`: `openai-compatible`). |
| `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` | para compras | Caminho para o arquivo JSON da conta de serviço **ou** o próprio JSON em uma linha. |
| `GOOGLE_PLAY_PACKAGE_NAME` | não | Pacote do app (padrão do `config.json`: `com.smartkeyboard.app`). |

A IA é considerada configurada quando `GEMINI_API_KEY` está preenchida (usando `GEMINI_MODEL` ou o padrão),
ou quando `AI_API_KEY`, `AI_API_BASE_URL` e `AI_MODEL` estão preenchidos para o provedor alternativo. As compras só são consideradas configuradas quando `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON`
está preenchido, o pacote está definido e as bibliotecas `google-auth` e `google-api-python-client`
estão importáveis.

---

## 3. Deploy gratuito no Render + Supabase

1. No Supabase, obtenha a URI PostgreSQL em **Connect → Connection string → URI**.
2. Prefira a conexão **Session pooler** se a conexão direta `db.<project>.supabase.co:5432` não funcionar no Render (por exemplo, erro de rede/IPv6). Copie a URI e substitua o marcador da senha localmente; nunca publique a URI em repositórios ou mensagens.
3. No Render, configure **Root Directory** como `backend`.
4. Configure **Build Command** como `pip install -r requirements.txt`.
5. Configure **Start Command** como `python server.py`.
6. Em **Environment**, adicione `DATABASE_URL` com a URI PostgreSQL completa. O backend acrescenta `sslmode=require` se o parâmetro não estiver presente.
7. Faça o deploy. O endpoint `/v1/health` deve retornar `"database": "postgresql"`.

O backend cria as tabelas automaticamente na primeira inicialização. Não existe migração automática de dados do SQLite antigo: como este projeto está em implantação inicial, contas e créditos de teste locais não são transferidos. Se já houver dados importantes no banco SQLite, exporte-os antes de trocar o banco.

No Render, o backend recusa iniciar em produção se `DATABASE_URL` não estiver configurada, para evitar gravar contas/créditos no disco efêmero.

---

## 4. Configuração (`backend/config.json`)

O arquivo não contém segredos. Campos:

| Campo | Descrição |
|---|---|
| `welcome_credits` | Créditos de boas-vindas por nova sessão anônima ou novo cadastro (padrão `30`). Registrado no ledger como `welcome`. |
| `max_text_chars` | Tamanho máximo do texto enviado à IA (padrão `6000`, limitado entre 100 e 20000). |
| `heartbeat_seconds` | Intervalo de eventos `heartbeat` durante a geração (padrão `8`, mínimo efetivo `0.02`). |
| `result_ttl_seconds` | Tempo que o texto gerado fica armazenado para replay idempotente; depois disso é apagado do banco (padrão `3600` = 1 hora). |
| `allow_test_purchases` | Se `true`, aceita compras de teste do Google Play (`purchaseType == 0`). Padrão `false`. |
| `package_name` | Pacote usado na verificação de compras (padrão `com.smartkeyboard.app`). |
| `ai.provider_name` | Nome informativo do provedor quando `AI_PROVIDER_NAME` não está definido. |
| `ai.timeout_seconds` | Timeout HTTP para o provedor de IA (padrão `60`). |
| `ai.max_output_tokens` | `max_tokens` enviado ao provedor (padrão `900`). |
| `tools[]` | Lista de ferramentas com `id`, `name`, `base_cost`, `min_cost`, `per_500_chars`. |
| `packages[]` | Pacotes exibidos na Loja: `id`, `product_id`, `name`, `credits`, `bonus_credits`, `price_cents`, `currency`, `recommended`. |

### Ferramentas de IA e custos

Ferramentas embutidas: `correct` (Corrigir), `improve` (Melhorar escrita), `rewrite` (Reescrever),
`summarize` (Resumir), `continue` (Continuar), `translate` (Traduzir), `replies` (Gerar respostas),
`tone` (Ajustar tom), `creative` (Ideias criativas).

O custo é calculado **no servidor** antes de debitar:

```
blocos = max(1, ceil(tamanho_do_texto / 500))
custo  = max(min_cost, base_cost + per_500_chars * (blocos - 1))
```

O custo é debitado no momento em que o job é criado (transação SQLite) e:
- é mantido se a geração concluir com sucesso;
- é **estornado** automaticamente se o provedor falhar, retornar vazio/resposta inválida, ou se o
  cliente cancelar (inclusive se a conexão cair antes de o cliente receber o início do stream).

O texto do usuário não é gravado no ledger nem em logs. O resultado gerado é armazenado em
`jobs.result_text` apenas para permitir replay idempotente e é apagado quando o TTL expira (ou na
primeira tentativa de replay após expirar).

### Pacotes e produtos do Google Play

Os pacotes padrão são **produtos únicos consumíveis** (não são assinaturas):

| `id` | `product_id` | Créditos | Bônus | Total | Preço de referência |
|---|---|---|---|---|---|
| `starter` | `sk_credits_starter` | 100 | 0 | 100 | R$ 9,90 |
| `basic` | `sk_credits_basic` | 300 | 30 | 330 | R$ 24,90 |
| `advanced` | `sk_credits_advanced` | 700 | 100 | 800 | R$ 49,90 |
| `premium` | `sk_credits_premium` | 1500 | 300 | 1800 | R$ 99,90 |

`price_cents`/`currency` são apenas referência de configuração/fallback; a cobrança real é feita
pelo Google Play com o preço cadastrado no Play Console de cada país. O app mostra o preço formatado
vindo do Play Billing quando o produto é carregado. Mantenha os dois alinhados.

Os créditos creditados ao validar a compra são `credits + bonus_credits` do pacote configurado no
servidor.

---

## 4. Configuração do Google Play (compras reais)

1. **Play Console → Monetizar → Produtos → Produtos no app**: crie os quatro produtos do tipo
   **produto único consumível** (one-time product) com os IDs exatos:
   `sk_credits_starter`, `sk_credits_basic`, `sk_credits_advanced`, `sk_credits_premium`.
   Ative cada produto.
2. **Google Cloud Console**: crie um projeto, ative a **Google Play Developer API** e crie uma
   **conta de serviço** (chave JSON). Baixe o JSON.
3. **Play Console → Usuários e permissões** (ou Configurações → Acesso à API): convide o e-mail da
   conta de serviço e conceda permissão para ver/gerenciar pedidos e produtos (permissão de
   leitura/gerenciamento de compras no app). No Google Cloud, a conta de serviço precisa de acesso à
   Google Play Developer API (escopo `https://www.googleapis.com/auth/androidpublisher`).
4. No servidor, instale `google-auth` e `google-api-python-client` e defina
   `GOOGLE_PLAY_SERVICE_ACCOUNT_JSON` (caminho do JSON ou o JSON completo) e
   `GOOGLE_PLAY_PACKAGE_NAME=com.smartkeyboard.app`.
5. Reinicie o backend e confira `GET /v1/config` → `"purchase": {"configured": true}` e
   `GET /v1/health` → `"purchases_configured": true`.
6. Para testar com **license testers** do Play Console sem cobrança real, defina
   `"allow_test_purchases": true` no `config.json` durante os testes e volte para `false` em produção
   (compras de teste são recusadas por padrão).

Como o servidor valida:

- Recebe `POST /v1/purchases/verify` com `{product_id, purchase_token, package_name?}` e a sessão
  (`Authorization: Bearer ...`).
- Consulta `purchases.products.get` na Google Play Developer API usando a conta de serviço.
- Só credita quando `purchaseState == 0` (compra concluída). `purchaseState == 2` (pendente) retorna
  `409 purchase_pending`; outros estados retornam `409 purchase_not_completed`. Compras de teste são
  recusadas salvo `allow_test_purchases`.
- Verifica o produto contra a lista de `packages[]`; produto desconhecido → `400 unknown_product`.
- Registra o `purchase_token` na tabela `purchases` na mesma transação que atualiza o saldo e grava o
  ledger (`kind = purchase`). O mesmo token:
  - na mesma conta → `200 already_credited`, sem creditar de novo;
  - em outra conta → `409 purchase_used`.
- Depois da transação, chama `acknowledge` (se ainda não reconhecida) e `consume` para liberar o
  produto para nova compra. Falhas nessa etapa não desfazem o crédito já registrado; o app também
  chama `acknowledge` pelo BillingClient.
- Se a API do Google Play falhar/estiver indisponível → `502 play_verification_failed` (ou
  `purchase_not_found` → `409` quando a API indica compra inexistente). Nenhum crédito é adicionado.

**Importante:** o servidor não confia em nenhum campo de preço/quantidade enviado pelo app; só no
token consultado diretamente no Google Play e na configuração do servidor.

---

## 5. API HTTP

Base: `https://seu-backend` (sem `/v1` na URL configurada no app). Respostas JSON em UTF-8.
Erros usam o formato:

```json
{"error": {"code": "codigo_estavel", "message": "Mensagem em português para o usuário."}}
```

Autenticação: `Authorization: Bearer <token>`. Tokens são aleatórios (32 bytes URL-safe) e guardados
no banco apenas como SHA-256.

### Rotas públicas

| Método | Rota | Descrição |
|---|---|---|
| `GET` | `/v1/health` | `{ok, service: "smartkeyboard-backend", version, time, ai_configured, purchases_configured}`. |
| `GET` | `/v1/config` | Configuração pública: `welcome_credits`, `max_text_chars`, `tools[]`, `packages[]` (com `total_credits`), `ai: {configured, provider, model}`, `purchase: {configured}`. Nunca expõe chaves. |
| `POST` | `/v1/auth/anonymous` | Cria sessão anônima e credita `welcome_credits` (ledger `welcome`). Retorna `201 {token, user}`. |
| `POST` | `/v1/auth/register` | `{email, password}`. Com `Authorization: Bearer` de sessão anônima, converte a sessão em conta preservando créditos e invalidando o token antigo. Sem token (ou token inválido), cria conta nova com boas-vindas. Retorna `201 {token, user}`. |
| `POST` | `/v1/auth/login` | `{email, password}` → `200 {token, user}`. Erro: `401 invalid_credentials`. |
| `POST` | `/v1/auth/logout` | Autenticado; invalida o token atual → `{ok: true}`. |

Validação de conta: email válido (até 254 caracteres, normalizado para minúsculas) e senha de 8 a
128 caracteres. Senhas com PBKDF2-HMAC-SHA256, 210.000 iterações, salt aleatório de 16 bytes.
`user` tem `{id, email|null, is_anonymous, created_at, credits}`.

### Rotas autenticadas

| Método | Rota | Descrição |
|---|---|---|
| `GET` | `/v1/me` | `{user: {...}}` com saldo atual. |
| `DELETE` | `/v1/me` | Exclui a conta/sessão, tokens, ledger e jobs. Mantém o registro de tokens de compra já usados para impedir reutilização em outra conta. |
| `POST` | `/v1/me/upgrade` | `{email, password}` para sessão anônima → `{token, user}` (mesmo `id`, créditos preservados, token antigo invalidado). Sessão já registrada → `409 already_registered`. Email em uso → `409 email_taken`. |
| `GET` | `/v1/credits/history?category=all\|ai\|credits\|purchases&limit=100` | `{entries: [...], credits_remaining, category}`. `limit` entre 1 e 200 (padrão 100). Categorias: `ai` = `ai_usage`+`ai_refund`; `credits` = `welcome`+`admin_credit`+`ai_refund`; `purchases` = `purchase`. Cada entrada: `{id, kind, amount, balance_after, description, ref, created_at, created_unix}`. |
| `POST` | `/v1/ai/execute` | Executa IA e responde `application/x-ndjson` (ver abaixo). Exige `Idempotency-Key` no cabeçalho **ou** `idempotency_key` no corpo (se ambos, devem ser iguais; 8–128 caracteres `[A-Za-z0-9._:-]`). |
| `POST` | `/v1/ai/cancel` | `{request_id? , idempotency_key?}` (pelo menos um). Cancela job em execução e estorna os créditos na mesma transação. Retorna `{status, refunded, credits_remaining, request_id?}` com `status` em `cancelled`, `already_cancelled`, `completed`, `failed` ou `not_found`. |
| `POST` | `/v1/purchases/verify` | `{product_id, purchase_token, package_name?}` → `200 {status: "credited"\|"already_credited", credits_added, credits_remaining, product_id}` (ver seção 4). |

Limite de taxa: 60 requisições por minuto por IP para rotas `POST` de autenticação/upgrade
(`429 rate_limited`).

#### `POST /v1/ai/execute`

Corpo JSON:

```json
{
  "tool": "improve",
  "text": "texto de entrada",
  "instruction": "opcional, até 1000 caracteres",
  "target_language": "en",
  "idempotency_key": "uuid-ou-outra-chave-estavel"
}
```

- `tool`: um dos IDs de `/v1/config` (`invalid_tool` se desconhecido).
- `text`: não vazio, até `max_text_chars` (`invalid_text` / `text_too_long`).
- `instruction`: opcional; usada por ferramentas como `tone` (valor do tom), `improve`, `rewrite`,
  `summarize`, `continue`, `replies` (contexto) e `creative` (detalhes). `translate` ignora instrução.
- `target_language`: obrigatório apenas para `translate`; valores `en`, `es`, `fr`, `pt`
  (padrão `en`; outro valor → `invalid_target_language`).
- `idempotency_key`: chave estável por solicitação. Repetir a mesma chave na mesma conta:
  - job concluído e resultado dentro do TTL → `200` NDJSON com `replayed: true`, **sem nova cobrança**
    e sem chamar o provedor de novo;
  - resultado expirado (TTL vencido; `result_text` apagado) → `409 idempotency_expired`;
  - job em andamento → `409 request_in_progress`;
  - job cancelado ou com falha → `409 idempotency_key_used`.
- Erros antes do stream: `400` validação, `401 unauthorized`, `402 insufficient_credits`,
  `409` conflitos, `503 ai_not_configured`.
- Depois que o stream começa (`started`), falhas do provedor são informadas em um evento `error` e os
  créditos são estornados automaticamente.

Eventos NDJSON (um objeto JSON por linha):

```json
{"type":"started","request_id":"...","cost":3,"credits_remaining":17,"replayed":false}
{"type":"heartbeat","elapsed_ms":8000}
{"type":"result","request_id":"...","result":"...","cost":3,"charged":3,"refunded":0,"credits_remaining":17,"model":"gpt-4o-mini","replayed":false}
```

Em falha do provedor:

```json
{"type":"error","code":"ai_timeout","message":"O provedor de IA demorou para responder. Os créditos desta ação foram estornados.","refunded":3,"credits_remaining":20}
```

Em replay idempotente, os dois eventos (`started` e `result`) chegam com `replayed: true`. O
`heartbeat` é enviado a cada `heartbeat_seconds` enquanto o provedor não responde. Se o cliente
desconectar antes de receber o `started` ou durante a espera, o job é cancelado e estornado.

Em `cancel`, o cliente envia `request_id` (se já conhecido) e/ou `idempotency_key`; o servidor
localiza o job do próprio usuário (nunca de outro), muda `status` de `running` para `cancelled` com
`UPDATE ... WHERE status='running'`, credita o estorno e grava `ai_refund` na mesma transação. Se o
job já terminou, nada é estornado e o status atual é retornado. O provedor em execução pode continuar
em segundo plano até retornar, mas o resultado é descartado (`status != running`).

Exemplos de códigos de erro: `invalid_request`, `invalid_json`, `invalid_tool`, `invalid_text`,
`text_too_long`, `invalid_instruction`, `instruction_too_long`, `invalid_target_language`,
`missing_idempotency_key`, `invalid_idempotency_key`, `idempotency_key_mismatch`,
`insufficient_credits`, `unauthorized`, `invalid_credentials`, `invalid_email`, `weak_password`,
`email_taken`, `already_registered`, `invalid_category`, `request_in_progress`,
`idempotency_expired`, `idempotency_key_used`, `ai_not_configured`, `ai_error`, `ai_timeout`,
`ai_provider_error`, `ai_provider_auth_error`, `ai_provider_rate_limited`,
`ai_provider_unavailable`, `ai_invalid_response`, `ai_empty_response`, `purchases_not_configured`,
`invalid_request`, `unknown_product`, `package_mismatch`, `purchase_not_found`, `purchase_pending`,
`purchase_not_completed`, `test_purchase_not_allowed`, `purchase_used`, `play_verification_failed`,
`rate_limited`, `not_found`, `internal_error`.

---

## 6. Dados, privacidade e segurança

- **Nunca são registrados em log** cabeçalhos `Authorization`, tokens, senhas, corpos de requisição
  ou o texto enviado pelo usuário. O log padrão do servidor HTTP mostra apenas método/rota/status.
- Senhas: hash PBKDF2-HMAC-SHA256 (210k iterações, salt aleatório). Tokens: SHA-256 no banco.
- Texto do usuário: usado em memória para chamar o provedor de IA; **não** é gravado no ledger. O
  resultado gerado fica em `jobs.result_text` por no máximo `result_ttl_seconds` (padrão 1 h) para
  replay idempotente e depois é apagado. Não há log do prompt nem da resposta.
- Ledger (`ledger`): guarda apenas `kind`, `amount`, `balance_after`, `description` (nome da
  ferramenta/pacote), `ref` (ID do job ou pedido do Google Play) e timestamps.
- Compras (`purchases`): guarda o `purchase_token` para garantir idempotência e bloquear reutilização
  em outra conta. Ao excluir a conta, esse registro é mantido (sem email/senha) para prevenção de
  fraude; o restante dos dados do usuário é apagado.
- SQLite com `journal_mode=WAL`, `busy_timeout=30000` e `PRAGMA synchronous=NORMAL`; as escritas são
  serializadas por um lock global + transações `BEGIN IMMEDIATE` (um processo). Faça backup do
  arquivo `.db` (e dos arquivos `-wal`/`-shm` ou use `sqlite3 ... ".backup"`).
- Coloque sempre atrás de HTTPS em produção. Restrinja a porta do backend ao proxy reverso (firewall).
- O backend não implementa recuperação de senha nem verificação de email; são melhorias futuras.

---

## 7. Testes

```bash
python3 backend/tests/test_api.py
```

A suíte (30 testes, sem dependências externas) sobe um servidor HTTP real em `127.0.0.1` com banco
SQLite temporário e injeta um provedor de IA e um verificador Google Play simulados. Cobre:

- saúde/configuração pública e ausência de segredos na resposta;
- sessão anônima + crédito de boas-vindas; upgrade preservando créditos e invalidando token antigo;
  cadastro, login, logout, exclusão de conta e validações;
- IA: sucesso com stream NDJSON, histórico/ledger, idempotência (replay sem cobrança, expiração de
  TTL apagando `result_text`, reutilização após falha), estorno em falha do provedor, créditos
  insuficientes, escala de custo, cancelamento por `request_id` e por `idempotency_key` com estorno
  imediato, cancelamento por outro usuário, cancelamento após conclusão;
- compras: validação de entrada, `purchases_not_configured`, `play_verification_failed`, pendente,
  cancelada, compra de teste recusada, crédito correto dos quatro pacotes, replay idempotente sem
  dupla cobrança, bloqueio de reutilização por outra conta, histórico e limites.

**O que os testes não cobrem:** chamadas reais ao provedor de IA externo (requer `AI_API_KEY`) e
consultas reais à Google Play Developer API (requer conta de serviço e app publicado com produtos
ativos). Esses caminhos usam os mesmos contratos exercitados pelos mocks; valide-os em homologação
antes de publicar.


## Ativar Gemini API no Render

Adicione nas variáveis de ambiente do serviço:

- `GEMINI_API_KEY`: sua chave da Gemini API (não coloque no APK nem no GitHub).
- `GEMINI_MODEL`: opcional; padrão `gemini-4-hydrogen`, conforme a documentação usada na integração.

Quando `GEMINI_API_KEY` estiver presente, o backend seleciona automaticamente a Gemini Interactions API (`POST https://generativelanguage.googleapis.com/v1beta/interactions`). A chave é enviada no cabeçalho `x-goog-api-key`; as chamadas usam `store: false`. Se a variável não estiver definida, o provedor OpenAI-compatible anterior continua disponível.
\n\n### Diagnóstico da Gemini\n\nO backend registra nos logs apenas status HTTP, modelo, duração e metadados resumidos de erros da Gemini. Não registra a chave, cabeçalhos de autenticação nem o texto enviado pelo usuário. Use os logs do Render no momento de uma tentativa para identificar erros HTTP, timeout ou falhas de rede.\n