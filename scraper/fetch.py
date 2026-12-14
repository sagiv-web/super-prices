"""Daily download of Israeli supermarket price files (price transparency law).

Writes site/data.json with one price list per chain's online store.
A chain that fails keeps its previous prices (read from PREV_URL), so one
broken site never empties the app.
"""
import gzip, html, io, json, os, re, sys, time, urllib.parse, urllib.request, http.cookiejar
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

OUT = os.path.join(os.path.dirname(__file__), '..', 'site', 'data.json')
PREV_URL = os.environ.get('PREV_URL', '')

# id, display name, kind, settings. Delivery fees are approximate list prices.
CHAINS = [
    {'id': 'sh', 'name': 'שופרסל', 'kind': 'shufersal', 'store': 413, 'ship': 29.9},
    # store: the chain's online fulfilment store in its Stores file
    # (Rami Levy 039 "מרלוג אינטרנט", Tiv Taam 519 "ליקוט רמת החייל").
    # Yohananof's pickup stores publish no price file, so its Netanya Hadarim branch (050) stands in.
    {'id': 'rl', 'name': 'רמי לוי', 'kind': 'cerberus', 'user': 'RamiLevi', 'store': 39, 'ship': 29.9},
    {'id': 'yh', 'name': 'יוחננוף', 'kind': 'cerberus', 'user': 'yohananof', 'store': 50, 'ship': 29.9,
     'note': 'מחירי סניף נתניה הדרים, שממנו יוצאות הזמנות הפיק אפ'},
    {'id': 'tt', 'name': 'טיב טעם', 'kind': 'cerberus', 'user': 'TivTaam', 'store': 519, 'ship': 29.9},
    # Shuk Ha'ir lists its online stores as "אונליין - <branch>"; 305 (Ashkelon North) carries the most items.
    # Victory (laibcatalog.co.il) and Carrefour (prices.carrefour.co.il) name no online store,
    # so their fullest PriceFull file stands in. Both sites may refuse requests from outside Israel.
    {'id': 'vi', 'name': 'ויקטורי', 'kind': 'laib', 'chain': '7290696200003', 'ship': 29.9,
     'note': 'מחירי הסניף עם הכי הרבה מוצרים'},
    {'id': 'cf', 'name': 'קרפור', 'kind': 'publishprice', 'host': 'prices.carrefour.co.il', 'ship': 29.9,
     'note': 'מחירי הסניף עם הכי הרבה מוצרים'},
    {'id': 'sk', 'name': 'שוק העיר', 'kind': 'bina', 'host': 'shuk-hayir', 'chain': '7290058148776', 'store': 305, 'ship': 29.9},
]
ONLINE = re.compile(r'אונליין|אינטרנט|online|משלוח', re.I)

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def get(url, data=None, timeout=120):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    for attempt in range(3):
        try:
            with opener.open(urllib.request.Request(url, body), timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            if attempt == 2:
                raise
            print(f'  retry {url[:80]}: {e}', file=sys.stderr)
            time.sleep(5 * (attempt + 1))


def unzip(raw):
    if raw[:2] == b'\x1f\x8b':
        raw = gzip.decompress(raw)
    elif raw[:2] == b'PK':
        import zipfile
        z = zipfile.ZipFile(io.BytesIO(raw))
        raw = z.read(z.namelist()[0])
    return raw


def parse_prices(xml_bytes):
    """Return {barcode: (price, name, unit)} for packaged (non-weighed) items."""
    out = {}
    for _, el in ET.iterparse(io.BytesIO(xml_bytes)):
        tag = el.tag.lower()
        if tag not in ('item', 'product'):
            continue
        f = {c.tag.lower(): (c.text or '').strip() for c in el}
        el.clear()
        code = f.get('itemcode', '').lstrip('0')
        try:
            price = float(f.get('itemprice') or 0)
        except ValueError:
            continue
        if len(code) < 7 or price <= 0 or f.get('bisweighted') == '1':
            continue
        name = re.sub(r'\s+', ' ', f.get('itemname') or f.get('manufactureitemdescription') or '')
        qty, unit = f.get('quantity', ''), f.get('unitqty', '')
        try:
            q = float(qty)
            size = f'{q:g} {unit}'.strip() if q > 0 else ''
        except ValueError:
            size = ''
        out[code] = (round(price, 2), name, size)
    return out


def fetch_shufersal(c):
    page = get(f"https://prices.shufersal.co.il/FileObject/UpdateCategory?catID=2&storeId={c['store']}").decode('utf-8', 'replace')
    links = [html.unescape(u) for u in re.findall(r'https://pricesprodpublic[^"\']+', page)]
    if not links:
        raise RuntimeError('no PriceFull link')
    return parse_prices(unzip(get(links[0]))), c['store']


def fetch_cerberus(c):
    base = 'https://url.publishedprices.co.il'
    tok = lambda t: re.search(r'name="csrftoken"\s+content="([^"]+)"', t).group(1)
    t = get(base + '/login').decode('utf-8', 'replace')
    get(base + '/login/user', {'username': c['user'], 'password': '', 'csrftoken': tok(t), 'r': ''})
    t = get(base + '/file').decode('utf-8', 'replace')
    csrf = tok(t)
    listing = json.loads(get(base + '/file/json/dir', {'iDisplayLength': 100000, 'sSearch': '', 'csrftoken': csrf, 'cd': '/'}))
    names = [x['name'] for x in listing.get('aaData', [])]
    store = c.get('store')
    if store is None:  # find the online store in the newest Stores file
        sf = sorted(n for n in names if n.lower().startswith('stores'))
        if sf:
            raw = unzip(get(f'{base}/file/d/{sf[-1]}'))
            sx = raw.decode('utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8', 'replace')
            for m in re.finditer(r'<StoreId>\s*(\d+)\s*</StoreId>.*?<StoreName>([^<]*)', sx, re.I | re.S):
                if ONLINE.search(m.group(2)):
                    store = int(m.group(1))
                    break
    pf = sorted(n for n in names if n.lower().startswith('pricefull'))
    if store is not None:
        pf = [n for n in pf if re.search(rf'-0*{store}-\d{{8,}}', n)]
    if not pf:
        raise RuntimeError('no PriceFull file')
    return parse_prices(unzip(get(f'{base}/file/d/{pf[-1]}'))), store


def fetch_bina(c):
    base = f"https://{c['host']}.binaprojects.com"
    q = urllib.parse.urlencode({'_': c['chain'], 'wReshet': 'הכל', 'WFileType': 4, 'WDate': '', 'WStore': c['store']})
    files = sorted(x['FileNm'] for x in json.loads(get(f'{base}/MainIO_Hok.aspx?{q}'))
                   if re.search(rf"-0*{c['store']}-\d{{8,}}", x['FileNm']))
    if not files:
        raise RuntimeError('no PriceFull file')
    spath = json.loads(get(f'{base}/Download.aspx?FileNm={urllib.parse.quote(files[-1])}'))[0]['SPath']
    return parse_prices(unzip(get(spath))), c['store']


def size_of(v):
    m = re.match(r'([\d.]+)\s*(B|KB|MB|GB)?', str(v), re.I)
    return float(m.group(1)) * {'B': 1, 'KB': 1e3, 'MB': 1e6, 'GB': 1e9}[(m.group(2) or 'B').upper()] if m else 0


def store_of(name):
    m = re.search(r'PriceFull\d+-(?:\d+-)?0*(\d+)-\d{8}', name, re.I)
    return int(m.group(1)) if m else None


def fetch_laib(c):
    base = 'https://laibcatalog.co.il'
    files = json.loads(get(f"{base}/webapi/api/getfiles?edi={c['chain']}"))
    pf = [f for f in files if str(f.get('fileType', '')).lower() == 'pricefull' or str(f.get('fileName', '')).lower().startswith('pricefull')]
    if not pf:
        raise RuntimeError('no PriceFull file')
    best = max(pf, key=lambda f: size_of(f.get('fileSize', 0)))
    return parse_prices(unzip(get(f"{base}/webapi/{c['chain']}/{best['fileName']}"))), store_of(best['fileName'])


def fetch_publishprice(c):
    base = f"https://{c['host']}"
    page = get(base + '/').decode('utf-8', 'replace')
    path = re.search(r"const path = ['\"]?([^;'\"\n]*)", page).group(1).strip()
    files = json.loads(re.search(r'const files = (\[.*?\]);?\s*\n', page, re.S).group(1))
    pf = [f for f in files if f['name'].lower().startswith('pricefull')]
    if not pf:
        raise RuntimeError('no PriceFull file')
    best = max(pf, key=lambda f: size_of(f.get('size', 0)))
    url = f"{base}/{path}/{best['name']}" if path else f"{base}/{best['name']}"
    return parse_prices(unzip(get(url))), store_of(best['name'])


FETCHERS = {'shufersal': fetch_shufersal, 'cerberus': fetch_cerberus, 'bina': fetch_bina,
            'laib': fetch_laib, 'publishprice': fetch_publishprice}


def load_prev():
    if not PREV_URL:
        return None
    try:
        return json.loads(get(PREV_URL, timeout=60))
    except Exception as e:  # noqa: BLE001
        print(f'no previous data: {e}', file=sys.stderr)
        return None


def main():
    prev = load_prev()
    prev_by_chain = {}
    if prev:
        for i, ch in enumerate(prev['chains']):
            prev_by_chain[ch['id']] = (ch, {prev['items'][j][0]: (p, prev['items'][j][1], prev['items'][j][2])
                                            for j, p in enumerate(prev['prices'][i]) if p is not None})
    results = []
    only = set(filter(None, os.environ.get('ONLY', '').split(',')))
    for c in CHAINS:
        if only and c['id'] not in only:
            continue
        print(f"{c['name']}…", file=sys.stderr)
        try:
            prices, store = FETCHERS[c['kind']](c)
            if len(prices) < 500:
                raise RuntimeError(f'only {len(prices)} items')
            meta = {'id': c['id'], 'name': c['name'], 'store': store, 'ship': c['ship'], 'note': c.get('note', ''),
                    'updated': datetime.now(timezone.utc).strftime('%Y-%m-%d'), 'stale': False}
            print(f'  {len(prices)} items (store {store})', file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f'  FAILED: {e}', file=sys.stderr)
            if c['id'] not in prev_by_chain:
                continue
            meta, prices = prev_by_chain[c['id']]
            meta = {**meta, 'stale': True}
        results.append((meta, prices))
    if not results:
        sys.exit('no chain could be loaded')

    # Product list: every barcode sold by at least one chain; name from the first chain that has it.
    items = {}
    for _, prices in results:
        for code, (_, name, size) in prices.items():
            items.setdefault(code, (name, size))
    codes = sorted(items, key=lambda k: items[k][0])
    data = {
        'generated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%MZ'),
        'chains': [m for m, _ in results],
        'items': [[k, items[k][0], items[k][1]] for k in codes],
        'prices': [[p[k][0] if k in p else None for k in codes] for _, p in results],
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
    print(f'wrote {len(codes)} items, {len(results)} chains', file=sys.stderr)


if __name__ == '__main__':
    main()
