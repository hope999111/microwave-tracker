
import os
import re
import json
import logging

from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone, timedelta

import requests
from bs4 import BeautifulSoup


# ==========================================
# CONFIGURATION
# ==========================================

VERSION = '4.0'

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

MAX_PRICE = 400
MIN_CAPACITY = 30
MAX_MODEL_SEARCHES = 3

STATE = Path('seen.json')

SEARCH_API = 'https://www.searchapi.io/api/v1/search'

logging.basicConfig(
    level=logging.INFO,
    format='%(levelname)s: %(message)s'
)


# ==========================================
# SEARCH API
# ==========================================

def api_search(engine, query, **extra):

    params = {
        'engine': engine,
        'q': query,
        'gl': 'ae',
        'hl': 'en',
        'api_key': os.environ['SEARCHAPI_KEY']
    }

    params.update(extra)

    try:
        response = requests.get(
            SEARCH_API,
            params=params,
            timeout=35
        )

        if response.status_code != 200:
            raise RuntimeError(
                f'SearchAPI HTTP {response.status_code}'
            )

        data = response.json()

        if data.get('error'):
            raise RuntimeError('SearchAPI returned an error')

        return data

    except requests.RequestException:
        raise RuntimeError('SearchAPI connection failed') from None


def search(domain):

    data = api_search(
        'google',
        f'site:{domain} inverter microwave',
        location='United Arab Emirates'
    )

    return data.get('organic_results', [])


def search_shopping():

    data = api_search(
        'google_shopping',
        'microwave oven 30L 32L 34L 40L 42L inverter',
        price_max=str(MAX_PRICE),
        condition='new'
    )

    results = list(
        data.get('shopping_results') or []
    )

    results.extend(
        data.get('shopping_ads') or []
    )

    for group in data.get(
        'categorized_shopping_results'
    ) or []:

        if isinstance(group, dict):
            results.extend(
                group.get('shopping_results') or []
            )

    return results


# ==========================================
# TEXT AND PRICE UTILITIES
# ==========================================

def plain_text(value):

    if value is None:
        return ''

    if isinstance(value, (dict, list)):
        value = json.dumps(
            value,
            ensure_ascii=False
        )

    return BeautifulSoup(
        str(value),
        'html.parser'
    ).get_text(' ', strip=True)


def money(value):

    try:
        result = Decimal(
            str(value).replace(',', '')
        )

        return result if result.is_finite() else None

    except (
        InvalidOperation,
        TypeError,
        ValueError
    ):
        return None


def capacities(text):

    return [
        float(value)
        for value in re.findall(
            r'\b(\d+(?:\.\d+)?)\s*'
            r'(?:litres?|liters?|ltrs?|l)\b',
            text,
            re.I
        )
    ]


def get_capacity(text):

    values = capacities(text)

    # Conflicting capacities are ambiguous.
    unique = set(values)

    if len(unique) != 1:
        return None

    capacity = values[0]

    return capacity if capacity >= MIN_CAPACITY else None


def inverter_status(text):

    if re.search(
        r'\b(?:non[- ]?inverter|without inverter|'
        r'not an inverter|no inverter)\b',
        text,
        re.I
    ):
        return 'negative'

    if re.search(
        r'\binverter\b',
        text,
        re.I
    ):
        return 'positive'

    return 'unknown'


def unwanted_product(text):

    return bool(re.search(
        r'\b(?:refurbished|pre-owned|renewed|'
        r'used condition|second-hand|'
        r'out of stock|sold out)\b',
        text,
        re.I
    ))


def is_microwave(text):

    return bool(re.search(
        r'\bmicrowave\b',
        text,
        re.I
    ))


def extract_price(text):

    patterns = [
        r'\bAED\s*([\d,]+(?:\.\d{1,2})?)',
        r'([\d,]+(?:\.\d{1,2})?)\s*AED\b',
        r'د\.?\s*إ\.?\s*([\d,]+(?:\.\d{1,2})?)'
    ]

    values = set()

    for pattern in patterns:

        for value in re.findall(
            pattern,
            text,
            re.I
        ):

            price = money(value)

            if price is not None:
                values.add(price)

    # Avoid guessing when multiple prices appear.
    if len(values) != 1:
        return None

    return values.pop()


# ==========================================
# SAFE URL HANDLING
# ==========================================

def valid_url(url, domain=None):

    try:
        parsed = urlsplit(url)

        if (
            parsed.scheme != 'https'
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return False

        if domain is None:
            return True

        host = parsed.hostname.lower()

        return (
            host == domain
            or host.endswith('.' + domain)
        )

    except (TypeError, ValueError):
        return False


def decode_google_url(url):

    if not valid_url(url):
        return ''

    parsed = urlsplit(url)

    if parsed.hostname not in (
        'google.com',
        'www.google.com',
        'google.ae',
        'www.google.ae'
    ):
        return url

    if parsed.path != '/url':
        return url

    params = parse_qs(parsed.query)

    for key in ('url', 'q'):

        for target in params.get(key, []):

            if valid_url(target):
                return target

    return url


def retailer_url(result, domain):

    for field in (
        'link',
        'url',
        'destination',
        'redirect_link'
    ):

        raw = result.get(field)

        if not isinstance(raw, str):
            continue

        url = decode_google_url(raw)

        if valid_url(url, domain):
            return url

    return ''


def known_retailer(url):

    for domain in STORES:

        if valid_url(url, domain):
            return domain

    return None


# ==========================================
# STRUCTURED PRODUCT EXTRACTION
# ==========================================

def nodes(value):

    if isinstance(value, dict):

        yield value

        for child in value.values():
            yield from nodes(child)

    elif isinstance(value, list):

        for child in value:
            yield from nodes(child)


def product_text(product):

    return ' '.join([
        plain_text(product.get('name')),
        plain_text(product.get('description')),
        plain_text(product.get('additionalProperty')),
        plain_text(product.get('model')),
        plain_text(product.get('mpn'))
    ])


def product_candidates(product, url):

    name = plain_text(product.get('name'))

    text = product_text(product)

    if not is_microwave(name):
        return []

    if unwanted_product(text):
        return []

    capacity = (
        get_capacity(name)
        or get_capacity(text)
    )

    if capacity is None:
        return []

    if inverter_status(text) == 'negative':
        return []

    offers = product.get('offers') or []

    if isinstance(offers, dict):
        offers = [offers]

    if not isinstance(offers, list):
        return []

    candidates = []

    for offer in offers:

        if not isinstance(offer, dict):
            continue

        if offer.get('priceCurrency') != 'AED':
            continue

        price = money(offer.get('price'))

        if price is None:
            continue

        if not 0 < price <= MAX_PRICE:
            continue

        availability = str(
            offer.get('availability', '')
        ).split('/')[-1]

        if availability in (
            'OutOfStock',
            'SoldOut',
            'Discontinued',
            'PreOrder',
            'BackOrder'
        ):
            continue

        condition = str(
            offer.get(
                'itemCondition',
                product.get('itemCondition', '')
            )
        ).split('/')[-1]

        if condition in (
            'UsedCondition',
            'RefurbishedCondition',
            'DamagedCondition'
        ):
            continue

        old = money(
            offer.get('originalPrice')
            or offer.get('listPrice')
            or product.get('originalPrice')
        )

        specs = offer.get(
            'priceSpecification'
        ) or []

        if isinstance(specs, dict):
            specs = [specs]

        if isinstance(specs, list):

            for spec in specs:

                if not isinstance(spec, dict):
                    continue

                price_type = str(
                    spec.get('priceType', '')
                ).split('/')[-1]

                if (
                    price_type in (
                        'StrikethroughPrice',
                        'ListPrice'
                    )
                    and spec.get(
                        'priceCurrency', 'AED'
                    ) == 'AED'
                ):

                    original = money(
                        spec.get('price')
                    )

                    if original is not None:
                        old = original

        discounted = (
            old is not None
            and old > price
        )

        inverter = inverter_status(text)

        candidates.append({
            'name': name,
            'price': str(price),
            'old': str(old) if discounted else None,
            'capacity': capacity,
            'url': url,
            'seller': urlsplit(url).hostname,
            'source': 'retailer',
            'model': plain_text(
                product.get('mpn')
                or product.get('model')
            ),
            'inverter': inverter,
            'stock_confirmed': availability == 'InStock',
            'new_confirmed': condition == 'NewCondition',
            'discount_confirmed': discounted,
            'evidence': url,
            'verified': (
                inverter == 'positive'
                and availability == 'InStock'
                and condition == 'NewCondition'
                and discounted
            )
        })

    return candidates


# ==========================================
# RETAILER PAGE INSPECTION
# ==========================================

def inspect(url, domain):

    if not valid_url(url, domain):
        return [], 'invalid'

    try:

        response = requests.get(
            url,
            timeout=20,
            headers={
                'User-Agent': 'MicrowaveDealTracker/4.0',
                'Accept': 'text/html,application/xhtml+xml',
                'Accept-Language': 'en-AE,en;q=0.9'
            },
            allow_redirects=False
        )

        logging.info(
            '%s | HTTP %s',
            domain,
            response.status_code
        )

        if response.status_code != 200:
            return [], 'unavailable'

    except requests.RequestException as error:

        logging.warning(
            '%s | %s',
            domain,
            type(error).__name__
        )

        return [], 'unavailable'

    soup = BeautifulSoup(
        response.text,
        'html.parser'
    )

    candidates = []
    products = 0

    for tag in soup.select(
        'script[type="application/ld+json"]'
    ):

        try:
            data = json.loads(tag.get_text())

        except ValueError:
            continue

        for product in nodes(data):

            types = product.get('@type') or []

            if isinstance(types, str):
                types = [types]

            if not isinstance(types, list):
                continue

            if 'Product' not in types:
                continue

            products += 1

            candidates.extend(
                product_candidates(product, url)
            )

    logging.info(
        '%s | Structured products: %s | Candidates: %s',
        domain,
        products,
        len(candidates)
    )

    return candidates, 'accessible'


# ==========================================
# ORGANIC SEARCH FALLBACK
# ==========================================

def organic_candidate(result, url, domain):

    name = plain_text(result.get('title'))

    text = ' '.join([
        name,
        plain_text(result.get('snippet')),
        plain_text(result.get('description')),
        plain_text(result.get('rich_snippet'))
    ])

    if not is_microwave(name):
        return None

    if unwanted_product(text):
        return None

    capacity = (
        get_capacity(name)
        or get_capacity(text)
    )

    if capacity is None:
        return None

    price = extract_price(text)

    if price is None or not 0 < price <= MAX_PRICE:
        return None

    inverter = inverter_status(text)

    if inverter == 'negative':
        return None

    return {
        'name': name,
        'price': str(price),
        'old': None,
        'capacity': capacity,
        'url': url,
        'seller': domain,
        'source': 'organic',
        'model': '',
        'inverter': inverter,
        'stock_confirmed': False,
        'new_confirmed': False,
        'discount_confirmed': False,
        'evidence': url,
        'verified': False
    }


# ==========================================
# GOOGLE SHOPPING MATCHING
# ==========================================

def shopping_candidate(item):

    name = plain_text(item.get('title'))

    text = ' '.join([
        name,
        plain_text(item.get('snippet')),
        plain_text(item.get('description')),
        plain_text(item.get('extensions')),
        plain_text(item.get('condition'))
    ])

    seller = plain_text(
        item.get('seller')
        or item.get('source')
        or 'Unknown retailer'
    )

    logging.info(
        'Shopping listing | %s | %s | %s',
        name[:180],
        item.get('price'),
        seller
    )

    if not is_microwave(name):
        return None, 'not_microwave'

    if unwanted_product(text):
        return None, 'used_or_unavailable'

    if item.get('installment'):
        return None, 'installment'

    price_text = plain_text(item.get('price'))

    if not re.search(
        r'AED|د\.?\s*إ',
        price_text,
        re.I
    ):
        return None, 'currency_unconfirmed'

    price = money(item.get('extracted_price'))

    if price is None:
        price = extract_price(price_text)

    if price is None:
        return None, 'price_missing'

    if not 0 < price <= MAX_PRICE:
        return None, 'price_over_budget'

    capacity = (
        get_capacity(name)
        or get_capacity(text)
    )

    if capacity is None:
        return None, 'capacity_unconfirmed'

    inverter = inverter_status(text)

    if inverter == 'negative':
        return None, 'non_inverter'

    url = ''

    for field in (
        'link',
        'product_link',
        'offers_link'
    ):

        value = item.get(field)

        if not isinstance(value, str):
            continue

        decoded = decode_google_url(value)

        if valid_url(decoded):
            url = decoded
            break

    if not url:
        return None, 'link_missing'

    old = money(
        item.get('extracted_original_price')
    )

    discounted = (
        old is not None
        and old > price
    )

    return {
        'name': name,
        'price': str(price),
        'old': str(old) if discounted else None,
        'capacity': capacity,
        'url': url,
        'seller': seller,
        'source': 'shopping',
        'product_id': item.get('product_id'),
        'model': plain_text(item.get('model')),
        'inverter': inverter,
        'stock_confirmed': False,
        'new_confirmed': False,
        'discount_confirmed': discounted,
        'evidence': url,
        'verified': False
    }, 'candidate'


# ==========================================
# EXACT MODEL IDENTIFICATION
# ==========================================

def extract_model(deal):

    explicit = str(
        deal.get('model') or ''
    ).strip()

    if re.fullmatch(
        r'[A-Za-z0-9][A-Za-z0-9._/-]{4,39}',
        explicit
    ):

        if (
            re.search(r'[A-Za-z]', explicit)
            and re.search(r'\d', explicit)
        ):
            return explicit.upper()

    name = deal['name']

    tokens = re.findall(
        r'\b[A-Za-z0-9][A-Za-z0-9._/-]{4,39}\b',
        name
    )

    for token in tokens:

        if not re.search(r'[A-Za-z]', token):
            continue

        if not re.search(r'\d', token):
            continue

        if re.fullmatch(
            r'\d+(?:L|W|V|HZ|CM|MM|KG)',
            token,
            re.I
        ):
            continue

        if re.fullmatch(
            r'\d+(?:\.\d+)?',
            token
        ):
            continue

        if len(token) >= 6:
            return token.upper()

    return ''


# ==========================================
# MODEL-SPECIFIC INVERTER VERIFICATION
# ==========================================

def verify_model(deal, cache, stats):

    if deal['inverter'] == 'positive':
        return True

    model = extract_model(deal)

    if not model:

        logging.info(
            'Model not identified: %s',
            deal['name']
        )

        stats['model_missing'] += 1

        return False

    if model in cache:

        evidence = cache[model]

    else:

        if stats['model_searches'] >= MAX_MODEL_SEARCHES:

            stats['model_budget_skipped'] += 1

            return False

        stats['model_searches'] += 1

        logging.info(
            'Checking exact model: %s',
            model
        )

        try:

            data = api_search(
                'google',
                f'"{model}" microwave inverter specifications'
            )

        except (RuntimeError, ValueError):

            stats['model_search_failed'] += 1

            return False

        evidence = None
        positive = []
        negative = False

        pattern = (
            r'(?<![A-Za-z0-9])'
            + re.escape(model)
            + r'(?![A-Za-z0-9])'
        )

        for result in data.get(
            'organic_results', []
        ):

            if not isinstance(result, dict):
                continue

            title = plain_text(
                result.get('title')
            )

            snippet = plain_text(
                result.get('snippet')
            )

            text = title + ' ' + snippet

            if not re.search(
                pattern,
                text,
                re.I
            ):
                continue

            if not is_microwave(text):
                continue

            status = inverter_status(text)

            if status == 'negative':
                negative = True

            if status != 'positive':
                continue

            url = decode_google_url(
                result.get('link') or ''
            )

            if not valid_url(url):
                continue

            positive.append(url)

        if positive and not negative:
            evidence = positive[0]

        cache[model] = evidence

    if not evidence:
        return False

    # Search snippets are supporting evidence,
    # not definitive manufacturer verification.

    deal['inverter'] = 'positive'
    deal['model'] = model
    deal['evidence'] = evidence
    deal['source'] = 'model_search'
    deal['verified'] = False

    stats['model_matches'] += 1

    return True


# ==========================================
# TELEGRAM NOTIFICATIONS
# ==========================================

def send_telegram(message):

    token = os.environ['TELEGRAM_BOT_TOKEN']

    chat_id = os.environ['TELEGRAM_CHAT_ID']

    try:

        response = requests.post(
            f'https://api.telegram.org/bot{token}/sendMessage',
            json={
                'chat_id': chat_id,
                'text': message[:4096]
            },
            timeout=25
        )

        if (
            response.status_code != 200
            or not response.json().get('ok')
        ):
            raise RuntimeError(
                'Telegram rejected notification'
            )

    except (requests.RequestException, ValueError):

        raise RuntimeError(
            'Telegram request failed'
        ) from None


def notify(deal):

    price = float(deal['price'])

    heading = (
        '🔥 VERIFIED MICROWAVE DEAL'
        if deal['verified']
        else '⚠️ POTENTIAL MICROWAVE DEAL'
    )

    message = (
        f"{heading}\n\n"
        f"📦 {deal['name']}\n"
        f"📏 Capacity: {deal['capacity']:g} L\n"
        "⚡ Inverter evidence found\n"
        f"💰 Price: AED {price:.2f}\n"
        f"🏪 Seller: {deal['seller']}\n"
    )

    model = extract_model(deal)

    if model:
        message += f"🔢 Model: {model}\n"

    if deal.get('old'):

        old = float(deal['old'])

        discount = round(
            (old - price) / old * 100
        )

        message += (
            f"🏷 Original price: AED {old:.2f}\n"
            f"📉 Advertised discount: {discount}%\n"
            f"💵 Savings: AED {old-price:.2f}\n"
        )

    else:

        message += (
            "🏷 Discount not confirmed\n"
        )

    if deal['verified']:

        message += (
            "✅ Retailer lists product as new and in stock\n"
        )

    else:

        message += (
            "\n⚠️ Verify inverter specifications, "
            "current price, discount, stock and "
            "condition before buying.\n"
        )

    message += (
        f"\n🛒 Product listing:\n{deal['url']}"
    )

    evidence = deal.get('evidence')

    if evidence and evidence != deal['url']:

        message += (
            f"\n\n📄 Inverter evidence:\n{evidence}"
        )

    send_telegram(message)


# ==========================================
# HISTORY AND DUPLICATE PREVENTION
# ==========================================

def save_state(seen):

    temporary = STATE.with_suffix('.tmp')

    temporary.write_text(
        json.dumps(
            seen,
            indent=2,
            ensure_ascii=False
        ),
        encoding='utf-8'
    )

    temporary.replace(STATE)


def deal_key(deal):

    model = extract_model(deal)

    domain = known_retailer(deal['url'])

    seller = (
        domain
        or deal['seller'].lower().strip()
    )

    if model:
        return f'model:{model}:{seller}'

    product_id = deal.get('product_id')

    if product_id:
        return f'product:{product_id}:{seller}'

    return deal['url'].split('?')[0].rstrip('/')


def process_deal(deal, seen, stats):

    if deal['inverter'] != 'positive':
        return

    key = deal_key(deal)

    price = str(
        Decimal(deal['price']).normalize()
    )

    signature = (
        f"{price}|{deal['verified']}"
    )

    previous = seen.get(key)

    old_key = deal['url'].split('?')[0].rstrip('/')

    if previous is None:
        previous = seen.get(old_key)

    if isinstance(previous, str):

        previous_price = money(
            previous.split('|')[0]
        )

        if previous_price == money(price):

            if (
                previous.endswith('|True')
                or not deal['verified']
                or '|' not in previous
            ):

                stats['duplicates'] += 1

                return

    try:

        notify(deal)

        seen[key] = signature

        save_state(seen)

        stats['sent'] += 1

        logging.info(
            'Telegram alert sent: %s',
            deal['name']
        )

    except RuntimeError:

        stats['notification_failed'] += 1

        logging.warning(
            'Telegram notification failed'
        )


# ==========================================
# EVENING SUMMARY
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

    message = (
        "📊 MICROWAVE TRACKER V4\n"
        "Evening search summary\n\n"
        f"📅 {today}\n"
        f"🏪 Retailer searches: {stats['searched']}/9\n"
        f"🔎 Organic results: {stats['organic_results']}\n"
        f"🛍 Shopping results: {stats['shopping_results']}\n"
        f"🔗 Recovered URLs: {stats['recovered_urls']}\n"
        f"⏭ Skipped URLs: {stats['invalid_urls']}\n"
        f"🌐 Accessible pages: {stats['accessible']}\n"
        f"🚫 Unavailable pages: {stats['unavailable']}\n"
        f"🔢 Model searches: {stats['model_searches']}/3\n"
        f"⚡ Model evidence found: {stats['model_matches']}\n"
        f"✅ Verified deals: {stats['verified']}\n"
        f"⚠️ Potential deals: {stats['potential']}\n"
        f"🔔 New alerts: {stats['sent']}\n"
        f"🔕 Duplicates skipped: {stats['duplicates']}\n"
        f"❌ Search failures: {stats['search_failed']}\n"
        f"❌ Shopping failures: {stats['shopping_failed']}\n"
        f"❌ Notification failures: {stats['notification_failed']}\n\n"
        "Criteria: 30L+, inverter, AED 400 maximum.\n"
        "Next scheduled search: 8 AM UAE time."
    )

    send_telegram(message)

    seen['_summary_date'] = today

    save_state(seen)


# ==========================================
# MAIN TRACKER
# ==========================================

def main():

    for secret in (
        'SEARCHAPI_KEY',
        'TELEGRAM_BOT_TOKEN',
        'TELEGRAM_CHAT_ID'
    ):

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
        raise RuntimeError('Invalid seen.json')

    stats = {
        'searched': 0,
        'search_failed': 0,
        'organic_results': 0,
        'shopping_results': 0,
        'shopping_failed': 0,
        'invalid_urls': 0,
        'recovered_urls': 0,
        'duplicate_urls': 0,
        'accessible': 0,
        'unavailable': 0,
        'model_searches': 0,
        'model_search_failed': 0,
        'model_matches': 0,
        'model_missing': 0,
        'model_budget_skipped': 0,
        'verified': 0,
        'potential': 0,
        'sent': 0,
        'duplicates': 0,
        'notification_failed': 0
    }

    candidates = []

    inspected = {}

    model_cache = {}

    rejection_reasons = {}

    logging.info(
        'Starting Microwave Tracker Version %s',
        VERSION
    )

    # --------------------------------------
    # ORGANIC RETAILER SEARCHES
    # --------------------------------------

    for domain in STORES:

        logging.info(
            'Searching %s',
            domain
        )

        try:

            results = search(domain)

            stats['searched'] += 1

        except (RuntimeError, ValueError) as error:

            stats['search_failed'] += 1

            logging.warning(
                'Search failed: %s | %s',
                domain,
                type(error).__name__
            )

            continue

        stats['organic_results'] += len(results)

        logging.info(
            '%s | Search results: %s',
            domain,
            len(results)
        )

        for result in results:

            if not isinstance(result, dict):
                continue

            raw = result.get('link') or ''

            url = retailer_url(
                result,
                domain
            )

            if not url:

                stats['invalid_urls'] += 1

                try:
                    parsed = urlsplit(raw)

                    logging.info(
                        'Skipped URL | %s | %s%s',
                        domain,
                        parsed.hostname,
                        parsed.path[:120]
                    )

                except ValueError:
                    pass

                continue

            if url != raw:

                stats['recovered_urls'] += 1

            key = url.split('#')[0]

            if key in inspected:

                stats['duplicate_urls'] += 1

                continue

            found, status = inspect(
                url,
                domain
            )

            inspected[key] = (found, status)

            if status == 'accessible':

                stats['accessible'] += 1

            elif status == 'unavailable':

                stats['unavailable'] += 1

            if found:

                candidates.extend(found)

            else:

                fallback = organic_candidate(
                    result,
                    url,
                    domain
                )

                if fallback:

                    candidates.append(fallback)

    # --------------------------------------
    # GOOGLE SHOPPING
    # --------------------------------------

    logging.info(
        'Starting Google Shopping search'
    )

    try:

        results = search_shopping()

        stats['shopping_results'] = len(results)

        logging.info(
            'Google Shopping results: %s',
            len(results)
        )

        for item in results:

            if not isinstance(item, dict):
                continue

            deal, reason = shopping_candidate(item)

            if deal is None:

                rejection_reasons[reason] = (
                    rejection_reasons.get(reason, 0) + 1
                )

                logging.info(
                    'Shopping rejected: %s',
                    reason
                )

                continue

            # If Shopping provides a known retailer
            # URL, inspect its own product data.

            domain = known_retailer(
                deal['url']
            )

            if domain:

                key = deal['url'].split('#')[0]

                if key in inspected:

                    found, status = inspected[key]

                else:

                    found, status = inspect(
                        deal['url'],
                        domain
                    )

                    inspected[key] = (found, status)

                    if status == 'accessible':

                        stats['accessible'] += 1

                    elif status == 'unavailable':

                        stats['unavailable'] += 1

                if found:

                    candidates.extend(found)

                    continue

            candidates.append(deal)

    except (RuntimeError, ValueError):

        stats['shopping_failed'] += 1

        logging.warning(
            'Google Shopping search failed'
        )

    # --------------------------------------
    # PRIORITIZE CANDIDATES
    # --------------------------------------

    # Confirmed deals first, followed by lower
    # prices. Model searches are limited to three.

    candidates.sort(
        key=lambda deal: (
            not deal['verified'],
            deal['inverter'] != 'positive',
            not deal['discount_confirmed'],
            Decimal(deal['price'])
        )
    )

    logging.info(
        'Price and capacity candidates: %s',
        len(candidates)
    )

    processed = set()

    for deal in candidates:

        key = (
            deal_key(deal),
            str(Decimal(deal['price']).normalize())
        )

        if key in processed:
            continue

        if deal['inverter'] == 'negative':
            continue

        if deal['inverter'] == 'unknown':

            if not verify_model(
                deal,
                model_cache,
                stats
            ):

                logging.info(
                    'Inverter unconfirmed: %s',
                    deal['name']
                )

                continue

        processed.add(key)

        if deal['verified']:

            stats['verified'] += 1

        else:

            stats['potential'] += 1

        process_deal(
            deal,
            seen,
            stats
        )

    # --------------------------------------
    # FINAL REPORT
    # --------------------------------------

    logging.info(
        'SHOPPING REJECTIONS: %s',
        json.dumps(rejection_reasons)
    )

    logging.info(
        'SEARCH SUMMARY: %s',
        json.dumps(stats)
    )

    send_summary(seen, stats)

    save_state(seen)

    if (
        stats['searched'] == 0
        and stats['shopping_failed']
    ):

        raise RuntimeError(
            'All search methods failed'
        )

    if stats['notification_failed']:

        raise RuntimeError(
            'One or more Telegram alerts failed'
        )

    logging.info(
        'Microwave Tracker V4 completed'
    )


if __name__ == '__main__':
    main()
