#!/usr/bin/env python3
"""Extract Claude Code Desktop keyboard shortcuts and diff against the last
snapshot. Silent (exit 0, no output) when nothing changed.

The app stopped shipping its UI locally in 6.x: Contents/Resources/ion-dist is
now a one-page "Claude was updated" placeholder, and the packed
main_window/index.html says in so many words that "everything else gets loaded
from claude.ai". The renderer bundle is fetched from assets-proxy.anthropic.com
and lands in Electron's HTTP cache, so that cache is the source now.

Cache entries are Chromium "simple cache" files: a 24-byte header, the request
URL as the key, then the response body exactly as served — zstd, in practice.

The catch worth remembering: this corpus is "every chunk this Mac loaded
recently", not a complete bundle. A screen nobody opened can be missing
entirely, and `--sources` prints which chunk each section came from and how old
it is so that case is visible rather than silent.

Sources (located by content, never by file name — names carry a build hash):
  1. pane/composer table   -- array of {command,key,code,when,mac,gate,matchBy}
  2. command registry      -- {name:{description,...,shortcut:{bindings:[...]}}}
  3. shortcuts modal       -- rows rendered in the Cmd+/ dialog
"""

import json
import os
import plistlib
import re
import struct
import sys
import time
import zlib
from compression import zstd  # stdlib, Python 3.14+
from pathlib import Path

APP = Path("/Applications/Claude.app")
CACHE = Path.home() / "Library/Application Support/Claude/Cache/Cache_Data"
ASSET_PREFIX = "https://assets-proxy.anthropic.com/claude-ai/"
SNAPSHOT = Path(__file__).with_name("snapshot.json")
# Bumped when a section's rows change meaning, not just their values. 2: 19.x —
# registry labels come from a different table, and the modal section is the ⌘/
# group table rather than every shortcut row rendered anywhere in the app, so
# rows written by schema 1 are not comparable and must not be diffed or carried.
SCHEMA = 2

# Sections whose parse came out incomplete this run. A row this script
# failed to read is not a shortcut that was taken away, so a section in
# here never contributes removals: the previous snapshot's rows are kept.
DRIFT = set()

# How far back to take cached chunks; 0 means no limit, which is the default.
# A window looks tempting and is a trap: reading an entry does not rewrite its
# file, so a chunk that is still current but was first fetched months ago keeps
# its old mtime, and any window quietly drops it (a 30-day one cost three of the
# modal chunk's imports). mtime says when a copy was written, never whether it
# is still part of the deployed build.
WINDOW_DAYS = float(os.environ.get("CCD_SHORTCUTS_CACHE_DAYS", "0"))

SIMPLE_CACHE_MAGIC = struct.pack("<Q", 0xFCFB6D1BA7725C30)
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
GZIP_MAGIC = b"\x1f\x8b\x08"


def app_version() -> str:
    try:
        info = plistlib.loads((APP / "Contents/Info.plist").read_bytes())
        return info.get("CFBundleShortVersionString", "?")
    except Exception:
        return "?"


def unescape(s):
    """JS string escapes survive the regex: `cmd+shift+\\\\`, `cmd+1\\u20269`."""
    if "\\" not in s:
        return s
    try:
        return s.encode().decode("unicode_escape")
    except UnicodeDecodeError:  # already decoded (a lone trailing `\\`)
        return s


def cache_key(head):
    """Request URL of a Chromium simple-cache entry, or None if the file is not
    one. Layout: magic u64, version u32, key_length u32, key_hash u32, four bytes
    of padding, then the key. An isolated entry prefixes the key with its cache
    partition (`1/0/https://…`), hence the search for the scheme rather than a
    fixed offset."""
    if not head.startswith(SIMPLE_CACHE_MAGIC):
        return None
    klen = struct.unpack_from("<I", head, 12)[0]
    if not 0 < klen <= 1000 or 24 + klen > len(head):
        return None
    key = head[24:24 + klen].decode("utf-8", "replace")
    i = key.find("https://")
    return key[i:] if i >= 0 else None


def decompress(blob):
    """Entry body as text. The body is stored as served, so it carries the
    response's content-encoding; zstd and gzip cover everything the asset host
    sends. The compressed stream is found by magic instead of by walking the
    stream layout — a magic that lands inside the header stream simply fails to
    decompress, so a few candidate offsets are tried before giving up."""
    for magic, expand in (
        (ZSTD_MAGIC, lambda b: zstd.ZstdDecompressor().decompress(b)),
        (GZIP_MAGIC, lambda b: zlib.decompress(b, 16 + zlib.MAX_WBITS)),
    ):
        at = blob.find(magic)
        for _ in range(4):
            if at < 0:
                break
            try:
                out = expand(blob[at:])
                if out:
                    return out.decode("utf-8", "replace")
            except Exception:
                pass
            at = blob.find(magic, at + 4)
    return blob.decode("utf-8", "replace")  # identity-encoded


# `shared-1-Br76wQvv.js` -> `shared-1`. The build hash is eight characters and
# may itself contain a dash (`shared-39-nl-1lpZw.js`, `shared-frame-CJfW4IE-.js`),
# so it is cut by length from the end rather than at the last dash.
HASHED_NAME_RE = re.compile(r"^(.*)-[A-Za-z0-9_-]{8}\.js$")


def logical_name(fname):
    m = HASHED_NAME_RE.match(fname)
    return m.group(1) if m else fname.removesuffix(".js")


_INDEX = None   # logical chunk name -> (path, mtime, file name)
_BY_FILE = {}   # "name-BUILDHASH.js" -> logical chunk name
_EXACT = {}     # "name-BUILDHASH.js" -> (path, mtime) for THAT build's copy
_SRC = {}       # cache key (exact file name, or logical name) -> source


def index():
    """Newest cached copy of every asset chunk. The same logical chunk is cached
    once per build it was served from, so entries are collapsed by the name with
    the build hash stripped (`shared-1-Br76wQvv.js` -> `shared-1`) and the newest
    mtime wins."""
    global _INDEX
    if _INDEX is not None:
        return _INDEX
    _INDEX = {}
    floor = time.time() - WINDOW_DAYS * 86400 if WINDOW_DAYS > 0 else 0
    if not CACHE.is_dir():
        return _INDEX
    for path in CACHE.iterdir():
        try:
            st = path.stat()
        except OSError:
            continue
        if not path.is_file() or st.st_mtime < floor:
            continue
        try:
            with open(path, "rb") as f:
                url = cache_key(f.read(1024))
        except OSError:
            continue
        if not url or not url.startswith(ASSET_PREFIX) or not url.endswith(".js"):
            continue
        fname = url.rsplit("/", 1)[-1]
        logical = logical_name(fname)
        _BY_FILE[fname] = logical
        # The exact build-hashed name is the only reliable identity. A `c<hex>`
        # name is a per-build chunk id, not a stable module name: the cache holds
        # `c22450232-Zz9j2MbP.js` (16 KB, the command descriptor map) and
        # `c22450232-CEVpl8wa.js` (285 bytes, e2e email regexes) — same logical
        # name, different modules. Collapsing those and taking the newest hands
        # back the wrong file, which is why a label the bundle does hold can
        # still read as absent.
        prev_exact = _EXACT.get(fname)
        if prev_exact is None or st.st_mtime > prev_exact[1]:
            _EXACT[fname] = (path, st.st_mtime)
        prev = _INDEX.get(logical)
        if prev is None or st.st_mtime > prev[1]:
            _INDEX[logical] = (path, st.st_mtime, fname)
    return _INDEX


def chunk_mtime(fname):
    index()
    exact = _EXACT.get(fname)
    if exact:
        return exact[1]
    entry = index().get(_BY_FILE.get(fname) or logical_name(fname))
    return entry[1] if entry else None


def chunk_src(fname):
    """Source of one chunk by the file name an import spells it with, read once
    and kept. The build hash in that name may not be the copy the cache holds;
    another build of the same logical chunk is accepted, because what this
    resolves — an export list, a message object — survives a rebuild far better
    than it survives being absent."""
    index()
    exact = _EXACT.get(fname)
    if exact is not None:
        if fname not in _SRC:
            _SRC[fname] = decompress(exact[0].read_bytes())
        return _SRC[fname]
    logical = _BY_FILE.get(fname) or logical_name(fname)
    entry = index().get(logical)
    if entry is None:
        return None
    if logical not in _SRC:
        _SRC[logical] = decompress(entry[0].read_bytes())
    return _SRC[logical]


def bundle_search(pattern, literal=None):
    """First match of `pattern` anywhere in the cached bundle — labels for a row
    can live in a different chunk than the modal that renders it. `literal` is a
    plain substring every match must contain; it skips the regex on the chunks
    that cannot match, which is nearly all of them."""
    for _, src in chunks():
        if literal is not None and literal not in src:
            continue
        m = re.search(pattern, src)
        if m:
            return m
    return None


def message_text(key):
    """`<key>:{defaultMessage:"…"}` from anywhere in the bundle, but only when
    every chunk holding that key agrees. A generic key (`stop`, `close`, `find`)
    sits in several message objects, so the first hit is not an answer."""
    pat = re.compile(r'(?<![\w$])' + re.escape(key) + r':\{defaultMessage:"([^"]*)"')
    literal = key + ':{defaultMessage:"'
    seen = set()
    for _fname, src in chunks():
        if literal not in src:
            continue
        seen.update(pat.findall(src))
        if len(seen) > 1:
            return None
    return decode_msg(next(iter(seen))) if len(seen) == 1 else None


def chunks():
    """(file name, source) for every cached chunk, most recently fetched first.
    Ordering by recency rather than by size is what keeps a module that was
    dropped from the build months ago from answering before the chunk the app
    loaded this morning."""
    index()
    for fname, (path, _mtime) in sorted(_EXACT.items(), key=lambda kv: -kv[1][1]):
        if fname not in _SRC:
            _SRC[fname] = decompress(path.read_bytes())
        yield fname, _SRC[fname]


# --- 1. pane / composer table -------------------------------------------------

# Entries are parsed in two steps instead of one order-sensitive pattern: an
# earlier version spelled out `code?,when?,mac?,gate?` in order and silently
# dropped every entry carrying an unlisted field (`matchBy:"key"` on
# backgroundTasks / attachTerminalOutput). Anchor on `{command:"…"` , swallow the
# whole object, then read fields by name — new fields can appear in any order.
PANE_ENTRY_RE = re.compile(r'\{(command:"\w+"(?:,\w+:(?:"[^"]*"|!\d|\w+))*)\}')
PANE_ATTR_RE = re.compile(r'(\w+):(?:"([^"]*)"|(!\d)|(\w+))')
# Every real keybinding has command+key adjacent; used to detect silent drops.
PANE_ANCHOR_RE = re.compile(r'\{command:"\w+",key:"')
# Digit families are generated, not written out, so their keys are template
# literals the static table cannot see:
#   `nR.map(e=>({command:`selectBrowserTab${e}`,key:`cmd+${e}`,…}))`
#   `[...nR,"0"].flatMap(e=>{let t=e==="0"?"newPreset":`selectPreset${e}`;…})`
# They are expanded over the digit list and tagged `tpl` — hidden from the rendered
# table (⌘1…9 as nine rows is noise) but still found by the modal rows that look
# them up through the pane-table helpers ("Select preset", "Jump to Browser tab").
PANE_TPL_RE = re.compile(
    r'\{command:(?:`([^`]*)`|(\w+)),key:`([^`]*)`'
    r'((?:,\w+:(?:"[^"]*"|`[^`]*`|!\d|\w+))*)\}')
PANE_MAP_RE = re.compile(
    r'(?:\[\.\.\.(\w+)(?:,"([^"]*)")?\]|(?<![\w$])(\w+))\.(?:flatMap|map)\(')
PANE_ALT_RE = re.compile(r'let \w+=\w+==="([^"]*)"\?"(\w+)":`([^`]*)`')
PLACEHOLDER_RE = re.compile(r'\$\{\w+\}')
# The digit-family list literal `nR=["1","2",…]`; `pane_families` reads its items.
QUOTED_RE = re.compile(r'"([^"]*)"')
PANE_KEEP = ("when", "gate", "matchBy")


def pane_table(src):
    out = []
    for body in PANE_ENTRY_RE.findall(src):
        attrs = {}
        for name, quoted, bang, bare in PANE_ATTR_RE.findall(body):
            attrs[name] = quoted if quoted else (bang or bare)
        if "key" not in attrs:
            continue
        e = {"command": attrs["command"], "key": unescape(attrs["key"])}
        if "mac" in attrs:
            e["mac"] = attrs["mac"] == "!0"
        for k in PANE_KEEP:
            if attrs.get(k):
                e[k] = attrs[k]
        out.append(e)

    out += pane_families(src)

    anchors = len(PANE_ANCHOR_RE.findall(src))
    if out and len(out) < anchors:
        DRIFT.add("pane")
        print(f"WARN: pane table parsed {len(out)} of {anchors} keybinding entries "
              "— an entry shape changed; extract.py needs updating. The missing "
              "rows are NOT removed shortcuts.", file=sys.stderr)
    return out


def pane_families(src):
    """Expand the generated digit families into concrete `tpl` entries."""
    out = []
    for m in PANE_TPL_RE.finditer(src):
        cmd_tpl, cmd_var, key_tpl, tail = m.groups()
        head = src[max(0, m.start() - 600):m.start()]
        anchor = None
        for a in PANE_MAP_RE.finditer(head):
            anchor = a
        if anchor is None:
            continue
        listvar = anchor.group(1) or anchor.group(3)
        lit = re.search(r'(?<![\w$])' + re.escape(listvar) + r'=\[((?:"[^"]*",?)+)\]', src)
        if not lit:
            continue
        values = QUOTED_RE.findall(lit.group(1))
        if anchor.group(2):  # `[...nR,"0"]`
            values.append(anchor.group(2))
        alt = PANE_ALT_RE.search(head) if cmd_var else None
        if cmd_var and alt is None:
            continue
        if alt:
            cmd_tpl = alt.group(3)
        attrs = {}
        for name, quoted, bang, bare in PANE_ATTR_RE.findall(tail):
            attrs[name] = quoted if quoted else (bang or bare)
        for v in values:
            command = (alt.group(2) if alt and v == alt.group(1)
                       else PLACEHOLDER_RE.sub(v, cmd_tpl))
            e = {"command": command, "key": PLACEHOLDER_RE.sub(v, key_tpl), "tpl": True}
            if "mac" in attrs:
                e["mac"] = attrs["mac"] == "!0"
            for k in PANE_KEEP:
                if attrs.get(k):
                    e[k] = attrs[k]
            out.append(e)
    return out


# --- JS source scanners -------------------------------------------------------

# 19.x moved both the registry and the ⌘/ modal from hand-written object entries
# to compact data tables (`{id:[ "mod+shift+o" | {keys,platform,app,code} ]}`,
# `[[title,"id id id"],…]`). A regex cannot follow those: the values nest, carry
# ternaries on platform flags and spread `"a b c".split(" ")`. Everything below
# is read with a real brace scanner and a tiny expression evaluator instead, so
# a new field or a reordered one no longer silently drops a command.

OPENERS = {"{": "}", "[": "]", "(": ")"}


def skip_string(s, i):
    """Index just past the string literal starting at `s[i]`."""
    quote = s[i]
    i += 1
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == quote:
            return i + 1
        i += 1
    return i


def balanced(s, start):
    """The `{…}` / `[…]` / `(…)` beginning at `start`, string literals skipped."""
    opener = s[start]
    closer = OPENERS[opener]
    depth, i = 0, start
    while i < len(s):
        c = s[i]
        if c in "\"'`":
            i = skip_string(s, i)
            continue
        if c == opener:
            depth += 1
        elif c == closer:
            depth -= 1
            if depth == 0:
                return s[start:i + 1]
        i += 1
    return None


def split_top(body):
    """`{a:1,b:[2,3]}` -> ['a:1', 'b:[2,3]'] — commas at nesting depth 0 only."""
    inner = body[1:-1]
    out, depth, last, i = [], 0, 0, 0
    while i < len(inner):
        c = inner[i]
        if c in "\"'`":
            i = skip_string(inner, i)
            continue
        if c in "{[(":
            depth += 1
        elif c in "}])":
            depth -= 1
        elif c == "," and depth == 0:
            out.append(inner[last:i])
            last = i + 1
        i += 1
    if inner[last:].strip():
        out.append(inner[last:])
    return out


# `name={…}` / `name=[…]`, but not `o.name=` and not `xname=`.
def declarations(src, opener):
    """(name, body) for every `name=<opener…>` in `src`."""
    for m in re.finditer(r'(?<![\w$.])([\w$]+)=\s*(?=\%s)' % opener, src):
        body = balanced(src, m.end())
        if body:
            yield m.group(1), body


def declaration(src, name):
    """Body of `name={…}` / `name=[…]`, or None."""
    m = re.search(r'(?<![\w$.])' + re.escape(name) + r'=\s*(?=[\[{])', src)
    return balanced(src, m.end()) if m else None


ENTRY_KEY_RE = re.compile(r'^\s*(?:"([^"]+)"|([\w$]+))\s*:\s*')
STR_LITERAL_RE = re.compile(r'^\s*"((?:[^"\\]|\\.)*)"\s*$')
# A minified field value: a string, a negated number (`!0`), or a bare name.
OBJ_FIELD_RE = re.compile(
    r'([\w$]+)\s*:\s*(?:"((?:[^"\\]|\\.)*)"|(!?\d+)|([\w$]+))')


def entry_key(piece):
    """`toggle_sidebar:["cmd+b"]` -> ('toggle_sidebar', '["cmd+b"]')."""
    m = ENTRY_KEY_RE.match(piece)
    return (m.group(1) or m.group(2), piece[m.end():]) if m else (None, None)


def as_string(piece):
    m = STR_LITERAL_RE.match(piece)
    return unescape(m.group(1)) if m else None


def object_fields(piece):
    """`{keys:"cmd+j",code:"KeyJ"}` -> dict, read by name so order never matters."""
    piece = piece.strip()
    if not piece.startswith("{"):
        return None
    return {m.group(1): (unescape(m.group(2)) if m.group(2) is not None
                         else (m.group(3) or m.group(4)))
            for m in OBJ_FIELD_RE.finditer(piece)}


def split_ternary(expr):
    """`cond?a:b` split at depth 0, nested ternaries honoured."""
    depth, i, q = 0, 0, -1
    while i < len(expr):
        c = expr[i]
        if c in "\"'`":
            i = skip_string(expr, i)
            continue
        if c in "{[(":
            depth += 1
        elif c in "}])":
            depth -= 1
        elif depth == 0 and c == "?":
            q = i
            break
        i += 1
    if q < 0:
        return None
    depth, pending, i = 0, 0, q + 1
    while i < len(expr):
        c = expr[i]
        if c in "\"'`":
            i = skip_string(expr, i)
            continue
        if c in "{[(":
            depth += 1
        elif c in "}])":
            depth -= 1
        elif depth == 0 and c == "?":
            pending += 1
        elif depth == 0 and c == ":":
            if pending == 0:
                return expr[:q], expr[q + 1:i], expr[i + 1:]
            pending -= 1
        i += 1
    return None


SPLIT_CALL_RE = re.compile(r'^"((?:[^"\\]|\\.)*)"\.split\("\s?"\)$')
FN_CALL_RE = re.compile(r'^([\w$]+)\("((?:[^"\\]|\\.)*)"\)$')
BARE_NAME_RE = re.compile(r'^[A-Za-z_$][\w$]*$')
# What evaluating a key expression is allowed to produce: `cmd+shift+1…9`,
# `alt+click`, `esc esc`, `f12`. Anything with JS punctuation left in it is an
# expression the evaluator did not understand, and is reported, never shipped.
KEY_SHAPE_RE = re.compile(r'^(?:[a-z0-9]+\+)*[^\s+()"{}?]+(?: [^\s+()"{}?]+)?$')


class Unevaluated(Exception):
    """An expression shape the evaluator does not know — never silently [] ."""


def evaluate(expr, env):
    """A key expression -> list of key strings. Raises rather than returning [],
    because a silent empty list is indistinguishable from a removed shortcut."""
    expr = expr.strip()
    if not expr:
        return []
    parts = split_ternary(expr)
    if parts:
        cond, yes, no = parts
        flag = env.get(cond.strip())
        if flag is None:
            raise Unevaluated(f"unknown platform flag {cond.strip()!r}")
        return evaluate(yes if flag else no, env)
    if expr.startswith("["):
        out = []
        for item in split_top(balanced(expr, 0)):
            item = item.strip()
            out += evaluate(item[3:], env) if item.startswith("...") else \
                evaluate(item, env)
        return out
    literal = as_string(expr)
    if literal is not None:
        return [literal]
    m = SPLIT_CALL_RE.match(expr)
    if m:
        return unescape(m.group(1)).split(" ")
    m = FN_CALL_RE.match(expr)
    if m and m.group(1) in env.get("_fns", {}):
        return env["_fns"][m.group(1)](unescape(m.group(2)))
    if BARE_NAME_RE.match(expr):
        value = env.get(expr)
        if isinstance(value, list):
            return list(value)
    raise Unevaluated(expr[:60])


# --- 2. command registry ------------------------------------------------------

# 18.x stored label and keys together:
#     cmd:{description:{defaultMessage:"Ant tools"},shortcut:{bindings:[{key:…}]}}
# 19.x splits them. The keys live in one compact table, expanded at runtime:
#     M5={quick_chat:["cmd+ctrl+k",{keys:"ctrl+alt+k",platform:"non-mac"}],…}
#     nk={command_palette:{b:uA("command_palette")},ask_claude:{b:fR},
#         ...Object.fromEntries(Object.entries(M5).map(([k,v])=>[k,{b:v.flatMap(M3)}]))}
# `M3` is the expander, re-implemented in `expand_binding` below. The labels moved
# to the command descriptor map and the ⌘/ label table — see `command_labels`.
SPREAD_TABLE_RE = re.compile(r'Object\.fromEntries\(Object\.entries\(([\w$]+)\)')
# `uA=(function(e){let{key:t,shift:n}=TG[e]…` — the palette keys come from a
# two-entry default table rather than from a binding list.
DEFAULT_FN_RE = re.compile(
    r'(?:function ([\w$]+)|([\w$]+)=\(?function\s*)\(\w\)\{'
    r'let\{key:\w+,shift:\w+\}=([\w$]+)\[\w\]')
DEFAULT_ENTRY_RE = re.compile(r'(\w+):\{key:"([^"]+)"(,shift:!0)?\}')
BIND_OBJ_RE = re.compile(r'\{(key:"[^"]*"[^{}]*)\}')
BIND_FIELD_RE = re.compile(r'(\w+):(?:"([^"]*)"|\[([^\]]*)\])')
# Registry keys are written for the running platform; the desktop app on this
# machine is mac, so `platform:"non-mac"` and `app:"web"` bindings are dropped.
PLATFORM, TARGET_APP = "mac", "desktop"


def bindings_of(text):
    """(key, modifiers, platform, app) for every binding object in `text`."""
    for body in BIND_OBJ_RE.findall(text):
        fields = {}
        for m in BIND_FIELD_RE.finditer(body):
            fields[m.group(1)] = m.group(2) if m.group(2) is not None else m.group(3)
        if "key" in fields:
            yield (fields["key"], fields.get("modifiers", ""),
                   fields.get("platform", ""), fields.get("app", ""))


def hoisted(src, name):
    """`fR=[{…},{…}]` — the array body; one level of nesting (modifiers:[…])."""
    m = re.search(r'(?<![\w$])' + re.escape(name)
                  + r'=(\[(?:[^\[\]]|\[[^\[\]]*\])*\])', src)
    return m.group(1) if m else None


def default_tables(src):
    """{helper: {command id: (key, shift)}} for `bindings:uA("id")`."""
    out = {}
    for declared, assigned, table in DEFAULT_FN_RE.findall(src):
        body = declaration(src, table)
        if body:
            out[declared or assigned] = {
                i: (k, bool(sh)) for i, k, sh in DEFAULT_ENTRY_RE.findall(body)}
    return out


def expand_binding(item):
    """`M3`: one compact entry -> one binding object per platform it applies to.
    `mod+` becomes `cmd+` on mac and `ctrl+` elsewhere; a `cmd+` spelled out
    pins the entry to mac."""
    fields = {"keys": item} if isinstance(item, str) else dict(item)
    keys = fields.pop("keys", None)
    if keys is None:
        raise Unevaluated("binding without keys")
    pinned = "mac" if "cmd+" in keys else fields.get("platform")
    out = []
    for platform in ([pinned] if pinned else ["mac", "non-mac"]):
        parts = keys.replace(
            "mod+", "cmd+" if platform == "mac" else "ctrl+", 1).split("+")
        binding = dict(fields)
        binding.update(key=parts[-1], modifiers=parts[:-1], platform=platform)
        out.append(binding)
    return out


def shortcut_map(src, name):
    """`M5={id:[ "keys" | {keys,…} ]}` -> {id: [binding, …]}."""
    body = declaration(src, name)
    if not body:
        return {}
    out = {}
    for piece in split_top(body):
        cid, value = entry_key(piece)
        if not cid or not (value or "").strip().startswith("["):
            continue
        binds = []
        for item in split_top(balanced(value, value.index("["))):
            literal = as_string(item)
            binds += expand_binding(
                literal if literal is not None else (object_fields(item) or {}))
        out[cid] = binds
    return out


def this_platform(binds):
    """Keys of `binds` that fire in the desktop app on this machine."""
    keys = []
    for b in binds:
        if b.get("platform") != PLATFORM or b.get("app") not in (None, "", TARGET_APP):
            continue
        combo = "+".join(list(b.get("modifiers", [])) + [b["key"]])
        if combo not in keys:
            keys.append(combo)
    return keys


def registry_table(src):
    """The `nk` object: the name of the compact table it spreads, plus the few
    commands whose bindings are computed instead of written out."""
    for name, body in declarations(src, "{"):
        spread = SPREAD_TABLE_RE.search(body)
        if spread and body.count(":{b:") >= 2:
            return name, body, spread.group(1)
    return None, None, None


def registry(src):
    name, body, table = registry_table(src)
    if not name:
        return {}
    out, defaults = {}, default_tables(src)
    for cid, binds in shortcut_map(src, table).items():
        keys = this_platform(binds)
        if keys:
            out[cid] = {"keys": keys, "label": cid}
    declared = set(out)
    for piece in split_top(body):
        cid, value = entry_key(piece)
        if not cid or not (value or "").strip().startswith("{"):
            continue
        inner = (object_fields(value) or {}).get("b")
        keys = []
        m = re.search(r'b:([\w$]+)\("([\w$]+)"\)', value)
        if m:  # `{b:uA("command_palette")}` — from the default table
            entry = defaults.get(m.group(1), {}).get(m.group(2))
            if entry:
                key, shift = entry
                keys = ["+".join(["cmd"] + (["shift"] if shift else []) + [key])]
        elif inner:  # `{b:fR}` — a hoisted binding array
            text = hoisted(src, inner)
            if text:
                keys = this_platform([
                    {"key": unescape(k),
                     "modifiers": [x.strip('"') for x in mods.split(",") if x.strip()],
                     "platform": plat or PLATFORM, "app": app}
                    for k, mods, plat, app in bindings_of(text)])
        if keys:
            out[cid] = {"keys": keys, "label": cid}
        declared.add(cid)

    written = len(split_top(declaration(src, table) or "{}"))
    if out and len(out) < written * 0.8:
        DRIFT.add("registry")
        print(f"WARN: registry resolved keys for {len(out)} of {written} commands "
              "in the shortcut table — an entry shape changed; extract.py needs "
              "updating. The missing rows are NOT removed shortcuts.",
              file=sys.stderr)
    return out


# --- labels -------------------------------------------------------------------

# Two sources, because 19.x took the label off the registry entry:
#   the ⌘/ label table      `g("split_click","Open in split view","8IBKnZ",…)`
#   the descriptor map      `{shortcuts_modal:{d:ke.description,…}}` over
#                           `ke=u(l("description","Keyboard shortcuts","vzYPVX"))`
# Both are flat runs of (key, message, id) triples, so one reader covers them.
MESSAGE_ID_RE = re.compile(r'^[0-9A-Za-z+/]{6,12}$')
COMMAND_ID_RE = re.compile(r'^[a-z][A-Za-z0-9_]*$')
FIELD_ID_RE = re.compile(r'^[a-z][A-Za-z0-9_]*$')
# 19.9903.1 dropped real ESM for a `$lk$` loader: a chunk now registers itself
# with `(self.$lk$??=[]).push("./self.js",[';import"./dep.js"',slot,…],(function(
# $lk$,a,b,…){…}))`. Dependencies are side-effect imports inside string literals
# and cross-chunk bindings arrive as positional wrapper parameters, so the names
# group is optional -- without this the import graph of a new-format chunk reads
# as empty and every label lookup that has to hop out of it fails.
IMPORT_RE = re.compile(r'import(?:\{([^}]*)\}from)?"\./([\w.\-]+\.js)"')
# 19.9903.1 renamed the descriptor field from `d` to `description` and started
# wrapping the short entries in a helper call, so both shapes are read:
#   command_palette:{description:we.description,group:"other"}
#   search_palette:Q(Te.description)
DESCRIPTOR_RE = re.compile(r'(?:^|[,{])\s*(?:d|description)\s*:\s*([\w$]+)\.([\w$]+)')
DESCRIPTOR_CALL_RE = re.compile(r'^[\w$]+\(\s*([\w$]+)\.([\w$]+)\s*\)$')
REMOTE_LABEL_RE = re.compile(r'^\s*[\w$]+\("([0-9a-z]{5,10})"\)\s*$')


def decode_msg(text):
    """`Claude\\u2019s response` -> `Claude’s response`. Decoding twice is a
    no-op for these strings, so callers that already decode stay correct."""
    try:
        return text.encode().decode("unicode_escape")
    except UnicodeDecodeError:
        return text


def triple_runs(src, keyed=COMMAND_ID_RE, minimum=9):
    """{key: message} for every `f("key","Message","msgid",…)` run in `src`.
    `minimum` guards against reading an unrelated three-string call as a table;
    a label var holds a single triple, so its reader passes 3."""
    out = {}
    for m in re.finditer(r'\(\s*"', src):
        body = balanced(src, m.start())
        if not body:
            continue
        parts = split_top(body)
        if len(parts) < minimum or len(parts) % 3:
            continue
        values = [as_string(p) for p in parts]
        if any(v is None for v in values):
            continue
        triples = [values[i:i + 3] for i in range(0, len(values), 3)]
        if not all(keyed.match(a) and MESSAGE_ID_RE.match(c) for a, _b, c in triples):
            continue
        for key, message, _mid in triples:
            out.setdefault(key, decode_msg(message))
    return out


def label_var_runs(src):
    """`ke=u(l("description","Keyboard shortcuts","vzYPVX"))` -> {'ke': {...}}."""
    out = {}
    for m in re.finditer(r'(?<![\w$.])([\w$]+)=[\w$]+\(\s*[\w$]+\(', src):
        call = balanced(src, src.index("(", m.end() - 1))
        if not call:
            continue
        run = triple_runs("(" + call[1:-1] + ")", keyed=FIELD_ID_RE, minimum=3)
        if run:
            out[m.group(1)] = run
    return out


_LABELS = (None, None)   # (modal chunk text, resolved labels) — built once


def command_labels(modal_src):
    """{command id: English label} from the modal chunk and the chunks it imports."""
    global _LABELS
    if _LABELS[0] is modal_src:
        return _LABELS[1]
    labels, descriptors, varruns = {}, {}, {}
    # Two hops, because the label of a descriptor entry is one import further out
    # than the map: the modal imports the descriptor map, and the map imports the
    # message objects its `d:` fields point at (`file_upload:{d:se.description}`
    # over `se` from another chunk).
    sources, seen = [modal_src], set()
    frontier = [modal_src]
    for _hop in range(2):
        nxt = []
        for text in frontier:
            for _names, fname in IMPORT_RE.findall(text):
                if fname in seen:
                    continue
                seen.add(fname)
                other = chunk_src(fname)
                if other and len(other) < 1_000_000:
                    sources.append(other)
                    nxt.append(other)
        frontier = nxt
    for src in sources:
        varruns.update(label_var_runs(src))
    for src in sources:
        for _name, body in declarations(src, "{"):
            for piece in split_top(body):
                cid, value = entry_key(piece)
                if not cid or not COMMAND_ID_RE.match(cid) or not value:
                    continue
                value = value.strip()
                if value.startswith("{"):
                    m = DESCRIPTOR_RE.search(value[1:-1])
                else:
                    m = DESCRIPTOR_CALL_RE.match(value)
                if m and m.group(1) in varruns:
                    descriptors.setdefault(
                        cid, varruns[m.group(1)].get(m.group(2)))
    for src in sources:
        for cid, text in triple_runs(src).items():
            labels.setdefault(cid, text)
    # The modal's own table wins over an imported one, and both win over the
    # descriptor map — that is the order `y[e] ?? v[c(e)]?.d ?? e` resolves in.
    for cid, text in triple_runs(modal_src).items():
        labels[cid] = text
    for cid, text in descriptors.items():
        if text and cid not in labels:
            labels[cid] = text
    # `cai_dreamy_mountain_bar_toggle:_("1h99ihk")` — fetched at runtime by id.
    for _name, body in declarations(modal_src, "{"):
        for piece in split_top(body):
            cid, value = entry_key(piece)
            if cid and COMMAND_ID_RE.match(cid) and value and cid not in labels:
                m = REMOTE_LABEL_RE.match(value)
                if m:
                    labels[cid] = f"[远程文案 {m.group(1)}]"
    _LABELS = (modal_src, labels)
    return labels


# --- 3. Cmd+/ modal -----------------------------------------------------------

# The modal is no longer a list of rendered rows. It is built from three tables:
#   b = [[title,"id id id"],…]     the groups, in display order
#   A = {id:[keys…]}               keys the modal states itself
#   y = {...labels, …}             the label map
# and a fallback `N(e)`: a command in the pane table takes the pane's key,
# anything else takes the registry's. Rows are reproduced in that order.
MAC_UA_RE = re.compile(r'macintosh', re.I)
ARROW_RE = re.compile(r'(?i)^arrow')
# `when:"isClaudeApp || !isLinux"` — this machine is the mac desktop app.
WHEN_ENV = {"isClaudeApp": True, "isMac": True,
            "isLinux": False, "isWindows": False, "isWeb": False}
WHEN_SAFE = re.compile(r"[\sTrueFalsandot()]+")


def when_true(expr):
    """`!isLinux` / `isClaudeApp || !isLinux` -> is this binding live on this
    machine. Whitelisting only `isClaudeApp` dropped the ⌥f5 diff-navigation keys."""
    if not expr:
        return True
    py = re.sub(r"[A-Za-z_]\w*", lambda m: str(WHEN_ENV.get(m.group(0), False)), expr)
    py = py.replace("||", " or ").replace("&&", " and ").replace("!", " not ")
    if not WHEN_SAFE.fullmatch(py):
        return True  # an unfamiliar shape: show the key rather than drop it
    try:
        return bool(eval(py, {"__builtins__": {}}, {}))
    except SyntaxError:
        return True


def pane_keys(command, pane):
    """The pane table's keys for one command on this machine. The ⌘/ modal's
    `N(e)` reads this table first for any command that appears in it, so without
    it every pane-owned row (⌃O cycleTranscriptMode, ⌘J toggleTerminal, …) is
    keyless and a rebaseline would drop it."""
    keys = []
    for e in pane:
        if e["command"] != command or not when_true(e.get("when")):
            continue
        if e.get("mac") is False:
            continue
        key = unescape(e["key"])
        if key not in keys:
            keys.append(key)
    return keys


LK_PARAMS_RE = re.compile(r'\]\s*,\s*\(function\(([^)]*)\)')
LK_IMPORT_ITEM_RE = re.compile(r'^\'\s*;\s*import"\./([\w.\-]+\.js)"\s*\'$')
_LK_BINDINGS = {}
_LK_EXPORTS = {}


def lk_bindings(src):
    """{wrapper parameter: (dependency file, export slot)} for a `$lk$` chunk.

    The manifest array alternates a `';import"./dep.js"'` marker with the export
    slots taken from that dependency, and the wrapper's parameters after `$lk$`
    line up with those slots in order."""
    hit = _LK_BINDINGS.get(id(src))
    if hit is not None:
        return hit
    out = {}
    _LK_BINDINGS[id(src)] = out
    head = src[:4000]
    if "$lk$??=[]).push(" not in head:
        return out
    try:
        arr = balanced(src, src.index("[", head.index(".push(")))
    except ValueError:
        return out
    if not arr:
        return out
    slots, dep = [], None
    for item in split_top(arr):
        item = item.strip()
        marker = LK_IMPORT_ITEM_RE.match(item)
        if marker:
            dep = marker.group(1)
        elif item.isdigit() and dep:
            slots.append((dep, int(item)))
    params = LK_PARAMS_RE.search(src)
    if not params:
        return out
    names = [n.strip() for n in params.group(1).split(",")]
    # names[0] is `$lk$` itself, so parameter i+1 carries slot i.
    for i, slot in enumerate(slots):
        if i + 1 < len(names) and names[i + 1]:
            out[names[i + 1]] = slot
    return out


def lk_export_name(dep_src, slot):
    """The local name a `$lk$` chunk exports at `slot`, from its closing
    `return $lk$.e(a,b,…)` table. Arrow getters (`(()=>x)`) hold a slot each, so
    the table is read positionally and only plain identifiers resolve."""
    table = _LK_EXPORTS.get(id(dep_src))
    if table is None:
        table = []
        end = dep_src.rfind(")}),0);")
        if end != -1:
            depth, start = 0, -1
            for i in range(end, -1, -1):
                if dep_src[i] == ")":
                    depth += 1
                elif dep_src[i] == "(":
                    depth -= 1
                    if depth == 0:
                        start = i
                        break
            if start != -1:
                table = [a.strip() for a in split_top(dep_src[start:end + 1])]
        _LK_EXPORTS[id(dep_src)] = table
    if 0 <= slot < len(table):
        name = table[slot]
        if re.fullmatch(r'[\w$]+', name):
            return name
    return None


def fn_body_named(src, name):
    """The body of `name=function(…){…}` or `function name(…){…}` in `src`."""
    for pattern in (r'(?<![\w$.])' + re.escape(name) + r'=\(?function\s*\([^)]*\)\{',
                    r'(?<![\w$.])function\s+' + re.escape(name) + r'\s*\([^)]*\)\{'):
        m = re.search(pattern, src)
        if m:
            return balanced(src, m.end() - 1) or ""
    return None


def resolve_fn_body(src, local):
    """The definition text of a function imported into `src` as `local`."""
    binding = lk_bindings(src).get(local)
    if binding:
        fname, slot = binding
        other = chunk_src(fname)
        if not other:
            return None
        name = lk_export_name(other, slot)
        if not name:
            return None
        body = fn_body_named(other, name)
        return None if body is None else (other, body)
    for names, fname in IMPORT_RE.findall(src):
        for pair in (names or "").split(","):
            bits = [b.strip() for b in pair.split(" as ")]
            if len(bits) == 2 and bits[1] == local:
                other = chunk_src(fname)
                if not other:
                    return None
                m = re.search(r'(?<![\w$.])' + re.escape(bits[0])
                              + r'=\(?function\s*\([^)]*\)\{', other)
                if not m:
                    return None
                body = balanced(other, m.end() - 1)
                return (other, body or "")
    return None


def platform_flags(src):
    """{local: bool} for `D=t()` where `t` tests the user agent. This machine is
    the mac desktop app, so a macOS test is true and a Linux/Windows test false."""
    flags = {}
    for m in re.finditer(r'(?<![\w$.])([\w$]+)=([\w$]+)\(\)[,;]', src):
        local, fn = m.groups()
        got = resolve_fn_body(src, fn)
        if not got:
            continue
        other, body = got
        if MAC_UA_RE.search(body):
            flags[local] = True
            continue
        inner = re.search(r'return ([\w$]+)\(window\.navigator\.userAgent\)', body)
        if inner and re.search(r'==="(?:linux|windows)"&&'
                               + re.escape(inner.group(1)) + r'\(', other):
            flags[local] = False
    return flags


def group_table(src):
    """`[[title,"id id id"],…]` -> the command ids, in display order."""
    best = []
    for _name, body in declarations(src, "["):
        ids = []
        for piece in split_top(body):
            piece = piece.strip()
            if not piece.startswith("["):
                continue
            pair = split_top(balanced(piece, 0))
            if len(pair) != 2:
                continue
            listed = as_string(pair[1])
            if listed and all(COMMAND_ID_RE.match(x) for x in listed.split(" ")):
                ids += listed.split(" ")
        if len(ids) > len(best):
            best = ids
    seen, out = set(), []
    for cid in best:
        if cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def key_table(src, env):
    """`A={id:[keys…]}` -> ({id: [key, …]}, [ids whose expression did not read])."""
    best, worst = {}, []
    for _name, body in declarations(src, "{"):
        table, failed = {}, []
        for piece in split_top(body):
            cid, value = entry_key(piece)
            if not cid or not COMMAND_ID_RE.match(cid) or not value:
                continue
            try:
                keys = evaluate(value, env)
            except Unevaluated:
                failed.append(cid)
                continue
            kept = [k for k in keys if KEY_SHAPE_RE.match(k)]
            if len(kept) != len(keys):
                failed.append(cid)
            if kept:
                table[cid] = kept
        if len(table) > len(best):
            best, worst = table, failed
    return best, worst


def modal_rows(src, reg=None, pane=()):
    """[{label, key}] for every row the ⌘/ modal renders. Keys resolve the way
    the modal's own `A[e] ?? N(e)` does: the table the modal states itself, then
    the pane table for a command that appears in it, then the registry."""
    reg = reg or {}
    pane_commands = {e["command"] for e in pane}
    env = platform_flags(src)
    env["_fns"] = {}
    for m in re.finditer(r'function ([\w$]+)\(\w\)\{return\[("[^\]]*")\]'
                         r'\.map\(\w=>`\$\{\w\}\+\$\{\w\}`\)\}', src):
        suffixes = [as_string(p) for p in split_top("[" + m.group(2) + "]")]
        env["_fns"][m.group(1)] = (
            lambda prefix, s=suffixes: [f"{prefix}+{x}" for x in s])
    ids = group_table(src)
    keys, unreadable = key_table(src, env)
    labels = command_labels(src)
    rows, from_pane, unbound, unlabelled = [], [], [], []
    for cid in ids:
        row_keys = keys.get(cid)
        if row_keys is None and cid in pane_commands:
            row_keys = pane_keys(cid, pane)
        if row_keys is None:
            row_keys = ["+".join(part.split("+")[:-1]
                                 + [ARROW_RE.sub("", part.split("+")[-1])])
                        for part in reg.get(cid, {}).get("keys", [])]
        if not row_keys:
            (from_pane if not pane else unbound).append(cid)
            continue
        label = labels.get(cid)
        if not label:
            unlabelled.append(cid)
        rows.append({"label": label or cid, "key": " / ".join(row_keys)})
    if not ids:
        return []
    if unreadable:
        DRIFT.add("modal")
        print(f"WARN: {len(unreadable)} ⌘/ key expression(s) did not evaluate "
              f"({', '.join(unreadable[:6])}) — a value shape changed; extract.py "
              "needs updating. NOT removed shortcuts.", file=sys.stderr)
    if from_pane:
        DRIFT.add("modal")
        print(f"NOTE: {len(from_pane)} ⌘/ row(s) take their key from the pane "
              f"table ({', '.join(from_pane[:6])}"
              f"{', …' if len(from_pane) > 6 else ''}); the pane section is empty "
              "this run, so they are left out and carried forward from the last "
              "snapshot. NOT removed shortcuts.", file=sys.stderr)
    if unbound:
        DRIFT.add("modal")
        print(f"NOTE: {len(unbound)} ⌘/ row(s) have no default binding in the "
              f"modal, the pane table or the registry ({', '.join(unbound[:6])}"
              f"{', …' if len(unbound) > 6 else ''}); they are left out. NOT "
              "removed shortcuts.", file=sys.stderr)
    if unlabelled:
        print(f"NOTE: {len(unlabelled)} ⌘/ row(s): label did not resolve "
              f"({', '.join(unlabelled[:6])}{', …' if len(unlabelled) > 6 else ''})"
              " — it is fetched at runtime by message id, sits in a chunk the "
              "cache does not hold, or is written in a shape this script does not "
              "read. The command id is shown instead. NOT removed shortcuts.",
              file=sys.stderr)
    return rows


# A key that came out as a bare name is an unresolved binding, not a shortcut —
# except for the handful of keys that really are spelled as a bare word.
BARE_IDENT_RE = re.compile(r'[A-Za-z_$][\w$]*')
LITERAL_KEYS = {"esc", "enter", "tab", "space", "delete", "backspace", "click",
                "up", "down", "left", "right", "home", "end", "pageup", "pagedown"}
LITERAL_KEYS |= {f"f{n}" for n in range(1, 13)}
# Characters no real key contains, so their presence means the row kept a scrap
# of JS: a helper call (`y("toggleExpandPane")??[]`), a registry id that nothing
# resolved (`@archive_code_session_chord`), a ternary. `.` and `]` are NOT here —
# ⌘. and ⌘⇧] are real keys.
UNRESOLVED_CHARS = '()"@{}?'


def key_resolved(key):
    """Whether a modal key came out as a key and not as leftover source."""
    if not key:
        return False
    if any(c in key for c in UNRESOLVED_CHARS):
        return False
    return not (BARE_IDENT_RE.fullmatch(key) and key.lower() not in LITERAL_KEYS)


# Which cached chunk each section was read from, for --sources and the staleness
# check. Filled by collect(); a section missing here was never found at all.
SOURCES = {}
# Sections whose cached chunk is a leftover from an older build; main() words its
# carry-forward WARN from this rather than blaming the parser.
SKEWED = set()


# Every page loads the `shared-*` / `vendor-*` chunks eagerly, so the newest
# cached copy of one is the running build's. A chunk that imports an OLDER copy
# by build hash was itself fetched under that older build: it still parses, and
# since chunk_src resolves by exact file name its lookups still resolve, but what
# it describes is the build that was running when its UI was last opened — not
# today's. This is a chunk the app has not re-fetched since it updated, NOT a
# bundle change and NOT shortcuts being removed.
def drift_hint(src):
    """What to do about a modal row that did not parse. When the cached chunk was
    fetched under an older build, opening ⌘/ is the fix, not editing this script —
    but the row is still carried forward either way, so the table stays whole."""
    stale, _total = build_skew(src)
    return ("the cached chunk is from an older build; open ⌘/ in Claude.app and "
            "run this again before changing extract.py"
            if stale else "extract.py needs updating")


def build_skew(src):
    """(stale, total) `shared-*`/`vendor-*` imports of `src` that are not the
    newest cached copy of their chunk. Testing only for "absent from the cache"
    misses the common case: both builds' copies are still cached side by side, so
    nothing is missing and the chunk is still a build behind."""
    base = [f for _names, f in IMPORT_RE.findall(src)
            if f.startswith(("shared-", "vendor-"))]
    index()
    stale = 0
    for fname in base:
        newest = _INDEX.get(_BY_FILE.get(fname) or logical_name(fname))
        if newest is None or newest[2] != fname:
            stale += 1
    return stale, len(base)


# A chunk is worth parsing for a section only if it holds that section's shape.
# `chunks()` yields every cached file, so these are plain substring gates; the
# scanners below are far too slow to run on all of them.
PANE_GATE = '{command:"'
REGISTRY_GATE = 'Object.fromEntries(Object.entries('
MODAL_GATE = 'shortcuts_modal'


# Several unrelated chunks hold an array of `[title,"a b c"]` pairs (sidebar
# custom groups, for one), so the group table is identified by what it lists:
# the ⌘/ modal is the only place that groups the palette and the modal itself.
MODAL_MARKERS = ("command_palette", "shortcuts_modal", "toggle_sidebar")


def modal_candidate(src):
    """The ⌘/ chunk: a group table that lists the modal's own anchor commands."""
    if MODAL_GATE not in src:
        return False
    ids = set(group_table(src))
    return all(marker in ids for marker in MODAL_MARKERS)


def collect():
    data = {"schema": SCHEMA, "version": app_version(),
            "pane": [], "registry": {}, "modal": []}
    modal_src = None
    SOURCES.clear()
    for fname, src in chunks():
        if not data["pane"] and PANE_GATE in src:
            data["pane"] = pane_table(src)
            if data["pane"]:
                SOURCES["pane"] = fname
        if not data["registry"] and REGISTRY_GATE in src:
            data["registry"] = registry(src)
            if data["registry"]:
                SOURCES["registry"] = fname
        if modal_src is None and modal_candidate(src):
            modal_src = src
            SOURCES["modal"] = fname
        if data["pane"] and data["registry"] and modal_src is not None:
            break
    # The modal is parsed after the loop: a row with no key of its own falls back
    # to the registry, which lives in a different chunk than the modal.
    SKEWED.discard("modal")
    if modal_src is not None:
        # 19.x took the English label off the registry entry; both sections now
        # read it from the ⌘/ label table and the command descriptor map.
        labels = command_labels(modal_src)
        for cid, entry in data["registry"].items():
            entry["label"] = labels.get(cid, cid)
        nameless = [cid for cid, e in data["registry"].items() if e["label"] == cid]
        if nameless:
            print(f"NOTE: {len(nameless)} registry row(s): label did not resolve "
                  f"({', '.join(nameless[:6])}"
                  f"{', …' if len(nameless) > 6 else ''}) — 19.x took the label off "
                  "the registry entry, and the chunk holding it is not cached. The "
                  "command id is shown instead. NOT removed shortcuts.",
                  file=sys.stderr)
        data["modal"] = modal_rows(modal_src, data["registry"], data["pane"])
        stale, total = build_skew(modal_src)
        if stale:
            SKEWED.add("modal")
            print(f"WARN: the cached ⌘/ modal chunk ({SOURCES['modal']}) is from an "
                  f"older build — {stale} of its {total} shared-chunk imports are "
                  "not the copy the current build serves, so this section "
                  "describes the build that was running when ⌘/ was last opened. "
                  "Open ⌘/ in Claude.app once and run this again. extract.py does "
                  "NOT need fixing for this, and no shortcut was removed.",
                  file=sys.stderr)
    # The ⌘/ modal and the pane keybinding table live in chunks the app fetches
    # only when that UI opens. Absent from the cache is NOT a bundle change and
    # NOT a parser fault, and the two arrive together: ⌘/ imports the pane table.
    for section in ("pane", "modal"):
        if not SOURCES.get(section):
            DRIFT.add(section)
            print(f"WARN: the {section} chunk is not in the cache at all, so this "
                  "section could not be read. Try opening ⌘/ in Claude.app and "
                  "running this again — the ⌘/ chunk statically imports the pane "
                  "table, so it is the one thing known to pull both in. Why the "
                  "chunk is absent is NOT established: cached chunks of the "
                  "current build do import it, so eviction is as likely as the UI "
                  "never having been opened. Either way this is an absent file, "
                  "NOT a bundle change and NOT shortcuts being removed; whether "
                  f"the {section} parser still matches is untested until a copy "
                  "is cached.", file=sys.stderr)
    return data


SECTIONS = ("pane", "registry", "modal")


def flatten(snap):
    """{section: {stable_id: (display_label, key_string)}} — the diff/render unit."""
    out = {s: {} for s in SECTIONS}

    for e in snap.get("pane", []):
        if e.get("tpl"):  # generated digit family: lookup-only, never rendered
            continue
        # Same command binds different keys per platform/context, so `when`/`mac`
        # are part of the identity — otherwise the variants overwrite each other.
        ident = e["command"]
        for extra in ("when", "mac", "gate"):
            if extra in e:
                ident += f"@{e[extra]}"
        # `when:"!isClaudeApp"` fires only in the web app and `mac:false` only off
        # macOS — without the tag they read as live desktop keys on this machine.
        tag = ""
        if e.get("when") == "!isClaudeApp":
            tag = "（仅网页版）"
        elif e.get("mac") is False:
            tag = "（仅非 mac）"
        # One command can bind several keys in the same context (⌫ and delete
        # for sketchDeleteSelection), and they share an identity — aggregate them
        # instead of letting the last one win, so a key change still reads as ✏️
        # rather than as an addition plus a removal.
        prev = out["pane"].get(ident)
        keys = prev[1].split(" / ") if prev else []
        key = unescape(e["key"])  # older snapshots stored the escaped form
        if key not in keys:
            keys.append(key)
        out["pane"][ident] = (e["command"] + tag, " / ".join(keys))

    for name, v in snap.get("registry", {}).items():
        # Older snapshots stored a bare key list; tolerate both shapes.
        keys, label = (v["keys"], v.get("label", name)) if isinstance(v, dict) else (v, name)
        out["registry"][name] = (label, " / ".join(keys))

    for e in snap.get("modal", []):
        out["modal"][f'{e["label"]}|{e["key"]}'] = (e["label"], e["key"])

    return out


def carry_forward(old, new, section):
    """Put back the rows the previous snapshot had and this run did not read.

    Called only for a section that reported drift. Without it an entry whose
    shape changed leaves the table as a removal, which is exactly the wrong
    story: the shortcut is still in the app, this script just stopped being able
    to see it. A shortcut that was genuinely dropped lingers one extra run as the
    price, and the WARN above says which section to trust less.
    """
    have = set(flatten(new)[section])
    kept = 0
    if section == "registry":
        for name, value in old.get("registry", {}).items():
            if name not in have:
                new["registry"][name] = value
                kept += 1
        return kept
    for entry in old.get(section, []):
        # Don't bring back a row that was already unreadable last time: an old
        # `b("newTerminal")` would sit in the table next to the real row the
        # moment this run learns to read it.
        #
        # A row is NOT skipped just because this run read the same label with a
        # different key: one label legitimately carries several keys (↩ and ⇧↩
        # for "New line in message"), so dropping those turned real alternates
        # into removals. The price is that a stale key the parser used to read
        # wrongly sits next to the corrected one until the snapshot is rebuilt
        # with --rebaseline.
        if section == "modal" and not key_resolved(entry.get("key", "")):
            continue
        probe = {s: {} if s == "registry" else [] for s in SECTIONS}
        probe[section] = [entry]
        ids = set(flatten(probe)[section])
        if ids and not ids & have:
            new[section].append(entry)
            have |= ids
            kept += 1
    return kept


def diff(old, new):
    """(lines, marks) — marks is {section: {id: 'added'|old_key}} for rendering."""
    lines, marks = [], {s: {} for s in SECTIONS}
    if old.get("version") != new["version"]:
        lines.append(f"CCD version: {old.get('version')} -> {new['version']}")

    fo, fn = flatten(old), flatten(new)
    for s in SECTIONS:
        o, n = fo[s], fn[s]
        for k in sorted(n.keys() - o.keys()):
            marks[s][k] = "added"
            lines.append(f"+ [{s}] {n[k][0]}: {n[k][1]}")
        for k in sorted(o.keys() - n.keys()):
            # A row whose old "key" was a scrap of JS was never a shortcut, so
            # it leaving is this script getting better, not Anthropic removing
            # anything. Announcing it reads as a removal and it is not one.
            if not key_resolved(o[k][1]):
                continue
            lines.append(f"- [{s}] {o[k][0]}: {o[k][1]} (removed)")
        for k in sorted(o.keys() & n.keys()):
            if o[k][1] != n[k][1]:
                marks[s][k] = o[k][1]
                lines.append(f"~ [{s}] {n[k][0]}: {o[k][1]} -> {n[k][1]}")
    return lines, marks


PRETTY = {"cmd": "⌘", "ctrl": "⌃", "shift": "⇧", "alt": "⌥",
          "arrowleft": "←", "arrowright": "→", "arrowup": "↑", "arrowdown": "↓",
          "left": "←", "right": "→", "up": "↑", "down": "↓",
          "enter": "↩", "backspace": "⌫", "tab": "⇥"}
# Anything outside this alphabet is a raw JS expression (`t?"cmd+n":"cmd+shift+o"`)
# or a variable reference — pass it through untouched rather than mangling it.
PLAIN_KEY = re.compile(r"[\w+`\\/.,;'…\[\]-]+")
TITLES = {
    "pane": "面板 / 输入框键位表（硬编码，部分不出现在 ⌘/ 弹窗里）",
    "registry": "全局命令注册表",
    "modal": "⌘/ 内置弹窗实际渲染的行",
}

def pretty(key):
    def one(k):
        if not k or k.startswith("@") or not PLAIN_KEY.fullmatch(k):
            return k
        return "".join(PRETTY.get(p, p.upper() if len(p) == 1 else p)
                       for p in k.split("+"))

    out = " / ".join(one(k) for k in key.split(" / "))
    # ⌃` would terminate a single-backtick span, so widen the fence when needed.
    return f"`` {out} ``" if "`" in out else f"`{out}`"


def render(new, marks, removed_lines):
    """Full table every run; changed rows carry a marker."""
    md = [f"# CCD 快捷键全量表 — 版本 {new['version']}", ""]
    total_marked = sum(len(m) for m in marks.values())
    md.append(f"标记说明：**🆕 新增** · **✏️ 改键（括号内为旧键）** · 本次共 {total_marked} 处变动")
    md.append("")

    for s in SECTIONS:
        rows = flatten(new)[s]
        md += [f"## {TITLES[s]}", "", "| 快捷键 | 命令 / 说明 | |", "|---|---|---|"]
        for ident, (label, key) in sorted(rows.items(), key=lambda kv: kv[1][0].lower()):
            mark = marks[s].get(ident)
            note = "🆕" if mark == "added" else (f"✏️ 旧: `{mark}`" if mark else "")
            md.append(f"| {pretty(key)} | {label} | {note} |")
        md.append("")

    if removed_lines:
        md += ["## 本次移除", ""] + [f"- {l.lstrip('- ')}" for l in removed_lines] + [""]
    return "\n".join(md)


def report_sources(stream=sys.stderr):
    """One line per section naming the chunk it was read from. The date is when
    that copy was written to the cache, which is not the same as how current it
    is — a chunk unchanged across deploys is never rewritten. It is here to show
    which file a surprising row came out of, not to date the build."""
    for section in SECTIONS:
        fname = SOURCES.get(section)
        if not fname:
            print(f"source: {section:<8} NOT FOUND in the cached bundle", file=stream)
            continue
        mtime = chunk_mtime(fname)
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else "?"
        print(f"source: {section:<8} {fname}  cached {when}", file=stream)


def grep(pattern, context=240, limit=20):
    """Print matches of `pattern` across the cached bundle, with the chunk they
    came from. The weekly write-up has to look up what a command actually does,
    and the bundle is now zstd blobs in a cache directory, so hand-rolled greps
    find nothing — this is the way in."""
    rx = re.compile(pattern)
    found = 0
    for fname, src in chunks():
        for m in rx.finditer(src):
            lo, hi = max(0, m.start() - context), m.end() + context
            print(f"--- {fname} @{m.start()}\n{src[lo:hi]}\n")
            found += 1
            if found >= limit:
                print(f"[stopped at {limit} matches]")
                return 0
    if not found:
        print(f"no match for {pattern!r} in {len(index())} cached chunks")
    return 0


def main():
    if "--grep" in sys.argv:
        at = sys.argv.index("--grep")
        if at + 1 >= len(sys.argv):
            print("usage: extract.py --grep PATTERN", file=sys.stderr)
            return 2
        return grep(sys.argv[at + 1])

    rebaseline = "--rebaseline" in sys.argv
    if "--sources" in sys.argv:
        collect()
        report_sources(sys.stdout)
        return 0

    if not CACHE.is_dir():
        print(f"ERROR: {CACHE} not found — the app's HTTP cache is where the UI "
              "bundle lives now; has Claude.app ever run on this Mac?",
              file=sys.stderr)
        return 2
    if not index():
        print(f"ERROR: no claude-ai asset chunk cached in the last {WINDOW_DAYS:g} "
              f"days under {CACHE}. Use Claude for a minute and run this again, or "
              "widen CCD_SHORTCUTS_CACHE_DAYS. This is NOT shortcuts being removed.",
              file=sys.stderr)
        return 2

    new = collect()
    report_sources()
    # A handful of rows means the regex latched onto the wrong chunk, which reads
    # as "everything was removed" — treat it as missing so the WARN path kicks in.
    MIN_ROWS = {"pane": 5, "registry": 10, "modal": 10}
    missing = [k for k, n in MIN_ROWS.items() if len(new[k]) < n]
    if len(missing) == 3:
        print("ERROR: extracted nothing — bundle layout changed, extract.py needs "
              "updating. Do NOT report shortcuts as removed.", file=sys.stderr)
        return 3

    if rebaseline and (SKEWED or missing):
        print("ERROR: --rebaseline refused — "
              + (f"the {', '.join(sorted(SKEWED))} chunk is from an older build"
                 if SKEWED else f"section(s) {', '.join(missing)} did not parse")
              + ", so this run cannot see every row and rebaselining would drop "
                "the ones it missed. Open ⌘/ in Claude.app, re-run without the "
                "flag, and only rebaseline from a clean run.", file=sys.stderr)
        return 2

    if rebaseline:
        # The snapshot keeps rows this script once misread, because carry_forward
        # cannot tell a stale value from a key it merely failed to read this
        # time. After a parser fix, this rebuilds it from one run and drops them.
        SNAPSHOT.write_text(json.dumps(new, indent=2, ensure_ascii=False))
        print(render(new, {s: {} for s in SECTIONS}, []))
        print("\n<!-- REBASELINED: snapshot replaced by this run alone — nothing "
              "carried forward, no change marks. Say so in the report: this run "
              "cannot tell what changed. -->")
        return 0

    if SNAPSHOT.exists():
        old = json.loads(SNAPSHOT.read_text())
        rebuilt = old.get("schema") != SCHEMA
        # A section that vanished means the regex broke, not that Anthropic deleted
        # every shortcut. Carry the old data forward and say so.
        for k in missing:
            if old.get(k):
                new[k] = old[k]
                DRIFT.discard(k)
                # Never blame the parser for a chunk the cache does not hold: the
                # task file reads that WARN as "fix extract.py", and the fix for
                # a lazy chunk is to open its UI once.
                print(f"WARN: section '{k}' is empty this run; kept previous data. "
                      + ("the chunk it lives in is not cached at all, so the "
                         "parser was never exercised — try opening ⌘/ in "
                         "Claude.app and running this again before changing "
                         "extract.py"
                         if not SOURCES.get(k) else
                         "its chunk was found but parsed to nothing — extract.py "
                         "likely needs updating")
                      + ". Those rows are NOT removed shortcuts.", file=sys.stderr)
        # The ⌘/ modal reads the pane table for a third of its rows. When the pane
        # section came from the previous snapshot, those rows can still be filled
        # from it — the pane shape has not changed, only its chunk is absent — and
        # dropping them instead would lose a third of the modal for this run.
        if "pane" in missing and new["pane"] and SOURCES.get("modal"):
            refilled = modal_rows(chunk_src(SOURCES["modal"]),
                                 new["registry"], new["pane"])
            if len(refilled) > len(new["modal"]):
                print(f"NOTE: refilled {len(refilled) - len(new['modal'])} ⌘/ "
                      "row(s) from the carried-forward pane table. Their keys are "
                      "as of the previous snapshot, not this run.",
                      file=sys.stderr)
                new["modal"] = refilled
        if rebuilt:
            # Row-level carry-forward and the diff both assume the two snapshots
            # mean the same thing by a row. Across a schema bump they do not, so
            # mixing them is what puts `⌥Q Find next` beside `⌘G Find next`.
            changes, marks = [], {s: {} for s in SECTIONS}
            print(f"WARN: the previous snapshot is schema "
                  f"{old.get('schema', 1)}, this run is schema {SCHEMA} — the "
                  "sections no longer mean the same thing row for row, so nothing "
                  "was carried forward at row level and NO change marks are "
                  "emitted. This run rebuilds the baseline: it cannot say what "
                  "changed since last time, and the report must say so. A section "
                  "that was empty this run still keeps its previous rows (above).",
                  file=sys.stderr)
        else:
            # A partially parsed section would otherwise report every row it failed
            # to read as a removed shortcut.
            for k in sorted(DRIFT):
                kept = carry_forward(old, new, k)
                if kept:
                    print(f"WARN: carried {kept} previously known '{k}' row(s) "
                          "forward because this run could not parse them. They are "
                          "NOT new and NOT removed; "
                          + ("the cached chunk is from an older build — open ⌘/ in "
                             "Claude.app and run this again." if k in SKEWED
                             else "extract.py needs updating."), file=sys.stderr)
            changes, marks = diff(old, new)
    else:
        changes, marks = [], {s: {} for s in SECTIONS}

    SNAPSHOT.write_text(json.dumps(new, indent=2, ensure_ascii=False))
    print(render(new, marks, [l for l in changes if l.startswith("- ")]))
    if changes:
        print("\n<!-- CHANGELOG\n" + "\n".join(changes) + "\n-->")
    return 0


def demo():
    """Self-check: diff stays quiet on identity and catches each kind of change."""
    base = {"version": "1.0", "pane": [{"command": "a", "key": "ctrl+o"}],
            "registry": {"r": {"keys": ["cmd+/"], "label": "R"}},
            "modal": [{"label": "L", "key": "esc"}]}
    assert diff(base, base)[0] == [], "identical snapshots must produce no diff"

    def mutate(fn):
        c = json.loads(json.dumps(base))
        fn(c)
        return diff(base, c)

    lines, marks = mutate(lambda c: c["pane"][0].__setitem__("key", "ctrl+p"))
    assert "~ [pane] a: ctrl+o -> ctrl+p" in lines, lines
    assert marks["pane"]["a"] == "ctrl+o", marks

    lines, marks = mutate(lambda c: c["registry"].__setitem__(
        "new", {"keys": ["cmd+j"], "label": "N"}))
    assert any(l.startswith("+ [registry] N") for l in lines), lines
    assert marks["registry"]["new"] == "added"

    lines, _ = mutate(lambda c: c.__setitem__("modal", []))
    assert any(l.startswith("- [modal] L") for l in lines), lines

    lines, _ = mutate(lambda c: c.__setitem__("version", "1.1"))
    assert lines == ["CCD version: 1.0 -> 1.1"], lines

    # A pre-label snapshot must still diff cleanly against the new shape.
    legacy = json.loads(json.dumps(base))
    legacy["registry"] = {"r": ["cmd+/"]}
    assert not [l for l in diff(legacy, base)[0] if "[registry]" in l], "legacy shape broke"

    live = collect()
    # The registry lives in an eagerly loaded `shared-*` chunk, so it is always
    # cached and an empty one is always a parser fault. The pane table and the
    # ⌘/ modal are lazy chunks: absent from the cache is a "press ⌘/" problem,
    # which collect() already reported, and asserting on it here would read as
    # a parser fault and hide the real one.
    assert live["registry"], "live registry extraction empty"
    for section in ("pane", "modal"):
        if SOURCES.get(section):
            assert live[section], f"live {section} extraction empty"
        else:
            print(f"skipped — the {section} chunk is not in the cache; open ⌘/ in "
                  "Claude.app and run --demo again to check it.", file=sys.stderr)
    named = sum(1 for cid, v in live["registry"].items() if v["label"] != cid)
    assert named > 15, f"registry labels failed to resolve ({named} named)"
    # Bindings behind a hoisted array (`bindings:lB`) or the default-shortcut table
    # (`bindings:dh("command_palette")`) must resolve, not vanish.
    assert any(k.startswith("copy_") for k in live["registry"]), \
        "hoisted binding arrays no longer resolve"
    assert live["registry"].get("command_palette", {}).get("keys") == ["cmd+k"], \
        "default-table bindings no longer resolve"
    # A modal key left as a bare identifier means a local was never followed —
    # single-word key literals (enter, esc, …) are not identifiers in that sense.
    # Same alphabet collect() filters on, so the self-check and the run agree on
    # what counts as a key spelled as a bare word (f6, esc, enter).
    LITERAL = set(PRETTY) | LITERAL_KEYS | {"escape", "esc esc"}
    stray = [r for r in live["modal"]
             if re.fullmatch(r"[A-Za-z_$]\w*", r["key"]) and r["key"] not in LITERAL]
    assert not stray, f"unresolved modal locals: {stray}"
    probe = {s: {} for s in SECTIONS}
    probe["modal"][next(iter(flatten(live)["modal"]))] = "added"
    assert "🆕" in render(live, probe, []), "render dropped the change marker"
    print("ok — diff + render + live extraction pass;",
          {k: len(v) for k, v in live.items() if k in SECTIONS})


if __name__ == "__main__":
    sys.exit(demo() if "--demo" in sys.argv else main())
