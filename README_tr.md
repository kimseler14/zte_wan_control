# ZTE WAN Control

ZTE marka modemlerin (özellikle Türk Telekom ZTE modemlerinde test edilmiştir) WAN (İnternet) bağlantısını kontrol etmek için geliştirilmiş, hafif ve çapraz platform destekli bir CLI ve API aracı. Bu araç ile modemi yeniden başlatmanıza gerek kalmadan internet durumunuzu görebilir, bağlantıyı açıp/kapatabilir ve IP değiştirmek için hızlıca yeniden bağlanabilirsiniz.

[🇬🇧 Click here for English README](README.md)

## Özellikler

- **Durum Sorgulama**: WAN bağlantısının Açık (Enabled) veya Kapalı (Disabled) olduğunu kontrol edin.
- **İnterneti Aç / Kapat (Enable / Disable)**: İnternet bağlantınızı sorunsuzca kesin veya yeniden bağlayın.
- **Yeniden Bağlan (Reconnect)**: Dinamik IP adresinizi yenilemek için bağlantıyı otomatik olarak kesip yeniden açın. Modem resetlemeye göre çok daha hızlıdır!
- **Yerel API Sunucusu**: Diğer uygulamalardan, scriptlerden veya masaüstü kısayollarından modeminizi kontrol etmek için hafif bir HTTP API sunucusu çalıştırın.
- **Zorunlu Şifre Ekranını Atlama**: Türk Telekom modemlerinde sıkça karşılaşılan "Şifrenizi Değiştirin" ekranını otomatik olarak atlar.
- **Windows Sistem Tepsisi (System Tray)**: Sağ altta (bildirim alanında) çalışan simge ile tek tıkla IP değiştirme, WAN açma/kapatma, güncel IP görüntüleme ve kopyalama, ayarlar penceresi, yerel API sunucusu ve Windows ile otomatik başlatma desteği.
- **OpenCode Limit İzleyici**: Yerel OpenCode veritabanını (veritabanı okunamıyorsa OpenCode günlüğünü) kota/hız limiti hataları (`provider.free-limit`, `provider.quota`, HTTP 429/402) için izler **ve** ayarlanabilir bir zaman aralığında (varsayılan 60 dakikada bir) WAN IP adresinizi modem üzerinden otomatik olarak yeniler; bekleme süresi, sınırlı yeniden deneme ve masaüstü bildirimleri içerir. Sistem tepsisi uygulaması içinde veya `watch-opencode` CLI ile arka planda çalışır.
- **Çapraz Platform**: Linux, Windows (7/8/8.1/10/11) ve macOS üzerinde çalışır. Bağımsız çalıştırılabilir (exe/bin) dosyaları mevcuttur!

## İndirme ve Kurulum

İşletim sisteminize uygun çalıştırılabilir dosyayı **[Releases (Sürümler)](../../releases/latest)** sayfasından doğrudan indirebilirsiniz.
*Derlenmiş (pre-compiled) dosyaları kullanırsanız bilgisayarınızda Python yüklü olmasına gerek yoktur!*

Eğer kaynak koddan çalıştırmayı tercih ederseniz:
```bash
git clone https://github.com/kimseler14/zte_wan_control.git
cd zte_wan_control
pip install -r requirements.txt
python zte_wan_control.py --help
```

## Kullanım

### Windows Sistem Tepsisi (Sağ Alt İkon) Modu

`ZTEWanControl.exe` dosyasına çift tıkladığınızda (veya parametresiz / `tray` parametresiyle çalıştırdığınızda) sağ alt bildirim alanında simge olarak açılır:

- **IP Değiştir (Yeniden Bağlan)**: Tek tıkla WAN bağlantısını kesip yeniden bağlayarak yeni IP alır ve bildirim gösterir (`Eski IP -> Yeni IP`).
- **Güncel IP'yi Kopyala / Durumu Yenile**: Anlık dış IP adresinizi ve WAN durumunu gösterir, tek tıkla panoya kopyalar.
- **İnterneti Aç / Kapat**: Modem WAN bağlantısını menüden açıp kapatır.
- **Yerel API Sunucusu**: Yerel HTTP API sunucusunu (`127.0.0.1:<port>`) arka planda açıp kapatır.
- **OpenCode Limit İzleyici (<durum>)**: OpenCode limit izleyiciyi tepsi menüsünden açıp kapatır; etiket anlık durumu gösterir (`İzliyor`, `Yenileniyor`, `Beklemede`, `Log Yedek`, `Hata`, `Kapalı`). Kontrol paneli de izleyici durumunu gösterir ve `İzleyiciyi Aç/Kapat` düğmesini içerir.
- **Kalan süre, IP geçmişi ve kayıtlar**: kontrol paneli ve tepsi menüsü bir sonraki zamanlanmış yenilemeye kalan süreyi gösterir (`Sonraki otomatik yenileme: ...`); panel geçmiş genel IPv4 adreslerini (zaman damgasıyla, tekilleştirilmiş ve `%APPDATA%\ZTEWanControl\ip_history.json` dosyasında kalıcı) listeler; `Kayıtları Göster` düğmesi tüm IP geçmişini ve en son izleyici olay kayıtlarını (`opencode_watcher.log`) gösteren pencereyi açar.
- **Ayarlar...**: Modem IP, kullanıcı adı, şifre, bekleme süresi, API portu, başlangıç ayarları, OpenCode izleyici ayarları (`OpenCode Limit İzleyiciyi Başlat` onay kutusu, isteğe bağlı DB/log yolları, bekleme süresi, en fazla deneme, yoklama aralığı, yeniden deneme gecikmesi) ve zamanlanmış IP yenileme ayarlarını (`Saatlik Otomatik IP Yenilemeyi Etkinleştir` onay kutusu, dakika cinsinden aralık) kaydeder (`%APPDATA%\ZTEWanControl\config.json`).
- **Windows ile Başlat**: Yönetici izni gerektirmeden Windows açılışında otomatik çalışmayı açıp kapatır.

Windows'ta `.exe` dosyasını kendiniz derleyip kurmak için:
```powershell
.\build_windows.ps1 -Install -StartAfterInstall
```

### Komut Satırı (CLI)

```bash
# WAN Durumunu kontrol et
./zte_wan_control status --ip 192.168.1.1 --user admin --password admin

# İnterneti Kapat
./zte_wan_control disable --ip 192.168.1.1 --user admin --password admin

# İnterneti Aç
./zte_wan_control enable --ip 192.168.1.1 --user admin --password admin

# Yeniden Bağlan (IP Değiştir)
./zte_wan_control reconnect --ip 192.168.1.1 --user admin --password admin --delay 5.0
```

*Not: Varsayılan IP adresi `192.168.1.1`, kullanıcı adı ve şifre ise `admin`/`admin` şeklindedir. Sizin bilgileriniz de aynıysa `--ip`, `--user` ve `--password` parametrelerini yazmanıza gerek yoktur.*

### API Modu

Aracı arka planda bir API sunucusu olarak çalıştırabilir ve modeminizi basit HTTP istekleriyle kontrol edebilirsiniz. Ev otomasyonu (Home Assistant vb.), Stream Deck cihazları veya masaüstü kısayolları için mükemmeldir.

```bash
# 8000 portunda API sunucusunu başlat
./zte_wan_control api --port 8000
```

#### API Uç Noktaları (Endpoints)
API çalışırken aşağıdaki HTTP GET veya POST isteklerini atabilirsiniz:

- `GET http://localhost:8000/status`
  Dönen Yanıt: `{"success": true, "status": "Enabled"}`

- `GET / POST http://localhost:8000/disable`
  Dönen Yanıt: `{"success": true}`

- `GET / POST http://localhost:8000/enable`
  Dönen Yanıt: `{"success": true}`

- `GET / POST http://localhost:8000/reconnect`
  Dönen Yanıt: `{"success": true}`

### OpenCode Limit İzleyici

`ZTEWanControl`, yerel OpenCode kurulumunuzu ücretsiz kota / hız limiti hataları için izleyebilir ve yeni bir genel IP almak için WAN bağlantısını otomatik olarak yeniden bağlayabilir. Ayrıca WAN bağlantısını periyodik bir zamanlamayla (varsayılan 60 dakikada bir) yeniler; yani izleyici iki tetikleyiciye bakar: bir OpenCode limit olayı veya zamanlanmış aralık.

- **Kaynaklar**: OpenCode SQLite veritabanını salt okunur olarak okur (`opencode.db`, `session_message` tablosu); veritabanı yoksa, kilitliyse veya okunamıyorsa OpenCode günlüğüne (`log/opencode.log`) düşer. Günlükte yalnızca yapılandırılmış kota/limit göstergesi içeren `level=ERROR` satırları eşleştirilir.
- **Tetikleyiciler**: `provider.free-limit`, `provider.quota` veya HTTP 429/402 durum kodu içeren satır/olaylar (aborted, invalid, transport, 400 ve 401 hataları hariç tutulur); ayrıca izleyici başladığından veya son yenilemeden (hangi tetikleyici olursa olsun) itibaren ayarlanan aralık geçtiğinde zamanlanmış zamanlayıcı yeniler. İki tetikleyici aynı tek uçuşlu kilidi ve bekleme süresini paylaşır.
- **Davranış**: Limit olayından veya zamanlanmış aralıktan sonra izleyici, tepsi arayüzü ve yerel API ile aynı tek uçuşlu işlem kilidini alır, `reconnect_wan` çalıştırır (en fazla `1 + opencode_max_retries` deneme), patlamaların ve yinelenen `assistant`/`idle` çiftlerinin yalnızca bir yenileme tetiklemesi için bekleme süresi uygular ve her sonuç için masaüstü bildirimi gönderir (`IP Değiştirildi`, `IP Değişmedi`, `IP Değişimi Doğrulanamadı`, `İnternet Bağlantısı Yok`, `IP Değiştirme Başarısız`). Mevcut oturumlar otomatik olarak sürdürülmez.
- **Varsayılanlar** (`config.json` içinde saklanır):

| Anahtar | Varsayılan | Anlamı |
| --- | --- | --- |
| `opencode_watch_enabled` | `true` | İzleyiciyi tepsi uygulamasıyla otomatik başlat |
| `opencode_db_path` | `""` | OpenCode `opencode.db` yolu; boşsa `XDG_DATA_HOME` tanımlıysa `$XDG_DATA_HOME/opencode/opencode.db`, değilse `~/.local/share/opencode/opencode.db` |
| `opencode_log_path` | `""` | OpenCode günlük yolu; boşsa aynı OpenCode veri klasörü altında `log/opencode.log` |
| `opencode_poll_interval` | `2.0` | Yoklama aralığı (saniye, en az `0.5`) |
| `opencode_cooldown` | `60.0` | Otomatik yenilemeler arasındaki en kısa süre (saniye) |
| `opencode_max_retries` | `1` | İlk başarısız/değişmeyen denemeden sonraki yeniden deneme sayısı (`0` = deneme yok) |
| `opencode_retry_delay` | `5.0` | Denemeler arasındaki bekleme (saniye) |
| `interval_renew_enabled` | `true` | OpenCode limit olaylarının yanında zamanlanmış aralıkta da WAN yenile |
| `interval_renew_minutes` | `60.0` | Zamanlanmış yenileme aralığı (dakika, en az `1.0`) |

- **Ayarlar penceresi alanları**: `OpenCode Limit İzleyiciyi Başlat` onay kutusu, DB yolu (isteğe bağlı), günlük yolu (isteğe bağlı), bekleme süresi (sn), en fazla deneme sayısı, yoklama aralığı (sn), yeniden deneme gecikmesi (sn), `Saatlik Otomatik IP Yenilemeyi Etkinleştir` onay kutusu ve otomatik IP yenileme aralığı (dakika). Geçersiz sayılar Kaydet sırasında reddedilir ve çalışan izleyici değiştirilmez.
- **Arka plan CLI**:

```bash
# İzleyiciyi ön planda çalıştır (belirtilmeyen değerler için kayıtlı config.json kullanılır)
./zte_wan_control watch-opencode

# Tek yoklama döngüsü çalıştır ve çık (scriptler / testler için)
./zte_wan_control watch-opencode --once

# İzleyici seçeneklerini açıkça geçersiz kıl
./zte_wan_control watch-opencode --db-path /path/to/opencode.db --log-path /path/to/opencode.log \
  --poll-interval 2.0 --cooldown 60.0 --max-retries 1 --retry-delay 5.0 \
  --interval-minutes 60

# Yalnızca OpenCode limit olayları (zamanlanmış yenilemeyi kapat)
./zte_wan_control watch-opencode --no-interval
```

`watch-opencode` komutu `tkinter`, `PIL` veya `pystray` içe aktarmaz; belirtilmeyen `--ip`, `--user`, `--password` ve `--delay` bayrakları `config.json` dosyasından okunur. Aynı anda yalnızca bir izleyici çalışabilir: tepsi uygulaması ve CLI süreçler arası bir kilidi paylaşır; ikinci bir izleyici başlatmak iki kez çalışmak yerine hatayla çıkar.

### Masaüstü Kısayolları Oluşturma

Modeminizi tek tıkla kontrol etmek için masaüstü kısayolları oluşturabilirsiniz:
- **Windows**: Masaüstüne sağ tıklayın -> Yeni -> Kısayol. İndirdiğiniz `.exe` dosyasının yolunu seçin ve sonuna parametreyi ekleyin (örnek: `C:\yol\zte_wan_control.exe reconnect`).
- **Linux**: Bir `.desktop` dosyası veya `./zte_wan_control reconnect` komutunu çalıştıran basit bir bash script oluşturabilirsiniz.

Alternatif olarak, API sunucusunu arka planda açık bırakıp tarayıcınızdan sadece `http://localhost:8000/reconnect` adresine giden bir kısayol oluşturabilir veya `curl http://localhost:8000/reconnect` komutunu çalıştırabilirsiniz.

## Yasal Uyarı
Bu projenin ZTE veya Türk Telekom ile hiçbir resmi bağlantısı yoktur. Kullanım riski tamamen size aittir.
