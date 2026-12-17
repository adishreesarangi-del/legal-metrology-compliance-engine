"""
fssai_registry.py
-----------------
PROTOTYPE / DEMO DATA ONLY.

A small, made-up registry of FSSAI-licensed food manufacturing units, used to demonstrate the
"FSSAI Facility License Lookup & Shared-Premises Allergen Check". Every licence number, company name and
address below is FICTIONAL. Do not treat any of it as real regulatory data.

Public API (used by compliance_engine.py):
    FACILITIES                       list of demo facility records
    extract_fssai_numbers(sides)     -> [{"license_no", "side", "raw"}]   (14-digit numbers found in OCR text)
    lookup_facility(license_no)      -> facility dict or None
    evaluate_fssai(sides, product_allergens) -> result dict (never raises)

Allergen names here MUST match the "name" values in compliance_engine.ALLERGEN_DB
(Peanuts, Tree Nuts, Milk, Soy, Wheat, Eggs, Fish, Crustacean Shellfish, Sesame, Mustard, Celery, Lupin,
Molluscs, Sulphites).
"""

import re

# ------------------------------------------------------------------------------
# Fake facility database (edit / extend freely for testing)
# ------------------------------------------------------------------------------
FACILITIES = [
    {
        "license_no": "10012345678901",
        "facility_name": "Sunrise Bakers & Confectioners Pvt. Ltd. (DEMO)",
        "address": "Plot 14, Peenya Industrial Area, Bengaluru, Karnataka 560058",
        "license_type": "Central License",
        "product_lines": ["Peanut chikki", "Butter cookies", "Milk rusk", "Whole wheat bread", "Cream wafers"],
        "allergens": ["Peanuts", "Milk", "Wheat", "Eggs"],
    },
    {
        "license_no": "10019022000123",
        "facility_name": "Kaveri Pure Beverages (DEMO)",
        "address": "Survey No. 52, Hebbal Industrial Area, Mysuru, Karnataka 570016",
        "license_type": "State License",
        "product_lines": ["Packaged drinking water", "Lemon soda", "Mango fruit drink"],
        "allergens": [],
    },
    {
        "license_no": "10018064000345",
        "facility_name": "Malnad Rice & Jaggery Mills (DEMO)",
        "address": "Sagar Road, Shivamogga, Karnataka 577201",
        "license_type": "State License",
        "product_lines": ["Sona masoori rice", "Organic jaggery", "Rice flakes (poha)"],
        "allergens": [],
    },
    {
        "license_no": "11220333000456",
        "facility_name": "Nandi Hills Dairy Foods (DEMO)",
        "address": "Doddaballapur Road, Chikkaballapur, Karnataka 562101",
        "license_type": "Central License",
        "product_lines": ["Toned milk", "Paneer", "Ghee", "Flavoured milk"],
        "allergens": ["Milk"],
    },
    {
        "license_no": "21224001000789",
        "facility_name": "Udupi Spice Works (DEMO)",
        "address": "Manipal Industrial Estate, Udupi, Karnataka 576104",
        "license_type": "State License",
        "product_lines": ["Sambar masala", "Mustard seeds", "Sesame (til) seeds", "Curry powder"],
        "allergens": ["Mustard", "Sesame", "Celery"],
    },
    {
        "license_no": "10014011000234",
        "facility_name": "Coastal Ocean Foods (DEMO)",
        "address": "Fishing Harbour Road, Mangaluru, Karnataka 575001",
        "license_type": "Central License",
        "product_lines": ["Frozen prawns", "Dried fish", "Squid rings", "Fish pickle"],
        "allergens": ["Fish", "Crustacean Shellfish", "Molluscs"],
    },
    {
        "license_no": "10020055000567",
        "facility_name": "Deccan Soya & Wheat Products (DEMO)",
        "address": "MIDC Area, Nagpur, Maharashtra 440016",
        "license_type": "Central License",
        "product_lines": ["Soya chunks", "Wheat vermicelli", "Instant noodles"],
        "allergens": ["Soy", "Wheat"],
    },
    {
        "license_no": "12223014000890",
        "facility_name": "Western Ghats Dry Fruits & Nuts (DEMO)",
        "address": "APMC Yard, Yeshwanthpur, Bengaluru, Karnataka 560022",
        "license_type": "State License",
        "product_lines": ["Roasted cashews", "Almonds", "Salted peanuts", "Trail mix"],
        "allergens": ["Tree Nuts", "Peanuts"],
    },
]

_BY_LICENSE = {f["license_no"]: f for f in FACILITIES}

# ------------------------------------------------------------------------------
# 14-digit licence extraction from OCR text
# ------------------------------------------------------------------------------
# OCR look-alikes that are repaired ONLY inside a number-shaped token
_DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "|": "1"})

# A keyword that introduces a licence number: FSSAI / Lic. No. / License / Licence / Reg. No.
_RE_LIC_KEYWORD = re.compile(
    r"(?<![a-z])(?:fssai|f\.s\.s\.a\.i\.?|lic(?:ence|ense)?\.?\s*(?:no\.?|number)?|reg(?:istration)?\.?\s*no\.?)",
    re.I,
)
# Digits (or look-alikes) possibly split by spaces / hyphens / dots: '100 1234 5678 901', '10012-345678901'
_RE_SPACED_TOKEN = re.compile(r"(?<![A-Za-z0-9])([0-9OoIl|](?:[\s\-.]?[0-9OoIl|]){13,20})(?![A-Za-z0-9])")
# A clean, unbroken 14-digit run anywhere (the logo itself is not text, so the keyword can be missing)
_RE_PLAIN_14 = re.compile(r"(?<![0-9])([0-9]{14})(?![0-9])")


def _digits_14(token: str):
    """
    Returns the first 14 digits of the token when they end on a group boundary ('100 1234 5678 901 2024' ->
    '10012345678901'), after repairing O/I/l slips. Needs >= 10 genuine digits. Else None.
    """
    digits, real = [], 0
    for i, ch in enumerate(token):
        if ch in " \t\r\n-.":
            continue
        digits.append(ch.translate(_DIGIT_FIX))
        real += ch.isdigit()
        if len(digits) == 14:
            rest = token[i + 1:]
            if (not rest or rest[0] in " \t\r\n-.") and real >= 10:
                return "".join(digits)
            return None
    return None


def extract_fssai_numbers(sides) -> list:
    """
    sides: list of sides, each a list of OCR lines (strings).
    Returns unique 14-digit numbers in reading order: [{"license_no", "side", "raw"}].
    """
    found, seen = [], set()
    for side_idx, lines in enumerate(sides or [], start=1):
        text = " ".join(str(l) for l in (lines or []) if l is not None)
        if not text.strip():
            continue
        # 1) number right after an FSSAI / licence keyword (spaces, hyphens and O/I/l slips tolerated)
        for kw in _RE_LIC_KEYWORD.finditer(text):
            window = text[kw.end(): kw.end() + 60]
            m = _RE_SPACED_TOKEN.search(window)
            if not m:
                continue
            lic = _digits_14(m.group(1))
            if lic and lic not in seen:
                seen.add(lic)
                found.append({"license_no": lic, "side": side_idx, "raw": " ".join(m.group(1).split())})
        # 2) any clean unbroken 14-digit number
        for m in _RE_PLAIN_14.finditer(text):
            lic = m.group(1)
            if lic not in seen:
                seen.add(lic)
                found.append({"license_no": lic, "side": side_idx, "raw": lic})
    return found


def lookup_facility(license_no: str):
    return _BY_LICENSE.get(str(license_no or "").strip())


# ------------------------------------------------------------------------------
# Evaluation (never raises: the scan must never break because of this check)
# ------------------------------------------------------------------------------

def evaluate_fssai(sides, product_allergens=None) -> dict:
    """
    product_allergens: allergen names already detected on THIS product's label (food names).
    status values:
        NOT_APPLICABLE  no 14-digit FSSAI number on the label (e.g. non-food item) -> check skipped
        SHARED_ALLERGENS at least one matched facility also processes allergens NOT declared on this product
        CLEAR           matched facility/facilities process no extra allergens
        NOT_FOUND       number(s) extracted but none is in the registry
    """
    try:
        own = {str(a).strip() for a in (product_allergens or []) if str(a).strip()}
        licenses = []
        for hit in extract_fssai_numbers(sides):
            fac = lookup_facility(hit["license_no"])
            entry = {"license_no": hit["license_no"], "side": hit["side"], "raw": hit["raw"],
                     "found": fac is not None}
            if fac:
                facility_allergens = list(fac["allergens"])
                entry.update({
                    "facility_name": fac["facility_name"], "address": fac["address"],
                    "license_type": fac["license_type"], "product_lines": list(fac["product_lines"]),
                    "facility_allergens": facility_allergens,
                    "shared_allergens": [a for a in facility_allergens if a not in own],
                })
            licenses.append(entry)

        if not licenses:
            return {"status": "NOT_APPLICABLE", "licenses": [],
                    "message": "No 14-digit FSSAI licence number was found on the label, so the facility check was skipped."}
        matched = [l for l in licenses if l["found"]]
        if not matched:
            return {"status": "NOT_FOUND", "licenses": licenses,
                    "message": "License not found in facility database. No shared-premises allergen data is available."}
        shared = []
        for l in matched:
            for a in l["shared_allergens"]:
                if a not in shared:
                    shared.append(a)
        if shared:
            return {"status": "SHARED_ALLERGENS", "licenses": licenses, "shared_allergens": shared,
                    "message": "This manufacturing unit also processes: " + ", ".join(shared)
                               + ". Cross-contact is possible even though this product does not list them."}
        return {"status": "CLEAR", "licenses": licenses, "shared_allergens": [],
                "message": "Facility found. No additional major allergens are recorded at this manufacturing unit."}
    except Exception as exc:                                   # defensive: report, never crash the scan
        return {"status": "ERROR", "licenses": [], "message": f"FSSAI facility check could not run ({exc})."}