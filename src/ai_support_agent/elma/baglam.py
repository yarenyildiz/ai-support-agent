"""Müşterinin bağlamını (siparişleri, kampanyalar, puanı) Supabase'den okur.

Bot gizli (service_role) anahtar kullanmaz. Her istek müşterinin kendi oturum anahtarı (JWT)
ve herkese açık publishable anahtarla yapılır; Supabase'in satır güvenliği (RLS) müşteriye
yalnızca kendi kayıtlarını gösterir. Personel hesapları şube siparişlerini de görebildiği için
siparişler ayrıca doğrulanmış kullanıcı kimliğiyle süzülür.

Modele giden veri en aza indirilir: adres, telefon ve e-posta bağlama hiç eklenmez.
"""

import asyncio
import logging
import os
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DURUMLAR = {
    "alindi": "Sipariş alındı",
    "hazirlaniyor": "Hazırlanıyor",
    "yolda": "Kurye yolda",
    "teslim": "Teslim edildi",
    "iptal": "İptal edildi",
}
SIPARIS_ADEDI = 10
SIPARIS_SUTUNLARI = (
    "no,status,created_at,items,subtotal,delivery_fee,discount,total,payment,"
    "deliver_at,cancel_reason,accepted_at,store_id,points_used"
)


class YetkisizHata(Exception):
    """Oturum anahtarı geçersiz ya da süresi dolmuş."""


@dataclass(frozen=True)
class SupabaseAyari:
    url: str
    anahtar: str

    @classmethod
    def ortamdan(cls) -> "SupabaseAyari":
        return cls(
            url=os.environ["SUPABASE_URL"].rstrip("/"),
            anahtar=os.environ["SUPABASE_PUBLISHABLE_KEY"],
        )


def _tl(deger: Any) -> float:
    return round(float(deger or 0), 2)


def siparis_ozeti(satir: dict[str, Any], subeler: dict[str, str]) -> dict[str, Any]:
    """Veritabanı satırını modele gidecek kısa bir özete çevirir (adres ve not hariç)."""
    durum = satir.get("status", "")
    urunler = [f"{u.get('q', 1)} x {u.get('name', '?')}" for u in (satir.get("items") or [])]
    ozet: dict[str, Any] = {
        "siparis_no": str(satir["no"]),
        "durum": DURUMLAR.get(durum, durum),
        "verilme_zamani": satir.get("created_at"),
        "urunler": urunler[:20]
        + ([f"… ve {len(urunler) - 20} ürün daha"] if len(urunler) > 20 else []),
        "ara_toplam_tl": _tl(satir.get("subtotal")),
        "getirme_ucreti_tl": _tl(satir.get("delivery_fee")),
        "indirim_tl": _tl(satir.get("discount")),
        "toplam_tl": _tl(satir.get("total")),
        "odeme": satir.get("payment"),
        "sube": subeler.get(satir.get("store_id") or "", None),
    }
    if satir.get("deliver_at"):
        ozet["planlanan_teslimat"] = satir["deliver_at"]
    if durum == "alindi":
        ozet["magaza_onayladi"] = bool(satir.get("accepted_at"))
    if durum == "iptal" and satir.get("cancel_reason"):
        ozet["iptal_sebebi"] = satir["cancel_reason"]
    if satir.get("points_used"):
        ozet["kullanilan_puan"] = satir["points_used"]
    return ozet


async def _oku(
    istemci: httpx.AsyncClient, ayar: SupabaseAyari, basliklar: dict, tablo: str, **params: str
) -> list[dict]:
    """Bir tabloyu okur; yardımcı veriler için hata konuşmayı durdurmaz, boş liste döner."""
    try:
        cevap = await istemci.get(f"{ayar.url}/rest/v1/{tablo}", headers=basliklar, params=params)
        cevap.raise_for_status()
        return cevap.json()
    except (httpx.HTTPError, ValueError):
        logger.warning("Supabase tablosu okunamadı: %s", tablo)
        return []


async def musteri_baglami(
    jwt: str, ayar: SupabaseAyari, istemci: httpx.AsyncClient
) -> dict[str, Any]:
    """Oturumu doğrular ve müşterinin bağlamını döndürür.

    Oturum geçersizse YetkisizHata fırlatır.
    """
    basliklar = {"apikey": ayar.anahtar, "Authorization": f"Bearer {jwt}"}
    try:
        kullanici = await istemci.get(f"{ayar.url}/auth/v1/user", headers=basliklar)
    except httpx.HTTPError as hata:
        raise ConnectionError("Supabase'e ulaşılamadı") from hata
    if kullanici.status_code != 200:
        raise YetkisizHata
    user_id = kullanici.json().get("id")
    if not user_id:
        raise YetkisizHata

    (
        siparisler,
        profil,
        subeler,
        kademeler,
        gunler,
        kategoriler,
        ayarlar,
        puanlar,
    ) = await asyncio.gather(
        _oku(
            istemci,
            ayar,
            basliklar,
            "orders",
            select=SIPARIS_SUTUNLARI,
            user_id=f"eq.{user_id}",
            order="created_at.desc",
            limit=str(SIPARIS_ADEDI),
        ),
        _oku(istemci, ayar, basliklar, "profiles", select="full_name", user_id=f"eq.{user_id}"),
        _oku(istemci, ayar, basliklar, "stores", select="id,name,phone"),
        _oku(
            istemci,
            ayar,
            basliklar,
            "cart_tiers",
            select="min_cart,discount,gift_product_id",
            order="min_cart",
        ),
        _oku(istemci, ayar, basliklar, "category_deals", select="cat,weekdays,percent,title"),
        _oku(istemci, ayar, basliklar, "categories", select="id,name"),
        _oku(
            istemci,
            ayar,
            basliklar,
            "app_settings",
            select="loyalty_on,points_per_100,redeem_min,referral_points",
        ),
        _oku(istemci, ayar, basliklar, "points_ledger", select="points", user_id=f"eq.{user_id}"),
    )

    sube_adlari = {s["id"]: s["name"] for s in subeler}
    kategori_adlari = {k["id"]: k["name"] for k in kategoriler}
    tam_ad = (profil[0]["full_name"] if profil else "").strip()
    puan_ayari = ayarlar[0] if ayarlar else {}

    return {
        "user_id": user_id,
        "ad": tam_ad.split()[0] if tam_ad else "",
        "siparisler": [siparis_ozeti(s, sube_adlari) for s in siparisler],
        "subeler": [{"ad": s["name"], "telefon": s.get("phone") or "yok"} for s in subeler],
        "sepet_kampanyalari": [
            {
                "sepet_en_az_tl": _tl(k["min_cart"]),
                "indirim_tl": _tl(k["discount"]),
                "hediye_urun": bool(k.get("gift_product_id")),
            }
            for k in kademeler
        ],
        "gun_kampanyalari": [
            {
                "baslik": g["title"],
                "kategori": kategori_adlari.get(g["cat"], g["cat"]),
                "yuzde": float(g["percent"]),
                "gunler": g["weekdays"],
            }
            for g in gunler
        ],
        "puan": {
            "acik": bool(puan_ayari.get("loyalty_on", False)),
            "bakiye": sum(int(p.get("points") or 0) for p in puanlar),
            "her_100_tl_icin": puan_ayari.get("points_per_100"),
            "en_az_kullanim": puan_ayari.get("redeem_min"),
            "davet_puani": puan_ayari.get("referral_points"),
        },
    }
