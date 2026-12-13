"""Fetch NBA regular-season records from the Wikimedia Action API.

Two requests per download: the standings tables of the season page, and the
infoboxes of the 30 team season pages, which editors often update days earlier.

Only complete, internally consistent standings are published. No external packages.
On any error the previous data is left intact and the command exits nonzero.
"""
import argparse
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, quote
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
LICENSE = "https://creativecommons.org/licenses/by-sa/4.0/"
# Wikipedia keeps East and West in two templates edited separately, and an editor
# slip can leave the totals off by a game for a whole day (e.g. 2026-11-16:
# 193 wins vs 194 losses). Such a page is still far better than no update at all.
MAX_UNBALANCED = 3


class StandingsTables(HTMLParser):
    """Collect table rows without mixing text from nested tables."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tables = []
        self.stack = []

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.stack.append({"rows": [], "row": None, "cell": None})
        elif self.stack:
            frame = self.stack[-1]
            if tag == "tr":
                frame["row"] = []
            elif tag in ("td", "th") and frame["row"] is not None:
                frame["cell"] = []
            elif tag == "br" and frame["cell"] is not None:
                frame["cell"].append(" ")

    def handle_data(self, value):
        if self.stack and self.stack[-1]["cell"] is not None:
            self.stack[-1]["cell"].append(value)

    def handle_endtag(self, tag):
        if not self.stack:
            return
        frame = self.stack[-1]
        if tag in ("td", "th") and frame["cell"] is not None:
            frame["row"].append(re.sub(r"\s+", " ", "".join(frame["cell"])).strip())
            frame["cell"] = None
        elif tag == "tr" and frame["row"] is not None:
            frame["rows"].append(frame["row"])
            frame["row"] = None
        elif tag == "table":
            self.tables.append(self.stack.pop()["rows"])


def normalized(value):
    value = re.sub(r"[\u200b-\u200f\ufeff]", "", value)
    return re.sub(r"\s+", " ", value).strip()


def unbalance(records):
    """Total wins minus total losses: zero when every game is recorded on both sides."""
    return sum(r["wins"] for r in records.values()) - sum(r["losses"] for r in records.values())


def validate_records(records, config, max_unbalanced=0):
    expected = {team["id"] for team in config["teams"]}
    if set(records) != expected:
        missing = ", ".join(sorted(expected - set(records)))
        raise ValueError(f"Classifica incompleta: {len(records)}/30 squadre. Mancano: {missing}")
    for code, record in records.items():
        wins, losses = record.get("wins"), record.get("losses")
        if type(wins) is not int or type(losses) is not int or min(wins, losses) < 0 or wins + losses > config["games"]:
            raise ValueError(f"Record non valido per {code}: {record}")
    if abs(unbalance(records)) > max_unbalanced:
        wins = sum(record["wins"] for record in records.values())
        losses = sum(record["losses"] for record in records.values())
        raise ValueError(f"La classifica non quadra: {wins} vittorie, {losses} sconfitte. Riprova piu tardi.")


def parse_standings(html, config, max_unbalanced=MAX_UNBALANCED):
    parser = StandingsTables()
    parser.feed(html)
    records = {}
    aliases = {team["name"]: team["id"] for team in config["teams"]}
    aliases.update({"LA Clippers": "LAC", "L.A. Clippers": "LAC", "LA Lakers": "LAL"})
    for rows in parser.tables:
        win_col = loss_col = None
        for row in rows:
            cells = [normalized(cell) for cell in row]
            win_headers = [i for i, cell in enumerate(cells) if re.fullmatch(r"W(?:\s*\(Games won\))?|Wins", cell, re.I)]
            loss_headers = [i for i, cell in enumerate(cells) if re.fullmatch(r"L(?:\s*\(Games lost\))?|Losses", cell, re.I)]
            if len(win_headers) == len(loss_headers) == 1:
                win_col, loss_col = win_headers[0], loss_headers[0]
                continue
            if win_col is None or max(win_col, loss_col) >= len(cells):
                continue
            found = {code for name, code in aliases.items() if any(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", cell) for cell in cells)}
            if len(found) != 1:
                continue
            if not re.fullmatch(r"\d{1,2}", cells[win_col]) or not re.fullmatch(r"\d{1,2}", cells[loss_col]):
                raise ValueError("Colonne W/L inattese: " + " | ".join(cells))
            code = found.pop()
            record = {"wins": int(cells[win_col]), "losses": int(cells[loss_col])}
            if code in records and records[code] != record:
                raise ValueError(f"Record discordanti fra le tabelle per {code}")
            records[code] = record
    validate_records(records, config, max_unbalanced)
    return records


def source_url(config):
    title = f"{config['startYear']}\u2013{str(config['startYear'] + 1)[-2:]}_NBA_season"
    return "https://en.wikipedia.org/wiki/" + quote(title)


def api_request(config, parameters):
    """One polite request to the Wikimedia Action API, with limited retries."""
    url = "https://en.wikipedia.org/w/api.php?" + urlencode({**parameters, "format": "json", "formatversion": "2", "maxlag": "5"})
    repo = os.environ.get("GITHUB_REPOSITORY")
    contact = f"https://github.com/{repo}" if repo else source_url(config)
    agent = f"NBA-OU-Friends/1.0 ({contact}; daily personal standings dashboard) Python-urllib"
    for attempt in range(3):
        try:
            request = Request(url, headers={"User-Agent": agent, "Accept": "application/json"})
            with urlopen(request, timeout=45) as response:
                payload = json.load(response)
            if "error" in payload:
                if payload["error"].get("code") == "maxlag" and attempt < 2:
                    # Wikipedia's replicas are lagging: back off and ask again, as requested by the API.
                    time.sleep(10 * (attempt + 1))
                    continue
                raise ValueError("Wikimedia API: " + json.dumps(payload["error"], ensure_ascii=False))
            return payload
        except HTTPError as error:
            # Respect Retry-After; never switch endpoints to bypass a rate limit.
            if error.code == 429 or (error.code == 503 and error.headers.get("Retry-After")):
                retry = error.headers.get("Retry-After", "60")
                try:
                    seconds = max(1, int(retry))
                except ValueError:
                    try:
                        seconds = max(1, int((parsedate_to_datetime(retry) - datetime.now(timezone.utc)).total_seconds()))
                    except (TypeError, ValueError):
                        seconds = 60
                if seconds > 60 or attempt == 2:
                    raise RuntimeError(f"Wikipedia limita le richieste. Retry-After: {retry}. Dati precedenti conservati.") from error
                print(f"Limite API: attendo {seconds}s prima di riprovare.", flush=True)
                time.sleep(seconds)
            elif error.code in (500, 502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
            else:
                raise
        except (URLError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("Nessuna risposta valida da Wikipedia")


def season_years(config):
    return f"{config['startYear']}\u2013{str(config['startYear'] + 1)[-2:]}"


def parse_team_pages(payload, config):
    """Read W/L from the infobox of each team's season page; skip pages that do not have them."""
    query = payload.get("query", {})
    resolved = {item["from"]: item["to"] for key in ("normalized", "redirects") for item in query.get(key, [])}
    pages = {page["title"]: page for page in query.get("pages", [])}
    records = {}
    for team in config["teams"]:
        title = f"{season_years(config)} {team['name']} season"
        for _ in range(3):
            title = resolved.get(title, title)
        revisions = pages.get(title, {}).get("revisions")
        text = revisions[0].get("slots", {}).get("main", {}).get("content", "") if revisions else ""
        found = [re.search(r"\|\s*" + field + r"\s*=\s*(\d{1,2})\b", text) for field in ("wins", "losses")]
        if all(found):
            records[team["id"]] = {"wins": int(found[0][1]), "losses": int(found[1][1])}
    return records


def fetch_team_pages(config):
    titles = "|".join(f"{season_years(config)} {team['name']} season" for team in config["teams"])
    return parse_team_pages(api_request(config, {
        "action": "query", "prop": "revisions", "titles": titles, "redirects": "1",
        "rvprop": "content", "rvslots": "main", "rvsection": "0",
    }), config)


def combine(standings, team_pages, config):
    """Return (records, teams read from their own page).

    Records only grow during a season, so a team page is used when it adds games to
    the standings without removing any. If the mix does not add up (for example a
    vandalised page) the standings alone are used, provided they are valid.
    """
    ahead = [code for code, table in standings.items() if code in team_pages and team_pages[code] != table
             and team_pages[code]["wins"] >= table["wins"] and team_pages[code]["losses"] >= table["losses"]]
    records = {code: dict(team_pages[code] if code in ahead else table) for code, table in standings.items()}
    try:
        validate_records(records, config, MAX_UNBALANCED)
        return records, ahead
    except ValueError:
        validate_records(standings, config, MAX_UNBALANCED)
        return standings, []


def fetch_standings(config):
    title = f"{season_years(config)} NBA season"
    parsed = api_request(config, {"action": "parse", "page": title, "prop": "text|revid"})["parse"]
    if parsed.get("title", "").replace("_", " ") != title:
        raise ValueError("La fonte ha restituito una stagione diversa")
    # A half-edited table may be far off balance here: the totals are checked after combining.
    standings = parse_standings(parsed["text"], config, max_unbalanced=len(config["teams"]) * config["games"])
    try:
        team_pages = fetch_team_pages(config)
    except Exception as error:  # a useful second opinion, but the standings alone still work
        print(f"Pagine delle squadre non disponibili, uso solo la classifica: {error}", flush=True)
        team_pages = {}
    records, ahead = combine(standings, team_pages, config)
    return records, {
        "name": "Wikipedia · autori della pagina NBA " + config["season"],
        "url": source_url(config), "revision": parsed.get("revid"), "teamPages": ahead,
        "license": "CC BY-SA 4.0", "licenseUrl": LICENSE,
        "note": "Record estratti dalle classifiche di regular season e dalle pagine stagionali delle squadre; proiezioni elaborate da questo sito. La fonte e aggiornata dalla comunita.",
    }


def snapshot(config, records, source, now=None):
    validate_records(records, config, MAX_UNBALANCED)
    now = now or datetime.now(timezone.utc)
    return {
        "season": config["season"], "date": now.astimezone(ZoneInfo(config["timezone"])).date().isoformat(),
        "updatedAt": now.isoformat(timespec="seconds"), "source": source, "records": records,
    }


def merge_history(history, current):
    if history.get("season") != current["season"]:
        history = {"season": current["season"], "snapshots": []}
    dates = {item["date"]: item for item in history["snapshots"]}
    dates[current["date"]] = current
    return {"season": current["season"], "snapshots": [dates[day] for day in sorted(dates)]}


def atomic_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def checked_snapshot(config, text):
    """Validate a snapshot handed over by the download job of the workflow."""
    current = json.loads(text)
    if current.get("season") != config["season"]:
        raise ValueError("Lo snapshot ricevuto e di una stagione diversa")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(current.get("date"))):
        raise ValueError("Data dello snapshot non valida")
    datetime.fromisoformat(current["updatedAt"])
    if not str(current.get("source", {}).get("url", "")).startswith("https://en.wikipedia.org/"):
        raise ValueError("Fonte dello snapshot non valida")
    validate_records(current["records"], config, MAX_UNBALANCED)
    return current


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=ROOT / "data")
    parser.add_argument("--snapshot", help="JSON gia scaricato e validato dal workflow (vuoto: nessun dato nuovo)")
    args = parser.parse_args()
    config = json.loads((args.data_dir / "picks.json").read_text(encoding="utf-8"))
    if args.snapshot is not None:
        if not args.snapshot.strip():
            print("Nessun nuovo dato da salvare: pubblico lo storico esistente.")
            return
        current = checked_snapshot(config, args.snapshot)
    else:
        records, source = fetch_standings(config)
        current = snapshot(config, records, source)
    records = current["records"]
    history_path = args.data_dir / "history.json"
    history = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else {}
    history = merge_history(history, current)
    # History is the canonical data file; the page reads its last snapshot.
    atomic_json(history_path, history)
    print(f"Aggiornate 30 squadre, {sum(r['wins'] for r in records.values())} partite concluse. {current['updatedAt']}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, RuntimeError, OSError) as error:
        print(f"Aggiornamento fallito; dati precedenti conservati. {error}", file=sys.stderr)
        sys.exit(1)
