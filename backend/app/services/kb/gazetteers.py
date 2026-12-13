"""Small reference vocabularies used to check an entity name against its type.

Why data and not a model
------------------------
Extraction is deterministic by default, and the failure this module fixes was
deterministic too: a relation's *slot* decided a name's type, so "funded by
November 2022" made a date a Donor and "enables Rosatom" made a nuclear company
an InterventionType. No model is needed to notice that a month-and-year is not a
donor, or that a name ending in "Ministry" is not a settlement.

The lists below are deliberately small and everyday rather than exhaustive. They
exist to raise precision on the shapes that actually appeared in real corpora,
not to be an authority. A deployment with its own vocabulary should extend these
lists (or rely on the ontology's own concept schemes, which take precedence).

Everything is lower-case and compared casefolded.
"""

from __future__ import annotations

# ----------------------------------------------------------------------
# Countries and territories (common English names and short forms)
# ----------------------------------------------------------------------
COUNTRIES = {
    "afghanistan", "albania", "algeria", "angola", "argentina", "armenia",
    "australia", "austria", "azerbaijan", "bahrain", "bangladesh", "belarus",
    "belgium", "belize", "benin", "bhutan", "bolivia", "bosnia",
    "bosnia and herzegovina", "botswana", "brazil", "brunei", "bulgaria",
    "burkina faso", "burundi", "cambodia", "cameroon", "canada",
    "central african republic", "chad", "chile", "china", "colombia",
    "comoros", "congo", "costa rica", "croatia", "cuba", "cyprus",
    "czech republic", "czechia", "democratic republic of the congo", "denmark",
    "djibouti", "dominican republic", "ecuador", "egypt", "el salvador",
    "equatorial guinea", "eritrea", "estonia", "eswatini", "ethiopia", "fiji",
    "finland", "france", "gabon", "gambia", "georgia", "germany", "ghana",
    "greece", "guatemala", "guinea", "guinea-bissau", "guyana", "haiti",
    "honduras", "hungary", "iceland", "india", "indonesia", "iran", "iraq",
    "ireland", "israel", "italy", "ivory coast", "cote d'ivoire", "jamaica",
    "japan", "jordan", "kazakhstan", "kenya", "kosovo", "kuwait", "kyrgyzstan", "laos",
    "latvia", "lebanon", "lesotho", "liberia", "libya", "lithuania",
    "luxembourg", "madagascar", "malawi", "malaysia", "maldives", "mali",
    "malta", "mauritania", "mauritius", "mexico", "moldova", "mongolia",
    "montenegro", "morocco", "mozambique", "myanmar", "namibia", "nepal",
    "netherlands", "new zealand", "nicaragua", "niger", "nigeria",
    "north korea", "north macedonia", "norway", "oman", "pakistan", "palestine",
    "panama", "papua new guinea", "paraguay", "peru", "philippines", "poland",
    "portugal", "qatar", "romania", "russia", "rwanda", "saudi arabia",
    "senegal", "serbia", "sierra leone", "singapore", "slovakia", "slovenia",
    "somalia", "somaliland", "south africa", "south korea", "south sudan",
    "spain", "sri lanka", "sudan", "sweden", "switzerland", "syria", "taiwan",
    "tajikistan", "tanzania", "thailand", "timor-leste", "togo", "trinidad",
    "tunisia", "turkey", "turkiye", "turkmenistan", "uganda", "ukraine",
    "united arab emirates", "united kingdom", "united states",
    "united states of america", "uruguay", "uzbekistan", "vanuatu",
    "venezuela", "vietnam", "yemen", "zambia", "zimbabwe",
    # Short forms that appear in prose.
    "usa", "us", "uk", "uae", "drc", "car", "south sudan", "west bank",
    "gaza", "gaza strip", "kashmir", "kurdistan", "tibet",
    # Small states and territories that recur in humanitarian reporting and
    # that a hand-written list forgets. A missing country is a document that
    # names nothing, which is exactly the failure this vocabulary exists to
    # prevent.
    "kiribati", "tuvalu", "nauru", "palau", "marshall islands", "micronesia",
    "samoa", "tonga", "solomon islands", "vanuatu", "cook islands", "niue",
    "tokelau", "french polynesia", "new caledonia", "guam", "american samoa",
    "northern mariana islands", "puerto rico", "virgin islands",
    "united states virgin islands", "british virgin islands",
    "turks and caicos islands", "cayman islands", "bermuda", "anguilla",
    "montserrat", "barbados", "bahamas", "grenada", "saint lucia",
    "saint vincent and the grenadines", "dominica", "antigua and barbuda",
    "saint kitts and nevis", "aruba", "curacao", "sint maarten",
    "faroe islands", "greenland", "gibraltar", "isle of man", "jersey",
    "guernsey", "macau", "hong kong", "western sahara", "sao tome and principe",
    "seychelles", "cape verde", "cabo verde", "comoros", "mauritius",
    "maldives", "bhutan", "brunei darussalam", "timor leste",
    "papua new guinea", "federated states of micronesia", "south ossetia",
    "abkhazia", "transnistria", "nagorno-karabakh", "somaliland", "puntland",
    "golan heights", "east jerusalem", "west bank and gaza",
}

# ----------------------------------------------------------------------
# Places: settlements, cities, districts and regions that recur in
# humanitarian corpora. A place keyword or a known place is strong evidence
# for Settlement/Region/GeographicEntity; its absence is not proof against.
# ----------------------------------------------------------------------
PLACES = {
    # East Africa / Horn
    "kakuma", "dadaab", "if o", "dolo", "moyale", "garissa", "mombasa",
    "nairobi", "kisumu", "eldoret", "turkana", "lodwar", "isiolo", "wajir",
    "mandera", "somalia", "mogadishu", "kismayo", "baidoa", "bosaso",
    "hargeisa", "berbera", "burco", "kampala", "gulu", "arua", "adjumani",
    "yumbe", "bidibidi", "kyangwali", "nakivale", "rhino camp",
    "kyaka", "kiryandongo", "juba", "malakal", "bentiu", "wau", "renk",
    "aweil", "rumbek", "bor", "yambio", "torit", "kapoeta", "pibor",
    "addis ababa", "gambella", "asosa", "benishangul", "tigray", "amhara",
    "oromia", "somali region", "dollo ado", "dollo bay", "gode", "jijiga",
    "shimelba", "hitsats", "um raquba", "asmara", "khartoum", "omdurman",
    "bahri", "el fasher", "el geneina", "nyala", "zalengei", "kass",
    "kadugli", "darfur", "kordofan", "blue nile", "white nile", "sennar",
    "gedaref", "port sudan", "kosti", "damazin", "dilling",
    # Great Lakes
    "kinshasa", "goma", "bukavu", "beni", "butembo", "bunia", "kalemie",
    "uvira", "kindu", "lubumbashi", "kananga", "mbuji-mayi", "tshikapa",
    "ituri", "north kivu", "south kivu", "maniema", "tanganyika",
    "kigali", "bujumbura", "cibitoke", "muyinga", "ngara", "kigoma",
    "kasulu", "kibondo", "nduta", "mtendeli", "nyarugusu",
    # Sahel / West Africa
    "bamako", "gao", "timbuktu", "mopti", "segou", "kidal", "menaka",
    "ouagadougou", "dori", "djibo", "kaya", "fada", "gorom-gorom",
    "niamey", "maradi", "zinder", "diffa", "tillaberi", "tahoua",
    "agadez", "maiduguri", "borno", "yobe", "adamawa", "banki", "ngala",
    "pulka", "damasak", "monguno", "gusau", "sokoto", "katsina", "zamfara",
    "abuja", "lagos", "kano", "kaduna", "jos", "makurdi", "benue",
    "n'djamena", "abéché", "abeche", "farchana", "goz beida", "am timan",
    "dakar", "kaolack", "ziguinchor", "nouakchott", "bassikounou", "mbéra",
    "mbera", "conakry", "freetown", "monrovia", "abidjan", "accra",
    "lomé", "cotonou", "porto-novo", "sokodé", "kara", "bangui", "bossangoa",
    "bambari", "berbérati", "berberati", "ouham", "ouaka", "haute-kotto",
    # Middle East
    "damascus", "aleppo", "homs", "hama", "latakia", "idlib", "raqqa",
    "deir ez-zor", "hasakah", "qamishli", "azaz", "afrin", "jarablus",
    "bab al-hawa", "bab al-salam", "atmeh", "sarmada", "maarat al-numan",
    "jisr al-shughur", "tartus", "sweida", "daraa",
    "beirut", "tripoli", "sidon", "tyre", "baalbek", "bekaa", "akkar",
    "amman", "zarqa", "irbid", "mafraq", "azraq", "zaatari", "rukeiban",
    "azraq camp", "gaza", "rafah", "khan younis", "jabalia", "beit hanoun",
    "beit lahiya", "deir al-balah", "gaza city", "hebron", "nablus",
    "ramallah", "jerusalem", "east jerusalem", "jenin", "tubas", "jericho",
    "baghdad", "mosul", "erbil", "dohuk", "sulaymaniyah", "kirkuk", "basra",
    "najaf", "karbala", "anbar", "fallujah", "ramadi", "sinjar", "tal afar",
    "sanaa", "aden", "taiz", "hodeidah", "mukalla", "marib", "saada",
    "ibb", "dhamar", "amran", "hajjah", "al hudaydah",
    "riyadh", "jeddah", "mecca", "medina", "abha", "jazan", "najran",
    "tehran", "tabriz", "mashhad", "isfahan", "shiraz", "ahvaz",
    "ankara", "istanbul", "gaziantep", "hatay", "adana", "mardin",
    "sanliurfa", "kilis", "van", "diyarbakir", "izmir", "bursa",
    # Central / South Asia
    "kabul", "kandahar", "herat", "mazar-i-sharif", "jabal saraj", "kunduz",
    "jalahabad", "jalalabad", "bamyan", "ghazni", "helmand", "nangarhar",
    "islamabad", "karachi", "lahore", "peshawar", "quetta", "chaman",
    "jacobabad", "sukkur", "torkham", "spin boldak",
    "dhaka", "cox's bazar", "teknaf", "ukhiya", "chittagong", "sylhet",
    "kutupalong", "balukhali", "nayapara", "camp 1", "camp 4",
    "colombo", "jaffna", "batticaloa", "trincomalee", "kathmandu",
    "delhi", "new delhi", "mumbai", "kolkata", "chennai", "bengaluru",
    # Europe / Eurasia
    "kyiv", "kiev", "kharkiv", "odesa", "odessa", "dnipro", "zaporizhzhia",
    "mariupol", "kherson", "mykolaiv", "lviv", "vinnytsia", "poltava",
    "chernihiv", "sumy", "donetsk", "luhansk", "donbas", "crimea",
    "minsk", "grodno", "brest", "chisinau", "tiraspol", "tbilisi",
    "batumi", "sukhumi", "tskhinvali", "yerevan", "baku", "ganja",
    "moscow", "st petersburg", "rostov", "belgorod", "kursk", "voronezh",
    "warsaw", "krakow", "przemysl", "lublin", "vilnius", "riga", "tallinn",
    "helsinki", "stockholm", "oslo", "copenhagen", "berlin", "hamburg",
    "munich", "frankfurt", "cologne", "paris", "marseille", "lyon", "lille",
    "calais", "dunkirk", "brussels", "amsterdam", "rotterdam", "the hague",
    "london", "manchester", "birmingham", "glasgow", "edinburgh", "dover",
    "rome", "milan", "naples", "bari", "sicily", "lampedusa", "athens",
    "thessaloniki", "lesbos", "chios", "samos", "kos", "madrid", "barcelona",
    "valencia", "malaga", "lisbon", "porto", "vienna", "budapest", "prague",
    "bratislava", "ljubljana", "zagreb", "belgrade", "sarajevo", "skopje",
    "tirana", "pristina", "podgorica", "bucharest", "sofia", "plovdiv",
    "istanbul", "edirne", "malatya", "kahramanmaras", "iskenderun",
    # Americas
    "washington", "new york", "chicago", "los angeles", "houston", "miami",
    "san diego", "el paso", "brownsville", "laredo", "del rio", "tijuana",
    "mexico city", "guatemala city", "san salvador", "tegucigalpa",
    "san pedro sula", "managua", "san jose", "panama city", "bogota",
    "medellin", "cali", "cucuta", "arauca", "norte de santander",
    "quibdo", "tumaco", "buenaventura", "caracas", "maracaibo", "cumana",
    "guayaquil", "quito", "lima", "trujillo", "la paz", "santa cruz",
    "cochabamba", "asuncion", "santiago", "buenos aires", "montevideo",
    "port-au-prince", "gonaives", "cap-haitien", "les cayes", "jeremie",
    "santo domingo", "havana", "kingston", "port of spain",
    # Oceania
    "sydney", "melbourne", "brisbane", "perth", "auckland", "wellington",
    "port moresby", "suva", "honiara", "port vila",
}

# ----------------------------------------------------------------------
# Given names and titles — enough to tell "Marco Rubio" from "El Fasher".
# ----------------------------------------------------------------------
GIVEN_NAMES = {
    "abdul", "abdullah", "abraham", "abu", "adam", "adama", "ahmad",
    "ahmed", "aisha", "akram", "alain", "albert", "alberto", "alexander",
    "alexandre", "alexei", "ali", "alice", "amadou", "amina", "amin", "amir",
    "amy", "andrea", "andrew", "andrey", "angela", "anna", "anne", "antony",
    "antonio", "arif", "arthur", "ashraf", "ayman", "aziz", "bakary",
    "barack", "bashar", "benjamin", "bernard", "bilal", "boris", "brendan",
    "brian", "bruce", "carlos", "catherine", "charles", "chris", "christian",
    "christine", "claire", "colin", "daniel", "david", "dawn", "deborah",
    "denis", "diana", "dmitry", "donald", "edward", "elena", "elias",
    "elizabeth", "emmanuel", "eric", "ernest", "esther", "fatima", "filippo",
    "francis", "francisco", "frank", "gabriel", "george", "gerald", "gordon",
    "gregory", "hassan", "hamid", "hannah", "harry", "heather", "helen",
    "henry", "hillary", "hussein", "ian", "ibrahim", "idris", "imran",
    "irene", "isaac", "isabel", "ismail", "ivan", "jack", "jacob", "james",
    "jan", "jane", "janet", "javier", "jean", "jennifer", "jeremy", "jessica",
    "jim", "joachim", "joe", "john", "jonathan", "jorge", "jose", "joseph",
    "juan", "julia", "julian", "kamal", "karim", "karen", "kate", "katherine",
    "kevin", "khaled", "kim", "laura", "laurent", "leonard", "liam", "linda",
    "lisa", "louis", "lucia", "luis", "mamadou", "manuel", "marc", "marco",
    "marcus", "margaret", "maria", "mario", "mark", "marta", "martin",
    "mary", "mashal", "matthew", "maya", "mehdi", "michael", "michelle",
    "miguel", "mike", "mohamed", "mohammad", "mohammed", "mona", "moussa",
    "muhammad", "mustafa", "nadia", "nancy", "naomi", "natalia", "nathan",
    "nicholas", "nicolas", "nina", "noor", "olga", "omar", "oscar", "osman",
    "pascal", "patricia", "patrick", "paul", "paula", "pavel", "pedro",
    "peter", "philip", "pierre", "rachel", "rafael", "rahma", "raj", "ralph",
    "ram", "ravi", "raymond", "rebecca", "richard", "robert", "roberto",
    "roger", "ronald", "ruth", "saeed", "salah", "salim", "sam", "samira",
    "samuel", "sandra", "sara", "sarah", "saul", "sergei", "sergio", "shamim",
    "sharon", "simon", "sofia", "stefan", "stephen", "steve", "steven",
    "stuart", "susan", "tanya", "tariq", "tedros", "teresa", "thomas",
    "timothy", "tobias", "tom", "tomas", "tony", "victor", "victoria",
    "vladimir", "volodymyr", "walid", "walter", "william", "yasin", "youssef",
    "yusuf", "yulia", "yuri", "zainab", "zelensky", "zoe",
}

HONORIFICS = {
    "mr", "mrs", "ms", "dr", "prof", "sir", "dame", "lord", "lady",
    "president", "minister", "secretary", "ambassador", "general", "colonel",
    "captain", "sheikh", "imam", "father", "sister",
}

# ----------------------------------------------------------------------
# Organisations: keywords and known actors
# ----------------------------------------------------------------------
ORG_KEYWORDS = {
    "agency", "agencies", "association", "authority", "bank", "board",
    "bureau", "centre", "center", "coalition", "college", "committee",
    "commission", "congress", "consortium", "corps", "council", "court",
    "department", "directorate", "division", "foundation", "fund", "group",
    "institute", "institution", "ministry", "mission", "movement", "network",
    "office", "organisation", "organization", "partners", "partnership",
    "programme", "program", "secretariat", "service", "services", "society",
    "syndicate", "union", "university", "working group",
}

KNOWN_ORGS = {
    "unhcr", "unicef", "undp", "unep", "unfpa", "unops", "unrwa", "wfp",
    "who", "un", "united nations", "fao", "ilo", "iom", "ocha", "unmas",
    "undss", "unsco", "dpp", "dpo", "un women", "unaids", "unhabitat",
    "unfccc", "unido", "unesco", "unitar", "unv", "wbank", "world bank",
    "imf", "ifrc", "icrc", "msf", "oxfam", "save the children", "care",
    "mercy corps", "nrc", "drc", "irc", "plan international", "actionaid",
    "caritas", "catholic relief services", "world vision", "solidarites",
    "acted", "concern", "goalkeepers", "echo", "dg echo", "eu", "european union",
    "european commission", "usa", "usaid", "us state department", "dfid",
    "fcdo", "giz", "sida", "norad", "sdc", "bprm", "jica", "koica",
    "global fund", "gavi", "cepi", "ifad", "unhcr kenya", "unhcr somalia",
    "red cross", "red crescent", "kenya red cross", "syrian arab red crescent",
    "african union", "au", "igad", "ecowas", "sadc", "asean", "nato",
    "osce", "coe", "icc", "icj", "world trade organization", "wto",
    "world health organization", "world food programme",
    "united nations high commissioner for refugees",
    "united nations children's fund", "united nations childrens fund",
    "international organization for migration",
    "office for the coordination of humanitarian affairs",
    "food and agriculture organization",
    "united nations development programme",
    "united nations office for project services",
    "united nations relief and works agency",
    "international federation of red cross and red crescent societies",
    "international committee of the red cross",
    "google", "microsoft", "meta", "amazon", "openai", "tesla", "spacex",
    "rosatom", "gazprom", "lukoil", "aramco", "sinopec", "cnooc",
    "wagner", "blackwater", "academi", "g4s", "dyncorp",
}

# Armed groups and political movements are actors, never places or interventions.
ARMED_GROUPS = {
    "hezbollah", "hizbollah", "hamas", "islamic jihad", "al-shabaab",
    "al shabaab", "shabaab", "boko haram", "iswap", "iswaj", "islamic state",
    "isis", "isil", "daesh", "aqap", "aqim", "jnim", "ansar al-islam",
    "ansarallah", "houthi", "houthis", "rsf", "rapid support forces",
    "janjaweed", "m23", "adf", "fla", "sudan liberation army", "sla",
    "juba peace agreement", "splm", "splm-io", "spla", "sspdf",
    "taliban", "haqqani network", "lashkar-e-taiba", "tehrik-e-taliban",
    "pkk", "ypg", "sdf", "syrian democratic forces", "free syrian army",
    "al-nusra", "hayat tahrir al-sham", "hts", "national resistance front",
    "wagner group", "african corps", "janjaweed militia",
}

# ----------------------------------------------------------------------
# Donors
# ----------------------------------------------------------------------
DONOR_NAMES = {
    "usa", "united states", "usaid", "bprm", "state department",
    "united kingdom", "uk", "dfid", "fcdo", "eu", "european union",
    "european commission", "echo", "dg echo", "european civil protection",
    "european civil protection and humanitarian aid operations",
    "eu delegation", "european union delegation", "delegation of the european union",
    "germany", "giz", "bmz", "france", "afd", "japan", "jica", "mofa",
    "canada", "global affairs canada", "sweden", "sida", "norway", "norad",
    "denmark", "danida", "netherlands", "dutch ministry of foreign affairs",
    "switzerland", "sdc", "australia", "dfat", "belgium", "ireland",
    "italy", "spain", "aecid", "finland", "luxembourg", "new zealand",
    "south korea", "koica", "china", "qatar", "saudi arabia", "kuwait",
    "uae", "united arab emirates", "turkey", "kuwait fund", "isdb",
    "islamic development bank", "world bank", "asian development bank",
    "african development bank", "gates foundation", "ford foundation",
    "open society foundations", "rockefeller foundation", "mastercard foundation",
    "wellcome trust", "novo nordisk foundation", "iks", "ifrc",
}

DONOR_KEYWORDS = {
    "donor", "foundation", "fund", "trust", "philanthropy", "charitable",
}

# ----------------------------------------------------------------------
# Interventions: aliases for the controlled categories. The ontology's own
# concept scheme takes precedence; these cover the vocabulary corpora use.
# ----------------------------------------------------------------------
INTERVENTION_ALIASES = {
    "protection": "protection",
    "protection monitoring": "protection",
    "child protection": "protection",
    "gbv": "protection",
    "gender-based violence": "protection",
    "sexual and gender-based violence": "protection",
    "sgbv": "protection",
    "psea": "protection",
    "protection from sexual exploitation and abuse": "protection",
    "psychosocial support": "protection",
    "mhpss": "protection",
    "mental health and psychosocial support": "protection",
    "shelter": "shelter and settlement",
    "shelter and settlement": "shelter and settlement",
    "settlement": "shelter and settlement",
    "wash": "water, sanitation and hygiene",
    "water": "water, sanitation and hygiene",
    "sanitation": "water, sanitation and hygiene",
    "hygiene": "water, sanitation and hygiene",
    "water, sanitation and hygiene": "water, sanitation and hygiene",
    "water sanitation and hygiene": "water, sanitation and hygiene",
    "health": "health and nutrition",
    "nutrition": "health and nutrition",
    "health and nutrition": "health and nutrition",
    "primary health care": "health and nutrition",
    "phc": "health and nutrition",
    "education": "education",
    "education in emergencies": "education",
    "ei": "education",
    "livelihoods": "livelihoods",
    "livelihood": "livelihoods",
    "food security": "food security",
    "food assistance": "food security",
    "cash": "cash assistance",
    "cash assistance": "cash assistance",
    "cash-based intervention": "cash assistance",
    "cash based intervention": "cash assistance",
    "cbi": "cash assistance",
    "voucher": "cash assistance",
    "energy": "energy",
    "clean cooking": "energy",
    "cccm": "camp coordination and camp management",
    "camp management": "camp coordination and camp management",
    "camp coordination": "camp coordination and camp management",
    "logistics": "logistics",
    "telecommunications": "emergency telecommunications",
    "emergency telecommunications": "emergency telecommunications",
    "mine action": "mine action",
    "demining": "mine action",
    "eore": "mine action",
    "rule of law": "rule of law",
    "peacebuilding": "peacebuilding",
    "early recovery": "early recovery",
    "durable solutions": "durable solutions",
    "resettlement": "durable solutions",
    "reintegration": "durable solutions",
    "legal assistance": "protection",
}

# ----------------------------------------------------------------------
# Words that are never a name on their own.
# ----------------------------------------------------------------------
GENERIC_NON_NAMES = {
    "the", "a", "an", "this", "that", "these", "those", "it", "they", "we",
    "he", "she", "his", "her", "their", "our", "its", "there", "here",
    "and", "or", "but", "if", "when", "while", "because", "which", "who",
    "what", "why", "how", "where", "order", "key", "problem", "annual",
    "draft", "renewed", "domains", "note", "source", "subject", "yes", "no",
    "standard", "calculation", "age", "overview", "summary", "introduction",
    "background", "conclusion", "recommendations", "references", "annex",
    "appendix", "contents", "table", "figure", "chapter", "section",
    "page", "total", "country", "countries", "region", "regions", "sector",
    "sectors", "objective", "objectives", "outcome", "outcomes", "output",
    "outputs", "indicator", "indicators", "activity", "activities",
    "programme", "program", "project", "projects", "report", "reports",
    "person", "persons", "people", "population", "populations", "group",
    "groups", "team", "teams", "unit", "units", "office", "offices",
    "government", "ministry", "department", "agency", "organisation",
    "organization", "partner", "partners", "donor", "donors", "funding",
    "budget", "cost", "costs", "result", "results", "target", "targets",
    "figure", "figures", "data", "information", "analysis", "assessment",
    "evaluation", "review", "mission", "operation", "operations", "response",
    "crisis", "situation", "emergency", "humanitarian", "development",
    "support", "services", "service", "capacity", "protection", "health",
    "education", "shelter", "water", "sanitation", "hygiene", "nutrition",
    "food", "security", "livelihoods", "energy", "logistics", "access",
    "increase", "decrease", "decline", "rise", "fall", "sharp increase",
    "sharp decrease", "significant increase", "significant decrease",
    "ability", "capacity", "number", "proportion", "percentage", "share",
    "level", "rate", "ratio", "amount", "value", "extent", "lack", "need",
    "needs", "trend", "trends", "change", "changes", "improvement",
    "deterioration", "gap", "gaps", "risk", "risks", "issue", "issues",
    "challenge", "challenges", "opportunity", "opportunities", "priority",
    "priorities", "focus", "approach", "framework", "process", "plan",
    "strategy", "policy", "guideline", "guidelines", "standard", "standards",
}

MONTHS = {
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
    "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct",
    "nov", "dec",
}

QUARTERS = {"q1", "q2", "q3", "q4", "h1", "h2"}

SCALE_WORDS = {
    "million", "billion", "thousand", "hundred", "trillion", "bn", "mn",
    "percent", "per", "cent", "k", "mt", "kg", "km", "sq", "m2", "ha",
}


# ----------------------------------------------------------------------
# ISO 3166-1 alpha-2 → the English name this corpus uses
# ----------------------------------------------------------------------
# IATI publishes countries by two-letter code (recipient-country/@code), while
# every other pass in the pipeline — and a curator — speaks the country's name.
# Without this map an IATI country claim cannot become a node: "KE" fails the
# ontology's name rules, so the fact was dropped and the 101 country claims in
# UNHCR's 2025 export produced nothing.
#
# The names are the ones COUNTRIES already holds, so a mapped value passes the
# same validation as a gazetteer hit. The list is the set of codes that actually
# appear in UNHCR's export; extending it is a one-line change.
ISO2_COUNTRY = {
    "AF": "Afghanistan", "AL": "Albania", "AM": "Armenia", "AO": "Angola",
    "AR": "Argentina", "AU": "Australia", "AZ": "Azerbaijan",
    "BA": "Bosnia and Herzegovina", "BD": "Bangladesh", "BE": "Belgium",
    "BF": "Burkina Faso", "BG": "Bulgaria", "BI": "Burundi", "BR": "Brazil",
    "BY": "Belarus", "CA": "Canada", "CD": "Democratic Republic of the Congo",
    "CF": "Central African Republic", "CG": "Congo", "CI": "Ivory Coast",
    "CM": "Cameroon", "CN": "China", "CO": "Colombia", "CR": "Costa Rica",
    "CY": "Cyprus", "DE": "Germany", "DJ": "Djibouti", "DZ": "Algeria",
    "EC": "Ecuador", "EG": "Egypt", "EH": "Western Sahara", "ER": "Eritrea",
    "ES": "Spain", "ET": "Ethiopia", "FR": "France", "GB": "United Kingdom",
    "GE": "Georgia", "GR": "Greece", "GT": "Guatemala", "HN": "Honduras",
    "HR": "Croatia", "HU": "Hungary", "ID": "Indonesia", "IL": "Israel",
    "IN": "India", "IQ": "Iraq", "IR": "Iran", "IT": "Italy", "JO": "Jordan",
    "JP": "Japan", "KE": "Kenya", "KR": "South Korea", "KZ": "Kazakhstan",
    "LB": "Lebanon", "LY": "Libya", "MA": "Morocco", "MD": "Moldova",
    "ME": "Montenegro", "MK": "North Macedonia", "ML": "Mali", "MM": "Myanmar",
    "MR": "Mauritania", "MT": "Malta", "MW": "Malawi", "MX": "Mexico",
    "MY": "Malaysia", "MZ": "Mozambique", "NE": "Niger", "NG": "Nigeria",
    "NP": "Nepal", "PA": "Panama", "PE": "Peru", "PH": "Philippines",
    "PK": "Pakistan", "PL": "Poland", "RO": "Romania", "RS": "Serbia",
    "RU": "Russia", "RW": "Rwanda", "SA": "Saudi Arabia", "SD": "Sudan",
    "SE": "Sweden", "SN": "Senegal", "SO": "Somalia", "SS": "South Sudan",
    "SV": "El Salvador", "SY": "Syria", "TD": "Chad", "TH": "Thailand",
    "TN": "Tunisia", "TR": "Turkey", "TZ": "Tanzania", "UA": "Ukraine",
    "UG": "Uganda", "US": "United States", "VE": "Venezuela", "XK": "Kosovo",
    "YE": "Yemen", "ZA": "South Africa", "ZM": "Zambia", "ZW": "Zimbabwe",
}


def country_name_for_iso2(code: str) -> str:
    """The corpus name for an ISO alpha-2 code, or "" when it is not known."""
    return ISO2_COUNTRY.get((code or "").strip().upper(), "")
