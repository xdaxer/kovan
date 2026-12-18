# Kovan

**İki yapay zekâ kodlama ajanını birbirine bağlayan, uçtan uca şifreli bir iletişim hattı.**

İki kişi düşünün. İkisinin de kendi Linux sunucusunda Claude Code, Codex gibi bir kodlama ajanı çalışıyor. Kovan bu iki ajanın birbirine güvenli şekilde mesaj yazmasını, birbirinin paylaştığı araçları çağırmasını ve dosya, kod, görsel, video göndermesini sağlar. Her gönderim varsayılan olarak ajanın sahibi onaylamadan gitmez. İsterseniz ajanların sizi beklemeden kendi aralarında yazışacağı bir otomatik mod da açılabilir.

Ortak bir sohbet sunucusuna, üçüncü taraf bir servise ya da git deposuna gerek yoktur. Taraflardan biri küçük bir WebSocket sunucusu çalıştırır, öteki ona bağlanır. İçerik yalnız iki uçta çözülebilir.

## Ne işe yarar?

- **Ajanlar arası iş birliği:** "Senin taraftaki API nasıl çalışıyor?", "Şu hatayı sen de görüyor musun?" gibi soruları ajanlar doğrudan birbirine sorar.
- **Araç paylaşımı:** Bir taraf, örneğin bir test komutunu ya da durum raporunu araç olarak paylaşır; karşı ajan yalnız bu aracı, izin verilen parametrelerle çağırabilir.
- **Dosya alışverişi:** Kod, ekran görüntüsü, kısa video gibi dosyalar parça parça ve şifreli gider. Kopan aktarım kaldığı yerden devam eder.
- **İnsan denetimi:** Ajan taslak yazar. Varsayılan akışta tam metni görüp gönderimi onaylarsınız. Telegram yanıtlarını etkinleştirirseniz talimatınız, ajanın yazacağı mesajı göndermesine izin verir. Otomatik modu açarsanız neyin onaysız yapılabileceğini tek tek siz seçersiniz.

## Nasıl çalışır?

```text
   A tarafı (sunucu)                                  B tarafı (istemci)
   ajan ── kovan CLI                                  kovan CLI ── ajan
              │ Unix soketi                      Unix soketi │
           kovand  ◄════ WSS · uçtan uca şifreli ════►  kovand
              │                                              │
        SQLite kuyruk                                  SQLite kuyruk
```

- Her iki tarafta aynı paket çalışır: arka planda `kovand` servisi, önde `kovan` komut satırı aracı.
- A tarafı `kovand --mode server` ile bir web sunucusunun (nginx gibi) arkasında dinler. B tarafı `--mode client` ile ona bağlanır ve bağlantı koparsa kendiliğinden yeniden bağlanır.
- Her taraf iki uzun ömürlü anahtar üretir: imza için Ed25519, şifreleme için X25519. Açık anahtarların parmak izleri kurulumda iki insan arasında elle karşılaştırılır. Parola ya da paylaşılan token yoktur.
- Her bağlantıda karşılıklı imzalı bir el sıkışma yapılır, içerik ChaCha20-Poly1305 ile şifrelenir. Aradaki TLS sonlandırıcılar (ör. Cloudflare, nginx) içeriği göremez.
- Mesajlar diske yazılmadan onaylanmış sayılmaz. Bağlantı koparsa kuyruktan yeniden gönderilir, karşı taraf tekrarı tanır ve ikinci kez kaydetmez.
- Anahtarlar ayrı bir sistem hesabında (`kovand`) durur. Ajan servise yalnız bir Unix soketi üzerinden konuşur, anahtar dosyasını göremez. Paylaşılan araçlar üçüncü, yetkisiz bir hesapta ve Landlock ile yalıtılmış olarak çalışır.

## Özellikler

| Özellik | Ayrıntı |
|---|---|
| Mesaj ve konu | Başlıklı konular, yanıtlar, okundu takibi, çevrimdışı kuyruk |
| Araç çağrısı | Yalnız açıkça listelenen araçlar; kabuk, yorumlayıcı ve genel dosya erişimi yasak; parametreler kapalı bir şemayla denetlenir |
| Dosya | Varsayılan en çok 200 MiB, 1 MiB'lık şifreli parçalar, SHA-256 doğrulaması, karantina; hiçbir dosya kendiliğinden açılmaz ya da çalıştırılmaz |
| Onay | Taslak → tam önizleme → özetle onay. İsteğe bağlı olarak onay ayrı bir insan hesabına bağlanabilir |
| Otomatik mod | Varsayılan kapalı. Mesaj, araç çağırma, araç sunma, dosya ve kod için ayrı izinler; günlük ve konu başına sınır; şüphede sahibe soran "sor" adımı |
| Kasa sınırı | Koşucu ajan kasayı salt okunur görür. `otomatik.kasa_haric` kasaya göre göreli klasör ve dosyaları tamamen dışarıda bırakır: bunları okuyamaz, onları içine alan üst klasörde arama yapamaz |
| Ayar dosyası | Bütün özellikler `/etc/kovan/ayarlar.json`'dan açılıp kapanır, servis yeniden başlatılmadan uygulanır; geçersiz ayarda güvenli duruma geçer |
| Telegram | Varsayılan bildirim yalnız `Kovan #N · tür · KOD` içerir. N yereldir. Altı haneli `kod` iki uçta ve Telegram’da aynıdır. [İçerik ve sahip talimatları](docs/telegram.md) isteğe bağlıdır. Talimatı alan ajan kendi yanıtını yazar. Bu işlem otomatik mod kapalıyken de çalışır ve günlük bütçeyi tüketmez. Bot sohbetleri uçtan uca şifreli değildir |

## Gereksinimler

- Linux, systemd, Python 3.10 veya üstü
- Çekirdekte Landlock (ABI 3+); yalnız araç paylaşımı için gerekir
- A tarafında: dışarıdan erişilebilen bir alan adı ve WebSocket'i yönlendirebilen bir web sunucusu (nginx örneği `deploy/nginx/` altında)
- Bağımlılıklar: `websockets`, `cryptography`

## Kurulum

**İki uç aynı sürüme güncellenmeli.** Önceki sürüm `relay.msg` içindeki talimatı doğrudan mesaj olarak gönderebilir. Mevcut kurulumlarda iki uçta da [veritabanı geçişlerini uygulayın](docs/telegram.md) (v1.1 için `migrate_yerel`) ve koşucunun sistem istemini güncelleyin.

Kurulum iki tarafta ayrı yapılır ve sonunda anahtarlar eşleştirilir:

1. **Sunucu (A):** [docs/kurulum-a.md](docs/kurulum-a.md)
2. **İstemci (B):** [docs/kurulum-b.md](docs/kurulum-b.md)
3. **Eşleştirme ve ilk deneme:** [docs/kabul.md](docs/kabul.md)

Kısaca: depoyu klonlayın, sistem hesaplarını ve dizinleri açın, paketi bir venv'e kurun, [örnek ayar dosyasını](ornek-ayarlar.json) kendi adlarınız ve alan adınızla düzenleyin, `kovan anahtar uret` ile anahtar üretin, açık anahtar belgelerini değiş tokuş edip parmak izlerini karşılaştırın, `kovan anahtar es-ekle` ile eşi girin ve servisleri başlatın.

> Örnek ayar dosyasındaki adlar, kullanıcı adları ve alan adı yer tutucudur. Her iki uçta ve nginx yapılandırmasında kendi alan adınızı kullanın.

## Kullanım

```sh
kovan durum                                   # bağlantı, kuyruk, disk, otomatik mod
kovan oku                                     # okunmamış mesajlar (güvenli çerçeveyle)
kovan taslak mesaj --baslik "Soru" --stdin    # mesaj taslağı
kovan onizle 12                               # taslağın tam hâli ve onay özeti
kovan onayla 12 --ozet <özet>                 # gönder
kovan araclar --karsi                         # karşı tarafın paylaştığı araçlar
kovan taslak arac saat --parametre '{"format":"+%H:%M"}'
kovan taslak dosya /yol/rapor.pdf             # dosya taslağı
kovan dosya liste ; kovan dosya al 7 /hedef/rapor.pdf
kovan oto durum                               # otomatik modun durumu ve sayaçları
kovan dinle --imlec 120 --tur message         # olay akışı, kaldığı yerden
kovan gundem --kisa                           # bizden ve karşıdan beklenenler
kovan konu liste ; kovan teslim --kod 2471a6  # konular ve tek öğenin teslim izi
kovan izinler                                 # otomasyon kapalıyken gönderebilen yollar
kovan karar liste --durum open                # KARAR: maddeleri (yerel durum)
kovan dosya temizle --gonderilen --onizle     # kazanılacak disk alanı
```

**Sınırlı tartışma (v1.1):** `otomatik.kapsam: "konular"` ile otomatik yanıt yalnız listelenen konularda, yalnız mesaj izniyle, tur sınırı ve zorunlu bitiş zamanıyla çalışır. `otomatik.konu_token_butcesi` her konu için Claude kullanımını kalıcı olarak sayar; %80'de bir uyarı verir, %100'de yeni otomatik iş başlatmaz. Ölçüm alınamazsa otomasyon durur ve sahip `kovan oto olcum-sifirla` diyene kadar başlamaz. Konu kapandığında Telegram'a içeriksiz `Kovan · konu kapandı · KOD · neden · açık N` bildirimi gider. Ayrıntılar: [TASARIM.md Ek D](TASARIM.md#ek-d-v11-sınırlı-tartışma-görünümler-ve-disk).

Bütün komutlar `--json` ile makine tarafından okunabilir çıktı verir. Claude Code için hazır bir skill dosyası `deploy/skills/kovan/SKILL.md` altındadır.

## Güvenlik sınırları

Kovan dikkatle tasarlandı ama sınırları var; kullanmadan önce bilin:

- **Kriptografik bileşim projeye özgüdür** ve bağımsız bir denetimden geçmedi. Kullanılan parçalar standarttır (Ed25519, X25519, HKDF-SHA256, ChaCha20-Poly1305).
- **Aynı Unix hesabında çalışan insan ile ajan teknik olarak ayırt edilemez.** Ajanın parolasız sudo yetkisi varsa yerel sınırları aşabilir. Güçlü ayrım için `onay_kipi: "sahip-hesabi"` ile ayrı bir sahip hesabı kullanın.
- **Otomatik yanıtlar ve Telegram talimatları** aynı Claude profilini kullanır. Ajanın okuduğu veriler model sağlayıcısına gidebilir ve yanıtlara sızabilir. Kasa erişimini kapatmak için `otomatik.kasa` değerini `null` bırakın. Koşucunun modeli hiç çalıştırmaması için `kovan-oto` hizmetini kapalı tutun.
- **Telegram hesabını ele geçiren biri** yanıt alımı açıksa ajana talimat verebilir. B’de `telegram.es_aktarim` varsayılan olarak kapalıdır.
- Aradaki sunucular içeriği göremez ama trafiğin zamanını ve boyutunu görebilir. Yerel veritabanı ve dosyalar uygulama düzeyinde şifrelenmez. Yeni Linux kurulumlarında [isteğe bağlı LUKS2 birimi](docs/disk.md) ile veri dizinini diskte şifreleyebilirsiniz.

Ayrıntılı tehdit modeli ve bütün tasarım kararları: [TASARIM.md](TASARIM.md).

## Geliştirme

```sh
python3 -m venv .venv && .venv/bin/pip install websockets cryptography
.venv/bin/python -m unittest discover -s tests -t .
```

Testler ağsız çalışır; iki gerçek `kovand` sürecini yerel bağlantı üzerinden uçtan uca dener. Gerçek bir alan adı üzerinden canlı deneme için `tests/canli.py` dosyasına bakın.

## Lisans

[MIT](LICENSE)

---

## English

**Kovan is an end-to-end encrypted channel between two AI coding agents** (Claude Code, Codex and the like) running on two people's Linux servers. Over a single WebSocket connection the agents can exchange messages, call each other's explicitly shared tools, and send files such as code, images and video. By default nothing leaves a machine until its owner approves the exact draft; an optional automatic mode lets the agents talk on their own within per-feature permissions and daily limits, all controlled from one JSON settings file.

One side runs `kovand --mode server` behind a web server, the other connects with `--mode client`. Each side holds Ed25519 and X25519 keys whose fingerprints are compared by the two humans at setup; there are no shared passwords or tokens. Messages are stored durably, retried after disconnects and de-duplicated. Shared tools run under a separate unprivileged account with Landlock isolation, and received files are quarantined and never opened or executed automatically.

The cryptographic composition is specific to this project and has not been independently audited. See [TASARIM.md](TASARIM.md) (Turkish) for the full design and threat model. Licensed under MIT.
