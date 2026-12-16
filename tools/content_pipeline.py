#!/usr/bin/env python3
"""
Spring Line Stays — content pipeline v2 (Phase 2, workstream A).

Brief-first generation pipeline replacing the stopped daily blog generation
(seo_agent.py). It never writes a publishable post directly:

  brief    Create a draft skeleton + fact-check checklist in content/_drafts/
           from one intent in config/intent-map.yaml. Refuses intents that
           already have a live winner unless --refresh (rewrite that winner).
  check    Run every blocking quality gate + dedup against ALL
           content/**/*.md titles/slugs and the intent map.
  publish  Move a passing draft into content/<market>/, only with an explicit
           --approved-by <name>, recorded in the state file, and only while
           the monthly cadence cap (config/content-pipeline.yaml) allows it.
  status   Intent counts, drafts and their gate state, cadence this month.
  selftest Fixture-based test of the gates, dedup, approval and cadence cap.

Draft safety: briefs carry `draft: true`, `noindex: true` and a sentinel
future `date: 2999-01-01`, so even though build.py currently collects every
content/*/*.md, a draft is skipped as future-dated and cannot publish by
accident. publish rewrites the date. (Parent integration should still teach
build.py to exclude content/_drafts/ outright.)

Dependencies: stdlib + PyYAML (already in requirements.txt).
"""

import argparse
import difflib
import json
import os
import re
import shutil
import sys
import tempfile
from datetime import date, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml

# Keep in sync with build.py PROPERTY_SLUGS (property page routes).
PROPERTY_SLUGS = {
    "westmark": "westmark",
    "clover": "clover",
    "818_1": "818-1",
    "818_2": "818-2",
    "8181": "818-1",
    "8182": "818-2",
    "4403": "4403",
    "pcb": "shruti-2109",
    "aurora-vista": "aurora-vista",
}
# properties.yaml ids 818_1 / 818_2 / 4403 are unquoted, so YAML parses them
# as ints (8181 / 8182 / 4403). Normalize back to the canonical string ids
# used in config/intent-map.yaml.
ID_ALIASES = {"8181": "818_1", "8182": "818_2", "4403": "4403"}

STOPWORDS = {
    "the", "a", "an", "in", "on", "of", "to", "and", "for", "your", "you",
    "guide", "ultimate", "best", "top", "with", "near", "fl", "wa", "co",
}
SENTINEL_DATE = "2999-01-01"


def norm_id(value):
    s = str(value)
    return ID_ALIASES.get(s, s)


def property_page_url(prop_id):
    return "/properties/%s/" % PROPERTY_SLUGS.get(str(prop_id), str(prop_id).replace("_", "-"))


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------

class Repo:
    def __init__(self, root, today=None):
        self.root = Path(root).resolve()
        self.today = today or date.today()
        self.config = self._yaml("config/content-pipeline.yaml")
        paths = self.config.get("paths", {})
        self.intent_map = self._yaml(paths.get("intent_map", "config/intent-map.yaml"))
        self.properties_cfg = self._yaml(paths.get("properties", "config/properties.yaml"))
        self.content_dir = self.root / paths.get("content_dir", "content")
        self.drafts_dir = self.root / paths.get("drafts_dir", "content/_drafts")
        self.state_file = self.root / paths.get(
            "state_file", "tools/content_pipeline_state.json")

    def _yaml(self, rel):
        p = self.root / rel
        if not p.exists():
            raise SystemExit("missing required file: %s" % p)
        with open(p, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}

    # -- intent map ---------------------------------------------------------
    def markets(self):
        return self.intent_map.get("markets", [])

    def market(self, market_id):
        for m in self.markets():
            if m["id"] == market_id:
                return m
        return None

    def intents(self):
        """All pillar + cluster entries, each annotated with its market."""
        out = []
        for m in self.markets():
            pillar = dict(m.get("pillar") or {})
            if pillar:
                pillar["_market"] = m["id"]
                out.append(pillar)
            for c in m.get("clusters", []):
                entry = dict(c)
                entry["_market"] = m["id"]
                out.append(entry)
        return out

    def intent(self, intent_id):
        for e in self.intents():
            if e["id"] == intent_id:
                return e
        return None

    def redirect_urls(self):
        """URLs cleanup.yaml merge/removes: on disk, but not indexable."""
        if getattr(self, "_redirect_urls", None) is None:
            p = self.root / "config" / "cleanup.yaml"
            urls = set()
            if p.exists():
                data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
                urls = {e.get("url") for e in data.get("redirects", [])}
            self._redirect_urls = urls
        return self._redirect_urls

    # -- properties ---------------------------------------------------------
    def properties(self):
        out = {}
        for p in self.properties_cfg.get("properties", []):
            p = dict(p)
            p["id"] = norm_id(p["id"])
            out[p["id"]] = p
        return out

    # -- state --------------------------------------------------------------
    def load_state(self):
        if self.state_file.exists():
            with open(self.state_file, encoding="utf-8") as f:
                return json.load(f)
        return {"events": [], "publishes": []}

    def save_state(self, state):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(tmp, self.state_file)

    def record(self, kind, **fields):
        state = self.load_state()
        event = {"kind": kind, "at": self.today.isoformat()}
        event.update(fields)
        state.setdefault("events", []).append(event)
        if kind == "publish":
            state.setdefault("publishes", []).append(event)
        self.save_state(state)
        return event

    def publishes_in_month(self, year, month):
        out = []
        for p in self.load_state().get("publishes", []):
            try:
                d = date.fromisoformat(str(p.get("at", ""))[:10])
            except ValueError:
                continue
            if d.year == year and d.month == month:
                out.append(p)
        return out


# --------------------------------------------------------------------------
# Markdown / frontmatter
# --------------------------------------------------------------------------

def parse_post(path):
    raw = Path(path).read_text(encoding="utf-8", errors="ignore")
    meta, body = {}, raw
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        if len(parts) == 3:
            try:
                meta = yaml.safe_load(parts[1]) or {}
            except yaml.YAMLError:
                meta = {}
            body = parts[2]
    if not isinstance(meta, dict):
        meta = {}
    return meta, body, raw


def slug_of(path):
    return Path(path).stem


def extract_links(body):
    links = re.findall(r"\]\(([^)\s]+)[^)]*\)", body)
    links += re.findall(r'href="([^"]+)"', body)
    return links


# --------------------------------------------------------------------------
# Dedup similarity
# --------------------------------------------------------------------------

def norm_tokens(text):
    words = re.findall(r"[a-z0-9]+", str(text).lower().replace("-", " "))
    return [w for w in words if w not in STOPWORDS]


def similarity(a, b):
    """Mean of token Jaccard and ordered difflib ratio, 0..1.

    Calibrated on the real corpus: sibling intents that merely share a
    market name ("where to stay on whidbey island" vs "best restaurants on
    whidbey island") score ~0.59 (warning), while a true duplicate title
    scores ~0.81+ (blocking at the 0.72 threshold). Sorted-token difflib
    was rejected: it scored those siblings 0.75-0.82.
    """
    ta, tb = set(norm_tokens(a)), set(norm_tokens(b))
    if not ta or not tb:
        return 0.0
    jaccard = len(ta & tb) / len(ta | tb)
    ratio = difflib.SequenceMatcher(
        None, " ".join(norm_tokens(a)), " ".join(norm_tokens(b))).ratio()
    return 0.5 * jaccard + 0.5 * ratio


def corpus_posts(repo):
    """Every content/**/*.md post (title + slug), fact-check files excluded."""
    posts = []
    if not repo.content_dir.exists():
        return posts
    for p in sorted(repo.content_dir.rglob("*.md")):
        if p.name.endswith(".factcheck.md"):
            continue
        meta, _body, _raw = parse_post(p)
        url = "/%s/blog/%s.html" % (p.parent.name, p.stem)
        posts.append({
            "path": p,
            "slug": p.stem,
            "title": str(meta.get("title") or ""),
            "market": p.parent.name,
            "indexable": url not in repo.redirect_urls(),
        })
    return posts


def dedup_check(repo, title, slug, intent_id=None, exclude_paths=()):
    """Return (blocking, warnings): lists of (score, description)."""
    cfg = repo.config.get("dedup", {})
    block_at = float(cfg.get("block_threshold", 0.72))
    warn_at = float(cfg.get("warn_threshold", 0.55))
    exclude = {Path(p).resolve() for p in exclude_paths}
    blocking, warnings = [], []

    def consider(score, what):
        if score >= block_at:
            blocking.append((score, what))
        elif score >= warn_at:
            warnings.append((score, what))

    for post in corpus_posts(repo):
        if post["path"].resolve() in exclude:
            continue
        if post["slug"] == slug:
            blocking.append((1.0, "slug already exists: %s" % post["path"]))
            continue
        score = max(similarity(title, post["title"]),
                    similarity(slug, post["slug"]))
        if not post["indexable"] and score >= block_at:
            # Still compared (dedup covers ALL content/**/*.md), but a
            # redirected/removed post cannot cannibalize search results,
            # so it warns instead of blocking a winner refresh/new post.
            warnings.append((score, "redirected/removed post %s (%r) "
                             "[cleanup.yaml, not indexable]"
                             % (post["path"], post["title"])))
        else:
            consider(score, "existing post %s (%r)"
                     % (post["path"], post["title"]))

    for entry in repo.intents():
        if entry["id"] == intent_id:
            continue  # the intent this draft claims; it owns that keyword
        candidates = [entry.get("primary_keyword") or "",
                      entry.get("winner_slug") or "",
                      entry.get("winner_title") or ""]
        score = max([similarity(title, c) for c in candidates] +
                    [similarity(slug, c) for c in candidates])
        what = ("intent %s (keyword %r, winner %s)"
                % (entry["id"], entry.get("primary_keyword"),
                   entry.get("winner_url")))
        if entry.get("cluster") == "pillar" and score >= block_at:
            # The hub pillar overlaps every cluster keyword by design.
            warnings.append((score, what + " [pillar hub, not a post]"))
        else:
            consider(score, what)
    blocking.sort(reverse=True)
    warnings.sort(reverse=True)
    return blocking, warnings


# --------------------------------------------------------------------------
# Quality gates
# --------------------------------------------------------------------------

def parse_date_value(value):
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except (ValueError, TypeError):
        return None


def check_draft(repo, path):
    """Return (errors, warnings, info). Any error blocks publication."""
    path = Path(path)
    gates = repo.config.get("quality_gates", {})
    errors, warnings = [], []
    if not path.exists():
        return ["draft not found: %s" % path], [], {}
    meta, body, _raw = parse_post(path)
    slug = slug_of(path)
    info = {"slug": slug, "title": str(meta.get("title") or ""),
            "market": str(meta.get("market") or ""),
            "intent_id": str(meta.get("intent_id") or "")}

    # Brief-first: the draft must claim a real intent.
    intent = repo.intent(info["intent_id"]) if info["intent_id"] else None
    if not info["intent_id"]:
        errors.append("frontmatter intent_id missing (brief-first: run "
                      "`brief --intent <market>/<cluster>` first)")
    elif intent is None:
        errors.append("intent_id %r not in config/intent-map.yaml" % info["intent_id"])
    if intent is not None:
        if info["market"] != intent["_market"]:
            errors.append("market %r does not match intent market %r"
                          % (info["market"], intent["_market"]))
        if intent.get("winner_slug") and slug != intent["winner_slug"]:
            errors.append("slug %r is not the reserved winner slug %r for %s "
                          "(one winner URL per intent)"
                          % (slug, intent["winner_slug"], intent["id"]))
    if not info["title"]:
        errors.append("frontmatter title missing")

    # Meta description length.
    meta_cfg = gates.get("meta_description", {})
    desc = str(meta.get("description") or "")
    lo, hi = int(meta_cfg.get("min_chars", 120)), int(meta_cfg.get("max_chars", 160))
    if not (lo <= len(desc) <= hi):
        errors.append("meta description is %d chars, must be %d-%d"
                      % (len(desc), lo, hi))

    # Author + updated date.
    if gates.get("author", {}).get("required", True):
        author = str(meta.get("author") or "").strip()
        if not author or author.upper().startswith("TODO"):
            errors.append("frontmatter author missing or TODO")
    upd_cfg = gates.get("updated", {})
    if upd_cfg.get("required", True):
        updated = parse_date_value(meta.get("updated"))
        if updated is None:
            errors.append("frontmatter updated date missing or not ISO (YYYY-MM-DD)")
        elif updated > repo.today:
            errors.append("updated date %s is in the future" % updated)
        elif (repo.today - updated).days > int(upd_cfg.get("max_age_days", 365)):
            errors.append("updated date %s is older than %s days"
                          % (updated, upd_cfg.get("max_age_days", 365)))

    # Hero image: local, exists, under size cap.
    hero_cfg = gates.get("hero_image", {})
    hero = str(meta.get("hero_image") or "").strip()
    if hero_cfg.get("required", True):
        if not hero:
            errors.append("frontmatter hero_image missing")
        elif hero.startswith("http://") or hero.startswith("https://"):
            if not hero_cfg.get("allow_remote", False):
                errors.append("hero_image is remote (%s); local /static/... "
                              "required so existence/size are verifiable" % hero)
        else:
            hero_path = repo.root / hero.lstrip("/")
            if not hero_path.exists():
                errors.append("hero_image not found on disk: %s" % hero)
            elif hero_path.stat().st_size > int(hero_cfg.get("max_bytes", 524288)):
                errors.append("hero_image is %d bytes, cap is %d"
                              % (hero_path.stat().st_size,
                                 int(hero_cfg.get("max_bytes", 524288))))

    # Internal links: >=N distinct, incl. tied property page + market hub.
    link_cfg = gates.get("internal_links", {})
    links = extract_links(body)
    internal = {l.split("#")[0].split("?")[0] for l in links if l.startswith("/")}
    internal.discard("")
    min_links = int(link_cfg.get("min_distinct", 3))
    if len(internal) < min_links:
        errors.append("only %d distinct internal links, need >= %d (%s)"
                      % (len(internal), min_links, sorted(internal)))
    tied = (intent or {}).get("property_ids") or []
    if link_cfg.get("require_property_page", True):
        wanted = [property_page_url(p) for p in tied] or \
                 [property_page_url(p) for p in repo.properties()]
        if not any(w in internal for w in wanted):
            errors.append("no internal link to a tied property page (want one of %s)"
                          % ", ".join(wanted))
    if link_cfg.get("require_market_hub", True) and info["market"]:
        hub = "/%s/" % info["market"]
        if hub not in internal:
            errors.append("no internal link to the market hub %s" % hub)

    # CTA: booking-domain link carrying full UTM, campaign == slug.
    cta_cfg = gates.get("cta", {})
    domain = cta_cfg.get("booking_domain", "book.springlinestays.com")
    booking_links = [l for l in links if domain in l]
    if not booking_links:
        errors.append("no CTA link to %s" % domain)
    else:
        required = cta_cfg.get("require_utm_params",
                               ["utm_source", "utm_medium", "utm_campaign"])
        ok = False
        problems = []
        for link in booking_links:
            qs = parse_qs(urlparse(link).query)
            missing = [p for p in required if not qs.get(p)]
            if missing:
                problems.append("%s missing %s" % (link, ",".join(missing)))
                continue
            if cta_cfg.get("utm_campaign_must_equal_slug", True) and \
                    qs.get("utm_campaign", [""])[0] != slug:
                problems.append("%s utm_campaign != slug %r" % (link, slug))
                continue
            ok = True
            break
        if not ok:
            errors.append("CTA UTM gate failed: " + "; ".join(problems))

    # FAQ section with enough questions.
    faq_cfg = gates.get("faq", {})
    faq_match = re.search(r"^#{1,3}\s+.*(faq|frequently asked).*$",
                          body, re.I | re.M)
    if not faq_match:
        errors.append("no FAQ section heading found")
    else:
        faq_body = body[faq_match.end():]
        questions = [l for l in faq_body.splitlines()
                     if l.strip().endswith("?") and len(l.strip()) > 10]
        if len(questions) < int(faq_cfg.get("min_questions", 3)):
            errors.append("FAQ has %d questions, need >= %d"
                          % (len(questions), int(faq_cfg.get("min_questions", 3))))

    # Leftover placeholders.
    for token in gates.get("body", {}).get("forbid_placeholders",
                                          ["TODO", "TBD", "Lorem ipsum"]):
        if token.lower() in body.lower():
            errors.append("placeholder %r still in body" % token)

    # Fact-check checklist file.
    fc_cfg = gates.get("fact_check", {})
    if fc_cfg.get("required", True):
        fc_path = path.with_name(slug + ".factcheck.md")
        info["factcheck"] = str(fc_path)
        if not fc_path.exists():
            errors.append("fact-check checklist missing: %s" % fc_path)
        else:
            fc = fc_path.read_text(encoding="utf-8", errors="ignore")
            checked = len(re.findall(r"^\s*-\s*\[x\]", fc, re.I | re.M))
            unchecked = len(re.findall(r"^\s*-\s*\[\s\]", fc, re.M))
            if unchecked:
                errors.append("fact-check has %d unchecked item(s)" % unchecked)
            if checked < int(fc_cfg.get("min_checked_items", 5)):
                errors.append("fact-check has %d checked items, need >= %d"
                              % (checked, int(fc_cfg.get("min_checked_items", 5))))
            m = re.search(r"^checked_by:\s*(.+)$", fc, re.I | re.M)
            if not m or m.group(1).strip().upper().startswith("TODO") \
                    or not m.group(1).strip():
                errors.append("fact-check checked_by missing or TODO")
            sources = re.findall(r"https?://[^\s)]+", fc)
            if len(sources) < int(fc_cfg.get("min_source_urls", 2)):
                errors.append("fact-check lists %d source URL(s), need >= %d"
                              % (len(sources), int(fc_cfg.get("min_source_urls", 2))))

    # Dedup vs all existing content + intent map. A refresh draft shares the
    # winner slug, so the live winner file itself is excluded.
    exclude = [path]
    if intent is not None and intent.get("status") == "live":
        exclude.append(repo.content_dir / intent["_market"] / (slug + ".md"))
    blocking, dedup_warnings = dedup_check(
        repo, info["title"], slug, intent_id=info["intent_id"] or None,
        exclude_paths=exclude)
    for score, what in blocking:
        errors.append("dedup block (similarity %.2f >= %.2f): %s"
                      % (score, float(repo.config.get("dedup", {})
                                      .get("block_threshold", 0.72)), what))
    for score, what in dedup_warnings:
        warnings.append("dedup warning (similarity %.2f): %s" % (score, what))

    info["internal_links"] = sorted(internal)
    return errors, warnings, info


# --------------------------------------------------------------------------
# Brief
# --------------------------------------------------------------------------

def title_case_keyword(keyword):
    small = {"in", "on", "of", "the", "and", "vs", "to", "a"}
    words = keyword.split()
    return " ".join(w if (i and w in small) else w.capitalize()
                    for i, w in enumerate(words))


def fit_description(text, lo=120, hi=160):
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > hi:
        text = text[:hi].rsplit(" ", 1)[0].rstrip(",;:") + "."
    pad = " Local tips, real drive times, and where to book direct."
    while len(text) < lo:
        text = text.rstrip(".") + pad
        if len(text) > hi:
            text = text[:hi].rsplit(" ", 1)[0].rstrip(",;:") + "."
            break
    return text


def make_brief(repo, intent_id, title=None, slug=None, author=None,
               refresh=False, force=False):
    intent = repo.intent(intent_id)
    if intent is None:
        raise SystemExit("unknown intent %r; run `status` for the map" % intent_id)
    if intent.get("cluster") == "pillar":
        raise SystemExit("%s is the market hub pillar, not a post; brief a "
                         "cluster intent instead" % intent_id)
    if intent.get("status") == "live" and not refresh:
        raise SystemExit("%s already has a live winner (%s). Use --refresh to "
                         "brief a rewrite of that URL, or pick a gap/planned "
                         "intent." % (intent_id, intent.get("winner_url")))
    market = repo.market(intent["_market"])
    slug = slug or intent.get("winner_slug")
    if not slug:
        raise SystemExit("intent %s has no winner_slug; pass --slug" % intent_id)
    title = title or title_case_keyword(intent["primary_keyword"])

    exclude = []
    if intent.get("status") == "live":
        exclude.append(repo.content_dir / intent["_market"] / (slug + ".md"))
    blocking, warnings = dedup_check(repo, title, slug, intent_id=intent_id,
                                     exclude_paths=exclude)
    # A refresh brief intentionally reuses the winner slug/title.
    if refresh:
        blocking = [(s, w) for s, w in blocking
                    if not w.startswith("slug already exists")]
    if blocking:
        for score, what in blocking:
            print("DEDUP BLOCK %.2f: %s" % (score, what))
        raise SystemExit("brief refused: title/slug collides with existing "
                         "content or another intent (see above)")
    for score, what in warnings:
        print("dedup warning %.2f: %s" % (score, what))

    props = repo.properties()
    tied = [props[p] for p in intent.get("property_ids", []) if p in props]
    hero = ""
    for p in tied:
        img = str(p.get("image_url") or "")
        if img.startswith("/static/") and (repo.root / img.lstrip("/")).exists():
            hero = img
            break

    hub = market.get("hub_url") or "/%s/" % intent["_market"]
    sibling = None
    for e in repo.intents():
        if e["_market"] == intent["_market"] and e["id"] != intent_id \
                and e.get("status") == "live" and e.get("winner_url"):
            sibling = e
            break
    booking = (tied[0].get("booking_url") if tied else
               "https://book.springlinestays.com/")
    cta = "%s%sutm_source=springlinestays&utm_medium=organic&utm_campaign=%s" % (
        booking, "&" if "?" in booking else "?", slug)
    prop_links = "\n".join(
        "- [%s](%s) — sleeps %s, %sBR/%sBA. TODO: one verified, specific "
        "reason this home fits this intent." % (
            p.get("name"), property_page_url(p["id"]), p.get("guests"),
            p.get("bedrooms"), p.get("bathrooms")) for p in tied)
    desc = fit_description(
        "%s: a local guide from Spring Line Stays with real drive times, "
        "honest caveats, and the homes to book." % title_case_keyword(
            intent["primary_keyword"]))

    draft = """---
title: "{title}"
date: {sentinel}  # draft sentinel: build.py skips future-dated posts; publish rewrites this
updated: {today}
description: "{desc}"
hero_image: "{hero}"
author: "{author}"
market: {market}
intent_id: "{intent_id}"
draft: true
noindex: true
tags:
  - {market}
  - {cluster}
---

<!-- BRIEF: intent {intent_id} | primary keyword: {keyword} -->
<!-- Secondary: {secondary} | search intent: {search_intent} -->
<!-- Winner URL (reserved): {winner_url} | status at brief: {status} -->
<!-- Notes: {notes} -->
<!-- Rules: answer-first TL;DR, name the real property early with verified
     specifics and caveats, no save-% claim until the fee check is recorded
     in the fact-check file, every date/price/drive-time sourced there. -->

**TL;DR:** TODO: answer the primary keyword in 2-3 sentences, naming the
tied property and the one caveat a guest should know.

## TODO: main section answering "{keyword}"

TODO: body. Ground every claim in the fact-check file sources.

## Where to stay

{prop_links}

- [All {market_name} stays]({hub}) — the market hub.
{sibling_line}
- [More Spring Line Stays guides](/blog/)

[Check dates and book direct]({cta})

## FAQ

### TODO: question one a guest actually asks?
TODO: direct answer in 2-3 sentences.

### TODO: question two?
TODO: direct answer.

### TODO: question three?
TODO: direct answer.
""".format(
        title=title.replace('"', "'"), sentinel=SENTINEL_DATE,
        today=repo.today.isoformat(), desc=desc, hero=hero,
        author=author or "TODO: author name", market=intent["_market"],
        intent_id=intent_id, cluster=intent.get("cluster", ""),
        keyword=intent["primary_keyword"],
        secondary=", ".join(intent.get("secondary_keywords", [])),
        search_intent=intent.get("search_intent", ""),
        winner_url=intent.get("winner_url"), status=intent.get("status"),
        notes=intent.get("notes", ""), prop_links=prop_links,
        market_name=market.get("name", intent["_market"]), hub=hub,
        sibling_line=("- [%s](%s) — sibling guide." % (
            sibling.get("winner_title") or sibling["primary_keyword"],
            sibling["winner_url"])) if sibling else
            "- TODO: link a sibling cluster winner once one is live.",
        cta=cta)

    factcheck = """# Fact-check: {slug}
intent_id: {intent_id}
checked_by: TODO: name of the human/agent who verified every item below
checked_on: {today}

- [ ] Primary keyword/intent matches intent-map entry {intent_id}; no other winner targets it
- [ ] Property facts (sleeps, beds/baths, amenities, caveats) verified against config/properties.yaml and the live listing
- [ ] Every drive time, distance and address verified, with source URLs below
- [ ] Every date, hour, price and seasonal claim verified as of checked_on, with source URLs below
- [ ] Direct-booking fee/savings claim verified (Hospitable direct total vs Airbnb total for the tied property) OR no save-% claim appears in the post
- [ ] Hero and body images are owned/licensed, local, and under the size cap
- [ ] Internal links (hub, property page, sibling) and CTA UTM resolve as written
- [ ] Author read the full draft; TL;DR answers the keyword; FAQ answers are direct

## Sources
- TODO: source URL 1
- TODO: source URL 2
""".format(slug=slug, intent_id=intent_id, today=repo.today.isoformat())

    repo.drafts_dir.mkdir(parents=True, exist_ok=True)
    draft_path = repo.drafts_dir / (slug + ".md")
    fc_path = repo.drafts_dir / (slug + ".factcheck.md")
    for p in (draft_path, fc_path):
        if p.exists() and not force:
            raise SystemExit("%s already exists; pass --force to overwrite" % p)
    draft_path.write_text(draft, encoding="utf-8")
    fc_path.write_text(factcheck, encoding="utf-8")
    repo.record("brief", intent_id=intent_id, slug=slug, title=title,
                draft=str(draft_path.relative_to(repo.root)), refresh=refresh)
    if not hero:
        print("warning: no local hero image found for tied properties; add a "
              "local /static/... hero (<= %d bytes) before check passes"
              % int(repo.config.get("quality_gates", {}).get("hero_image", {})
                    .get("max_bytes", 524288)))
    print("brief written: %s" % draft_path)
    print("fact-check:    %s" % fc_path)
    print("next: fill the draft, complete the fact-check, then "
          "`check %s`" % draft_path)
    return draft_path


# --------------------------------------------------------------------------
# Publish
# --------------------------------------------------------------------------

def publish(repo, path, approved_by, refresh=False):
    if not approved_by or not str(approved_by).strip():
        raise SystemExit("publish refused: --approved-by <name> is required")
    path = Path(path)
    errors, warnings, info = check_draft(repo, path)
    for w in warnings:
        print("warning: %s" % w)
    if errors:
        for e in errors:
            print("BLOCK: %s" % e)
        raise SystemExit("publish refused: %d gate error(s)" % len(errors))

    cadence = repo.config.get("cadence", {})
    max_per_month = int(cadence.get("max_per_month", 12))
    done = repo.publishes_in_month(repo.today.year, repo.today.month)
    if len(done) >= max_per_month:
        raise SystemExit(
            "publish refused: cadence cap reached (%d/%d published in %04d-%02d)"
            % (len(done), max_per_month, repo.today.year, repo.today.month))

    meta, body, _raw = parse_post(path)
    slug, market = info["slug"], info["market"]
    dest_dir = repo.content_dir / market
    dest = dest_dir / (slug + ".md")
    original_date = None
    if dest.exists():
        if not refresh:
            raise SystemExit("publish refused: %s exists; pass --refresh to "
                             "replace the live winner" % dest)
        old_meta, _b, _r = parse_post(dest)
        original_date = parse_date_value(old_meta.get("date"))

    meta = dict(meta)
    meta["date"] = (original_date or repo.today).isoformat()
    meta["updated"] = repo.today.isoformat()
    meta.pop("draft", None)
    meta.pop("noindex", None)
    # Drop brief comment block; keep the authored body.
    body = re.sub(r"<!-- BRIEF:.*?-->\n(?:<!--.*?-->\n)*", "", body, flags=re.S)
    dest_dir.mkdir(parents=True, exist_ok=True)
    front = yaml.safe_dump(meta, sort_keys=False, allow_unicode=True)
    dest.write_text("---\n%s---\n%s" % (front, body.lstrip("\n")),
                    encoding="utf-8")
    if path.resolve() != dest.resolve():
        path.unlink()
    event = repo.record(
        "publish", intent_id=info["intent_id"], slug=slug, market=market,
        title=info["title"], approved_by=str(approved_by).strip(),
        url="/%s/blog/%s.html" % (market, slug),
        factcheck=info.get("factcheck"), refresh=bool(refresh and original_date))
    print("published: %s (approved by %s)" % (dest, event["approved_by"]))
    print("cadence: %d/%d published in %04d-%02d (min target %d)"
          % (len(done) + 1, max_per_month, repo.today.year, repo.today.month,
             int(cadence.get("min_per_month", 8))))
    print("note: update config/intent-map.yaml status for %s to live in the "
          "same change; the pipeline does not edit the map." % info["intent_id"])
    return dest


# --------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------

def status(repo):
    print("Intent map (updated %s)" % repo.intent_map.get("updated"))
    total = {}
    for m in repo.markets():
        entries = [e for e in repo.intents() if e["_market"] == m["id"]]
        counts = {}
        for e in entries:
            counts[e.get("status")] = counts.get(e.get("status"), 0) + 1
            total[e.get("status")] = total.get(e.get("status"), 0) + 1
        print("  %-18s pillar+clusters=%d  %s" % (
            m["id"], len(entries),
            " ".join("%s=%d" % kv for kv in sorted(counts.items()))))
        for e in entries:
            if e.get("status") != "live":
                print("    %-8s %s -> %s" % (e.get("status"), e["id"],
                                             e.get("winner_url")))
    print("  total: %s" % " ".join("%s=%d" % kv for kv in sorted(total.items())))

    cadence = repo.config.get("cadence", {})
    done = repo.publishes_in_month(repo.today.year, repo.today.month)
    print("Cadence %04d-%02d: %d published (target %d-%d/month)"
          % (repo.today.year, repo.today.month, len(done),
             int(cadence.get("min_per_month", 8)),
             int(cadence.get("max_per_month", 12))))
    if len(done) < int(cadence.get("min_per_month", 8)):
        print("  below monthly minimum so far; brief gap/planned intents first")
    for p in done:
        print("  published %s %s approved_by=%s"
              % (p.get("at"), p.get("url"), p.get("approved_by")))

    published_intents = {p.get("intent_id")
                         for p in repo.load_state().get("publishes", [])}
    for e in repo.intents():
        if e["id"] in published_intents and e.get("status") != "live":
            print("  MAP STALE: %s published but intent-map status is %s"
                  % (e["id"], e.get("status")))

    drafts = []
    if repo.drafts_dir.exists():
        drafts = [p for p in sorted(repo.drafts_dir.glob("*.md"))
                  if not p.name.endswith(".factcheck.md")]
    print("Drafts in %s: %d" % (repo.drafts_dir, len(drafts)))
    for d in drafts:
        errors, warnings, _info = check_draft(repo, d)
        print("  %-60s %s" % (d.name, "PASS" if not errors else
                              "%d gate error(s), first: %s"
                              % (len(errors), errors[0])))


# --------------------------------------------------------------------------
# Selftest (fixtures in a temp repo; never touches the real content tree)
# --------------------------------------------------------------------------

def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def selftest():
    results = []

    def expect(name, cond, detail=""):
        results.append((name, bool(cond), detail))
        print("%s %s %s" % ("PASS" if cond else "FAIL", name, detail))

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _write(root / "config/content-pipeline.yaml", yaml.safe_dump({
            "paths": {"intent_map": "config/intent-map.yaml",
                      "properties": "config/properties.yaml",
                      "content_dir": "content",
                      "drafts_dir": "content/_drafts",
                      "state_file": "tools/content_pipeline_state.json"},
            "cadence": {"min_per_month": 8, "max_per_month": 12},
            "dedup": {"block_threshold": 0.72, "warn_threshold": 0.55},
            "quality_gates": {
                "meta_description": {"min_chars": 120, "max_chars": 160},
                "internal_links": {"min_distinct": 3,
                                   "require_property_page": True,
                                   "require_market_hub": True},
                "cta": {"booking_domain": "book.springlinestays.com",
                        "require_utm_params": ["utm_source", "utm_medium",
                                               "utm_campaign"],
                        "utm_campaign_must_equal_slug": True},
                "faq": {"min_questions": 3},
                "author": {"required": True},
                "updated": {"required": True, "max_age_days": 365},
                "hero_image": {"required": True, "max_bytes": 524288,
                               "allow_remote": False},
                "fact_check": {"required": True, "min_checked_items": 5,
                               "min_source_urls": 2},
                "body": {"forbid_placeholders": ["TODO", "TBD"]}},
        }))
        _write(root / "config/intent-map.yaml", yaml.safe_dump({
            "version": 1, "updated": "2026-12-16",
            "markets": [{
                "id": "whidbey-island", "name": "Whidbey Island",
                "hub_url": "/whidbey-island/",
                "property_ids": ["aurora-vista"],
                "pillar": {"id": "whidbey-island/pillar", "cluster": "pillar",
                           "primary_keyword": "whidbey island vacation rental",
                           "winner_url": "/whidbey-island/",
                           "winner_slug": None, "status": "live",
                           "property_ids": ["aurora-vista"]},
                "clusters": [
                    {"id": "whidbey-island/where-to-stay",
                     "cluster": "where-to-stay",
                     "primary_keyword": "where to stay on whidbey island",
                     "secondary_keywords": [], "search_intent": "commercial",
                     "winner_url": "/whidbey-island/blog/where-to-stay-on-whidbey-island-guide.html",
                     "winner_slug": "where-to-stay-on-whidbey-island-guide",
                     "status": "planned", "property_ids": ["aurora-vista"],
                     "notes": "fixture"},
                    {"id": "whidbey-island/events", "cluster": "events",
                     "primary_keyword": "whidbey island events",
                     "secondary_keywords": [], "search_intent": "informational",
                     "winner_url": "/whidbey-island/blog/whidbey-island-events-guide.html",
                     "winner_slug": "whidbey-island-events-guide",
                     "status": "planned", "property_ids": ["aurora-vista"],
                     "notes": "fixture"},
                ]}]}))
        _write(root / "config/properties.yaml", yaml.safe_dump({
            "brand": {"name": "Spring Line Stays"},
            "markets": [{"id": "whidbey-island", "name": "Whidbey Island"}],
            "properties": [{
                "id": "aurora-vista", "name": "Aurora Vista",
                "market": "whidbey-island", "guests": 10, "bedrooms": 5,
                "bathrooms": 3,
                "booking_url": "https://book.springlinestays.com/property/aurora-vista",
                "image_url": "/static/images/properties/aurora-vista/image_1.jpg",
            }]}))
        hero = root / "static/images/properties/aurora-vista/image_1.jpg"
        hero.parent.mkdir(parents=True, exist_ok=True)
        hero.write_bytes(b"\xff\xd8" + b"x" * 1000)
        # One existing live post the dedup must catch collisions against.
        _write(root / "content/colorado-springs/where-to-stay-in-colorado-springs-a-guide.md",
               "---\ntitle: \"Where to Stay in Colorado Springs: A Guide to "
               "the Best Neighborhoods\"\ndate: 2026-07-04\n---\nBody.\n")

        repo = Repo(root, today=date(2026, 12, 16))

        # 1. Brief from a planned intent creates draft + fact-check, sentinel date.
        draft = make_brief(repo, "whidbey-island/where-to-stay",
                           author="Fixture Author")
        text = draft.read_text()
        expect("brief creates draft in content/_drafts",
               draft.parent.name == "_drafts" and draft.exists())
        expect("brief draft has sentinel date + draft/noindex",
               SENTINEL_DATE in text and "draft: true" in text
               and "noindex: true" in text)
        expect("brief creates fact-check checklist",
               (draft.parent / "where-to-stay-on-whidbey-island-guide.factcheck.md").exists())

        # 2. Unfilled brief fails gates (TODOs, unchecked fact-check).
        errors, _w, _i = check_draft(repo, draft)
        expect("unfilled brief blocked by gates", len(errors) >= 2,
               "%d errors" % len(errors))

        # 3. Fill the draft properly; gates pass.
        meta, body, _ = parse_post(draft)
        body = body.replace("TODO: answer the primary keyword in 2-3 sentences, naming the\ntied property and the one caveat a guest should know.",
                            "Stay in Oak Harbor for Deception Pass access; Aurora Vista sleeps 10 and has no AC.")
        body = re.sub(r"TODO[^\n]*", "Verified fixture copy.", body)
        body = body.replace("### Verified fixture copy.",
                            "### Is there air conditioning?\nNo AC; fans are provided.\n\n"
                            "### How many guests sleep here?\nTen guests in five bedrooms.\n\n"
                            "### Is parking available?\nYes, free on-premise parking.")
        front = yaml.safe_dump(meta, sort_keys=False)
        draft.write_text("---\n%s---\n%s" % (front, body))
        fc = draft.parent / "where-to-stay-on-whidbey-island-guide.factcheck.md"
        fc.write_text(fc.read_text()
                      .replace("- [ ]", "- [x]")
                      .replace("checked_by: TODO: name of the human/agent who verified every item below",
                               "checked_by: Fixture Author")
                      .replace("- TODO: source URL 1", "- https://example.com/source-one")
                      .replace("- TODO: source URL 2", "- https://example.com/source-two"))
        errors, warnings, _i = check_draft(repo, draft)
        expect("completed draft passes all gates", not errors,
               "; ".join(errors))

        # 4. Dedup blocks a near-duplicate of an existing post / other intent.
        blocking, _ = dedup_check(
            repo, "Where to Stay in Colorado Springs: Best Neighborhoods Guide",
            "where-to-stay-colorado-springs-neighborhoods",
            intent_id="whidbey-island/where-to-stay")
        expect("dedup blocks near-duplicate title", bool(blocking),
               str(blocking[:1]))
        blocking2, _ = dedup_check(
            repo, "Whidbey Island Events Guide", "whidbey-island-events-guide",
            intent_id="whidbey-island/where-to-stay")
        expect("dedup blocks another intent's reserved slug", bool(blocking2))

        # 5. Individual gates bite: meta length, CTA UTM, hero size.
        bad = draft.parent / "bad-meta.md"
        m2 = dict(meta); m2["description"] = "too short"
        bad.write_text("---\n%s---\n%s" % (yaml.safe_dump(m2), body))
        e, _w, _i = check_draft(repo, bad)
        expect("meta length gate blocks", any("meta description" in x for x in e))
        bad.write_text("---\n%s---\n%s" % (
            yaml.safe_dump(meta),
            body.replace("utm_campaign=where-to-stay-on-whidbey-island-guide",
                         "utm_campaign=wrong")))
        e, _w, _i = check_draft(repo, bad)
        expect("CTA UTM campaign gate blocks", any("CTA UTM" in x for x in e))
        big = root / "static/images/big.jpg"
        big.write_bytes(b"x" * 600000)
        m3 = dict(meta); m3["hero_image"] = "/static/images/big.jpg"
        bad.write_text("---\n%s---\n%s" % (yaml.safe_dump(m3), body))
        e, _w, _i = check_draft(repo, bad)
        expect("hero size cap blocks", any("hero_image is" in x for x in e))
        bad.unlink()

        # 6. Publish requires --approved-by, then succeeds and records state.
        try:
            publish(repo, draft, approved_by="")
            expect("publish without approver refused", False)
        except SystemExit:
            expect("publish without approver refused", True)
        dest = publish(repo, draft, approved_by="Fixture Approver")
        expect("publish moves draft into content/<market>/",
               dest.exists() and dest.parent.name == "whidbey-island"
               and not draft.exists())
        published = dest.read_text()
        expect("published post has real date, no draft/noindex",
               "2026-12-16" in published and "draft:" not in published
               and SENTINEL_DATE not in published)
        state = repo.load_state()
        expect("approval recorded in state file",
               state["publishes"][-1]["approved_by"] == "Fixture Approver"
               and state["publishes"][-1]["slug"]
               == "where-to-stay-on-whidbey-island-guide")

        # 7. Cadence cap: seed 12 publishes this month, next publish refused.
        draft2 = make_brief(repo, "whidbey-island/events",
                            author="Fixture Author")
        m4, b4, _ = parse_post(draft2)
        b4 = re.sub(r"TODO[^\n]*", "Verified fixture copy.", b4)
        b4 = b4.replace("### Verified fixture copy.",
                        "### When is the festival?\nIn July.\n\n"
                        "### Where is it held?\nIn Oak Harbor.\n\n"
                        "### Is parking available?\nYes.")
        draft2.write_text("---\n%s---\n%s" % (yaml.safe_dump(m4), b4))
        fc2 = draft2.parent / "whidbey-island-events-guide.factcheck.md"
        fc2.write_text(fc2.read_text().replace("- [ ]", "- [x]")
                       .replace("checked_by: TODO: name of the human/agent who verified every item below",
                                "checked_by: Fixture Author")
                       .replace("- TODO: source URL 1", "- https://example.com/a")
                       .replace("- TODO: source URL 2", "- https://example.com/b"))
        e, _w, _i = check_draft(repo, draft2)
        expect("second fixture draft passes gates", not e, "; ".join(e))
        state = repo.load_state()
        for i in range(11):  # 1 real publish + 11 seeded = cap of 12
            state["publishes"].append(
                {"kind": "publish", "at": "2026-12-01", "slug": "seed-%d" % i,
                 "approved_by": "seed"})
        repo.save_state(state)
        try:
            publish(repo, draft2, approved_by="Fixture Approver")
            expect("cadence cap blocks 13th publish in month", False)
        except SystemExit as exc:
            expect("cadence cap blocks 13th publish in month",
                   "cadence cap" in str(exc), str(exc))

    failed = [r for r in results if not r[1]]
    print("selftest: %d/%d passed" % (len(results) - len(failed), len(results)))
    return 1 if failed else 0


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Spring Line Stays content pipeline v2 (brief-first, "
                    "approval-gated, cadence-capped)")
    parser.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent),
                        help="site repo root (default: parent of tools/)")
    parser.add_argument("--today", default=None,
                        help="override today (YYYY-MM-DD), for tests")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("brief", help="create a draft + fact-check from an intent")
    p.add_argument("--intent", required=True,
                   help="intent id, e.g. whidbey-island/where-to-stay")
    p.add_argument("--title", default=None)
    p.add_argument("--slug", default=None,
                   help="default: the intent's reserved winner_slug")
    p.add_argument("--author", default=None)
    p.add_argument("--refresh", action="store_true",
                   help="brief a rewrite of a live winner URL")
    p.add_argument("--force", action="store_true", help="overwrite existing draft")

    p = sub.add_parser("check", help="run all blocking gates on a draft")
    p.add_argument("draft")

    p = sub.add_parser("publish", help="publish a passing draft (approval required)")
    p.add_argument("draft")
    p.add_argument("--approved-by", required=True,
                   help="name of the approver; recorded in the state file")
    p.add_argument("--refresh", action="store_true",
                   help="replace the existing live winner file")

    sub.add_parser("status", help="intent counts, drafts, cadence")
    sub.add_parser("selftest", help="fixture tests; touches no real content")

    args = parser.parse_args(argv)
    if args.command == "selftest":
        return selftest()
    today = date.fromisoformat(args.today) if args.today else None
    repo = Repo(args.repo, today=today)

    if args.command == "brief":
        make_brief(repo, args.intent, title=args.title, slug=args.slug,
                   author=args.author, refresh=args.refresh, force=args.force)
        return 0
    if args.command == "check":
        errors, warnings, info = check_draft(repo, args.draft)
        for w in warnings:
            print("warning: %s" % w)
        for e in errors:
            print("BLOCK: %s" % e)
        print("%s: %s (%d error(s), %d warning(s))"
              % (args.draft, "PASS" if not errors else "FAIL",
                 len(errors), len(warnings)))
        if not errors:
            repo.record("check", slug=info["slug"],
                        intent_id=info["intent_id"], result="pass")
        return 0 if not errors else 1
    if args.command == "publish":
        publish(repo, args.draft, approved_by=args.approved_by,
                refresh=args.refresh)
        return 0
    if args.command == "status":
        status(repo)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
