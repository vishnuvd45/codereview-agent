"""Leads: exact questions about lines of the reviewed file, written without a model.

"Look for security problems" is too open for a model of 3 to 30 billion parameters on 300 lines: it answers with general
advice. A question about one line is not: "line 88 loads a record by an id from the request: where is it checked that it belongs
to the caller?". The supervisor asks such questions wherever the code has a construct that commonly goes wrong, and gives
the specialists a table of the entry points with the checks each one has, so that the one without a check stands out.

A lead is a question and never a finding: most of them have the answer "this is handled". They come from common bug classes
(CWE Top 25, OWASP API Security Top 10, concurrency and migration check lists), and are matched with simple patterns that work
on every language the reviewer supports.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

MAX_PER_PROMPT = 15


@dataclass(frozen=True)
class Lead:
    line: int
    role: str                  # bug | security | performance
    key: str                   # kind of question
    question: str
    title: str                 # what a finding for a "yes, this is a problem" is called
    weight: int = 5            # the most telling ones first when there are too many


@dataclass
class Block:
    """A function, method or route handler."""
    name: str
    line: int                  # of the definition
    end: int
    head: str = ""             # decorators, annotations and the definition itself
    body: str = ""
    route: bool = False
    guards: list[str] = field(default_factory=list)
    top: int = 0               # first decorator or annotation line


@dataclass(frozen=True)
class Ask:
    key: str
    role: str
    pattern: re.Pattern
    question: str
    title: str
    weight: int = 5
    unless: re.Pattern | None = None       # nothing to ask when the function (or the file, with `file_wide`) has this
    file_wide: bool = False


DEF = re.compile(
    r"^\s*(?:(?:export|default|public|private|protected|internal|static|final|abstract|override|synchronized|virtual|async)\s+)*"
    r"(?:(?:async\s+)?def\s+(?P<py>\w+)|func\s+(?:\([^)]*\)\s*)?(?P<go>\w+)|(?:async\s+)?function\s*\*?\s*(?P<js>\w+)|fn\s+(?P<rs>\w+)"
    r"|(?:const|let|var)\s+(?P<arrow>\w+)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|\w+)\s*(?::[^=]+)?=>"
    r"|(?:(?<=async )|(?<=public )|(?<=private )|(?<=protected ))(?P<open>\w+)\s*(?:<[^>]*>)?\s*\(\s*$"
    r"|(?:[\w<>\[\],.?]+\s+)?(?P<method>[a-zA-Z_]\w*)\s*\([^;]*\)\s*(?::\s*[\w<>\[\], |{}.]+)?\s*(?:throws [\w, ]+)?\{?\s*$)")
NOT_NAMES = {"if", "for", "while", "switch", "catch", "return", "with", "super", "constructor", "else", "elif", "match", "case", "await", "yield", "assert"}
ROUTE_CALL = re.compile(r"\b(?:app|router|\w*[Rr]outer|\w*[Rr]outes|server|fastify|api)\.(?P<verb>get|post|put|patch|delete|all|use)\(\s*(?P<path>[\"'`/][^,]*),?(?P<rest>.*)$")
ROUTE_HEAD = re.compile(
    r"@\w+(?:\.\w+)*\.(?:get|post|put|patch|delete|route|websocket|api_route)\(|@(?:Get|Post|Put|Patch|Delete|Request)(?:Mapping)?\b|@action\b|@api_view\b|"
    r"@require_(?:GET|POST|http_methods|safe)|http\.ResponseWriter|\*gin\.Context|echo\.Context|\*fiber\.Ctx")
VIEW_METHODS = {"get", "post", "put", "patch", "delete", "create", "update", "partial_update", "destroy", "retrieve", "list"}
GUARD = re.compile(
    r"@(?!(?:\w+\.)*(?:get|post|put|patch|delete|route|websocket|api_route)\(|Get|Post|Put|Patch|Delete|Request|action\b|api_view|require_(?:GET|POST|http|safe)|Override|staticmethod|"
    r"classmethod|property|Param|Body|Query|Path|Res\b|Req\b|Http|Response|transaction|csrf_exempt|Transactional|Valid)(\w+(?:\.\w+)*(?:\([^)]*\))?)|(?:Depends|Security)\(\s*(\w[\w.]*(?:\([^)]*\))?)")
BODY_CHECK = re.compile(
    r"(?i)\b((?:\w+[._])*(?:require|ensure|check|assert|authori[sz]e|verify|can|has|is|must|may|allow|forbid|deny)_?\w*(?:perm|role|admin|owner|member|access|auth|allowed|tenant|user|staff|scope|"
    r"policy|abilit)\w*)|\b(\w*(?:owner|tenant|organi[sz]ation|org|team|account|workspace|customer|user|company|member)_?(?:id)?\s*(?:==|!=|===|!==|=)\s*(?:\w+\.)*(?:user|current_user|principal|"
    r"session|auth|ctx|identity|caller|me|viewer|tenant|claims)\w*)")

PASSES_USER = re.compile(r"(\w+)\([^()\n]*\b(?:user|current_user|principal|caller|agent|viewer|member|actor|req\.user\w*|request\.user|session|tenant\w*|identity|claims)\b[^()\n]*\)")
SHARED = re.compile(r"^\s*(?:private|protected|public)?\s*(?:static\s+)?(?:final\s+)?(?:List|Map|Set|ArrayList|HashMap|HashSet|LinkedList|StringBuilder|SimpleDateFormat|DateFormat|Calendar|int|long|Integer|Long|boolean|String)(?:<[^;=]*>)?\s+(\w+)\s*(?:=[^;]*)?;")
LOOKUP = re.compile(
    r"(?i)\b(?:get_object_or_404|get_or_404|findById\w*|findByPk|findOne|findUnique\w*|find_by_id|session\.get|db\.get|\.objects\.(?:get|filter)|getOne|getReferenceById|\.first\(|\.scalar\w*\(|"
    r"queryrow\w*|query\w*\(|exec\w*\(|\bWHERE\b|query_row|fetchrow|fetch_one|fetchone|select\(|where\()")
ID = re.compile(r"(?i)\b(?:\w*_?id|pk|uuid|slug|ref(?:erence)?|number|key|token|name)\b")

ASKS: list[Ask] = [
    # ---------- security ----------
    Ask("role", "security", re.compile(r"(?i)\badmin|role|permission|approve|refund|transfer|impersonat|ban|suspend|promot|invite|revoke|payout|delete|remove|archive|export|purge|bulk"),
        "", "Missing authorization check", 9),
    Ask("sql", "security", re.compile(r"(?i)(?:text|raw|execute\w*|query\w*|extra|RawSQL|order_?by\w*|whereRaw|orderByRaw|createQuery|createNativeQuery|prepare\w*|literal_column|unsafe)\s*[(\[`].*"
        r"(?:\bf[\"']|\$\{|%\s*[\w(]|\.format\(|\"\s*\+|'\s*\+|`)|\bf[\"'].*\b(?:select|where|order by|insert|update|delete|and|or|like|limit)\b.*\{"
        r"|\b(?:SELECT|WHERE|ORDER BY|GROUP BY|AND|OR|LIKE|ILIKE|FROM|SET|LIMIT)\b[^\"`]{0,80}(?:\$\{|(?<![\w$])[%'(]*\{)\w[^}]*\}"
        r"|(?:Sprintf|concat)\(.*\b(?:select|where|order by|insert|update|delete)\b|\"[^\"]*\b(?:select|where|order by|and|like)\b[^\"]*\"\s*\+"),
        "Text is put together with SQL here. Can a value from a request (also a sort column or direction, a search word) reach it without a fixed list or a bound parameter?",
        "SQL injection", 9),
    Ask("html", "security", re.compile(r"dangerouslySetInnerHTML|innerHTML|outerHTML|insertAdjacentHTML|document\.write|mark_safe|Markup\(|\|\s*safe\b|autoescape\s*(?:=\s*False|off)|v-html|"
        r"bypassSecurityTrust|template\.HTML\(|\{\{\{|raw\(|<\w+[^>`]*>[^`]*\$\{|\bf[\"']<\w+|\"<[a-z]+[^\"]*\"\s*\+"),
        "Text becomes HTML here. Can it hold something a user wrote, and is that escaped or sanitised before this line (also inside attributes, links and script blocks)?",
        "Cross-site scripting (XSS): user text becomes HTML", 9),
    Ask("href", "security", re.compile(r"\bhref=\{|\bsrc=\{(?!`?/)|location\s*(?:\.href)?\s*=|window\.open\("),
        "A link target comes from data here. Can a user choose it, and is a javascript: address refused?", "Cross-site scripting through a javascript: link", 6),
    Ask("template", "security", re.compile(r"render_template_string|Template\(|from_string\(|new Function\(|compile\(|\.eval\(|\beval\(|\bexec\("),
        "Text is run as a template or as code here. Can a user write any part of that text?", "Template or code injection", 8),
    Ask("ssrf", "security", re.compile(r"(?i)\b(?:requests|httpx|client|session|http|axios|got|urllib\.request|resttemplate|webclient)\.(?:get|post|put|request|head|urlopen|do|getforobject|exchange)\(\s*(?![\"'`]https?:)[^)\n]*(?:url|uri|link|"
        r"href|endpoint|callback|webhook|host|target|address)|\b(?:fetch|urlopen|axios|got)\(\s*(?![\"'`]https?:)(?:`\$\{)?[^)\n]*(?:url|uri|link|callback|webhook|host|target|endpoint)"),
        "The server opens an address here. Can a user choose it, and are internal addresses (localhost, 10.x, 169.254.169.254) and redirects to them refused?",
        "Server-side request forgery (SSRF)", 8),
    Ask("redirect", "security", re.compile(r"(?i)\b(?:redirect\w*|RedirectResponse|sendRedirect|HttpResponseRedirect)\(\s*(?!(?:url_for|reverse)\(|[\"'`][^\"'`{$]*[\"'`]\s*[,)])[^)\n]"),
        "The browser is sent to an address that is not fixed. Can a user choose it, and is an address on another host refused?", "Open redirect", 7),
    Ask("path", "security", re.compile(r"(?i)(?:os\.path\.join|path\.(?:join|resolve)|Path\(|Paths\.get|filepath\.Join|File\(|open\w*\(|sendFile|send_file|FileResponse|readFile\w*|createReadStream|createWriteStream|"
        r"extract\w*\(|unlink|rmtree|\bz(?:ip)?\w*\.open|getName\(\)|\s/\s*\w*(?:name|path|file)\w*)"),
        "A file path is built here. Can a user choose part of it (a file name of an upload, a name inside an archive), and is \"../\" or an absolute path refused after the join?",
        "Path traversal", 7, unless=re.compile(r"__file__|BASE_DIR\s*/\s*[\"']")),
    Ask("deserialize", "security", re.compile(r"pickle\.loads?|yaml\.(?:load|unsafe_load)\(|marshal\.loads|ObjectInputStream|readObject\(|unserialize\(|jsonpickle|dill\.|XMLDecoder|"
        r"DocumentBuilderFactory|SAXParser\w*|XMLInputFactory|etree\.(?:parse|fromstring|XMLParser)|xml2js|libxml"),
        "Outside data is turned into objects (or XML) here. Who can send it, and can it run code or load external entities?", "Insecure deserialization or XML external entity", 8),
    Ask("compare", "security", re.compile(r"(?i)(?:signature|\bsig\b|hmac|digest|token|secret|api_?key|otp|csrf|mac)\w*[\w.()\[\]\"']*\s*(?:===?|!==?)\s*(?!None|null|undefined|[\"'`]{2}|true|false|0\b)|"
        r"(?:===?|!==?)\s*\w*(?:signature|hmac|digest|secret|api_?key|otp)\w*|\.equals\(\s*\w*(?:signature|hmac|digest|secret|token)\w*"),
        "A secret or signature is compared here. Is the comparison constant-time, over the raw data, and is an old or repeated message refused?",
        "Secret or signature is not compared in constant time", 7, unless=re.compile(r"compare_digest|timingSafeEqual|MessageDigest\.isEqual|ConstantTimeCompare|hmac\.Equal")),
    Ask("massassign", "security", re.compile(r"\*\*\s*(?:request|payload|data|body|validated_data|\w+\.(?:model_dump|dict)\()|setattr\(\s*\w+\s*,\s*\w+\s*,|\.\.\.\s*(?:req\.body|body|input|dto|data|payload|changes|patch|update\w*|params)\b|"
        r"Object\.assign\(\s*\w+\s*,\s*(?:req|body|dto|input|data|payload|changes|patch)|\.(?:update|create|insert|merge|set|save)\(\s*(?:req\.body|body|dto|payload|input|data|changes|patch)\s*[,)]|"
        r"fields\s*=\s*[\"']__all__[\"']|BeanUtils\.copyProperties|ShouldBindJSON|BindJSON"),
        "Fields sent by the client are copied into a record here. Can the client set one it must not (role, owner, tenant, price, status, balance)?",
        "Mass assignment: the client can set protected fields", 8),
    Ask("proto", "security", re.compile(r"for\s*\(\s*(?:const|let|var)\s+\w+\s+(?:in|of)\s+(?:Object\.keys\()?\w+|\w+\[\w+\]\s*=\s*(?:\w+\[\w+\]|\w*[mM]erge\w*\()|[mM]erge\w*\(\s*\w+\[\w+\]"),
        "Keys from an object are copied one by one here. Can the object come from a request, and are __proto__, constructor and prototype skipped?",
        "Prototype pollution", 7, unless=re.compile(r"__proto__|hasOwn|Object\.create\(null\)|new Map")),
    Ask("failopen", "security", re.compile(r"(?i)^\s*(?:\}\s*)?(?:except\b|catch\b|rescue\b)|if err != nil"),
        "What happens to a request when this error path runs inside a check of identity or rights? Letting it through means everyone gets in when the service is down.",
        "The check fails open on an error", 4),
    Ask("bypass", "security", re.compile(r"(?i)(?:url|path|originalUrl|pathname|host|origin|referer|email|domain|target|next|return_?to|redirect\w*|destination)\w*(?:\(\))?\.(?:includes|indexOf|startsWith|endsWith|contains|startswith|endswith|match|test|hasPrefix|hasSuffix)\(|"
        r"strings\.(?:Contains|HasPrefix|HasSuffix)\(|[\"'][^\"']+[\"']\s+in\s+(?:request\.)?(?:url|path|host|origin)"),
        "A decision depends on a text match in an address, host or e-mail. Can a caller write a value that matches and still reaches something else (query text, a longer host name)?",
        "The check can be bypassed with a crafted value", 7),
    Ask("expiry", "security", re.compile(r"(?i)(?:jwt\.(?:encode|sign|decode|verify)|token_urlsafe|randomBytes|uuid4\(|session\[|session\.|create\w*token|generate\w*token|issue\w*token|setCookie|set_cookie|\.cookie\()"),
        "A token, session or cookie is made or accepted here. Does it expire, can it be used only as often as intended, is a new session id given at login, and are the cookie flags set?",
        "Token or session without expiry or renewal", 5),
    Ask("oauthstate", "security", re.compile(r"(?i)\b(?:oauth|authorize_url|authorization_code|grant_type|callback)\b"),
        "This is part of a sign-in with another service. Is the state value from the start of the sign-in compared at the end, and is the address to return to checked?",
        "Missing state check in the sign-in callback", 6),
    Ask("logsecret", "security", re.compile(r"(?i)(?:log\w*|console|print\w*|fmt)\.?\w*\(.*(?:password|secret|token|api_?key|authorization|card|cvv|ssn|headers|cookie)"),
        "Does this line write a password, token, key or card number to a log?", "Secret written to the log", 6),
    Ask("regex", "security", re.compile(r"new RegExp\(|re\.(?:compile|match|search)\(\s*(?!r?[\"'])|\([^()\n]*[+*][^()\n]*\)\s*(?:[+*]|\{\d+,\})"),
        "Is this pattern built from user text, or can it take very long on a crafted input (a repeated group that is repeated again)?", "Regular expression can be abused (ReDoS)", 4),
    # ---------- bugs ----------
    Ask("float", "bug", re.compile(r"(?i)(?:\bfloat\(|parseFloat|Number\(|\bdouble\b|float64|\bround\(|Math\.round|toFixed|\bint\().*(?:price|amount|total|cents|fee|balance|tax|rate|cost|money|sum|vat|discount)|"
        r"(?:price|amount|total|fee|balance|tax|cost|cents|share|percent|discount|weight|rate|quantity)\w*\"?\)?\s*(?:\*|//?)\s*(?:100|1000|60|percent|rate)\b|(?:percent|rate|ratio)\w*\s*(?://?)\s*100\b"),
        "An amount is converted, split or rounded here. Is the factor right (cents and whole units, grams and kilograms), is anything lost by rounding, and does the sum still equal its parts?",
        "Wrong amount through rounding or units", 7),
    Ask("cachekey", "bug", re.compile(r"(?i)\b\w*key\w*\s*(?::=|=)\s*(?:f[\"']|`|\"|fmt|str|\()|return\s+(?:f[\"'][\w:-]*[:/|]\{|`[\w:-]*[:/|]\$\{)|cache\w*\.(?:get|set|setex|put)\w*\(\s*(?:f[\"']|`)"),
        "A key for stored results is built here. Does it hold everything the result depends on (tenant, user or role, language, page, filters)? Otherwise one caller gets another's data.",
        "Cache key leaves out what the result depends on", 7),
    Ask("await", "bug", re.compile(r"asyncio\.create_task\(|ensure_future\(|^\s*(?:this\.)?\w+(?:\.\w+)*\([^)]*\);?\s*$"),
        "Does this call return a promise, coroutine or task that nobody awaits or keeps? Then an error is lost, or the work can stop or come too late.",
        "Asynchronous call is not awaited or not kept", 6),
    Ask("swallow", "bug", re.compile(r"(?i)^\s*(?:\}\s*)?(?:except\b[^:]*:\s*(?:pass|continue|return)?\s*$|catch\s*(?:\([^)]*\))?\s*\{\s*\}?\s*$)|\b_\s*(?:,\s*\w+\s*)?:?=\s*\w+(?:\.\w+)*\(|\.catch\(\s*\(\)\s*=>|^\s*\w+(?:\.\w+)*\.(?:Commit|Exec\w*|Scan|Write\w*|Encode|Send|Flush)\([^)]*\)\s*$"),
        "An error is caught or ignored here. Does the caller learn that the work failed, or is a failure answered as success (and never tried again)?",
        "A failure is hidden from the caller", 5),
    Ask("retry", "bug", re.compile(r"(?i)\bretr(?:y|ies)\b|max_attempts|attempt\b|webhook|idempot|event_?id|delivery|on_?message|consume|\.ack\("),
        "The same work can run twice here (a retry, a repeated message). Is the second run recognised, with one key that stays the same for all tries?",
        "Repeated work is not recognised (no idempotency)", 7),
    Ask("listener", "bug", re.compile(r"addEventListener\(|\bsubscribe\w*\(|\.on\(\s*[\"'`]|\.subscribe\(|setInterval\(|\.addListener\(|emitter\.\w+\("),
        "A listener, subscription or timer starts here. Where is this one stopped (the same function object) when the component or connection goes away?",
        "Listener or timer is never removed (memory leak)", 7),
    Ask("resource", "bug", re.compile(r"(?<!with )(?<!async with )\b(?:open|connect|acquire|getConnection|get_connection|NewReader|mkstemp|NamedTemporaryFile|mkdtemp|Popen|createReadStream|\w*[pP]ool\.(?:get|connect|acquire)\w*)\(|"
        r"rows,\s*err\s*:?=|resp,\s*err\s*:?=|new File\w*Stream\("),
        "Something is opened here. Is it closed or given back on every way out, also after an error?", "Resource is not closed on every path", 5,
        unless=re.compile(r"\bfinally\b|defer \w+(?:\.\w+)*\.(?:Close|Release)\(")),
    Ask("time", "bug", re.compile(r"(?i)datetime\.(?:now|utcnow|today|combine)\(|date\.today\(|timedelta\(\s*days|new Date\(|LocalDate|time\.Now\(|<=?\s*[\w.]*\(?\s*\w*(?:end|until|to)\b\w*|between\(|strptime\(|toISOString"),
        "Dates are computed or compared here. Is the time zone right, and is the first and the last day of a range counted once (an end date means the whole day)?",
        "Wrong date boundary or time zone", 5),
    Ask("page", "bug", re.compile(r"(?i)\boffset\(|\blimit\(|\.skip\(|\.take\(|\bpage\b.*[*-]|\[\s*\w+\s*:\s*\w+\s*\+|LIMIT\s+[\d$%?:]"),
        "Results are split into pages here. Is the first page right, is the order fixed, and is the total counted with the same filter?", "Paging skips or repeats rows", 4),
    Ask("stale", "bug", re.compile(r"useEffect\(|useCallback\(|useMemo\("),
        "Does this hook use a value that is missing from its dependency list, or keep a request or timer running after the next run? A late answer then overwrites a newer one.",
        "Stale value or late answer in an effect", 7),
    Ask("mutate", "bug", re.compile(r"\b(?:state|prev|props|items|rows|list|data)\w*\.(?:push|sort|splice|reverse|unshift)\(|def \w+\([^)]*=\s*(?:\[\]|\{\})|^(?!\s*(?:const|let|var)\b).*\b(?:prev|state)\.\w+\s*="),
        "Is shared data changed in place here (state of a component, a default argument, an object the caller still uses)?", "Shared data is changed in place", 5),
    Ask("migration", "bug", re.compile(r"migrations\.(?:AddField|RemoveField|AlterField|RenameField|RunPython|RunSQL|AddConstraint|DeleteModel)|op\.(?:add_column|drop_column|alter_column|execute|create_unique_constraint)|ALTER TABLE|addColumn|removeColumn|dropColumn"),
        "This step runs on a table that already has rows. Does it work for them (a value for each row, unique values, nothing dropped before it was copied), and can it be undone?",
        "Migration step fails or loses data on existing rows", 8),
    # ---------- performance ----------
    Ask("nplus1", "performance", re.compile(r"(?i)\.objects\.|session\.(?:query|execute|scalars?|get)|\.query\(|\.execute\(|await \w+\.(?:find|get|fetch|query)\w*\(|\.save\(|\.commit\(|db\.\w+\(|\.findBy\w+\(|\.(?:query|exec|queryrow)(?:context)?\(|^\s*\w+\s*=\s*[a-z]\w*\.[a-z]\w*\s*$"),
        "This runs once per row of a loop. Does it ask the database each time (also by reading a related object that was not loaded with the rows)? Is one call for all rows possible?", "One database call per row (N+1)", 8),
    Ask("grow", "performance", re.compile(r"(?i)(?:cache|seen|memo|store|registry|history|buckets?|clients|sessions|pending|queue)\w*(?:\[[^\]]+\]\s*=|\.(?:set|add|append|push|put)\()"),
        "Entries are added here. What removes them? Without a limit or an expiry the memory grows for as long as the process runs.", "Collection grows without limit (memory leak)", 7,
        unless=re.compile(r"(?i)maxsize|max_size|lru|expire|evict|ttl|\.delete\(|popitem|setex"), file_wide=False),
    Ask("readall", "performance", re.compile(r"\.read\(\)|\.readlines\(\)|readFileSync|ReadAll\(|\.all\(\)|findAll\(\)|fetchall\(\)|readAllBytes|list\(\w+\.objects|\.arrayBuffer\(\)"),
        "Everything is read into memory here. How large can it get, and does a user decide that?", "Unbounded read into memory", 5),
    Ask("blocking", "performance", re.compile(r"\btime\.sleep\(|\brequests\.\w+\(|\bopen\(|subprocess\.run|Sync\("),
        "Is this blocking call inside an async function or a request handler, where it stops all other requests?", "Blocking call in asynchronous code", 6),
    Ask("unbounded", "performance", re.compile(r"Promise\.all\(|asyncio\.gather\(|\bgo func\(|ThreadPool\w*\(\)|errgroup"),
        "How many of these run at the same time, and does the input decide that? Is there a limit?", "Unlimited parallel work", 5),
]

LOCK = re.compile(r"(?:with|async with)\s+([\w.\[\]()]*lock\w*(?:\([^)]*\))?(?:\[[^\]]*\])?)|((?:\w+\.)*\w*[mM]u(?:tex)?)\.R?Lock\(\)|synchronized\s*\(?\s*(\w+)?|\b(\w*[lL]ock)\.(?:lock|acquire)\(|await\s+(\w+(?:\.\w+)*[mM]utex)\.")
FIELD = re.compile(r"(?:self|this|[a-z]{1,2})\.([A-Za-z_]\w*)")
WRITE = re.compile(r"(?:self|this|[a-z]{1,2})\.([A-Za-z_]\w*)(?:\[[^\]]+\])?\s*(?:[-+*/|&]?=(?!=)|\+\+|--|\.(?:append|pop|add|remove|discard|clear|update|setdefault|push|delete|set|put|insert)\()|"
                   r"\bdelete\(\s*\w+\.(\w+)|\bdel self\.(\w+)")
READ_CHECK = re.compile(r"(?i)\bif\b.*(?:exists|count|\bin\b|not in|has\(|get\(|is None|== ?null|=== ?undefined|<=?|>=?|remaining|available|balance|stock|quota|limit|status|used|len\()")
DB_WRITE = re.compile(r"(?i)\.(?:save|commit|insert|create|update|add|execute|bulk_create|exec\w*)\(|\bINSERT\b|\bUPDATE\b")
ATOMIC = re.compile(r"(?i)select_for_update|with_for_update|FOR UPDATE|on_conflict|ON CONFLICT|get_or_create|F\(|\block\b|_lock|mutex|serializable|update_or_create|IntegrityError|unique")
DB_READ = re.compile(r"(?i)\w+\(\s*(?:self\.)?(?:db|session|tx|conn|ctx, ?tx)\b|\b(?:objects|session|db|tx|conn|repo\w*|prisma|knex|cursor|store)\b.*\.(?:get|filter|first|query\w*|find\w*|count|exists|scalar\w*|execute|select|one)\w*\(")


def _indent(x: str) -> int:
    return len(x) - len(x.lstrip())


def blocks(code: str) -> list[Block]:
    """Functions, methods and route handlers with their decorators, by indentation."""
    lines = code.split("\n")
    out: list[Block] = []
    for i, x in enumerate(lines):
        m, call = DEF.match(x), None if x.lstrip().startswith("@") else ROUTE_CALL.search(x)
        name = next((g for g in m.groups() if g), "") if m else ""
        if name in NOT_NAMES or (m and m.group("method") and not x.rstrip().endswith(("{", "(", ",")) and not x.rstrip().endswith(")")):
            name = ""
        if m and m.group("method") and (x.rstrip().endswith(")") or re.match(r"\s*(?:return|await|throw|new|else)\b", x)):
            name = ""
        if not name and not call:
            continue
        if call and call.group("verb") == "use":
            continue
        indent, end = _indent(x), i + 1
        while end < len(lines) and (not lines[end].strip() or _indent(lines[end]) > indent or lines[end].lstrip().startswith((")", "}", "]"))):
            end += 1
            if _indent(lines[end - 1]) == indent and lines[end - 1].strip().startswith("}") and not lines[end - 1].rstrip().endswith(("{", "(")):
                break
        top = i
        while top > 0 and lines[top - 1].strip() and _indent(lines[top - 1]) >= indent and (lines[top - 1].lstrip().startswith(("@", ")", "]")) or _indent(lines[top - 1]) > indent) \
                and i - top < 12:
            top -= 1
        while top < i and not lines[top].lstrip().startswith("@"):
            top += 1
        head_end = i
        while head_end < min(end, i + 14) and not re.search(r"[:{]\s*$|=>\s*\{?\s*$", lines[head_end]):
            head_end += 1
        head = "\n".join(lines[top:head_end + 1])
        block = Block(name or f"{call.group('verb').upper()} {call.group('path').strip()}", i + 1, end, head, "\n".join(lines[i:end]), top=top + 1)
        block.route = bool(call or ROUTE_HEAD.search(head) or re.match(r"\s*(?:async )?def \w+\((?:self, *)?request\b", x) or
                           (name in VIEW_METHODS and re.search(r"(?m)^class \w*(?:View|ViewSet|Controller|Resource)\b", code)))
        block.guards = [a or b for a, b in GUARD.findall(head)]
        if call:                                       # router.get("/x", requireAuth, limit(5), async (req, res) => {
            middle = re.split(r"(?:async\s*)?(?:\(|function\b)[^()]*\)?\s*=>|(?:async\s+)?function\b|\basync\b", call.group("rest"))[0]
            block.guards += [w.strip() for w in re.findall(r"[A-Za-z_][\w.]*(?:\([^)]*\))?", re.sub(r"\"[^\"]*\"|'[^']*'|`[^`]*`", "", middle))]
        out.append(block)
    # a handler written inside a call is one block, not two
    return [b for k, b in enumerate(out) if not any(o is not b and o.line == b.line and k > j for j, o in enumerate(out))]


def _checks(b: Block, helpers: dict[str, str] | None = None) -> str:
    """What a function does to check its caller: comparisons, helpers named like a check, helpers that are given the user, and
    functions of this file that contain a check themselves."""
    body = b.body.split("\n", 1)[-1]
    found = [a or c for a, c in BODY_CHECK.findall(body)]
    found += [f"{n}() which has {helpers[n]}" for n in dict.fromkeys(re.findall(r"(\w+)\(", body)) if helpers and n in helpers and n != b.name]
    found += [f"{name}(... the user ...)" for name in PASSES_USER.findall(body) if name not in ("print", "str", "len", "int", "info", "commit")]
    return _clip(found)


def _clip(names: Iterable[str]) -> str:
    seen = list(dict.fromkeys(" ".join(n.split())[:50] for n in names))
    return ", ".join(seen[:5]) if seen else "none"


def _helpers(found: list[Block]) -> dict[str, str]:
    """Functions of the file that compare something with the caller, and the first such comparison."""
    out = {}
    for b in found:
        own = [a or c for a, c in BODY_CHECK.findall(b.body.split("\n", 1)[-1])]
        if own:
            out[b.name] = " ".join(own[0].split())[:50]
    return out


def entry_points(code: str, found: list[Block] | None = None) -> str:
    """A table of the handlers a request can reach, with the checks each one has. "" when there are none or only one."""
    rows = []
    all_blocks = found if found is not None else blocks(code)
    helpers = _helpers(all_blocks)
    every = [b for b in all_blocks if b.route and not re.match(r"(?:write|fail|send|respond|render)", b.name)]
    whole = re.findall(r"(?m)^\s*(permission_classes\s*=.*|@(?:PreAuthorize|RolesAllowed|UseGuards|Secured)\(.*\)|\w*[rR]outer\.use\([^\"'`]*\)|router\s*=\s*APIRouter\(.*dependencies.*)$", code)
    for b in every:
        rows.append(f"- L{b.line} {b.name}: guards: {_clip(b.guards)}; checks in the body: "
                    f"{_checks(b, helpers)}")
    if len(rows) < 2:
        return ""
    head = "Entry points and the checks each has (compare them: one with less than its siblings may be a gap):"
    if whole:
        head += f"\n(for all of them: {_clip(w.strip() for w in whole)})"
    return "\n".join([head, *rows[:25]])


def _locks(code: str, found: list[Block], maps: bool = False) -> list[Lead]:
    """Shared fields that one function changes under a lock and another one without."""
    guarded: dict[str, tuple[str, int]] = {}
    free: list[tuple[str, int, str]] = []
    for b in found:
        locked = LOCK.search(b.body)
        for k, x in enumerate(b.body.split("\n")):
            changed = [next((g for g in groups if g), "") for groups in WRITE.findall(x)]
            if maps and not locked:
                changed += re.findall(r"\b[a-z]{1,4}\.(\w+)\[[^\]]+\]", x)          # reading a map while another one writes it
            for name in changed:
                if not name or "lock" in name.lower() or b.name in ("__init__", "constructor") or b.name.startswith("New"):
                    continue
                if locked:
                    guarded.setdefault(name, (b.name, b.line + k))
                else:
                    free.append((name, b.line + k, b.name))
    return [Lead(n, "bug", "lock", f"{b}() uses `{name}` without a lock, but {guarded[name][0]}() (line {guarded[name][1]}) holds one for it. Can two calls run at the same time here?",
                 f"Race: `{name}` is used without its lock", 9)
            for name, n, b in free if name in guarded]


def _check_then_act(b: Block) -> Lead | None:
    """A decision on a value that was read before, followed by a write, with nothing that keeps two requests apart."""
    if ATOMIC.search(b.body) or LOCK.search(b.body):
        return None
    lines = b.body.split("\n")
    read = next((k for k, x in enumerate(lines[1:], 1) if DB_READ.search(x) or re.search(r"\b(?:self|this)\.\w+(?:\.get\(|\.has\(|\[)|\bawait\b", x)), None)
    if read is None:
        return None
    test = next((k for k in range(read, len(lines)) if READ_CHECK.search(lines[k])), None)
    write = next((k for k in range((test or 0) + 1, len(lines)) if DB_WRITE.search(lines[k]) or WRITE.search(lines[k])), None) if test is not None else None
    if test is None or write is None:
        return None
    return Lead(b.line + test, "bug", "race", f"{b.name}() reads a value (line {b.line + read}), decides on it here, and writes later (line {b.line + write}). "
                "What happens when two requests do this at the same moment: is there a row lock, a unique constraint or one atomic statement?",
                "Race between the check and the write", 7)


def _ownership(b: Block, helpers: dict[str, str]) -> Lead | None:
    """A record is loaded by an id from the request, and the function never mentions the caller."""
    if not b.route:
        return None
    lines = b.body.split("\n")
    for k, x in enumerate(lines[1:], 1):
        if LOOKUP.search(x) and ID.search(x):
            seen = _checks(b, helpers)
            return Lead(b.line + k, "security", "owner", f"{b.name}() uses an id or name from the request to load or change a record. Where is it checked that this record belongs to the caller "
                        f"(or the caller's tenant)? Checks seen in this function: {seen}.", "Any user can reach another user's record (IDOR)", 9 if seen == "none" else 6)
    return None


def _authorised(b: Block, helpers: dict[str, str]) -> Lead | None:
    if not b.route or not ASKS[0].pattern.search(b.name + "\n" + b.head):
        return None
    return Lead(b.line, "security", "role", f"{b.name}() looks like an action for some users only. Guards: {_clip(b.guards)}; checks in the body: "
                f"{_checks(b, helpers)}. Is every signed-in user (or everyone) able to call it?", ASKS[0].title,
                3 if re.search(r"(?i)role|admin|perm|scope|staff|owner|authorize|allowed", " ".join(b.guards)) else ASKS[0].weight)


def _one_time(b: Block) -> Lead | None:
    """A token, link or invitation is accepted: what makes it invalid?"""
    if not re.search(r"(?i)accept|redeem|consume|confirm|magic|activate|reset|use_|verify|join|claim_link", b.name) or \
            not re.search(r"(?i)token|invit|link|code|voucher|coupon", b.body):
        return None
    known = bool(re.search(r"(?i)expir|valid_until|max_age|ttl", b.body))
    return Lead(b.line, "security", "onetime", f"{b.name}() accepts a token, link or invitation. Does it refuse one that has expired, was used before or was withdrawn, and one that was made for "
                f"somebody else?{'' if known else ' No expiry is mentioned in this function.'}", "An expired or used token is still accepted", 6 if known else 9)


def _shared_fields(code: str, lines: list[str]) -> list[Lead]:
    """Java: one controller or service object serves all requests, so its fields are shared."""
    if not re.search(r"(?m)^\s*@(?:RestController|Controller|Service|Component|Repository)\b", code):
        return []
    out = []
    for n, x in enumerate(lines, 1):
        m = SHARED.match(x)
        if m and "static final String" not in x and not m.group(1).isupper() and _indent(x) <= 4:
            out.append(Lead(n, "bug", "shared", f"One object of this class serves all requests at the same time, so `{m.group(1)}` is shared by them. Is it changed or not thread-safe?",
                            f"Shared mutable field `{m.group(1)}` in an object that serves all requests", 8))
    return out


def _coroutines(code: str) -> set[str]:
    return set(re.findall(r"async\s+def\s+(\w+)|async\s+function\s+(\w+)|async\s+(\w+)\s*\(|(?:const|let)\s+(\w+)\s*=\s*async\b", code) and
               [n for t in re.findall(r"async\s+def\s+(\w+)|async\s+function\s+(\w+)|async\s+(\w+)\s*\(|(?:const|let)\s+(\w+)\s*=\s*async\b", code) for n in t if n])


def find(code: str, language: str = "", other_files: str = "") -> list[Lead]:
    """All leads of a file, in line order. `other_files`: text of imported files, to know which of their functions are async."""
    if language in ("yaml", "dockerfile", "bash", "terraform", "sql", "code"):
        return []
    lines = code.split("\n")
    every = blocks(code)
    out: list[Lead] = _locks(code, every, language in ("go", "java"))
    out += _shared_fields(code, lines)
    helpers = _helpers(every)
    make: list[Callable[[Block], Lead | None]] = [_check_then_act, _one_time, lambda b: _ownership(b, helpers), lambda b: _authorised(b, helpers)]
    out += [lead for b in every for f in make if (lead := f(b)) is not None]
    owner = [next((b for b in reversed(every) if b.line <= n <= b.end), None) for n in range(1, len(lines) + 1)]
    waits = _coroutines(code + "\n" + other_files)
    seen: dict[tuple[str, int], int] = {}
    comment = re.compile(r"^\s*(?:#|//|\*|/\*|import\b|from\b)")
    for n, x in enumerate(lines, 1):
        if not x.strip() or comment.match(x):
            continue
        b = owner[n - 1]
        for a in ASKS[1:]:
            if not a.pattern.search(x):
                continue
            place = (a.key, b.line if b else 0)
            if seen.get(place, 0) >= (12 if a.key == "migration" else 4 if b and b.end - b.line > 80 else 2) or a.unless and a.unless.search(x if b is None else b.body):
                continue
            if a.key == "await":
                name = re.search(r"(\w+)\(", x)
                if "create_task" not in x and "ensure_future" not in x and not (name and name.group(1) in waits):
                    continue
            if a.key == "nplus1" and not _in_loop(lines, n, b):
                continue
            if a.key == "blocking" and not (b and ("async" in b.head or "async" in b.body.split("\n")[0])):
                continue
            if a.key == "failopen" and not (b and re.search(r"(?i)auth|guard|permission|allow|limit|verify|check|valid", b.name)):
                continue
            seen[place] = seen.get(place, 0) + 1
            out.append(Lead(n, a.role, a.key, a.question, a.title, a.weight))
    unique = {(lead.line, lead.key): lead for lead in out}
    return sorted(unique.values(), key=lambda lead: lead.line)


def _in_loop(lines: list[str], n: int, b: Block | None) -> bool:
    depth = _indent(lines[n - 1])
    if re.search(r"\bfor\b.*\bin\b.*\]|\.map\(|\.forEach\(", lines[n - 1]):
        return True
    for k in range(n - 1, (b.line if b else 0), -1):
        x = lines[k - 1]
        if x.strip() and _indent(x) < depth:
            depth = _indent(x)
            if re.match(r"\s*(?:async\s+)?(?:for|while)\b|.*\.(?:forEach|map)\(", x):
                return True
    return False


def for_role(leads: list[Lead], role: str, start: int = 1, end: int = 10**9, limit: int = MAX_PER_PROMPT) -> list[Lead]:
    """The questions for one agent about one part of the file: the most telling ones, in line order."""
    kept: list[Lead] = []
    for lead in sorted((x for x in leads if x.role == role and start <= x.line <= end), key=lambda x: (-x.weight, x.line)):
        if sum(x.key == lead.key for x in kept) < 4 or lead.key in ("owner", "role", "migration"):       # the same question ten times teaches nothing
            kept.append(lead)
    return sorted(kept[:limit], key=lambda lead: lead.line)


def questions(leads: list[Lead]) -> str:
    return "\n".join(f"Q{i}. Line {lead.line}: {lead.question}" for i, lead in enumerate(leads, 1))
