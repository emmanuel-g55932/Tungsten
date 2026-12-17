"""Build the Tungsten Millennium theme from tungsten.html.

tungsten.html is the single source. It holds three marked parts:
  <style id="tungsten-css">   every Tungsten rule, scoped to #tungsten-root
  <div id="tungsten-root">    the interface markup
  <script id="tungsten-js">   the script (it mounts the markup itself in Steam)

This writes dist/Tungsten/ (the theme folder) and dist/Tungsten-millennium-<version>.zip:
  skin.json                   Millennium manifest
  libraryroot.custom.css      the scoped styles
  libraryroot.custom.js       the script, with the markup embedded
  bigpicture.custom.*, friends.custom.*   empty, for Millennium's default patches
  README.md                   install and use

Run: python3 build_theme.py
"""
import json
import os
import re
import shutil
import sys
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, 'tungsten.html')
DIST = os.path.join(HERE, 'dist')
NAME = 'Tungsten'
VERSION = '1.5.3'
AUTHOR = 'emmanuel-g55932'
REPO = ('emmanuel-g55932', 'Tungsten')            # GitHub owner and repository (Millennium's store reads it)
RAW = f'https://raw.githubusercontent.com/{REPO[0]}/{REPO[1]}/main'
OUT = os.path.join(DIST, NAME)


def between(s, start, end, what):
    i = s.find(start)
    if i < 0:
        sys.exit(f'build: {what}: start marker not found')
    i += len(start)
    j = s.find(end, i)
    if j < 0:
        sys.exit(f'build: {what}: end marker not found')
    return s[i:j]


src = open(SRC, encoding='utf-8').read()

css = between(src, '<style id="tungsten-css">', '</style>', 'css').strip('\n')
markup = between(src, '<div id="tungsten-root">\n', '\n</div>\n\n<script id="tungsten-js">', 'markup')
js = between(src, '<script id="tungsten-js">', '</script>', 'js').strip('\n')

# The markup is indented two spaces inside the root in tungsten.html.
markup = '\n'.join(ln[2:] if ln.startswith('  ') else ln for ln in markup.split('\n')).strip('\n')


# ---------- checks ----------

def css_blocks(text):
    """Top-level (prelude, body) pairs, comments skipped."""
    out, i, n, buf = [], 0, len(text), ''
    while i < n:
        if text.startswith('/*', i):
            i = text.index('*/', i) + 2
            continue
        ch = text[i]
        if ch == '{':
            depth, j = 1, i + 1
            while depth:
                if text.startswith('/*', j):
                    j = text.index('*/', j) + 2
                    continue
                if text[j] == '{':
                    depth += 1
                elif text[j] == '}':
                    depth -= 1
                j += 1
            out.append((buf.strip(), text[i + 1:j - 1]))
            buf, i = '', j
            continue
        buf += ch
        i += 1
    return out


def split_selectors(prelude):
    parts, depth, cur = [], 0, ''
    for ch in prelude:
        if ch in '([':
            depth += 1
        elif ch in ')]':
            depth -= 1
        if ch == ',' and depth == 0:
            parts.append(cur.strip())
            cur = ''
        else:
            cur += ch
    parts.append(cur.strip())
    return parts


def check_scope(text, where='top'):
    """Every style rule must start at #tungsten-root or #tungsten-toggle."""
    bad, rules = [], 0
    for prelude, body in css_blocks(text):
        if prelude.startswith('@media') or prelude.startswith('@supports') or prelude.startswith('@container'):
            b, r = check_scope(body, prelude)
            bad += b
            rules += r
            continue
        if prelude.startswith('@keyframes'):
            if not prelude.split()[1].startswith('tg-'):
                bad.append(f'{where}: keyframes without the tg- prefix: {prelude}')
            continue
        if prelude.startswith('@property'):
            if not prelude.split()[1].startswith('--tg-'):
                bad.append(f'{where}: @property without the --tg- prefix: {prelude}')
            continue
        if prelude.startswith('@'):
            bad.append(f'{where}: unexpected at-rule: {prelude}')
            continue
        rules += 1
        for sel in split_selectors(prelude):
            if not re.match(r'#tungsten-(root|toggle)(?![\w-])', sel):
                bad.append(f'{where}: unscoped selector: {sel}')
    return bad, rules


# ---------- Millennium's class remapper ----------
#
# Since Millennium 3.7.0, when Steam's interface is the "module build" (Steam's
# stable client since its Dec 16 2026 update), Millennium rewrites every theme
# file as it serves it (theme_class_remapper.cc): class names in CSS selectors,
# and in JavaScript every ".name" it finds inside a string, taken for a
# selector, becomes Steam's new classes as :is(.a,.b). Tungsten styles and
# finds only its own elements, and some of its class names (active, fill,
# ingame, selected) are also names in Steam's table, so that breaks it. The
# JavaScript scanner also doesn't know regex literals: one quote inside a
# regex made it read code as strings from there on, and it "fixed" a property
# access into a selector (msg.Body().active() became msg.Body():is(...)(), a
# syntax error, so Tungsten never ran at all).
#
# So both files are written in a form the remapper leaves alone, with exactly
# the same meaning:
#   - CSS: the first letter of every class in a selector as a CSS escape
#     (.active is written .\61 ctive), which the remapper copies untouched;
#   - JS: every "." before a letter, "_" or "-" in a string or template text
#     as \x2e (the same character), so no string holds a ".name".
# Then the result is read the way Millennium's scanner reads it (a port of
# its rewrite rules) and the build stops if it finds anything it could
# rewrite, whatever Steam's class table says. Its other rule (21 to 23
# character hashed names, Steam's own) can't match Tungsten's code.

CLASS_START = frozenset('ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_-')
CLASS_CHAR = CLASS_START | frozenset('0123456789')
WORDS_BEFORE_REGEX = {'return', 'typeof', 'instanceof', 'in', 'of', 'new', 'delete', 'void', 'throw',
                      'case', 'do', 'else', 'yield', 'await'}


def js_literal_spans(src):
    """(start, end, kind) of the text of every string literal and template
    chunk, from a scan that knows comments, regex literals and ${} nesting.
    kind: 'string', 'template', or 'tagged' (a tagged template's text, whose
    raw form its tag can see)."""
    spans, i, n = [], 0, len(src)
    stack = [['code', 0]]                      # ['code', brace depth] or ['tmpl', tagged]
    prev = None                                # the last significant token
    while i < n:
        top = stack[-1]
        if top[0] == 'tmpl':
            start = i
            while i < n and src[i] != '`' and not src.startswith('${', i):
                i += 2 if src[i] == '\\' else 1
            spans.append((start, min(i, n), 'tagged' if top[1] else 'template'))
            if i >= n:
                raise ValueError(f'unterminated template literal at {start}')
            if src[i] == '`':
                stack.pop()
                i += 1
                prev = ('tmpl', '')
            else:
                stack.append(['code', 0])
                i += 2
                prev = ('punct', '{')
            continue
        c = src[i]
        if c in ' \t\r\n':
            i += 1
        elif src.startswith('//', i):
            j = src.find('\n', i)
            i = n if j < 0 else j
        elif src.startswith('/*', i):
            j = src.find('*/', i + 2)
            if j < 0:
                raise ValueError(f'unterminated comment at {i}')
            i = j + 2
        elif c in '"\'':
            j = i + 1
            while j < n and src[j] != c:
                if src[j] == '\n':
                    raise ValueError(f'unterminated string at {i}')
                j += 2 if src[j] == '\\' else 1
            spans.append((i + 1, j, 'string'))
            i = j + 1
            prev = ('str', '')
        elif c == '`':
            tagged = prev is not None and ((prev[0] == 'word' and prev[1] not in WORDS_BEFORE_REGEX)
                                           or (prev[0] == 'punct' and prev[1] in ')]') or prev[0] == 'tmpl')
            stack.append(['tmpl', tagged])
            i += 1
        elif c == '/' and (prev is None or (prev[0] == 'punct' and prev[1] not in ')]')
                           or (prev[0] == 'word' and prev[1] in WORDS_BEFORE_REGEX)):
            j, in_class = i + 1, False                 # a regex literal
            while j < n:
                d = src[j]
                if d == '\\':
                    j += 2
                    continue
                if d == '\n':
                    raise ValueError(f'unterminated regex at {i}')
                if d == '[':
                    in_class = True
                elif d == ']':
                    in_class = False
                elif d == '/' and not in_class:
                    break
                j += 1
            j += 1
            while j < n and (src[j].isalnum() or src[j] in '_$'):
                j += 1
            i = j
            prev = ('regex', '')
        elif c == '{':
            top[1] += 1
            prev = ('punct', '{')
            i += 1
        elif c == '}':
            if top[1] == 0 and len(stack) > 1:
                stack.pop()                            # back into the template's text
            else:
                top[1] -= 1
                prev = ('punct', '}')
            i += 1
        elif c.isalpha() or c in '_$' or ord(c) > 127:
            j = i + 1
            while j < n and (src[j].isalnum() or src[j] in '_$' or ord(src[j]) > 127):
                j += 1
            prev = ('word', src[i:j])
            i = j
        elif c.isdigit() or (c == '.' and src[i + 1:i + 2].isdigit()):
            j = i + 1
            while j < n and (src[j].isalnum() or src[j] in '._'):
                j += 1
            prev = ('num', '')
            i = j
        else:
            prev = ('punct', c)
            i += 1
    if len(stack) != 1:
        raise ValueError('unbalanced template literal or ${}')
    return spans


def escape_js_strings(src):
    """Every "." before a class-name character in a string or template text
    written as \\x2e: the same string, with no ".name" for the remapper."""
    out, last = [], 0
    for start, end, kind in js_literal_spans(src):
        if kind == 'tagged' or '.' not in src[start:end]:
            continue
        body, k, res = src[start:end], 0, []
        while k < len(body):
            ch = body[k]
            if ch == '\\':
                if body[k + 1:k + 2] == '.' and body[k + 2:k + 3] in CLASS_START:
                    res.append('\\x2e')                # "\." is "." too
                else:
                    res.append(body[k:k + 2])
                k += 2
            elif ch == '.' and k + 1 < len(body) and body[k + 1] in CLASS_START:
                res.append('\\x2e')
                k += 1
            else:
                res.append(ch)
                k += 1
        out.append(src[last:start])
        out.append(''.join(res))
        last = end
    out.append(src[last:])
    return ''.join(out)


def escape_css_classes(text):
    """The first letter of every class name in a selector as a CSS escape
    (.active -> .\\61 ctive): the same selector, skipped by the remapper.
    Declarations, @keyframes and the like are left as they are."""
    out, last, i, n = [], 0, 0, len(text)
    stack, seg = ['rules'], 0                  # what the current block holds; where its prelude began
    while i < n:
        if text.startswith('/*', i):
            i = text.index('*/', i) + 2
            continue
        ch = text[i]
        if ch in '"\'':
            j = i + 1
            while j < n and text[j] != ch:
                j += 2 if text[j] == '\\' else 1
            i = j + 1
            continue
        if ch == '{':
            kind, prelude = stack[-1], text[seg:i]
            head = re.sub(r'/\*.*?\*/', '', prelude, flags=re.S).strip()
            if kind == 'rules' and head.startswith(('@media', '@supports', '@container', '@layer')):
                child = 'rules'
            elif kind == 'rules' and not head.startswith('@'):
                child = 'decls'
                out.append(text[last:seg])
                out.append(escape_selector(prelude))
                last = i
            else:
                child = 'opaque'
            stack.append(child)
            seg = i + 1
        elif ch == '}':
            stack.pop()
            seg = i + 1
        elif ch == ';' and stack[-1] == 'rules':
            seg = i + 1
        i += 1
    out.append(text[last:])
    return ''.join(out)


def escape_selector(sel):
    out, i, n = [], 0, len(sel)
    while i < n:
        ch = sel[i]
        if sel.startswith('/*', i):
            j = sel.index('*/', i) + 2
            out.append(sel[i:j])
            i = j
        elif ch == '\\':
            out.append(sel[i:i + 2])
            i += 2
        elif ch in '"\'[':
            close = ']' if ch == '[' else ch
            j = i + 1
            while j < n and sel[j] != close:
                j += 2 if sel[j] == '\\' else 1
            out.append(sel[i:j + 1])
            i = j + 1
        elif ch == '.' and i + 1 < n and sel[i + 1] in CLASS_START:
            out.append('.\\%x ' % ord(sel[i + 1]))
            i += 2
        else:
            out.append(ch)
            i += 1
    return ''.join(out)


def millennium_js_rewrites(script):
    """Where Millennium 3.7's rewrite_script could change this script: a port
    of its scanner (quotes and templates, no regex literals), listing every
    class-name token it reads as following a "." inside a string."""
    found, stack, i, n = [], [['code', None, 0]], 0, len(script)
    while i < n:
        c, top = script[i], stack[-1]
        if top[0] == 'quote':
            if c == '\\' and i + 1 < n:
                i += 2
                continue
            if c == top[1]:
                stack.pop()
                i += 1
                continue
        elif top[0] == 'tmpl':
            if c == '\\' and i + 1 < n:
                i += 2
                continue
            if c == '`':
                stack.pop()
                i += 1
                continue
            if c == '$' and script[i + 1:i + 2] == '{':
                stack.append(['code', None, 0])
                i += 2
                continue
        else:
            if c in '"\'':
                stack.append(['quote', c, 0])
                i += 1
                continue
            if c == '`':
                stack.append(['tmpl', None, 0])
                i += 1
                continue
            if c == '{':
                top[2] += 1
            elif c == '}':
                if top[2] == 0 and len(stack) > 1:
                    stack.pop()
                    i += 1
                    continue
                if top[2] > 0:
                    top[2] -= 1
            if script.startswith('//', i):
                j = script.find('\n', i)
                i = n if j < 0 else j
                continue
            if script.startswith('/*', i):
                j = script.find('*/', i + 2)
                i = n if j < 0 else j + 2
                continue
        if c not in CLASS_CHAR:
            i += 1
            continue
        j = i
        while j < n and script[j] in CLASS_CHAR:
            j += 1
        if stack[-1][0] != 'code' and i > 0 and script[i - 1] == '.' and c in CLASS_START:
            found.append((script.count('\n', 0, i) + 1, script[max(0, i - 40):j + 10]))
        i = j
    return found


def millennium_css_rewrites(text):
    """Class names Millennium 3.7's selector rewrite could change: any "."
    before a class-name character in a selector, outside escapes, strings,
    attribute brackets and comments."""
    found = []

    def scan(sel):                              # step through it as rewrite_selector does
        i, n = 0, len(sel)
        while i < n:
            ch = sel[i]
            if ch == '\\':
                i += 2
            elif ch in '"\'[':
                close = ']' if ch == '[' else ch
                j = i + 1
                while j < n and sel[j] != close:
                    j += 2 if sel[j] == '\\' else 1
                i = j + 1
            elif ch == '.' and i + 1 < n and sel[i + 1] in CLASS_START:
                j = i + 1
                while j < n and sel[j] in CLASS_CHAR:
                    j += 1
                found.append((sel[i + 1:j], sel[:80]))
                i = j
            else:
                i += 1

    def walk(t):
        for prelude, body in css_blocks(t):
            head = prelude.strip()
            if head.startswith(('@media', '@supports', '@container', '@layer')):
                walk(body)
            elif not head.startswith('@'):
                scan(head)
    walk(text)
    return found


bad, rule_count = check_scope(css)
if bad:
    sys.exit('build: CSS scope check failed:\n  ' + '\n  '.join(bad))
if re.search(r'(?<![\w-])\d*\.?\d+v[wh]\b', re.sub(r'/\*.*?\*/', '', css, flags=re.S)):
    sys.exit('build: CSS still uses vw/vh (Tungsten measures against its root with cqw/cqh)')

if js.count("'__TUNGSTEN_MARKUP__'") != 1:
    sys.exit('build: the markup placeholder must appear exactly once in the script')
if f"const VERSION = '{VERSION}';" not in js or "el.setAttribute('data-version', VERSION)" not in js:
    sys.exit(f'build: script version does not match {VERSION}')
for needle in ('<style', '<script', 'tungsten-page'):
    if needle in markup:
        sys.exit(f'build: unexpected {needle} in the markup')


# ---------- libraryroot.custom.css ----------

CSS_HEAD = f'''@charset "UTF-8";
/* Tungsten {VERSION} · libraryroot.custom.css · Millennium theme for Steam

   Every rule below is scoped to #tungsten-root (Tungsten itself) or
   #tungsten-toggle (its button in Steam's title bar). Steam's own windows,
   menus, settings and dialogs never match them, so Steam looks exactly as it
   does without the theme whenever Tungsten is switched off or not mounted.
   Animation and custom property names carry a tg- prefix for the same reason.

   Generated from tungsten.html by build_theme.py. Edit the source and rebuild. */

'''
css_out = escape_css_classes(CSS_HEAD + css + '\n')       # (see "Millennium's class remapper")
left = millennium_css_rewrites(css_out)
if left:
    sys.exit('build: Millennium could still rewrite these CSS classes:\n  ' + '\n  '.join(f'.{c} in {s}' for c, s in left[:20]))

# ---------- libraryroot.custom.js ----------

JS_HEAD = f'''/* Tungsten {VERSION} · libraryroot.custom.js · Millennium theme for Steam

   One self-contained IIFE. Millennium loads this file into many Steam windows
   (menus, dialogs, Settings); it does nothing in any of them except three:
   - Big Picture mode, where Tungsten is the home screen and steps aside
     whenever one of Steam's own pages or dialogs is up;
   - the main Steam window, where it adds #tungsten-root over the library,
     just under Steam's title bar, plus a small toggle button in the title bar;
   - the in-game overlay ("SP Overlay: ..." windows), where it starts in
     In-Game Overlay Mode on the running game.

   Switch between Tungsten and Steam's own interface at any time by holding
   the controller's View button, with Ctrl + Shift + X or F12, or with the
   title bar button. The choice is remembered.

   GAMES is your Steam library, read from Steam's own stores (collectionStore,
   appStore, appDetailsStore). If they can't be reached within 20 seconds,
   Tungsten steps aside for Steam's own screens until the next start, and its
   log line says which of Steam's parts were missing. Play calls
   SteamClient.Apps.RunGame(gameid, "", -1, 100), falling back to
   steam://rungameid/<appid>.

   Dots in strings are written \\x2e: Millennium 3.7+ rewrites ".name" in
   theme scripts into Steam's class names (see build_theme.py).

   Generated from tungsten.html by build_theme.py. Edit the source and rebuild. */

'''
markup_js = json.dumps(markup, ensure_ascii=False)
js_out = escape_js_strings(JS_HEAD + js.replace("'__TUNGSTEN_MARKUP__'", markup_js, 1) + '\n')
left = millennium_js_rewrites(js_out)
if left:
    sys.exit('build: Millennium could still rewrite these script spots (a quote in a regex literal?):\n  '
             + '\n  '.join(f'line {ln}: {s!r}' for ln, s in left[:20]))
if shutil.which('node'):                         # the script still parses after all that
    import subprocess as _sp
    import tempfile
    with tempfile.NamedTemporaryFile('w', suffix='.mjs', delete=False, encoding='utf-8') as _t:
        _t.write(js_out)
    _r = _sp.run(['node', '--check', _t.name], capture_output=True, text=True)
    os.unlink(_t.name)
    if _r.returncode:
        sys.exit('build: libraryroot.custom.js does not parse:\n' + _r.stderr[-2000:])

# ---------- skin.json ----------

skin = {
    'name': NAME,
    'author': AUTHOR,
    'version': VERSION,
    'description': ('A console-style home screen for Steam Big Picture: your games and the rest of Steam on a '
                    'cross-shaped menu made for a TV and a controller, with an A to Z library, an in-game menu '
                    'in the overlay, and your apps. Hold View (or press Ctrl + Shift + X) to switch back to Steam\'s own '
                    'interface at any time. Beta, made with AI assistance (see the README).'),
    'tags': ['Big Picture', 'Launcher', 'Controller', 'Dark'],
    'github': {'owner': REPO[0], 'repo_name': REPO[1]},
    'header_image': f'{RAW}/images/header.jpg',
    'splash_image': f'{RAW}/images/splash.jpg',
    'UseDefaultPatches': True,
    'Patches': [
        # The main window, Big Picture ("Steam Big Picture Mode") and every
        # other window with "Steam" in its title.
        {
            'MatchRegexString': '.*SharedJSContext.*|.*Steam.*',
            'TargetCss': 'libraryroot.custom.css',
            'TargetJs': 'libraryroot.custom.js',
        },
        # The in-game overlay ("SP Overlay: ...").
        {
            'MatchRegexString': '.*SteamOverlay.*|.*Overlay.*',
            'TargetCss': 'libraryroot.custom.css',
            'TargetJs': 'libraryroot.custom.js',
        },
    ],
}
skin_out = json.dumps(skin, indent=4, ensure_ascii=False) + '\n'

# ---------- stubs ----------

STUB_CSS = '''/* Tungsten styles nothing in Big Picture's menus or the friends list
   (Big Picture itself gets libraryroot.custom.css). This file is here
   because Millennium's default patches ask for it. */
'''
STUB_JS = '''/* Tungsten runs nothing in Big Picture's menus or the friends list
   (Big Picture itself gets libraryroot.custom.js). This file is here
   because Millennium's default patches ask for it. */
'''

# ---------- README ----------

README = open(os.path.join(HERE, 'theme_readme.md'), encoding='utf-8').read().replace('{VERSION}', VERSION)

# ---------- write ----------

if os.path.isdir(OUT):
    shutil.rmtree(OUT)
os.makedirs(OUT)
files = {
    'skin.json': skin_out,
    'libraryroot.custom.css': css_out,
    'libraryroot.custom.js': js_out,
    'bigpicture.custom.css': STUB_CSS,
    'bigpicture.custom.js': STUB_JS,
    'friends.custom.css': STUB_CSS,
    'friends.custom.js': STUB_JS,
    'README.md': README,
}
for name, text in files.items():
    with open(os.path.join(OUT, name), 'w', encoding='utf-8', newline='\n') as f:
        f.write(text)

# The Big Picture screensaver (the menu's ribbons on their own) is built from
# the same source; it goes in the zip as its own folder (see the README).
import subprocess
subprocess.run([sys.executable, os.path.join(HERE, 'build_screensaver.py')], check=True)
SAVER = os.path.join(DIST, f'{NAME}-screensaver', 'index.html')

zpath = os.path.join(DIST, f'{NAME}-millennium-{VERSION}.zip')
if os.path.exists(zpath):
    os.remove(zpath)
with zipfile.ZipFile(zpath, 'w', zipfile.ZIP_DEFLATED) as z:
    for name in files:
        z.write(os.path.join(OUT, name), f'{NAME}/{name}')
    z.write(SAVER, f'{NAME}-screensaver/{NAME.lower()}/index.html')   # lowercase: Steam serves it from a host name

json.loads(open(os.path.join(OUT, 'skin.json'), encoding='utf-8').read())   # valid JSON
print(f'built {OUT}')
for name in files:
    print(f'  {name:26s} {os.path.getsize(os.path.join(OUT, name)):>8,d} bytes')
print(f'  {os.path.basename(zpath):26s} {os.path.getsize(zpath):>8,d} bytes')
print(f'  CSS rules checked: {rule_count}, all scoped')
