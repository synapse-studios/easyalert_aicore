import os
import logging
import re
import json
from functools import wraps
from typing import Dict, List

import sqlalchemy
import sqlparse
from cachetools import cached, TTLCache
from flask import Flask, request, jsonify
from flask_cors import CORS
from google.cloud.sql.connector import Connector
from langchain_openai import ChatOpenAI

# --- CONFIGURAÇÃO LIDA DO AMBIENTE ---
app = Flask(__name__)
CORS(app)  # Habilita CORS para permitir requisições de outros domínios

# --- CONFIGURAÇÃO DE LOGGING ---
# Configura o logger para imprimir no console. Cloud Run irá capturar isso.
logging.basicConfig(
    level=logging.DEBUG, format="%(asctime)s - %(levelname)s - %(message)s"
)

# Cloud SQL
INSTANCE_CONNECTION_NAME = os.environ.get("INSTANCE_CONNECTION_NAME")
DB_USER = os.environ.get("DB_USER")
DB_PASS = os.environ.get("DB_PASS")
DB_NAME = os.environ.get("DB_NAME")

# OpenAI / LangChain
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")

# Autenticação da API
API_AUTH_TOKEN = os.environ.get("API_AUTH_TOKEN")

# Memória conversacional simples em memória, indexada por session_id
SESSION_MEMORY: Dict[str, List[Dict[str, str]]] = {}

# --- INICIALIZAÇÃO DA CONEXÃO ---
connector = Connector()


@cached(cache=TTLCache(maxsize=1, ttl=600))  # <-- MÁGICA DO CACHE AQUI!
def get_dynamic_schema():
    """
    Conecta ao banco, busca o esquema das tabelas e formata para o prompt.
    O resultado é cacheado por 600 segundos (10 minutos) para evitar sobrecarga.
    """
    logging.info("Buscando esquema do banco de dados (chamada não cacheada)...")
    schema_description = ""

    try:
        with db_pool.connect() as conn:
            # Query que busca tabelas e colunas do schema 'public'
            query = sqlalchemy.text("""
                SELECT table_name, column_name, data_type 
                FROM information_schema.columns 
                WHERE table_schema = 'public' 
                ORDER BY table_name, ordinal_position;
            """)
            result = conn.execute(query)

            # Formata o resultado para o prompt
            current_table = ""
            for row in result:
                row_dict = row._asdict()
                if row_dict["table_name"] != current_table:
                    current_table = row_dict["table_name"]
                    schema_description += f"\n- Tabela `{current_table}` com colunas:"
                schema_description += (
                    f' "{row_dict["column_name"]}" ({row_dict["data_type"]}),'
                )

            logging.info("Esquema gerado com sucesso.")
            return schema_description

    except Exception as e:
        logging.error(f"Falha ao gerar o esquema dinâmico do banco: {e}")
        return "Erro ao obter esquema do banco."


def getconn():
    conn = connector.connect(
        INSTANCE_CONNECTION_NAME, "pg8000", user=DB_USER, password=DB_PASS, db=DB_NAME
    )
    return conn


db_pool = sqlalchemy.create_engine("postgresql+pg8000://", creator=getconn)


# --- MODELOS DE IA VIA LANGCHAIN / OPENAI ---
if not OPENAI_API_KEY:
    logging.warning(
        "Variável de ambiente OPENAI_API_KEY não configurada. "
        "As chamadas de IA irão falhar até que seja configurada."
    )

llm_sql = ChatOpenAI(
    model=OPENAI_MODEL,
    temperature=0,
)

llm_intent = ChatOpenAI(
    model=OPENAI_MODEL,
    temperature=0,
)

llm_answer = ChatOpenAI(
    model=OPENAI_MODEL,
    temperature=0.2,
)


def require_auth(func):
    """
    Decorator simples de autenticação por API token.
    Se API_AUTH_TOKEN não estiver configurado, a autenticação é ignorada (modo desenvolvimento).
    """

    @wraps(func)
    def wrapper(*args, **kwargs):
        if not API_AUTH_TOKEN:
            return func(*args, **kwargs)

        auth_header = request.headers.get("Authorization", "")
        api_key_header = request.headers.get("X-API-Key")

        token = None
        if auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()
        elif api_key_header:
            token = api_key_header.strip()

        if token != API_AUTH_TOKEN:
            return jsonify({"error": "Não autorizado."}), 401

        return func(*args, **kwargs)

    return wrapper


def get_session_history(session_id: str) -> List[Dict[str, str]]:
    """
    Recupera a memória da sessão. Cria lista vazia se sessão ainda não existir.
    """
    if session_id not in SESSION_MEMORY:
        SESSION_MEMORY[session_id] = []
    return SESSION_MEMORY[session_id]


def detect_intent(question: str) -> str:
    """
    Usa o modelo da OpenAI para classificar a intenção da pergunta.
    Retorna uma das opções: DATABASE_QUERY ou GENERAL_ASSISTANT.
    """
    prompt = (
        "Você é um classificador de intenções para um assistente de manutenção predial.\n"
        "Classifique a pergunta do usuário em APENAS uma das opções a seguir "
        "(responda somente com a palavra escolhida, sem explicações):\n"
        "- DATABASE_QUERY: quando a pergunta requer consulta ao banco de dados ou histórico de manutenções.\n"
        "- GENERAL_ASSISTANT: quando a pergunta é genérica, explicativa ou não depende de dados do sistema.\n\n"
        f"Pergunta do usuário: {question}\n"
        "Resposta (DATABASE_QUERY ou GENERAL_ASSISTANT):"
    )
    response = llm_intent.invoke(prompt)
    raw = getattr(response, "content", str(response)).strip().upper()

    if "DATABASE_QUERY" in raw:
        return "DATABASE_QUERY"
    if "GENERAL_ASSISTANT" in raw:
        return "GENERAL_ASSISTANT"
    # Fallback conservador: assume que deve consultar o banco
    return "DATABASE_QUERY"


def build_sql_prompt(
    question: str,
    company_id: str,
    user_id: str,
    db_schema: str,
    chat_history: str,
) -> str:
    """
    Constrói o prompt para geração de SQL usando LangChain + OpenAI.
    """
    return f"""
Você é um assistente especialista em PostgreSQL que gera queries SQL seguras.
Sua tarefa é gerar UMA ÚNICA query SQL a partir da pergunta do usuário, seguindo regras estritas.
Responda APENAS com a query SQL, sem nenhuma explicação, texto extra ou markdown.

---
HISTÓRICO DA CONVERSA:
{chat_history}
---

Contexto e Regras:
1. Use sintaxe PostgreSQL válida.
2. Nomes de tabelas e colunas camelCase DEVEM ser colocados entre aspas duplas. Exemplo: "companyId".
3. Use sempre o esquema PUBLIC. Esquema do banco de dados:
{db_schema}
4. Regra de segurança CRÍTICA:
   - A query DEVE filtrar por "companyId" = '{company_id}' OU por "userId" = '{user_id}'.
   - Nunca retorne dados de outras empresas ou usuários.
5. Gere apenas queries do tipo SELECT. Nunca use INSERT, UPDATE, DELETE, DROP, ALTER, TRUNCATE, GRANT, REVOKE ou CREATE.
6. Sempre que fizer consultas relacionadas a histórico de manutenções, considere tabelas como maintenanceHistory ou equivalentes, se existirem no esquema.

Pergunta mais recente do usuário: "{question}"

Query SQL gerada:
"""


def clean_sql_response(raw_response: str) -> str:
    """
    Remove blocos de código markdown e espaços extras da resposta da IA.
    """
    match = re.search(r"```(sql)?(.*)```", raw_response, re.DOTALL | re.IGNORECASE)
    sql_query = match.group(2).strip() if match else raw_response.strip()
    return sql_query


def validate_safe_sql(sql_query: str) -> None:
    """
    Valida se a query é um SELECT seguro usando sqlparse.
    Levanta ValueError em caso de operação potencialmente perigosa.
    """
    parsed_statements = sqlparse.parse(sql_query)

    if not parsed_statements:
        raise ValueError("Query SQL inválida ou vazia após o parse.")

    if len(parsed_statements) > 1:
        raise ValueError("Múltiplas queries detectadas. Apenas uma query por vez é permitida.")

    stmt = parsed_statements[0]
    statement_type = stmt.get_type()
    logging.info(f"Tipo de declaração SQL detectada: {statement_type}")

    if statement_type != "SELECT":
        raise ValueError(
            f"Operação insegura ou inválida detectada. A query gerada não é um SELECT. "
            f"Tipo detectado: {statement_type}"
        )

    forbidden_keywords = {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "TRUNCATE",
        "ALTER",
        "GRANT",
        "REVOKE",
        "CREATE",
    }

    for token in stmt.flatten():
        value = token.value.upper()
        if value in forbidden_keywords:
            raise ValueError(f"Palavra-chave perigosa '{value}' detectada dentro da query.")


def build_answer_prompt(
    question: str,
    db_result: List[dict],
    chat_history: str,
) -> str:
    """
    Prompt para transformar resultados de banco de dados em resposta em linguagem natural.
    """
    serialized = json.dumps(db_result, ensure_ascii=False, default=str) if db_result else "[]"
    return f"""
Você é um assistente de manutenção predial que responde em português de forma clara e objetiva.

HISTÓRICO DA SESSÃO:
{chat_history}

PERGUNTA ATUAL DO USUÁRIO:
{question}

DADOS RELEVANTES RECUPERADOS DO BANCO (histórico de manutenções e outros registros):
{serialized}

TAREFA:
- Use APENAS os dados fornecidos acima e o histórico de conversa para responder.
- Se os dados forem insuficientes, explique isso de forma amigável e diga o que seria necessário.
- Resuma informações de manutenções (datas, responsáveis, status, tipo de manutenção) quando possível.

Resposta final em português para o usuário:
"""


@app.route("/health", methods=["GET"])
@require_auth
def health_check():
    """
    Endpoint de health check da API.
    Verifica a conectividade com o banco de dados e a configuração básica da OpenAI.
    """
    try:
        # Pega uma conexão do pool.
        conn = db_pool.connect()

        # Executa uma query extremamente simples que sempre funciona.
        conn.execute(sqlalchemy.text("SELECT 1"))

        # Fecha a conexão para devolvê-la ao pool.
        conn.close()

        openai_configured = bool(OPENAI_API_KEY)

        # Se chegamos até aqui, a conexão foi bem-sucedida.
        return (
            jsonify(
                {
                    "status": "ok",
                    "database_connection": "successful",
                    "openai_configured": openai_configured,
                }
            ),
            200,
        )

    except Exception as e:
        error_message = (
            f"Health check: FALHA na conexão com o banco de dados. Erro: {e}"
        )

        logging.error(f"ERRO CRÍTICO : {error_message}", exc_info=True)

        return jsonify(
            {"status": "error", "database_connection": "failed", "details": str(e)}
        ), 500


@app.route("/chat", methods=["POST"])
@require_auth
def chat_handler():
    """
    Endpoint principal de chat da IA.

    - Recebe pergunta em linguagem natural.
    - Usa memória conversacional por session_id.
    - Detecta intenção (consulta a dados x conversa geral).
    - Quando necessário, aplica RAG sobre o banco de dados de manutenções e outros registros.
    """
    data = request.get_json() or {}

    # Aceita snake_case e camelCase para compatibilidade
    question = data.get("question")
    user_id = data.get("user_id") or data.get("userId")
    company_id = data.get("company_id") or data.get("companyId")
    session_id = data.get("session_id") or data.get("sessionId") or "default-session"
    client_history = data.get("history", [])

    if not all([question, user_id, company_id]):
        return (
            jsonify(
                {
                    "error": "Parâmetros obrigatórios ausentes. "
                    "Envie 'question', 'user_id' (ou userId) e 'company_id' (ou companyId)."
                }
            ),
            400,
        )

    try:
        logging.info(f"Iniciando chat para sessão: {session_id}")

        # 1. Carrega/atualiza histórico da sessão
        session_history = get_session_history(session_id)

        # Acrescenta histórico vindo do cliente (se fornecido)
        for msg in client_history:
            sender = msg.get("sender")
            text = msg.get("text")
            if not text:
                continue
            if sender == "user":
                session_history.append({"role": "user", "content": text})
            elif sender == "assistant":
                session_history.append({"role": "assistant", "content": text})

        # Adiciona pergunta atual do usuário ao histórico (antes do processamento)
        session_history.append({"role": "user", "content": question})

        # 2. Monta string legível do histórico para prompts
        chat_history_str = ""
        for msg in session_history:
            role_pt = "Usuário" if msg["role"] == "user" else "Assistente"
            chat_history_str += f"{role_pt}: {msg['content']}\n"

        # 3. Detecta intenção (multi-step reasoning: classificação de intenção)
        intent = detect_intent(question)
        logging.info(f"Intenção detectada para a sessão {session_id}: {intent}")

        used_database = False
        sql_query = None
        db_result: List[dict] = []

        # 4. Quando necessário, gera SQL + executa consulta (RAG estruturado)
        if intent == "DATABASE_QUERY":
            used_database = True

            # 4.1 Pega o schema do banco (cacheado)
            db_schema = get_dynamic_schema()

            prompt_sql = build_sql_prompt(
                question=question,
                company_id=company_id,
                user_id=user_id,
                db_schema=db_schema,
                chat_history=chat_history_str,
            )

            logging.debug(
                "Prompt SQL formatado. Chamando a OpenAI via LangChain para gerar a query..."
            )
            response_sql = llm_sql.invoke(prompt_sql)
            raw_response = getattr(response_sql, "content", str(response_sql))
            logging.info(f"Resposta bruta da IA (SQL): '{raw_response}'")

            sql_query = clean_sql_response(raw_response)
            logging.info(f"Query extraída e limpa: '{sql_query}'")

            if not sql_query:
                logging.warning("A IA retornou uma query vazia após a limpeza.")
                return jsonify(
                    {
                        "answer": "Desculpe, não consegui formular uma consulta ao banco com sua pergunta.",
                        "used_database": False,
                    }
                )

            # 4.2 Validação de segurança da query
            validate_safe_sql(sql_query)
            logging.info("Validação de segurança com sqlparse passou.")

            # 4.3 Execução no banco (retrieval)
            logging.info("Executando a query no banco de dados...")
            with db_pool.connect() as conn:
                result = conn.execute(sqlalchemy.text(sql_query))
                # RAG: limitamos o número de linhas usadas como contexto
                rows = result.fetchall()
                db_result = [row._asdict() for row in rows[:50]]

            logging.debug(f"Resultado bruto do banco de dados: {db_result}")

        # 5. Geração da resposta final (multi-step: raciocínio sobre contexto recuperado)
        logging.info("Chamando a IA para formatar a resposta final...")
        prompt_response = build_answer_prompt(
            question=question,
            db_result=db_result,
            chat_history=chat_history_str,
        )
        response_final = llm_answer.invoke(prompt_response)
        answer_text = getattr(response_final, "content", str(response_final)).strip()

        # Atualiza memória com resposta do assistente
        session_history.append({"role": "assistant", "content": answer_text})

        logging.info("Processo concluído com sucesso.")
        return jsonify(
            {
                "answer": answer_text,
                "session_id": session_id,
                "intent": intent,
                "used_database": used_database,
                "sql_query": sql_query,
            }
        )

    except ValueError as ve:
        logging.error(f"Erro de Validação na sessão {session_id}: {ve}")
        return jsonify(
            {
                "error": "A pergunta gerou uma consulta que não é permitida por razões de segurança."
            }
        ), 400

    except Exception as e:
        logging.error(f"ERRO CRÍTICO na sessão {session_id}: {e}", exc_info=True)
        return jsonify({"error": "Desculpe, não consegui processar sua pergunta."}), 500


if __name__ == "__main__":
    app.run(debug=True, host="0.0.0.0", port=int(os.environ.get("PORT", 8080)))
