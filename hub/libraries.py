"""Pure, fail-closed validation for reviewed registry-managed catalog origins."""
import re
import unicodedata


_RESERVED = frozenset({'gateway', 'api', 'www', 'secure', 'auth', 'sso',
                       'assets', 'cdn', 'help', 'support', 'login'})
_ID = re.compile(r'[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?', re.ASCII)
_URL = re.compile(r'https://([a-z0-9-]+)\.bibliocommons\.com/?', re.ASCII)


def validate_catalog_id(value) -> str:
    """Return an unchanged lowercase ASCII DNS label, excluding service hosts."""
    if not isinstance(value, str) or not _ID.fullmatch(value) or value in _RESERVED:
        raise ValueError('Invalid catalog identifier')
    return value


MOUNTAIN_VIEW_CATALOG = 'https://librarycatalog.mountainview.gov'


def parse_catalog_spec(value) -> dict:
    """Exact reviewed origins only; never infer a provider from arbitrary hosts."""
    if isinstance(value, str) and value in (MOUNTAIN_VIEW_CATALOG, MOUNTAIN_VIEW_CATALOG + '/'):
        return {'library_id':'mountainview', 'provider':'vega', 'catalog_url':MOUNTAIN_VIEW_CATALOG}
    match = _URL.fullmatch(value) if isinstance(value, str) else None
    if match:
        try:
            identifier = validate_catalog_id(match.group(1))
            return {'library_id':identifier, 'provider':'bibliocommons',
                    'catalog_url':f'https://{identifier}.bibliocommons.com'}
        except ValueError:
            pass
    raise ValueError('Invalid catalog URL')


def parse_catalog_url(value) -> str:
    """Backward-compatible identifier API for exact reviewed catalog origins."""
    return parse_catalog_spec(value)['library_id']


def validate_catalog_spec(library_id, provider, catalog_url) -> dict:
    """Validate persisted origin/provider/identifier binding without normalization."""
    spec = parse_catalog_spec(catalog_url)
    if (spec['library_id'] != library_id or spec['provider'] != provider
            or spec['catalog_url'] != catalog_url):
        raise ValueError('Invalid catalog registry binding')
    return spec


def validate_library_name(value) -> str:
    """Preserve display names; reject blank, oversized or unsafe Unicode text."""
    if (not isinstance(value, str) or not value.strip() or len(value) > 120
            or any(unicodedata.category(character).startswith('C') for character in value)):
        raise ValueError('Invalid library name')
    return value
