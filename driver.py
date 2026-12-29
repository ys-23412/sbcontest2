from web_requests import get_filtered_permits_with_contacts, NewProjectSiteTypes, get_site_params
from process_project_data import map_data
from lib.step_summary import append_summary_section, status_badge
import os 
import json

def main():
    api_url = os.getenv('YS_APIURL', 'http://localhost')

    if not os.path.exists("data"):
        os.makedirs("data")

    all_regions = list(NewProjectSiteTypes)
    regions_to_process = list(NewProjectSiteTypes) # Start with all regions
    
    retry_attempts = 0
    max_retries = 3
    region_stats = {
        st: {"name": st.value.replace("_", " ").title(), "items": 0, "attempts": 0, "status": "⏭️ Pending", "error": ""}
        for st in all_regions
    }

    while regions_to_process and retry_attempts < max_retries:
        print(f"--- Starting pass {retry_attempts + 1}/{max_retries} ---")
        failed_regions_current_pass = []

        for site_type in regions_to_process:
            region_name = site_type.value.replace("_", " ").title()
            file_name_prefix = site_type.value.replace(" ", "_")
            region_stats[site_type]["attempts"] += 1

            params = get_site_params(site_type)

            print(f"DOING {region_name.upper()}")
            try:
                filtered_entries = get_filtered_permits_with_contacts(params)
                output_filename = f"data/{file_name_prefix}_filtered.json"
                with open(output_filename, "w") as f:
                    json.dump(filtered_entries, f, indent=4)
                
                print(f"UPLOAD {region_name.upper()} ENTRIES {len(filtered_entries)} items")
                map_data({
                    "data": filtered_entries,
                    "region_name": region_name,
                    'hide_tiny_url': os.getenv('HIDE_TINY_URL', False)
                })
                region_stats[site_type]["items"] = len(filtered_entries)
                region_stats[site_type]["status"] = "✅ Uploaded" if filtered_entries else "💤 0 entries"
                region_stats[site_type]["error"] = ""
            except Exception as e:
                print(f"ERROR processing {region_name.upper()}: {e}")
                region_stats[site_type]["status"] = "❌ Failed"
                region_stats[site_type]["error"] = str(e)[:140]
                failed_regions_current_pass.append(site_type)
            print("-" * 30) # Separator for better readability between iterations
        
        regions_to_process = failed_regions_current_pass
        if regions_to_process:
            print(f"Retrying failed regions: {[region.value for region in regions_to_process]}")
        retry_attempts += 1

    rows = [
        [
            info["name"],
            info["items"],
            info["attempts"],
            info["status"],
            info["error"] or "—",
        ]
        for info in region_stats.values()
    ]
    append_summary_section(
        "NP Dev Scraper Summary",
        bullets=[
            ("Status", status_badge("partial" if regions_to_process else "success")),
            ("Regions Processed", f"{len(all_regions) - len(regions_to_process)}/{len(all_regions)} succeeded"),
            ("Total Permits Extracted", sum(info["items"] for info in region_stats.values())),
        ],
        table_headers=["Region", "Permits Extracted", "Attempts", "Status", "Error"],
        table_rows=rows,
    )

    if regions_to_process:
        print(f"\n--- ATTENTION: The following regions failed after {max_retries} attempts: ---")
        for site_type in regions_to_process:
            print(f"- {site_type.value.replace('_', ' ').title()}")
    else:
        print("\n--- All regions processed successfully! ---")

if __name__ == "__main__":
    main()
