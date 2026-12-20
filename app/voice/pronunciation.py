"""Deterministic Hindi currency words. Raw transcripts and stored values stay intact."""
import re
import unicodedata

_HINDI = (
    "शून्य एक दो तीन चार पाँच छह सात आठ नौ दस ग्यारह बारह तेरह चौदह पंद्रह सोलह सत्रह अठारह उन्नीस "
    "बीस इक्कीस बाईस तेईस चौबीस पच्चीस छब्बीस सत्ताईस अट्ठाईस उनतीस तीस इकतीस बत्तीस तैंतीस चौंतीस पैंतीस छत्तीस सैंतीस अड़तीस उनतालीस "
    "चालीस इकतालीस बयालीस तैंतालीस चवालीस पैंतालीस छियालीस सैंतालीस अड़तालीस उनचास पचास इक्यावन बावन तिरपन चौवन पचपन छप्पन सत्तावन अट्ठावन उनसठ "
    "साठ इकसठ बासठ तिरसठ चौंसठ पैंसठ छियासठ सड़सठ अड़सठ उनहत्तर सत्तर इकहत्तर बहत्तर तिहत्तर चौहत्तर पचहत्तर छिहत्तर सतहत्तर अठहत्तर उन्नासी "
    "अस्सी इक्यासी बयासी तिरासी चौरासी पचासी छियासी सतासी अट्ठासी नवासी नब्बे इक्यानवे बानवे तिरानवे चौरानवे पंचानवे छियानवे सत्तानवे अट्ठानवे निन्यानवे"
).split()


def hindi_integer(value: int) -> str:
    if value < 0:
        return "माइनस " + hindi_integer(-value)
    if value < 100:
        return _HINDI[value]
    for size, name in ((10000000, "करोड़"), (100000, "लाख"), (1000, "हज़ार"), (100, "सौ")):
        if value >= size:
            return hindi_integer(value // size) + " " + name + (" " + hindi_integer(value % size) if value % size else "")
    return str(value)


def hindi_money_value(text: str) -> str | None:
    """Read an explicit Hindi thousands/lakhs amount without model arithmetic."""
    match = re.search(r"(?<!\S)(" + "|".join(_HINDI) + r")\s+(हज़ार|हजार|लाख)(?!\w)", text)
    if match:
        return str(_HINDI.index(match.group(1)) * (100000 if match.group(2) == "लाख" else 1000))
    return None


def hindi_currency(text: str) -> str:
    def amount(match):
        value = match.group("value")
        value = "".join(str(unicodedata.decimal(c)) if c.isdecimal() else c for c in value)
        whole, _, fraction = value.replace(",", "").partition(".")
        paise = int(fraction.ljust(2, "0")) if fraction else 0
        return hindi_integer(int(whole)) + " रुपये" + (" " + hindi_integer(paise) + " पैसे" if paise else "")
    pattern = r"(?:\b(?:INR|Rs\.?)\s*|₹\s*)(?P<value>\d[\d,]*(?:\.\d{1,2})?)"
    text = re.sub(pattern, amount, text, flags=re.I)
    return re.sub(r"(?P<value>\d[\d,]*(?:\.\d{1,2})?)\s*(?:रुपये|रुपए|रुपया|rupees\b)", amount, text, flags=re.I)


# TTS lexicon: written form -> (English respelling, Hindi/Devanagari). Only the audio is
# changed; display text and stored values stay intact. Add a row to fix a new word.
LEXICON = {
    # Bengaluru
    "indiranagar": ("Indira Nagar", "इंदिरानगर"),
    "indira nagar": ("Indira Nagar", "इंदिरानगर"),
    "koramangala": ("Kora mangala", "कोरमंगला"),
    "marathahalli": ("Maratha halli", "मराठाहल्ली"),
    "gowlidoddy": ("Gowli doddi", "गौलिदोड्डी"),
    "nagwara": ("Nagwara", "नागवारा"),
    "hebbal": ("Hebbal", "हेब्बाल"),
    "domlur": ("Domloor", "डोमलूर"),
    "hsr layout": ("H S R Layout", "एच एस आर लेआउट"),
    "hsr": ("H S R", "एच एस आर"),
    "cv raman nagar": ("C V Raman Nagar", "सी वी रमन नगर"),
    "mg road": ("M G Road", "एम जी रोड"),
    "bengaluru": ("Bengalooru", "बेंगलुरु"),
    "bangalore": ("Bangalore", "बैंगलोर"),
    # Hyderabad / Pune / Gurugram / Vizag
    "gachibowli": ("Gachi bowli", "गचीबोवली"),
    "kondapur": ("Kondapoor", "कोंडापुर"),
    "madhapur": ("Madhapoor", "मादापुर"),
    "rushikonda": ("Rushikonda", "ऋषिकोंडा"),
    "wakad": ("Wakad", "वाकड"),
    "vizag": ("Vaizag", "वाइज़ैग"),
    "visakhapatnam": ("Visakhapatnam", "विशाखापट्टनम"),
    "pune": ("Poonay", "पुणे"),
    "gurugram": ("Gurugram", "गुरुग्राम"),
    "dlf": ("D L F", "डी एल एफ"),
    "iffco chowk": ("Iffko Chowk", "इफ़्को चौक"),
    "south city": ("South City", "साउथ सिटी"),
    "southcity": ("South City", "साउथ सिटी"),
    # More localities, cities and states (en respelling, Devanagari)
    "whitefield": ("White field", "व्हाइटफ़ील्ड"),
    "electronic city": ("Electronic City", "इलेक्ट्रॉनिक सिटी"),
    "bellandur": ("Bellandoor", "बेलंदूर"),
    "sarjapur": ("Sarjapoor", "सरजापुर"),
    "jayanagar": ("Jaya Nagar", "जयनगर"),
    "jp nagar": ("J P Nagar", "जे पी नगर"),
    "btm layout": ("B T M Layout", "बी टी एम लेआउट"),
    "btm": ("B T M", "बी टी एम"),
    "hinjewadi": ("Hinjewadi", "हिंजवडी"),
    "baner": ("Baaner", "बानेर"),
    "kharadi": ("Kharadi", "खराडी"),
    "hitech city": ("Hi Tech City", "हाईटेक सिटी"),
    "hi-tech city": ("Hi Tech City", "हाईटेक सिटी"),
    "banjara hills": ("Banjara Hills", "बंजारा हिल्स"),
    "jubilee hills": ("Jubilee Hills", "जुबिली हिल्स"),
    "begumpet": ("Begumpet", "बेगमपेट"),
    "secunderabad": ("Sikanderabad", "सिकंदराबाद"),
    "noida": ("Noyda", "नोएडा"),
    "ghaziabad": ("Ghaziabad", "ग़ाज़ियाबाद"),
    "sohna road": ("Sohna Road", "सोहना रोड"),
    "golf course road": ("Golf Course Road", "गोल्फ़ कोर्स रोड"),
    "cyber city": ("Cyber City", "साइबर सिटी"),
    "karnataka": ("Karnataka", "कर्नाटक"),
    "telangana": ("Telangaana", "तेलंगाना"),
    "andhra pradesh": ("Andhra Pradesh", "आंध्र प्रदेश"),
    "maharashtra": ("Maharashtra", "महाराष्ट्र"),
    "haryana": ("Hariyana", "हरियाणा"),
    # Property names / product words
    "coliving": ("Co living", "कोलिविंग"),
    "co-living": ("Co living", "कोलिविंग"),
    "housr": ("Hauser", "हाउज़र"),
    "bhk": ("B H K", "बी एच के"),
    "1rk": ("one R K", "वन आर के"),
    "rk": ("R K", "आर के"),
    "pg": ("P G", "पी जी"),
    "m2k": ("M two K", "एम टू के"),
    "spaze": ("Space", "स्पेस"),
    "suncity": ("Sun City", "सन सिटी"),
    "supermart": ("Super Mart", "सुपर मार्ट"),
    "medanta": ("Medanta", "मेदांता"),
    "veriezon": ("Verizon", "वेरिज़ोन"),
    "q city": ("Cue City", "क्यू सिटी"),
}
_LEX_RE = re.compile(
    r"(?<![\w])(" + "|".join(re.escape(k).replace(r"\ ", r"\s+") for k in sorted(LEXICON, key=len, reverse=True)) + r")(?![\w])",
    re.I,
)


def respell_places(text: str, hindi: bool = False) -> str:
    return _LEX_RE.sub(
        lambda m: LEXICON[re.sub(r"\s+", " ", m.group(1).lower())][1 if hindi else 0], text
    )
