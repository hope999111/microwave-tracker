import os, re, json, logging
from pathlib import Path
from urllib.parse import urlsplit
from decimal import Decimal, InvalidOperation
import requests
from bs4 import BeautifulSoup

STORES = ['emaxme.com','carrefouruae.com','luluhypermarket.com','sharafdg.com','jumbo.ae','eros.ae','amazon.ae','noon.com','betterlifeuae.com']
STATE = Path('seen.json')
logging.basicConfig(level=logging.INFO)

def search(domain):
    r = requests.get('https://www.searchapi.io/api/v1/search', params={'engine':'google','q':f'site:{domain} inverter microwave','location':'United Arab Emirates','api_key':os.environ['SEARCHAPI_KEY']}, timeout=25)
    r.raise_for_status()
    return [x['link'] for x in r.json().get('organic_results',[]) if x.get('link')]

def nodes(x):
    if isinstance(x,dict):
        yield x
        for v in x.values(): yield from nodes(v)
    elif isinstance(x,list):
        for v in x: yield from nodes(v)

def money(x):
    try: return Decimal(str(x).replace(',',''))
    except (InvalidOperation, TypeError): return None

def match(product, url):
    name = str(product.get('name',''))
    description = BeautifulSoup(str(product.get('description','')), 'html.parser').get_text(' ')
    text = name + ' ' + description
    if not re.search(r'\bmicrowave\b',text,re.I) or not re.search(r'\binverter\b',text,re.I): return None
    if re.search(r'\b(?:non[- ]inverter|not an inverter|without inverter)\b',text,re.I): return None
    capacities = [float(x) for x in re.findall(r'\b(\d+(?:\.\d+)?)\s*(?:litres?|liters?|l)\b',text,re.I)]
    if not capacities or not any(30 <= x <= 100 for x in capacities): return None
    offers = product.get('offers',[])
    if isinstance(offers,dict): offers=[offers]
    for o in offers:
        if not isinstance(o,dict) or o.get('priceCurrency') != 'AED': continue
        if str(o.get('availability','')).split('/')[-1] != 'InStock': continue
        if str(o.get('itemCondition',product.get('itemCondition',''))).split('/')[-1] != 'NewCondition': continue
        price=money(o.get('price'))
        old=money(o.get('originalPrice') or o.get('listPrice') or product.get('originalPrice'))
        specs=o.get('priceSpecification',[])
        if isinstance(specs,dict): specs=[specs]
        for s in specs:
            if isinstance(s,dict) and str(s.get('priceType','')).split('/')[-1] in ('StrikethroughPrice','ListPrice') and s.get('priceCurrency','AED')=='AED': old=money(s.get('price'))
        if price is None or old is None or not (0 < price <= 400 and old > price): continue
        return {'name':name,'price':str(price),'old':str(old),'url':url,'capacity':max(x for x in capacities if 30<=x<=100)}

def inspect(url, domain):
    host=urlsplit(url).hostname or ''
    if not (host==domain or host.endswith('.'+domain)): return
    r = requests.get(
        url,
        timeout=30,
        headers={
            'User-Agent': 'MicrowaveDealTracker/1.0',
            'Accept': 'text/html,application/xhtml+xml',
            'Accept-Language': 'en-AE,en;q=0.9'
        },
        allow_redirects=False
    )
    logging.info(
        'Retailer: %s | HTTP status: %s',
        domain, r.status_code
    )
    r.raise_for_status()
    if r.status_code != 200: return
    soup=BeautifulSoup(r.text,'html.parser')
    for tag in soup.select('script[type="application/ld+json"]'):
        try: data=json.loads(tag.get_text())
        except ValueError: continue
        for p in nodes(data):
            types=p.get('@type',[])
            if isinstance(types,str): types=[types]
            if 'Product' in types:
                deal=match(p,url)
                if deal: return deal


def notify(d):
    token = os.environ['TELEGRAM_BOT_TOKEN']
    chat_id = os.environ['TELEGRAM_CHAT_ID']

    price = float(d['price'])
    old = float(d['old'])
    discount = round((old - price) / old * 100)
    store = urlsplit(d['url']).hostname

    message = (
        "🔥 MICROWAVE DEAL FOUND!\n\n"
        f"📦 Product: {d['name']}\n"
        f"📏 Capacity: {d['capacity']:g} L\n"
        "⚡ Technology: Inverter\n"
        f"💰 Sale price: AED {price:.2f}\n"
        f"🏷 Original price: AED {old:.2f}\n"
        f"📉 Discount: {discount}%\n"
        f"💵 Savings: AED {old-price:.2f}\n"
        f"🏪 Store: {store}\n"
        "✅ In stock\n\n"
        f"🛒 Buy here:\n{d['url']}"
    )

    r = requests.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={
            'chat_id': chat_id,
            'text': message
        },
        timeout=25
    )

    r.raise_for_status()

    if not r.json().get('ok'):
        raise RuntimeError('Telegram notification failed')


def main():
    seen=json.loads(STATE.read_text()) if STATE.exists() else {}
    # Rotate stores: three searches per run, each store every 90 minutes.
    # Set ALL_STORES=1 to search every store every run.
    from datetime import datetime, timezone
    now=datetime.now(timezone.utc)
    slot=(now.hour*2+now.minute//30)%3
    stores=STORES if os.getenv('ALL_STORES','1')=='1' else STORES[slot::3]
    for domain in stores:
        try: urls=search(domain)
        except requests.RequestException as e:
            logging.warning('Search failed for %s (%s)',domain,type(e).__name__); continue
        for url in dict.fromkeys(urls):
            try:
                d=inspect(url,domain)
                if not d: continue
                key=url.split('?')[0].rstrip('/')
                if seen.get(key)==d['price']: continue
                notify(d)
                seen[key]=d['price']
                STATE.write_text(json.dumps(seen,indent=2))
                logging.info('Accepted notification for %s',d['name'])
            except (requests.RequestException,ValueError,RuntimeError) as e:
                logging.warning('Failed for %s (%s)',domain,type(e).__name__)
if __name__=='__main__': main()
