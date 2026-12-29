"""Servers for the evaluation of compressed response reuse. Not a recipe for production.

docs/README.md explains the design. All hops are in one nginx.

    client -> source: Cache Turbo with the identity body, if the request has no variant
    client -> variants: proxy_cache -> hop -> source
    source on a miss -> fill -> origin

The hop is a second address of the same server, not a server of its own: Cache Turbo gives a
page only to requests for the server and location that it was made for. The fill replaces the
origin's ETag by one per fill. A variant is stored as expired, so nginx asks the source with that
ETag before each use, and the source alone decides how long it lives.
"""

import os
from dataclasses import dataclass

from reuse_verdict import ARMS, CEILING, PLAIN, REUSE

# The codings a request takes, as the key has them. Codings in another order or with deflate
# are the same set. Everything that is not listed has no variant: weights, "*", "dcz", "identity".
SETS = {"zstd, br, gzip": "zbg", "br, gzip": "bg", "zstd, gzip": "zg", "gzip": "g"}


@dataclass(frozen=True)
class Limits:
    """Sizes and times that all servers of a comparison share."""

    source: str = "8m"
    # The number of variants depends on keys, their bytes on variants.
    keys: str = "1m"
    variants: str = "8m"
    # Both in one, for the ceiling.
    encoded: str = "9m"
    valid: str = "60s"
    # More for the source of the servers without variants, so that all have the same total.
    total: str = "17m"


def accept_map():
    """$accept_set: which codings the header offers, or nothing if the set is not exact."""
    token = r"(?:zstd|br|gzip|deflate)"
    listed = rf"^{token}(?:[ \t]*,[ \t]*{token})*$"

    def has(*names):
        return "".join(rf"(?=.*\b{name}\b)" for name in names)

    lines = [
        f'"~*{has("zstd", "br", "gzip")}{listed}" zbg;',
        f'"~*{has("br", "gzip")}{listed}" bg;',
        f'"~*{has("zstd", "gzip")}{listed}" zg;',
        f'"~*{has("gzip")}{listed}" g;',
    ]
    return "\n".join(["map $http_accept_encoding $accept_set {", 'default "";', *lines, "}"])


def accept_set(header):
    """What $accept_set is for this header."""
    offered = {coding.strip() for coding in (header or "").split(",")}
    if "gzip" not in offered or offered - {"zstd", "br", "gzip", "deflate"}:
        return ""
    return "".join(coding[0] for coding in ("zstd", "br", "gzip") if coding in offered)


def maps():
    """What decides on the way in ($variant) and on storing ($variant_refused)."""
    offers = "\n".join(f'{short} "{offer}";' for offer, short in SETS.items())
    # A request with one of these headers has no variant. That includes all requests that the
    # guard of this module can refuse.
    alone = "$http_authorization$http_cookie$http_range$http_cache_control$http_pragma"
    return f"""
        {accept_map()}
        map $accept_set $accept_offer {{ default ""; {offers} }}
        # The hop is the only client on a unix socket. Its requests go to the source, and the
        # expiry of what it stores is in the past: 1 is a second after 1970.
        map $remote_addr $client {{ default remote; "unix:" hop; }}
        map $client $hop_expires {{ default ""; hop @1; }}
        map $client:$request_method:$http_available_dictionary{alone} $variant_request {{
            default ""; "remote:GET:" 1;
        }}
        map $variant_request:$accept_set $variant {{
            default ""; "~^1:(?<variant_set>.+)$" $variant_set;
        }}
        map $upstream_http_vary $variant_vary {{
            default other; "~*^accept-encoding(?:, *accept-encoding)*$" ok;
        }}
        map $upstream_http_content_encoding:$upstream_http_x_variant_source $variant_source {{
            default other; "~^(?:zstd|br|gzip):FRESH$" ok;
        }}
        map $upstream_status:$variant_source:$variant_vary $variant_refused {{
            default 1; "200:ok:ok" "";
        }}
    """


def source(limits, *, compress):
    """The location that owns the pages: Cache Turbo, and this module for each response."""
    return f"""
        cache_turbo pages;
        cache_turbo_valid {limits.valid};
        cache_turbo_stale_mult 1;
        cache_turbo_beta 10;
        cache_turbo_bypass $http_authorization $http_cookie;
        cache_turbo_no_store $http_authorization $http_cookie;
        cache_turbo_purge on;
        autocompress {"on" if compress else "off"};
        add_header X-Variant-Source $cache_turbo_serve_reason;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $http_host;
        proxy_set_header Accept-Encoding "";
        proxy_hide_header X-Variant-Source;
        proxy_pass http://fill;
    """


def variants():
    """The compressed pages of the prototype, each valid for as long as its source is."""
    return """
        proxy_cache variants;
        proxy_cache_key $scheme:$http_host:$request_uri:$accept_set;
        proxy_cache_methods GET;
        proxy_cache_convert_head off;
        # The source says for each use whether the variant still is that of its page.
        proxy_cache_revalidate on;
        proxy_cache_use_stale off;
        proxy_no_cache $variant_refused;
        # $variant_refused looks at Vary, and the key has the codings.
        proxy_ignore_headers Vary;
        proxy_set_header If-Modified-Since "";
        proxy_set_header Accept-Encoding $accept_offer;
        proxy_set_header Connection "";
        proxy_set_header Host $http_host;
        # Without chunks nginx cannot tell a response that was cut short from a whole one.
        proxy_http_version 1.1;
        # A stored Age would stand still.
        proxy_hide_header Age;
        # X-Variant-Source stays, so that a page from the source's cache shows.
        add_header X-Variant $upstream_cache_status;
        max_ranges 0;
        autocompress off;
        proxy_pass http://source;
    """


def ceiling(limits):
    """Compressed pages straight from Cache Turbo, whatever happens to their source."""
    return f"""
        cache_turbo encoded;
        cache_turbo_key $http_host$request_uri:$accept_set;
        cache_turbo_valid {limits.valid};
        cache_turbo_stale_mult 1;
        cache_turbo_beta 10;
        cache_turbo_auto_vary on;
        cache_turbo_key_encoded_origin on;
        cache_turbo_no_store $variant_refused;
        add_header X-Variant $cache_turbo_serve_reason;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $http_host;
        proxy_set_header Accept-Encoding $accept_offer;
        proxy_hide_header Age;
        autocompress off;
        proxy_pass http://source;
    """


def config(arm, origin, work, limits=None):
    """The http and the server part of nginx.conf for one server of the comparison."""
    if arm not in ARMS:
        raise ValueError(f"unknown server {arm!r}")
    limits = limits or Limits()
    keeps = arm in (REUSE, CEILING)
    size = limits.source if keeps else limits.total
    compress = arm != PLAIN
    # Which log line is an encoding: only a response that this module compressed has bytes in.
    outer = f"""
        log_format encodings '$autocompress_coding $autocompress_level $autocompress_bytes_in $uri';
        cache_turbo_zone pages {size};
        upstream fill {{ server unix:{work}/fill.sock; keepalive 32; }}
        upstream source {{ server unix:{work}/source.sock; keepalive 32; }}
        upstream origin {{ server 127.0.0.1:{origin}; keepalive 32; }}
        server {{
            listen unix:{work}/fill.sock;
            location / {{
                proxy_http_version 1.1;
                proxy_set_header Connection "";
                proxy_set_header Host $http_host;
                proxy_set_header Accept-Encoding "";
                proxy_set_header If-None-Match "";
                proxy_set_header If-Modified-Since "";
                proxy_hide_header ETag;
                proxy_hide_header Last-Modified;
                add_header ETag '"$request_id"';
                proxy_pass http://origin;
            }}
        }}
    """
    pages = source(limits, compress=compress)
    pages += f"access_log {work}/encodings.log encodings;"
    if not keeps:
        return outer, f"location / {{ {pages} }}"
    if arm == REUSE:
        stored = variants()
        outer += f"""
            proxy_cache_path {work}/variants levels=1 keys_zone=variants:{limits.keys}
                max_size={limits.variants} inactive=1h use_temp_path=off;
        """
    else:
        stored = ceiling(limits)
        outer += f"cache_turbo_zone encoded {limits.encoded};"
    http = f"""
        listen unix:{work}/source.sock;
        location / {{
            error_page 418 = @variants;
            if ($variant) {{ return 418; }}
            {pages}
            add_header X-Accel-Expires $hop_expires;
        }}
        location @variants {{ {stored} }}
    """
    return outer + maps(), http


def encodings(work, start=0, end=None):
    """The URIs of the responses that ran an encoder, in order, from these bytes of the log."""
    with open(os.path.join(work, "encodings.log"), "rb") as log:
        log.seek(start)
        lines = log.read(None if end is None else end - start).decode().splitlines()
    fields = [line.split() for line in lines]
    return [uri for _, _, consumed, uri in fields if consumed.isdigit() and int(consumed) > 0]
