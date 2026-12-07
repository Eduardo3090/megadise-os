"""
sertains_conexion.py
─────────────────────────────────────────────────────────────
Conecta este sitio con el admin central de SertainsLabs.

1. Cada vez que el cliente PUBLICA cambios desde el editor, guarda
   un registro con qué cambió (página, sección, campo, antes y después)
   y quién lo hizo. También registra cuando se crean o eliminan
   usuarios del panel.
2. Expone esos registros en GET /api/sertains/cambios, protegido con
   el token de la variable de entorno SERTAINS_API_TOKEN. Sin esa
   variable, la ruta responde 404 (como si no existiera).

Uso en app.py (2 líneas, después de content_store.init_db()):

    import sertains_conexion
    sertains_conexion.init(app)

No modifica ninguna otra parte del sitio: se "engancha" a las
funciones de content_store que ya existen.
"""
import hmac
import json
import os
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from flask import Blueprint, abort, has_request_context, jsonify, request

import content_store

TZ = ZoneInfo("America/Santiago")
MAX_REGISTROS = 3000
MAX_TEXTO = 300

bp = Blueprint("sertains_conexion", __name__)


# ── base de datos ─────────────────────────────────────────
def _crear_tabla():
    conn = content_store.get_conn()
    conn.execute('''
        CREATE TABLE IF NOT EXISTS historial_cambios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            uid TEXT NOT NULL UNIQUE,
            momento TEXT NOT NULL,
            usuario TEXT,
            accion TEXT NOT NULL,
            pagina TEXT,
            seccion TEXT,
            resumen TEXT NOT NULL,
            detalles TEXT NOT NULL DEFAULT '[]'
        )
    ''')
    conn.commit()
    conn.close()


def _guardar(registros):
    if not registros:
        return
    conn = content_store.get_conn()
    for r in registros:
        conn.execute(
            "INSERT INTO historial_cambios (uid, momento, usuario, accion, pagina, seccion, resumen, detalles) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, datetime.now(TZ).isoformat(timespec="seconds"), _usuario_actual(),
             r["accion"], r.get("pagina"), r.get("seccion"), r["resumen"],
             json.dumps(r.get("detalles", []), ensure_ascii=False)))
    conn.execute("DELETE FROM historial_cambios WHERE id NOT IN "
                 "(SELECT id FROM historial_cambios ORDER BY id DESC LIMIT ?)", (MAX_REGISTROS,))
    conn.commit()
    conn.close()


def _usuario_actual():
    if not has_request_context():
        return None
    try:
        import admin_auth
        admin = admin_auth.admin_actual()
        return admin["usuario"] if admin else None
    except Exception:
        return None


# ── cálculo de diferencias ────────────────────────────────
def _corto(valor):
    if valor is None:
        return None
    texto = valor if isinstance(valor, str) else json.dumps(valor, ensure_ascii=False)
    return texto if len(texto) <= MAX_TEXTO else texto[:MAX_TEXTO] + "…"


def _aplanar(obj, prefijo=""):
    """{'tarjetas': [{'titulo': 'A'}]} -> {'tarjetas #1 › titulo': 'A'}"""
    plano = {}
    if isinstance(obj, dict):
        for k, v in obj.items():
            nombre = str(k).replace("_", " ")
            plano.update(_aplanar(v, f"{prefijo} › {nombre}" if prefijo else nombre))
    elif isinstance(obj, list):
        if not obj:
            plano[prefijo] = "(vacío)"
        for i, v in enumerate(obj, 1):
            plano.update(_aplanar(v, f"{prefijo} #{i}"))
    else:
        plano[prefijo or "valor"] = obj
    return plano


def _diferencias(antes, despues):
    a, d = _aplanar(antes), _aplanar(despues)
    cambios = []
    for campo in list(a.keys()) + [k for k in d if k not in a]:
        if a.get(campo) != d.get(campo):
            cambios.append({"campo": campo, "antes": _corto(a.get(campo)), "despues": _corto(d.get(campo))})
    return cambios


def _nombre_pagina(clave):
    if clave == "global":
        return "Todas las páginas"
    info = content_store.PAGINAS_POR_CLAVE.get(clave)
    return info[1] if info else clave


def _registros_de_publicacion(pagina=None):
    """Mira el borrador ANTES de publicarlo y arma un registro por sección modificada."""
    conn = content_store.get_conn()
    consulta = "SELECT * FROM secciones"
    filas = (conn.execute(consulta + " WHERE pagina = ?", (pagina,)) if pagina
             else conn.execute(consulta)).fetchall()
    conn.close()

    registros = []
    for f in filas:
        nombre_seccion = content_store.NOMBRES_TIPO.get(f["tipo"], f["tipo"])
        nombre_pagina = _nombre_pagina(f["pagina"])
        partes, detalles = [], []

        if f["borrador_datos"] is not None:
            detalles = _diferencias(json.loads(f["datos"]), json.loads(f["borrador_datos"]))
            if detalles:
                partes.append(f"editó {len(detalles)} campo{'s' if len(detalles) != 1 else ''}")
        if f["borrador_visible"] is not None and f["borrador_visible"] != f["visible"]:
            partes.append("mostró la sección" if f["borrador_visible"] else "ocultó la sección")
        if f["borrador_orden"] is not None and f["borrador_orden"] != f["orden"]:
            partes.append(f"la movió de la posición {f['orden']} a la {f['borrador_orden']}")

        if partes:
            registros.append({
                "accion": "publicacion",
                "pagina": nombre_pagina,
                "seccion": nombre_seccion,
                "resumen": f"{nombre_pagina} › {nombre_seccion}: " + ", ".join(partes),
                "detalles": detalles,
            })
    return registros


# ── enganches a content_store ─────────────────────────────
def _enganchar():
    if getattr(content_store, "_sertains_enganchado", False):
        return
    content_store._sertains_enganchado = True

    publicar_original = content_store.publicar_borrador
    crear_usuario_original = content_store.crear_usuario
    eliminar_admin_original = content_store.eliminar_admin

    def publicar_borrador(pagina=None):
        try:
            registros = _registros_de_publicacion(pagina)
        except Exception as e:  # el historial nunca debe impedir publicar
            print(f"[sertains_conexion] No se pudo calcular el historial: {e}")
            registros = []
        resultado = publicar_original(pagina)
        try:
            _guardar(registros)
        except Exception as e:
            print(f"[sertains_conexion] No se pudo guardar el historial: {e}")
        return resultado

    def crear_usuario(usuario, password_hash, correo=None):
        creado = crear_usuario_original(usuario, password_hash, correo)
        if creado:
            _guardar([{"accion": "usuario", "pagina": "Panel", "seccion": "Usuarios",
                       "resumen": f"Creó el usuario del panel «{usuario}»"}])
        return creado

    def eliminar_admin(admin_id):
        fila = content_store.obtener_admin_por_id(admin_id)
        borrado = eliminar_admin_original(admin_id)
        if borrado and fila:
            _guardar([{"accion": "usuario", "pagina": "Panel", "seccion": "Usuarios",
                       "resumen": f"Eliminó el usuario del panel «{fila['usuario']}»"}])
        return borrado

    content_store.publicar_borrador = publicar_borrador
    content_store.crear_usuario = crear_usuario
    content_store.eliminar_admin = eliminar_admin


# ── API para el admin central ─────────────────────────────
@bp.route("/api/sertains/cambios")
def api_cambios():
    token_esperado = os.getenv("SERTAINS_API_TOKEN", "").strip()
    if not token_esperado:
        abort(404)
    enviado = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(enviado.encode(), token_esperado.encode()):
        return jsonify({"error": "no autorizado"}), 401

    limite = max(1, min(request.args.get("limite", 500, type=int), 1000))
    conn = content_store.get_conn()
    filas = conn.execute("SELECT * FROM historial_cambios ORDER BY id DESC LIMIT ?", (limite,)).fetchall()
    conn.close()
    cambios = [{
        "uid": f["uid"], "momento": f["momento"], "usuario": f["usuario"], "accion": f["accion"],
        "pagina": f["pagina"], "seccion": f["seccion"], "resumen": f["resumen"],
        "detalles": json.loads(f["detalles"] or "[]"),
    } for f in filas]
    resp = jsonify({"cambios": cambios})
    resp.headers["Cache-Control"] = "no-store"
    return resp


def init(app):
    _crear_tabla()
    _enganchar()
    app.register_blueprint(bp)
