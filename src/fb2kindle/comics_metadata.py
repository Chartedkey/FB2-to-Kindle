"""Read the supported subset of embedded ComicInfo.xml as plain, declared data."""

from __future__ import annotations

import calendar
import os
import re
import zipfile
from dataclasses import dataclass, field
from threading import Event
from xml.parsers import expat

from . import comics_covers as covers

# The ISO 639-1 set plus its ISO 639-2 terminological and bibliographic aliases.
LANGUAGE_CODES = {}
for group in """
aa/aar ab/abk af/afr ak/aka am/amh ar/ara an/arg as/asm av/ava ae/ave
ay/aym az/aze ba/bak bm/bam be/bel bn/ben bh/bih bi/bis bo/bod/tib bs/bos
br/bre bg/bul ca/cat cs/ces/cze ch/cha ce/che cu/chu cv/chv kw/cor co/cos
cr/cre cy/cym/wel da/dan de/deu/ger dv/div dz/dzo el/ell/gre en/eng eo/epo et/est
eu/eus/baq ee/ewe fo/fao fa/fas/per fj/fij fi/fin fr/fra/fre fy/fry ff/ful gd/gla
ga/gle gl/glg gv/glv gn/grn gu/guj ht/hat ha/hau he/heb hz/her hi/hin
ho/hmo hr/hrv hu/hun hy/hye/arm ig/ibo io/ido ii/iii iu/iku ie/ile ia/ina
id/ind ik/ipk is/isl/ice it/ita jv/jav ja/jpn kl/kal kn/kan ks/kas ka/kat/geo
kr/kau kk/kaz km/khm ki/kik rw/kin ky/kir kv/kom kg/kon ko/kor kj/kua
ku/kur lo/lao la/lat lv/lav li/lim ln/lin lt/lit lb/ltz lu/lub lg/lug
mh/mah ml/mal mr/mar mk/mkd/mac mg/mlg mt/mlt mn/mon mi/mri/mao ms/msa/may my/mya/bur
na/nau nv/nav nr/nbl nd/nde ng/ndo ne/nep nl/nld/dut nn/nno nb/nob no/nor
ny/nya oc/oci oj/oji or/ori om/orm os/oss pa/pan pi/pli pl/pol pt/por
ps/pus qu/que rm/roh ro/ron/rum rn/run ru/rus sg/sag sa/san si/sin sk/slk/slo
sl/slv se/sme sm/smo sn/sna sd/snd so/som st/sot es/spa sq/sqi/alb sc/srd
sr/srp ss/ssw su/sun sw/swa sv/swe ty/tah ta/tam tt/tat te/tel tg/tgk
tl/tgl th/tha ti/tir to/ton tn/tsn ts/tso tk/tuk tr/tur tw/twi ug/uig
uk/ukr ur/urd uz/uzb ve/ven vi/vie vo/vol wa/wln wo/wol xh/xho yi/yid
yo/yor za/zha zh/zho/chi zu/zul
""".split():
    code, *aliases = group.split("/")
    LANGUAGE_CODES.update(dict.fromkeys((code, *aliases), code))

LANGUAGE_TAG = re.compile(r"([a-z]{2,3})(?:[-_]([a-z]{4}))?(?:[-_]([a-z]{2}|[0-9]{3}))?", re.ASCII | re.I)
UNKNOWN = {"", "?", "-", "-1", "unknown", "undefined", "none", "n/a", "not set"}
MANGA = {"no": "No", "yes": "Yes", "yesandrighttoleft": "YesAndRightToLeft"}
LABELS = {
    "Title": "Название", "Series": "Серия", "Number": "Номер выпуска", "Volume": "Том серии",
    "Count": "Заявлено выпусков", "Writer": "Сценарист", "Penciller": "Художник",
    "Inker": "Тушь", "Colorist": "Колорист", "Letterer": "Леттеринг", "CoverArtist": "Художник обложки",
    "Editor": "Редактор", "Translator": "Переводчик", "Publisher": "Издательство", "Imprint": "Импринт",
    "Year": "Год", "Month": "Месяц", "Day": "День", "LanguageISO": "Заявленный язык",
    "Genre": "Жанры", "Tags": "Теги", "PageCount": "Страниц по ComicInfo.xml",
    "Manga": "Манга", "Format": "Формат издания", "Summary": "Описание",
}
NUMERIC_LIMITS = {"Volume": (0, 999999), "Count": (1, 999999), "PageCount": (1, 999999),
                  "Year": (1, 9999), "Month": (1, 12), "Day": (1, 31)}
MAX_TEXT = 256
MAX_DESCRIPTION = 4096
MAX_LANGUAGE = 64


@dataclass(frozen=True)
class Parsed:
    state: str
    fields: dict = field(default_factory=dict)
    member: str | None = None


def _language(value):
    raw = value[:MAX_LANGUAGE]
    if value.casefold() in UNKNOWN | {"und", "zxx"}:
        return {"raw": raw, "status": "unknown"}
    match = LANGUAGE_TAG.fullmatch(value)
    if not match or match[1].lower() not in LANGUAGE_CODES:
        return {"raw": raw, "status": "unsupported"}
    language, script, region = match.groups()
    canonical = [LANGUAGE_CODES[language.lower()]]
    if script:
        canonical.append(script.title())
    if region:
        canonical.append(region.upper())
    return {"raw": raw, "status": "declared", "code": "-".join(canonical)}


def parse(data: bytes) -> dict:
    raw = {}
    path = []
    fragments = []
    length = 0

    def start(name, _):
        nonlocal length
        path.append(name)
        if path[0] != "ComicInfo":
            raise covers.CoverUnavailable("Unexpected ComicInfo root")
        if len(path) == 2:
            fragments.clear()
            length = 0

    def collect(text):
        nonlocal length
        if len(path) != 2 or path[1] not in LABELS or path[1] in raw:
            return
        limit = MAX_DESCRIPTION if path[1] == "Summary" else MAX_TEXT
        if length <= limit:
            fragments.append(text[:limit + 1 - length])
            length += len(text)

    def end(name):
        if len(path) == 2 and name in LABELS and name not in raw:
            raw[name] = "".join(fragments).strip()
        path.pop()

    if len(data) > covers.MAX_XML_BYTES:
        raise covers.CoverUnavailable("ComicInfo.xml size limit")
    covers._parse_comicinfo(data, start, end, collect)
    fields = {}
    for key, value in raw.items():
        if key == "LanguageISO":
            fields[key] = _language(value)
        elif value.casefold() not in UNKNOWN:
            if key in NUMERIC_LIMITS:
                lo, hi = NUMERIC_LIMITS[key]
                if re.fullmatch(r"[0-9]{1,6}", value) and lo <= int(value) <= hi:
                    fields[key] = int(value)
            elif key == "Manga":
                if value.casefold() in MANGA:
                    fields[key] = MANGA[value.casefold()]
                    if fields[key] == "YesAndRightToLeft":
                        fields["reading_direction"] = "rtl"
            else:
                fields[key] = value[:MAX_DESCRIPTION] if key == "Summary" else " ".join(value.split())[:MAX_TEXT]
    if "Month" in fields and fields.get("Day", 0) > calendar.monthrange(fields.get("Year", 2000), fields["Month"])[1]:
        del fields["Day"]
    return fields


def _extract(stream, size: int) -> Parsed:
    try:
        covers._check_directory(stream, size)
        with zipfile.ZipFile(stream, "r") as archive:
            members = ((name, item) for item in archive.infolist() if (name := covers._member_name(item)))
            name, member = covers._comicinfo_member(members)
            if member is None:
                return Parsed("missing")
            try:
                data = covers._read_member(archive, member, covers.MAX_XML_BYTES, [covers.MAX_JOB_BYTES])
                return Parsed("ok", parse(data), name)
            except (expat.ExpatError, ValueError, *covers.MEMBER_ERRORS) as error:
                if isinstance(error, OSError):
                    return Parsed("temporary")
                return Parsed("invalid", member=name)
    except OSError:
        return Parsed("temporary")
    except covers.ARCHIVE_ERRORS:
        return Parsed("invalid")


def read(request: covers.Request, cancelled: Event) -> Parsed:
    if cancelled.is_set():
        return Parsed("temporary")
    try:
        with covers._open_local_archive(request) as stream:
            info = os.fstat(stream.fileno())
            fingerprint = covers._fingerprint(info)
            result = _extract(stream, info.st_size)
            if cancelled.is_set() or fingerprint != covers._fingerprint(os.fstat(stream.fileno())):
                return Parsed("temporary")
        with covers._open_local_archive(request) as current:
            if fingerprint != covers._fingerprint(os.fstat(current.fileno())):
                return Parsed("temporary")
        return result if covers._same_source(request.source) else Parsed("temporary")
    except covers.ARCHIVE_ERRORS:
        return Parsed("temporary")
