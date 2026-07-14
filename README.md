# EasyAlert AI Core – API RAG com LangChain

## Visão geral

Este serviço é o núcleo de IA do EasyAlert, expondo uma **API RESTful autenticada** para:

- **Processar perguntas em linguagem natural** feitas pelos usuários do sistema.
- **Manter memória conversacional por sessão** (`sessionId`).
- **Aplicar RAG (Retrieval-Augmented Generation)** sobre dados estruturados do banco, incluindo histórico de manutenções.
- **Integrar com modelos da OpenAI via LangChain**, executando raciocínio em múltiplas etapas (intenção → geração de SQL → consulta → resposta).

O projeto é um serviço Flask pronto para rodar em VPS ou em containers Docker (por exemplo, por trás de um Nginx com TLS).

## Arquitetura resumida

- **Framework web**: Flask + Gunicorn.
- **LLM**: OpenAI (via `langchain-openai` / `ChatOpenAI`).
- **Banco de dados**: PostgreSQL (Cloud SQL ou instância própria) via SQLAlchemy + `pg8000`.
- **RAG estruturado**:
  - A IA gera uma **query SQL somente-SELECT** com base na pergunta do usuário.
  - A query é **validada** com `sqlparse` (apenas SELECT, sem comandos perigosos).
  - Os resultados (por exemplo, linhas de `maintenanceHistory` ou tabelas equivalentes) são usados como **contexto** para gerar a resposta final.
- **Memória conversacional**:
  - A memória é mantida em um dicionário em memória por `sessionId`.
  - O histórico da sessão é incluído nos prompts, permitindo continuidade do diálogo.
- **Autenticação**:
  - Token único configurado via variável de ambiente.
  - Aceita `Authorization: Bearer <TOKEN>` ou `X-API-Key: <TOKEN>`.

## Variáveis de ambiente

Configuração mínima:

- **Banco de dados**
  - `INSTANCE_CONNECTION_NAME`: conexão do Cloud SQL (ou string usada pelo `Connector` do `cloud-sql-python-connector`).
  - `DB_USER`: usuário do banco.
  - `DB_PASS`: senha do banco.
  - `DB_NAME`: nome do banco de dados PostgreSQL.

- **OpenAI / LangChain**
  - `OPENAI_API_KEY`: chave de API da OpenAI.
  - `OPENAI_MODEL` (opcional): modelo a ser utilizado (default: `gpt-4o-mini`).

- **Autenticação da API**
  - `API_AUTH_TOKEN`: token que será exigido em todos os endpoints.

- **Servidor**
  - `PORT` (opcional): porta HTTP interna (default `8080` no `app.py`; em produção o Gunicorn usa a variável do container).

## Endpoints

### `GET /health`

- **Descrição**: verifica o status básico do serviço.
- **Autenticação**: obrigatória.
- **Headers**:
  - `Authorization: Bearer <API_AUTH_TOKEN>` **ou**
  - `X-API-Key: <API_AUTH_TOKEN>`
- **Resposta 200 (exemplo)**:

```json
{
  "status": "ok",
  "database_connection": "successful",
  "openai_configured": true
}
```

### `POST /chat`

Endpoint principal da IA conversacional com RAG.

- **Autenticação**: obrigatória (mesmos headers do `/health`).
- **Body (JSON)**:

```json
{
  "question": "Quais manutenções preventivas foram feitas neste mês?",
  "user_id": "user-123",
  "company_id": "company-456",
  "session_id": "sessao-abc",
  "history": [
    { "sender": "user", "text": "Quero saber do histórico de manutenções." },
    { "sender": "assistant", "text": "Claro, sobre qual período você quer saber?" }
  ]
}
```

Observações:

- Também são aceitos os campos em camelCase:
  - `userId` em vez de `user_id`.
  - `companyId` em vez de `company_id`.
  - `sessionId` em vez de `session_id`.
- O campo `history` é opcional; o servidor já mantém memória por `sessionId`, mas você pode enviar histórico adicional se desejar.

- **Resposta 200 (exemplo)**:

```json
{
  "answer": "Foram registradas 3 manutenções preventivas neste mês, incluindo revisão dos elevadores, inspeção dos sistemas de incêndio e limpeza das caixas d’água.",
  "session_id": "sessao-abc",
  "intent": "DATABASE_QUERY",
  "used_database": true,
  "sql_query": "SELECT * FROM maintenanceHistory WHERE \"companyId\" = 'company-456' AND maintenanceDate >= '2026-03-01';"
}
```

Em caso de tentativa de query insegura, a API retorna **400** com mensagem de erro amigável.

## Como funciona o fluxo de raciocínio (multi-step reasoning)

1. **Recepção da requisição**: a API recebe `question`, `user_id`, `company_id` e `session_id`.
2. **Memória conversacional**:
   - O serviço recupera o histórico associado ao `session_id`.
   - O histórico é convertido em texto e enviado nos prompts seguintes.
3. **Detecção de intenção**:
   - Um modelo da OpenAI, via LangChain (`ChatOpenAI`), classifica a pergunta em:
     - `DATABASE_QUERY` (precisa consultar o banco) ou
     - `GENERAL_ASSISTANT` (resposta sem acesso ao banco).
4. **Geração de SQL (se `DATABASE_QUERY`)**:
   - O modelo gera uma **única query SELECT** seguindo regras rígidas:
     - Uso de `camelCase` entre aspas duplas.
     - Obrigatoriamente filtrada por `"companyId"` ou `"userId"`.
     - Sem comandos de escrita ou DDL.
   - A query gerada é limpa (remoção de markdown) e **validada** com `sqlparse`.
5. **Retrieval (RAG)**:
   - A query é executada no PostgreSQL.
   - Até 50 linhas são usadas como contexto estruturado (por exemplo, registros de `maintenanceHistory`).
6. **Geração de resposta**:
   - Outro prompt é montado com:
     - pergunta original,
     - histórico da sessão,
     - resultado do banco (em JSON).
   - O modelo gera uma **resposta em português**, explicando o que foi encontrado.
7. **Atualização da memória**:
   - A resposta é adicionada à memória da sessão, permitindo continuidade em chamadas futuras com o mesmo `sessionId`.

## Execução local (sem Docker)

1. Crie e ative um ambiente virtual:

```bash
python -m venv .venv
source .venv/bin/activate  # Linux/macOS
```

2. Instale as dependências:

```bash
pip install --upgrade pip
pip install -r requirements.txt
```

3. Exporte as variáveis de ambiente necessárias (exemplo em Linux/macOS):

```bash
export INSTANCE_CONNECTION_NAME="..."
export DB_USER="..."
export DB_PASS="..."
export DB_NAME="..."
export OPENAI_API_KEY="sua-chave-openai"
export API_AUTH_TOKEN="seu-token-de-api"
export PORT=8080
```

4. Inicie a API:

```bash
python run.py
```

O serviço ficará acessível em `http://localhost:4000`.

## Execução com Docker (VPS)

O projeto já inclui um `Dockerfile` preparado para produção:

```Dockerfile
FROM python:3.9-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
CMD gunicorn --bind 0.0.0.0:$PORT --workers 1 --threads 8 --timeout 0 src.app:app
```

### Passos básicos em uma VPS

1. **Build da imagem**:

```bash
docker build -t easyalert-aicore .
```

2. **Rodar o container**:

```bash
docker run -d \
  -p 4000:4000 \
  -e PORT=4000 \
  -e INSTANCE_CONNECTION_NAME="..." \
  -e DB_USER="..." \
  -e DB_PASS="..." \
  -e DB_NAME="..." \
  -e OPENAI_API_KEY="sua-chave-openai" \
  -e API_AUTH_TOKEN="seu-token-de-api" \
  --name easyalert-aicore \
  easyalert-aicore
```

3. (Opcional) **Colocar atrás de um Nginx com HTTPS**:
   - Configure um Nginx na VPS ouvindo na porta 443 com certificado TLS (por exemplo, via Let’s Encrypt).
   - Faça proxy reverso para `http://localhost:4000`.
   - Restrinja o acesso ao endpoint da API apenas via HTTPS no Nginx.

## Notas sobre segurança e uso em produção

- **Autenticação**: não deixe `API_AUTH_TOKEN` vazio em produção (sem ele, qualquer cliente consegue chamar a API).
- **Chave OpenAI**: mantenha `OPENAI_API_KEY` segura e nunca a exponha em frontend.
- **Memória em processo**:
  - A memória de sessão é mantida em memória RAM do processo Python.
  - Em cenários com múltiplas réplicas ou reinícios frequentes, considere mover essa memória para um store externo (Redis, por exemplo).
- **Schema do banco**:
  - O serviço descobre o esquema dinamicamente via `information_schema.columns`.
  - Ajuste sua modelagem (tabelas como `maintenanceHistory`, etc.) para que a IA consiga navegar bem pelos dados de manutenção.

## Próximos passos / extensões sugeridas

- Persistir a memória conversacional em Redis ou banco dedicado.
- Implementar papéis de acesso mais granulares (ex.: permissões por `userId`).
- Adicionar testes automatizados de integração chamando os endpoints `/health` e `/chat` com diferentes cenários. 
