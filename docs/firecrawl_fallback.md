# Firecrawl Fallback

This project now supports an optional Firecrawl HTML fallback for PDP detail crawling.

The crawl order is:

1. `requests` tries a direct HTML fetch for the PDP first.
2. If direct HTML is blocked or too sparse, Playwright loads the page and extracts detail fields.
3. If Playwright hits a challenge page, or the extracted detail bundle still looks too sparse, the crawler can ask Firecrawl for `rawHtml/html`.
4. The existing HTML parser is reused against every layer, so downstream CSV output stays the same.

This fallback is intended for pages you are authorized to capture. It is not wired as a challenge-bypass workflow.

## Setup

Install dependencies:

```powershell
pip install -r requirements.txt
```

Provide a Firecrawl API key with either:

```powershell
$env:FIRECRAWL_API_KEY = "fc-your-key"
```

or:

```powershell
python run_detail_crawl.py --firecrawl-api-key fc-your-key
```

## Example

```powershell
python run_detail_crawl.py `
  --input output/kitchen_dining_chairs_list_result.csv `
  --curl-file txt/wayfair.txt `
  --proxy http://127.0.0.1:10809 `
  --firecrawl-wait-for-ms 5000
```

## Output Columns

When fallback is used, the detail CSV may include:

- `detail_capture_source`: `playwright` or `firecrawl`
- `detail_fallback_error`: why the Firecrawl fallback could not help on that row
