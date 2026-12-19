import json
import re
from pathlib import Path
from typing import Dict, Generator, List

import requests
from singer.schema import Schema

from mage_integrations.sources.base import Source, main
from mage_integrations.sources.catalog import Catalog

BASE_URL = 'https://tools.tensorust.com/research-feeds'
FIELDS = {
    'linkedin-jobs': ('keywords', 'location'),
    'instagram-posts': ('target',),
}
STREAMS = ('research_items', 'sample_status')


class TensorustResearch(Source):
    """Load one public snapshot per full-table sync, including an empty sample's status."""

    @classmethod
    def templates(cls) -> Dict:
        path = Path(__file__).parent / 'templates' / 'config.json'
        return {'config': json.loads(path.read_text(encoding='utf-8'))}

    def discover(self, streams: List[str] = None) -> Catalog:
        entries = []
        for name in STREAMS:
            if streams and name not in streams:
                continue
            path = Path(__file__).parent / 'schemas' / f'{name}.json'
            schema = Schema.from_dict(json.loads(path.read_text(encoding='utf-8')))
            entries.append(self.build_catalog_entry(name, schema, key_properties=['id']))
        return Catalog(entries)

    def _snapshot(self) -> Dict:
        product = (self.config or {}).get('product')
        if product not in FIELDS:
            raise ValueError('Choose linkedin-jobs or instagram-posts.')
        params = {'format': 'json', 'channel': 'mage'}
        for field in FIELDS[product]:
            value = self.config.get(field)
            if not isinstance(value, str) or not 1 <= len(value.strip()) <= 100:
                raise ValueError(f'Provide {field} with 1 to 100 characters.')
            params[field] = value.strip()
        if 'target' in params and not re.fullmatch(r'[a-zA-Z0-9_.]{1,30}', params['target']):
            raise ValueError('Provide a public Instagram username, without a URL or @.')

        try:
            response = requests.get(
                f'{BASE_URL}/{product}', params=params, timeout=30, allow_redirects=False,
            )
        except requests.RequestException:
            raise RuntimeError('Unable to contact the public research feed.') from None
        if response.status_code != 200:
            raise RuntimeError(
                f'Tensorust feed returned HTTP {response.status_code}. '
                'Check public inputs and wait at least 15 minutes after a rate limit.'
            )

        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError('Unexpected Tensorust response.')
        items = payload.get('items')
        status = payload.get('sample_status')
        if (
            not isinstance(status, dict)
            or not status.get('id')
            or status.get('product') != product
            or not isinstance(items, list)
            or status.get('item_count') != len(items)
            or any(
                not isinstance(item, dict)
                or not item.get('id')
                or item.get('sample_id') != status['id']
                for item in items
            )
        ):
            raise ValueError('Incomplete or mismatched Tensorust sample.')
        return {'research_items': items, 'sample_status': [status]}

    def test_connection(self) -> None:
        self._snapshot()

    def sync(self, catalog: Catalog, properties: Dict = None) -> None:
        # The same source instance may process another run with different settings.
        self._current_sample = {}
        try:
            super().sync(catalog, properties)
        finally:
            self._current_sample = None

    def load_data(self, stream, **kwargs) -> Generator[List[Dict], None, None]:
        name = stream.tap_stream_id
        if name not in STREAMS:
            raise ValueError('Unknown Tensorust stream.')
        sample = getattr(self, '_current_sample', None)
        if sample is None:
            yield self._snapshot()[name]
        else:
            if not sample:
                sample.update(self._snapshot())
            yield sample[name]


if __name__ == '__main__':
    main(TensorustResearch)
