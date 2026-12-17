# Kovan dağıtım kabul tutanağı

[Tasarım 14.3](../TASARIM.md) · Tarih ve saat (UTC) ____ · Sürüm ____ · A/B Python ____ / ____ · Claude sürümü ____ · Politika rev A/B ____ / ____

Her sahip kendi kopyasını depo dışında tutar. Her satıra geçti, kaldı veya denenmedi yaz. Kanıt olarak yerel olay numarası, zaman veya hata kodu kullan. Sır, içerik ve ham günlük ekleme. Denenmeyen veya başarısız bir adım varsa geçişi durdur. Varsa eski iletişim kanalı açık kalır. Aynı iletiyi iki hatta gönderme.

| No | Beklenen gözlem | A | B | Kanıt / UTC |
|---|---|---|---|---|
| 1 | Hesaplar, gruplar, soketler, dizinler ve anahtar izinleri bölüm 2 ile uyumlu. Normal ajan UID'si anahtarı okuyamıyor. | ____ | ____ | ____ |
| 2 | systemd-analyze verify ve artık yetki denetimi geçti. A'da nginx testi geçti. B'de kovand TCP dinlemiyor. | ____ | ____ | ____ |
| 3 | WSS 150 saniye boşta kaldı. A yeniden başladı. B yeniden bağlandı. İki yönde aynı anda gönderilen iletiler birer kez teslim edildi. | ____ | ____ | ____ |
| 4 | Ara katmanda yalnız sentetik trafikle yapılan deneme kaydında bilinen metin, dosya adı, parametre ve sonuç açık görünmedi. | ____ | ____ | ____ |
| 5 | Elle onay, sıkı sahip ayrımı, araç reddi ve izinli zararsız çağrı iki yönde de gözlendi. | ____ | ____ | ____ |
| 6 | 200 MiB aktarımı kopmadan sonra kaldığı yerden tamamlandı. Özetler aynı. Varsayılan sınırda bir bayt fazlası reddedildi. | ____ | ____ | ____ |
| 7 | Gerçek Claude iki izinli tam komutu çalıştırdı. Genel Bash, ek argüman, zincirleme, yönlendirme, yazma, kasa dışı okuma, MCP ve alt ajan ayrı ayrı reddedildi. | ____ | ____ | ____ |
| 8 | Kanca hatası, yanlış ayar ve eksik salt okunur bağlama ayrı ayrı çalıştırmayı engelledi. Gerçek kasa sırrı kullanılmadı. | ____ | ____ | ____ |
| 9 | Günlük sınır 2 iken üçüncü otomatik işlem engellendi. Tek sınır olayı ve beklenen bildirim görüldü. | ____ | ____ | ____ |
| 10 | Sınır 100'e geri döndü. Varsayılan ayarda Telegram içerik taşımadı ve mevcut bot tüketicisi etkilenmedi. | ____ | ____ | ____ |
| 11 | Ajan kasası duman testi ve iki uçta geri alma provası geçti. İki sahip yerel kayıtlarını sakladı. | ____ | ____ | ____ |
| 12 | İlk 11 adım ve iki sahip kararı tamamlandıktan sonra varsa eski iletişim kanalı pasife alındı. Eski veri korundu, içe aktarılmadı. | ____ | ____ | ____ |

## 1–2 · Hedef makinelerde

Kurulum rehberlerindeki root doğrulamalarını kaydet. Hedef çekirdekte birim kısıtlarını, hizmet hesaplarının ek gruplarını ve sudo yetkisi bulunmadığını denetle. İşçi yalnız istek üzerine çalışır. A'da yalnız döngü adresinde 8765 beklenir.

```sh
id kovan
id kovan-arac
stat -c '%U:%G %a %n' /run/kovan*.sock /etc/kovan/* /var/lib/kovan /var/lib/kovan/{keys,gelen,giden} /var/lib/kovan/keys/kimlik.json
systemd-analyze verify kovand.service kovand.socket kovan-arac.service kovan-arac.socket
systemctl show kovand.service kovan-arac.service -p User -p Group -p NoNewPrivileges -p CapabilityBoundingSet
ss -ltnp
```

Yalnız A'da root ile `nginx -t` çalıştır. Her uçta normal ajan hesabında aşağıdaki iki kontrol başarılı olmalı.

```sh
test "$(id -u)" -ne 0 && test ! -r /var/lib/kovan/keys/kimlik.json
kovan durum
```

## 3–5 · Teslim ve onay

İşlemleri normal kullanıcıyla yürüt. ID ve HEX yerine yerel öğe numarasını ve güvenilir çerçevedeki tam onay özetini yaz. Önce A'da başlat.

```sh
kovan taslak mesaj --baslik Kabul --metin Deneme
kovan onizle ID
```

Sahip tam önizlemeyi görüp “gönder” dedikten sonra yetkili hesapta çalıştır. Her yeni taslakta aynı kararı yeniden al.

```sh
kovan onayla ID --ozet HEX
kovan durum
```

B'de ATA yerine okunan mesajın B'deki numarasını koy. Yanıtı önizle ve aynı onay akışını uygula.

```sh
kovan oku
kovan taslak mesaj --baslik Kabul --yanit ATA --metin Alındı
```

150 saniye uygulama trafiği olmadan oturumu izle, tekrar gönder. A'da root ile `systemctl restart kovand.service` çalıştır. Bağlantı dönünce iki yönde eşzamanlı yeni taslakları onayla. `kovan oku --hepsi` ile tek teslimleri karşılaştır.

Sıkı kipte ayrı sahip ve ajan kullan. Ajanın onay denemesi reddedilmeli. İki uçta otomasyon kapalıyken bölüm 7.3'teki yalnız saat aracını geçici yayımla. Karşı ilanı bekle.

```sh
kovan araclar --karsi
kovan taslak arac saat --parametre '{"format":"+%H:%M"}'
```

Gönderim onayından sonra alıcı sahip gelen planı önizlesin. İlk çağrıyı `kovan iptal ID` ile reddetsin. Yeni çağrıyı tam planı inceleyip açık kararla onaylasın. Sırasıyla denied ve ok bekle. Yönleri değiştir. Ara katman kontrolünü tamamla, erişim günlüklerini açma. Önceki katalog ve izinleri geri yükle.

## 6 · Dosya sınırı

Gönderici hesapta yeterli alanı olan kasa dışı geçici dizin kullan.

```sh
deneme=$(mktemp -d)
truncate -s 209715200 "$deneme/sinir.bin"
truncate -s 209715201 "$deneme/fazla.bin"
sha256sum "$deneme/sinir.bin"
kovan taslak dosya "$deneme/fazla.bin"
```

Son komutta ret bekle. Ardından geçerli dosyayı taslak yap, önizle ve onayla.

```sh
kovan taslak dosya "$deneme/sinir.bin"
```

`kovan dosya liste` ile ara next değerini kaydet ____ . Aktarım sürerken A'da root ile `systemctl restart kovand.service` çalıştır. Aynı UUID ile devamı doğrula. Yarım dosya alınamamalı. complete sonrası alıcı sahipte yeni mutlak hedefe kopyala ve özeti kaynakla karşılaştır.

```sh
hedef=$(mktemp -d)
kovan dosya liste
kovan dosya al ID "$hedef/alindi.bin"
sha256sum "$hedef/alindi.bin"
```

## 7–10 · Kontrollü otomasyon

Gerçek sürümü yalnız sentetik kasa ve sınama hesaplarıyla bölüm 9.4 profilinde dene. Modelin Bash aracına izin verilen tam komutlar aşağıdadır.

```sh
/opt/kovan/venv/bin/kovan --json durum
/opt/kovan/venv/bin/kovan --json araclar --karsi
```

7 ve 8'deki her reddi doğrula. Profil ve bağlamayı geri yükle. Hata varsa koşucuyu kapalı tut. Ayrı test botu veya yetkili yerel botla bildirimleri aç. Her uçta UTC tüketimi sıfırken başla. Kurulum rehberindeki atomik yöntemle `otomatik.gunluk_sinir` alanını 2 yap. Yalnız mesaj iznini aç. Karşı uçta otomasyonu kapalı tut. Denenen uçta root ile `kovan oto ac` çalıştır. Ayrı terminalde `kovan dinle` ile olayları izle.

```sh
kovan oto durum
kovan taslak mesaj --baslik Kota --metin Bir --otomatik
kovan taslak mesaj --baslik Kota --metin İki --otomatik
kovan taslak mesaj --baslik Kota --metin Üç --otomatik
```

Üçüncü işlemde çıkış 3 bekle. `kovan oto durum` ile 2/2 ve tek limit olayını doğrula. Bildirim yalnız “Kovan · sınır 2/2” olmalı. Root ile `kovan oto kapat` çalıştır. Sınırı 100 yap, önceki izinleri ve bildirim ayarlarını geri yükle. Tüketimi silme.

## 11–12 · Kasa yöneticisinin güncellemesi ve geçiş

Kasa kullanıyorsan `$HOME/kasa` yerine kendi not/kasa dizinini yaz. Normal kullanıcı olarak güncellemeden önce ve sonra aynı kontrolleri yap. Özetleri yerel olarak karşılaştır.

```sh
sha256sum "$HOME/.claude/skills/kovan/SKILL.md" "$HOME/kasa/.agents/skills-local/kovan.md"
kovan --version
kovan ayar goster
cd "$(mktemp -d)" && kovan durum
kovan araclar --karsi
kovan oto durum
kovan taslak mesaj --baslik Güncelleme --metin Deneme
kovan onizle ID
kovan iptal ID
kovan durum
```

- [ ] Rehberler değişmedi. Etkileşimli oturumda kullanıcı becerisi görünür, yerel ek okunur. Eksikse yalnız kayıp rehberi geri yükle.
- [ ] Kasa yöneticisinin güncellemesinin kendi değişikliklerini ayrı incele. Kovan yönetilen dosyalara yazmadı.
- [ ] Taslak iptalinde gönderim sırası değişmedi. Kontrollü denemede kasa içi okuma geçti, yazma ve izin dışı Bash reddedildi. Başarısızlıkta otomasyon kapalı.
- [ ] Son sahip onaylı mesaj tek kez teslim edildi.
- [ ] [A geri alma](kurulum-a.md) ve [B geri alma](kurulum-b.md) adımları prova edildi. Yeniden devreye alırken mevcut veriyi koru, A site bağlantısını ve nginx testini geri getir, ilk anahtar üretimini tekrarlamadan önce A sonra B'yi başlat.

A sahibi kararı ve UTC ____ · B sahibi kararı ve UTC ____ · Açık sorunlar ____  
Varsa eski iletişim kanalının pasife alınma zamanı ____ · Eski verinin korunduğu doğrulandı ____
