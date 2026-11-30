"""Envanter: ajanın sahip olduğu her şeyi kategorilere ayırır. Yalnız okur, model çağırmaz.

İlk sürüm yalnız Claude Code ayarlarını (`~/.claude`, `~/.claude.json`) ve vault'u okur.

Her kategori: {id, ad, aciklama, alt: [{ad, ogeler: [{ad, yol, aciklama, boyut, degisti, etiket}]}]}.
Önizleme yalnız istenen tek dosya için verilir; gizli (private) işaretli notların içeriği gösterilmez.
"""
import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

HOME = Path.home()
CLAUDE = HOME / '.claude'
PREVIEW_CHARS = 4000
FRONT = re.compile(r'^---\s*\n(.*?)\n---\s*\n', re.S)


def _read(path, limit=None):
    try:
        text = Path(path).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return ''
    return text[:limit] if limit else text


def _json(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def _front(text):
    match = FRONT.match(text)
    data = {}
    if match:
        for line in match.group(1).splitlines():
            key, sep, value = line.partition(':')
            if sep and not line.startswith((' ', '\t')):
                data[key.strip()] = value.strip().strip('"\'')
    return data


def _first_line(text):
    body = FRONT.sub('', text, count=1)
    for line in body.splitlines():
        line = line.strip().lstrip('#').strip()
        if line:
            return line[:200]
    return ''


def _stat(path):
    try:
        st = Path(path).stat()
    except OSError:
        return None, None
    return st.st_size, datetime.fromtimestamp(st.st_mtime).strftime('%Y-%m-%d %H:%M')


def _item(name, path=None, desc='', tag=None, size=None, **extra):
    item = {'ad': name, 'yol': str(path) if path else None, 'aciklama': desc or '', 'etiket': tag}
    if path:
        s, m = _stat(path)
        item['boyut'] = size if size is not None else s
        item['degisti'] = m
    elif size is not None:
        item['boyut'] = size
    item.update(extra)
    return item


def _short(path):
    p = str(path)
    return p.replace(str(HOME), '~', 1)


def _settings():
    return _json(CLAUDE / 'settings.json')


def _plugin_dirs():
    """`CLAUDE_CODE_PLUGIN_DIRS` ile yüklenen yerel plugin klasörleri (ayarlarda tanımlıysa)."""
    raw = ((_settings().get('env') or {}).get('CLAUDE_CODE_PLUGIN_DIRS') or '')
    return [Path(os.path.expanduser(p)) for p in raw.split(os.pathsep) if p.strip()]


def _installed_plugins():
    data = _json(CLAUDE / 'plugins' / 'installed_plugins.json').get('plugins') or {}
    enabled = _settings().get('enabledPlugins') or {}
    out = []
    for key, entries in data.items():
        entry = entries[0] if isinstance(entries, list) and entries else (entries if isinstance(entries, dict) else {})
        out.append({'id': key, 'path': Path(entry.get('installPath') or ''), 'version': entry.get('version'),
                    'enabled': bool(enabled.get(key)), 'scope': entry.get('scope')})
    # claude.ai'dan eşitlenen plugin'ler (organizasyon klasörü altında, ~g2 gibi sürüm kopyaları atlanır)
    for org in sorted((CLAUDE / 'plugins' / 'synced').glob('*/')):
        for folder in sorted(org.iterdir()):
            if not folder.is_dir() or '~' in folder.name:
                continue
            meta = _json(folder / '.claude-plugin' / 'plugin.json')
            out.append({'id': (meta.get('name') or folder.name) + '@claude.ai', 'path': folder,
                        'version': meta.get('version'), 'enabled': True, 'scope': 'claude.ai'})
    return out


# --- skill'ler ----------------------------------------------------------------

def _skills_in(root, tag):
    items = []
    if not root.is_dir():
        return items
    overrides = _settings().get('skillOverrides') or {}
    for skill in sorted(root.glob('*/SKILL.md')):
        text = _read(skill, 3000)
        fm = _front(text)
        name = fm.get('name') or skill.parent.name
        state = overrides.get(name)
        items.append(_item(name, skill, fm.get('description') or _first_line(text),
                           tag if state != 'off' else 'kapalı'))
    return items


def skills(vault):
    groups = [
        {'ad': 'Kişisel (~/.claude/skills)', 'ogeler': _skills_in(CLAUDE / 'skills', 'kişisel')},
        {'ad': 'Beyin (vault .agents/skills)', 'ogeler': _skills_in(vault / '.agents' / 'skills', 'beyin')},
    ]
    for plugin in _installed_plugins():
        found = _skills_in(plugin['path'] / 'skills', 'plugin')
        if found:
            groups.append({'ad': 'Plugin: ' + plugin['id'].split('@')[0], 'ogeler': found})
    for mod in _plugin_dirs():
        found = _skills_in(mod / 'skills', 'yerel plugin')
        if found:
            groups.append({'ad': 'Yerel plugin: ' + mod.name, 'ogeler': found})
    return groups


def commands():
    items = []
    for path in sorted((CLAUDE / 'commands').glob('*.md')):
        text = _read(path, 2000)
        items.append(_item('/' + path.stem, path, _front(text).get('description') or _first_line(text)))
    return [{'ad': 'Slash komutları (~/.claude/commands)', 'ogeler': items}]


# --- kurallar -----------------------------------------------------------------

def _project_rule_files(vault):
    """Proje kuralları: resmi şablondaki `🏰 300-Projects/<proje>/Kurallar.md` ve eski `projects/<proje>/Kurallar.md`."""
    found = []
    for root in (vault / '🏰 300-Projects', vault / 'projects'):
        found += sorted(root.glob('*/Kurallar.md'))
    return found


def rules(vault):
    comp = vault / '🔮 850-Companion'
    always = [
        _item('Kurallar.md', comp / 'Kurallar.md', 'Her oturum yüklenen kurallar (açılış bütçesiyle).'),
        _item('AGENTS.md', vault / 'AGENTS.md', 'Beyin protokolü: hafıza yükleme, kapanış, receipt.'),
        _item('CLAUDE.md (vault)', vault / 'CLAUDE.md', 'Claude Code için vault talimatı.'),
        _item('Global CLAUDE.md', CLAUDE / 'CLAUDE.md', 'Her projede geçerli kullanıcı talimatı.'),
    ]
    project = [_item(path.parent.name, path, _first_line(_read(path, 1000))) for path in _project_rule_files(vault)]
    local = [_item(path.stem, path, 'Resmi skill için yerel ek: ' + _first_line(_read(path, 1000)))
             for path in sorted((vault / '.agents' / 'skills-local').glob('*.md'))]
    claude_rules = []
    for path in sorted((CLAUDE / 'rules').rglob('*.md')):
        fm = _front(_read(path, 1500))
        claude_rules.append(_item(str(path.relative_to(CLAUDE / 'rules')), path,
                                  ('Koşullu: ' + fm['paths']) if fm.get('paths') else 'Koşulsuz yüklenir',
                                  tag='koşullu' if fm.get('paths') else None))
    return [
        {'ad': 'Her oturum', 'ogeler': [i for i in always if i.get('degisti')]},
        {'ad': 'Proje kuralları', 'ogeler': project},
        {'ad': 'Skill yerel ekleri (.agents/skills-local)', 'ogeler': local},
        {'ad': 'Claude Code kuralları (~/.claude/rules)', 'ogeler': claude_rules},
    ]


# --- hook'lar -----------------------------------------------------------------

def _hook_items(config, source):
    items = []
    for event, groups in (config.get('hooks') or {}).items():
        for group in groups or []:
            matcher = group.get('matcher')
            for hook in group.get('hooks') or []:
                cmd = hook.get('command') or hook.get('type') or ''
                short = _short(cmd)
                name = Path(cmd.split()[-1]).name if cmd.split() else event
                for token in cmd.split():
                    if token.endswith(('.py', '.js', '.ts', '.sh', '.mjs')):
                        name = Path(token).name
                items.append(_item(name, None, short[:300], tag=event + (f' [{matcher}]' if matcher else ''),
                                   kaynak=source))
    return items


def hooks(vault):
    groups = [
        {'ad': 'Global (~/.claude/settings.json)', 'ogeler': _hook_items(_settings(), 'global')},
        {'ad': 'Vault (.claude/settings.local.json)', 'ogeler': _hook_items(_json(vault / '.claude' / 'settings.local.json'), 'vault')},
    ]
    proj = _json(vault / '.claude' / 'settings.json')
    if proj:
        groups.append({'ad': 'Vault (.claude/settings.json)', 'ogeler': _hook_items(proj, 'vault')})
    for mod in _plugin_dirs():
        config = _json(mod / 'hooks' / 'hooks.json')
        found = _hook_items(config, 'yerel plugin')
        for module in config.get('modules') or []:
            path = (mod / 'hooks' / module).resolve()
            events = sorted(set(re.findall(r"\bon\(\s*['\"]([\w.:-]+)['\"]", _read(path))))
            found.append(_item(path.name, path, 'Plugin modülü; olaylar: ' + (', '.join(events) or 'bulunamadı'),
                               tag=', '.join(events[:3]) or 'modül', kaynak='yerel plugin'))
        if found:
            groups.append({'ad': 'Yerel plugin: ' + mod.name, 'ogeler': found})
    for plugin in _installed_plugins():
        found = _hook_items(_json(plugin['path'] / 'hooks' / 'hooks.json'), 'plugin')
        if found:
            groups.append({'ad': 'Plugin: ' + plugin['id'].split('@')[0], 'ogeler': found})
    return groups


# --- hafıza -------------------------------------------------------------------

def _dir_stats(path, pattern='**/*.md'):
    files = [p for p in Path(path).glob(pattern) if p.is_file()]
    size = sum(p.stat().st_size for p in files)
    latest = max((p.stat().st_mtime for p in files), default=None)
    return len(files), size, datetime.fromtimestamp(latest).strftime('%Y-%m-%d %H:%M') if latest else None


def memory(vault, state, limits=None):
    """Katmanlar: ne, nerede, hangi biçimde, ne zaman yüklenir. Kaynak: AGENTS.md ve beyin skill'i."""
    comp = vault / '🔮 850-Companion'
    limits = limits or {}

    def layer(name, path, what, form, when, folder=False, pattern='**/*.md'):
        item = _item(name, path, what, tag=form, yukleme=when)
        if folder:
            n, size, latest = _dir_stats(path, pattern)
            item.update({'boyut': size, 'degisti': latest, 'adet': n, 'klasor': True})
        lim = limits.get(Path(path).name)
        if lim:
            item['sinir'] = lim
            item['karakter'] = len(_read(path))
        return item

    session = [
        layer('Core.md', comp / 'Core.md', 'Kim olduğun, arka plan, tercihler, çalışma biçimi.', 'Markdown', 'Her oturum (hook)'),
        layer('Kurallar.md', comp / 'Kurallar.md', 'Her oturum geçerli kurallar.', 'Markdown', 'Her oturum (hook)'),
        layer('Last-Session.md', comp / 'Last-Session.md', 'Son oturum kartları: yapıldı, karar, açık.', 'Markdown kart', 'Her oturum (hook)'),
        layer('Threads.md', comp / 'Threads.md', 'Açık konular, her biri tek satır ve ayrıntı dosyası.', 'Markdown liste', 'Her oturum (hook)'),
        layer('Journal.md', comp / 'Journal.md', 'Öğrenimler ve hatalardan çıkan dersler.', 'Markdown günlük', 'Son girdi her oturum'),
        layer('Kararlar.md', comp / 'Kararlar.md', 'Verilmiş kararların kaydı.', 'Markdown', 'İstenince'),
        layer('Arşiv', comp / 'Arşiv', 'Sıkıştırmayla taşınan eski kartlar, aynen.', 'Markdown', 'İstenince', folder=True),
    ]
    knowledge = [
        layer('Kavramlar', vault / 'knowledge' / 'concepts', 'Kalıcı öğrenimler, kaynak bağlantılı.', 'Markdown not', 'Aramayla', folder=True),
        layer('Bağlantılar', vault / 'knowledge' / 'connections', 'Kavramlar arası gerekçeli ilişkiler.', 'Markdown', 'Aramayla', folder=True),
        layer('index.md', vault / 'knowledge' / 'index.md', 'Kavram haritası, her kavram tek satır.', 'Markdown', 'Her oturum (hook)'),
        layer('Bilgi klasörü', vault / '🧠 500-Knowledge', 'Resmi şablonun bilgi klasörü.', 'Markdown not', 'Aramayla', folder=True),
        layer('Notlar', vault / 'notes', 'Serbest notlar.', 'Markdown not', 'Aramayla', folder=True),
    ]
    work = [
        layer('Projeler', vault / '🏰 300-Projects', 'Proje durumu, kurallar, çıktılar.', 'Markdown', 'Proje konuşulunca', folder=True),
        layer('Projeler (eski düzen)', vault / 'projects', 'Eski kasalardaki proje klasörü.', 'Markdown', 'Proje konuşulunca', folder=True),
        layer('Görevler', vault / 'tasks', 'Görevler; revizyonla güncellenir.', 'Markdown + frontmatter', 'İstenince', folder=True),
        layer('Receipt\'ler', vault / 'receipts', 'Her iş parçasının kaynaklı fişi; oturum kapanışını işaretler.', 'Markdown + JSON', 'Son fiş her oturum', folder=True),
        layer('Yakala (Inbox)', vault / '📥 000-Inbox', 'Yakalanan linkler ve kaynaklar, işlenmeyi bekler.', 'Markdown', 'Sayısı her oturum', folder=True),
        layer('Günlük notlar', vault / 'daily', 'Günlük notlar.', 'Markdown', 'İstenince', folder=True),
    ]
    engine = [
        layer('Arama dizini', Path(state) / 'memory.sqlite3', 'Bütün notların aranabilir dizini (sync ile güncellenir).', 'SQLite', 'Her mesajda arama'),
        layer('Öğrenme durumu', Path(state) / 'learning-state.jsonl', 'Öğrenme protokolünün durumu.', 'JSONL', 'Hook'),
        layer('Panel token ambarı', Path(state) / 'panel-usage.sqlite3', 'Usage bölümünün kalıcı ambarı.', 'SQLite', 'Panel açılınca'),
    ]
    claude = [
        layer('Global CLAUDE.md', CLAUDE / 'CLAUDE.md', 'Her projede geçerli kullanıcı talimatı.', 'Markdown', 'Her oturum'),
        layer('Claude auto memory', CLAUDE / 'projects' / ('-' + str(vault).strip('/').replace('/', '-')) / 'memory',
              'Claude Code\'un kendi hafıza klasörü (bu vault için).', 'Markdown', 'MEMORY.md her oturum', folder=True),
        layer('Transkriptler', CLAUDE / 'projects', 'Bütün oturumların ham dökümü; 30 günde silinir.', 'JSONL', 'Yüklenmez', folder=True, pattern='**/*.jsonl'),
    ]
    return [
        {'ad': 'Her oturum yüklenen (companion)', 'ogeler': session},
        {'ad': 'Bilgi (knowledge ve notlar)', 'ogeler': knowledge},
        {'ad': 'İş (proje, görev, fiş)', 'ogeler': work},
        {'ad': 'Motor (state klasörü, vault dışı)', 'ogeler': engine},
        {'ad': 'Claude Code tarafı', 'ogeler': claude},
    ]


def memory_health(vault):
    """Kırık [[bağlantı]] ve sınır aşımı. Bağlantı: dosya adı (uzantısız) ya da göreli yol."""
    stems, rels = set(), set()
    for p in vault.rglob('*.md'):
        if any(part.startswith('.') for part in p.relative_to(vault).parts):
            continue
        stems.add(p.stem.lower())
        rels.add(str(p.relative_to(vault).with_suffix('')).lower())
    broken = []
    scan = [vault / '🔮 850-Companion', vault / 'knowledge', vault / '🧠 500-Knowledge', vault / '🏰 300-Projects', vault / 'projects']
    for root in (r for r in scan if r.is_dir()):
        for p in root.rglob('*.md'):
            for target in re.findall(r'\[\[([^\]|#]+)', _read(p)):
                t = target.strip().lower()
                if t.endswith('.md'):
                    t = t[:-3]
                if t not in stems and t not in rels and t.split('/')[-1] not in stems:
                    broken.append({'dosya': str(p.relative_to(vault)), 'hedef': target.strip()})
    return {'kirik_baglanti': broken[:100], 'kirik_sayi': len(broken)}


# --- MCP, entegrasyon, plugin, ajan ------------------------------------------

def _latest_tool_names(vault):
    """Son ana oturum transkriptinden görülen MCP sunucuları (claude.ai bağlayıcıları dahil)."""
    folder = CLAUDE / 'projects' / ('-' + str(vault).strip('/').replace('/', '-'))
    files = sorted(folder.glob('*.jsonl'), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
    servers, needs_auth, failed = {}, set(), set()
    for f in files:
        for line in open(f, encoding='utf-8', errors='replace'):
            if '"deferred_tools_delta"' not in line and '"mcp__' not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            att = entry.get('attachment') or {}
            if att.get('type') == 'deferred_tools_delta':
                for name in (att.get('addedNames') or []) + (att.get('surfacedNames') or []):
                    if name.startswith('mcp__'):
                        server = name.split('__')[1]
                        servers[server] = servers.get(server, 0) + 1
                needs_auth.update(att.get('needsAuthMcpServers') or [])
                for item in att.get('failedMcpServers') or []:
                    failed.add(item.get('name') if isinstance(item, dict) else str(item))
        if servers:
            break
    return servers, needs_auth, failed


def mcp(vault):
    cfg = _json(HOME / '.claude.json')
    user = [_item(name, None, _short(spec.get('url') or ' '.join([spec.get('command') or ''] + (spec.get('args') or [])))[:200],
                  tag=spec.get('type') or 'stdio')
            for name, spec in (cfg.get('mcpServers') or {}).items()]
    proj_cfg = ((cfg.get('projects') or {}).get(str(vault)) or {}).get('mcpServers') or {}
    proj = [_item(name, None, _short(str(spec.get('url') or spec.get('command') or ''))[:200]) for name, spec in proj_cfg.items()]
    servers, needs_auth, failed = _latest_tool_names(vault)
    seen = [_item(name.replace('claude_ai_', 'claude.ai ').replace('_', ' '), None, f'{n} araç', tag='bağlı')
            for name, n in sorted(servers.items())]
    seen += [_item(n, None, 'Yetkilendirme bekliyor', tag='yetki yok') for n in sorted(needs_auth)]
    seen += [_item(n, None, 'Bağlanamadı', tag='hata') for n in sorted(failed)]
    plugin_mcp = []
    for mod in _plugin_dirs():
        data = _json(mod / '.mcp.json')
        for name in (data.get('mcpServers') or data):
            plugin_mcp.append(_item(name, mod / '.mcp.json', 'Yerel plugin: ' + mod.name, tag='yerel plugin'))
    return [
        {'ad': 'Kullanıcı (~/.claude.json)', 'ogeler': user},
        {'ad': 'Bu vault (proje)', 'ogeler': proj},
        {'ad': 'Son oturumda görülen (claude.ai bağlayıcıları dahil)', 'ogeler': seen},
        {'ad': 'Yerel plugin MCP\'leri', 'ogeler': plugin_mcp},
    ]


def integrations(vault):
    clis = [('git', 'Sürüm kontrolü'), ('gh', 'GitHub CLI'), ('node', 'Node.js'), ('npx', 'Node paketleri'),
            ('codex', 'OpenAI Codex CLI'), ('ollama', 'Yerel LLM'), ('ffmpeg', 'Ses ve video'),
            ('yt-dlp', 'Video ve altyazı indirme'), ('pdftotext', 'PDF metni')]
    cli_items = [_item(name, shutil.which(name), desc, tag='var' if shutil.which(name) else 'yok') for name, desc in clis]
    other = []
    try:
        remote = subprocess.run(['git', '-C', str(vault), 'remote', 'get-url', 'origin'], capture_output=True, text=True,
                                timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        remote = ''
    if remote:
        other.append(_item('Git uzak deposu', None, re.sub(r'//[^@/]+@', '//', remote), tag='bağlı'))
    if (vault / '.obsidian').is_dir():
        other.append(_item('Obsidian', vault / '.obsidian', 'Vault Obsidian ile açılıyor.', tag='bağlı'))
    return [{'ad': 'Komut satırı araçları', 'ogeler': cli_items}, {'ad': 'Bağlı servisler', 'ogeler': other}]


def plugins_mods(vault):
    plugins = [_item(p['id'].split('@')[0], p['path'], f"sürüm {p['version']} · {p['id'].split('@')[-1]}",
                     tag='açık' if p['enabled'] else 'kapalı') for p in _installed_plugins()]
    mods = []
    for mod in _plugin_dirs():
        meta = _json(mod / '.claude-plugin' / 'plugin.json') or _json(mod / 'plugin.json')
        tag = 'yüklü' if mod.exists() else 'yok'
        mods.append(_item(meta.get('name') or mod.name, mod, (meta.get('description') or '')[:240],
                          tag=tag, surum=meta.get('version')))
    return [{'ad': 'Yerel plugin\'ler (CLAUDE_CODE_PLUGIN_DIRS)', 'ogeler': mods}, {'ad': 'Plugin\'ler (marketplace)', 'ogeler': plugins}]


def agents():
    personal = []
    for path in sorted((CLAUDE / 'agents').glob('*.md')):
        text = _read(path, 2500)
        fm = _front(text)
        personal.append(_item(fm.get('name') or path.stem, path, fm.get('description') or _first_line(text),
                              tag=fm.get('model')))
    groups = [{'ad': 'Kişisel (~/.claude/agents)', 'ogeler': personal}]
    for plugin in _installed_plugins():
        found = []
        for path in sorted((plugin['path'] / 'agents').glob('*.md')):
            fm = _front(_read(path, 2500))
            found.append(_item(fm.get('name') or path.stem, path, fm.get('description') or ''))
        if found:
            groups.append({'ad': 'Plugin: ' + plugin['id'].split('@')[0], 'ogeler': found})
    builtin = ['general-purpose', 'Explore', 'Plan', 'claude-code-guide', 'statusline-setup', 'web-fetch']
    groups.append({'ad': 'Claude Code yerleşik', 'ogeler': [_item(b, None, 'Yerleşik ajan türü', tag='yerleşik') for b in builtin]})
    return groups


# --- toplu görünüm -----------------------------------------------------------

CATEGORIES = [
    ('hafiza', 'Hafıza', 'Neyi, nerede, hangi biçimde hatırlıyoruz', '🧠'),
    ('kurallar', 'Kurallar', 'Her oturum, proje ve yerel ek kuralları', '📏'),
    ('skilller', 'Skill\'ler', 'Kişisel, beyin ve plugin skill\'leri', '🧰'),
    ('hooklar', 'Hook\'lar', 'Olaylara bağlı betikler', '🪝'),
    ('mcp', 'MCP', 'Bağlı araç sunucuları ve bağlayıcılar', '🔌'),
    ('entegrasyon', 'Entegrasyonlar', 'CLI araçları ve bağlı servisler', '🔗'),
    ('moduller', 'Plugin\'ler', 'Claude Code eklentileri', '🧩'),
    ('ajanlar', 'Ajanlar', 'Subagent türleri', '🤖'),
    ('komutlar', 'Komutlar', 'Slash komutları', '⌨️'),
]


def inventory(vault, state, limits=None):
    vault = Path(vault).resolve()
    builders = {
        'hafiza': lambda: memory(vault, state, limits), 'kurallar': lambda: rules(vault), 'skilller': lambda: skills(vault),
        'hooklar': lambda: hooks(vault), 'mcp': lambda: mcp(vault),
        'entegrasyon': lambda: integrations(vault), 'moduller': lambda: plugins_mods(vault), 'ajanlar': agents,
        'komutlar': commands,
    }
    out = []
    for cid, name, desc, icon in CATEGORIES:
        try:
            groups = builders[cid]()
            error = None
        except Exception as exc:  # bir kategori bozulursa öteki kategoriler yine görünür
            groups, error = [], type(exc).__name__ + ': ' + str(exc)[:200]
        for g in groups:
            for item in g['ogeler']:
                if item.get('yol'):
                    item['yol_kisa'] = _short(item['yol'])
        count = sum(len(g['ogeler']) for g in groups)
        latest = max((i.get('degisti') or '' for g in groups for i in g['ogeler']), default='') or None
        out.append({'id': cid, 'ad': name, 'aciklama': desc, 'ikon': icon, 'sayi': count, 'son': latest,
                    'alt': groups, 'hata': error})
    return out


def _allowed(vault, path):
    p = Path(path).expanduser().resolve()
    roots = [Path(vault).resolve(), CLAUDE.resolve()]
    roots += [d.resolve() for d in _plugin_dirs()]
    return any(p == r or r in p.parents for r in roots) and p.is_file()


def preview(vault, path):
    """Tek dosyanın önizlemesi. Yalnız bilinen köklerin altı; private notların içeriği gösterilmez."""
    if not path or not _allowed(vault, path):
        return {'hata': 'Bu dosya önizlenemez'}
    p = Path(path).expanduser().resolve()
    if p.suffix in ('.sqlite3', '.db', '.jsonl'):
        return {'yol': _short(p), 'icerik': None, 'not': 'İkili ya da büyük veri dosyası; içerik gösterilmez.'}
    text = _read(p)
    fm = _front(text)
    if 'private' in (fm.get('visibility', '') + fm.get('gizlilik', '')).lower() or 'credentials' in p.name.lower():
        return {'yol': _short(p), 'icerik': None, 'not': 'Gizli (private) işaretli; içerik panelde gösterilmez.'}
    return {'yol': _short(p), 'icerik': text[:PREVIEW_CHARS], 'kesildi': len(text) > PREVIEW_CHARS, 'karakter': len(text)}


if __name__ == '__main__':
    import sys
    vault = Path(sys.argv[1]).resolve()
    for cat in inventory(vault, sys.argv[2]):
        print(cat['ikon'], cat['ad'], cat['sayi'], cat['son'], cat['hata'] or '')
        for g in cat['alt']:
            print('   ', g['ad'], len(g['ogeler']))
    h = memory_health(vault)
    print('kırık bağlantı', h['kirik_sayi'], h['kirik_baglanti'][:5])
