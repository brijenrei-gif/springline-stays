#!/usr/bin/env python3
"""
Springline Stays — Static Site Generator

Reads property config + markdown blog posts, renders Jinja2 templates,
and outputs a complete static site to public/.
"""

import os
import glob
import sys
import re
import math
import shutil
import yaml
import markdown
from jinja2 import Environment, FileSystemLoader
from datetime import datetime
import difflib
from urllib.parse import urlencode, urlparse, parse_qsl
from seo_agent import fetch_unsplash_image

# ─── Paths ───
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, 'config', 'properties.yaml')
CONTENT_DIR = os.path.join(BASE_DIR, 'content')
TEMPLATE_DIR = os.path.join(BASE_DIR, 'templates')
STATIC_DIR = os.path.join(BASE_DIR, 'static')
OUTPUT_DIR = os.path.join(BASE_DIR, 'public')



SITE_URL = 'https://www.springlinestays.com'
PROPERTY_SLUGS = {'westmark':'westmark','clover':'clover','818_1':'818-1','818_2':'818-2','8181':'818-1','8182':'818-2','4403':'4403','pcb':'shruti-2109','aurora-vista':'aurora-vista'}
WEBP_SOURCES = {}  # webp web path -> source filesystem path
IMAGE_DIMS = {}

def utm_url(url, campaign):
    if not url or 'book.springlinestays.com' not in url:
        return url
    parts = urlparse(url)
    q = dict(parse_qsl(parts.query))
    q.update({'utm_source':'springlinestays','utm_medium':'organic','utm_campaign':campaign})
    return parts._replace(query=urlencode(q)).geturl()

def clean_url(url):
    """Extensionless canonical form: strip .html before query/fragment."""
    if not url:
        return url
    return re.sub(r'\.html(?=($|[?#]))', '', url)

def load_cleanup():
    path = os.path.join(BASE_DIR, 'config', 'cleanup.yaml')
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8') as f:
        data = yaml.safe_load(f) or {}
    out = {}
    for e in data.get('redirects', []):
        e = dict(e); e['target'] = clean_url(e['target']); out[e['url']] = e
    return out

def webp_variant(web_path):
    """Map a local /static image to a .webp variant built into public/."""
    if not web_path or not web_path.startswith('/static/'):
        return web_path
    if not re.search(r'\.(jpe?g|png)$', web_path, re.I):
        return web_path
    src = os.path.join(BASE_DIR, web_path.lstrip('/'))
    if not os.path.exists(src):
        return web_path
    webp = re.sub(r'\.(jpe?g|png)$', '.webp', web_path, flags=re.I)
    WEBP_SOURCES[webp] = src
    if web_path not in IMAGE_DIMS:
        try:
            from PIL import Image
            with Image.open(src) as im:
                IMAGE_DIMS[web_path] = im.size
        except Exception:
            IMAGE_DIMS[web_path] = None
    return webp

def process_post_html(html_content, slug):
    # Internal .html hrefs -> extensionless canonical (one hop, no 308 chain)
    html_content = re.sub(r'href="((?:https://www\.springlinestays\.com)?/[^"]*?)\.html(?=([?#"]|$))',
                          lambda m: 'href="' + m.group(1), html_content)
    # UTM on booking links, campaign = post slug
    def fix_link(m):
        return 'href="' + utm_url(m.group(1), slug) + '"'
    html_content = re.sub(r'href="(https://book\.springlinestays\.com[^"]*)"', fix_link, html_content)
    # WebP + dimensions for local images (lazy already added)
    def fix_img(m):
        tag = m.group(0)
        src_m = re.search(r'src="([^"]+)"', tag)
        if not src_m:
            return tag
        src = src_m.group(1)
        new = webp_variant(src)
        if new != src:
            tag = tag.replace(f'src="{src}"', f'src="{new}"')
        dims = IMAGE_DIMS.get(src)
        if dims and 'width=' not in tag:
            tag = tag.replace('<img', f'<img width="{dims[0]}" height="{dims[1]}"', 1)
        return tag
    html_content = re.sub(r'<img[^>]+>', fix_img, html_content)
    return html_content

def build_webp_variants():
    """Convert referenced local images to resized WebP in public/. Returns (count, bytes_saved)."""
    try:
        from PIL import Image
    except ImportError:
        print('  Pillow missing; skipping WebP variants')
        return 0, 0
    count = saved = 0
    for webp, src in sorted(WEBP_SOURCES.items()):
        dest = os.path.join(OUTPUT_DIR, webp.lstrip('/'))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        try:
            with Image.open(src) as im:
                im = im.convert('RGB')
                if im.width > 1600:
                    im = im.resize((1600, int(im.height * 1600 / im.width)))
                im.save(dest, 'WEBP', quality=80, method=4)
            count += 1
            saved += max(0, os.path.getsize(src) - os.path.getsize(dest))
        except Exception as e:
            print(f'  WebP failed {src}: {e}')
            shutil.copy(src, dest)
    print(f'  WebP variants: {count}, saved {saved/1e6:.1f} MB vs originals')
    return count, saved

def load_config():
    """Load the properties.yaml configuration."""
    with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
        return yaml.safe_load(f)


def parse_markdown_file(filepath):
    """Parse a markdown file with YAML frontmatter into metadata + HTML content."""
    with open(filepath, 'r', encoding='utf-8') as f:
        raw = f.read()

    if raw.startswith('---'):
        _, frontmatter_str, md_content = raw.split('---', 2)
        meta = yaml.safe_load(frontmatter_str) or {}
    else:
        meta = {}
        md_content = raw

    # Convert markdown to HTML with extensions
    html_content = markdown.markdown(
        md_content,
        extensions=['extra', 'codehilite', 'toc', 'tables', 'smarty'],
    )

    # Post-process HTML to add lazy loading to images
    html_content = re.sub(r'<img\b', r'<img loading="lazy"', html_content)

    # Ensure image paths starting with 'static/' are absolute
    html_content = re.sub(r'src="static/', r'src="/static/', html_content)

    # Estimate reading time (~200 words per minute)
    word_count = len(md_content.split())
    meta['reading_time'] = max(1, math.ceil(word_count / 200))

    return meta, html_content


def auto_link_content(html_content, markets):
    """Automatically link market names to their hubs if not already linked."""
    parts = re.split(r'(<[^>]+>)', html_content)
    in_link = False
    for i in range(len(parts)):
        if i % 2 == 1:  # It's a tag
            tag = parts[i].lower()
            if tag.startswith('<a'):
                in_link = True
            elif tag == '</a>':
                in_link = False
        else:  # It's text
            if not in_link:
                for market in markets:
                    name = market['name']
                    market_id = market['id']
                    url = f"/{market_id}/"
                    
                    pattern = rf'\b({re.escape(name)})\b'
                    replacement = rf'<a href="{url}" class="text-brand-gold hover:underline">{name}</a>'
                    
                    new_text, count = re.subn(pattern, replacement, parts[i], count=1)
                    if count > 0:
                        parts[i] = new_text
                        break  # Only link one market per text part
    return "".join(parts)


def check_for_similar_posts(all_posts, threshold=0.8):
    """Check for posts with highly similar titles and print warnings."""
    print("\n🔍 Checking for similar posts...")
    for i, post1 in enumerate(all_posts):
        for post2 in all_posts[i+1:]:
            title1 = post1['title']
            title2 = post2['title']
            
            ratio = difflib.SequenceMatcher(None, title1, title2).ratio()
            
            if ratio >= threshold:
                print(f"  ⚠ Warning: Highly similar titles detected ({int(ratio*100)}%):")
                print(f"    - {title1} ({post1['market']})")
                print(f"    - {title2} ({post2['market']})")


def select_balanced_posts(all_posts, count=6):
    """Select posts randomly but balanced across markets."""
    import random
    
    # Group posts by market
    market_groups = {}
    for post in all_posts:
        market = post['market']
        if market not in market_groups:
            market_groups[market] = []
        market_groups[market].append(post)
        
    # Shuffle posts within each market
    for market in market_groups:
        random.shuffle(market_groups[market])
        
    selected_posts = []
    markets = list(market_groups.keys())
    
    # Round-robin selection
    while len(selected_posts) < count and market_groups:
        for market in list(markets):
            if market_groups[market]:
                selected_posts.append(market_groups[market].pop(0))
                if len(selected_posts) >= count:
                    break
            else:
                # Remove empty market group
                del market_groups[market]
                markets.remove(market)
                
    # Shuffle the final selection so they don't appear grouped by market
    random.shuffle(selected_posts)
    return selected_posts


def collect_posts(properties):
    """Collect all blog posts from content/ directories."""
    posts = []
    config = load_config()
    markets = config.get('markets', [])

    for market_dir in glob.glob(os.path.join(CONTENT_DIR, '*')):
        if not os.path.isdir(market_dir):
            continue
        market_id = os.path.basename(market_dir)
        if market_id.startswith('_'):
            continue

        for md_file in glob.glob(os.path.join(market_dir, '*.md')):
            meta, html_content = parse_markdown_file(md_file)
            html_content = auto_link_content(html_content, markets)
            slug = os.path.splitext(os.path.basename(md_file))[0]

            # Skip future dated posts
            post_date_str = str(meta.get('date', ''))
            today_str = datetime.now().strftime('%Y-%m-%d')
            if post_date_str > today_str:
                print(f"  Skipping future post: {slug} (Date: {post_date_str})")
                continue

            # Scan for missing images in the body
            img_matches = re.finditer(r'<img([^>]+)>', html_content)
            for match in img_matches:
                img_attrs = match.group(1)
                src_match = re.search(r'src="([^"]+)"', img_attrs)
                if src_match:
                    src = src_match.group(1)
                    if src.startswith('/static/images/blog/'):
                        relative_src = src.lstrip('/')
                        if relative_src.startswith('static/'):
                            relative_src = relative_src[len('static/'):]
                        local_path = os.path.join(STATIC_DIR, relative_src)
                        if not os.path.exists(local_path):
                            print(f"  Missing body image: {src}")
                            alt_match = re.search(r'alt="([^"]+)"', img_attrs)
                            query = alt_match.group(1) if alt_match else slug
                            
                            print(f"  Fetching missing body image for query: '{query}'...")
                            blog_images_dir = os.path.dirname(local_path)
                            os.makedirs(blog_images_dir, exist_ok=True)
                            
                            fetched_path = fetch_unsplash_image(query, blog_images_dir)
                            if fetched_path:
                                print(f"  Successfully fetched body image: {fetched_path}")
                                # Rename to match requested path
                                fetched_local_path = os.path.join(BASE_DIR, fetched_path.lstrip('/'))
                                try:
                                    os.rename(fetched_local_path, local_path)
                                    print(f"  Renamed fetched file to match request: {local_path}")
                                except Exception as e:
                                    print(f"  Failed to rename fetched file: {e}")

            hero_image = meta.get('hero_image', '')
            if not hero_image:
                title = meta.get('title', 'Untitled')
                print(f"  Topic image missing for '{title}'. Fetching from Unsplash...")
                blog_images_dir = os.path.join(STATIC_DIR, 'images', 'blog', market_id)
                os.makedirs(blog_images_dir, exist_ok=True)
                hero_image = fetch_unsplash_image(title, blog_images_dir)
                
                if not hero_image:
                    print(f"  Failed to fetch image for title. Trying market fallback for '{market_id}'...")
                    hero_image = fetch_unsplash_image(market_id, blog_images_dir)
                
                if hero_image:
                    print(f"  Successfully fetched image: {hero_image}")
                    
                    # Write back to markdown file to lock it in
                    try:
                        with open(md_file, 'r', encoding='utf-8') as f:
                            raw = f.read()
                        if raw.startswith('---'):
                            parts = raw.split('---', 2)
                            frontmatter = yaml.safe_load(parts[1]) or {}
                            frontmatter['hero_image'] = hero_image
                            new_frontmatter_str = yaml.dump(frontmatter, sort_keys=False)
                            new_raw = f"---\n{new_frontmatter_str}---{parts[2]}"
                            with open(md_file, 'w', encoding='utf-8') as f:
                                f.write(new_raw)
                            print(f"  Updated frontmatter in {md_file}")
                    except Exception as e:
                        print(f"  ⚠  Failed to update markdown file: {e}")

            # Extract referenced properties
            referenced_props = []
            booking_domain = config.get('brand', {}).get('hospitable_base', 'https://book.springlinestays.com')
            prop_urls = re.findall(fr'{re.escape(booking_domain)}/property/([a-zA-Z0-9-]+)', html_content)
            
            for prop_slug in prop_urls:
                for p in properties:
                    if prop_slug in p.get('booking_url', ''):
                        if p not in referenced_props:
                            referenced_props.append(p)
                        break

            desc = meta.get('description', '') or ''
            if desc and not (120 <= len(desc) <= 160):
                print(f"  Meta warning {slug}: description {len(desc)} chars (target 120-160)")
            html_content = process_post_html(html_content, slug)
            post = {
                'title': meta.get('title', 'Untitled'),
                'date': str(meta.get('date', '')),
                'updated': str(meta.get('updated', meta.get('date', ''))),
                'description': meta.get('description', ''),
                'hero_image': webp_variant(hero_image) if hero_image else hero_image,
                'referenced_properties': referenced_props,
                'thumbnail_url': webp_variant(hero_image) if hero_image else hero_image,
                'tags': meta.get('tags', []),
                'author': meta.get('author'),
                'faqs': meta.get('faqs', []),
                'market': market_id,
                'is_topic': market_id == 'property-management',
                'content': html_content,
                'reading_time': meta.get('reading_time', 5),
                'slug': slug,
                'url': f'/{market_id}/blog/{slug}',
            }
            posts.append(post)

    # Sort by date descending
    posts.sort(key=lambda p: p['date'], reverse=True)
    return posts


def find_related_posts(current_post, all_posts, max_count=3):
    """Related by shared title/tag tokens within market, newest as tiebreak."""
    stop = {'the','a','an','in','of','to','and','for','your','guide','ultimate','best','top'}
    def tokens(p):
        t = set(re.findall(r'[a-z0-9]+', (p['title'] + ' ' + ' '.join(map(str, p.get('tags') or []))).lower()))
        return t - stop
    cur = tokens(current_post)
    scored = []
    for p in all_posts:
        if p['market'] != current_post['market'] or p['slug'] == current_post['slug']:
            continue
        scored.append((len(cur & tokens(p)), p['date'], p))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [p for _, _, p in scored[:max_count]]


def pick_sidebar_property(market_id, properties):
    """Pick a property to show in the sidebar for a given market."""
    market_props = [p for p in properties if p['market'] == market_id and p.get('active')]
    if not market_props:
        # Fallback to any active property
        market_props = [p for p in properties if p.get('active')]
    if market_props:
        # Simple rotation based on current day
        idx = datetime.now().timetuple().tm_yday % len(market_props)
        return market_props[idx]
    return None


def verify_assets_and_links(all_posts, markets, properties, cleanup=None):
    """Return set of post urls quarantined for broken links/assets. Never blocks deploy.
    Also scans templates for known-broken link patterns."""
    print("Verifying assets and links...")
    cleanup = cleanup or {}
    valid_routes = {'/', '/blog/', '/contact/', '/faq/', '/property-management/', '/mentorship/',
                    '/owners/', '/owners/co-hosting/', '/owners/colorado-springs/',
                    '/owners/gainesville/', '/owners/panama-city-beach/',
                    '/owners/whidbey-island/', '/owners/revenue-estimate/', '/thank-you/', '/mentorship/checklist/', '/properties/'}
    for m in markets:
        valid_routes.add(f"/{m['id']}/")
        valid_routes.add(f"/{m['id']}/blog/")
    for p in properties:
        slug = PROPERTY_SLUGS.get(str(p.get('id')), str(p.get('id')))
        valid_routes.add(f"/properties/{slug}/")
    for p in all_posts:
        valid_routes.add(p['url'])
    for e in cleanup.values():
        valid_routes.add(e['target'])
    quarantined = set()
    for post in all_posts:
        errors = []
        for m in re.finditer(r'<img[^>]+src="([^"]+)"', post['content']):
            src = m.group(1)
            if src.startswith('/static/') and not src.endswith('.webp'):
                if not os.path.exists(os.path.join(BASE_DIR, src.lstrip('/'))):
                    errors.append(f"missing asset {src}")
        for m in re.finditer(r'<a[^>]+href="([^"]+)"', post['content']):
            href = m.group(1).split('#')[0].split('?')[0]
            if href.startswith('/') and not href.startswith('/static/') and href not in valid_routes:
                # pagination and redirect stubs are valid generated routes
                if '/page/' in href or href in cleanup or href + '.html' in cleanup or clean_url(href) in {clean_url(k) for k in cleanup}:
                    continue
                errors.append(f"broken internal link {href}")
        if errors:
            quarantined.add(post['url'])
            print(f"  QUARANTINE {post['slug']}: {'; '.join(errors[:3])}")
    # Template link patterns
    for tf in glob.glob(os.path.join(TEMPLATE_DIR, '*.html')):
        text = open(tf, encoding='utf-8').read()
        for pat in ('/blog/tag/', '/markets/'):
            if pat in text:
                print(f"  TEMPLATE WARNING {os.path.basename(tf)}: broken pattern {pat}")
    print(f"  Link gate: {len(quarantined)} quarantined, deploy continues")
    return quarantined


def build():
    """Main build function."""
    print("Loading configuration...")
    config = load_config()
    brand = config['brand']
    markets = config['markets']
    properties = config['properties']
    
    # Load reviews if available
    reviews_path = os.path.join(BASE_DIR, 'config', 'reviews.yaml')
    reviews = []
    if os.path.exists(reviews_path):
        with open(reviews_path, 'r', encoding='utf-8') as f:
            reviews = yaml.safe_load(f) or []

    # Alternate reviews from different properties to ensure diversity
    if reviews:
        from collections import defaultdict
        reviews_by_prop = defaultdict(list)
        for r in reviews:
            reviews_by_prop[r.get('property_name') or r.get('property_public_name')].append(r)
        
        alternated_reviews = []
        max_len = max(len(lst) for lst in reviews_by_prop.values()) if reviews_by_prop else 0
        for i in range(max_len):
            for prop in reviews_by_prop:
                if i < len(reviews_by_prop[prop]):
                    alternated_reviews.append(reviews_by_prop[prop][i])
        reviews = alternated_reviews

    # Enrich properties with images and reviews
    for p in properties:
        # 1. Images
        image_dir = p.get('image_dir')
        if image_dir:
            abs_image_dir = os.path.join(BASE_DIR, image_dir)
            if os.path.exists(abs_image_dir):
                images = glob.glob(os.path.join(abs_image_dir, '*.jpg'))
                # Convert to relative paths for web
                p['images'] = ['/' + os.path.relpath(img, BASE_DIR) for img in images]
            else:
                p['images'] = [p.get('image_url')] if p.get('image_url') else []
        else:
             p['images'] = [p.get('image_url')] if p.get('image_url') else []
             
        # 2. Reviews
        prop_reviews = []
        prop_name = p.get('name')
        prop_headline = p.get('headline')
        
        for r in reviews:
            r_prop_name = r.get('property_name')
            r_prop_public = r.get('property_public_name')
            
            if (prop_name and r_prop_name == prop_name) or (prop_headline and r_prop_public and r_prop_public.lower() == prop_headline.lower()):
                prop_reviews.append(r)
                
        p['reviews'] = prop_reviews
        
        if prop_reviews:
            ratings = [float(r.get('rating', 5)) for r in prop_reviews]
            p['aggregate_rating'] = {
                'rating_value': sum(ratings) / len(ratings),
                'review_count': len(ratings)
            }
        else:
            p['aggregate_rating'] = None

        p['slug'] = PROPERTY_SLUGS.get(str(p.get('id')), str(p.get('id')).replace('_','-'))
        p['page_url'] = f"/properties/{p['slug']}/"
        p['booking_url_utm'] = utm_url(p.get('booking_url',''), p['slug'])
        p['image_url'] = webp_variant(p.get('image_url','')) if p.get('image_url') else p.get('image_url')
        p['images'] = [webp_variant(i) if i and i.startswith('/static/') else i for i in p.get('images',[])]
        # 3. Generate JSON-LD for properties
        address_dict = {"@type": "PostalAddress"}
        if p.get('street_address'): address_dict["streetAddress"] = p['street_address']
        if p.get('address_locality'): address_dict["addressLocality"] = p['address_locality']
        if p.get('address_region'): address_dict["addressRegion"] = p['address_region']
        if p.get('postal_code'): address_dict["postalCode"] = p['postal_code']
        if p.get('address_country'): address_dict["addressCountry"] = p['address_country']
        
        # Fallback to full address if street_address is missing
        if "streetAddress" not in address_dict and p.get('address'):
            address_dict["streetAddress"] = p['address']

        json_ld = {
            "@type": "VacationRental",
            "additionalType": "http://www.productontology.org/id/Vacation_rental",
            "identifier": p.get('id'),
            "name": p.get('headline'),
            "url": p.get('booking_url'),
            "description": p.get('description', '').replace('\n', ' '),
            "image": [f"https://www.springlinestays.com{img}" for img in p.get('images', [])],
            "address": address_dict,
            "containsPlace": {
                "@type": "Accommodation",
                "additionalType": "EntirePlace",
                "numberOfBedrooms": p.get('bedrooms'),
                "numberOfBathroomsTotal": p.get('bathrooms'),
                "occupancy": {
                    "@type": "QuantitativeValue",
                    "value": p.get('guests')
                },
                "amenityFeature": [
                    {
                        "@type": "LocationFeatureSpecification",
                        "name": amenity,
                        "value": True
                    } for amenity in p.get('amenities', [])
                ]
            }
        }

        if p.get('aggregate_rating'):
            json_ld["aggregateRating"] = {
                "@type": "AggregateRating",
                "ratingValue": str(p['aggregate_rating']['rating_value']),
                "reviewCount": str(p['aggregate_rating']['review_count'])
            }

        if p.get('reviews'):
            json_ld["review"] = [
                {
                    "@type": "Review",
                    "author": {"@type": "Person", "name": r.get('author')},
                    "reviewBody": r.get('text'),
                    "datePublished": r.get('date')
                }
                for r in p['reviews']
            ]

        import json
        p['json_ld_str'] = json.dumps(json_ld, indent=2)

    # Create Jinja2 environment
    env = Environment(loader=FileSystemLoader(TEMPLATE_DIR))

    # Global template variables
    env.globals['brand'] = brand
    env.globals['markets'] = markets
    env.globals['current_year'] = datetime.now().year
    env.globals['site_url'] = 'https://www.springlinestays.com'

    urls = {'/': datetime.now().strftime('%Y-%m-%d')}
    def add_url(u, lastmod=None):
        urls[u] = lastmod or datetime.now().strftime('%Y-%m-%d')

    # Collect all posts
    print("Collecting blog posts...")
    all_posts = collect_posts(properties)
    print(f"  Found {len(all_posts)} posts")
    
    # Check for similar posts
    check_for_similar_posts(all_posts)

    cleanup = load_cleanup()
    print(f"  Cleanup batch 1: {len(cleanup)} merged/removed urls -> redirect stubs")
    all_posts = [p for p in all_posts if p['url'] not in cleanup and p['url'] + '.html' not in cleanup]
    print(f"  Indexable posts after cleanup: {len(all_posts)}")
    # Hero gate: every indexable post needs a unique hero image.
    # Duplicate heroes made the blog index show the same photo five times
    # (Whidbey seed, Dec 16 2026). Block the build instead of shipping it.
    hero_seen = {}
    hero_errors = []
    for p in all_posts:
        hero = (p.get('hero_image') or '').strip()
        if not hero:
            hero_errors.append(f"missing hero: {p['url']}")
        elif hero in hero_seen:
            hero_errors.append(f"duplicate hero {hero}: {hero_seen[hero]} and {p['url']}")
        else:
            hero_seen[hero] = p['url']
    if hero_errors:
        print("  Hero gate FAILED:")
        for e in hero_errors:
            print(f"    {e}")
        raise SystemExit(1)
    print(f"  Hero gate: {len(hero_seen)} unique heroes, 0 duplicates, 0 missing")
    # Verify assets and links (quarantine bad posts, never block deploy)
    quarantined = verify_assets_and_links(all_posts, markets, properties, cleanup)
    if quarantined:
        all_posts = [p for p in all_posts if p['url'] not in quarantined]
        print(f"  Posts after quarantine: {len(all_posts)}")

    # Clean and create output directory
    if os.path.exists(OUTPUT_DIR):
        shutil.rmtree(OUTPUT_DIR)
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # Copy static files
    if os.path.exists(STATIC_DIR):
        shutil.copytree(STATIC_DIR, os.path.join(OUTPUT_DIR, 'static'))
        # Copy robots.txt to root
        robots_src = os.path.join(STATIC_DIR, 'robots.txt')
        if os.path.exists(robots_src):
            shutil.copy(robots_src, os.path.join(OUTPUT_DIR, 'robots.txt'))
        print("Copied static files")
    build_webp_variants()


    def render_blog_index(base_url, posts_list, market, title, description):
        """Paginated blog index, 12 per page: base_url, base_url/page/2/, ..."""
        per_page = 12
        pages = max(1, math.ceil(len(posts_list) / per_page))
        tmpl = env.get_template('blog_index.html')
        for i in range(pages):
            chunk = posts_list[i*per_page:(i+1)*per_page]
            page_url = base_url if i == 0 else f"{base_url}page/{i+1}/"
            add_url(page_url)
            out_dir = os.path.join(OUTPUT_DIR, page_url.lstrip('/'))
            os.makedirs(out_dir, exist_ok=True)
            html = tmpl.render(
                page_title=title, page_description=description,
                market=market, posts=chunk, markets=markets,
                page_num=i+1, total_pages=pages, base_url=base_url,
                booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
                request_path=page_url,
            )
            with open(os.path.join(out_dir, 'index.html'), 'w', encoding='utf-8') as f:
                f.write(html)

    # ─── Build Homepage ───
    print("Building homepage...")
    home_template = env.get_template('home.html')
    home_html = home_template.render(
        page_title="Springline Stays — Scenic Retreats and Campus Comforts",
        page_description="Vacation rentals in Colorado Springs, Gainesville, and Panama City Beach. Book direct and save.",
        markets=markets,
        properties=[p for p in properties if p.get('active')],
        latest_posts=select_balanced_posts(all_posts, 6),
        reviews=reviews[:12],
        transparent_nav=True,
        booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
        request_path='/',
    )
    with open(os.path.join(OUTPUT_DIR, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(home_html)

    # ─── Build Contact Page ───
    print("Building contact page...")
    contact_template = env.get_template('contact.html')
    contact_dir = os.path.join(OUTPUT_DIR, 'contact')
    os.makedirs(contact_dir, exist_ok=True)
    add_url("/contact/")
    contact_html = contact_template.render(
        booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
        request_path='/contact/',
    )
    with open(os.path.join(contact_dir, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(contact_html)

    # ─── 404 Page (Cloudflare Pages serves /404.html with 404 status) ───
    print("Building 404 page...")
    notfound_html = env.get_template('404.html').render(
        booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
        request_path='/404.html',
    )
    with open(os.path.join(OUTPUT_DIR, '404.html'), 'w', encoding='utf-8') as f:
        f.write(notfound_html)

    # ─── Build Property Management Page ───
    print("Building property management page...")
    pm_template = env.get_template('property_management.html')
    pm_dir = os.path.join(OUTPUT_DIR, 'property-management')
    os.makedirs(pm_dir, exist_ok=True)
    add_url("/property-management/")
    
    # Load property management config
    pm_config_path = os.path.join(os.path.dirname(CONFIG_PATH), 'property_management.yaml')
    pm_data = {}
    if os.path.exists(pm_config_path):
        with open(pm_config_path, 'r', encoding='utf-8') as f:
            pm_data = yaml.safe_load(f) or {}
            
    # Filter posts for property management
    pm_posts = [p for p in all_posts if p.get('market') == 'property-management']
            
    pm_html = pm_template.render(
        booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
        request_path='/property-management/',
        posts=pm_posts,
        **pm_data
    )
    with open(os.path.join(pm_dir, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(pm_html)

    # ─── Build Mentorship Page ───
    print("Building mentorship page...")
    mentorship_template = env.get_template('mentorship.html')
    mentorship_dir = os.path.join(OUTPUT_DIR, 'mentorship')
    os.makedirs(mentorship_dir, exist_ok=True)
    add_url("/mentorship/")

    mentorship_config_path = os.path.join(os.path.dirname(CONFIG_PATH), 'mentorship.yaml')
    mentorship_data = {}
    if os.path.exists(mentorship_config_path):
        with open(mentorship_config_path, 'r', encoding='utf-8') as f:
            mentorship_data = yaml.safe_load(f) or {}

    mentorship_html = mentorship_template.render(
        booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
        request_path='/mentorship/',
        **mentorship_data
    )
    with open(os.path.join(mentorship_dir, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(mentorship_html)

    # ─── Build Owners Pages (hub, co-hosting, markets, revenue estimate) ───
    print("Building owners pages...")
    owners_template = env.get_template('owners.html')
    owners_config_path = os.path.join(os.path.dirname(CONFIG_PATH), 'owners.yaml')
    owners_data = {}
    if os.path.exists(owners_config_path):
        with open(owners_config_path, 'r', encoding='utf-8') as f:
            owners_data = yaml.safe_load(f) or {}
    for page in owners_data.get('pages', []):
        slug = page.get('slug', '')
        route = f"/owners/{slug}/" if slug else "/owners/"
        add_url(route)
        page_dir = os.path.join(OUTPUT_DIR, route.strip('/'))
        os.makedirs(page_dir, exist_ok=True)
        owners_html = owners_template.render(
            booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
            request_path=route,
            page=page,
            proof=owners_data.get('proof', []),
            fees=owners_data.get('fees', []),
            disclaimer=owners_data.get('disclaimer', ''),
        )
        with open(os.path.join(page_dir, 'index.html'), 'w', encoding='utf-8') as f:
            f.write(owners_html)
        print(f"  Built {route}")

    # Thank-you + mentorship checklist lead magnet
    for route, tmpl in [('/thank-you/', 'thank_you.html'), ('/mentorship/checklist/', 'checklist.html')]:
        add_url(route)
        d = os.path.join(OUTPUT_DIR, route.strip('/')); os.makedirs(d, exist_ok=True)
        html = env.get_template(tmpl).render(request_path=route, booking_domain=utm_url(brand.get('hospitable_base','#'),'checklist'))
        open(os.path.join(d,'index.html'),'w',encoding='utf-8').write(html)
        print(f"  Built {route}")

    # ─── Build Topic Blog Posts (Non-Market Categories) ───
    all_market_ids = set(p['market'] for p in all_posts)
    config_market_ids = set(m['id'] for m in markets)
    topics = all_market_ids - config_market_ids
    
    post_template = env.get_template('blog_post.html')
    
    for topic_id in topics:
        topic_posts = [p for p in all_posts if p.get('market') == topic_id]
        if not topic_posts:
            continue
            
        print(f"Building blog posts for topic: {topic_id}...")
        topic_dir = os.path.join(OUTPUT_DIR, topic_id)
        topic_blog_dir = os.path.join(topic_dir, 'blog')
        os.makedirs(topic_blog_dir, exist_ok=True)
        
        topic_name = topic_id.replace('-', ' ').title()
        synthetic_market = {'id': topic_id, 'name': topic_name}

        # Topic hub + blog index: post breadcrumbs/tags link to
        # /{topic}/ and /{topic}/blog/; both must exist (audit Dec 17:
        # /travel-tips/, /travel-tips/blog/, /property-management/blog/ 404).
        render_blog_index(f"/{topic_id}/blog/", topic_posts, synthetic_market,
            f"Blog — {topic_name} — Springline Stays",
            f"{topic_name} guides and tips from Springline Stays.")
        if topic_id != 'property-management':
            render_blog_index(f"/{topic_id}/", topic_posts, synthetic_market,
                f"{topic_name} — Springline Stays",
                f"{topic_name} guides and tips from Springline Stays.")
        
        for post in topic_posts:
            print(f"  Building {topic_id} post: {post['slug']}...")
            
            sidebar_properties = [p for p in properties if p.get('active')]
            related_posts = find_related_posts(post, all_posts)
            
            add_url(post['url'], post.get('updated') or post.get('date'))
            post_html = post_template.render(
                page_title=f"{post['title']} — Springline Stays",
                page_description=post['description'],
                post=post,
                market=synthetic_market,
                sidebar_properties=sidebar_properties,
                related_posts=related_posts,
                booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
                request_path=post['url'],
            )
            
            post_path = os.path.join(topic_blog_dir, f"{post['slug']}.html")
            with open(post_path, 'w', encoding='utf-8') as f:
                f.write(post_html)

    # ─── Build FAQ Page ───
    print("Building FAQ page...")
    faq_template = env.get_template('faq.html')
    faq_dir = os.path.join(OUTPUT_DIR, 'faq')
    os.makedirs(faq_dir, exist_ok=True)
    add_url("/faq/")
    faq_html = faq_template.render(
        booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
        request_path='/faq/',
    )
    with open(os.path.join(faq_dir, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(faq_html)

    # ─── Build Market Pages ───
    for market in markets:
        market_id = market['id']
        if market_id == 'property-management':
            continue
        print(f"Building market page: {market_id}...")

        market_dir = os.path.join(OUTPUT_DIR, market_id)
        os.makedirs(market_dir, exist_ok=True)

        market_properties = [p for p in properties if p['market'] == market_id and p.get('active')]
        market_posts = [p for p in all_posts if p['market'] == market_id]
        
        # Collect reviews for this market
        market_reviews = []
        for p in market_properties:
            if p.get('reviews'):
                market_reviews.extend(p['reviews'])

        hub_template = env.get_template('location_hub.html')
        add_url(f"/{market_id}/")
        hub_html = hub_template.render(
            page_title=f"{market['name']}, {market['state']} — Springline Stays",
            page_description=market['hero_description'],
            market=market,
            market_properties=market_properties,
            market_posts=market_posts[:9],
            market_reviews=market_reviews[:6],  # Limit to 6 reviews for display
            booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
            request_path=f'/{market_id}/',
        )
        with open(os.path.join(market_dir, 'index.html'), 'w', encoding='utf-8') as f:
            f.write(hub_html)

        # ─── Build Blog Index for Market ───
        blog_dir = os.path.join(market_dir, 'blog')
        os.makedirs(blog_dir, exist_ok=True)

        render_blog_index(f"/{market_id}/blog/", market_posts, market,
            f"Blog — {market['name']} — Springline Stays",
            f"Travel guides, tips, and things to do in {market['name']}, {market['state']}.")

        # ─── Build Individual Blog Posts ───
        post_template = env.get_template('blog_post.html')
        for post in market_posts:
            print(f"  Building post: {post['slug']}...")

            sidebar_properties = [p for p in properties if p.get('market') == market_id and p.get('active')]
            if not sidebar_properties:
                sidebar_properties = [p for p in properties if p.get('active')]
            related_posts = find_related_posts(post, all_posts)

            add_url(post['url'], post.get('updated') or post.get('date'))
            post_html = post_template.render(
                page_title=f"{post['title']} — Springline Stays",
                page_description=post['description'],
                post=post,
                market=market,
                sidebar_properties=sidebar_properties,
                related_posts=related_posts,
                booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
                request_path=post['url'],
            )

            post_path = os.path.join(blog_dir, f"{post['slug']}.html")
            with open(post_path, 'w', encoding='utf-8') as f:
                f.write(post_html)

    # ─── Build All-Posts Blog Index ───
    print("Building main blog index...")
    blog_all_dir = os.path.join(OUTPUT_DIR, 'blog')
    os.makedirs(blog_all_dir, exist_ok=True)

    render_blog_index('/blog/', all_posts, None,
        "Blog — Springline Stays",
        "Travel guides, tips, and things to do near our vacation rentals.")

    # ─── Property Pages ───
    print("Building property pages...")
    prop_template = env.get_template('property.html')
    market_by_id = {m['id']: m for m in markets}
    for prop in [p for p in properties if p.get('active')]:
        prop_dir = os.path.join(OUTPUT_DIR, 'properties', prop['slug'])
        os.makedirs(prop_dir, exist_ok=True)
        add_url(prop['page_url'])
        market = market_by_id.get(prop['market'])
        winner_posts = [p for p in all_posts if p['market'] == prop['market']][:3]
        html = prop_template.render(
            page_title=f"{prop['headline']} — {market['name'] if market else ''} — Springline Stays",
            page_description=(prop.get('description') or '').replace('\n',' ')[:155],
            property=prop, market=market, winner_posts=winner_posts,
            booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
            request_path=prop['page_url'],
        )
        with open(os.path.join(prop_dir, 'index.html'), 'w', encoding='utf-8') as f:
            f.write(html)

    # ─── Properties Index ───
    print("Building properties index...")
    add_url("/properties/")
    props_dir = os.path.join(OUTPUT_DIR, 'properties')
    os.makedirs(props_dir, exist_ok=True)
    props_html = env.get_template('properties.html').render(
        page_title="Our Properties — Vacation Rentals — Springline Stays",
        page_description="All 7 Springline Stays vacation rentals in Colorado Springs, Gainesville, Panama City Beach, and Whidbey Island. Book direct and skip the Airbnb service fee.",
        markets=markets,
        properties=[p for p in properties if p.get('active')],
        booking_domain=utm_url(brand.get('hospitable_base', '#'), 'site-nav'),
        request_path='/properties/',
    )
    with open(os.path.join(props_dir, 'index.html'), 'w', encoding='utf-8') as f:
        f.write(props_html)

    # ─── Redirects: Cloudflare _redirects (301, one hop to clean target) ───
    # No stub files: a static file at the old .html path shadows the CF rule.
    print(f"Building _redirects for {len(cleanup)} merged/removed + {len(all_posts)} kept .html urls...")
    with open(os.path.join(OUTPUT_DIR, '_redirects'), 'w', encoding='utf-8') as f:
        for entry in cleanup.values():
            f.write(f"{entry['url']} {entry['target']} 301\n")
            clean_src = clean_url(entry['url'])
            if clean_src != entry['url']:
                f.write(f"{clean_src} {entry['target']} 301\n")
        for post in all_posts:
            f.write(f"{post['url']}.html {post['url']} 301\n")

    # ─── Build Sitemap ───
    print("Building sitemap.xml...")
    generate_sitemap(urls, os.path.join(OUTPUT_DIR, 'sitemap.xml'))

    print(f"\n✅ Build complete! {len(all_posts)} posts generated.")
    print(f"   Output: {OUTPUT_DIR}/")


def generate_sitemap(urls, output_path):
    """urls: dict url -> lastmod (frontmatter updated/date for posts)."""
    if isinstance(urls, list):
        urls = {u: datetime.now().strftime('%Y-%m-%d') for u in urls}
    xml = ['<?xml version="1.0" encoding="UTF-8"?>']
    xml.append('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">')
    for url, lastmod in urls.items():
        full_url = f"https://www.springlinestays.com{url}"
        if url == '/':
            priority = '1.0'
        elif url.startswith('/properties/'):
            priority = '0.9'
        elif url == '/blog/' or re.match(r'^/[a-zA-Z0-9-]+/blog/$', url):
            priority = '0.8'
        elif '/page/' in url:
            priority = '0.5'
        elif re.match(r'^/[a-zA-Z0-9-]+/$', url) and url not in ['/faq/', '/contact/']:
            priority = '0.9'
        else:
            priority = '0.7'
        xml.append('  <url>')
        xml.append(f'    <loc>{full_url}</loc>')
        xml.append(f'    <lastmod>{lastmod}</lastmod>')
        xml.append(f'    <priority>{priority}</priority>')
        xml.append('  </url>')
    xml.append('</urlset>')
    with open(output_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(xml))


if __name__ == '__main__':
    build()
