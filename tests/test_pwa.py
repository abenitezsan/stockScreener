"""App instalable (PWA) y vínculo con la APK de Android."""

import json
import re
from pathlib import Path

from app.config import get_settings
from tests.test_auth import register

# La app se importa dentro de cada test: antes, el fixture tiene que fijar la base de datos
PACKAGE = "com.tabkiper.stockscreener"
ROOT_DIR = Path(__file__).parent.parent
PRINT = ":".join(["AB"] * 32)
PDF = [("files", ("x.pdf", b"%PDF-1.4 basura", "application/pdf"))]


def test_manifest_icons_exist(anon):
    r = anon.get("/manifest.webmanifest")
    assert r.headers["content-type"].startswith("application/manifest+json")
    data = r.json()
    assert data["display"] == "standalone" and data["start_url"].startswith(data["scope"])
    for icon in data["icons"]:
        assert anon.get(icon["src"]).headers["content-type"] == "image/png"
    page = anon.get("/login").text
    assert "/manifest.webmanifest" in page and "/static/icons/apple-touch-icon.png" in page


def test_service_worker_only_caches_offline_page(anon):
    r = anon.get("/sw.js")
    assert r.headers["content-type"].startswith("text/javascript")
    assert 'OFFLINE = "/offline"' in r.text and ".put(" not in r.text
    assert "Sin conexión" in anon.get("/offline").text


def test_asset_links(anon, monkeypatch):
    url = "/.well-known/assetlinks.json"
    assert anon.get(url).status_code == 404
    monkeypatch.setattr(get_settings(), "android_cert_sha256", f" {PRINT.lower()} , mal")
    target = anon.get(url).json()[0]["target"]
    assert target["package_name"] == PACKAGE
    assert target["sha256_cert_fingerprints"] == [PRINT]


def test_share_pdf(anon):
    # Sin sesión: al login y, tras entrar, aviso de que hay que volver a compartir
    r = anon.post("/portfolio/share", files=PDF, follow_redirects=False)
    assert r.status_code == 303 and "/login?next=%2Fportfolio%2Fshare" in r.headers["location"]
    register(anon, "share@example.com")
    assert "vuelve a compartirlo" in anon.get("/portfolio/share").text
    r = anon.post("/portfolio/share", files=PDF)
    assert r.status_code == 200 and "x.pdf" in r.text and "✗" in r.text


def test_apk_matches_web(anon):
    """La APK repite datos de la web: que no se separen."""
    assert f"applicationId '{PACKAGE}'" in (ROOT_DIR / "android/app/build.gradle").read_text(
        encoding="utf-8"
    )
    strings = (ROOT_DIR / "android/app/src/main/res/values/strings.xml").read_text(encoding="utf-8")
    raw = re.search(r'name="share_target"[^>]*>(.*?)</string>', strings).group(1)
    apk = json.loads(raw.replace('\\"', '"'))
    web = anon.get("/manifest.webmanifest").json()["share_target"]
    assert apk["action"].endswith("/stockscreener" + web["action"])
    assert (apk["method"], apk["enctype"]) == (web["method"], web["enctype"])
    assert apk["params"]["files"][0]["name"] == web["params"]["files"][0]["name"]
