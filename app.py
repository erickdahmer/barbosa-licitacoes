import json
import os
import sqlite3
import threading
from datetime import date, datetime
from functools import wraps
from werkzeug.security import check_password_hash, generate_password_hash
from flask import Flask, jsonify, make_response, render_template, request, send_from_directory

try:
    import psycopg2
    from psycopg2.extras import RealDictCursor
except ImportError:
    psycopg2 = None
    RealDictCursor = None

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER', os.path.join(BASE_DIR, 'uploads'))
os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app = Flask(__name__)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'barbosa-licitacoes-chave-secreta-2026')
app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = 25 * 1024 * 1024  # 25 MB

AUTH_COOKIE_NAME = 'barbosa_auth_token'


def _normalizar_database_url(url):
    url = (url or '').strip()
    if url.startswith('postgres://'):
        return 'postgresql://' + url[len('postgres://'):]
    return url


DATABASE_URL = _normalizar_database_url(os.environ.get('DATABASE_URL', ''))

_db_init_lock = threading.Lock()
_db_inicializado = False


def is_postgres():
    return bool(DATABASE_URL and psycopg2 is not None)


def _adaptar_sql(query):
    if not is_postgres():
        return query
    sql = query.replace('?', '%s')
    sql = sql.replace('INTEGER PRIMARY KEY AUTOINCREMENT', 'SERIAL PRIMARY KEY')
    return sql


class CursorWrapper:
    def __init__(self, cursor, pg=False, inserted_id=None):
        self._cursor = cursor
        self._pg = pg
        self._inserted_id = inserted_id

    @property
    def lastrowid(self):
        if self._pg:
            return self._inserted_id
        return getattr(self._cursor, 'lastrowid', None)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()


class DBConnectionWrapper:
    def __init__(self, raw_conn, pg=False):
        self._conn = raw_conn
        self._pg = pg

    def execute(self, query, params=()):
        sql = _adaptar_sql(query)
        sql_upper = sql.strip().upper()
        inserted_id = None
        is_insert = self._pg and sql_upper.startswith('INSERT INTO')
        if is_insert and 'RETURNING' not in sql_upper:
            sql = f"{sql.rstrip().rstrip(';')} RETURNING id"
        cur = self._conn.cursor(cursor_factory=RealDictCursor) if self._pg else self._conn.cursor()
        try:
            cur.execute(sql, params)
        except Exception:
            self._conn.rollback()
            if self._pg and is_insert:
                # Fallback caso a tabela não possua coluna `id`
                sql_sem_ret = sql.rsplit(' RETURNING id', 1)[0]
                cur.execute(sql_sem_ret, params)
            else:
                raise
        if is_insert:
            try:
                row = cur.fetchone()
                if isinstance(row, dict):
                    inserted_id = row.get('id')
                elif isinstance(row, (list, tuple)) and row:
                    inserted_id = row[0]
            except Exception:
                inserted_id = None
        return CursorWrapper(cur, pg=self._pg, inserted_id=inserted_id)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def get_db_connection():
    if is_postgres():
        default_ssl = 'require' if 'render.com' in DATABASE_URL else 'prefer'
        sslmode = os.environ.get('PGSSLMODE', default_ssl)
        pg_conn = psycopg2.connect(DATABASE_URL, sslmode=sslmode, connect_timeout=10)
        return DBConnectionWrapper(pg_conn, pg=True)
    db_path = os.path.join(BASE_DIR, 'barbosa_licitacoes.db')
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return DBConnectionWrapper(conn, pg=False)


def _extrair_id_inserido(cursor_wrapper, conn, tabela):
    if cursor_wrapper.lastrowid is not None:
        return cursor_wrapper.lastrowid
    try:
        row = conn.execute(f'SELECT id FROM {tabela} ORDER BY id DESC LIMIT 1').fetchone()
        if row:
            return row['id'] if isinstance(row, dict) else row[0]
    except Exception:
        pass
    return None


def _to_float(val, default=0.0):
    if val is None or val == '':
        return default
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace('R$', '').replace(' ', '')
    if ',' in s and '.' in s:
        s = s.replace('.', '').replace(',', '.')
    elif ',' in s:
        s = s.replace(',', '.')
    try:
        return float(s)
    except (ValueError, TypeError):
        return default


def _nome_seguro(filename):
    if not filename:
        return ''
    base = os.path.basename(filename)
    permitidos = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-')
    limpo = ''.join(ch if ch in permitidos else '_' for ch in base)
    return limpo[:120] or 'arquivo'


def _salvar_arquivo_local(file_storage, subpasta='geral'):
    if not file_storage or not getattr(file_storage, 'filename', ''):
        return '', ''
    nome_limpo = _nome_seguro(file_storage.filename)
    stamp = datetime.now().strftime('%Y%m%d%H%M%S%f')
    nome_armazenado = f"{stamp}_{nome_limpo}"
    pasta_destino = os.path.join(app.config['UPLOAD_FOLDER'], subpasta)
    os.makedirs(pasta_destino, exist_ok=True)
    caminho_completo = os.path.join(pasta_destino, nome_armazenado)
    file_storage.save(caminho_completo)
    caminho_relativo = f"{subpasta}/{nome_armazenado}".replace('\\', '/')
    return nome_limpo, caminho_relativo


def _url_upload(caminho_relativo):
    if not caminho_relativo:
        return ''
    return f"/uploads/{caminho_relativo.lstrip('/')}"


def _garantir_coluna_tabela(conn, tabela, coluna, definicao_sql):
    if is_postgres():
        conn.execute(f'ALTER TABLE {tabela} ADD COLUMN IF NOT EXISTS {coluna} {definicao_sql}')
    else:
        cols = conn.execute(f'PRAGMA table_info({tabela})').fetchall()
        nomes = [r['name'] if isinstance(r, dict) else r[1] for r in cols]
        if coluna not in nomes:
            conn.execute(f'ALTER TABLE {tabela} ADD COLUMN {coluna} {definicao_sql}')


def _sincronizar_schema_legado(conn):
    float_col = 'DOUBLE PRECISION DEFAULT 0' if is_postgres() else 'REAL DEFAULT 0'

    colunas_licitacoes = [
        ('link_edital', "TEXT DEFAULT ''"),
        ('data_esclarecimento', "TEXT DEFAULT ''"),
        ('valor_referencia', float_col),
        ('valor_estimado', float_col),
        ('valor_arrematado', float_col),
        ('observacoes', "TEXT DEFAULT ''"),
    ]
    for col, typedef in colunas_licitacoes:
        _garantir_coluna_tabela(conn, 'licitacoes', col, typedef)

    colunas_clientes = [
        ('cnae_principal', "TEXT DEFAULT ''"),
        ('contato', "TEXT DEFAULT ''"),
        ('validade_cnd_federal', "TEXT DEFAULT ''"),
        ('validade_cnd_estadual', "TEXT DEFAULT ''"),
        ('validade_cnd_municipal', "TEXT DEFAULT ''"),
        ('validade_cnd_fgts', "TEXT DEFAULT ''"),
        ('validade_cnd_trabalhista', "TEXT DEFAULT ''"),
    ]
    for col, typedef in colunas_clientes:
        _garantir_coluna_tabela(conn, 'clientes', col, typedef)

    colunas_culturais = [
        ('proponente', "TEXT DEFAULT ''"),
        ('municipio_rs', "TEXT DEFAULT ''"),
        ('link_edital', "TEXT DEFAULT ''"),
        ('data_fim_inscricao', "TEXT DEFAULT ''"),
        ('data_recurso', "TEXT DEFAULT ''"),
        ('prazo_conclusao_projeto', "TEXT DEFAULT ''"),
        ('valor_solicitado', float_col),
        ('valor_aprovado', float_col),
        ('status', "TEXT DEFAULT 'Em Elaboração'"),
        ('dt_abertura_inscricoes', "TEXT DEFAULT ''"),
        ('dt_impugnacao', "TEXT DEFAULT ''"),
        ('dt_envio_proposta', "TEXT DEFAULT ''"),
        ('dt_selecao', "TEXT DEFAULT ''"),
        ('dt_recurso', "TEXT DEFAULT ''"),
        ('dt_classificacao', "TEXT DEFAULT ''"),
        ('dt_habilitacao', "TEXT DEFAULT ''"),
        ('dt_execucao', "TEXT DEFAULT ''"),
        ('dt_prestacao_contas', "TEXT DEFAULT ''"),
        ('cronograma_json', "TEXT DEFAULT '{}'"),
        ('observacoes', "TEXT DEFAULT ''"),
    ]
    for col, typedef in colunas_culturais:
        _garantir_coluna_tabela(conn, 'projetos_culturais', col, typedef)

    _garantir_coluna_tabela(conn, 'cultural_certidoes', 'arquivo_nome', "TEXT DEFAULT ''")
    _garantir_coluna_tabela(conn, 'cultural_certidoes', 'arquivo_path', "TEXT DEFAULT ''")
    _garantir_coluna_tabela(conn, 'cultural_certidoes', 'observacoes', "TEXT DEFAULT ''")

    _garantir_coluna_tabela(conn, 'cultural_custos', 'categoria', "TEXT DEFAULT 'Produção'")
    _garantir_coluna_tabela(conn, 'cultural_custos', 'unidade', "TEXT DEFAULT 'Unidade'")
    _garantir_coluna_tabela(conn, 'cultural_custos', 'valor_executado', float_col)
    _garantir_coluna_tabela(conn, 'cultural_custos', 'observacoes', "TEXT DEFAULT ''")

    _garantir_coluna_tabela(conn, 'cultural_documentos', 'etapa', "TEXT DEFAULT 'prestacao_contas'")
    _garantir_coluna_tabela(conn, 'cultural_documentos', 'arquivo_nome', "TEXT DEFAULT ''")
    _garantir_coluna_tabela(conn, 'cultural_documentos', 'arquivo_path', "TEXT DEFAULT ''")
    _garantir_coluna_tabela(conn, 'cultural_documentos', 'link_url', "TEXT DEFAULT ''")
    _garantir_coluna_tabela(conn, 'cultural_documentos', 'valor_comprovante', float_col)
    _garantir_coluna_tabela(conn, 'cultural_documentos', 'data_documento', "TEXT DEFAULT ''")
    _garantir_coluna_tabela(conn, 'cultural_documentos', 'criado_em', "TEXT DEFAULT ''")


def init_db():
    conn = get_db_connection()
    try:
        pg = is_postgres()
        pk_type = 'SERIAL PRIMARY KEY' if pg else 'INTEGER PRIMARY KEY AUTOINCREMENT'
        float_type = 'DOUBLE PRECISION' if pg else 'REAL'
        bool_true = 'TRUE' if pg else '1'

        conn.execute(f'''
            CREATE TABLE IF NOT EXISTS usuarios (
                id {pk_type},
                nome TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                senha_hash TEXT NOT NULL,
                perfil TEXT NOT NULL DEFAULT 'viewer',
                precisa_trocar_senha BOOLEAN NOT NULL DEFAULT {bool_true},
                ativo BOOLEAN NOT NULL DEFAULT {bool_true},
                acesso_licitacoes BOOLEAN NOT NULL DEFAULT {bool_true},
                acesso_cultural BOOLEAN NOT NULL DEFAULT {bool_true}
            )
        ''')

        conn.execute(f'''
            CREATE TABLE IF NOT EXISTS clientes (
                id {pk_type},
                razao_social TEXT NOT NULL,
                cnpj TEXT NOT NULL,
                cnae_principal TEXT DEFAULT '',
                contato TEXT DEFAULT '',
                validade_cnd_federal TEXT DEFAULT '',
                validade_cnd_estadual TEXT DEFAULT '',
                validade_cnd_municipal TEXT DEFAULT '',
                validade_cnd_fgts TEXT DEFAULT '',
                validade_cnd_trabalhista TEXT DEFAULT ''
            )
        ''')

        conn.execute(f'''
            CREATE TABLE IF NOT EXISTS licitacoes (
                id {pk_type},
                cliente_id INTEGER,
                orgao TEXT NOT NULL,
                numero_edital TEXT NOT NULL,
                objeto TEXT NOT NULL,
                portal TEXT DEFAULT '',
                link_edital TEXT DEFAULT '',
                data_esclarecimento TEXT DEFAULT '',
                data_disputa TEXT DEFAULT '',
                valor_referencia {float_type} DEFAULT 0,
                valor_estimado {float_type} DEFAULT 0,
                valor_arrematado {float_type} DEFAULT 0,
                status TEXT DEFAULT 'Analisando Edital',
                observacoes TEXT DEFAULT ''
            )
        ''')

        conn.execute(f'''
            CREATE TABLE IF NOT EXISTS projetos_culturais (
                id {pk_type},
                edital TEXT NOT NULL,
                titulo_projeto TEXT NOT NULL,
                proponente TEXT DEFAULT '',
                municipio_rs TEXT DEFAULT '',
                link_edital TEXT DEFAULT '',
                data_fim_inscricao TEXT DEFAULT '',
                data_recurso TEXT DEFAULT '',
                prazo_conclusao_projeto TEXT DEFAULT '',
                valor_solicitado {float_type} DEFAULT 0,
                valor_aprovado {float_type} DEFAULT 0,
                status TEXT DEFAULT 'Em Elaboração',
                dt_abertura_inscricoes TEXT DEFAULT '',
                dt_impugnacao TEXT DEFAULT '',
                dt_envio_proposta TEXT DEFAULT '',
                dt_selecao TEXT DEFAULT '',
                dt_recurso TEXT DEFAULT '',
                dt_classificacao TEXT DEFAULT '',
                dt_habilitacao TEXT DEFAULT '',
                dt_execucao TEXT DEFAULT '',
                dt_prestacao_contas TEXT DEFAULT '',
                cronograma_json TEXT DEFAULT '{{}}',
                observacoes TEXT DEFAULT ''
            )
        ''')

        conn.execute(f'''
            CREATE TABLE IF NOT EXISTS cultural_certidoes (
                id {pk_type},
                projeto_id INTEGER NOT NULL,
                nome_documento TEXT NOT NULL,
                orgao_emissor TEXT DEFAULT '',
                data_emissao TEXT DEFAULT '',
                data_vencimento TEXT DEFAULT '',
                arquivo_nome TEXT DEFAULT '',
                arquivo_path TEXT DEFAULT '',
                observacoes TEXT DEFAULT ''
            )
        ''')

        conn.execute(f'''
            CREATE TABLE IF NOT EXISTS cultural_custos (
                id {pk_type},
                projeto_id INTEGER NOT NULL,
                rubrica TEXT NOT NULL,
                categoria TEXT DEFAULT 'Produção',
                unidade TEXT DEFAULT 'Unidade',
                quantidade {float_type} DEFAULT 1,
                valor_unitario {float_type} DEFAULT 0,
                valor_total {float_type} DEFAULT 0,
                valor_executado {float_type} DEFAULT 0,
                observacoes TEXT DEFAULT ''
            )
        ''')

        conn.execute(f'''
            CREATE TABLE IF NOT EXISTS cultural_documentos (
                id {pk_type},
                projeto_id INTEGER NOT NULL,
                etapa TEXT DEFAULT 'prestacao_contas',
                tipo_documento TEXT DEFAULT 'Nota Fiscal',
                titulo TEXT NOT NULL,
                arquivo_nome TEXT DEFAULT '',
                arquivo_path TEXT DEFAULT '',
                link_url TEXT DEFAULT '',
                valor_comprovante {float_type} DEFAULT 0,
                data_documento TEXT DEFAULT '',
                criado_em TEXT DEFAULT ''
            )
        ''')

        _sincronizar_schema_legado(conn)

        admin_email = (os.environ.get('ADMIN_EMAIL') or 'admin@barbosalicitacoes.com.br').strip().lower()
        admin_senha = os.environ.get('ADMIN_PASSWORD') or 'Barbosa@2026'
        admin_nome = os.environ.get('ADMIN_NAME') or 'Administrador Barbosa'

        existente = conn.execute('SELECT id FROM usuarios WHERE LOWER(email) = ?', (admin_email,)).fetchone()
        if not existente:
            senha_hash = generate_password_hash(admin_senha)
            conn.execute(f'''
                INSERT INTO usuarios (nome, email, senha_hash, perfil, precisa_trocar_senha, ativo, acesso_licitacoes, acesso_cultural)
                VALUES (?, ?, ?, 'admin', {bool_true}, {bool_true}, {bool_true}, {bool_true})
            ''', (admin_nome, admin_email, senha_hash))
        else:
            conn.execute(f'''
                UPDATE usuarios
                SET perfil = 'admin', ativo = {bool_true}, acesso_licitacoes = {bool_true}, acesso_cultural = {bool_true}
                WHERE LOWER(email) = ?
            ''', (admin_email,))

        if is_postgres():
            for tbl in (
                'usuarios',
                'clientes',
                'licitacoes',
                'projetos_culturais',
                'cultural_certidoes',
                'cultural_custos',
                'cultural_documentos',
            ):
                seq_name = f"{tbl}_id_seq"
                conn.execute(f"CREATE SEQUENCE IF NOT EXISTS {seq_name}")
                conn.execute(
                    f"ALTER TABLE {tbl} ALTER COLUMN id SET DEFAULT nextval('{seq_name}')"
                )
                conn.execute(f"ALTER SEQUENCE {seq_name} OWNED BY {tbl}.id")
                conn.execute(
                    f"SELECT setval('{seq_name}', COALESCE((SELECT MAX(id) FROM {tbl}), 1), true)"
                )

        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def garantir_init_db(forcar=False):
    global _db_inicializado
    if _db_inicializado and not forcar:
        return
    with _db_init_lock:
        if _db_inicializado and not forcar:
            return
        init_db()
        _db_inicializado = True


try:
    garantir_init_db()
except Exception as exc:
    app.logger.warning(f"init_db aviso inicial: {exc}")


@app.before_request
def _garantir_db_pronto():
    if request.path.startswith('/api/'):
        try:
            garantir_init_db()
        except Exception as exc:
            return jsonify({'error': f'Falha de conexão com o banco de dados: {exc}'}), 500


@app.errorhandler(500)
def _handle_500(exc):
    app.logger.exception(f"Erro interno não tratado: {exc}")
    return jsonify({'error': 'Erro interno no servidor'}), 500


def _criar_token_sessao(user_row):
    from itsdangerous import URLSafeTimedSerializer
    s = URLSafeTimedSerializer(app.config['SECRET_KEY'])
    return s.dumps({'user_id': user_row['id'], 'perfil': user_row['perfil']})


def _ler_token_sessao(token):
    if not token:
        return None
    from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
    s = URLSafeTimedSerializer(app.config['SECRET_KEY'])
    try:
        return s.loads(token, max_age=60 * 60 * 24 * 7)
    except (BadSignature, SignatureExpired):
        return None


def _usuario_atual():
    token = request.cookies.get(AUTH_COOKIE_NAME)
    payload = _ler_token_sessao(token)
    if not payload or not payload.get('user_id'):
        return None

    conn = get_db_connection()
    try:
        row = conn.execute(
            'SELECT id, nome, email, perfil, precisa_trocar_senha, ativo, acesso_licitacoes, acesso_cultural FROM usuarios WHERE id = ?',
            (payload['user_id'],)
        ).fetchone()
        if not row:
            return None
        user = dict(row)
        if not user.get('ativo'):
            return None
        user['precisa_trocar_senha'] = bool(user.get('precisa_trocar_senha'))
        user['acesso_licitacoes'] = bool(user.get('acesso_licitacoes', True))
        user['acesso_cultural'] = bool(user.get('acesso_cultural', True))
        return user
    finally:
        conn.close()


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = _usuario_atual()
        if not user:
            return jsonify({'error': 'Não autenticado'}), 401
        if user['precisa_trocar_senha'] and request.endpoint not in ('trocar_senha', 'logout', 'auth_me'):
            return jsonify({'error': 'Troca de senha obrigatória no primeiro acesso', 'precisa_trocar_senha': True}), 428
        request.current_user = user
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @wraps(fn)
    @login_required
    def wrapper(*args, **kwargs):
        if request.current_user.get('perfil') != 'admin':
            return jsonify({'error': 'Acesso restrito a administradores'}), 403
        return fn(*args, **kwargs)
    return wrapper


def modulo_required(modulo):
    def decorator(fn):
        @wraps(fn)
        @login_required
        def wrapper(*args, **kwargs):
            user = request.current_user
            if modulo == 'licitacoes' and not user.get('acesso_licitacoes', True):
                return jsonify({'error': 'Você não tem permissão para acessar o módulo de Licitações'}), 403
            if modulo == 'cultural' and not user.get('acesso_cultural', False):
                return jsonify({'error': 'Você não tem permissão para acessar o módulo de Produções Culturais'}), 403
            return fn(*args, **kwargs)
        return wrapper
    return decorator


@app.route('/api/health', methods=['GET'])
def health_check():
    try:
        garantir_init_db()
        conn = get_db_connection()
        try:
            row = conn.execute('SELECT COUNT(*) AS total FROM projetos_culturais').fetchone()
            total_culturais = row['total'] if isinstance(row, dict) else (row[0] if row else 0)
            row_lic = conn.execute('SELECT COUNT(*) AS total FROM licitacoes').fetchone()
            total_licitacoes = row_lic['total'] if isinstance(row_lic, dict) else (row_lic[0] if row_lic else 0)
        finally:
            conn.close()
        return jsonify({
            'status': 'ok',
            'engine': 'postgresql' if is_postgres() else 'sqlite',
            'database_url_configured': bool(DATABASE_URL),
            'counts': {
                'projetos_culturais': total_culturais,
                'licitacoes': total_licitacoes,
            }
        })
    except Exception as exc:
        return jsonify({
            'status': 'error',
            'engine': 'postgresql' if is_postgres() else 'sqlite',
            'database_url_configured': bool(DATABASE_URL),
            'error': str(exc)
        }), 500


@app.route('/')
def index():
    try:
        garantir_init_db()
    except Exception:
        pass
    return render_template('index.html')


@app.route('/uploads/<path:subpath>')
@login_required
def baixar_upload(subpath):
    return send_from_directory(app.config['UPLOAD_FOLDER'], subpath, as_attachment=False)


@app.route('/api/auth/login', methods=['POST'])
def login():
    data = request.get_json(silent=True) or {}
    email = (data.get('email') or '').strip().lower()
    senha = data.get('senha') or ''

    if not email or not senha:
        return jsonify({'error': 'Informe e-mail e senha'}), 400

    conn = get_db_connection()
    try:
        row = conn.execute(
            'SELECT id, nome, email, senha_hash, perfil, precisa_trocar_senha, ativo, acesso_licitacoes, acesso_cultural FROM usuarios WHERE LOWER(email) = ?',
            (email,)
        ).fetchone()
        if not row:
            return jsonify({'error': 'E-mail ou senha inválidos'}), 401

        user = dict(row)
        if not user.get('ativo'):
            return jsonify({'error': 'Usuário desativado. Contate o administrador.'}), 403

        if not check_password_hash(user['senha_hash'], senha):
            return jsonify({'error': 'E-mail ou senha inválidos'}), 401

        user_safe = {
            'id': user['id'],
            'nome': user['nome'],
            'email': user['email'],
            'perfil': user['perfil'],
            'precisa_trocar_senha': bool(user['precisa_trocar_senha']),
            'acesso_licitacoes': bool(user.get('acesso_licitacoes', True)),
            'acesso_cultural': bool(user.get('acesso_cultural', True)),
        }
        token = _criar_token_sessao(user_safe)
        resp = make_response(jsonify({'authenticated': True, 'user': user_safe}))
        is_https = request.is_secure or request.headers.get('X-Forwarded-Proto', '').lower() == 'https'
        resp.set_cookie(
            AUTH_COOKIE_NAME,
            token,
            httponly=True,
            samesite='Lax',
            secure=is_https,
            max_age=60 * 60 * 24 * 7,
            path='/'
        )
        return resp
    finally:
        conn.close()


@app.route('/api/auth/logout', methods=['POST'])
def logout():
    resp = make_response(jsonify({'authenticated': False}))
    resp.delete_cookie(AUTH_COOKIE_NAME, path='/')
    return resp


@app.route('/api/auth/me', methods=['GET'])
def auth_me():
    user = _usuario_atual()
    if not user:
        return jsonify({'authenticated': False, 'user': None})
    return jsonify({
        'authenticated': True,
        'user': {
            'id': user['id'],
            'nome': user['nome'],
            'email': user['email'],
            'perfil': user['perfil'],
            'precisa_trocar_senha': user['precisa_trocar_senha'],
            'acesso_licitacoes': user['acesso_licitacoes'],
            'acesso_cultural': user['acesso_cultural'],
        }
    })


@app.route('/api/auth/trocar-senha', methods=['POST'])
@login_required
def trocar_senha():
    data = request.get_json(silent=True) or {}
    nova_senha = data.get('nova_senha') or ''
    if len(nova_senha) < 6:
        return jsonify({'error': 'A nova senha deve ter pelo menos 6 caracteres'}), 400

    novo_hash = generate_password_hash(nova_senha)
    conn = get_db_connection()
    try:
        if is_postgres():
            conn.execute(
                'UPDATE usuarios SET senha_hash = ?, precisa_trocar_senha = FALSE WHERE id = ?',
                (novo_hash, request.current_user['id'])
            )
        else:
            conn.execute(
                'UPDATE usuarios SET senha_hash = ?, precisa_trocar_senha = 0 WHERE id = ?',
                (novo_hash, request.current_user['id'])
            )
        conn.commit()
        return jsonify({'status': 'password_updated'})
    finally:
        conn.close()


@app.route('/api/usuarios', methods=['GET', 'POST'])
@admin_required
def gerenciar_usuarios():
    conn = get_db_connection()
    try:
        if request.method == 'GET':
            rows = conn.execute(
                'SELECT id, nome, email, perfil, precisa_trocar_senha, ativo, acesso_licitacoes, acesso_cultural FROM usuarios ORDER BY id ASC'
            ).fetchall()
            lista = []
            for r in rows:
                d = dict(r)
                d['precisa_trocar_senha'] = bool(d.get('precisa_trocar_senha'))
                d['ativo'] = bool(d.get('ativo'))
                d['acesso_licitacoes'] = bool(d.get('acesso_licitacoes', True))
                d['acesso_cultural'] = bool(d.get('acesso_cultural', True))
                lista.append(d)
            return jsonify(lista)

        data = request.get_json(silent=True) or {}
        nome = (data.get('nome') or '').strip()
        email = (data.get('email') or '').strip().lower()
        senha_provisoria = data.get('senha_provisoria') or ''
        perfil = data.get('perfil') if data.get('perfil') in ('admin', 'viewer') else 'viewer'
        acesso_lic = bool(data.get('acesso_licitacoes', True))
        acesso_cult = bool(data.get('acesso_cultural', True))

        if not nome or not email or len(senha_provisoria) < 6:
            return jsonify({'error': 'Preencha nome, e-mail e senha provisória (mín. 6 caracteres)'}), 400

        existente = conn.execute('SELECT id FROM usuarios WHERE LOWER(email) = ?', (email,)).fetchone()
        if existente:
            return jsonify({'error': 'Já existe um usuário com este e-mail'}), 409

        senha_hash = generate_password_hash(senha_provisoria)
        if is_postgres():
            conn.execute('''
                INSERT INTO usuarios (nome, email, senha_hash, perfil, precisa_trocar_senha, ativo, acesso_licitacoes, acesso_cultural)
                VALUES (?, ?, ?, ?, TRUE, TRUE, ?, ?)
            ''', (nome, email, senha_hash, perfil, acesso_lic, acesso_cult))
        else:
            conn.execute('''
                INSERT INTO usuarios (nome, email, senha_hash, perfil, precisa_trocar_senha, ativo, acesso_licitacoes, acesso_cultural)
                VALUES (?, ?, ?, ?, 1, 1, ?, ?)
            ''', (nome, email, senha_hash, perfil, 1 if acesso_lic else 0, 1 if acesso_cult else 0))
        conn.commit()
        return jsonify({'status': 'created'}), 201
    finally:
        conn.close()


@app.route('/api/usuarios/<int:user_id>', methods=['PATCH'])
@admin_required
def atualizar_usuario(user_id):
    data = request.get_json(silent=True) or {}
    conn = get_db_connection()
    try:
        row = conn.execute('SELECT id FROM usuarios WHERE id = ?', (user_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Usuário não encontrado'}), 404

        if 'ativo' in data:
            novo_ativo = bool(data['ativo'])
            val = novo_ativo if is_postgres() else (1 if novo_ativo else 0)
            conn.execute('UPDATE usuarios SET ativo = ? WHERE id = ?', (val, user_id))

        if 'acesso_licitacoes' in data:
            novo_lic = bool(data['acesso_licitacoes'])
            val = novo_lic if is_postgres() else (1 if novo_lic else 0)
            conn.execute('UPDATE usuarios SET acesso_licitacoes = ? WHERE id = ?', (val, user_id))

        if 'acesso_cultural' in data:
            novo_cult = bool(data['acesso_cultural'])
            val = novo_cult if is_postgres() else (1 if novo_cult else 0)
            conn.execute('UPDATE usuarios SET acesso_cultural = ? WHERE id = ?', (val, user_id))

        if data.get('resetar_senha'):
            nova_prov = data.get('senha_provisoria') or 'Barbosa@2026'
            if len(nova_prov) < 6:
                return jsonify({'error': 'Senha provisória deve ter pelo menos 6 caracteres'}), 400
            senha_hash = generate_password_hash(nova_prov)
            if is_postgres():
                conn.execute(
                    'UPDATE usuarios SET senha_hash = ?, precisa_trocar_senha = TRUE WHERE id = ?',
                    (senha_hash, user_id)
                )
            else:
                conn.execute(
                    'UPDATE usuarios SET senha_hash = ?, precisa_trocar_senha = 1 WHERE id = ?',
                    (senha_hash, user_id)
                )

        conn.commit()
        return jsonify({'status': 'updated'})
    finally:
        conn.close()


@app.route('/api/clientes', methods=['GET', 'POST'])
@modulo_required('licitacoes')
def handle_clientes():
    if request.method == 'POST' and request.current_user.get('perfil') != 'admin':
        return jsonify({'error': 'Apenas administradores podem cadastrar/editar clientes'}), 403

    conn = get_db_connection()
    try:
        if request.method == 'GET':
            rows = conn.execute('SELECT * FROM clientes ORDER BY razao_social ASC, id DESC').fetchall()
            return jsonify([dict(row) for row in rows])

        data = request.get_json(silent=True) or {}
        razao_social = (data.get('razao_social') or '').strip()
        cnpj = (data.get('cnpj') or '').strip()
        if not razao_social or not cnpj:
            return jsonify({'error': 'Razão social e CNPJ são obrigatórios'}), 400

        cur = conn.execute('''
            INSERT INTO clientes (
                razao_social, cnpj, cnae_principal, contato,
                validade_cnd_federal, validade_cnd_estadual,
                validade_cnd_municipal,
                validade_cnd_fgts, validade_cnd_trabalhista
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            razao_social,
            cnpj,
            (data.get('cnae_principal') or '').strip(),
            (data.get('contato') or '').strip(),
            data.get('validade_cnd_federal') or '',
            data.get('validade_cnd_estadual') or '',
            data.get('validade_cnd_municipal') or '',
            data.get('validade_cnd_fgts') or '',
            data.get('validade_cnd_trabalhista') or ''
        ))
        conn.commit()
        novo_id = _extrair_id_inserido(cur, conn, 'clientes')
        return jsonify({'status': 'success', 'id': novo_id}), 201
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao processar cliente: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/clientes/<int:id>', methods=['PUT'])
@modulo_required('licitacoes')
def update_cliente(id):
    if request.current_user.get('perfil') != 'admin':
        return jsonify({'error': 'Apenas administradores podem cadastrar/editar clientes'}), 403

    data = request.get_json(silent=True) or {}
    razao_social = (data.get('razao_social') or '').strip()
    cnpj = (data.get('cnpj') or '').strip()
    if not razao_social or not cnpj:
        return jsonify({'error': 'Razão social e CNPJ são obrigatórios'}), 400

    conn = get_db_connection()
    try:
        existente = conn.execute('SELECT * FROM clientes WHERE id = ?', (id,)).fetchone()
        if not existente:
            return jsonify({'error': 'Cliente não encontrado'}), 404

        atual = dict(existente)
        conn.execute('''
            UPDATE clientes
            SET razao_social = ?,
                cnpj = ?,
                cnae_principal = ?,
                contato = ?,
                validade_cnd_federal = ?,
                validade_cnd_estadual = ?,
                validade_cnd_municipal = ?,
                validade_cnd_fgts = ?,
                validade_cnd_trabalhista = ?
            WHERE id = ?
        ''', (
            razao_social,
            cnpj,
            (data.get('cnae_principal') if 'cnae_principal' in data else atual.get('cnae_principal') or '').strip(),
            (data.get('contato') if 'contato' in data else atual.get('contato') or '').strip(),
            data.get('validade_cnd_federal') if 'validade_cnd_federal' in data else (atual.get('validade_cnd_federal') or ''),
            data.get('validade_cnd_estadual') if 'validade_cnd_estadual' in data else (atual.get('validade_cnd_estadual') or ''),
            data.get('validade_cnd_municipal') if 'validade_cnd_municipal' in data else (atual.get('validade_cnd_municipal') or ''),
            data.get('validade_cnd_fgts') if 'validade_cnd_fgts' in data else (atual.get('validade_cnd_fgts') or ''),
            data.get('validade_cnd_trabalhista') if 'validade_cnd_trabalhista' in data else (atual.get('validade_cnd_trabalhista') or ''),
            id
        ))
        conn.commit()
        return jsonify({'status': 'updated', 'id': id})
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao atualizar cliente: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/clientes/<int:id>', methods=['DELETE'])
@admin_required
def delete_cliente(id):
    conn = get_db_connection()
    try:
        conn.execute('DELETE FROM clientes WHERE id = ?', (id,))
        conn.commit()
        return jsonify({'status': 'deleted'})
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao excluir cliente: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/licitacoes', methods=['GET', 'POST'])
@modulo_required('licitacoes')
def handle_licitacoes():
    if request.method == 'POST' and request.current_user.get('perfil') != 'admin':
        return jsonify({'error': 'Apenas administradores podem cadastrar/editar licitações'}), 403

    conn = get_db_connection()
    try:
        if request.method == 'GET':
            query = '''
                SELECT l.*, c.razao_social as cliente_nome
                FROM licitacoes l
                LEFT JOIN clientes c ON l.cliente_id = c.id
                ORDER BY CASE WHEN l.data_disputa IS NULL OR l.data_disputa = '' THEN 1 ELSE 0 END,
                         l.data_disputa ASC, l.id DESC
            '''
            rows = conn.execute(query).fetchall()
            return jsonify([dict(row) for row in rows])

        data = request.get_json(silent=True) or {}
        orgao = (data.get('orgao') or '').strip()
        numero_edital = (data.get('numero_edital') or '').strip()
        objeto = (data.get('objeto') or '').strip() or f"Edital {numero_edital} - {orgao}"
        if not orgao or not numero_edital:
            return jsonify({'error': 'Órgão e número do edital são obrigatórios'}), 400

        raw_cliente_id = data.get('cliente_id')
        cliente_id = None
        if raw_cliente_id not in (None, '', 'null'):
            try:
                cliente_id = int(raw_cliente_id)
            except (ValueError, TypeError):
                return jsonify({'error': 'Cliente selecionado inválido'}), 400

            cliente_existe = conn.execute('SELECT id FROM clientes WHERE id = ?', (cliente_id,)).fetchone()
            if not cliente_existe:
                cliente_id = None

        cur = conn.execute('''
            INSERT INTO licitacoes (
                cliente_id, orgao, numero_edital, objeto, portal,
                link_edital, data_esclarecimento, data_disputa,
                valor_referencia, valor_estimado, valor_arrematado,
                status, observacoes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            cliente_id,
            orgao,
            numero_edital,
            objeto,
            (data.get('portal') or '').strip(),
            (data.get('link_edital') or '').strip(),
            data.get('data_esclarecimento') or '',
            data.get('data_disputa') or '',
            _to_float(data.get('valor_referencia'), 0),
            _to_float(data.get('valor_estimado'), 0),
            _to_float(data.get('valor_arrematado'), 0),
            data.get('status') or 'Analisando Edital',
            data.get('observacoes') or ''
        ))
        conn.commit()
        novo_id = _extrair_id_inserido(cur, conn, 'licitacoes')
        return jsonify({'status': 'success', 'id': novo_id}), 201
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao salvar licitação: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/licitacoes/<int:id>', methods=['PUT', 'DELETE'])
@admin_required
def update_delete_licitacao(id):
    conn = get_db_connection()
    try:
        if request.method == 'PUT':
            data = request.get_json(silent=True) or {}
            conn.execute('''
                UPDATE licitacoes
                SET link_edital = ?,
                    data_esclarecimento = ?,
                    data_disputa = ?,
                    valor_referencia = ?,
                    valor_estimado = ?,
                    valor_arrematado = ?,
                    status = ?,
                    observacoes = ?
                WHERE id = ?
            ''', (
                (data.get('link_edital') or '').strip(),
                data.get('data_esclarecimento') or '',
                data.get('data_disputa') or '',
                _to_float(data.get('valor_referencia'), 0),
                _to_float(data.get('valor_estimado'), 0),
                _to_float(data.get('valor_arrematado'), 0),
                data.get('status') or 'Analisando Edital',
                data.get('observacoes') or '',
                id
            ))
            conn.commit()
            return jsonify({'status': 'updated'})

        if request.method == 'DELETE':
            conn.execute('DELETE FROM licitacoes WHERE id = ?', (id,))
            conn.commit()
            return jsonify({'status': 'deleted'})
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao atualizar/excluir licitação: {exc}'}), 500
    finally:
        conn.close()


def _calcular_alerta_vencimento(data_venc_str):
    if not data_venc_str:
        return {'status_alerta': 'Sem data', 'dias_restantes': None, 'nivel': 'secondary'}
    try:
        dt_venc = datetime.strptime(data_venc_str[:10], '%Y-%m-%d').date()
        hoje = date.today()
        dias = (dt_venc - hoje).days
        if dias < 0:
            return {'status_alerta': f'Vencida há {abs(dias)} dia(s)', 'dias_restantes': dias, 'nivel': 'danger'}
        if dias <= 15:
            return {'status_alerta': f'Crítico: vence em {dias} dia(s)', 'dias_restantes': dias, 'nivel': 'danger'}
        if dias <= 30:
            return {'status_alerta': f'Atenção: vence em {dias} dia(s)', 'dias_restantes': dias, 'nivel': 'warning'}
        return {'status_alerta': f'Válida ({dias} dias)', 'dias_restantes': dias, 'nivel': 'success'}
    except Exception:
        return {'status_alerta': 'Data inválida', 'dias_restantes': None, 'nivel': 'secondary'}


def _parse_cronograma(row):
    cronograma = {}
    raw_json = row.get('cronograma_json')
    if raw_json:
        try:
            parsed = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
            if isinstance(parsed, dict):
                cronograma.update(parsed)
        except Exception:
            pass

    mapa_colunas = {
        'abertura': row.get('dt_abertura_inscricoes') or '',
        'impugnacao': row.get('dt_impugnacao') or '',
        'envio_proposta': row.get('dt_envio_proposta') or '',
        'selecao': row.get('dt_selecao') or '',
        'recurso': row.get('dt_recurso') or '',
        'classificacao': row.get('dt_classificacao') or '',
        'habilitacao': row.get('dt_habilitacao') or '',
        'execucao': row.get('dt_execucao') or '',
        'prestacao_contas': row.get('dt_prestacao_contas') or '',
    }
    for k, v in mapa_colunas.items():
        if v and not cronograma.get(k):
            cronograma[k] = v
    return cronograma


def _montar_projeto_cultural(row, certidoes_all, custos_all, docs_all):
    pid = row['id']
    certs = []
    for c in certidoes_all:
        if c['projeto_id'] == pid:
            item_c = dict(c)
            item_c['nome'] = item_c.get('nome_documento') or ''
            item_c['arquivo_url'] = _url_upload(item_c.get('arquivo_path'))
            item_c.update(_calcular_alerta_vencimento(item_c.get('data_vencimento')))
            certs.append(item_c)

    custos = []
    for x in custos_all:
        if x['projeto_id'] == pid:
            item_x = dict(x)
            qtd = _to_float(item_x.get('quantidade'), 1)
            v_unit = _to_float(item_x.get('valor_unitario'), 0)
            v_tot = _to_float(item_x.get('valor_total'), qtd * v_unit)
            item_x['item'] = item_x.get('rubrica') or ''
            item_x['quantidade'] = qtd
            item_x['valor_unitario'] = v_unit
            item_x['valor_total'] = v_tot
            custos.append(item_x)

    docs = []
    for d in docs_all:
        if d['projeto_id'] == pid:
            item_d = dict(d)
            item_d['categoria'] = item_d.get('tipo_documento') or 'Nota Fiscal'
            item_d['descricao'] = item_d.get('titulo') or ''
            item_d['url_externa'] = item_d.get('link_url') or ''
            item_d['arquivo_url'] = _url_upload(item_d.get('arquivo_path'))
            docs.append(item_d)

    p = dict(row)
    p['titulo'] = p.get('titulo_projeto') or ''
    p['prazo_conclusao'] = p.get('prazo_conclusao_projeto') or ''
    p['valor_contemplado'] = _to_float(p.get('valor_aprovado'), 0)
    p['valor_solicitado'] = _to_float(p.get('valor_solicitado'), 0)
    p['cronograma'] = _parse_cronograma(p)
    p['certidoes'] = certs
    p['custos'] = custos
    p['documentos'] = docs
    p['total_orcado'] = sum(_to_float(x.get('valor_total'), 0) for x in custos)
    p['total_executado'] = sum(_to_float(x.get('valor_executado'), 0) for x in custos)
    p['alertas_certidoes'] = sum(1 for c in certs if c['nivel'] in ('danger', 'warning'))
    return p


def _listar_projetos_culturais_db(conn, projeto_id=None):
    if projeto_id is not None:
        proj_rows = [dict(r) for r in conn.execute(
            'SELECT * FROM projetos_culturais WHERE id = ?', (projeto_id,)
        ).fetchall()]
    else:
        proj_rows = [dict(r) for r in conn.execute(
            'SELECT * FROM projetos_culturais ORDER BY id DESC'
        ).fetchall()]

    certidoes = [dict(r) for r in conn.execute(
        'SELECT * FROM cultural_certidoes ORDER BY data_vencimento ASC, id ASC'
    ).fetchall()]
    custos = [dict(r) for r in conn.execute(
        'SELECT * FROM cultural_custos ORDER BY id ASC'
    ).fetchall()]
    documentos = [dict(r) for r in conn.execute(
        'SELECT * FROM cultural_documentos ORDER BY id DESC'
    ).fetchall()]

    return [_montar_projeto_cultural(r, certidoes, custos, documentos) for r in proj_rows]


def _criar_projeto_cultural_db(conn, data):
    titulo = (data.get('titulo') or data.get('titulo_projeto') or '').strip()
    edital = (data.get('edital') or '').strip()
    if not titulo or not edital:
        return None, jsonify({'error': 'Título do projeto e edital são obrigatórios'}), 400

    proponente = (data.get('proponente') or '').strip()
    municipio_rs = (data.get('municipio_rs') or '').strip() or 'Porto Alegre'
    link_edital = (data.get('link_edital') or '').strip()
    data_fim_inscricao = data.get('data_fim_inscricao') or ''
    data_recurso = data.get('data_recurso') or ''
    prazo_conclusao = data.get('prazo_conclusao') or data.get('prazo_conclusao_projeto') or ''
    valor_solicitado = _to_float(data.get('valor_solicitado'), 0)
    valor_contemplado = _to_float(data.get('valor_contemplado') if data.get('valor_contemplado') is not None else data.get('valor_aprovado'), 0)
    status = data.get('status') or 'Em Elaboração'
    cronograma = data.get('cronograma') if isinstance(data.get('cronograma'), dict) else {}
    cronograma_json = json.dumps(cronograma, ensure_ascii=False)

    cur = conn.execute('''
        INSERT INTO projetos_culturais (
            edital, titulo_projeto, proponente, municipio_rs, link_edital,
            data_fim_inscricao, data_recurso, prazo_conclusao_projeto,
            valor_solicitado, valor_aprovado, status,
            dt_abertura_inscricoes, dt_impugnacao, dt_envio_proposta,
            dt_selecao, dt_recurso, dt_classificacao,
            dt_habilitacao, dt_execucao, dt_prestacao_contas,
            cronograma_json, observacoes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        edital,
        titulo,
        proponente,
        municipio_rs,
        link_edital,
        data_fim_inscricao,
        data_recurso,
        prazo_conclusao,
        valor_solicitado,
        valor_contemplado,
        status,
        data.get('dt_abertura_inscricoes') or cronograma.get('abertura') or '',
        data.get('dt_impugnacao') or cronograma.get('impugnacao') or '',
        data.get('dt_envio_proposta') or cronograma.get('envio_proposta') or '',
        data.get('dt_selecao') or cronograma.get('selecao') or '',
        data.get('dt_recurso') or cronograma.get('recurso') or data_recurso or '',
        data.get('dt_classificacao') or cronograma.get('classificacao') or '',
        data.get('dt_habilitacao') or cronograma.get('habilitacao') or '',
        data.get('dt_execucao') or cronograma.get('execucao') or '',
        data.get('dt_prestacao_contas') or cronograma.get('prestacao_contas') or '',
        cronograma_json,
        data.get('observacoes') or ''
    ))
    conn.commit()
    novo_id = _extrair_id_inserido(cur, conn, 'projetos_culturais')
    return novo_id, None, None


def _atualizar_projeto_cultural_db(conn, projeto_id, data):
    existente = conn.execute('SELECT * FROM projetos_culturais WHERE id = ?', (projeto_id,)).fetchone()
    if not existente:
        return jsonify({'error': 'Projeto cultural não encontrado'}), 404

    atual = dict(existente)
    titulo = (data.get('titulo') or data.get('titulo_projeto') or atual.get('titulo_projeto') or '').strip()
    edital = (data.get('edital') or atual.get('edital') or '').strip()
    proponente = (data.get('proponente') if 'proponente' in data else atual.get('proponente') or '').strip()
    municipio_rs = (data.get('municipio_rs') if 'municipio_rs' in data else atual.get('municipio_rs') or '').strip()
    link_edital = (data.get('link_edital') if 'link_edital' in data else atual.get('link_edital') or '').strip()
    data_fim_inscricao = data.get('data_fim_inscricao') if 'data_fim_inscricao' in data else (atual.get('data_fim_inscricao') or '')
    data_recurso = data.get('data_recurso') if 'data_recurso' in data else (atual.get('data_recurso') or '')
    prazo_conclusao = (
        data.get('prazo_conclusao')
        if 'prazo_conclusao' in data
        else (data.get('prazo_conclusao_projeto') if 'prazo_conclusao_projeto' in data else (atual.get('prazo_conclusao_projeto') or ''))
    )
    valor_solicitado = _to_float(data.get('valor_solicitado'), _to_float(atual.get('valor_solicitado'), 0))
    raw_contemplado = data.get('valor_contemplado') if 'valor_contemplado' in data else data.get('valor_aprovado')
    valor_contemplado = _to_float(raw_contemplado, _to_float(atual.get('valor_aprovado'), 0)) if raw_contemplado is not None else _to_float(atual.get('valor_aprovado'), 0)
    status = data.get('status') or atual.get('status') or 'Em Elaboração'

    cronograma = _parse_cronograma(atual)
    if isinstance(data.get('cronograma'), dict):
        cronograma.update(data['cronograma'])
    cronograma_json = json.dumps(cronograma, ensure_ascii=False)

    conn.execute('''
        UPDATE projetos_culturais
        SET edital = ?,
            titulo_projeto = ?,
            proponente = ?,
            municipio_rs = ?,
            link_edital = ?,
            data_fim_inscricao = ?,
            data_recurso = ?,
            prazo_conclusao_projeto = ?,
            valor_solicitado = ?,
            valor_aprovado = ?,
            status = ?,
            dt_abertura_inscricoes = ?,
            dt_impugnacao = ?,
            dt_envio_proposta = ?,
            dt_selecao = ?,
            dt_recurso = ?,
            dt_classificacao = ?,
            dt_habilitacao = ?,
            dt_execucao = ?,
            dt_prestacao_contas = ?,
            cronograma_json = ?,
            observacoes = ?
        WHERE id = ?
    ''', (
        edital,
        titulo,
        proponente,
        municipio_rs,
        link_edital,
        data_fim_inscricao,
        data_recurso,
        prazo_conclusao,
        valor_solicitado,
        valor_contemplado,
        status,
        cronograma.get('abertura', atual.get('dt_abertura_inscricoes') or ''),
        cronograma.get('impugnacao', atual.get('dt_impugnacao') or ''),
        cronograma.get('envio_proposta', atual.get('dt_envio_proposta') or ''),
        cronograma.get('selecao', atual.get('dt_selecao') or ''),
        cronograma.get('recurso', atual.get('dt_recurso') or ''),
        cronograma.get('classificacao', atual.get('dt_classificacao') or ''),
        cronograma.get('habilitacao', atual.get('dt_habilitacao') or ''),
        cronograma.get('execucao', atual.get('dt_execucao') or ''),
        cronograma.get('prestacao_contas', atual.get('dt_prestacao_contas') or ''),
        cronograma_json,
        data.get('observacoes') if 'observacoes' in data else (atual.get('observacoes') or ''),
        projeto_id
    ))
    conn.commit()
    return None


@app.route('/api/culturais', methods=['GET', 'POST'])
@app.route('/api/cultural/projetos', methods=['GET', 'POST'])
@modulo_required('cultural')
def handle_projetos_culturais():
    if request.method == 'POST' and request.current_user.get('perfil') != 'admin':
        return jsonify({'error': 'Apenas administradores podem cadastrar projetos culturais'}), 403

    conn = get_db_connection()
    try:
        if request.method == 'GET':
            return jsonify(_listar_projetos_culturais_db(conn))

        data = request.get_json(silent=True) or {}
        novo_id, err_resp, err_code = _criar_projeto_cultural_db(conn, data)
        if err_resp:
            return err_resp, err_code
        criados = _listar_projetos_culturais_db(conn, projeto_id=novo_id)
        payload = criados[0] if criados else {'id': novo_id, 'status': 'created'}
        return jsonify(payload), 201
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao salvar projeto cultural: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/culturais/<int:projeto_id>', methods=['GET', 'PUT', 'DELETE'])
@app.route('/api/cultural/projetos/<int:projeto_id>', methods=['GET', 'PUT', 'DELETE'])
@modulo_required('cultural')
def update_delete_projeto_cultural(projeto_id):
    if request.method in ('PUT', 'DELETE') and request.current_user.get('perfil') != 'admin':
        return jsonify({'error': 'Apenas administradores podem alterar ou excluir projetos culturais'}), 403

    conn = get_db_connection()
    try:
        if request.method == 'GET':
            itens = _listar_projetos_culturais_db(conn, projeto_id=projeto_id)
            if not itens:
                return jsonify({'error': 'Projeto cultural não encontrado'}), 404
            return jsonify(itens[0])

        if request.method == 'PUT':
            data = request.get_json(silent=True) or {}
            err = _atualizar_projeto_cultural_db(conn, projeto_id, data)
            if err:
                return err
            itens = _listar_projetos_culturais_db(conn, projeto_id=projeto_id)
            return jsonify(itens[0] if itens else {'status': 'updated'})

        if request.method == 'DELETE':
            conn.execute('DELETE FROM projetos_culturais WHERE id = ?', (projeto_id,))
            conn.commit()
            return jsonify({'status': 'deleted'})
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao processar projeto cultural: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/culturais/<int:projeto_id>/cronograma', methods=['PUT'])
@admin_required
def atualizar_cronograma_cultural(projeto_id):
    conn = get_db_connection()
    try:
        data = request.get_json(silent=True) or {}
        cronograma = data.get('cronograma') if isinstance(data.get('cronograma'), dict) else data
        err = _atualizar_projeto_cultural_db(conn, projeto_id, {'cronograma': cronograma})
        if err:
            return err
        itens = _listar_projetos_culturais_db(conn, projeto_id=projeto_id)
        return jsonify(itens[0] if itens else {'status': 'updated'})
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao salvar cronograma: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/culturais/<int:projeto_id>/certidoes', methods=['POST'])
@app.route('/api/cultural/projetos/<int:projeto_id>/certidoes', methods=['POST'])
@admin_required
def add_certidao_cultural(projeto_id):
    form = request.form if request.form else (request.get_json(silent=True) or {})
    nome_documento = (form.get('nome') or form.get('nome_documento') or '').strip()
    orgao_emissor = (form.get('orgao_emissor') or '').strip()
    data_emissao = form.get('data_emissao') or ''
    data_vencimento = form.get('data_vencimento') or ''
    observacoes = form.get('observacoes') or ''

    if not nome_documento:
        return jsonify({'error': 'Informe o nome da certidão/documento'}), 400

    arquivo = request.files.get('arquivo')
    arquivo_nome, arquivo_path = _salvar_arquivo_local(arquivo, subpasta=f'projeto_{projeto_id}/certidoes')

    conn = get_db_connection()
    try:
        cur = conn.execute('''
            INSERT INTO cultural_certidoes (
                projeto_id, nome_documento, orgao_emissor, data_emissao,
                data_vencimento, arquivo_nome, arquivo_path, observacoes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            projeto_id, nome_documento, orgao_emissor, data_emissao,
            data_vencimento, arquivo_nome, arquivo_path, observacoes
        ))
        conn.commit()
        cert_id = _extrair_id_inserido(cur, conn, 'cultural_certidoes')
        item = {
            'id': cert_id,
            'projeto_id': projeto_id,
            'nome': nome_documento,
            'nome_documento': nome_documento,
            'orgao_emissor': orgao_emissor,
            'data_emissao': data_emissao,
            'data_vencimento': data_vencimento,
            'arquivo_nome': arquivo_nome,
            'arquivo_path': arquivo_path,
            'arquivo_url': _url_upload(arquivo_path),
            'observacoes': observacoes,
        }
        item.update(_calcular_alerta_vencimento(data_vencimento))
        return jsonify(item), 201
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao salvar certidão: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/culturais/<int:projeto_id>/certidoes/<int:cert_id>', methods=['DELETE'])
@app.route('/api/cultural/certidoes/<int:cert_id>', methods=['DELETE'])
@admin_required
def delete_certidao_cultural(cert_id, projeto_id=None):
    conn = get_db_connection()
    try:
        if projeto_id is not None:
            conn.execute('DELETE FROM cultural_certidoes WHERE id = ? AND projeto_id = ?', (cert_id, projeto_id))
        else:
            conn.execute('DELETE FROM cultural_certidoes WHERE id = ?', (cert_id,))
        conn.commit()
        return jsonify({'status': 'deleted'})
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao excluir certidão: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/culturais/<int:projeto_id>/custos', methods=['POST'])
@app.route('/api/cultural/projetos/<int:projeto_id>/custos', methods=['POST'])
@admin_required
def add_custo_cultural(projeto_id):
    data = request.get_json(silent=True) or {}
    rubrica = (data.get('item') or data.get('rubrica') or '').strip()
    if not rubrica:
        return jsonify({'error': 'Informe o item / rubrica de custo'}), 400

    qtd = _to_float(data.get('quantidade'), 1)
    v_unit = _to_float(data.get('valor_unitario'), 0)
    v_total = _to_float(data.get('valor_total'), qtd * v_unit)
    v_exec = _to_float(data.get('valor_executado'), 0)

    conn = get_db_connection()
    try:
        cur = conn.execute('''
            INSERT INTO cultural_custos (
                projeto_id, rubrica, categoria, unidade, quantidade,
                valor_unitario, valor_total, valor_executado, observacoes
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            projeto_id,
            rubrica,
            data.get('categoria') or 'Produção',
            data.get('unidade') or 'Unidade',
            qtd,
            v_unit,
            v_total,
            v_exec,
            data.get('observacoes') or ''
        ))
        conn.commit()
        custo_id = _extrair_id_inserido(cur, conn, 'cultural_custos')
        return jsonify({
            'id': custo_id,
            'projeto_id': projeto_id,
            'item': rubrica,
            'rubrica': rubrica,
            'categoria': data.get('categoria') or 'Produção',
            'unidade': data.get('unidade') or 'Unidade',
            'quantidade': qtd,
            'valor_unitario': v_unit,
            'valor_total': v_total,
            'valor_executado': v_exec,
            'observacoes': data.get('observacoes') or ''
        }), 201
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao salvar item de custo: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/culturais/<int:projeto_id>/custos/<int:custo_id>', methods=['DELETE'])
@app.route('/api/cultural/custos/<int:custo_id>', methods=['DELETE'])
@admin_required
def delete_custo_cultural(custo_id, projeto_id=None):
    conn = get_db_connection()
    try:
        if projeto_id is not None:
            conn.execute('DELETE FROM cultural_custos WHERE id = ? AND projeto_id = ?', (custo_id, projeto_id))
        else:
            conn.execute('DELETE FROM cultural_custos WHERE id = ?', (custo_id,))
        conn.commit()
        return jsonify({'status': 'deleted'})
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao excluir item de custo: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/culturais/<int:projeto_id>/documentos', methods=['POST'])
@app.route('/api/cultural/projetos/<int:projeto_id>/documentos', methods=['POST'])
@admin_required
def add_documento_cultural(projeto_id):
    form = request.form if request.form else (request.get_json(silent=True) or {})
    etapa = (form.get('etapa') or 'prestacao_contas').strip()
    tipo_documento = (form.get('categoria') or form.get('tipo_documento') or 'Nota Fiscal').strip()
    titulo = (form.get('descricao') or form.get('titulo') or '').strip()
    link_url = (form.get('url_externa') or form.get('link_url') or '').strip()
    valor_comprovante = _to_float(form.get('valor_comprovante'), 0)
    data_documento = form.get('data_documento') or ''
    criado_em = datetime.now().strftime('%Y-%m-%d %H:%M')

    if not titulo:
        return jsonify({'error': 'Informe a descrição / título do comprovante'}), 400

    arquivo = request.files.get('arquivo')
    arquivo_nome, arquivo_path = _salvar_arquivo_local(arquivo, subpasta=f'projeto_{projeto_id}/{etapa}')

    if not arquivo_path and not link_url:
        return jsonify({'error': 'Anexe um arquivo ou informe um link válido'}), 400

    conn = get_db_connection()
    try:
        cur = conn.execute('''
            INSERT INTO cultural_documentos (
                projeto_id, etapa, tipo_documento, titulo, arquivo_nome,
                arquivo_path, link_url, valor_comprovante, data_documento, criado_em
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            projeto_id, etapa, tipo_documento, titulo, arquivo_nome,
            arquivo_path, link_url, valor_comprovante, data_documento, criado_em
        ))
        conn.commit()
        doc_id = _extrair_id_inserido(cur, conn, 'cultural_documentos')
        return jsonify({
            'id': doc_id,
            'projeto_id': projeto_id,
            'etapa': etapa,
            'categoria': tipo_documento,
            'tipo_documento': tipo_documento,
            'descricao': titulo,
            'titulo': titulo,
            'arquivo_nome': arquivo_nome,
            'arquivo_path': arquivo_path,
            'arquivo_url': _url_upload(arquivo_path),
            'url_externa': link_url,
            'link_url': link_url,
            'valor_comprovante': valor_comprovante,
            'data_documento': data_documento,
            'criado_em': criado_em
        }), 201
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao salvar documento: {exc}'}), 500
    finally:
        conn.close()


@app.route('/api/culturais/<int:projeto_id>/documentos/<int:doc_id>', methods=['DELETE'])
@app.route('/api/cultural/documentos/<int:doc_id>', methods=['DELETE'])
@admin_required
def delete_documento_cultural(doc_id, projeto_id=None):
    conn = get_db_connection()
    try:
        if projeto_id is not None:
            conn.execute('DELETE FROM cultural_documentos WHERE id = ? AND projeto_id = ?', (doc_id, projeto_id))
        else:
            conn.execute('DELETE FROM cultural_documentos WHERE id = ?', (doc_id,))
        conn.commit()
        return jsonify({'status': 'deleted'})
    except Exception as exc:
        conn.rollback()
        return jsonify({'error': f'Erro ao excluir documento: {exc}'}), 500
    finally:
        conn.close()


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    is_debug = os.environ.get('FLASK_DEBUG', '').strip().lower() in ('1', 'true', 'yes')
    app.run(host='0.0.0.0', port=port, debug=is_debug)