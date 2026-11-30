"""Token kullanımı: Claude Code transkriptlerinden kalıcı ambar ve panel özetleri.

Kaynak: ~/.claude/projects/<proje>/<oturum>.jsonl ve <oturum>/subagents/agent-*.jsonl.
Claude Code eski transkriptleri siler (varsayılan 30 gün); bu yüzden her okumada satırlar
state klasöründeki ambara yazılır ve dosya silinse de ambarda kalır. Vault'a hiçbir şey yazılmaz.

Ölçülen: her API cevabının usage alanı (input, output, cache yazma 5m/1h, cache okuma).
Tahmin: araç sonuçları, hook bağlamı ve açılış bileşenleri yalnız karakter olarak ölçülür;
token karşılığı CHARS_PER_TOKEN oranıyla tahmin edilir ve panelde öyle etiketlenir.
"""
import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

PROJECTS = Path.home() / '.claude' / 'projects'
DB_NAME = 'panel-usage.sqlite3'
CHARS_PER_TOKEN = 4.0  # kaba oran; yalnız "tahmin" diye etiketlenen değerlerde kullanılır
SCHEMA_VERSION = 4
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, mtime REAL, size INTEGER, session TEXT,
  project TEXT, agent_id TEXT, agent_type TEXT, agent_desc TEXT, seen REAL);
CREATE TABLE IF NOT EXISTS requests(file TEXT, key TEXT, ts TEXT, day TEXT, session TEXT, project TEXT,
  model TEXT, agent_type TEXT, prompt_idx INTEGER, ctx_idx INTEGER, inp INTEGER, out INTEGER, cc5 INTEGER,
  cc1h INTEGER, cr INTEGER, PRIMARY KEY(file, key));
CREATE TABLE IF NOT EXISTS prompts(file TEXT, idx INTEGER, session TEXT, ts TEXT, text TEXT,
  PRIMARY KEY(file, idx));
CREATE TABLE IF NOT EXISTS sessions(session TEXT PRIMARY KEY, title TEXT, project TEXT, first_ts TEXT,
  last_ts TEXT);
CREATE TABLE IF NOT EXISTS startup(session TEXT PRIMARY KEY, ts TEXT, project TEXT, first_ctx INTEGER,
  parts TEXT);
CREATE TABLE IF NOT EXISTS hooks(file TEXT, session TEXT, project TEXT, id TEXT, day TEXT, hook TEXT, chars INTEGER,
  PRIMARY KEY(file, id));
CREATE TABLE IF NOT EXISTS tools(file TEXT, session TEXT, project TEXT, id TEXT, day TEXT, tool TEXT, chars INTEGER,
  PRIMARY KEY(file, id));
-- Aynı API cevabı, araç sonucu ya da hook eki birden çok transkriptte olabilir (çatallanan ve devam ettirilen
-- oturumlar geçmişi yeni dosyaya kopyalar). Sorgular bu görünümleri kullanır: her kimlik bir kez, ilk oturuma sayılır.
CREATE VIEW IF NOT EXISTS ureq AS SELECT * FROM (
  SELECT r.*, ROW_NUMBER() OVER (PARTITION BY r.key ORDER BY COALESCE(s.first_ts, r.ts), r.file) rn
  FROM requests r LEFT JOIN sessions s ON s.session = r.session) WHERE rn = 1;
CREATE VIEW IF NOT EXISTS utools AS SELECT * FROM tools WHERE rowid IN (SELECT MIN(rowid) FROM tools GROUP BY id);
CREATE VIEW IF NOT EXISTS uhooks AS SELECT * FROM hooks WHERE rowid IN (SELECT MIN(rowid) FROM hooks GROUP BY id);
CREATE INDEX IF NOT EXISTS req_session ON requests(session);
CREATE INDEX IF NOT EXISTS req_day ON requests(day);
"""


def db_path(state):
    return Path(state) / DB_NAME


def connect(state):
    con = sqlite3.connect(str(db_path(state)), timeout=30)
    con.row_factory = sqlite3.Row
    row = None
    try:
        row = con.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    except sqlite3.OperationalError:
        pass
    if row is not None and row['value'] != str(SCHEMA_VERSION):
        # Biçimi değişen türetilmiş tablolar baştan kurulur; requests ve prompts korunur.
        con.executescript('DROP VIEW IF EXISTS ureq; DROP VIEW IF EXISTS utools; DROP VIEW IF EXISTS uhooks; '
                          'DROP TABLE IF EXISTS hooks; DROP TABLE IF EXISTS tools;')
    con.executescript(SCHEMA)
    row = con.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    if row is None:
        con.execute("INSERT INTO meta VALUES('schema', ?)", (str(SCHEMA_VERSION),))
        con.commit()
    elif row['value'] != str(SCHEMA_VERSION):
        # Şema değişti: dosyalar yeniden okunur. Silinmiş transkriptlerin satırları korunur,
        # çünkü yalnız hâlâ diskte olan dosyaların satırları yeniden yazılır.
        con.execute('UPDATE files SET mtime=-1')
        con.execute("UPDATE meta SET value=? WHERE key='schema'", (str(SCHEMA_VERSION),))
        con.commit()
    return con


def _project_name(folder):
    name = folder.name
    home = '-' + str(Path.home()).strip('/').replace('/', '-') + '-'
    if name.startswith(home):
        name = name[len(home):]
    elif name == home.rstrip('-'):
        return 'ev klasörü (~)'
    if name.startswith('Library-Application-Support-Claude'):
        return 'Claude Desktop scratch'
    if name.startswith(('-private-tmp-', '-tmp-', 'private-tmp-')):
        return 'geçici klasör'
    if name.startswith('Developer-'):
        name = name[len('Developer-'):]
    return name or folder.name


def _local_day(ts):
    try:
        return datetime.fromisoformat(ts.replace('Z', '+00:00')).astimezone().strftime('%Y-%m-%d')
    except (ValueError, AttributeError):
        return None


def _text_len(content):
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for part in content:
            if isinstance(part, dict):
                if part.get('type') == 'text':
                    total += len(part.get('text') or '')
                elif part.get('type') == 'image':
                    total += 0
                else:
                    total += len(json.dumps(part, ensure_ascii=False))
            else:
                total += len(str(part))
        return total
    return len(json.dumps(content, ensure_ascii=False)) if content is not None else 0


def _prompt_text(message):
    content = message.get('content')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(p, dict) and p.get('type') == 'tool_result' for p in content):
            return None
        texts = [p.get('text') for p in content if isinstance(p, dict) and p.get('type') == 'text']
        return '\n'.join(t for t in texts if t) or None
    return None


def _joined(value):
    if isinstance(value, list):
        return sum(len(v) if isinstance(v, str) else len(json.dumps(v, ensure_ascii=False)) for v in value)
    if isinstance(value, str):
        return len(value)
    return len(json.dumps(value, ensure_ascii=False)) if value else 0


# Açılış bileşenleri: attachment türü -> (etiket, karakteri veren alanlar)
STARTUP_PARTS = {
    'prompt_snapshot': ('Sistem istemi', ('systemPrompt',)),
    'instructions': ('CLAUDE.md ve kural dosyaları', ('files',)),
    'skill_listing': ('Skill listesi', ('content',)),
    'agent_listing_delta': ('Ajan listesi', ('addedLines',)),
    'mcp_instructions_delta': ('MCP yönergeleri', ('addedBlocks',)),
    'deferred_tools_delta': ('Ertelenmiş araç adları', ('addedLines',)),
    'session_context': ('Oturum bağlamı', ('context',)),
    'environment': ('Ortam bilgisi', ('snapshot',)),
}


def _instruction_chars(files):
    total = 0
    if isinstance(files, list):
        for item in files:
            if isinstance(item, dict):
                total += len(item.get('content') or '')
    return total


def parse_file(path, session, project, agent_type):
    """Bir transkripti okuyup satırları döndürür; hiçbir şey yazmaz."""
    requests, prompts, hooks, tools = {}, [], {}, {}
    tool_names = {}
    title, first_ts, last_ts = None, None, None
    startup_parts, first_ctx, startup_ts, seen_assistant = {}, None, None, False
    prompt_idx, ctx_idx = -1, 0
    with open(path, encoding='utf-8', errors='replace') as handle:
        for line in handle:
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            kind = entry.get('type')
            ts = entry.get('timestamp')
            if ts:
                first_ts = first_ts or ts
                last_ts = ts
            if kind in ('ai-title', 'custom-title', 'summary'):
                value = entry.get('customTitle') or entry.get('aiTitle') or entry.get('summary')
                if value:
                    # Kullanıcının verdiği ad otomatik başlıktan önce gelir.
                    if kind == 'custom-title' or not title or not title[1]:
                        title = (value, kind == 'custom-title')
                continue
            if kind == 'attachment':
                att = entry.get('attachment') or {}
                atype = att.get('type')
                if atype == 'hook_additional_context':
                    name = att.get('hookName') or att.get('hookEvent') or 'hook'
                    ident = entry.get('uuid') or f'{name}:{ts}:{len(hooks)}'
                    hooks[ident] = (_local_day(ts) or '', name, _joined(att.get('content')))
                    if not seen_assistant:
                        label = 'Hook bağlamı: ' + name
                        startup_parts[label] = startup_parts.get(label, 0) + _joined(att.get('content'))
                elif not seen_assistant and atype in STARTUP_PARTS:
                    label, fields = STARTUP_PARTS[atype]
                    if atype == 'instructions':
                        chars = _instruction_chars(att.get('files'))
                    else:
                        chars = sum(_joined(att.get(f)) for f in fields)
                    startup_parts[label] = startup_parts.get(label, 0) + chars
                continue
            message = entry.get('message')
            if not isinstance(message, dict):
                continue
            if kind == 'user':
                content = message.get('content')
                if isinstance(content, list):
                    for part in content:
                        if isinstance(part, dict) and part.get('type') == 'tool_result':
                            ident = part.get('tool_use_id') or f'{ts}:{len(tools)}'
                            name = tool_names.get(part.get('tool_use_id'), 'bilinmeyen')
                            tools[ident] = (_local_day(ts) or '', name, _text_len(part.get('content')))
                if entry.get('isMeta') or entry.get('isCompactSummary'):
                    continue
                text = _prompt_text(message)
                if text and not text.startswith('<local-command') and not text.startswith('<command-name>'):
                    prompt_idx += 1
                    prompts.append((prompt_idx, ts, text[:400]))
                continue
            if kind != 'assistant':
                continue
            content = message.get('content')
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get('type') == 'tool_use':
                        tool_names[part.get('id')] = part.get('name') or 'bilinmeyen'
            usage = message.get('usage')
            model = message.get('model')
            if not isinstance(usage, dict) or not model or model == '<synthetic>':
                continue
            key = (message.get('id') or '') + ':' + (entry.get('requestId') or '')
            if key == ':':
                key = entry.get('uuid') or str(len(requests))
            cache = usage.get('cache_creation') or {}
            cc_total = int(usage.get('cache_creation_input_tokens') or 0)
            cc1h = int(cache.get('ephemeral_1h_input_tokens') or 0)
            cc5 = int(cache.get('ephemeral_5m_input_tokens') or 0)
            if cc5 + cc1h != cc_total:
                cc5 = max(cc_total - cc1h, 0)
            row = [ts, _local_day(ts), model, max(prompt_idx, 0), 0,
                   int(usage.get('input_tokens') or 0), int(usage.get('output_tokens') or 0),
                   cc5, cc1h, int(usage.get('cache_read_input_tokens') or 0)]
            old = requests.get(key)
            if old is None:
                ctx_idx += 1
                row[4] = ctx_idx
                requests[key] = row
            elif row[6] > old[6]:  # akışta aynı cevap birden çok satır yazar; en büyük çıktıyı tut
                row[4] = old[4]
                requests[key] = row
            if not seen_assistant:
                seen_assistant = True
                first_ctx = row[5] + row[7] + row[8] + row[9]
                startup_ts = ts
    return {
        'requests': requests, 'prompts': prompts, 'hooks': hooks, 'tools': tools,
        'title': title[0] if title else None, 'first_ts': first_ts, 'last_ts': last_ts,
        'startup': (startup_ts, first_ctx, startup_parts) if first_ctx is not None and agent_type is None else None,
    }


def _discover():
    if not PROJECTS.is_dir():
        return
    for folder in sorted(PROJECTS.iterdir()):
        if not folder.is_dir():
            continue
        project = _project_name(folder)
        for path in folder.glob('*.jsonl'):
            yield path, path.stem, project, None, None, None
        for path in folder.glob('*/subagents/agent-*.jsonl'):
            session = path.parent.parent.name
            agent_id = path.stem[len('agent-'):]
            meta = path.with_name(path.stem + '.meta.json')
            agent_type, desc = 'bilinmeyen', None
            try:
                data = json.loads(meta.read_text(encoding='utf-8'))
                agent_type = data.get('agentType') or agent_type
                desc = data.get('description')
            except (OSError, ValueError):
                pass
            yield path, session, project, agent_id, agent_type, desc


def ingest(state, progress=None):
    """Değişen transkriptleri ambara yazar. Silinmiş dosyaların satırları kalır."""
    if not _lock.acquire(blocking=False):
        return {'durum': 'zaten_calisiyor'}
    try:
        con = connect(state)
        started, changed, scanned = time.time(), 0, 0
        known = {r['path']: (r['mtime'], r['size']) for r in con.execute('SELECT path, mtime, size FROM files')}
        for path, session, project, agent_id, agent_type, desc in _discover():
            scanned += 1
            try:
                st = path.stat()
            except OSError:
                continue
            if known.get(str(path)) == (st.st_mtime, st.st_size):
                continue
            data = parse_file(path, session, project, agent_type)
            f = str(path)
            with con:
                for table in ('requests', 'prompts', 'hooks', 'tools'):
                    con.execute(f'DELETE FROM {table} WHERE file=?', (f,))
                con.executemany(
                    'INSERT INTO requests VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    [(f, k, r[0], r[1], session, project, r[2], agent_type, r[3], r[4], r[5], r[6], r[7], r[8], r[9])
                     for k, r in data['requests'].items()])
                con.executemany('INSERT INTO prompts VALUES(?,?,?,?,?)',
                                [(f, i, session, ts, text) for i, ts, text in data['prompts']] if agent_type is None else [])
                con.executemany('INSERT OR REPLACE INTO hooks VALUES(?,?,?,?,?,?,?)',
                                [(f, session, project, i, d, n, c) for i, (d, n, c) in data['hooks'].items()])
                con.executemany('INSERT OR REPLACE INTO tools VALUES(?,?,?,?,?,?,?)',
                                [(f, session, project, i, d, n, c) for i, (d, n, c) in data['tools'].items()])
                if agent_type is None:
                    row = con.execute('SELECT title, first_ts FROM sessions WHERE session=?', (session,)).fetchone()
                    title = data['title'] or (row['title'] if row else None)
                    first = min(x for x in (data['first_ts'], row['first_ts'] if row else None) if x) if (data['first_ts'] or row) else None
                    con.execute('INSERT OR REPLACE INTO sessions VALUES(?,?,?,?,?)',
                                (session, title, project, first, data['last_ts']))
                    if data['startup']:
                        ts, ctx, parts = data['startup']
                        con.execute('INSERT OR REPLACE INTO startup VALUES(?,?,?,?,?)',
                                    (session, ts, project, ctx, json.dumps(parts, ensure_ascii=False)))
                con.execute('INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?,?)',
                            (f, st.st_mtime, st.st_size, session, project, agent_id, agent_type, desc, time.time()))
            changed += 1
            if progress:
                progress(scanned, changed)
        con.execute("INSERT OR REPLACE INTO meta VALUES('last_ingest', ?)", (datetime.now().astimezone().isoformat(timespec='seconds'),))
        con.commit()
        con.close()
        return {'durum': 'tamam', 'taranan': scanned, 'guncellenen': changed, 'sure_sn': round(time.time() - started, 1)}
    finally:
        _lock.release()


# --- panel sorguları --------------------------------------------------------

def _total(a=''):
    return f'({a}inp + {a}out + {a}cc5 + {a}cc1h + {a}cr)'


def _sums(a=''):
    return (f'SUM({a}inp) inp, SUM({a}out) out, SUM({a}cc5) cc5, SUM({a}cc1h) cc1h, SUM({a}cr) cr, '
            f'SUM{_total(a)} toplam, COUNT(*) istek')


TOTAL = _total()
SUMS = _sums()


def _rows(cursor):
    return [dict(r) for r in cursor]


def _where(days, project, a='', extra=None, day=None, hour=None):
    """day: tek gün (YYYY-MM-DD). hour: günün saati (yerel); yalnız ts sütunu olan tablolarda verilir."""
    clauses, args = [], []
    if day:
        clauses.append(f'{a}day = ?')
        args.append(day)
    if hour is not None:
        clauses.append(f"CAST(strftime('%H', {a}ts, 'localtime') AS INTEGER) = ?")
        args.append(int(hour))
    if days:
        clauses.append(f"{a}day >= date('now', 'localtime', ?)")
        args.append(f'-{int(days) - 1} days')
    if project:
        clauses.append(f'{a}project = ?')
        args.append(project)
    if extra:
        clauses.append(extra)
    return (' WHERE ' + ' AND '.join(clauses)) if clauses else '', args


PROMPT_JOIN = ("LEFT JOIN prompts p ON p.session = r.session AND p.idx = r.prompt_idx "
               "AND p.file LIKE '%' || r.session || '.jsonl' ")


def summary(state, days=30, project=None, day=None, hour=None):
    """day ve hour yalnız alt listeleri ve kartları süzer; günlük ve saatlik grafik süzülmez (seçim görünür kalsın).
    Araç çıktıları ve hook bağlamı saat taşımaz, onlar yalnız güne göre süzülür."""
    con = connect(state)
    base, bargs = _where(days, project)
    where, args = _where(days, project, day=day, hour=hour)
    dwhere, dargs = _where(days, project, day=day)
    out = {'suzgec': {'tarih': day, 'saat': hour}}
    out.update({'kaynak': str(PROJECTS), 'ambar': str(db_path(state)), 'oran_karakter_token': CHARS_PER_TOKEN})
    meta = {r['key']: r['value'] for r in con.execute('SELECT key, value FROM meta')}
    out['son_okuma'] = meta.get('last_ingest')
    out['projeler'] = [r[0] for r in con.execute('SELECT DISTINCT project FROM ureq ORDER BY project')]
    out['ilk_gun'] = con.execute('SELECT MIN(day) FROM ureq').fetchone()[0]
    out['toplam'] = dict(con.execute('SELECT ' + SUMS + ' FROM ureq' + where, args).fetchone())
    out['gunluk'] = _rows(con.execute('SELECT day, ' + SUMS + ' FROM ureq' + base + ' GROUP BY day ORDER BY day', bargs))
    # Saatlik: yerel saat dilimine göre toplam; arayüz verisi olan gün sayısına bölerek günlük ortalama çizer.
    out['saatlik'] = _rows(con.execute("SELECT CAST(strftime('%H', ts, 'localtime') AS INTEGER) saat, " + SUMS +
                                       ' FROM ureq' + base + ' GROUP BY saat ORDER BY saat', bargs))
    out['gun_sayisi'] = con.execute('SELECT COUNT(DISTINCT day) FROM ureq' + base, bargs).fetchone()[0]
    out['model'] = _rows(con.execute('SELECT model, ' + SUMS + ' FROM ureq' + where + ' GROUP BY model ORDER BY toplam DESC', args))
    out['proje'] = _rows(con.execute('SELECT project, ' + SUMS + ' FROM ureq' + where + ' GROUP BY project ORDER BY toplam DESC', args))
    out['ajan'] = _rows(con.execute("SELECT COALESCE(agent_type, 'ana oturum') ajan, " + SUMS + ' FROM ureq' + where +
                                    ' GROUP BY ajan ORDER BY toplam DESC', args))
    rw, rargs = _where(days, project, 'r.', day=day, hour=hour)
    out['oturumlar'] = _rows(con.execute(
        'SELECT r.session, s.title, r.project, MIN(r.ts) ilk, MAX(r.ts) son, '
        f'SUM(CASE WHEN r.agent_type IS NULL THEN 0 ELSE {_total("r.")} END) ajan_toplam, '
        'COUNT(DISTINCT CASE WHEN r.agent_type IS NULL THEN r.prompt_idx END) tur, '
        'MAX(CASE WHEN r.agent_type IS NULL THEN r.inp + r.cc5 + r.cc1h + r.cr END) en_buyuk_baglam, '
        'GROUP_CONCAT(DISTINCT r.model) modeller, ' + _sums('r.') +
        ' FROM ureq r LEFT JOIN sessions s ON s.session = r.session' + rw +
        ' GROUP BY r.session ORDER BY toplam DESC LIMIT 200', rargs))
    mw, margs = _where(days, project, 'r.', 'r.agent_type IS NULL', day, hour)
    out['top_tur'] = _rows(con.execute(
        'SELECT r.session, s.title, r.prompt_idx, p.text, MIN(r.ts) ts, ' + _sums('r.') +
        ' FROM ureq r LEFT JOIN sessions s ON s.session = r.session ' + PROMPT_JOIN + mw +
        ' GROUP BY r.session, r.prompt_idx ORDER BY toplam DESC LIMIT 10', margs))
    aw, aargs = _where(days, project, 'r.', 'r.agent_type IS NOT NULL', day, hour)
    out['top_ajan'] = _rows(con.execute(
        'SELECT r.session, s.title, r.agent_type, f.agent_desc, ' + _sums('r.') +
        ' FROM ureq r JOIN files f ON f.path = r.file LEFT JOIN sessions s ON s.session = r.session' + aw +
        ' GROUP BY r.file ORDER BY toplam DESC LIMIT 10', aargs))
    out['araclar'] = _rows(con.execute(
        'SELECT tool, COUNT(*) cagri, SUM(chars) karakter FROM utools' + dwhere +
        ' GROUP BY tool ORDER BY karakter DESC LIMIT 25', dargs))
    out['hooklar'] = _rows(con.execute(
        'SELECT hook, COUNT(*) adet, SUM(chars) karakter FROM uhooks' + dwhere + ' GROUP BY hook ORDER BY karakter DESC', dargs))
    # Açılış: yalnız ilk API cevabı kendine ait olan oturumlar (kopya geçmişle başlayan çatallar hariç).
    sw, sargs = _where(None, project, '', "date(ts, 'localtime') >= date('now', 'localtime', ?) AND session IN "
                       "(SELECT session FROM ureq WHERE ctx_idx = 1 AND agent_type IS NULL)")
    starts = _rows(con.execute('SELECT session, ts, project, first_ctx, parts FROM startup' + sw + ' ORDER BY ts',
                               sargs + [f'-{int(days or 3650) - 1} days']))
    if day or hour is not None:
        def _in_filter(ts):
            try:
                local = datetime.fromisoformat(ts.replace('Z', '+00:00')).astimezone()
            except (ValueError, AttributeError):
                return False
            return (not day or local.strftime('%Y-%m-%d') == day) and (hour is None or local.hour == hour)
        starts = [x for x in starts if _in_filter(x['ts'])]
    parts_total, ctx_values = {}, []
    for s in starts:
        ctx_values.append(s['first_ctx'] or 0)
        for k, v in json.loads(s['parts'] or '{}').items():
            parts_total[k] = parts_total.get(k, 0) + v
    n = len(starts) or 1
    out['acilis'] = {
        'oturum': len(starts),
        'ortalama_baglam': round(sum(ctx_values) / n) if starts else None,
        'medyan_baglam': sorted(ctx_values)[len(ctx_values) // 2] if ctx_values else None,
        'en_buyuk': max(ctx_values) if ctx_values else None,
        'parcalar': sorted(({'ad': k, 'ortalama_karakter': round(v / n)} for k, v in parts_total.items()),
                           key=lambda x: -x['ortalama_karakter']),
        'seri': [{'ts': s['ts'], 'baglam': s['first_ctx']} for s in starts[-60:]],
    }
    if starts:
        estimated = sum(p['ortalama_karakter'] for p in out['acilis']['parcalar']) / CHARS_PER_TOKEN
        out['acilis']['olculmeyen_kalan'] = max(round(out['acilis']['ortalama_baglam'] - estimated), 0)
    t = out['toplam']
    t['taze'] = (t.get('inp') or 0) + (t.get('out') or 0) + (t.get('cc5') or 0) + (t.get('cc1h') or 0)
    out['ipuclari'] = _tips(out)
    con.close()
    return out


def session_detail(state, session):
    con = connect(state)
    s = con.execute('SELECT * FROM sessions WHERE session=?', (session,)).fetchone()
    out = {'oturum': dict(s) if s else {'session': session}}
    out['istekler'] = _rows(con.execute(
        'SELECT ts, model, agent_type, prompt_idx, ctx_idx, inp, out, cc5, cc1h, cr, ' + TOTAL + ' toplam '
        'FROM ureq WHERE session=? AND agent_type IS NULL ORDER BY ts', (session,)))
    out['turlar'] = _rows(con.execute(
        'SELECT r.prompt_idx, p.text, MIN(r.ts) ts, ' + _sums('r.') + ' FROM ureq r ' + PROMPT_JOIN +
        'WHERE r.session=? AND r.agent_type IS NULL GROUP BY r.prompt_idx ORDER BY r.prompt_idx', (session,)))
    out['ajanlar'] = _rows(con.execute(
        'SELECT f.agent_type, f.agent_desc, ' + _sums('r.') + ' FROM ureq r JOIN files f ON f.path=r.file '
        'WHERE r.session=? AND r.agent_type IS NOT NULL GROUP BY r.file ORDER BY toplam DESC', (session,)))
    out['araclar'] = _rows(con.execute(
        'SELECT tool, COUNT(*) cagri, SUM(chars) karakter FROM utools WHERE session=? GROUP BY tool ORDER BY karakter DESC',
        (session,)))
    st = con.execute('SELECT first_ctx, parts FROM startup WHERE session=?', (session,)).fetchone()
    out['acilis'] = {'baglam': st['first_ctx'], 'parcalar': json.loads(st['parts'] or '{}')} if st else None
    con.close()
    return out


def _fmt(n):
    return f'{n / 1e6:.1f} M' if n >= 1e6 else f'{n / 1e3:.0f} K'


def _tips(data):
    """Ölçülen sayılardan çıkan dikkat noktaları. Öneri değil gözlem; karar kullanıcının."""
    tips = []
    t = data['toplam'] or {}
    total = t.get('toplam') or 0
    if not total:
        return tips
    cr, cc = t.get('cr') or 0, (t.get('cc5') or 0) + (t.get('cc1h') or 0)
    if cc:
        tips.append({'baslik': 'Cache okuma ve yazma oranı',
                     'metin': f'Cache okuma {_fmt(cr)}, cache yazma {_fmt(cc)}: her yazılan token ortalama '
                              f'{cr / cc:.1f} kez okunmuş. Oran düşükse bağlam sık değişiyor ya da oturumlar kısa.'})
    agent = sum(a['toplam'] for a in data['ajan'] if a['ajan'] != 'ana oturum')
    if agent:
        tips.append({'baslik': 'Subagent payı',
                     'metin': f'Token\'ların %{100 * agent / total:.0f} kadarı subagent\'larda. Her subagent bağlamı sıfırdan kurar.'})
    ac = data['acilis']
    if ac.get('ortalama_baglam'):
        big = ac['parcalar'][:3]
        names = ', '.join(f"{p['ad']} (~{_fmt(p['ortalama_karakter'] / CHARS_PER_TOKEN)} tahmin)" for p in big)
        tips.append({'baslik': 'Açılış yükü',
                     'metin': f"Bir oturum ilk cevabından önce ortalama {_fmt(ac['ortalama_baglam'])} token bağlamla başlıyor (ölçülen). "
                              f'En büyük bileşenler: {names}.'})
    hooks = data['hooklar']
    if hooks:
        h = hooks[0]
        tips.append({'baslik': 'Her mesajda eklenen hook bağlamı',
                     'metin': f"En büyüğü {h['hook']}: {h['adet']} kez, toplam ~{_fmt(h['karakter'] / CHARS_PER_TOKEN)} token (tahmin). "
                              'Bu metin sonraki her turda cache\'ten yeniden okunur.'})
    tools = data['araclar']
    if tools:
        top = tools[0]
        tips.append({'baslik': 'En büyük araç çıktısı',
                     'metin': f"{top['tool']}: {top['cagri']} çağrı, ~{_fmt(top['karakter'] / CHARS_PER_TOKEN)} token (tahmin). "
                              'Uzun çıktılar bağlamda kalır ve her turda yeniden okunur.'})
    models = data['model']
    if len(models) > 1:
        m = models[0]
        tips.append({'baslik': 'Model dağılımı',
                     'metin': f"Token'ların %{100 * m['toplam'] / total:.0f} kadarı {m['model']} modelinde."})
    return tips


if __name__ == '__main__':
    import sys
    state = sys.argv[1]
    print(ingest(state))
