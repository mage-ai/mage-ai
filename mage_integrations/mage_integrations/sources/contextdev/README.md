# Context.dev

[Context.dev](https://www.context.dev/) is a web data API. This source runs the web searches you
list and loads the results into a pipeline.

## Configuration

| Key | Description | Default | Required |
| --- | --- | --- | --- |
| `api_key` | Context.dev API key, sent as `Authorization: Bearer`. Create one in the [Context.dev dashboard](https://www.context.dev/dashboard/api-keys). | | Yes |
| `queries` | Up to 10 searches. Each entry is a query string, or an object with `query` and any of the optional fields below. | | Yes |
| `limit` | Results per search, from 1 to 100. | `10` | No |

Each object in `queries` accepts:

| Field | Description |
| --- | --- |
| `query` | Search text, up to 500 characters. Required. |
| `include_domains` | Only keep results from these domains, such as `["arxiv.org"]`. Up to 100 domains. |
| `exclude_domains` | Drop results from these domains. Up to 100 domains. |
| `languages` | Keep pages in these language codes, such as `["en", "de"]`. Codes are lowercase, and `no` (Norwegian) is included. |
| `date_from` | Earliest publish date, `2026-11-01` or an ISO 8601 date-time. |
| `date_to` | Latest publish date. A date alone includes that whole day (UTC). |

Any other field is rejected. The configuration is checked before any request is sent. Two entries
with the same query text must have the same filters, in any order. Otherwise the sync rejects the
configuration, because each query text must map to one set of results.

Discovery and the connection test read the configuration only. They send no request and spend no
credits.

## Writing the configuration in Mage

- Write `queries` as a real list: a YAML list or a JSON array. A string such as `"query one, query two"` is rejected.
- Quote `no` in YAML. Unquoted, YAML reads `no` as `false`, and the source rejects it. Use `languages: ['no']`.
- Quote date strings, such as `"2026-11-01"`, so YAML tools never read them as date values.
- Mage renders block configuration with Jinja before it reads the YAML. Keep `{{`, `{%`, and `{#` out of query text, because Jinja changes or breaks them.

```yaml
queries:
  - "webhook signature verification"
  - query: "open source data pipeline tools"
    include_domains: ["github.com"]
    languages: ['en', 'no']
    date_from: "2026-11-01"
    date_to: "2026-11-30"
```

## Streams

The `search_results` stream has one row per search result for each query. Replication is
`FULL_TABLE`, and the key properties are `query` and `url`.

| Column | Description |
| --- | --- |
| `query` | The search text as configured. Every row includes it, so query text is part of the output. |
| `url` | Link to the result. |
| `title` | Result title, or `null`. |
| `description` | Short summary of the result, or `null`. |
| `published_at` | Publish date-time, or `null` when Context.dev does not know it. |
| `rank` | Position of the result in that search's response, starting at 1. |

Each result needs a `url` string. `title`, `description`, and `published_at` may be missing or
`null`. A result that is not an object, or has no valid `url`, fails the sync.

If a query returns the same URL twice, only the first copy is kept.

## Credits

Context.dev prices web search per 10 results. Searches with no matches are free. See
[Search the web](https://docs.context.dev/search/web.md) for current pricing.

Fetching sample data runs one search, so it can spend credits. The sample uses only the first query,
with a limit of at most 10.

A failed sync can still use credits. Searches that succeed before the failure can be charged, but the
sync writes no rows.

## Failure handling

- The sync stops at the first failed search, whatever the error. Examples: a timeout (HTTP 408), a
  credit, key, permission, or rate-limit error (401, 402, 403, 429), a server error, a network
  error, a redirect, or a response without a valid results list. No later searches are sent.
- A failed sync writes no rows, including rows from searches that succeeded earlier.
- A malformed result stops the sync. An empty results list is a successful search with no rows.
- Redirects are not followed, so the API key is never sent to another host.
- The source does not retry. Running the sync again sends every search again.
- Error messages give the search number, the HTTP status, and Context.dev's error code when the
  response has one. They do not include the key, the query text, or the response body.

## Testing the connection

Testing the connection checks the configuration only and sends no request. An invalid key is
reported by the first search, not by the connection test.
