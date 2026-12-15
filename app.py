"""Amigo Secreto com login pelo Discord.

Rodar:  python app.py   (veja o README.md para configurar o .env)
"""
import os
import random
import secrets
import sqlite3
import uuid
import gunicorn
from datetime import datetime
from functools import wraps
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv
from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   send_from_directory, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

load_dotenv()

# ---------------------------------------------------------------- config ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
DB_PATH = os.path.join(DATA_DIR, "amigo_secreto.db")
UPLOAD_DIR = os.path.join(DATA_DIR, "uploads")

DISCORD_CLIENT_ID = os.environ.get("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "")
DISCORD_REDIRECT_URI = os.environ.get("DISCORD_REDIRECT_URI", "http://localhost:5000/callback")
DISCORD_API = "https://discord.com/api/v10"

ADMIN_IDS = {x.strip() for x in os.environ.get("ADMIN_DISCORD_IDS", "").split(",") if x.strip()}
TZ = ZoneInfo(os.environ.get("TIMEZONE", "America/Sao_Paulo"))
EVENT_NAME = os.environ.get("EVENT_NAME", "Amigo Secreto da Sauna")
DEV_LOGIN = os.environ.get("DEV_LOGIN") == "1"  # login falso para testes. NUNCA em produção.

# Supabase (produção). Sem isso, usa SQLite e a pasta data/ (desenvolvimento local).
DATABASE_URL = os.environ.get("DATABASE_URL", "")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_SECRET_KEY = os.environ.get("SUPABASE_SECRET_KEY", "")
SUPABASE_BUCKET = os.environ.get("SUPABASE_BUCKET", "referencias")
USE_POSTGRES = bool(DATABASE_URL)
USE_SUPABASE_STORAGE = bool(SUPABASE_URL and SUPABASE_SECRET_KEY)

MAX_IMAGES = 8
MAX_IMAGE_MB = 5
MIN_PARTICIPANTS = 3

if not USE_POSTGRES or not USE_SUPABASE_STORAGE:
    os.makedirs(UPLOAD_DIR, exist_ok=True)

app = Flask(__name__)
# No Render o site fica atrás de um proxy HTTPS.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
if not os.environ.get("SECRET_KEY"):
    print("[aviso] SECRET_KEY não definida: as sessões vão cair a cada reinício.")
app.config.update(
    MAX_CONTENT_LENGTH=(MAX_IMAGES * MAX_IMAGE_MB + 1) * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=DISCORD_REDIRECT_URI.startswith("https://"),
)

# -------------------------------------------------------------- database ---
SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    discord_id    TEXT PRIMARY KEY,
    username      TEXT NOT NULL,
    avatar_url    TEXT,
    display_name  TEXT NOT NULL DEFAULT '',
    wishlist      TEXT NOT NULL DEFAULT '',
    participating INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS images (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    TEXT NOT NULL REFERENCES users(discord_id),
    filename   TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS assignments (
    giver_id    TEXT PRIMARY KEY REFERENCES users(discord_id),
    receiver_id TEXT NOT NULL REFERENCES users(discord_id)
);
"""

# Mesmo esquema no Postgres. O RLS ligado e sem políticas bloqueia o acesso
# às tabelas pela API pública do Supabase; o site conecta como dono e não é afetado.
POSTGRES_SCHEMA = SQLITE_SCHEMA.replace(
    "INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY"
) + "".join(
    f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY;\n"
    for t in ("users", "images", "settings", "assignments")
)


class Database:
    """Envolve sqlite3 ou psycopg com a mesma interface (placeholders '?')."""

    def __init__(self):
        if USE_POSTGRES:
            import psycopg
            from psycopg.rows import dict_row
            self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row,
                                        prepare_threshold=None, connect_timeout=10)
        else:
            self.conn = sqlite3.connect(DB_PATH)
            self.conn.row_factory = sqlite3.Row
            self.conn.execute("PRAGMA foreign_keys = ON")

    def _sql(self, sql):
        return sql.replace("?", "%s") if USE_POSTGRES else sql

    def execute(self, sql, params=()):
        return self.conn.execute(self._sql(sql), params)

    def executemany(self, sql, rows):
        if USE_POSTGRES:
            with self.conn.cursor() as cur:
                cur.executemany(self._sql(sql), rows)
        else:
            self.conn.executemany(sql, rows)

    def commit(self):
        self.conn.commit()

    def close(self):
        self.conn.close()


def db():
    if "db" not in g:
        g.db = Database()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db():
    conn = Database()
    try:
        if USE_POSTGRES:
            for stmt in POSTGRES_SCHEMA.split(";"):
                if stmt.strip():
                    conn.execute(stmt)
        else:
            conn.conn.executescript(SQLITE_SCHEMA)
        conn.commit()
    finally:
        conn.close()


init_db()


# --------------------------------------------------------------- imagens ---
def _storage_headers(extra=None):
    headers = {"apikey": SUPABASE_SECRET_KEY, "Authorization": f"Bearer {SUPABASE_SECRET_KEY}"}
    headers.update(extra or {})
    return headers


CONTENT_TYPES = {"png": "image/png", "jpg": "image/jpeg", "gif": "image/gif", "webp": "image/webp"}


def ensure_bucket():
    """Cria o bucket privado de imagens no Supabase, se ainda não existir."""
    if not USE_SUPABASE_STORAGE:
        return
    try:
        resp = requests.get(f"{SUPABASE_URL}/storage/v1/bucket/{SUPABASE_BUCKET}",
                            headers=_storage_headers(), timeout=15)
        if resp.ok:
            if resp.json().get("public"):
                print(f"[aviso] O bucket '{SUPABASE_BUCKET}' está PÚBLICO no Supabase. "
                      "Desligue 'Public bucket' para as imagens ficarem privadas.")
            return
        resp = requests.post(
            f"{SUPABASE_URL}/storage/v1/bucket", headers=_storage_headers(),
            json={"id": SUPABASE_BUCKET, "name": SUPABASE_BUCKET, "public": False,
                  "file_size_limit": MAX_IMAGE_MB * 1024 * 1024,
                  "allowed_mime_types": list(CONTENT_TYPES.values())},
            timeout=15,
        )
        resp.raise_for_status()
        print(f"Bucket '{SUPABASE_BUCKET}' criado no Supabase.")
    except requests.RequestException as exc:
        print(f"[aviso] Não consegui verificar/criar o bucket '{SUPABASE_BUCKET}': {exc}")


def storage_save(filename, data, ext):
    if USE_SUPABASE_STORAGE:
        resp = requests.post(
            f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}/{filename}",
            headers=_storage_headers({"Content-Type": CONTENT_TYPES[ext]}),
            data=data, timeout=30,
        )
        resp.raise_for_status()
    else:
        with open(os.path.join(UPLOAD_DIR, filename), "wb") as out:
            out.write(data)


def storage_delete(filename):
    if USE_SUPABASE_STORAGE:
        try:
            requests.delete(f"{SUPABASE_URL}/storage/v1/object/{SUPABASE_BUCKET}",
                            headers=_storage_headers(), json={"prefixes": [filename]}, timeout=15)
        except requests.RequestException as exc:
            app.logger.warning("Não consegui apagar %s do Storage: %s", filename, exc)
    else:
        try:
            os.remove(os.path.join(UPLOAD_DIR, filename))
        except FileNotFoundError:
            pass


def storage_response(filename):
    """Bucket privado: gera um link temporário (1h) e redireciona para ele."""
    if USE_SUPABASE_STORAGE:
        resp = requests.post(
            f"{SUPABASE_URL}/storage/v1/object/sign/{SUPABASE_BUCKET}/{filename}",
            headers=_storage_headers(), json={"expiresIn": 3600}, timeout=15,
        )
        if resp.status_code != 200:
            abort(404)
        return redirect(f"{SUPABASE_URL}/storage/v1{resp.json()['signedURL']}")
    return send_from_directory(UPLOAD_DIR, filename)


ensure_bucket()


def get_setting(key):
    row = db().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_setting(key, value):
    db().execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def now():
    return datetime.now(TZ)


def deadline():
    raw = get_setting("deadline")
    return datetime.fromisoformat(raw).replace(tzinfo=TZ) if raw else None


def drawn_at():
    raw = get_setting("drawn_at")
    return datetime.fromisoformat(raw) if raw else None


def signups_open():
    dl = deadline()
    return drawn_at() is None and (dl is None or now() < dl)


def participants():
    return db().execute(
        "SELECT * FROM users WHERE participating = 1 ORDER BY lower(display_name)"
    ).fetchall()


def user_images(uid):
    return db().execute(
        "SELECT * FROM images WHERE user_id = ? ORDER BY id", (uid,)
    ).fetchall()


# ------------------------------------------------------------ auth utils ---
def current_user():
    uid = session.get("uid")
    if not uid:
        return None
    if "user" not in g:
        g.user = db().execute("SELECT * FROM users WHERE discord_id = ?", (uid,)).fetchone()
    return g.user


def is_admin(user):
    return user is not None and user["discord_id"] in ADMIN_IDS


def login_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            session.clear()
            return redirect(url_for("index"))
        return view(*args, **kwargs)
    return wrapper


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapper(*args, **kwargs):
        if not is_admin(current_user()):
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(32)
    return session["csrf"]


@app.before_request
def check_csrf():
    if request.method == "POST":
        sent = request.form.get("csrf", "")
        if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
            abort(400, "Token CSRF inválido. Recarregue a página e tente de novo.")


@app.context_processor
def inject_globals():
    user = current_user()
    return {
        "me": user,
        "me_is_admin": is_admin(user),
        "csrf_token": csrf_token,
        "event_name": EVENT_NAME,
    }


@app.template_filter("br_datetime")
def br_datetime(dt):
    if not dt:
        return ""
    return dt.astimezone(TZ).strftime("%d/%m/%Y às %H:%M")


def avatar_for(discord_id, avatar_hash):
    if avatar_hash:
        ext = "gif" if avatar_hash.startswith("a_") else "png"
        return f"https://cdn.discordapp.com/avatars/{discord_id}/{avatar_hash}.{ext}?size=128"
    try:
        index = (int(discord_id) >> 22) % 6
    except ValueError:
        index = 0
    return f"https://cdn.discordapp.com/embed/avatars/{index}.png"


def upsert_user(discord_id, username, avatar_url, suggested_name):
    conn = db()
    existing = conn.execute("SELECT 1 FROM users WHERE discord_id = ?", (discord_id,)).fetchone()
    if existing:
        conn.execute(
            "UPDATE users SET username = ?, avatar_url = ? WHERE discord_id = ?",
            (username, avatar_url, discord_id),
        )
    else:
        conn.execute(
            "INSERT INTO users(discord_id, username, avatar_url, display_name, created_at) "
            "VALUES(?, ?, ?, ?, ?)",
            (discord_id, username, avatar_url, suggested_name[:60], now().isoformat()),
        )
    conn.commit()


# ---------------------------------------------------------------- login ---
@app.get("/")
def index():
    dl = deadline()
    return render_template("index.html", deadline=dl, signups_open=signups_open(),
                           deadline_iso=dl.isoformat() if dl else "",
                           drawn_at=drawn_at(), participant_count=len(participants()),
                           gifs=home_gifs(), dev_login=DEV_LOGIN,
                           discord_ready=bool(DISCORD_CLIENT_ID))


GIF_DIR = os.path.join(BASE_DIR, "static", "gifs")
os.makedirs(GIF_DIR, exist_ok=True)


def home_gifs():
    """Qualquer imagem colocada em static/gifs/ aparece na página inicial."""
    exts = (".gif", ".png", ".jpg", ".jpeg", ".webp")
    return sorted(f for f in os.listdir(GIF_DIR) if f.lower().endswith(exts))


@app.get("/login")
def login():
    if not DISCORD_CLIENT_ID or not DISCORD_CLIENT_SECRET:
        abort(500, "Configure DISCORD_CLIENT_ID e DISCORD_CLIENT_SECRET no .env")
    state = secrets.token_urlsafe(24)
    session["oauth_state"] = state
    params = {
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state,
        "prompt": "none",
    }
    return redirect("https://discord.com/oauth2/authorize?" + urlencode(params))


@app.get("/callback")
def callback():
    expected = session.pop("oauth_state", None)
    if not expected or request.args.get("state") != expected:
        flash("O login expirou. Tente de novo.", "error")
        return redirect(url_for("index"))
    code = request.args.get("code")
    if not code:
        flash("Login cancelado.", "error")
        return redirect(url_for("index"))

    try:
        token = requests.post(
            f"{DISCORD_API}/oauth2/token",
            data={"grant_type": "authorization_code", "code": code,
                  "redirect_uri": DISCORD_REDIRECT_URI},
            auth=(DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET),
            timeout=10,
        )
        token.raise_for_status()
        access_token = token.json()["access_token"]
        resp = requests.get(f"{DISCORD_API}/users/@me",
                            headers={"Authorization": f"Bearer {access_token}"}, timeout=10)
        resp.raise_for_status()
        info = resp.json()
    except (requests.RequestException, KeyError, ValueError) as exc:
        app.logger.warning("Falha no login do Discord: %s", exc)
        flash("Não deu para falar com o Discord. Tente de novo.", "error")
        return redirect(url_for("index"))

    discord_id = info["id"]
    username = info.get("username", "")
    suggested = info.get("global_name") or username
    upsert_user(discord_id, username, avatar_for(discord_id, info.get("avatar")), suggested)

    session.clear()
    session["uid"] = discord_id
    session.permanent = True
    return redirect(url_for("me"))


@app.route("/dev-login", methods=["GET", "POST"])
def dev_login():
    """Só existe com DEV_LOGIN=1: cria usuários falsos para testar o sorteio."""
    if not DEV_LOGIN:
        abort(404)
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:60] or "Teste"
        fake_id = request.form.get("id", "").strip() or str(random.randint(10**17, 10**18))
        upsert_user(fake_id, name.lower().replace(" ", ""), avatar_for(fake_id, None), name)
        session.clear()
        session["uid"] = fake_id
        return redirect(url_for("me"))
    return render_template("dev_login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


# --------------------------------------------------------------- perfil ---
@app.get("/me")
@login_required
def me():
    user = current_user()
    receiver, receiver_images = None, []
    row = db().execute("SELECT receiver_id FROM assignments WHERE giver_id = ?",
                       (user["discord_id"],)).fetchone()
    if row:
        receiver = db().execute("SELECT * FROM users WHERE discord_id = ?",
                                (row["receiver_id"],)).fetchone()
        receiver_images = user_images(row["receiver_id"])
    return render_template(
        "me.html",
        images=user_images(user["discord_id"]),
        deadline=deadline(),
        drawn_at=drawn_at(),
        signups_open=signups_open(),
        receiver=receiver,
        receiver_images=receiver_images,
        participant_count=len(participants()),
        max_images=MAX_IMAGES,
        max_image_mb=MAX_IMAGE_MB,
    )


@app.post("/me/save")
@login_required
def save_profile():
    user = current_user()
    name = request.form.get("display_name", "").strip()
    wishlist = request.form.get("wishlist", "").strip()
    if not name:
        flash("Coloque seu nome.", "error")
        return redirect(url_for("me"))
    if len(name) > 60 or len(wishlist) > 4000:
        flash("Texto grande demais (nome até 60, desejos até 4000 caracteres).", "error")
        return redirect(url_for("me"))

    participating = user["participating"]
    if request.form.get("join") == "1" and not participating:
        if not signups_open():
            flash("As inscrições estão fechadas.", "error")
            return redirect(url_for("me"))
        participating = 1
        flash("Você está participando! 🎁", "success")
    else:
        flash("Salvo!", "success")

    db().execute(
        "UPDATE users SET display_name = ?, wishlist = ?, participating = ? WHERE discord_id = ?",
        (name, wishlist, participating, user["discord_id"]),
    )
    db().commit()
    return redirect(url_for("me"))


@app.post("/me/leave")
@login_required
def leave():
    if drawn_at() is not None:
        flash("O sorteio já foi feito, não dá para sair agora. Fale com o admin.", "error")
    else:
        db().execute("UPDATE users SET participating = 0 WHERE discord_id = ?",
                     (current_user()["discord_id"],))
        db().commit()
        flash("Você saiu do amigo secreto.", "success")
    return redirect(url_for("me"))


def sniff_image(head):
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


@app.post("/me/images")
@login_required
def upload_images():
    uid = current_user()["discord_id"]
    files = [f for f in request.files.getlist("images") if f and f.filename]
    if not files:
        flash("Escolha pelo menos uma imagem.", "error")
        return redirect(url_for("me"))

    slots = MAX_IMAGES - len(user_images(uid))
    if len(files) > slots:
        flash(f"Você pode ter no máximo {MAX_IMAGES} imagens (restam {slots}).", "error")
        return redirect(url_for("me"))

    saved = 0
    for f in files:
        data = f.read(MAX_IMAGE_MB * 1024 * 1024 + 1)
        if len(data) > MAX_IMAGE_MB * 1024 * 1024:
            flash(f"“{f.filename}” passa de {MAX_IMAGE_MB} MB.", "error")
            continue
        ext = sniff_image(data[:16])
        if not ext:
            flash(f"“{f.filename}” não é PNG, JPG, GIF ou WEBP.", "error")
            continue
        filename = f"{uuid.uuid4().hex}.{ext}"
        try:
            storage_save(filename, data, ext)
        except requests.RequestException as exc:
            app.logger.warning("Falha ao enviar imagem: %s", exc)
            flash(f"Não consegui salvar “{f.filename}”. Tente de novo.", "error")
            continue
        db().execute("INSERT INTO images(user_id, filename, created_at) VALUES(?, ?, ?)",
                     (uid, filename, now().isoformat()))
        saved += 1
    db().commit()
    if saved:
        flash(f"{saved} imagem(ns) enviada(s).", "success")
    return redirect(url_for("me"))


@app.post("/me/images/<int:image_id>/delete")
@login_required
def delete_image(image_id):
    uid = current_user()["discord_id"]
    row = db().execute("SELECT * FROM images WHERE id = ? AND user_id = ?",
                       (image_id, uid)).fetchone()
    if row is None:
        abort(404)
    db().execute("DELETE FROM images WHERE id = ?", (image_id,))
    db().commit()
    storage_delete(row["filename"])
    flash("Imagem removida.", "success")
    return redirect(url_for("me"))


@app.get("/uploads/<filename>")
@login_required
def uploaded(filename):
    """Só o dono, quem tirou o dono no sorteio, ou um admin pode ver a imagem."""
    row = db().execute("SELECT user_id FROM images WHERE filename = ?", (filename,)).fetchone()
    if row is None:
        abort(404)
    viewer = current_user()
    owner = row["user_id"]
    allowed = viewer["discord_id"] == owner or is_admin(viewer) or db().execute(
        "SELECT 1 FROM assignments WHERE giver_id = ? AND receiver_id = ?",
        (viewer["discord_id"], owner),
    ).fetchone()
    if not allowed:
        abort(403)
    return storage_response(filename)


# ---------------------------------------------------------------- admin ---
@app.get("/admin")
@admin_required
def admin():
    users = db().execute(
        "SELECT u.*, (SELECT count(*) FROM images i WHERE i.user_id = u.discord_id) AS image_count "
        "FROM users u ORDER BY u.participating DESC, lower(u.display_name)"
    ).fetchall()
    dl = deadline()
    images_by_user = {}
    for img in db().execute("SELECT * FROM images ORDER BY id").fetchall():
        images_by_user.setdefault(img["user_id"], []).append(img)
    return render_template(
        "admin.html",
        users=users,
        images_by_user=images_by_user,
        participant_count=sum(u["participating"] for u in users),
        deadline=dl,
        deadline_input=dl.strftime("%Y-%m-%dT%H:%M") if dl else "",
        drawn_at=drawn_at(),
        signups_open=signups_open(),
        min_participants=MIN_PARTICIPANTS,
    )


@app.post("/admin/deadline")
@admin_required
def admin_deadline():
    raw = request.form.get("deadline", "").strip()
    if request.form.get("clear") == "1" or not raw:
        db().execute("DELETE FROM settings WHERE key = 'deadline'")
        flash("Prazo removido: inscrições abertas até o sorteio.", "success")
    else:
        try:
            parsed = datetime.strptime(raw, "%Y-%m-%dT%H:%M")
        except ValueError:
            flash("Data inválida.", "error")
            return redirect(url_for("admin"))
        set_setting("deadline", parsed.isoformat())
        flash(f"Prazo definido para {br_datetime(parsed.replace(tzinfo=TZ))}.", "success")
    db().commit()
    return redirect(url_for("admin"))


@app.post("/admin/participants/<discord_id>/toggle")
@admin_required
def admin_toggle(discord_id):
    if drawn_at() is not None:
        flash("Desfaça o sorteio antes de mudar os participantes.", "error")
        return redirect(url_for("admin"))
    db().execute("UPDATE users SET participating = 1 - participating WHERE discord_id = ?",
                 (discord_id,))
    db().commit()
    return redirect(url_for("admin"))


@app.post("/admin/draw")
@admin_required
def admin_draw():
    if drawn_at() is not None:
        flash("O sorteio já foi feito.", "error")
        return redirect(url_for("admin"))
    ids = [u["discord_id"] for u in participants()]
    if len(ids) < MIN_PARTICIPANTS:
        flash(f"Precisa de pelo menos {MIN_PARTICIPANTS} participantes.", "error")
        return redirect(url_for("admin"))

    # Embaralha e cada um tira o próximo da roda: ninguém tira a si mesmo
    # e forma um único ciclo (sem "panelinhas" de A↔B).
    random.SystemRandom().shuffle(ids)
    pairs = [(ids[i], ids[(i + 1) % len(ids)]) for i in range(len(ids))]

    conn = db()
    conn.execute("DELETE FROM assignments")
    conn.executemany("INSERT INTO assignments(giver_id, receiver_id) VALUES(?, ?)", pairs)
    set_setting("drawn_at", now().isoformat())
    conn.commit()
    flash(f"Sorteio feito com {len(ids)} participantes! 🎉 Cada um já pode ver quem tirou.",
          "success")
    return redirect(url_for("admin"))


@app.post("/admin/reset")
@admin_required
def admin_reset():
    conn = db()
    conn.execute("DELETE FROM assignments")
    conn.execute("DELETE FROM settings WHERE key = 'drawn_at'")
    conn.commit()
    flash("Sorteio desfeito. Você pode sortear de novo.", "success")
    return redirect(url_for("admin"))


@app.errorhandler(403)
@app.errorhandler(404)
@app.errorhandler(400)
@app.errorhandler(413)
@app.errorhandler(500)
def error_page(err):
    code = getattr(err, "code", 500)
    messages = {403: "Você não tem acesso a esta página.", 404: "Página não encontrada.",
                413: f"Arquivos grandes demais (até {MAX_IMAGE_MB} MB cada)."}
    desc = getattr(err, "description", "") if code in (400, 500) else ""
    return render_template("error.html", code=code,
                           message=messages.get(code) or desc or "Algo deu errado."), code


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    if os.environ.get("FLASK_DEBUG") == "1":
        app.run(host=host, port=port, debug=True)
    else:
        from waitress import serve
        print(f"Rodando em http://{host}:{port}")
        serve(app, host=host, port=port)
