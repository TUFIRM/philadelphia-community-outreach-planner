"""
09_community_orgs.py

Community organizations across Philadelphia, from three sources matched into one list, plus
Registered Community Organizations (RCOs). Both app layers start switched off; the app filters
the organizations to Temple's 8 priority ZIP codes (19121, 19122, 19123, 19125, 19130, 19132,
19133, 19140) by default, or to any ZIP / boundary the map reader picks, and downloads the list.

Sources
    FIRM contact list   data/raw/north_philly_cbos_contacts.csv, hand-researched (websites, contacts).
                        Placed with the City's OPA address points, then OpenStreetMap Nominatim.
    OpenStreetMap       community centres, social facilities, food banks, NGO / charity / association
                        offices and places of worship anywhere in the city (Overpass API).
    IRS                 the Exempt Organizations Business Master File for Pennsylvania (eo_pa.csv) and
                        the auto-revocation list: EIN, 501(c) type, activity code (NTEE), latest return.
                        Downloaded again into data/raw/irs when the copy is over IRS_MAX_AGE_DAYS old.

Matching and checks
    - Each FIRM / OpenStreetMap organization is matched to the IRS by name and place (same ZIP or
      within 400 m). Columns say where it was found (on_contact_list, in_osm, in_irs, source_note).
    - IRS nonprofits that serve the community (human services, food, youth, housing, health, arts,
      civic, religious ...; not private foundations, schools, hospitals, PTAs) that match nothing are
      added as IRS-only organizations.
    - The IRS only has a MAILING address, often a treasurer's or volunteer's home. Every IRS address
      is checked against the City property records (data/raw/OPA_PROPERTIES_PUBLIC.csv): homes,
      PO boxes and addresses shared by many organizations (accountants, agents) never go on the map;
      those organizations stay in the workbook as candidates until someone gives a site address.
      The IRS "in care of" name is never read.
    - Places of worship, and every organization with a website, have their website checked for
      community programs (food pantry, after-school, ESL ...). A place of worship goes on the map
      when programs are found; otherwise it stays a candidate. Results are kept in
      data/processed/community_orgs/website_checks.json and redone after WEB_RECHECK_DAYS.
    - Each row gets a Google Maps link so a person can compare the IRS and map addresses.

Outputs
    docs/data/cbos.geojson   organizations on the map (citywide)
    docs/data/rcos.geojson   RCO boundaries (City Planning Commission, Zoning_RCO) touching a priority ZIP
    data/processed/community_orgs/cbos_to_check.xlsx   VERIFY HERE. Sheets: CBOs - all, CBOs - priority
        ZIPs, RCOs - all, RCOs - priority ZIPs, to check. Fill in status / verified_by / verified_date /
        notes on any sheet; they are read back and kept on every run (see "the verification workbook").
    data/processed/community_orgs/cbos_edits.xlsx      CORRECT HERE: name, type, address, contacts,
        lat/lon, decision keep/remove (see "the editable review workbook").

Run from the repo root (close both workbooks in Excel first):
    python scripts/09_community_orgs.py
"""

import io
import json
import os
import re
import time
import unicodedata
import zipfile
from concurrent.futures import ThreadPoolExecutor
from difflib import SequenceMatcher
from urllib.parse import quote_plus, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import geopandas as gpd
import pandas as pd
import requests
from shapely.geometry import Point

from common import PROCESSED, RAW, WEB_DATA

PRIORITY_ZIPS = {"19121", "19122", "19123", "19125", "19130", "19132", "19133", "19140"}
CBO_CSV = RAW / "north_philly_cbos_contacts.csv"
OPA_CSV = RAW / "OPA_PROPERTIES_PUBLIC.csv"
IRS_DIR = RAW / "irs"
IRS_BMF_URL = "https://www.irs.gov/pub/irs-soi/eo_pa.csv"
IRS_REVOKED_URL = "https://apps.irs.gov/pub/epostcard/data-download-revocation.zip"
IRS_MAX_AGE_DAYS = 25      # the IRS updates both files monthly
ACTIVE_YEARS = 3           # no IRS return for this long = flagged (the IRS revokes after 3 years of not filing)
SHARED_ADDRESS = 4         # this many IRS organizations at one address = an accountant / agent, not a site
OUT_DIR = PROCESSED / "community_orgs"
WEB_CHECKS = OUT_DIR / "website_checks.json"
WEB_RECHECK_DAYS = 365
CITY_GIS = "https://services.arcgis.com/fLeGjb7u4uXqeF9q/arcgis/rest/services"
OVERPASS = "https://overpass-api.de/api/interpreter"
OVERPASS_URLS = [OVERPASS, "https://overpass.private.coffee/api/interpreter"]   # same backup the app uses
NOMINATIM = "https://nominatim.openstreetmap.org/search"
UA = {"User-Agent": "Temple FIRM community outreach planner (firm@temple.edu)"}
# type = the standard categories; type_detail = what the FIRM list, OpenStreetMap or the IRS called it
PUBLISH_COLS = ["name", "type", "type_detail", "categories", "activities", "address", "address_source", "zip", "phone", "email",
                "website", "contact_name", "contact_title", "source", "sources", "ein", "irs_type", "irs_activity",
                "irs_last_filed", "irs_status", "verified", "google_place_id"]
STALE_YEARS = 2     # OpenStreetMap finds not touched for this long are flagged in the workbooks
# OpenStreetMap tags that mark community organizations (schools are left out); places of worship are
# searched too and kept on the map only when their website shows community programs
OSM_FILTERS = [
    'nwr["amenity"~"^(community_centre|social_facility|social_centre|food_bank)$"]',
    'nwr["office"~"^(ngo|association|charity|foundation|non_profit)$"]',
    'nwr["social_facility"]',
    'nwr["amenity"="place_of_worship"]',
]
ON_MAP = ("kept", "found (new)", "found (IRS)", "kept (review)")


def city_zips():
    z = gpd.read_file(WEB_DATA / "zip_codes.geojson").to_crs(4326)
    z["code"] = z["code"].astype(str)
    return z[["code", "geometry"]]


def zip_of_address(addr):
    m = re.findall(r"(?<!\d)(19\d{3})(?!\d)", str(addr))
    return m[0] if m else ""


def zip_at(zips, lon, lat):
    if lon is None or lat is None or pd.isna(lon):
        return ""
    hit = zips[zips.contains(Point(lon, lat))]
    return hit.iloc[0]["code"] if len(hit) else ""


def opa_points():
    """Address key -> (lon, lat) from the public OPA lookup built by scripts/08."""
    pts = {}
    for p in (WEB_DATA / "addresses").glob("*.json"):
        for name, rows in json.loads(p.read_text()).items():
            for d, s, num, lon, lat, z in rows:
                pts.setdefault(" ".join(f"{num} {d} {name} {s}".split()), (lon / 1e5, lat / 1e5))
                pts.setdefault(" ".join(f"{num} {d} {name}".split()), (lon / 1e5, lat / 1e5))
                pts.setdefault(" ".join(f"{num} {name}".split()), (lon / 1e5, lat / 1e5))
    return pts


WORDS = {"STREET": "ST", "AVENUE": "AVE", "ROAD": "RD", "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W",
         "BOULEVARD": "BLVD", "DRIVE": "DR", "LANE": "LN", "PLACE": "PL"}


def address_keys(street):
    w = [WORDS.get(x, x) for x in re.sub(r"[^A-Z0-9 ]", " ", str(street).upper()).split()]
    if len(w) < 2 or not w[0][0].isdigit():
        return []
    num = re.sub(r"\D.*$", "", w[0]).lstrip("0")
    rest = w[1:]
    keys = [[num, *rest], [num, *rest[:-1]] if len(rest) > 1 else None,
            [num, *(rest[1:] if rest[0] in {"N", "S", "E", "W"} else rest)]]
    return [" ".join(k) for k in keys if k]


def clean_street(addr):
    """'1628-30 N 15th St Ste 2, 19121, Philadelphia' -> '1628 N 15th St' (for the address lookups)."""
    street = re.split(r",", str(addr))[0]
    street = re.sub(r"\s*(#|\bSte\b|\bSuite\b|\bUnit\b|\bApt\b|\bRm\b|\bRoom\b|\bFl\b|\bFloor\b|\d+(st|nd|rd|th) Fl).*$",
                    "", street, flags=re.I).strip()
    street = re.sub(r"^(\d+)-\d+\b", r"\1", street)
    m = re.match(rf"^(\d[\w-]*\s+\S+(?:\s+\S+)*?\s+(?:{SUFFIXES})\b)", street, flags=re.I)   # '1220 N Broad St 704 02'
    return m[1] if m else street


SUFFIXES = ("ST|STREET|AVE|AVENUE|RD|ROAD|BLVD|BOULEVARD|DR|DRIVE|LN|LANE|PL|PLACE|PIKE|WAY|CT|COURT|TER|TERRACE|"
            "PKWY|PARKWAY|SQ|SQUARE|CIR|CIRCLE|HWY|ROW|WALK|ALY|MALL")


def parcel_keys(location):
    """OPA locations can be ranges ('621-23 N 2ND ST' = 621 and 623): one address key per number."""
    m = re.match(r"^(\d+)-(\d+)\b(.*)$", str(location).strip())
    if not m:
        return address_keys(location)[:1]
    a, b, rest = m[1], m[2], m[3]
    hi, lo = int(a[:len(a) - len(b)] + b) if len(b) < len(a) else int(b), int(a)
    if hi < lo or hi - lo > 80:
        return address_keys(f"{a}{rest}")[:1]
    step = 2 if (hi - lo) % 2 == 0 else 1
    return [k for n in range(lo, hi + 1, step) for k in address_keys(f"{n}{rest}")[:1]]


def nominatim(addr):
    time.sleep(1.1)                                   # Nominatim usage policy: max 1 request a second
    r = requests.get(NOMINATIM, headers=UA, timeout=60, params={"q": addr, "format": "json", "limit": 1,
                                                                 "countrycodes": "us"})
    r.raise_for_status()
    j = r.json()
    return (float(j[0]["lon"]), float(j[0]["lat"])) if j else None


def load_list(zips, lookup):
    src = pd.read_csv(CBO_CSV, dtype=str).fillna("")
    rows = []
    for _, r in src.iterrows():
        addr = r["street_address"]
        z = zip_of_address(addr)
        street = clean_street(addr)
        hit = next((lookup[k] for k in address_keys(street) if k in lookup), None)
        how = "City address (OPA)"
        if hit is None:
            hit = nominatim(addr)
            how = "OpenStreetMap (Nominatim)"
        if hit is None and r["latitude"] and r["longitude"]:
            hit, how = (float(r["longitude"]), float(r["latitude"])), "coordinates in the list"
        lon, lat = hit if hit else (None, None)
        in_city = bool(hit) and zips.contains(Point(lon, lat)).any()
        rows.append({"name": r["name"], "type": r["type"], "address": addr, "zip": z or zip_at(zips, lon, lat),
                     "phone": r["phone"], "email": r["email"], "website": r["website"],
                     "contact_name": r["contact_name"], "contact_title": r["contact_title"], "source": "FIRM list",
                     "google_place_id": r.get("google_place_id", ""), "lon": lon, "lat": lat,
                     "located_by": how if hit else "not located",
                     "result": "kept" if (in_city or z in set(zips["code"]) or not hit) else "left out: outside Philadelphia"})
    return pd.DataFrame(rows)


def osm_finds(zips):
    w, s, e, n = zips.total_bounds
    q = "[out:json][timeout:300];(" + "".join(f"{f}({s},{w},{n},{e});" for f in OSM_FILTERS) + ");out center tags meta;"
    elements, last = None, None
    for attempt in range(6):                  # main server and a backup, a few rounds (Overpass is often busy)
        url = OVERPASS_URLS[attempt % len(OVERPASS_URLS)]
        try:
            r = requests.post(url, data={"data": q}, headers=UA, timeout=400)
            r.raise_for_status()
            elements = r.json().get("elements", [])
            break
        except (requests.RequestException, ValueError) as err:
            last = err
            wait = 30 * (attempt // len(OVERPASS_URLS) + 1)
            print(f"  Overpass ({url}) failed: {err}; trying again in {wait}s")
            time.sleep(wait)
    if elements is None:
        raise RuntimeError(f"OpenStreetMap (Overpass) did not answer: {last}")
    out = []
    for el in elements:
        t = el.get("tags", {})
        name = t.get("name", "").strip()
        lon, lat = (el.get("lon"), el.get("lat")) if "lon" in el else (el.get("center", {}).get("lon"), el.get("center", {}).get("lat"))
        if not name or lon is None:
            continue
        worship = t.get("amenity") == "place_of_worship"
        if worship:
            faith = " / ".join(x.replace("_", " ").title() for x in [t.get("religion", ""), t.get("denomination", "")] if x)
            kind = "Place of worship" + (f" ({faith})" if faith else "")
        else:
            kind = (t.get("social_facility") or t.get("amenity") or t.get("office") or "").replace("_", " ").title()
        street = " ".join(x for x in [t.get("addr:housenumber", ""), t.get("addr:street", "")] if x)
        out.append({"name": name, "type": kind, "address": street,
                    "phone": t.get("phone", t.get("contact:phone", "")),
                    "email": t.get("email", t.get("contact:email", "")),
                    "website": t.get("website", t.get("contact:website", t.get("url", ""))),
                    "contact_name": "", "contact_title": "", "source": "OpenStreetMap", "worship": worship,
                    "lon": round(lon, 6), "lat": round(lat, 6), "located_by": f"OpenStreetMap {el['type']} {el['id']}",
                    # last time anyone touched it in OSM (or its check_date): shown so stale entries stand out
                    "osm_updated": (t.get("check_date") or el.get("timestamp", ""))[:10],
                    "result": "found (new)"})
    found = pd.DataFrame(out)
    if found.empty:
        return found
    pts = gpd.GeoDataFrame(found, geometry=gpd.points_from_xy(found["lon"], found["lat"]), crs=4326)
    joined = gpd.sjoin(pts, zips, how="inner", predicate="within")       # inside the city, with its ZIP
    joined = joined[~joined.index.duplicated()]
    found = found.loc[joined.index].copy()
    found["zip"] = joined["code"].values                                  # OSM postcodes are sometimes wrong
    return found.reset_index(drop=True)


# OSM finds left out of the public layer: places where people live or receive residential care
# (mapping them exposes residents), plus unions and fraternities. Reviewed 2026-10-16.
EXCLUDE_TYPES = {"Nursing Home", "Assisted Living", "Shelter"}
EXCLUDE_NAME = re.compile(r"\b(apartments?|manor|towers|residence|recovery residence|nursing|union local|"
                          r"alpha kappa|fraternity|sorority)\b", re.I)
EXCLUDE_NAMES = {"hannah house, inc.": "residential program", "help usa": "shelter / housing provider",
                 "fresh start": "residential program", "guild house west": "senior apartments",
                 "herbert arlene homes": "housing", "gilbert's shoes": "not a community organization"}
KEEP_NAME = re.compile(r"senior cent|community cent", re.I)   # e.g. a senior or community center in a housing complex stays


def screen(found):
    if found.empty:
        return found
    found = found.copy()
    for i, f in found[found["result"] == "found (new)"].iterrows():
        why = EXCLUDE_NAMES.get(f["name"].strip().lower())
        if not why and f["type"] in EXCLUDE_TYPES:
            why = f["type"].lower()
        if not why and not f["worship"] and EXCLUDE_NAME.search(f["name"]) and not KEEP_NAME.search(f["name"]):
            why = "residence, union or fraternity"
        if not why and not re.search(r"[A-Za-z]{3}", f["name"]):
            why = "no real name in OpenStreetMap"
        if why:
            found.at[i, "result"] = f"left out: {why}"
    return found


# Map categories, in priority order: the script guesses up to two (split symbol); a person can set
# any number in the type column of cbos_edits.xlsx.
CATEGORIES = [
    ("Food", r"food|pantry|kitchen|philabundance|care closet|feeding"),
    ("Youth & education", r"youth|teen|child|kids|boys & girls|school|learning|education|college|cyber village|\bpal\b|athletic|idaay"),
    ("Seniors", r"senior|older adult|aging|adult day"),
    ("Health & social services", r"social service|human service|health|treatment|recovery|\bwic\b|family|women|congreso|catholic social|"
                                 r"united fund|resource center|advocate center|rescue mission|neighbors|guild|fathers? day|prison|second chance|benephilly|lift-"),
    ("Housing & civic", r"\bcdc\b|\bnac\b|civic|development|revitalization|habitat|alliance|energy coordinating|sanctuary|congress|"
                        r"advisory|neighborhood action|foundation|nonprofit|non profit"),
    ("Arts & culture", r"\barts?\b|mural|taller|cultur|historic"),
    ("Community centers & recreation", r"community cent|community building|recreation|rec center|ymca|\byac\b|community space|life center|"
                                       r"house, inc|community outreach|urban farm"),
    ("Faith-based", r"church|baptist|tabernacle|ministr|chapel|\ba\.?m\.?e\b|presbyterian|lutheran|methodist|catholic|iglesia|cristiano|"
                    r"holy|memorial temple|temple church|temple of|prayer|worship|moorish science|deliverance|redemption|redeem|"
                    r"faith|jerusalem|zion|morning star|pilgrim|bethel|commandment|sol de justicia|baabun nasr|father's house|st\. |"
                    r"mosque|masjid|synagogue|congregation|religion"),
]


STANDARD_TYPES = [c for c, _ in CATEGORIES] + ["Other"]


def categories(name, kind):
    """Up to two standard categories guessed from the name and the source's own description.
    A person can set any number in the type column of cbos_edits.xlsx (see parse_types)."""
    text = f"{name} | {kind}".lower()
    hits = [c for c, pat in CATEGORIES if re.search(pat, text)]
    return ";".join(hits[:2]) if hits else "Other"


def parse_types(text):
    """'Food; Faith-based' (or commas) -> (['Food', 'Faith-based'], [parts that are not standard types])."""
    by_lower = {t.lower(): t for t in STANDARD_TYPES}
    good, bad = [], []
    for part in re.split(r"[;,]", str(text)):
        part = part.strip()
        if not part:
            continue
        t = by_lower.get(part.lower())
        (good if t else bad).append(t or part)
    return list(dict.fromkeys(good)), bad


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower().replace("&", "and"))


def drop_duplicates_of_list(found, listed):
    """An OSM find within 60 ft of a list entry, or with (nearly) the same name within 1 km, is the same
    organization (citywide, a name alone isn't enough: Philabundance has several sites).
    dup_of = the list entry's name (its in_osm column then points at the OSM feature)."""
    if found.empty:
        return found
    found = found.copy()
    found["dup_of"] = ""
    listed = listed[listed["lon"].notna()]
    lp = gpd.GeoDataFrame(listed, geometry=gpd.points_from_xy(listed["lon"], listed["lat"]), crs=4326).to_crs(2272)
    ltok = [name_tokens(n) for n in listed["name"]]
    pts = gpd.GeoSeries(gpd.points_from_xy(found["lon"], found["lat"]), index=found.index, crs=4326).to_crs(2272)
    for i, f in found.iterrows():
        if not len(lp):
            break
        d = lp.distance(pts[i]).values
        tok = name_tokens(f["name"])
        same = None
        for k in d.argsort():
            if d[k] > 3281:                                  # EPSG:2272 is in feet: 1 km
                break
            if d[k] < 60 or (tok and name_score(tok, ltok[k]) >= 0.9):
                same = listed.iloc[k]["name"]
                break
        if same:
            found.at[i, "result"] = "already on the list (OSM duplicate)"
            found.at[i, "dup_of"] = same
    return found


# ---------------------------------------------------------------- IRS
NTEE_MAJOR = {"A": "Arts, culture & humanities", "B": "Education", "C": "Environment", "D": "Animal-related",
              "E": "Health care", "F": "Mental health & crisis intervention", "G": "Diseases & disorders",
              "H": "Medical research", "I": "Crime & legal-related", "J": "Employment", "K": "Food, agriculture & nutrition",
              "L": "Housing & shelter", "M": "Public safety & disaster relief", "N": "Recreation & sports",
              "O": "Youth development", "P": "Human services", "Q": "International affairs", "R": "Civil rights & advocacy",
              "S": "Community improvement", "T": "Philanthropy & grantmaking", "U": "Science & technology",
              "V": "Social science", "W": "Public & societal benefit", "X": "Religion-related", "Y": "Mutual & membership benefit",
              "Z": "Unknown"}
NTEE_CODES = {"A20": "Arts & culture", "A23": "Cultural & ethnic awareness", "A25": "Arts education", "A50": "Museums",
              "A65": "Theater", "A68": "Music", "B60": "Adult education", "B70": "Libraries", "B90": "Educational services",
              "B92": "Remedial reading & encouragement", "C30": "Natural resources", "C34": "Land resources conservation",
              "E32": "Community health clinic", "E70": "Public health", "E86": "Patient & family support",
              "F20": "Substance abuse prevention", "F30": "Mental health treatment", "F40": "Hotlines & crisis intervention",
              "F60": "Counseling", "I20": "Crime prevention", "I40": "Rehabilitation of offenders", "I70": "Violence prevention",
              "I80": "Legal services", "J20": "Employment preparation", "J22": "Job training", "J30": "Vocational rehabilitation",
              "K30": "Food programs", "K31": "Food banks & pantries", "K34": "Congregate meals", "K36": "Meals on wheels",
              "K40": "Nutrition", "L20": "Housing development", "L25": "Housing rehabilitation", "L30": "Housing search assistance",
              "L80": "Housing support", "L81": "Home improvement & repairs", "L82": "Housing expense reduction",
              "N20": "Camps", "N30": "Physical fitness & recreation facilities", "N31": "Community recreation center",
              "N60": "Amateur sports", "N63": "Basketball", "N64": "Soccer", "N65": "Football", "N70": "Amateur sports competitions",
              "O20": "Youth centers & clubs", "O21": "Boys clubs", "O22": "Girls clubs", "O23": "Boys & girls clubs",
              "O30": "Adult & child matching programs", "O40": "Scouting", "O50": "Youth development programs",
              "O53": "Youth development - agricultural", "O54": "Youth development - business", "O55": "Youth development - religious leadership",
              "P20": "Human services", "P21": "American Red Cross", "P22": "Urban League", "P26": "Volunteers of America",
              "P27": "YMCA / YWCA / YMHA / YWHA", "P28": "Neighborhood center", "P29": "Thrift shop", "P30": "Children & youth services",
              "P31": "Adoption", "P32": "Foster care", "P33": "Child day care", "P40": "Family services", "P42": "Single parent agency",
              "P44": "In-home assistance", "P45": "Family services for adolescent parents", "P46": "Family counseling",
              "P50": "Personal social services", "P51": "Financial counseling", "P52": "Transportation assistance",
              "P58": "Gift distribution", "P60": "Emergency assistance", "P61": "Travelers aid", "P62": "Victims services",
              "P80": "Services to promote independence", "P81": "Senior center", "P82": "Developmentally disabled services",
              "P84": "Ethnic & immigrant services", "P85": "Homeless services", "P86": "Blind & visually impaired services",
              "P87": "Deaf & hearing impaired services", "P99": "Human services", "R20": "Civil rights", "R22": "Minority rights",
              "R30": "Intergroup & race relations", "R40": "Voter education & registration", "S20": "Community & neighborhood development",
              "S21": "Community coalitions", "S22": "Neighborhood & block associations", "S30": "Economic development",
              "S31": "Urban & community economic development", "S40": "Business & industry", "S41": "Chamber of commerce",
              "S43": "Small business development", "S80": "Community service clubs", "S81": "Women's service clubs",
              "S82": "Men's service clubs", "W30": "Military & veterans", "W70": "Leadership development", "W90": "Consumer protection",
              "X20": "Christian", "X21": "Protestant", "X22": "Roman Catholic", "X30": "Jewish", "X40": "Islamic", "X50": "Buddhist",
              "X70": "Hindu", "X80": "Religious media", "X90": "Interfaith coalitions", "X99": "Religion-related"}
# NTEE major group -> map category (P81 senior centers and similar are Seniors, below)
NTEE_CATEGORY = {"A": "Arts & culture", "B": "Youth & education", "C": "Housing & civic", "E": "Health & social services",
                 "F": "Health & social services", "I": "Housing & civic", "J": "Health & social services", "K": "Food",
                 "L": "Housing & civic", "M": "Housing & civic", "N": "Community centers & recreation", "O": "Youth & education",
                 "P": "Health & social services", "R": "Housing & civic", "S": "Housing & civic", "W": "Housing & civic",
                 "X": "Faith-based"}
# IRS activity codes left OFF the map for privacy (places where people live or get residential care), like
# the OpenStreetMap filter above: low-income / senior housing, shelters, group homes, residential treatment
PRIVACY_NTEE = re.compile(r"^(L21|L22|L40|L41|P43|P7\d|F22|F33|E9\d)")
SUBSECTION = {"03": "501(c)(3)", "04": "501(c)(4)"}
RESIDENTIAL = {"SINGLE FAMILY", "MULTI FAMILY", "APARTMENTS  > 4 UNITS", "GARAGE - RESIDENTIAL", "VACANT LAND - RESIDENTIAL"}
# A home-type property counts as a site only when a congregation or the City owns it (a person-named
# organization "owning" its own address is someone's home)
SITE_OWNER = re.compile(r"CHURCH|MINIST|CONGREG|MOSQUE|MASJID|SYNAGOG|TABERNACLE|DIOCESE|PARISH|BAPTIST|METHODIST|"
                        r"EPISCOPAL|LUTHERAN|PRESBYTERIAN|ISLAMIC|CITY OF PHILA|REDEVELOPMENT|HOUSING AUTH|LAND BANK", re.I)
ORG_WORDS = re.compile(r"\b(INC|CORP|CORPORATION|ASSOC|ASSOCIATION|FOUNDATION|CDC|CENTER|SOCIETY|COUNCIL|MISSION)\b", re.I)
APARTMENT = re.compile(r"\bAPT\b|\bAPARTMENT\b", re.I)
PO_BOX = re.compile(r"\bP\.?\s*O\.?\s*BOX\b|^BOX\s+\d|\bPMB\b|\bPOST OFFICE BOX\b", re.I)


def fetch_cached(url, path, max_age_days=IRS_MAX_AGE_DAYS):
    """Download url to path unless a copy newer than max_age_days is there. Keeps the old copy if the IRS is down."""
    if path.exists() and (time.time() - path.stat().st_mtime) / 86400 < max_age_days:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    try:
        with requests.get(url, headers=UA, timeout=600, stream=True) as r:
            r.raise_for_status()
            with open(tmp, "wb") as fh:
                for chunk in r.iter_content(1 << 20):
                    fh.write(chunk)
        tmp.replace(path)
        print(f"  downloaded {url} -> {path.name}")
    except requests.RequestException as err:
        if not path.exists():
            raise
        print(f"  WARNING: could not download {url} ({err}); using the copy from "
              f"{pd.Timestamp(path.stat().st_mtime, unit='s'):%Y-%m-%d}")
    return path


NOT_CBO_NAME = re.compile(r"\b(CHARTER|SCHOOLS?|COLLEGE|UNIVERSITY|ALUMNI|BOOSTERS?|SCHOLARSHIPS?|PTA|PTO|HOME AND SCHOOL)\b")


def irs_relevant(ntee, subsection, foundation, name=""):
    """Community-serving nonprofits: not private foundations, schools, hospitals, PTAs, scholarships, clubs."""
    if subsection not in SUBSECTION or foundation in ("02", "03", "04") or NOT_CBO_NAME.search(name):
        return False
    m = ntee[:1]
    if not m or m in "DGHQTUVYZ":
        return False
    if m == "B":
        return ntee[:2] in ("B6", "B7") or ntee[:3] in ("B90", "B92", "B99")
    if m == "E" and ntee[:2] == "E2":            # hospitals
        return False
    return True


def irs_status(r, today):
    req, tp = r["FILING_REQ_CD"], r["TAX_PERIOD"]
    if req in ("06", "13"):
        return "Church / religious: not required to file"
    if req in ("00", "07", "14") and not tp:
        return "Not required to file"
    if not tp:
        return "No IRS return on file"
    filed = pd.Timestamp(f"{tp[:4]}-{tp[4:6]}-01")
    if (today - filed).days / 365.25 > ACTIVE_YEARS:
        return f"No IRS return since {tp[:4]}"
    return f"Active: filed for {tp[:4]}"


def load_irs(city_codes):
    """The IRS master file, Philadelphia ZIPs only. ICO ('in care of', a person) is never read."""
    p = fetch_cached(IRS_BMF_URL, IRS_DIR / "eo_pa.csv")
    cols = ["EIN", "NAME", "STREET", "CITY", "ZIP", "SUBSECTION", "FOUNDATION", "TAX_PERIOD", "FILING_REQ_CD",
            "NTEE_CD", "RULING"]
    d = pd.read_csv(p, dtype=str, usecols=cols).fillna("")
    d["zip5"] = d["ZIP"].str[:5]
    d = d[d["zip5"].isin(city_codes)].copy()
    today = pd.Timestamp.today()
    d["status"] = d.apply(irs_status, axis=1, today=today)
    d["relevant"] = [irs_relevant(n, s, f, nm) for n, s, f, nm in zip(d["NTEE_CD"], d["SUBSECTION"], d["FOUNDATION"], d["NAME"])]
    d["ntee_desc"] = [NTEE_CODES.get(n[:3]) or NTEE_MAJOR.get(n[:1], "") for n in d["NTEE_CD"]]
    d["last_filed"] = d["TAX_PERIOD"].str.replace(r"^(\d{4})(\d{2})$", r"\1-\2", regex=True)
    return d.reset_index(drop=True)


def load_revoked():
    """Philadelphia organizations on the IRS auto-revocation list (lost exemption for not filing 3 years)."""
    p = fetch_cached(IRS_REVOKED_URL, IRS_DIR / "revocation.zip")
    rows = []
    with zipfile.ZipFile(p) as z, z.open(z.namelist()[0]) as fh:
        for line in io.TextIOWrapper(fh, encoding="latin-1"):
            f = line.rstrip("\n").split("|")
            if len(f) >= 11 and f[4].strip().upper() == "PHILADELPHIA" and f[5].strip() == "PA":
                rows.append({"EIN": f[0], "NAME": f[1].strip(), "zip5": f[6][:5], "revoked": f[9].strip(),
                             "reinstated": f[11].strip() if len(f) > 11 else ""})
    return pd.DataFrame(rows, columns=["EIN", "NAME", "zip5", "revoked", "reinstated"])


def opa_parcels(keys):
    """Address key -> (category, owner, lon, lat) from the City property file, only for the keys asked for."""
    from pyproj import Transformer
    out = {}
    if not OPA_CSV.exists():
        print(f"  WARNING: {OPA_CSV} not found - IRS addresses can't be checked for homes, so none are mapped")
        return out
    to_ll = Transformer.from_crs(2272, 4326, always_xy=True)
    for chunk in pd.read_csv(OPA_CSV, usecols=["location", "category_code_description", "owner_1", "shape"], dtype=str,
                             chunksize=200_000):
        chunk = chunk.fillna("")
        for loc, cat, own, shp in zip(chunk["location"], chunk["category_code_description"], chunk["owner_1"], chunk["shape"]):
            hits = [k for k in parcel_keys(loc) if k in keys and k not in out]
            if not hits:
                continue
            m = re.search(r"POINT\(([-\d.]+) ([-\d.]+)\)", shp)
            lon, lat = to_ll.transform(float(m[1]), float(m[2])) if m else (None, None)
            for k in hits:
                out[k] = (cat.strip(), own.strip(), lon, lat)
    return out


SMALL = {"of", "and", "the", "for", "in", "on", "at", "to", "a", "an", "de", "la", "del", "y", "el"}
UPPER = {"CDC", "NAC", "YMCA", "YWCA", "AME", "PAL", "USA", "II", "III", "IV", "LLC", "PA", "HIV", "AIDS", "ESL", "GED",
         "NAACP", "UMC", "CME", "COGIC", "AMEZ", "PTA", "LGBT", "LGBTQ", "NE", "NW", "SE", "SW", "UAW", "AFL", "CIO", "US"}


def nice(s):
    """IRS capitals -> 'Asociacion Puertorriquenos en Marcha Inc', '1900 N Broad St'."""
    out = []
    for i, w in enumerate(str(s).split()):
        u = w.upper().strip(",")
        if u in UPPER:
            out.append(w.upper())
        elif i and w.lower() in SMALL:
            out.append(w.lower())
        else:
            out.append("-".join(p[:1].upper() + p[1:].lower() for p in w.split("-")))
    return " ".join(out)


GENERIC = {"the", "of", "and", "inc", "incorporated", "corp", "corporation", "co", "company", "ltd", "llc", "assn",
           "association", "philadelphia", "phila", "pa", "penn", "pennsylvania", "org", "organization", "a", "an",
           "for", "at", "in", "de", "la", "el", "del", "los", "las", "to", "on", "usa", "us"}
ABBREV = {"st": "saint", "mt": "mount", "ctr": "center", "centre": "center", "comm": "community", "dev": "development",
          "svcs": "service", "svc": "service", "bapt": "baptist", "ch": "church", "assoc": "association", "intl": "international",
          "natl": "national", "ministry": "ministrie", "cdc": "community development", "ced": "community economic development",
          "nac": "neighborhood advisory committee", "rec": "recreation", "ymca": "ymca", "ame": "african methodist episcopal"}
# Words so common in organization names that sharing only these says nothing (after the plural 's' is dropped)
WEAK = {"church", "baptist", "christian", "christ", "jesu", "god", "holy", "faith", "gospel", "fellowship", "apostolic",
        "pentecostal", "methodist", "episcopal", "lutheran", "presbyterian", "catholic", "saint", "missionary", "ministrie",
        "temple", "tabernacle", "worship", "deliverance", "evangelical", "assembly", "assemblie", "new", "first", "second",
        "greater", "mount", "life", "house", "family", "center", "community", "service", "program", "development",
        "foundation", "united", "international", "outreach", "north", "south", "east", "west", "neighborhood", "african",
        "american", "philly", "trust", "fund", "council", "committee", "advisory", "action", "economic", "national"}


def stem(w):
    return w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w


def name_tokens(s):
    """'Hunting Park NAC (Hunting Park ...)' -> ('hunting', 'park', 'neighborhood', 'advisory', 'committee')."""
    s = unicodedata.normalize("NFD", str(s)).encode("ascii", "ignore").decode().lower().replace("&", " and ")
    s = re.sub(r"\([^)]*\)", " ", s)                      # parenthetical notes: '(22nd St office)'
    s = re.sub(r"([a-z])(\d)", r"\1 \2", re.sub(r"'s\b", "s", s))     # 'North10' = 'North 10'
    words = " ".join(ABBREV.get(w, w) for w in re.sub(r"[^a-z0-9 ]", " ", s).split()).split()
    return tuple(stem(w) for w in words if w not in GENERIC)


def strong(tokens):
    return set(tokens) - WEAK


def name_score(a, b):
    if not a or not b:
        return 0.0
    A, B = set(a), set(b)
    jac = len(A & B) / len(A | B)
    short, long_ = (A, B) if len(A) <= len(B) else (B, A)
    contain = 0.9 if len(short) >= 2 and short <= long_ and strong(short) else 0.0
    return max(SequenceMatcher(None, " ".join(a), " ".join(b)).ratio(), jac, contain)


def match_irs(sites, irs):
    """sites index -> (irs index, score): best name match in the same ZIP or within ~400 m (+ a bonus for the
    same street address or within 150 m), or a name that is unique and identical anywhere in the city."""
    idx = list(irs.index)
    toks = dict(zip(idx, irs["tokens"]))
    tset = {j: strong(t) for j, t in toks.items()}
    akeys = {j: set(k) for j, k in zip(idx, irs["addr_keys"])}
    lat = dict(zip(idx, irs["lat"]))
    lon = dict(zip(idx, irs["lon"]))
    by_zip, by_key, grid = {}, {}, {}
    for j, z in zip(idx, irs["zip5"]):
        by_zip.setdefault(z, []).append(j)
        by_key.setdefault(frozenset(toks[j]), []).append(j)
        if pd.notna(lat[j]):
            grid.setdefault((int(lat[j] * 200), int(lon[j] * 200)), []).append(j)
    out = {}
    for i, s in sites.iterrows():
        tok = s["tokens"]
        if not tok:
            continue
        exact = by_key.get(frozenset(tok), [])
        # a unique identical name anywhere (mailing ZIPs often differ) - not for places of worship,
        # whose names repeat across the city
        if len(exact) == 1 and strong(tok) and (not s["worship"] or irs.at[exact[0], "zip5"] == s["zip"]):
            out[i] = (exact[0], 1.0)
            continue
        cand = set(by_zip.get(s["zip"], []))
        has_pt = pd.notna(s["lat"])
        if has_pt:
            gy, gx = int(s["lat"] * 200), int(s["lon"] * 200)
            for dy in (-1, 0, 1):
                for dx in (-1, 0, 1):
                    cand.update(grid.get((gy + dy, gx + dx), []))
        best, best_j = 0.0, None
        sk = set(address_keys(clean_street(s["address"]))[:1])
        st = strong(tok)
        for j in cand:
            same_addr = bool(sk and sk & akeys[j])
            shared = st & tset[j]
            if not shared and not same_addr and set(tok) != set(toks[j]):
                continue                                     # only generic words in common
            sc = name_score(tok, toks[j])
            if same_addr:                                    # same street address and a name in common
                sc = max(sc + 0.15, 0.9 if shared else sc + 0.15)
            elif has_pt and pd.notna(lat[j]) and \
                    ((s["lat"] - lat[j]) * 111000) ** 2 + ((s["lon"] - lon[j]) * 85000) ** 2 < 150 ** 2:
                sc += 0.1
            if sc > best:
                best, best_j = sc, j
        if best_j is not None and best >= 0.85:
            out[i] = (best_j, round(min(best, 1.0), 2))
    return out


def classify_irs_addresses(irs, lookup):
    """Place each IRS mailing address and say whether it is a usable site (not a home, PO box or agent)."""
    irs["street_clean"] = [clean_street(s) for s in irs["STREET"]]
    irs["addr_keys"] = [tuple(address_keys(s)) for s in irs["street_clean"]]
    first = [k[0] if k else "" for k in irs["addr_keys"]]
    shared = pd.Series(first).value_counts()
    parcels = opa_parcels({k for k in first if k})
    lon, lat, kinds, ok = [], [], [], []
    for (_, r), k in zip(irs.iterrows(), first):
        p = parcels.get(k)
        hit = (p[2], p[3]) if p and p[2] is not None else next((lookup[x] for x in r["addr_keys"] if x in lookup), None)
        lon.append(round(hit[0], 6) if hit else None)
        lat.append(round(hit[1], 6) if hit else None)
        if PO_BOX.search(r["STREET"]):
            kind, good = "PO box", False
        elif not k:
            kind, good = "no street address", False
        elif shared.get(k, 0) >= SHARED_ADDRESS:
            kind, good = f"shared by {shared[k]} IRS organizations (likely an accountant or agent)", False
        elif APARTMENT.search(r["STREET"]):
            kind, good = "apartment (Apt in the address)", False
        elif k not in parcels:
            kind, good = "not found in City property records", False
        else:
            cat, owner = parcels[k][:2]
            site_owner = bool(SITE_OWNER.search(owner))
            own_org = site_owner or (bool(ORG_WORDS.search(owner)) and
                                     len(strong(name_tokens(owner)) & strong(name_tokens(r["NAME"]))) >= 1)
            if cat in RESIDENTIAL:
                kind, good = (("residential building owned by a congregation or the City", True) if site_owner
                              else ("home (residential property)", False))
            elif cat == "MIXED USE":
                kind, good = (("mixed use property owned by the organization", True) if own_org
                              else ("mixed use (may be an apartment above a store)", False))
            else:
                kind, good = f"{cat.lower() or 'unknown'} property", True
        kinds.append(kind)
        ok.append(good and hit is not None)
    irs["lon"], irs["lat"], irs["addr_type"], irs["mappable"] = lon, lat, kinds, ok
    return irs


# ---------------------------------------------------------------- website checks
ACTIVITIES = [
    ("Food pantry / meals", "Food", r"food pantry|food bank|food cupboard|soup kitchen|free (hot )?meals?|community meals?|"
                                    r"hot meals?|food distribution|grocer(y|ies) (giveaway|distribution)|feeding (the )?(hungry|community)|meal program"),
    ("Clothing", "Health & social services", r"clothing (closet|bank|drive|giveaway|ministry)|clothes closet|free clothing|coat drive"),
    ("After-school / youth", "Youth & education", r"after[- ]?school|tutoring|homework help|summer camp|day camp|youth program|"
                                                  r"teen program|mentoring program|youth ministry"),
    ("Adult education / ESL / GED", "Youth & education", r"\bged\b|\besl\b|english classes|english as a second|adult education|"
                                                         r"adult literacy|computer classes|citizenship classes"),
    ("Jobs / financial help", "Health & social services", r"job training|workforce development|job readiness|employment services|"
                                                          r"financial literacy|free tax preparation|\bvita\b"),
    ("Seniors", "Seniors", r"senior (program|ministry|center|citizens? (program|ministry|lunch))|older adults|seniors? lunch"),
    ("Health / recovery", "Health & social services", r"health (fair|screening|ministry)|blood pressure|hiv testing|recovery (program|ministry|meeting)|"
                                                      r"narcotics anonymous|alcoholics anonymous|counseling services|mental health"),
    ("Housing / utility help", "Housing & civic", r"rental assistance|rent assistance|utility assistance|housing (assistance|counseling)|"
                                                  r"homeless (ministry|outreach|services)"),
    ("Community space / events", "Community centers & recreation", r"community (center|centre|garden|room|hall)|block party"),
]
ACTIVITY_CAT = {label: cat for label, cat, _ in ACTIVITIES}
PAGE_WORDS = re.compile(r"ministr|outreach|program|service|community|youth|food|pantry|serve|mission|event", re.I)


def page_text(html):
    html = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", html)
    return re.sub(r"\s+", " ", re.sub(r"(?s)<[^>]+>", " ", html)).lower()


# Website health: links in OpenStreetMap and the FIRM list go stale. Expired domains get bought and
# turned into gambling / spam sites, so a link is only published when it still leads to the organization.
BROWSER_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Temple FIRM community outreach planner link check"}
PARKED = re.compile(r"domain (is |may be )?for sale|buy this domain|this domain (name )?(has expired|is parked)|parked (free|domain)|"
                    r"hugedomains|sedo\.com|afternic|domain expired|website expired|renew (this|your) domain", re.I)
SPAM = re.compile(r"\b(casino|slot gacor|slot88|judi|togel|betting|poker online|viagra|cialis|escorts?|payday loans?|"
                  r"replica watches|mostbet)\b", re.I)             # whole words: 'prejudice' is not 'judi'
BOT_CHECK = re.compile(r"just a moment|verifying|attention required|client challenge|checking your browser|access denied", re.I)


def fetch_health(url):
    """What a browser gets at url: status, final address after redirects, page title, warning signs.
    Tried twice (a slow site gets a second, longer chance)."""
    err = ""
    for timeout in (15, 30):
        try:
            r = requests.get(url, headers=BROWSER_UA, timeout=timeout, allow_redirects=True)
            break
        except requests.exceptions.SSLError:
            return {"error": "security certificate error"}
        except requests.RequestException as e:
            err = type(e).__name__
    else:
        return {"error": f"does not load ({err})"}
    title = (re.search(r"(?is)<title[^>]*>(.*?)</title>", r.text[:200_000]) or [None, ""])[1]
    title = re.sub(r"\s+", " ", title).strip()[:120]
    text = page_text(r.text[:300_000])
    head = f"{title} {text[:4000]}"
    flags = [f for f, pat in (("parked", PARKED), ("spam", SPAM)) if pat.search(head)]
    if r.status_code < 400 and len(text.strip()) < 200:
        flags.append("empty")
    return {"status": r.status_code, "final_url": r.url, "title": title, "flags": flags}


def site_root(url):
    u = urlparse(url)
    return f"{u.scheme}://{u.netloc}/"


def domain(url):
    return urlparse(url if re.match(r"^https?://", url) else "https://" + url).netloc.lower().removeprefix("www.")


def same_organization_site(d0, d1, name, title):
    """A redirect to another domain is fine when it is clearly the same organization's new site."""
    c0, c1 = d0.split(".")[0], d1.split(".")[0]
    if c0 in c1 or c1 in c0 or len(os.path.commonprefix([c0, c1])) >= 5:
        return True
    words = [w for w in strong(name_tokens(name)) if len(w) >= 4]
    return any(w in c1 or w in title.lower() for w in words)


def website_verdict(url, name, res):
    """(website_status, the address to publish or '' when the link should not be shown)."""
    url = str(url).strip()
    if not re.match(r"^(https?://)?[\w-]+(\.[\w-]+)+(:\d+)?(/\S*)?$", url):
        return "not a web address", ""
    h = (res or {}).get("health")
    if not h:
        return "not checked", url

    def judge(h, link):
        if "error" in h:
            return h["error"], ""
        if "spam" in h["flags"]:
            if domain(h["final_url"]) == domain(link):
                return "site appears hacked (spam / gambling links on the page)", ""
            return f"leads to a spam / gambling site ({domain(h['final_url'])})", ""
        if "parked" in h["flags"]:
            return "domain expired or for sale", ""
        st = h["status"]
        if st == 403 or (st in (429, 503, 511) and BOT_CHECK.search(h["title"])):
            return "ok (the site blocks automated checks)", link
        if st >= 400:
            return f"broken (HTTP {st})", ""
        d0, d1 = domain(link), domain(h["final_url"])
        if d1 != d0 and not same_organization_site(d0, d1, name, h["title"]):
            return f"redirects to an unrelated site ({d1})", ""
        if d1 != d0:
            return f"ok (moved to {d1})", h["final_url"]
        return ("ok (page is almost empty)" if "empty" in h["flags"] else "ok"), link

    full = url if re.match(r"^https?://", url) else "https://" + url
    verdict, pub = judge(h, full)
    if not pub and h.get("root"):
        v2, pub2 = judge(h["root"], site_root(full))
        if pub2:
            return f"ok (home page; the link itself: {verdict})", pub2
    return verdict, pub


def website_ok(res):
    h = (res or {}).get("health") or {}
    return "error" not in h and h.get("status", 0) < 400 and not {"spam", "parked"} & set(h.get("flags", []))


def check_website(url):
    """Health of the link, then community programs on the home page and up to 3 linked program pages."""
    if not re.match(r"^https?://", url):
        url = "https://" + url
    health = fetch_health(url)
    if ("error" in health or health.get("status", 0) >= 400) and urlparse(url).path.strip("/"):
        health["root"] = fetch_health(site_root(url))      # a dead deep link: does the home page still work?
    found, pages = set(), 0
    try:
        base = urlparse(url)
        rp = RobotFileParser()
        try:
            rr = requests.get(f"{base.scheme}://{base.netloc}/robots.txt", headers=UA, timeout=8)
            rp.parse(rr.text.splitlines() if rr.ok else [])
        except requests.RequestException:
            rp.parse([])
        todo, seen = [url], set()
        while todo and pages < 4:
            u = todo.pop(0)
            if u in seen or not rp.can_fetch(UA["User-Agent"], u):
                continue
            seen.add(u)
            r = requests.get(u, headers=UA, timeout=12)
            if not r.ok or "html" not in r.headers.get("content-type", "html"):
                continue
            pages += 1
            text = page_text(r.text[:600_000])
            found.update(label for label, _, pat in ACTIVITIES if re.search(pat, text))
            if pages == 1:
                links = re.findall(r'href=["\']([^"\'#]+)', r.text)
                for h in links:
                    full = urljoin(r.url, h)
                    if urlparse(full).netloc == urlparse(r.url).netloc and PAGE_WORDS.search(h) and full not in todo:
                        todo.append(full)
                todo = todo[:4]
        return {"checked": f"{pd.Timestamp.today():%Y-%m-%d}", "ok": pages > 0,
                "activities": sorted(found, key=list(ACTIVITY_CAT).index), "health": health}
    except Exception as err:                                    # any bad site just counts as not checked
        return {"checked": f"{pd.Timestamp.today():%Y-%m-%d}", "ok": False, "activities": [], "error": str(err)[:120],
                "health": health}


def website_activities(urls):
    """url -> check result, from website_checks.json; sites not checked in WEB_RECHECK_DAYS are checked again,
    and a site that failed its health check is checked again on every run."""
    cache = json.loads(WEB_CHECKS.read_text()) if WEB_CHECKS.exists() else {}
    today = pd.Timestamp.today()
    due = [u for u in dict.fromkeys(urls) if u and (u not in cache or "health" not in cache[u] or not website_ok(cache[u]) or
                                                     (today - pd.Timestamp(cache[u]["checked"])).days > WEB_RECHECK_DAYS)]
    if due:
        print(f"  checking {len(due)} websites for community programs (cached in {WEB_CHECKS.name}) ...")
        with ThreadPoolExecutor(max_workers=12) as ex:
            for n, (u, res) in enumerate(zip(due, ex.map(check_website, due)), start=1):
                cache[u] = res
                if n % 100 == 0:
                    print(f"    {n}/{len(due)}")
                    WEB_CHECKS.write_text(json.dumps(cache, indent=0))
        WEB_CHECKS.write_text(json.dumps(cache, indent=0))
    return cache


# ---------------------------------------------------------------- RCOs
def rcos(zips):
    """(all RCOs citywide, the RCOs touching a priority ZIP); attributes cleaned, contacts' home addresses left out."""
    feats, offset = [], 0
    while True:
        r = requests.get(f"{CITY_GIS}/Zoning_RCO/FeatureServer/0/query", timeout=300, params={
            "where": "1=1", "outFields": "*", "outSR": 4326, "f": "geojson", "orderByFields": "objectid",
            "resultOffset": offset, "resultRecordCount": 1000})
        r.raise_for_status()
        b = r.json().get("features", [])
        feats += b
        offset += len(b)
        if len(b) < 1000:
            break
    g = gpd.GeoDataFrame.from_features(feats, crs=4326)
    g = g[g.geometry.notna()].copy()
    g["geometry"] = g.geometry.make_valid()
    # The service's field names are lowercase. Contacts' home addresses (primary/alternate_address)
    # are left out on purpose: many RCO contacts are volunteers listing their own house.
    g.columns = [c.lower() if c != "geometry" else c for c in g.columns]
    cols = {"organization_name": "name", "org_type": "org_type", "organization_address": "address",
            "meeting_location_address": "meeting_location", "websites": "website",
            "primary_name": "contact_name", "primary_phone": "phone", "primary_email": "email",
            "alternate_name": "alt_contact_name", "alternate_phone": "alt_phone", "alternate_email": "alt_email",
            "preffered_contact_method": "preferred_contact", "effective_date": "registered_since",
            "expirationyear": "registration_expires"}
    g = g[[c for c in cols if c in g.columns] + ["geometry"]].rename(columns=cols)
    for c in ["address", "meeting_location"]:
        if c in g:
            g[c] = g[c].fillna("").str.replace(r"\s+", " ", regex=True).str.strip()
    if "registered_since" in g:   # epoch milliseconds -> year
        g["registered_since"] = pd.to_datetime(pd.to_numeric(g["registered_since"], errors="coerce"),
                                               unit="ms", errors="coerce").dt.year.astype("Int64").astype(str).replace("<NA>", "")
    for c in ["phone", "alt_phone"]:
        if c in g:
            d = g[c].fillna("").str.replace(r"\D", "", regex=True)
            g[c] = d.where(d.str.len() != 10, d.str[:3] + "-" + d.str[3:6] + "-" + d.str[6:])
    # ZIPs each RCO covers (more than 1% of its area, so a boundary that only grazes a ZIP doesn't count)
    gp, zp = g.to_crs(2272), zips.to_crs(2272)
    g["id"] = "RCO: " + g["name"].fillna("").str.strip()
    g["id"] = g["id"] + g.groupby("id").cumcount().map(lambda n: f" ({n + 1})" if n else "")
    inter = gpd.overlay(gpd.GeoDataFrame({"id": g["id"].values}, geometry=gp.geometry.values, crs=2272), zp, how="intersection",
                        keep_geom_type=True)
    inter["share"] = inter.area / inter["id"].map(dict(zip(g["id"], gp.area)))
    inter = inter[inter["share"] > 0.01]
    zl = inter.sort_values("code").groupby("id")["code"].apply(list)
    g["zips"] = g["id"].map(lambda i: "; ".join(zl.get(i, [])))
    g["priority_zips"] = g["id"].map(lambda i: "; ".join(z for z in zl.get(i, []) if z in PRIORITY_ZIPS))
    touch = g[g.intersects(zips[zips["code"].isin(PRIORITY_ZIPS)].union_all())].copy()
    touch["geometry"] = touch.geometry.simplify(0.00002)
    print(f"RCOs: {len(g):,} citywide, {len(touch):,} touch a priority ZIP")
    return g, touch


# ---------------------------------------------------------------- the editable review workbook
# Two files, two jobs:
#   cbos_to_check.xlsx  VERIFY: every CBO and RCO with status / verified_by / verified_date / notes
#                                (kept on every run), plus a read-only "to check" list
#   cbos_edits.xlsx     CORRECT: every organization; your corrections are kept on every run
# data/processed/community_orgs/cbos_edits.xlsx lists every organization. Edit it directly in Excel:
#   decision  remove = leave it off the map; keep = put it on the map even if a filter left it out
#   checked   the date you confirmed it still operates (clears the flag)
#   notes     anything
#   name, type, type_detail, address, zip, phone, email, website, contact_name, contact_title, lat, lon
#             type it in and the map uses your value. type = one or more standard types separated
#             by ; (e.g. "Food; Faith-based"); the map pin is split into one color per type
# Each run reads the workbook first and carries your edits forward by the row's id, so untouched cells
# still pick up new City / OpenStreetMap / IRS data. A hidden sheet (_generated) holds what the script itself
# wrote last time; a cell that differs from it is your edit. Edited cells turn blue as you type
# (conditional formatting against _generated), and decision / checked / notes are blue when filled in.
REVIEW_XLSX = OUT_DIR / "cbos_edits.xlsx"            # where you correct (and the full reference list)
SUGGEST_XLSX = OUT_DIR / "cbos_to_check.xlsx"        # where you verify
EDITABLE = ["name", "type", "type_detail", "address", "zip", "phone", "email", "website",
            "contact_name", "contact_title", "lat", "lon"]
HAND = ["decision", "checked", "notes"]                 # only ever filled in by a person
REVIEW_COLS = ["needs_check", "decision", "checked", "notes", "name", "type", "type_detail",
               "address", "zip", "phone", "email", "website", "website_status", "contact_name", "contact_title", "result",
               "address_source", "source", "sources", "source_note", "ein", "irs_status", "irs_address", "irs_address_type",
               "activities", "osm_updated", "located_by", "lat", "lon", "id"]


def cell(v, field=""):
    """A value as text, for comparing what is in the workbook with what the script generated."""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return ""
    if field in ("lat", "lon"):
        try:
            return f"{float(v):.6f}"
        except ValueError:
            return str(v).strip()
    if hasattr(v, "strftime"):
        return v.strftime("%Y-%m-%d")
    s = str(v).strip()
    return s[:-2] if field == "zip" and s.endswith(".0") else s


def read_edits():
    """id -> {field: value} for every cell a person changed in the workbook, plus decision / checked / notes."""
    if not REVIEW_XLSX.exists():
        return {}
    book = pd.read_excel(REVIEW_XLSX, sheet_name=None, dtype=object)
    seen, gen = book.get("review"), book.get("_generated")
    if seen is None or "id" not in seen:
        return {}
    gen = {cell(r["id"]): r for _, r in gen.iterrows()} if gen is not None and "id" in gen else {}
    edits = {}
    for _, r in seen.iterrows():
        rid = cell(r["id"])
        if not rid:
            continue
        g, e = gen.get(rid), {}
        for f in HAND:
            if f in r and cell(r[f]):
                e[f] = cell(r[f])
        for f in EDITABLE:
            if f in r and g is not None and f in g and cell(r[f], f) != cell(g[f], f):
                e[f] = cell(r[f], f)
        if e:
            edits[rid] = e
    return edits


def apply_edits(review, edits):
    """Put a person's edits on top of the freshly generated rows. Returns the rows and the set of edited cells."""
    edited, gone = set(), []
    index = {rid: i for i, rid in review["id"].items()}
    for rid, e in edits.items():
        i = index.get(rid)
        if i is None:
            gone.append(rid)
            continue
        for f, v in e.items():
            if f == "type":
                good, bad = parse_types(v)
                if bad:
                    print(f"  {review.at[i, 'name']}: {bad} not standard types {STANDARD_TYPES} - ignored")
                if not good:
                    continue
                review.at[i, "categories"] = ";".join(good)
                v = "; ".join(good)
            if f in ("lat", "lon"):
                try:
                    v = float(v)
                except ValueError:
                    print(f"  {review.at[i, 'name']}: {f} {v!r} is not a number - ignored")
                    continue
            review.at[i, f] = v
            if f in EDITABLE:
                edited.add((i, f))
        if (i, "type") not in edited and ((i, "name") in edited or (i, "type_detail") in edited):
            review.at[i, "categories"] = categories(review.at[i, "name"], review.at[i, "type_detail"])
            review.at[i, "type"] = review.at[i, "categories"].replace(";", "; ")
        if (i, "address") in edited or (i, "lat") in edited:
            review.at[i, "site_from_person"] = True
        if (i, "address") in edited and "address_source" in review:
            review.at[i, "address_source"] = ""             # a person's address, not the filled-in one
        d = str(review.at[i, "decision"]).strip().lower()
        if d == "remove":
            review.at[i, "result"] = "left out: removed in the review"
        elif d == "keep" and review.at[i, "result"] not in ON_MAP:
            review.at[i, "result"] = "kept (review)"
        elif d and d not in ("keep", "remove"):
            print(f"  {review.at[i, 'name']}: decision {d!r} should be keep or remove - ignored")
    for rid in gone:
        print(f"  edited row no longer found (removed from OpenStreetMap, the IRS or the FIRM list): {rid} {edits[rid]}")
    return review, edited


def needs_check(r):
    """Why a person should look at an organization on the map or the contact list ('' = nothing to check)."""
    st = str(r.get("status", "")).strip().lower()
    if st in ("verified", "closed", "doesn't exist", "not a cbo") or r["checked"] or r["decision"]:
        return ""
    if st in ("needs update", "moved"):
        return f"status: {st} - correct it in {REVIEW_XLSX.name}"
    if r["result"] not in ON_MAP and r["source"] != "FIRM list":
        return ""                                         # candidates and left-out rows: see map_status
    why = []
    if r["source"] == "FIRM list" and pd.isna(r["lon"]):
        why.append("address could not be placed on the map - fix address or lat/lon")
    if r["source"] == "FIRM list" and not r["in_irs"] and not r["in_osm"]:
        why.append("contact list only (not in IRS or OpenStreetMap) - verify it still operates")
    if str(r["irs_status"]).startswith("Revoked"):
        why.append("the IRS revoked its tax exemption")
    elif str(r["irs_status"]).startswith("No IRS return"):
        why.append(f"{str(r['irs_status']).lower()}")
    if str(r["address_check"]).startswith("different"):
        why.append("IRS and map addresses differ")
    ws = str(r.get("website_status", ""))
    if r["website"] and ws and not ws.startswith("ok") and ws != "not checked":
        why.append(f"website {ws} - link hidden; find the current site and type it into {REVIEW_XLSX.name}")
    far = re.search(r"(\d+) m away", str(r.get("address_source", "")))
    if far and int(far[1]) > 30:
        why.append(f"address filled from the nearest City parcel {far[1]} m away - confirm it")
    if r["source"] == "OpenStreetMap" and r["result"] == "found (new)":
        upd = str(r["osm_updated"] or "")
        if not re.match(r"\d{4}-\d{2}-\d{2}", upd):
            why.append("no update date in OpenStreetMap")
        else:
            age = (pd.Timestamp.today() - pd.Timestamp(upd)).days / 365.25
            if age >= STALE_YEARS:
                why.append(f"last updated in OpenStreetMap {upd[:7]} ({age:.1f} years ago)")
    return "check: " + "; ".join(why) if why else ""


def write_review(review, generated, edited):
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    review = review.reindex(columns=REVIEW_COLS).reset_index(drop=True)
    with pd.ExcelWriter(REVIEW_XLSX, engine="openpyxl") as xw:
        review.to_excel(xw, index=False, sheet_name="review")
        generated.reindex(columns=["id"] + EDITABLE).to_excel(xw, index=False, sheet_name="_generated")
        ws = xw.sheets["review"]
        xw.sheets["_generated"].sheet_state = "hidden"
        orange = PatternFill("solid", fgColor="FFC58F")
        blue = PatternFill("solid", start_color="BDD7EE", end_color="BDD7EE")   # conditional formats use bgColor
        for n, flag in enumerate(review["needs_check"], start=2):
            if flag:
                ws.cell(row=n, column=1).fill = orange
        for c in ws[1]:
            c.font = Font(bold=True)
        last = len(review) + 1
        # blue = a manual change, live while you type: a cell that differs from what the script wrote
        # (looked up by id in the hidden _generated sheet, so sorting the sheet is fine)
        letter = lambda col: get_column_letter(REVIEW_COLS.index(col) + 1)
        idc = letter("id")
        for k, f in enumerate(EDITABLE):
            L, G = letter(f), get_column_letter(k + 2)
            rule = FormulaRule(formula=[f'IFERROR(${idc}2<>"",FALSE)*IFERROR({L}2&""<>INDEX(_generated!${G}:${G},'
                                        f'MATCH(${idc}2,_generated!$A:$A,0))&"",FALSE)'], fill=blue)
            ws.conditional_formatting.add(f"{L}2:{L}{last}", rule)
        for f in HAND:
            L = letter(f)
            ws.conditional_formatting.add(f"{L}2:{L}{last}", FormulaRule(formula=[f'LEN({L}2)>0'], fill=blue))
        dv = DataValidation(type="list", formula1='"keep,remove"', allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(f"{letter('decision')}2:{letter('decision')}{last}")
        # type: pick one from the list, or type several separated by ; (so no error on other values)
        dv = DataValidation(type="list", formula1='"' + ",".join(STANDARD_TYPES) + '"', allow_blank=True,
                            showErrorMessage=False, showInputMessage=True, promptTitle="type",
                            prompt="Pick one, or type several separated by ;  e.g. Food; Faith-based")
        ws.add_data_validation(dv)
        dv.add(f"{letter('type')}2:{letter('type')}{last}")
        ws.freeze_panes = "F2"
        ws.auto_filter.ref = ws.dimensions
        for j, col in enumerate(REVIEW_COLS, start=1):
            width = max([len(col)] + [len(cell(v)) for v in review[col].head(3000)])
            ws.column_dimensions[get_column_letter(j)].width = min(max(width, 8), 45) + 2


# ---------------------------------------------------------------- the verification workbook
# data/processed/community_orgs/cbos_to_check.xlsx: a person's check of each organization.
#   status         Verified / Needs update / Moved / Closed / Doesn't exist / Not a CBO
#                  Verified       puts a candidate on the map (if it has a site address that isn't a home)
#                  Closed, Doesn't exist, Not a CBO   take it off the map
#                  Needs update, Moved               flag it until the fix is made in cbos_edits.xlsx
#   verified_by, verified_date, notes   anything
# Type on any sheet: "all" or "priority ZIPs" (the same organization is on both; the next run copies
# the value to the other sheet). A hidden sheet (_last) holds what the script wrote last time, so a cell
# that differs from it is a new entry. If both sheets changed, the priority-ZIP sheet wins.
VERIFY = ["status", "verified_by", "verified_date", "notes"]
STATUSES = ["Verified", "Needs update", "Moved", "Closed", "Doesn't exist", "Not a CBO"]
CBO_SHEET = ["status", "verified_by", "verified_date", "notes", "name", "zip", "priority_zip", "on_map", "map_status",
             "type", "activities", "address", "address_source", "irs_address", "irs_address_type", "address_check", "google_maps", "phone",
             "email", "website", "website_status", "contact_name", "contact_title", "source_note", "on_contact_list", "in_osm", "osm_link",
             "in_irs", "ein", "irs_name", "irs_type", "irs_activity", "irs_last_filed", "irs_status", "propublica",
             "needs_check", "lat", "lon", "id"]
RCO_SHEET = ["status", "verified_by", "verified_date", "notes", "name", "zip", "zips", "priority_zips", "org_type", "address",
             "meeting_location", "website", "contact_name", "phone", "email", "alt_contact_name", "alt_phone", "alt_email",
             "preferred_contact", "registered_since", "registration_expires", "id"]
SHEETS = [("CBOs - all", "cbo"), ("RCOs - all", "rco"), ("CBOs - priority ZIPs", "cbo"), ("RCOs - priority ZIPs", "rco")]
LINKS = ["google_maps", "osm_link", "propublica", "website"]


def read_verification():
    """(kind, id) -> {status, verified_by, verified_date, notes}, from every sheet of cbos_to_check.xlsx."""
    if not SUGGEST_XLSX.exists():
        return {}
    book = pd.read_excel(SUGGEST_XLSX, sheet_name=None, dtype=object)
    last = book.get("_last")
    state = {}
    if last is not None and "id" in last:
        for _, r in last.iterrows():
            state[(cell(r["kind"]), cell(r["id"]))] = {c: cell(r.get(c), c) for c in VERIFY}
    base = {k: dict(v) for k, v in state.items()}
    changed_by = {}
    for sheet, kind in SHEETS:
        s = book.get(sheet)
        if s is None or "id" not in s:
            continue
        for _, r in s.iterrows():
            key = (kind, cell(r["id"]))
            if not key[1]:
                continue
            for c in VERIFY:
                if c not in r:
                    continue
                v = cell(r[c], c)
                if v != base.get(key, {}).get(c, ""):      # sheets are read "all" first, so priority-ZIP sheets win
                    prev = changed_by.get((key, c))
                    if prev and prev[1] != v:
                        print(f"  {key[1]}: {c} differs between '{prev[0]}' and '{sheet}' - keeping '{sheet}'")
                    state.setdefault(key, {})[c] = v
                    changed_by[(key, c)] = (sheet, v)
    return state


def link(v):
    return v if isinstance(v, str) and re.match(r"^https?://", v) else ""


def write_verification(cbo_rows, rco_all, state):
    from openpyxl.formatting.rule import FormulaRule
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    from openpyxl.worksheet.datavalidation import DataValidation
    blue = PatternFill("solid", start_color="BDD7EE", end_color="BDD7EE")
    orange = PatternFill("solid", fgColor="FFC58F")
    cbo = cbo_rows.copy()
    for c in VERIFY:
        cbo[c] = [state.get(("cbo", i), {}).get(c, "") for i in cbo["id"]]
    cbo = cbo.sort_values(["zip", "name"]).reindex(columns=CBO_SHEET)
    rco = rco_all.drop(columns="geometry").copy()
    for c in VERIFY:
        rco[c] = [state.get(("rco", i), {}).get(c, "") for i in rco["id"]]
    rco["zip"] = ""
    rco_pri = rco[rco["priority_zips"] != ""].copy()
    rco_pri["zip"] = rco_pri["priority_zips"].str.split("; ")
    rco_pri = rco_pri.explode("zip").sort_values(["zip", "name"])
    sheets = {"CBOs - all": cbo, "CBOs - priority ZIPs": cbo[cbo["zip"].isin(PRIORITY_ZIPS)],
              "RCOs - all": rco.sort_values("name").reindex(columns=[c for c in RCO_SHEET if c != "zip"]),
              "RCOs - priority ZIPs": rco_pri.reindex(columns=RCO_SHEET)}
    check = cbo[cbo["needs_check"] != ""].reindex(columns=["needs_check", "name", "zip", "type", "address", "irs_address",
                                                            "phone", "website", "google_maps", "osm_link", "propublica", "id"])
    last = pd.DataFrame([{"kind": k, "id": i, **v} for (k, i), v in state.items() if any(v.values())],
                        columns=["kind", "id"] + VERIFY)
    howto = [
        ["How to use this workbook"],
        [""],
        ["CBOs - all / CBOs - priority ZIPs: every community organization, citywide or in Temple's 8 priority ZIPs."],
        ["RCOs - all / RCOs - priority ZIPs: Registered Community Organizations (one row per RCO per priority ZIP)."],
        ["Fill in status, verified_by, verified_date and notes on any of these sheets. They are kept every time"],
        ["scripts/09_community_orgs.py runs, and copied to the other sheet the same organization is on."],
        [""],
        ["status: " + " / ".join(STATUSES)],
        ["   Verified: a person confirmed it operates at that address. A candidate then goes on the map."],
        ["   Closed, Doesn't exist, Not a CBO: taken off the map on the next run."],
        ["   Needs update, Moved: flagged until the correction is typed into cbos_edits.xlsx (address, phone ...)."],
        [""],
        ["map_status says whether it is on the map and why not. 'candidate' rows are not on the map until verified:"],
        ["   places of worship with no community programs found on their website, IRS-only organizations whose IRS"],
        ["   address is a home, PO box or an accountant's office (the IRS only keeps a mailing address), and"],
        ["   religious organizations found only in IRS records."],
        ["Compare irs_address with address, and use google_maps to see what Google shows at that place."],
        ["source_note says which sources have it: the FIRM contact list, OpenStreetMap and/or the IRS."],
        [""],
        ["to check: read-only list of rows worth a look (contact-list-only, IRS revoked or not filing, addresses"],
        ["   that differ, OpenStreetMap entries not updated in 2+ years). Close this file before running the script."],
    ]
    with pd.ExcelWriter(SUGGEST_XLSX, engine="openpyxl") as xw:
        pd.DataFrame(howto).to_excel(xw, index=False, header=False, sheet_name="How to use")
        xw.sheets["How to use"]["A1"].font = Font(bold=True, size=13)
        xw.sheets["How to use"].column_dimensions["A"].width = 110
        for name, df in sheets.items():
            df.to_excel(xw, index=False, sheet_name=name)
            ws = xw.sheets[name]
            cols = list(df.columns)
            last_row = len(df) + 1
            for c in ws[1]:
                c.font = Font(bold=True)
            for col in LINKS:
                if col not in cols:
                    continue
                j = cols.index(col) + 1
                for n, v in enumerate(df[col], start=2):
                    if link(v):
                        c = ws.cell(row=n, column=j)
                        c.hyperlink, c.style = v, "Hyperlink"
            if "needs_check" in cols:
                j = cols.index("needs_check") + 1
                for n, v in enumerate(df["needs_check"], start=2):
                    if v:
                        ws.cell(row=n, column=j).fill = orange
            dv = DataValidation(type="list", formula1='"' + ",".join(STATUSES) + '"', allow_blank=True)
            ws.add_data_validation(dv)
            dv.add(f"A2:A{max(last_row, 2)}")
            for k in range(len(VERIFY)):
                L = get_column_letter(k + 1)
                ws.conditional_formatting.add(f"{L}2:{L}{max(last_row, 2)}", FormulaRule(formula=[f'LEN({L}2)>0'], fill=blue))
            ws.freeze_panes = "F2"
            ws.auto_filter.ref = ws.dimensions
            for j, col in enumerate(cols, start=1):
                width = max([len(col)] + [len(cell(v)) for v in df[col].head(2000)])
                ws.column_dimensions[get_column_letter(j)].width = min(max(width, 8), 40 if col not in LINKS else 24) + 2
        check.to_excel(xw, index=False, sheet_name="to check", startrow=2)
        ws = xw.sheets["to check"]
        ws["A1"] = ("SUGGESTIONS ONLY - rewritten on every run. Record what you find in the status columns of the CBO sheets; "
                    f"type corrections into {REVIEW_XLSX.name}.")
        ws["A1"].font = Font(bold=True, color="9A3412")
        ws["A1"].alignment = Alignment(wrap_text=False)
        ws["A2"] = f"{len(check)} to check. Made {pd.Timestamp.today():%Y-%m-%d}."
        for c in ws[3]:
            c.font = Font(bold=True)
        cols = list(check.columns)
        for n in range(4, len(check) + 4):
            ws.cell(row=n, column=1).fill = orange
            for col in ("google_maps", "osm_link", "propublica", "website"):
                c = ws.cell(row=n, column=cols.index(col) + 1)
                if link(c.value):
                    c.hyperlink, c.style = c.value, "Hyperlink"
        ws.freeze_panes = "C4"
        for j, col in enumerate(cols, start=1):
            width = max([len(col)] + [len(cell(v)) for v in check[col].head(2000)])
            ws.column_dimensions[get_column_letter(j)].width = min(max(width, 8), 40) + 2
        ws.protection.sheet = True                  # read-only: no password, it only prevents accidental edits
        ws.protection.autoFilter = False
        last.to_excel(xw, index=False, sheet_name="_last")
        xw.sheets["_last"].sheet_state = "hidden"


def writable(path):
    """Stop before any download if Excel has the workbook open (the run would lose what you typed)."""
    if path.exists():
        try:
            with open(path, "r+b"):
                pass
        except PermissionError:
            raise SystemExit(f"{path.name} is open in Excel - close it and run script 09 again")


# ---------------------------------------------------------------- putting it together
def google_link(name, address, place_id=""):
    q = quote_plus(f"{name}, {address}" if address else f"{name}, Philadelphia, PA")
    return f"https://www.google.com/maps/search/?api=1&query={q}" + (f"&query_place_id={place_id}" if place_id else "")


def osm_link(located_by):
    m = re.match(r"OpenStreetMap (node|way|relation) (\d+)", str(located_by))
    return f"https://www.openstreetmap.org/{m[1]}/{m[2]}" if m else ""


FILL_MAX_FT = 197      # 60 m: the nearest City parcel point must be this close to fill in a missing address


def fill_addresses(review):
    """Places drawn in OpenStreetMap without an address get the address of the nearest City property
    (OPA parcel point, within 60 m). address_source says so; a person's correction in cbos_edits.xlsx wins."""
    review["address_source"] = ""
    need = review[(review["address"].str.strip() == "") & review["lon"].notna()]
    if need.empty or not OPA_CSV.exists():
        return review
    opa = pd.read_csv(OPA_CSV, usecols=["location", "zip_code", "shape"], dtype=str).fillna("")
    xy = opa["shape"].str.extract(r"POINT\(([-\d.]+) ([-\d.]+)\)").astype(float)
    ok = xy[0].notna() & (opa["location"].str.strip() != "")
    parcels = gpd.GeoDataFrame(opa.loc[ok, ["location", "zip_code"]],
                               geometry=gpd.points_from_xy(xy.loc[ok, 0], xy.loc[ok, 1]), crs=2272)
    pts = gpd.GeoDataFrame(index=need.index, geometry=gpd.points_from_xy(need["lon"], need["lat"]), crs=4326).to_crs(2272)
    near = gpd.sjoin_nearest(pts, parcels, how="inner", max_distance=FILL_MAX_FT, distance_col="dist")
    near = near[~near.index.duplicated()]
    for i, r in near.iterrows():
        z = str(r["zip_code"])[:5] or review.at[i, "zip"]
        review.at[i, "address"] = f"{nice(r['location'])}, Philadelphia, PA {z}".strip()
        review.at[i, "address_source"] = f"City property records (nearest parcel, {r['dist'] * 0.3048:.0f} m away)"
    print(f"  addresses filled from City property records: {len(near)} of {len(need)} places without one")
    return review


def build(listed, found, irs, revoked, zips):
    """One row per organization: the FIRM list, OpenStreetMap finds and IRS-only nonprofits, with IRS columns."""
    review = pd.concat([listed, found], ignore_index=True)
    review["id"] = review["located_by"].where(review["source"] == "OpenStreetMap", "FIRM list: " + review["name"])
    for c in ["worship", "dup_of", "osm_updated", "google_place_id"]:
        if c not in review:
            review[c] = ""
    review["worship"] = review["worship"].fillna(False).astype(bool)
    review = review.fillna({c: "" for c in ["name", "type", "osm_updated", "source", "result", "dup_of", "google_place_id",
                                            "address", "zip", "phone", "email", "website", "contact_name", "contact_title"]})
    review = fill_addresses(review)
    review["on_contact_list"] = review["source"].eq("FIRM list").map({True: "yes", False: ""})
    review["in_osm"] = review["source"].eq("OpenStreetMap").map({True: "yes", False: ""})
    review["osm_link"] = review["located_by"].map(osm_link)
    for _, d in review[review["dup_of"] != ""].iterrows():           # the FIRM row an OSM duplicate stands for
        k = review.index[(review["source"] == "FIRM list") & (review["name"] == d["dup_of"])]
        review.loc[k, "in_osm"] = "yes"
        review.loc[k, "osm_link"] = d["osm_link"]
        review.loc[k, "osm_updated"] = d["osm_updated"]

    # IRS: match every organization that isn't an OSM duplicate
    irs["tokens"] = [name_tokens(n) for n in irs["NAME"]]
    review["tokens"] = [name_tokens(n) for n in review["name"]]
    sites = review[review["dup_of"] == ""]
    matches = match_irs(sites, irs)
    for c in ["in_irs", "ein", "irs_name", "irs_type", "irs_activity", "irs_ntee", "irs_last_filed", "irs_status",
              "irs_address", "irs_address_type", "address_check", "propublica", "match_score"]:
        review[c] = ""
    used = set()
    for i, (j, score) in matches.items():
        put_irs(review, i, irs.loc[j], score)
        used.add(j)
    # not in the master file: maybe revoked
    if len(revoked):
        revoked = revoked.copy()
        revoked["tokens"] = [name_tokens(n) for n in revoked["NAME"]]
        for i, s in review[(review["dup_of"] == "") & (review["in_irs"] == "")].iterrows():
            if not s["tokens"]:
                continue
            for _, v in revoked[revoked["zip5"] == s["zip"]].iterrows():
                if name_score(s["tokens"], v["tokens"]) >= 0.9 and not v["reinstated"]:
                    review.at[i, "ein"] = v["EIN"]
                    review.at[i, "irs_name"] = v["NAME"]
                    review.at[i, "irs_status"] = f"Revoked {v['revoked']} (did not file for 3 years)"
                    review.at[i, "propublica"] = f"https://projects.propublica.org/nonprofits/organizations/{int(v['EIN'])}"
                    break
    # IRS-only community nonprofits
    extra = irs[irs["relevant"] & ~irs.index.isin(used)]
    rows = []
    for j, r in extra.iterrows():
        street = nice(r["STREET"])
        rows.append({"name": nice(r["NAME"]), "type": r["ntee_desc"], "address": f"{street}, Philadelphia, PA {r['zip5']}",
                     "zip": r["zip5"], "phone": "", "email": "", "website": "", "contact_name": "", "contact_title": "",
                     "source": "IRS", "lon": r["lon"] if r["mappable"] else None, "lat": r["lat"] if r["mappable"] else None,
                     "located_by": "IRS address (City address points)" if r["mappable"] else f"IRS address: {r['addr_type']}",
                     "result": "", "id": f"IRS EIN {r['EIN']}", "worship": False, "dup_of": "", "osm_updated": "",
                     "google_place_id": "", "on_contact_list": "", "in_osm": "", "osm_link": "", "tokens": r["tokens"],
                     "ntee": r["NTEE_CD"], "mappable": r["mappable"]})
    extra_df = pd.DataFrame(rows)
    if len(extra_df):
        start = len(review)
        review = pd.concat([review, extra_df], ignore_index=True)
        for k, (j, _) in enumerate(extra.iterrows()):
            put_irs(review, start + k, irs.loc[j], "")
        review.loc[review.index >= start, "address_check"] = "IRS address only"
    for c in ["ntee", "mappable"]:
        if c not in review:
            review[c] = ""
    return review


def put_irs(review, i, r, score):
    review.at[i, "in_irs"] = "yes"
    review.at[i, "ein"] = r["EIN"]
    review.at[i, "irs_name"] = r["NAME"]
    review.at[i, "irs_type"] = SUBSECTION.get(r["SUBSECTION"], f"501(c)({int(r['SUBSECTION'] or 0)})")
    review.at[i, "irs_activity"] = r["ntee_desc"]
    review.at[i, "irs_ntee"] = r["NTEE_CD"]
    review.at[i, "irs_last_filed"] = r["last_filed"]
    review.at[i, "irs_status"] = r["status"]
    review.at[i, "irs_address"] = f"{nice(r['STREET'])}, Philadelphia, PA {r['zip5']}"
    review.at[i, "irs_address_type"] = r["addr_type"]
    review.at[i, "propublica"] = f"https://projects.propublica.org/nonprofits/organizations/{int(r['EIN'])}"
    review.at[i, "match_score"] = str(score)           # text column (pandas 3 string dtype)
    site = set(address_keys(clean_street(review.at[i, "address"]))[:1])
    if PO_BOX.search(r["STREET"]):
        review.at[i, "address_check"] = "IRS address is a PO box"
    elif not site:
        review.at[i, "address_check"] = "no site address to compare"
    elif site & set(r["addr_keys"]):
        review.at[i, "address_check"] = "same address"
    else:
        review.at[i, "address_check"] = "different (the IRS has a mailing address)"


def results(review, web):
    """Activities from websites, categories, and on-map / candidate for each row (before a person's edits)."""
    acts = []
    for n, w in zip(review["name"], review["website"]):
        res = web.get(w) if w else None
        pub = website_verdict(w, n, res)[1] if w else ""
        acts.append("; ".join(res["activities"]) if res and pub else "")   # nothing from a dead or hijacked site
    review["activities"] = acts
    review["website_checked"] = [("ok" if web[w]["ok"] else "not reachable") if w and w in web else "" for w in review["website"]]
    review["type_detail"] = review["type"]           # what the FIRM list / OpenStreetMap / IRS called it
    cats = []
    for _, r in review.iterrows():
        c = categories(r["name"], r["type_detail"]).split(";")
        if r["source"] == "IRS" and r["ntee"]:
            nc = "Seniors" if re.match(r"^P8[01]", r["ntee"]) else NTEE_CATEGORY.get(r["ntee"][:1], "")
            c = [nc] + [x for x in c if x != nc] if nc else c
        if r["worship"] or r["source"] == "IRS" and str(r["ntee"]).startswith("X"):
            c = ["Faith-based"] + [x for x in c if x != "Faith-based"]
        for a in str(r["activities"]).split("; "):
            if a in ACTIVITY_CAT and ACTIVITY_CAT[a] not in c:
                c.append(ACTIVITY_CAT[a])
        c = [x for x in dict.fromkeys(c) if x]
        if len(c) > 1 and "Other" in c:
            c.remove("Other")
        cats.append(";".join(c[:4]) or "Other")
    review["categories"] = cats
    review["type"] = review["categories"].str.replace(";", "; ", regex=False)
    for i, r in review.iterrows():
        if r["source"] == "OpenStreetMap" and r["worship"] and r["result"] == "found (new)" and not r["activities"]:
            review.at[i, "result"] = ("candidate: place of worship, no community programs found on its website"
                                      if r["website"] else "candidate: place of worship without a website - check")
        if r["source"] == "IRS":
            if PRIVACY_NTEE.match(str(r["ntee"])):
                review.at[i, "result"] = "left out: residence, shelter or residential care (privacy)"
            elif str(r["ntee"]).startswith("X"):
                review.at[i, "result"] = "candidate: religious organization found only in IRS records - check"
            elif r["mappable"] == True:          # noqa: E712 (numpy bool or '' / NaN for other sources)
                review.at[i, "result"] = "found (IRS)"
            else:
                review.at[i, "result"] = f"candidate: IRS address is {r['irs_address_type'] or 'not placed'} - needs a site address"
    review["site_from_person"] = False
    return review


def apply_verification(review, state):
    review["status"] = [state.get(("cbo", i), {}).get("status", "") for i in review["id"]]
    review["verified_date"] = [state.get(("cbo", i), {}).get("verified_date", "") for i in review["id"]]
    for i, r in review.iterrows():
        st = r["status"].strip().lower()
        if st in ("closed", "doesn't exist", "not a cbo"):
            review.at[i, "result"] = f"left out: status {r['status']}"
        elif st == "verified" and r["result"] not in ON_MAP and not r["result"].startswith("left out: removed"):
            home = r["source"] == "IRS" and r["mappable"] != True and not r["site_from_person"]  # noqa: E712
            if pd.notna(r["lon"]) and not home:
                review.at[i, "result"] = "kept (review)"
            else:
                review.at[i, "result"] = f"verified, but needs a site address typed into {REVIEW_XLSX.name}"
        elif st and st.capitalize() not in [s.capitalize() for s in STATUSES]:
            print(f"  {r['name']}: status {r['status']!r} should be one of {STATUSES} - ignored")
    review["verified"] = [r["verified_date"] or "yes" if r["status"].strip().lower() == "verified" else "" for _, r in review.iterrows()]
    return review


def source_note(r):
    have = [n for n, f in (("contact list", r["on_contact_list"]), ("OpenStreetMap", r["in_osm"]), ("IRS", r["in_irs"])) if f]
    if r["source"] == "FIRM list" and not r["in_osm"] and not r["in_irs"]:
        return "Contact list only: not in IRS or OpenStreetMap - verify"
    if r["source"] == "OpenStreetMap" and not r["in_irs"]:
        return "OpenStreetMap only: no IRS record found" if not r["worship"] else \
            "OpenStreetMap only: no IRS record found (churches don't have to register)"
    if r["source"] == "IRS":
        return "IRS only: not in OpenStreetMap"
    missing = [n for n in ("OpenStreetMap", "IRS") if n not in have]
    return " + ".join(have) + (f": not in {', '.join(missing)}" if missing else "")


def main():
    for p in (REVIEW_XLSX, SUGGEST_XLSX):
        writable(p)
    zips = city_zips()
    codes = set(zips["code"])
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    lookup = opa_points()
    print("Placing the FIRM list ...")
    listed = load_list(zips, lookup)
    print("Searching OpenStreetMap (citywide) ...")
    found = screen(drop_duplicates_of_list(osm_finds(zips), listed[listed["result"] == "kept"]))
    print("Reading the IRS exempt organization files ...")
    irs = classify_irs_addresses(load_irs(codes), lookup)
    revoked = load_revoked()
    edits = read_edits()                           # read your edits before anything is rewritten
    state = read_verification()
    review = build(listed, found, irs, revoked, zips)
    sites = review[(review["website"] != "") & ~review["result"].str.startswith("left out") &
                   ~review["result"].str.startswith("already")]
    # websites typed into cbos_edits.xlsx are checked too
    web = website_activities(list(sites["website"]) + [e["website"] for e in edits.values() if e.get("website")])
    review = results(review, web)
    for c in HAND:
        review[c] = ""
    generated = review.copy()
    review, edited = apply_edits(review, edits)
    review = apply_verification(review, state)
    verdicts = [website_verdict(w, n, web.get(w)) if w else ("", "") for n, w in zip(review["name"], review["website"])]
    review["website_status"] = [v for v, _ in verdicts]
    review["website_published"] = [p for _, p in verdicts]     # '' = the link is not shown on the map or in the CSV
    review["sources"] = [", ".join(n for n, f in (("FIRM list", r["on_contact_list"]), ("OpenStreetMap", r["in_osm"]),
                                                  ("IRS", r["in_irs"])) if f) for _, r in review.iterrows()]
    review["source_note"] = review.apply(source_note, axis=1)
    review["needs_check"] = review.apply(needs_check, axis=1)
    review["google_maps"] = [google_link(n, a, p) for n, a, p in zip(review["name"], review["address"], review["google_place_id"])]
    review["priority_zip"] = review["zip"].isin(PRIORITY_ZIPS).map({True: "yes", False: ""})
    review["on_map"] = (review["result"].isin(ON_MAP) & review["lon"].notna()).map({True: "yes", False: ""})
    review["map_status"] = review["result"].where(review["on_map"] == "", "on the map")
    review.loc[(review["on_map"] == "") & review["result"].isin(ON_MAP), "map_status"] = "not placed: fix address or lat/lon"
    write_review(review, generated, edited)
    print(f"Review edits: {len(edits)} rows carried forward, {len(edited)} edited cells")

    pub = review[review["on_map"] == "yes"].assign(website=lambda d: d["website_published"])
    gdf = gpd.GeoDataFrame(pub.reindex(columns=PUBLISH_COLS).fillna(""), geometry=gpd.points_from_xy(pub["lon"], pub["lat"]), crs=4326)
    bad = review[(review["on_map"] == "yes") & (review["website"] != "") & (review["website_published"] == "")]
    print(f"websites: {int((pub['website'] != '').sum())} published; {len(bad)} links left off (dead or no longer the "
          f"organization's): {bad['website_status'].str.replace(r' \(.*', '', regex=True).value_counts().to_dict()}")
    gdf.to_file(WEB_DATA / "cbos.geojson", driver="GeoJSON", COORDINATE_PRECISION=6)
    rco_all, rco_touch = rcos(zips)
    rco_touch.drop(columns=["id", "zips", "priority_zips"]).to_file(WEB_DATA / "rcos.geojson", driver="GeoJSON",
                                                                   COORDINATE_PRECISION=6)
    write_verification(review[review["dup_of"] == ""], rco_all, state)

    print("\nFIRM list:", listed["result"].value_counts().to_dict())
    print("OpenStreetMap:", found["result"].value_counts().to_dict() if len(found) else "nothing found")
    print("IRS:", f"{len(irs):,} Philadelphia exempt organizations, {int(irs['relevant'].sum()):,} community-serving;",
          f"matched to the list / OpenStreetMap: {int((review['in_irs'] == 'yes').sum() - (review['source'] == 'IRS').sum()):,}")
    print("All rows:", review["result"].str.replace(r":.*", "", regex=True).value_counts().to_dict())
    print(f"docs/data/cbos.geojson: {len(gdf):,} organizations ({int(pub['zip'].isin(PRIORITY_ZIPS).sum()):,} in priority ZIPs)")
    print(f"verify: {SUGGEST_XLSX} | correct: {REVIEW_XLSX} | to check: {int((review['needs_check'] != '').sum())} rows")


if __name__ == "__main__":
    main()
