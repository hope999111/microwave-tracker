
import os
import re
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone, timedelta

import requests
from bs4 import BeautifulSoup

STORES = [
    'emaxme.com',
    'carrefouruae.com',
    'luluhypermarket.com',
    'sharafdg.com',
    'jumbo.ae',
    'eros.ae',
    'amazon.ae',
    'noon.com',
    'betterlifeuae.com'
]

STATE = Path('seen.json')
MAX_PRICE = 400
MIN_CAPACITY = 30

logging.basicConfig(level=logging.INFO)


def search(domain):
    r = requests.get(
        'https://www.searchapi.io/api/v1/search',
        params={
            'engine': 'google',
            'q': f'site:{domain} inverter microwave',
            'location': 'United Arab Emirates',
            'api_key': os.environ['SEARCHAPI_KEY']
        },
        timeout=25
    )

    r.raise_for_status()
    return r.json().get('organic_results', [])


def nodes(x):
    if isinstance(x, dict):
        yield x
        for v in x.values():
            yield from nodes(v)

    elif isinstance(x, list):
        for v in x:
            yield from nodes(v)


def money(x):
    try:
        value = Decimal(str(x).replace(',', ''))
        return value if value.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def capacity_from_text(text):
    if not re.search(r'\bmicrowave\b', text, re.I):
        return None

    if not re.search(r'\binverter\b', text, re.I):
        return None

    if re.search(
        r'\b(?:non[- ]inverter|not an inverter|without inverter)\b',
        text, re.I
    ):
        return None

    capacities = [
        float(x) for x in re.findall(
            r'\b(\d+(?:\.\d+)?)\s*(?:litres?|liters?|l)\b',
            text, re.I
        )
    ]

    valid = [
        x for x in capacities
        if MIN_CAPACITY <= x <= 100
    ]

    return max(valid) if valid else None


def match(product, url):
    name = str(product.get('name', ''))

    description = BeautifulSoup(
        str(product.get('description', '')),
        'html.parser'
    ).get_text(' ')

    capacity = capacity_from_text(name + ' ' + description)

    if capacity is None:
        return None

    offers = product.get('offers', [])

    if isinstance(offers, dict):
        offers = [offers]

    for o in offers:
        if not isinstance(o, dict):
            continue

        if o.get('priceCurrency') != 'AED':
            continue

        if str(o.get('availability', '')).split('/')[-1] != 'InStock':
            continue

        condition = o.get(
            'itemCondition',
            product.get('itemCondition', '')
        )

        if str(condition).split('/')[-1] != 'NewCondition':
            continue

        price = money(o.get('price'))

        old = money(
            o.get('originalPrice')
            or o.get('listPrice')
            or product.get('originalPrice')
        )

        specs = o.get('priceSpecification', [])

        if isinstance(specs, dict):
            specs = [specs]

        for s in specs:
            if not isinstance(s, dict):
                continue

            price_type = str(
                s.get('priceType', '')
            ).split('/')[-1]

            if (
                price_type in ('StrikethroughPrice', 'ListPrice')
                and s.get('priceCurrency', 'AED') == 'AED'
            ):
                old = money(s.get('price'))

        if price is None or old is None:
            continue

        if not (0 < price <= MAX_PRICE and old > price):
            continue

        return {
            'name': name,
            'price': str(price),
            'old': str(old),
            'url': url,
            'capacity': capacity,
            'verified': True
        }

    return None


def valid_url(url, domain):
    parsed = urlsplit(url)
    host = parsed.hostname or ''

    return (
        parsed.scheme == 'https'
        and (
            host == domain
            or host.endswith('.' + domain)
        )
    )


def inspect(url, domain):
    if not valid_url(url, domain):
        return None, 'invalid_url'

    try:
        r = requests.get(
            url,
            timeout=25,
            headers={
                'User-Agent': 'MicrowaveDealTracker/2.0',
                'Accept': 'text/html,application/xhtml+xml',
                'Accept-Language': 'en-AE,en;q=0.9'
            },
            allow_redirects=False
        )

        logging.info(
            '%s | HTTP %s',
            domain, r.status_code
        )

        if r.status_code != 200:
            return None, 'unavailable'

    except requests.RequestException as e:
        logging.warning(
            '%s | %s',
            domain, type(e).__name__
        )
        return None, 'unavailable'

    soup = BeautifulSoup(r.text, 'html.parser')
    products = 0

    for tag in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(tag.get_text())
        except ValueError:
            continue

        for p in nodes(data):
            types = p.get('@type', [])

            if isinstance(types, str):
                types = [types]

            if 'Product' in types:
                products += 1
                deal = match(p, url)

                if deal:
                    return deal, 'verified'

    logging.info(
        '%s | Structured products: %s',
        domain, products
    )

    return None, 'unverified'


def fallback(result, domain):
    url = result.get('link', '')

    if not valid_url(url, domain):
        return None

    name = str(result.get('title', ''))
    snippet = str(result.get('snippet', ''))
    text = name + ' ' + snippet

    capacity = capacity_from_text(text)

    if capacity is None:
        return None

    if re.search(
        r'\b(out of stock|sold out|unavailable|refurbished|used condition)\b',
        text, re.I
    ):
        return None

    # Only accept an unambiguous currency-labelled price.
    raw_prices = re.findall(
        r'\bAED\s*([\d,]+(?:\.\d{1,2})?)',
        text, re.I
    )

    prices = {
        money(x) for x in raw_prices
        if money(x) is not None
    }

    if len(prices) != 1:
        return None

    price = prices.pop()

    if not (0 < price <= MAX_PRICE):
        return None

    return {
        'name': name,
        'price': str(price),
        'old': None,
        'url': url,
        'capacity': capacity,
        'verified': False
    }


def send_telegram(message):
    token = os.environ['TELEGRAM_BOT_TOKEN']
    chat_id = os.environ['TELEGRAM_CHAT_ID']

    try:
        r = requests.post(
            f'https://api.telegram.org/bot{token}/sendMessage',
            json={
                'chat_id': chat_id,
                'text': message
            },
            timeout=25
        )

        if r.status_code != 200 or not r.json().get('ok'):
            raise RuntimeError('Telegram rejected message')

    except (requests.RequestException, ValueError):
        raise RuntimeError('Telegram request failed') from None


def notify(d):
    price = float(d['price'])
    store = urlsplit(d['url']).hostname

    if d['verified']:
        old = float(d['old'])
        discount = round((old - price) / old * 100)

        message = (
            "🔥 VERIFIED MICROWAVE DEAL\n\n"
            f"📦 {d['name']}\n"
            f"📏 Capacity: {d['capacity']:g} L\n"
            "⚡ Inverter technology\n"
            f"💰 Sale price: AED {price:.2f}\n"
            f"🏷 Original price: AED {old:.2f}\n"
            f"📉 Discount: {discount}%\n"
            f"💵 Savings: AED {old-price:.2f}\n"
            f"🏪 Store: {store}\n"
            "✅ Listed as new and in stock\n\n"
            f"🛒 {d['url']}"
        )

    else:
        message = (
            "⚠️ POTENTIAL MICROWAVE DEAL\n\n"
            f"📦 {d['name']}\n"
            f"📏 Advertised capacity: {d['capacity']:g} L\n"
            "⚡ Inverter mentioned in search result\n"
            f"💰 Advertised price: AED {price:.2f}\n"
            f"🏪 Store: {store}\n\n"
            "Please verify the current price, discount, "
            "condition, stock and specifications manually.\n\n"
            f"🛒 {d['url']}"
        )

    send_telegram(message)


def save_state(seen):
    STATE.write_text(
        json.dumps(seen, indent=2),
        encoding='utf-8'
    )


def main():
    seen = (
        json.loads(STATE.read_text())
        if STATE.exists() else {}
    )

    stats = {
        'searched': 0,
        'search_failed': 0,
        'results': 0,
        'accessible': 0,
        'unavailable': 0,
        'verified': 0,
        'potential': 0,
        'sent': 0,
        'duplicates': 0,
        'notification_failed': 0
    }

    for domain in STORES:
        logging.info('Searching %s', domain)

        try:
            results = search(domain)
            stats['searched'] += 1

        except (requests.RequestException, ValueError) as e:
            stats['search_failed'] += 1
            logging.warning(
                'Search failed: %s | %s',
                domain, type(e).__name__
            )
            continue

        stats['results'] += len(results)

        logging.info(
            '%s | Search results: %s',
            domain, len(results)
        )

        visited = set()

        for result in results:
            url = result.get('link', '')

            if not valid_url(url, domain):
                continue

            key = url.split('?')[0].rstrip('/')

            if key in visited:
                continue

            visited.add(key)

            deal, status = inspect(url, domain)

            if status == 'unavailable':
                stats['unavailable'] += 1
            else:
                stats['accessible'] += 1

            if deal:
                stats['verified'] += 1

            elif status in ('unavailable', 'unverified'):
                deal = fallback(result, domain)

                if deal:
                    stats['potential'] += 1

            if not deal:
                continue

            signature = (
                f"{deal['price']}|{deal['verified']}"
            )

            previous = seen.get(key)

            if previous == signature:
                stats['duplicates'] += 1
                continue

            if previous == deal['price'] and deal['verified']:
                stats['duplicates'] += 1
                continue

            try:
                notify(deal)
                seen[key] = signature
                save_state(seen)
                stats['sent'] += 1

                logging.info(
                    'Notification sent: %s',
                    deal['name']
                )

            except RuntimeError:
                stats['notification_failed'] += 1
                logging.warning(
                    'Notification failed for %s',
                    domain
                )

    logging.info(
        'SEARCH SUMMARY: %s',
        json.dumps(stats)
    )

    now = datetime.now(
        timezone(timedelta(hours=4))
    )

    today = now.date().isoformat()

    # Send one summary after the evening search.
    if now.hour >= 20 and seen.get('_summary_date') != today:
        summary = (
            "📊 MICROWAVE TRACKER SUMMARY\n\n"
            f"📅 {today}\n"
            f"🏪 Successful retailer searches: {stats['searched']}/9\n"
            f"❌ Failed searches: {stats['search_failed']}\n"
            f"🔎 Search results: {stats['results']}\n"
            f"🌐 Accessible pages: {stats['accessible']}\n"
            f"🚫 Inaccessible pages: {stats['unavailable']}\n"
            f"✅ Verified deals: {stats['verified']}\n"
            f"⚠️ Potential deals: {stats['potential']}\n"
            f"🔔 New alerts sent: {stats['sent']}\n"
            f"🔁 Duplicate alerts skipped: {stats['duplicates']}\n"
            f"❌ Notification failures: {stats['notification_failed']}\n\n"
            "Criteria: 30L+, inverter, AED 400 or less."
        )

        send_telegram(summary)
        seen['_summary_date'] = today
        save_state(seen)

    if stats['searched'] == 0:
        raise RuntimeError('All retailer searches failed')

    if stats['notification_failed']:
        raise RuntimeError('One or more notifications failed')


if __name__ == '__main__':
    main()
