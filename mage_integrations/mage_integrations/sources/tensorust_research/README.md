# Tensorust Research

Monitor a public LinkedIn job search or public posts from one Instagram profile in a scheduled Mage data integration. The source reads the [Tensorust public feed](https://tools.tensorust.com/research-api/openapi.json) without credentials.

## Configure a source

Select **Tensorust Research**. Use one configuration per search.

```json
{
  "product": "linkedin-jobs",
  "keywords": "software engineer",
  "location": "United States"
}
```

For Instagram, provide the username without a URL or @ sign.

```json
{
  "product": "instagram-posts",
  "target": "instagram"
}
```

Testing the connection and running a sync send the active search fields to tools.tensorust.com in a URL. Only enter public inputs you have permission to process. They may appear in logs and in browser links returned by the feed.

## Schedule and load

Select one or both full-table streams and set a time trigger at least 15 minutes apart. Each run reads the current sample, without pagination or historical backfill.

- `research_items` contains public cards with stable IDs and links. Job rows include employer, location and available salary text. Instagram rows include visible likes and comments. Missing counts are unknown.
- `sample_status` records the snapshot ID, observation time, item count, cap indicator, warnings and review links. It still emits one record for a successful empty search. Join `research_items.sample_id` to `sample_status.id`.

Use an append destination to build history. Deduplicate repeated observations by `sample_id` and `id` together. The feed can serve a cached snapshot during an outage, so check `observed_at` for freshness. A missing listing can simply have fallen outside the bounded public sample. Job searches return at most ten cards.

For a capped sample, `upgrade_url` opens an optional interactive web report ($4.99 for seven days without renewal). Mage does not follow this link, start checkout or raise its sample size after a purchase.

## Development

From the `mage_integrations` directory, run `python -m unittest mage_integrations.tests.sources.test_tensorust_research`. The tests use mocked HTTP responses.
