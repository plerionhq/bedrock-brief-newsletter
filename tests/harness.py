"""
Load Lambda handlers offline.

The dependency layer holds Linux wheels, so newspaper, feedparser and friends
cannot be imported on a developer machine. Stub them, then load the handler by
path. botocore is real, so retry and timeout settings are checked against the
library that actually enforces them.

Nothing here reaches the network, AWS or Ghost.
"""

import importlib.util
import sys
import types
from pathlib import Path

LAMBDA_DIR = Path(__file__).resolve().parent.parent / "lambda"


class Recorder:
    """Stands in for a boto3 client and records what was asked of it."""

    def __init__(self, service, **kwargs):
        self.service = service
        self.kwargs = kwargs
        self.calls = []
        self.responses = {}
        self.errors = {}

    # Only real boto3 operations answer. A recorder that accepts any attribute
    # lets a typo like s3.putObject() pass the suite silently.
    OPERATIONS = {
        "s3": {"get_object", "put_object", "head_object", "list_objects_v2"},
        "bedrock-runtime": {"invoke_model"},
        "bedrock-agent": {"prepare_agent", "get_agent"},
        "bedrock-agent-runtime": {"invoke_agent"},
        "ssm": {"get_parameter"},
    }

    def __getattr__(self, name):
        known = self.OPERATIONS.get(self.service)
        if known is not None and name not in known:
            raise AttributeError(
                f"'{self.service}' client has no operation '{name}'"
            )

        def call(**kwargs):
            self.calls.append((name, kwargs))
            if name in self.errors:
                raise self.errors[name]
            result = self.responses.get(name)
            return result(**kwargs) if callable(result) else result

        return call


def _module(name, **attrs):
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


class _RequestException(Exception):
    pass


def _install_stubs():
    """Register fake third-party modules. Real botocore is left alone."""
    clients = []

    def client(service=None, service_name=None, **kwargs):
        # boto3 accepts the service positionally or as service_name. A stub
        # that only accepts one silently turns real calls into TypeErrors,
        # which a broad `except Exception` then swallows into a passing test.
        name = service or service_name
        assert name, "boto3.client called without a service name"
        rec = Recorder(name, **kwargs)
        clients.append(rec)
        return rec

    boto3 = _module("boto3", client=client, _clients=clients)

    exceptions = _module(
        "requests.exceptions",
        RequestException=_RequestException,
        Timeout=type("Timeout", (_RequestException,), {}),
    )
    utils_mod = _module("requests.utils", get_encodings_from_content=lambda c: [])
    class Session:
        """Follows the stubbed redirect chain so resolution is not faked."""

        max_redirects = 30

        def get(self, url, **kwargs):
            return requests.get(url, **kwargs)

    requests = _module(
        "requests",
        Session=Session,
        exceptions=exceptions,
        utils=utils_mod,
        get=lambda *a, **k: (_ for _ in ()).throw(AssertionError("unstubbed requests.get")),
        post=lambda *a, **k: (_ for _ in ()).throw(AssertionError("unstubbed requests.post")),
        put=lambda *a, **k: (_ for _ in ()).throw(AssertionError("unstubbed requests.put")),
    )

    class Article:
        """Minimal newspaper3k Article. Tests override parse behaviour."""

        parsed = []

        def __init__(self, url, **config):
            self.url = url
            self.config = config
            self.title = ""
            self.text = ""
            self.html = ""

        def download(self, input_html=None):
            self.html = input_html

        def parse(self):
            Article.parsed.append((self.url, self.config))
            self.title = f"title of {self.url}"
            self.text = f"body of {self.url}"

    newspaper = _module("newspaper", Article=Article)
    newspaper_conf = _module(
        "newspaper.configuration",
        Configuration=type("Configuration", (), {"browser_user_agent": "newspaper/0.2.8"}),
    )
    def _get_html_from_response(response):
        """Mirror newspaper.network._get_html_from_response.

        Stubbing this as `response.text` made the charset fix untestable: both
        the fixed and the broken expression became identical.
        """
        if getattr(response, "encoding", None) != "ISO-8859-1":
            return response.text
        html = response.content
        if "charset" not in response.headers.get("content-type", ""):
            encodings = utils_mod.get_encodings_from_content(response.text)
            if encodings:
                response.encoding = encodings[0]
                return response.text
        return html or ""

    newspaper_net = _module(
        "newspaper.network", _get_html_from_response=_get_html_from_response
    )

    class _Env:
        def __init__(self, *a, **k):
            pass

        def get_template(self, name):
            class T:
                def render(self, **kw):
                    return f"rendered:{name}:{sorted(kw)}"

            return T()

    jinja2 = _module("jinja2", Environment=_Env, FileSystemLoader=lambda *a, **k: None)

    for name, mod in {
        "boto3": boto3,
        "requests": requests,
        "requests.exceptions": exceptions,
        "requests.utils": utils_mod,
        "newspaper": newspaper,
        "newspaper.configuration": newspaper_conf,
        "newspaper.network": newspaper_net,
        "feedparser": _module("feedparser", parse=lambda *a, **k: _module("feed", entries=[])),
        "jinja2": jinja2,
        "jwt": _module("jwt", encode=lambda *a, **k: "stub.jwt.token"),
        "youtube_transcript_api": _module("youtube_transcript_api", YouTubeTranscriptApi=object),
    }.items():
        sys.modules[name] = mod

    return boto3, requests, Article


BOTO3, REQUESTS, ARTICLE = _install_stubs()


def load(handler_name):
    """Import lambda/<handler_name>/index.py with stubs in place."""
    if str(LAMBDA_DIR) not in sys.path:
        sys.path.insert(0, str(LAMBDA_DIR))
    path = LAMBDA_DIR / handler_name / "index.py"
    spec = importlib.util.spec_from_file_location(f"lambda_{handler_name}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module
