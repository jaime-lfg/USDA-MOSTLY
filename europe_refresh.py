"""Read LNCN and Murcia price ranges. All dates are ISO week-start Mondays.

Uses the standard library and Poppler's pdftotext. Merge on date and preserve
previous values when a source is missing or a report fails validation.
"""
import re
import subprocess
import time
import unicodedata
from datetime import date, timedelta
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote
from urllib.request import Request, urlopen

ES_ARCHIVE = "https://esam.carm.es/observatorio-precios/informes-semanales-de-precios-campo/"
NL_BASE = "https://www.landbouwbeurs.com/beursnoteringen/"

# Match market position, grading and units as well as the commodity name.
ES_ROWS = {
    'espinaca s/finca': ('Spinach', 'kg'),
    'col lisa s/finca': ('Smooth cabbage', 'unidad'),
    'patata spunta s/finca': ('Potatoes', 'kg'),
    'puerro s/finca': ('Leeks', 'kg'),
    'pepino espanol primera s/merc origen': ('Cucumbers', 'kg'),
    'pimiento california rojo s/merc origen': ('Bell peppers', 'kg'),
    'tomate redondo liso rojo s/merc origen': ('Tomatoes', 'kg'),
    "lechuga iceberg s/finca": ("Iceberg", "unidad"),
    "lechuga romana s/finca": ("Romaine", "unidad"),
    "broculi exportacion s/merc origen": ("Broccoli", "kg"),
    "coliflor s/finca": ("Cauliflower", "unidad"),
    "apio verde primera s/finca": ("Celery", "unidad"),
    "lechuga baby s/finca": ("Baby lettuce", "unidad"),
    "cebolla hibrida s/finca": ("Onions", "kg"),
}

# LNCN quotes are in euros per 100 kg. These references corroborate the
# Emmeloord grade, unit and ranges in the published 2026 tables.
# https://www.boerenbusiness.nl/akkerbouw/uien/artikel/10917652/inkoopprijs-van-uien-zakt-terug-naar-niveau-af-land
# https://www.nieuweoogst.nl/nieuws/2026/10/13/uienexporteurs-raken-fijne-maten-goed-kwijt-op-wereldmarkt
# https://www.nieuweoogst.nl/nieuws/2026/05/22/peenmarkt-stort-in-elkaar-door-onverwacht-groot-aanbod
NL_ROWS = {
    "Potatoes": ("aardappelen", "i)cat1.fritesgeschikt35>bestemmingned.be.du.", "cat.1,bestemmingnederland,duitslandenbelgië"),
    "Yellow onions": ("uien", ">60%uitdeschuur", "drooguitdeschuur60%grof"),
    "Red onions": ("rode-uien", "60%>uitdeschuur", "drooguitdeschuur.60%>grof"),
    "Carrots": ("peen", "b-peenmax10%>250gr", "uitkoelingklassei,max10%boven250gram"),
}


def _download(url, language=None):
    headers = {"User-Agent": "USDA-MOSTLY/1.0 (weekly vegetable prices)"}
    if language:
        headers.update({"Accept-Language": language, "Accept": "text/html,application/xhtml+xml"})
    req = Request(url, headers=headers)
    with urlopen(req, timeout=25) as response:
        data = response.read(10_000_001)
    if len(data) > 10_000_000:
        raise ValueError("Unexpectedly large report: " + url)
    return data


def _monday(year, week):
    return date.fromisocalendar(int(year), int(week), 1).isoformat()


def _save(quotes, day, low, high, allow_floor=False):
    lo, hi = float(low.replace(",", ".")), float(high.replace(",", "."))
    if hi<=0 or lo>hi or lo<0 or (lo==0 and not allow_floor) or quotes.setdefault(day, [lo, hi]) != [lo, hi]:
        raise ValueError("Invalid or conflicting price range for " + day)


def _points(quotes):
    return [[d, *quotes[d]] for d in sorted(quotes)]


class _Page(HTMLParser):
    """Keep heading boundaries, table rows and report links in source order."""
    def __init__(self, html):
        super().__init__()
        self.parts = []
        self.links = []
        self.ignore = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.ignore = True
        elif tag in {"h2", "h3"}:
            self.parts.append("\n" + tag + ":")
        elif tag == "tr":
            self.parts.append("\n")
        elif tag == "a":
            self.links.append(dict(attrs).get("href") or "")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.ignore = False
        elif tag in {"h2", "h3", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.ignore:
            self.parts.append(" ".join(data.split()))


def _nl_quotes(html, crop):
    _, heading, detail = NL_ROWS[crop]
    page = _Page(html)
    text = unicodedata.normalize("NFKC", " ".join(page.parts)).lower().translate(dict.fromkeys(map(ord, "\u00ad\u200b\ufeff")))
    market = None
    active = False
    selected = []
    for line in text.splitlines():
        line = " ".join(line.split())
        if line.startswith("h2:"):
            market = line[3:].strip()
            active = False
        elif line.startswith("h3:"):
            active = market == ("potatonl" if crop == "Potatoes" else "emmeloord") and line[3:].replace(" ", "") == heading
        elif active and line:
            selected.append(line)
    if detail not in "".join(selected).replace(" ", ""):
        raise ValueError(f"Missing Emmeloord grade for {crop} ({len(html)} characters, "
                         f"{text.count('emmeloord')} market labels, {len(selected)} selected lines)")
    quotes = {}
    for line in selected:
        match = re.search(r"\b(20\d\d)\s*[-–]\s*(\d{1,2})\s+(\d+,\d{2})\s+(\d+,\d{2})(?:\s|$)", line)
        if match:
            year, week, lo, hi = match.groups()
            _save(quotes, _monday(year, week), lo, hi, allow_floor=crop=="Potatoes")
    if not quotes:
        raise ValueError("Missing Emmeloord prices for " + crop)
    return _points(quotes)


def fetch_nl(series):
    """Return the published Emmeloord archive for one of the Dutch series."""
    crop = series["crop"]
    if series.get("unit", "€/100 kg") != "€/100 kg" or series.get("label", "Emmeloord") != ("PotatoNL · Category 1" if crop == "Potatoes" else "Emmeloord"):
        raise ValueError("Incorrect Dutch market or unit")
    url = NL_BASE + NL_ROWS[crop][0]
    # The public archive sometimes returns a page without the price tables.
    # Retry once in Dutch and always require the same Emmeloord product grade.
    try:
        return _nl_quotes(_download(url).decode("utf-8"), crop)
    except (ValueError, OSError) as exc:
        print('Retrying LNCN:', ' '.join(str(exc).split())[:135])
        time.sleep(3)
        return _nl_quotes(_download(url, 'nl-NL,nl;q=0.9').decode("utf-8"), crop)


def _es_links(html):
    # The archive repeats links in headings. Read the report paths from
    # both rendered anchors and the escaped content and pin the host.
    text = unquote(unescape(html)).replace(r"\/", "/")
    links = {}
    pattern = r"(/wp-content/uploads/20\d\d/\d\d/PRECIOS[-_]CAMPO[-_]SEMANA[-_](\d{1,2})[a-z]?[-_](20\d\d)(?:-\d+)?\.pdf)"
    for path, w, y in re.findall(pattern, text, re.I):
        try:
            day = date.fromisocalendar(int(y), int(w), 1)
        except ValueError:
            continue
        links.setdefault(day, path)
    return links


def _es_paths(today, links):
    # Most reports are filed the following week. Look up the last three
    # complete weeks directly if the index is unavailable or delayed.
    known = {date(2026, 12, 14): '51a_2026', date(2026, 11, 30): '49_2026-1'}
    monday = today - timedelta(days=today.weekday())
    for offset in range(1, 4):
        day = monday - timedelta(weeks=offset)
        y, w, _ = day.isocalendar()
        name = known.get(day, f'{w:02d}_{y}')
        path = f'/wp-content/uploads/{day+timedelta(weeks=1):%Y/%m}/PRECIOS-CAMPO-SEMANA-{name}.pdf'
        yield day, links.get(day, path)


def _es_report(raw):
    # Some PDF fonts emit separate accents and dotless i, or an fi ligature.
    raw = raw.replace("´", "").replace("˜", "").replace("ı", "i")
    raw = "".join(c for c in unicodedata.normalize("NFKD", raw) if not unicodedata.combining(c))
    lines = [re.sub(r"\s*/\s*", "/", " ".join(s.lower().split())) for s in raw.splitlines()]
    dates = {_monday(y, w) for w, y in re.findall(r"semana\s*:\s*(\d{1,2})\s+a\s*n\s*o\s*:\s*(20\d\d)", " ".join(lines))}
    if len(dates) != 1:
        raise ValueError("Missing or inconsistent Murcia report date")
    day = dates.pop()
    quotes = {}
    for line in lines:
        row = re.fullmatch(r"(.+) r\. de murcia euros/(unidad|kg) (\d+,\d+) (\d+,\d+)", line)
        if row and row[1] in ES_ROWS:
            crop, unit = ES_ROWS[row[1]]
            if row[2] != unit:
                raise ValueError("Unexpected Murcia unit for " + crop)
            _save(quotes.setdefault(crop, {}), day, row[3], row[4])
    if not quotes:
        raise ValueError("No Murcia vegetable prices in report " + day)
    return day, {crop: values[day] for crop, values in quotes.items()}


def _es_pdf(url, expected):
    pdf = _download(url)
    if not pdf.startswith(b"%PDF"):
        title = re.search(rb'<title>([^<>]{1,80})</title>', pdf, re.I)
        label = title[1].decode('utf-8', 'replace') if title else 'no title'
        raise ValueError(f"Expected a PDF, received {len(pdf)} bytes ({label})")
    raw = subprocess.run(
        ["pdftotext", "-layout", "-enc", "UTF-8", "-", "-"],
        input=pdf, capture_output=True, check=True, timeout=15,
    ).stdout.decode("utf-8")
    day, prices = _es_report(raw)
    if day != expected.isoformat():
        raise ValueError(f"Report date {day} differs from filename")
    return prices


def fetch_es():
    """Read the last three complete weeks, validating each PDF independently."""
    links = {}
    try:
        archive = _download(ES_ARCHIVE, "es-ES,es;q=0.9").decode("utf-8", "replace")
        links = _es_links(archive)
        print(f'Murcia index: {len(archive)} characters, {len(links)} dated PDFs')
    except (OSError, ValueError) as exc:
        print('Murcia index unavailable:', ' '.join(str(exc).split())[:100])
    result = {crop: {} for crop, unit in ES_ROWS.values()}
    for day, path in _es_paths(date.today(), links):
        for host in ('esam.carm.es', 'wpges-esam.carm.es'):
            try:
                prices = _es_pdf('https://' + host + path, day)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                print(f'Murcia {day} {host}:', ' '.join(str(exc).split())[:160])
                continue
            for crop, pair in prices.items():
                result[crop][day.isoformat()] = pair
            break
    if not any(result.values()):
        raise ValueError("No valid Murcia reports for the last three weeks")
    return {crop: _points(quotes) for crop, quotes in result.items()}


"""Refresh monthly Swiss retail and Austrian wholesale prices."""
import re
from functools import lru_cache
from html.parser import HTMLParser
from io import BytesIO
from urllib.parse import urljoin
from urllib.request import Request, urlopen

_CH_HEADING = {
    'Bell peppers': 'Peperoni',
    'Cucumbers': 'Salatgurken',
    'Red cabbage': 'Rotkabis',
    'Potatoes': 'Festkochend: Linie grün, festkochend (Linie grün)',
    'White cabbage': 'Weisskabis',
    'Leeks': 'Lauch grün',
    'Red beets': 'Randen gedämpft',
    'Asparagus': 'Spargel weiss, Ausland',
    'Iceberg': 'Eisberg', 'Broccoli': 'Broccoli', 'Cauliflower': 'Blumenkohl',
    'Celery': 'Sellerie Stangen', 'Butterhead': 'Kopfsalat grün',
    'Yellow onions': 'Zwiebeln gelb', 'Carrots': 'Karotten',
    'Tomatoes': 'Tomaten Rispe', 'Spinach': 'Spinat',
}
_AT_ROW = {
    'Red cabbage': 'Kraut rot',
    'White cabbage': 'Kraut weiß',
    'Bell peppers': 'Paprika bunt',
    'Leeks': 'Porree',
    'Red beets': 'Rote Rüben',
    'Cucumbers': 'Schlangengurken',
    'Asparagus': 'Spargel weiß',
    'Potatoes': 'Speisekartoffel',
    'Iceberg': 'Eissalat', 'Butterhead': 'Häuptelsalat',
    'Yellow onions': 'Speisezwiebel gelb', 'Red onions': 'Speisezwiebel rot',
    'Carrots': 'Karotten', 'Tomatoes': 'Traubentomaten', 'Spinach': 'Spinat',
}
_CH_MONTHS = 'Januar Februar März April Mai Juni Juli August September Oktober November Dezember'.split()
_AT_MONTHS = 'Jän Feb Mär Apr Mai Jun Jul Aug Sep Okt Nov Dez'.split()


class _AlpinePage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.words = []
        self.links = []
        self.skip = False

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.skip = True
        if tag == 'a':
            self.links.append([dict(attrs).get('href') or '', []])

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.skip = False
        if tag == 'a' and self.links:
            self.links[-1][1] = ' '.join(self.links[-1][1])

    def handle_data(self, data):
        if not self.skip:
            self.words.append(data)
            if self.links and isinstance(self.links[-1][1], list):
                self.links[-1][1].append(data)


def _alpine_download(url):
    req = Request(url, headers={'User-Agent': 'USDA-MOSTLY produce dashboard'})
    with urlopen(req, timeout=30) as response:
        return response.read()


def _alpine_page(raw):
    page = _AlpinePage()
    page.feed(raw.decode('utf-8'))
    page.close()
    return page


def _swiss_prices(series, raw):
    body = ' '.join(' '.join(_alpine_page(raw).words).split())
    unit = {'CHF/head': 'Stück', 'CHF/piece': 'Stück', 'CHF/kg': 'kg'}[series['unit']]
    heading = _CH_HEADING[series['crop']] + ': Ladenpreis Schweiz, CHF je ' + unit
    if heading not in body:
        raise ValueError('Missing Swiss product or unit: ' + heading)
    points = {}
    for m, year, value in re.findall(r'(\w+) (20\d\d) \|? *(\d+[.,]\d+) CHF', body.split(heading, 1)[1]):
        if m in _CH_MONTHS:
            date = '%s-%02d-01' % (year, _CH_MONTHS.index(m) + 1)
            price = float(value.replace(',', '.'))
            if points.get(date, price) != price or price <= 0:
                raise ValueError('Invalid Swiss quote for ' + date)
            points[date] = price
    if len(points) < 12:
        raise ValueError('Missing Swiss price history')
    return [[date, points[date]] for date in sorted(points)]


@lru_cache(maxsize=1)
def _ama_report(url):
    from pypdf import PdfReader
    page = _alpine_page(_alpine_download(url))
    for href, label in page.links:
        if 'großhandelspreise für obst und gemüse' in ' '.join(label.lower().split()):
            link = urljoin(url, href)
            if link.startswith('https://www.ama.at/'):
                pdf = PdfReader(BytesIO(_alpine_download(link)))
                return pdf.pages[1].extract_text(extraction_mode='layout')
    raise ValueError('Missing AMA wholesale report')


def _austrian_prices(series, report):
    # Page 2 gives Class I prices for the rolling 13 months. Ignore both percentage columns.
    letters = report.split('Chinakohl', 1)[0]
    years = re.findall(r'\b20\d{2}\b', letters)
    months = re.findall(r'\b(Jän|Feb|Mär|Apr|Mai|Jun|Jul|Aug|Sep|Okt|Nov|Dez)(?:i)?\b', letters)
    if 'Konventionell' not in letters or len(months) != 13 or len(years) != 2 or int(years[1]) != int(years[0])+1:
        raise ValueError('Unexpected Austrian period or price type')
    start = _AT_MONTHS.index(months[0])
    if months != (_AT_MONTHS*2)[start:start+13]:
        raise ValueError('Missing month in AMA report')
    unit = {'€/head': 'Stk', '€/piece': 'Stk', '€/kg': 'kg'}[series['unit']]
    name = _AT_ROW[series['crop']] + ' (' + unit + ')'
    for line in report.splitlines():
        line = ' '.join(line.split())
        if not line.startswith(name + ' '):
            continue
        cells = line[len(name):].split()
        if len(cells) != 15:
            raise ValueError('Unexpected AMA columns for ' + name)
        points = []
        for i, cell in enumerate(cells[:13]):
            date = '%s-%02d-01' % (years[(start+i)//12], 1+(start+i)%12)
            if cell in ('-', '–', '−'):
                continue
            if not re.fullmatch(r'\d+,\d{2}', cell) or float(cell.replace(',', '.')) <= 0:
                raise ValueError('Invalid AMA quote for ' + date)
            points.append([date, float(cell.replace(',', '.'))])
        return points
    raise ValueError('Missing AMA row for ' + name)


def fetch_alpine(series):
    """Return monthly points in ascending order. Merge on date to retain older data."""
    url = series['url']
    if series['country'] == 'CH' and url.startswith('https://aromakompass.ch/preisradar/'):
        return _swiss_prices(series, _alpine_download(url))
    if series['country'] == 'AT' and url == 'https://www.ama.at/marktinformationen/obst-und-gemuse/preise':
        return _austrian_prices(series, _ama_report(url))
    raise ValueError('Unexpected Alpine source')
"""Refresh Rungis wholesale averages from the rolling FranceAgriMer RNM tables."""
import re
from datetime import datetime
from html.parser import HTMLParser
from urllib.request import Request, urlopen

# A new origin or variety at the same URL must not silently replace an existing series.
_FR_REFERENCE = {
    'Tomatoes': ('tomate ronde france grappe extra', 1),
    'Potatoes': ('pomme de terre basique div.var.cons france lavée cat.i 40-70mm sac 10kg', 1),
    'Carrots': ('carotte france extra colis 12kg', 1),
    'Leeks': ('poireau france cat.i', 1),
    'Spinach': ('épinard france cat.i', 1),
    'Red beets': ('betterave rouge ronde crue france', 1),
    'White cabbage': ('chou blanc france cat.i', 1),
    'Red cabbage': ('chou rouge france cat.i', 1),
    'Cucumbers': ('concombre mini espagne cat.i', 1),
    'Bell peppers': ('poivron vert carré espagne cat.i gros', 1),
    'Parsnips': ('panais france', 1),
    'Iceberg': ('laitue iceberg espagne', 10),
    'Lettuce': ('laitue batavia blonde france', 12),
    'Broccoli': ('chou brocoli france', 1),
    'Cauliflower': ('chou fleur france couronné', 6),
    'Celery': ('céleri-branche vert france', 1),
    'Onions': ('oignon jaune france', 1),
}


class _FrText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.skip = False

    def handle_starttag(self, tag, attrs):
        if tag in ('script', 'style'):
            self.skip = True

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self.skip = False

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)


def _parse_fr(series, html):
    reference, pack = _FR_REFERENCE[series['crop']]
    parser = _FrText()
    parser.feed(html)
    parser.close()
    body = ' '.join(' '.join(parser.parts).casefold().split())
    # Check the description and quoted pack in the history section, not related links.
    section = body.rpartition('historique hebdomadaire à rungis')[2]
    heading, _, rows = section.partition('semaine du')
    header, _, prices = rows.partition('variation')
    unit = 'kg' if pack == 1 else str(pack) + ' pièces'
    if (reference not in heading or not re.search(r'/\s*' + unit + r'\b', header)
            or series['unit'] != ('€/kg' if pack == 1 else '€/head')):
        raise ValueError('Unexpected Rungis reference or pack for ' + series['crop'])
    points = {}
    # Text is valid both in HTML table cells and in the accessible text export.
    pattern = r'\b(\d{2}/\d{2}/\d{4})\s*[|]?\s*(\d+,\d{2})(?!\d)'
    for day, value in re.findall(pattern, prices):
        d = datetime.strptime(day, '%d/%m/%Y').date()
        price = round(float(value.replace(',', '.')) / pack, 6)
        if d.weekday() != 0 or price <= 0 or points.get(d, price) != price:
            raise ValueError('Inconsistent Rungis quote for ' + day)
        points[d] = price
    if not points:
        raise ValueError('No Rungis weekly quotes for ' + series['crop'])
    return [[d.isoformat(), points[d]] for d in sorted(points)]


def fetch_fr(series):
    """Return [[week_start, quote], ...] ordered by Monday in €/head or €/kg."""
    url = series['url']
    if not url.startswith('https://optiratio.fr/observatoire/prix-'):
        raise ValueError('Unexpected Rungis source')
    req = Request(url, headers={'User-Agent': 'USDA-MOSTLY weekly produce dashboard'})
    with urlopen(req, timeout=25) as response:
        return _parse_fr(series, response.read().decode('utf-8'))
"""German BLE wholesale prices. Run with Poppler's pdftotext installed."""
import re
import subprocess
import time
import warnings
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.request import Request, urlopen

# Commodity heading, presentation and pack in the German table must all match.
_DE_ROWS = {
    ('Eissalat', '/', 'Deutschland', '/'): ('Iceberg', 'German-grown'),
    ('Eissalat', '/', 'Spanien', '/'): ('Iceberg', 'Spanish-grown'),
    ('Eissalat', '/', 'Niederlande', '/'): ('Iceberg', 'Dutch-grown'),
    ('Blumenkohl', '/', 'Deutschland', '6er'): ('Cauliflower', 'German-grown'),
    ('Blumenkohl', '/', 'Frankreich', '6er'): ('Cauliflower', 'French-grown'),
    ('Möhren', 'lose', 'Deutschland', '/'): ('Carrots', 'German-grown'),
    ('Kopfsalat', '/', 'Deutschland', '/'): ('Butterhead', 'German-grown'),
    ('Speisezwiebeln', 'Haushaltsware', 'Deutschland', '/'): ('Onions', 'German-grown'),
    ('Spargel', 'weißer', 'Deutschland', '/'): ('Asparagus', 'German-grown'),
}
for _country, _origin in [('Deutschland', 'German-grown'), ('Spanien', 'Spanish-grown'),
                          ('Niederlande', 'Dutch-grown')]:
    _DE_ROWS[('Tomaten', 'Rispen', _country, '/')] = ('Tomatoes', _origin)
    _DE_ROWS[('Gemüsepaprika', 'roter', _country, '/')] = ('Bell peppers', _origin)
    _DE_ROWS[('Gurken', 'Schlangengurken', _country, '400/500')] = ('Cucumbers', _origin)

# BLE lists potatoes by market and variety in a separate table.
_DE_POTATO = {
    'Speisekartoffeln': ('Potatoes', 'Berlin · Annabelle'),
    'Speiselagerkartoffeln': ('Potatoes', 'Berlin · Annabelle'),
    'Speisefrühkartoffeln': ('Potatoes', 'Berlin · Early Annabelle'),
}


def _de_page(page):
    """Read word centers as page fractions, keeping empty columns in place."""
    width, height = float(page.get('width')), float(page.get('height'))
    for word in page.findall('.//{*}word'):
        x = (float(word.get('xMin')) + float(word.get('xMax'))) / (2 * width)
        y = (float(word.get('yMin')) + float(word.get('yMax'))) / (2 * height)
        yield x, y, (word.text or '').strip()


def _de_potatoes(words, week, year):
    """Read only Berlin low/high for German Annabelle, separating early and stored crops."""
    title = ''.join(t for x, y, t in sorted(words) if .025 < y < .075)
    if not re.search(rf'SpeisekartoffelnKW0?{week}/{year}(?!\d)', title):
        return {}
    result = {}
    section = None
    berlin_y = None
    for x, y, token in words:
        if token == 'Berlin' and .38 < x < .44:
            labels = [v for a,b,v in sorted(words) if abs(b-y) < .005]
            if labels == ['Herkunft', 'Sorte', 'Berlin', 'Frankfurt', 'Hamburg', 'München']:
                units = ''.join(v for a,b,v in sorted(words) if .33 < a < .48 and y+.006 < b < y+.025)
                if units == '€/100kg':
                    berlin_y = y
            section = None
        if not berlin_y or y <= berlin_y:
            continue
        if x < .22 and token in _DE_POTATO:
            section = _DE_POTATO[token]
        if not section or token != 'Annabelle' or not .18 < x < .31:
            continue
        row = [(a, v) for a,b,v in sorted(words) if abs(b-y) < .0045]
        if [v for a,v in row if a < .32] != ['Deutschland', 'Annabelle']:
            continue
        span = ''.join(v for a,v in row if .33 < a < .48)
        amounts = re.fullmatch(r'([1-9]\d{0,2})/([1-9]\d{0,2})', span)
        if amounts:
            pair = tuple(int(v)/100 for v in amounts.groups())
            if pair[0] <= pair[1] and result.setdefault(section, pair) != pair:
                raise ValueError('Conflicting Berlin potato prices')
    return result


def _parse_de(xml, monday):
    year, week, _ = monday.isocalendar()
    found = {}
    product = None
    for page in ET.fromstring(xml).findall('.//{*}page'):
        words = sorted(_de_page(page), key=lambda w: w[1])
        # Validate this table's own week/year, not a filename or a previous year's column.
        title = ''.join(t for x, y, t in sorted(words) if x < .43 and .02 < y < .05)
        if not re.search(rf'KW0?{week}/{year}(?!\d)', title):
            product = None
            found.update(_de_potatoes(words, week, year))
            continue
        heading = ' '.join(t for x, y, t in words if y < .14)
        if 'Durchschnittspreis' not in heading or 'Erzeugnis' not in heading:
            product = None
            continue

        # Four national columns followed by four cities. The target is x=851/1191
        # on BLE's A4 page. Require the rotated header at that position and the
        # first city to its right, so a layout change can't silently shift prices.
        current = ' '.join(t for x, y, t in words if .685 < x < .741 and .07 < y < .142)
        city = ''.join(t for x, y, t in words if .743 < x < .799 and .07 < y < .142)
        if str(year) not in current or not re.search(rf'(?<!\d)0?{week}\.', current) or 'Frankfurt' not in city:
            product = None
            continue

        # A product can continue onto the following page. A heading, unlike
        # a variety or presentation, has no accompanying size/country cells.
        for x, y, token in words:
            if not .142 < y < .96:
                continue
            if x < .24 and token[0:1].isalpha():
                if not any(.24 < a < .515 and abs(b-y) < .004 for a,b,_ in words):
                    product = token.rstrip('*')
            if not (.24 < x < .43 and token in ('Deutschland', 'Spanien', 'Niederlande', 'Frankreich')):
                continue
            row = [(a, val) for a, b, val in words if abs(b-y) < .004]
            form = ''.join(val for a, val in sorted(row) if a < .24)
            pack = ''.join(val for a, val in sorted(row) if .43 < a < .515)
            key = _DE_ROWS.get((product, form, token, pack))
            if key is None:
                continue
            # Never infer a value from the number of cells on this row.
            values = [v for a, v in row if .700 < a < .728]
            if not values or values in (['-'], ['–'], ['—']):
                continue
            if len(values) != 1 or not re.fullmatch(r'[1-9]\d{0,3}|[1-9]\.\d{3}', values[0]):
                raise ValueError(f'Unexpected BLE price for {key}')
            # The German thousands separator occurs in early asparagus quotes.
            price = int(values[0].replace('.', '')) / 100
            if found.setdefault(key, price) != price:
                raise ValueError(f'Conflicting BLE prices for {key}')
    if not found:
        raise ValueError(f'No verified BLE national quotes for ISO {year}-W{week:02}')
    return found


def _de_report(monday, timeout=20):
    week = monday.isocalendar().week
    errors = []
    for host in ('www.bmel-statistik.de', 'bmel-statistik.de'):
        url = f'https://{host}/fileadmin/daten/0010{week:02d}0-0000.pdf'
        try:
            req = Request(url, headers={'User-Agent': 'USDA-MOSTLY/1.0 (weekly vegetable prices)'})
            with urlopen(req, timeout=timeout) as response:
                pdf = response.read(12_000_001)
            if not pdf.startswith(b'%PDF-') or len(pdf) > 12_000_000:
                raise ValueError('Expected a BLE report PDF')
            xml = subprocess.run(
                ['pdftotext', '-bbox-layout', '-enc', 'UTF-8', '-', '-'],
                input=pdf, capture_output=True, check=True, timeout=timeout,
            ).stdout
            return _parse_de(xml, monday)
        except (OSError, ValueError, ET.ParseError, subprocess.SubprocessError) as exc:
            errors.append(f'{host}: {exc}')
    warnings.warn(f'BLE {monday} not available. ' + ' | '.join(errors))
    return {}


def _de_window(weeks):
    today = date.today()
    monday = today - timedelta(days=today.weekday())
    # Publications cover Monday to Friday. On weekends include the week just ended.
    if today.weekday() >= 5:
        monday += timedelta(weeks=1)
    result = {key: [] for key in (*_DE_ROWS.values(), *_DE_POTATO.values())}
    # During the one-time backfill start with the newest reports and bound
    # outstanding work so a partial archive cannot stall other countries.
    days = [monday - timedelta(weeks=offset) for offset in range(1, weeks+1)]
    deadline = time.monotonic() + 400
    def read(day):
        if time.monotonic() > deadline:
            return {}
        return _de_report(day, timeout=8 if weeks>4 else 20)
    with ThreadPoolExecutor(max_workers=2 if weeks>4 else 1) as pool:
        for day, quotes in zip(days, pool.map(read, days)):
            for key, price in quotes.items():
                values = price if isinstance(price, tuple) else (price,)
                result[key].append([day.isoformat(), *values])
    for history in result.values():
        history.reverse()
    return result


def fetch_de():
    """Cover four completed weeks for the regular weekly update."""
    return _de_window(4)


def backfill_de():
    """Collect up to 52 completed weeks, checking dates in every report."""
    return _de_window(52)
"""Regional German prices from the LWK Rheinland-Pfalz / LLH market report."""
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.request import urlopen, Request

_RLP_NAMES = {
    'weisskohl': 'White cabbage', 'rotkohl': 'Red cabbage',
    'spinat': 'Spinach', 'broccoli': 'Broccoli', 'brokkoli': 'Broccoli',
}
_LLH_NAMES = {
    'spinat,gewaschen': 'Spinach', 'broccoli': 'Broccoli', 'brokkoli':'Broccoli',
    'rotebete': 'Red beets', 'pastinaken': 'Parsnips',
    'lauch/poree': 'Leeks', 'lauch/porree': 'Leeks', 'lauch/porre': 'Leeks',
}
_RLP_MONTHS = 'jan feb mär apr mai jun jul aug sep okt nov dez'.split()


def _region_extract(raw, monday):
    # Require a date from the specified PDF week. The organic table has
    # four unit price columns before the retail range. Read column 3 only.
    text=' '.join(raw.replace('\u00ad','').split()).casefold()
    if not any((monday+timedelta(days=i)).strftime('%d.%m.%Y') in text for i in range(7)):
        raise ValueError('Unexpected regional report date')
    result={}
    if 'großhandel an leh' in text.replace('ss','ß') or 'grosshandel an leh' in text:
        cell=r'(\d{1,2},\d{2}|[−–—-])'
        expr=r'(spinat,\s*gewaschen|broccoli|brokkoli|rote\s+bete|pastinaken|lauch\s*/\s*por{1,2}ee?)\s*\([di]\)\s+' + r'\s+'.join([cell]*4) + r'(?=\s|$)'
        for name,_,_,quote,_ in re.findall(expr,text):
            if ',' not in quote:
                continue
            crop=_LLH_NAMES.get(name.replace(' ',''))
            if crop:
                result[(crop,'Weekly')]=[monday.isoformat(),float(quote.replace(',','.'))]
    # Monthly average ex-ramp producer prices are quoted per decitonne.
    header=re.search(r'erzeugerpreise frei rampe.{0,24}?\b(jan|feb|mär|mrz|apr|mai|jun|jul|aug|sep|okt|nov|dez)[a-z]*\.?\s*(?:20)?(\d\d)\b',text)
    if header and 'erzeugergemeinschaft rlp' in text:
        month=_RLP_MONTHS.index(header[1].replace('mrz','mär'))+1
        day=date(2000+int(header[2]),month,1)
        if 0<=(monday-day).days<=115:
            for name,value in re.findall(r'\b(weisskohl|rotkohl|spinat|broccoli|brokkoli)\s*\*?\s+dt\s+(\d{1,4},\d\d)\b',text):
                result[(_RLP_NAMES[name],'Monthly')]=[day.isoformat(),round(float(value.replace(',','.'))/100,4)]
    return result


def _region_fetch(day):
    year,week,_=day.isocalendar()
    url=f'https://www.lwk-rlp.de/fileadmin/lwk/Markt/Marktbericht/MB-KW_{week:02d}_{year%100:02d}.pdf'
    with urlopen(Request(url,headers={'User-Agent':'USDA-MOSTLY/1.0 (weekly vegetable prices)'}),timeout=10) as r:
        pdf=r.read(12000001)
    if not pdf.startswith(b'%PDF') or len(pdf)>12000000:
        raise ValueError('No market PDF')
    raw=subprocess.run(['pdftotext','-layout','-enc','UTF-8','-','-'],input=pdf,capture_output=True,check=True,timeout=18).stdout.decode('utf8')
    rows=_region_extract(raw,day)
    if not rows and week in (50,51):
        print('Regional report',day,len(raw),'characters.',[s.strip()[:124] for s in raw.splitlines() if re.search('Pastinaken|frei Rampe|handel an LEH|Rote Bete|Weisskohl',s,re.I)][:6])
    return rows


def fetch_regional(initial):
    # Revisit several weeks since monthly tables rotate between issues.
    today=date.today()
    monday=today-timedelta(days=today.weekday())
    days=[monday-timedelta(weeks=i) for i in range(52 if initial else 7)]
    limit=time.monotonic()+340
    def read(day):
        if time.monotonic()>limit:
            return {}
        try:
            return _region_fetch(day)
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            if day in days[:3]: print('Regional report',day,str(exc)[:120])
            return {}
    found={}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for result in pool.map(read,days):
            for series, point in result.items():
                found.setdefault(series,{}).setdefault(point[0],point)
    print('Regional observations', [(s,len(points)) for s,points in found.items()])
    if not found:
        raise ValueError('No regional price tables parsed')
    return {s: sorted(points.values()) for s,points in found.items()}


"""Annual sugar beet data. Processor releases use reviewed entries in the seed.
Only national producer price tables with a consistent structure are machine-read.
"""
from datetime import date
import re
import subprocess
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import warnings


def _beet_table(pdf_text, country, edition):
    """Select the national price row, ignoring yields, areas and regional tables."""
    tables = []
    for page, raw in enumerate(pdf_text.split('\f'), 1):
        lines = [re.sub(r'\s+', ' ', line.replace('|', ' ')).strip()
                 for line in raw.splitlines()]
        if country == 'DE':
            title = ' '.join(lines[:15])
            if not re.search(r'Landwirtschaftliche Haupterwerbsbetriebe\s+Mehrjähriger Vergleich\s+Deutschland\b', title, re.I):
                continue
            headers = [re.findall(r'\b(20\d\d)/(\d\d)\b', line) for line in lines]
            headers = [h for h in headers if len(h) >= 3 and
                       all((int(start)+1) % 100 == int(end) for start, end in h)]
            if len(headers) != 1:
                continue
            years = [int(start) for start, _ in headers[0]]
            if years != list(range(edition-len(years), edition)):
                continue
            rows = [m[1] for line in lines if
                    (m := re.fullmatch(r'50 Zuckerrüben € ?/ ?dt (.+)', line))]
            scale = 10  # euro per decitonne to euro per tonne
        elif country == 'AT':
            start = next((i for i, line in enumerate(lines)
                          if 'Erzeugerpreise für pflanzliche Produkte' in line), None)
            if start is None:
                continue
            section = lines[start:start+30]
            title = ' '.join(section[:5])
            if not re.search(r'EUR ?/ ?1[. ]?000 kg ohne USt', title, re.I) or '2.8' not in title:
                continue
            headers = [re.findall(r'\b(20\d\d)\b(?!/)', line) for line in section[:8]]
            headers = [h for h in headers if len(h) >= 3]
            if len(headers) != 1:
                continue
            years = list(map(int, headers[0]))
            if years != sorted(set(years)) or years[-1] != edition:
                continue
            # The last column is the annual percentage change.
            rows = [m[1] for line in section if
                    (m := re.fullmatch(r'Zuckerrüben (.+) [−+–-]?\d+,\d+', line))]
            scale = 1
        else:
            raise ValueError('No national sugar beet parser for '+country)
        if len(rows) != 1 or not re.fullmatch(r'\d+,\d+( \d+,\d+)*', rows[0]):
            continue
        values = [round(float(n.replace(',', '.'))*scale, 2) for n in rows[0].split()]
        if len(values) != len(years) or not all(5 <= n <= 200 for n in values):
            continue
        tables.append((page, [[f'{y}-01-01', n] for y, n in zip(years, values)]))
    if len(tables) != 1:
        raise ValueError('Missing or ambiguous annual sugar beet price table')
    return tables[0]


def _beet_download(url):
    req = Request(url, headers={'User-Agent': 'USDA-MOSTLY produce dashboard'})
    with urlopen(req, timeout=30) as response:
        data = response.read(64*1024*1024)
    if not data.startswith(b'%PDF'):
        raise ValueError('Expected an annual report PDF')
    return subprocess.run(['pdftotext', '-layout', '-enc', 'UTF-8', '-', '-'],
                          input=data, capture_output=True, timeout=60,
                          check=True).stdout.decode('utf-8')


def fetch_beets(series):
    """Return yearly points. Contract and cooperative terms need annual review."""
    if series['crop'] != 'Sugar beets' or series['frequency'] != 'Annual':
        raise ValueError('Expected an annual beet price series')
    if series.get('manual'):
        return [row[:] for row in series['points']]
    country = series['country']
    if (country, series['label']) not in {('DE', 'Full-time farms'), ('AT', 'National producer price')}:
        raise ValueError('Unknown automatic beet price series')
    # German accounting years end in the edition year. Austrian data use
    # calendar years and are released in a report the following year.
    first = int(series['points'][-1][0][:4]) + int(country == 'DE')
    latest = date.today().year - 1
    template = series['url'].split('#')[0]
    for edition in range(max(first, latest), first-1, -1):
        url = template.replace(str(first)+'.pdf', str(edition)+'.pdf')
        try:
            page, points = _beet_table(_beet_download(url), country, edition)
        except HTTPError as exc:
            if exc.code != 404 or edition == first:
                raise
            continue
        except ValueError as exc:
            if edition == first:
                raise
            warnings.warn(f'{country} beet report {edition}: {exc}')
            continue
        series['url'] = f'{url}#page={page}'
        # Retain complete reviewed history when rolling tables drop old years.
        prices = dict(series['points'])
        for stamp, price in points:
            if stamp >= series['points'][0][0]:
                prices.setdefault(stamp, price)
        return [[stamp, prices[stamp]] for stamp in sorted(prices)]
    raise ValueError('Annual sugar beet report unavailable')
"""Refresh European report data independently of the US spreadsheet."""
from pathlib import Path
from datetime import date
import json
import math
import os
import re
from concurrent.futures import ThreadPoolExecutor


def key(s):
    return (s['country'], s['crop'], s['label'])


def history(series, previous=None):
    result = {key(s): {p[0]: p for p in s['points']} for s in series}
    if previous:
        if previous['version'] != 1:
            raise ValueError('Unknown history version')
        for src in previous['series']:
            if key(src) not in result:
                continue
            result[key(src)].update({p[0]: p for p in src['points']})
    return result


def validated(series, rows, today):
    # Period, range shape and price scale must match the verified series.
    expected = len(series['points'][0])
    checked = {}
    for row in rows:
        t = date.fromisoformat(row[0])
        if t > today or t < date(2000, 1, 1):
            continue
        if (t.weekday()!=0 if series['frequency']=='Weekly' else (t.day!=1 or series["frequency"]=="Annual" and t.month!=1)):
            raise ValueError('Misaligned reporting date')
        if len(row)!=expected or not all(type(v) in (int,float) and math.isfinite(v) and (v>0 or (i==1 and v==0 and series["country"]=="NL" and series["crop"]=="Potatoes" and len(row)==3)) for i,v in enumerate(row[1:],1)):
            raise ValueError('Missing quote')
        if row[1]>row[-1] or row[-1]>(500 if series['unit'] in ('€/100 kg','CHF/t','€/t') else 80):
            raise ValueError('Check price units')
        if checked.setdefault(row[0], row)!=row:
            raise ValueError('Duplicate date with conflicting prices')
    return checked


def collect_country(job):
    country, items, initial = job
    results, errors = {}, []
    # Independent sources must not prevent the remaining checks if one fails.
    providers = {'ES':fetch_es, 'DE':fetch_de, 'regional':lambda:fetch_regional(initial)}
    batches = {}
    failures = {}
    for series in items:
        sid=key(series)
        try:
            if series.get('manual'):
                # Processor settlements are checked against separate bulletins before entry.
                continue
            if series['frequency']=='Annual':
                points=fetch_beets(series)
            elif country in ('DE','ES'):
                source=series.get('feed',country)
                if source in failures:
                    continue
                if source not in batches:
                    try:
                        batches[source]=providers[source]()
                        if not any(batches[source].values()):
                            raise ValueError('Source has no usable prices')
                    except Exception as exc:
                        failures[source]=True
                        errors.append(f'{country} {source} {type(exc).__name__}: {str(exc)[:180]}')
                        continue
                batch=batches[source]
                if source=='regional':
                    points=batch.get((series['crop'], series['frequency']),[])
                elif source=='DE':
                    points=batch[(series['crop'],series['label'])]
                else:
                    points=batch[series['crop']]
            elif country == 'NL':
                points = fetch_nl(series)
            elif country == 'FR':
                points = fetch_fr(series)
            else:
                points = fetch_alpine(series)
            results[sid] = validated(series, points, date.today())
        except Exception as exc:
            errors.append(f"{country} {series['crop']} {type(exc).__name__}: {str(exc)[:180]}")
    return results, errors


def run():
    html = Path('index.html').read_text(encoding='utf-8')
    seed = json.loads(re.search(r'<script id="euData" type="application/json">(.*?)</script>',html).group(1))
    previous = json.loads(Path('previous.json').read_text()) if Path('previous.json').is_file() else None
    if previous:
        for series in previous['series']:
            validated(series, series['points'], date.today())
    source = seed['series']
    saved = history(source, previous)
    groups = {c:[s for s in source if s['country']==c] for c in ('ES','DE','AT','CH','NL','FR')}
    has_archive=previous and any(r.get('feed')=='regional' for r in previous['series'])
    jobs=[(country,items,not has_archive) for country,items in groups.items()]
    reports = []
    ok = []
    unavailable = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for (country,items),(new, errors) in zip(groups.items(),pool.map(collect_country, jobs)):
            for err in errors:
                print('Warning:', ' '.join(err.split()))
            unavailable.extend(key(s) for s in items if not s.get("manual") and key(s) not in new)
            added, found = 0, 0
            for sid, incoming in new.items():
                for t, row in incoming.items():
                    found += 1
                    # Append only. A revision to an old published price needs review.
                    if t not in saved[sid]:
                        saved[sid][t] = row
                        added += 1
            if found:
                ok.append(country)
            else:
                print(f'::warning::{country} returned no usable quotes. Previous prices retained.')
            line = f'{country} | {found} | {added} | {len(errors)}'
            reports.append(line)
            print(line)
    today = date.today().isoformat()
    for s in source:
        dic = saved[key(s)]
        s['points'] = [dic[d] for d in sorted(dic)]
    package = dict(version=1,asOf=today,series=source,checked=ok,unavailable=unavailable)
    Path('europe.json').write_text(json.dumps(package,ensure_ascii=False,separators=(',',':'))+'\n',encoding='utf-8')
    if os.getenv('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as log:
            print('## European vegetables · '+today+'\n\nMarket | Prices read | New records | Errors\n---|---:|---:|---:\n'+'\n'.join(reports),file=log)
    if not ok:
        raise RuntimeError('All sources unavailable, keeping the previous feed')


if __name__ == '__main__':
    run()

