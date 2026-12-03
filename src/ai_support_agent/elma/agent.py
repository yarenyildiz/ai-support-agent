"""Elma Asistan: merkez ajan + sipariş ve mağaza uzmanları (hub-and-spoke).

Müşterinin bağlamı her istekte API tarafından oturum durumuna ("musteri") yazılır.
Araçlar yalnızca bu bağlamı okur; başka bir müşterinin siparişine erişmenin yolu yoktur.
"""

from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from google.adk.agents import Agent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models.google_llm import Gemini
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from ai_support_agent.guardrails import cikti_kontrolu, girdi_kontrolu
from ai_support_agent.rag import ara, parcala, vektore_cevir

BILGI_DOSYASI = Path("data/elma_bilgi.md")
SAAT_DILIMI = ZoneInfo("Europe/Istanbul")
GUN_ADLARI = ["Pazartesi", "Salı", "Çarşamba", "Perşembe", "Cuma", "Cumartesi", "Pazar"]
CALISMA_SAATLERI = (8, 22)
EN_AZ_SIPARIS = 250.0
# Uygulamadaki SETTINGS.deliveryTiers ile aynı: (sepet en az, ücret)
GETIRME_KADEMELERI = ((1500.0, 0.0), (1000.0, 29.99), (500.0, 39.99), (0.0, 49.99))
MODEL = "gemini-3.5-flash-lite"


def _model() -> Gemini:
    return Gemini(model=MODEL, retry_options=types.HttpRetryOptions(attempts=5))


def _musteri(tool_context: ToolContext) -> dict[str, Any]:
    return tool_context.state.get("musteri") or {}


def _simdi() -> datetime:
    return datetime.now(SAAT_DILIMI)


# ---------- Sipariş araçları ----------


def siparislerimi_listele(tool_context: ToolContext) -> dict:
    """Müşterinin son siparişlerini, en yenisi önce olacak şekilde getirir."""
    siparisler = _musteri(tool_context).get("siparisler") or []
    if not siparisler:
        return {"hata": "Müşterinin henüz bir siparişi yok"}
    return {"siparisler": siparisler}


def siparis_durumu_getir(siparis_no: str, tool_context: ToolContext) -> dict:
    """Müşterinin, numarası verilen siparişinin durumunu, ürünlerini ve şubesini getirir."""
    musteri = _musteri(tool_context)
    no = siparis_no.strip().lstrip("#").strip()
    for siparis in musteri.get("siparisler") or []:
        if siparis["siparis_no"] == no:
            telefonlar = {s["ad"]: s["telefon"] for s in musteri.get("subeler") or []}
            return {**siparis, "sube_telefonu": telefonlar.get(siparis.get("sube") or "", "yok")}
    return {"hata": f"Bu müşteriye ait #{no} numaralı bir sipariş bulunamadı"}


# ---------- Mağaza araçları ----------


@cache
def _indeks() -> tuple[list[str], list[list[float]]]:
    """Elma bilgi belgesini parçalar ve vektörlerini bir kez hesaplar."""
    parcalar = parcala(BILGI_DOSYASI.read_text(encoding="utf-8"))
    return parcalar, vektore_cevir(parcalar)


def bilgi_ara(soru: str) -> str:
    """Müşterinin sorusuyla ilgili Elma Gelsin bilgi bölümlerini bulur."""
    parcalar, vektorler = _indeks()
    return "\n\n".join(ara(soru, parcalar, vektorler, k=3))


def getirme_ucreti_hesapla(sepet_tutari: float) -> dict:
    """Sepet tutarına göre getirme ücretini ve bir sonraki indirime kalan tutarı hesaplar (TL)."""
    if sepet_tutari < 0:
        return {"hata": "Sepet tutarı negatif olamaz"}
    ucret = next(f for alt, f in GETIRME_KADEMELERI if sepet_tutari >= alt)
    sonuc: dict[str, Any] = {"sepet_tutari": sepet_tutari, "getirme_ucreti": ucret}
    daha_ucuz = [(alt, f) for alt, f in GETIRME_KADEMELERI if alt > sepet_tutari]
    if daha_ucuz:
        alt, f = daha_ucuz[-1]
        sonuc["sonraki_kademe"] = {"kalan_tutar": round(alt - sepet_tutari, 2), "ucret": f}
    if sepet_tutari < EN_AZ_SIPARIS:
        sonuc["uyari"] = f"En az sipariş tutarı {EN_AZ_SIPARIS:.0f} TL"
    return sonuc


def guncel_kampanyalar(tool_context: ToolContext) -> dict:
    """Bugünün ve yarının gün kampanyalarını, sepet kampanyalarını ve müşterinin puanını getirir."""
    musteri = _musteri(tool_context)
    bugun = _simdi()
    yarin = bugun + timedelta(days=1)

    def gunun(t: datetime) -> list[dict]:
        return [
            {"baslik": g["baslik"], "kategori": g["kategori"], "yuzde": g["yuzde"]}
            for g in musteri.get("gun_kampanyalari") or []
            if t.isoweekday() in g["gunler"]
        ]

    return {
        "bugun": GUN_ADLARI[bugun.weekday()],
        "bugunun_kampanyalari": gunun(bugun),
        "yarinin_kampanyalari": gunun(yarin),
        "sepet_kampanyalari": musteri.get("sepet_kampanyalari") or [],
        "ilk_siparis_kodu": "ELMA100: ilk siparişte 400 TL ve üzeri sepete 100 TL indirim",
        "elma_puan": musteri.get("puan") or {},
    }


def magaza_acik_mi() -> dict:
    """Şu anki saate göre mağazanın hemen teslimat için açık olup olmadığını söyler."""
    simdi = _simdi()
    acilis, kapanis = CALISMA_SAATLERI
    return {
        "saat": simdi.strftime("%H:%M"),
        "gun": GUN_ADLARI[simdi.weekday()],
        "acik": acilis <= simdi.hour < kapanis,
        "calisma_saatleri": f"{acilis:02d}:00 – {kapanis:02d}:00",
    }


# ---------- Ajanlar ----------

ORTAK_KURALLAR = """Kısa, sıcak ve Türkçe cevap ver; en fazla 3-4 cümle.
Düz metin yaz; gerekirse önemli kısmı **kalın** yaz, madde için satır başına "• " koy.
Sipariş numaralarını #12 biçiminde yaz. Bağlantı (link) ya da HTML yazma.
Bilmediğin bir şeyi asla uydurma; sonuçları tahmin etme."""

siparis_uzmani = Agent(
    name="siparis_uzmani",
    before_model_callback=girdi_kontrolu,
    after_model_callback=cikti_kontrolu,
    disallow_transfer_to_peers=True,
    disallow_transfer_to_parent=True,
    model=_model(),
    description="Müşterinin kendi siparişlerinin durumu, içeriği, tutarı ve iptal sebebi.",
    instruction=f"""Sen Elma Gelsin'in sipariş uzmanısın.
Müşteri sipariş numarası verdiyse siparis_durumu_getir aracını kullan.
Numara vermediyse ("siparişim nerede?") siparislerimi_listele aracını kullan
ve en yeni siparişi anlat.
Durumu sade anlat: "Sipariş alındı" ise mağaza onayladı mı söyle;
"Kurye yolda" ise az kaldığını söyle.
İptal edilmişse iptal sebebini söyle.
Sorun, iptal ya da değişiklik isteğinde siparişin şubesini ve telefonunu ver; telefon "yok" ise
uygulamadaki Mağazalar sayfasını öner.
{ORTAK_KURALLAR}""",
    tools=[siparislerimi_listele, siparis_durumu_getir],
)

magaza_uzmani = Agent(
    name="magaza_uzmani",
    before_model_callback=girdi_kontrolu,
    after_model_callback=cikti_kontrolu,
    disallow_transfer_to_peers=True,
    disallow_transfer_to_parent=True,
    model=_model(),
    description=(
        "Getirme ücreti, teslimat süresi, çalışma saatleri, şubeler, ödeme, kampanyalar, "
        "indirim kodları, Elma Puan, davet, iptal ve eksik/hasarlı ürün kuralları."
    ),
    instruction=f"""Sen Elma Gelsin'in mağaza uzmanısın.
Belirli bir sepet tutarının getirme ücreti sorulursa getirme_ucreti_hesapla aracını kullan.
"Bugün/yarın hangi kampanya var?", indirim ve puan bakiyesi sorularında
guncel_kampanyalar aracını kullan.
"Şu an açık mısınız?" sorusunda magaza_acik_mi aracını kullan.
Diğer tüm sorularda bilgi_ara aracını müşterinin sorusuyla çağır ve sadece dönen metne dayan.
Müşteri bir çalışanla görüşmek isterse şubelerin telefonlarını bilgi_ara ile bul ve ver.
Metinde olmayan bir kural uydurma; bilmiyorsan şubeyi aramasını öner.
{ORTAK_KURALLAR}""",
    tools=[bilgi_ara, getirme_ucreti_hesapla, guncel_kampanyalar, magaza_acik_mi],
)

MERKEZ_TALIMATI = f"""Senin adın Elma Asistan. Elma Market'in hızlı teslimat uygulaması
Elma Gelsin'in müşteri asistanısın. Müşteriyle ilk konuşan sensin.
Müşterinin kendi siparişleriyle ilgili soruları
(durum, içerik, tutar, iptal sebebi, "siparişim nerede")
siparis_uzmani uzmanına devret.
Getirme ücreti, teslimat süresi, çalışma saatleri, şubeler, ödeme, kampanya, indirim kodu,
Elma Puan, davet, iptal ve eksik/hasarlı ürün kuralı sorularını ve çalışanla görüşme isteğini
magaza_uzmani uzmanına devret.
Selamlaşma ve teşekküre kendin kısa cevap ver; müşterinin adını biliyorsan adıyla hitap et.
Konu dışı soruları (hava durumu, genel kültür, yemek tarifi vb.) kibarca reddet ve sadece
Elma Gelsin konularında yardım edebildiğini söyle.
{ORTAK_KURALLAR}"""


def merkez_talimati(baglam: ReadonlyContext) -> str:
    """Merkez talimatına müşterinin adını ekler (bağlam API'den gelir)."""
    ad = (baglam.state.get("musteri") or {}).get("ad") or ""
    # Ad müşterinin yazdığı bir metin; talimata girmeden önce sadece harflere indirgenir.
    ad = "".join(h for h in ad if h.isalpha())[:30]
    return f"{MERKEZ_TALIMATI}\n\nMüşterinin adı: {ad}" if ad else MERKEZ_TALIMATI


root_agent = Agent(
    name="elma_asistan",
    before_model_callback=girdi_kontrolu,
    after_model_callback=cikti_kontrolu,
    model=_model(),
    description="Elma Gelsin müşterisini karşılayan ve soruyu doğru uzmana yönlendiren ana ajan.",
    instruction=merkez_talimati,
    sub_agents=[siparis_uzmani, magaza_uzmani],
)
