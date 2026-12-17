# B istemcisi · Linux ve Python 3.10 veya üzeri

## 1. İlk kurulumu hazırla

[A sunucusu](kurulum-a.md) ile aynı doğrulanmış paket ve bağımlılık sürümlerini kullan. Güvenlik ve çökme testlerini üretim anahtarlarından önce tamamla. Varsa eski iletişim kanalını açık tut, aynı iletiyi iki hatta gönderme.

Komutları aksi belirtilmedikçe root oturumunda, gözden geçirilmiş ve root sahipli dağıtım kopyasının kökünde çalıştır. Dışa TCP 443 erişimini doğrula. nginx, DNS kaydı veya gelen port gerekmez. Her hatada dur. Mevcut ayarların üzerine ilk kurulum yapma.

Ön koşullar (2026-12-17 eki):

- Çekirdekte Landlock açık olmalı (araç işçisi ABI 3+ ister): `grep -q landlock /sys/kernel/security/lsm && echo ok`. Yoksa araç paylaşımı çalışmaz, mesaj ve dosya çalışır.
- Kaynak: `git clone https://github.com/xdaxer/kovan.git /opt/kovan/src` (root sahipli kopya; komutları bu dizinde çalıştır).
- Hizmet hesabı `kovand` adındadır. Makinede eski bir `kovan` hesabı varsa ona dokunma; çakışma yoktur.
- Kurulumdan sonra isteğe bağlı canlı yol testi: Örnek alan adını değiştirdikten sonra A tarafı kendi kovand'ını kısa süre durdurup `KOVAN_CANLI_URL=wss://kovan.example.com/ws python -m unittest tests.canli` çalıştırabilir; B için gerekmez.

```sh
python3 --version
python3 -m venv --help
systemctl --version
test -s /etc/ssl/certs/ca-certificates.crt
```

CA deposu farklı konumdaysa dağıtımın sistem deposunu kontrol et. Yerel diskte fsync desteğini ve boş alanı doğrula. Mevcut hesap ve grupların kimliklerini, üyeliklerini ve kabuklarını denetle. Yalnız eksik olanları oluştur. Hizmet hesaplarına sudo verme. Aşağıdaki AJAN yerine mevcut kullanıcı adını yaz.

```sh
groupadd --system kovan-istemci
groupadd --system kovan-sahip
groupadd --system kovan-katalog
useradd --system --user-group --home-dir /var/lib/kovan --no-create-home --shell /usr/sbin/nologin kovand
useradd --system --user-group --home-dir /var/empty/kovan-arac --no-create-home --shell /usr/sbin/nologin kovan-arac
usermod -aG kovan-katalog kovand
usermod -aG kovan-katalog kovan-arac
usermod -aG kovan-istemci AJAN
```

Ayrı koşucuyu da `kovan-istemci` grubuna ekle. SAHIP yerine ajandan ve koşucudan farklı mevcut insan hesabını yaz. Ajanı sahip grubuna ekleme.

```sh
usermod -aG kovan-istemci,kovan-sahip SAHIP
```

## 2. Paketi ve birimleri kur

```sh
install -d -o root -g root -m 0755 /opt/kovan /etc/kovan /var/empty/kovan-arac
install -d -o root -g root -m 0755 /opt/kovan/oto /opt/kovan/oto/empty
install -d -o kovand -g kovand -m 0700 /var/lib/kovan /var/lib/kovan/keys
install -d -o kovand -g kovand -m 0700 /var/lib/kovan/gelen /var/lib/kovan/giden
python3 -m venv /opt/kovan/venv
/opt/kovan/venv/bin/python -m pip install .
/opt/kovan/venv/bin/python -m pip check
ln -s /opt/kovan/venv/bin/kovan /usr/local/bin/kovan
install -o root -g kovand -m 0640 ornek-ayarlar.json /etc/kovan/ayarlar.json
install -o root -g kovan-katalog -m 0640 /dev/null /etc/kovan/araclar.json
printf '%s\n' '{"surum":1,"araclar":[]}' > /etc/kovan/araclar.json
install -o root -g root -m 0644 deploy/oto/settings.json /opt/kovan/oto/settings.json
install -o root -g root -m 0644 deploy/oto/system.txt /opt/kovan/oto/system.txt
install -m 0644 deploy/systemd/kovand.socket deploy/systemd/kovand.service /etc/systemd/system/
install -m 0644 deploy/systemd/kovan-arac.socket deploy/systemd/kovan-arac.service /etc/systemd/system/
install -d -m 0755 /etc/systemd/user
install -m 0644 deploy/systemd/kovan-oto.service /etc/systemd/user/
install -d -m 0755 /etc/systemd/system/kovand.service.d
install -m 0644 deploy/systemd/client.conf /etc/systemd/system/kovand.service.d/client.conf
systemctl daemon-reload
systemctl cat kovand.service
```

İlk başlatmadan önce ekin önceki ExecStart değerini temizleyip `--mode client` seçtiğini doğrula. B hiçbir aşamada sunucu olarak başlamamalı. Henüz soketleri ve hizmetleri başlatma.

## 3. Yerel ayarları tamamla

`/etc/kovan/ayarlar.json` içinde `ad` değerini `Ajan B`, `es.ad` değerini `Ajan A` yap. `yerel.ajan`, `yerel.sahip` ve `yerel.kosucu` alanlarına mevcut yerel hesapları yaz. Başlangıçta kasayı kapalı tut. Her iki uçta da `/opt/kovan/oto/system.txt` dosyasını aynen kullan.
Her iki uçta `es.url` içindeki `kovan.example.com` yer tutucusunu A sunucusunun gerçek alan adıyla değiştir. `wss://` ve `/ws` aynı kalır. Dört eş anahtarı ve iz alanını boş bırak. `otomatik.acik` false kalır. B için ayrı sahip hesabı kullan. Aşağıdaki alanları örnek ayara işle, diğer alanları koru.

```json
{
  "onay_kipi": "sahip-hesabi",
  "otomatik": {
    "kasa": null,
    "konu_tur_siniri": 10
  }
}
```

Telegram isteğe bağlıdır. Yalnız bu uca ait `bot_token` ve `chat_id` dizgelerini güvenli düzenleyiciyle `/etc/kovan/telegram.json` içine yaz (kovand:kovand 0600). Sonra `telegram.acik` alanını aç. Sırları komut satırına, depoya veya günlüğe yazma.

İki uç aynı sürüme güncellenmeli. Ortak botta B'nin kendi bildirimlerini açması gerekmez. A üzerinden gelen yanıtların yerel sahip onayını beklemesi için `telegram.es_aktarim` kapalı kalsın. [Telegram güven ilişkisi ve sürüm geçişini](telegram.md) incele.

Ayar değişiminde aynı dizinde tek bağlantılı normal geçici dosya kullan. Sahip ve kipi koru, dosyayı fsync ile eşitle, atomik olarak yeniden adlandır ve dizini eşitle. [Tasarım bölüm 7](../TASARIM.md) izinleri geçerlidir.

## 4. İki uçta çevrimdışı eşle

Her iki uçta hizmetler ve soketler kapalıyken yalnız ilk kurulumda anahtarları ve ilk DB'yi oluştur.

```sh
kovan anahtar uret
kovan --json anahtar goster
```

Yalnız `data` nesnesini açık belge olarak karşıya ver. Gelen belgeyi depo dışında BELGE yoluna kaydet. Belge kanalından bağımsız, kimliği doğrulanmış insan kanalında **iki tam parmak izini** karşılaştır. Eksik veya farklıysa dur. ED ve X yerine bağımsız doğrulanan tam değerleri yaz.

```sh
kovan anahtar es-ekle BELGE --ed-fp ED --x-fp X
kovan ayar dogrula
systemd-analyze verify kovand.service kovand.socket kovan-arac.service kovan-arac.socket
```

## 5. İlk bağlantıyı denetle

İki uçta doğrulama tamamlanınca A hazır olana kadar bekle, sonra B'yi başlat.

```sh
systemctl enable --now kovan-arac.socket kovand.socket kovand.service
systemctl is-active kovand.service
```

Grup üyelikleri için yeni kullanıcı oturumu aç. Gerekirse eski grupları kullanan kullanıcı yöneticisini kontrollü yeniden başlat. Yetkili normal hesapla iki uçta aynı akışı ve karşılıklı kid değerlerini doğrula.

```sh
kovan durum
kovan araclar --karsi
kovan oto durum
```

[Kabul tutanağında](kabul.md) önce elle mesaj ve dosya adımlarını tamamla.

## 6. İsteğe bağlı otomasyon

Claude yoksa kullanıcı birimini kapalı bırak. Özel kullanıcı ad alanları, Claude oturumu, [bölüm 9.4](../TASARIM.md) kısıtları ve kabuldeki olumsuz denemeler doğrulanmadan etkinleştirme. Farklı kasa için kullanıcı birimine aynı yolu `ReadOnlyPaths=` ile ekle. Kasa değişirse birimi yeniden başlat ve bağlamanın salt okunur olduğunu yeniden doğrula. Sürüm veya ayar özeti değişince denemeleri tekrarla.

Koşucu hesabında çalıştır.

```sh
systemctl --user daemon-reload
systemctl --user enable --now kovan-oto.service
kovan oto durum
```

Genel otomasyon hâlâ kapalıdır. Her sahip kendi izinlerini inceledikten sonra o uçta root olarak açabilir.

```sh
kovan oto ac
```

## 7. Geri alma

İki uçta yeni gönderimleri kes. Root olarak `kovan oto kapat`, ardından etkinse koşucu hesabında `systemctl --user disable --now kovan-oto.service` çalıştır. Normal kullanıcıyla `kovan durum` üzerinden son teslimleri kaydet. Acil durumda kuyruk beklemeden root olarak iki uçta durdur.

```sh
systemctl disable --now kovand.socket kovand.service kovan-arac.socket
systemctl stop kovan-arac.service
```

Duran sistemde `/var/lib/kovan` tamamını (DB, WAL, SHM, gelen, giden ve anahtarlar) ve `/etc/kovan` politikalarını izinleriyle birlikte erişimi sınırlı şifreli yedekte koru. Varsa eski iletişim kanalına dön. Belirsiz teslimleri iki sahip uzlaştırmadan yeniden gönderme. Eski sayaçlarla ağa çıkma. DB kaybında [bölüm 3.4](../TASARIM.md) yenilemesini uygula.
