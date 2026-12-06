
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


# ==========================================
# CONFIGURATION
# ==========================================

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

SEARCH_API = 'https://www.searchapi.io/api/v1/search'

logging.basicConfig(
    level=logging.INFO,
    format='%(levelname)s: %(message)s'
)


# ==========================================
# GOOGLE ORGANIC SEARCH
# ==========================================

def search(domain):
    r = requests.get(
        SEARCH_API,
        params={
            'engine': 'google',
            'q': f'site:{domain} inverter microwave',
            'gl': 'ae',
            'hl': 'en',
            'location': 'United Arab Emirates',
            'api_key': os.environ['SEARCHAPI_KEY']
        },
        timeout=25
    )

    r.raise_for_status()

    data = r.json()

    if data.get('error'):
        raise RuntimeError('SearchAPI returned an error')

    return data.get('organic_results', [])


# ==========================================
# GOOGLE SHOPPING SEARCH
# ==========================================

def search_shopping():
    r = requests.get(
        SEARCH_API,
        params={
            'engine': 'google_shopping',
            'q': 'inverter microwave 30 litres or larger',
            'gl': 'ae',
            'hl': 'en',
            'price_max': str(MAX_PRICE),
            'condition': 'new',
            'is_on_sale': 'true',
            'api_key': os.environ['SEARCHAPI_KEY']
        },
        timeout=40
    )

    r.raise_for_status()

    data = r.json()

    if data.get('error'):
        raise RuntimeError('Shopping API returned an error')

    results = list(data.get('shopping_results', []))
    results.extend(data.get('shopping_ads', []))

    for group in data.get(
        'categorized_shopping_results', []
    ):
        if isinstance(group, dict):
            results.extend(
                group.get('shopping_results', [])
            )

    logging.info(
        'Google Shopping results: %s',
        len(results)
    )

    return results


# ==========================================
# GENERAL UTILITIES
# ==========================================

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
    if not re.search(
        r'\bmicrowave\b', text, re.I
    ):
        return None

    if not re.search(
        r'\binverter\b', text, re.I
    ):
        return None

    if re.search(
        r'\b(?:non[- ]?inverter|not an inverter|without inverter)\b',
        text,
        re.I
    ):
        return None

    capacities = [
        float(x)
        for x in re.findall(
            r'\b(\d+(?:\.\d+)?)\s*(?:litres?|liters?|ltr|l)\b',
            text,
            re.I
        )
    ]

    valid = [
        x for x in capacities
        if MIN_CAPACITY <= x <= 100
    ]

    return max(valid) if valid else None


def valid_url(url, domain):
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ''

        return (
            parsed.scheme == 'https'
            and (
                host == domain
                or host.endswith('.' + domain)
            )
        )

    except (ValueError, TypeError):
        return False


def normalize_price(price):
    return str(Decimal(price).normalize())


# ==========================================
# VERIFIED PRODUCT MATCHING
# ==========================================

def match(product, url):
    name = str(product.get('name', ''))

    description = BeautifulSoup(
        str(product.get('description', '')),
        'html.parser'
    ).get_text(' ')

    capacity = capacity_from_text(
        name + ' ' + description
    )

    if capacity is None:
        return None

    offers = product.get('offers', [])

    if isinstance(offers, dict):
        offers = [offers]

    if not isinstance(offers, list):
        return None

    for o in offers:

        if not isinstance(o, dict):
            continue

        if o.get('priceCurrency') != 'AED':
            continue

        availability = str(
            o.get('availability', '')
        ).split('/')[-1]

        if availability != 'InStock':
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

        if not isinstance(specs, list):
            specs = []

        for s in specs:

            if not isinstance(s, dict):
                continue

            price_type = str(
                s.get('priceType', '')
            ).split('/')[-1]

            if (
                price_type in (
                    'StrikethroughPrice',
                    'ListPrice'
                )
                and s.get('priceCurrency', 'AED') == 'AED'
            ):
                candidate = money(s.get('price'))

                if candidate is not None:
                    old = candidate

        if price is None or old is None:
            continue

        if not (
            0 < price <= MAX_PRICE
            and old > price
        ):
            continue

        return {
            'name': name,
            'price': str(price),
            'old': str(old),
            'url': url,
            'capacity': capacity,
            'verified': True,
            'source': 'retailer',
            'seller': urlsplit(url).hostname
        }

    return None


# ==========================================
# DIRECT RETAILER WEBSITE INSPECTION
# ==========================================

def inspect(url, domain):

    if not valid_url(url, domain):
        return None, 'invalid_url'

    try:
        r = requests.get(
            url,
            timeout=25,
            headers={
                'User-Agent': 'MicrowaveDealTracker/3.0',
                'Accept': 'text/html,application/xhtml+xml',
                'Accept-Language': 'en-AE,en;q=0.9'
            },
            allow_redirects=False
        )

        logging.info(
            '%s | HTTP %s',
            domain,
            r.status_code
        )

        if r.status_code != 200:
            return None, 'unavailable'

    except requests.RequestException as e:

        logging.warning(
            '%s | %s',
            domain,
            type(e).__name__
        )

        return None, 'unavailable'

    soup = BeautifulSoup(r.text, 'html.parser')

    products = 0

    for tag in soup.select(
        'script[type="application/ld+json"]'
    ):

        try:
            data = json.loads(tag.get_text())

        except ValueError:
            continue

        for p in nodes(data):

            types = p.get('@type', [])

            if isinstance(types, str):
                types = [types]

            if not isinstance(types, list):
                continue

            if 'Product' in types:

                products += 1

                deal = match(p, url)

                if deal:
                    return deal, 'verified'

    logging.info(
        '%s | Structured products: %s',
        domain,
        products
    )

    return None, 'unverified'


# ==========================================
# FALLBACK: ORGANIC SEARCH RESULTS
# ==========================================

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
        r'\b(out of stock|sold out|unavailable|'
        r'refurbished|used condition|pre-owned|renewed)\b',
        text,
        re.I
    ):
        return None

    raw_prices = re.findall(
        r'\bAED\s*([\d,]+(?:\.\d{1,2})?)',
        text,
        re.I
    )

    prices = {
        money(x)
        for x in raw_prices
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
        'verified': False,
        'source': 'organic',
        'seller': domain
    }


# ==========================================
# GOOGLE SHOPPING PRODUCT MATCHING
# ==========================================

def shopping_match(item):

    if not isinstance(item, dict):
        return None

    name = str(item.get('title', ''))
    snippet = str(item.get('snippet', ''))

    seller = str(
        item.get('seller')
        or item.get('source')
        or 'Unknown retailer'
    )

    text = name + ' ' + snippet

    capacity = capacity_from_text(text)

    if capacity is None:
        return None

    condition = (
        str(item.get('condition', ''))
        + ' '
        + str(item.get('durability', ''))
    )

    if re.search(
        r'\b(used|refurbished|pre-owned|renewed|'
        r'out of stock|sold out)\b',
        text + ' ' + condition,
        re.I
    ):
        return None

    if item.get('installment'):
        return None

    price_text = str(item.get('price', ''))

    if not re.search(
        r'AED|د\.?\s*إ|د\.?\s*ا',
        price_text,
        re.I
    ):
        return None

    price = money(item.get('extracted_price'))

    if price is None:
        found = re.search(
            r'([\d,]+(?:\.\d{1,2})?)',
            price_text
        )

        if found:
            price = money(found.group(1))

    old = money(
        item.get('extracted_original_price')
    )

    if price is None:
        return None

    if not (0 < price <= MAX_PRICE):
        return None

    url = (
        item.get('link')
        or item.get('product_link')
        or item.get('offers_link')
        or ''
    )

    try:
        parsed = urlsplit(url)

        if (
            parsed.scheme != 'https'
            or not parsed.hostname
        ):
            return None

    except (ValueError, TypeError):
        return None

    return {
        'name': name,
        'price': str(price),
        'old': (
            str(old)
            if old is not None and old > price
            else None
        ),
        'url': url,
        'capacity': capacity,
        'seller': seller,
        'product_id': item.get('product_id', ''),
        'verified': False,
        'source': 'shopping'
    }


# ==========================================
# TELEGRAM MESSAGING
# ==========================================

def send_telegram(message):

    token = os.environ['TELEGRAM_BOT_TOKEN']
    chat_id = os.environ['TELEGRAM_CHAT_ID']

    try:
        r = requests.post(
            f'https://api.telegram.org/bot{token}/sendMessage',
            json={
                'chat_id': chat_id,
                'text': message[:4096]
            },
            timeout=25
        )

        if (
            r.status_code != 200
            or not r.json().get('ok')
        ):
            raise RuntimeError(
                'Telegram rejected message'
            )

    except (requests.RequestException, ValueError):
        raise RuntimeError(
            'Telegram request failed'
        ) from None


# ==========================================
# DEAL NOTIFICATIONS
# ==========================================

def notify(d):

    price = float(d['price'])
    seller = d.get('seller', 'Unknown retailer')

    if d['verified']:
        heading = '🔥 VERIFIED MICROWAVE DEAL'

    elif d.get('source') == 'shopping':
        heading = '🛍 GOOGLE SHOPPING - POTENTIAL DEAL'

    else:
        heading = '⚠️ POTENTIAL MICROWAVE DEAL'

    message = (
        f"{heading}\n\n"
        f"📦 Product: {d['name']}\n"
        f"📏 Capacity: {d['capacity']:g} L\n"
        "⚡ Inverter mentioned in listing\n"
        f"💰 Price: AED {price:.2f}\n"
        f"🏪 Seller: {seller}\n"
    )

    if d.get('old'):

        old = float(d['old'])

        discount = round(
            (old - price) / old * 100
        )

        message += (
            f"🏷 Original price: AED {old:.2f}\n"
            f"📉 Discount: {discount}%\n"
            f"💵 Savings: AED {old-price:.2f}\n"
        )

    else:
        message += (
            "🏷 Discount not independently confirmed\n"
        )

    if d['verified']:
        message += (
            "✅ Listed as new and in stock\n"
        )

    else:
        message += (
            "\n⚠️ Verify current price, stock, "
            "condition, discount and specifications "
            "before purchasing.\n"
        )

    message += (
        f"\n🛒 Listing:\n{d['url']}"
    )

    send_telegram(message)


# ==========================================
# SAVE DEAL HISTORY
# ==========================================

def save_state(seen):

    temporary = STATE.with_suffix('.tmp')

    temporary.write_text(
        json.dumps(seen, indent=2),
        encoding='utf-8'
    )

    temporary.replace(STATE)


# ==========================================
# DUPLICATE NOTIFICATION PREVENTION
# ==========================================

def process_deal(deal, key, seen, stats):

    price = normalize_price(deal['price'])

    signature = (
        f"{price}|{deal['verified']}"
    )

    previous = seen.get(key)

    if previous == signature:
        stats['duplicates'] += 1
        return False

    # Do not downgrade a previously verified deal
    # into a potential deal at the same price.

    if (
        previous == f"{price}|True"
        and not deal['verified']
    ):
        stats['duplicates'] += 1
        return False

    # Support deal history from earlier versions.

    if isinstance(previous, str):

        previous_price = money(
            previous.split('|')[0]
        )

        if (
            previous_price is not None
            and previous_price == money(deal['price'])
            and '|' not in previous
        ):
            stats['duplicates'] += 1
            return False

    try:
        notify(deal)

        seen[key] = signature
        save_state(seen)

        stats['sent'] += 1

        logging.info(
            'Notification sent: %s',
            deal['name']
        )

        return True

    except RuntimeError:

        stats['notification_failed'] += 1

        logging.warning(
            'Telegram notification failed'
        )

        return False


# ==========================================
# PROCESS GOOGLE SHOPPING RESULTS
# ==========================================

def process_shopping(seen, stats):

    try:
        results = search_shopping()

    except (
        requests.RequestException,
        ValueError,
        RuntimeError
    ) as e:

        stats['shopping_failed'] += 1

        logging.warning(
            'Shopping search failed: %s',
            type(e).__name__
        )

        return

    stats['shopping_results'] = len(results)

    for item in results:

        deal = shopping_match(item)

        if not deal:
            continue

        stats['shopping_matches'] += 1

        identity = (
            str(deal.get('product_id') or '')
            or deal['name'].lower().strip()
        )

        key = (
            'shopping:'
            + identity
            + ':'
            + deal['seller'].lower().strip()
        )

        sent = process_deal(
            deal,
            key,
            seen,
            stats
        )

        if sent:
            stats['shopping_sent'] += 1


# ==========================================
# EVENING TELEGRAM SUMMARY
# ==========================================

def send_summary(seen, stats):

    now = datetime.now(
        timezone(timedelta(hours=4))
    )

    today = now.date().isoformat()

    if now.hour < 20:
        return

    if seen.get('_summary_date') == today:
        return

    summary = (
        "📊 MICROWAVE TRACKER - EVENING SUMMARY\n\n"
        f"📅 Date: {today}\n"
        f"🏪 Retailer searches: {stats['searched']}/9\n"
        f"❌ Failed retailer searches: {stats['search_failed']}\n"
        f"🔎 Organic results: {stats['results']}\n"
        f"⏭ Invalid URLs skipped: {stats['invalid_urls']}\n"
        f"🔁 Duplicate URLs skipped: {stats['duplicate_urls']}\n"
        f"🌐 Accessible pages: {stats['accessible']}\n"
        f"🚫 Inaccessible pages: {stats['unavailable']}\n"
        f"🛍 Shopping results: {stats['shopping_results']}\n"
        f"🎯 Shopping matches: {stats['shopping_matches']}\n"
        f"❌ Shopping failures: {stats['shopping_failed']}\n"
        f"✅ Verified deals: {stats['verified']}\n"
        f"⚠️ Organic potential deals: {stats['potential']}\n"
        f"🔔 New alerts sent: {stats['sent']}\n"
        f"🔕 Duplicate alerts skipped: {stats['duplicates']}\n"
        f"❌ Notification failures: {stats['notification_failed']}\n\n"
        "Search criteria:\n"
        f"• Capacity: {MIN_CAPACITY}L or larger\n"
        "• Inverter technology\n"
        f"• Maximum price: AED {MAX_PRICE}\n"
        "• Discounted, new and in stock\n\n"
        "Next scheduled search: 8 AM UAE time."
    )

    send_telegram(summary)

    seen['_summary_date'] = today

    save_state(seen)


# ==========================================
# MAIN TRACKER
# ==========================================

def main():

    required_secrets = [
        'SEARCHAPI_KEY',
        'TELEGRAM_BOT_TOKEN',
        'TELEGRAM_CHAT_ID'
    ]

    for secret in required_secrets:

        if not os.getenv(secret):
            raise RuntimeError(
                f'Missing required secret: {secret}'
            )

    seen = (
        json.loads(
            STATE.read_text(encoding='utf-8')
        )
        if STATE.exists()
        else {}
    )

    if not isinstance(seen, dict):
        raise RuntimeError(
            'seen.json must contain a JSON object'
        )

    stats = {
        'searched': 0,
        'search_failed': 0,
        'results': 0,
        'invalid_urls': 0,
        'duplicate_urls': 0,
        'accessible': 0,
        'unavailable': 0,
        'verified': 0,
        'potential': 0,
        'sent': 0,
        'duplicates': 0,
        'notification_failed': 0,
        'shopping_results': 0,
        'shopping_matches': 0,
        'shopping_sent': 0,
        'shopping_failed': 0
    }

    logging.info(
        'Starting Microwave Tracker Version 3'
    )

    logging.info(
        'Criteria: %sL+, inverter, AED %s maximum',
        MIN_CAPACITY,
        MAX_PRICE
    )

    # Search all nine retailers.

    for domain in STORES:

        logging.info(
            'Searching %s',
            domain
        )

        try:
            results = search(domain)

            stats['searched'] += 1

        except (
            requests.RequestException,
            ValueError,
            RuntimeError
        ) as e:

            stats['search_failed'] += 1

            logging.warning(
                'Search failed: %s | %s',
                domain,
                type(e).__name__
            )

            continue

        stats['results'] += len(results)

        logging.info(
            '%s | Search results: %s',
            domain,
            len(results)
        )

        visited = set()

        for result in results:

            if not isinstance(result, dict):
                continue

            url = result.get('link', '')

            if not valid_url(url, domain):

                stats['invalid_urls'] += 1

                try:
                    actual_host = (
                        urlsplit(url).hostname
                        or 'Missing'
                    )
                except (ValueError, TypeError):
                    actual_host = 'Invalid'

                logging.info(
                    'Skipped URL | Expected: %s | Actual: %s',
                    domain,
                    actual_host
                )

                continue

            key = url.split('?')[0].rstrip('/')

            if key in visited:

                stats['duplicate_urls'] += 1

                logging.info(
                    'Duplicate search result: %s',
                    domain
                )

                continue

            visited.add(key)

            deal, status = inspect(url, domain)

            if status == 'unavailable':
                stats['unavailable'] += 1

            elif status in ('verified', 'unverified'):
                stats['accessible'] += 1

            if deal:

                stats['verified'] += 1

            elif status in (
                'unavailable',
                'unverified'
            ):

                deal = fallback(result, domain)

                if deal:
                    stats['potential'] += 1

            if not deal:
                continue

            process_deal(
                deal,
                key,
                seen,
                stats
            )

    # Additional Google Shopping search.

    logging.info(
        'Starting Google Shopping search'
    )

    process_shopping(seen, stats)

    # Record final statistics in GitHub logs.

    logging.info(
        'SEARCH SUMMARY: %s',
        json.dumps(stats)
    )

    # Send the evening Telegram summary.

    send_summary(seen, stats)

    # Ensure the state file exists.

    save_state(seen)

    # Report critical failures to GitHub Actions.

    if (
        stats['searched'] == 0
        and stats['shopping_failed']
    ):
        raise RuntimeError(
            'All search methods failed'
        )

    if stats['notification_failed']:
        raise RuntimeError(
            'One or more Telegram notifications failed'
        )

    logging.info(
        'Microwave tracker completed'
    )


if __name__ == '__main__':
    main()
