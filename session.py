"""processSession client primitives: init, send frames, read the WebChannel stream, parse."""
import json, time, re, base64, hashlib, urllib.parse, uuid, os
import requests
from websockets.sync.client import connect

BASE = 'https://geminiweb-pa.clients6.google.com/v1/processSession'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36')
CAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'captured.json')


def b64u(data):
    """Unpadded base64 for the AID=0 form parts.

    Must be the STANDARD alphabet (+/), not urlsafe (-_): if the encoded part
    happens to contain '-' or '_' (very common once the text is non-ASCII) the
    server answers 400 INVALID_ARGUMENT "Unable to base64-decode request data".
    """
    return base64.b64encode(data).decode().rstrip('=')


def b64d(s):
    return base64.urlsafe_b64decode(s + '=' * ((-len(s)) % 4))


def get_cookies(client=None):
    """Fresh cookie jar. Prefer the most specific google.com domain per name."""
    import cdp
    own = client is None
    c = client or cdp.Client(cdp.page('gemini.google.com')['webSocketDebuggerUrl'])
    best = {}
    try:
        for ck in c.call('Network.getAllCookies')['result']['cookies']:
            d = ck['domain']
            if not (d == 'google.com' or d.endswith('.google.com')):
                continue
            rank = 9 if d.endswith('clients6.google.com') else (
                5 if 'gemini' in d else 3 if d == '.google.com' else 1)
            name = ck['name']
            if name not in best or rank > best[name][0]:
                best[name] = (rank, ck['value'])
    finally:
        if own:
            c.close()
    return {k: v[1] for k, v in best.items()}


def ext_headers():
    d = json.load(open(CAP, encoding='utf-8'))
    q = urllib.parse.parse_qs(urllib.parse.urlparse(d['34260.629']['url']).query)
    hh = q.get('$httpHeaders', [''])[0]
    out = {}
    for line in hh.split('\r\n'):
        if ':' in line:
            k, v = line.split(':', 1)
            if k.lower().startswith('x-goog-ext'):
                out[k] = v
    return out


def auth_headers(jar, req_uuid=None):
    ts = str(int(time.time()))
    a = hashlib.sha1(f'{ts} {jar["SAPISID"]}'.encode()).hexdigest()
    h = {
        'Authorization': f'SAPISIDHASH {ts}_{a} SAPISID1PHASH {ts}_{a} SAPISID3PHASH {ts}_{a}',
        'X-Goog-AuthUser': '0',
        'X-Goog-Api-Key': 'AIzaSyAPW83vB9zFQqfpMup_cMJdELqDQkWvTho',
        'X-WebChannel-Content-Type': 'application/x-protobuf',
    }
    h.update(ext_headers())
    if req_uuid:
        h['x-goog-ext-525005358-bin'] = base64.b64encode(
            b'\x0a\x24' + req_uuid.encode() + b'\x10\x01').decode()
    return h


class Session:
    def __init__(self, jar=None):
        self.jar = jar or get_cookies()
        self.req_uuid = str(uuid.uuid4()).upper()
        self.h = auth_headers(self.jar, self.req_uuid)
        self.gs = self.sid = None
        self.cookie = '; '.join(f'{k}={v}' for k, v in self.jar.items())
        self.rid = 10000 + int(time.time() * 7) % 60000
        self.log = []

    def _next_rid(self):
        self.rid += 1
        return str(self.rid)

    def _headers(self):
        return {'Cookie': self.cookie, 'User-Agent': UA,
                'Origin': 'https://gemini.google.com', 'Referer': 'https://gemini.google.com/',
                'Content-Type': 'application/x-www-form-urlencoded'}

    def _url(self, with_headers=True, **kw):
        hh = ''.join(f'{k}:{v}\r\n' for k, v in self.h.items())
        q = {'VER': '8', 'CVER': '22', 'zx': self._next_rid(), 't': '1'}
        if with_headers:
            q['$httpHeaders'] = hh
        q.update(kw)
        return BASE + '?' + urllib.parse.urlencode(
            q, safe='', quote_via=urllib.parse.quote)

    def init(self):
        r = requests.post(self._url(RID=self._next_rid(),
                                    **{'X-HTTP-Session-Id': 'gsessionid'}),
                          data='count=0', headers=self._headers(), timeout=25)
        self.log.append(('init', r.status_code, r.text[:200]))
        self.gs = r.headers.get('X-HTTP-Session-Id')
        m = re.search(r'\[\[0,\["c","([^"]+)"', r.text)
        self.sid = m.group(1) if m else None
        return self.gs, self.sid

    def send_parts(self, parts, ofs=0, aid='0'):
        """parts: list of raw protobuf bytes -> one POST with count=len(parts)&ofs=ofs."""
        body = [('count', str(len(parts))), ('ofs', str(ofs))]
        for i, p in enumerate(parts):
            body.append((f'req{i}___data__', b64u(p)))
        r = requests.post(self._url(with_headers=False, gsessionid=self.gs,
                                    RID=self._next_rid(), AID=aid, SID=self.sid),
                          data=urllib.parse.urlencode(body),
                          headers=self._headers(), timeout=25)
        self.log.append(('send', aid, r.status_code, r.text[:200], len(body)))
        return r

    def send_one(self, aid, ofs, raw):
        return self.send_parts([raw], ofs=ofs, aid=aid)

    def close_turn(self, ofs):
        r = self.send_one('11', ofs, b'\x22\x02\x08\x01')
        self.log.append(('aid11', r.status_code, r.text[:200]))
        return r

    def stream(self, seconds=45, sink_path=None):
        u = BASE + '?' + urllib.parse.urlencode({
            'gsessionid': self.gs, 'VER': '8', 'RID': 'rpc', 'SID': self.sid,
            'AID': '0', 'CI': '0', 'TYPE': 'xmlhttp', 'zx': 'zz', 't': '1'}, safe='')
        data = b''
        try:
            rr = requests.get(u, headers=self._headers(), timeout=(10, 45), stream=True)
            self.log.append(('stream', rr.status_code))
            end = time.time() + seconds
            for ch in rr.iter_content(4096):
                if ch:
                    data += ch
                if time.time() > end:
                    break
        except Exception as e:
            self.log.append(('stream_err', repr(e)))
        if sink_path:
            open(sink_path, 'wb').write(data)
        return data


# ---------- response parsing ----------

def frames(data):
    txt = data.decode('utf-8', 'replace')
    out, i = [], 0
    while i < len(txt):
        m = re.match(r'(\d+)\n', txt[i:])
        if not m:
            i += 1
            continue
        n = int(m.group(1)); s = i + m.end()
        out.append(txt[s:s + n])
        i = s + n
    return out


def protos(data):
    import pb
    res = []
    for fr in frames(data):
        try:
            j = json.loads(fr)
        except Exception:
            continue
        stack = [j]
        while stack:
            x = stack.pop()
            if isinstance(x, list):
                stack.extend(x)
            elif isinstance(x, str) and len(x) > 16 and re.fullmatch(r'[A-Za-z0-9+/=_-]+', x):
                raw = base64.b64decode(x.replace('-', '+').replace('_', '/') + '=' * ((-len(x)) % 4))
                m = pb.as_msg(raw)
                if m is not None:
                    res.append((fr, m))
    return res


def _init_headers(url):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    h = {}
    for line in q.get('$httpHeaders', [''])[0].split('\r\n'):
        if ':' in line:
            k, v = line.split(':', 1)
            h[k.strip()] = v.strip()
    return h


def _prepare_page(cc, question, conv, timeout=30, task_mode=False):
    """Type the question in the page and hold the resulting AID=0 POST.
    Returns (init_paused, aid0_paused, url, steps).

    ``task_mode`` clicks the composer's 任务 segment before typing, so the
    captured AID=0 body is the real Task-mode request produced by the page
    (field 1.8.5.1.50=40, field 1.8.5.1.84=1) instead of a hand-built one.
    """
    url = 'https://gemini.google.com/app/' + conv[2:] if (conv and conv.startswith('c_')) else \
        'https://gemini.google.com/app' + ('/' + conv if conv else '')
    cc.call('Page.navigate', {'url': url})
    end = time.time() + 25
    while time.time() < end:
        try:
            if cc.ev('document.readyState') == 'complete' and cc.ev(
                    '!!document.querySelector(\'div.ql-editor[contenteditable="true"]\')'):
                break
        except Exception:
            pass
        time.sleep(0.3)
    if task_mode:
        # The segmented control is rendered slightly after the editor.  Click
        # 任务, then verify BOTH aria-pressed=true and the task placeholder
        # ("描述任务") before typing.  A race here silently sends chat mode
        # (observed: field 50=0), so never proceed on a bare click().
        selected = False
        state = {}
        end = time.time() + 12
        while time.time() < end:
            try:
                state = cc.ev('''(()=>{const ts=[...document.querySelectorAll('button')]
                  .filter(b=>(b.innerText||'').trim()==='任务');
                  if(!ts.length) return {found:false};
                  const t=ts[0];
                  if(t.getAttribute('aria-pressed')!=='true') t.click();
                  const ed=document.querySelector('div.ql-editor[contenteditable="true"]');
                  return {found:true, pressed:t.getAttribute('aria-pressed'),
                          placeholder:ed?ed.getAttribute('data-placeholder'):null};})()''')
            except Exception as e:  # noqa: BLE001
                state = {'error': repr(e)[:120]}
            if state.get('pressed') == 'true' or state.get('placeholder') == '描述任务':
                selected = True
                break
            time.sleep(0.4)
        if not selected:
            raise RuntimeError('任务 mode was not selected before typing: %r' % (state,))
        steps_task = 'task=' + str(state)
        time.sleep(0.4)
    else:
        steps_task = 'chat'
    cc.call('Fetch.enable', {'patterns': [{'urlPattern': '*processSession*',
                                          'requestStage': 'Request'}]})
    cc.drain()
    js = ('''(()=>{const ed=document.querySelector('div.ql-editor[contenteditable="true"]');
      if(!ed) return 'no-editor'; ed.focus();
      document.execCommand('insertText', false, %s);
      return 'typed';})()''' % json.dumps(question))
    steps = []
    steps.append(('mode', steps_task))
    try:
        steps.append(('typed', cc.ev(js)))
    except Exception as e:
        steps.append(('typed_err', repr(e)[:120]))
    # A conversation page can show the editor before history is loaded; the
    # send button stays disabled for a while, so wait for it after typing.
    clicked = None
    end = time.time() + 12
    while time.time() < end:
        try:
            clicked = cc.ev('''(()=>{const b=[...document.querySelectorAll('button')].find(
              b=>/send|发送/i.test((b.getAttribute('aria-label')||'')+(b.title||''))
              &&!(b.disabled)&&b.offsetWidth>0);
              if(b){b.click(); return 'clicked';} return null;})()''')
        except Exception as e:
            steps.append(('click_err', repr(e)[:120]))
            break
        if clicked:
            break
        time.sleep(0.3)
    if not clicked:
        try:
            clicked = cc.ev('''(()=>{const ed=document.querySelector(
              'div.ql-editor[contenteditable="true"]'); if(!ed) return 'no-editor';
              ed.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',code:'Enter',
              keyCode:13,which:13,bubbles:true})); return 'enter';})()''')
        except Exception as e:
            clicked = 'enter_err:' + repr(e)[:80]
    steps.append(('send', clicked))
    init = aid0 = None
    end = time.time() + timeout
    while time.time() < end and aid0 is None:
        for e in cc.drain():
            if e.get('method') != 'Fetch.requestPaused':
                continue
            p = e['params']; u = p['request']['url']
            if 'gsessionid=' not in u:
                init = p
                cc.call('Fetch.continueRequest', {'requestId': p['requestId']})
                steps.append(('init_continued', u[:80]))
            elif 'AID=0' in u and p['request'].get('postData'):
                aid0 = p                      # held on purpose
                steps.append(('aid0_held', len(p['request']['postData'])))
            else:
                cc.call('Fetch.continueRequest', {'requestId': p['requestId']})
        time.sleep(0.03)
    return init, aid0, url, steps


def ask(question, conv=None, timeout=35, task_mode=False):
    """Ask once. The page supplies the exact AID=0 body (auth token + question);
    python owns its own init and stream, so the ANSWER FRAMES come to python.

    ``task_mode=True`` switches the page's segmented control to 任务 before
    typing; the captured body then carries the real Task-mode fields.
    """
    import cdp, http.client, ssl, zlib, threading
    t = cdp.page('gemini.google.com')
    cc = cdp.Client(t['webSocketDebuggerUrl'])
    init = aid0 = None
    res = {'conv': conv, 'answer': None, 'frames': 0, 'steps': []}
    try:
        cc.call('Page.enable')
        cc.call('Network.enable')
        init, aid0, url, steps = _prepare_page(cc, question, conv, task_mode=task_mode)
        res['steps'] += steps
        if aid0 is None:
            raise RuntimeError('AID=0 not captured (page never sent); steps=%r' % (steps[-3:],))
        raw_body = aid0['request']['postData']
        try:
            import pb
            _form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
            _m0 = pb.parse(b64d(_form['req0___data__'][0]))
            _host = pb.dig(_m0, 1, 8, 5, 1)
            res['task_fields'] = {'50': _host.get(50), '84': _host.get(84)}
            res['task_mode_captured'] = _host.get(50) == 40 and _host.get(84) == 1
        except Exception as _e:  # noqa: BLE001
            res['task_fields'] = {'error': repr(_e)[:120]}
        page_h = _init_headers(init['request']['url']) if init else {}
        sess = Session(jar=get_cookies(cc))
        if page_h:
            sess.h = page_h
        sess.gs, sess.sid = sess.init()
        res['steps'].append(('init', sess.gs, sess.sid))
        if not (sess.gs and sess.sid):
            raise RuntimeError('init failed: %r' % (sess.log[-1:],))

        buf = {'txt': b'', 'first': None, 'err': None}
        def rd():
            u = BASE + '?' + urllib.parse.urlencode({
                'gsessionid': sess.gs, 'VER': '8', 'RID': 'rpc', 'SID': sess.sid,
                'AID': '0', 'CI': '0', 'TYPE': 'xmlhttp', 'zx': 'ff', 't': '1'}, safe='')
            try:
                conn = http.client.HTTPSConnection(
                    'geminiweb-pa.clients6.google.com', 443, timeout=25,
                    context=ssl.create_default_context())
                conn.request('GET', urllib.parse.urlparse(u).path + '?' +
                             urllib.parse.urlparse(u).query,
                             headers={'Cookie': sess.cookie, 'User-Agent': UA,
                                      'Origin': 'https://gemini.google.com',
                                      'Referer': 'https://gemini.google.com/',
                                      'Accept': '*/*', 'Accept-Encoding': 'gzip, deflate'})
                resp = conn.getresponse()
                dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
                end = time.time() + 40
                while time.time() < end:
                    try:
                        b = resp.read1(65536)
                    except Exception as e:
                        buf['err'] = repr(e)[:100]; break
                    if not b:
                        break
                    if buf['first'] is None:
                        buf['first'] = round(time.time(), 2)
                    buf['txt'] += dec.decompress(b)
            except Exception as e:
                buf['err'] = repr(e)[:120]
        th = threading.Thread(target=rd, daemon=True)
        t_stream = time.time()
        th.start()
        time.sleep(0.3)
        u0 = sess._url(with_headers=False, gsessionid=sess.gs,
                       RID=sess._next_rid(), AID='0', SID=sess.sid)
        r0 = requests.post(u0, data=raw_body, headers=sess._headers(), timeout=25)
        res['steps'].append(('aid0_post', r0.status_code, r0.text[:60]))
        end = time.time() + timeout
        quiet = None; last_len = 0
        while time.time() < end:
            txt = buf['txt']
            ex = extract(txt) if txt else {}
            if ex.get('answer'):
                if len(txt) != last_len:
                    last_len = len(txt); quiet = time.time()
                elif quiet and time.time() - quiet > 1.5:
                    break
            time.sleep(0.2)
        ex = extract(buf['txt']) if buf['txt'] else {}
        first = None
        if buf['first']:
            first = round(buf['first'] - t_stream, 2)
        res.update({'conv': ex.get('conv') or conv, 'answer': ex.get('answer'),
                    'rid': ex.get('rid'), 'model': ex.get('model'),
                    'frames': len(frames(buf['txt'])), 'bytes': len(buf['txt']),
                    'first_frame': first, 'stream_err': buf['err']})
        return res
    finally:
        try:
            if aid0:
                cc.call('Fetch.failRequest', {'requestId': aid0['requestId'],
                                              'errorReason': 'Aborted'})
            cc.call('Fetch.disable')
        except Exception:
            pass
        cc.close()


TPL = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'aid0_template.json')


def _find_text(msg, needle, path=()):
    """All field paths whose LEN value equals `needle` bytes."""
    import pb
    out = []
    for f, w, v in msg:
        if w != 2 or not isinstance(v, (bytes, bytearray)):
            continue
        if bytes(v) == needle:
            out.append(path + (f,))
        else:
            sub = pb.as_msg(v)
            if sub is not None:
                out += _find_text(sub, needle, path + (f,))
    return out


def _set_path(msg, path, value):
    import pb
    if len(path) == 1:
        msg.set(path[0], value)
        return
    sub = pb.as_msg(msg.get(path[0]))
    _set_path(sub, path[1:], value)
    msg.set(path[0], sub)


def retarget(raw_body, old_text, new_text):
    """Swap the prompt text inside an AID=0 form body, byte-exact elsewhere.
    Every LEN prefix is recomputed by pb.Msg.encode(); untouched fields stay identical."""
    import pb
    form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
    n = int(form.get('count', ['1'])[0])
    old_b = old_text.encode() if isinstance(old_text, str) else old_text
    parts, changed = [], []
    for i in range(n):
        key = f'req{i}___data__'
        raw = b64d(form[key][0])
        m = pb.parse(raw)
        paths = _find_text(m, old_b)
        if paths:
            for p in paths:
                _set_path(m, p, new_text.encode())
            raw = m.encode()
            changed.append((key, paths))
        parts.append(raw)
    body = [('count', str(len(parts)))]
    if 'ofs' in form:
        body.append(('ofs', form['ofs'][0]))
    for i, p in enumerate(parts):
        body.append((f'req{i}___data__', b64u(p)))
    return urllib.parse.urlencode(body), changed


def set_conv(raw_body, conv):
    """Put a c_ id into req0 path 1.8.5.1.72 (field 1), the slot the page body
    uses on a conversation page. Returns (new_form_body, old_72_or_None)."""
    import pb
    form = urllib.parse.parse_qs(raw_body, keep_blank_values=True)
    n = int(form.get('count', ['1'])[0])
    parts = [b64d(form[f'req{i}___data__'][0]) for i in range(n)]
    m = pb.parse(parts[0])
    host = pb.dig(m, 1, 8, 5, 1)
    if host is None:
        raise RuntimeError('req0 has no 1.8.5.1')
    old = host.get(72)
    sub = pb.as_msg(old) if old else pb.Msg()
    sub.set(1, conv.encode())
    sub.set(8, b'')
    _set_path(m, (1, 8, 5, 1, 72), sub)
    parts[0] = m.encode()
    body = [('count', str(n)), ('ofs', form.get('ofs', ['0'])[0])]
    for i, p in enumerate(parts):
        body.append((f'req{i}___data__', b64u(p)))
    return urllib.parse.urlencode(body), old


def ask_no_page(question, conv=None, template=TPL, timeout=35, sink=None):
    """Same pipeline as ask(), but the AID=0 body comes from a cached template:
    the prompt text is replaced in-process; the page is only queried for cookies."""
    import http.client, ssl, zlib, threading
    d = json.load(open(template, encoding='utf-8'))
    raw_body, changed = retarget(d['postData'], d['ph'], question)
    if conv and conv.startswith('c_'):
        raw_body, old72 = set_conv(raw_body, conv)
        changed = list(changed) + [('conv72', conv, old72 is not None)]
        import pb
        parts0 = b64d(urllib.parse.parse_qs(raw_body, keep_blank_values=True)['req0___data__'][0])
        print('CONV72 =', pb.dig(pb.parse(parts0), 1, 8, 5, 1).get(72))
    res = {'conv': conv, 'answer': None, 'frames': 0, 'steps':
           [('template', template), ('body_changed', changed)]}
    sess = Session(jar=get_cookies())
    if d.get('page_headers'):
        sess.h = d['page_headers']
    sess.gs, sess.sid = sess.init()
    res['steps'].append(('init', sess.gs, sess.sid))
    if not (sess.gs and sess.sid):
        raise RuntimeError('init failed: %r' % (sess.log[-1:],))

    buf = {'txt': b'', 'first': None, 'err': None}

    def rd():
        u = BASE + '?' + urllib.parse.urlencode({
            'gsessionid': sess.gs, 'VER': '8', 'RID': 'rpc', 'SID': sess.sid,
            'AID': '0', 'CI': '0', 'TYPE': 'xmlhttp', 'zx': 'ff', 't': '1'}, safe='')
        try:
            conn = http.client.HTTPSConnection(
                'geminiweb-pa.clients6.google.com', 443, timeout=25,
                context=ssl.create_default_context())
            conn.request('GET', urllib.parse.urlparse(u).path + '?' +
                         urllib.parse.urlparse(u).query,
                         headers={'Cookie': sess.cookie, 'User-Agent': UA,
                                  'Origin': 'https://gemini.google.com',
                                  'Referer': 'https://gemini.google.com/',
                                  'Accept': '*/*', 'Accept-Encoding': 'gzip, deflate'})
            resp = conn.getresponse()
            dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
            end = time.time() + 40
            while time.time() < end:
                try:
                    b = resp.read1(65536)
                except Exception as e:
                    buf['err'] = repr(e)[:100]; break
                if not b:
                    break
                if buf['first'] is None:
                    buf['first'] = round(time.time(), 2)
                buf['txt'] += dec.decompress(b)
        except Exception as e:
            buf['err'] = repr(e)[:120]

    th = threading.Thread(target=rd, daemon=True)
    t_stream = time.time()
    th.start()
    time.sleep(0.3)
    u0 = sess._url(with_headers=False, gsessionid=sess.gs,
                   RID=sess._next_rid(), AID='0', SID=sess.sid)
    r0 = requests.post(u0, data=raw_body, headers=sess._headers(), timeout=25)
    res['steps'].append(('aid0_post', r0.status_code, r0.text[:60]))
    end = time.time() + timeout
    quiet = None; last_len = 0
    while time.time() < end:
        txt = buf['txt']
        ex = extract(txt) if txt else {}
        if ex.get('answer'):
            if len(txt) != last_len:
                last_len = len(txt); quiet = time.time()
            elif quiet and time.time() - quiet > 1.5:
                break
        time.sleep(0.2)
    ex = extract(buf['txt']) if buf['txt'] else {}
    first = round(buf['first'] - t_stream, 2) if buf['first'] else None
    res.update({'conv': ex.get('conv') or conv, 'answer': ex.get('answer'),
                'rid': ex.get('rid'), 'model': ex.get('model'),
                'frames': len(frames(buf['txt'])), 'bytes': len(buf['txt']),
                'first_frame': first, 'stream_err': buf['err']})
    if sink:
        open(sink, 'wb').write(buf['txt'])
    return res


def extract(data):
    """Return dict(conv, answer, token, rid, model)."""
    import pb
    out = {'conv': None, 'answer': None, 'token': None, 'rid': None, 'model': None}
    for fr, m in protos(data):
        try:
            wrapper = pb.dig(m, 2, 7, 1, 4)
        except Exception:
            continue
        if not isinstance(wrapper, pb.Msg):
            continue
        # real shape: m.2.7.1.4 is a wrapper whose field 4 is the ChatResponse;
        # keep the old direct shape as a fallback.
        body = pb.as_msg(wrapper.get(4)) or wrapper
        c = pb.as_msg(body.get(2))
        if c is not None:
            conv = pb.text(c.get(1)) or ''
            if re.fullmatch(r'c_[0-9a-f]{16}', conv):
                out['conv'] = conv
            r = pb.text(c.get(2)) or ''
            if r.startswith('r_'):
                out['rid'] = r
        ans = pb.as_msg(body.get(5))
        if ans is not None:
            a2 = pb.as_msg(ans.get(2))
            t = pb.text(a2.get(1)) if a2 is not None else None
            if t and (out['answer'] is None or len(t) >= len(out['answer'])):
                out['answer'] = t
        tok = body.get(26)
        if isinstance(tok, (bytes, bytearray)) and len(tok) == 31:
            out['token'] = pb.text(tok)
        mdl = pb.dig(m, 2, 7, 1, 4, 4)
        mdl = mdl.get(43) if isinstance(mdl, pb.Msg) else None
        if isinstance(mdl, (bytes, str)):
            out['model'] = pb.text(mdl)
    return out


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog='session.py')
    sub = ap.add_subparsers(dest='cmd')
    a = sub.add_parser('ask', help='ask one question and print the answer')
    a.add_argument('question')
    a.add_argument('--conv', default=None, help='e.g. c_b826c816fe22c80d')
    a.add_argument('--no-page', action='store_true',
                   help='never type in / send from the page; reuse cached AID=0 body as template')
    a.add_argument('--template', default=TPL, help='cached AID=0 body JSON (default aid0_template.json)')
    args = ap.parse_args(argv)
    if args.cmd != 'ask':
        ap.print_help()
        return 2
    if args.no_page:
        r = ask_no_page(args.question, args.conv, template=args.template)
    else:
        r = ask(args.question, args.conv)
    print('CONV   =', r.get('conv'))
    print('ANSWER =', repr(r.get('answer')))
    print('frames =', r.get('frames'), 'bytes =', r.get('bytes'),
          'first_frame =', r.get('first_frame'), 'err =', r.get('stream_err'))
    for s in r.get('steps', []):
        print(' step', s)
    json.dump(r, open('last_ask.json', 'w', encoding='utf-8'),
              ensure_ascii=False, indent=1)
    return 0 if r.get('answer') else 1


if __name__ == '__main__':
    raise SystemExit(main())
