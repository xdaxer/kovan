# Telegram bildirimleri ve yanıtları

**İki uç aynı sürüme güncellenmeli.** Eski uç `relay.msg` türünü tanımadığında bağlantıyı kapatır. Onaylanmış kayıt kuyrukta kalır.

## Mevcut kurulumdan geçiş

İki uçta da yeni işleri durdur, hizmetleri ve soketleri kapat, veri dizininin tutarlı bir yedeğini al. Yeni paketi kur. Her iki `ayarlar.json` dosyasında `telegram.acik` değerini koru ve `telegram` nesnesine `"icerik": false` ile `"es_aktarim": false` ekle. Örnek ayarda üç alan da zorunludur.

Önceki sürümün veritabanında `inbox` ve `outbox` tür kısıtları değişir. Yalnız bu sürümden geçiyorsan iki uçta da aşağıdaki çevrimdışı adımı **kovand hizmet hesabıyla** bir kez çalıştır. Yeni kurulumda bu adımı atla.

```sh
/opt/kovan/venv/bin/python -I -c 'from pathlib import Path; from kovan.depo import migrate_relay; migrate_relay(Path("/"))'
```

İşlem önce aynı dizinde `kovan.db.pre-t2` yedeğini oluşturur, var olan yedeğin üzerine yazmaz. İki tabloyu tek işlemde günceller ve makbuzları denetler. Yedekte açık metinler vardır. Yeterli boş alan ayır ve yedeği ana DB gibi koru. Hata olursa hizmetleri kapalı tut. İki uçta da ayar doğrulaması ve geçiş başarılı olunca önce A'yı, ardından B'yi başlat.

## Gizlilik ve ortak bot

Telegram bot sohbetleri uçtan uca şifreli değildir. A'da `telegram.acik` bildirim gönderimini ve sahibin `telegram-yanit` komutunu açar. [A kurulumundaki](kurulum-a.md) `chat_id` A sahibine, isteğe bağlı `es_chat_id` B sahibine aittir. B'ye bot anahtarı kopyalama.

A'daki `telegram.icerik` iki sohbeti birlikte etkiler. Açılırsa Telegram mesaj başlığını ve metnini, araç adını ve parametrelerini, sonuç durumunu, çıkış kodunu ve stdout'u veya dosya adını ve boyutunu görebilir. Gönderim denemesindeki ayar bekleyen bildirimlere de uygulanır. Metin ilk satırla birlikte en çok 4096 karakterdir. Kırpılan metin `…` ile biter. Tam metin için `kovan oku --hepsi` kullan.

Örneğin `Kovan #18 · mesaj · 2471a6` bildirimi B'de 20 numaralı öğeye ait olabilir. İki uçta da `kovan --json oku --hepsi` çıktısındaki `kod` alanı `2471a6` olur. Kod, tireleri kaldırılmış UUID'nin ilk altı küçük hex karakteridir.

## A'daki ayrı bot süreci

`kovand` yalnız `sendMessage` çağırır. Yanıt işleme ayrı bot sürecinde isteğe bağlıdır. Etkinleştirirsen `getUpdates` tüketicisi sohbet ve gönderen kimliklerini, yanıtlanan mesajın gerçekten bu botun bildirimi olduğunu ve güncellemenin daha önce işlenmediğini doğrulamalı. Rolü ve numarayı kullanıcı metninden alma. Yalnız özgün `Kovan #N · mesaj · KOD` ilk satırındaki N'yi kullan. Her iki sohbet için de bu A'nın yerel numarasıdır.

Bot, A'daki sahip yetkisiyle aşağıdaki iki çağrıdan birini yapar. Örnekte N 12'dir. Komutu sabit argümanlarla, kabuk kullanmadan başlat. Yanıt metnini UTF-8 olarak standart girdiye yazıp girdiyi kapat. Bot günlüklerine girdi veya komut çıktısı yazma.

```sh
kovan telegram-yanit --kimden sahip --n 12 --stdin
kovan telegram-yanit --kimden es --n 12 --stdin
```

Elle yanıt verirken `--n 12` yerine `--kod 2471a6` kullanabilirsin. İkisi birlikte kullanılamaz. CLI etkin akışın tamamını okundu işareti koymadan tarar. Eşleşen mesaj yoksa çıkış kodu 4, birden fazla öğe eşleşirse 5 olur. Çakışmada özgün bildirimin A'daki numarasını doğrulayıp `--n` kullan.

- A sahibinin yanıtı aynı konuda doğrudan onaylanır. Başarı, yerel kuyruğa alındığını gösterir.
- B sahibinin yanıtı A'dan B'ye imzalı ve şifreli aktarılır. B'de `telegram.es_aktarim` kapalıyken taslak oluşur. B sahibi `kovan onizle` ile taslağı kontrol edip `kovan onayla` veya `kovan iptal` kullanabilir. Burada B'nin yerel taslak numarası geçerlidir.
- B'de `telegram.es_aktarim` açıksa B yanıtı kendi adına imzalayıp gönderir. Bu izin B'nin `telegram.acik` ve otomasyon ayarlarından bağımsızdır. İki yolda da otomatik bütçe harcanmaz.

Telegram hesabını ele geçiren biri yanıt yazabilir. A'daki bot süreci sahip yetkisi taşır. B, `es_aktarim` açtığında A'nın ilettiği metnin B sahibinden geldiğine güvenir. Bunu bağımsız olarak doğrulayamaz. Bu riski kabul etmiyorsan varsayılan yerel onayı koru.
