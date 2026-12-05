"""The banned words of the purity checks, kept as SHA-256 hashes so the tree
never lists them itself.

A line is cut into words (runs of a-z and 0-9, lower-cased). Every run of one
to five words joined by single separators is written with '-' between its
words and hashed; a hash in a set below is a hit. For ANYWHERE the
separators are '-', '_', '.', '/' and ' ', so "Some-Org/repo", "some_org" and
"some org" all match the token "some-org". For PRODUCT they are '-', '.' and
'/' only, so a metric name with '_' in it is not a product's name.

ANYWHERE: names of people, employers, private hosts, nodes, repos and their
owners. Never allowed, in any file of the tree (tests/test_purity.py).
PRODUCT: lab services and lab-only layout. Not allowed in the Product's
folders (engine/, run-record/), where Overlays bring them
(tests/argo_ci_render/rules/purity.py); tests may name them.

THIS_REPO is the one owner/name that may appear: the Product's own repo.
To add a word: python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].lower().encode()).hexdigest())' WORD
"""
import hashlib
import re

THIS_REPO = "river-banks/argo-ci-engine"
MAX_RUN = 5

ANYWHERE = frozenset({
    "03c87d9a6cfc3ae9abc6860fc3b563bf64b897f0a8c2e6da30d377a1e98e95e3",
    "0606428870ac71bfae4ca2060fb4255abc89168fd92d9de83a8bc19671a9f7f7",
    "0fa46877fa8792f71d251d255a1b1166b51198c8256e296c4e80fe4936e5bea0",
    "14bbb27a3a6475fd3500e2bef1da3d292f720913da63c763552e1a5a40917dc7",
    "200900aa4629545e0f45a4bba935556530a1c123c09a2ea87e00e2bccae94249",
    "216016a8050f7df7d7302341465e5746c918aeea1e49c8cab4708e5a2159f383",
    "22ca9d3d5c98033fdc384b83bef4347a194e63acb6b42c8de69b7a1a5094eac5",
    "24313969444130e3f47e6068c1161c97b4e63ff8170466b593e649a79b7a8d83",
    "2fc0dd6d2a07756900f62e1c65f2a17e4c3d4dda68f4c25934f82de28262e028",
    "385399cbc5fe790126ef5522f1904a15e61e0b2f5b364d7e8b4406e59cb0c74e",
    "3cf1c335da535bb3932af07cc27ab534d423d5b8bed857e0458e4e476b85a542",
    "4631f244ad4495271986f2ad47fdb560fb8d94727e723e4939fe4e2448bbb156",
    "63f79cb8e03605a512496c2f5008bd1c734894e888ef30fc5a6b83dbca4c8939",
    "6b4db07c6c43d3e9c850b4245a99398b5e1a853459df3bfd10940d85ab6cf868",
    "776f69a8122fb2d9e95f8e2afcb5b9a7b9a2fffe221e2a7a1820fc9689b702f4",
    "7ce479485b0afa3c42e0fe34d63024f1b1f80deec216e5f3b01c291d963786e0",
    "82af11cdadda7634199b5c5eed1d44a2fca7bb229204ad6234824020870d26c1",
    "83e76326fe0ebc9d5a474593eda606f898eef0a6fa7c03f6c8dce7e79f95b33f",
    "96891123daf861ddd30150282caccf08e0e68e4c8f94e6430c298dbfcfeb02a6",
    "a1c46ccdc5fec11b6c51cba5002b121918ba7efafcccb6f7a53871e5b490a1ac",
    "a45895125f7b00e03d5104cb512a0a137ad35fb34f8ff24afad0f3fdac670975",
    "a4e463d7dec930ea7f5a7d92fc3b798a167c7c206438739d4c82d96d5ebf2cfe",
    "a7b7bb6dd5c5b1019f316e3e84eeba48c33625075999f6d38a240bd337a40457",
    "b16a5d070c9d5db6ff86ca924bfb2c13b04a6c8ac2362822513b57ee4f86bccb",
    "b1a32426fc57f4734899cefd3fbcb684a3436c8651cd4fcf622a305ab33a5e63",
    "b40148211d79a7de18677ae50b983d2b85060ccc47715ea22de4cd66cb392718",
    "b70799c09d7f41a06330449ce04871096739e873f4d42c3f22d2cc03f38b3f95",
    "cc27903e5384f8aff8889316e77f3750d21bf8b207f51aad33ccf142aa32d456",
    "d7ae9de750a5640adf6e724d72643767faa73bca2941781dae9d276ff2d4b4ca",
    "dec3d3b71c2c1ff172e68226254801e0f9dc3d0c150c18e258bdd8f713639860",
    "eb2b9cdff3f7442714db1a437f3aff7840bce3996753fa18ab4aee60f0586d75",
    "f29d5e2c32ece9fb045b3a82739f2a6ecdabc5a78d1aadf0314edef46e02211a",
})
PRODUCT = frozenset({
    "9fec08e4574bcb96d535c9616cbf153b8dc686f5be9c30eed44946910750acec",
    "03ee513f18df56f6020a2c70f35aaffc349fc2d766d3048f595643bf2e2a0d01",
    "0472353d175695d627ce875ebb49f0105e6cb9dae96eaf90727f4511e5e13290",
    "07a80d4ee0cb58016eae69276cd6d00c98c5dd1c95ab6bbbd7e0567aa28444ba",
    "08b0c97d2d07a4878cc54faf3a9223a48119548a859a35324603550115cb18c8",
    "118785156761a89d60f12ca9ed61c4e5193b18e58cab73b918871b00ed81bace",
    "2042f59bdad57634f118914361c6808c10f8bf10720fcc89bea029a87ed7cd47",
    "2e25545d2d0f8281721eac83ed107052a777181c0b1c9efcadb207483bcb8fbc",
    "871365c2121f143e593dd226d1ca82d39b74d54eddd2e6636e32c06c7ce3260d",
    "bf686b8a0da03dff9f9fe022f7bc0d706adcf2adc9025ccb3010f09607b7a904",
    "bf9f9d1b7f006b1e58ef724fe380a7b2b6d9b36ec1293318698f7b7d39c3dadd",
    "c1d64b2d4cb30f1be788cc4d246ddd9fc1fe85a3eb3a85a3de33829dfaf6ce7d",
    "e6f0a1fbb43c89196dcfcbef85908f19ab4c5f7cc4f4c452284697757683d7ef",
})

_WORD = re.compile(r"[a-z0-9]+")


ANYWHERE_SEPS = "-_./ "
PRODUCT_SEPS = "-./"


def runs(line, seps=ANYWHERE_SEPS):
    """Every run of 1..MAX_RUN words in LINE whose separators are each one
    character of SEPS, joined by '-'."""
    low = line.lower().replace(THIS_REPO, " ")
    words = [(m.start(), m.end(), m.group()) for m in _WORD.finditer(low)]
    for i in range(len(words)):
        run = [words[i][2]]
        yield run[0]
        for j in range(i + 1, min(i + MAX_RUN, len(words))):
            gap = low[words[j - 1][1]:words[j][0]]
            if len(gap) != 1 or gap not in seps:
                break
            run.append(words[j][2])
            yield "-".join(run)


def hits(line, banned, seps=None):
    """The runs of LINE whose hash is in BANNED, in order, without repeats.
    SEPS defaults to PRODUCT_SEPS when BANNED is PRODUCT, else ANYWHERE_SEPS."""
    if seps is None:
        seps = PRODUCT_SEPS if banned is PRODUCT else ANYWHERE_SEPS
    seen = []
    for run in runs(line, seps):
        if run not in seen and hashlib.sha256(run.encode()).hexdigest() in banned:
            seen.append(run)
    return seen
