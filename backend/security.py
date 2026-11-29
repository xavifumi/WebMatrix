"""Usuarios, roles, sesiones, límite de intentos, auditoría y tokens de preview."""
import base64, hashlib, hmac, re, secrets, time
from datetime import datetime, timezone

ROLES = ("viewer", "operator", "admin")
SESSION_SECONDS = 7 * 86400
USER_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
db = None
secret = b""
_fails = {}       # clave -> [instantes de intentos fallidos]


def init(conn, key):
    global db, secret
    db, secret = conn, key.encode()
    db.executescript("""
create table if not exists users(id integer primary key autoincrement, username text unique collate nocase, pw text,
  role text, disabled integer default 0, created text);
create table if not exists sessions(token text primary key, user_id integer, created real, expires real);
create table if not exists audit(ts text, user text, action text);
""")
    db.execute("delete from sessions where expires < ?", (time.time(),)); db.commit()


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    return "scrypt$%s$%s" % (salt.hex(), hashlib.scrypt(pw.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32).hex())


def verify_pw(pw, stored):
    try:
        _, salt, h = stored.split("$")
        return hmac.compare_digest(hash_pw(pw, bytes.fromhex(salt)).split("$")[2], h)
    except Exception:
        return False


_DUMMY = None


def count_users():
    return db.execute("select count(*) from users").fetchone()[0]


def check_new(username, pw, role):
    if not USER_RE.match(username or ""):
        raise ValueError("Usuario no válido: 3-32 caracteres (letras, números, . _ -)")
    if len(pw or "") < 8:
        raise ValueError("La contraseña debe tener al menos 8 caracteres")
    if role not in ROLES:
        raise ValueError("Rol no válido")


def create_user(username, pw, role):
    global _DUMMY
    check_new(username, pw, role)
    if db.execute("select 1 from users where username=?", (username,)).fetchone():
        raise ValueError("Ya existe un usuario con ese nombre")
    cur = db.execute("insert into users(username, pw, role, created) values(?,?,?,?)",
                     (username, hash_pw(pw), role, datetime.now(timezone.utc).isoformat(timespec="seconds")))
    db.commit()
    return cur.lastrowid


def public(row):
    return {"id": row[0], "username": row[1], "role": row[2], "disabled": bool(row[3])}


def authenticate(username, pw):
    global _DUMMY
    row = db.execute("select id, username, role, disabled, pw from users where username=?", (username,)).fetchone()
    if not row:
        _DUMMY = _DUMMY or hash_pw("x")
        verify_pw(pw, _DUMMY)               # mismo coste: no revela si el usuario existe
        return None
    if not verify_pw(pw, row[4]) or row[3]:
        return None
    return public(row)


def new_session(uid):
    tok = secrets.token_urlsafe(32); now = time.time()
    db.execute("insert into sessions values(?,?,?,?)", (hashlib.sha256(tok.encode()).hexdigest(), uid, now, now + SESSION_SECONDS)); db.commit()
    return tok


def user_from_token(tok):
    if not tok:
        return None
    h, now = hashlib.sha256(tok.encode()).hexdigest(), time.time()
    row = db.execute("select u.id, u.username, u.role, u.disabled, s.created from sessions s join users u on u.id=s.user_id "
                     "where s.token=? and s.expires>?", (h, now)).fetchone()
    if not row or row[3]:
        return None
    if now - row[4] > 86400:               # sesión deslizante: se renueva si lleva más de un día
        db.execute("update sessions set created=?, expires=? where token=?", (now, now + SESSION_SECONDS, h)); db.commit()
    return public(row)


def end_session(tok):
    db.execute("delete from sessions where token=?", (hashlib.sha256(tok.encode()).hexdigest(),)); db.commit()


def list_users():
    return [{**public(r), "created": r[4]} for r in db.execute("select id, username, role, disabled, created from users order by username")]


def _admins_left(excluding=None):
    q = "select count(*) from users where role='admin' and disabled=0" + (" and id<>?" if excluding else "")
    return db.execute(q, (excluding,) if excluding else ()).fetchone()[0]


def update_user(uid, role=None, disabled=None, password=None):
    row = db.execute("select id, username, role, disabled from users where id=?", (uid,)).fetchone()
    if not row:
        raise LookupError("Usuario no encontrado")
    new_role = row[2] if role is None else role
    new_dis = row[3] if disabled is None else int(bool(disabled))
    if new_role not in ROLES:
        raise ValueError("Rol no válido")
    if row[2] == "admin" and not row[3] and (new_role != "admin" or new_dis) and _admins_left(uid) == 0:
        raise ValueError("Debe quedar al menos un administrador activo")
    if password is not None:
        if len(password) < 8:
            raise ValueError("La contraseña debe tener al menos 8 caracteres")
        db.execute("update users set pw=? where id=?", (hash_pw(password), uid))
        db.execute("delete from sessions where user_id=?", (uid,))
    if new_dis:
        db.execute("delete from sessions where user_id=?", (uid,))
    db.execute("update users set role=?, disabled=? where id=?", (new_role, new_dis, uid)); db.commit()
    return row[1]


def delete_user(uid):
    row = db.execute("select username, role, disabled from users where id=?", (uid,)).fetchone()
    if not row:
        raise LookupError("Usuario no encontrado")
    if row[1] == "admin" and not row[2] and _admins_left(uid) == 0:
        raise ValueError("Debe quedar al menos un administrador activo")
    db.execute("delete from sessions where user_id=?", (uid,)); db.execute("delete from users where id=?", (uid,)); db.commit()
    return row[0]


def change_own_password(uid, current, new, keep_token):
    row = db.execute("select pw from users where id=?", (uid,)).fetchone()
    if not row or not verify_pw(current, row[0]):
        raise ValueError("La contraseña actual no es correcta")
    if len(new) < 8:
        raise ValueError("La contraseña nueva debe tener al menos 8 caracteres")
    db.execute("update users set pw=? where id=?", (hash_pw(new), uid))
    db.execute("delete from sessions where user_id=? and token<>?", (uid, hashlib.sha256(keep_token.encode()).hexdigest())); db.commit()


# ---- límite de intentos de acceso: 5 fallos en 5 min bloquean esa combinación IP+usuario ----
def rate_limited(key):
    now = time.time(); _fails[key] = [t for t in _fails.get(key, []) if now - t < 300]
    return len(_fails[key]) >= 5


def record_fail(key):
    _fails.setdefault(key, []).append(time.time())


def clear_fails(key):
    _fails.pop(key, None)


# ---- auditoría ----
def audit(user, action):
    db.execute("insert into audit values(?,?,?)", (datetime.now(timezone.utc).isoformat(timespec="seconds"), user, action[:200])); db.commit()


def list_audit(n=80):
    return [{"ts": a, "user": b, "action": c} for a, b, c in db.execute("select ts, user, action from audit order by rowid desc limit ?", (n,))]


# ---- tokens de preview (WebRTC), de vida corta y ligados a una ruta ----
def preview_token(path, ttl=120):
    body = base64.urlsafe_b64encode(f"{path}|{int(time.time()) + ttl}".encode()).decode().rstrip("=")
    return body + "." + hmac.new(secret, body.encode(), hashlib.sha256).hexdigest()[:32]


def check_preview_token(tok, path):
    try:
        body, sig = tok.split(".")
        if not hmac.compare_digest(sig, hmac.new(secret, body.encode(), hashlib.sha256).hexdigest()[:32]):
            return False
        p, exp = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode().rsplit("|", 1)
        return p == path and int(exp) > time.time()
    except Exception:
        return False


def user_from_request(request):
    return user_from_token(request.cookies.get("vn_session"))
