"""Cartera: posiciones, valor en EUR, dividendos cobrados, proyección y resumen fiscal.

Todo se calcula a partir de las operaciones (`Transaction`) y los dividendos cobrados
(`DividendPayment`) de cada usuario. Coste medio ponderado, en EUR (lo que pagaste de verdad,
con el tipo de cambio y las comisiones del bróker). Los precios de mercado se convierten con
el último tipo de cambio conocido.
"""

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app import heytrade
from app.config import get_settings, today
from app.jobs import latest_fx
from app.models import (
    AiNote,
    Contribution,
    CostAdjustment,
    DcaPlan,
    DividendDate,
    DividendEvent,
    DividendPayment,
    PendingDocument,
    PortfolioSnapshot,
    PriceHistory,
    Quote,
    Security,
    Transaction,
    Valuation,
    WatchlistItem,
)
from app.providers import get_provider
from app.providers.yahoo import price_divisor

log = logging.getLogger(__name__)

ZERO = Decimal(0)
SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-^=]{0,31}$")
MONTHS = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


class PortfolioError(ValueError):
    """Dato no válido o incoherente en la cartera (se enseña tal cual al usuario)."""


class DuplicateError(PortfolioError):
    """La operación o el dividendo ya estaba guardado."""


def _d(value) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value))


# --- Alta de operaciones y dividendos ---------------------------------------------------


def find_security(session: Session, ident: str) -> Security | None:
    """Valor por ticker de Yahoo o por ISIN."""
    ident = ident.strip().upper()
    return session.scalar(
        select(Security).where(or_(Security.symbol == ident, Security.isin == ident)).limit(1)
    )


def _simulate(txs: list[Transaction]) -> None:
    shares = ZERO
    for t in sorted(txs, key=lambda t: (t.trade_date, t.id or 0)):
        shares += -t.quantity if t.kind == "sell" else t.quantity
        if shares < 0:
            raise PortfolioError(
                f"Vendes más acciones de las que tenías el {t.trade_date:%d/%m/%Y}. "
                "¿Falta importar la posición o una compra anterior?"
            )


def add_transaction(
    session: Session,
    user_id: int,
    security: Security,
    *,
    kind: str,
    trade_date: date,
    quantity: Decimal,
    total_eur: Decimal,
    price: Decimal | None = None,
    currency: str | None = None,
    fx_rate: Decimal = Decimal(1),
    fees: Decimal = ZERO,
    source: str = "manual",
    external_id: str | None = None,
    notes: str | None = None,
    commit: bool = True,
) -> Transaction:
    """Guarda una operación. Falla si es un duplicado o deja la posición en negativo."""
    if kind not in ("buy", "sell", "bonus"):
        raise PortfolioError("La operación debe ser compra, venta o acciones liberadas")
    if (
        quantity <= 0
        or total_eur < 0
        or (kind != "bonus" and total_eur == 0)
        or fees < 0
        or fx_rate <= 0
    ):
        raise PortfolioError("Cantidad, importe y tipo de cambio deben ser positivos")
    if trade_date > today() + timedelta(days=1):
        raise PortfolioError("La fecha no puede ser futura")
    if external_id and session.scalar(
        select(Transaction.id).where(
            Transaction.user_id == user_id, Transaction.external_id == external_id
        )
    ):
        raise DuplicateError("Este PDF ya estaba cargado")
    if source == "pdf" and session.scalar(
        select(Transaction.id).where(
            Transaction.user_id == user_id,
            Transaction.security_id == security.id,
            Transaction.kind == kind,
            Transaction.trade_date == trade_date,
            Transaction.quantity == quantity,
            Transaction.total_eur == total_eur,
        )
    ):
        raise DuplicateError("Ya hay una operación igual (¿añadida a mano?)")
    existing = list(
        session.scalars(
            select(Transaction).where(
                Transaction.user_id == user_id, Transaction.security_id == security.id
            )
        )
    )
    tx = Transaction(
        user_id=user_id,
        security_id=security.id,
        kind=kind,
        trade_date=trade_date,
        quantity=quantity,
        price=price,
        currency=currency or security.currency or get_settings().base_currency,
        fx_rate=fx_rate,
        fees=fees,
        total_eur=total_eur,
        source=source,
        external_id=external_id,
        notes=(notes or None),
    )
    _simulate([*existing, tx])
    session.add(tx)
    if commit:
        session.commit()
    return tx


def _shares_before(session: Session, user_id: int, security_id: int, day: date) -> Decimal:
    """Acciones que el usuario tenía al cierre del día anterior a `day`."""
    total = ZERO
    for kind, quantity in session.execute(
        select(Transaction.kind, Transaction.quantity).where(
            Transaction.user_id == user_id,
            Transaction.security_id == security_id,
            Transaction.trade_date < day,
        )
    ):
        total += -quantity if kind == "sell" else quantity
    return total


def delivery_price(session: Session, security: Security, day: date) -> tuple[Decimal, str]:
    """Precio de la acción (en su divisa) el día en que se entregan las acciones liberadas.

    Se pide el cierre de ese día al proveedor (si no hubo sesión, el último anterior). Si no
    responde se usa el cierre semanal guardado más reciente y se avisa. Devuelve (precio,
    explicación); 0 si no hay ningún dato.
    """
    try:
        found = get_provider().get_close(security.symbol, day)
    except Exception:
        log.exception("No se pudo obtener el cierre de %s del %s", security.symbol, day)
        found = None
    if found and found[1] > 0:
        when, close = found
        price = _d(close / price_divisor(security.price_currency)).quantize(Decimal("0.000001"))
        if when >= today():
            return price, f"precio del {when:%d/%m/%Y}, con la sesión quizá sin cerrar: revísalo"
        return price, f"cierre del {when:%d/%m/%Y}"
    row = session.execute(
        select(PriceHistory.day, PriceHistory.close)
        .where(
            PriceHistory.security_id == security.id,
            PriceHistory.day <= day,
            PriceHistory.day >= day - timedelta(days=14),
        )
        .order_by(PriceHistory.day.desc())
        .limit(1)
    ).first()
    if row:
        return _d(row.close).quantize(Decimal("0.000001")), (
            f"cierre semanal del {row.day:%d/%m/%Y}, porque no se pudo obtener el del "
            f"{day:%d/%m/%Y}: revísalo"
        )
    return ZERO, f"no se pudo obtener el precio del {day:%d/%m/%Y}: ponlo a mano"


def add_bonus_shares(
    session: Session, user_id: int, security: Security, doc: heytrade.BonusDoc
) -> Transaction:
    """Dividendo cobrado en acciones por elección: equivale a cobrarlo y reinvertirlo.

    Las acciones entran al precio de mercado del día de entrega y ese mismo valor se apunta como
    dividendo (`source="scrip"`, sin retención), así que el total return cuadra. En el IRPF no
    tributan al recibirlas: quedan fuera del resumen fiscal y su coste fiscal es 0 (ver
    `Position.untaxed_cost_eur`). El valor se puede corregir.
    """
    if session.scalar(
        select(Transaction.id).where(
            Transaction.user_id == user_id, Transaction.external_id == doc.external_id
        )
    ):
        raise DuplicateError("Este PDF ya estaba cargado")
    held = held_security_ids(session, user_id)
    origin = find_security(session, doc.origin_isin)
    if origin is not None and origin.id in held:
        # Las acciones nuevas ya están contadas con su ISIN provisional: sumarlas las duplicaría
        raise PortfolioError(
            f"las acciones nuevas ({doc.origin_isin}) ya están en tu cartera como {origin.symbol}"
        )
    if security.id not in held:
        raise PortfolioError("no tienes acciones de este valor. ¿Falta importar la posición?")
    currency = security.currency or doc.currency
    rate = 1 if currency == get_settings().base_currency else latest_fx(session).get(currency)
    if rate is None:
        raise PortfolioError(f"No hay tipo de cambio {currency}→EUR para valorar las acciones")
    fx_rate = Decimal(str(rate))
    price, how = delivery_price(session, security, doc.delivery_date)
    value = (doc.quantity * price).quantize(Decimal("0.01"))
    # Fecha ex del dividendo al que sustituyen, para que no siga saliendo como pendiente
    ex_date = session.scalar(
        select(func.max(DividendEvent.ex_date)).where(
            DividendEvent.security_id == security.id,
            DividendEvent.ex_date <= doc.delivery_date,
            DividendEvent.ex_date >= doc.delivery_date - timedelta(days=MAX_PAY_LAG),
        )
    )
    value_eur = (value * fx_rate).quantize(Decimal("0.01"))
    tx = add_transaction(
        session,
        user_id,
        security,
        kind="bonus",
        trade_date=doc.delivery_date,
        quantity=doc.quantity,
        total_eur=value_eur,
        price=price or None,
        currency=currency,
        fx_rate=fx_rate,
        source="pdf",
        external_id=doc.external_id,
        notes=f"Dividendo cobrado en acciones. Valor: {how}",
        commit=False,
    )
    shares = _shares_before(session, user_id, security.id, ex_date or doc.delivery_date)
    session.add(
        DividendPayment(
            user_id=user_id,
            security_id=security.id,
            ex_date=ex_date,
            pay_date=doc.delivery_date,
            shares=shares,
            per_share=(value / shares).quantize(Decimal("0.000001")) if shares > 0 else None,
            currency=currency,
            gross=value,
            fx_rate=fx_rate,
            net_base=value_eur,
            source="scrip",
            external_id=doc.external_id,
            notes="Cobrado en acciones",
        )
    )
    session.commit()
    return tx


def scrip_payment(session: Session, tx: Transaction) -> DividendPayment | None:
    """El dividendo en especie que acompaña a unas acciones liberadas (mismo PDF)."""
    if tx.kind != "bonus" or not tx.external_id:
        return None
    return session.scalar(
        select(DividendPayment).where(
            DividendPayment.user_id == tx.user_id,
            DividendPayment.source == "scrip",
            DividendPayment.external_id == tx.external_id,
        )
    )


def set_bonus_value(session: Session, tx: Transaction, value_eur: Decimal) -> None:
    """Corrige el valor (EUR) de unas acciones liberadas: su coste y el dividendo en especie."""
    if tx.kind != "bonus":
        raise PortfolioError("Solo se puede cambiar el valor de las acciones liberadas")
    if value_eur < 0:
        raise PortfolioError("El valor no puede ser negativo")
    value = value_eur / tx.fx_rate
    tx.total_eur = value_eur
    tx.price = (value / tx.quantity).quantize(Decimal("0.000001")) if value else None
    tx.notes = "Dividendo cobrado en acciones. Valor puesto a mano"
    pay = scrip_payment(session, tx)
    if pay is not None:
        pay.gross, pay.net_base = value.quantize(Decimal("0.000001")), value_eur
        if pay.shares:
            pay.per_share = (value / pay.shares).quantize(Decimal("0.000001"))
    session.commit()


def manual_total_eur(
    kind: str, quantity: Decimal, price: Decimal, fx_rate: Decimal, fees: Decimal
) -> Decimal:
    gross = quantity * price * fx_rate
    return gross + fees if kind == "buy" else gross - fees


def add_dividend(
    session: Session,
    user_id: int,
    security: Security,
    doc: heytrade.DividendDoc,
    source: str,
    commit: bool = True,
) -> DividendPayment:
    if doc.external_id and session.scalar(
        select(DividendPayment.id).where(
            DividendPayment.user_id == user_id, DividendPayment.external_id == doc.external_id
        )
    ):
        raise DuplicateError("Este PDF ya estaba cargado")
    if session.scalar(
        select(DividendPayment.id).where(
            DividendPayment.user_id == user_id,
            DividendPayment.security_id == security.id,
            DividendPayment.pay_date == doc.pay_date,
            DividendPayment.shares == doc.shares,
            DividendPayment.gross == doc.gross,
        )
    ):
        raise DuplicateError("Ya hay un dividendo igual")
    fx_rate, net_base = doc.fx_rate, doc.net_base
    if fx_rate is None:  # el PDF no trae cambio: se usa el último conocido
        rate = latest_fx(session).get(doc.currency)
        if rate is None:
            raise PortfolioError(
                f"No hay tipo de cambio {doc.currency}→EUR para valorar el dividendo"
            )
        fx_rate = Decimal(str(rate))
        net_base = (doc.net * fx_rate).quantize(Decimal("0.01"))
    pay = DividendPayment(
        user_id=user_id,
        security_id=security.id,
        ex_date=doc.ex_date,
        pay_date=doc.pay_date,
        shares=doc.shares,
        per_share=doc.per_share,
        currency=doc.currency,
        gross=doc.gross,
        withholding_origin=doc.withholding_origin,
        withholding_domestic=doc.withholding_domestic,
        withholding_rate=doc.withholding_rate,
        fees=doc.fees,
        fx_rate=fx_rate,
        net_base=net_base,
        source=source,
        external_id=doc.external_id or None,
    )
    session.add(pay)
    if commit:
        session.commit()
    return pay


def _date(text: str) -> date:
    text = text.strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            return date.fromisoformat(text)
        d, m, y = re.split(r"[/.\-]", text)
        return date(int(y) + 2000 if len(y) == 2 else int(y), int(m), int(d))
    except ValueError:
        raise PortfolioError(f"Fecha no válida: {text!r}") from None


def add_dividend_history(
    session: Session,
    user_id: int,
    security: Security,
    text: str,
    *,
    currency: str,
    fx_rate: Decimal | None,
) -> tuple[int, int, list[str]]:
    """Carga de golpe el histórico de dividendos cobrados de un valor.

    Una línea por pago: `fecha de pago; acciones; bruto[; ret. origen; ret. destino; gastos;
    cambio a €]` (los importes en la divisa del dividendo). Todo o nada: si una línea falla no se
    guarda ninguna. Los pagos que ya existían se saltan. Devuelve (añadidos, repetidos, errores).
    """
    base = get_settings().base_currency
    cur = (currency or security.currency or base).strip().upper()
    default_fx = ZERO
    if cur == base:
        default_fx = Decimal(1)
    elif fx_rate:
        default_fx = fx_rate
    else:
        rate = latest_fx(session).get(cur)
        if rate is None:
            return 0, 0, [f"Indica el tipo de cambio {cur}→{base}"]
        default_fx = Decimal(str(rate))
    added = skipped = 0
    errors: list[str] = []
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        cells = [c.strip() for c in re.split(r"[;\t]", line)]
        if n == 1 and cells[0].lower().startswith(("fecha", "date")):
            continue
        try:
            if not 3 <= len(cells) <= 7:
                raise PortfolioError("usa «fecha; acciones; bruto» y, opcional, retenciones/gastos")
            nums = []
            for label, cell in zip(
                ("Acciones", "Bruto", "Ret. origen", "Ret. destino", "Gastos", "Cambio"),
                cells[1:],
                strict=False,
            ):
                nums.append(heytrade.parse_number(cell) if cell else None)
            nums += [None] * (6 - len(nums))
            shares, gross, w_orig, w_dom, fees, line_fx = nums
            if shares is None or gross is None:
                raise PortfolioError("faltan acciones o importe bruto")
            add_received_dividend(
                session,
                user_id,
                security,
                pay_date=_date(cells[0]),
                shares=shares,
                gross=gross,
                currency=cur,
                fx_rate=Decimal(1) if cur == base else (line_fx or default_fx),
                withholding_origin=w_orig or ZERO,
                withholding_domestic=w_dom or ZERO,
                fees=fees or ZERO,
                commit=False,
            )
            added += 1
        except DuplicateError:
            skipped += 1
        except (PortfolioError, heytrade.ParseError) as exc:
            errors.append(f"Línea {n}: {exc}")
    if errors:
        session.rollback()
        return 0, 0, errors
    session.commit()
    return added, skipped, []


def delete_position(
    session: Session, user_id: int, security_id: int, *, keep_dividends: bool = False
) -> tuple[int, int]:
    """Borra de golpe las operaciones (y los dividendos) de un valor del usuario.

    No simula ni recalcula nada: son borrados directos. Lo aportado (`Contribution`) no se toca.
    Devuelve (operaciones, dividendos) borrados.
    """
    txs = session.execute(
        delete(Transaction).where(
            Transaction.user_id == user_id, Transaction.security_id == security_id
        )
    ).rowcount
    session.execute(
        delete(CostAdjustment).where(
            CostAdjustment.user_id == user_id, CostAdjustment.security_id == security_id
        )
    )
    divs = 0
    if not keep_dividends:
        divs = session.execute(
            delete(DividendPayment).where(
                DividendPayment.user_id == user_id, DividendPayment.security_id == security_id
            )
        ).rowcount
    session.commit()
    return txs, divs


# --- Dinero aportado, DCA mensual y evolución -------------------------------------------


def add_contribution(
    session: Session, user_id: int, *, day: date, amount: Decimal, kind: str, notes: str = ""
) -> Contribution:
    if kind not in ("initial", "adjust"):
        raise PortfolioError("Tipo de aportación no válido")
    if amount == 0:
        raise PortfolioError("El importe no puede ser 0")
    if kind == "initial" and amount < 0:
        raise PortfolioError("El importe inicial debe ser positivo; para restar usa un ajuste")
    if day > today():
        raise PortfolioError("La fecha no puede ser futura")
    row = Contribution(
        user_id=user_id,
        day=day,
        amount=amount.quantize(Decimal("0.01")),
        kind=kind,
        notes=notes.strip()[:200] or None,
    )
    session.add(row)
    session.commit()
    return row


def set_dca(
    session: Session,
    user_id: int,
    *,
    amount: Decimal,
    day: int,
    start_date: date,
    active: bool = True,
) -> DcaPlan:
    if amount <= 0:
        raise PortfolioError("La aportación mensual debe ser positiva")
    if not 1 <= day <= 28:
        raise PortfolioError("El día del mes debe estar entre 1 y 28")
    plan = session.get(DcaPlan, user_id)
    if plan is None:
        plan = DcaPlan(
            user_id=user_id, amount=amount, day=day, start_date=start_date, active=active
        )
        session.add(plan)
    else:
        if start_date != plan.start_date:
            plan.applied_through = None
        elif active and not plan.active:  # reactivar: los meses en pausa no se rellenan
            plan.applied_through = today().replace(day=1) - timedelta(days=1)
        plan.amount, plan.day, plan.start_date, plan.active = amount, day, start_date, active
    session.commit()
    return plan


def apply_dca(session: Session, user_id: int, upto: date | None = None) -> int:
    """Genera las aportaciones mensuales pendientes del plan DCA hasta `upto` (por defecto hoy).

    Cada mes se genera una sola vez (`applied_through`); lo que luego borres o ajustes a mano
    no se vuelve a crear.
    """
    plan = session.get(DcaPlan, user_id)
    upto = upto or today()
    if plan is None or not plan.active:
        return 0
    year, month = plan.start_date.year, plan.start_date.month
    if plan.applied_through:
        year, month = plan.applied_through.year, plan.applied_through.month + 1
        if month == 13:
            year, month = year + 1, 1
    created = 0
    last = plan.applied_through
    while (year, month) <= (upto.year, upto.month):
        due = date(year, month, plan.day)
        if due > upto:
            break
        key = f"dca:{year}-{month:02d}"
        if due >= plan.start_date and not session.scalar(
            select(Contribution.id).where(
                Contribution.user_id == user_id, Contribution.external_id == key
            )
        ):
            session.add(
                Contribution(
                    user_id=user_id,
                    day=due,
                    amount=plan.amount,
                    kind="dca",
                    external_id=key,
                    notes="DCA mensual",
                )
            )
            created += 1
        last = due
        month += 1
        if month == 13:
            year, month = year + 1, 1
    plan.applied_through = last
    session.commit()
    return created


def invested_total(session: Session, user_id: int, upto: date | None = None) -> Decimal:
    """Dinero aportado: solo suman las aportaciones; compras, ventas y dividendos nunca lo tocan.

    Las compras posteriores se entienden financiadas con dividendos o ventas, no con dinero nuevo.
    """
    query = select(func.coalesce(func.sum(Contribution.amount), 0)).where(
        Contribution.user_id == user_id
    )
    if upto:
        query = query.where(Contribution.day <= upto)
    return _d(session.scalar(query) or 0)


def take_snapshot(session: Session, user_id: int) -> PortfolioSnapshot | None:
    """Guarda (o actualiza) la foto de hoy: lo aportado frente al valor de la cartera."""
    rows = positions(session, user_id)
    invested = invested_total(session, user_id, today())
    if not rows and invested == 0:
        return None
    value = Decimal(str(round(summarize(rows).value_eur or 0, 2)))
    snap = session.get(PortfolioSnapshot, (user_id, today()))
    if snap is None:
        snap = PortfolioSnapshot(user_id=user_id, day=today(), invested=invested, value=value)
        session.add(snap)
    else:
        snap.invested, snap.value = invested, value
    session.commit()
    return snap


def snapshot_all(session: Session) -> int:
    """Tarea nocturna: aplica el DCA y guarda la foto de cada usuario con cartera."""
    user_ids = set(session.scalars(select(Transaction.user_id).distinct()))
    user_ids |= set(session.scalars(select(Contribution.user_id).distinct()))
    user_ids |= set(session.scalars(select(DcaPlan.user_id)))
    for uid in sorted(user_ids):
        apply_dca(session, uid)
        take_snapshot(session, uid)
    return len(user_ids)


def snapshot_series(session: Session, user_id: int) -> list[PortfolioSnapshot]:
    return list(
        session.scalars(
            select(PortfolioSnapshot)
            .where(PortfolioSnapshot.user_id == user_id)
            .order_by(PortfolioSnapshot.day)
        )
    )


@dataclass
class DocResult:
    filename: str
    status: str  # ok | duplicate | unknown_isin | error
    message: str
    isin: str = ""
    name: str = ""


def record_pdf(session: Session, user_id: int, filename: str, data: bytes) -> DocResult:
    """Lee un PDF de HeyTrade y lo guarda. Nunca lanza: devuelve el resultado para mostrarlo."""
    try:
        doc = heytrade.parse_pdf(data)
    except heytrade.ParseError as exc:
        return DocResult(filename, "error", str(exc))
    security = find_security(session, doc.isin)
    if security is None:
        return DocResult(
            filename,
            "unknown_isin",
            f"{doc.name or doc.isin}: no sé qué ticker de Yahoo le corresponde",
            doc.isin,
            doc.name,
        )
    try:
        if isinstance(doc, heytrade.TradeDoc):
            add_transaction(
                session,
                user_id,
                security,
                kind=doc.kind,
                trade_date=doc.trade_date,
                quantity=doc.quantity,
                total_eur=doc.total_eur,
                price=doc.price,
                currency=doc.currency,
                fx_rate=doc.fx_rate,
                fees=doc.fees,
                source="pdf",
                external_id=doc.external_id,
            )
            what = "Compra" if doc.kind == "buy" else "Venta"
            return DocResult(
                filename, "ok", f"{what} de {doc.quantity:f} {security.symbol} guardada", doc.isin
            )
        if isinstance(doc, heytrade.BonusDoc):
            tx = add_bonus_shares(session, user_id, security, doc)
            return DocResult(
                filename,
                "ok",
                f"{doc.quantity:f} acciones liberadas de {security.symbol} guardadas, "
                f"{tx.total_eur:.2f} €. {tx.notes}",
                doc.isin,
            )
        add_dividend(session, user_id, security, doc, "pdf")
        return DocResult(
            filename,
            "ok",
            f"Dividendo de {security.symbol} ({doc.gross:f} {doc.currency}) guardado",
            doc.isin,
        )
    except PortfolioError as exc:
        session.rollback()
        status = "duplicate" if isinstance(exc, DuplicateError) else "error"
        return DocResult(filename, status, f"{security.symbol}: {exc}", doc.isin)


def add_received_dividend(
    session: Session,
    user_id: int,
    security: Security,
    *,
    pay_date: date,
    shares: Decimal,
    gross: Decimal,
    currency: str | None = None,
    withholding_origin: Decimal = ZERO,
    withholding_domestic: Decimal = ZERO,
    fx_rate: Decimal | None = None,
    ex_date: date | None = None,
    fees: Decimal = ZERO,
    source: str = "manual",
    commit: bool = True,
) -> DividendPayment:
    """Dividendo ya cobrado, a mano o importado junto a una posición (bruto y retenciones)."""
    base = get_settings().base_currency
    cur = (currency or security.currency or base).upper()
    if gross <= 0 or shares <= 0 or min(withholding_origin, withholding_domestic, fees) < 0:
        raise PortfolioError("Acciones y bruto deben ser positivos y las retenciones no negativas")
    if ex_date and ex_date > pay_date:
        raise PortfolioError("La fecha ex-dividendo es posterior al pago")
    if withholding_origin + withholding_domestic + fees > gross:
        raise PortfolioError("Las retenciones no pueden superar el bruto")
    if pay_date > today():
        raise PortfolioError("La fecha de cobro no puede ser futura")
    if cur == base:
        fx_rate = Decimal(1)
    elif fx_rate is None:
        rate = latest_fx(session).get(cur)
        if rate is None:
            raise PortfolioError(f"Indica el tipo de cambio {cur}→{base}")
        fx_rate = Decimal(str(rate))
    net = gross - withholding_origin - withholding_domestic - fees
    doc = heytrade.DividendDoc(
        isin=security.isin or "",
        name=security.name or "",
        currency=cur,
        per_share=(gross / shares).quantize(Decimal("0.000001")),
        ex_date=ex_date,
        pay_date=pay_date,
        shares=shares,
        gross=gross,
        withholding_origin=withholding_origin,
        withholding_domestic=withholding_domestic,
        withholding_rate=None,
        fees=fees,
        net=net,
        fx_rate=fx_rate,
        net_base=(net * fx_rate).quantize(Decimal("0.01")),
    )
    return add_dividend(session, user_id, security, doc, source, commit)


def store_pending(session: Session, user_id: int, result: DocResult, data: bytes) -> None:
    """Guarda un PDF cuyo ISIN no se reconoce hasta que se asigne su ticker."""
    import hashlib

    digest = hashlib.sha256(data).hexdigest()
    if session.scalar(
        select(PendingDocument.id).where(
            PendingDocument.user_id == user_id, PendingDocument.sha256 == digest
        )
    ):
        return
    session.add(
        PendingDocument(
            user_id=user_id,
            isin=result.isin,
            name=result.name or None,
            filename=(result.filename or "adjunto.pdf")[:255],
            sha256=digest,
            data=data,
        )
    )
    session.commit()


def pending_summary(session: Session, user_id: int) -> list[tuple[str, str, int]]:
    """(ISIN, nombre, nº de documentos) de lo que espera un ticker."""
    rows = session.execute(
        select(PendingDocument.isin, func.max(PendingDocument.name), func.count())
        .where(PendingDocument.user_id == user_id)
        .group_by(PendingDocument.isin)
        .order_by(PendingDocument.isin)
    ).all()
    return [(isin, name or "", n) for isin, name, n in rows]


def process_pending(session: Session, user_id: int, isin: str | None = None) -> list[DocResult]:
    """Procesa los PDFs pendientes (de un ISIN, o todos) cuyo valor ya se conoce."""
    query = select(PendingDocument).where(PendingDocument.user_id == user_id)
    if isin:
        query = query.where(PendingDocument.isin == isin)
    results = []
    for doc in list(session.scalars(query)):
        if find_security(session, doc.isin) is None:
            continue
        result = record_pdf(session, user_id, doc.filename, doc.data)
        if result.status in ("ok", "duplicate"):
            session.delete(doc)
            session.commit()
        results.append(result)
    return results


def _has_market_data(session: Session, security: Security) -> bool:
    """Falso si Yahoo nunca ha dado datos del valor: casi siempre, un ticker mal escrito."""
    return security.price_currency is not None or session.get(Quote, security.id) is not None


def unknown_tickers(session: Session, user_id: int) -> list[Security]:
    """Valores con ISIN y sin datos de mercado en los que el usuario tiene movimientos."""
    used = select(Transaction.security_id).where(Transaction.user_id == user_id)
    paid = select(DividendPayment.security_id).where(DividendPayment.user_id == user_id)
    query = select(Security).where(
        Security.isin.is_not(None), or_(Security.id.in_(used), Security.id.in_(paid))
    )
    return [
        s
        for s in session.scalars(query.order_by(Security.symbol))
        if not _has_market_data(session, s)
    ]


def _check_ticker(symbol: str) -> None:
    """Falla si Yahoo no tiene cotización del ticker."""
    try:
        known = any(q.price for q in get_provider().get_quotes([symbol]))
    except Exception:
        log.exception("No se pudo comprobar el ticker %s", symbol)
        known = False
    if not known:
        raise PortfolioError(
            f"Yahoo no da datos de «{symbol}». Revisa el ticker (¿una letra O por un cero?) o "
            "inténtalo más tarde"
        )


def _move_movements(session: Session, old: Security, new: Security) -> None:
    """Pasa a `new` todo lo guardado en `old`, un ticker erróneo, y lo retira del universo.

    Vale para todos los usuarios: el ISIN es común y nadie puede tener acciones de un ticker que
    no existe.
    """
    for model in (Transaction, DividendPayment, CostAdjustment, AiNote):
        session.execute(update(model).where(model.security_id == old.id).values(security_id=new.id))
    following = set(
        session.scalars(select(WatchlistItem.user_id).where(WatchlistItem.security_id == new.id))
    )
    for item in session.scalars(select(WatchlistItem).where(WatchlistItem.security_id == old.id)):
        if item.user_id in following:
            session.delete(item)
        else:
            item.security_id = new.id
    old.isin, old.universes, old.active = None, [], False


def assign_isin(session: Session, isin: str, symbol: str) -> Security:
    """Enlaza un ISIN con un ticker de Yahoo; si el valor no existe, lo da de alta.

    Si el ISIN estaba en un ticker sin datos (mal escrito), sus movimientos pasan al nuevo.
    """
    from app import universe

    isin, symbol = isin.strip().upper(), symbol.strip().upper()
    if not heytrade.ISIN_RE.match(isin) or not SYMBOL_RE.match(symbol):
        raise PortfolioError("ISIN o ticker no válidos")
    owner = session.scalar(select(Security).where(Security.isin == isin))
    if owner and owner.symbol != symbol and _has_market_data(session, owner):
        raise PortfolioError(f"El ISIN ya está asignado a {owner.symbol}")
    security = session.scalar(select(Security).where(Security.symbol == symbol))
    if security is None or not _has_market_data(session, security):
        _check_ticker(symbol)
    if security is None:
        universe.upsert_universe(session, universe.MANUAL, [symbol])
        security = session.scalar(select(Security).where(Security.symbol == symbol))
    elif not security.active or universe.MANUAL not in (security.universes or []):
        security.universes = [*(security.universes or []), universe.MANUAL]
        security.active = True
    if owner and owner.id != security.id:
        _move_movements(session, owner, security)
    security.isin = isin
    session.commit()
    return security


def fetch_market_data(symbol: str) -> None:
    """Descarga ficha, histórico y cotización de un valor recién dado de alta (tarea de fondo)."""
    import logging

    from app import jobs
    from app.db import SessionLocal

    try:
        with SessionLocal() as session:
            jobs.refresh_fx(session)
            jobs.refresh_profiles(session, symbols=[symbol])
            jobs.refresh_history(session, symbols=[symbol])
            jobs.refresh_quotes(session, symbols=[symbol])
            jobs.refresh_financials(session, symbols=[symbol])
            jobs.refresh_dividend_dates(session, symbols=[symbol])
            jobs.recompute_valuations(session, symbols=[symbol])
    except Exception:
        logging.getLogger(__name__).exception("No se pudieron descargar datos de %s", symbol)


def parse_positions(session: Session, text: str) -> tuple[list[tuple], list[str]]:
    """Posiciones pegadas, una por línea: `ticker o ISIN; acciones; coste medio en EUR` y,
    opcionalmente, `; dividendos ya cobrados (bruto, EUR, acumulado)`.

    Devuelve las filas válidas (valor, acciones, coste medio, dividendos) y los errores por línea.
    """
    rows, errors = [], []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        parts = [p.strip() for p in re.split(r"[;\t]|(?<=\S),(?=\s)|\s{2,}", line.strip()) if p]
        if len(parts) == 1:
            parts = line.split()
        if len(parts) not in (3, 4):
            errors.append(
                f"Línea {n}: se esperan 3 o 4 columnas (ticker, acciones, coste medio, dividendos)"
            )
            continue
        sec = find_security(session, parts[0])
        if sec is None:
            errors.append(
                f"Línea {n}: «{parts[0]}» no está en el universo (ticker de Yahoo o ISIN)"
            )
            continue
        try:
            shares, avg = heytrade.parse_number(parts[1]), heytrade.parse_number(parts[2])
            dividends = heytrade.parse_number(parts[3]) if len(parts) == 4 else ZERO
        except heytrade.ParseError:
            errors.append(f"Línea {n}: número no válido")
            continue
        if shares <= 0 or avg <= 0 or dividends < 0:
            errors.append(f"Línea {n}: acciones y coste medio deben ser positivos")
            continue
        rows.append((sec, shares, avg, dividends))
    return rows, errors


# --- Posiciones ---------------------------------------------------------------------------


@dataclass
class LastDividend:
    ex_date: date
    amount: float  # por acción, en la divisa del valor
    change: float | None  # variación frente al mismo pago del año anterior


@dataclass
class NextDividend:
    ex_date: date
    estimated: (
        bool  # True: calendario del último año repetido; False: ya anunciado por el proveedor
    )


@dataclass
class Position:
    security: Security
    shares: Decimal = ZERO
    cost_eur: Decimal = ZERO  # coste de las acciones que siguen en cartera
    untaxed_cost_eur: Decimal = ZERO  # parte del coste que en el IRPF es 0 (acciones liberadas)
    invested_eur: Decimal = ZERO  # total comprado
    sold_eur: Decimal = ZERO  # total cobrado en ventas (neto de comisiones)
    realized_eur: Decimal = ZERO
    dividends_gross_eur: Decimal = ZERO
    dividends_net_eur: Decimal = ZERO
    price: float | None = None  # divisa del valor
    previous_close: float | None = None
    fx: float | None = None
    prev_fx: float | None = None  # cambio al cierre del día anterior (hora española)
    month_fx: float | None = None  # cambio de hace ~30 días
    bought_today: Decimal = ZERO  # comprado hoy: no cuenta para el cambio del día
    cost_local: Decimal = ZERO  # coste de las acciones en la divisa del valor
    cost_fx_eur: Decimal = ZERO  # ese coste valorado al cambio de cada compra, en EUR
    annual_dividend_ps: float | None = None  # por acción, divisa del valor
    last_dividend: LastDividend | None = None
    next_dividend: NextDividend | None = None

    @property
    def is_open(self) -> bool:
        return self.shares > 0

    @property
    def avg_cost_eur(self) -> float | None:
        return float(self.cost_eur / self.shares) if self.shares > 0 else None

    @property
    def tax_avg_cost_eur(self) -> float | None:
        """Coste medio a efectos del IRPF: las acciones liberadas reparten el coste, no suman."""
        if self.shares <= 0:
            return None
        return float(max(self.cost_eur - self.untaxed_cost_eur, ZERO) / self.shares)

    @property
    def value_eur(self) -> float | None:
        if self.price is None or self.fx is None:
            return None
        return float(self.shares) * self.price * self.fx

    @property
    def _start_shares(self) -> float:
        return float(max(self.shares - self.bought_today, ZERO))

    @property
    def prev_value_eur(self) -> float | None:
        """Valor al cierre del día anterior (hora española), con el cambio de entonces."""
        if self.previous_close is None or self.prev_fx is None:
            return None
        return self._start_shares * self.previous_close * self.prev_fx

    @property
    def day_price_eur(self) -> float | None:
        """Cambio de hoy por el precio del valor, al cambio de ayer."""
        if self.price is None or self.previous_close is None or self.prev_fx is None:
            return None
        return self._start_shares * (self.price - self.previous_close) * self.prev_fx

    @property
    def day_fx_eur(self) -> float | None:
        """Cambio de hoy por el tipo de cambio de la divisa, al precio de hoy."""
        if self.price is None or self.fx is None or self.prev_fx is None:
            return None
        return self._start_shares * self.price * (self.fx - self.prev_fx)

    @property
    def day_change_eur(self) -> float | None:
        price, fx = self.day_price_eur, self.day_fx_eur
        return None if price is None or fx is None else price + fx

    @property
    def day_change_pct(self) -> float | None:
        change, prev = self.day_change_eur, self.prev_value_eur
        return change / prev if change is not None and prev else None

    @property
    def fx_total_eur(self) -> float | None:
        """Parte de la revalorización debida al cambio desde la compra (aproximada)."""
        if self.price is None or self.fx is None or self.cost_local <= 0:
            return None
        buy_fx = float(self.cost_fx_eur / self.cost_local)
        return float(self.shares) * self.price * (self.fx - buy_fx)

    @property
    def unrealized_eur(self) -> float | None:
        value = self.value_eur
        return None if value is None else value - float(self.cost_eur)

    @property
    def unrealized_pct(self) -> float | None:
        u = self.unrealized_eur
        return u / float(self.cost_eur) if u is not None and self.cost_eur > 0 else None

    @property
    def total_return_eur(self) -> float | None:
        u = self.unrealized_eur
        if u is None:
            return None
        return u + float(self.realized_eur + self.dividends_gross_eur)

    @property
    def total_return_pct(self) -> float | None:
        t = self.total_return_eur
        return t / float(self.invested_eur) if t is not None and self.invested_eur > 0 else None

    @property
    def annual_dividend_eur(self) -> float | None:
        if self.annual_dividend_ps is None or self.fx is None or not self.is_open:
            return None
        return float(self.shares) * self.annual_dividend_ps * self.fx

    @property
    def current_yield(self) -> float | None:
        if self.annual_dividend_ps is None or not self.price:
            return None
        return self.annual_dividend_ps / self.price

    @property
    def yoc(self) -> float | None:
        """Dividendo anual (a cambio actual) sobre lo que costó la posición."""
        annual = self.annual_dividend_eur
        return annual / float(self.cost_eur) if annual is not None and self.cost_eur > 0 else None


@dataclass
class FxLine:
    """Efecto de una divisa extranjera en la cartera."""

    currency: str
    rate: float  # EUR por unidad
    day_pct: float | None  # frente al cierre de ayer
    month_pct: float | None  # frente a hace ~30 días
    value_eur: float = 0.0
    day_eur: float = 0.0
    total_eur: float = 0.0


@dataclass
class Summary:
    value_eur: float = 0.0
    cost_eur: float = 0.0
    day_change_eur: float = 0.0
    day_price_eur: float = 0.0
    day_fx_eur: float = 0.0
    day_prev_eur: float = 0.0
    fx_total_eur: float = 0.0
    fx_lines: list["FxLine"] = field(default_factory=list)
    unrealized_eur: float = 0.0
    realized_eur: float = 0.0
    dividends_gross_eur: float = 0.0
    dividends_net_eur: float = 0.0
    total_return_eur: float = 0.0
    invested_eur: float = 0.0
    annual_dividend_eur: float = 0.0
    missing_prices: list[str] = field(default_factory=list)

    @property
    def day_change_pct(self) -> float | None:
        return self.day_change_eur / self.day_prev_eur if self.day_prev_eur else None

    @property
    def unrealized_pct(self) -> float | None:
        return self.unrealized_eur / self.cost_eur if self.cost_eur else None

    @property
    def total_return_pct(self) -> float | None:
        return self.total_return_eur / self.invested_eur if self.invested_eur else None

    @property
    def yield_now(self) -> float | None:
        return self.annual_dividend_eur / self.value_eur if self.value_eur else None

    @property
    def yoc(self) -> float | None:
        return self.annual_dividend_eur / self.cost_eur if self.cost_eur else None


def _last_dividend(session: Session, security_id: int) -> LastDividend | None:
    """Último dividendo y su variación frente al mismo pago del año anterior (el más cercano a
    hace 12 meses, con 75 días de margen). Comparar con el pago inmediatamente anterior mezcla
    pagos distintos (a cuenta y complementario) y da bajadas o subidas que no existen."""
    rows = session.execute(
        select(DividendEvent.ex_date, DividendEvent.amount)
        .where(DividendEvent.security_id == security_id)
        .order_by(DividendEvent.ex_date.desc())
        .limit(12)
    ).all()
    if not rows:
        return None
    (ex_date, amount), older = rows[0], rows[1:]
    target = ex_date - timedelta(days=365)
    year_ago = min(
        (r for r in older if r[1] and abs((r[0] - target).days) <= 75),
        key=lambda r: abs((r[0] - target).days),
        default=None,
    )
    return LastDividend(ex_date, amount, amount / year_ago[1] - 1 if year_ago else None)


def _next_dividend(session: Session, security_id: int, now: date) -> NextDividend | None:
    """Próxima fecha ex-dividendo: la anunciada (histórico o calendario del proveedor) si existe;
    si no, la del calendario del último año (cada pago de los últimos 12 meses, un año después)
    más cercana a hoy."""
    upcoming = min(
        (
            d
            for d in (
                session.scalar(
                    select(func.min(DividendEvent.ex_date)).where(
                        DividendEvent.security_id == security_id, DividendEvent.ex_date >= now
                    )
                ),
                session.scalar(
                    select(func.min(DividendDate.ex_date)).where(
                        DividendDate.security_id == security_id, DividendDate.ex_date >= now
                    )
                ),
            )
            if d
        ),
        default=None,
    )
    if upcoming:
        return NextDividend(upcoming, False)
    candidates = []
    for (ex_date,) in session.execute(
        select(DividendEvent.ex_date).where(
            DividendEvent.security_id == security_id,
            DividendEvent.ex_date > now - timedelta(days=365),
        )
    ):
        try:
            candidates.append(ex_date.replace(year=ex_date.year + 1))
        except ValueError:  # 29 de febrero
            candidates.append(ex_date + timedelta(days=365))
    candidates = [c for c in candidates if c >= now]
    return NextDividend(min(candidates), True) if candidates else None


def positions(session: Session, user_id: int, include_closed: bool = False) -> list[Position]:
    fx = latest_fx(session)
    prev_fx = latest_fx(session, before=today())
    month_fx = latest_fx(session, before=today() - timedelta(days=29))
    by_sec: dict[int, Position] = {}
    txs = session.scalars(select(Transaction).where(Transaction.user_id == user_id)).all()
    adjustments = session.scalars(
        select(CostAdjustment).where(CostAdjustment.user_id == user_id)
    ).all()

    # Operaciones y ajustes de coste en orden cronológico; a igual día, por hora de alta (al
    # segundo) y, si empatan, primero las operaciones
    def when(row) -> tuple:
        day = row.day if isinstance(row, CostAdjustment) else row.trade_date
        created = row.created_at
        made = (created is not None, created.replace(microsecond=0) if created else 0)
        return day, made, isinstance(row, CostAdjustment), row.id

    for t in sorted([*txs, *adjustments], key=when):
        pos = by_sec.get(t.security_id)
        if isinstance(t, CostAdjustment):
            if pos is not None and pos.shares > 0:  # sin acciones no hay coste que corregir
                new_cost = t.avg_eur * pos.shares
                pos.invested_eur += new_cost - pos.cost_eur
                pos.cost_eur = new_cost
            continue
        if pos is None:
            pos = by_sec[t.security_id] = Position(session.get(Security, t.security_id))
        if t.kind != "sell":
            local = t.quantity * t.price if t.price else t.total_eur / t.fx_rate
            pos.shares += t.quantity
            pos.cost_eur += t.total_eur
            if t.kind == "bonus":
                pos.untaxed_cost_eur += t.total_eur
            pos.invested_eur += t.total_eur
            pos.cost_local += local
            pos.cost_fx_eur += local * t.fx_rate
            if t.trade_date >= today():
                pos.bought_today += t.quantity
        else:
            avg = pos.cost_eur / pos.shares if pos.shares else ZERO
            removed = avg * t.quantity
            if pos.shares:
                keep = 1 - t.quantity / pos.shares
                pos.cost_local *= keep
                pos.untaxed_cost_eur *= keep
                pos.cost_fx_eur *= keep
            pos.shares -= t.quantity
            pos.cost_eur -= removed
            pos.sold_eur += t.total_eur
            pos.realized_eur += t.total_eur - removed
    for pay in session.scalars(select(DividendPayment).where(DividendPayment.user_id == user_id)):
        pos = by_sec.get(pay.security_id)
        if pos is None:  # dividendo de un valor sin operaciones: se muestra igualmente
            pos = by_sec[pay.security_id] = Position(session.get(Security, pay.security_id))
        pos.dividends_gross_eur += pay.gross * pay.fx_rate
        pos.dividends_net_eur += pay.net_base
    out = []
    for pos in by_sec.values():
        if not pos.is_open and not include_closed:
            continue
        sec = pos.security
        quote = session.get(Quote, sec.id)
        val = session.get(Valuation, sec.id)
        pos.price = quote.price if quote else None
        pos.previous_close = quote.previous_close if quote else None
        if quote and quote.as_of and quote.as_of.date() < today():
            # La última sesión es anterior a hoy (hora española): hoy aún no se ha movido nada
            pos.previous_close = quote.price
        pos.fx = fx.get(sec.currency) if sec.currency else None
        # Sin histórico de cambio de ayer, se toma el actual (efecto divisa cero)
        pos.prev_fx = prev_fx.get(sec.currency, pos.fx) if sec.currency else None
        pos.month_fx = month_fx.get(sec.currency) if sec.currency else None
        if val:
            pos.annual_dividend_ps = val.dividend_forward or val.dividend_ttm
        pos.last_dividend = _last_dividend(session, sec.id)
        pos.next_dividend = _next_dividend(session, sec.id, today())
        out.append(pos)
    return sorted(out, key=lambda p: -(p.value_eur or 0))


def summarize(rows: list[Position]) -> Summary:
    s = Summary()
    lines: dict[str, FxLine] = {}
    for p in rows:
        s.realized_eur += float(p.realized_eur)
        s.dividends_gross_eur += float(p.dividends_gross_eur)
        s.dividends_net_eur += float(p.dividends_net_eur)
        s.invested_eur += float(p.invested_eur)
        if not p.is_open:
            s.total_return_eur += float(p.realized_eur + p.dividends_gross_eur)
            continue
        if p.value_eur is None:
            s.missing_prices.append(p.security.symbol)
            continue
        s.value_eur += p.value_eur
        s.cost_eur += float(p.cost_eur)
        s.day_change_eur += p.day_change_eur or 0.0
        s.day_price_eur += p.day_price_eur or 0.0
        s.day_fx_eur += p.day_fx_eur or 0.0
        s.day_prev_eur += p.prev_value_eur or 0.0
        s.fx_total_eur += p.fx_total_eur or 0.0
        cur = p.security.currency
        if cur and cur != get_settings().base_currency and p.fx:
            line = lines.get(cur)
            if line is None:
                line = lines[cur] = FxLine(
                    cur,
                    p.fx,
                    p.fx / p.prev_fx - 1 if p.prev_fx else None,
                    p.fx / p.month_fx - 1 if p.month_fx else None,
                )
            line.value_eur += p.value_eur
            line.day_eur += p.day_fx_eur or 0.0
            line.total_eur += p.fx_total_eur or 0.0
        s.unrealized_eur += p.unrealized_eur or 0.0
        s.annual_dividend_eur += p.annual_dividend_eur or 0.0
        s.total_return_eur += p.total_return_eur or 0.0
    s.fx_lines = sorted(lines.values(), key=lambda line: -line.value_eur)
    return s


def allocation(rows: list[Position], key) -> list[tuple[str, float]]:
    """Valor en EUR por grupo (`key(posición)` -> etiqueta), de mayor a menor."""
    totals: dict[str, float] = defaultdict(float)
    for p in rows:
        if p.value_eur:
            totals[key(p) or "Sin clasificar"] += p.value_eur
    return sorted(totals.items(), key=lambda kv: -kv[1])


# --- Proyección de dividendos --------------------------------------------------------------


@dataclass
class DividendItem:
    """Un dividendo de la lista mensual: cobrado (`DividendPayment`) o esperado y pendiente."""

    security: Security
    ex_date: date | None
    pay_date: date
    gross_eur: float
    net_eur: float | None = None  # solo los cobrados
    paid: bool = False
    estimated: bool = False  # calendario del año anterior repetido (no anunciado)
    pay_estimated: bool = False  # fecha de cobro deducida de la fecha ex (retraso habitual)


@dataclass
class Projection:
    months: list[tuple[int, int, float]]  # (año, mes de la fecha de cobro, EUR bruto)
    total_eur: float
    estimated: list[str]  # valores repartidos por igual por falta de calendario
    items: list[DividendItem] = field(default_factory=list)  # cada pago esperado, por fecha


DEFAULT_PAY_LAG = 21  # días entre fecha ex y cobro cuando no hay historia propia
MAX_PAY_LAG = 120


def _add_year(day: date) -> date:
    try:
        return day.replace(year=day.year + 1)
    except ValueError:  # 29 de febrero
        return day + timedelta(days=365)


def _month_start(day: date, months: int = 0) -> date:
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _pay_lags(session: Session, security_ids: list[int]) -> dict[int, int]:
    """Retraso típico (mediana, en días) entre fecha ex y cobro de cada valor, según los cobros
    registrados por cualquier usuario (su fecha ex o, si no la tienen, la fecha ex del proveedor
    inmediatamente anterior al cobro) y las fechas del calendario del proveedor."""
    if not security_ids:
        return {}
    events: dict[int, list[date]] = defaultdict(list)
    for sec_id, ex_date in session.execute(
        select(DividendEvent.security_id, DividendEvent.ex_date).where(
            DividendEvent.security_id.in_(security_ids)
        )
    ):
        events[sec_id].append(ex_date)
    lags: dict[int, list[int]] = defaultdict(list)
    for sec_id, ex_date, pay_date in session.execute(
        select(
            DividendPayment.security_id, DividendPayment.ex_date, DividendPayment.pay_date
        ).where(
            DividendPayment.security_id.in_(security_ids),
            DividendPayment.source.not_in(("import", "scrip")),
        )
    ):
        if ex_date is None:
            ex_date = max((d for d in events[sec_id] if d <= pay_date), default=None)
        if ex_date is not None and 0 <= (pay_date - ex_date).days <= MAX_PAY_LAG:
            lags[sec_id].append((pay_date - ex_date).days)
    # Fechas ex y de pago del calendario del proveedor
    for sec_id, pairs in _provider_dates(session, security_ids).items():
        lags[sec_id].extend((pay - ex).days for ex, pay in pairs.items())
    return {k: sorted(v)[len(v) // 2] for k, v in lags.items() if v}


def _provider_dates(session: Session, security_ids: list[int]) -> dict[int, dict[date, date]]:
    """Fecha de pago por fecha ex de cada valor, según el calendario del proveedor."""
    out: dict[int, dict[date, date]] = defaultdict(dict)
    if security_ids:
        for sec_id, ex, pay in session.execute(
            select(DividendDate.security_id, DividendDate.ex_date, DividendDate.pay_date).where(
                DividendDate.security_id.in_(security_ids)
            )
        ):
            out[sec_id][ex] = pay
    return out


def project_dividends(session: Session, rows: list[Position]) -> Projection:
    """Dividendos brutos esperados en los 12 meses que empiezan en el mes actual, repartidos por
    mes de la fecha de COBRO (no la fecha ex).

    Para cada valor: los pagos anunciados (o ya ex y aún por cobrar) con su importe, y el resto
    repitiendo el calendario del último año con el dividendo actual: acciones × importe de cada
    pago × (dividendo estimado ÷ dividendo 12 m). La fecha de cobro es la del proveedor o, si no
    la da, la fecha ex más el retraso habitual del valor (ver `_pay_lags`). Si el calendario del
    proveedor ya anuncia el próximo pago (`DividendDate`), se usan sus fechas. Sin calendario, el
    dividendo anual se reparte por igual en los 12 meses.
    """
    now = today()
    start, end = _month_start(now), _month_start(now, 12)
    window = now - timedelta(days=365)
    buckets = [0.0] * 12  # índice = meses desde el actual
    estimated: list[str] = []
    items: list[DividendItem] = []
    open_rows = [
        p for p in rows if p.is_open and p.fx is not None and p.annual_dividend_ps is not None
    ]
    ids = [p.security.id for p in open_rows]
    lags = _pay_lags(session, ids)
    provider_dates = _provider_dates(session, ids)

    def add(item: DividendItem) -> None:
        offset = (item.pay_date.year * 12 + item.pay_date.month) - (now.year * 12 + now.month)
        if 0 <= offset < 12:
            buckets[offset] += item.gross_eur
            items.append(item)

    for p in open_rows:
        val = session.get(Valuation, p.security.id)
        lag = timedelta(days=lags.get(p.security.id, DEFAULT_PAY_LAG))
        # Un año y un trimestre atrás: los pagos de hace algo más de un año cuyo cobro, repetido,
        # cae aún en la ventana
        events = session.execute(
            select(DividendEvent.ex_date, DividendEvent.pay_date, DividendEvent.amount)
            .where(
                DividendEvent.security_id == p.security.id,
                DividendEvent.ex_date > window - timedelta(days=MAX_PAY_LAG),
            )
            .order_by(DividendEvent.ex_date)
        ).all()
        ttm = sum(a for ex, _, a in events if window < ex <= now)
        if not events or ttm <= 0:
            estimated.append(p.security.symbol)
            for i in range(12):
                buckets[i] += (p.annual_dividend_eur or 0.0) / 12
            continue
        scale = p.annual_dividend_ps / ttm
        if val and val.dividend_ttm and val.dividend_forward:
            scale = val.dividend_forward / val.dividend_ttm
        shares = float(p.shares)
        # Separación mínima entre pagos: dos fechas más cercanas que su mitad son el mismo pago
        gaps = [(b[0] - a[0]).days for a, b in pairwise(events)]
        tolerance = max(min([45, *[g // 2 for g in gaps if g > 0]]), 5)
        real_ex = [ex for ex, _, _ in events]
        known = provider_dates.get(p.security.id, {})
        # Anunciados por el proveedor (fecha ex y de pago, sin importe) que aún no están en el
        # histórico: fijan las fechas del pago repetido del año anterior que les corresponde
        announced = {
            ex: pay
            for ex, pay in known.items()
            if pay >= start and not any(abs((ex - r).days) <= tolerance for r in real_ex)
        }
        for ex, pay, amount in events:
            pay = pay or known.get(ex)
            pay_est = pay is None
            pay = pay or ex + lag
            if ex > now or pay >= start:  # anunciado, o ya ex y por cobrar este mes o después
                add(
                    DividendItem(p.security, ex, pay, shares * amount * p.fx, pay_estimated=pay_est)
                )
                continue
            next_ex, next_pay = _add_year(ex), _add_year(pay)
            if any(abs((next_ex - r).days) <= tolerance for r in real_ex):
                continue  # ya está en el histórico
            pay_est = True
            match = min(announced, key=lambda d: abs((d - next_ex).days), default=None)
            if match is not None and abs((match - next_ex).days) <= tolerance:
                next_ex, next_pay, pay_est = match, announced.pop(match), False
            if next_pay >= end:
                continue  # fuera de la ventana
            add(
                DividendItem(
                    p.security,
                    next_ex,
                    next_pay,
                    shares * amount * scale * p.fx,
                    estimated=True,
                    pay_estimated=pay_est,
                )
            )
    items.sort(key=lambda i: (i.pay_date, i.security.symbol))
    months = []
    for i, amount in enumerate(buckets):
        index = now.year * 12 + now.month - 1 + i
        months.append((index // 12, index % 12 + 1, amount))
    return Projection(months, sum(buckets), estimated, items)


@dataclass
class CalendarMonth:
    year: int
    month: int
    received_gross: float = 0.0
    received_net: float = 0.0
    pending: float = 0.0  # esperado y aún sin cobrar (mes actual y siguientes), bruto
    future: bool = False  # el mes actual o posterior
    items: list[DividendItem] = field(default_factory=list)  # cobrados y pendientes, por fecha

    @property
    def total(self) -> float:
        return self.received_gross + self.pending

    @property
    def key(self) -> str:
        return f"{self.year}-{self.month:02d}"


@dataclass
class DividendCalendar:
    months: list[CalendarMonth]
    start: str  # «AAAA-MM» del primer mes de la ventana
    prev_start: str | None  # ventana anterior (12 meses atrás), None si no hay datos más antiguos
    next_start: str | None  # ventana siguiente, None si ya se ve la de los próximos 12 meses
    is_current: bool  # la ventana empieza en el mes actual
    avg_received_gross: float  # media mensual cobrada en los últimos meses completos
    avg_received_net: float
    avg_months: int  # meses sobre los que se calcula esa media
    window_received_gross: float
    window_expected_gross: float  # cobrado + pendiente en la ventana
    selected: str = ""  # «AAAA-MM» del mes cuya lista se muestra


def _ym(index: int) -> str:
    return f"{index // 12}-{index % 12 + 1:02d}"


PAID_MATCH_DAYS = 20  # un cobro cuenta como el pago esperado si su fecha está a menos de esto


def _match_paid(expected: list[DividendItem], paid: list[DividendItem]) -> set[int]:
    """Pagos esperados (por `id`) que ya tienen su cobro registrado: mismo valor y misma fecha
    ex, o la fecha de cobro más cercana a menos de `PAID_MATCH_DAYS`. Cada cobro solo cubre un
    pago esperado."""
    used: set[int] = set()
    done: set[int] = set()
    for item in sorted(expected, key=lambda i: i.pay_date):
        candidates = [p for p in paid if p.security.id == item.security.id and id(p) not in used]
        same_ex = [
            p
            for p in candidates
            if p.ex_date and item.ex_date and abs((p.ex_date - item.ex_date).days) <= 3
        ]
        close = [p for p in candidates if abs((p.pay_date - item.pay_date).days) <= PAID_MATCH_DAYS]
        match = min(
            same_ex or close, key=lambda p: abs((p.pay_date - item.pay_date).days), default=None
        )
        if match is not None:
            used.add(id(match))
            done.add(id(item))
    return done


def dividend_calendar(
    session: Session, user_id: int, projection: Projection, start: str = "", month: str = ""
) -> DividendCalendar:
    """Dividendos por mes de COBRO de una ventana de 12 meses: cobrados y esperados.

    Por defecto la ventana son los próximos 12 meses (desde el actual); `start` («AAAA-MM») la
    mueve a periodos anteriores. Los meses pasados solo llevan lo cobrado; el actual y los
    siguientes, lo cobrado más los pagos esperados que aún no tienen cobro registrado (ver
    `project_dividends`). `month` («AAAA-MM») elige el mes cuya lista se muestra; por defecto, el
    actual (o el último de la ventana si es del pasado).
    """
    now = today()
    now_idx = now.year * 12 + now.month - 1
    received: dict[int, list[float]] = defaultdict(lambda: [0.0, 0.0])
    paid: dict[int, list[DividendItem]] = defaultdict(list)
    for pay, sec in session.execute(
        select(DividendPayment, Security)
        .join(Security, Security.id == DividendPayment.security_id)
        .where(
            DividendPayment.user_id == user_id,
            DividendPayment.source != "import",  # sin fecha real de cobro: no entran por mes
        )
    ):
        idx = pay.pay_date.year * 12 + pay.pay_date.month - 1
        gross, net = float(pay.gross * pay.fx_rate), float(pay.net_base)
        received[idx][0] += gross
        received[idx][1] += net
        paid[idx].append(DividendItem(sec, pay.ex_date, pay.pay_date, gross, net, paid=True))
    first_idx = min(received, default=now_idx)
    try:
        year, mon = (int(x) for x in start.split("-"))
        start_idx = year * 12 + mon - 1
    except ValueError:
        start_idx = now_idx
    start_idx = max(min(start_idx, now_idx), first_idx - 11)
    expected: dict[int, list[DividendItem]] = defaultdict(list)
    for item in projection.items:
        expected[item.pay_date.year * 12 + item.pay_date.month - 1].append(item)
    # Valores sin calendario: su parte repartida por igual queda como pendiente sin lista
    flat = {now_idx + i: amount for i, (_, _, amount) in enumerate(projection.months)}
    for idx, its in expected.items():
        flat[idx] = flat.get(idx, 0.0) - sum(i.gross_eur for i in its)
    # Un cobro del mes anterior (o adelantado) también puede ser uno de los pagos esperados
    recent = [i for idx, its in paid.items() if idx >= now_idx - 1 for i in its]
    collected = _match_paid(projection.items, recent)
    months = []
    for idx in range(start_idx, start_idx + 12):
        gross, net = received.get(idx, (0.0, 0.0))
        future = idx >= now_idx
        got = paid.get(idx, [])
        pending_items = (
            [i for i in expected.get(idx, []) if id(i) not in collected] if future else []
        )
        pending = sum(i.gross_eur for i in pending_items)
        if future:
            pending += max(flat.get(idx, 0.0), 0.0)
        items = sorted([*got, *pending_items], key=lambda i: (i.pay_date, i.security.symbol))
        months.append(CalendarMonth(idx // 12, idx % 12 + 1, gross, net, pending, future, items))
    n = min(12, max(now_idx - first_idx, 0))  # meses completos con historia, máximo 12
    done = [received.get(i, (0.0, 0.0)) for i in range(now_idx - n, now_idx)]
    keys = [m.key for m in months]
    selected = month if month in keys else (_ym(now_idx) if _ym(now_idx) in keys else keys[-1])
    return DividendCalendar(
        months=months,
        start=_ym(start_idx),
        prev_start=_ym(start_idx - 12) if start_idx - 12 >= first_idx - 11 else None,
        next_start=_ym(min(start_idx + 12, now_idx)) if start_idx < now_idx else None,
        is_current=start_idx == now_idx,
        avg_received_gross=sum(g for g, _ in done) / n if n else 0.0,
        avg_received_net=sum(x for _, x in done) / n if n else 0.0,
        avg_months=n,
        window_received_gross=sum(m.received_gross for m in months),
        window_expected_gross=sum(m.total for m in months),
        selected=selected,
    )


@dataclass
class SecurityDividends:
    """Dividendos de un solo valor en la cartera del usuario (bloque «Mi posición» de su ficha)."""

    pending: list[DividendItem]  # próximos 12 meses, por fecha de cobro
    pending_eur: float
    no_calendar: bool  # se conoce el dividendo anual, pero no sus fechas
    received: list[DividendItem]  # del más reciente al más antiguo
    imported_eur: float  # cobrado antes de usar la app, sin fechas


def security_dividends(session: Session, user_id: int, position: Position) -> SecurityDividends:
    """Calendario previsto y cobros de un valor, con los mismos criterios que `dividend_calendar`."""
    projection = project_dividends(session, [position])
    calendar = dividend_calendar(session, user_id, projection)
    pending = [i for m in calendar.months for i in m.items if not i.paid]
    received, imported = [], 0.0
    for pay in session.scalars(
        select(DividendPayment)
        .where(
            DividendPayment.user_id == user_id,
            DividendPayment.security_id == position.security.id,
        )
        .order_by(DividendPayment.pay_date.desc(), DividendPayment.id.desc())
    ):
        gross, net = float(pay.gross * pay.fx_rate), float(pay.net_base)
        if pay.source == "import":
            imported += gross
        else:
            received.append(
                DividendItem(position.security, pay.ex_date, pay.pay_date, gross, net, paid=True)
            )
    return SecurityDividends(
        pending=pending,
        pending_eur=sum(m.pending for m in calendar.months),
        no_calendar=bool(projection.estimated) and projection.total_eur > 0,
        received=received,
        imported_eur=imported,
    )


# --- Resumen fiscal ------------------------------------------------------------------------


@dataclass
class TaxRow:
    payment: DividendPayment
    security: Security
    gross_eur: float
    origin_eur: float
    domestic_eur: float
    fees_eur: float
    net_eur: float


@dataclass
class TaxYear:
    year: int
    rows: list[TaxRow]
    gross_eur: float = 0.0
    origin_eur: float = 0.0
    domestic_eur: float = 0.0
    fees_eur: float = 0.0
    net_eur: float = 0.0
    by_country: dict[str, dict[str, float]] = field(default_factory=dict)


def tax_summary(session: Session, user_id: int, in_kind: bool = False) -> list[TaxYear]:
    """Dividendos cobrados por año (de pago) con bruto y retenciones en origen y destino, en EUR.

    Los cobrados en acciones no tributan al recibirlos: solo se incluyen con `in_kind`.
    """
    skip = ["import"] if in_kind else ["import", "scrip"]
    years: dict[int, TaxYear] = {}
    payments = session.execute(
        select(DividendPayment, Security)
        .join(Security, Security.id == DividendPayment.security_id)
        .where(DividendPayment.user_id == user_id, DividendPayment.source.not_in(skip))
        .order_by(DividendPayment.pay_date)
    ).all()
    for pay, sec in payments:
        fx = float(pay.fx_rate)
        row = TaxRow(
            pay,
            sec,
            float(pay.gross) * fx,
            float(pay.withholding_origin) * fx,
            float(pay.withholding_domestic) * fx,
            float(pay.fees) * fx,
            float(pay.net_base),
        )
        y = years.setdefault(pay.pay_date.year, TaxYear(pay.pay_date.year, []))
        y.rows.append(row)
        y.gross_eur += row.gross_eur
        y.origin_eur += row.origin_eur
        y.domestic_eur += row.domestic_eur
        y.fees_eur += row.fees_eur
        y.net_eur += row.net_eur
        c = y.by_country.setdefault(
            sec.country or "Desconocido", {"gross": 0.0, "origin": 0.0, "domestic": 0.0}
        )
        c["gross"] += row.gross_eur
        c["origin"] += row.origin_eur
        c["domestic"] += row.domestic_eur
    return sorted(years.values(), key=lambda y: -y.year)


def imported_dividends_eur(session: Session, user_id: int) -> float:
    """Dividendos cobrados antes de empezar a usar la app (importados con la posición), en EUR.

    Cuentan en el total return, pero no entran en el resumen fiscal: no se sabe en qué año se
    cobraron ni sus retenciones.
    """
    total = session.scalar(
        select(func.sum(DividendPayment.net_base)).where(
            DividendPayment.user_id == user_id, DividendPayment.source == "import"
        )
    )
    return float(total or 0)


def set_average_cost(
    session: Session, user_id: int, security: Security, new_avg_eur: Decimal
) -> CostAdjustment:
    """Fija el precio medio (en EUR por acción) de una posición abierta.

    No toca las operaciones: guarda un ajuste que se puede borrar para deshacerlo. El coste de
    las acciones en cartera pasa a ser precio medio × acciones y lo invertido en el valor se
    corrige por la diferencia.
    """
    if new_avg_eur <= 0:
        raise PortfolioError("El precio medio debe ser positivo")
    pos = next((p for p in positions(session, user_id) if p.security.id == security.id), None)
    if pos is None:
        raise PortfolioError(f"No tienes acciones de {security.symbol}")
    old_avg = pos.cost_eur / pos.shares
    new_avg = new_avg_eur.quantize(Decimal("0.000001"))
    if abs(new_avg - old_avg) < Decimal("0.00005"):
        raise PortfolioError("Ese ya es el precio medio actual")
    row = CostAdjustment(
        user_id=user_id,
        security_id=security.id,
        day=today(),
        avg_eur=new_avg,
        notes=f"De {old_avg:.4f} a {new_avg:.4f} € por acción",
    )
    session.add(row)
    session.commit()
    return row


def held_security_ids(session: Session, user_id: int | None) -> set[int]:
    """Valores con posición abierta del usuario (para resaltarlos en el screener y el seguimiento)."""
    if user_id is None:
        return set()
    shares: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for security_id, kind, quantity in session.execute(
        select(Transaction.security_id, Transaction.kind, Transaction.quantity).where(
            Transaction.user_id == user_id
        )
    ):
        shares[security_id] += -quantity if kind == "sell" else quantity
    return {sid for sid, qty in shares.items() if qty > 0}


def position_for(session: Session, user_id: int, security_id: int) -> Position | None:
    """Posición del usuario en un valor (para el bloque «Mi posición» de su ficha)."""
    has = session.scalar(
        select(func.count())
        .select_from(Transaction)
        .where(Transaction.user_id == user_id, Transaction.security_id == security_id)
    ) or session.scalar(
        select(func.count())
        .select_from(DividendPayment)
        .where(DividendPayment.user_id == user_id, DividendPayment.security_id == security_id)
    )
    if not has:
        return None
    return next(
        (
            p
            for p in positions(session, user_id, include_closed=True)
            if p.security.id == security_id
        ),
        None,
    )
