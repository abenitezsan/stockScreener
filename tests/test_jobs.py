"""Tarea de divisas y cotizaciones que se repite durante la sesión."""


def test_intraday_refreshes_fx(client):
    from app import jobs
    from app.config import today
    from app.db import SessionLocal
    from app.models import FxRate
    from tests.fake_provider import FakeProvider

    with SessionLocal() as s:
        row = s.get(FxRate, {"day": today(), "currency": "USD"})
        expected = row.rate_to_base
        row.rate_to_base = 0.5
        s.commit()
        assert jobs.intraday(s, FakeProvider()) > 0
        s.expire_all()
        assert jobs.latest_fx(s)["USD"] == expected


def test_intraday_updates_quotes_when_fx_fails(client):
    from app import jobs
    from app.db import SessionLocal
    from tests.fake_provider import FakeProvider

    class NoFx(FakeProvider):
        def get_fx_rates(self, currencies, base):
            raise RuntimeError("sin divisas")

    with SessionLocal() as s:
        before = jobs.latest_fx(s)
        assert jobs.intraday(s, NoFx()) > 0
        assert jobs.latest_fx(s) == before


def test_scheduler_runs_intraday_every_20_minutes(client):
    from app.scheduler import create_scheduler

    job = next(j for j in create_scheduler().get_jobs() if j.id == "quotes")
    assert job.name == "intraday"
    assert "minute='*/20'" in str(job.trigger)
