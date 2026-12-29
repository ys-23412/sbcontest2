import json
import os
import platform
import re
from datetime import date, datetime
import traceback
from zoneinfo import ZoneInfo
from bs4 import BeautifulSoup
import dateparser
from dateutil.relativedelta import relativedelta
import pandas as pd
import requests
from unidecode import unidecode

# Adjust these imports to match your local structure
from lib.discord import send_discord_embed, send_discord_message
from lib.timing import filter_tenders_by_last_run
from process_project_data import get_latest_issue, get_project_type_id, set_entry_issue_id

FILE_DIR = os.environ.get("FILE_DIR") or "screenshots_srd"

def _map_srd_tender_entry(tender_record: dict, params: dict, city_mapping: dict) -> dict:
    """
    Maps the parsed SRD tender data into the required system payload structure.
    """
    entry = {}
    ys_body = {}

    ys_component_id = os.getenv('YS_COMPONENTID', 10)
    hide_tiny_url_str = params.get('hide_tiny_url', False)
    hide_tiny_url = str(hide_tiny_url_str).lower() == 'true'
    
    # 1. Map top-level 'entry' fields
    description = str(tender_record.get('description', ''))
    try:
        description = unidecode(description)
    except Exception:
        pass

    entry['ys_description'] = description[:97].replace("'", "''")

    # Clean the Title (remove the "Issue Date: ..." artifact from the raw CSV value)
    # This leaves us with exactly what is in the <h1 class="page-title">
    raw_title = str(tender_record.get('description', ''))
    clean_title = raw_title

    # bid opportunity (Permit/Reference), split by first space (e.g. "RFP-07-26")
    try:
        bid_opportunity = clean_title.split(' ', 1)[0]
        entry['ys_permit'] = bid_opportunity
    except Exception:
        entry['ys_permit'] = clean_title
        pass
        
    entry['ys_component'] = int(ys_component_id)

    # Set City Location as requested
    matched_city = "Strathcona RD" 
    entry['city_name'] = matched_city
    
    # Map project address to the page title
    entry['ys_address'] = unidecode(clean_title[:97])

    # 2. Map 'ys_body' fields
    # Format the project name, clean up dashes, cap length
    raw_project = re.sub(r'\s*-\s*', '-', clean_title).replace('–', '-')
    ys_body['ys_project'] = unidecode(raw_project[:97])
    
    ys_body['ys_sector'] = 'Public'
    ys_body['ys_reference'] = entry['ys_permit']
    ys_body['ys_tender_authority'] = 'Strathcona Regional District'
    ys_body['ys_documents_drawings_link'] = tender_record.get('Opportunity Url', '')
    
    # Build Enquiries string from CSV columns
    contact_name = str(tender_record.get('contact_name', ''))
    job_title = str(tender_record.get('job_title', ''))
    email = str(tender_record.get('email', ''))
    
    enquiries = []
    if job_title and job_title.lower() != 'nan':
        enquiries.append(f"{job_title} -")
    if contact_name and contact_name.lower() != 'nan':
        enquiries.append(f"{contact_name}")
    if email and email.lower() != 'nan':
        enquiries.append(f"Email: {email}")
    ys_body['ys_enquiries'] = " ".join(enquiries)

    # Stage / Type mapping
    raw_type = str(tender_record.get('Type', 'Request for Proposals')).strip()
    ys_body['ys_stage'] = raw_type if raw_type and raw_type.lower() != 'nan' else 'Request for Proposals'

    # 3. Handle Dates
    # Parse Issue Date
    parsed_date_str = tender_record.get('Parsed Date')
    if pd.notna(parsed_date_str) and str(parsed_date_str).lower() != 'nat':
        try:
            entry['ys_date'] = datetime.strptime(str(parsed_date_str)[:10], "%Y-%m-%d").strftime('%Y-%m-%d')
        except ValueError:
            entry['ys_date'] = datetime.now().strftime('%Y-%m-%d')
    else:
        entry['ys_date'] = datetime.now().strftime('%Y-%m-%d')
    
    # Parse Closing Date
    is_windows = platform.system() == "Windows"
    closing_date_str = str(tender_record.get('Closing date', ''))
    
    if closing_date_str and closing_date_str.lower() != 'nan':
        # Remove the pipe separator to help dateparser "Jul 29, 2026 | 2:00 pm" -> "Jul 29, 2026 2:00 pm"
        clean_closing = closing_date_str.replace('|', '').strip()
        parsed_date_close = dateparser.parse(clean_closing)
        
        if parsed_date_close:
            if is_windows:
                fmt = "%#m/%#d/%Y - %#I %p"
            else:
                fmt = "%-m/%-d/%Y - %-I %p"
            
            ys_body['ys_closing'] = parsed_date_close.strftime(fmt)
            review_date_obj = parsed_date_close.date() + relativedelta(months=+1)
            entry['review_date'] = review_date_obj.strftime("%Y-%m-%d")

    entry['project_step_id'] = 1001

    fmt_date = date.today().strftime("%B %d/%y")
    ys_body['ys_no_tiny_urls'] = hide_tiny_url
    ys_body['ys_internal_note'] = f"LA - {fmt_date} AUTOBOT"
    entry['ys_body'] = ys_body
    
    return {'entry': entry}

def process_and_send_srd_tenders(params: dict):
    """
    Maps, packages, and sends the extracted Strathcona Regional District (SRD)
    tender data to the APIs for a single targeted region, and tracks success/failure via Discord.
    """
    tender_records = params.get('data', [])
    discord_webhook_url = os.getenv('DISCORD_WEBHOOK_URL')
    api_url = os.getenv('YS_APIURL', 'http://localhost')
    user_id = os.getenv('YS_USERID', '2025060339')
    agent_id = os.getenv('YS_AGENTID', 'AutoHarvest')
    
    # Hardcoded values for Strathcona Regional District
    region_name = "Strathcona Regional District"
    city_name = "Strathcona RD"
    file_prefix = "srd_tender"

    raw_input_count = len(tender_records)
    # 1. Early Exit if No Data
    if not tender_records:
        print(f"No tender records to process for {region_name}.")
        from lib.step_summary import append_summary_section, status_badge
        append_summary_section(
            "SRD Data Processor Summary",
            bullets=[
                ("Status", status_badge("empty")),
                ("Region", region_name),
                ("Input CSV Records", 0),
            ],
        )
        send_discord_embed(
            webhook_url=discord_webhook_url,
            title=f"🤖 {region_name} Harvester: Zero Tenders",
            description=f"Run completed successfully, but no new tenders were found.",
            fields={"💤 Status": "No records matched filters or extraction resulted empty."},
            color=9807270 # Grey
        )
        return

    print(f"⚙️ Starting processing for {len(tender_records)} {region_name} tender records...")
    
    pst_tz = ZoneInfo("America/Vancouver")
    today_pst = datetime.now(pst_tz).date()
    filtered_records = []

    # 2. Filter records by Posted Date (only process if posted today)
    for record in tender_records:
        parsed_date_str = str(record.get('Parsed Date', ''))
        
        record_date = None
        try:
            if parsed_date_str and parsed_date_str.lower() != 'nan' and parsed_date_str.lower() != 'nat':
                # Convert "2026-06-17" to date
                record_date = datetime.strptime(parsed_date_str[:10], "%Y-%m-%d").date()
            else:
                continue # Skip if no date info is present
                
            if record_date == today_pst:
                filtered_records.append(record)
        except ValueError as e:
            print(f"⚠️ Warning: Date parsing failed for record '{record.get('Title', 'Unknown')}'. Error: {e}")
            continue

    tender_records = filtered_records
    city_mapping = {}

    final_mapped_data = []

    try:
        issue_results = get_latest_issue()
    except Exception as e:
        issue_results = {}
        pass
        
    # 3. Map the Extracted Records
    for record in tender_records:
        try:
            mapped_result = _map_srd_tender_entry(record, params, city_mapping)
            entry = mapped_result['entry']
            entry = set_entry_issue_id(entry, issue_results)
            # Use external function to classify project_type_id if available
            try:
                project_type_id = get_project_type_id(record) 
                entry['ys_project_type'] = project_type_id
                entry['project_type'] = project_type_id
            except NameError:
                pass # get_project_type_id not imported/available in this scope
            
            final_mapped_data.append(entry)

        except Exception as e:
            traceback.print_exc()
            opp_id = record.get('Title', 'Unknown ID')
            print(f"⚠️ Failed to map SRD tender {opp_id}. Error: {e}")

    total_found = len(final_mapped_data)
    total_success = 0
    total_failed = 0

    if total_found == 0:
        from lib.step_summary import append_summary_section, status_badge
        append_summary_section(
            "SRD Data Processor Summary",
            bullets=[
                ("Status", status_badge("empty")),
                ("Region", region_name),
                ("Input CSV Records", raw_input_count),
                ("Posted Today (PST)", len(filtered_records)),
                ("Mapped Records", 0),
            ],
        )
        print("No new records matching today's date found. Exiting.")
        return

    # 4. Setup Payload & Save Locally (For Debugging)
    if not os.path.exists("data"):
        os.makedirs("data")

    current_date_str = datetime.now().strftime("%Y-%m-%d-%H-%M-%S")
    file_name_base = f"{file_prefix}_{agent_id}_{current_date_str}_{city_name.replace(' ', '_')}"

    fill_payload = [{
        'filename': f"{file_name_base}.json",
        "pdf_type": "api",
        "region": region_name,
        "file_type": "json",
        "data": final_mapped_data,
        'user_id': user_id
    }]

    print(f"\n--- Processing API Submission for: {city_name} ({total_found} records) ---")

    try:
        # --- Step 5: API Fill Phase ---
        fill_url = f"{api_url}/api_fill_entries.php"
        
        with open(f"data/{file_name_base}_with_mapping_all.json", "w", encoding='utf-8') as f:
            json.dump(fill_payload, f, indent=4)
            
        print(f"🚀 Posting to fill API: {fill_url}...")
        fill_resp = requests.post(fill_url, json=fill_payload)
        fill_resp.raise_for_status()
        filled_entries = fill_resp.json()

        # --- Step 6: API Insert Phase ---
        insert_url = f"{api_url}/api_insert_into_data.php"
        
        with open(f"data/{file_name_base}_with_fill.json", "w", encoding='utf-8') as f:
            json.dump(filled_entries, f, indent=4)
            
        print(f"🚀 Posting filled entries to {insert_url}...")
        insert_resp = requests.post(insert_url, json=filled_entries)
        insert_resp.raise_for_status()
        
        # --- Step 7: Validate & Track Results ---
        resp_data = insert_resp.json()
        
        if isinstance(resp_data, dict):
            total_success = len(resp_data.get("inserted_entries", []))
            total_failed = len(resp_data.get("failed_entries", []))
            
            # Handle total API failure with 0 success
            if resp_data.get("status") == "api_error" and total_success == 0:
                total_failed = total_found
        else:
            # Fallback if API doesn't return dictionaries for tracking
            total_success = total_found
            total_failed = 0

        print(f"🎉 {region_name} API submission finished! Success: {total_success}, Failed: {total_failed}")

    except requests.HTTPError as http_err:
        print(f"❌ HTTP error occurred: {http_err}")
        print(f"Response Text: {http_err.response.text}")
        total_failed = total_found
        
    except Exception as e:
        print(f"❌ An unexpected error occurred during API Submission: {e}")
        total_failed = total_found

    from lib.step_summary import append_summary_section, status_badge
    append_summary_section(
        "SRD Data Processor Summary",
        bullets=[
            ("Status", status_badge("failure" if total_failed and not total_success else ("partial" if total_failed else "success"))),
            ("Region", f"{region_name} (`{city_name}`)"),
            ("Input CSV Records", raw_input_count),
            ("Posted Today (PST)", len(filtered_records)),
            ("Mapped & Classified", total_found),
            ("API Uploaded", f"**{total_success}** succeeded, **{total_failed}** failed"),
        ],
    )

    # --- Step 8: Send Discord Embed ---
    color_code = 3066993 if total_failed == 0 else 15158332 # Green if all good, Red if any failures
    
    status_icon = "✅" if total_failed == 0 else "⚠️"
    status_msg = f"{status_icon} **{city_name}**: {total_success} success, {total_failed} failed"

    embed_fields = {
        "📊 Run Summary": f"**Total Extracted:** {total_found}\n**Total Success:** {total_success}\n**Total Failed:** {total_failed}",
        "🚀 Region Status": status_msg
    }

    try:
        send_discord_embed(
            webhook_url=discord_webhook_url,
            title=f"🤖 {region_name} Harvester: Run Complete",
            description=f"Automated run finished processing {region_name} tenders.",
            fields=embed_fields,
            color=color_code
        )
    except Exception as e:
        print(f"❌ Failed to send Discord webhook: {e}")

        send_discord_message(
            message=f"🤖 {region_name} Harvester: Run Complete\nAutomated run finished processing {region_name} tenders. Exception occurred.",
            webhook_url=discord_webhook_url
        )

# main to read and send files
if __name__ == "__main__":
    from lib.step_summary import append_summary_section, status_badge
    main_csv = f"{FILE_DIR}/srd_enriched_bids.csv"
    if not os.path.exists(main_csv):
        print(f"Error: The file {main_csv} was not found.")
        # if saturday, ignore the errors else raise
        weekday = datetime.now().weekday()
        print("Weekday:", weekday)
        if weekday == 5 or weekday == 6:
            print("Ignoring error on Saturday or Sunday.")
            append_summary_section("SRD Data Processor Summary", bullets=[("Status", status_badge("skipped")), ("Input File", f"`{main_csv}` not found (weekend skip)")])
            exit(0)
        # if file srd_new_bids_raw.csv is available then just assume no new bids
        if os.path.exists(f"{FILE_DIR}/srd_new_bids_raw.csv"):
            print("Ignoring error as likely no new entries were found.")
            append_summary_section("SRD Data Processor Summary", bullets=[("Status", status_badge("empty")), ("Input File", f"`{main_csv}` not found (`srd_new_bids_raw.csv` present — 0 new entries)")])
            exit(0)
        append_summary_section("SRD Data Processor Summary", bullets=[("Status", status_badge("empty")), ("Input File", f"`{main_csv}` not found (ignored)")])
        # just ignore it, honestly, sometimes no file found
        # raise ValueError("No File Found")
    else:
        print(f"Processing {main_csv}")
        try:
            tender_records = pd.read_csv(main_csv)
        except pd.errors.EmptyDataError:
            append_summary_section("SRD Data Processor Summary", bullets=[("Status", status_badge("empty")), ("Input File", f"`{main_csv}` is empty (0 rows)")])
            exit(0)
            
        # Make into json objects
        tender_records = tender_records.to_dict('records')
        params = {
            'data': tender_records,
            'hide_tiny_url': os.getenv('HIDE_TINY_URL', False),
        }
        try:
            # We don't want to reupload the entire file if anything goes wrong
            process_and_send_srd_tenders(params)
        except Exception as e:
            print(f"❌ An unexpected error occurred: {e}")
            append_summary_section("SRD Data Processor Summary", bullets=[("Status", status_badge("failure")), ("Input File", f"`{main_csv}`"), ("Error", f"`{type(e).__name__}: {str(e)[:200]}`")])
            try:
                discord_webhook_url = os.getenv('DISCORD_WEBHOOK_URL')
                send_discord_embed(
                    webhook_url=discord_webhook_url,
                    title="🤖 SRD Harvester: Failure",
                    description="Csv processing failed, csv should exist.",
                    fields={"💤 Status": "BAD THINGS HAPPENED"},
                    color=9807270 # Grey
                )
            except Exception as nested_e:
                print(f"❌ An unexpected error occurred in Discord failure relay: {nested_e}")