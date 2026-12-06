"""Version 5: UAE inverter microwave deal tracker.

Uses the existing SearchAPI and Telegram credentials and stores notification and
model-evidence state in seen.json. No API requests occur when imported.
"""

import hashlib
import ipaddress
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import parse_qs, quote, quote_plus, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

VERSION = '5.2'
STORES = [
    'emaxme.com', 'carrefouruae.com', 'luluhypermarket.com', 'sharafdg.com',
    'jumbo.ae', 'eros.ae', 'amazon.ae', 'noon.com', 'betterlifeuae.com',
]
MAX_PRICE = Decimal('400')
MIN_CAPACITY = 30
MAX_MODEL_SEARCHES = 3
SEARCH_API = 'https://www.searchapi.io/api/v1/search'
STATE = Path('seen.json')
UAE = timezone(timedelta(hours=4))
MODEL_TTL = timedelta(days=30)
UNKNOWN_TTL = timedelta(days=3)
KNOWN_PRIORITY = {'HMAS3411SSV'}  # Search priority only; never evidence.
logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')


def plain_text(value):
    if value is None:
        return ''
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    return BeautifulSoup(str(value), 'html.parser').get_text(' ', strip=True)


def money(value):
    try:
        n = Decimal(str(value).replace(',', '').strip())
        return n if n.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def capacity(text):
    values = {float(x) for x in re.findall(
        r'\b(\d+(?:\.\d+)?)\s*(?:litres?|liters?|ltrs?|ltr|l)\b', text, re.I)}
    return next(iter(values)) if len(values) == 1 and next(iter(values)) >= MIN_CAPACITY else None


def inverter_status(text):
    if re.search(r'\b(?:non[\s-]*inverter|without\s+(?:an?\s+)?inverter|'
                 r'no\s+inverter|not\s+(?:an?\s+)?inverter|inverter\s*:\s*(?:no|false))\b', text, re.I):
        return 'negative'
    return 'positive' if re.search(r'\binverter\b', text, re.I) else 'unknown'


def unwanted(text):
    return bool(re.search(r'\b(?:refurbished|pre[ -]owned|renewed|used|'
                          r'second[ -]hand|out of stock|sold out|discontinued)\b', text, re.I))


def extract_price(text):
    values = set()
    for pat in (r'\bAED\s*([\d,]+(?:\.\d{1,2})?)',
                r'([\d,]+(?:\.\d{1,2})?)\s*AED\b',
                r'د\.?\s*إ\.?\s*([\d,]+(?:\.\d{1,2})?)'):
        values.update(x for x in (money(v) for v in re.findall(pat, text, re.I)) if x is not None)
    return next(iter(values)) if len(values) == 1 else None


def valid_url(url, domain=None):
    try:
        p = urlsplit(url)
        host = (p.hostname or '').lower().rstrip('.')
        if p.scheme.lower() != 'https' or not host or p.username or p.password:
            return False
        if p.port not in (None, 443) or host == 'localhost' or '.' not in host:
            return False
        try:
            if not ipaddress.ip_address(host).is_global:
                return False
        except ValueError:
            pass
        return domain is None or host == domain or host.endswith('.' + domain)
    except (TypeError, ValueError):
        return False


def is_google_host(host):
    host = (host or '').lower().rstrip('.')
    return bool(re.search(r'(?:^|\.)google\.(?:com|ae|co\.[a-z]{2}|[a-z]{2})$', host))


def decode_google_url(url):
    """Only unwrap an explicit, unambiguous https destination; never follow /goto."""
    if not valid_url(url):
        return ''
    p = urlsplit(url)
    host = p.hostname.lower().rstrip('.')
    if not is_google_host(host):
        return url
    if p.path not in ('/url', '/goto'):
        return ''
    params = parse_qs(p.query, keep_blank_values=False)
    targets = set()
    for key in ('url', 'q', 'target', 'destination', 'dest', 'u'):
        for target in params.get(key, []):
            if valid_url(target) and not is_google_host(urlsplit(target).hostname):
                targets.add(target)
    return next(iter(targets)) if len(targets) == 1 else ''


def known_retailer(url):
    return next((d for d in STORES if valid_url(url, d)), None)


def result_url(result, domain=None):
    for key in ('link', 'url', 'destination', 'redirect_link', 'product_link', 'offers_link'):
        raw = result.get(key)
        if isinstance(raw, str):
            candidate = decode_google_url(raw)
            if candidate and valid_url(candidate, domain):
                return candidate
    return ''


def safe_evidence_url(result):
    url = result_url(result)
    if not url:
        return ''
    return urlsplit(url)._replace(query='', fragment='').geturl()


def safe_error(value):
    """Keep useful API diagnostics while stripping credentials, URLs and controls."""
    s = str(value or '')[:1000]
    for name, secret in os.environ.items():
        if secret and (any(x in name.upper() for x in ('KEY', 'TOKEN', 'SECRET', 'PASSWORD'))):
            for form in {secret, quote(secret, safe=''), quote_plus(secret, safe='')}:
                s = s.replace(form, '[redacted]')
    s = re.sub(r'https?://\S+', '[url]', s, flags=re.I)
    s = re.sub(r'''(?i)\b(api[_ -]?key|token|secret|authorization|password)["']?\s*[:=]\s*["']?[^\s,;"']+''', r'\1=[redacted]', s)
    s = re.sub(r'\b[A-Za-z0-9_-]{32,}\b', '[redacted]', s)
    s = re.sub(r'[^\w\s.,:;!?()\-\[\]/]', ' ', s)
    return re.sub(r'\s+', ' ', s).strip()[:200]


class GoogleNoResults(RuntimeError):
    """SearchAPI reported Google's exact no-results message."""


def api_search(engine, query, **extra):
    params = {'engine': engine, 'q': query, 'gl': 'ae', 'hl': 'en',
              'api_key': os.environ['SEARCHAPI_KEY']}
    params.update(extra)
    try:
        response = requests.get(SEARCH_API, params=params, timeout=35)
    except requests.RequestException as exc:
        raise RuntimeError('SearchAPI connection failed (' + type(exc).__name__ + ')') from None
    try:
        data = response.json()
    except (ValueError, requests.RequestException):
        data = None
    if response.status_code != 200:
        detail = safe_error(data.get('error') or data.get('message')) if isinstance(data, dict) else ''
        raise RuntimeError('SearchAPI HTTP ' + str(response.status_code) + (': ' + detail if detail else ''))
    if not isinstance(data, dict):
        raise RuntimeError('SearchAPI HTTP 200: invalid JSON response')
    if data.get('error'):
        if (engine == 'google' and data.get('organic_results') in (None, [])
                and data['error'] in ("Google didn't return any results.",
                                      'Google didn’t return any results.')):
            raise GoogleNoResults('Google returned no results')
        raise RuntimeError('SearchAPI HTTP 200: ' + safe_error(data['error']))
    return data


def search(domain):
    return api_search('google', f'site:{domain} inverter microwave',
                      location='United Arab Emirates').get('organic_results') or []


def search_shopping():
    data = api_search('google_shopping', 'microwave oven 30L 32L 34L 40L 42L inverter',
                      price_max=str(MAX_PRICE), condition='new')
    results = list(data.get('shopping_results') or []) + list(data.get('shopping_ads') or [])
    for group in data.get('categorized_shopping_results') or []:
        if isinstance(group, dict):
            results.extend(group.get('shopping_results') or [])
    return results


def nodes(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from nodes(child)


def page_matches(reference, url):
    if not isinstance(reference, str) or not reference:
        return False
    target = urljoin(url, reference)
    source_parts, target_parts = urlsplit(url), urlsplit(target)
    domain = known_retailer(url)
    return bool(domain and valid_url(target, domain)
                and target_parts.hostname.lower() == source_parts.hostname.lower()
                and target_parts.path.rstrip('/') == source_parts.path.rstrip('/')
                and target_parts.query == source_parts.query)


def product_candidates(product, url):
    name = plain_text(product.get('name'))
    text = ' '.join(plain_text(product.get(k)) for k in
                    ('name', 'description', 'additionalProperty', 'model', 'mpn'))
    if not re.search(r'\bmicrowave\b', name, re.I) or unwanted(text):
        return []
    cap = capacity(name) or capacity(text)
    if cap is None or inverter_status(text) == 'negative':
        return []
    offers = product.get('offers') or []
    if isinstance(offers, dict):
        offers = [offers]
    if not isinstance(offers, list):
        return []
    result = []
    for offer in offers:
        if not isinstance(offer, dict) or str(offer.get('priceCurrency', '')).upper() != 'AED':
            continue
        price = money(offer.get('price'))
        if price is None or not 0 < price <= MAX_PRICE:
            continue
        availability = str(offer.get('availability', '')).split('/')[-1].lower()
        condition = str(offer.get('itemCondition') or product.get('itemCondition') or '').split('/')[-1].lower()
        if availability in ('outofstock', 'soldout', 'discontinued', 'preorder', 'backorder') or condition in ('usedcondition', 'refurbishedcondition', 'damagedcondition'):
            continue
        old = money(offer.get('originalPrice') or offer.get('listPrice') or product.get('originalPrice'))
        specs = offer.get('priceSpecification') or []
        if isinstance(specs, dict):
            specs = [specs]
        if isinstance(specs, list):
            for spec in specs:
                if isinstance(spec, dict) and str(spec.get('priceType', '')).split('/')[-1] in ('StrikethroughPrice', 'ListPrice') and str(spec.get('priceCurrency', 'AED')).upper() == 'AED':
                    old = money(spec.get('price')) or old
        discounted = old is not None and old > price
        candidate = {'name': name, 'price': str(price), 'old': str(old) if discounted else None,
                       'capacity': cap, 'url': url, 'seller': urlsplit(url).hostname,
                       'source': 'retailer', 'model': plain_text(product.get('mpn') or product.get('model')),
                       'inverter': inverter_status(text), 'inverter_verified': inverter_status(text) == 'positive',
                       'stock_confirmed': availability == 'instock',
                       'new_confirmed': condition == 'newcondition', 'discount_confirmed': discounted,
                       'evidence': url}
        if offer.get('url') and not page_matches(offer['url'], url):
            candidate.update(source='retailer_unbound', inverter_verified=False,
                             stock_confirmed=False, new_confirmed=False, discount_confirmed=False)
        result.append(candidate)
    return result


def inspect(url, domain):
    if not valid_url(url, domain) or domain not in STORES:
        return [], 'invalid'
    # Follow only a few explicit HTTPS redirects to the same retailer. Never
    # retry access denials or follow a redirect to a different retailer.
    current = url
    visited = set()
    transient_retry_used = False
    redirects = 0
    while True:
        if current in visited:
            logging.info('%s | retailer page redirect loop', domain)
            return [], 'unavailable'
        visited.add(current)
        while True:
            try:
                response = requests.get(current, timeout=20, allow_redirects=False,
                                        headers={'User-Agent': 'MicrowaveDealTracker/5.2',
                                                 'Accept': 'text/html,application/xhtml+xml',
                                                 'Accept-Language': 'en-AE,en;q=0.9'})
            except requests.ReadTimeout:
                if not transient_retry_used:
                    transient_retry_used = True
                    logging.info('%s | retailer page timed out; retrying once', domain)
                    continue
                logging.warning('%s | retailer page ReadTimeout', domain)
                return [], 'unavailable'
            except requests.RequestException as exc:
                logging.warning('%s | retailer page %s', domain, type(exc).__name__)
                return [], 'unavailable'
            if response.status_code == 503 and not transient_retry_used:
                transient_retry_used = True
                logging.info('%s | retailer page HTTP 503; retrying once', domain)
                continue
            break
        if response.status_code in (301, 302, 303, 307, 308):
            location = response.headers.get('Location', '')
            try:
                target = urljoin(current, location) if location else ''
            except (TypeError, ValueError):
                target = ''
            if redirects >= 3 or not valid_url(target, domain):
                logging.info('%s | retailer page redirect unavailable or outside retailer', domain)
                return [], 'unavailable'
            current = target
            redirects += 1
            continue
        if response.status_code != 200:
            logging.info('%s | retailer page HTTP %s', domain, response.status_code)
            return [], 'unavailable'
        break
    url = current
    soup = BeautifulSoup(response.text, 'html.parser')
    products = []
    for tag in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(tag.get_text())
        except (ValueError, TypeError):
            continue
        for product in nodes(data):
            types = product.get('@type') or []
            if isinstance(types, str):
                types = [types]
            if isinstance(types, list) and 'Product' in types:
                products.append(product)
    # Multi-product pages cannot attribute page-level offers to the fetched URL.
    if len(products) != 1:
        return [], 'accessible'
    product = products[0]
    reference = product.get('url') or product.get('mainEntityOfPage') or product.get('@id') or ''
    if isinstance(reference, dict):
        reference = reference.get('@id') or reference.get('url') or ''
    bound = page_matches(reference, url)
    candidates = product_candidates(product, url)
    if not bound:
        for deal in candidates:
            deal['source'] = 'retailer_unbound'
            deal['inverter_verified'] = False
            deal['stock_confirmed'] = False
            deal['new_confirmed'] = False
            deal['discount_confirmed'] = False
    return candidates, 'accessible'


def organic_candidate(item, url, domain):
    name = plain_text(item.get('title'))
    text = ' '.join([name] + [plain_text(item.get(k)) for k in ('snippet', 'description', 'rich_snippet')])
    cap = capacity(name) or capacity(text)
    price = extract_price(text)
    if not re.search(r'\bmicrowave\b', name, re.I) or unwanted(text) or cap is None or price is None or not 0 < price <= MAX_PRICE or inverter_status(text) == 'negative':
        return None
    return {'name': name, 'price': str(price), 'old': None, 'capacity': cap, 'url': url,
            'seller': domain, 'source': 'organic', 'model': '', 'inverter': inverter_status(text),
            'inverter_verified': False, 'stock_confirmed': False, 'new_confirmed': False,
            'discount_confirmed': False, 'evidence': url}


def shopping_candidate(item):
    name = plain_text(item.get('title'))
    text = ' '.join([name] + [plain_text(item.get(k)) for k in ('snippet', 'description', 'extensions', 'condition')])
    if not re.search(r'\bmicrowave\b', name, re.I):
        return None, 'not_microwave'
    if unwanted(text) or item.get('installment'):
        return None, 'used_unavailable_or_installment'
    price_text = plain_text(item.get('price'))
    if not re.search(r'AED|د\.?\s*إ', price_text, re.I):
        return None, 'currency_unconfirmed'
    price = money(item.get('extracted_price')) or extract_price(price_text)
    if price is None or not 0 < price <= MAX_PRICE:
        return None, 'price_missing_or_over_budget'
    cap = capacity(name) or capacity(text)
    if cap is None or inverter_status(text) == 'negative':
        return None, 'capacity_unconfirmed_or_non_inverter'
    url = result_url(item)
    old = money(item.get('extracted_original_price'))
    discounted = old is not None and old > price
    return {'name': name, 'price': str(price), 'old': str(old) if discounted else None,
            'capacity': cap, 'url': url, 'seller': plain_text(item.get('seller') or item.get('source') or 'Unknown retailer'),
            'source': 'shopping', 'product_id': item.get('product_id'),
            'model': plain_text(item.get('model')), 'inverter': inverter_status(text),
            'inverter_verified': False, 'stock_confirmed': False, 'new_confirmed': False,
            'discount_confirmed': False, 'shopping_discount': discounted, 'evidence': url}, 'candidate'


def model_valid(token):
    token = str(token or '').strip().upper()
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9._/\-]{4,39}', token):
        return False
    if not re.search('[A-Z]', token) or not re.search(r'\d', token):
        return False
    if re.fullmatch(r'\d+(?:\.\d+)?[-_]?(?:L|LTRS?|LITRES?|LITERS?|W|WATTS?|KW|V|VOLTS?|HZ|CM|MM|KG|G|ML|INCH(?:ES)?|(?:POWER[-_]?)?LEVELS?|SPEEDS?|PROGRAMS?|FUNCTIONS?|POWER)', token):
        return False
    return True


def extract_model(deal):
    explicit = plain_text(deal.get('model')).strip()
    if model_valid(explicit):
        return explicit.upper()
    tokens = re.findall(r'\b[A-Za-z0-9][A-Za-z0-9._/\-]{4,39}\b', deal.get('name', ''))
    plausible = [t.upper() for t in tokens if model_valid(t)]
    plausible.sort(key=lambda t: (t not in KNOWN_PRIORITY, t[0].isdigit(), -len(t)))
    return plausible[0] if plausible else ''


def utcnow():
    return datetime.now(timezone.utc)


def load_state():
    try:
        with STATE.open('r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError) as exc:
        raise RuntimeError('Unable to read seen.json; refusing to overwrite it: ' + type(exc).__name__) from None
    if isinstance(data, list):
        data = {'legacy_seen': data}
    if not isinstance(data, dict):
        raise RuntimeError('Unsupported seen.json format; refusing to overwrite it')
    if not isinstance(data.get('v5_model_cache'), dict):
        data['v5_model_cache'] = {}
    return data


def save_state(state):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=str(STATE.parent), delete=False) as f:
            name = f.name
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, STATE)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def cache_get(cache, key, now=None):
    record = cache.get(key)
    if not isinstance(record, dict):
        return None
    try:
        until = datetime.fromisoformat(record['expires_at'].replace('Z', '+00:00'))
        if until.tzinfo is None or until <= (now or utcnow()):
            return None
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    return record if record.get('status') in ('positive', 'negative', 'unknown') else None


def query_name(name):
    # Keep words and model-like tokens; do not treat a name search as exact identity.
    words = re.findall(r'[A-Za-z0-9][A-Za-z0-9.\-/]*', name)
    return ' '.join(words[:14])[:160].strip()


def verify_model(deal, cache, stats, deferred=None, failed=None):
    if deal.get('inverter') == 'positive':
        return True
    model = extract_model(deal)
    name = query_name(deal.get('name', ''))
    if not model and not name:
        stats['model_missing'] += 1
        return False
    key = 'model:' + model if model else 'name:' + name.lower()
    record = cache_get(cache, key)
    if record is not None:
        stats['model_cache_hits'] = stats.get('model_cache_hits', 0) + 1
        logging.info('Cached inverter evidence: %s', record['status'])
    if record is None:
        if failed is not None and key in failed:
            logging.info('Skipping repeated model search after failure in this run')
            return False
        if stats['model_searches'] >= MAX_MODEL_SEARCHES:
            if deferred is None or key not in deferred:
                stats['model_budget_skipped'] += 1
                if deferred is not None:
                    deferred.add(key)
            return False
        stats['model_searches'] += 1
        query = ('"' + model + '" microwave inverter specifications') if model else (name + ' microwave inverter specifications')
        logging.info('Checking %s: %s', 'model' if model else 'product name', model or name)
        try:
            data = api_search('google', query)
        except GoogleNoResults:
            stats['model_no_results'] = stats.get('model_no_results', 0) + 1
            logging.info('Model search returned no results; caching as inconclusive')
            data = {'organic_results': []}
        except (RuntimeError, ValueError, KeyError) as exc:
            stats['model_search_failed'] += 1
            if failed is not None:
                failed.add(key)
            logging.warning('Model search failed: %s', safe_error(exc))
            return False
        statuses = []
        evidence = ''
        evidence_items = []
        # A snippet can support a potential lead, never verify it. Exact model
        # must occur in the same result; name fallback cannot establish identity.
        pattern = r'(?<![A-Za-z0-9])' + re.escape(model) + r'(?![A-Za-z0-9])' if model else None
        for result in data.get('organic_results') or []:
            if not isinstance(result, dict):
                continue
            text = ' '.join(plain_text(result.get(k)) for k in ('title', 'snippet', 'description'))
            if model:
                if not re.search(pattern, text, re.I):
                    continue
            else:
                # Require the complete product name, not merely the words in a
                # generic query. It still supports only an unverified lead.
                norm = lambda s: ' '.join(re.findall(r'[a-z0-9]+', s.lower()))
                normalized_name = norm(name)
                if len(normalized_name) < 25 or len(normalized_name.split()) < 4 or normalized_name not in norm(text):
                    continue
            status = inverter_status(text)
            if status != 'unknown':
                statuses.append(status)
                if len(evidence_items) < 2:
                    evidence_items.append({'status': status, 'url': safe_evidence_url(result),
                                           'excerpt': safe_error(text)})
                if status == 'positive' and not evidence:
                    evidence = safe_evidence_url(result)
        status = 'unknown'
        if 'positive' in statuses and 'negative' not in statuses:
            status = 'positive'
        elif 'negative' in statuses and 'positive' not in statuses:
            status = 'negative'
        now = utcnow()
        record = {'status': status, 'source': 'search_snippet', 'evidence_url': evidence,
                  'evidence': evidence_items,
                  'checked_at': now.isoformat(),
                  'expires_at': (now + (MODEL_TTL if status != 'unknown' else UNKNOWN_TTL)).isoformat()}
        cache[key] = record
        logging.info('Model search inverter evidence: %s', status)
    if record['status'] == 'positive':
        deal['inverter'] = 'positive'
        deal['inverter_verified'] = False
        deal['model_evidence'] = record.get('evidence_url', '')
        return True
    if record['status'] == 'negative':
        deal['inverter'] = 'negative'
    return False


def verified(deal):
    return bool(deal.get('source') == 'retailer' and deal.get('inverter') == 'positive'
                and deal.get('inverter_verified') and deal.get('stock_confirmed')
                and deal.get('new_confirmed') and deal.get('discount_confirmed'))


def deal_key(deal):
    seller = known_retailer(deal.get('url', '')) or deal.get('seller', '').lower().strip()
    model = extract_model(deal)
    if model:
        return 'model:' + model + ':' + seller
    if deal.get('product_id'):
        return 'product:' + str(deal['product_id']) + ':' + seller
    if deal.get('url'):
        return deal['url'].split('?', 1)[0].rstrip('/')
    digest = hashlib.sha256((seller + '|' + deal.get('name', '').lower()).encode('utf-8')).hexdigest()
    return 'v5-name:' + digest


def deal_signature(deal):
    return str(money(deal['price']).normalize()) + '|' + str(verified(deal))


def format_deal(deal):
    title = 'VERIFIED DEAL' if verified(deal) else 'POTENTIAL DEAL — check details'
    lines = [title, deal['name'], 'AED ' + deal['price'] + ' | ' + str(deal['capacity']) + 'L',
             'Seller: ' + deal.get('seller', 'Unknown')]
    for field, label in (('inverter_verified', 'Inverter'), ('discount_confirmed', 'Discount'),
                         ('new_confirmed', 'New'), ('stock_confirmed', 'In stock')):
        lines.append(label + ': ' + ('confirmed' if deal.get(field) else 'unverified'))
    if deal.get('old') and deal.get('discount_confirmed'):
        lines.append('Previous price: AED ' + deal['old'])
    if deal.get('url'):
        lines.append(deal['url'])
    else:
        lines.append('Retailer link unavailable; search result only.')
    if deal.get('model_evidence'):
        lines.append('Model search result (unverified): ' + deal['model_evidence'])
    return '\n'.join(lines)


def telegram(message):
    token = os.environ.get('TELEGRAM_BOT_TOKEN') or os.environ.get('BOT_TOKEN')
    chat = os.environ.get('TELEGRAM_CHAT_ID') or os.environ.get('CHAT_ID')
    if not token or not chat:
        raise RuntimeError('Telegram credentials are missing')
    try:
        response = requests.post('https://api.telegram.org/bot' + token + '/sendMessage',
                                 json={'chat_id': chat, 'text': message[:4000],
                                       'disable_web_page_preview': True}, timeout=30)
    except requests.RequestException as exc:
        raise RuntimeError('Telegram connection failed (' + type(exc).__name__ + ')') from None
    if response.status_code != 200:
        raise RuntimeError('Telegram HTTP ' + str(response.status_code))
    try:
        data = response.json()
    except (ValueError, requests.RequestException):
        raise RuntimeError('Telegram returned invalid JSON') from None
    if not data.get('ok'):
        raise RuntimeError('Telegram returned an error')


def main():
    if not os.environ.get('SEARCHAPI_KEY'):
        raise RuntimeError('SEARCHAPI_KEY is missing')
    if not (os.environ.get('TELEGRAM_BOT_TOKEN') or os.environ.get('BOT_TOKEN')):
        raise RuntimeError('Telegram bot token is missing')
    if not (os.environ.get('TELEGRAM_CHAT_ID') or os.environ.get('CHAT_ID')):
        raise RuntimeError('Telegram chat ID is missing')
    state = load_state()
    stats = {'retailer_searches': 0, 'retailer_failed': 0, 'shopping_searches': 0,
             'shopping_failed': 0, 'model_searches': 0, 'model_search_failed': 0,
             'model_no_results': 0, 'model_missing': 0, 'model_budget_skipped': 0, 'model_cache_hits': 0,
             'retailer_pages_checked': 0, 'retailer_pages_accessible': 0,
             'retailer_pages_unavailable': 0}
    candidates = []
    inspected = {}
    for domain in STORES:
        stats['retailer_searches'] += 1
        try:
            results = search(domain)
        except (RuntimeError, ValueError, KeyError) as exc:
            stats['retailer_failed'] += 1
            logging.warning('%s search failed: %s', domain, safe_error(exc))
            continue
        for item in results:
            if not isinstance(item, dict):
                continue
            url = result_url(item, domain)
            found = []
            if url:
                if url not in inspected:
                    found, page_status = inspect(url, domain)
                    stats['retailer_pages_checked'] += 1
                    if page_status == 'accessible':
                        stats['retailer_pages_accessible'] += 1
                    else:
                        stats['retailer_pages_unavailable'] += 1
                    inspected[url] = found
                    candidates.extend(found)
                else:
                    found = inspected[url]
            if not found:
                candidate = organic_candidate(item, url, domain)
                if candidate:
                    candidates.append(candidate)
    stats['shopping_searches'] += 1
    try:
        shopping = search_shopping()
    except (RuntimeError, ValueError, KeyError) as exc:
        stats['shopping_failed'] += 1
        logging.warning('Shopping search failed: %s', safe_error(exc))
        shopping = []
    for item in shopping:
        if not isinstance(item, dict):
            continue
        deal, _ = shopping_candidate(item)
        if not deal:
            continue
        domain = known_retailer(deal['url']) if deal['url'] else None
        found = []
        if domain:
            if deal['url'] not in inspected:
                found, page_status = inspect(deal['url'], domain)
                stats['retailer_pages_checked'] += 1
                if page_status == 'accessible':
                    stats['retailer_pages_accessible'] += 1
                else:
                    stats['retailer_pages_unavailable'] += 1
                inspected[deal['url']] = found
                candidates.extend(found)
            else:
                found = inspected[deal['url']]
        if not found:
            candidates.append(deal)
    # Known model first only when it actually appears in a qualifying listing.
    candidates.sort(key=lambda d: (not verified(d), extract_model(d) not in KNOWN_PRIORITY,
                                   d.get('inverter') != 'positive',
                                   not bool(extract_model(d)),
                                   money(d['price']) or MAX_PRICE))
    seen_keys = set()
    deferred = set()
    failed_models = set()
    failures = 0
    count = {'verified': 0, 'potential': 0, 'sent': 0}
    for deal in candidates:
        if not verify_model(deal, state['v5_model_cache'], stats, deferred, failed_models):
            continue
        key = deal_key(deal)
        signature = deal_signature(deal)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        kind = 'verified' if verified(deal) else 'potential'
        count[kind] += 1
        previous = state.get(key)
        if previous is None and deal.get('url'):
            previous = state.get(deal['url'].split('?', 1)[0].rstrip('/'))
        if isinstance(previous, str):
            previous_price = money(previous.split('|', 1)[0])
            if previous_price == money(deal['price']) and (
                    previous.endswith('|True') or not verified(deal) or '|' not in previous):
                continue
        try:
            telegram(format_deal(deal))
        except RuntimeError as exc:
            logging.error('Notification failed: %s', exc)
            failures += 1
        else:
            state[key] = signature
            count['sent'] += 1
            save_state(state)
    save_state(state)
    now_uae = utcnow().astimezone(UAE)
    summary_key = now_uae.date().isoformat()
    if now_uae.hour >= 20 and state.get('_summary_date') != summary_key:
        summary = ('Microwave tracker evening summary\n'
                   f"Verified deals: {count['verified']}\nPotential deals: {count['potential']}\n"
                   f"New alerts sent: {count['sent']}\n"
                   f"Retailer search failures: {stats['retailer_failed']}/{stats['retailer_searches']}\n"
                   f"Retailer pages unavailable: {stats['retailer_pages_unavailable']}/{stats['retailer_pages_checked']}\n"
                   f"Shopping search failures: {stats['shopping_failed']}/{stats['shopping_searches']}\n"
                   f"Model searches: {stats['model_searches']}/{MAX_MODEL_SEARCHES}; "
                   f"no results: {stats['model_no_results']}; failures: {stats['model_search_failed']}")
        try:
            telegram(summary)
        except RuntimeError as exc:
            logging.error('Evening summary failed: %s', exc)
            failures += 1
        else:
            state['_summary_date'] = summary_key
            save_state(state)
    logging.info('Run stats: %s; results: %s', json.dumps(stats), json.dumps(count))
    if failures or (stats['retailer_failed'] == len(STORES) and stats['shopping_failed']):
        raise RuntimeError('Run incomplete: notification or all search requests failed')


if __name__ == '__main__':
    main()
