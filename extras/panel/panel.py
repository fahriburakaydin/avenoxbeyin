"""Beyin paneli: beyin web görünümü + Envanter + Kullanım.

Beyin'in kendi web sunucusunu (.claude/scripts/beyin_v3_web.py) olduğu gibi çalıştırır;
güvenlik denetimleri, oturum çerezi ve mevcut beş bölüm ona aittir. Bu dosya yalnız:
  - sayfaya iki bölüm ekler (Envanter, Kullanım; Jev açıksa Kullanım-Jev),
  - /api/panel/... uçlarını ekler (yalnız okuma),
  - kendi çalışma kaydını ayrı tutar, böylece `beyin.py web` ile çakışmaz.

Bu klasör (scripts/panel) beyin güncellemesinin yönettiği dosyalar arasında değildir; güncellemede
kaybolmaz. Güncellemeden sonra `python3 scripts/panel/panel.py kontrol` ile uyumu doğrula.

Kullanım (vault kökünde):
  python3 scripts/panel/panel.py            # aç
  python3 scripts/panel/panel.py durum | durdur | kontrol | usage-guncelle
"""
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
VAULT = HERE.parents[1]
sys.path.insert(0, str(VAULT / '.claude' / 'scripts'))
sys.path.insert(0, str(HERE))

import beyin_v3_web as web  # noqa: E402
import aios  # noqa: E402
import usage  # noqa: E402
import jev  # noqa: E402

RUNNING_NAME = 'panel-running.json'
INGEST_EVERY = 60  # saniye; Kullanım açıldığında en çok bu sıklıkla transkriptler yeniden taranır
STATIC_DIR = HERE / 'static'
MARKERS = ('</nav>', '</main>', '</head>')
_last_ingest = [0.0]
_injection = {'tamam': None, 'eksik': []}
_cli = []


def _static(name, kind):
    return (kind, (STATIC_DIR / name).read_text(encoding='utf-8'))


NAV = ('      <a href="#aios" data-gorunum="aios">Envanter</a>\n'
       '      <a href="#usage" data-gorunum="usage">Kullanım</a>\n'
       '      <a href="#usage-jev" data-gorunum="usage-jev">Kullanım-Jev</a>\n')
SECTIONS = """
    <section id="gorunum-aios" class="gorunum" hidden>
      <h1>Envanter</h1>
      <p class="aciklama">Ajanın sahip olduğu her şey: hafıza, kurallar, skill, hook, MCP, plugin, ajan ve komut. Bir kategoriye tıkla, alt gruplar ve öğeler açılır; öğeye tıklayınca yolu ve önizlemesi gelir. Yalnız okur.</p>
      <div id="aios-kartlar" class="aios-izgara"></div>
      <div id="aios-detay"></div>
    </section>
    <section id="gorunum-usage" class="gorunum" hidden>
      <h1>Kullanım</h1>
      <p class="aciklama">Token'lar nereye gidiyor. Kaynak: ~/.claude/projects transkriptleri, kalıcı ambara biriktirilir (state klasörü, vault dışı). Ölçülen değerler API'nin usage alanından; "tahmin" etiketliler karakter sayısından.</p>
      <div id="usage-icerik"><p class="bos">Yükleniyor…</p></div>
    </section>
    <section id="gorunum-usage-jev" class="gorunum" hidden>
      <h1>Kullanım-Jev</h1>
      <p class="aciklama">Jev çağrılarının kullanımı. Kaynak: jev-calls.jsonl. Fiyat scripts/panel/jev-fiyat.json dosyasından okunur.</p>
      <div id="jev-icerik"><p class="bos">Yükleniyor…</p></div>
    </section>
"""


def inject(page):
    """Beyin sayfasına iki bölüm ekler. İşaretlerden biri yoksa sayfa değişmeden döner."""
    missing = [m for m in MARKERS if m not in page]
    _injection.update({'tamam': not missing, 'eksik': missing})
    if missing:
        return page
    page = page.replace('</head>', '<link rel="stylesheet" href="/panel.css">\n'
                                   '<script src="/panel.js" defer></script>\n</head>', 1)
    page = page.replace('</nav>', NAV + '    </nav>', 1)
    page = page.replace('</main>', SECTIONS + '  </main>', 1)
    page = page.replace('<strong>Beyin Web</strong>', '<strong>Beyin Paneli</strong>', 1)
    return page


_original_index = web.ui.index_page


def index_page(*args, **kwargs):
    return inject(_original_index(*args, **kwargs))


def _limits(core):
    try:
        result = core.memory()
    except Exception:
        return {}
    return {f['ad']: f['sinir'] for f in result.get('dosyalar') or [] if f.get('sinir')}


def _int(value, default, low, high):
    try:
        return max(low, min(high, int(value)))
    except (TypeError, ValueError):
        return default


def _usage(state, query):
    if time.time() - _last_ingest[0] > INGEST_EVERY or query.get('yenile', [''])[0] == '1':
        usage.ingest(state)
        _last_ingest[0] = time.time()
    days = _int(query.get('gun', ['30'])[0], 30, 0, 3650)
    project = query.get('proje', [''])[0] or None
    day = query.get('tarih', [''])[0]
    day = day if re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) else None
    hour = query.get('saat', [''])[0]
    hour = int(hour) if hour.isdigit() and int(hour) < 24 else None
    return usage.summary(state, days=days or None, project=project, day=day, hour=hour)


def _jev(state, query):
    if not _cli:
        _cli.append(web.load_cli())
    day = query.get('gun', [''])[0]
    day = day if re.fullmatch(r'\d{4}-\d{2}-\d{2}', day) else None
    hour = query.get('saat', [''])[0]
    hour = int(hour) if hour.isdigit() and int(hour) < 24 else None
    return jev.summary(state, _cli[0], day=day, hour=hour)


class PanelHandler(web.Handler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if not url.path.startswith('/api/panel/'):
            return super().do_GET()
        if not self._guard():
            return
        if not self._session():
            self._fail(401, 'Oturum yok; paneli yeniden aç')
            return
        if self._runtime_changed():
            return
        self.server.touch()
        core = self.server.core
        query = urllib.parse.parse_qs(url.query)
        routes = {
            '/api/panel/durum': lambda: {'enjeksiyon': _injection, 'vault': str(core.vault)},
            '/api/panel/aios': lambda: {'kategoriler': aios.inventory(core.vault, core.state, _limits(core))},
            '/api/panel/saglik': lambda: aios.memory_health(core.vault),
            '/api/panel/onizle': lambda: aios.preview(core.vault, query.get('yol', [''])[0]),
            '/api/panel/usage': lambda: _usage(core.state, query),
            '/api/panel/jev': lambda: _jev(core.state, query),
            '/api/panel/oturum': lambda: usage.session_detail(core.state, query.get('id', [''])[0][:80]),
        }
        self._route(routes.get(url.path))


def install():
    """Beyin web modülüne paneli bağlar. Eksik bir parça varsa hangi parça olduğunu döndürür."""
    problems = []
    for name in ('Handler', 'WebServer', 'Core', 'STATIC', 'main', 'ui'):
        if not hasattr(web, name):
            problems.append('beyin_v3_web.' + name + ' yok')
    for name in ('_guard', '_session', '_runtime_changed', '_route', '_fail'):
        if not hasattr(web.Handler, name):
            problems.append('Handler.' + name + ' yok')
    if not hasattr(web, '_running_path') or not hasattr(web, 'RUNNING'):
        problems.append('çalışma kaydı (RUNNING) yok')
    if problems:
        return problems
    web.STATIC['/panel.css'] = _static('panel.css', 'text/css; charset=utf-8')
    web.STATIC['/panel.js'] = _static('panel.js', 'text/javascript; charset=utf-8')
    web.ui.index_page = index_page
    web.Handler = PanelHandler
    web.RUNNING = RUNNING_NAME
    return []


def check():
    """Güncellemeden sonra: panel hâlâ beyin web'e oturuyor mu?"""
    problems = install()
    if not problems:
        page = _original_index('kontrol', False)
        missing = [m for m in MARKERS if m not in page]
        if missing:
            problems.append('sayfada ekleme noktası yok: ' + ', '.join(missing))
        if 'gorunum' not in page or 'data-gorunum' not in page:
            problems.append('bölüm yapısı (gorunum / data-gorunum) değişmiş; Envanter ve Kullanım gezinmesi bozulabilir')
    for name in ('panel.css', 'panel.js'):
        if not (STATIC_DIR / name).is_file():
            problems.append('static/' + name + ' yok')
    version = (VAULT / '.beyin-version').read_text(encoding='utf-8').strip() if (VAULT / '.beyin-version').exists() else '?'
    if problems:
        print('Panel uyumsuz (beyin ' + version + '):')
        for p in problems:
            print('  - ' + p)
        print('Mevcut beş bölüm için `python3 beyin.py web` her zaman çalışır.')
        return 1
    print('Panel uyumlu (beyin ' + version + '). Ekleme noktaları ve sunucu parçaları yerinde.')
    return 0


def main(argv):
    command = argv[0] if argv else 'ac'
    if command == 'kontrol':
        return check()
    problems = install()
    if problems:
        print('Panel bu beyin sürümüne oturmuyor:\n  - ' + '\n  - '.join(problems))
        print('Ayrıntı: python3 scripts/panel/panel.py kontrol. Beş bölüm için: python3 beyin.py web')
        return 1
    if command == 'usage-guncelle':
        cli = web.load_cli()
        state = web._state_for(VAULT, cli)
        print(usage.ingest(state))
        return 0
    if command == 'ac':
        cli = web.load_cli()
        state = web._state_for(VAULT, cli)
        # İlk açılışta ambarı arka planda doldur; sayfa beklemesin.
        threading.Thread(target=lambda: (usage.ingest(state), _last_ingest.__setitem__(0, time.time())),
                         daemon=True).start()
    return web.main(argv or ['ac'], vault=VAULT)


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
