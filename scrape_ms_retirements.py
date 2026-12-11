#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Track additions, removals and retirement date changes on the Azure OpenAI schedule.
Save the full table as CSV and snapshot JSON. Publish one RSS title per change.

Usage:
  python scrape_ms_retirements.py
  python scrape_ms_retirements.py --outdir ./out     # change output dir
"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import xml.etree.ElementTree as ET
from typing import List, Dict, Tuple

import requests
from bs4 import BeautifulSoup

# As of 2026-04 Microsoft moved the per-model tables off the lifecycle policy
# page (model-retirements) onto a dedicated schedule page, organised by provider
# instead of by modality. We scrape the "Azure OpenAI" section only.
MS_URL_BASE = "https://learn.microsoft.com/en-us/azure/foundry/openai/concepts/model-retirement-schedule"
TYPE_LABEL = "Azure OpenAI"

# Old snapshot keys used modality-based Type values. Migrate them on load so
# the first run after the page restructure doesn't flood RSS with "new model"
# items for things subscribers already know about.
LEGACY_TYPES = {"Text", "Audio", "Image and video", "Embedding"}


def fetch_page() -> str:
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    r = requests.get(MS_URL_BASE, headers=headers, timeout=30)
    r.raise_for_status()
    # Microsoft Learn returns text/html without an explicit charset, so
    # requests falls back to ISO-8859-1 and mojibakes UTF-8 characters
    # (e.g. em-dash). Force UTF-8 to match the actual page encoding.
    r.encoding = "utf-8"
    return r.text

def normalize_text(s: str) -> str:
    if s is None:
        return ""
    # Remove surrounding backticks and trim whitespace and consecutive spaces
    s = s.strip().strip("`").strip()
    s = re.sub(r"\s+", " ", s)
    return s

def parse_table(table, type_label: str) -> List[Dict[str, str]]:
    # Convert HTML table to list of dicts. Headers could vary slightly; normalize by header text.
    rows = []
    if not table:
        return rows
    # Find header
    thead = table.find("thead")
    headers = []
    if thead:
        for th in thead.find_all(["th", "td"]):
            headers.append(normalize_text(th.get_text(" ", strip=True)))
    else:
        # Try first row as header
        tr0 = table.find("tr")
        if tr0:
            headers = [normalize_text(th.get_text(" ", strip=True)) for th in tr0.find_all(["th", "td"])]
    # Normalize expected headers
    # Expected (new): Model Name | Model Version | Lifecycle Status | Deprecation Date (No New Customers) | Retirement Date | Replacement Model
    # Expected (old): Model | Version | Lifecycle Status | Retirement date | Replacement model
    # We'll map by best-effort matching to handle both old and new column structures.
    def header_key(h):
        hl = h.lower()
        # Check for "Model Version" BEFORE "Model Name" to avoid false matches
        # (e.g., "model version 1" starts with "model " so it could match the Model check)
        if "model version" in hl or ("version" in hl and "model" not in hl):
            return "Version"
        # Handle "Model Name" or "Model"
        if "model name" in hl or hl == "model" or hl.startswith("model "):
            return "Model"
        # Handle Lifecycle Status
        if "lifecycle" in hl or "status" in hl:
            return "Lifecycle status"
        # Handle "Deprecation Date (No New Customers)" - NEW COLUMN
        if "deprecation" in hl:
            return "Deprecation date"
        # Handle regular "Retirement Date"
        if "retirement" in hl:
            return "Retirement date"
        # Handle Replacement model
        if "replacement" in hl:
            return "Replacement model"
        return h  # fallback

    keys = [header_key(h) for h in headers]

    # Iterate data rows
    tbody = table.find("tbody") or table
    for tr in tbody.find_all("tr"):
        cols = tr.find_all(["td", "th"])
        if not cols or len(cols) < 2:
            continue
        values = [normalize_text(c.get_text(" ", strip=True)) for c in cols]
        # If first row was header and there is no thead, skip it by checking equality with headers
        if not thead and values == headers:
            continue
        row = {keys[i] if i < len(keys) else f"Col{i+1}": values[i] for i in range(len(values))}
        # Clean backticks in each field
        for k in list(row.keys()):
            row[k] = normalize_text(row[k])
        # Normalize MS shorthand back to the historical wording so subscribers
        # don't see a spurious "Generally Available -> GA" diff for every model.
        ls = row.get("Lifecycle status", "")
        if ls == "GA":
            row["Lifecycle status"] = "Generally Available"
        # The schedule page uses an em-dash to mean "no replacement". The
        # legacy snapshot used "" for the same thing; collapse so they match.
        repl = row.get("Replacement model", "")
        if repl in {"—", "-", "–"}:
            row["Replacement model"] = ""
        # Attach our Type field
        row["Type"] = type_label
        rows.append(row)
    return rows


def parse_azure_openai_schedule(html: str) -> List[Dict[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    h3 = soup.find("h3", id="azure-openai")
    if not h3:
        raise RuntimeError(
            "Could not locate '#azure-openai' section on the schedule page. "
            "The page structure may have changed again."
        )
    table = h3.find_next(["table", "h1", "h2", "h3"])
    if table is None or table.name != "table":
        raise RuntimeError("Found 'Azure OpenAI' heading but no table follows it.")
    rows = parse_table(table, type_label=TYPE_LABEL)
    if not rows or any(
        not row.get("Model") or "Version" not in row or "Retirement date" not in row
        for row in rows
    ):
        raise RuntimeError("Azure OpenAI schedule is empty or missing model, version or retirement date data.")
    return rows


def key_for_row(row: Dict[str, str]) -> Tuple[str, str, str]:
    # Key by (Type, Model, Version)
    return (
        row.get("Type", ""),
        row.get("Model", ""),
        row.get("Version", ""),
    )

# Preserve all deployment-specific values in the CSV and snapshot.
MERGE_FIELDS = ["Lifecycle status", "Retirement date", "Replacement model"]

def merge_duplicate_rows(rows: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """Collapse rows that share (Type, Model, Version) into one row.

    As of ~2026-08 Microsoft's schedule page lists some model versions on more
    than one row (one per deployment type) with DIFFERENT retirement dates, e.g.
    gpt-realtime-mini 2025-12-15 appears as both 2027-06-15 and 2026-12-15.

    Our snapshot is keyed on (Type, Model, Version), so two rows with the same
    key but conflicting values make the comparison non-convergent: one row is
    seen as a change while the other rewrites the snapshot back to the old value
    on the same run (``new_snapshot[k] = row`` keeps whichever row is processed
    last). The result is the identical diff being re-emitted on every run
    forever. Merging distinct values per field (sorted, ' / '-joined) collapses
    each key to a single deterministic row, so the snapshot can stabilise while
    still preserving every deployment-type date.
    """
    order: List[Tuple[str, str, str]] = []
    grouped: Dict[Tuple[str, str, str], List[Dict[str, str]]] = {}
    for row in rows:
        k = key_for_row(row)
        if k not in grouped:
            grouped[k] = []
            order.append(k)
        grouped[k].append(row)

    merged: List[Dict[str, str]] = []
    collapsed = 0
    for k in order:
        group = grouped[k]
        if len(group) == 1:
            merged.append(group[0])
            continue
        collapsed += len(group) - 1
        base = dict(group[0])
        for field in MERGE_FIELDS:
            seen: List[str] = []
            for r in group:
                v = r.get(field, "")
                if v and v not in seen:
                    seen.append(v)
            base[field] = " / ".join(sorted(seen))
        merged.append(base)
    if collapsed:
        print(f"Merged {collapsed} duplicate row(s) sharing (Type, Model, Version).")
    return merged

def load_snapshot(path: str) -> Dict[Tuple[str, str, str], Dict[str, str]]:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    snapshot: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    for k, v in raw.items():
        parts = k.split("||")
        if len(parts) != 3:
            continue
        type_label, model, version = parts
        # Migrate legacy modality-based Type values to the new provider-based
        # scheme so the first run after the MS page restructure doesn't flag
        # every existing model as "new".
        if type_label in LEGACY_TYPES:
            type_label = TYPE_LABEL
            v = {**v, "Type": TYPE_LABEL}
        snapshot[(type_label, model, version)] = v
    return snapshot

def save_snapshot(snapshot: Dict[Tuple[str, str, str], Dict[str, str]], path: str) -> None:
    # Store keys as "Type||Model||Version" to be JSON-serializable
    serial = {"||".join(k): v for k, v in snapshot.items()}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(serial, f, indent=2, ensure_ascii=False)

def model_label(key):
    _, model, version = key
    return f"{model} ({version})" if version else model


def display_date(value):
    # The source appends numeric footnote references to ISO dates. Compare
    # every deployment date while ignoring changes to those references.
    dates = {
        re.sub(r"^(\d{4}-\d{2}-\d{2})(?: \d+)+$", r"\1", part)
        for part in value.split(" / ") if part not in {"", "-", "–", "—"}
    }
    return " / ".join(sorted(dates)) or "unspecified"


def date_change_title(key, before, after):
    before, after = display_date(before), display_date(after)
    if before != after:
        return f"Retirement date · {model_label(key)} · {before} → {after}"


def compare_snapshots(old: Dict[Tuple[str, str, str], Dict[str, str]], new_rows: List[Dict[str, str]]):
    changes = []
    new_snapshot = {key_for_row(row): row for row in new_rows}
    for key, row in new_snapshot.items():
        if key in old:
            title = date_change_title(key, old[key].get("Retirement date", ""), row.get("Retirement date", ""))
        else:
            title = f"Added · {model_label(key)}"
        if title:
            changes.append((key, title))
    for key in sorted(old.keys() - new_snapshot.keys()):
        changes.append((key, f"Removed · {model_label(key)}"))
    return changes, new_snapshot


def write_csv(rows: List[Dict[str, str]], out_csv: str) -> None:
    # Ensure consistent column order
    fields = ["Type", "Model", "Version", "Lifecycle status", "Deprecation date", "Retirement date", "Replacement model"]
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})

def read_existing_rss_items(rss_path):
    if not os.path.exists(rss_path):
        return []
    items = []
    for item in ET.parse(rss_path).findall("./channel/item"):
        # Older feeds used a description for field diffs. Convert that
        # history in place, keeping GUIDs and publication dates for readers.
        description = item.find("description")
        if description is not None:
            key = item.findtext("guid").split("|", 3)[:3]
            if item.findtext("title").startswith("New model listed"):
                title = f"Added · {model_label(key)}"
            else:
                diff = re.search(r"^Retirement date: '(.*?)' → '(.*?)'$", description.text or "", re.MULTILINE)
                title = date_change_title(key, *diff.groups()) if diff else None
            if not title:
                continue
            item.find("title").text = title
            item.remove(description)
        link = item.find("link")
        if link is not None:
            item.remove(link)
        items.append(item)
    return items


def write_rss(changes, out_rss: str) -> None:
    pubdate = dt.datetime.now(dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Azure OpenAI model changes"
    ET.SubElement(channel, "link").text = MS_URL_BASE
    ET.SubElement(channel, "description").text = "Model additions, removals and retirement date changes."
    ET.SubElement(channel, "language").text = "en-us"
    ET.SubElement(channel, "pubDate").text = pubdate

    history = read_existing_rss_items(out_rss)
    latest = {}
    for item in history:
        guid = item.findtext("guid")
        key = tuple(guid.split("|", 3)[:3])
        latest.setdefault(key, (guid, item.findtext("title")))
    for key, title in changes:
        previous_guid, previous_title = latest.get(key, ("", None))
        # Legacy feeds omitted removals, so their last "Added" can legitimately
        # precede another addition. Only suppress retries of our own items.
        if title == previous_title and previous_guid.rsplit("|", 1)[-1].startswith("sha256:"):
            continue
        # Include the previous event so a genuine re-addition or recurring
        # date transition gets a new identity, while retries are idempotent.
        signature = hashlib.sha256(f"{previous_guid}\n{title}".encode()).hexdigest()
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = title
        ET.SubElement(item, "guid", isPermaLink="false").text = "|".join((*key, f"sha256:{signature}"))
        ET.SubElement(item, "pubDate").text = pubdate
    channel.extend(history)
    ET.indent(rss, space="  ")
    ET.ElementTree(rss).write(out_rss, encoding="utf-8", xml_declaration=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", default="output", help="Output directory (default: ./output)")
    ap.add_argument("--datadir", default="data", help="Data directory for snapshots (default: ./data)")
    args = ap.parse_args()

    # Resolve directories relative to script location
    root = os.path.dirname(os.path.abspath(__file__))
    out_dir = os.path.join(root, args.outdir)
    data_dir = os.path.join(root, args.datadir)
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(data_dir, exist_ok=True)

    snapshot_path = os.path.join(data_dir, "snapshot.json")
    out_csv = os.path.join(out_dir, "current_models.csv")
    out_rss = os.path.join(out_dir, "rss.xml")

    html = fetch_page()
    rows = parse_azure_openai_schedule(html)

    rows.sort(key=lambda r: (r.get("Model", ""), r.get("Version", "")))

    # Collapse duplicate (Type, Model, Version) rows that Microsoft now emits
    # per deployment type; without this the snapshot never converges and the
    # same diff is re-published on every run.
    rows = merge_duplicate_rows(rows)

    # Write CSV
    write_csv(rows, out_csv)

    # Compare
    old_snapshot = load_snapshot(snapshot_path)
    changes, new_snapshot = compare_snapshots(old_snapshot, rows)

    if not old_snapshot:
        changes = []
    write_rss(changes, out_rss)
    save_snapshot(new_snapshot, snapshot_path)

    print(f"Wrote CSV: {out_csv}")
    print(f"Wrote RSS: {out_rss}")
    print(f"Snapshot: {snapshot_path}")
    if not old_snapshot:
        print("Baseline created: no change entries yet.")
    else:
        print(f"Detected {len(changes)} change(s).")

if __name__ == "__main__":
    main()
