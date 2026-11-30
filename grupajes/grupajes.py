"""Grupajes: contenedores tipo camión con ingresos, gastos y rentabilidad."""
from __future__ import annotations

from datetime import datetime, date

from flask import flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import or_

import db
from models import Grupaje, GrupajeIngreso, GrupajeGasto

ESTADOS = ("pendiente", "terminado", "liquidado")
ESTADOS_LABEL = {
    "pendiente": "Pendiente",
    "terminado": "Terminado",
    "liquidado": "Liquidado",
}
CONCEPTOS_GASTO = ("arrastre", "distribucion", "extra")
CONCEPTOS_LABEL = {
    "arrastre": "Arrastre",
    "distribucion": "Distribución",
    "extra": "Extra",
}
PROVEEDORES = (
    "XPO",
    "Transnatur",
    "TSB",
    "Fran Sanchez",
    "France Shipping",
    "Viangre",
    "Matute",
    "Paton y Prieto",
    "Noriega",
    "Carmar",
    "Servisuar",
    "Decoexsa",
)


def _usuario() -> str:
    if getattr(current_user, "is_authenticated", False):
        return (current_user.username or "").strip()
    return ""


def _parse_importe(val) -> float:
    """Acepta 1234.56 (input number), 1234,56 y 1.234,56 (formato ES)."""
    if val is None or val == "":
        return 0.0
    texto = str(val).strip().replace("€", "").replace(" ", "").replace("\u00a0", "")
    if not texto:
        return 0.0
    if "," in texto and "." in texto:
        # 1.234,56 → miles con punto, decimal con coma
        texto = texto.replace(".", "").replace(",", ".")
    elif "," in texto:
        # 1234,56
        texto = texto.replace(",", ".")
    # si solo hay punto: decimal (input type=number) → no tocar
    try:
        return float(texto)
    except ValueError:
        return 0.0


def _parece_importe_x100(valor: float) -> bool:
    """Detecta enteros tipo 36464 (← 364.64) o 4717200 (← 47172.00)."""
    if not valor:
        return False
    p = float(valor)
    if abs(p - round(p)) > 1e-9:
        return False
    n = abs(int(round(p)))
    ult = n % 100
    # Evitar tocar importes reales pequeños (150, 500, 1190…).
    # 364.64 → 36464; 154.28 → 15428; 47172.00 → 4717200
    if n >= 10000:
        return True
    if n >= 5000 and ult != 0:
        return True
    return False


def _reparar_importes_x100() -> int:
    """Corrige importes multiplicados x100 por el parseo antiguo (una sola vez)."""
    from sqlalchemy import text

    try:
        db.session.execute(text(
            "CREATE TABLE IF NOT EXISTS _meta_app (clave VARCHAR(80) PRIMARY KEY, valor VARCHAR(200))"
        ))
        fila = db.session.execute(
            text("SELECT valor FROM _meta_app WHERE clave = 'grupajes_fix_x100'")
        ).fetchone()
        if fila and str(fila[0]) == "1":
            return 0
    except Exception:
        db.session.rollback()
        return 0

    tocados = 0
    for g in db.session.query(GrupajeGasto).all():
        if _parece_importe_x100(g.precio):
            g.precio = round(float(g.precio) / 100.0, 2)
            tocados += 1
    for g in db.session.query(Grupaje).all():
        for campo in ("importe_grupaje", "importe_distribucion_xpo", "importe_arrastre"):
            p = getattr(g, campo)
            if _parece_importe_x100(p):
                setattr(g, campo, round(float(p) / 100.0, 2))
                tocados += 1
        for ing in g.ingresos or []:
            # Solo ingresos claramente hinchados (evitar tocar 1190 € reales)
            if _parece_importe_x100(ing.ingreso) and abs(float(ing.ingreso or 0)) >= 10000:
                ing.ingreso = round(float(ing.ingreso) / 100.0, 2)
                tocados += 1

    try:
        db.session.execute(
            text(
                "INSERT OR REPLACE INTO _meta_app (clave, valor) VALUES ('grupajes_fix_x100', '1')"
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        return 0
    return tocados


def _parse_fecha(val) -> date | None:
    texto = (val or "").strip()
    if not texto:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(texto, fmt).date()
        except ValueError:
            continue
    return None


def _siguiente_numero() -> str:
    anio = datetime.now().year
    prefijo = f"GRP-{anio}-"
    usados = []
    for fila in db.session.query(Grupaje.numero_interno).filter(
        Grupaje.numero_interno.like(prefijo + "%")
    ).all():
        cola = (fila[0] or "")[len(prefijo):]
        try:
            usados.append(int(cola))
        except ValueError:
            continue
    n = (max(usados) if usados else 0) + 1
    return f"{prefijo}{n:05d}"


def _totales(grupaje: Grupaje) -> dict:
    ingresos = list(grupaje.ingresos or [])
    gastos = list(grupaje.gastos or [])
    total_ingresos = round(sum(float(i.ingreso or 0) for i in ingresos), 2)
    gasto_lineas = round(sum(float(g.precio or 0) for g in gastos), 2)
    gasto_grupaje = float(grupaje.importe_grupaje or 0)
    # Compatibilidad: si no hay líneas nuevas, usar campos legacy.
    if not gastos:
        gasto_lineas = round(
            float(grupaje.importe_distribucion_xpo or 0)
            + float(grupaje.importe_arrastre or 0),
            2,
        )
    total_gastos = round(gasto_grupaje + gasto_lineas, 2)
    rentabilidad = round(total_ingresos - total_gastos, 2)
    total_palets = sum(int(round(float(getattr(i, "numero_palets", None) or 0))) for i in ingresos)
    detalle = []
    for linea in ingresos:
        ingreso = float(linea.ingreso or 0)
        palets = int(round(float(getattr(linea, "numero_palets", None) or 0)))
        # Reparto de gastos por palets; si no hay palets, cae a proporción de ingreso.
        if total_palets > 0:
            parte = total_gastos * (palets / total_palets)
        elif total_ingresos > 0:
            parte = total_gastos * (ingreso / total_ingresos)
        else:
            parte = 0.0
        parte = round(parte, 2)
        detalle.append({
            "id": linea.id,
            "cliente": linea.cliente or "",
            "exp_nereid": linea.exp_nereid or "",
            "referencia_cliente": linea.referencia_cliente or "",
            "numero_factura": getattr(linea, "numero_factura", None) or "",
            "numero_palets": palets,
            "ingreso": ingreso,
            "gasto_asignado": parte,
            "rentabilidad": round(ingreso - parte, 2),
        })
    return {
        "total_ingresos": total_ingresos,
        "total_gastos": total_gastos,
        "total_palets": total_palets,
        "gasto_grupaje": round(gasto_grupaje, 2),
        "gasto_lineas": gasto_lineas,
        "rentabilidad": rentabilidad,
        "margen_pct": round((rentabilidad / total_ingresos) * 100, 2) if total_ingresos else 0.0,
        "expediciones": detalle,
        "n_ingresos": len(ingresos),
        "n_gastos": len(gastos),
    }


def _aplicar_cabecera(grupaje: Grupaje, form) -> None:
    grupaje.importe_grupaje = _parse_importe(form.get("importe_grupaje"))
    grupaje.numero_grupaje_proveedor = (form.get("numero_grupaje_proveedor") or "").strip()[:100]
    grupaje.numero_factura_proveedor = (form.get("numero_factura_proveedor") or "").strip()[:100]
    estado = (form.get("estado") or "pendiente").strip().lower()
    grupaje.estado = estado if estado in ESTADOS else "pendiente"
    proveedor = (form.get("proveedor") or "").strip()
    grupaje.proveedor = proveedor if proveedor in PROVEEDORES else proveedor[:100]
    grupaje.fecha = _parse_fecha(form.get("fecha"))
    grupaje.destino = (form.get("destino") or "").strip()[:200]


def _sincronizar_ingresos(grupaje: Grupaje, form) -> None:
    clientes = form.getlist("ing_cliente")
    exps = form.getlist("ing_exp_nereid")
    refs = form.getlist("ing_referencia")
    facturas = form.getlist("ing_factura")
    palets = form.getlist("ing_palets")
    importes = form.getlist("ing_ingreso")
    n = max(len(clientes), len(exps), len(refs), len(facturas), len(palets), len(importes), 0)
    nuevas = []
    for i in range(n):
        cliente = (clientes[i] if i < len(clientes) else "").strip()[:200]
        exp = (exps[i] if i < len(exps) else "").strip()[:100]
        ref = (refs[i] if i < len(refs) else "").strip()[:200]
        factura = (facturas[i] if i < len(facturas) else "").strip()[:100]
        n_palets = int(round(_parse_importe(palets[i] if i < len(palets) else 0)))
        if n_palets < 0:
            n_palets = 0
        ingreso = _parse_importe(importes[i] if i < len(importes) else 0)
        if not cliente and not exp and not ref and not factura and not n_palets and not ingreso:
            continue
        nuevas.append(GrupajeIngreso(
            cliente=cliente,
            exp_nereid=exp,
            referencia_cliente=ref,
            numero_factura=factura,
            numero_palets=n_palets,
            ingreso=ingreso,
        ))
    grupaje.ingresos.clear()
    for linea in nuevas:
        grupaje.ingresos.append(linea)


def _sincronizar_gastos(grupaje: Grupaje, form) -> None:
    conceptos = form.getlist("gas_concepto")
    proveedores = form.getlist("gas_proveedor")
    precios = form.getlist("gas_precio")
    n = max(len(conceptos), len(proveedores), len(precios), 0)
    nuevas = []
    for i in range(n):
        concepto = (conceptos[i] if i < len(conceptos) else "").strip().lower()
        if concepto == "distribución":
            concepto = "distribucion"
        proveedor = (proveedores[i] if i < len(proveedores) else "").strip()
        precio = _parse_importe(precios[i] if i < len(precios) else 0)
        if not concepto and not proveedor and not precio:
            continue
        if concepto not in CONCEPTOS_GASTO:
            concepto = concepto[:40]
        if proveedor not in PROVEEDORES:
            proveedor = proveedor[:100]
        nuevas.append(GrupajeGasto(
            concepto=concepto,
            proveedor=proveedor,
            precio=precio,
        ))
    grupaje.gastos.clear()
    for linea in nuevas:
        grupaje.gastos.append(linea)


def register_grupajes_routes(app):
    try:
        _reparar_importes_x100()
    except Exception:
        try:
            db.session.rollback()
        except Exception:
            pass

    @app.route("/grupajes")
    @login_required
    def lista_grupajes():
        q = (request.args.get("q") or "").strip()
        estado = (request.args.get("estado") or "").strip().lower()
        vista = (request.args.get("vista") or "").strip().lower()
        if vista not in ("camiones", "lista"):
            vista = "camiones"
        consulta = db.session.query(Grupaje).filter(Grupaje.activo == True)
        if estado in ESTADOS:
            consulta = consulta.filter(Grupaje.estado == estado)
        if q:
            like = f"%{q.replace('%', '').replace('_', '')}%"
            ingreso_match = db.session.query(GrupajeIngreso.id).filter(
                GrupajeIngreso.grupaje_id == Grupaje.id,
                or_(
                    GrupajeIngreso.cliente.ilike(like),
                    GrupajeIngreso.exp_nereid.ilike(like),
                    GrupajeIngreso.referencia_cliente.ilike(like),
                    GrupajeIngreso.numero_factura.ilike(like),
                ),
            ).exists()
            consulta = consulta.filter(or_(
                Grupaje.numero_interno.ilike(like),
                Grupaje.numero_grupaje_proveedor.ilike(like),
                Grupaje.numero_factura_proveedor.ilike(like),
                Grupaje.proveedor.ilike(like),
                Grupaje.destino.ilike(like),
                ingreso_match,
            ))
        filas = consulta.order_by(Grupaje.id.desc()).all()
        tarjetas = []
        for g in filas:
            tarjetas.append({
                "grupaje": g,
                "totales": _totales(g),
            })
        return render_template(
            "grupajes_lista.html",
            tarjetas=tarjetas,
            busqueda=q,
            estado=estado,
            vista=vista,
            estados_label=ESTADOS_LABEL,
        )

    def _ctx_detalle(g: Grupaje, es_nuevo: bool = False):
        return dict(
            grupaje=g,
            totales=_totales(g),
            es_nuevo=es_nuevo,
            estados=ESTADOS,
            estados_label=ESTADOS_LABEL,
            conceptos=CONCEPTOS_GASTO,
            conceptos_label=CONCEPTOS_LABEL,
            proveedores=PROVEEDORES,
        )

    @app.route("/grupajes/nuevo", methods=["GET", "POST"])
    @login_required
    def nuevo_grupaje():
        # Borrador en memoria: no se graba hasta Guardar.
        g = Grupaje(
            numero_interno="(se asignará al guardar)",
            importe_grupaje=0.0,
            estado="pendiente",
            pagado=False,
            activo=True,
            fecha=date.today(),
            fecha_creacion=datetime.now(),
            usuario_creacion=_usuario(),
        )
        g.ingresos = []
        g.gastos = []
        return render_template("grupaje_detalle.html", **_ctx_detalle(g, es_nuevo=True))

    @app.route("/grupajes/guardar", methods=["POST"])
    @login_required
    def crear_grupaje():
        g = Grupaje(
            numero_interno=_siguiente_numero(),
            fecha_creacion=datetime.now(),
            usuario_creacion=_usuario(),
            activo=True,
            pagado=False,
            estado="pendiente",
        )
        _aplicar_cabecera(g, request.form)
        db.session.add(g)
        db.session.flush()
        _sincronizar_ingresos(g, request.form)
        _sincronizar_gastos(g, request.form)
        db.session.commit()
        flash(f"Camión {g.numero_interno} guardado.")
        return redirect(url_for("editar_grupaje", id=g.id))

    @app.route("/grupajes/<int:id>")
    @login_required
    def editar_grupaje(id):
        g = db.session.query(Grupaje).filter_by(id=id, activo=True).first()
        if g is None:
            flash("Ese grupaje no existe.")
            return redirect(url_for("lista_grupajes"))
        return render_template("grupaje_detalle.html", **_ctx_detalle(g))

    @app.route("/grupajes/<int:id>/guardar", methods=["POST"])
    @login_required
    def guardar_grupaje(id):
        g = db.session.query(Grupaje).filter_by(id=id, activo=True).first()
        if g is None:
            flash("Ese grupaje no existe.")
            return redirect(url_for("lista_grupajes"))
        _aplicar_cabecera(g, request.form)
        _sincronizar_ingresos(g, request.form)
        _sincronizar_gastos(g, request.form)
        db.session.commit()
        flash("Grupaje guardado.")
        return redirect(url_for("editar_grupaje", id=g.id))

    @app.route("/grupajes/<int:id>/borrar", methods=["POST"])
    @login_required
    def borrar_grupaje(id):
        g = db.session.query(Grupaje).filter_by(id=id, activo=True).first()
        if g is None:
            flash("Ese grupaje no existe.")
            return redirect(url_for("lista_grupajes"))
        g.activo = False
        db.session.commit()
        flash(f"Grupaje {g.numero_interno} eliminado.")
        return redirect(url_for("lista_grupajes"))

    @app.route("/api/grupajes/<int:id>/totales")
    @login_required
    def api_grupaje_totales(id):
        g = db.session.query(Grupaje).filter_by(id=id, activo=True).first()
        if g is None:
            return jsonify({"ok": False, "error": "No encontrado"}), 404
        return jsonify({"ok": True, "totales": _totales(g)})
