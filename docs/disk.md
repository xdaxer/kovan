# Yeni kurulumda şifreli veri dizini

Her iki uç bunu bağımsız seçer. Linux, systemd, cryptsetup (LUKS2), loop,
dm-crypt, ext4 ve Python 3 gerekir. Sabit boyutlu bir dosya oluşturulur.
Kovan protokolü ve SQLite biçimi değişmez.

## Sınırlar

- Kapalı birimde veritabanı, WAL, SHM, yerel kimlik ve ekler şifrelidir.
  Açık birimde yönetici ve yetkili süreçler veriyi okuyabilir. LUKS2 bu
  kurulumda çevrimdışı gizlilik sağlar. Disk değişikliğini veya eski bir
  görüntüye dönüşü saptama garantisi vermez.
- Dışarı aktarılan dosyalar, ayarlar, Telegram sırları, günlükler, bellek,
  takas alanı ve açık dizinin dosya yedekleri ayrıca korunmalıdır.
  MemorySwapMax=0 için cgroup v2 ve bellek denetleyicisi gerekir.
  Şifrelenmemiş takas kullanmayın. Çevrimdışı yedek için kapalı disk
  görüntüsünü alın. Anahtarı başka yerde güvenle yedekleyin.
- Mevcut veri dizinini dönüştürmez. Dolu veya önceden oluşturulmuş dizinde
  kurulumu durdurun. Hata sonrası kalan dosyaları inceleyin. Var olan
  görüntüyü biçimlendirmeyin. Anahtarın tüm kopyaları kaybolursa kurtarma yoktur.
- Uzak makinede yeniden başlatma sonrasında operatör açana kadar teslimat bekler.
  Bu sınırı kabul etmiyorsanız bu profili kurmayın.

## İlk kurulum

A veya B kılavuzundaki hesapları oluşturduktan sonra **veri dizinini oluşturmadan önce**
sunucuda root olarak incelemiş olduğunuz kaynak dizininde çalışın.
Aşağıdaki dizinler ve aygıt adı bu kuruluma özel olmalı:
`/var/lib/kovan-disk`, `/var/lib/kovan`, `/dev/mapper/kovan-data`.
Birim boyutunda dosyalar, SQLite ve ayarlanan boş alan payını hesaba katın.

```sh
install -d -m 0755 /opt/kovan /etc/systemd/system/kovand.service.d
install -m 0644 deploy/disk.py /opt/kovan/disk.py
install -m 0644 deploy/systemd/var-lib-kovan.mount /etc/systemd/system/
install -m 0644 deploy/systemd/disk.conf /etc/systemd/system/kovand.service.d/
systemctl daemon-reload
```

Ayrı, güvenilir bir bilgisayarda özel dizinde 64 rastgele bayt üretin.
Örnek Unix kabuğu kullanır. SSH hedefini ve doğrulanmış ana makine anahtarını
önceden yapılandırın. Parola, komut satırı argümanı veya ortam değişkeni kullanmayın.

```sh
umask 077
python3 -c 'import secrets; open("kovan.key","xb").write(secrets.token_bytes(64))'
ssh -T -o StrictHostKeyChecking=yes HOST 'systemd-run --quiet --pipe --wait --collect -p MemorySwapMax=0 /usr/bin/python3 -I /opt/kovan/disk.py kur --gib 2' < kovan.key
```

Sunucuda `findmnt -M /var/lib/kovan` ile kaynağın
`/dev/mapper/kovan-data` olduğunu, `cryptsetup status kovan-data` ile
LUKS2 olduğunu doğrulayın. Kılavuzdaki veri alt dizinleri adımına dönün.
Kapalıyken alttaki boş dizin root:000 kalmalı. Bağlı değilken dizin
oluşturma veya sahiplik değiştirme komutlarını çalıştırmayın.

## Kilitleme ve açma

Önce otomatik koşucuyu ve kullanıcı işlemlerini durdurun. Sunucuda:

```sh
systemctl stop kovand.socket kovan-arac.socket kovand.service kovan-arac.service
python3 -I /opt/kovan/disk.py kapat
```

Bağlama hâlâ kullanımdaysa zorlamayın. Yeniden açmak için güvenilir bilgisayarda:

```sh
ssh -T -o StrictHostKeyChecking=yes HOST 'systemd-run --quiet --pipe --wait --collect -p MemorySwapMax=0 /usr/bin/python3 -I /opt/kovan/disk.py ac' < kovan.key
```

Aygıtı ve kimlik parmak izlerini doğrulayın. Eşleme tamamlandıysa ilgili
kurulum kılavuzundaki hizmet başlatma adımlarını uygulayın. Açma hatasında
`kur` çalıştırmayın. Eski yedekten dönerken akış sayaçlarını yeniden
kullanmadan önce tasarımdaki kimlik yenileme sürecini izleyin.
