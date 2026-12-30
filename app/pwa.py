"""App instalable: manifest web, service worker, página sin conexión y vínculo con la APK.

La APK (carpeta `android/`) es una Trusted Web Activity: abre esta misma web con el motor de
Chrome. Android solo le quita la barra del navegador si el dominio publica en
`/.well-known/assetlinks.json` la huella del certificado con el que está firmada.
"""

import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response

from app.config import get_settings
from app.web import ROOT, templates

router = APIRouter()

ANDROID_PACKAGE = "com.tabkiper.stockscreener"
FINGERPRINT = re.compile(r"[0-9A-F]{2}(:[0-9A-F]{2}){31}")

# Solo guarda la página «sin conexión». Las páginas de la app no se guardan nunca: llevan datos
# privados de la cartera. Los envíos (POST), como compartir un PDF, no pasan por aquí.
SERVICE_WORKER = """\
const CACHE = "stockscreener-offline-v1";
const OFFLINE = "%(root)s/offline";
self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.add(new Request(OFFLINE, { cache: "reload" }))));
  self.skipWaiting();
});
self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k.startsWith("stockscreener-") && k !== CACHE).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
  );
});
self.addEventListener("fetch", (event) => {
  if (event.request.mode !== "navigate" || event.request.method !== "GET") return;
  event.respondWith(fetch(event.request).catch(() => caches.match(OFFLINE)));
});
"""


def _icon(name: str, size: int, purpose: str) -> dict:
    return {
        "src": f"{ROOT}/static/icons/{name}.png",
        "sizes": f"{size}x{size}",
        "type": "image/png",
        "purpose": purpose,
    }


@router.get("/manifest.webmanifest")
def manifest():
    return JSONResponse(
        {
            "id": f"{ROOT}/",
            "name": "Stock Screener",
            "short_name": "Screener",
            "description": "Screener de dividendos, seguimiento y cartera",
            "lang": "es",
            "start_url": f"{ROOT}/",
            "scope": f"{ROOT}/",
            "display": "standalone",
            "background_color": "#ffffff",
            "theme_color": "#ffffff",
            "icons": [
                _icon("icon-192", 192, "any"),
                _icon("icon-512", 512, "any"),
                _icon("maskable-512", 512, "maskable"),
            ],
            # Android: «Compartir» un PDF → Stock Screener (también en la APK)
            "share_target": {
                "action": f"{ROOT}/portfolio/share",
                "method": "POST",
                "enctype": "multipart/form-data",
                "params": {"files": [{"name": "files", "accept": ["application/pdf", ".pdf"]}]},
            },
        },
        media_type="application/manifest+json",
    )


@router.get("/sw.js")
def service_worker():
    return Response(
        SERVICE_WORKER % {"root": ROOT},
        media_type="text/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@router.get("/offline", response_class=HTMLResponse)
def offline(request: Request):
    return templates.TemplateResponse(request, "offline.html")


@router.get("/.well-known/assetlinks.json")
def asset_links():
    """Digital Asset Links; nginx lo publica en la raíz del dominio."""
    configured = get_settings().android_cert_sha256.upper().split(",")
    prints = [p.strip() for p in configured if FINGERPRINT.fullmatch(p.strip())]
    if not prints:
        raise HTTPException(404, "Falta ANDROID_CERT_SHA256")
    return [
        {
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {
                "namespace": "android_app",
                "package_name": ANDROID_PACKAGE,
                "sha256_cert_fingerprints": prints,
            },
        }
    ]
