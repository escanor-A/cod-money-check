# cod-money-check

**فين فلوس الشحن؟** Where the cash on delivery money went.

A small command line tool for Egyptian online stores. It reads two files you
already have, the courier's settlement statement and your store's order export,
and writes one report with two numbers: **what the courier still owes you**, and
**what refused orders are costing you**.

No account, no internet, no dependencies. One Python file, standard library only.

Open [`report_example.html`](report_example.html) in a browser to see the report it writes, run on the sample data.

## Why this exists

Most online orders in Egypt are paid cash on delivery. The customer pays the
courier, the courier holds the cash, deducts its fees, and transfers later. The
only proof of what you are owed is the courier's own statement, hundreds of rows
long, and almost nobody checks it line by line.

Bosta's published price list (`bosta.co/en-eg/pricing`, checked December 2026, before VAT):

| Service | Cairo | Alexandria | Delta and Canal | Upper Egypt and Red Sea |
| --- | --- | --- | --- | --- |
| Delivery, small and medium | 97 | 102 | 110 | 140 |
| RTO and cash collection | 87 | 87 | 87 | 87 |

So every refused order costs at least EGP 87 before the failed delivery attempt
is counted. A hundred refusals a month is EGP 8,700, and it never appears as a
line in anyone's books. The same goes the other way: a delivered order that was
paid short, or charged a fee above your agreed rate, is money you earned and did
not receive.

## What it checks

| Check | What it means |
| --- | --- |
| Delivered, not on the statement | Your order says delivered. There is no line for it anywhere on the statement. |
| Delivered, no cash recorded | The line exists but nothing was collected. |
| Collected less than the order value | The courier collected less than the order was worth. |
| Shipping fee above your agreed rate | The fee on the line is higher than the rate for that governorate in your `rates.json`. |
| COD fee above your agreed rate | Same, for a percentage collection fee, if you have one. |
| Return fee on a delivered order | Your order is delivered; the statement charges a return. |
| Statement line with no matching order | A shipment on the statement that is not in your export. Usually a typo, sometimes another seller's line. |
| Same shipment appears twice | Two lines for one tracking number, both with cash. |

It also reports the cost of refused orders by governorate, and phone numbers
that refused more than once, because those are the two things a seller can
actually act on.

## Run it

```bash
# see it work on the sample files that ship with it
python3 cod_money_check.py demo

# your own files
python3 cod_money_check.py check \
    --orders orders.csv \
    --statement bosta_statement.csv \
    --rates rates.json
```

You get a folder with two files:

- `report/report.html` opens in any browser, offline, and is safe to print or send to your accountant.
- `report/claims.csv` is the list you send the courier's account manager: one row per claimable problem with the amount.

The exit code is `1` when it found something and `0` when the statement is clean,
so it can be dropped into a script later.

## The two files

**Your order export.** From Shopify, WooCommerce, EasyOrders or whatever you use.
Only two columns are required: a tracking number and a status. These are used
when present: order id, COD amount, governorate, order date, customer phone, product.

**The courier's statement.** From the courier's dashboard or your account manager.
Required: tracking number and the collected amount. Used when present: shipping
fee, COD fee, return fee, net transfer, payout date.

Messy exports are expected. A statement that opens with a title row ("كشف حساب من
1/11 إلى 30/11") still works: the header row is found on its own. A totals row at
the bottom ("الإجمالي", "Total") is skipped and counted, not read as a shipment.

Column names are guessed, in English and in Arabic, because the two never match
between couriers. If a column is guessed wrong, look at what it detected and pin
it:

```bash
python3 cod_money_check.py inspect --file bosta_statement.csv --kind statement
```

That prints the mapping. Copy it into a JSON file and pass `--map mapping.json`:

```json
{
  "statement": { "tracking": "AWB", "collected": "COD Value" },
  "orders": { "tracking": "Tracking No", "status": "Order State" }
}
```

## Your agreed rates

The fees you agreed are in your contract, not in the statement, so the tool needs
them from you. `sample_rates.json` is a working example:

```json
{
  "currency": "EGP",
  "tolerance_egp": 1.0,
  "rto_fee": 87.0,
  "cod_fee_percent": 0.0,
  "delivery_fee_default": 97.0,
  "delivery_fee_by_governorate": {
    "القاهرة": 97, "الجيزة": 97, "الإسكندرية": 102, "أسوان": 140
  },
  "count_delivery_fee_on_refusal": false
}
```

Anything you leave out is simply not checked. `tolerance_egp` stops one pound of
rounding from becoming a claim.

## Tests

```bash
python3 -m unittest test_cod_money_check -v
```

31 tests, covering Arabic and English headers, Arabic-Indic digits, Windows
`cp1256` files, day-first dates, statements that open with a title row, totals
rows, failed-delivery statuses that must not read as delivered, each of the
checks, and the two end to end runs.

## What it does not do yet

Being straight about the limits, because a tool that quietly guesses is worse
than no tool:

- **It has not been run on a real courier statement yet.** I had no access to one. The sample files are synthetic, built from the fields Bosta publishes, and they are labelled as samples. The first real Bosta, Aramex, Mylerz or R2S statement you run through it is the real test, and its column mapping may need one adjustment.
- No download from any courier dashboard. You export the statement yourself.
- Matching is by tracking number only. If a statement has no tracking number, it cannot match.
- One currency, no tax calculation, no accounting. This is a checking tool, not a ledger.
- It does not send the claim. It writes the CSV you send.
- Refused orders are counted from the status column. If your store marks refusals differently, the refusal numbers will be off.

## Roadmap, in the order I would do it

1. Column presets for Bosta, Aramex, Mylerz and R2S, so no mapping file is needed for the big four.
2. A one page PDF of the claim, ready to email.
3. Month over month: is the same governorate getting worse.
4. A ready WhatsApp message with the claim summary for the account manager.

## Licence

MIT. Use it, sell it, change it.
