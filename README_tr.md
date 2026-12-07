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
- **Ayarlar...**: Modem IP, kullanıcı adı, şifre, bekleme süresi, API portu ve başlangıç ayarlarını kaydeder (`%APPDATA%\ZTEWanControl\config.json`).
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

### Masaüstü Kısayolları Oluşturma

Modeminizi tek tıkla kontrol etmek için masaüstü kısayolları oluşturabilirsiniz:
- **Windows**: Masaüstüne sağ tıklayın -> Yeni -> Kısayol. İndirdiğiniz `.exe` dosyasının yolunu seçin ve sonuna parametreyi ekleyin (örnek: `C:\yol\zte_wan_control.exe reconnect`).
- **Linux**: Bir `.desktop` dosyası veya `./zte_wan_control reconnect` komutunu çalıştıran basit bir bash script oluşturabilirsiniz.

Alternatif olarak, API sunucusunu arka planda açık bırakıp tarayıcınızdan sadece `http://localhost:8000/reconnect` adresine giden bir kısayol oluşturabilir veya `curl http://localhost:8000/reconnect` komutunu çalıştırabilirsiniz.

## Yasal Uyarı
Bu projenin ZTE veya Türk Telekom ile hiçbir resmi bağlantısı yoktur. Kullanım riski tamamen size aittir.
