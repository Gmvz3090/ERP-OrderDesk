# OrderDesk

OrderDesk takes purchase orders from email and saves them as drafts in a local ERP sandbox. It handles the part of order entry where someone has to copy part numbers and quantities from email, check the catalog, and catch repeats before they become duplicate orders.

[Watch the demo](docs/orderdesk-demo.mp4)

![Purchase order review screen](docs/orderdesk.png)

## Run it

You need Python 3.11 or newer. There are no Python dependencies to install.

```sh
python3 -m orderdesk --seed
```

Open <http://127.0.0.1:8767>. The sample inbox has six orders and exceptions to explore. You can also import [sample.eml](data/sample.eml) to create another draft. **Export drafts** downloads the ledger as JSON.

For an empty inbox, omit `--seed` and point `--db` at a new database file.

## Order flow

An email with a subject like `PO NL-4920` and rows like `BRG-6205 | 120 pcs` can go straight to a draft. The sender must be in the customer registry, and every item has to pass the catalog, unit and stock checks. The draft and its activity log are saved in one SQLite transaction.

For regular email in Polish or English, an optional model proposes line items. The app checks each proposal against the source email and shows the matching line in the review screen. An operator can edit, approve or close the case. Importing the same email again opens its existing record. A second draft with the same customer and PO is blocked.

The catalog and sample orders are synthetic. Stock is a fixed snapshot, and drafts stay in SQLite. Attachments are flagged for someone to inspect in the original email. See the [pilot notes](docs/pilot.md) for what would change with a live ERP.

## Run with Qwen3

Download the [Qwen3-8B Q4_K_M weights](https://huggingface.co/Qwen/Qwen3-8B-GGUF/tree/7c41481f57cb95916b40956ab2f0b139b296d974) and put the GGUF file in `models/`. Start [llama.cpp](https://github.com/ggml-org/llama.cpp/releases/tag/b12930).

```sh
llama-server -m models/Qwen3-8B-Q4_K_M.gguf \
  --alias qwen3-8b --host 127.0.0.1 --port 8089 --reasoning off -c 4096 -np 1
```

In a second terminal, start OrderDesk with a separate database. A fresh database lets the sample orders run through the model on import.

```sh
ORDERDESK_LLM_URL=http://127.0.0.1:8089/v1 \
  python3 -m orderdesk --seed --db .orderdesk/assisted.sqlite3 --port 8768
```

Open <http://127.0.0.1:8768> and select **Our purchase order NL-4922**. The app should show two proposed lines and let you check them against the email before creating the draft.

## Checks

On 23 synthetic messages, Qwen3-8B and the source checks recovered the complete PO and line items on all 13 free-text cases. The template-only baseline recovered 1 of 13. This includes a negated item, three slash-separated lines and the Polish quantity word *dwadzieścia*. All 23 messages followed the expected review or draft route, and only the two valid template orders created drafts automatically. The 13/13 result is for this synthetic fixture; real customer messages need a separate evaluation.

```sh
python3 -m unittest discover -s tests -v
python3 -m orderdesk.evaluate
ORDERDESK_LLM_URL=http://127.0.0.1:8089/v1 \
  python3 -m orderdesk.evaluate --require-model --out .orderdesk/replay.json
```

[Case-by-case results](docs/evaluation.json)
