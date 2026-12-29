"""Shared deterministic scope suggestions. Never confirms a classification or writes to a case."""
from __future__ import annotations

import re

FOOD_KEYWORDS: dict[str, tuple[str, ...]] = {
    "AI":   ("animal farming", "livestock farming", "cattle farm", "poultry farm", "egg farm", "dairy farm"),
    "AII":  ("fish farming", "farming of fish", "aquaculture", "seafood farming", "farming of seafood"),
    "BI":   ("plant handling", "harvesting fruit", "harvesting vegetable", "crop handling"),
    "BII":  ("grain handling", "pulse handling", "grain storage", "pulse storage"),
    "CI":   ("meat processing", "meat product", "poultry processing", "fish processing", "seafood processing",
             "dairy processing", "milk processing", "yogurt production", "cheese production", "ice cream production",
             "egg processing", "döner", "doner", "kebap", "kebab", "et işleme", "et ürünü", "et ürünleri"),
    "CII":  ("fresh juice", "fresh vegetable", "cut vegetable", "fresh produce", "perishable plant", "fresh fruit"),
    "CIII": ("ready meal", "sandwich", "mixed perishable", "prepared food", "ready-to-eat", "ready to eat",
             "hazır yemek", "hazır gıda", "hazır tüketim", "tüketime hazır"),
    "CIV":  ("confection", "confectionery", "chocolate", "candy", "biscuit", "cookie", "snack", "chip", "cracker",
             "canned", "ambient", "dried", "cereal", "flour", "rice", "pasta", "edible oil",
             "sauce", "condiment", "frozen", "beverage", "juice in carton", "soft drink", "bottled water",
             "coffee", "tea", "cake", "tortilla", "bread", "bakery", "pastry", "wrap", "gluten",
             "noodle", "wafer"),
    "D":    ("animal feed", "pet food", "feedstuff"),
    "E":    ("catering", "restaurant", "canteen", "food service", "hospitality kitchen",
             "yemek hizmeti", "restoran", "kantin"),
    "FI":   ("food retail", "food wholesale", "supermarket", "grocer", "grocery"),
    "FII":  ("food broker", "food distribution", "food trader"),
    "G":    ("food storage", "cold chain", "food logistics", "food warehousing"),
    "H":    ("food service support", "food transport service", "transport support"),
    "I":    ("food packaging", "packaging material", "food contact material"),
    "J":    ("food equipment", "processing equipment", "vending machine"),
    "K":    ("food chemical", "food additive", "ingredient manufacture", "food enzyme", "vitamin"),
    "BIII": ("plant pre-process", "plant pre-processing", "cleaning of plant", "sorting plant", "packing whole plant"),
    "C0":   ("slaughter", "slaughtering", "slaughterhouse", "abattoir", "animal primary", "kesimhane", "hayvan kesimi"),
}

# Scope text → EA code keyword map (IAF EA 1–39, per TÜRKAK R40.01 / IAF MD 1)
# Keys are the official IAF EA code numbers. Keyword sets derived from NACE Rev.2 sub-sectors.
EA_KEYWORDS: dict[int, tuple[str, ...]] = {
    # EA 1  – Agriculture, forestry and fishing (NACE 01, 02, 03)
    1:  ("agriculture", "farming", "horticulture", "fishery", "aquaculture",
              "forestry", "livestock", "poultry", "crop", "harvest", "animal husbandry"),

    # EA 2  – Mining and quarrying (NACE 05–09)
    2:  ("mining", "quarrying", "coal mining", "coal extraction", "oil extraction", "gas extraction",
              "mineral extraction", "stone quarry", "gravel extraction", "sand extraction"),

    # EA 3  – Food products, beverages and tobacco (NACE 10, 11, 12)
    3:  ("food", "beverage", "tobacco", "bakery", "confectionery", "dairy", "meat",
              "cake", "tortilla", "snack", "sandwich", "pastry", "bread", "milling", "brewing",
              "gluten", "biscuit", "cookie", "cracker", "noodle", "pasta production",
              "fruit", "nut", "dried fruit", "nuts", "vegetable", "spice", "herb", "grain",
              "cereal", "flour", "sugar", "chocolate", "candy", "jam", "sauce", "condiment",
              "olive", "oil production", "bottling", "canning", "packaging food", "food production",
              "food processing", "food manufacturing", "food storage", "halal", "organic food"),

    # EA 4  – Textiles and textile products (NACE 13, 14)
    4:  ("textile", "clothing", "apparel", "garment", "fabric", "weaving", "knitting",
              "yarn", "thread", "embroidery", "fashion", "tailor", "sewing"),

    # EA 5  – Leather and leather products (NACE 15)
    5:  ("leather", "tanning", "hide processing", "skin processing",
              "leather goods", "leatherwork", "footwear"),

    # EA 6  – Wood and wood products (NACE 16)
    6:  ("wood", "timber", "sawmill", "lumber", "furniture", "carpentry", "joinery",
              "plywood", "particleboard", "woodworking"),

    # EA 7  – Pulp, paper and paper products (NACE 17)
    7:  ("paper", "pulp", "paperboard", "cardboard", "packaging material",
              "paper manufacturing", "cellulose", "tissue paper", "stationery"),

    # EA 8  – Publishing companies (NACE 58.1, 59.2)
    8:  ("publishing", "book publisher", "journal publisher", "book publishing", "journal publishing", "sound recording",
              "music publishing"),

    # EA 9  – Printing companies (NACE 18)
    9:  ("printing", "print shop", "offset printing", "digital printing",
              "flexography", "gravure", "screen printing", "print production"),

    # EA 10 – Manufacture of coke and refined petroleum products (NACE 19)
    10: ("coke production", "coke manufacture", "petroleum refinery", "oil refinery",
              "refining", "fuel production", "refined petroleum"),

    # EA 11 – Nuclear fuel (NACE 24.46)
    11: ("nuclear", "nuclear fuel", "uranium", "radioactive", "atomic energy"),

    # EA 12 – Chemicals, chemical products and fibres (NACE 20)
    12: ("chemical", "petrochemical", "fertilizer", "pesticide", "dye", "pigment",
              "adhesive", "paint", "coating", "varnish", "ink", "detergent",
              "industrial chemical", "synthetic fibre", "resin", "cosmetic"),

    # EA 13 – Pharmaceuticals (NACE 21)
    13: ("pharmaceutical", "medicine", "drug manufacturing", "medication",
              "biopharmaceutical", "vaccine", "active pharmaceutical", "api"),

    # EA 14 – Rubber and plastic products (NACE 22)
    14: ("rubber", "plastic", "polymer", "composite", "silicone", "elastomer",
              "plastic moulding", "injection moulding", "rubber product"),

    # EA 15 – Non-metallic mineral products (NACE 23, excl. 23.5/23.6)
    15: ("glass", "ceramic", "stone", "mineral product", "tile", "brick",
              "refractory", "abrasive", "porcelain", "fireclay", "insulation material"),

    # EA 16 – Concrete, cement, lime, plaster (NACE 23.5, 23.6)
    16: ("concrete", "cement", "lime", "plaster", "mortar", "readymix", "ready-mix",
              "precast", "aggregate", "asphalt"),

    # EA 17 – Basic metals and fabricated metal products (NACE 24 excl. 24.46, 25 excl. 25.4, 33.11)
    17: ("metal", "steel", "aluminium", "aluminum", "copper", "iron", "zinc",
              "foundry", "forging", "casting", "metallurgy", "welding", "sheet metal",
              "metal fabrication", "structural steel", "metal product", "wire drawing",
              "pipe fitting"),

    # EA 18 – Machinery and equipment (NACE 25.4, 28, 30.4, 33.12, 33.2)
    18: ("machinery", "equipment manufacturing", "pump", "compressor", "valve",
              "industrial equipment", "machine tool", "lifting equipment",
              "agricultural machinery", "food processing machinery", "mechanical engineering"),

    # EA 19 – Electrical and optical equipment (NACE 26, 27, 33.13, 33.14, 95.1)
    19: ("electrical", "electronics", "semiconductor", "circuit board", "pcb",
              "electronic component", "optical equipment", "lighting", "motor",
              "transformer", "switchgear", "instrumentation", "measurement equipment",
              "optical instrument"),

    # EA 20 – Shipbuilding (NACE 30.1, 33.15)
    20: ("shipbuilding", "ship repair", "marine vessel", "yacht", "boat building",
              "naval", "offshore platform", "marine engineering"),

    # EA 21 – Aerospace (NACE 30.3, 33.16)
    21: ("aerospace", "aircraft", "aviation", "spacecraft", "satellite",
              "helicopter", "aeronautical"),

    # EA 22 – Other transport equipment (NACE 29, 30.2, 30.9, 33.17)
    22: ("automotive", "vehicle", "car", "truck", "bus", "motorcycle",
              "auto component", "rail vehicle", "locomotive", "tram",
              "transport equipment manufacturing"),

    # EA 23 – Manufacturing not elsewhere classified (NACE 31, 32, 33.19)
    23: ("furniture manufacturing", "jewellery", "musical instrument", "toy",
              "sport equipment", "sign making", "miscellaneous manufacturing"),

    # EA 24 – Recycling (NACE 38.3)
    24: ("recycling", "scrap", "secondary raw material", "material recovery",
              "waste recycling", "metal recycling", "paper recycling"),

    # EA 25 – Electricity supply (NACE 35.1)
    25: ("electricity generation", "power plant", "power generation", "solar power",
              "wind power", "hydroelectric", "electricity supply", "grid operator"),

    # EA 26 – Gas supply (NACE 35.2)
    26: ("gas supply", "gas distribution", "natural gas", "lpg", "gas network"),

    # EA 27 – Water supply (NACE 35.3, 36)
    27: ("water supply", "water treatment", "water distribution", "drinking water",
              "water utility", "irrigation"),

    # EA 28 – Construction (NACE 41, 42, 43)
    28: ("construction", "building", "civil engineering", "infrastructure",
              "contractor", "installation services", "demolition", "real estate development",
              "building contractor", "road construction", "bridge construction", "earthworks"),

    # EA 29 – Wholesale and retail trade (NACE 45, 46, 47, 95.2)
    29: ("wholesale", "retail", "trade", "distribution", "import", "export",
              "commerce", "sales", "marketing", "medical device", "medical supplies",
              "medical equipment", "spare parts", "dealership", "reseller", "supplier",
              "procurement", "motor vehicle trade", "consumer goods", "merchandise"),

    # EA 30 – Hotels and restaurants (NACE 55, 56)
    30: ("hotel", "restaurant", "catering", "hospitality", "tourism",
              "accommodation", "food service", "canteen", "cafeteria", "resort"),

    # EA 31 – Transport, storage and communication (NACE 49, 50, 51, 52, 53, 61)
    31: ("transport", "logistics", "freight", "courier", "shipping", "warehousing",
              "supply chain", "postal", "air transport", "road transport", "rail transport",
              "sea transport", "telecommunication", "telecom", "internet service provider", "isp"),

    # EA 32 – Financial intermediation; real estate; renting (NACE 64, 65, 66, 68, 77)
    32: ("financial", "banking", "insurance", "investment", "fintech",
              "asset management", "real estate", "property", "leasing", "renting equipment"),

    # EA 33 – Information technology (NACE 58.2, 62, 63.1)
    33: ("information technology", "it service", "data centre", "cloud",
              "managed services", "software", "software house", "it consulting",
              "technology consulting", "saas", "data processing", "web development",
              "cybersecurity"),

    # EA 34 – Engineering services (NACE 71, 72, 74 excl. 74.2/74.3)
    34: ("engineering services", "technical consulting", "testing laboratory",
              "inspection services", "research and development", "r&d", "technical services",
              "design engineering", "architectural", "surveying", "scientific research"),

    # EA 35 – Other services (NACE 69, 70, 73, 74.2, 74.3, 78, 80, 81, 82)
    35: ("management consulting", "business services", "legal services", "advisory",
              "accounting", "audit firm", "market research", "advertising agency",
              "photography", "translation", "staffing", "security services",
              "facility management", "cleaning company", "office support"),

    # EA 36 – Public administration (NACE 84)
    36: ("public administration", "government services", "government agency",
              "ministry", "public authority", "state institution"),

    # EA 37 – Education (NACE 85)
    37: ("education", "training", "school", "university", "academy", "e-learning",
              "vocational training", "language school", "tutoring"),

    # EA 38 – Health and social work (NACE 75, 86, 87, 88)
    38: ("healthcare", "hospital", "clinic", "medical services", "diagnostic laboratory",
              "diagnostic", "acupuncture", "physiotherapy", "therapy", "chiropractic",
              "optometry", "pharmacy", "health centre", "health center", "medical centre",
              "medical center", "health services", "patient care", "outpatient",
              "veterinary", "social work", "nursing home", "rehabilitation", "dental"),

    # EA 39 – Other social services (NACE 37, 38.1/38.2, 39, 59–60, 63.9, 79, 90–96)
    39: ("waste collection", "sewage", "remediation", "film production",
              "media production", "broadcasting", "radio", "television",
              "libraries", "museums", "sports", "recreation", "fitness",
              "membership organisation", "beauty", "laundry", "personal services",
              "travel agency", "cultural activities", "entertainment"),
}

_QMS_HIGH = {1, 2, 3, 10, 11, 12, 13, 14, 16, 18, 19, 20, 21, 24, 25, 26, 28, 38}
_QMS_LOW = {4, 5, 7, 8, 29, 30, 32, 33, 35, 37}
_EMS_HIGH = {2, 5, 7, 9, 10, 12, 13, 15, 16, 17, 20, 24, 25, 26, 28, 39}
_EMS_LOW = {8, 29, 30, 33, 34, 35, 37, 38}
_EMS_LIMITED = {32, 36}
_OHS_HIGH = {1, 2, 10, 12, 13, 17, 20, 24, 25, 28, 39}
_OHS_LOW = {8, 29, 30, 32, 33, 35, 36, 37}

def _highest_category(categories: list[str], *, allow_limited: bool) -> str:
    order = {"Limited": 0, "Low": 1, "Medium": 2, "High": 3}
    if not categories:
        return "Medium"
    selected = max(categories, key=lambda value: order.get(value, 2))
    if selected == "Limited" and not allow_limited:
        return "Low"
    return selected


def category_for_standard(standard: str, codes: list[int], scope: str) -> str:
    text = scope.casefold()
    if standard == "QMS":
        values = ["High" if c in _QMS_HIGH else "Low" if c in _QMS_LOW else "Medium" for c in codes]
        if any(word in text for word in ("nuclear", "pharmaceutical", "high-rise", "load-bearing")):
            values.append("High")
        return _highest_category(values, allow_limited=False)
    if standard == "EMS":
        values = [
            "High" if c in _EMS_HIGH else "Limited" if c in _EMS_LIMITED
            else "Low" if c in _EMS_LOW else "Medium"
            for c in codes
        ]
        if any(word in text for word in ("tanning", "tannery", "tabakhane", "deri işleme", "hazardous waste", "wastewater", "smelting")):
            values.append("High")
        return _highest_category(values, allow_limited=True)
    if standard == "OHSMS":
        values = ["High" if c in _OHS_HIGH else "Low" if c in _OHS_LOW else "Medium" for c in codes]
        if any(word in text for word in ("tanning", "tannery", "tabakhane", "deri işleme", "dyeing", "boyama", "dye house", "explosive", "major accident")):
            values.append("High")
        return _highest_category(values, allow_limited=False)
    return "Medium"


def _service_ea_candidates(text: str) -> list[int]:
    """Match work performed, not a product mention or a company name."""
    candidates = []
    if re.search(
        r"\b(?:install(?:ation|ing|s)?|montaj)\b.{0,55}\b(?:electronic security|security systems?|"
        r"alarm systems?|cctv|access control|elektronik güvenlik|alarm sistem)", text
    ) or re.search(
        r"\b(?:electronic security|security systems?|alarm systems?|cctv|access control|"
        r"elektronik güvenlik|alarm sistem\w*)\b.{0,35}\b(?:installation|montaj\w*|kurulum\w*)\b", text
    ):
        candidates.append(28)
    if re.search(
        r"\b(?:general cleaning|building cleaning|cleaning services?|reception (?:and information desk )?"
        r"(?:staff|personnel|services?)|provision of personnel|staffing services?|"
        r"genel temizlik|temizlik hizmet\w*|personel temini|danışma hizmet\w*)\b", text
    ):
        candidates.append(35)
    return candidates


# In "production and sales of industrial, food, feed and pharmaceutical
# chemicals" the list qualifies one product. It is not evidence that this
# manufacturer also makes food, makes medicines or trades third-party goods.
_CHEMICAL_PRODUCTION = re.compile(
    r"\b(?:production|manufactur(?:e|ing))\s+(?:(?:and|&)\s+sales?\s+)?of\s+"
    r"(?P<uses>(?:(?:industrial|food|feed|pharmaceutical|food-grade|feed-grade)"
    r"(?:\s*[,/&]\s*|\s+)(?:and\s+)?){1,8})(?:bio)?chemicals?\b"
)


def _patterns(mapping):
    # Match complete words (including common inflections). "steam", "price"
    # and "business" are not evidence for tea, rice or buses.
    return {
        code: re.compile(r"\b(?:" + "|".join(map(re.escape, keywords)) + r")(?:s|es)?\b")
        for code, keywords in mapping.items()
    }


_FOOD_PATTERNS = _patterns(FOOD_KEYWORDS)
_EA_PATTERNS = _patterns(EA_KEYWORDS)


def _activity(scope: str) -> tuple[str, bool]:
    text = " ".join(scope.casefold().replace("i\u0307", "i").split())
    food_chemicals = False

    def chemical_product(match: re.Match) -> str:
        nonlocal food_chemicals
        if not re.search(r"\b(?:food|feed)\b", match["uses"]):
            return match[0]
        food_chemicals = True
        return "chemical production"

    text = _CHEMICAL_PRODUCTION.sub(chemical_product, text)
    return text, food_chemicals


def infer_food_categories(scope: str) -> list[str]:
    text, food_chemicals = _activity(scope)
    # Do not count the "food service" part of a support activity as catering.
    catering_text = re.sub(r"\bfood service support\b", "", text)
    return [
        code for code, pattern in _FOOD_PATTERNS.items()
        if (code == "K" and food_chemicals) or pattern.search(catering_text if code == "E" else text)
    ]


def infer_ea_codes(scope: str) -> list[int]:
    text, _ = _activity(scope)
    codes = {code for code, pattern in _EA_PATTERNS.items() if pattern.search(text)}
    codes.update(_service_ea_candidates(text))
    if not codes and re.search(r"\b(?:consulting|cleaning)\b", text):
        codes.add(35)
    return sorted(codes)
