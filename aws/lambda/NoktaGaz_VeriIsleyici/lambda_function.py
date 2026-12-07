import json
import boto3
from decimal import Decimal
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

dynamodb = boto3.resource('dynamodb')
transaction_client = boto3.client('dynamodb')
ses_client = boto3.client('ses', region_name='eu-north-1')

meta_table = dynamodb.Table('CihazMeta')
log_table = dynamodb.Table('CihazGeciciLog')

# Türkiye saati (UTC+03:00)
TURKEY_TZ = ZoneInfo('Europe/Istanbul')

# Gönderici her zaman yetkili/doğrulanmış adres olmalı
DEFAULT_ADMIN_MAIL = "tekinoguzhana@gmail.com"
SENDER_IDENTITY = f"NoktaGAZ LPG Ölçüm Sistemi <{DEFAULT_ADMIN_MAIL}>"

DOLUM_BASLANGIC_FARKI = Decimal("5")
DOLUM_ARTIS_FARKI = Decimal("2")
DOLUM_ZAMAN_ASIMI = timedelta(minutes=45)


def dolum_durumunu_hesapla(onceki, seviye, simdi):
    """Yeni ölçümü değerlendir ve varsa tamamlanan dolumun sınırlarını döndür."""
    durum = onceki.get("Durum", "izleniyor")
    gecerli = onceki.get("GecerlilikSonu", "") > simdi.isoformat()
    takip = {
        "Durum": "izleniyor",
        "Baslangic": seviye,
        "GecerlilikSonu": (simdi + DOLUM_ZAMAN_ASIMI).isoformat(),
    }
    if not gecerli:
        if durum in ("aday", "dolumda"):
            takip["Durum"] = "belirsiz"
        return takip, None

    baslangic = onceki["Baslangic"]
    takip["Baslangic"] = min(baslangic, seviye)
    if durum in ("izleniyor", "belirsiz"):
        if seviye - baslangic >= DOLUM_BASLANGIC_FARKI:
            takip.update(Durum="aday", Tepe=seviye, SonBelirginTepe=seviye, SabitOlcum=0)
        return takip, None

    if durum == "aday" and seviye - baslangic < DOLUM_BASLANGIC_FARKI:
        return takip, None

    tepe = max(onceki["Tepe"], seviye)
    belirgin_tepe = onceki["SonBelirginTepe"]
    if tepe - belirgin_tepe >= DOLUM_ARTIS_FARKI:
        belirgin_tepe, sabit_olcum = tepe, 0
    else:
        sabit_olcum = onceki["SabitOlcum"] + 1
    if sabit_olcum >= 2:
        takip["Baslangic"] = seviye
        return takip, (baslangic, tepe)

    takip.update(
        Durum="dolumda", Baslangic=baslangic, Tepe=tepe,
        SonBelirginTepe=belirgin_tepe, SabitOlcum=sabit_olcum,
    )
    return takip, None


def olcum_kaydet(anahtar, eski_meta, alanlar, dolum_ozeti):
    alan_adlari = {f"#alan{i}": ad for i, ad in enumerate(alanlar)}
    degerler = {f":deger{i}": deger for i, deger in enumerate(alanlar.values())}
    atamalar = []
    for i, ad in enumerate(alanlar):
        deger = f":deger{i}"
        if ad in ("KritikSeviye", "YetkiliMail"):
            deger = f"if_not_exists(#alan{i}, {deger})"
        atamalar.append(f"#alan{i} = {deger}")
    if "SonIletisim" in eski_meta:
        kosul = "SonIletisim = :onceki"
        degerler[":onceki"] = eski_meta["SonIletisim"]
    else:
        kosul = "attribute_not_exists(SonIletisim)"
    guncelleme = {
        "UpdateExpression": f"SET {', '.join(atamalar)}",
        "ConditionExpression": kosul,
        "ExpressionAttributeNames": alan_adlari,
        "ExpressionAttributeValues": degerler,
    }
    if dolum_ozeti is None:
        meta_table.update_item(Key=anahtar, **guncelleme)
        return

    serialize = TypeSerializer().serialize
    guncelleme["ExpressionAttributeValues"] = {ad: serialize(v) for ad, v in degerler.items()}
    transaction_client.transact_write_items(TransactItems=[
        {"Update": {
            "TableName": meta_table.name,
            "Key": {ad: serialize(v) for ad, v in anahtar.items()},
            **guncelleme,
        }},
        {"Put": {
            "TableName": log_table.name,
            "Item": {ad: serialize(v) for ad, v in dolum_ozeti.items()},
        }},
    ])


def telemetri_kaydet(anahtar, eski_meta, seviye, alarm, simdi, timestamp, silinme_zamani):
    current_time = simdi.isoformat()
    for deneme in range(3):
        if (eski_meta.get("SonIletisim") or "") >= current_time:
            # Eşzamanlı çalışan daha yeni ölçüm zaten kaydedilmiş.
            return False

        eski_oran = eski_meta.get("SonDolulukOrani")
        son_degisiklik = eski_meta.get("SonSeviyeDegisimi", eski_meta.get("SonGuncelleme", current_time))
        if eski_oran != seviye:
            son_degisiklik = current_time

        takip, tamamlanan = dolum_durumunu_hesapla(eski_meta.get("DolumIzleme") or {}, seviye, simdi)
        alanlar = {
            "SonDolulukOrani": seviye,
            "SonIletisim": current_time,
            "SonSeviyeDegisimi": son_degisiklik,
            "SonGuncelleme": current_time,
            "DolumIzleme": takip,
            "IsFilling": takip["Durum"] == "dolumda",
            "FillStartPercent": takip["Baslangic"],
            "KritikSeviye": Decimal("20"),
            "AlarmGonderildi": alarm,
            "YetkiliMail": DEFAULT_ADMIN_MAIL,
        }
        dolum_ozeti = None
        if tamamlanan is not None:
            baslangic, tepe = tamamlanan
            dolum_ozeti = {
                "CihazSeriNo": anahtar["CihazSeriNo"],
                "DepoId#ZamanDamgasi": f"{anahtar['DepoId']}#DOLUM#{timestamp}",
                "LogTipi": "DOLUM_OZETI",
                "IslemTipi": "DOLUM_OZETI",
                "BaslangicYuzdesi": baslangic,
                "BitisYuzdesi": tepe,
                "Fark": tepe - baslangic,
                "Tarih": current_time,
                "SilinmeZamani": silinme_zamani,
            }
        try:
            olcum_kaydet(anahtar, eski_meta, alanlar, dolum_ozeti)
            return True
        except ClientError as error:
            code = error.response["Error"]["Code"]
            reasons = {reason.get("Code") for reason in error.response.get("CancellationReasons", [])}
            concurrent = (
                code == "ConditionalCheckFailedException"
                or (code == "TransactionCanceledException"
                    and bool(reasons & {"ConditionalCheckFailed", "TransactionConflict"}))
            )
            if not concurrent or deneme == 2:
                raise
            eski_meta = meta_table.get_item(Key=anahtar, ConsistentRead=True).get("Item", {})


def lambda_handler(event, context):
    try:
        # 1. CİHAZ ID AYIKLAMA
        cihaz_id = event.get('cihaz_id')
        if not cihaz_id:
            cihaz_id = "NoktaGaz-00001"

        # Bütün zaman alanlarını aynı Türkiye saati üzerinden üret.
        now_tr = datetime.now(TURKEY_TZ)
        timestamp = event.get('timestamp', int(now_tr.timestamp() * 1000))
        current_time = now_tr.isoformat()

        # DynamoDB TTL Unix zamanı saniye cinsinden olmalıdır. Unix zamanı saat
        # diliminden bağımsızdır; now_tr üzerinden hesaplanarak 7 gün eklenir.
        silinme_zamani = int(now_tr.timestamp()) + 604800

        print(f"====== TELEMETRİ İŞLEME BAŞLADI (Cihaz: {cihaz_id}) ======")
        print(f"Gelen Event İçeriği: {json.dumps(event, default=str)}")

        # 2. Döngü: Gelen paketteki tüm depoları sırayla yakalar
        for key, value in event.items():
            if key.endswith('_yuzde'):
                depo_id = key.replace('_yuzde', '')
                print(f"\n▶️ [{depo_id}] için süreç başladı. Gelen Değer: {value}")

                try:
                    anlik_yuzde = Decimal(str(value))
                    if not anlik_yuzde.is_finite() or not 0 <= anlik_yuzde <= 100:
                        raise ValueError("Ölçüm 0 ile 100 arasında olmalı.")

                    # CihazMeta'dan deponun mevcut durumunu çek
                    anahtar = {'CihazSeriNo': cihaz_id, 'DepoId': depo_id}
                    meta_response = meta_table.get_item(Key=anahtar, ConsistentRead=True)
                    eski_meta = meta_response.get('Item', {})

                    istasyon_adi = eski_meta.get('IstasyonAdi', cihaz_id)

                    # --- ÇOKLU MAİL AYIKLAMA MANTIĞI ---
                    raw_mail_data = eski_meta.get('YetkiliMail', DEFAULT_ADMIN_MAIL)
                    hedef_mailler = []

                    # Eğer DB'den Liste olarak gelirse
                    if isinstance(raw_mail_data, list):
                        hedef_mailler = raw_mail_data
                    # Eğer DB'den virgülle ayrılmış Metin (String) olarak gelirse
                    elif isinstance(raw_mail_data, str):
                        hedef_mailler = [m.strip() for m in raw_mail_data.split(',') if m.strip()]

                    # Güvenlik kontrolü: Liste boş kalırsa ana admine at
                    if not hedef_mailler:
                        hedef_mailler = [DEFAULT_ADMIN_MAIL]
                    # -----------------------------------

                    kritik_seviye = eski_meta.get('KritikSeviye', Decimal('20'))
                    alarm_gonderildi = eski_meta.get('AlarmGonderildi', False)

                    yeni_alarm_durumu = alarm_gonderildi

                    # --- Akıllı SES HTML Alarm Algoritması ---
                    if anlik_yuzde <= kritik_seviye:
                        if not alarm_gonderildi:
                            try:
                                print(f"   [{depo_id}] 🚨 Kritik sınır aşıldı (%{anlik_yuzde} <= %{kritik_seviye}). SES Mail atılıyor. Hedefler: {hedef_mailler}")
                                html_body = f"""
                                <html>
                                <head>
                                    <style>
                                        body {{ font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; color: #333; margin: 0; padding: 20px; background-color: #f9f9f9; }}
                                        .container {{ max-width: 600px; background: #ffffff; border-radius: 8px; padding: 30px; box-shadow: 0 4px 10px rgba(0,0,0,0.05); border-top: 6px solid #d9534f; }}
                                        .header {{ font-size: 22px; font-weight: bold; color: #d9534f; margin-bottom: 20px; text-transform: uppercase; letter-spacing: 1px; }}
                                        .alert-box {{ background-color: #fdf7f7; border-left: 4px solid #d9534f; padding: 15px; margin-bottom: 25px; border-radius: 4px; }}
                                        .meta-table {{ width: 100%; border-collapse: collapse; margin-bottom: 25px; }}
                                        .meta-table td {{ padding: 10px; border-bottom: 1px solid #eee; }}
                                        .meta-table td.label {{ font-weight: bold; color: #666; width: 40%; }}
                                        .footer {{ font-size: 12px; color: #999; margin-top: 30px; border-top: 1px solid #eee; padding-top: 15px; line-height: 1.5; }}
                                    </style>
                                </head>
                                <body>
                                    <div class="container">
                                        <div class="header">⚠️ KRİTİK SEVİYE UYARISI</div>
                                        <div class="alert-box">
                                            <strong>Sayın Yetkili,</strong><br>
                                            Sistemimize bağlı bir depoda kritik seviye sınırı aşılmıştır. Lütfen aşağıdaki verileri kontrol edip dolum operasyonunu planlayınız.
                                        </div>
                                        <table class="meta-table">
                                            <tr><td class="label">İstasyon Adı:</td><td><strong>{istasyon_adi}</strong> <span style="font-size: 11px; color: #999;">({cihaz_id})</span></td></tr>
                                            <tr><td class="label">Depo Tanımı:</td><td>{depo_id.upper()}</td></tr>
                                            <tr><td class="label">Kritik Eşik Seviyesi:</td><td>%{kritik_seviye}</td></tr>
                                            <tr><td class="label" style="color: #d9534f;">Ölçülen Anlık Seviye:</td><td style="font-weight: bold; color: #d9534f;">%{anlik_yuzde}</td></tr>
                                        </table>
                                        <p>Bu e-posta NoktaGAZ IoT altyapısı tarafından otomatik olarak üretilmiştir. Lütfen yanıtlamayınız.</p>
                                        <div class="footer">
                                            <strong>NoktaGAZ Otomasyon ve LPG Ölçüm Sistemleri</strong><br>
                                            Bulut Veri Entegrasyon Servisi • Kesintisiz Takip
                                        </div>
                                    </div>
                                </body>
                                </html>
                                """

                                ses_client.send_email(
                                    Source=SENDER_IDENTITY,
                                    Destination={'ToAddresses': hedef_mailler},
                                    Message={
                                        'Subject': {'Data': f"🚨 Kritik Eşik: {istasyon_adi} - {depo_id.upper()}"},
                                        'Body': {'Html': {'Data': html_body}}
                                    }
                                )
                                yeni_alarm_durumu = True
                                print(f"   [{depo_id}] ✅ SES Mail {hedef_mailler} adreslerine başarılı gönderildi.")
                            except Exception as mail_err:
                                print(f"   [{depo_id}] ❌ SES Mail hatası ({hedef_mailler}): {str(mail_err)}")
                    else:
                        yeni_alarm_durumu = False

                    # --- Veritabanı Kayıt İşlemleri ---

                    if not telemetri_kaydet(
                        anahtar, eski_meta, anlik_yuzde, yeni_alarm_durumu, now_tr, timestamp, silinme_zamani
                    ):
                        continue
                    print(f"   [{depo_id}] ✅ CihazMeta tablosu başarıyla güncellendi.")

                    # 2. Geçici Log Tablosuna Yaz
                    log_table.put_item(
                        Item={
                            'CihazSeriNo': cihaz_id,
                            'DepoId#ZamanDamgasi': f"{depo_id}#{timestamp}",
                            'LogTipi': 'TELEMETRI',
                            'IslemTipi': 'TELEMETRI',
                            'DolulukOrani': anlik_yuzde,
                            'Tarih': current_time,
                            'SilinmeZamani': silinme_zamani
                        }
                    )
                    print(f"   [{depo_id}] ✅ CihazGeciciLog tablosu başarıyla güncellendi.")
                    print(f"🏁 [{depo_id}] işlemi sorunsuz TAMAMLANDI.")

                except Exception as depo_err:
                    print(f"❌ HATA: [{depo_id}] işlenirken döngü içi hata oluştu: {str(depo_err)}")

        print("\n====== TELEMETRİ İŞLEME SÜRECİ BİTTİ ======")
        return {'statusCode': 200, 'body': json.dumps('İşlem akışı tamamlandı.')}

    except Exception as e:
        print(f"🚨 GLOBAL LAMBDA HATASI: {str(e)}")
        return {'statusCode': 500, 'body': json.dumps(f"Global hata: {str(e)}")}
