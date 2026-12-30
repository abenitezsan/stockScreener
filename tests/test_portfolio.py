"""Cartera: lectura de PDFs de HeyTrade, posiciones, dividendos, proyección y páginas."""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app import heytrade, portfolio
from tests.test_auth import register

FIXTURES = Path(__file__).parent / "fixtures" / "heytrade"
D = Decimal


def text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


# --- Lectura de PDFs (texto de plantillas reales, sin datos personales) -----------------


def test_parse_buy_usd():
    doc = heytrade.parse_trade(text("buy.txt"))
    assert (doc.kind, doc.isin, doc.currency) == ("buy", "US7561091049", "USD")
    assert doc.trade_date == date(2026, 9, 25)
    assert (doc.quantity, doc.price) == (D(11), D("55.3950"))
    assert doc.fx_rate == D("0.87728")
    assert doc.fees == D("2.54")  # 2,00 de ejecución + 0,54 de cambio
    assert doc.total_eur == D("537.11")


def test_parse_dividend_national():
    doc = heytrade.parse_dividend(text("dividend_es.txt"))
    assert (doc.isin, doc.currency, doc.shares) == ("ES0112501012", "EUR", D(54))
    assert (doc.gross, doc.net, doc.net_base) == (D("12.42"), D("10.06"), D("10.06"))
    assert doc.withholding_domestic == D("2.36") and doc.withholding_origin == 0
    assert doc.withholding_rate == D("0.19")
    assert (doc.ex_date, doc.pay_date) == (date(2026, 9, 29), date(2026, 10, 1))


def test_parse_sell_assumes_same_fields():
    doc = heytrade.parse_trade(text("sell_synthetic.txt"))
    assert doc.kind == "sell" and doc.total_eur == D("537.11")


def test_parse_foreign_dividend_origin_withholding():
    doc = heytrade.parse_dividend(text("dividend_us_synthetic.txt"))
    assert doc.withholding_origin == D("1.86") and doc.withholding_domestic == 0
    assert doc.currency == "USD" and doc.fx_rate is None and doc.net_base is None


def test_parse_foreign_dividend_with_fx_and_domestic_withholding():
    doc = heytrade.parse_dividend(text("dividend_us_eur.txt"))
    assert (doc.currency, doc.shares, doc.gross) == ("USD", D(42), D("11.40"))
    assert doc.withholding_origin == D("1.71")
    assert doc.withholding_domestic == D("1.84")  # 1,64 EUR pasados a USD
    assert doc.net_base == D("6.99") and doc.fx_rate == D("0.890309")
    assert doc.withholding_rate == D("0.15")
    assert (doc.ex_date, doc.pay_date) == (date(2026, 9, 30), date(2026, 10, 16))


def test_parse_errors():
    with pytest.raises(heytrade.ParseError):
        heytrade.pdf_text(b"no soy un pdf")
    with pytest.raises(heytrade.ParseError, match="ISIN"):
        heytrade.parse_trade(text("buy.txt").replace("US7561091049", "XX"))
    with pytest.raises(heytrade.ParseError, match="no cuadran"):
        heytrade.parse_dividend(text("dividend_es.txt").replace("10,06 EUR", "99,06 EUR"))
    with pytest.raises(heytrade.ParseError, match="Falta"):
        heytrade.parse_trade(text("buy.txt").replace("Cantidad", "Otra cosa"))
    assert heytrade.parse_number("1.234,56") == D("1234.56")
    assert heytrade.parse_number("19,00%") == D("19.00")
    with pytest.raises(heytrade.ParseError):
        heytrade.parse_number("NaN")


# --- Cartera con la app y la base de pruebas ------------------------------------------------


def _db():
    from app.db import SessionLocal

    return SessionLocal()


def _user(client, email):
    from sqlalchemy import select

    from app import auth
    from app.models import User

    auth._failures.clear()  # el límite de altas es por IP y todos los tests comparten la suya
    client.cookies.clear()
    register(client, email)
    with _db() as s:
        return s.scalar(select(User).where(User.email == email))


def _sec(session, symbol):
    from sqlalchemy import select

    from app.models import Security

    return session.scalar(select(Security).where(Security.symbol == symbol))


def test_portfolio_requires_login(anon):
    r = anon.get("/portfolio", follow_redirects=False)
    assert r.status_code == 303 and "/login" in r.headers["location"]
    assert anon.post("/portfolio/positions", data={"text": "AAA;1;1"}).status_code in (200, 303)


def test_position_math_and_isolation(client):
    user = _user(client, "calc@example.com")
    other = _user(client, "otro-calc@example.com")
    with _db() as s:
        aaa = _sec(s, "AAA")  # USD
        add = portfolio.add_transaction
        add(
            s,
            user.id,
            aaa,
            kind="buy",
            trade_date=date(2026, 1, 5),
            quantity=D(10),
            total_eur=D(500),
            price=D(60),
            currency="USD",
            fx_rate=D("0.85"),
            fees=D(2),
        )
        add(
            s,
            user.id,
            aaa,
            kind="buy",
            trade_date=date(2026, 2, 5),
            quantity=D(10),
            total_eur=D(700),
        )
        # coste medio 60 €; vender 5 por 400 € realiza 400 - 300 = 100 €
        add(
            s,
            user.id,
            aaa,
            kind="sell",
            trade_date=date(2026, 3, 5),
            quantity=D(5),
            total_eur=D(400),
        )
        with pytest.raises(portfolio.PortfolioError, match="más acciones"):
            add(
                s,
                user.id,
                aaa,
                kind="sell",
                trade_date=date(2026, 3, 6),
                quantity=D(100),
                total_eur=D(1),
            )
        (pos,) = portfolio.positions(s, user.id)
        assert pos.shares == 15 and pos.cost_eur == D(900) and pos.avg_cost_eur == 60
        assert pos.realized_eur == D(100) and pos.invested_eur == D(1200)
        assert pos.value_eur and pos.fx
        assert pos.unrealized_eur == pytest.approx(pos.value_eur - 900)
        assert pos.total_return_eur == pytest.approx(pos.unrealized_eur + 100)
        assert portfolio.positions(s, other.id) == []  # cada usuario ve lo suyo
        # no se puede borrar la compra de la que depende la venta
        summary = portfolio.summarize([pos])
        assert summary.cost_eur == 900 and summary.value_eur == pytest.approx(pos.value_eur)


def test_dividends_projection_and_tax(client):
    user = _user(client, "div@example.com")
    with _db() as s:
        bbb = _sec(s, "BBB.MC")  # EUR, paga 2 veces al año (ene y jul)
        portfolio.add_transaction(
            s,
            user.id,
            bbb,
            kind="buy",
            trade_date=date(2026, 1, 5),
            quantity=D(100),
            total_eur=D(1800),
        )
        doc = heytrade.parse_dividend(text("dividend_es.txt"))
        doc.isin = "ES0000000000"
        doc.external_id = "abc"
        portfolio.add_dividend(s, user.id, bbb, doc, "pdf")
        with pytest.raises(portfolio.DuplicateError):
            portfolio.add_dividend(s, user.id, bbb, doc, "pdf")
        (pos,) = portfolio.positions(s, user.id)
        assert pos.dividends_gross_eur == D("12.42") and pos.dividends_net_eur == D("10.06")
        assert pos.annual_dividend_ps and pos.annual_dividend_eur
        assert pos.yoc == pytest.approx(pos.annual_dividend_eur / 1800)
        assert pos.last_dividend and pos.last_dividend.amount > 0
        proj = portfolio.project_dividends(s, [pos])
        assert len(proj.months) == 12 and proj.total_eur == pytest.approx(
            pos.annual_dividend_eur, rel=0.01
        )
        assert sum(1 for *_, amount in proj.months if amount > 0) == 2  # dos pagos al año
        (year,) = portfolio.tax_summary(s, user.id)
        assert year.year == 2026 and year.domestic_eur == pytest.approx(2.36)
        assert year.net_eur == pytest.approx(10.06) and year.origin_eur == 0


def test_record_pdf_flow(client, monkeypatch):
    user = _user(client, "pdf@example.com")
    docs = {
        b"buy": heytrade.parse_trade(text("buy.txt")),
        b"div": heytrade.parse_dividend(text("dividend_us_synthetic.txt")),
    }
    for key, doc in docs.items():
        doc.external_id = key.decode()
    monkeypatch.setattr(heytrade, "parse_pdf", lambda data: docs[data])
    with _db() as s:
        first = portfolio.record_pdf(s, user.id, "a.pdf", b"buy")
        assert first.status == "unknown_isin" and first.isin == "US7561091049"
        with pytest.raises(portfolio.PortfolioError):
            portfolio.assign_isin(s, "nonsense", "AAA")
        portfolio.assign_isin(s, "US7561091049", "AAA")
        assert portfolio.record_pdf(s, user.id, "a.pdf", b"buy").status == "ok"
        assert portfolio.record_pdf(s, user.id, "a.pdf", b"buy").status == "duplicate"
        assert portfolio.record_pdf(s, user.id, "b.pdf", b"div").status == "ok"
        (pos,) = portfolio.positions(s, user.id)
        assert pos.shares == 11 and pos.cost_eur == D("537.11")
        # el PDF no trae cambio USD→EUR: se usa el último conocido
        assert pos.dividends_gross_eur == pytest.approx(D("12.42") * D(str(pos.fx)), rel=D("1e-6"))
        assert pos.dividends_net_eur == pytest.approx(D("10.56") * D(str(pos.fx)), abs=D("0.01"))


def test_parse_equiparacion():
    doc = heytrade.parse_event(text("equiparacion.txt"))
    assert (doc.isin, doc.origin_isin) == ("ES0184262212", "ES0184262063")
    assert (doc.quantity, doc.delivery_date) == (D(1), date(2026, 12, 23))
    with pytest.raises(heytrade.ParseError, match="aún no admitido"):
        heytrade.parse_event(text("equiparacion.txt").replace("Equiparación", "Canje"))
    with pytest.raises(heytrade.ParseError, match="1 a 1"):
        heytrade.parse_event(
            text("equiparacion.txt").replace("a recibir                    1", "a recibir  2")
        )


def test_bonus_shares_from_pdf(client, monkeypatch):
    from sqlalchemy import select

    from app.models import DividendEvent, DividendPayment, PriceHistory, Transaction

    user = _user(client, "liberadas@example.com")
    doc = heytrade.parse_event(text("equiparacion.txt"))
    doc.external_id = "equiparacion"
    doc.delivery_date = date(2026, 3, 1)
    monkeypatch.setattr(heytrade, "parse_pdf", lambda data: doc)
    asked, closes = [], [(date(2026, 2, 27), 53.9)]

    class Provider:
        def get_close(self, symbol, day):
            asked.append((symbol, day))
            return closes[0]  # IndexError si está vacía: el proveedor falla

    monkeypatch.setattr(portfolio, "get_provider", Provider)
    with _db() as s:
        bbb = _sec(s, "BBB.MC")
        previous, bbb.isin = bbb.isin, doc.isin
        event = DividendEvent(security_id=bbb.id, ex_date=date(2026, 2, 27), amount=1.434)
        s.add(event)
        s.commit()
        event_id = event.id
        try:
            r = portfolio.record_pdf(s, user.id, "e.pdf", b"x")
            assert r.status == "error" and "Falta importar" in r.message
            portfolio.add_transaction(
                s,
                user.id,
                bbb,
                kind="buy",
                trade_date=date(2026, 1, 5),
                quantity=D(38),
                total_eur=D("2042.12"),
            )
            assert portfolio.record_pdf(s, user.id, "e.pdf", b"x").status == "ok"
            assert portfolio.record_pdf(s, user.id, "e.pdf", b"x").status == "duplicate"
            (pos,) = portfolio.positions(s, user.id)
            # Al precio del día de entrega: es coste y a la vez dividendo, sin retención
            assert asked == [("BBB.MC", date(2026, 3, 1))]
            assert pos.shares == 39 and pos.cost_eur == D("2096.02")
            assert pos.dividends_gross_eur == pos.dividends_net_eur == D("53.90")
            assert pos.tax_avg_cost_eur == pytest.approx(2042.12 / 39)
            assert portfolio.tax_summary(s, user.id) == []
            (year,) = portfolio.tax_summary(s, user.id, in_kind=True)
            assert year.gross_eur == pytest.approx(53.90)
            assert "Acciones liberadas" in client.get("/portfolio?tab=operaciones").text
            assert "Coste medio fiscal" in client.get("/portfolio?tab=fiscal").text
            assert client.get("/portfolio?tab=dividendos").status_code == 200

            # El valor estimado se corrige en los dos sitios a la vez
            tx = s.scalar(select(Transaction).where(Transaction.kind == "bonus"))
            url = f"/portfolio/transactions/{tx.id}"
            assert client.post(f"{url}/value", data={"value": "-1"}).status_code == 400
            r = client.post(f"{url}/value", data={"value": "53,80"}, follow_redirects=False)
            assert r.status_code == 303
            s.expire_all()
            (pos,) = portfolio.positions(s, user.id)
            assert pos.cost_eur == D("2095.92") and pos.dividends_gross_eur == D("53.80")

            # Borrar las acciones borra su dividendo, que no se puede borrar por separado
            pay = s.scalar(select(DividendPayment).where(DividendPayment.source == "scrip"))
            assert client.post(f"/portfolio/dividends/{pay.id}/delete").status_code == 400
            assert client.post(f"{url}/delete", follow_redirects=False).status_code == 303
            s.expire_all()
            (pos,) = portfolio.positions(s, user.id)
            assert pos.shares == 38 and pos.dividends_gross_eur == 0
            s.expunge_all()
            bbb = _sec(s, "BBB.MC")

            # Si el proveedor falla se usa el último cierre semanal anterior, y se avisa
            closes.clear()
            s.merge(PriceHistory(security_id=bbb.id, day=date(2026, 2, 27), close=50))
            s.commit()
            r = portfolio.record_pdf(s, user.id, "e.pdf", b"x")
            assert r.status == "ok" and "cierre semanal del 27/02/2026" in r.message
            (pos,) = portfolio.positions(s, user.id)
            assert pos.shares == 39 and pos.dividends_gross_eur == 50
            # Se pueden vender como cualquier otra acción
            portfolio.add_transaction(
                s,
                user.id,
                bbb,
                kind="sell",
                trade_date=date(2026, 4, 1),
                quantity=D(39),
                total_eur=D(2100),
            )
            assert portfolio.held_security_ids(s, user.id) == set()
        finally:
            event = s.get(DividendEvent, event_id)
            if event is not None:
                s.delete(event)
            bbb.isin = previous
            s.commit()


def test_bonus_shares_not_counted_twice(client, monkeypatch):
    """Si las acciones nuevas ya están en cartera con su ISIN provisional, no se suman otra vez."""
    user = _user(client, "provisional@example.com")
    doc = heytrade.parse_event(text("equiparacion.txt"))
    doc.delivery_date = date(2026, 3, 1)
    monkeypatch.setattr(heytrade, "parse_pdf", lambda data: doc)
    with _db() as s:
        aaa, bbb = _sec(s, "AAA"), _sec(s, "BBB.MC")
        previous = aaa.isin, bbb.isin
        aaa.isin, bbb.isin = doc.origin_isin, doc.isin
        s.commit()
        try:
            for sec in (aaa, bbb):
                portfolio.add_transaction(
                    s,
                    user.id,
                    sec,
                    kind="buy",
                    trade_date=date(2026, 1, 5),
                    quantity=D(1),
                    total_eur=D(10),
                )
            r = portfolio.record_pdf(s, user.id, "e.pdf", b"x")
            assert r.status == "error" and "ya están en tu cartera" in r.message
        finally:
            aaa.isin, bbb.isin = previous
            s.commit()


def test_fix_mistyped_ticker(client, monkeypatch):
    """Caso real: «0» (cero) en vez de «O» deja el cobro en otro valor y el pago, pendiente."""
    from datetime import timedelta

    from sqlalchemy import select

    from app.config import today
    from app.models import DividendEvent, DividendPayment, Security, WatchlistItem
    from tests.fake_provider import FakeProvider

    monkeypatch.setattr(portfolio, "get_provider", FakeProvider)
    user = _user(client, "ticker@example.com")
    isin, now = "US0000000002", today()
    with _db() as s:
        aaa = _sec(s, "AAA")
        previous = aaa.isin
        aaa_id = aaa.id
        event = DividendEvent(security_id=aaa.id, ex_date=now - timedelta(days=3), amount=0.5)
        wrong = Security(symbol="AA4", isin=isin, region="US", universes=["manual"])
        s.add_all([event, wrong])
        portfolio.add_transaction(
            s,
            user.id,
            aaa,
            kind="buy",
            trade_date=date(2026, 1, 5),
            quantity=D(42),
            total_eur=D(1900),
        )
        s.add_all([WatchlistItem(user_id=user.id, security_id=x) for x in (aaa.id, wrong.id)])
        portfolio.add_received_dividend(
            s,
            user.id,
            wrong,
            pay_date=now,
            ex_date=event.ex_date,
            shares=D(42),
            gross=D(21),
            currency="USD",
            source="pdf",
        )
        event_id, wrong_id = event.id, wrong.id

        def pending():
            s.expire_all()
            proj = portfolio.project_dividends(s, portfolio.positions(s, user.id))
            cal = portfolio.dividend_calendar(s, user.id, proj)
            return [
                i
                for m in cal.months
                for i in m.items
                if not i.paid and i.ex_date == now - timedelta(days=3)
            ]

        try:
            assert len(pending()) == 1  # cobrado en AA4 y a la vez pendiente en AAA
            page = client.get("/portfolio?tab=importar").text
            assert "Tickers sin datos en Yahoo" in page and "AA4" in page

            # Un ticker que Yahoo no conoce no se acepta, y no cambia nada
            bad = client.post("/portfolio/isin", data={"isin": isin, "symbol": "AA5"})
            assert bad.status_code == 400 and "Yahoo no da datos" in bad.text
            s.expire_all()
            assert _sec(s, "AA5") is None and s.get(Security, wrong_id).isin == isin

            ok = client.post("/portfolio/isin", data={"isin": isin, "symbol": "aaa"})
            assert ok.status_code == 200 and "han pasado a AAA" in ok.text
            assert "Tickers sin datos en Yahoo" not in ok.text
            assert pending() == []
            pays = s.scalars(select(DividendPayment).where(DividendPayment.user_id == user.id))
            assert [p.security_id for p in pays] == [aaa_id]
            follows = s.scalars(select(WatchlistItem).where(WatchlistItem.user_id == user.id))
            assert [w.security_id for w in follows] == [aaa_id]
            old = s.get(Security, wrong_id)
            assert old.isin is None and not old.active
            assert portfolio.find_security(s, isin).symbol == "AAA"

            # Un ISIN de un valor con datos no se puede mover
            taken = client.post("/portfolio/isin", data={"isin": isin, "symbol": "DDD"})
            assert taken.status_code == 400 and "ya está asignado a AAA" in taken.text
        finally:
            s.rollback()
            s.delete(s.get(DividendEvent, event_id))
            s.get(Security, aaa_id).isin = previous
            s.commit()


def test_security_dividend_calendar(client):
    """La ficha de un valor lista solo sus pagos: los pendientes y los ya cobrados."""
    from app.config import today

    user = _user(client, "ficha-div@example.com")
    with _db() as s:
        aaa, bbb = _sec(s, "AAA"), _sec(s, "BBB.MC")
        for sec in (aaa, bbb):
            portfolio.add_transaction(
                s,
                user.id,
                sec,
                kind="buy",
                trade_date=date(2026, 1, 5),
                quantity=D(10),
                total_eur=D(500),
            )

        def dividends():
            return portfolio.security_dividends(
                s, user.id, portfolio.position_for(s, user.id, aaa.id)
            )

        before = dividends()
        assert before.pending and before.received == []
        assert {i.security.symbol for i in before.pending} == {"AAA"}
        assert before.pending == sorted(before.pending, key=lambda i: i.pay_date)
        assert before.pending_eur == pytest.approx(sum(i.gross_eur for i in before.pending))

        # Al registrar el primer pago pasa de pendiente a cobrado
        first = before.pending[0]
        common = {"shares": D(10), "currency": "EUR"}
        portfolio.add_received_dividend(
            s,
            user.id,
            aaa,
            pay_date=today(),
            gross=D(4),
            ex_date=min(first.ex_date, today()),
            **common,
        )
        portfolio.add_received_dividend(
            s, user.id, aaa, pay_date=date(2026, 1, 6), gross=D(30), source="import", **common
        )
        after = dividends()
        assert [i.gross_eur for i in after.received] == [4] and after.imported_eur == 30
        assert len(after.pending) == len(before.pending) - (
            abs((first.pay_date - today()).days) <= portfolio.PAID_MATCH_DAYS
            or first.ex_date <= today()
        )
        page = client.get("/security/AAA").text
        assert "Dividendos pendientes" in page and "Cobro previsto" in page
        assert "importados con la posición" in page

        # Vendida del todo: quedan los cobros, sin pagos previstos
        portfolio.add_transaction(
            s,
            user.id,
            aaa,
            kind="sell",
            trade_date=today(),
            quantity=D(10),
            total_eur=D(600),
        )
        assert dividends().pending == [] and len(dividends().received) == 1
        page = client.get("/security/AAA").text
        assert "Dividendos pendientes" not in page and "Dividendos cobrados" in page
    # Sin sesión o sin el valor en cartera no aparece
    assert "Dividendos pendientes" not in client.get("/security/DDD").text


def test_pages_and_forms(client):
    _user(client, "web@example.com")
    r = client.post(
        "/portfolio/positions",
        data={"text": "AAA; 10; 50,5\nBBB.MC\t20\t18", "as_of": "2026-01-02"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    page = client.get("/portfolio").text
    assert "AAA" in page and "BBB.MC" in page and "Valor de la cartera" in page
    for tab in ("dividendos", "fiscal", "operaciones", "importar"):
        assert client.get(f"/portfolio?tab={tab}").status_code == 200
    bad = client.post("/portfolio/positions", data={"text": "ZZZ; 1; 1\nAAA; x; 1"})
    assert bad.status_code == 400 and "no está en el universo" in bad.text
    r = client.post(
        "/portfolio/transactions",
        data={
            "ident": "CCC.L",
            "kind": "buy",
            "trade_date": "2026-03-01",
            "quantity": "3",
            "price": "25",
            "fees": "1",
            "back": "https://evil.example/",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].endswith("tab=operaciones&done=op")
    r = client.post(
        "/portfolio/transactions",
        data={
            "ident": "AAA",
            "kind": "sell",
            "trade_date": "2026-03-01",
            "quantity": "999",
            "price": "25",
        },
    )
    assert r.status_code == 400 and "más acciones" in r.text
    ficha = client.get("/security/AAA").text
    assert "Mi posición" in ficha and "Coste medio" in ficha
    upload = client.post(
        "/portfolio/upload", files=[("files", ("x.pdf", b"%PDF-1.4 basura", "application/pdf"))]
    )
    assert upload.status_code == 200 and "✗" in upload.text
    assert client.post("/portfolio/upload").status_code in (400, 422)


def test_delete_guards(client):
    _user(client, "del@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50"})
    client.post(
        "/portfolio/transactions",
        data={
            "ident": "AAA",
            "kind": "sell",
            "trade_date": "2026-03-01",
            "quantity": "4",
            "price": "60",
        },
    )
    with _db() as s:
        from sqlalchemy import select

        from app.models import Transaction, User

        uid = s.scalar(select(User.id).where(User.email == "del@example.com"))
        buy = s.scalar(
            select(Transaction).where(Transaction.user_id == uid, Transaction.kind == "buy")
        )
        buy_id = buy.id
    # el alta importada lleva fecha de hoy y la venta es anterior: borrar la compra deja la venta sin base
    r = client.post(f"/portfolio/transactions/{buy_id}/delete", follow_redirects=False)
    assert r.status_code in (303, 400)
    other = _user(client, "ajeno@example.com")
    assert client.post(f"/portfolio/transactions/{buy_id}/delete").status_code == 404
    assert other.id != uid


def test_import_position_with_received_dividends(client):
    user = _user(client, "impdiv@example.com")
    r = client.post(
        "/portfolio/positions",
        data={"text": "BBB.MC; 100; 18; 25,50\nAAA; 10; 50", "as_of": "2026-01-02"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    with _db() as s:
        rows = {p.security.symbol: p for p in portfolio.positions(s, user.id)}
        bbb = rows["BBB.MC"]
        assert bbb.dividends_gross_eur == D("25.50") and bbb.dividends_net_eur == D("25.50")
        assert rows["AAA"].dividends_gross_eur == 0
        # cuenta en el total return, pero no en el resumen fiscal
        assert bbb.total_return_eur == pytest.approx(bbb.unrealized_eur + 25.5)
        assert portfolio.tax_summary(s, user.id) == []
        assert portfolio.imported_dividends_eur(s, user.id) == pytest.approx(25.5)
    assert "importados con la posición" in client.get("/portfolio?tab=dividendos").text
    assert "Importado" in client.get("/portfolio?tab=operaciones").text
    bad = client.post("/portfolio/positions", data={"text": "AAA; 1; 1; -3"})
    assert bad.status_code == 400
    lines, errors = portfolio.parse_positions(_db(), "AAA 1 2 3 4")
    assert not lines and errors


def test_manual_received_dividend(client):
    user = _user(client, "mandiv@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50", "as_of": "2026-01-02"})
    r = client.post(
        "/portfolio/dividends",
        data={
            "ident": "AAA",
            "pay_date": "2026-03-15",
            "shares": "10",
            "gross": "8,50",
            "withholding_origin": "1,28",
            "back": "/security/AAA",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and r.headers["location"].endswith("/security/AAA?done=op")
    with _db() as s:
        (pos,) = portfolio.positions(s, user.id)
        (year,) = portfolio.tax_summary(s, user.id)
        fx = D(str(pos.fx))
        assert pos.dividends_gross_eur == pytest.approx(D("8.50") * fx, rel=D("1e-6"))
        assert year.origin_eur == pytest.approx(float(D("1.28") * fx), rel=1e-6)
        assert year.net_eur == pytest.approx(float(D("7.22") * fx), abs=0.01)
    dup = client.post(
        "/portfolio/dividends",
        data={
            "ident": "AAA",
            "pay_date": "2026-03-15",
            "shares": "10",
            "gross": "8,50",
            "withholding_origin": "1,28",
        },
    )
    assert dup.status_code == 400 and "igual" in dup.text
    for data in (
        {"gross": "1", "withholding_origin": "5"},
        {"pay_date": "2999-01-01"},
        {"ident": "NOPE"},
    ):
        body = {"ident": "AAA", "pay_date": "2026-04-01", "shares": "10", "gross": "2", **data}
        assert client.post("/portfolio/dividends", data=body).status_code == 400
    assert "Mi posición" in client.get("/security/AAA").text


def test_manual_dividend(client):
    user = _user(client, "mdiv@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50", "as_of": "2026-01-02"})
    data = {
        "ident": "AAA",
        "pay_date": "2026-03-01",
        "shares": "10",
        "gross": "12,50",
        "withholding_origin": "1,50",
        "fx_rate": "",
    }
    r = client.post("/portfolio/dividends", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].endswith("tab=operaciones&done=op")
    dup = client.post("/portfolio/dividends", data=data)
    assert dup.status_code == 400 and "Ya hay un dividendo igual" in dup.text
    bad = client.post("/portfolio/dividends", data={**data, "gross": "x", "pay_date": "2026-03-02"})
    assert bad.status_code == 400
    over = client.post(
        "/portfolio/dividends", data={**data, "withholding_origin": "99", "pay_date": "2026-03-03"}
    )
    assert over.status_code == 400 and "no pueden superar el bruto" in over.text
    unknown = client.post("/portfolio/dividends", data={**data, "ident": "NOPE"})
    assert unknown.status_code == 400 and "no está en el universo" in unknown.text
    with _db() as s:
        pos = portfolio.position_for(s, user.id, _sec(s, "AAA").id)
        assert pos.dividends_net_eur > 0
        assert pos.dividends_net_eur < pos.dividends_gross_eur
    assert "AAA" in client.get("/portfolio?tab=operaciones").text
    assert client.get("/portfolio?tab=importar").status_code == 200
    assert "Añadir dividendo cobrado" in client.get("/security/AAA").text
    # el listado no lleva acciones: están en el detalle de la posición
    listing = client.get("/portfolio?tab=posiciones").text
    assert "Eliminar posición" not in listing and "Cargar histórico" not in listing
    assert "/security/AAA" in listing
    detail = client.get("/security/AAA").text
    for action in (
        "Añadir dividendo cobrado",
        "Cargar histórico de dividendos",
        "Eliminar posición",
    ):
        assert action in detail
    back = "/security/AAA"
    data = {"ident": "AAA", "pay_date": "2026-04-01", "shares": "10", "back": back}
    ok = client.post("/portfolio/dividends", data={**data, "gross": "5"}, follow_redirects=False)
    assert ok.status_code == 303 and ok.headers["location"].endswith("/security/AAA?done=op")
    # los errores se muestran en la propia ficha
    bad = client.post("/portfolio/dividends", data={**data, "gross": "x"})
    assert bad.status_code == 400 and "Mi posición" in bad.text and "no es un número" in bad.text
    hist = client.post(
        "/portfolio/dividends/history",
        data={"ident": "AAA", "back": back, "text": "10/04/2026; 10; 5\n11/04/2026; 10; 5"},
    )
    assert hist.status_code == 200 and "2 dividendos cargados" in hist.text
    assert "Mi posición" in hist.text


def test_history_delete_position_and_contributions(client):
    from sqlalchemy import select

    from app import auth
    from app.models import Contribution, DividendPayment, Transaction

    auth._failures.clear()  # el alta de usuarios cuenta intentos por IP
    user = _user(client, "hist@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50", "as_of": "2026-01-02"})
    # histórico de dividendos de golpe: todo o nada, repetidos saltados
    hist = {"ident": "AAA", "back": "/portfolio?tab=posiciones", "currency": "EUR"}
    text = "fecha;a;b\n15/01/2026; 10; 5,00; 0,95\n2026-02-15; 10; 5,00\n# comentario\n15/03/2026; 10; 5"
    r = client.post("/portfolio/dividends/history", data={**hist, "text": text})
    assert r.status_code == 200 and "3 dividendos cargados" in r.text
    again = client.post(
        "/portfolio/dividends/history", data={**hist, "text": "15/01/2026; 10; 5,00"}
    )
    assert "ya existían" in again.text
    bad = client.post(
        "/portfolio/dividends/history", data={**hist, "text": "15/04/2026; 10; 5\nxx; 10; 5"}
    )
    assert bad.status_code == 400 and "Línea 2" in bad.text
    with _db() as s:
        assert (
            len(s.scalars(select(DividendPayment).where(DividendPayment.user_id == user.id)).all())
            == 3
        )
    # aportaciones: inicial, ajuste negativo y DCA con meses atrasados
    ok = client.post(
        "/portfolio/contributions",
        data={"kind": "initial", "day": "2026-01-02", "amount": "5.000"},
        follow_redirects=False,
    )
    assert ok.status_code == 303
    client.post(
        "/portfolio/contributions", data={"kind": "adjust", "day": "2026-02-01", "amount": "-200"}
    )
    assert (
        client.post(
            "/portfolio/contributions", data={"kind": "adjust", "day": "2026-02-01", "amount": "0"}
        ).status_code
        == 400
    )
    r = client.post(
        "/portfolio/dca",
        data={"amount": "100", "day": "1", "start_date": "2026-08-01", "active": "1"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    page = client.get("/portfolio?tab=aportaciones").text
    assert "DCA mensual" in page and "Valor vs aportado" in page
    with _db() as s:
        from app.config import today

        n_dca = len(
            s.scalars(
                select(Contribution).where(
                    Contribution.user_id == user.id, Contribution.kind == "dca"
                )
            ).all()
        )
        assert n_dca >= 2  # ago, sep, oct... según la fecha actual
        total = portfolio.invested_total(s, user.id, today())
        assert total == D("4800") + 100 * n_dca
        assert portfolio.take_snapshot(s, user.id) is not None
    # borrar un mes DCA no lo regenera
    with _db() as s:
        row = s.scalar(
            select(Contribution).where(Contribution.user_id == user.id, Contribution.kind == "dca")
        )
        rid = row.id
    client.post(f"/portfolio/contributions/{rid}/delete")
    client.get("/portfolio?tab=aportaciones")
    with _db() as s:
        assert s.get(Contribution, rid) is None
    # eliminar la posición entera: sin recálculo, conserva dividendos si se pide y lo aportado
    with _db() as s:
        sid = _sec(s, "AAA").id
    r = client.post(
        f"/portfolio/securities/{sid}/delete", data={"keep_dividends": "1"}, follow_redirects=False
    )
    assert r.status_code == 303 and "done=pos" in r.headers["location"]
    with _db() as s:
        assert not s.scalars(select(Transaction).where(Transaction.user_id == user.id)).all()
        assert (
            len(s.scalars(select(DividendPayment).where(DividendPayment.user_id == user.id)).all())
            == 3
        )
        assert portfolio.invested_total(s, user.id) > 0
    client.post(f"/portfolio/securities/{sid}/delete")
    with _db() as s:
        assert not s.scalars(
            select(DividendPayment).where(DividendPayment.user_id == user.id)
        ).all()
    assert client.post("/portfolio/securities/999999/delete").status_code == 404


def test_trades_never_change_contributed_money(client):
    """Compras, ventas, dividendos y borrar posiciones no tocan lo aportado: solo las aportaciones."""
    from sqlalchemy import select

    from app import auth
    from app.config import today
    from app.models import Contribution

    auth._failures.clear()
    user = _user(client, "regla@example.com")
    client.post(
        "/portfolio/contributions",
        data={"kind": "initial", "day": "2026-01-02", "amount": "1000"},
    )

    def state():
        with _db() as s:
            rows = s.scalars(select(Contribution).where(Contribution.user_id == user.id)).all()
            snap = portfolio.take_snapshot(s, user.id)
            return portfolio.invested_total(s, user.id, today()), len(rows), snap.invested

    assert state() == (D("1000"), 1, D("1000"))
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50", "as_of": "2026-01-02"})
    buy = {
        "ident": "AAA",
        "kind": "buy",
        "trade_date": "2026-02-01",
        "quantity": "5",
        "price": "20",
    }
    client.post("/portfolio/transactions", data=buy)
    client.post("/portfolio/transactions", data={**buy, "kind": "sell", "trade_date": "2026-03-01"})
    client.post(
        "/portfolio/dividends",
        data={"ident": "AAA", "pay_date": "2026-03-02", "shares": "10", "gross": "30"},
    )
    assert state() == (D("1000"), 1, D("1000"))
    with _db() as s:
        sid = _sec(s, "AAA").id
    client.post(f"/portfolio/securities/{sid}/delete")
    assert state() == (D("1000"), 1, D("1000"))
    client.post(
        "/portfolio/contributions", data={"kind": "adjust", "day": "2026-04-01", "amount": "-250"}
    )
    assert state()[0] == D("750")


def test_dividend_calendar_navigation(client):
    from app import auth
    from app.config import today

    auth._failures.clear()
    user = _user(client, "calendario@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50", "as_of": "2024-01-02"})
    client.post(
        "/portfolio/dividends/history",
        data={
            "ident": "AAA",
            "currency": "EUR",
            "back": "/portfolio?tab=posiciones",
            "text": "15/03/2025; 10; 20\n15/06/2025; 10; 30\n15/03/2026; 10; 40",
        },
    )
    page = client.get("/portfolio?tab=dividendos").text
    assert "Media mensual cobrada" in page and "Dividendos por mes" in page
    assert "12 meses antes" in page and 'class="evolution div-chart"' in page
    old = client.get("/portfolio?tab=dividendos&start=2025-01")
    assert old.status_code == 200 and "ene 2025 – dic 2025" in old.text and "cobrado 20" in old.text
    assert client.get("/portfolio?tab=dividendos&start=basura").status_code == 200
    assert client.get("/portfolio?tab=dividendos&start=1999-01").status_code == 200
    assert client.get("/portfolio?tab=dividendos&start=2999-01").status_code == 200
    with _db() as s:
        pos = portfolio.positions(s, user.id)
        cal = portfolio.dividend_calendar(s, user.id, portfolio.project_dividends(s, pos))
        assert len(cal.months) == 12 and cal.months[0].month == today().month
        assert cal.avg_months == 12 and 0 <= cal.avg_received_gross <= 90 / 12


def test_held_positions_highlighted_in_screener_and_watchlist(client):
    from app import auth

    auth._failures.clear()
    user = _user(client, "resaltar@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50", "as_of": "2026-01-02"})
    with _db() as s:
        aaa, bbb = _sec(s, "AAA"), _sec(s, "BBB.MC")
        assert portfolio.held_security_ids(s, user.id) == {aaa.id}
        assert portfolio.held_security_ids(s, None) == set()
        bbb_id = bbb.id
    page = client.get("/screener?partial=1", headers={"HX-Request": "true"}).text
    assert 'class="held"' in page and page.count('class="held"') == 1
    assert "en cartera" in page
    # el seguimiento resalta también los valores en cartera
    for sec_id in (aaa.id, bbb_id):
        client.post(f"/watchlist/{sec_id}/toggle")
    wl = client.get("/watchlist").text
    assert wl.count('class="held"') == 1
    # una venta total deja de resaltarlo
    client.post(
        "/portfolio/transactions",
        data={
            "ident": "AAA",
            "kind": "sell",
            "trade_date": "2026-03-01",
            "quantity": "10",
            "price": "60",
        },
    )
    with _db() as s:
        assert portfolio.held_security_ids(s, user.id) == set()


def test_edit_average_price(client):
    from sqlalchemy import select

    from app import auth
    from app.config import today
    from app.models import CostAdjustment

    auth._failures.clear()
    user = _user(client, "precio@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50", "as_of": "2026-01-02"})
    with _db() as s:
        sid = _sec(s, "AAA").id
    # una venta antes de editar el precio medio: usa el precio medio de entonces (50)
    sell = {"ident": "AAA", "kind": "sell", "trade_date": today().isoformat(), "price": "60"}
    client.post("/portfolio/transactions", data={**sell, "quantity": "4"})
    form = f"/portfolio/securities/{sid}/avg-cost"
    detail = client.get("/security/AAA").text
    assert "Editar precio medio" in detail and form in detail
    # quedan 6 acciones: 50 -> 42,5 €; el coste pasa de 300 a 255 y lo invertido baja igual
    with _db() as s:
        before = portfolio.position_for(s, user.id, sid)
        assert before.avg_cost_eur == pytest.approx(50) and before.invested_eur == D("500")
        realized = before.realized_eur
    assert realized > 0
    r = client.post(
        form, data={"avg_price": "42,5", "back": "/security/AAA"}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"].endswith("/security/AAA?done=avg")
    with _db() as s:
        pos = portfolio.position_for(s, user.id, sid)
        assert pos.avg_cost_eur == pytest.approx(42.5) and pos.cost_eur == D("255")
        assert pos.invested_eur == D("455") and pos.realized_eur == realized
        adj = s.scalars(select(CostAdjustment).where(CostAdjustment.user_id == user.id)).one()
        assert adj.avg_eur == D("42.5")
        adj_id = adj.id
    # errores: mismo precio, no positivo, no numérico; se ven en la ficha
    same = client.post(form, data={"avg_price": "42,5", "back": "/security/AAA"})
    assert same.status_code == 400 and "ya es el precio medio" in same.text
    assert client.post(form, data={"avg_price": "0", "back": "/security/AAA"}).status_code == 400
    assert client.post(form, data={"avg_price": "x", "back": "/security/AAA"}).status_code == 400
    missing = client.post("/portfolio/securities/999999/avg-cost", data={"avg_price": "1"})
    assert missing.status_code == 404
    # aparece en Operaciones y se puede deshacer
    assert "Ajustes del precio medio" in client.get("/portfolio?tab=operaciones").text
    client.post(f"/portfolio/cost-adjustments/{adj_id}/delete")
    with _db() as s:
        assert portfolio.position_for(s, user.id, sid).avg_cost_eur == pytest.approx(50)


def test_sort_positions_by_any_column(client):
    from app import auth
    from app.portfolio_web import POSITION_SORTS, sort_positions

    auth._failures.clear()
    _user(client, "ordenar@example.com")
    client.post(
        "/portfolio/positions",
        data={"text": "AAA; 10; 50\nBBB.MC; 20; 18", "as_of": "2026-01-02"},
    )
    page = client.get("/portfolio?tab=posiciones").text
    for key, (title, _) in POSITION_SORTS.items():
        assert f"sort={key}&dir=" in page and f'title="Ordenar por {title}"' in page
    for key in POSITION_SORTS:
        for direction in ("asc", "desc"):
            r = client.get(f"/portfolio?tab=posiciones&sort={key}&dir={direction}")
            assert r.status_code == 200

    # el orden se aplica de verdad: por valor, ticker y acciones, en los dos sentidos
    def tickers(query):
        html = client.get(f"/portfolio?tab=posiciones&{query}").text
        body = html[html.index("<tbody>") :]
        return [t for t in ("AAA", "BBB.MC") if f"/security/{t}" in body], body.index(
            "/security/AAA"
        ) < body.index("/security/BBB.MC")

    assert tickers("sort=symbol&dir=asc")[1] and not tickers("sort=symbol&dir=desc")[1]
    assert tickers("sort=shares&dir=asc")[1] and not tickers("sort=shares&dir=desc")[1]  # 10 < 20
    # la cabecera activa indica el sentido y alterna al pulsarla
    active = client.get("/portfolio?tab=posiciones&sort=shares&dir=asc").text
    assert 'aria-sort="ascending"' in active and "sort=shares&dir=desc" in active
    # valores sin dato siempre al final; parámetros raros no rompen
    assert client.get("/portfolio?tab=posiciones&sort=xx&dir=yy").status_code == 200

    class P:
        def __init__(self, v):
            self.v = v

    rows = [P(2), P(None), P(1), P(3)]
    POSITION_SORTS["t"] = ("t", lambda p: p.v)
    try:
        assert [p.v for p in sort_positions(rows, "t", "asc")] == [1, 2, 3, None]
        assert [p.v for p in sort_positions(rows, "t", "desc")] == [3, 2, 1, None]
    finally:
        del POSITION_SORTS["t"]


def test_next_dividend_and_column_order(client):
    from datetime import timedelta

    from app.config import today
    from app.models import DividendEvent

    user = _user(client, "nextdiv@example.com")
    client.post("/portfolio/positions", data={"text": "BBB.MC; 10; 18\nAAA; 5; 50"})
    with _db() as s:
        rows = {p.security.symbol: p for p in portfolio.positions(s, user.id)}
        nd = rows["BBB.MC"].next_dividend  # paga en enero y julio: calendario del último año
        assert nd and nd.estimated and nd.ex_date >= today() and nd.ex_date.month in (1, 7)
        assert nd.ex_date <= today() + timedelta(days=366)
        # Con un dividendo ya anunciado (fecha futura), se usa ese y no es una estimación
        aaa = _sec(s, "AAA")
        announced = today() + timedelta(days=9)
        s.add(DividendEvent(security_id=aaa.id, ex_date=announced, amount=0.4))
        s.commit()
        try:
            rows = {p.security.symbol: p for p in portfolio.positions(s, user.id)}
            assert rows["AAA"].next_dividend.ex_date == announced
            assert not rows["AAA"].next_dividend.estimated
        finally:
            s.query(DividendEvent).filter_by(security_id=aaa.id, ex_date=announced).delete()
            s.commit()
    page = client.get("/portfolio?tab=posiciones").text
    head = page[page.index("<thead>") : page.index("</thead>")]
    order = ["Valor</a>", "Valoración", "Yield", "Próx. div.", "Hoy", "Revalorización", "Acciones"]
    positions = [head.index(label) for label in order]
    assert positions == sorted(positions)  # lo esencial primero, el resto a la derecha
    assert 'class="c-main"' in page and "<i>hoy</i>" in page and "<i>total</i>" in page
    assert '<small class="est">(est)</small>' in page
    # En móvil se ocultan columnas y el total return pasa a la celda de Valoración
    assert page.count("d-only") >= 18 and "<i>t. return</i>" in page
    # En móvil, próximo y último dividendo comparten columna
    assert '<span class="m-only m-in">Dividendo</span>' in page and "<i>últ.</i>" in page
    for label in (
        "Hoy",
        "Revalorización",
        "Total return",
        "Acciones",
        "Coste medio",
        "Precio",
        "Dividendo anual",
        "YOC",
    ):
        assert (
            f'title="Ordenar por {label}"' in page
        )  # siguen en la versión de escritorio  # fecha estimada, marcada como tal


def test_mobile_sort_selector(client):
    import re

    from app.portfolio_web import EXTRA_SORTS, MOBILE_SORTS, POSITION_SORTS, sort_positions

    user = _user(client, "movilsort@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 5; 40\nBBB.MC; 10; 18\nCCC.L; 3; 40"})

    def tickers(query):
        page = client.get(f"/portfolio?tab=posiciones&{query}").text
        body = page[page.index("<tbody>") :]
        return re.findall(r"<strong>([A-Z.]+)</strong></a>", body)

    page = client.get("/portfolio?tab=posiciones").text
    assert (
        'id="pos-sort"' in page and 'class="sort-mobile pos-sort"' in page
    )  # solo visible en móvil
    for key, text in MOBILE_SORTS:
        assert (
            (key in POSITION_SORTS or key in EXTRA_SORTS)
            and f'<option value="{key}"' in page
            and text in page
        )
    with _db() as s:
        rows = portfolio.positions(s, user.id)
    for key in ("day", "unrealized_pct", "total_return_pct", "value", "yield", "next_dividend"):
        for direction in ("asc", "desc"):
            expected = [p.security.symbol for p in sort_positions(rows, key, direction)]
            assert tickers(f"sort={key}&dir={direction}") == expected, (key, direction)
    # El selector refleja el orden activo y el botón alterna la dirección
    active = client.get("/portfolio?tab=posiciones&sort=unrealized_pct&dir=asc").text
    assert (
        '<option value="unrealized_pct" selected>' in active and 'name="dir" value="desc"' in active
    )
    # Una clave de columna de escritorio activa se conserva en el selector
    other = client.get("/portfolio?tab=posiciones&sort=shares&dir=asc").text
    assert '<option value="shares" selected>Acciones</option>' in other


def test_day_change_splits_price_and_fx_in_spanish_day(client):
    from datetime import UTC, datetime, timedelta

    from app.config import today
    from app.models import FxRate, Quote

    user = _user(client, "fxday@example.com")
    with _db() as s:
        aaa = _sec(s, "AAA")  # USD
        portfolio.add_transaction(
            s,
            user.id,
            aaa,
            kind="buy",
            trade_date=date(2026, 1, 5),
            quantity=D(10),
            total_eur=D(500),
            price=D(60),
            currency="USD",
            fx_rate=D("0.80"),
        )
        quote = s.get(Quote, aaa.id)
        saved = (quote.price, quote.previous_close, quote.as_of)
        today_utc = datetime.combine(today(), datetime.min.time(), tzinfo=UTC)
        quote.price, quote.previous_close, quote.as_of = 110.0, 100.0, today_utc
        old_fx = {
            r.day: r.rate_to_base
            for r in s.query(FxRate).filter_by(currency="USD").all()
            if r.day >= today() - timedelta(days=1)
        }
        for day, rate in ((today() - timedelta(days=1), 0.90), (today(), 0.88)):
            s.merge(FxRate(day=day, currency="USD", rate_to_base=rate))
        s.commit()
        try:
            (pos,) = portfolio.positions(s, user.id)
            assert pos.prev_fx == pytest.approx(0.90) and pos.fx == pytest.approx(0.88)
            assert pos.day_price_eur == pytest.approx(10 * 10 * 0.90)  # precio, al cambio de ayer
            assert pos.day_fx_eur == pytest.approx(10 * 110 * (0.88 - 0.90))  # divisa
            assert pos.day_change_eur == pytest.approx(10 * (110 * 0.88 - 100 * 0.90))
            assert pos.day_change_pct == pytest.approx(pos.day_change_eur / 900)
            assert pos.fx_total_eur == pytest.approx(10 * 110 * (0.88 - 0.80))
            summary = portfolio.summarize([pos])
            (line,) = summary.fx_lines
            assert line.currency == "USD" and line.day_pct == pytest.approx(0.88 / 0.90 - 1)
            assert summary.day_change_eur == pytest.approx(
                summary.day_price_eur + summary.day_fx_eur
            )
            assert "Efecto del tipo de cambio" in client.get("/portfolio?tab=posiciones").text

            # Si la última sesión es anterior a hoy (hora española), hoy no se ha movido el precio
            quote.as_of = today_utc - timedelta(days=1)
            s.commit()
            (pos,) = portfolio.positions(s, user.id)
            assert pos.day_price_eur == pytest.approx(0)
        finally:
            quote.price, quote.previous_close, quote.as_of = saved
            s.query(FxRate).filter(FxRate.day >= today() - timedelta(days=1)).delete()
            for day, rate in old_fx.items():
                s.add(FxRate(day=day, currency="USD", rate_to_base=rate))
            s.commit()


def test_last_dividend_change_compares_same_payment_last_year(client):
    from app.models import DividendEvent, Security

    with _db() as s:
        sec = Security(symbol="LOGI.TEST", name="Logi", region="ES", currency="EUR")
        s.add(sec)
        s.flush()
        # Pago grande (febrero) y pequeño (julio) cada año: el último sube un 10 % frente a su
        # equivalente de hace un año aunque sea mucho menor que el pago inmediatamente anterior
        for ex_date, amount in (
            (date(2024, 2, 1), 1.00),
            (date(2024, 7, 1), 0.40),
            (date(2025, 2, 1), 1.10),
            (date(2025, 7, 1), 0.44),
        ):
            s.add(DividendEvent(security_id=sec.id, ex_date=ex_date, amount=amount))
        s.commit()
        last = portfolio._last_dividend(s, sec.id)
        assert last.ex_date == date(2025, 7, 1)
        assert last.change == pytest.approx(0.10)
        s.add(DividendEvent(security_id=sec.id, ex_date=date(2025, 11, 1), amount=0.2))
        s.commit()
        assert portfolio._last_dividend(s, sec.id).change is None  # sin pago equivalente
        s.query(DividendEvent).filter_by(security_id=sec.id).delete()
        s.delete(sec)
        s.commit()


def test_dividends_by_pay_date_and_month_list(client):
    """El reparto mensual va por fecha de cobro y cada mes tiene su lista cobrado/pendiente."""
    import re
    from collections import defaultdict

    from sqlalchemy import select

    from app.config import today
    from app.models import DividendEvent

    now = today()
    user = _user(client, "mesdiv@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50\nBBB.MC; 20; 18"})
    with _db() as s:
        aaa, bbb = _sec(s, "AAA"), _sec(s, "BBB.MC")
        last_ex = s.scalar(
            select(DividendEvent.ex_date)
            .where(DividendEvent.security_id == aaa.id, DividendEvent.ex_date <= now)
            .order_by(DividendEvent.ex_date.desc())
        )
        # AAA: último dividendo cobrado hoy (fija el retraso ex → cobro del valor)
        portfolio.add_received_dividend(
            s, user.id, aaa, pay_date=now, shares=D(10), gross=D(4), ex_date=last_ex, fx_rate=D(1)
        )
        # BBB: un pago anunciado por el proveedor, con su fecha de cobro, este mismo mes
        s.add(DividendEvent(security_id=bbb.id, ex_date=now, pay_date=now, amount=0.5))
        s.commit()
        try:
            pos = portfolio.positions(s, user.id)
            proj = portfolio.project_dividends(s, pos)
            lag = portfolio._pay_lags(s, [aaa.id])[aaa.id]
            by_month: dict[tuple[int, int], float] = defaultdict(float)
            for item in proj.items:
                by_month[(item.pay_date.year, item.pay_date.month)] += item.gross_eur
                if item.security.id == aaa.id and item.pay_estimated:
                    assert abs((item.pay_date - item.ex_date).days - lag) <= 1
            # Cada mes suma lo que se cobra en él, no lo que corta ese mes
            for year, month, amount in proj.months:
                assert amount == pytest.approx(by_month[(year, month)])

            cal = portfolio.dividend_calendar(s, user.id, proj)
            assert cal.selected == f"{now.year}-{now.month:02d}"
            current = cal.months[0]
            paid = [i for i in current.items if i.paid]
            pending = [i for i in current.items if not i.paid]
            assert [i.security.symbol for i in paid] == ["AAA"] and paid[0].gross_eur == 4
            assert paid[0].ex_date == last_ex and paid[0].pay_date == now
            (bbb_item,) = [i for i in pending if i.security.id == bbb.id]
            assert bbb_item.ex_date == now and bbb_item.pay_date == now
            assert not bbb_item.estimated and not bbb_item.pay_estimated
            assert bbb_item.gross_eur == pytest.approx(20 * 0.5)
            # El cobro de AAA cubre su pago esperado: no sale además como pendiente
            assert not any(i.security.id == aaa.id for i in pending)
            assert current.pending == pytest.approx(sum(i.gross_eur for i in pending))

            later = cal.months[3].key
            other = portfolio.dividend_calendar(s, user.id, proj, month=later)
            assert other.selected == later
            assert portfolio.dividend_calendar(s, user.id, proj, month="basura").selected == (
                cal.selected
            )
        finally:
            s.query(DividendEvent).filter_by(security_id=bbb.id, ex_date=now).delete()
            s.commit()
            page = client.get("/portfolio?tab=dividendos").text
    assert 'data-div-month="' in page and 'id="div-mes"' in page
    assert "Cobrado</span>" in page and "fecha de cobro" in page
    assert page.count("data-div-list=") == 12
    assert len(re.findall(r'data-div-list="[\d-]+" hidden', page)) == 11  # solo el mes actual
    other = client.get(f"/portfolio?tab=dividendos&mes={later}").text
    assert f'data-div-list="{later}">' in other


def test_provider_dividend_dates_fix_pay_date(client):
    """El calendario del proveedor (fecha ex y de pago) se guarda y la proyección lo usa."""
    from datetime import timedelta

    from sqlalchemy import select

    from app import jobs
    from app.config import today
    from app.models import DividendDate, DividendEvent
    from tests.fake_provider import PAY_LAG, FakeProvider

    now = today()
    user = _user(client, "calendario-yahoo@example.com")
    client.post("/portfolio/positions", data={"text": "AAA; 10; 50"})
    provider = FakeProvider()
    with _db() as s:
        aaa = _sec(s, "AAA")
        held = {sec.symbol for sec in jobs.held_securities(s)}
        assert "AAA" in held and "DDD" not in held
        assert jobs.refresh_dividend_dates(s, provider) >= 1
        ex, pay = provider.get_dividend_dates("AAA")
        assert s.get(DividendDate, (aaa.id, ex)).pay_date == pay

        # El anunciado fija fechas del pago repetido; el importe sigue siendo estimado
        (pos,) = portfolio.positions(s, user.id)
        assert pos.next_dividend.ex_date == ex and not pos.next_dividend.estimated
        proj = portfolio.project_dividends(s, [pos])
        (item,) = [i for i in proj.items if i.ex_date == ex]
        assert item.pay_date == pay and not item.pay_estimated and item.estimated
        # El resto de pagos usa el retraso habitual (cobros registrados y calendario del proveedor)
        lag = portfolio._pay_lags(s, [aaa.id])[aaa.id]
        others = [i for i in proj.items if i.ex_date != ex and i.pay_estimated]
        assert others and all(abs((i.pay_date - i.ex_date).days - lag) <= 1 for i in others)

        # Si el dividendo ya está en el histórico, también se guarda allí su fecha de pago
        last_ex = s.scalar(
            select(DividendEvent.ex_date)
            .where(DividendEvent.security_id == aaa.id, DividendEvent.ex_date <= now)
            .order_by(DividendEvent.ex_date.desc())
        )

        class Past(FakeProvider):
            def get_dividend_dates(self, symbol):
                return last_ex, last_ex + timedelta(days=PAY_LAG)

        assert jobs.refresh_dividend_dates(s, Past(), symbols=["AAA"]) == 1
        event = s.scalar(
            select(DividendEvent).where(
                DividendEvent.security_id == aaa.id, DividendEvent.ex_date == last_ex
            )
        )
        assert event.pay_date == last_ex + timedelta(days=PAY_LAG)
