# filters.py
"""
NLP Filter Matrix for the Financial Squawk Box.
Designed to identify headlines that MOVE FUTURES MARKETS.

Pipeline for each headline:
  1. NOISE gate - clickbait, listicles, how-tos, "stocks to buy", opinion pieces.
  2. Category matrix - every matching category is collected; the highest-priority
     one becomes the primary category.
  3. Phrase- and negation-aware sentiment scoring.
  4. A 0-100 impact score combining category weight, urgency, magnitude and
     sentiment strength.

Source-aware routing: FinancialJuice headlines are pre-curated by analysts, so
they always pass (categorised as BREAKING when nothing else matches).

Public API (backward compatible):
    analyze_headline(text, source='') -> (category, sentiment, priority)
    analyze_text(text)                -> category or None
Richer API:
    analyze_headline_ex(text, source='') -> Analysis
"""

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

_I = re.IGNORECASE

# Fed context used to disambiguate surnames such as Cook, Williams, Collins.
_FED_CONTEXT = (
    r"(?:fed|federal\s+reserve|fomc|monetary\s+policy|policymakers?|central\s+bank|"
    r"rate\s+(?:cut|hike|path|outlook)s?|interest\s+rates?|inflation|balance\s+sheet)"
)


_MKT_TERM = (
    r"(?:s&p(?:\s*500)?|dow|nasdaq|stocks?|equities|shares|index|indices|bitcoin|btc|ether|gold|silver|"
    r"oil|crude|brent|wti|dollar|yen|euro|yields?|treasur(?:y|ies)|vix|futures)"
)


def _gap(n: int) -> str:
    """Up to n arbitrary words between two anchors (bounded, never greedy across a headline)."""
    return rf"(?:\W+\w+){{0,{n}}}?\W+"


# ═══════════════════════════════════════════════════════════════
#  CATEGORY MATRIX
# ═══════════════════════════════════════════════════════════════

_TRUMP_SUBJ = (
    r"(?:trump|potus|white\s+house|oval\s+office|truth\s+social|"
    r"bessent|lutnick|greer|hassett|navarro)"
)
_TRUMP_ACT = (
    r"(?:tariffs?|sanctions?|trade\s+(?:war|deal|talks|truce|agreement|pact|barriers?)|"
    r"executive\s+orders?|import\s+(?:duties|taxes|levies)|export\s+controls?|"
    r"reciprocal|embargo|retaliat\w*|bans?\s+(?:on|imports?|exports?)|"
    r"ceasefire|peace\s+(?:deal|plan|talks|agreement)|"
    r"(?:fire|fires|fired|nominate|nominates|nominated|names|picks)\s+(?:\w+\s+){0,3}?(?:fed|powell|chair|governor)|"
    r"fed\s+(?:chair|governor|independence|board)|rate\s+cuts?|"
    r"dollar|oil|gold|china|russia|iran|israel|ukraine|nato|"
    r"mexico|canada|india|japan|korea|taiwan|european\s+union|eu|"
    r"stimulus|shutdown|debt\s+ceiling|tax\s+(?:cuts?|bill)|"
    r"nvidia|chips?|semiconductors?|pharma\w*|steel|aluminum|autos?|crypto\w*|bitcoin)"
)

FILTER_MATRIX: Dict[str, "re.Pattern"] = {
    # ─── Fed ────────────────────────────────────────────────────
    "FED_SPEAK": re.compile(
        # unambiguous names / titles
        r"\b(?:powell|waller|bowman|kugler|goolsbee|bostic|mester|kashkari|harker|"
        r"barkin|musalem|schmid|hammack|miran|warsh|"
        r"fed\s+(?:chair(?:man|woman)?|governors?|presidents?|officials?|speakers?|vice\s+chair)|"
        r"federal\s+reserve\s+(?:chair(?:man|woman)?|governors?|presidents?|officials?)|"
        r"fedspeak|fed\s+minutes|jackson\s+hole)\b"
        # "Fed's Powell", "Fed's Goolsbee" (capitalised name only)
        r"|\bfed[’']s\s+(?-i:[A-Z][a-z]{2,})"
        # full names of officials whose surnames are otherwise ambiguous
        r"|\b(?:lisa\s+cook|john\s+williams|susan\s+collins|michael\s+barr|mary\s+daly|"
        r"philip\s+jefferson|lorie\s+logan)\b"
        # ambiguous surnames: only with a Fed context somewhere in the headline,
        # and never followed by a non-Fed continuation (Cook County, Williams Companies...)
        r"|^(?=.*\b" + _FED_CONTEXT + r"\b)"
        r".*?\b(?:cook|williams|collins|barr|daly|jefferson|logan)\b"
        r"(?!\s+(?:county|companies|company|co\b|cos\b|sonoma|aerospace|engineering|"
        r"sports?|starship|city|brothers|energy|partners|college|university|island|airplane|lake|pharma))",
        _I | re.DOTALL,
    ),

    "MACRO_DATA": re.compile(
        r"\b(?:"
        r"fomc|dot\s+plot|"
        r"(?<!heart\s)(?<!pulse\s)(?<!blood\s)(?<!resting\s)rates?[-\s](?:cuts?|hikes?|holds?|decisions?|pause[sd]?|unchanged)|"
        r"(?<!heart\s)(?<!pulse\s)(?:cuts?|hikes?|holds?|raises?|lowers?)\s+(?:interest\s+)?rates?|"
        r"(?:core\s+)?(?:cpi|ppi|pce)|core\s+inflation|"
        r"non[-\s]?farm|nfp|payrolls?|unemployment\s+rate|jobless\s+claims|jolts|adp\s+(?:employment|jobs)|"
        r"gdp\s+(?:growth|q[1-4]|report|data|contracted|expanded|shrank|rose|fell)|"
        r"retail\s+sales|consumer\s+(?:confidence|sentiment)|ism\s+(?:manufacturing|services)|"
        r"pmi|housing\s+starts|building\s+permits|durable\s+goods|"
        r"trade\s+(?:balance|deficit|surplus)|current\s+account\s+(?:deficit|surplus)|"
        r"basis\s+points?|bps|"
        r"inflation\s+(?:expectations?|data|report|surged?|eased?|cooled?|rose|fell|accelerat\w+|slowed)|"
        r"rate\s+expectations?|fed\s+funds|"
        r"quantitative\s+(?:easing|tightening)|"
        r"(?:inverted\s+)?yield\s+curve|"
        r"(?:2|5|10|30)[-\s]?year\s+(?:treasury|yield|note|bond|auction)s?|treasury\s+yields?"
        r")\b",
        _I,
    ),

    # ─── Trump / Executive Policy ──────────────────────────────
    "TRUMP_POLICY": re.compile(
        rf"\b{_TRUMP_SUBJ}\b{_gap(8)}{_TRUMP_ACT}\b"
        rf"|\b{_TRUMP_ACT}\b{_gap(8)}{_TRUMP_SUBJ}\b"
        r"|\b(?:new|fresh|higher|reciprocal|sweeping|retaliatory|steel|auto|chip|import|blanket)\s+tariffs?\b"
        r"|\btariffs?\s+(?:on|against|threat|hike|announcement|deadline|take\s+effect)\b",
        _I,
    ),

    # ─── Banking stress / systemic risk ───────────────────────
    "BANKING_CRISIS": re.compile(
        r"\b(?:bank\s+(?:run|runs|failure|failures|collapse|collapses|seized|rescue)|"
        r"banks?\s+(?:fail|fails|failed|collapses?|seized)|"
        r"fdic\s+(?:takes|seizes|closes|steps)|bailouts?|contagion|credit\s+crunch|"
        r"liquidity\s+(?:crisis|crunch|squeeze|strain)|"
        r"emergency\s+(?:lending|funding|liquidity|rate\s+cut|rescue)|"
        r"discount\s+window\s+(?:surge|borrowing)|"
        r"deposit\s+(?:flight|outflows?|run)|"
        r"systemic\s+(?:risk|crisis)|sovereign\s+default|debt\s+ceiling|government\s+shutdown|"
        r"(?:us|u\.s\.)\s+credit\s+(?:rating\s+)?downgrade|downgrades?\s+(?:us|u\.s\.)\s+(?:credit|debt|sovereign)|"
        r"silicon\s+valley\s+bank|credit\s+suisse|"
        r"bank\s+stocks?\s+(?:plunge|tumble|crash|slump)|"
        r"(?:regional|major)\s+banks?\s+(?:plunge|tumble|crash|slump|under\s+pressure))\b",
        _I,
    ),

    # ─── Geopolitical escalation (futures-moving only) ─────────
    "GEO_RISK": re.compile(
        r"\b(?:strait\s+of\s+hormuz|taiwan\s+strait|blockade|shipping\s+lanes?|red\s+sea|suez|"
        r"ceasefire\s+(?:deal|agreement|broken|collapsed?|violat\w*|talks|holds?)|"
        r"(?:no|without\s+a|fails?\s+to\s+reach\s+a?)\s+ceasefire|"
        r"nuclear\s+(?:test|launch|threat|weapons?|strike|plant\s+(?:attack|strike|hit))|"
        r"air\s*strikes?|missiles?\s+(?:launch\w*|strikes?|attacks?|hits?)|"
        r"(?:ballistic|cruise|hypersonic)\s+missiles?|"
        r"drone\s+(?:attack|strike)s?|"
        r"invasion|invades?|ground\s+(?:offensive|troops|invasion)|"
        r"war\s+(?:declared|escalat\w*|expands?|breaks?\s+out)|declares?\s+war|"
        r"(?:houthis?|irgc|hezbollah|hamas)" + _gap(6) + r"(?:attack\w*|strikes?|launch\w*|fire[sd]?)|"
        r"oil\s+(?:tanker|pipeline|facility|refinery)\s*(?:attack\w*|struck|hit|seized|explosion)|"
        r"tankers?\s+(?:attack\w*|struck|hit|seized)|"
        r"emergency\s+(?:un|security\s+council|nato)\s+(?:session|meeting)|"
        r"nato\s+article\s+5|martial\s+law|military\s+coup|coup\s+attempt|"
        r"sanctions?\s+(?:imposed|expanded|new|additional|lifted|eased|relief)|"
        r"(?:new|fresh|additional|sweeping)\s+sanctions?)\b",
        _I,
    ),

    # ─── Non-US central banks ──────────────────────────────────
    "CENTRAL_BANKS": re.compile(
        r"\b(?:"
        r"lagarde|ueda|macklem|schnabel|de\s+guindos|nagel|"
        r"(?:governor|andrew)\s+bailey|bailey\s+(?:says|said|warns?|signals?)|"
        r"(?:michele|governor)\s+bullock|"
        r"european\s+central\s+bank|bank\s+of\s+(?:japan|england|canada|australia|korea|mexico)|"
        r"reserve\s+bank\s+of\s+(?:australia|new\s+zealand|india)|swiss\s+national\s+bank|"
        r"people[’']?s\s+bank\s+of\s+china|yen\s+intervention|"
        r"(?:ecb|boj|boe|boc|rba|rbnz|snb|pboc|riksbank|norges\s+bank)"
        + _gap(8) +
        r"(?:rates?|decision|cuts?|hikes?|holds?|meeting|minutes|policy|intervene\w*|stimulus|qe|"
        r"easing|tightening|bond|governor|president|chief|economists?|signals?|raises?|lowers?|keeps?)"
        r")\b",
        _I,
    ),

    # ─── Energy & Commodities ──────────────────────────────────
    "COMMODITIES": re.compile(
        r"\b(?:opec\+?\s+(?:cuts?|hikes?|meeting|output|decision|agree\w*|production|quotas?|talks)|"
        r"(?:brent|wti)(?:\s+crude)?|crude\s+oil|"
        r"oil\s+(?:prices?|futures)|"
        r"oil\s+(?:surge\w*|crash\w*|spike\w*|jump\w*|plunge\w*|soar\w*|drop\w*|slide\w*|tumble\w*)|"
        r"crude\s+(?:surge\w*|crash\w*|spike\w*|jump\w*|drop\w*|plunge\w*|soar\w*|above|below|near|nears?|hits?|inventories|stockpiles)|"
        r"strategic\s+petroleum\s+reserve|spr\s+release|"
        r"gold\s+(?:price|prices|futures|surge\w*|rall(?:y|ies)|hits?|near|above|below|record)|"
        r"silver\s+(?:price|prices|surge\w*|rall(?:y|ies)|hits?)|"
        r"natural\s+gas\s+(?:price|prices|surge\w*|spike\w*|drop\w*|futures)|"
        r"copper\s+(?:surge\w*|drop\w*|price|prices|hits?)|"
        r"per\s+barrel|barrels?\s+(?:per|a)\s+day|bpd|"
        r"supply\s+(?:disruption|shortage|shock|glut)|"
        r"lng\s+(?:export|import|shipment)s?)\b"
        r"|\$\d+(?:\.\d+)?\s*(?:/|a\s+|per\s+)barrel",
        _I,
    ),

    # ─── Market sentiment / flow ───────────────────────────────
    "MARKET_FLOW": re.compile(
        r"\b(?:(?:traders?|markets?|investors?)\s+(?:pric\w+\s+(?:in|out)|erase\w*|bet\w*|expect\w*|see)|"
        r"risk[-\s](?:on|off|appetite|aversion)|"
        r"flight\s+to\s+(?:safety|quality)|"
        r"margin\s+calls?|(?:forced\s+)?liquidations?|"
        r"circuit\s+breakers?|trading\s+halts?|"
        r"flash\s+crash|sell[-\s]?offs?|melt[-\s]?up|"
        r"capitulat\w+|panic\s+(?:sell\w*|buy\w*)|"
        r"short\s+squeeze|gamma\s+squeeze|"
        r"vix\s+(?:spikes?|surges?|jumps?|above|below)|"
        r"(?:" + _MKT_TERM + r")" + _gap(6) + r"(?:all[-\s]time|record)\s+(?:high|low|close)s?|"
        r"(?:all[-\s]time|record)\s+(?:high|low|close)s?" + _gap(6) + r"(?:" + _MKT_TERM + r")|"
        r"(?:stock|equity)\s+futures\s+(?:rall\w+|jump\w*|slump\w*|tumble\w*|surge\w*|fall\w*|drop\w*)|"
        r"(?:dow|s&p\s*500|nasdaq)\s+futures|"
        r"(?:in|enters?|into)\s+(?:a\s+)?(?:correction|bear\s+market))\b",
        _I,
    ),

    # ─── Crypto ────────────────────────────────────────────────
    "CRYPTO": re.compile(
        r"\b(?:(?:bitcoin|btc|ethereum|ether|eth|crypto(?:currency)?|solana|xrp)\s+(?:spot\s+)?etfs?|"
        r"spot\s+(?:bitcoin|ether|crypto)\s+etfs?|"
        r"etf\s+(?:approvals?|inflows?|outflows?|filings?|approved|launch\w*)\s*(?:for\s+)?(?:bitcoin|ether|crypto|solana|xrp)?|"
        r"(?:bitcoin\s+)?halving|"
        r"(?:crypto|exchange|defi|bridge|protocol|wallet|blockchain|binance|coinbase|bybit|kraken)"
        + _gap(5) +
        r"(?:hack(?:ed|s)?|exploit(?:ed|s)?|breach(?:ed)?|drain(?:ed)?|stolen|theft|insolven\w+|"
        r"halts?\s+withdrawals?|suspends?\s+withdrawals?|collapses?|bankrupt\w*)|"
        r"(?:hack(?:ed|s)?|exploit(?:ed|s)?|stolen|theft)" + _gap(5) +
        r"(?:crypto|bitcoin|ethereum|exchange|defi|binance|coinbase|wallet)|"
        r"(?:bitcoin|btc|ether|ethereum)\s+(?:hits?|falls?|drops?|surges?|plunges?|tops?|breaks?|jumps?|slides?|"
        r"tumbles?|rall\w+|slumps?|reclaims?|record|price|above|below)|"
        r"(?:sec|cftc|doj)" + _gap(5) + r"(?:crypto|bitcoin|ethereum|binance|coinbase|stablecoin|token)|"
        r"strategic\s+bitcoin\s+reserve|"
        r"stablecoins?\s+(?:bill|law|rules?|regulation|depeg\w*|act)|depeg\w*|"
        r"crypto\s+(?:bill|regulation|ban|crackdown|market\s+structure)|clarity\s+act|genius\s+act|"
        r"bitcoin\s+treasury|crypto\s+liquidations?)\b",
        _I,
    ),

    # ─── Tech / AI / semiconductors ────────────────────────────
    "TECH_AI": re.compile(
        r"\b(?:export\s+controls?|chip\s+(?:ban|curbs?|restrictions?|export)|entity\s+list|"
        r"(?:semiconductors?|chips?|gpus?)" + _gap(5) +
        r"(?:tariffs?|export\w*|bans?|restrict\w*|curbs?|controls?|sanctions?|shortage|licen[cs]es?)|"
        r"(?:nvidia|amd|tsmc|asml|micron|broadcom|intel|samsung)" + _gap(5) +
        r"(?:export|ban|banned|licen[cs]e|curbs?|restrict\w*|guidance|forecast|earnings|results|outlook|recall|probe)|"
        r"ai\s+(?:bubble|capex|spending|regulation|chip\w*|boom)|"
        r"data\s+cent(?:er|re)s?\s+(?:spending|capex|demand)|hyperscalers?|chips\s+act|"
        r"(?:openai|anthropic|deepseek)" + _gap(5) + r"(?:launch\w*|release\w*|ban\w*|funding|valuation|model))\b",
        _I,
    ),

    # ─── Earnings & Corporate ──────────────────────────────────
    "EARNINGS": re.compile(
        r"\b(?:(?:beats?|miss(?:es)?|exceeds?|tops?|falls?\s+short\s+of)\s+(?:\w+\s+)?(?:estimates?|expectations?|consensus|forecasts?)|"
        r"earnings\s+(?:surprise|beat|miss|report|season|call|preview)|"
        r"revenue\s+(?:beat|miss|growth|decline|jumps?|falls?)|"
        r"(?:raises?|lowers?|cuts?|boosts?|lifts?|slashes?)\s+(?:full[-\s]year\s+|annual\s+)?(?:guidance|outlook|forecast)|"
        r"guidance\s+(?:raised?|lowered?|cut|boost\w*)|"
        r"profit\s+warn(?:ing|s)?|"
        r"eps\s+(?:beat|miss|of|\$)|"
        r"q[1-4]\s+(?:earnings|results|revenue|profit)|quarterly\s+results?|"
        r"(?:dow|s&p|nasdaq|spy|qqq|nvda|nvidia|aapl|apple|msft|microsoft|tsla|tesla|amzn|amazon|goog|alphabet|meta)\s+"
        r"(?:surges?|crash\w*|drops?|rall(?:y|ies)|jumps?|plunges?|tumbles?|soars?))\b",
        _I,
    ),

    # ─── Elections / political risk ────────────────────────────
    "ELECTION": re.compile(
        r"\b(?:(?:presidential|general|snap|midterm|runoff|run-off|parliamentary|national|federal|special)\s+elections?|"
        r"elections?\s+(?:results?|win|victory|loss|upset|polls?|fraud|day|outcome)|"
        r"(?:wins?|won|loses?|lost|clinch\w*)\s+(?:the\s+)?(?:election|presidency|primary|runoff|run-off|majority)|"
        r"exit\s+polls?|polls?\s+(?:show|lead|shift|tighten)|referendum|"
        r"landslide|concedes?|electoral\s+college|coalition\s+(?:talks|collapse|government)|"
        r"no[-\s]confidence\s+vote|prime\s+minister\s+resigns?)\b",
        _I,
    ),

    # ─── SEC / corporate filings ───────────────────────────────
    "SEC_FILING": re.compile(
        r"\b(?:8-K|10-K|10-Q|S-1|13F|"
        r"insider\s+(?:buy\w*|sell\w*|trad\w*|purchas\w*)|"
        r"sec\s+(?:filing|investigation|charges?|probe|lawsuit|sues?|subpoena)|"
        r"material\s+(?:event|weakness|adverse)|restates?\s+(?:earnings|financials)|"
        r"going\s+concern)\b",
        _I,
    ),
}

# Category display groups (for UI ordering) - higher = more market-moving
CATEGORY_PRIORITY = {
    'FED_SPEAK': 3,        # Critical - moves everything
    'MACRO_DATA': 3,       # Critical - moves everything
    'TRUMP_POLICY': 3,     # Critical
    'BANKING_CRISIS': 3,   # Critical - systemic
    'GEO_RISK': 2,         # High - moves oil, gold, bonds
    'CENTRAL_BANKS': 2,    # High - non-US policy, FX, rates
    'COMMODITIES': 2,      # High
    'MARKET_FLOW': 2,      # High
    'CRYPTO': 2,           # High - BTC/ETH
    'TECH_AI': 2,          # High - NQ
    'EARNINGS': 1,         # Medium
    'ELECTION': 1,         # Medium
    'SEC_FILING': 1,       # Medium
}

# Evaluation order == dict order; used to break ties between same-priority categories.
_ORDER = {name: i for i, name in enumerate(FILTER_MATRIX)}

ALL_CATEGORIES = tuple(FILTER_MATRIX.keys()) + ('BREAKING',)


# ═══════════════════════════════════════════════════════════════
#  NOISE gate: clickbait, listicles, how-tos, opinion, "stocks to buy"
# ═══════════════════════════════════════════════════════════════

NOISE = re.compile(
    r"""
    ^\s*(?:opinion|op-ed|commentary|column|editorial|sponsored(?:\s+content)?|advertis\w*|podcast|video|
          webinar|newsletter|quiz|review)\s*[:|\-–—]
  | \b(?:\d{1,3}|ten|five|seven|three)\s+(?:(?:best|top|worst|cheap|hot|dividend|ai|growth|value|safe)\s+)?
      (?:stocks?|etfs?|cryptos?|coins?|ways?|things?|reasons?|tips?|mistakes?|habits?|signs?|lessons?|funds?)\b
  | \b(?:top|best|worst)\s+\d{1,3}\b
  | \bhow\s+(?:to|do\s+i|can\s+i|can\s+you|should\s+i|i|you|much\s+(?:do|can|should))\b
  | \bstocks?\s+to\s+(?:buy|sell|watch|own|avoid|hold)\b
  | \b(?:buy|sell)\s+(?:now|today|before)\b
  | \bshould\s+(?:you|i)\s+(?:buy|sell|invest|hold|worry)\b
  | \bwhy\s+(?:i|you|we)\s+(?:should|need|still|won'?t|am|are|love|hate|bought|sold)\b
  | \b(?:you\s+won'?t\s+believe|this\s+is\s+why|here'?s\s+why|here'?s\s+what|what\s+happens\s+next|
       one\s+(?:simple|weird|easy)|secret\s+to|ultimate\s+guide|beginner'?s?\s+guide)\b
  | \b(?:motley\s+fool|zacks\s+rank|zacks\s+(?:industry|equity)|
       best\s+(?:credit\s+cards?|savings\s+accounts?|cds?|mortgage\s+rates?|high-yield)|
       mortgage\s+rates?\s+today|credit\s+card\s+offers?|
       horoscope|recipe|celebrity|royal\s+family|kardashian|taylor\s+swift)\b
  | \b(?:retire(?:ment)?\s+(?:tips?|planning|savings)|social\s+security\s+tips?)\b
    """,
    _I | re.X,
)


# ═══════════════════════════════════════════════════════════════
#  Sentiment: phrase- and negation-aware
# ═══════════════════════════════════════════════════════════════
# (regex fragment, weight). Higher-weight / longer phrases are matched first and
# consume their span so a generic word inside cannot double count.

_BULL: List[Tuple[str, float]] = [
    (r"rate[-\s]cuts?\s+(?:hopes?\s+)?(?:boost\w*|rise|grow\w*|bets?\s+(?:rise|grow|increase))", 2.0),
    (r"(?:cuts?|lowers?|slashes?|reduces?)\s+(?:interest\s+)?rates?", 2.0),
    (r"rate[-\s]cuts?", 1.5),
    (r"tariffs?\s+(?:lifted|removed|paused|eased|suspended|delayed|rolled\s+back|cut|exemptions?|relief|truce)", 2.0),
    (r"(?:lifts?|removes?|pauses?|eases?|suspends?|delays?|rolls?\s+back|drops?)\s+(?:the\s+)?(?:\w+\s+)?tariffs?", 2.0),
    (r"sanctions?\s+(?:lifted|eased|relief|waived)", 1.5),
    (r"(?:lifts?|eases?|waives?)\s+sanctions?", 1.5),
    (r"trade\s+(?:deal|truce|agreement|pact)(?:\s+(?:reached|signed|struck|agreed))?", 1.5),
    (r"(?:inflation|cpi|ppi|pce|(?:consumer|producer|import|retail)\s+prices)\s+(?:cools?|cooled|eases?|eased|slows?|slowed|falls?|fell|softens?|softer|lower|below\s+expectations?)", 2.0),
    (r"(?:cooler|softer|lower|weaker)[-\s]than[-\s]expected\s+(?:inflation|cpi|ppi|pce|(?:consumer|producer|import|retail)\s+prices)", 2.0),
    (r"(?:inflation|cpi|ppi|pce)\s+(?:below|under)\s+(?:forecasts?|expectations?|estimates?)", 2.0),
    (r"ceasefire(?:\s+(?:deal|agreement|holds?|reached|announced|extended))?", 1.5),
    (r"peace\s+(?:deal|agreement|breakthrough)", 1.5),
    (r"de[-\s]?escalat\w+", 1.5),
    (r"(?:beats?|tops?|exceeds?|surpass\w*)\s+(?:\w+\s+)?(?:estimates?|expectations?|consensus|forecasts?)", 1.5),
    (r"(?:raises?|lifts?|boosts?)\s+(?:full[-\s]year\s+)?(?:guidance|outlook|forecast|dividend)", 1.5),
    (r"all[-\s]time\s+highs?|record\s+highs?|record\s+close", 1.5),
    (r"(?:approves?|approved|approval\s+of)\s+(?:\w+\s+)?etf", 1.5),
    (r"etf\s+inflows?", 1.0),
    (r"stimulus|easing|dovish|accommodative", 1.5),
    (r"(?:hotter|stronger|higher)[-\s]than[-\s]expected\s+(?:jobs|payrolls|employment|growth|gdp|retail\s+sales)", 1.0),
    (r"(?:rall(?:y|ies|ied|ying)|surg(?:e|es|ed|ing)|soar(?:s|ed|ing)?|jump(?:s|ed|ing)?|"
     r"climb(?:s|ed|ing)?|gain(?:s|ed|ing)?|rise[sn]?|rising|rose|advance[sd]?|boom\w*|breakout|"
     r"rebound\w*|recover\w*|upgrade[sd]?|outperform\w*|bullish|upbeat|optimis\w+|robust|"
     r"resilient|expansion|strong(?:er)?|positive|growth|exceeded|resolved|agreement|deal)", 1.0),
]

_BEAR: List[Tuple[str, float]] = [
    (r"rate[-\s]cuts?\s+(?:hopes?|bets?|expectations?)\s+(?:fad\w+|dash\w+|dim\w*|evaporat\w+|wane\w*|recede\w*|slump\w*|collaps\w+)", 2.5),
    (r"(?:delays?|postpones?|pushes?\s+back|rules?\s+out|dashes?)\s+(?:\w+\s+)?rate[-\s]cuts?", 2.5),
    (r"(?:hikes?|raises?|lifts?|increases?)\s+(?:interest\s+)?rates?", 2.0),
    (r"rate[-\s]hikes?", 2.0),
    (r"(?:imposes?|announces?|slaps?|threatens?|raises?|hikes?|launches?|new|fresh|higher)\s+(?:\w+\s+){0,2}tariffs?", 2.0),
    (r"tariffs?\s+(?:on|against|hike|threat|take\s+effect|imposed|announced|deadline|escalat\w*)", 1.5),
    (r"trade\s+war", 2.0),
    (r"(?:deal|talks|agreement|truce|ceasefire|negotiations?)\s+(?:collapses?|collapsed|falls?\s+(?:apart|through)|breaks?\s+down|broke\s+down|stall\w*|fails?|failed)", 2.5),
    (r"(?:imposes?|expands?|new|fresh|additional|tightens?)\s+sanctions?|sanctions?\s+(?:imposed|expanded|tightened)", 1.5),
    (r"(?:inflation|cpi|ppi|pce|(?:consumer|producer|import|retail)\s+prices)\s+(?:accelerat\w+|surg\w+|jump\w*|rise[sn]?|rose|heats?\s+up|hotter|higher|above\s+expectations?|reaccelerat\w+)", 2.0),
    (r"(?:hotter|higher|stronger)[-\s]than[-\s]expected\s+(?:inflation|cpi|ppi|pce|(?:consumer|producer|import|retail)\s+prices)", 2.0),
    (r"(?:inflation|cpi|ppi|pce)\s+(?:above|tops?)\s+(?:forecasts?|expectations?|estimates?)", 2.0),
    (r"(?:cooler|softer|weaker|lower)[-\s]than[-\s]expected\s+(?:jobs|payrolls|employment|growth|gdp|retail\s+sales)", 1.0),
    (r"(?:missed|misses|falls?\s+short\s+of)\s+(?:\w+\s+)?(?:estimates?|expectations?|consensus|forecasts?)", 1.5),
    (r"(?:cuts?|lowers?|slashes?)\s+(?:full[-\s]year\s+)?(?:guidance|outlook|forecast)|profit\s+warn\w*", 1.5),
    (r"record\s+lows?|all[-\s]time\s+lows?", 1.5),
    (r"air\s*strikes?|missile\s+(?:strikes?|attacks?|launch\w*)|drone\s+(?:attacks?|strikes?)|invasion|invades?", 2.0),
    (r"nuclear\s+(?:threat|test|launch)|declares?\s+war|war\s+(?:declared|escalat\w+)", 2.5),
    (r"bank\s+(?:run|failure|collapse)|banks?\s+(?:fail|collapses?)|contagion|credit\s+crunch|default(?:s|ed)?", 2.0),
    (r"hack(?:ed|s)?|exploit(?:ed)?|stolen|breach(?:ed)?|drained", 1.5),
    (r"sell[-\s]?offs?|flash\s+crash|capitulat\w+|panic\s+sell\w*|(?:in|enters?)\s+(?:a\s+)?(?:correction|bear\s+market)", 2.0),
    (r"escalat\w+", 1.5),
    (r"hawkish|tightening|stagflation|recession", 1.5),
    (r"(?:crash(?:es|ed|ing)?|plung(?:e|es|ed|ing)|drop(?:s|ped|ping)?|fall(?:s|ing)?|fell|sink(?:s|ing)?|sank|"
     r"tumbl(?:e|es|ed|ing)|slump(?:s|ed|ing)?|slid(?:e|es|ing)?|declin(?:e|es|ed|ing)|bust|"
     r"weak(?:er|ness)?|negative|crisis|bearish|downgrade[sd]?|underperform\w*|loss(?:es)?|layoffs?|"
     r"contraction|collapse[sd]?|warning|warns?|breakdown|attack(?:s|ed)?|embargo|blockade|"
     r"sanctions?|tariffs?|shutdown|plummet\w*|dive[sd]?|diving|slash(?:es|ed)?)", 1.0),
]

_NEGATORS = re.compile(
    r"\b(?:no|not|never|none|neither|nor|without|unlikely|fails?\s+to|failed\s+to|failing\s+to|"
    r"denies|denied|rules?\s+out|ruled\s+out|won'?t|isn'?t|aren'?t|wasn'?t|weren'?t|"
    r"hasn'?t|haven'?t|hadn'?t|doesn'?t|don'?t|didn'?t|can'?t|cannot|couldn'?t|"
    r"lack\s+of|absence\s+of|zero|any\s+sign\s+of|stops?|halts?|averts?|avoids?|"
    r"prevents?|blocks?)\b",
    _I,
)
_NEGATION_LOOKBACK_WORDS = 3


def _compile_lexicon(entries: List[Tuple[str, float]], sign: int):
    return [(re.compile(r"\b(?:" + frag + r")\b", _I), sign * w, len(frag)) for frag, w in entries]


_LEXICON = _compile_lexicon(_BULL, +1) + _compile_lexicon(_BEAR, -1)
# Specific, high-weight phrases claim their span before generic single words.
_LEXICON.sort(key=lambda e: (-abs(e[1]), -e[2]))


def _is_negated(text: str, start: int) -> bool:
    """True when a negator sits within a few words before position `start`."""
    window = " ".join(text[max(0, start - 40):start].split()[-_NEGATION_LOOKBACK_WORDS:])
    return bool(window) and bool(_NEGATORS.search(window))


def sentiment_score(text: str) -> float:
    """
    Signed sentiment score: >0 bullish, <0 bearish. Specific phrases are matched
    before generic words (and consume their span); a negator within a few words
    before a match flips its sign ("no ceasefire", "fails to reach a deal").
    """
    if not text:
        return 0.0
    consumed: List[Tuple[int, int]] = []
    total = 0.0
    for regex, weight, _ in _LEXICON:
        for m in regex.finditer(text):
            s, e = m.span()
            if any(s < ce and e > cs for cs, ce in consumed):
                continue
            consumed.append((s, e))
            total += -weight if _is_negated(text, s) else weight
    return total


def score_sentiment(text: str) -> str:
    """Score sentiment as BULLISH, BEARISH, or NEUTRAL."""
    score = sentiment_score(text)
    if score >= 0.75:
        return 'BULLISH'
    if score <= -0.75:
        return 'BEARISH'
    return 'NEUTRAL'


# ═══════════════════════════════════════════════════════════════
#  Ticker Extraction
# ═══════════════════════════════════════════════════════════════

TICKER_PATTERN = re.compile(r'\$([A-Z]{1,5})\b')


def extract_tickers(text: str) -> list:
    """Extract $TICKER symbols from text."""
    return TICKER_PATTERN.findall(text)


# ═══════════════════════════════════════════════════════════════
#  Impact scoring
# ═══════════════════════════════════════════════════════════════

_URGENCY = re.compile(
    r"\b(?:breaking|just\s+in|flash|emergency|unexpected(?:ly)?|surprise[sd]?|shock\w*|"
    r"historic|unprecedented|record|immediately|urgent|crisis|collapse[sd]?|plunge[sd]?|soar(?:s|ed)?|"
    r"stuns?|stunning)\b",
    _I,
)
_BIG_MOVE = re.compile(
    r"\b(?:[3-9]|[1-9]\d)(?:\.\d+)?\s*%|\b(?:[5-9]\d|\d{3,})\s*(?:bps|basis\s+points?)\b", _I
)
_BASE_IMPACT = {3: 60, 2: 42, 1: 22, 0: 5}


@dataclass
class Analysis:
    """Rich result of analyze_headline_ex."""
    category: Optional[str]                  # primary category (None = filtered out)
    categories: List[str] = field(default_factory=list)   # all matching categories
    sentiment: str = 'NEUTRAL'
    priority: int = 0
    impact: int = 0                          # 0-100
    sentiment_score: float = 0.0
    noisy: bool = False
    tickers: List[str] = field(default_factory=list)

    def as_tuple(self) -> tuple:
        return self.category, self.sentiment, self.priority


def match_categories(text: str) -> List[str]:
    """All matching categories, ordered by priority then matrix order."""
    if not text:
        return []
    hits = [name for name, rx in FILTER_MATRIX.items() if rx.search(text)]
    hits.sort(key=lambda n: (-CATEGORY_PRIORITY.get(n, 1), _ORDER[n]))
    return hits


def is_noise(text: str) -> bool:
    return bool(text) and bool(NOISE.search(text))


def _impact(text: str, categories: List[str], priority: int, score: float, noisy: bool) -> int:
    base = _BASE_IMPACT.get(priority, 22)
    extra_cats = min(15, 5 * max(0, len(categories) - 1))
    urgency = min(10, 5 * len({m.group(0).lower() for m in _URGENCY.finditer(text)}))
    magnitude = 8 if _BIG_MOVE.search(text) else 0
    tone = min(10, int(abs(score) * 3))
    value = base + extra_cats + urgency + magnitude + tone
    if noisy:
        value = min(value, 10)
    return max(0, min(100, value))


# ═══════════════════════════════════════════════════════════════
#  Public API
# ═══════════════════════════════════════════════════════════════

def analyze_headline_ex(text: str, source: str = '') -> Analysis:
    """
    Full analysis with all matched categories and a 0-100 impact score.

    FinancialJuice headlines are pre-curated: they are never filtered out and
    fall back to category BREAKING / priority 2 when nothing else matches.
    General sources: noise is dropped and headlines with no matching category
    are filtered out (category=None).
    """
    if not text:
        return Analysis(category=None)

    is_finjuice = (source == 'FIN_JUICE')
    noisy = is_noise(text) and not is_finjuice
    categories = match_categories(text)
    score = sentiment_score(text)
    sentiment = score_sentiment(text)
    tickers = extract_tickers(text)

    if noisy:
        return Analysis(category=None, categories=categories, sentiment=sentiment,
                        priority=0, impact=_impact(text, categories, 0, score, True),
                        sentiment_score=score, noisy=True, tickers=tickers)

    if categories:
        primary = categories[0]
        priority = CATEGORY_PRIORITY.get(primary, 1)
        return Analysis(category=primary, categories=categories, sentiment=sentiment,
                        priority=priority,
                        impact=_impact(text, categories, priority, score, False),
                        sentiment_score=score, tickers=tickers)

    if is_finjuice:
        return Analysis(category='BREAKING', categories=[], sentiment=sentiment, priority=2,
                        impact=_impact(text, [], 2, score, False),
                        sentiment_score=score, tickers=tickers)

    return Analysis(category=None, categories=[], sentiment='NEUTRAL', priority=0,
                    impact=_impact(text, [], 0, score, False),
                    sentiment_score=score, tickers=tickers)


def analyze_text(text: str) -> Optional[str]:
    """Legacy API: returns the primary category name or None."""
    hits = match_categories(text)
    return hits[0] if hits else None


def analyze_headline(text: str, source: str = '') -> tuple:
    """
    Backward-compatible analysis: returns (category, sentiment, priority).
    Use analyze_headline_ex for all categories and the impact score.
    """
    res = analyze_headline_ex(text, source)
    if res.category is None:
        return None, 'NEUTRAL', 0
    return res.category, res.sentiment, res.priority
