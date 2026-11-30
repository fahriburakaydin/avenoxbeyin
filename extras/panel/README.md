# Panel (isteğe bağlı başlangıç paketi)

`beyin.py web` görünümüne iki salt okunur bölüm ekler. İkisi de vault'a yazmaz, model çağırmaz.

- **Envanter:** ajanın sahip olduğu her şey kategori kartlarıyla: hafıza, kurallar, skill'ler,
  hook'lar, MCP, entegrasyonlar, plugin'ler, ajanlar, komutlar. Karta tıklayınca alt gruplar açılır,
  öğeye tıklayınca yolu ve önizlemesi gelir. Hafıza kartı her katmanın ne tuttuğunu, nerede durduğunu,
  ne zaman yüklendiğini ve sınırını gösterir; kırık `[[bağlantı]]` kontrolü de yapar.
- **Kullanım:** token'ların nereye gittiği. Günlük, model, proje, ana oturum ve alt ajan, oturumlar,
  en pahalı istekler ve alt ajanlar, oturum açılış yükü, araç çıktıları ve hook bağlamı.
- **Kullanım-Jev** (yalnız Jev açıksa): günlük çağrı, gecikme medyanı ve p95, hata oranı, cache
  isabeti ve girdi token. Kaynak state klasöründeki `jev-calls.jsonl`.

İlk sürüm yalnız Claude Code'u okur (`~/.claude`, `~/.claude.json` ve oturum dökümleri).

## Kurulum

Bu paket çekirdek kurulumun parçası değildir, kurucu onu kendiliğinden getirmez. Klasörü kasanın
içine `scripts/panel/` olarak kopyala, sonra vault kökünde:

```text
python3 scripts/panel/panel.py            # aç (tarayıcıda açılır)
python3 scripts/panel/panel.py durum      # çalışıyor mu
python3 scripts/panel/panel.py durdur     # kapat
python3 scripts/panel/panel.py kontrol    # beyin güncellemesinden sonra uyum kontrolü
python3 scripts/panel/panel.py usage-guncelle   # token ambarını elle doldur
```

`beyin.py web` ayrı çalışmaya devam eder; ikisi ayrı çalışma kaydı tuttuğu için aynı anda açık olabilir.

## Nasıl bağlanır

Panel `beyin_v3_web` kodunu kopyalamaz, içeriden çağırır. Güvenlik denetimleri, `Host` ve `Origin`
kontrolü, oturum belirteci ve mevcut bölümler beyin web'e aittir. Panel yalnız:

- sayfaya iki gezinme bağlantısı ve iki bölüm ekler,
- `/api/panel/...` uçlarını ekler (yalnız okuma, aynı oturum denetimiyle),
- CSP'ye uymak için betik ve stili ayrı dosyadan verir (`static/`), satır içi kod kullanmaz.

Bedeli: beyin web'in iç yapısı değişirse panel oturmayabilir. `kontrol` komutu hangi parçanın
değiştiğini söyler. Panel açılmazsa mevcut bölümler `python3 beyin.py web` ile her zaman açılır.
3.15.0 ve 3.19.0 ile `kontrol` geçti.

## Veri ve gizlilik

- **Token ambarı:** `<state klasörü>/panel-usage.sqlite3`, vault dışında. Claude Code eski dökümleri
  varsayılan olarak 30 gün sonra siler; panel her açılışta yeni ve değişen dökümleri ambara yazar,
  böylece geçmiş birikir.
- **Ölçülen:** her API cevabının usage alanı (girdi, çıktı, cache yazma, cache okuma). Aynı cevabın
  akış satırları tek sayılır.
- **Tahmin:** araç çıktıları, hook bağlamı ve açılış bileşenleri karakter sayısından (4 karakter ≈ 1
  token). Panelde "tahmin" etiketiyle görünür.
- **Para birimi:** Kullanım'da yok. Kullanım-Jev'de yalnız `jev-fiyat.json` dosyasına yazdığın fiyatla;
  dosyada `null` varsa panel "fiyat girilmedi" der.
- **Önizleme:** yalnız vault ve `~/.claude` altındaki dosyalar. `visibility: private` notların ve
  adında `credentials` geçen dosyaların içeriği gösterilmez; SQLite ve JSONL dosyaları açılmaz.

## Dosyalar

- `panel.py`: sunucuyu başlatır, beyin web'e iki bölüm ve `/api/panel/...` uçlarını ekler.
- `aios.py`: envanter (yalnız okur).
- `usage.py`: döküm okuyucu, ambar ve özet sorguları.
- `jev.py`: Jev çağrı günlüğü özeti ve maliyet.
- `jev-fiyat.json`: dolar / milyon token fiyatı.
- `static/panel.js`, `static/panel.css`: arayüz.
