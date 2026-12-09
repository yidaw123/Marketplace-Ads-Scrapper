import json
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import List, Dict, Any, Optional

from database import (
    get_connection,
    get_existing_ids,
    get_all_existing_ids,
    get_all_creator_ids,
    touch_seen_posts,
    get_setting,
    upsert_post,
    upsert_creator,
    mark_missing_posts_deleted,
    DEFAULT_REGIONS,
    DEFAULT_NATIONAL_SUBREDDITS,
    DEFAULT_SEARCH_KEYWORDS,
)
from classifier import classify_post_rules, classify_creator, enrich_posts_with_llm
from scrapers import (
    scrape_craigslist_region,
    scrape_reddit_city_subreddits,
    scrape_reddit_national_subreddits,
    scrape_kijiji_canada,
    scrape_diy_stackexchange,
    scrape_51ca_services,
    scrape_bark_services,
    scrape_diy_creators,
)
from scrapers.creators_scraper import has_adult_or_onlyfans_signal, is_verified_diy_creator


def run_scrape_pipeline(
    platforms: Optional[List[str]] = None,
    region_ids: Optional[List[str]] = None,
    include_national_reddit: bool = True,
    fetch_cl_details: bool = True,
) -> Dict[str, Any]:
    """
    Executes a concurrent multi-platform scrape across Reddit, Craigslist, Kijiji, DIY StackExchange, 51.ca, and Bark.com,
    applies the 2-stage Hybrid Intent & Service Categorization Engine,
    and saves leads to SQLite.
    """
    if not platforms:
        platforms = ["reddit", "craigslist", "kijiji", "stackexchange", "51ca", "bark"]

    all_regions = get_setting("regions", DEFAULT_REGIONS)
    if region_ids:
        active_regions = [r for r in all_regions if r["id"] in region_ids]
    else:
        active_regions = [r for r in all_regions if r.get("enabled", True)]

    national_subs = get_setting("national_subreddits", DEFAULT_NATIONAL_SUBREDDITS)
    keywords = get_setting("search_keywords", DEFAULT_SEARCH_KEYWORDS)
    llm_config = get_setting("llm_config", {})

    started_at = datetime.now(timezone.utc).isoformat()
    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO scrape_runs (started_at, platforms, regions, status)
        VALUES (?, ?, ?, ?)
        """,
        (
            started_at,
            ", ".join(platforms),
            ", ".join(r["name"] for r in active_regions),
            "running",
        ),
    )
    run_id = cur.lastrowid
    conn.commit()
    conn.close()

    raw_posts: List[Dict[str, Any]] = []
    logs: List[str] = []
    known_ids = get_all_existing_ids()

    with ThreadPoolExecutor(max_workers=12) as executor:
        future_map = {}

        if "craigslist" in platforms:
            for reg in active_regions:
                fut = executor.submit(
                    scrape_craigslist_region,
                    reg["craigslist_subdomain"],
                    reg["name"],
                    keywords,
                    15,
                    fetch_cl_details,
                    20,
                    reg.get("country", "Canada"),
                    reg.get("province", ""),
                    known_ids,
                )
                future_map[fut] = f"Craigslist ({reg['name']})"

        if "reddit" in platforms:
            for reg in active_regions:
                if reg.get("subreddits"):
                    fut = executor.submit(
                        scrape_reddit_city_subreddits,
                        reg["subreddits"],
                        reg["name"],
                        keywords,
                        10,
                        reg.get("country", "Canada"),
                        reg.get("province", ""),
                    )
                    future_map[fut] = f"Reddit Local ({reg['name']})"

            if include_national_reddit and national_subs:
                fut = executor.submit(
                    scrape_reddit_national_subreddits,
                    national_subs,
                    18,
                )
                future_map[fut] = "Reddit National DIY/Home Subreddits"

        if "kijiji" in platforms:
            fut = executor.submit(scrape_kijiji_canada, keywords, 20)
            future_map[fut] = "Kijiji Canada (Wanted & Services)"

        if "stackexchange" in platforms:
            fut = executor.submit(scrape_diy_stackexchange, 35)
            future_map[fut] = "DIY Stack Exchange"

        if "51ca" in platforms:
            fut = executor.submit(scrape_51ca_services, 6, True, known_ids)
            future_map[fut] = "51.ca Chinese Yellow Pages (Translated)"

        if "bark" in platforms:
            fut = executor.submit(scrape_bark_services, active_regions, 5, True, known_ids)
            future_map[fut] = "Bark.com (Local Pros)"

        for fut in as_completed(future_map):
            label = future_map[fut]
            try:
                batch = fut.result()
                raw_posts.extend(batch)
                logs.append(f"{label}: fetched {len(batch)} posts")
            except Exception as exc:
                logs.append(f"{label}: error ({exc})")

    # De-duplicate (the same Reddit post can come back from both local and national searches)
    deduped: Dict[str, Dict[str, Any]] = {}
    for p in raw_posts:
        deduped.setdefault(p["external_id"], p)
    raw_posts = list(deduped.values())

    already_stored_stubs = [p for p in raw_posts if p.get("_already_stored")]
    active_raw_posts = [p for p in raw_posts if not p.get("_already_stored")]
    existing_ids = get_existing_ids([p["external_id"] for p in active_raw_posts])

    # Stage 1: Hybrid Rule & Keyword Scoring Classification
    classified_posts = [classify_post_rules(p) for p in active_raw_posts]

    # Stage 2: Optional LLM Enrichment (Gemini / OpenAI) — only for posts we haven't seen before,
    # so repeated scrapes don't re-pay for the same posts.
    new_posts = [p for p in classified_posts if p["external_id"] not in existing_ids]
    seen_posts = [p for p in classified_posts if p["external_id"] in existing_ids]
    new_posts = enrich_posts_with_llm(new_posts, llm_config=llm_config)
    classified_posts = new_posts + seen_posts

    new_stored = 0
    demand_leads = 0
    for p in classified_posts:
        # Don't store brand-new noise, but DO update existing rows so stale labels get corrected
        if p.get("intent_type") == "irrelevant" and p["external_id"] not in existing_ids:
            continue
        is_new = upsert_post(p)
        if is_new:
            new_stored += 1
        if p.get("intent_type") in ("customer_hiring", "diy_help_needed"):
            demand_leads += 1

    finished_at = datetime.now(timezone.utc).isoformat()
    if already_stored_stubs:
        touch_seen_posts([p["external_id"] for p in already_stored_stubs], finished_at)
    deleted_detected = mark_missing_posts_deleted(raw_posts, finished_at)
    reclassified_total = reclassify_all_posts_batch()
    logs.append(f"Auto-reclassified {reclassified_total} stored posts with latest rules")

    conn = get_connection()
    cur = conn.cursor()
    cur.execute(
        """
        UPDATE scrape_runs SET
            finished_at = ?,
            total_fetched = ?,
            new_stored = ?,
            demand_leads_found = ?,
            status = ?,
            log_summary = ?
        WHERE id = ?
        """,
        (
            finished_at,
            len(raw_posts),
            new_stored,
            demand_leads,
            "completed",
            " | ".join(logs),
            run_id,
        ),
    )
    conn.commit()
    conn.close()

    return {
        "run_id": run_id,
        "total_fetched": len(raw_posts),
        "new_stored": new_stored,
        "demand_leads_found": demand_leads,
        "deleted_detected": deleted_detected,
        "reclassified_total": reclassified_total,
        "logs": logs,
    }


def reclassify_all_posts_batch() -> int:
    """
    Re-apply current rule classification, contact extraction, task sub-service, and pricing
    benchmarks across all stored posts in a single fast SQLite transaction (without re-billing
    paid LLM APIs on old posts, and preserving prior LLM intent tags when present).
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT * FROM posts")
    all_rows = [dict(r) for r in cur.fetchall()]
    if not all_rows:
        conn.close()
        return 0

    rule_updates = []
    llm_aux_updates = []
    for row in all_rows:
        updated = classify_post_rules(dict(row))
        sec_json = (
            json.dumps(updated.get("secondary_categories", []))
            if isinstance(updated.get("secondary_categories"), list)
            else str(updated.get("secondary_categories", "[]"))
        )
        if str(row.get("classified_by") or "").endswith("_llm"):
            llm_aux_updates.append(
                (
                    updated.get("sub_service", ""),
                    updated.get("contact_name", ""),
                    updated.get("phone", ""),
                    updated.get("email", ""),
                    updated.get("website", ""),
                    updated.get("price_mention", ""),
                    float(updated.get("price_value") or 0.0),
                    updated.get("price_type", ""),
                    row["external_id"],
                )
            )
        else:
            rule_updates.append(
                (
                    updated.get("intent_type", "diy_help_needed"),
                    int(updated.get("intent_score") or 50),
                    updated.get("primary_category", "General Handyman & Odd Jobs"),
                    updated.get("sub_service", ""),
                    sec_json,
                    updated.get("urgency", "medium"),
                    updated.get("diy_difficulty", "moderate"),
                    updated.get("extracted_pain_point", ""),
                    updated.get("marketing_angle", ""),
                    updated.get("contact_name", ""),
                    updated.get("phone", ""),
                    updated.get("email", ""),
                    updated.get("website", ""),
                    updated.get("price_mention", ""),
                    float(updated.get("price_value") or 0.0),
                    updated.get("price_type", ""),
                    row["external_id"],
                )
            )

    if rule_updates:
        cur.executemany(
            """
            UPDATE posts SET
                intent_type = ?,
                intent_score = ?,
                primary_category = ?,
                sub_service = ?,
                secondary_categories = ?,
                urgency = ?,
                diy_difficulty = ?,
                extracted_pain_point = ?,
                marketing_angle = ?,
                contact_name = ?,
                phone = ?,
                email = ?,
                website = ?,
                price_mention = ?,
                price_value = ?,
                price_type = ?
            WHERE external_id = ?
            """,
            rule_updates,
        )
    if llm_aux_updates:
        cur.executemany(
            """
            UPDATE posts SET
                sub_service = ?,
                contact_name = ?,
                phone = ?,
                email = ?,
                website = ?,
                price_mention = ?,
                price_value = ?,
                price_type = ?
            WHERE external_id = ?
            """,
            llm_aux_updates,
        )
    conn.commit()
    conn.close()
    return len(all_rows)


def reclassify_all_creators_batch() -> Dict[str, int]:
    """
    Re-verify and re-classify all stored Affiliate Creators in a single SQLite transaction
    so backend verification or trade/task category rule updates immediately reflect across
    all stored creators (pruning any row that violates current verification rules).
    """
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT * FROM creators")
    all_rows = [dict(r) for r in cur.fetchall()]
    if not all_rows:
        conn.close()
        return {"reclassified": 0, "pruned": 0}

    to_delete = []
    to_update = []
    for row in all_rows:
        social_urls = [
            row.get(k, "")
            for k in (
                "profile_url", "website", "youtube_url", "instagram_url", "tiktok_url",
                "facebook_url", "x_url", "bluesky_url", "pinterest_url",
                "threads_url", "linkedin_url", "reddit_url", "amazon_store_url",
            )
            if row.get(k)
        ]
        if has_adult_or_onlyfans_signal(
            text=f"{row.get('name', '')} {row.get('handle', '')} {row.get('bio', '')} {row.get('business_email', '')}",
            urls=social_urls,
        ) or not is_verified_diy_creator(
            name=row.get("name", ""),
            handle=row.get("handle", ""),
            bio=row.get("bio", ""),
            platform=row.get("primary_platform", "youtube"),
            website=row.get("website", ""),
            social_urls=social_urls,
            followers_count=int(row.get("audience_count") or 0),
        ):
            to_delete.append((row["creator_id"],))
            continue

        updated = classify_creator(dict(row))
        sec_json = (
            json.dumps(updated.get("secondary_categories", []))
            if isinstance(updated.get("secondary_categories"), list)
            else str(updated.get("secondary_categories", "[]"))
        )
        country_val = (updated.get("country") or "").strip()
        prov_val = (updated.get("province_state") or "").strip() if country_val in ("United States", "Canada") else ""
        city_val = (updated.get("city") or "").strip() if country_val in ("United States", "Canada") else ""
        to_update.append(
            (
                country_val,
                prov_val,
                city_val,
                int(updated.get("audience_count") or 0),
                updated.get("audience_tier", "micro"),
                updated.get("primary_category", "General Handyman & Odd Jobs"),
                updated.get("sub_service", ""),
                sec_json,
                row["creator_id"],
            )
        )

    if to_delete:
        cur.executemany("DELETE FROM creators WHERE creator_id = ?", to_delete)
    if to_update:
        cur.executemany(
            """
            UPDATE creators SET
                country = ?,
                province_state = ?,
                city = ?,
                audience_count = ?,
                audience_tier = ?,
                primary_category = ?,
                sub_service = ?,
                secondary_categories = ?
            WHERE creator_id = ?
            """,
            to_update,
        )
    conn.commit()
    conn.close()
    return {"reclassified": len(to_update), "pruned": len(to_delete)}


def run_creators_scrape_pipeline(max_new_profiles: int = 85) -> Dict[str, Any]:
    """
    Discovers DIY & home-improvement creators across YouTube and Bluesky, deep-crawls
    Linktree/bio hubs, recent video descriptions, and website contact/about/partnership
    pages to extract verified business emails and cross-platform links (Instagram,
    TikTok, Facebook, X/Twitter, Pinterest, Threads, LinkedIn, Reddit, Amazon Shop),
    then stores results in SQLite.
    """
    known_creator_ids = get_all_creator_ids()
    raw_creators = scrape_diy_creators(
        existing_ids=known_creator_ids,
        max_new_profiles=max_new_profiles,
    )

    new_stored = 0
    with_email = 0
    rejected_guard = 0
    for c in raw_creators:
        social_urls = [
            c.get(k, "")
            for k in (
                "profile_url", "website", "youtube_url", "instagram_url", "tiktok_url",
                "facebook_url", "x_url", "bluesky_url", "pinterest_url",
                "threads_url", "linkedin_url", "reddit_url", "amazon_store_url",
            )
            if c.get(k)
        ]
        if has_adult_or_onlyfans_signal(
            text=f"{c.get('name', '')} {c.get('handle', '')} {c.get('bio', '')} {c.get('business_email', '')}",
            urls=social_urls,
        ):
            rejected_guard += 1
            continue
        if not is_verified_diy_creator(
            name=c.get("name", ""),
            handle=c.get("handle", ""),
            bio=c.get("bio", ""),
            platform=c.get("primary_platform", "youtube"),
            website=c.get("website", ""),
            social_urls=social_urls,
            recent_content_items=c.get("_recent_items"),
            followers_count=int(c.get("audience_count") or 0),
        ):
            rejected_guard += 1
            continue
        classified = classify_creator(c)
        if upsert_creator(classified):
            new_stored += 1
        if classified.get("business_email"):
            with_email += 1

    reclass_stats = reclassify_all_creators_batch()

    return {
        "total_fetched": len(raw_creators),
        "new_stored": new_stored,
        "with_email": with_email,
        "rejected_guard": rejected_guard,
        "reclassified_total": reclass_stats["reclassified"],
        "pruned_legacy": reclass_stats["pruned"],
        "logs": [
            f"Scraped {len(raw_creators)} verified DIY creators ({new_stored} new, {with_email} with business email; "
            f"auto-reclassified {reclass_stats['reclassified']} total creators)"
        ],
    }
