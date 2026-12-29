"""Modelo de datos (SQLite)."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Date,
    DateTime,
    Double,
    ForeignKey,
    Index,
    LargeBinary,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

Money = Numeric(20, 6)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        },
    )


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)  # siempre en minúsculas
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserSession(Base):
    """Sesión iniciada. La cookie lleva un token aleatorio; aquí solo se guarda su hash."""

    __tablename__ = "user_sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SavedFilter(Base):
    """Filtros del screener que un usuario guarda con nombre (parámetros ya normalizados)."""

    __tablename__ = "saved_filters"
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(40))
    params: Mapped[list] = mapped_column(JSON)  # [[clave, valor], ...] (región puede repetirse)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --- Universo y datos de mercado -------------------------------------------------
# Los importes de mercado se guardan en la divisa ISO del valor (`Security.currency`): las
# cotizaciones en peniques (GBp) se convierten a libras al guardarlas.


class Security(Base):
    """Un valor cotizado. `symbol` es el ticker de Yahoo (p. ej. SAN.MC, ENB.TO, AAPL)."""

    __tablename__ = "securities"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str | None] = mapped_column(String(255))
    isin: Mapped[str | None] = mapped_column(String(12), index=True)
    exchange: Mapped[str | None] = mapped_column(String(32))
    region: Mapped[str] = mapped_column(String(2), index=True)  # US, CA, EU
    country: Mapped[str | None] = mapped_column(String(64), index=True)
    currency: Mapped[str | None] = mapped_column(String(3))  # ISO: GBP
    price_currency: Mapped[str | None] = mapped_column(String(3))  # como cotiza: GBp (peniques)
    financial_currency: Mapped[str | None] = mapped_column(String(3))  # divisa de las cuentas
    sector: Mapped[str | None] = mapped_column(String(128), index=True)
    industry: Mapped[str | None] = mapped_column(String(128))
    # general, utilities, reit, financials, cyclical (reglas de sostenibilidad por sector)
    sector_group: Mapped[str | None] = mapped_column(String(16))
    # Índices o listas de origen por los que el valor entró en el universo (SP500, STOXX600, manual…)
    universes: Mapped[list[str]] = mapped_column(JSON, default=list)
    active: Mapped[bool] = mapped_column(server_default=true())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Quote(Base):
    """Última cotización conocida (una fila por valor, se sobrescribe en cada refresco)."""

    __tablename__ = "quotes"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), primary_key=True
    )
    price: Mapped[float | None] = mapped_column(Double)
    previous_close: Mapped[float | None] = mapped_column(Double)
    as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PriceHistory(Base):
    """Cierres semanales (10 años) para la banda de yield, el PER histórico y los gráficos."""

    __tablename__ = "price_history"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    close: Mapped[float] = mapped_column(Double)


class Fundamentals(Base):
    """Instantánea de los datos del proveedor (Yahoo `info`), refrescada a diario."""

    __tablename__ = "fundamentals"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), primary_key=True
    )
    market_cap: Mapped[float | None] = mapped_column(Double)
    market_cap_eur: Mapped[float | None] = mapped_column(Double, index=True)
    eps_ttm: Mapped[float | None] = mapped_column(Double)
    eps_forward: Mapped[float | None] = mapped_column(Double)
    pe_ttm: Mapped[float | None] = mapped_column(Double)
    pe_forward: Mapped[float | None] = mapped_column(Double)
    price_to_book: Mapped[float | None] = mapped_column(Double)
    ev_to_ebitda: Mapped[float | None] = mapped_column(Double)
    dividend_yield: Mapped[float | None] = mapped_column(Double)
    dividend_rate: Mapped[float | None] = mapped_column(Double)
    payout_ratio: Mapped[float | None] = mapped_column(Double)
    five_year_avg_dividend_yield: Mapped[float | None] = mapped_column(Double)
    roe: Mapped[float | None] = mapped_column(Double)
    profit_margin: Mapped[float | None] = mapped_column(Double)
    revenue_growth: Mapped[float | None] = mapped_column(Double)
    earnings_growth: Mapped[float | None] = mapped_column(Double)
    debt_to_equity: Mapped[float | None] = mapped_column(Double)
    beta: Mapped[float | None] = mapped_column(Double)
    week52_high: Mapped[float | None] = mapped_column(Double)
    week52_low: Mapped[float | None] = mapped_column(Double)
    ma200: Mapped[float | None] = mapped_column(Double)
    target_mean_price: Mapped[float | None] = mapped_column(Double)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class FinancialsAnnual(Base):
    """Cuentas anuales resumidas, en `Security.financial_currency`."""

    __tablename__ = "financials_annual"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), primary_key=True
    )
    period_end: Mapped[date] = mapped_column(Date, primary_key=True)
    revenue: Mapped[float | None] = mapped_column(Double)
    net_income: Mapped[float | None] = mapped_column(Double)
    eps: Mapped[float | None] = mapped_column(Double)
    operating_cashflow: Mapped[float | None] = mapped_column(Double)
    capex: Mapped[float | None] = mapped_column(Double)
    free_cashflow: Mapped[float | None] = mapped_column(Double)
    dividends_paid: Mapped[float | None] = mapped_column(Double)  # positivo
    shares: Mapped[float | None] = mapped_column(Double)


class DividendEvent(Base):
    """Dividendo por acción pagado por la empresa (fecha ex-dividendo), según el proveedor."""

    __tablename__ = "dividend_events"
    __table_args__ = (UniqueConstraint("security_id", "ex_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="CASCADE"))
    ex_date: Mapped[date] = mapped_column(Date)
    pay_date: Mapped[date | None] = mapped_column(Date)
    amount: Mapped[float] = mapped_column(Double)


class DividendDate(Base):
    """Fechas ex y de pago de un dividendo anunciado, según el calendario del proveedor (que no
    da el importe). Se guardan para no perderlas: Yahoo solo publica el próximo pago."""

    __tablename__ = "dividend_dates"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), primary_key=True
    )
    ex_date: Mapped[date] = mapped_column(Date, primary_key=True)
    pay_date: Mapped[date] = mapped_column(Date)


class Valuation(Base):
    """Análisis de dividendo y valoración, recalculado cada noche (docs/valoracion.md).

    Solo contiene valores que no dependen del precio del día; la yield actual, la rentabilidad
    total esperada y el semáforo se calculan en la consulta con la última cotización.
    """

    __tablename__ = "valuations"

    security_id: Mapped[int] = mapped_column(
        ForeignKey("securities.id", ondelete="CASCADE"), primary_key=True
    )
    dividend_ttm: Mapped[float | None] = mapped_column(Double)
    dividend_forward: Mapped[float | None] = mapped_column(Double)
    dividend_last_year: Mapped[float | None] = mapped_column(Double)
    dgr_5y: Mapped[float | None] = mapped_column(Double)
    dgr_10y: Mapped[float | None] = mapped_column(Double)
    growth_used: Mapped[float | None] = mapped_column(Double)
    years_no_cut: Mapped[int | None] = mapped_column()
    years_growth: Mapped[int | None] = mapped_column()
    yield_avg_5y: Mapped[float | None] = mapped_column(Double)
    yield_p80_5y: Mapped[float | None] = mapped_column(Double)
    yield_avg_10y: Mapped[float | None] = mapped_column(Double)
    yield_p80_10y: Mapped[float | None] = mapped_column(Double)
    pe_avg: Mapped[float | None] = mapped_column(Double)
    pe_years: Mapped[int | None] = mapped_column()
    payout_fcf: Mapped[float | None] = mapped_column(Double)
    payout_ocf: Mapped[float | None] = mapped_column(Double)
    fv_yield: Mapped[float | None] = mapped_column(Double)
    buy_yield: Mapped[float | None] = mapped_column(Double)
    fv_pe: Mapped[float | None] = mapped_column(Double)
    fv_chowder: Mapped[float | None] = mapped_column(Double)
    chowder_threshold: Mapped[float | None] = mapped_column(Double)
    fv_gordon: Mapped[float | None] = mapped_column(Double)
    max_price_target: Mapped[float | None] = mapped_column(Double)
    fair_value: Mapped[float | None] = mapped_column(Double)
    buy_price: Mapped[float | None] = mapped_column(Double)
    quality_ok: Mapped[bool | None] = mapped_column()
    flags: Mapped[list[str]] = mapped_column(JSON, default=list)
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class FxRate(Base):
    """Tipo de cambio diario: 1 unidad de `currency` = `rate_to_base` unidades de la divisa base."""

    __tablename__ = "fx_rates"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    currency: Mapped[str] = mapped_column(String(3), primary_key=True)
    rate_to_base: Mapped[float] = mapped_column(Double)


# --- Lista de seguimiento (nivel 2) -----------------------------------------------


class WatchlistItem(Base):
    """Valor en seguimiento de un usuario. `user_id` es NULL solo en las filas anteriores a las
    cuentas: las adopta el primer usuario que se registra."""

    __tablename__ = "watchlist"
    __table_args__ = (UniqueConstraint("user_id", "security_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="CASCADE"))
    notes: Mapped[str | None] = mapped_column(Text)
    # Sustituyen a los valores globales de configuración para este valor
    margin_of_safety: Mapped[float | None] = mapped_column(Double)
    target_total_return: Mapped[float | None] = mapped_column(Double)
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --- Cartera ---------------------------------------------------------------------
# Importes en EUR salvo que se indique. La posición se calcula a partir de las operaciones
# (app/portfolio.py); las posiciones importadas a mano son una compra con `source="import"`.


class Transaction(Base):
    """Compra, venta o entrega de acciones liberadas (`bonus`: dividendo en acciones)."""

    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint("kind IN ('buy', 'sell', 'bonus')", name="kind"),
        CheckConstraint("quantity > 0", name="quantity_positive"),
        UniqueConstraint("user_id", "external_id"),
        Index(None, "user_id", "security_id", "trade_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="RESTRICT"))
    kind: Mapped[str] = mapped_column(String(8))
    trade_date: Mapped[date] = mapped_column(Date)
    quantity: Mapped[Decimal] = mapped_column(Money)
    price: Mapped[Decimal | None] = mapped_column(Money)  # en la divisa de la operación
    currency: Mapped[str] = mapped_column(String(3))
    # Tipo de cambio aplicado por el bróker (1 unidad de `currency` = fx_rate EUR)
    fx_rate: Mapped[Decimal] = mapped_column(Numeric(20, 10), server_default="1")
    fees: Mapped[Decimal] = mapped_column(Money, server_default="0")  # comisiones, en EUR
    # Compra: lo pagado incluyendo comisiones. Venta: lo cobrado ya descontadas las comisiones.
    total_eur: Mapped[Decimal] = mapped_column(Money)
    source: Mapped[str] = mapped_column(String(10), server_default="manual")  # manual|import|pdf
    external_id: Mapped[str | None] = mapped_column(String(64))  # hash del PDF: evita duplicados
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DividendPayment(Base):
    """Dividendo cobrado por un usuario. Bruto y retenciones, en la divisa del dividendo."""

    __tablename__ = "dividend_payments"
    __table_args__ = (
        UniqueConstraint("user_id", "external_id"),
        Index(None, "user_id", "pay_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="RESTRICT"))
    ex_date: Mapped[date | None] = mapped_column(Date)
    pay_date: Mapped[date] = mapped_column(Date)
    shares: Mapped[Decimal] = mapped_column(Money)
    per_share: Mapped[Decimal | None] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(String(3))
    gross: Mapped[Decimal] = mapped_column(Money)
    withholding_origin: Mapped[Decimal] = mapped_column(Money, server_default="0")
    withholding_domestic: Mapped[Decimal] = mapped_column(Money, server_default="0")
    withholding_rate: Mapped[Decimal | None] = mapped_column(Numeric(8, 4))  # 0.19 = 19 %
    fees: Mapped[Decimal] = mapped_column(Money, server_default="0")  # gastos e impuestos
    fx_rate: Mapped[Decimal] = mapped_column(Numeric(20, 10), server_default="1")
    net_base: Mapped[Decimal] = mapped_column(Money)  # neto abonado en EUR
    source: Mapped[str] = mapped_column(String(10), server_default="manual")
    external_id: Mapped[str | None] = mapped_column(String(64))
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Contribution(Base):
    """Dinero aportado a la cartera (a mano): inicial, DCA mensual o ajuste (+/-).

    Es independiente de las operaciones: ni se recalcula con ellas ni al borrar una posición.
    """

    __tablename__ = "contributions"
    __table_args__ = (
        UniqueConstraint("user_id", "external_id"),
        CheckConstraint("kind IN ('initial', 'dca', 'adjust')", name="kind"),
        Index(None, "user_id", "day"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    day: Mapped[date] = mapped_column(Date)
    amount: Mapped[Decimal] = mapped_column(Money)  # EUR; negativo = retirada o corrección
    kind: Mapped[str] = mapped_column(String(8))  # initial|dca|adjust
    external_id: Mapped[str | None] = mapped_column(String(64))  # «dca:2026-03»
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DcaPlan(Base):
    """Aportación mensual automática de un usuario (genera filas `Contribution` de tipo dca)."""

    __tablename__ = "dca_plans"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    amount: Mapped[Decimal] = mapped_column(Money)
    day: Mapped[int]  # día del mes, 1-28
    start_date: Mapped[date] = mapped_column(Date)
    active: Mapped[bool] = mapped_column(server_default=true())
    applied_through: Mapped[date | None] = mapped_column(Date)  # último mes ya generado


class PortfolioSnapshot(Base):
    """Foto diaria de lo aportado frente al valor de la cartera (para ver la evolución)."""

    __tablename__ = "portfolio_snapshots"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    invested: Mapped[Decimal] = mapped_column(Money)
    value: Mapped[Decimal] = mapped_column(Money)


class PendingDocument(Base):
    """PDF leído del buzón cuyo ISIN aún no corresponde a ningún valor: espera a que el usuario
    indique el ticker; entonces se procesa solo."""

    __tablename__ = "pending_documents"
    __table_args__ = (UniqueConstraint("user_id", "sha256"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    isin: Mapped[str] = mapped_column(String(12), index=True)
    name: Mapped[str | None] = mapped_column(String(255))
    filename: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64))
    data: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CostAdjustment(Base):
    """Corrección manual del coste de una posición (editar el precio medio).

    Desde `day`, el coste de las acciones en cartera pasa a ser `avg_eur` × acciones (y lo
    invertido en el valor se corrige por la diferencia), sin tocar las operaciones. Se puede
    borrar para deshacerla.
    """

    __tablename__ = "cost_adjustments"
    __table_args__ = (Index(None, "user_id", "security_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    security_id: Mapped[int] = mapped_column(ForeignKey("securities.id", ondelete="RESTRICT"))
    day: Mapped[date] = mapped_column(Date)
    avg_eur: Mapped[Decimal] = mapped_column(Money)  # precio medio fijado, EUR por acción
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# --- Conector de Claude (servidor MCP) ---------------------------------------------
# Claude (claude.ai, app de escritorio y móvil, Claude Code) se conecta a /mcp con OAuth 2.1
# (registro dinámico de cliente + PKCE) o con una clave personal fija. Solo se guardan hashes.


class OAuthClient(Base):
    """Cliente OAuth: el que Claude registra solo (registro dinámico) o uno creado con la CLI."""

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # None = cliente público (PKCE sin secreto), como el que registra claude.ai
    secret_hash: Mapped[str | None] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    redirect_uris: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OAuthCode(Base):
    """Código de autorización de un solo uso (10 minutos)."""

    __tablename__ = "oauth_codes"

    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        ForeignKey("oauth_clients.client_id", ondelete="CASCADE")
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    redirect_uri: Mapped[str] = mapped_column(Text)
    code_challenge: Mapped[str] = mapped_column(String(128))
    resource: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class McpToken(Base):
    """Token de acceso al servidor MCP: access y refresh de OAuth, o clave personal (`key`)."""

    __tablename__ = "mcp_tokens"
    __table_args__ = (
        CheckConstraint("kind IN ('access', 'refresh', 'key')", name="kind"),
        Index(None, "user_id", "kind"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    client_id: Mapped[str | None] = mapped_column(
        ForeignKey("oauth_clients.client_id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str | None] = mapped_column(String(100))  # claves personales
    prefix: Mapped[str | None] = mapped_column(String(16))  # inicio de la clave, para reconocerla
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Refresh ya cambiado por otro: se admite unos segundos más (peticiones simultáneas)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class McpCall(Base):
    """Historial: cada herramienta que Claude ha usado, con sus argumentos."""

    __tablename__ = "mcp_calls"
    __table_args__ = (Index(None, "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    client: Mapped[str | None] = mapped_column(String(200))
    tool: Mapped[str] = mapped_column(String(64))
    arguments: Mapped[dict] = mapped_column(JSON, default=dict)
    ok: Mapped[bool] = mapped_column()
    error: Mapped[str | None] = mapped_column(Text)
    result_chars: Mapped[int] = mapped_column(default=0)
    duration_ms: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AiNote(Base):
    """Análisis o conclusión que Claude guarda (herramienta `guardar_analisis`)."""

    __tablename__ = "ai_notes"
    __table_args__ = (Index(None, "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    security_id: Mapped[int | None] = mapped_column(
        ForeignKey("securities.id", ondelete="SET NULL"), index=True
    )
    title: Mapped[str] = mapped_column(String(200))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
