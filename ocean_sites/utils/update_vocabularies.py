import os
import requests
import json
import re
import smtplib
import xml.etree.ElementTree as ET

# Point to your Dash assets folder
ASSETS_DIR = os.path.join(os.path.dirname(__file__), "..", "assets")

def download_vocabulary(url: str, filename: str, timeout: int = 30) -> bool:
    print(f"Downloading {filename}...")
    filepath = os.path.join(ASSETS_DIR, filename)
    tmp_filepath = filepath + ".tmp"

    try:
        os.makedirs(ASSETS_DIR, exist_ok=True)

        response = requests.get(url, timeout=timeout)
        response.raise_for_status()

        with open(tmp_filepath, "wb") as f:
            f.write(response.content)

        os.replace(tmp_filepath, filepath)
        print(f"✅ Successfully updated {filename}")
        return True

    except Exception as e:
        if os.path.exists(tmp_filepath):
            os.remove(tmp_filepath)

        print(f"❌ Failed to download {filename}: {e}")
        return False

def slim_cf_standard_names(
    xml_filename: str = "cf-standard-name-table.xml",
    json_filename: str = "cf_standard_names.json",
    remove_xml: bool = True,
) -> None:
    """Extract {standard_name: canonical_units} (including aliases) into a compact JSON file."""
    xml_path = os.path.join(ASSETS_DIR, xml_filename)
    if not os.path.exists(xml_path):
        return

    json_path = os.path.join(ASSETS_DIR, json_filename)
    tmp_path = json_path + ".tmp"

    try:
        tree = ET.parse(xml_path)
        root = tree.getroot()

        cf_dict: dict[str, str] = {}
        for entry in root.findall("entry"):
            name = (entry.get("id") or "").strip()
            units = (entry.findtext("canonical_units") or "").strip()
            if name and units:
                cf_dict[name] = units

        for alias in root.findall("alias"):
            alias_name = (alias.get("id") or "").strip()
            target_name = (alias.findtext("entry_id") or "").strip()
            if alias_name and target_name and target_name in cf_dict:
                cf_dict[alias_name] = cf_dict[target_name]

        if not cf_dict:
            raise ValueError(f"Extracted 0 CF standard names from {xml_filename}.")

        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(cf_dict.items())), f, indent=2, ensure_ascii=False)

        os.replace(tmp_path, json_path)
        if remove_xml:
            os.remove(xml_path)
        print(f"✅ Extracted {len(cf_dict)} CF standard names into {json_filename}")

    except Exception as e:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        print(f"❌ Failed to slim CF standard names from {xml_filename}: {e}")

def slim_seavox_collection(collection_id: str, filename: str) -> None:
    """Extract active {CODE: prefLabel} pairs from a downloaded SeaVoX JSON-LD file (e.g. L22, C17)."""
    filepath = os.path.join(ASSETS_DIR, filename)
    if not os.path.exists(filepath):
        return

    collection_id = collection_id.upper()
    uri_marker = f"/collection/{collection_id}/current/"
    tmp_filepath = filepath + ".tmp"

    try:
        with open(filepath, "r", encoding="utf-8") as f:
            raw_data = json.load(f)

        # Skip if already slimmed (e.g., {"33RO": "Ronald H. Brown", ...})
        if "@graph" not in raw_data:
            return

        entries: dict[str, str] = {}
        for concept in raw_data.get("@graph", []):
            concept_type = concept.get("@type", "")
            if "skos:Collection" in concept_type:
                continue
            if concept.get("owl:deprecated") in (True, "true", "True"):
                continue

            code = None
            for field in ("skos:notation", "dc:identifier"):
                val = concept.get(field)
                if isinstance(val, dict):
                    val = val.get("@value")
                if isinstance(val, str) and val.strip():
                    code = val.strip().split("::")[-1].upper()
                    break

            if not code and isinstance(concept.get("@id"), str):
                uri = concept["@id"].rstrip("/")
                if uri_marker in uri:
                    code = uri.rsplit("/", 1)[-1].upper()

            if not code:
                continue

            raw_label = concept.get("skos:prefLabel")
            if isinstance(raw_label, list):
                raw_label = next(
                    (
                        item for item in raw_label
                        if isinstance(item, dict) and item.get("@language") in (None, "en")
                    ),
                    raw_label[0] if raw_label else "",
                )
            if isinstance(raw_label, dict):
                label = raw_label.get("@value") if raw_label.get("@language") in (None, "en") else ""
            else:
                label = raw_label

            entries[code] = label.strip() if isinstance(label, str) else ""

        if not entries:
            raise ValueError(f"Extracted 0 active {collection_id} IDs from {filename}.")

        with open(tmp_filepath, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(entries.items())), f, indent=2, ensure_ascii=False)

        os.replace(tmp_filepath, filepath)
        print(f"✅ Extracted {len(entries)} active {collection_id} IDs into {filename}")

    except Exception as e:
        if os.path.exists(tmp_filepath):
            os.remove(tmp_filepath)
        print(f"❌ Failed to extract {collection_id} codes from {filename}: {e}")

if __name__ == "__main__":
    print("Starting vocabulary updates...")
    
    # 1. CF Standard Names (XML)
    if download_vocabulary(
        "https://cfconventions.org/Data/cf-standard-names/current/src/cf-standard-name-table.xml",
        "cf-standard-name-table.xml",
        timeout=60,
    ):
        slim_cf_standard_names()
    
    # 2. SeaVoX C19 - Sea Area Names (JSON-LD)
    download_vocabulary(
        "https://vocab.nerc.ac.uk/collection/C19/current/?_profile=nvs&_mediatype=application/ld+json", 
        "seavox_C19.json"
    )
    
    # 3. SeaVoX L06 - Platform Categories (JSON-LD)
    download_vocabulary(
        "https://vocab.nerc.ac.uk/collection/L06/current/?_profile=nvs&_mediatype=application/ld+json", 
        "seavox_L06.json"
    )

    # 4. SeaVoX L22 - SeaVoX Device Catalogue (JSON-LD)
    download_vocabulary(
        "https://vocab.nerc.ac.uk/collection/L22/current/?_profile=nvs&_mediatype=application/ld+json",
        "seavox_L22.json"
    )
    slim_seavox_collection("L22", "seavox_L22.json")

    # 5. SeaVoX C17 - ICES Platform Codes (JSON-LD)
    if download_vocabulary(
        "https://vocab.nerc.ac.uk/collection/C17/current/?_profile=nvs&_mediatype=application/ld+json",
        "seavox_C17.json",
        timeout=60,
    ):
        slim_seavox_collection("C17", "seavox_C17.json")

    # 6. NDBC THREDDS Catalog (XML)
    download_vocabulary(
        "https://dods.ndbc.noaa.gov/thredds/catalog/data/oceansites/DATA/catalog.xml", 
        "thredds_catalog.xml"
    )