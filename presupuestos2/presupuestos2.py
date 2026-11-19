"""Tarificador de presupuestos: misma lógica que el HTML, guardada en el servidor."""
from __future__ import annotations

import json
import os
import re
import smtplib
from datetime import datetime
from email.message import EmailMessage

from flask import jsonify, render_template, request, send_file
from flask_login import current_user, login_required

import db
from models import ClientePresupuesto, Presupuesto2Documento

COLECCIONES = {"clientes", "presupuestos", "ajustes", "contadores"}
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_CLAVE_RE = re.compile(r"^[A-Z]{2,3}-\d{4}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
_DIR_JUSTIFICANTES = os.path.join(os.path.dirname(_ENV_PATH), "justificantes_presupuestos")
_TIPOS_JUSTIFICANTE = {
    ".pdf": ("application", "pdf"),
    ".jpg": ("image", "jpeg"),
    ".jpeg": ("image", "jpeg"),
    ".png": ("image", "png"),
    ".webp": ("image", "webp"),
}


def _usuario() -> str:
    if getattr(current_user, "is_authenticated", False):
        return (current_user.username or "").strip()
    return ""


def _norm_cif(valor: str) -> str:
    return re.sub(r"[\s.-]", "", (valor or "")).upper()


def _datos(fila: Presupuesto2Documento) -> dict:
    try:
        datos = json.loads(fila.datos or "{}")
    except json.JSONDecodeError:
        datos = {}
    if not isinstance(datos, dict):
        datos = {}
    datos["id"] = fila.doc_id
    return datos


def _guardar(coleccion: str, doc_id: str, datos: dict) -> None:
    limpio = {k: v for k, v in datos.items() if k != "id"}
    fila = (
        db.session.query(Presupuesto2Documento)
        .filter_by(coleccion=coleccion, doc_id=doc_id)
        .first()
    )
    texto = json.dumps(limpio, ensure_ascii=False)
    if fila is None:
        db.session.add(Presupuesto2Documento(coleccion=coleccion, doc_id=doc_id, datos=texto))
    else:
        fila.datos = texto


def _marca_importacion() -> bool:
    fila = (
        db.session.query(Presupuesto2Documento)
        .filter_by(coleccion="ajustes", doc_id="importacion_clientes")
        .first()
    )
    if fila is None:
        return False
    return bool(_datos(fila).get("hecha"))


def _importar_clientes_actuales() -> None:
    if _marca_importacion():
        return
    existentes = db.session.query(Presupuesto2Documento).filter_by(coleccion="clientes").all()
    cifs = {_norm_cif(_datos(fila).get("cif", "")) for fila in existentes}
    for cliente in db.session.query(ClientePresupuesto).order_by(ClientePresupuesto.id).all():
        cif = _norm_cif(cliente.cif)
        if cif and cif in cifs:
            continue
        doc_id = f"imp-{cliente.id}"
        if any(fila.doc_id == doc_id for fila in existentes):
            continue
        _guardar("clientes", doc_id, {
            "nombre": cliente.nombre or "",
            "cif": cliente.cif or "",
            "dir": cliente.direccion or "",
            "cp": "",
            "pob": cliente.poblacion or "",
            "prov": "",
            "pais": "ES",
            "tel": cliente.telefono or "",
            "email": cliente.email or "",
            "importado": True,
        })
        if cif:
            cifs.add(cif)
    _guardar("ajustes", "importacion_clientes", {"hecha": True})
    db.session.commit()


def _leer_env() -> dict:
    valores = {}
    if os.path.isfile(_ENV_PATH):
        with open(_ENV_PATH, encoding="utf-8") as archivo:
            for linea in archivo:
                linea = linea.strip()
                if not linea or linea.startswith("#") or "=" not in linea:
                    continue
                clave, valor = linea.split("=", 1)
                valores[clave.strip()] = valor.strip().strip('"').strip("'")
    return valores


def _cfg(valores: dict, clave: str, defecto: str = "") -> str:
    if valores.get(clave):
        return valores[clave]
    return os.environ.get(clave, defecto)


def _es_navalmoral(codigo: str, serie: str) -> bool:
    serie = (serie or "").strip().upper()
    codigo = (codigo or "").strip().upper()
    return serie == "NAV" or codigo.startswith("NAV")


def _contacto_presupuesto(codigo: str, serie: str) -> str:
    if _es_navalmoral(codigo, serie):
        return "presupuestosnavalmoral@alditraex.es"
    return "presupuestos@alditraex.es"


def _cuenta_envio(valores: dict, navalmoral: bool) -> tuple[str, str, str, str, str, str] | str:
    """Devuelve host, puerto, usuario, contraseña, remitente y tls, o un texto de error."""
    if navalmoral:
        host = _cfg(valores, "SMTP_NAV_HOST") or _cfg(valores, "SMTP_HOST")
        puerto = _cfg(valores, "SMTP_NAV_PORT") or _cfg(valores, "SMTP_PORT", "587")
        usuario = _cfg(valores, "SMTP_NAV_USER")
        password = _cfg(valores, "SMTP_NAV_PASSWORD")
        remitente = _cfg(valores, "SMTP_NAV_FROM") or usuario
        tls = _cfg(valores, "SMTP_NAV_USE_TLS") or _cfg(valores, "SMTP_USE_TLS", "1")
        if not usuario or not password or not remitente:
            return (
                "La cuenta de Navalmoral no está configurada. "
                "Rellena SMTP_NAV_USER, SMTP_NAV_PASSWORD y SMTP_NAV_FROM en el archivo .env y reinicia."
            )
    else:
        host = _cfg(valores, "SMTP_HOST")
        puerto = _cfg(valores, "SMTP_PORT", "587")
        usuario = _cfg(valores, "SMTP_USER")
        password = _cfg(valores, "SMTP_PASSWORD")
        remitente = _cfg(valores, "SMTP_FROM") or usuario
        tls = _cfg(valores, "SMTP_USE_TLS", "1")
    if not host or not usuario or not password or not remitente:
        return "La cuenta de envío no está configurada. Rellena el archivo .env y reinicia la aplicación."
    return host, puerto, usuario, password, remitente, tls


def _email_de_quien_envia() -> str:
    if not getattr(current_user, "is_authenticated", False):
        return ""
    email = (getattr(current_user, "email", None) or "").strip().lower()
    if _EMAIL_RE.fullmatch(email):
        return email
    return ""


def _entregar_correo(mensaje: EmailMessage, navalmoral: bool) -> str | None:
    cuenta = _cuenta_envio(_leer_env(), navalmoral)
    if isinstance(cuenta, str):
        return cuenta
    host, puerto_txt, usuario, password, remitente, tls_txt = cuenta
    try:
        puerto = int(puerto_txt or "587")
    except ValueError:
        return "El puerto SMTP no es un número."
    tls = (tls_txt or "").lower() not in ("0", "false", "no")
    mensaje["From"] = remitente
    try:
        with smtplib.SMTP(host, puerto, timeout=30) as smtp:
            if tls:
                smtp.starttls()
            smtp.login(usuario, password)
            smtp.send_message(mensaje)
    except Exception:
        return "No se pudo enviar el email. Revisa los datos de la cuenta en el archivo .env."
    return None


def _enviar_pdf(destino: str, codigo: str, pdf: bytes, nombre: str, serie: str = "", copia: str = "") -> str | None:
    navalmoral = _es_navalmoral(codigo, serie)
    mensaje = EmailMessage()
    mensaje["Subject"] = f"Presupuesto {codigo}" if codigo else "Presupuesto Alditraex"
    mensaje["To"] = destino
    if copia and copia != destino:
        mensaje["Cc"] = copia
    contacto = _contacto_presupuesto(codigo, serie)
    mensaje.set_content(
        "Gracias por contar con Alditraex para su consulta.\n"
        "\n"
        "Le adjuntamos el presupuesto que nos ha solicitado, con el detalle del servicio\n"
        "y el precio. Lo hemos preparado a partir de la información que nos ha facilitado,\n"
        "buscando la opción que mejor se ajusta a sus necesidades.\n"
        "\n"
        "Si desea comentar algún punto, ajustar el servicio o resolver cualquier duda,\n"
        "estaremos encantados de atenderle. Para confirmar el presupuesto, basta con adjuntar\n"
        "justificante de transferencia y enviarnos datos completos de donde recoger y entregar.\n"
        "\n"
        "Quedamos a su disposición y confiamos en poder trabajar pronto con usted.\n"
        "\n"
        "Reciba un cordial saludo,\n"
        "\n"
        "\n"
        "PRESUPUESTO ALDITRAEX\n"
        f"{contacto}"
    )
    mensaje.add_attachment(pdf, maintype="application", subtype="pdf", filename=nombre or "presupuesto.pdf")
    return _entregar_correo(mensaje, navalmoral)


def _carpeta_justificantes() -> str | None:
    try:
        os.makedirs(_DIR_JUSTIFICANTES, exist_ok=True)
    except OSError:
        return None
    if not os.access(_DIR_JUSTIFICANTES, os.W_OK):
        return None
    return _DIR_JUSTIFICANTES


def _nombre_justificante_valido(doc_id: str, nombre: str) -> bool:
    if not nombre or os.path.basename(nombre) != nombre:
        return False
    return re.fullmatch(re.escape(doc_id) + r"\.(pdf|jpe?g|png|webp)", nombre, re.I) is not None


def _borrar_justificantes(doc_id: str) -> None:
    if not os.path.isdir(_DIR_JUSTIFICANTES):
        return
    for extension in _TIPOS_JUSTIFICANTE:
        ruta = os.path.join(_DIR_JUSTIFICANTES, doc_id + extension)
        if os.path.isfile(ruta):
            try:
                os.remove(ruta)
            except OSError:
                pass


def register_presupuestos2_routes(app):
    @app.route("/presupuestos2")
    @login_required
    def presupuestos2():
        _importar_clientes_actuales()
        return render_template("presupuestos2.html", usuario=_usuario())

    @app.route("/api/presupuestos2/<coleccion>")
    @login_required
    def presupuestos2_lista(coleccion):
        if coleccion not in COLECCIONES:
            return jsonify({"ok": False, "error": "Colección no válida"}), 404
        if coleccion == "clientes":
            _importar_clientes_actuales()
        filas = (
            db.session.query(Presupuesto2Documento)
            .filter_by(coleccion=coleccion)
            .all()
        )
        return jsonify([_datos(fila) for fila in filas])

    @app.route("/api/presupuestos2/<coleccion>/<doc_id>", methods=["PUT"])
    @login_required
    def presupuestos2_guardar(coleccion, doc_id):
        if coleccion not in COLECCIONES or not _ID_RE.fullmatch(doc_id):
            return jsonify({"ok": False, "error": "Identificador no válido"}), 400
        datos = request.get_json(silent=True)
        if not isinstance(datos, dict):
            return jsonify({"ok": False, "error": "Datos no válidos"}), 400
        _guardar(coleccion, doc_id, datos)
        db.session.commit()
        return jsonify({"ok": True})

    @app.route("/api/presupuestos2/<coleccion>/<doc_id>", methods=["DELETE"])
    @login_required
    def presupuestos2_borrar(coleccion, doc_id):
        if coleccion not in COLECCIONES or not _ID_RE.fullmatch(doc_id):
            return jsonify({"ok": False, "error": "Identificador no válido"}), 400
        fila = (
            db.session.query(Presupuesto2Documento)
            .filter_by(coleccion=coleccion, doc_id=doc_id)
            .first()
        )
        if fila is not None:
            db.session.delete(fila)
            db.session.commit()
            if coleccion == "presupuestos":
                _borrar_justificantes(doc_id)
        return jsonify({"ok": True})

    @app.route("/api/presupuestos2/siguiente-numero", methods=["POST"])
    @login_required
    def presupuestos2_siguiente_numero():
        datos = request.get_json(silent=True) or {}
        clave = datos.get("key") or ""
        if not _CLAVE_RE.fullmatch(clave):
            return jsonify({"ok": False, "error": "Clave no válida"}), 400
        usados = []
        for valor in datos.get("usados") or []:
            try:
                usados.append(int(valor))
            except (TypeError, ValueError):
                continue
        fila = (
            db.session.query(Presupuesto2Documento)
            .filter_by(coleccion="contadores", doc_id=clave)
            .first()
        )
        actual = 0
        if fila is not None:
            try:
                actual = int(_datos(fila).get("ultimo") or 0)
            except (TypeError, ValueError):
                actual = 0
        numero = max([actual, *usados, 0]) + 1
        _guardar("contadores", clave, {"ultimo": numero})
        db.session.commit()
        return jsonify({"ok": True, "numero": numero})

    @app.route("/api/presupuestos2/justificante/<doc_id>", methods=["GET"])
    @login_required
    def presupuestos2_ver_justificante(doc_id):
        if not _ID_RE.fullmatch(doc_id):
            return "Identificador no válido", 400
        fila = (
            db.session.query(Presupuesto2Documento)
            .filter_by(coleccion="presupuestos", doc_id=doc_id)
            .first()
        )
        if fila is None:
            return "Presupuesto no encontrado", 404
        nombre = ((_datos(fila).get("justificante") or {}).get("archivo") or "")
        if not _nombre_justificante_valido(doc_id, nombre):
            return "Este presupuesto no tiene justificante", 404
        ruta = os.path.join(_DIR_JUSTIFICANTES, nombre)
        if not os.path.isfile(ruta):
            return "El justificante no está en el servidor", 404
        extension = os.path.splitext(nombre)[1].lower()
        tipo = _TIPOS_JUSTIFICANTE.get(extension, ("application", "octet-stream"))
        return send_file(ruta, mimetype=f"{tipo[0]}/{tipo[1]}", download_name=nombre, as_attachment=False)

    @app.route("/api/presupuestos2/justificante/<doc_id>", methods=["POST"])
    @login_required
    def presupuestos2_subir_justificante(doc_id):
        if not _ID_RE.fullmatch(doc_id):
            return jsonify({"ok": False, "error": "Identificador no válido"}), 400
        fila = (
            db.session.query(Presupuesto2Documento)
            .filter_by(coleccion="presupuestos", doc_id=doc_id)
            .first()
        )
        if fila is None:
            return jsonify({"ok": False, "error": "Presupuesto no encontrado"}), 404
        archivo = request.files.get("archivo")
        if archivo is None or not archivo.filename:
            return jsonify({"ok": False, "error": "No llega el justificante."}), 400
        extension = os.path.splitext(archivo.filename)[1].lower()
        if extension not in _TIPOS_JUSTIFICANTE:
            return jsonify({"ok": False, "error": "El justificante tiene que ser un PDF o una imagen."}), 400
        contenido = archivo.read(15 * 1024 * 1024 + 1)
        if not contenido:
            return jsonify({"ok": False, "error": "El archivo está vacío."}), 400
        if len(contenido) > 15 * 1024 * 1024:
            return jsonify({"ok": False, "error": "El justificante supera los 15 MB."}), 400
        carpeta = _carpeta_justificantes()
        if carpeta is None:
            return jsonify({"ok": False, "error": "No se puede guardar el justificante en el servidor."}), 500
        _borrar_justificantes(doc_id)
        guardado = doc_id + extension
        ruta = os.path.join(carpeta, guardado)
        try:
            with open(ruta, "wb") as salida:
                salida.write(contenido)
        except OSError:
            return jsonify({"ok": False, "error": "No se pudo guardar el justificante."}), 500
        datos = _datos(fila)
        original = os.path.basename(archivo.filename).replace('"', "")[:120] or guardado
        justificante = {
            "archivo": guardado,
            "nombre": original,
            "subidoEn": datetime.now().isoformat(timespec="seconds"),
            "subidoPor": _usuario(),
        }
        datos["justificante"] = justificante
        _guardar("presupuestos", doc_id, datos)
        db.session.commit()
        return jsonify({"ok": True, "justificante": justificante})

    @app.route("/api/presupuestos2/enviar", methods=["POST"])
    @login_required
    def presupuestos2_enviar():
        destino = (request.form.get("email") or "").strip().lower()
        if not _EMAIL_RE.fullmatch(destino):
            return jsonify({"ok": False, "error": "El email de envío no es válido."}), 400
        archivo = request.files.get("archivo")
        if archivo is None or not archivo.filename:
            return jsonify({"ok": False, "error": "No llega el PDF."}), 400
        pdf = archivo.read(15 * 1024 * 1024 + 1)
        if not pdf:
            return jsonify({"ok": False, "error": "El PDF está vacío."}), 400
        if len(pdf) > 15 * 1024 * 1024:
            return jsonify({"ok": False, "error": "El PDF supera los 15 MB."}), 400
        codigo = (request.form.get("codigo") or "").strip()[:40]
        serie = (request.form.get("serie") or "").strip()[:12]
        nombre = os.path.basename(archivo.filename).replace('"', "")[:120] or "presupuesto.pdf"
        copia = _email_de_quien_envia()
        error = _enviar_pdf(destino, codigo, pdf, nombre, serie, copia)
        if error:
            return jsonify({"ok": False, "error": error})
        if not copia:
            return jsonify({
                "ok": True,
                "aviso": "Presupuesto enviado. Este usuario no tiene email en el manager, así que no se le ha mandado copia.",
            })
        return jsonify({"ok": True, "copia": copia})
