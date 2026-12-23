import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Generator, List, Optional, Tuple

import requests
from dateutil.parser import isoparse

from mage_integrations.sources.base import Source, main
from mage_integrations.sources.catalog import Catalog

API_URL = 'https://api.context.dev/v1/search'
REQUEST_TIMEOUT_SECONDS = (10, 60)

STREAM_SEARCH_RESULTS = 'search_results'
KEY_PROPERTIES = ['query', 'url']

MAX_QUERIES = 10
MAX_QUERY_LENGTH = 500
MAX_DOMAINS = 100
MIN_DOMAIN_LENGTH = 3
MIN_LIMIT = 1
DEFAULT_LIMIT = 10
MAX_LIMIT = 100
SAMPLE_DATA_LIMIT = 10

SUPPORTED_LANGUAGES = frozenset(
    [
        'am',
        'ar',
        'az',
        'be',
        'bg',
        'bn',
        'ca',
        'ceb',
        'cs',
        'cy',
        'da',
        'de',
        'el',
        'en',
        'es',
        'et',
        'eu',
        'fa',
        'fi',
        'fr',
        'gu',
        'ha',
        'haw',
        'he',
        'hi',
        'hr',
        'hu',
        'hy',
        'id',
        'is',
        'it',
        'ja',
        'ka',
        'kk',
        'kn',
        'ko',
        'ku',
        'ky',
        'lo',
        'lt',
        'lv',
        'mk',
        'ml',
        'mn',
        'mr',
        'ms',
        'ne',
        'nl',
        'no',
        'or',
        'pa',
        'pl',
        'ps',
        'pt',
        'ro',
        'ru',
        'sk',
        'sl',
        'so',
        'sq',
        'sr',
        'sv',
        'sw',
        'ta',
        'te',
        'th',
        'tl',
        'tr',
        'uk',
        'ur',
        'uz',
        'vi',
        'yo',
        'zh',
    ]
)

DATE_ONLY_PATTERN = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
LIMIT_PATTERN = re.compile(r'[0-9]+')
ERROR_CODE_PATTERN = re.compile(r'[A-Z][A-Z0-9_]{2,63}')
HEADER_VALUE_PATTERN = re.compile(r'[\x21-\x7e]+')
RESULT_TEXT_FIELDS = ('title', 'description', 'published_at')


class ContextDev(Source):
    def discover(self, streams: List[str] = None) -> Catalog:
        catalog_entries = []
        for stream_id, schema in self.load_schemas_from_folder().items():
            if not streams or stream_id in streams:
                catalog_entries.append(
                    self.build_catalog_entry(
                        stream_id,
                        schema,
                        key_properties=self.get_table_key_properties(stream_id),
                    )
                )

        return Catalog(catalog_entries)

    def get_table_key_properties(self, stream_id: str) -> List[str]:
        return KEY_PROPERTIES if stream_id == STREAM_SEARCH_RESULTS else []

    def test_connection(self) -> None:
        """
        Checks the configuration without sending a request, so no credits are spent.
        An invalid key is not detected here; the first search reports it.
        """
        self._parse_config()

    def load_data(
        self,
        stream,
        bookmarks: Dict = None,
        query: Dict = None,
        sample_data: bool = False,
        start_date=None,
        **kwargs,
    ) -> Generator[List[Dict], None, None]:
        tap_stream_id = stream.tap_stream_id
        if tap_stream_id != STREAM_SEARCH_RESULTS:
            raise Exception(f'Unknown stream {tap_stream_id}.')

        api_key, searches, limit = self._parse_config()
        if sample_data:
            searches = searches[:1]
            limit = min(limit, SAMPLE_DATA_LIMIT)

        yield self._run_searches(api_key, searches, limit)

    def _run_searches(self, api_key: str, searches: List[Dict], limit: int) -> List[Dict]:
        rows = []
        with requests.Session() as session:
            session.headers.update(
                {
                    'Accept': 'application/json',
                    'Authorization': f'Bearer {api_key}',
                }
            )
            for position, search in enumerate(searches, start=1):
                rows.extend(self._run_search(session, search, limit, position, len(searches)))
        return rows

    def _run_search(
        self,
        session: requests.Session,
        search: Dict,
        limit: int,
        position: int,
        total: int,
    ) -> List[Dict]:
        try:
            response = session.post(
                API_URL,
                json=self._build_body(search, limit),
                timeout=REQUEST_TIMEOUT_SECONDS,
                allow_redirects=False,
            )
        except requests.RequestException as error:
            raise _search_failure(position, total, f'failed with {type(error).__name__}.') from None

        if 300 <= response.status_code < 400:
            raise _search_failure(
                position,
                total,
                f'was redirected (HTTP {response.status_code}); redirects are not followed.',
            )
        if response.status_code != 200:
            code = _error_code_suffix(response)
            reason = f'failed with HTTP {response.status_code}{code}.'
            raise _search_failure(position, total, reason)

        results = _results_from(response)
        rows = self._build_rows(search['query'], results, position, total)
        self.logger.info(f'Search {position} of {total} returned {len(results)} results.')
        return rows

    def _build_body(self, search: Dict, limit: int) -> Dict:
        index = dict(id='web')
        if search['include_domains']:
            index['includeDomains'] = search['include_domains']
        if search['exclude_domains']:
            index['excludeDomains'] = search['exclude_domains']
        if search['languages']:
            index['languages'] = search['languages']

        date = {}
        if search['date_from']:
            date['from'] = search['date_from']
        if search['date_to']:
            date['to'] = search['date_to']
        if date:
            index['date'] = date

        return dict(index=index, limit=limit, query=search['query'])

    def _build_rows(
        self,
        query: str,
        results: Optional[List],
        position: int,
        total: int,
    ) -> List[Dict]:
        if results is None:
            raise _search_failure(position, total, 'returned a malformed response.')

        rows = []
        seen_urls = set()
        for rank, result in enumerate(results, start=1):
            if not _is_valid_result(result):
                raise _search_failure(
                    position,
                    total,
                    f'returned a malformed result at position {rank}.',
                )
            url = result['url']
            if url in seen_urls:
                continue
            seen_urls.add(url)
            rows.append(
                dict(
                    description=result.get('description'),
                    published_at=result.get('published_at'),
                    query=query,
                    rank=rank,
                    title=result.get('title'),
                    url=url,
                )
            )
        return rows

    def _parse_config(self) -> Tuple[str, List[Dict], int]:
        config = self.config or {}
        api_key = _parse_api_key(config.get('api_key'))
        searches = _parse_queries(config.get('queries'))
        limit = _parse_limit(config.get('limit'))
        return api_key, searches, limit


def _search_failure(position: int, total: int, reason: str) -> Exception:
    return Exception(
        f'Search {position} of {total} {reason} The sync stopped there: later searches were not '
        'sent and no rows were written.',
    )


def _is_valid_result(result) -> bool:
    if not isinstance(result, dict):
        return False
    url = result.get('url')
    if not isinstance(url, str) or not url.strip():
        return False
    return all(
        result.get(field) is None or isinstance(result.get(field), str)
        for field in RESULT_TEXT_FIELDS
    )


def _results_from(response: requests.Response) -> Optional[List]:
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    results = data.get('results')
    return results if isinstance(results, list) else None


def _error_code(response: requests.Response) -> Optional[str]:
    try:
        data = response.json()
    except ValueError:
        return None
    code = data.get('error_code') if isinstance(data, dict) else None
    if isinstance(code, str) and ERROR_CODE_PATTERN.fullmatch(code):
        return code
    return None


def _error_code_suffix(response: requests.Response) -> str:
    code = _error_code(response)
    return f' ({code})' if code else ''


def _parse_api_key(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise Exception('api_key is required to sync search_results.')
    key = value.strip()
    if not HEADER_VALUE_PATTERN.fullmatch(key):
        raise Exception('api_key contains characters that are not allowed in a header.')
    return key


def _limit_error() -> Exception:
    return Exception(f'limit must be a whole number from {MIN_LIMIT} to {MAX_LIMIT}.')


def _parse_limit(value) -> int:
    if value is None or value == '':
        return DEFAULT_LIMIT
    if isinstance(value, bool):
        raise _limit_error()
    if isinstance(value, str):
        text_value = value.strip()
        if not LIMIT_PATTERN.fullmatch(text_value):
            raise _limit_error()
        try:
            value = int(text_value)
        except ValueError:
            raise _limit_error() from None
    if not isinstance(value, int) or not MIN_LIMIT <= value <= MAX_LIMIT:
        raise _limit_error()
    return value


def _parse_queries(value) -> List[Dict]:
    if not isinstance(value, list) or not value:
        raise Exception('queries must be a non-empty list with one entry per search.')
    if len(value) > MAX_QUERIES:
        raise Exception(f'queries accepts at most {MAX_QUERIES} entries per sync.')

    searches = []
    seen = {}
    for index, entry in enumerate(value):
        where = f'queries[{index}]'
        if isinstance(entry, str):
            entry = dict(query=entry)
        if not isinstance(entry, dict):
            raise Exception(f'{where} must be a query string or an object.')

        search = _parse_search(entry, where)
        previous = seen.get(search['query'])
        if previous is None:
            seen[search['query']] = search
            searches.append(search)
        elif previous != search:
            raise Exception(
                f'{where} repeats a query with different filters. Each query can appear once.',
            )
    return searches


def _parse_search(entry: Dict, where: str) -> Dict:
    query = entry.get('query')
    if not isinstance(query, str) or not query.strip():
        raise Exception(f'{where}.query is required.')
    query = query.strip()
    if len(query) > MAX_QUERY_LENGTH:
        raise Exception(f'{where}.query is longer than {MAX_QUERY_LENGTH} characters.')

    date_from = _parse_date(entry.get('date_from'), f'{where}.date_from')
    date_to = _parse_date(entry.get('date_to'), f'{where}.date_to', end_of_day=True)
    if date_from and date_to and date_from[1] > date_to[1]:
        raise Exception(f'{where}.date_from is later than {where}.date_to.')

    search = dict(
        date_from=date_from[0] if date_from else None,
        date_to=date_to[0] if date_to else None,
        exclude_domains=_parse_domains(entry.get('exclude_domains'), f'{where}.exclude_domains'),
        include_domains=_parse_domains(entry.get('include_domains'), f'{where}.include_domains'),
        languages=_parse_languages(entry.get('languages'), f'{where}.languages'),
        query=query,
    )
    if set(entry) - set(search):
        raise Exception(f'{where} has a field that is not supported.')
    return search


def _parse_domains(value, where: str) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise Exception(f'{where} must be a list of domain names.')

    domains = set()
    for item in value:
        domain = item.strip()
        if len(domain) < MIN_DOMAIN_LENGTH or '/' in domain or any(c.isspace() for c in domain):
            raise Exception(f'{where} contains an entry that is not a domain name.')
        domains.add(domain)

    if len(domains) > MAX_DOMAINS:
        raise Exception(f'{where} accepts at most {MAX_DOMAINS} domains.')
    return sorted(domains)


def _parse_languages(value, where: str) -> List[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise Exception(f'{where} must be a list of language codes such as ["en", "de"].')

    codes = set()
    for item in value:
        code = item.strip().lower()
        if code not in SUPPORTED_LANGUAGES:
            raise Exception(f'{where} contains an unsupported language code.')
        codes.add(code)
    return sorted(codes)


def _parse_date(value, where: str, end_of_day: bool = False) -> Optional[Tuple[str, datetime]]:
    if value is None or value == '':
        return None
    if not isinstance(value, str):
        raise Exception(f'{where} must be an ISO 8601 date such as 2026-11-01 or a date-time.')

    text_value = value.strip()
    try:
        if DATE_ONLY_PATTERN.fullmatch(text_value):
            start = datetime.strptime(text_value, '%Y-%m-%d').replace(tzinfo=timezone.utc)
            moment = start + timedelta(days=1, microseconds=-1) if end_of_day else start
        elif 'T' in text_value:
            moment = isoparse(text_value)
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
        else:
            raise ValueError(text_value)
    except (ValueError, OverflowError):
        raise Exception(
            f'{where} must be an ISO 8601 date such as 2026-11-01 or a date-time.',
        ) from None

    return text_value, moment


if __name__ == '__main__':
    main(ContextDev)
