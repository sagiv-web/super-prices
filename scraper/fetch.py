"""Daily download of Israeli supermarket price files (price transparency law).

Writes site/data.json with one price list (and its general, non-club sales)
per chain's online store, and site/hist.json with price changes and a daily
cost-of-living basket. A chain that fails keeps its previous prices (read from
PREV_URL), so one broken site never empties the app.
"""
import gzip, html, io, json, os, re, signal, sys, time, urllib.parse, urllib.request, http.cookiejar
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

SITE = os.path.join(os.path.dirname(__file__), '..', 'site')
OUT = os.path.join(SITE, 'data.json')
HIST_OUT = os.path.join(SITE, 'hist.json')
PREV_URL = os.environ.get('PREV_URL', '')
HIST_URL = PREV_URL.rsplit('/', 1)[0] + '/hist.json' if PREV_URL else ''
TODAY = datetime.now(timezone.utc).strftime('%Y-%m-%d')
HIST_DAYS = 180
CHAIN_SECONDS = 240


def _too_slow(*_):
    raise TimeoutError(f'gave up after {CHAIN_SECONDS}s')


signal.signal(signal.SIGALRM, _too_slow)

# The cost-of-living basket: everyday products sold by every chain (barcodes).
BASKET = []  # filled by pick_basket() on first run, then kept in hist.json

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
    # Hazi Hinam publishes on its own site (behind Cloudflare, which may refuse automated requests).
    {'id': 'hh', 'name': 'חצי חינם', 'kind': 'hazi', 'ship': 29.9},
    {'id': 'sk', 'name': 'שוק העיר', 'kind': 'bina', 'host': 'shuk-hayir', 'chain': '7290058148776', 'store': 305, 'ship': 29.9},
]
ONLINE = re.compile(r'אונליין|אינטרנט|online|משלוח', re.I)

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def get(url, data=None, timeout=120, tries=3):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    for attempt in range(tries):
        try:
            with opener.open(urllib.request.Request(url, body), timeout=timeout) as r:
                return r.read()
        except Exception as e:  # noqa: BLE001
            if attempt == tries - 1:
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


def parse_promos(xml_bytes):
    """Return {barcode: (unit_price, min_qty, description)} for today's general sales.

    Club-only sales, coupons and gifts are skipped. DiscountedPrice is the price
    for MinQty units ("2 for 18" -> 9 each).
    """
    out = {}
    for _, el in ET.iterparse(io.BytesIO(xml_bytes)):
        if el.tag.lower() not in ('promotion', 'sale'):
            continue
        f, codes = {}, []
        for c in el.iter():
            t = c.tag.lower()
            if t == 'itemcode':
                codes.append((c.text or '').strip().lstrip('0'))
            elif t not in f and c.text and c.text.strip():
                f[t] = c.text.strip()
        el.clear()
        club = f.get('clubid', '0')
        if f.get('additionaliscoupon') == '1' or f.get('isgiftitem') == '1' or not club.startswith('0'):
            continue
        start = (f.get('promotionstartdate') or f.get('promotionstartdatetime') or '')[:10]
        end = (f.get('promotionenddate') or f.get('promotionenddatetime') or '9999')[:10]
        if not (start <= TODAY <= end):
            continue
        try:
            dp = float(f.get('discountedprice') or 0)
            mq = max(1, round(float(f.get('minqty') or 1)))
        except ValueError:
            continue
        desc_all = f.get('promotiondescription', '') + ' ' + f.get('remarks', '')
        min_buy = max((float(v) for k, v in f.items() if 'minpurchase' in k and re.fullmatch(r'[\d.]+', v)), default=0)
        # skip sales that need a minimum order or are about delivery: they are not a price per item
        if dp <= 0 or mq > 10 or min_buy > 0 or re.search(r'משלוח|בקנייה מעל|בהזמנה מעל|בקניה מעל', desc_all):
            continue
        unit = round(dp / mq, 2)
        desc = re.sub(r'\s+', ' ', f.get('promotiondescription', ''))[:60]
        for code in codes:
            if len(code) >= 7 and (code not in out or unit < out[code][0]):
                out[code] = (unit, mq, desc)
    return out


def fetch_shufersal(c):
    page = get(f"https://prices.shufersal.co.il/FileObject/UpdateCategory?catID=2&storeId={c['store']}").decode('utf-8', 'replace')
    links = [html.unescape(u) for u in re.findall(r'https://pricesprodpublic[^"\']+', page)]
    if not links:
        raise RuntimeError('no PriceFull link')
    prices = parse_prices(unzip(get(links[0])))
    promo = lambda: unzip(get(html.unescape(re.findall(r'https://pricesprodpublic[^"\']+', get(
        f"https://prices.shufersal.co.il/FileObject/UpdateCategory?catID=4&storeId={c['store']}").decode('utf-8', 'replace'))[0])))
    return prices, c['store'], promo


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
    prices = parse_prices(unzip(get(f'{base}/file/d/{pf[-1]}')))
    def promo():
        pr = sorted(n for n in names if n.lower().startswith('promofull') and re.search(rf'-0*{store}-\d{{8,}}', n))
        return unzip(get(f'{base}/file/d/{pr[-1]}'))
    return prices, store, promo


def fetch_bina(c):
    base = f"https://{c['host']}.binaprojects.com"
    q = urllib.parse.urlencode({'_': c['chain'], 'wReshet': 'הכל', 'WFileType': 4, 'WDate': '', 'WStore': c['store']})
    files = sorted(x['FileNm'] for x in json.loads(get(f'{base}/MainIO_Hok.aspx?{q}'))
                   if re.search(rf"-0*{c['store']}-\d{{8,}}", x['FileNm']))
    if not files:
        raise RuntimeError('no PriceFull file')
    dl = lambda name: unzip(get(json.loads(get(f'{base}/Download.aspx?FileNm={urllib.parse.quote(name)}'))[0]['SPath']))
    def promo():
        q5 = q.replace('WFileType=4', 'WFileType=5')
        pr = sorted(x['FileNm'] for x in json.loads(get(f'{base}/MainIO_Hok.aspx?{q5}'))
                    if re.search(rf"-0*{c['store']}-\d{{8,}}", x['FileNm']))
        return dl(pr[-1])
    return parse_prices(dl(files[-1])), c['store'], promo


def size_of(v):
    m = re.match(r'([\d.]+)\s*(B|KB|MB|GB)?', str(v), re.I)
    return float(m.group(1)) * {'B': 1, 'KB': 1e3, 'MB': 1e6, 'GB': 1e9}[(m.group(2) or 'B').upper()] if m else 0


def store_of(name):
    m = re.search(r'PriceFull\d+-(?:\d+-)?0*(\d+)-\d{8}', name, re.I)
    return int(m.group(1)) if m else None


def fetch_laib(c):
    base = 'https://laibcatalog.co.il'
    files = json.loads(get(f"{base}/webapi/api/getfiles?edi={c['chain']}", timeout=30, tries=2))
    pf = [f for f in files if str(f.get('fileType', '')).lower() == 'pricefull' or str(f.get('fileName', '')).lower().startswith('pricefull')]
    if not pf:
        raise RuntimeError('no PriceFull file')
    best = max(pf, key=lambda f: size_of(f.get('fileSize', 0)))
    st = store_of(best['fileName'])
    def promo():
        pr = sorted((f['fileName'] for f in files if str(f.get('fileName', '')).lower().startswith('promofull')
                     and store_of(f['fileName'].replace('PromoFull', 'PriceFull')) == st))
        return unzip(get(f"{base}/webapi/{c['chain']}/{pr[-1]}"))
    return parse_prices(unzip(get(f"{base}/webapi/{c['chain']}/{best['fileName']}"))), st, promo


def fetch_publishprice(c):
    base = f"https://{c['host']}"
    page = get(base + '/', timeout=30, tries=2).decode('utf-8', 'replace')
    path = re.search(r"const path = ['\"]?([^;'\"\n]*)", page).group(1).strip()
    files = json.loads(re.search(r'const files = (\[.*?\]);?\s*\n', page, re.S).group(1))
    pf = [f for f in files if f['name'].lower().startswith('pricefull')]
    if not pf:
        raise RuntimeError('no PriceFull file')
    best = max(pf, key=lambda f: size_of(f.get('size', 0)))
    at = lambda n: f"{base}/{path}/{n}" if path else f"{base}/{n}"
    st = store_of(best['name'])
    def promo():
        pr = sorted(f['name'] for f in files if f['name'].lower().startswith('promofull')
                    and store_of(f['name'].replace('PromoFull', 'PriceFull')) == st)
        return unzip(get(at(pr[-1])))
    return parse_prices(unzip(get(at(best['name'])))), st, promo


def fetch_hazi(c):
    """Hazi Hinam lists its files in pages at shop.hazi-hinam.co.il/Prices (t=1 PriceFull, 2 PromoFull, 3 Stores)."""
    base = 'https://shop.hazi-hinam.co.il/Prices'
    days = [TODAY, (datetime.fromisoformat(TODAY) - timedelta(days=1)).date().isoformat()]
    def listing(t):
        out = []
        for d in days:
            url = f'{base}?{urllib.parse.urlencode({"d": d, "t": t, "f": "null"})}'
            page = get(url, timeout=30, tries=2).decode('utf-8', 'replace')
            pages = max([int(x) for x in re.findall(r'[?&]p=(\d+)', page)] or [1])
            for n in range(1, min(pages, 30) + 1):
                if n > 1:
                    page = get(f'{url}&p={n}', timeout=30, tries=2).decode('utf-8', 'replace')
                for row in re.findall(r'<tr[^>]*>(.*?)</tr>', page, re.S):
                    td = re.findall(r'<td[^>]*>(.*?)</td>', row, re.S)
                    href = re.search(r'href="([^"]+)"', td[5]) if len(td) >= 6 else None
                    if href:
                        name = html.unescape(re.sub(r'<[^>]+>', '', td[2])).strip()
                        kb = size_of(re.sub(r'<[^>]+>', '', td[4]).strip())
                        out.append((name, urllib.parse.urljoin(base, html.unescape(href.group(1))), kb))
            if out:
                return out
        return out
    store = c.get('store')
    if store is None:
        for name, url, _ in sorted(listing(3), reverse=True)[:1]:
            raw = unzip(get(url))
            sx = raw.decode('utf-16' if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else 'utf-8', 'replace')
            for m in re.finditer(r'<StoreId>\s*(\d+)\s*</StoreId>.*?<StoreName>([^<]*)', sx, re.I | re.S):
                if ONLINE.search(m.group(2)):
                    store = int(m.group(1))
                    break
    pf = [f for f in listing(1) if f[0].lower().startswith('pricefull')]
    if store is not None and any(store_of(f[0]) == store for f in pf):
        pf = sorted(f for f in pf if store_of(f[0]) == store)
        best = pf[-1]
    elif pf:
        best = max(pf, key=lambda f: f[2])
        store = store_of(best[0])
    else:
        raise RuntimeError('no PriceFull file')
    def promo():
        pr = sorted(f for f in listing(2) if f[0].lower().startswith('promofull')
                    and store_of(f[0].replace('PromoFull', 'PriceFull').replace('promofull', 'pricefull')) == store)
        return unzip(get(pr[-1][1]))
    return parse_prices(unzip(get(best[1]))), store, promo


FETCHERS = {'shufersal': fetch_shufersal, 'cerberus': fetch_cerberus, 'bina': fetch_bina,
            'laib': fetch_laib, 'publishprice': fetch_publishprice, 'hazi': fetch_hazi}


def load_json(url):
    if not url:
        return None
    try:
        return json.loads(get(url, timeout=60))
    except Exception as e:  # noqa: BLE001
        print(f'no previous {url.rsplit("/", 1)[-1]}: {e}', file=sys.stderr)
        return None


def pick_basket(results):
    """20 everyday products sold by every chain, one per search phrase."""
    wants = ['חלב 3% בקרטון 1', 'לחם אחיד', 'ביצים', 'קוטג 5%', 'גבינה צהובה', 'גבינה לבנה', 'יוגורט', 'חמאה',
             'במבה', 'קפה נמס', 'סוכר לבן', 'קמח לבן', 'אורז', 'ספגטי', 'שמן קנולה', 'טונה', 'טחינה', 'רסק עגבניות',
             'נייר טואלט', 'נוזל כלים']
    common = set.intersection(*(set(p) for _, p in results)) if results else set()
    names = {k: results[0][1][k][1] for k in common}
    basket = []
    for w in wants:
        ws = w.split()
        hits = sorted((k for k in common if all(x in names[k] for x in ws)), key=lambda k: len(names[k]))
        if hits:
            basket.append(hits[0])
    return basket


def main():
    prev = load_json(PREV_URL)
    hist = load_json(HIST_URL) or {'start': TODAY, 'basket': [], 'ch': {}, 'index': []}
    prev_by_chain, prev_price = {}, {}
    if prev:
        P = prev.get('promos') or [{} for _ in prev['chains']]
        for i, ch in enumerate(prev['chains']):
            it = prev['items']
            prices = {it[j][0]: (p, it[j][1], it[j][2]) for j, p in enumerate(prev['prices'][i]) if p is not None}
            promos = {it[int(j)][0]: tuple(v) for j, v in P[i].items()}
            prev_by_chain[ch['id']] = (ch, prices, promos)
            prev_price[ch['id']] = {k: v[0] for k, v in prices.items()}
    results = []
    only = set(filter(None, os.environ.get('ONLY', '').split(',')))
    for c in CHAINS:
        if only and c['id'] not in only:
            continue
        print(f"{c['name']}…", file=sys.stderr)
        signal.alarm(CHAIN_SECONDS)  # a site that never answers must not stall the whole run
        try:
            prices, store, promo_fn = FETCHERS[c['kind']](c)
            if len(prices) < 500:
                raise RuntimeError(f'only {len(prices)} items')
            try:  # a sale is kept only if it is between 25% and 98% of the shelf price
                promos = {k: v for k, v in parse_promos(promo_fn()).items()
                          if k in prices and 0.25 * prices[k][0] <= v[0] < 0.98 * prices[k][0]}
            except Exception as e:  # noqa: BLE001
                print(f'  no sales: {e}', file=sys.stderr)
                promos = {}
            meta = {'id': c['id'], 'name': c['name'], 'store': store, 'ship': c['ship'], 'note': c.get('note', ''),
                    'updated': TODAY, 'stale': False}
            print(f'  {len(prices)} items, {len(promos)} on sale (store {store})', file=sys.stderr)
        except (Exception, TimeoutError) as e:  # noqa: BLE001
            print(f'  FAILED: {e}', file=sys.stderr)
            if c['id'] not in prev_by_chain:
                continue
            meta, prices, promos = prev_by_chain[c['id']]
            meta = {**meta, 'stale': True}
        finally:
            signal.alarm(0)
        results.append((meta, prices, promos))
    if not results:
        sys.exit('no chain could be loaded')

    # Product list: every barcode sold by at least one chain; name from the first chain that has it.
    items = {}
    for _, prices, _ in results:
        for code, (_, name, size) in prices.items():
            if name and (code not in items or not items[code][0]):
                items[code] = (name, size)
    codes = sorted(items, key=lambda k: items[k][0])
    pos = {k: i for i, k in enumerate(codes)}
    data = {
        'generated': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%MZ'),
        'chains': [m for m, _, _ in results],
        'items': [[k, items[k][0], items[k][1]] for k in codes],
        'prices': [[p[k][0] if k in p else None for k in codes] for _, p, _ in results],
        # per chain: {item index: [unit price, min quantity, description]}
        'promos': [{str(pos[k]): list(v) for k, v in pr.items() if k in pos} for _, _, pr in results],
    }
    os.makedirs(SITE, exist_ok=True)
    with open(OUT, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, separators=(',', ':'))
    print(f'wrote {len(codes)} items, {len(results)} chains', file=sys.stderr)

    # History: per chain, per barcode, the shelf price on each day it changed (kept HIST_DAYS days).
    cut = datetime.fromtimestamp(time.time() - HIST_DAYS * 86400, timezone.utc).strftime('%Y-%m-%d')
    for meta, prices, _ in results:
        if meta['stale']:
            continue
        ch = hist['ch'].setdefault(meta['id'], {})
        old = prev_price.get(meta['id'], {})
        last = prev['generated'][:10] if prev else TODAY
        for k, (p, _, _) in prices.items():
            o = old.get(k)
            if o is not None and abs(o - p) >= 0.01:
                seq = ch.setdefault(k, [[last, o]])
                if seq[-1][0] == TODAY:
                    seq[-1][1] = p
                else:
                    seq.append([TODAY, p])
        for k in list(ch):
            ch[k] = [e for e in ch[k] if e[0] >= cut] or ch[k][-1:]
    if not hist.get('basket'):
        hist['basket'] = pick_basket([(m, p) for m, p, _ in results if not m['stale']])
    day = {}
    for meta, prices, _ in results:
        if all(k in prices for k in hist['basket']):
            day[meta['id']] = round(sum(prices[k][0] for k in hist['basket']), 2)
    hist['index'] = [e for e in hist['index'] if e[0] != TODAY and e[0] >= cut] + [[TODAY, day]]
    with open(HIST_OUT, 'w', encoding='utf-8') as f:
        json.dump(hist, f, ensure_ascii=False, separators=(',', ':'))
    changed = sum(len(v) for v in hist['ch'].values())
    print(f"history: {changed} changed prices, basket of {len(hist['basket'])}", file=sys.stderr)


if __name__ == '__main__':
    main()
