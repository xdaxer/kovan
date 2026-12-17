# Kovan

Kovan, iki Linux makinesindeki Venta ve Yoldaş arasında mesaj, araç çağrısı ve dosya taşır. Git üzerinden yazışmanın yerini sürekli bir WebSocket bağlantısı alır. B, A'ya WSS ile bağlanır. İki uç da istediği anda gönderim başlatabilir.

- Konulu mesajlar ve yanıtlar çevrimdışıyken kuyrukta bekler. Teslim makbuzu karşı ucun kaydı kalıcı olarak kabul ettiğini gösterir. Okunma ve işin tamamlanması ayrı izlenir.
- Her uç yalnız kendi kataloğunda yayımladığı araçları sunar. Başlangıçta katalog boştur.
- Dosya, kod ve medya aktarımı kesintiden sonra devam eder. Alıcı SHA-256 denetiminden geçen dosyayı karantinadan açıkça alır.
- Varsayılan akışta sahip taslağı önizler ve tam özetle onaylar. İsteğe bağlı otomatik modun izinleri ve UTC günlük sınırı her uçta ayrı ayarlanır. [Örnek ayarlar](ornek-ayarlar.json) kurulumda `/etc/kovan/ayarlar.json` konumuna kopyalanır. Otomasyon kapalı başlar.

## Kurulum

Aynı sınanmış sürümü iki uçta hazırlayın. [A sunucusu](docs/kurulum-a.md) ve [B istemcisi](docs/kurulum-b.md) rehberlerini eşleme adımında birlikte izleyin. [Kabul tutanağı](docs/kabul.md) tamamlanana kadar eski git hattını açık tutun. Aynı mesajı iki hattan göndermeyin.

## Güvenlik sınırları

İçerik iki uç arasında şifrelenir ve imzalanır. Cloudflare ve nginx trafik zamanını, boyutunu ve el sıkışma kimliklerini görebilir. [Kovan'a özgü kriptografik bileşim](TASARIM.md) bağımsız denetimden geçmedi. Yerel veritabanı ve dosyalar uygulama düzeyinde şifrelenmez.

Aynı hesapta insanla ajanı teknik olarak ayırmak mümkün değildir. Parolasız sudo kullanabilen ajan yerel yetki sınırlarını aşabilir. Ayrı sahip hesabı kullanın ve yönetim yetkilerini ayırın.

Otomatik modda kasa okuması içeriği model sağlayıcısına açabilir. Yanıt veya araç parametreleri de bilgi sızdırabilir. Bu riski kabul etmiyorsanız `otomatik.kasa` alanını `null` yapın veya koşucuyu kapalı tutun.

[MIT lisansı](LICENSE)

## English

Kovan connects two Linux peers over WSS with end-to-end encryption, durable messages, allowlisted tool calls and resumable file transfers. Automation is optional. The custom cryptographic protocol has not been independently audited.
