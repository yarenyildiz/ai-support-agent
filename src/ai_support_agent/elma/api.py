"""Elma Gelsin uygulamasının konuştuğu API.

Uygulama, müşterinin Supabase oturum anahtarını (JWT) Authorization başlığında gönderir.
API anahtarı uygulamaya gömülmez: kimlik Supabase'ten doğrulanır, müşterinin bağlamı onun
kendi yetkisiyle okunur ve maliyet müşteri başına saatlik ve tüm servis için günlük sınırla korunur.
"""

import logging
import os

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from google.adk.runners import Runner
from google.adk.sessions import DatabaseSessionService
from google.genai import types
from pydantic import BaseModel, Field

from ai_support_agent.elma.agent import root_agent
from ai_support_agent.elma.baglam import SupabaseAyari, YetkisizHata, musteri_baglami
from ai_support_agent.rate_limit import DemoSinirlayici

HATA_MESAJI = "Şu an cevap veremiyorum, lütfen biraz sonra tekrar dene."
VARSAYILAN_KAYNAKLAR = "http://localhost:5180,http://127.0.0.1:5180"

logger = logging.getLogger(__name__)

runner = Runner(
    app_name="elma_asistan",
    agent=root_agent,
    session_service=DatabaseSessionService(db_url="sqlite+aiosqlite:///data/elma_sessions.db"),
    auto_create_session=True,
)
http = httpx.AsyncClient(timeout=10)
sinirlayici = DemoSinirlayici()

app = FastAPI(title="Elma Asistan")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        k.strip()
        for k in os.environ.get("ELMA_IZINLI_KAYNAKLAR", VARSAYILAN_KAYNAKLAR).split(",")
        if k.strip()
    ],
    allow_methods=["POST"],
    allow_headers=["Authorization", "Content-Type"],
    max_age=86400,
)


def _sinir(ad: str, varsayilan: int) -> int:
    return int(os.environ.get(ad, varsayilan))


class ElmaMesaj(BaseModel):
    session_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    message: str = Field(min_length=1, max_length=1000)


class ElmaCevap(BaseModel):
    agent: str
    reply: str


@app.get("/health")
async def health() -> dict[str, str]:
    """Sağlık kontrolü: modeli ve Supabase'i çağırmaz."""
    return {"status": "ok"}


@app.post("/chat")
async def chat(req: ElmaMesaj, authorization: str | None = Header(default=None)) -> ElmaCevap:
    """Müşterinin mesajını, kendi siparişleri ve güncel kampanyalarla birlikte ajana iletir."""
    tur, _, jwt = (authorization or "").partition(" ")
    if tur.lower() != "bearer" or not jwt:
        raise HTTPException(status_code=401, detail="Oturum gerekli")
    try:
        musteri = await musteri_baglami(jwt, SupabaseAyari.ortamdan(), http)
    except YetkisizHata:
        raise HTTPException(status_code=401, detail="Oturum geçersiz") from None
    except ConnectionError:
        logger.exception("Supabase'e ulaşılamadı")
        raise HTTPException(status_code=503, detail=HATA_MESAJI) from None

    saatlik, gunluk = _sinir("ELMA_SAATLIK_SINIR", 30), _sinir("ELMA_GUNLUK_SINIR", 2000)
    if sebep := sinirlayici.izin_ver(musteri["user_id"], saatlik, gunluk):
        raise HTTPException(status_code=429, detail=sebep.replace("Demo sınırı", "Mesaj sınırı"))

    mesaj = types.Content(role="user", parts=[types.Part(text=req.message)])
    agent, cevap = "", ""
    try:
        async for event in runner.run_async(
            user_id=musteri["user_id"],
            session_id=req.session_id,
            new_message=mesaj,
            state_delta={"musteri": musteri},
        ):
            if event.is_final_response() and event.content and event.content.parts:
                agent = event.author
                cevap = "".join(p.text or "" for p in event.content.parts)
    except Exception:
        logger.exception("Elma asistanı cevap üretemedi")
        raise HTTPException(status_code=503, detail=HATA_MESAJI) from None
    return ElmaCevap(agent=agent, reply=cevap or HATA_MESAJI)
