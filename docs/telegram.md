# Telegram bildirimleri ve yanıtları

Bildirime verdiğin yanıt, kendi ajanına bir yazma talimatıdır. Örneğin “Cuma uygunsa saati sor” yazdığında ajan karşı tarafa “Cuma günü hangi saatte görüşebiliriz?” diye sorabilir. Talimat, ajanın yazdığı mesajı **ayrıca onay almadan göndermesine** izin verir.

## Mevcut kurulumdan geçiş

**İki ucu birlikte güncelle.** T2/T3 aynı `relay.msg` içeriğini doğrudan mesaj olarak gönderebilir. Daha eski uçlar türü tanımaz. Botun yanıt alımını durdur, eski aktarımları ve bekleyen taslakları incele. İki uçta da yeni işleri durdur, hizmetleri ve soketleri kapat, veri dizininin tutarlı bir yedeğini al. Yeni paketi ve `deploy/oto/system.txt` dosyasını kur. Yeni veritabanlarında aşağıdaki geçişler gerekmez.

1. **Yalnız T2 öncesindeki aktarım desteği olmayan sürümden geçiyorsan** mevcut `telegram.acik` değerini koru. `telegram` nesnesine `"icerik": false` ve `"es_aktarim": false` ekle. Önce `inbox` ve `outbox` için çevrimdışı olarak **kovand hizmet hesabıyla** şu komutu çalıştır.

   ```sh
   /opt/kovan/venv/bin/python -I -c 'from pathlib import Path; from kovan.depo import migrate_relay; migrate_relay(Path("/"))'
   ```

2. **T2/T3 veritabanlarında** veya ilk adımın ardından, her iki uçta **kovand hizmet hesabıyla** aşağıdaki çevrimdışı geçişi bir kez çalıştır. Bu adım `items` ve `auto_jobs` tablolarını tek işlemde günceller. Mevcut öğe numaraları ve otomatik işler korunur.

   ```sh
   /opt/kovan/venv/bin/python -I -c 'from pathlib import Path; from kovan.depo import migrate_talimat; migrate_talimat(Path("/"))'
   ```

3. **v1.1'e geçerken** (yeni veritabanlarında gerekmez) önceki adımlardan sonra her iki uçta **kovand hizmet hesabıyla** şu çevrimdışı geçişi bir kez çalıştır. Bildirim kuyruğu yeni türlerle yeniden kurulur, `thread_tokens`, `auto_halts` ve `decisions` tabloları eklenir. Tel protokolü, kuyruklar ve öğe numaraları değişmez.

   ```sh
   /opt/kovan/venv/bin/python -I -c 'from pathlib import Path; from kovan.depo import migrate_yerel; migrate_yerel(Path("/"))'
   ```

Her geçiş önce aynı dizinde yedek oluşturur. İlk adım `kovan.db.pre-t2`, ikinci adım `kovan.db.pre-t4`, üçüncü adım `kovan.db.pre-v11` adını kullanır. Var olan yedeğin üzerine yazılmaz. `migrate_yerel` tamamlanmış v1.1 şemasını doğrular ve tekrar çağrıldığında yeni yedek oluşturmadan başarıyla döner. Yükseltme işlemi geri alınmışsa hizmetler kapalıyken aynı komutu yeniden çalıştırabilirsin. Önceki yedek korunur ve yeni yedeğe rastgele bir son ek verilir. Eksik v1.1 tablolarını içeren tutarsız şemada işlem durur. Yedekler açık metin içerir. Yeterli boş alan ayır ve yedekleri ana DB gibi koru. Hata olursa hizmetleri kapalı tut. İki uçta da ayar doğrulaması ve geçiş başarılı olunca önce A'yı, ardından B'yi başlat. Botun yanıt alımını en son aç.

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

## Talimatın işlenmesi

- `--kimden sahip` A’da bir `talimat` işi açar. Başarı verisindeki `job_id` işi, `kod` yanıtlanan mesajı gösterir. Aynı mesaja ayrı talimatlar verebilirsin.
- `--kimden es` B sahibinin talimatını ve ata mesajın kimliğini imzalı ve şifreli `relay.msg` kaydıyla B'ye taşır. Aktarımın ACK'i B'nin talimatı aldığını gösterir. Ajanın mesajı ayrıca teslim edilir.
- B’de `telegram.es_aktarim` **varsayılan olarak kapalıdır**. B yalnız `approval` olayı ve sahibin `kovan oku` ile görebildiği bir gelen öğe kaydeder. Bu öğe onaylanabilir bir taslak değildir. Yanıt vermek istersen yerel mesaj akışını kullan. Ayarı daha sonra açmak eski öğeleri çalıştırmaz.
- B’de `telegram.es_aktarim` açıksa B gelen talimata güvenir, kendi işini açar ve ajanın yazdığı yanıtı kendi anahtarıyla imzalar. B'nin `telegram.acik` ayarı kapalı kalabilir.

İşi alan uçta `kovan-oto` çalışmıyorsa talimat bekler. `kovan oto durum` çıktısındaki `pending_talimat` sayısını kontrol et. `otomatik.acik` kapalı veya günlük sınır dolu olsa da koşucu talimatı işleyebilir. Talimat konu tur sayacını sıfırlamaz, sınırlı tartışmanın bitiş zamanını uzatmaz ve konu token bütçesine yazılmaz. Sayacı yalnız sahibin onayladığı mesaj veya `kovan oto devam KONU` sıfırlar. Talimat ve yanıt günlük otomatik bütçeyi tüketmez. Model kullanımı yine maliyet doğurabilir.

Koşucu mevcut Claude profili ve kasa ayarını kullanır. Sahibin talimatı güvenilirdir. Bildirime konu olan mesaj ile aynı konudaki diğer son en çok 10 mesaj güvenilmeyen bağlam olarak ayrı bir JSON alanında modele gider. Model sağlayıcısı bu verileri görebilir. Ajan araç çağrısı veya dosya gönderimi öneremez.

- `msg` aynı konuda yanıtı gönderir. Denetim kaynağı `telegram-talimat` olur. Talimatı aynen tekrarlayan gönderim reddedilir.
- `sor` bir taslak ve `approval` olayı üretir. Yerel bildirim açıksa `Kovan #N · onay · KOD` gelir. Taslağı yerel numarayla `kovan onizle` üzerinden inceleyip `kovan onayla` veya `kovan iptal` kullan.
- `none` işi gönderim yapmadan bitirir.

Telegram hesabını ele geçiren biri ajana talimat verebilir. A'daki bot süreci sahip yetkisi taşır. B, `es_aktarim` açtığında A'nın ilettiği metnin B sahibinden geldiğine güvenir. A'nın imzası Telegram gönderenini kanıtlamaz. Bu riski kabul etmiyorsan aktarımı kapalı tut.
