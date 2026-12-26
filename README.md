# ClipCloud Batch

Makes AI images from a list of prompts. Paste the prompts or open a CSV or Excel table, choose a
style, and the images are saved to a folder. Works on Windows, macOS and Linux, as an app or from the
command line.

![Prompts, style, price and the start button](https://raw.githubusercontent.com/alexmrgit/clipcloud-batch/main/docs/prompts.jpg)

The images are made by [ClipCloud](https://clipcloud.cliplabs.top/). A free key gives 25 images a day,
paid images cost from $0.0005 each ([prices](https://clipcloud.cliplabs.top/pricing/)).

## Download

| System | File |
|---|---|
| Windows 10 and 11 | [ClipCloud-Batch-Windows.exe](https://github.com/alexmrgit/clipcloud-batch/releases/latest/download/ClipCloud-Batch-Windows.exe) |
| macOS, Apple silicon (M1 and newer) | [ClipCloud-Batch-macOS-Apple-Silicon.dmg](https://github.com/alexmrgit/clipcloud-batch/releases/latest/download/ClipCloud-Batch-macOS-Apple-Silicon.dmg) |
| macOS, Intel | [ClipCloud-Batch-macOS-Intel.dmg](https://github.com/alexmrgit/clipcloud-batch/releases/latest/download/ClipCloud-Batch-macOS-Intel.dmg) |
| Linux, x64 | [ClipCloud-Batch-Linux-x64.tar.gz](https://github.com/alexmrgit/clipcloud-batch/releases/latest/download/ClipCloud-Batch-Linux-x64.tar.gz) |

Nothing else has to be installed. The apps are not signed, so the system asks once:

- **Windows:** "Windows protected your PC". Click "More info", then "Run anyway".
- **macOS:** drag the app to Applications and open it. After the warning go to System Settings,
  Privacy & Security, and click "Open Anyway".
- **Linux:** unpack the file and run `./clipcloud-batch`. The window opens in your browser. To close the
  program, choose Quit in its menu.

With Python 3.9 or newer you can install it with pip instead:

```bash
pipx install clipcloud-batch
clipcloud-batch gui
```

## How to use it

1. Get a key at the [ClipCloud panel](https://clipcloud.cliplabs.top/panel/) or from
   [@clipcloudbot](https://t.me/clipcloudbot) and paste it on the start page.
2. Paste prompts, one per line, or open a table. You can fix any row right there: the text, the style,
   the number of images, the file name.
3. Choose a style and a folder. The price is shown before you start.
4. Press "Try the first 3 rows" to see how the images look, or make all of them.

![Choosing a style](https://raw.githubusercontent.com/alexmrgit/clipcloud-batch/main/docs/styles.jpg)

Images appear as they are ready. Open one to see it large, change its prompt or style and make it again.
The old picture is kept.

![A finished batch](https://raw.githubusercontent.com/alexmrgit/clipcloud-batch/main/docs/batch.jpg)

You can stop, close the program or lose the connection at any time. Open the batch later and press the
button to go on: rows that were already sent are not sent or charged again.

Some rows may need your decision:

| Status | What happened | What you can do |
|---|---|---|
| Blocked | The content filter stopped the prompt. It is not charged. | Change the text and send it again |
| Failed | The image was not made. | Send it again |
| Lost | ClipCloud answers with an error about this image. It may still come. | Check it again for free |
| Not sure | The connection broke while the row was being sent. It may have been charged. | Check the history in the ClipCloud panel, then decide |

## The table

CSV, Excel (.xlsx), TSV and TXT files work. Only the prompt column is required.

| Column | What it holds | If empty |
|---|---|---|
| prompt | what to draw | the row is skipped |
| style | a ClipCloud style or a common word: watercolor, photo, pixel art, vertical | the style from the settings |
| count | number of images, 1 to 10 | 1 |
| negative | what to avoid | the general setting |
| filename | file name, with a folder if you like: `cats/tabby` | `0007-a-red-fox` |

Other column names are recognized too (description, title, look, "Промпт", "Stil"). If a column was
matched wrong, change it under "Columns".

- A TXT file has one prompt per line.
- A CSV file without a header row is read as one prompt per line, commas included.
- Row numbers are the same as in Excel.
- Save CSV files from Excel as "CSV UTF-8".

The folder gets the images and `results.csv` with the file, status and price of every row. It also has a
hidden file `.clipcloud-batch.sqlite`. Keep it until the batch is done: it remembers what was sent.
Files that are already in the folder are never overwritten.

## Command line

```bash
export CLIPCLOUD_API_KEY=clip-...            # PowerShell: $env:CLIPCLOUD_API_KEY="clip-..."

clipcloud-batch example                      # writes prompts.csv to start from
clipcloud-batch plan prompts.csv             # shows the price, sends nothing
clipcloud-batch run prompts.csv              # makes the images in "prompts images"
clipcloud-batch run -o "prompts images"      # continues a stopped batch
clipcloud-batch status "prompts images"      # shows the rows that are not done
clipcloud-batch styles                       # lists styles, sizes and prices
```

| Option of `run` | What it does |
|---|---|
| `-o folder` | output folder |
| `--style HD-HQ` | style for rows without one |
| `--count 4` | images per row, 1 to 10 |
| `--format png` | `webp` (as made), `png` or `jpg` |
| `--free-only` | sends only what today's free images cover |
| `--max-usd 1` | sends rows only up to this price; if a price cannot be read, sends nothing |
| `--name "{style}/{row}"` | file names: `{row}`, `{prompt}`, `{style}` |
| `--col style=Look` | takes the style from the column "Look" |
| `--header yes` | the first row holds column names (`no`: it is a prompt) |
| `--unknown-style default` | rows with an unknown style use `--style` instead of being skipped |
| `--sheet Name` | sheet of an Excel file |
| `-y` | starts without asking |

Rows with a problem are sent again only when you ask:

```bash
clipcloud-batch censored images                    # writes censored.csv, fill in new_prompt
clipcloud-batch retry images --from images/censored.csv
clipcloud-batch retry images --all-failed
clipcloud-batch retry images --all-lost --recheck  # asks about the same images again, free
clipcloud-batch retry images --rows 9 --resend-uncertain   # may charge twice
```

The Linux and macOS apps accept the same commands, for example `./clipcloud-batch run prompts.csv`.
On Windows use the pip version for the command line.

## api.market and Apify

You can also pay through [api.market](https://api.market/) or [Apify](https://apify.com/). In the window
click the account button at the top. On the command line add `--route apimarket` (key in
`API_MARKET_KEY`) or `--route apify` (token in `APIFY_TOKEN`). The prices are theirs, and the free images
work only with a ClipCloud key.

## Good to know

- An image takes 1 to 15 minutes. Rows are made in parallel: 50 rows took about 4 minutes in a test.
- ClipCloud uses the paid balance first and the free images after it.
- Free images wait in a slower queue.
- English prompts give the best results.
- A saved key is stored as plain text in `~/.config/clipcloud-batch/keys.json`.
- The window is a local page on 127.0.0.1. Other computers cannot open it.
- On a server without a screen run `clipcloud-batch gui --port 8765 --no-browser`, then
  `ssh -L 8765:127.0.0.1:8765 server` on your computer, and open http://127.0.0.1:8765/.
- `CLIPCLOUD_BASE_URL` sets another API address, for example the mirror
  `https://clipcloud-rumirror.clipai.pro`.
- `--soft-id N` or `CLIPCLOUD_SOFT_ID` adds your ClipCloud developer id. It is off by default.

## Development

```bash
python -m venv .venv
.venv/bin/pip install -e ".[test]"
.venv/bin/pytest
.venv/bin/python tools/demo.py       # the window with a pretend server: no key, no cost
```

To build the app for your system:

```bash
pip install -r packaging/requirements.txt
pyinstaller packaging/clipcloud-batch.spec
```

GitHub Actions builds all of them when a version tag is pushed. The code is in `src/clipcloud_batch`:
`runner.py` sends the rows, `journal.py` remembers their state, `routes.py` talks to ClipCloud, api.market
and Apify, `table.py` reads tables, `gui.py` and `web/` are the window, `desktop.py` is the app.

License: MIT.
