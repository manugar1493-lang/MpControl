"""
finanzas.py — MPControl v3.0
Módulo Financiero Unificado · Doble Entrada Contable
Centraliza: Pagos, Contabilidad, Bancos, Reportes DGII

Principio rector:
  Cada evento económico genera atómicamente:
    1. fin_transaction   — registro del hecho
    2. fin_ledger_entry  — asiento contable numerado
    3. fin_ledger_lines  — líneas débito/crédito balanceadas
    4. Actualización de saldos en fin_accounts
  Si cualquier paso falla → rollback completo.
"""

from datetime import date, datetime
from typing import List, Optional
from fastapi import HTTPException
from pydantic import BaseModel, validator
from sqlalchemy import func
from sqlalchemy.orm import Session

from models import (
    FinAccount, FinTransaction, FinLedgerEntry, FinLedgerLine,
    CuentaBancaria, MovimientoBanco,
    Factura, Pago, OrdenCompra, Transaccion,
    gen_uuid,
)


# ══════════════════════════════════════════════════════════════════════════════
# PLAN DE CUENTAS BASE — PUC simplificado República Dominicana
# ══════════════════════════════════════════════════════════════════════════════

CUENTAS_DEFAULT = [
    # (codigo,  nombre,                  tipo,        categoria)
    ("1.1.01", "Caja General",           "ACTIVO",    "CAJA"),
    ("1.1.02", "Caja Chica",             "ACTIVO",    "CAJA_CHICA"),
    ("1.2.01", "Bancos",                 "ACTIVO",    "BANCO"),
    ("1.3.01", "Cuentas por Cobrar",     "ACTIVO",    "CUENTAS_COBRAR"),
    ("1.4.01", "ITBIS por Cobrar",       "ACTIVO",    "ITBIS_ACTIVO"),
    ("1.5.01", "Inventario",             "ACTIVO",    "INVENTARIO"),
    ("1.6.01", "Otros Activos",          "ACTIVO",    "OTROS_ACTIVOS"),
    ("2.1.01", "Cuentas por Pagar",      "PASIVO",    "CUENTAS_PAGAR"),
    ("2.2.01", "ITBIS por Pagar",        "PASIVO",    "ITBIS_PASIVO"),
    ("2.3.01", "Nómina por Pagar",       "PASIVO",    "NOMINA_PAGAR"),
    ("2.4.01", "Otros Pasivos",          "PASIVO",    "OTROS_PASIVOS"),
    ("3.1.01", "Capital Social",         "PATRIMONIO","CAPITAL"),
    ("3.2.01", "Utilidades Retenidas",   "PATRIMONIO","UTILIDADES"),
    ("4.1.01", "Ingresos por Ventas",    "INGRESO",   "VENTAS"),
    ("4.2.01", "Otros Ingresos",         "INGRESO",   "OTROS_INGRESOS"),
    ("5.1.01", "Costo de Ventas",        "EGRESO",    "COSTO_VENTAS"),
    ("5.2.01", "Gastos Operativos",      "EGRESO",    "GASTOS_OPERATIVOS"),
    ("5.3.01", "Gastos de Nómina",       "EGRESO",    "GASTOS_NOMINA"),
    ("5.4.01", "Otros Gastos",           "EGRESO",    "OTROS_GASTOS"),
]


# ══════════════════════════════════════════════════════════════════════════════
# SCHEMAS PYDANTIC
# ══════════════════════════════════════════════════════════════════════════════

class FinAccountSchema(BaseModel):
    codigo:    str
    nombre:    str
    tipo:      str                    # ACTIVO|PASIVO|PATRIMONIO|INGRESO|EGRESO
    categoria: str
    banco_id:  Optional[str] = None
    notas:     Optional[str] = None

    @validator("tipo")
    def validar_tipo(cls, v):
        validos = {"ACTIVO", "PASIVO", "PATRIMONIO", "INGRESO", "EGRESO"}
        if v.upper() not in validos:
            raise ValueError(f"tipo debe ser uno de {validos}")
        return v.upper()


class AsientoManualSchema(BaseModel):
    descripcion: str
    fecha:       Optional[str] = None
    notas:       Optional[str] = None
    lineas: List[dict]   # [{"cuenta_id": "...", "tipo": "DEBITO"|"CREDITO", "monto": X}]


class FinTransactionFilter(BaseModel):
    desde:          Optional[str] = None
    hasta:          Optional[str] = None
    tipo:           Optional[str] = None
    referencia_tipo:Optional[str] = None


# ══════════════════════════════════════════════════════════════════════════════
# SEED — Plan de cuentas inicial por empresa
# ══════════════════════════════════════════════════════════════════════════════

def seed_cuentas(empresa_id: str, db: Session) -> int:
    """
    Crea el plan de cuentas base para una empresa nueva.
    Es idempotente: ignora cuentas que ya existen.
    Retorna el número de cuentas creadas.
    """
    creadas = 0
    for codigo, nombre, tipo, categoria in CUENTAS_DEFAULT:
        existe = db.query(FinAccount).filter_by(
            empresa_id=empresa_id, codigo=codigo
        ).first()
        if not existe:
            db.add(FinAccount(
                id=gen_uuid(),
                empresa_id=empresa_id,
                codigo=codigo,
                nombre=nombre,
                tipo=tipo,
                categoria=categoria,
                saldo=0.0,
                activa=True,
            ))
            creadas += 1
    if creadas:
        db.commit()
    return creadas


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS INTERNOS
# ══════════════════════════════════════════════════════════════════════════════

def _get_account_by_categoria(empresa_id: str, categoria: str,
                               db: Session) -> FinAccount:
    """Busca una cuenta por su categoría funcional. Lanza 500 si no existe."""
    acc = db.query(FinAccount).filter_by(
        empresa_id=empresa_id,
        categoria=categoria,
        activa=True,
    ).first()
    if not acc:
        raise HTTPException(
            status_code=500,
            detail=f"Cuenta contable '{categoria}' no configurada. "
                   f"Ejecuta GET /api/finanzas/seed para inicializar el plan de cuentas."
        )
    return acc


def _get_account_by_id(account_id: str, empresa_id: str,
                        db: Session) -> FinAccount:
    acc = db.query(FinAccount).filter_by(
        id=account_id, empresa_id=empresa_id, activa=True
    ).first()
    if not acc:
        raise HTTPException(404, f"Cuenta {account_id} no encontrada")
    return acc


def _next_numero_asiento(empresa_id: str, db: Session) -> str:
    """Genera número secuencial de asiento: AST-00001"""
    count = db.query(func.count(FinLedgerEntry.id)).filter_by(
        empresa_id=empresa_id
    ).scalar() or 0
    return f"AST-{count + 1:05d}"


def _aplicar_saldo(account: FinAccount, tipo: str, monto: float):
    """
    Aplica el movimiento al saldo de la cuenta según norma contable:
      ACTIVO  y EGRESO    → aumentan con DÉBITO,  disminuyen con CRÉDITO
      PASIVO, PATRIMONIO
      e INGRESO           → aumentan con CRÉDITO, disminuyen con DÉBITO
    """
    aumenta_debito = account.tipo in ("ACTIVO", "EGRESO")
    if (tipo == "DEBITO" and aumenta_debito) or \
       (tipo == "CREDITO" and not aumenta_debito):
        account.saldo = round(account.saldo + monto, 2)
    else:
        account.saldo = round(account.saldo - monto, 2)


# ══════════════════════════════════════════════════════════════════════════════
# MOTOR CENTRAL: registrar_asiento()
# ══════════════════════════════════════════════════════════════════════════════

def registrar_asiento(
    empresa_id:      str,
    descripcion:     str,
    fecha:           date,
    lineas:          List[dict],
    referencia_tipo: str,
    referencia_id:   str,
    tipo_tx:         str,
    db:              Session,
    notas:           str = None,
    usuario_id:      str = None,
    flush_only:      bool = False,
) -> dict:
    """
    Crea atómicamente:
      1. FinTransaction
      2. FinLedgerEntry  (número secuencial AST-XXXXX)
      3. FinLedgerLines  (una por cada elemento de `lineas`)
      4. Actualiza saldo en FinAccount

    `lineas` acepta dos formatos:
      {"cuenta_cat": "CAJA",      "tipo": "DEBITO",  "monto": 1000, "desc": "..."}
      {"cuenta_id":  "<uuid>",    "tipo": "CREDITO", "monto": 1000, "desc": "..."}

    Valida que suma_débitos == suma_créditos antes de guardar.
    Si flush_only=True hace flush pero no commit (para transacciones externas).
    """
    if not lineas:
        raise HTTPException(500, "El asiento debe tener al menos una línea")

    # ── Verificar balance antes de tocar la BD ────────────────────────────────
    debitos  = round(sum(l["monto"] for l in lineas if l["tipo"].upper() == "DEBITO"), 2)
    creditos = round(sum(l["monto"] for l in lineas if l["tipo"].upper() == "CREDITO"), 2)
    if debitos != creditos:
        raise HTTPException(
            500,
            f"Asiento desbalanceado: débitos={debitos} ≠ créditos={creditos}"
        )

    # ── 1. Transacción financiera ─────────────────────────────────────────────
    tx = FinTransaction(
        id=gen_uuid(),
        empresa_id=empresa_id,
        tipo=tipo_tx,
        descripcion=descripcion,
        fecha=str(fecha),
        monto_total=debitos,
        referencia_tipo=referencia_tipo,
        referencia_id=referencia_id,
        estado="CONFIRMADO",
        notas=notas,
        created_by=usuario_id,
    )
    db.add(tx)
    db.flush()

    # ── 2. Asiento contable ───────────────────────────────────────────────────
    entry = FinLedgerEntry(
        id=gen_uuid(),
        empresa_id=empresa_id,
        transaction_id=tx.id,
        numero=_next_numero_asiento(empresa_id, db),
        descripcion=descripcion,
        fecha=str(fecha),
        estado="PUBLICADO",
    )
    db.add(entry)
    db.flush()

    # ── 3. Líneas + actualización de saldos ──────────────────────────────────
    for i, linea in enumerate(lineas):
        tipo_linea = linea["tipo"].upper()
        monto      = round(float(linea["monto"]), 2)

        # Resolver cuenta: por categoría funcional o por ID directo
        if "cuenta_cat" in linea:
            acc = _get_account_by_categoria(empresa_id, linea["cuenta_cat"], db)
        elif "cuenta_id" in linea:
            acc = _get_account_by_id(linea["cuenta_id"], empresa_id, db)
        else:
            raise HTTPException(500, f"Línea {i} sin cuenta_cat ni cuenta_id")

        db.add(FinLedgerLine(
            id=gen_uuid(),
            entry_id=entry.id,
            account_id=acc.id,
            tipo=tipo_linea,
            monto=monto,
            descripcion=linea.get("desc"),
            orden=i,
        ))
        _aplicar_saldo(acc, tipo_linea, monto)

    if flush_only:
        db.flush()
    else:
        db.commit()

    return {
        "transaction_id": tx.id,
        "asiento":        entry.numero,
        "monto":          debitos,
    }


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS DE ALTO NIVEL — un método por tipo de evento
# ══════════════════════════════════════════════════════════════════════════════

def asiento_factura_emitida(factura, empresa_id: str, db: Session,
                             usuario_id: str = None) -> dict:
    """
    Factura emitida:
      D: Cuentas por Cobrar   (+total)
      C: Ingresos por Ventas  (+subtotal)
      C: ITBIS por Pagar      (+itbis)   [solo si itbis > 0]
    """
    lineas = [
        {"cuenta_cat": "CUENTAS_COBRAR", "tipo": "DEBITO",
         "monto": float(factura.total),
         "desc":  f"Factura {factura.numero_ncf}"},
        {"cuenta_cat": "VENTAS", "tipo": "CREDITO",
         "monto": float(factura.subtotal),
         "desc":  f"Venta {factura.numero_ncf}"},
    ]
    if float(factura.itbis) > 0:
        lineas.append({
            "cuenta_cat": "ITBIS_PASIVO", "tipo": "CREDITO",
            "monto": float(factura.itbis),
            "desc":  f"ITBIS {factura.numero_ncf}",
        })
    else:
        # Si no hay ITBIS, cuadrar crédito con ventas = total
        lineas[1]["monto"] = float(factura.total)

    return registrar_asiento(
        empresa_id=empresa_id,
        descripcion=f"Factura emitida {factura.numero_ncf}",
        fecha=factura.fecha,
        lineas=lineas,
        referencia_tipo="FACTURA",
        referencia_id=factura.id,
        tipo_tx="INVOICE_ISSUED",
        db=db,
        usuario_id=usuario_id,
    )


def asiento_factura_anulada(factura, empresa_id: str, db: Session,
                             usuario_id: str = None) -> dict:
    """
    Reversa de la factura (asiento espejo con débitos/créditos invertidos).
    """
    lineas = [
        {"cuenta_cat": "CUENTAS_COBRAR", "tipo": "CREDITO",
         "monto": float(factura.total),
         "desc":  f"Anulación {factura.numero_ncf}"},
        {"cuenta_cat": "VENTAS", "tipo": "DEBITO",
         "monto": float(factura.subtotal),
         "desc":  f"Anulación venta {factura.numero_ncf}"},
    ]
    if float(factura.itbis) > 0:
        lineas.append({
            "cuenta_cat": "ITBIS_PASIVO", "tipo": "DEBITO",
            "monto": float(factura.itbis),
            "desc":  f"Anulación ITBIS {factura.numero_ncf}",
        })
    else:
        lineas[1]["monto"] = float(factura.total)

    return registrar_asiento(
        empresa_id=empresa_id,
        descripcion=f"Anulación factura {factura.numero_ncf}",
        fecha=date.today(),
        lineas=lineas,
        referencia_tipo="FACTURA_ANULADA",
        referencia_id=factura.id,
        tipo_tx="ADJUSTMENT",
        db=db,
        usuario_id=usuario_id,
    )


def asiento_pago_recibido(pago, factura, empresa_id: str,
                           db: Session, usuario_id: str = None) -> dict:
    """
    Cobro de factura:
      D: Caja o Banco         (+monto)   según método de pago
      C: Cuentas por Cobrar   (-monto)

    También genera movimiento bancario automático si el método es bancario
    y existe una cuenta bancaria activa.
    """
    cuenta_destino = _cuenta_destino_pago(pago.metodo)

    resultado = registrar_asiento(
        empresa_id=empresa_id,
        descripcion=f"Pago {pago.metodo} — Factura {factura.numero_ncf}",
        fecha=pago.fecha,
        lineas=[
            {"cuenta_cat": cuenta_destino,    "tipo": "DEBITO",
             "monto": float(pago.monto),
             "desc":  f"Cobro {pago.metodo}"},
            {"cuenta_cat": "CUENTAS_COBRAR",  "tipo": "CREDITO",
             "monto": float(pago.monto),
             "desc":  f"Factura {factura.numero_ncf}"},
        ],
        referencia_tipo="PAGO",
        referencia_id=pago.id,
        tipo_tx="PAYMENT_RECEIVED",
        db=db,
        usuario_id=usuario_id,
    )

    # ── Movimiento bancario automático ────────────────────────────────────────
    if pago.metodo in ("TRANSFERENCIA", "CHEQUE", "TARJETA", "ACH"):
        _crear_movimiento_bancario_auto(
            empresa_id=empresa_id,
            monto=float(pago.monto),
            tipo="CREDITO",
            descripcion=f"Cobro Factura {factura.numero_ncf} — {pago.metodo}",
            referencia=pago.referencia,
            banco_hint=pago.banco,
            pago_id=pago.id,
            factura_id=factura.id,
            fecha=pago.fecha,
            db=db,
        )

    return resultado


def asiento_orden_compra_recibida(oc, empresa_id: str, db: Session,
                                   usuario_id: str = None) -> dict:
    """
    OC recibida:
      D: Inventario           (+subtotal)
      D: ITBIS por Cobrar     (+itbis)     [si itbis > 0]
      C: Cuentas por Pagar    (+total)
    """
    lineas = [
        {"cuenta_cat": "INVENTARIO",     "tipo": "DEBITO",
         "monto": float(oc.subtotal),
         "desc":  f"OC {oc.numero} — mercancía"},
        {"cuenta_cat": "CUENTAS_PAGAR",  "tipo": "CREDITO",
         "monto": float(oc.total),
         "desc":  f"OC {oc.numero} — por pagar"},
    ]
    if float(oc.itbis) > 0:
        lineas.insert(1, {
            "cuenta_cat": "ITBIS_ACTIVO", "tipo": "DEBITO",
            "monto": float(oc.itbis),
            "desc":  f"OC {oc.numero} — ITBIS",
        })
    else:
        # Sin ITBIS: inventario = total
        lineas[0]["monto"] = float(oc.total)

    return registrar_asiento(
        empresa_id=empresa_id,
        descripcion=f"Recepción OC {oc.numero}",
        fecha=oc.fecha if isinstance(oc.fecha, date) else date.today(),
        lineas=lineas,
        referencia_tipo="ORDEN_COMPRA",
        referencia_id=oc.id,
        tipo_tx="PURCHASE_ORDER",
        db=db,
        usuario_id=usuario_id,
    )


def asiento_transaccion_manual(tx: "Transaccion", empresa_id: str,
                                db: Session, usuario_id: str = None) -> dict:
    """
    Transacción manual (ingresos/egresos libres):
      INGRESO: D: Caja  C: Otros Ingresos
      EGRESO:  D: Gastos Operativos  C: Caja
    """
    monto = float(tx.monto)
    if tx.tipo == "INGRESO":
        lineas = [
            {"cuenta_cat": "CAJA",           "tipo": "DEBITO",  "monto": monto},
            {"cuenta_cat": "OTROS_INGRESOS",  "tipo": "CREDITO", "monto": monto},
        ]
        tipo_tx = "MANUAL_INCOME"
    else:
        lineas = [
            {"cuenta_cat": "GASTOS_OPERATIVOS", "tipo": "DEBITO",  "monto": monto},
            {"cuenta_cat": "CAJA",              "tipo": "CREDITO", "monto": monto},
        ]
        tipo_tx = "MANUAL_EXPENSE"

    return registrar_asiento(
        empresa_id=empresa_id,
        descripcion=tx.descripcion,
        fecha=tx.fecha if isinstance(tx.fecha, date) else date.today(),
        lineas=lineas,
        referencia_tipo="TRANSACCION",
        referencia_id=tx.id,
        tipo_tx=tipo_tx,
        db=db,
        usuario_id=usuario_id,
    )


def asiento_movimiento_banco_manual(mov, cuenta: CuentaBancaria,
                                    empresa_id: str, db: Session,
                                    usuario_id: str = None) -> dict:
    """
    Movimiento bancario manual registrado desde el módulo Bancos.
    CREDITO (entrada): D: Banco  C: Otros Ingresos
    DEBITO  (salida):  D: Otros Gastos  C: Banco
    """
    monto = float(mov.monto)
    if mov.tipo == "CREDITO":
        lineas = [
            {"cuenta_cat": "BANCO",          "tipo": "DEBITO",  "monto": monto,
             "desc": f"Entrada {cuenta.banco}"},
            {"cuenta_cat": "OTROS_INGRESOS", "tipo": "CREDITO", "monto": monto},
        ]
        tipo_tx = "BANK_DEPOSIT"
    else:
        lineas = [
            {"cuenta_cat": "OTROS_GASTOS",   "tipo": "DEBITO",  "monto": monto},
            {"cuenta_cat": "BANCO",          "tipo": "CREDITO", "monto": monto,
             "desc": f"Salida {cuenta.banco}"},
        ]
        tipo_tx = "BANK_WITHDRAWAL"

    return registrar_asiento(
        empresa_id=empresa_id,
        descripcion=mov.descripcion or f"Movimiento {cuenta.banco} {cuenta.numero}",
        fecha=mov.fecha if isinstance(mov.fecha, date) else date.today(),
        lineas=lineas,
        referencia_tipo="MOVIMIENTO_BANCO",
        referencia_id=mov.id,
        tipo_tx=tipo_tx,
        db=db,
        usuario_id=usuario_id,
    )


# ══════════════════════════════════════════════════════════════════════════════
# HELPERS PRIVADOS
# ══════════════════════════════════════════════════════════════════════════════

def _cuenta_destino_pago(metodo: str) -> str:
    """Mapea método de pago → categoría de cuenta contable destino."""
    return {
        "EFECTIVO":      "CAJA",
        "TRANSFERENCIA": "BANCO",
        "CHEQUE":        "BANCO",
        "TARJETA":       "BANCO",
        "ACH":           "BANCO",
    }.get(metodo.upper(), "CAJA")


def _crear_movimiento_bancario_auto(
    empresa_id: str, monto: float, tipo: str,
    descripcion: str, referencia: str,
    banco_hint: str, pago_id: str, factura_id: str,
    fecha, db: Session,
):
    """
    Crea automáticamente un movimiento en cuentas_bancarias si
    existe una cuenta activa que coincida con el banco del pago.
    banco_hint puede ser nombre del banco o None (usa primera cuenta activa).
    """
    query = db.query(CuentaBancaria).filter_by(empresa_id=empresa_id, activa=True)
    if banco_hint:
        cb = query.filter(
            CuentaBancaria.banco.ilike(f"%{banco_hint}%")
        ).first()
    else:
        cb = query.first()

    if not cb:
        return  # Sin cuenta bancaria → solo asiento contable, sin movimiento

    mov = MovimientoBanco(
        id=gen_uuid(),
        empresa_id=empresa_id,
        cuenta_id=cb.id,
        fecha=fecha if isinstance(fecha, date) else date.today(),
        tipo=tipo,
        monto=monto,
        descripcion=descripcion,
        referencia=referencia,
        factura_id=factura_id,
        pago_id=pago_id,
        conciliado=False,
    )
    db.add(mov)

    if tipo == "CREDITO":
        cb.saldo_actual = round(float(cb.saldo_actual) + monto, 2)
    else:
        cb.saldo_actual = round(float(cb.saldo_actual) - monto, 2)

    db.flush()


# ══════════════════════════════════════════════════════════════════════════════
# QUERIES DE CONSULTA
# ══════════════════════════════════════════════════════════════════════════════

def get_dashboard_data(empresa_id: str, db: Session) -> dict:
    """
    KPIs financieros en tiempo real desde fin_accounts y tablas operativas.
    Una sola llamada para el panel financiero completo.
    """
    hoy = date.today()
    mes = hoy.replace(day=1)

    def saldo_cuenta(categoria: str) -> float:
        acc = db.query(FinAccount).filter_by(
            empresa_id=empresa_id, categoria=categoria, activa=True
        ).first()
        return round(float(acc.saldo), 2) if acc else 0.0

    # Ventas y cobros del mes desde fin_transactions
    ventas_mes = db.query(func.sum(FinTransaction.monto_total)).filter(
        FinTransaction.empresa_id == empresa_id,
        FinTransaction.tipo == "INVOICE_ISSUED",
        FinTransaction.fecha >= str(mes),
        FinTransaction.estado == "CONFIRMADO",
    ).scalar() or 0.0

    cobrado_mes = db.query(func.sum(FinTransaction.monto_total)).filter(
        FinTransaction.empresa_id == empresa_id,
        FinTransaction.tipo == "PAYMENT_RECEIVED",
        FinTransaction.fecha >= str(mes),
        FinTransaction.estado == "CONFIRMADO",
    ).scalar() or 0.0

    # Conteo de asientos del mes
    asientos_mes = db.query(func.count(FinLedgerEntry.id)).filter(
        FinLedgerEntry.empresa_id == empresa_id,
        FinLedgerEntry.fecha >= str(mes),
        FinLedgerEntry.estado == "PUBLICADO",
    ).scalar() or 0

    # Total asientos histórico
    total_asientos = db.query(func.count(FinLedgerEntry.id)).filter_by(
        empresa_id=empresa_id, estado="PUBLICADO"
    ).scalar() or 0

    # Saldo bancario total
    saldo_bancos = db.query(func.sum(CuentaBancaria.saldo_actual)).filter_by(
        empresa_id=empresa_id, activa=True
    ).scalar() or 0.0

    return {
        "mes":             str(mes),
        "hoy":             str(hoy),
        "ventas_mes":      round(float(ventas_mes), 2),
        "cobrado_mes":     round(float(cobrado_mes), 2),
        "cuentas_cobrar":  saldo_cuenta("CUENTAS_COBRAR"),
        "cuentas_pagar":   saldo_cuenta("CUENTAS_PAGAR"),
        "itbis_pendiente": saldo_cuenta("ITBIS_PASIVO"),
        "saldo_bancos":    round(float(saldo_bancos), 2),
        "asientos_mes":    asientos_mes,
        "total_asientos":  total_asientos,
    }


def get_libro_mayor(empresa_id: str, db: Session,
                    desde: str = None, hasta: str = None,
                    cuenta_id: str = None,
                    limit: int = 200) -> list:
    """
    Libro mayor: asientos con sus líneas ordenados por fecha y número.
    """
    hoy = date.today()
    d0  = desde or str(hoy.replace(day=1))
    d1  = hasta or str(hoy)

    query = (
        db.query(FinLedgerLine, FinLedgerEntry, FinAccount)
        .join(FinLedgerEntry, FinLedgerLine.entry_id == FinLedgerEntry.id)
        .join(FinAccount,     FinLedgerLine.account_id == FinAccount.id)
        .filter(
            FinLedgerEntry.empresa_id == empresa_id,
            FinLedgerEntry.fecha >= d0,
            FinLedgerEntry.fecha <= d1,
            FinLedgerEntry.estado == "PUBLICADO",
        )
    )
    if cuenta_id:
        query = query.filter(FinLedgerLine.account_id == cuenta_id)

    rows = []
    for line, entry, acc in (
        query.order_by(FinLedgerEntry.fecha, FinLedgerEntry.numero, FinLedgerLine.orden)
        .limit(limit)
        .all()
    ):
        rows.append({
            "entry_id":    entry.id,
            "asiento":     entry.numero,
            "fecha":       entry.fecha,
            "descripcion": entry.descripcion,
            "cuenta_id":   acc.id,
            "cuenta_cod":  acc.codigo,
            "cuenta_nom":  acc.nombre,
            "cuenta_tipo": acc.tipo,
            "debito":      round(line.monto, 2) if line.tipo == "DEBITO"  else 0,
            "credito":     round(line.monto, 2) if line.tipo == "CREDITO" else 0,
        })
    return rows


def get_balance_general(empresa_id: str, db: Session) -> dict:
    """
    Balance general desde saldos actuales de fin_accounts.
    """
    cuentas = (
        db.query(FinAccount)
        .filter_by(empresa_id=empresa_id, activa=True)
        .order_by(FinAccount.codigo)
        .all()
    )

    grupos = {"ACTIVO": [], "PASIVO": [], "PATRIMONIO": [], "INGRESO": [], "EGRESO": []}
    for c in cuentas:
        grupos[c.tipo].append({
            "id":       c.id,
            "codigo":   c.codigo,
            "nombre":   c.nombre,
            "categoria": c.categoria,
            "saldo":    round(c.saldo, 2),
        })

    total = {k: round(sum(r["saldo"] for r in v), 2) for k, v in grupos.items()}

    return {
        "activos":         grupos["ACTIVO"],
        "pasivos":         grupos["PASIVO"],
        "patrimonio":      grupos["PATRIMONIO"],
        "ingresos":        grupos["INGRESO"],
        "egresos":         grupos["EGRESO"],
        "total_activos":   total["ACTIVO"],
        "total_pasivos":   total["PASIVO"],
        "total_ingresos":  total["INGRESO"],
        "total_egresos":   total["EGRESO"],
        "patrimonio_neto": round(total["ACTIVO"] - total["PASIVO"], 2),
        "utilidad_neta":   round(total["INGRESO"] - total["EGRESO"], 2),
    }


def get_estado_resultados(empresa_id: str, db: Session,
                           desde: str = None, hasta: str = None) -> dict:
    """
    Estado de resultados del período basado en fin_transactions.
    """
    hoy = date.today()
    d0  = desde or str(hoy.replace(day=1))
    d1  = hasta or str(hoy)

    def suma_tx(tipo: str) -> float:
        return float(db.query(func.sum(FinTransaction.monto_total)).filter(
            FinTransaction.empresa_id == empresa_id,
            FinTransaction.tipo == tipo,
            FinTransaction.fecha >= d0,
            FinTransaction.fecha <= d1,
            FinTransaction.estado == "CONFIRMADO",
        ).scalar() or 0)

    ingresos_ventas = suma_tx("INVOICE_ISSUED")
    otros_ingresos  = suma_tx("MANUAL_INCOME")
    total_ingresos  = round(ingresos_ventas + otros_ingresos, 2)

    compras         = suma_tx("PURCHASE_ORDER")
    gastos_manual   = suma_tx("MANUAL_EXPENSE")
    total_egresos   = round(compras + gastos_manual, 2)

    return {
        "desde":           d0,
        "hasta":           d1,
        "ingresos_ventas": ingresos_ventas,
        "otros_ingresos":  otros_ingresos,
        "total_ingresos":  total_ingresos,
        "compras":         compras,
        "gastos":          gastos_manual,
        "total_egresos":   total_egresos,
        "utilidad_bruta":  round(ingresos_ventas - compras, 2),
        "utilidad_neta":   round(total_ingresos - total_egresos, 2),
    }


def get_cuentas(empresa_id: str, db: Session) -> list:
    cuentas = (
        db.query(FinAccount)
        .filter_by(empresa_id=empresa_id, activa=True)
        .order_by(FinAccount.codigo)
        .all()
    )
    return [_serializar_cuenta(c) for c in cuentas]


def _serializar_cuenta(c: FinAccount) -> dict:
    return {
        "id":        c.id,
        "codigo":    c.codigo,
        "nombre":    c.nombre,
        "tipo":      c.tipo,
        "categoria": c.categoria,
        "saldo":     round(c.saldo, 2),
        "activa":    c.activa,
        "banco_id":  c.banco_id,
        "notas":     c.notas,
    }


def crear_cuenta(data: FinAccountSchema, empresa_id: str, db: Session) -> dict:
    existe = db.query(FinAccount).filter_by(
        empresa_id=empresa_id, codigo=data.codigo
    ).first()
    if existe:
        raise HTTPException(400, f"Código de cuenta '{data.codigo}' ya existe")
    c = FinAccount(
        id=gen_uuid(),
        empresa_id=empresa_id,
        codigo=data.codigo,
        nombre=data.nombre,
        tipo=data.tipo,
        categoria=data.categoria,
        banco_id=data.banco_id,
        notas=data.notas,
        saldo=0.0,
        activa=True,
    )
    db.add(c)
    db.commit()
    return _serializar_cuenta(c)


def registrar_asiento_manual(data: AsientoManualSchema,
                              empresa_id: str, db: Session,
                              usuario_id: str = None) -> dict:
    """
    Asiento contable libre ingresado manualmente por el usuario.
    Las líneas deben traer cuenta_id (no cuenta_cat).
    """
    lineas_proc = []
    for l in data.lineas:
        if not l.get("cuenta_id") or not l.get("tipo") or not l.get("monto"):
            raise HTTPException(400, "Cada línea requiere cuenta_id, tipo y monto")
        lineas_proc.append({
            "cuenta_id": l["cuenta_id"],
            "tipo":      l["tipo"].upper(),
            "monto":     float(l["monto"]),
            "desc":      l.get("descripcion"),
        })

    fecha = date.fromisoformat(data.fecha) if data.fecha else date.today()
    return registrar_asiento(
        empresa_id=empresa_id,
        descripcion=data.descripcion,
        fecha=fecha,
        lineas=lineas_proc,
        referencia_tipo="MANUAL",
        referencia_id="",
        tipo_tx="ADJUSTMENT",
        db=db,
        notas=data.notas,
        usuario_id=usuario_id,
    )
