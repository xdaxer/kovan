# A sunucusu · Ubuntu ve Python 3.14

## 1. İlk kurulumu hazırla

[B istemcisi](kurulum-b.md) ile aynı doğrulanmış paket ve bağımlılık sürümlerini kullan. Güvenlik ve çökme testlerini üretim anahtarlarından önce tamamla. Varsa eski iletişim kanalını açık tut, aynı iletiyi iki hatta gönderme.

Komutları aksi belirtilmedikçe root oturumunda, gözden geçirilmiş ve root sahipli dağıtım kopyasının kökünde çalıştır. Geliştirme dizini ve kasa kurulum kaynağı olarak kullanılmaz. Her hatada dur. Mevcut ayarların üzerine ilk kurulum yapma.

```sh
python3.14 --version
python3.14 -m venv --help
systemctl --version
test -s /etc/ssl/certs/ca-certificates.crt
nginx -v
```

Yerel diskte fsync desteğini ve boş alanı doğrula. Komutlarda `ajan` yerine yerel ajan hesabını kullan. Mevcut hesap ve grupların kimliklerini, üyeliklerini ve kabuklarını denetle. Yalnız eksik olanları oluştur. Hizmet hesaplarına sudo verme.

```sh
groupadd --system kovan-istemci
groupadd --system kovan-sahip
groupadd --system kovan-katalog
useradd --system --user-group --home-dir /var/lib/kovan --no-create-home --shell /usr/sbin/nologin kovand
useradd --system --user-group --home-dir /var/empty/kovan-arac --no-create-home --shell /usr/sbin/nologin kovan-arac
usermod -aG kovan-katalog kovand
usermod -aG kovan-katalog kovan-arac
usermod -aG kovan-istemci ajan
```

Ayrı koşucuyu da `kovan-istemci` grubuna ekle. Sıkı onay kullanıyorsan SAHIP yerine ajandan ve koşucudan farklı mevcut insan hesabını yaz. Ajanı sahip grubuna ekleme.

```sh
usermod -aG kovan-istemci,kovan-sahip SAHIP
```

## 2. Paketi ve birimleri kur

```sh
install -d -o root -g root -m 0755 /opt/kovan /etc/kovan /var/empty/kovan-arac
install -d -o root -g root -m 0755 /opt/kovan/oto /opt/kovan/oto/empty
install -d -o kovand -g kovand -m 0700 /var/lib/kovan /var/lib/kovan/keys
install -d -o kovand -g kovand -m 0700 /var/lib/kovan/gelen /var/lib/kovan/giden
python3.14 -m venv /opt/kovan/venv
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
systemctl daemon-reload
systemctl cat kovand.service
```

Etkin komut `--mode server` içermeli. `client.conf` kurma. Henüz soketleri ve hizmetleri başlatma.

## 3. Yerel ayarları tamamla

`/etc/kovan/ayarlar.json` içinde `ad` için `Ajan A`, `es.ad` için `Ajan B`, dinleyici için `127.0.0.1:8765` ve `/ws` değerlerini doğrula. Üç yerel rol için mevcut hesapları yaz. Başlangıçta `otomatik.kasa` değeri `null` kalır. Yalnız günlük sınır isteniyorsa `otomatik.konu_tur_siniri` değerini 0 yap. Günlük sınır geçerli kalır.
Her iki uçta `es.url` içindeki `kovan.example.com` yer tutucusunu A sunucusunun gerçek alan adıyla değiştir. `wss://` ve `/ws` aynı kalır. Dört eş anahtarı ve iz alanını boş bırak. `otomatik.acik` false kalır. Ayrı sahipte `onay_kipi` için `sahip-hesabi`, aksi durumda aynı ajan ve sahip hesabıyla `ayni-hesap` seç.

Telegram isteğe bağlıdır. Botun `bot_token` değerini ve A sahibinin `chat_id` değerini güvenli düzenleyiciyle `/etc/kovan/telegram.json` içine dizge olarak yaz (kovand:kovand 0600). Sonra `telegram.acik` alanını aç. Sırları komut satırına, depoya veya günlüğe yazma.

Ortak bot kullanacaksan aynı dosyaya `"es_chat_id": "<B_SOHBET_KIMLIGI>"` alanını ekle. Yer tutucuyu `chat_id` ile aynı biçimde sıfır olmayan işaretli ondalık bir dizgeyle değiştir. Bot anahtarı yalnız A'da kalır. B, A'dan gelen mesaj, araç çağrısı veya sonucu kalıcı olarak kabul ettiğinde ya da dosya aktarımı tamamlandığında bot B'nin sohbetine varsayılan olarak yalnız A'daki kayıt numarasını ve türünü gönderir. `kovan ayar goster` çıktısında `es_chat_id` yalnız true veya false görünür. Yalnız yerel bildirim için alanı atla.

İki uç aynı sürüme güncellenmeli. `telegram.icerik` iki sohbeti birlikte etkiler. Açmadan önce [Telegram gizliliği, yanıtlar ve sürüm geçişini](telegram.md) incele.

Ayar değişiminde aynı dizinde tek bağlantılı normal geçici dosya kullan. Sahip ve kipi koru, dosyayı fsync ile eşitle, atomik olarak yeniden adlandır ve dizini eşitle. [Tasarım bölüm 7](../TASARIM.md) izinleri geçerlidir.

### nginx ve Cloudflare

Kurulumdan önce `deploy/nginx/kovan.conf` içindeki `server_name` değerini de aynı alan adıyla değiştir. Mevcut `snippets/cloudflare-origin.conf` dosyasının 443 ssl dinlediğini, geçerli origin sertifikasının alan adını kapsadığını ve 80 veya server_name satırını yinelemediğini doğrula. 8765 dışa açılmaz. Cloudflare proxy ve WebSockets açık, TLS Full (strict) olmalı. /ws için önbellek, yönlendirme ve tarayıcı doğrulaması kapalı kalır.

```sh
install -m 0644 deploy/nginx/kovan.conf /etc/nginx/sites-available/kovan.conf
ln -s /etc/nginx/sites-available/kovan.conf /etc/nginx/sites-enabled/kovan.conf
nginx -t && systemctl reload nginx
```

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

İki uçta doğrulama tamamlanınca önce A'yı başlat, ardından B'ye hazır olduğunu bildir.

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

### İsteğe bağlı ajan kasası rehberleri

Kasa kullanıyorsan `/home/ajan/kasa` yerine kendi not/kasa dizinini kullan. Yerel ek dizininin güncellemelerde korunduğunu doğrula. Normal kullanıcı olarak gözden geçirilmiş kaynak kökünden çalıştır. Önce kasa dizininin mevcut olduğunu doğrula. Mevcut rehberleri koru, farklılıkları elle uzlaştır.

```sh
kasa="$HOME/kasa"
test -d "$kasa" &&
mkdir -p "$HOME/.claude/skills/kovan" "$kasa/.agents/skills-local" &&
cp -n deploy/skills/kovan/SKILL.md "$HOME/.claude/skills/kovan/SKILL.md" &&
cp -n deploy/skills-local/kovan.md "$kasa/.agents/skills-local/kovan.md"
```

Kasa içindeki `.agents/skills`, `.claude/skills` ve `.claude/settings.json` yönetilen dosyalardır. Bunlara yazma. `.claude/settings.local.json` içine kanca ekleme. Kasa dışında kurulu koşucu kendi ayarını kullanır.

## 6. İsteğe bağlı otomasyon

Claude yoksa kullanıcı birimini kapalı bırak. Özel kullanıcı ad alanları, Claude oturumu, [bölüm 9.4](../TASARIM.md) kısıtları ve kabuldeki olumsuz denemeler doğrulanmadan etkinleştirme. Farklı kasa için kullanıcı birimine aynı yolu `ReadOnlyPaths=` ile ekle. Kasa değişirse birimi yeniden başlat ve bağlamanın salt okunur olduğunu yeniden doğrula. Sürüm veya ayar özeti değişince denemeleri tekrarla.

Root olarak oturum dışında çalışmayı etkinleştir.

```sh
loginctl enable-linger ajan
```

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
unlink /etc/nginx/sites-enabled/kovan.conf
nginx -t && systemctl reload nginx
```

Yalnız bu kurulumda oluşturulan site bağlantısını kaldır. Linger önceden kapalıysa ve başka hizmet gerektirmiyorsa `loginctl disable-linger ajan` ile geri al. Duran sistemde `/var/lib/kovan` tamamını (DB, WAL, SHM, gelen, giden ve anahtarlar) ve `/etc/kovan` politikalarını izinleriyle birlikte erişimi sınırlı şifreli yedekte koru. Varsa eski iletişim kanalına dön. Belirsiz teslimleri iki sahip uzlaştırmadan yeniden gönderme. Eski sayaçlarla ağa çıkma. DB kaybında [bölüm 3.4](../TASARIM.md) yenilemesini uygula.
