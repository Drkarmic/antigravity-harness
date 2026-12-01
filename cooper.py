#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""cooper.py - pure-python Gemini collaborator.

One command hands a task to Gemini, gets the answer, and writes every fenced
code block to disk.  Only the cookie jar comes from the open Chrome page
(CDP :9222); asking, file upload, streaming and parsing are pure python.

  python cooper.py ask "问题" [--attach FILE] [--conv c_xxx] [--download DIR] [--json]
  python cooper.py batch questions.txt [--download DIR] [--out result.jsonl]
  python cooper.py doctor

Retry policy: one retry, with a fresh cookie jar + SAPISIDHASH, on timeout,
HTTP 400/401/403, an empty answer, or a network error.
"""
import argparse
import base64
import hashlib
import http.client
import json
import mimetypes
import os
import re
import ssl
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zlib

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import pb  # noqa: E402
import session  # noqa: E402
from session import (BASE, UA, Session, b64d, b64u, extract, frames,  # noqa: E402
                     get_cookies, retarget, _set_path)

TEMPLATE = os.path.join(HERE, 'aid0_template.json')
DEFAULT_TIMEOUT = 60
BATCH_TIMEOUT = 60
DEFAULT_STEM = 'gemini'

FENCE = re.compile(r'```([^\n`]*)\n(.*?)```', re.S)
FILE_HINT = re.compile(
    r'^\s*(?:#|//|<!--|/\*)\s*(?:file|filename|path)\s*[:=]\s*([^\s<>*]+)', re.I)
EXT = {
    'python': '.py', 'py': '.py', 'javascript': '.js', 'js': '.js',
    'typescript': '.ts', 'ts': '.ts', 'html': '.html', 'css': '.css',
    'json': '.json', 'csv': '.csv', 'sql': '.sql', 'bash': '.sh', 'sh': '.sh',
    'shell': '.sh', 'powershell': '.ps1', 'ps1': '.ps1', 'java': '.java',
    'kotlin': '.kt', 'c': '.c', 'cpp': '.cpp', 'c++': '.cpp', 'csharp': '.cs',
    'go': '.go', 'rust': '.rs', 'ruby': '.rb', 'php': '.php', 'swift': '.swift',
    'yaml': '.yml', 'yml': '.yml', 'xml': '.xml', 'markdown': '.md', 'md': '.md',
    'text': '.txt', 'txt': '.txt', 'plaintext': '.txt', 'diff': '.diff',
}


class AskError(RuntimeError):
    def __init__(self, msg, status=None, body=''):
        super().__init__(msg)
        self.status = status
        self.body = (body or '')[:600]


# --------------------------------------------------------------------------
# request building
# --------------------------------------------------------------------------

def load_template():
    with open(TEMPLATE, encoding='utf-8') as f:
        return json.load(f)


def _apply_attach(m0, ref):
    f1 = pb.dig(m0, 1, 8, 5, 1, 1)
    if f1 is None:
        raise AskError('template has no 1.8.5.1.1.1 slot for an attachment')
    r = pb.Msg()
    r.set(1, ref['path'].encode())
    r.set(2, 3)
    r.set(4, ref['mime'].encode())
    r.set(5, str(uuid.uuid4()).encode())
    f4 = pb.Msg()
    f4.set(1, r)
    f4.set(2, ref['name'].encode())
    f4.set(9, pb.Msg([(1, 0, 0)]))
    f1.remove(4)
    f1.set(4, f4)
    _set_path(m0, (1, 8, 5, 1, 1), f1)


def _apply_conv(m0, conv):
    host = pb.dig(m0, 1, 8, 5, 1)
    if host is None:
        raise AskError('template has no 1.8.5.1 slot for a conversation id')
    old = host.get(72)
    sub = pb.as_msg(old) if isinstance(old, (bytes, bytearray)) else None
    if sub is None:
        sub = pb.Msg()
    sub.set(1, conv.encode())
    sub.set(8, b'')
    host.set(72, sub)
    _set_path(m0, (1, 8, 5, 1), host)


def build_body(question, attach=None, conv=None, b64fn=b64u):
    """Return (form_body, meta).  Reuses the cached AID=0 body, changing only
    the prompt text, the optional file slot and the conversation id."""
    d = load_template()
    q_body, changed = retarget(d['postData'], d['ph'], question)
    form = urllib.parse.parse_qs(q_body, keep_blank_values=True)
    n = int(form['count'][0])
    parts = [b64d(form['req%d___data__' % i][0]) for i in range(n)]
    m0 = pb.parse(parts[0])
    if attach:
        _apply_attach(m0, attach)
    if conv:
        _apply_conv(m0, conv)
    parts[0] = m0.encode()
    body = [('count', str(n)), ('ofs', form.get('ofs', ['0'])[0])]
    for i, p in enumerate(parts):
        body.append(('req%d___data__' % i, b64fn(p)))
    return urllib.parse.urlencode(body), {
        'changed': changed, 'attach': bool(attach), 'conv': conv}


def _wiz_server_token(wait=15):
    """Read WIZ_global_data.PI9WOb from a fresh Gemini tab (read-only CDP).

    Verified 2026-11-28: PI9WOb is the 1160-char CAMS... string the page puts
    in X-Server-Token.  A new tab is used so the value is freshly minted by the
    page load rather than inherited from an old in-memory copy.  Only paid on
    the retry path, so the normal pure-python ask has no CDP dependency.
    """
    import cdp
    tab = _new_tab('https://gemini.google.com/app')
    try:
        c = cdp.Client(tab['webSocketDebuggerUrl'])
        try:
            c.call('Runtime.enable', timeout=10)
            end = time.time() + wait
            js = '''(()=>{const w=window.WIZ_global_data||{};
              if (typeof w.PI9WOb==='string' && w.PI9WOb.startsWith('CAMS'))
                return w.PI9WOb;
              const a=Object.values(w).filter(v=>typeof v==='string'
                && v.startsWith('CAMS')); a.sort((x,y)=>y.length-x.length);
              return a[0]||null;})()'''
            while time.time() < end:
                tok = c.ev(js, timeout=10)
                if tok:
                    return tok
                time.sleep(0.5)
        finally:
            c.close()
    finally:
        _close_tab(tab.get('id'))
    return None


def _sha16(s):
    return hashlib.sha256((s or '').encode()).hexdigest()[:16]


def refresh_template_auth(jar, wait=15):
    """Fetch a fresh X-Server-Token (WIZ_global_data.PI9WOb) over read-only
    CDP, rebuild Authorization from the current cookie jar, and persist both
    into aid0_template.json.  Returns a small report dict.

    Persisting matters: a retry inside one process would work in-memory, but
    the next `cooper.py ask` would load the stale template again.  Writing the
    refreshed headers back is what makes recovery survive across runs.
    """
    d = load_template()
    headers = dict(d.get('page_headers') or {})
    old_tok = headers.get('X-Server-Token') or ''
    old_auth = headers.get('Authorization') or ''
    try:
        tok = _wiz_server_token(wait=wait)
    except Exception as e:
        print('AUTH token read failed: %r' % (e,), file=sys.stderr)
        tok = None
    auth = session.auth_headers(jar)['Authorization']
    if tok:
        headers['X-Server-Token'] = tok
    headers['Authorization'] = auth
    d['page_headers'] = headers
    try:
        tmp = TEMPLATE + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(tmp, TEMPLATE)
    except Exception as e:
        print('AUTH template write failed: %r' % (e,), file=sys.stderr)
    return {
        'token_ok': bool(tok),
        'token_len': len(tok or ''),
        'token_sha': _sha16(tok),
        'token_changed': bool(tok) and tok != old_tok,
        'auth_changed': auth != old_auth,
        'headers': headers,
    }


def auth_for(d, jar, req_uuid, refresh=False):
    """Use the cached AID=0 page headers verbatim.

    Verified 2026-11-28: replacing x-goog-ext-525005358-bin with a fresh
    request UUID still returns an answer, but the conversation is NOT
    persisted (its c_ id 404s / redirects to /app).  The cached UUID is part
    of the conversation's client identity, so keep it.  On a retry we refresh
    the timestamped SAPISIDHASH and X-Server-Token (WIZ_global_data.PI9WOb)
    and write them back to the template.
    """
    h = dict(d.get('page_headers') or {})
    if refresh:
        rep = refresh_template_auth(jar)
        h = dict(rep['headers'])
        print('AUTH refresh: token_ok=%s len=%d sha=%s changed=%s auth_changed=%s'
              % (rep['token_ok'], rep['token_len'], rep['token_sha'],
                 rep['token_changed'], rep['auth_changed']), file=sys.stderr)
        auth_for.last = {k: v for k, v in rep.items() if k != 'headers'}
    return h


auth_for.last = None


# --------------------------------------------------------------------------
# upload (anonymous, no browser cookies needed)
# --------------------------------------------------------------------------

def _guess_mime(name):
    ext = os.path.splitext(name)[1].lower()
    fixed = {'.py': 'text/x-python', '.txt': 'text/plain', '.md': 'text/markdown',
             '.csv': 'text/csv', '.json': 'application/json', '.html': 'text/html',
             '.css': 'text/css', '.js': 'text/javascript', '.ts': 'text/typescript',
             '.xml': 'text/xml', '.yaml': 'text/yaml', '.yml': 'text/yaml'}
    if ext in fixed:
        return fixed[ext]
    mt = mimetypes.guess_type(name)[0]
    return mt or 'application/octet-stream'


def upload_file(path, retries=1):
    raw = open(path, 'rb').read()
    name = os.path.basename(path)
    mime = _guess_mime(name)
    h = {
        'X-Goog-Upload-Protocol': 'resumable',
        'X-Goog-Upload-Command': 'start',
        'X-Goog-Upload-Header-Content-Length': str(len(raw)),
        'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8',
        'X-Tenant-Id': 'bard-storage',
        'Push-ID': 'feeds/mcudyrk2a4khkz',
        'X-Client-Pctx': 'CgcSBWjK7pYx',
        'Origin': 'https://gemini.google.com',
        'Referer': 'https://gemini.google.com/',
        'User-Agent': UA,
    }
    last = None
    for attempt in range(retries + 1):
        try:
            r1 = session.requests.post(
                'https://push.clients6.google.com/upload/',
                data=('File name: ' + name).encode(), headers=h, timeout=30)
            up = r1.headers.get('x-goog-upload-url')
            if r1.status_code != 200 or not up:
                raise AskError('upload start failed: HTTP %d' % r1.status_code,
                               r1.status_code, r1.text)
            h2 = dict(h)
            h2['x-goog-upload-command'] = 'upload, finalize'
            h2['x-goog-upload-offset'] = '0'
            h2['content-type'] = 'application/x-www-form-urlencoded;charset=utf-8'
            r2 = session.requests.post(up, data=raw, headers=h2, timeout=30)
            ref = r2.text.strip()
            if r2.status_code != 200 or not ref.startswith('/contrib_service/'):
                raise AskError('upload finalize failed: HTTP %d' % r2.status_code,
                               r2.status_code, r2.text)
            return {'path': ref, 'name': name, 'mime': mime, 'bytes': len(raw),
                    'sha256': hashlib.sha256(raw).hexdigest()[:16],
                    'attempts': attempt + 1}
        except Exception as e:
            last = e
            if attempt >= retries:
                raise
            time.sleep(1.5)
    raise last


# --------------------------------------------------------------------------
# ask + retry
# --------------------------------------------------------------------------

def _ask_once(question, attach=None, conv=None, timeout=DEFAULT_TIMEOUT,
              bad_b64=False, raw_sink=None, refresh_headers=False,
              bad_token=False):
    d = load_template()
    b64fn = b64u
    if bad_b64:  # test hook: reproduce the old urlsafe-base64 400
        b64fn = lambda p: base64.urlsafe_b64encode(p).decode().rstrip('=')
    body, meta = build_body(question, attach=attach, conv=conv, b64fn=b64fn)
    jar = get_cookies()
    if not jar.get('SAPISID'):
        raise AskError('cookie jar has no SAPISID (is Chrome logged in to Gemini?)')
    sess = Session(jar=jar)
    auth_for.last = None
    sess.h = auth_for(d, jar, sess.req_uuid, refresh=refresh_headers)
    if bad_token:  # test hook: force the server's auth/token path
        sess.h['X-Server-Token'] = 'BAD-TOKEN'
    sess.gs, sess.sid = sess.init()
    if not (sess.gs and sess.sid):
        raise AskError('processSession init failed: %r' % (sess.log[-1:],))
    t0 = time.time()
    buf = {'txt': b'', 'first': None, 'err': None, 'status': None}

    def reader():
        u = BASE + '?' + urllib.parse.urlencode({
            'gsessionid': sess.gs, 'VER': '8', 'RID': 'rpc', 'SID': sess.sid,
            'AID': '0', 'CI': '0', 'TYPE': 'xmlhttp', 'zx': 'ff', 't': '1'},
            safe='')
        # Raw http.client + explicit gzip, exactly like session.py's proven
        # reader.  requests' iter_content goes through urllib3's content
        # decoder (requests advertises "gzip, deflate, zstd" on py3.14);
        # this stream is long-lived, so keep the decode path out of the loop.
        try:
            conn = http.client.HTTPSConnection(
                'geminiweb-pa.clients6.google.com', 443, timeout=timeout + 10,
                context=ssl.create_default_context())
            conn.request('GET', urllib.parse.urlparse(u).path + '?' +
                         urllib.parse.urlparse(u).query,
                         headers={'Cookie': sess.cookie, 'User-Agent': UA,
                                  'Origin': 'https://gemini.google.com',
                                  'Referer': 'https://gemini.google.com/',
                                  'Accept': '*/*',
                                  'Accept-Encoding': 'gzip, deflate'})
            resp = conn.getresponse()
            buf['status'] = resp.status
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
            end = time.time() + timeout + 5
            while time.time() < end:
                try:
                    b = resp.read1(65536)
                except Exception as e:
                    buf['err'] = repr(e)[:200]
                    break
                if not b:
                    break
                if buf['first'] is None:
                    buf['first'] = time.time()
                buf['txt'] += dec.decompress(b)
        except Exception as e:
            buf['err'] = repr(e)[:200]

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    time.sleep(0.3)
    u0 = sess._url(with_headers=False, gsessionid=sess.gs,
                   RID=sess._next_rid(), AID='0', SID=sess.sid)
    r0 = session.requests.post(u0, data=body, headers=sess._headers(), timeout=30)
    blob = r0.text or ''
    err_words = ('"code":400', 'INVALID_ARGUMENT', 'UNAUTHENTICATED',
                 'PERMISSION_DENIED', '"code":401', '"code":403')
    if r0.status_code != 200 or any(w in blob for w in err_words):
        e = AskError('AID=0 rejected: HTTP %d %s' % (r0.status_code, blob[:300]),
                     r0.status_code, blob)
        e.frames, e.bytes = 0, len(blob)
        raise e
    end = time.time() + timeout
    quiet, last_len = None, 0
    answer = None
    while time.time() < end:
        txt = buf['txt']
        if txt:
            for bad in (b'INVALID_ARGUMENT', b'UNAUTHENTICATED',
                        b'PERMISSION_DENIED', b'"code":400', b'"code":401',
                        b'"code":403'):
                if bad in txt:
                    e = AskError('stream rejected: %s' % txt[-500:].decode(
                        'utf-8', 'replace'), buf['status'], txt[-800:])
                    e.frames, e.bytes = len(frames(txt)), len(txt)
                    raise e
            ex = extract(txt)
            if ex.get('answer'):
                answer = ex
                if len(txt) != last_len:
                    last_len, quiet = len(txt), time.time()
                elif quiet and time.time() - quiet > 1.5:
                    break
            elif len(txt) != last_len:
                last_len, quiet = len(txt), None
        if buf['err'] and not answer:
            break          # stream is dead: don't burn the rest of the timeout
        time.sleep(0.2)
    if not answer or not answer.get('answer'):
        fr = frames(buf['txt'])
        sizes = [len(x) for x in fr][-6:]
        snippet = (buf['txt'][-400:] if buf['txt'] else '')
        if buf['err']:
            e = AskError('stream error after %d frames (sizes=%s): %s'
                         % (len(fr), sizes, buf['err']), buf['status'], snippet)
            e.frames, e.bytes = len(fr), len(buf['txt'])
            raise e
        e = AskError('no answer within %ss (frames=%d, sizes=%s, bytes=%d, status=%s)'
                     % (timeout, len(fr), sizes, len(buf['txt']), buf['status']),
                     buf['status'], snippet)
        e.frames, e.bytes = len(fr), len(buf['txt'])
        raise e
    # Do not kill the reader thread yet: the conversation is persisted only
    # after the WebChannel stream ends.  Returning early loses the c_xxx id.
    th.join(8.0)
    if raw_sink:
        os.makedirs(os.path.dirname(os.path.abspath(raw_sink)), exist_ok=True)
        with open(raw_sink, 'wb') as f:
            f.write(buf['txt'])
    return {
        'conv': answer.get('conv') or conv,
        'answer': answer.get('answer'),
        'rid': answer.get('rid'),
        'model': answer.get('model'),
        'frames': len(frames(buf['txt'])),
        'bytes': len(buf['txt']),
        'first_frame': round(buf['first'] - t0, 2) if buf['first'] else None,
        'elapsed': round(time.time() - t0, 1),
        'stream_err': buf['err'],
        'auth_refresh': auth_for.last,
        'steps': [('attach', meta['attach']), ('conv72', bool(conv)),
                  ('aid0_post', r0.status_code, blob[:60])],
    }


def _new_tab(url):
    r = requests.put('http://127.0.0.1:9222/json/new?' +
                     urllib.parse.quote(url, safe=''), timeout=15)
    if r.status_code != 200:
        raise AskError('cannot open a CDP tab: HTTP %d' % r.status_code)
    t = r.json()
    if not t.get('webSocketDebuggerUrl'):
        raise AskError('CDP tab has no websocket url')
    return t


def _close_tab(tid):
    if not tid:
        return
    try:
        requests.get('http://127.0.0.1:9222/json/close/' + tid, timeout=5)
    except Exception:
        pass


def _page_ask(question, conv, timeout, task_mode=False):
    """Continue a conversation the only way the server accepts it: open the
    conversation page in a fresh tab, type there, and replay the captured
    AID=0 body through python's own stream.  Pure field-72 injection is not
    enough (verified: server returns the right c_ id but no answer).

    `conv=None` opens a brand-new chat in the page.  This matters because a
    pure-path conversation is NOT persisted (its c_ id 404s), so a later
    `--conv` has nothing to continue; a page-created chat is persisted.

    ``task_mode=True`` also clicks the composer's 任务 segment first, so the
    page itself produces the Task-mode AID=0 body (field 50=40, field 84=1)
    and the captured init headers.  This is the only path measured to work:
    hand-editing those fields on the chat template is rejected with 403
    NOT_AVAILABLE_FOR_ACCOUNT on the stream.
    """
    import cdp
    if conv:
        url = 'https://gemini.google.com/app/' + (
            conv[2:] if conv.startswith('c_') else conv)
    else:
        url = 'https://gemini.google.com/app'
    tab = _new_tab(url)
    orig = cdp.page
    cdp.page = lambda s: tab
    t0 = time.time()
    try:
        r = session.ask(question, conv=conv, timeout=timeout, task_mode=task_mode)
        r['mode'] = ('page+task' if task_mode else
                     ('page+conv' if conv else 'page+new'))
        r['task_mode'] = bool(task_mode)
        r['attempts'] = 1
        r['retry_errors'] = []
        r['wall_elapsed'] = round(time.time() - t0, 1)
        time.sleep(5)  # let python's stream finish so the new turn is persisted
        return r
    finally:
        cdp.page = orig
        _close_tab(tab.get('id'))


def ask_page_new(question, timeout=DEFAULT_TIMEOUT, task_mode=True):
    """Open a new chat in a real tab and ask there, so the conversation is
    persisted and later `--conv` calls can actually continue it."""
    return _page_ask(question, None, timeout, task_mode=task_mode)


def ask(question, attach_path=None, conv=None, timeout=DEFAULT_TIMEOUT,
        bad_b64_first=False, raw_sink=None, task_mode=True):
    """Ask with exactly one retry on failure.  Returns the result dict with
    `attempts` and `retry_errors` added.

    Task mode is the default (``task_mode=True``) because harness prompts are
    work items, not a chat.  Pass ``task_mode=False`` (CLI: ``--chat``) to use
    the legacy pure Chat path.
    """
    if attach_path and conv:
        raise AskError('--attach with --conv is not supported: the page-assisted '
                       'conversation path captures the page request, and this '
                       'build does not inject an upload into it')
    if attach_path and task_mode:
        raise AskError('--attach with --task is not supported: the page Task '
                       'path does not inject an upload into the captured request')
    attach = upload_file(attach_path) if attach_path else None
    errors = []
    t0 = time.time()
    for attempt in (1, 2):
        try:
            if task_mode:
                r = _page_ask(question, conv, timeout, task_mode=True)
                r['attempts'] = attempt
            elif conv:
                r = _page_ask(question, conv, timeout)
            else:
                r = _ask_once(question, attach=attach, conv=None, timeout=timeout,
                              bad_b64=(bad_b64_first and attempt == 1),
                              refresh_headers=(attempt == 2),
                              raw_sink=raw_sink,
                              bad_token=(os.environ.get(
                                  'COOPER_BAD_TOKEN_FIRST') == '1' and attempt == 1))
                r['mode'] = 'pure'
            r['attempts'] = attempt
            r['retry_errors'] = errors
            r['wall_elapsed'] = round(time.time() - t0, 1)
            if attach:
                r['attach'] = {k: attach[k] for k in
                               ('name', 'mime', 'bytes', 'sha256', 'attempts')}
            return r
        except Exception as e:
            errors.append({'attempt': attempt, 'error': repr(e)[:400],
                           'at': round(time.time() - t0, 1)})
            if attempt == 2:
                e2 = AskError('ask failed twice; first error: %s' % errors[0]['error'])
                e2.frames, e2.bytes = getattr(e, 'frames', None), getattr(e, 'bytes', None)
                e2.last_error = repr(e)[:400]
                raise e2
            print('RETRY 1/1 after: %s' % repr(e)[:240], file=sys.stderr)
            time.sleep(2)
    raise AssertionError('unreachable')


# --------------------------------------------------------------------------
# saving code blocks
# --------------------------------------------------------------------------

def blocks(answer):
    out = []
    for m in FENCE.finditer(answer or ''):
        info, body = m.group(1).strip(), m.group(2)
        lang = info.split('?')[0].strip().lower()
        attrs = {}
        if '?' in info:
            for kv in info.split('?', 1)[1].split('&'):
                if '=' in kv:
                    k, v = kv.split('=', 1)
                    attrs[k] = v
                elif kv:
                    attrs[kv] = ''
        out.append({'info': info, 'lang': lang, 'attrs': attrs, 'body': body})
    return out


def _hint(body):
    for line in body.splitlines()[:6]:
        m = FILE_HINT.match(line)
        if m:
            return os.path.basename(m.group(1).replace('\\', '/'))
    return None


def _ext(lang):
    return EXT.get(lang, '.txt' if lang in ('', 'text', 'plaintext') else '.' + lang)


def save_blocks(answer, outdir, stem=DEFAULT_STEM, ms=None):
    os.makedirs(outdir, exist_ok=True)
    ms = ms or int(time.time() * 1000)
    saved, used = [], set()
    idx = 0
    for b in blocks(answer):
        if 'code_stdout' in b['attrs'] or not b['body'].strip():
            continue
        idx += 1
        name = _hint(b['body'])
        testish = b['lang'] in ('python', 'py') and (
            'def test_' in b['body'] or 'import pytest' in b['body'])
        if not name:
            if testish:
                name = 'test_%s_%d.py' % (stem, idx)
            else:
                name = '%s_%d%s' % (stem, idx, _ext(b['lang']))
        else:
            base, ext = os.path.splitext(name)
            if not ext:
                name = name + _ext(b['lang'])
        base, ext = os.path.splitext(name)
        cand, n = name, 2
        while cand in used or os.path.exists(os.path.join(outdir, cand)):
            cand = '%s-%d%s' % (base, n, ext)
            n += 1
        path = os.path.join(outdir, cand)
        body = b['body'].rstrip('\n') + '\n'
        raw = body.encode('utf-8')
        with open(path, 'wb') as f:
            f.write(raw)
        used.add(cand)
        saved.append({'file': cand, 'path': os.path.abspath(path),
                      'bytes': len(raw), 'lang': b['lang'] or 'text',
                      'kind': 'stdout' if 'code_stdout' in b['attrs'] else 'code',
                      'sha256': hashlib.sha256(raw).hexdigest()[:16],
                      'lines': body.count('\n')})
    return saved


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _print_result(r, files, as_json):
    if as_json:
        out = {'ok': True, 'mode': r.get('mode'), 'conv': r.get('conv'),
               'answer': r.get('answer'), 'files': files,
               'attempts': r.get('attempts'),
               'retry_errors': r.get('retry_errors'),
               'auth_refresh': r.get('auth_refresh'),
               'task_mode': r.get('task_mode'),
               'task_fields': r.get('task_fields'),
               'task_mode_captured': r.get('task_mode_captured'),
               'elapsed': r.get('wall_elapsed'),
               'frames': r.get('frames'), 'bytes': r.get('bytes')}
        if r.get('attach'):
            out['attach'] = r['attach']
        print(json.dumps(out, ensure_ascii=False, indent=1))
        return
    print('CONV   =', r.get('conv'), ' model =', r.get('model'),
          ' attempts =', r.get('attempts'))
    print('MODE   =', r.get('mode'), ' task_mode =', r.get('task_mode'),
          ' fields =', r.get('task_fields'))
    print('ELAPSED=', r.get('wall_elapsed'), 's  frames =', r.get('frames'),
          ' bytes =', r.get('bytes'), ' first_frame =', r.get('first_frame'))
    if r.get('attach'):
        print('ATTACH =', r['attach'])
    if r.get('retry_errors'):
        print('RETRY  =', json.dumps(r['retry_errors'], ensure_ascii=False))
    if r.get('auth_refresh'):
        print('AUTH   =', json.dumps(r['auth_refresh'], ensure_ascii=False))
    print('ANSWER:')
    print(r.get('answer'))
    for f in files:
        print('SAVED  %-32s %5d B  %-6s sha=%s' % (
            f['file'], f['bytes'], f['lang'], f['sha256']))


def cmd_ask(args):
    r = ask(args.question, attach_path=args.attach, conv=args.conv,
            timeout=args.timeout, task_mode=args.task_mode,
            bad_b64_first=os.environ.get('COOPER_BAD_B64_FIRST') == '1')
    files = save_blocks(r['answer'], args.download, stem=args.stem) \
        if args.download else []
    _print_result(r, files, args.json)
    return 0


def cmd_batch(args):
    with open(args.questions, encoding='utf-8-sig') as f:
        qs = [ln.strip() for ln in f]
    qs = [q for q in qs if q and not q.startswith('#')]
    if not qs:
        print('no questions in', args.questions, file=sys.stderr)
        return 2
    out = args.out or (os.path.splitext(os.path.basename(args.questions))[0]
                       + '.results.jsonl')
    ok = fail = 0
    with open(out, 'w', encoding='utf-8') as fo:
        for i, q in enumerate(qs, 1):
            t0 = time.time()
            try:
                r = ask(q, timeout=args.timeout)
                files = save_blocks(r['answer'], args.download, stem='q%02d' % i) \
                    if args.download else []
                rec = {'idx': i, 'ok': True, 'question': q, 'conv': r.get('conv'),
                       'answer': r.get('answer'), 'files': files,
                       'mode': r.get('mode'),
                       'attempts': r.get('attempts'),
                       'retry_errors': r.get('retry_errors'),
                       'elapsed': round(time.time() - t0, 1),
                       'ts': int(time.time())}
                ok += 1
                print('[%d/%d] ok  conv=%s  files=%d  %.1fs' % (
                    i, len(qs), r.get('conv'), len(files), rec['elapsed']))
            except Exception as e:
                rec = {'idx': i, 'ok': False, 'question': q, 'error': repr(e)[:500],
                       'elapsed': round(time.time() - t0, 1),
                       'ts': int(time.time())}
                fail += 1
                print('[%d/%d] FAIL %s' % (i, len(qs), repr(e)[:200]),
                      file=sys.stderr)
            fo.write(json.dumps(rec, ensure_ascii=False) + '\n')
            fo.flush()
    print('DONE ok=%d fail=%d -> %s' % (ok, fail, os.path.abspath(out)))
    return 0 if fail == 0 else 1


def cmd_doctor(args):
    problems = []
    try:
        import requests  # noqa: F401
        print('python      =', sys.version.split()[0])
    except Exception as e:
        problems.append('requests: %r' % e)
    try:
        import websockets  # noqa: F401
    except Exception as e:
        problems.append('websockets: %r' % e)
    try:
        v = json.load(urllib.request.urlopen('http://127.0.0.1:9222/json/version',
                                             timeout=5))
        print('chrome      =', v.get('Browser'))
    except Exception as e:
        problems.append('CDP :9222 not reachable (%r)' % e)
    try:
        t = [x for x in json.load(urllib.request.urlopen(
            'http://127.0.0.1:9222/json', timeout=5))
            if x.get('type') == 'page' and 'gemini.google.com' in (x.get('url') or '')]
        print('gemini page =', t[0]['url'] if t else 'NOT FOUND')
        if not t:
            problems.append('open https://gemini.google.com/app in that Chrome')
    except Exception:
        pass
    try:
        jar = get_cookies()
        print('cookies     = %d (SAPISID=%s, SID=%s)' % (
            len(jar), bool(jar.get('SAPISID')), bool(jar.get('SID'))))
        if not (jar.get('SAPISID') and jar.get('SID')):
            problems.append('not logged in to Google/Gemini')
    except Exception as e:
        problems.append('cookie read failed: %r' % e)
    print('template    =', 'OK' if os.path.exists(TEMPLATE) else 'MISSING')
    if not os.path.exists(TEMPLATE):
        problems.append('aid0_template.json missing')
    if problems:
        for p in problems:
            print('FAIL:', p)
        return 1
    print('OK: ready')
    return 0


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')
    except Exception:
        pass
    ap = argparse.ArgumentParser(prog='cooper.py', description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='cmd')

    a = sub.add_parser('ask', help='ask one question')
    a.add_argument('question')
    a.add_argument('--attach', default=None, help='file to upload with the question')
    a.add_argument('--conv', default=None, help='continue conversation c_xxx')
    a.add_argument('--download', default=None, help='save code blocks into this dir')
    a.add_argument('--stem', default=DEFAULT_STEM, help='fallback filename stem')
    a.add_argument('--timeout', type=int, default=DEFAULT_TIMEOUT)
    mode_group = a.add_mutually_exclusive_group()
    mode_group.add_argument('--task', dest='task_mode', action='store_true',
                            default=True,
                            help='Gemini Task mode (default; real page 任务 segment)')
    mode_group.add_argument('--chat', dest='task_mode', action='store_false',
                            help='legacy pure Chat mode')
    a.add_argument('--json', action='store_true', help='print one JSON object only')
    a.set_defaults(func=cmd_ask)

    b = sub.add_parser('batch', help='ask every line of a questions file')
    b.add_argument('questions')
    b.add_argument('--download', default=None, help='save code blocks into this dir')
    b.add_argument('--out', default=None, help='jsonl path (default <stem>.results.jsonl)')
    b.add_argument('--timeout', type=int, default=BATCH_TIMEOUT)
    b.set_defaults(func=cmd_batch)

    d = sub.add_parser('doctor', help='check Chrome/CDP/cookies/template')
    d.set_defaults(func=cmd_doctor)

    args = ap.parse_args(argv)
    if not getattr(args, 'func', None):
        ap.print_help()
        return 2
    try:
        return args.func(args)
    except AskError as e:
        print('ERROR:', e, file=sys.stderr)
        if e.body:
            print('BODY :', e.body[:400], file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
