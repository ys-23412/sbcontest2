import csv
import platform
import traceback
from datetime import date, datetime
import json
import pandas as pd
from dateutil.relativedelta import relativedelta
import os
from typing import Dict, List
from zoneinfo import ZoneInfo
import dateparser
import requests
import unidecode
import re
from collections import Counter
from lib.discord import send_discord_embed, send_discord_message
from lib.step_summary import append_summary_section, status_badge
from lib.utils import dash_pattern, unrelated_phrases, unrelated_commodities, unrelated_organizations, \
load_city_mapping, find_bcbid_city_match
from lib.timing import filter_tenders_by_last_run
from mappers import _map_tender_type_to_stage
from process_project_data import get_latest_issue, get_project_type_id, set_entry_issue_id




def _map_bcbid_tender_entry(tender_record: dict, params: dict, city_mapping: dict) -> dict:
    """
    Maps a single tender data record from BC Bid's system to the required API structure.
    """
    entry = {}
    ys_body = {}

    ys_component_id = os.getenv('YS_COMPONENTID', 10)
    hide_tiny_url_str = params.get('hide_tiny_url', False)
    hide_tiny_url = str(hide_tiny_url_str).lower() == 'true'

    opp_id = str(tender_record.get('Opportunity ID', ''))
    # 1. Map top-level 'entry' fields
    description: str = tender_record.get('Opportunity Description', '')
    # 1. Remove the ID if it's at the start
    if description.startswith(opp_id):
        description = description[len(opp_id):]
    try:
        description = unidecode(description)
    except Exception as e:
        pass

    entry['ys_description'] = description[:97].replace("'", "''")

    entry['ys_permit'] = tender_record.get('Opportunity ID', '')
    entry['ys_component'] = int(ys_component_id)

    # Dates
    issue_date_str = tender_record.get('Issue Date and Time (Pacific Time)')
    if issue_date_str:
        parsed_open_date = dateparser.parse(issue_date_str)
        if parsed_open_date:
            entry['ys_date'] = parsed_open_date.strftime('%Y-%m-%d')

    # Get City Location using the helper logic
    scraped_city = tender_record.get('City')
    if scraped_city and str(scraped_city).lower() != "nan":
        matched_city = scraped_city
    else:
        # Fallback to the original matching function if deep scan column is empty
        matched_city = find_bcbid_city_match(tender_record, city_mapping)
    entry['city_name'] = matched_city
    entry['ys_address'] = matched_city

    # 2. Map 'ys_body' fields
    ys_body['ys_project'] = re.sub(dash_pattern, '-', description).replace('–', '-')

    # we want to adjust to split
    # cap to 90 characters
    ys_body['ys_project'] = ys_body['ys_project'][:97]
    try:
        ys_body['ys_project'] = unidecode(ys_body.get('ys_project', ''))
    except:
        pass
        
    ys_body['ys_sector'] = 'Public'
    ys_body['ys_reference'] = entry['ys_permit']
    
    # Authority (Fallback to 'Issued for' if 'Issued by' is missing)
    org_by = str(tender_record.get('Organization (Issued by)', '')).strip()
    org_for = str(tender_record.get('Organization (Issued for)', '')).strip()
    ys_body['ys_tender_authority'] = org_by if org_by else org_for
    ys_body['ys_documents_drawings_link'] = tender_record.get('Opportunity Url', '')

    tender_type = tender_record.get('Type', '')
    # Stage
    ys_body['ys_stage'] = _map_tender_type_to_stage(tender_type)

    # we are scrapping the new issue dates so it should default to Request for Proposal
    if ys_body['ys_stage'] == tender_type:
        ys_body['ys_stage'] = 'Request for Proposals'
    # if not stage, we can default the bcbid entries to
    # Build Enquiries
    # enquiries_info = []
    # --- Updated Enquiries Logic ---
    scraped_name = tender_record.get('Name', '')
    scraped_email = tender_record.get('Email', '')
    scraped_phone = tender_record.get('Phone', '')

    # Check if we have contact info from the deep scan
    if scraped_email and str(scraped_email).lower() != "nan":
        contact_parts = []
        if scraped_name and str(scraped_name).lower() != "nan":
            contact_parts.append(scraped_name)
        contact_parts.append(scraped_email)
        if scraped_phone and str(scraped_phone).lower() != "nan":
            contact_parts.append(f"Ph: {scraped_phone}")
        
        ys_body['ys_enquiries'] = " ".join(contact_parts)
    # Fallback to existing Issued For logic if no email found
    elif org_for and org_for != org_by:
        # if we have 'nan' or '' we don't want to add it, just use blank string
        if org_for == "nan" or org_for == "":
            ys_body['ys_enquiries'] = f"Issued For"
        else:
            ys_body['ys_enquiries'] = f"Issued For: {org_for}"
    
    # Extra Info for description
    # ys_body['ys_description_full'] = f"Commodities: {tender_record.get('Commodities', 'N/A')}"
    is_windows = platform.system() == "Windows"
    # Parse Closing date
    closing_date_str = tender_record.get('Closing Date and Time (Pacific Time)')
    if closing_date_str:
        parsed_date_close = dateparser.parse(closing_date_str)
        if parsed_date_close:
            if is_windows:
                # Use '#' for Windows
                fmt = "%#m/%#d/%Y - %#I %p"
            else:
                # Use '-' for Linux/macOS
                fmt = "%-m/%-d/%Y - %-I %p"
            
            ys_body['ys_closing'] = parsed_date_close.strftime(fmt)
            
            review_date_obj = parsed_date_close.date() + relativedelta(months=+1)
            entry['review_date'] = review_date_obj.strftime("%Y-%m-%d")

    # Fallback review date
    if 'review_date' not in entry:
        entry['review_date'] = (date.today() + relativedelta(months=+1)).strftime("%Y-%m-%d")
        
    entry['project_step_id'] = 1001

    fmt_date = date.today().strftime("%B %d/%y")
    ys_body['ys_no_tiny_urls'] = hide_tiny_url
    ys_body['ys_internal_note'] = f"LA - {fmt_date} AUTOBOT"
    
    entry['ys_body'] = ys_body

    return {'entry': entry}

def filter_bcbid_tenders(tender_records: List[Dict]) -> List[Dict]:
    """
    Filters out unrelated BC Bid tender records based on keywords, 
    commodities, and excluded organizations.
    """
    print(f"⚙️ Starting processing for {len(tender_records)} BC Bid tender records...")

    # Filter by Execution Window
    tender_records = filter_tenders_by_last_run(tender_records)
    
    # Pre-process keywords for filtering
    unrelated_phrases_lower = [phrase.lower() for phrase in unrelated_phrases]
    unrelated_commodities_lower = [comm.lower() for comm in unrelated_commodities]
    unrelated_organizations_lower = [org.lower() for org in unrelated_organizations]
    
    filtered_tender_records = []
    excluded_records = []  # <--- ADD THIS
    for record in tender_records:
        # Safely get the description and normalize to lowercase
        description = record.get('Opportunity Description', '').lower()
        org_issued_by = str(record.get('Organization (Issued by)', '')).lower()
        
        # 1. Get raw commodity string
        raw_commodity = record.get('Commodities', '') 
        
        # 2. Split on the boundary between a lowercase letter and an uppercase letter
        split_commodities = re.split(r'(?<=[a-z])(?=[A-Z])', raw_commodity)
        
        # 3. Convert the split list to lowercase for matching
        split_commodities_lower = [comm.lower() for comm in split_commodities]

        # Check conditions
        is_unrelated_desc = any(phrase in description for phrase in unrelated_phrases_lower)
        is_unrelated_comm = any(comm in unrelated_commodities_lower for comm in split_commodities_lower)
        # Check if excluded org is in either the issuing field OR the description
        is_unrelated_org = any(
            org in org_issued_by or org in description 
            for org in unrelated_organizations_lower
        )
        
        opp_id = record.get('Opportunity ID', 'Unknown ID')
        
        if is_unrelated_desc:
            print(f"⏭️ Skipping unrelated tender {opp_id} due to keyword match.")
            print(f"Description: {description}")
            excluded_records.append({'opp_id': opp_id, 'reason': "description", 'record': record})
        elif is_unrelated_comm:
            print(f"⏭️ Skipping unrelated tender {opp_id} due to exact commodity match.")
            print(f"Commodity: {raw_commodity}\n")
            excluded_records.append({'opp_id': opp_id, 'reason': 'commidity', 'record': record})
        elif is_unrelated_org:
            print(f"⏭️ Skipping unrelated tender {opp_id} due to excluded organization.")
            print(f"Organization: {record.get('Organization (Issued by)')}\n")
            excluded_records.append({'opp_id': opp_id, 'reason': 'commidity',  'record': record})
        else:
            filtered_tender_records.append(record)

    print(f"✅ Filtered down to {len(filtered_tender_records)} relevant records from {len(tender_records)}.")
    
    return filtered_tender_records

def process_and_send_bcbid_tenders(params: dict):
    """
    Orchestrates the mapping, classification, and API submission for BC Bid tender data.
    """
    tender_records = params.get('data', [])
    discord_webhook_url = os.getenv('DISCORD_WEBHOOK_URL')
    api_url = os.getenv('YS_APIURL', 'http://localhost')
    user_id = os.getenv('YS_USERID', '2025060339')
    agent_id = os.getenv('YS_AGENTID', 'AutoHarvest')
    file_prefix = params.get('file_prefix', 'bcbid_tender')
    region_name = params.get('region_name', 'BC Bid Provincial')
    
    raw_input_count = len(tender_records)
    if not tender_records:
        print("No BC Bid tender records to process.")
        append_summary_section(
            "BC Bid Data Processor Summary",
            bullets=[
                ("Status", status_badge("empty")),
                ("Region", region_name),
                ("Input CSV Records", 0),
            ],
        )
        send_discord_message(f"No tender records to process for {region_name}.", discord_webhook_url)
        return

    # Load City Mapping
    city_mapping = load_city_mapping('data/city.csv')

    print(f"⚙️ Starting processing for {len(tender_records)} BC Bid tender records...")

    # Filter by Execution Window
    tender_records = filter_tenders_by_last_run(tender_records)
    window_count = len(tender_records)
    
    # we want filter out unrelated records
    # keywords to filter by

    unrelated_phrases_lower = [phrase.lower() for phrase in unrelated_phrases]
    unrelated_commodities_lower = [comm.lower() for comm in unrelated_commodities]
    unrelated_organizations_lower = [org.lower() for org in unrelated_organizations]

    cleaned_unrelated_orgs = []
    for org in unrelated_organizations:
        org_clean = org.lower().strip()
        # Strip common municipal prefixes to extract the raw city name
        for prefix in ["city of ", "city of", "town of ", "town of", "district of ", "district of"]:
            if org_clean.startswith(prefix):
                org_clean = org_clean[len(prefix):].strip()
                break
        cleaned_unrelated_orgs.append(org_clean)
    # filter out by commodities
    # Filter out unrelated records
    filtered_tender_records = []
    excluded_records = []  # <--- ADD THIS
    for record in tender_records:
        # Safely get the description and normalize to lowercase
        description = record.get('Opportunity Description', '').lower()
        org_issued_by = str(record.get('Organization (Issued by)', '')).lower()
        # 1. Get raw commodity string (DO NOT lowercase it yet, or we lose the split pattern)
        raw_commodity = record.get('Commodities', '') 
        
        # 2. Split on the boundary between a lowercase letter and an uppercase letter
        # (?<=[a-z]) looks behind for a lowercase letter
        # (?=[A-Z]) looks ahead for an uppercase letter
        split_commodities = re.split(r'(?<=[a-z])(?=[A-Z])', raw_commodity)
        # 3. Convert the split list to lowercase for matching
        split_commodities_lower = [comm.lower() for comm in split_commodities]

        # Check if any lowercase unrelated phrase is found in the description
        is_unrelated_desc = any(phrase in description for phrase in unrelated_phrases_lower)
        
        # 4. Improved commodity matching: Check if ANY of the individual split commodities 
        # are in the unrelated_commodities_lower list.
        is_unrelated_comm = any(comm in unrelated_commodities_lower for comm in split_commodities_lower)

        is_unrelated_org = any(org in org_issued_by for org in unrelated_organizations_lower)

        # Extract location/city from the record (checking common BC Bid location key fallbacks)
        record_city = str(record.get('City', record.get('Location', ''))).lower().strip()
        # Check if the stripped organization name matches the record's city
        is_unrelated_city_match = record_city != '' and any(
            stripped_org == record_city or stripped_org in record_city 
            for stripped_org in cleaned_unrelated_orgs
        )

        opp_id = record.get('Opportunity ID', 'Unknown ID')
        
        if is_unrelated_desc:
            print(f"⏭️ Skipping unrelated tender {opp_id} due to keyword match.")
            print(f"Description: {description}")
            excluded_records.append({'opp_id': opp_id, 'reason': 'Excluded Description Keyword', 'record': record})
        elif is_unrelated_comm:
            print(f"⏭️ Skipping unrelated tender {opp_id} due to exact commodity match.")
            print(f"Commodity: {raw_commodity}\n")
            excluded_records.append({'opp_id': opp_id, 'reason': 'Excluded Commodity', 'record': record})
        elif is_unrelated_org:
            print(f"⏭️ Skipping unrelated tender {opp_id} due to excluded organization.")
            print(f"Organization: {record.get('Organization (Issued by)')}\n")
            excluded_records.append({'opp_id': opp_id, 'reason': 'Excluded Organization', 'record': record})
        elif is_unrelated_city_match:
            print(f"⏭️ Skipping unrelated tender {opp_id}: Excluded organization match found for city '{record_city}'.")
            print(f"Location/City: {record_city}\n") 
            excluded_records.append({'opp_id': opp_id, 'reason': 'Excluded City', 'record': record})
        else:
            filtered_tender_records.append(record)


    # save filtered tender records to file
    with open(f'data/{file_prefix}_filtered.json', 'w') as f:
        json.dump(filtered_tender_records, f, indent=4)
    print(f"✅ Filtered down to {len(filtered_tender_records)} relevant records from {len(tender_records)}.")
    final_mapped_data = []

    try:
        issue_results = get_latest_issue()
    except Exception as e:
        issue_results = {}
        pass
    for record in filtered_tender_records:
        try:
            # Map the record using BC Bid logic and inject city_mapping
            mapped_result = _map_bcbid_tender_entry(record, params, city_mapping)

            mapped_result['entry'] = set_entry_issue_id(mapped_result['entry'], issue_results)
            # Note: Ensure get_project_type_id can handle BC Bid dict structure!
            project_type_id = get_project_type_id(record) 
            mapped_result['entry']['ys_project_type'] = project_type_id
            mapped_result['entry']['project_type'] = project_type_id
            
            final_mapped_data.append(mapped_result['entry'])

        except Exception as e:
            traceback.print_exc()
            project_id = record.get('Opportunity ID', 'N/A')
            print(f"⚠️ Failed to process BC Bid tender {project_id}. Error: {e}")


    print(f"✅ Successfully mapped and classified {len(final_mapped_data)} BC Bid records.")
    grouped_data = {}
    # --- Step 3: Group by City and Send Data  and Track Stats ---

    total_found = len(final_mapped_data)
    total_success = 0
    total_failed = 0
    regions_processed = []
    regions_failed = []
    regions_empty = []

    for entry in final_mapped_data:
        # Fallback to 'Various Locations' if city is somehow missing
        city = entry.get('city_name', 'victoria') 
        
        if city not in grouped_data:
            grouped_data[city] = []
        grouped_data[city].append(entry)
    # --- Step 3: Package and send the data to APIs ---
            
    if not os.path.exists("data"):
        os.makedirs("data")

    try:
        # 1. Save excluded entries to local JSON
        with open(f'data/{file_prefix}_excluded.json', 'w') as f:
            json.dump(excluded_records, f, indent=4)

        if excluded_records and discord_webhook_url:
            # 2. Group excluded records by City
            excluded_by_city = {}
            for item in excluded_records:
                city = item['record'].get('City') or item['record'].get('Location') or 'Unspecified City'
                if str(city).lower() == 'nan' or not str(city).strip():
                    city = 'Unspecified City'
                city = str(city).strip().title()

                if city not in excluded_by_city:
                    excluded_by_city[city] = []
                excluded_by_city[city].append(item)

            # 3. Create embed fields per city (respecting Discord's 25-field limit)
            embed_fields = {}
            for city, items in list(excluded_by_city.items())[:25]:
                field_lines = []
                for item in items:
                    opp_id = item['opp_id']
                    reason = item['reason']
                    desc_snippet = (item['record'].get('Opportunity Description') or '')[:50].strip()
                    field_lines.append(f"• `{opp_id}`: {reason}\n  _{desc_snippet}_")

                field_value = "\n".join(field_lines)
                # Discord caps individual field values at 1024 characters
                if len(field_value) > 1024:
                    field_value = field_value[:1020] + "..."

                embed_fields[f"📍 {city} ({len(items)})"] = field_value

            # 4. Send the embed immediately
            color_code = 16753920  # Orange / Amber for exclusions
            send_discord_embed(
                webhook_url=discord_webhook_url,
                title="🚫 BC Bid Harvester: Excluded Tenders",
                description=f"Filtered out **{len(excluded_records)}** unrelated tenders for **{region_name}** prior to classification.",
                fields=embed_fields,
                color=color_code
            )

    except Exception as e:
        print(f"⚠️ Failed to store or send excluded records to Discord: {e}")

    city_summary_rows = []
    api_exception = None

    # 2. Iterate through each city and send separate API requests
    for city_name, city_entries in grouped_data.items():
        print(f"\n--- Processing API Submission for: {city_name} ({len(city_entries)} records) ---")
        current_date_str = datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
        file_name_base = f"{file_prefix}_{agent_id}_{current_date_str}_{city_name}_{region_name.replace(' ', '_')}"

        fill_payload = [{
            'filename': f"{file_name_base}.json",
            "pdf_type": "api",
            "region": region_name,
            "file_type": "json",
            "data": city_entries,
            'user_id': user_id
        }]

            
        try:
            fill_url = f"{api_url}/api_fill_entries.php"
            num_records = len(city_entries)
            print(f"\n--- Processing API Submission for: {city_name} ({num_records} records) ---")
            with open(f"data/{file_name_base}_with_mapping_all.json", "w") as f:
                json.dump(fill_payload, f, indent=4)
                
            fill_resp = requests.post(fill_url, json=fill_payload)
            fill_resp.raise_for_status()
            filled_entries = fill_resp.json()

            insert_url = f"{api_url}/api_insert_into_data.php"
            with open(f"data/{file_name_base}_with_fill.json", "w") as f:
                json.dump(filled_entries, f, indent=4)
                
            print(f"🚀 Posting filled entries to {insert_url}...")
            insert_resp = requests.post(insert_url, json=filled_entries)
            insert_resp.raise_for_status()
            
            # Attempt to extract exact stats if your API returns them
            resp_data = insert_resp.json()
            if isinstance(resp_data, dict):
                current_success = len(resp_data.get("inserted_entries", []))
                current_failed = len(resp_data.get("failed_entries", []))
            else:
                current_success = num_records
                current_failed = 0
            
            # If total API error
            if isinstance(resp_data, dict) and resp_data.get("status") == "api_error" and current_success == 0:
                current_failed = num_records

            total_success += current_success
            total_failed += current_failed

            if current_failed == 0:
                regions_processed.append(f"✅ **{city_name}**: {current_success} sent")
                city_summary_rows.append([city_name, num_records, current_success, 0, "✅ Sent"])
            else:
                regions_processed.append(f"⚠️ **{city_name}**: {current_success} success, {current_failed} failed")
                city_summary_rows.append([city_name, num_records, current_success, current_failed, "⚠️ Partial/Failed"])
                
            print(f"🎉 BC Bid API submission successful for {city_name}!")

        except requests.HTTPError as http_err:
            print(f"❌ HTTP error occurred: {http_err}")
            print(f"Response Text: {http_err.response.text}")
            city_summary_rows.append([city_name, len(city_entries), 0, len(city_entries), f"❌ HTTP Error: {http_err}"])
            api_exception = http_err
            break
        except Exception as e:
            print(f"❌ An unexpected error occurred: {e}")
            city_summary_rows.append([city_name, len(city_entries), 0, len(city_entries), f"❌ Error: {e}"])
            api_exception = e
            break

    reason_counts = Counter(item["reason"] for item in excluded_records)
    exclusion_detail = (
        ", ".join(f"{reason}: {count}" for reason, count in sorted(reason_counts.items()))
        if reason_counts
        else "0"
    )
    overall_status = (
        "failure"
        if api_exception is not None
        else ("partial" if total_failed > 0 else ("success" if total_found > 0 else "empty"))
    )
    append_summary_section(
        "BC Bid Data Processor Summary",
        bullets=[
            ("Status", status_badge(overall_status)),
            ("Region", region_name),
            ("Input CSV Records", raw_input_count),
            ("Matched Execution Window", window_count),
            ("Excluded (Unrelated)", f"{len(excluded_records)} ({exclusion_detail})" if excluded_records else "0"),
            ("Mapped & Classified", total_found),
            ("API Uploaded", f"**{total_success}** succeeded, **{total_failed}** failed"),
        ],
        table_headers=["City", "Mapped", "Uploaded", "Failed", "Status"],
        table_rows=city_summary_rows,
    )

    if api_exception is not None:
        raise api_exception
        
    if total_found > 0 or regions_failed:
        color_code = 3066993 if total_failed == 0 else 15158332 # Green if all good, Red if any failures
        
        embed_fields = {
            "📊 Run Summary": f"**Total Found:** {total_found}\n**Total Success:** {total_success}\n**Total Failed:** {total_failed}",
        }
        
        if regions_processed:
            embed_fields["🚀 Processed Cities"] = "\n".join(regions_processed)
            
        if regions_failed:
            embed_fields["🚨 Failed Cities"] = "\n".join(regions_failed)

        send_discord_embed(
            webhook_url=discord_webhook_url,
            title="🤖 BC Bid Harvester: Run Complete",
            description="Automated run finished processing BC Bid tenders.",
            fields=embed_fields,
            color=color_code
        )
    else:
        send_discord_embed(
            webhook_url=discord_webhook_url,
            title="🤖 BC Bid Harvester: Zero Tenders",
            description="Run completed successfully, but no new tenders were found for BC Bid.",
            fields={"💤 Status": "All regions empty or no records matched date filters."},
            color=9807270 # Grey
        )


if __name__ == "__main__":
    MAIN_DIR = "screenshots"
    # check if csv exists
    if not os.path.exists(f"{MAIN_DIR}/bid_recent.csv"):
        print(f"Error: The file {MAIN_DIR}/bid_recent.csv was not found.")
        # if saturday, ignore the errors else raise
        weekday = datetime.now().weekday()
        print("Weekday:", weekday)
        if datetime.now().weekday() == 5 or datetime.now().weekday() == 6:
            print("Ignoring error on Saturday or Sunday.")
            append_summary_section(
                "BC Bid Data Processor Summary",
                bullets=[
                    ("Status", status_badge("skipped")),
                    ("Input File", f"`{MAIN_DIR}/bid_recent.csv` not found (weekend run — ignored)"),
                ],
            )
            exit(0)
        append_summary_section(
            "BC Bid Data Processor Summary",
            bullets=[
                ("Status", status_badge("failure")),
                ("Input File", f"`{MAIN_DIR}/bid_recent.csv` not found (scraper produced 0 tables or artifact missing)"),
            ],
        )
        raise ValueError("No File Found")
    else:
        print(f"Processing {MAIN_DIR}/bid_recent.csv...")
        tender_records = pd.read_csv(f"{MAIN_DIR}/bid_recent.csv")
        # make into json objects
        tender_records = tender_records.to_dict('records')
        params = {
            'data': tender_records,
            'hide_tiny_url': os.getenv('HIDE_TINY_URL', False),
        }
        try:
            # we dont want to reupload the entire file if anything goes wrong
            process_and_send_bcbid_tenders(params)
        except Exception as e:
            print(f"❌ An unexpected error occurred: {e}")
            try:
                discord_webhook_url = os.getenv('DISCORD_WEBHOOK_URL')
                send_discord_embed(
                    webhook_url=discord_webhook_url,
                    title="🤖 BC Bid Harvester: Failure",
                    description="Csv processing failed, csv should exist.",
                    fields={"💤 Status": "BAD THINGS HAPPENED"},
                    color="#FF0000" # Grey
                )
            except Exception as e:
                print(f"❌ An unexpected error occurred: {e}")
