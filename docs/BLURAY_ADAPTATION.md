# Adapting CD Tracker to Blu-ray movies, with an Android APK

This is a brief for a coding agent. The goal: the owner points an Android phone at a Blu-ray case, the app
identifies the movie and edition, and it joins a collection like the CD one in this repo.

Facts here were checked on 2026-12-24 against live services or official docs. Items marked **untested**
were not run.

## Ask the owner first

1. **Is there an always-on computer at home** (PC, NAS, Raspberry Pi)? This decides the architecture.
   - **Yes: keep this Python server and make the APK a thin shell around its page.** Least work, usable from
     any device, and the phone is not the only copy. The rest of this file assumes this.
   - **No: build a phone-only app.** Use Kotlin, Room and the lookup steps below. Take the data model and
     flow from this repo, not the code. Add export on day one, because losing the phone loses the collection.
     Call TheDiscDb first: it needs no key and also serves covers, at `https://thediscdb.com/images/` plus the
     release's `imageUrl`. For everything else, have the user paste their own free TMDB token into a settings
     screen. Never put a token in the source or the APK. Google's scanner is used as shown below, without the
     WebView.
2. **What does "scan the label" mean to them?** The barcode on the back is far more reliable than the
   cover. Build that first and add cover reading only for discs without a usable barcode.
3. **Do 4K, Blu-ray, DVD and steelbook copies of one film count as separate items?** Assume yes.
4. **Do they rip discs?** If not, delete the rip code.

## Identifying a movie from its barcode

This is the part that differs most. MusicBrainz maps barcodes to albums. **TMDB, the usual movie database,
has no barcode lookup**: its find-by-ID call accepts IMDb, TVDB, Wikidata and social IDs only. So go from
barcode to title elsewhere, then to TMDB for details.

| Step | Source | Key | Notes |
|---|---|---|---|
| 1 | [TheDiscDb](https://thediscdb.com) GraphQL, `POST https://thediscdb.com/graphql` | none | Gives the exact edition and the TMDB ID, so there is no guessing. Data is MIT licensed at [TheDiscDb/data](https://github.com/TheDiscDb/data) |
| 2 | [UPCitemdb](https://www.upcitemdb.com/wp/docs/main/development/getting-started/) trial | none | Shop titles only. 100 lookups a day and 6 a minute per IP |
| 3 | [TMDB search](https://developer.themoviedb.org/reference/search-movie) using the cleaned title | free | Always let the owner confirm this one |
| 4 | Typed title, or cover reading (below), then TMDB search | | |

**Coverage as measured:** TheDiscDb holds about 2,230 distinct film barcodes, and about 94% of its film
releases are US. It is precise but small, so many discs will miss. UPCitemdb knew 14 of 18 discs sampled at
random from TheDiscDb. That sample leans American, so expect worse for European discs. Test with 20 of
the owner's own discs before settling on sources; Barcode Lookup and similar paid services are the fallback.

TheDiscDb's GraphQL address is not advertised on its site, though community clients use it. Treat it as
liable to change, send a descriptive User-Agent, and cache results. If it goes away, build a
barcode-to-TMDB table from `data/movie/*/*/release.json` (`Upc`) and the `metadata.json` one level up
(`ExternalIds.Tmdb`).

### Traps found while testing

- **One barcode can be several films.** 108 of the 2,234 film barcodes cover more than one.
  `883929790708` returns three Matrix films. Do not assume one scan is one movie, or that the list is
  complete: that box is sold as a 4-film set. Let the owner add a missing film.
- **Leading zeros matter.** `883929790708` matches and `0883929790708` returns nothing. Scanners may
  report a US code either way, so try both. `_barcode_variants()` already does.
- **Placeholder barcodes exist.** `000000000000` passes the check digit and returns *A Boy Named Charlie
  Brown*. Reject all-zero codes.
- **Shop titles are messy**, for example `Brewster s Millions [Blu-ray]` and
  `Warner Bros. Matrix, The 4-Film Déjà Vu Collection [uhd]`. Cleaning helps, but some will search badly.
- **This app adds a single match without asking** (`showCandidates()` in the page). That suits
  MusicBrainz. Keep it for TheDiscDb and turn it off for title-search matches.

### Lookup code to start from

Standard library only, in this repo's style. Steps 1 and 2 were run against the live services. Step 3 is
**untested** because it needs a token.

```python
import json, os, re, urllib.error, urllib.parse, urllib.request

UA = {"User-Agent": "disc-shelf/1.0 (personal collection)"}
DISCDB_QUERY = """query($u:String!){mediaItems(first:20,where:{releases:{some:{upc:{eq:$u}}}}){nodes{
  title year type externalids{tmdb imdb} releases{title upc}}}}"""


def get_json(url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    extra = {"Content-Type": "application/json"} if data else {}
    req = urllib.request.Request(url, data, {**UA, **extra, **(headers or {})})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.load(r)


def valid_gtin(d):
    if not re.fullmatch(r"\d{8}|\d{12,14}", d) or not d.strip("0"):
        return False
    total = sum(int(c) * (3 if i % 2 else 1) for i, c in enumerate(reversed(d[:-1]), 1))
    return (10 - total % 10) % 10 == int(d[-1])


def variants(d):
    if len(d) == 13 and d[0] == "0":
        return [d, d[1:]]
    return [d, "0" + d] if len(d) == 12 else [d]


def discdb_lookup(upc):
    """Every film in the box, with TMDB IDs and the edition name."""
    reply = get_json("https://thediscdb.com/graphql", {"query": DISCDB_QUERY, "variables": {"u": upc}})
    if reply.get("errors"):
        raise ValueError(reply["errors"][0].get("message", "TheDiscDb query failed"))
    out = []
    for n in reply["data"]["mediaItems"]["nodes"]:
        edition = next((r["title"] for r in n["releases"] if r["upc"] == upc), None)
        out.append({"title": n["title"], "year": n["year"], "type": n["type"],
                    "tmdb_id": (n["externalids"] or {}).get("tmdb"), "edition": edition,
                    "upc": upc, "source": "thediscdb"})
    return out


def clean_title(raw):
    """Turn a shop listing into something TMDB can search."""
    t = re.sub(r"[\[(].*?[\])]", " ", raw)
    t = re.split(r"\s{2,}(?=\w)", t.strip())[0]          # "Fast Five  Universal Studios  Action"
    t = re.sub(r"\b(blu-?ray|dvd|4k|uhd|ultra hd|digital(?: copy)?|steelbook|widescreen|disc)\b", " ", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip(" -+/:")


def upcitemdb_lookup(upc):
    reply = get_json("https://api.upcitemdb.com/prod/trial/lookup?upc=" + urllib.parse.quote(upc))
    return [{"title": clean_title(i["title"]), "raw_title": i["title"], "upc": upc,
             "source": "upcitemdb", "confirm": True} for i in reply.get("items") or []]


def tmdb_search(title, year=None):
    q = {"query": title, **({"year": year} if year else {})}
    reply = get_json("https://api.themoviedb.org/3/search/movie?" + urllib.parse.urlencode(q),
                     headers={"Authorization": "Bearer " + os.environ["TMDB_TOKEN"]})
    return [{"title": m["title"], "year": (m.get("release_date") or "")[:4], "tmdb_id": m["id"],
             "cover_url": m.get("poster_path") and "https://image.tmdb.org/t/p/w500" + m["poster_path"],
             "confirm": True} for m in reply["results"][:5]]


def barcode_lookup(upc):
    if not valid_gtin(upc):
        return {"error": "not a product barcode", "candidates": []}
    failed = False
    for source in (discdb_lookup, upcitemdb_lookup):
        for v in variants(upc):
            try:
                hits = source(v)
            except (OSError, ValueError, KeyError, TypeError):   # includes HTTP 429 from UPCitemdb
                failed = True
                break
            if hits:
                return {"candidates": hits}
    if failed:
        return {"error": "a lookup service is unavailable, try again shortly", "candidates": []}
    return {"candidates": []}


if __name__ == "__main__":
    assert valid_gtin("883929790708") and not valid_gtin("883929790709") and not valid_gtin("0" * 12)
    assert clean_title("Brewster s Millions [Blu-ray]") == "Brewster s Millions"
    assert clean_title("Fast Five (Blu-ray + Digital Copy)  Universal Studios  Action & Adventure") == "Fast Five"
    assert clean_title("The Hunger Games: Mockingjay Part 2 (blu-ray Disc)") == "The Hunger Games: Mockingjay Part 2"
    for code in ("0883929790708", "032429244482"):
        print(json.dumps(barcode_lookup(code), indent=1))
```

Look up every barcode in your own database first, so a rescan costs nothing. In "Keep scanning" mode the
UPCitemdb limit of 6 a minute will bite: save the raw barcode at once and resolve it in the background.

With a TMDB ID, `GET /3/movie/{id}?append_to_response=credits,release_dates` gives poster, runtime,
genres, director and certification (**untested**). TMDB is free for non-commercial use. The app must
show the TMDB logo and this notice on an About screen: "This product uses the TMDB API but is not endorsed
or certified by TMDB." Slow down when it answers `429`.

## Reading the cover or spine

Use this for discs without a barcode, such as loose discs, rentals and slipcovers. It produces a search,
never an automatic add.

1. **On the phone:** ML Kit text recognition, `com.google.mlkit:text-recognition:16.0.1` (bundled, about
   4 MB per architecture, API 23+). Letters should be at least 16 by 16 pixels. Take the largest text
   blocks, drop words such as Blu-ray, 4K and Digital, and fill the search box. Film logos are heavily
   stylised, so expect misses. Spines are usually plainer; rotate the photo so the text is horizontal.
2. **Vision model:** send the photo to a vision-capable LLM and ask for JSON with `title`, `year`, `format`
   and `edition`, using null when unsure. `recommend()` shows how this app calls an OpenAI-compatible
   endpoint. It should cope better with logos, but costs money and uploads the photo.
3. Send either result through TMDB search and show posters to choose from. Never store a model's title or
   year without a TMDB match, because it can invent them.

Read the format (4K, Blu-ray, 3D) and region from the case, or ask. A barcode alone often does not say.

## Data model

CD Tracker has one table where `(artist, album)` is unique. That fails here: the same film in 4K and on
Blu-ray is two items, and a box set is one item with several films. Use:

```sql
CREATE TABLE discs(                 -- one thing on the shelf
  id INTEGER PRIMARY KEY,
  title TEXT NOT NULL,              -- "The Matrix 4-Film Collection"
  upc TEXT,                         -- digits, not unique: people own duplicates
  format TEXT,                      -- 4K | Blu-ray | Blu-ray 3D | DVD
  edition TEXT, region TEXT,        -- "Steelbook" ; A | B | C | free
  status TEXT NOT NULL DEFAULT 'owned',
  rating INTEGER, notes TEXT, location TEXT, cover TEXT,
  added TEXT DEFAULT (date('now')));
CREATE TABLE films(tmdb_id INTEGER PRIMARY KEY, title TEXT NOT NULL, year INTEGER,
  runtime_min INTEGER, director TEXT, genres TEXT, overview TEXT, poster TEXT);
CREATE TABLE disc_films(disc_id INTEGER REFERENCES discs(id) ON DELETE CASCADE,
  tmdb_id INTEGER REFERENCES films(tmdb_id), PRIMARY KEY(disc_id, tmdb_id));
```

SQLite enforces those references only after `PRAGMA foreign_keys=ON` on each connection. On a repeat
barcode, say "you already own this" and let the owner add a second copy.

## What to change in `cdtracker.py`

Search for these names.

| Keep | Change | Remove |
|---|---|---|
| `H` (server, host and origin checks), `_valid_gtin`, `_barcode_variants`, `zbar_decode`, `ocr_digits`, `_RateLimit`, `run_enrich`, `_download_cover`, the page's scanning, notifications, shelf and themes | `db()` for the tables above; `barcode_lookup()` and `enrich()` for the sources above; `/api/add` and `/api/edit` fields; `upsert()`; the `recommend()` prompt; page wording, fields and square covers (posters are 2:3) | MusicBrainz, iTunes and Wikipedia calls, tracklists, FLAC and WAV parsing, listening and ratings feeds |

- Add `image.tmdb.org` to `_COVER_HOSTS`. Otherwise `_safe_cover_url()` silently drops every poster.
- `_mb_candidates()` returns `artist` and `album`, and the page reads those names in `showCandidates()`,
  `addBarcode()` and `findTracked()`. Rename both sides together.
- For ripped films, replace `load_library()` with a one-level scan of `Movie (Year)/` folders, as Plex and
  Jellyfin use. Drop the `.log` requirement, which is specific to CD ripping.
- Keep the tests that still apply and replace the rest. They mock all network calls.

## The Android APK

First, confirm it is needed. Over HTTPS, this page already does live scanning in Chrome on Android, and
"Add to Home screen" gives it an icon. That costs nothing and is a good first milestone.

For a real APK, use a small Kotlin app: a `WebView` showing the server's page, with Google's code scanner
for the camera. The scanner needs no camera permission and no camera code, handles UPC-A and EAN-13, and
works even if the server is plain HTTP. It needs Google Play services and downloads its scanner module on
first use. For phones without Play services, use `com.google.mlkit:barcode-scanning:17.3.0` with CameraX.

Do not rely on the page's own camera code inside a WebView. That needs HTTPS and extra permission handling.

`app/build.gradle.kts`: `minSdk = 23` and
`implementation("com.google.android.gms:play-services-code-scanner:16.1.0")`

`AndroidManifest.xml`: the `INTERNET` permission, and inside `<application>`:

```xml
<meta-data android:name="com.google.mlkit.vision.DEPENDENCIES" android:value="barcode_ui"/>
```

Activity sketch (**untested**, imports omitted):

```kotlin
class MainActivity : ComponentActivity() {
  private val home = "http://192.168.1.20:8767/"            // the owner's server
  private lateinit var web: WebView

  @SuppressLint("SetJavaScriptEnabled")
  override fun onCreate(state: Bundle?) {
    super.onCreate(state)
    web = WebView(this).apply {
      settings.javaScriptEnabled = true
      settings.domStorageEnabled = true                     // the page stores theme and view
      addJavascriptInterface(Bridge(), "Android")
      webViewClient = object : WebViewClient() {
        // Only the owner's server may load here, because pages here can call the bridge.
        override fun shouldOverrideUrlLoading(v: WebView, r: WebResourceRequest): Boolean {
          if (r.url.host == Uri.parse(home).host) return false
          startActivity(Intent(Intent.ACTION_VIEW, r.url)); return true
        }
      }
    }
    setContentView(web)
    web.loadUrl(home)
  }

  inner class Bridge {
    @JavascriptInterface fun scan() = runOnUiThread {
      val options = GmsBarcodeScannerOptions.Builder()
        .setBarcodeFormats(Barcode.FORMAT_UPC_A, Barcode.FORMAT_EAN_13, Barcode.FORMAT_UPC_E, Barcode.FORMAT_EAN_8)
        .enableAutoZoom().build()
      GmsBarcodeScanning.getClient(this@MainActivity, options).startScan()
        .addOnSuccessListener { code ->
          val digits = code.rawValue.orEmpty().filter(Char::isDigit)
          if (digits.length in 8..14) web.evaluateJavascript("barcodeFlow('$digits')", null)
        }
        .addOnFailureListener { Toast.makeText(this@MainActivity, "Scan failed: ${it.message}", Toast.LENGTH_LONG).show() }
    }
  }
}
```

In the page, make `bcScan()` begin with `if(window.Android){Android.scan();return}`. `barcodeFlow(digits)`
already exists and runs the lookup and match list.

Details that will otherwise cost time:

- **Plain HTTP is blocked by default** for apps targeting Android 9 or later. Add a
  [network security config](https://developer.android.com/privacy-and-security/security-config) allowing
  cleartext for that one host, or use HTTPS. A private certificate must be bundled as a trust anchor there.
- **The server returns 403** unless its address is in `CDTRACKER_ALLOWED_HOSTS`.
- **There is no login.** For use away from home, use a VPN such as Tailscale or WireGuard, not port forwarding.
- A WebView ignores file pickers and downloads until you add `onShowFileChooser` and a `DownloadListener`.
  Photo upload and CSV export need them.
- Handle Back, rotation and "server unreachable", or the app shows a blank page.
- Keep the TMDB token on the server. Anything inside an APK can be extracted.

**Building and installing:** `./gradlew assembleDebug` writes `app/build/outputs/apk/debug/app-debug.apk`,
and `adb install -r` puts it on a phone. A debug build is fine for personal use, but updates must be signed
with the same key. For anything longer lived, create a release key and back it up: losing it means
uninstalling to update.

**Sharing it:** Google is introducing
[developer verification](https://developer.android.com/developer-verification). As of this writing it covers
participating app stores in Brazil, Indonesia, Singapore and Thailand, and its FAQ says directly sideloaded
apps are not affected yet. Wider rollout is planned for 2027 and beyond. Installing over `adb` stays
exempt, and a free limited-distribution account covers up to 50 devices. Check the page again before sharing.

## Suggested order

1. Run this repo unchanged and scan a CD, to see the flow.
2. Run the lookup code on 20 of the owner's barcodes. Record hits per source, then choose sources.
3. Change the data model, lookup and page. Test offline with saved replies, including a box set, a
   leading-zero code, an unknown code and a rate-limit error.
4. Use it in Chrome on the phone for a week of real scanning.
5. Build the APK shell.
6. Add cover reading if the misses justify it.

Done means: scanning a known disc adds the right film and edition, a box set adds one item with all its
films, an unknown disc can be added by title, a repeat scan warns, and the collection can be exported.

## Sources

TMDB: [find by ID](https://developer.themoviedb.org/reference/find-by-id),
[FAQ and attribution](https://developer.themoviedb.org/docs/faq),
[rate limits](https://developer.themoviedb.org/docs/rate-limiting).
UPCitemdb: [rate limits](https://www.upcitemdb.com/wp/docs/main/development/api-rate-limits/).
ML Kit: [code scanner](https://developers.google.com/ml-kit/vision/barcode-scanning/code-scanner),
[barcode scanning](https://developers.google.com/ml-kit/vision/barcode-scanning/android),
[text recognition](https://developers.google.com/ml-kit/vision/text-recognition/v2/android).
Android: [developer verification FAQ](https://developer.android.com/developer-verification/guides/faq).
