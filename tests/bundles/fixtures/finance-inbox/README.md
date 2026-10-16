# Finance demo fixtures

Cumulative spending data for `tests/bundles/bundle.finance.yaml`: one JSON file
per transaction (`id`, `type`, `merchant`, `amount`, `timestamp`), in two batch
folders, `batch-1/` (10 files) and `batch-2/` (2 files).

The demo copies `batch-1/*` into the active inbox directory and runs a poll
cycle, then copies `batch-2/*` into the same directory and runs another, so
`m.total_spending` crosses the $1000 threshold within one 24h window.
`tests/test_finance_demo_e2e.py` runs that choreography and holds its totals.
The adapter's `recursive: false` default means the batch folders are not polled
themselves; the choreography copies individual transactions into the inbox root.
