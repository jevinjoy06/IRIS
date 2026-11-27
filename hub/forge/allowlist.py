"""Per-module ATTRIBUTE ALLOWLIST for forged tool code (SA-F1 finding 2 / 3). Pure data, no imports.

Every module a forged tool may import is listed here with EXACTLY the public functions, classes and constants it may
touch. Anything else is rejected by ``hub.forge.staticcheck``: ``import enum; enum.bltns`` (the ``builtins`` module),
``typing.sys``, ``json.decoder``, ``re.enum`` ... all fail because they are simply not named below.

How the lists were built (hand-curated; see docs/plans/2026-11-21-forge-attr-allowlist-notes.md for the evidence):
start from each module's documented public API (``__all__`` / the docs), then DROP

* every re-exported module (``enum.bltns``, ``enum.sys``, ``re.enum``, ``re.functools``, ``json.decoder``,
  ``collections.abc`` from ``dataclasses``, ``statistics.random``, ``base64.struct`` ...) and every private name;
* reflective helpers that are ``getattr`` / ``eval`` in disguise (``operator.attrgetter``/``methodcaller``,
  ``typing.get_type_hints``/``ForwardRef``, ``dataclasses.make_dataclass``, ``string.Formatter``, ``functools.singledispatch*``);
* metaclass / descriptor machinery (``enum.EnumMeta``/``EnumType``/``property``, ``functools.partialmethod``/``cached_property``);
* I/O capable entry points (``json.load``/``dump``, ``base64.encode``/``decode``, ``hashlib.file_digest``, ``csv`` is
  kept because it only wraps caller-supplied iterables);
* non-deterministic clocks / hardware reads (``uuid.uuid1``/``uuid4``/``getnode``; also refused by name elsewhere);
* printing / CLI helpers (``calendar.main``/``pr*``, ``random.main``) and locale-touching classes.

Submodules appear as their own key (``collections.abc``) and as an attribute of the parent (``collections.abc``) so
``from collections import abc`` stays possible. ADD new structures here; never relax an entry without a corpus sample.
"""
from __future__ import annotations


def _w(text: str) -> frozenset:
    return frozenset(text.split())


MODULE_ATTRS: dict[str, frozenset] = {
    "math": _w("""acos acosh asin asinh atan atan2 atanh cbrt ceil comb copysign cos cosh degrees dist e erf erfc exp exp2
        expm1 fabs factorial floor fmod frexp fsum gamma gcd hypot inf isclose isfinite isinf isnan isqrt lcm ldexp
        lgamma log log10 log1p log2 modf nan pi pow prod radians remainder sin sinh sqrt sumprod tan tanh tau trunc
        ulp nextafter fma"""),
    "cmath": _w("""acos acosh asin asinh atan atanh cos cosh e exp inf infj isclose isfinite isinf isnan log log10 nan nanj
        phase pi polar rect sin sinh sqrt tan tanh tau"""),
    "statistics": _w("""NormalDist StatisticsError correlation covariance fmean geometric_mean harmonic_mean kde kde_random
        linear_regression mean median median_grouped median_high median_low mode multimode pstdev pvariance quantiles
        stdev variance"""),
    "json": _w("JSONDecodeError JSONDecoder JSONEncoder dumps loads"),
    "re": _w("""A ASCII DOTALL I IGNORECASE L LOCALE M MULTILINE Match NOFLAG Pattern RegexFlag S U UNICODE VERBOSE X
        compile error escape findall finditer fullmatch match search split sub subn"""),
    "datetime": _w("MAXYEAR MINYEAR UTC date datetime time timedelta timezone tzinfo"),
    "calendar": _w("""Calendar Day HTMLCalendar IllegalMonthError IllegalWeekdayError Month TextCalendar calendar day_abbr
        day_name firstweekday isleap leapdays month month_abbr month_name monthcalendar monthrange timegm weekday
        weekheader FRIDAY MONDAY SATURDAY SUNDAY THURSDAY TUESDAY WEDNESDAY JANUARY FEBRUARY MARCH APRIL MAY JUNE
        JULY AUGUST SEPTEMBER OCTOBER NOVEMBER DECEMBER"""),
    "decimal": _w("""BasicContext Clamped Context ConversionSyntax Decimal DecimalException DecimalTuple DefaultContext
        DivisionByZero DivisionImpossible DivisionUndefined ExtendedContext FloatOperation Inexact InvalidContext
        InvalidOperation MAX_EMAX MAX_PREC MIN_EMIN MIN_ETINY Overflow ROUND_05UP ROUND_CEILING ROUND_DOWN ROUND_FLOOR
        ROUND_HALF_DOWN ROUND_HALF_EVEN ROUND_HALF_UP ROUND_UP Rounded Subnormal Underflow getcontext localcontext
        setcontext"""),
    "fractions": _w("Fraction"),
    "itertools": _w("""accumulate batched chain combinations combinations_with_replacement compress count cycle dropwhile
        filterfalse groupby islice pairwise permutations product repeat starmap takewhile tee zip_longest"""),
    "functools": _w("""WRAPPER_ASSIGNMENTS WRAPPER_UPDATES cache cmp_to_key lru_cache partial reduce total_ordering
        update_wrapper wraps"""),
    "collections": _w("""ChainMap Counter OrderedDict UserDict UserList UserString abc defaultdict deque"""),
    "collections.abc": _w("""AsyncGenerator AsyncIterable AsyncIterator Awaitable Buffer ByteString Callable Collection
        Container Coroutine Generator Hashable ItemsView Iterable Iterator KeysView Mapping MappingView MutableMapping
        MutableSequence MutableSet Reversible Sequence Set Sized ValuesView"""),
    "string": _w("""Template ascii_letters ascii_lowercase ascii_uppercase capwords digits hexdigits octdigits printable
        punctuation whitespace"""),
    "textwrap": _w("TextWrapper dedent fill indent shorten wrap"),
    "unicodedata": _w("""bidirectional category combining decimal decomposition digit east_asian_width is_normalized lookup
        mirrored name normalize numeric unidata_version"""),
    "base64": _w("""a85decode a85encode b16decode b16encode b32decode b32encode b32hexdecode b32hexencode b64decode
        b64encode b85decode b85encode decodebytes encodebytes standard_b64decode standard_b64encode urlsafe_b64decode
        urlsafe_b64encode z85decode z85encode"""),
    "hashlib": _w("""algorithms_available algorithms_guaranteed blake2b blake2s md5 new pbkdf2_hmac scrypt sha1 sha224
        sha256 sha384 sha3_224 sha3_256 sha3_384 sha3_512 sha512 shake_128 shake_256"""),
    "hmac": _w("HMAC compare_digest digest new"),
    "secrets": _w("""SystemRandom choice compare_digest randbelow randbits token_bytes token_hex token_urlsafe"""),
    "random": _w("""Random SystemRandom betavariate binomialvariate choice choices expovariate gammavariate gauss
        getrandbits getstate lognormvariate normalvariate paretovariate randbytes randint random randrange sample seed
        setstate shuffle triangular uniform vonmisesvariate weibullvariate"""),
    "heapq": _w("heapify heappop heappush heappushpop heapreplace merge nlargest nsmallest"),
    "bisect": _w("bisect bisect_left bisect_right insort insort_left insort_right"),
    # attrgetter / methodcaller are getattr in disguise and stay out.
    "operator": _w("""abs add and_ call concat contains countOf delitem eq floordiv ge getitem gt iadd iand iconcat ifloordiv
        ilshift imatmul imod imul index indexOf inv invert ior ipow irshift is_ is_not isub itemgetter itruediv ixor le
        length_hint lshift lt matmul mod mul ne neg not_ or_ pos pow rshift setitem sub truediv truth xor"""),
    "typing": _w("""AbstractSet Annotated Any AnyStr Callable ChainMap ClassVar Collection Container Counter DefaultDict Deque
        Dict Final FrozenSet Generator Generic Hashable ItemsView Iterable Iterator KeysView List Literal LiteralString
        Mapping MappingView Match MutableMapping MutableSequence MutableSet Never NewType NoReturn
        NotRequired Optional OrderedDict Pattern Protocol Required Reversible Self Sequence Set Sized SupportsAbs
        SupportsBytes SupportsComplex SupportsFloat SupportsIndex SupportsInt SupportsRound TYPE_CHECKING Text Tuple
        Type TypeAlias TypeGuard TypeIs TypeVar TypedDict Union ValuesView assert_never assert_type cast final
        get_args get_origin is_typeddict"""),
    # EnumMeta/EnumType/property/global_* machinery and the re-exported bltns/sys are excluded.
    "enum": _w("""CONFORM CONTINUOUS EJECT Enum EnumCheck Flag FlagBoundary IntEnum IntFlag KEEP NAMED_FLAGS ReprEnum
        STRICT StrEnum UNIQUE auto member nonmember unique verify"""),
    # uuid1 / uuid4 / getnode read the clock, the MAC or the OS RNG: excluded (iris.random / iris.now instead).
    "uuid": _w("""NAMESPACE_DNS NAMESPACE_OID NAMESPACE_URL NAMESPACE_X500 RESERVED_FUTURE RESERVED_MICROSOFT RESERVED_NCS
        RFC_4122 SafeUUID UUID uuid3 uuid5"""),
    "difflib": _w("""Differ HtmlDiff IS_CHARACTER_JUNK IS_LINE_JUNK Match SequenceMatcher context_diff diff_bytes
        get_close_matches ndiff restore unified_diff"""),
    "html": _w("escape unescape"),
    "ipaddress": _w("""AddressValueError IPV4LENGTH IPV6LENGTH IPv4Address IPv4Interface IPv4Network IPv6Address
        IPv6Interface IPv6Network NetmaskValueError collapse_addresses get_mixed_type_key ip_address ip_interface
        ip_network summarize_address_range v4_int_to_packed v6_int_to_packed"""),
    "csv": _w("""DictReader DictWriter Dialect Error QUOTE_ALL QUOTE_MINIMAL QUOTE_NONE QUOTE_NONNUMERIC QUOTE_NOTNULL
        QUOTE_STRINGS Sniffer excel excel_tab field_size_limit get_dialect list_dialects reader register_dialect
        unix_dialect unregister_dialect writer"""),
    "__future__": _w("""absolute_import all_feature_names annotations barry_as_FLUFL division generator_stop generators
        nested_scopes print_function unicode_literals with_statement"""),
}

# Attributes that are themselves modules inside MODULE_ATTRS (submodules the checker tracks as module aliases).
SUBMODULES: frozenset = frozenset(k for k in MODULE_ATTRS if "." in k)

# Callables of ``re`` that take a pattern: they may only be CALLED DIRECTLY with a literal pattern (no aliasing,
# no ``map(re.compile, ...)``, no ``f = re.compile``).
RE_PATTERN_FUNCS: frozenset = _w("compile search match fullmatch split findall finditer sub subn")

# Class names that may head a ``match`` class pattern, and the keyword patterns allowed on each (none: a keyword
# class pattern is a getattr, see SA-F1 finding 1).
SAFE_MATCH_CLASSES: frozenset = _w("int str float bool list tuple dict set bytes")
SAFE_MATCH_KEYWORDS: dict[str, frozenset] = {}
