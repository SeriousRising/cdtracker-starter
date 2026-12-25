# CD Tracker

A self-hosted web app for a physical CD collection. Scan a barcode with a phone, pick the match, and
the album lands on a cover-art shelf with its year, genre, tracklist, rating and rip status.

It is one Python file on the standard library, a SQLite database, and a web page the same file serves.
There is no build step and no account.

**Building something similar for Blu-rays?** Give your coding agent
[docs/BLURAY_ADAPTATION.md](docs/BLURAY_ADAPTATION.md). It covers movie barcode lookup, reading covers,
the data model and building an Android APK.

![Collection shelf, dark theme](docs/screenshots/shelf-dark.webp)

| Scan (phone) | Shelf (phone) | Album (phone) |
|---|---|---|
| ![Live barcode viewfinder](docs/screenshots/phone-scan.webp) | ![Phone shelf](docs/screenshots/phone-shelf.webp) | ![Phone album detail](docs/screenshots/phone-detail.webp) |

A barcode can match several pressings, so you choose. Albums you already have are marked.

![Barcode matches](docs/screenshots/candidates.webp)

![Album detail with tracklist](docs/screenshots/detail.webp)

![Light theme](docs/screenshots/shelf-light.webp)

The screenshots use a demo collection, and the scan shot uses a simulated camera.

## Run it

Python 3.12 is what it is tested on. The app creates an empty `cds.db` when it starts.

```sh
python3 cdtracker.py serve          # http://127.0.0.1:8767
```

Optional: start with a list, then fetch covers and details. MusicBrainz allows about one request per
second and sometimes answers 503, so 18 albums took about two minutes. Run `enrich` again to fill gaps.

```sh
echo '[{"artist":"Radiohead","album":"OK Computer"}]' > mine.json
python3 cdtracker.py import mine.json
python3 cdtracker.py enrich
```

`import` ends by scanning the music folder, so set `MUSIC` first (below) or expect an error there after
the albums are saved.

Photo decoding on the server uses `zbarimg` and `tesseract`; Pillow makes it faster and ImageMagick is
the fallback. On Debian or Ubuntu:

```sh
sudo apt install zbar-tools tesseract-ocr python3-pil imagemagick
```

### Use it from a phone

```sh
CDTRACKER_HOST=0.0.0.0 CDTRACKER_ALLOWED_HOSTS=192.168.1.20 python3 cdtracker.py serve
```

Use your server's own address. Requests for any host not listed get a 403.

Browsers only allow the live camera on HTTPS (or localhost). Over plain HTTP the Scan button opens the
phone's camera app and uploads a photo instead. For live scanning, put an HTTPS reverse proxy such as
Caddy in front.

**There is no login.** Anyone who can reach the port can edit or delete the collection. Keep it on a
private network or VPN.

### Settings

| Setting | Meaning |
|---|---|
| `MUSIC` (constant near the top of `cdtracker.py`) | Folder of ripped music, laid out `Artist/Album/`. Default `/mnt/nas-music` |
| `CDTRACKER_HOST` | Address to listen on. Default `127.0.0.1` |
| `CDTRACKER_ALLOWED_HOSTS` | Extra host names or IPs to accept, comma separated |
| `CDT_LLM_URL`, `CDT_LLM_MODEL`, `CDT_LLM_KEY`, `CDT_LLM_REASONING_EFFORT` | OpenAI-compatible endpoint for recommendations. Everything else works without it |
| `CDT_RATINGS_URL`, `CDT_LISTENING_URL` | Optional JSON feeds of album ratings and play history for recommendations. Safe to ignore |

## How it works

```
phone camera ── digits ──> /api/barcode ──────┐
     └── photo (no live camera) ──> /api/barcode-photo
                                     zbar, then OCR of the printed digits
                                              │
                           MusicBrainz + iTunes, in parallel
                                              │
                        candidates ── you pick one ──> /api/add ──> SQLite
                                                                      │
                             background: cover, year, genre, tracklist┘
```

1. **Scan.** The page uses the browser's `BarcodeDetector` where it exists (Chrome on Android) and the
   bundled `html5-qrcode` elsewhere. If neither can run, it uploads a photo, which the server tries with
   zbar at several crops and rotations, then by reading the digits under the bars with Tesseract. Digits
   must pass the barcode check digit, which removes most misreads.
2. **Look up.** `barcode_lookup()` asks MusicBrainz and iTunes together, tries the 12-digit and
   zero-padded 13-digit forms, and merges duplicates. One match is added at once; several are shown.
3. **Add.** `/api/add` saves the row first, then checks whether the album is already ripped. If that
   check fails, the album stays saved and you get a warning.
4. **Enrich.** A background thread fills in cover art and details from iTunes, MusicBrainz, the Cover Art
   Archive and Wikipedia, with a rate limit for each. Covers go in `covers/`.
5. **Match rips.** `scan_rips()` walks `MUSIC` and fuzzy-matches folder names to albums. A folder counts
   for new albums only if it holds a rip `.log` (the CD ripper `whipper` writes one), and short or tiny rips are flagged for checking. For FLAC
   and WAV rips it reads track lengths from the files.
6. **Recommend.** The optional LLM call sends what you own, want, dismissed and rated, and stores its
   suggestions as albums you can move to the wishlist.

An album's status is `recommended`, `wanted`, `ordered`, `owned` or `dismissed`.

### Where things are

| Path | What |
|---|---|
| `cdtracker.py` | Everything: database, lookups, HTTP server, and the page (HTML, CSS and JS in `PAGE`) |
| `static/` | Font, icons, `html5-qrcode` |
| `test_cdtracker.py`, `test_notifications.js` | Server and page tests, all offline |

### API

JSON in and out. POST needs `Content-Type: application/json`, except the photo upload.

| Call | Does |
|---|---|
| `GET /api/cds` | Every album |
| `GET /api/export.json`, `/api/export.csv` | Download the collection |
| `GET /cover/<id>` | Cover image |
| `GET /api/enrich-status` | Progress of the background fetch |
| `POST /api/barcode` `{"upc":"720642442524"}` | Candidates for a barcode |
| `POST /api/barcode-photo` (raw image, 10 MB limit) | Candidates from a photo |
| `POST /api/add` `{"artist","album",...}` | Add an album |
| `POST /api/edit`, `/api/rate`, `/api/status`, `/api/rip-status`, `/api/delete` | Change one album by `id` |
| `POST /api/scan`, `/api/enrich`, `/api/tracklist`, `/api/recommend`, `/api/clear-recommended` | Run a job |

## Tests

```sh
python3 -m unittest test_cdtracker -q
node --test test_notifications.js
```

## License

[MIT](LICENSE). The bundled `html5-qrcode` is Apache 2.0 and the Archivo font is under the SIL Open Font
License; both texts are in `static/licenses/`. Album covers in the screenshots belong to their owners.
