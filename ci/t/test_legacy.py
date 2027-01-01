"""The directives of the Brotli module and of the zstd module: a configuration that was written
for them starts without a change and does what it did, and a module that is still loaded keeps
its names."""

import itertools
import os
import random
import re
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path

from bench import html_page
from codings import unpack
from harness import MODULE_SO, NGINX_BIN, Nginx, Upstream, fetch, free_port, wait_for, web_root
from test_autocompress import Case
from test_coexist import BROTLI_SO, ZSTD_SO, load_order, unbrotli, unzstd

PAGE = b"".join(b"<p>line %d</p>\n" % n for n in range(400))
OURS = MODULE_SO
# Where a directive can be, or not.
BLOCKS = {
    "http": "{}",
    "server": "server {{ listen 127.0.0.1:8080; {} }}",
    "location": "server {{ listen 127.0.0.1:8080; location / {{ {} }} }}",
    "if in location": "server {{ listen 127.0.0.1:8080; location / {{ if ($arg_a) {{ {} }} }} }}",
    "if in server": "server {{ listen 127.0.0.1:8080; if ($arg_a) {{ {} }} }}",
    "upstream": "upstream u {{ server 127.0.0.1:1; {} }}",
}
ANY = ("http", "server", "location")
SWITCH = (*ANY, "if in location")
HTTP = ("http",)

NUMBER = "directive invalid number"
VALUE = "directive invalid value"
FLAG = 'invalid value "yes" in "{}" directive, it must be "on" or "off"'
BROTLI_WINDOW = (
    "directive must be 1k, 2k, 4k, 8k, 16k, 32k, 64k, 128k, 256k, 512k, 1m, 2m, 4m, 8m or 16m"
)
ZSTD_LEVEL = "zstd compression level must be between -131072 and 22 "
ZSTD_BLOCK = '"zstd_target_cblock_size" must be 0 (default) or between 1340 and 131072'
ZSTD_WINDOW = '"zstd_window_log" must be 0 (default) or between 10 and 31'
UNSAFE = '"zstd_dict_file" produces a non-standard'

# Every directive: where it can be, good values, and bad ones with the error. The old
# modules get the same values in OldModules.
DIRECTIVES = {
    "brotli": (SWITCH, ("on", "off"), {"yes": FLAG}),
    "brotli_buffers": (ANY, ("32 4k", "1 1"), {"0 4k": VALUE, "4 0": VALUE}),
    "brotli_types": (ANY, ("*", "text/css TEXT/Plain", "text/html"), {}),
    "brotli_comp_level": (
        ANY,
        ("0", "11"),
        {
            "12": "value must be between 0 and 11",
            "-1": NUMBER,
            "a": NUMBER,
        },
    ),
    "brotli_window": (
        ANY,
        ("1k", "16m", "512k", "1024"),
        {"512": BROTLI_WINDOW, "32m": BROTLI_WINDOW, "3k": BROTLI_WINDOW, "x": VALUE},
    ),
    "brotli_min_length": (ANY, ("0", "20", "1m"), {"-1": VALUE, "x": VALUE}),
    "zstd": (SWITCH, ("on", "off"), {"yes": FLAG}),
    "zstd_comp_level": (
        ANY,
        ("-131072", "-1", "0", "1", "22"),
        {"-131073": ZSTD_LEVEL, "23": ZSTD_LEVEL, "+3": NUMBER, "-": NUMBER, "a": NUMBER},
    ),
    "zstd_types": (ANY, ("*", "text/css TEXT/Plain", "text/html"), {}),
    "zstd_buffers": (
        ANY,
        ("2 128k", "256 1m"),
        {
            "0 4k": VALUE,
            "4 0": VALUE,
            "257 1m": '"zstd_buffers" allows 257 buffers of 1048576 bytes',
            "9000000000000000 1m": '"zstd_buffers" asks for 9000000000000000 buffers',
        },
    ),
    "zstd_buffers_unsafe": (ANY, ("on", "off"), {"yes": FLAG}),
    "zstd_min_length": (ANY, ("0", "1024", "1m"), {"-1": VALUE}),
    "zstd_max_length": (ANY, ("0", "10m"), {"-1": VALUE}),
    "zstd_target_cblock_size": (
        ANY,
        ("0", "1340", "128k"),
        {"1339": ZSTD_BLOCK, "131073": ZSTD_BLOCK, "-1": VALUE},
    ),
    "zstd_window_log": (
        ANY,
        ("0", "10", "31"),
        {"9": ZSTD_WINDOW, "32": ZSTD_WINDOW, "-1": NUMBER, "1k": NUMBER},
    ),
    "zstd_long": (ANY, ("on", "off"), {"yes": FLAG}),
    "zstd_max_cctx_memory": (ANY, ("0", "256m"), {"-1": VALUE}),
    "zstd_bypass": (ANY, ("1", "$arg_a $http_x"), {"$nothing": 'unknown "nothing" variable'}),
    "zstd_bypass_vary": (
        ANY,
        ("X-No-Compression", "X-Foo*Bar"),
        {
            "'*'": "directive invalid value: bare wildcard '*' disables shared caching",
            "'A, B'": "directive invalid value: comma or semicolon (not a token)",
            "'\"A\"'": "directive invalid value: quoted string (not a token)",
            "'A B'": "directive invalid value: not a valid field-name token (RFC 9110)",
            "''": "directive empty value",
        },
    ),
    "zstd_dict_file": (HTTP, (), {"a.dict": UNSAFE}),
    "zstd_dict_file_unsafe": (HTTP, ("on", "off"), {"yes": FLAG}),
    "zstd_dict_strict_path": (HTTP, ("on", "off"), {"yes": FLAG}),
    "zstd_dcz_dict_trust_hashes": (HTTP, ("on", "off"), {"yes": FLAG}),
    "zstd_dcz_assume_secure_transport": (ANY, ("on", "off"), {"yes": FLAG}),
    "zstd_dcz_dict_file": (ANY, ("a.dict",), {}),
}
# With these a second line in the same block adds to the first.
LISTS = {"brotli_types", "zstd_types", "zstd_bypass", "zstd_dcz_dict_file"}
TWO_ARGUMENTS = {"brotli_buffers", "zstd_buffers"}
VARIABLES = {
    "brotli": ("brotli_ratio",),
    "zstd": (
        "zstd_ratio",
        "zstd_bytes_in",
        "zstd_bytes_out",
        "zstd_dcz_dicts_hashed",
        "zstd_dcz_dict_hit",
    ),
}
DICTIONARY = b"a dictionary " * 100

# What the README of each module tells people to use. Without the directives for ready-made
# files, which are not for this part of the module. The two files are in the directory where
# nginx starts, and "http { ... }" is taken off.
EXAMPLES = {
    "brotli": """
        brotli on;
        brotli_comp_level 6;
        brotli_types application/atom+xml application/javascript application/json
            application/vnd.api+json application/rss+xml
            application/vnd.ms-fontobject application/x-font-opentype application/x-font-truetype
            application/x-font-ttf application/x-javascript application/xhtml+xml application/xml
            font/eot font/opentype font/otf font/truetype image/svg+xml image/vnd.microsoft.icon
            image/x-icon image/x-win-bitmap text/css text/javascript text/plain text/xml;
    """,
    "zstd, synopsis": """
        zstd on;
        gzip_vary on;
        server {
            listen 127.0.0.1:8080;
            server_name example.com;
            location /api/ { proxy_pass http://127.0.0.1:1; }
            location /static/ { root /var/www; }
        }
    """,
    "zstd_comp_level": """
        zstd on;
        zstd_comp_level 3;
        server {
            location /downloads/ { zstd off; }
            location /api/ { zstd_comp_level 1; }
            location /reports/ { zstd_comp_level 12; }
        }
    """,
    "zstd_types": """
        zstd_min_length 1024;
        zstd_max_length 10m;
        zstd_types
            text/plain text/css text/csv text/xml text/javascript application/json
            application/x-ndjson application/json-seq application/javascript application/xml
            application/xml+rss application/atom+xml application/ld+json
            application/manifest+json application/problem+json application/rss+xml
            application/vnd.api+json application/xhtml+xml application/wasm text/wgsl
            image/svg+xml;
    """,
    "zstd_buffers": """
        zstd on;
        zstd_buffers 2 128k;
        server { location /high-fanout/ { zstd_buffers 4 16k; } }
    """,
    "zstd_buffers_unsafe": "zstd_buffers 1000 10m; zstd_buffers_unsafe on;",
    "zstd_target_cblock_size": "zstd_target_cblock_size 65536;",
    "zstd_window_log": "zstd on; zstd_comp_level 9; zstd_window_log 21;",
    "zstd_long": """
        server {
            location /api/bulk-export {
                zstd on;
                zstd_comp_level 12;
                zstd_long on;
                zstd_window_log 24;
            }
        }
    """,
    "zstd_max_cctx_memory": "zstd on; zstd_comp_level 19; zstd_max_cctx_memory 256m;",
    "zstd_bypass": """
        map $request_uri $no_zstd { default 0; ~^/wp-admin/ 1; ~^/wp-json/ 1; }
        server {
            zstd on;
            zstd_bypass $no_zstd;
            zstd_bypass $http_x_no_compression;
            zstd_bypass_vary X-No-Compression;
        }
    """,
    "zstd_dict_file": """
        zstd_dict_file a.dict;
        zstd_dict_file_unsafe on;
        zstd on;
        zstd_types application/json;
        server { location /api/ { add_header X-Zstd-Dict "api.dict-v1" always; } }
    """,
    "zstd_dcz_dict_file": """
        zstd on;
        zstd_dict_strict_path off;
        server {
            zstd_dcz_assume_secure_transport on;
            location /app/ {
                zstd_dcz_dict_file a.dict;
                add_header Use-As-Dictionary 'match="/app/*.js"';
            }
        }
    """,
    "zstd_dcz_dict_trust_hashes": f"""
        zstd on;
        zstd_dcz_dict_trust_hashes on;
        server {{ location /app/ {{ zstd_dcz_dict_file a.dict {"a1b2c3d4" * 8}; }} }}
    """,
    "variables": """
        log_format main '$remote_addr - $request - ratio: $zstd_ratio';
        log_format zstd '$request in=$zstd_bytes_in out=$zstd_bytes_out '
                        'ratio=$zstd_ratio $brotli_ratio';
        log_format dcz '$request dict="$http_available_dictionary" '
                       'hit="$zstd_dcz_dict_hit"';
        add_header X-Dcz-Dicts-Hashed $zstd_dcz_dicts_hashed;
    """,
}


def messages(directives, modules=(OURS,), after="", nginx=NGINX_BIN):
    """What "nginx -t" says about an http block with these directives: a list of levels and
    texts. It is refused if one of them has the level "emerg"."""
    with tempfile.TemporaryDirectory(prefix="autocompress-legacy-") as work:
        (Path(work) / "a.dict").write_bytes(DICTIONARY)
        config = Path(work) / "nginx.conf"
        load = "".join(f"load_module {module}; " for module in modules)
        temp = "".join(
            f"{name}_temp_path {name}; "
            for name in ("client_body", "proxy", "fastcgi", "uwsgi", "scgi")
        )
        config.write_text(
            f"{load} pid nginx.pid; events {{}}\n"
            f"http {{ access_log off; {temp}\n{directives}\n}}\n{after}\n"
        )
        result = subprocess.run(
            [nginx, "-t", "-p", work, "-c", config, "-e", "stderr"],
            # What ci/run.sh knows as NGINX is a list of sockets for nginx.
            env={name: value for name, value in os.environ.items() if name != "NGINX"},
            capture_output=True,
            text=True,
            check=False,
        )
    if result.returncode not in (0, 1):
        raise AssertionError(f"exit status {result.returncode}: {result.stderr}")
    found = re.findall(
        r"\[(\w+)\] (?:\d+#\d+: )?(.*?)(?: in \S+:\d+)?$", result.stderr, re.MULTILINE
    )
    if (result.returncode != 0) != any(level == "emerg" for level, _ in found):
        raise AssertionError(result.stderr)
    return found


def error(directives, **options):
    """The reason why nginx does not start, or None if it does."""
    found = messages(directives, **options)
    return next((text for level, text in found if level == "emerg"), None)


class Directives(unittest.TestCase):
    """Every directive with good and bad values, and where it cannot be."""

    def test_good_values(self):
        """Fails if a directive or a place is missing, or a limit is too low."""
        for name, (places, good, _) in DIRECTIVES.items():
            for value in good:
                for place in places:
                    with self.subTest(name, value=value, place=place):
                        self.assertIsNone(error(BLOCKS[place].format(f"{name} {value};")))

    def test_bad_values(self):
        """Fails if a value is not checked, or the message does not say what is wrong."""
        for name, (places, _, bad) in DIRECTIVES.items():
            block = BLOCKS["http" if places is HTTP else "location"]
            for value, expected in bad.items():
                with self.subTest(name, value=value):
                    text = error(block.format(f"{name} {value};"))
                    self.assertIn(expected.format(name), text or "accepted")

    def test_number_of_arguments(self):
        for name in DIRECTIVES:
            expected = f'invalid number of arguments in "{name}" directive'
            wrong = [f"{name};"]
            if name in TWO_ARGUMENTS or name == "zstd_dcz_dict_file":
                wrong.append(f"{name} 1 2 3;")
            elif name not in LISTS:
                wrong.append(f"{name} 1 2;")
            for line in wrong:
                with self.subTest(line):
                    self.assertEqual(error(line), expected)

    def test_twice(self):
        for name, (_, good, _) in DIRECTIVES.items():
            value = (*good, "a.dict")[0]
            with self.subTest(name):
                line = f"{name} {value}; "
                text = error(line * 2)
                if name == "zstd_dcz_dict_file":
                    # Another file is fine, but this is the same one.
                    self.assertIn("has the same hash as", text)
                    continue
                expected = None if name in LISTS else f'"{name}" directive is duplicate'
                self.assertEqual(text, expected)

    def test_wrong_place(self):
        for name, (places, good, _) in DIRECTIVES.items():
            line = f"{name} {(*good, 'a.dict')[0]};"
            expected = f'"{name}" directive is not allowed here'
            for place in BLOCKS.keys() - set(places):
                with self.subTest(name, place=place):
                    self.assertEqual(error(BLOCKS[place].format(line)), expected)
            with self.subTest(name, place="beside http"):
                self.assertEqual(error("", after=line), expected)

    def test_unknown_names(self):
        """A control: the tests above would also pass if nginx took any name."""
        for name in ("brotli_level", "zstd_level", "zstd_probe", "brotl"):
            with self.subTest(name):
                self.assertEqual(error(f"{name} on;"), f'unknown directive "{name}"')
        self.assertEqual(error("log_format a $zstd_ratios;"), 'unknown "zstd_ratios" variable')

    def test_unsafe_directives_together(self):
        self.assertIsNone(error("zstd_dict_file a.dict; zstd_dict_file_unsafe on;"))
        self.assertIn(UNSAFE, error("zstd_dict_file a.dict; zstd_dict_file_unsafe off;"))
        self.assertIsNone(error("zstd_buffers 257 1m; zstd_buffers_unsafe on;" + LOCATION))
        # A small size is raised to 1024 bytes. The error has the one that is in the line.
        self.assertRegex(
            error("zstd_buffers 20000000000000000 512;") or "",
            '^"zstd_buffers" asks for 20000000000000000 buffers of 512 bytes, ',
        )
        # Both count where they are inherited.
        self.assertIn('"zstd_buffers" allows 257 ', error("zstd_buffers 257 1m;" + LOCATION))

    def test_warnings(self):
        for directives, expected in (
            ("zstd_buffers 9 1m;", '"zstd_buffers" allows 9 buffers of 1048576 bytes'),
            ("zstd_bypass_vary X-A;", '"zstd_bypass_vary X-A" does nothing without'),
            ("zstd_bypass $http_x;", '"zstd_bypass" depends on a header of the client'),
            ("zstd_buffers 8 1m;", None),
            ("zstd_buffers 8192 512;", None),
            ("zstd_buffers 8193 512;", '"zstd_buffers" allows 8193 buffers of 1024 bytes'),
            ("zstd_bypass $http_x; zstd_bypass_vary X;", None),
            ("zstd_bypass $arg_a;", None),
            # This one needs the header too, where it counts.
            ("autocompress on; autocompress_bypass $http_x; zstd_bypass_vary X;", None),
            ("autocompress_bypass $http_x; zstd_bypass_vary X;", '"zstd_bypass_vary X" does'),
        ):
            with self.subTest(directives):
                every = messages(directives + LOCATION)
                self.assertNotIn("emerg", [level for level, _ in every], every)
                found = [text for level, text in every if level == "warn"]
                if expected is None:
                    self.assertEqual(found, [])
                else:
                    self.assertTrue(found and found[0].startswith(expected), found)

    def test_bypass_warning_omits_expression(self):
        for directives in (
            'zstd_bypass "placeholder-$http_x";',
            'autocompress on; autocompress_bypass "placeholder-$http_x"; zstd_bypass_vary Other;',
        ):
            with self.subTest(directives):
                every = messages(directives + LOCATION)
                warnings = [text for level, text in every if level == "warn"]
                self.assertTrue(warnings)
                for warning in warnings:
                    self.assertIn('"zstd_bypass_vary"', warning)
                    self.assertIn('Responses subject to this bypass use "Vary: *".', warning)
                    self.assertNotIn("placeholder", warning)
                    self.assertNotIn("$http_x", warning)

    def test_examples(self):
        """What people have copied from the two READMEs starts."""
        # messages() provides one shared a.dict for the dictionary directives.
        for name, example in EXAMPLES.items():
            with self.subTest(name):
                self.assertIsNone(error(example))
        # A control: the same with one wrong letter.
        self.assertIsNotNone(error(EXAMPLES["brotli"].replace("brotli_types", "brotli_type")))


LOCATION = "server { listen 127.0.0.1:8080; location / { } }"

BUFFER_ERRORS = (
    r'"zstd_buffers" asks for (\d+) buffers of (\d+) bytes, which is more than any memory',
    (
        r'"zstd_buffers" allows (\d+) buffers of (\d+) bytes, (\d+) bytes for every response; '
        r'lower it, or set "zstd_buffers_unsafe on" if you mean it'
    ),
)
OLD_BUFFER_ERRORS = (
    r'"zstd_buffers" \(explicit directive\) requests (\d+) buffers of (\d+) bytes each; '
    r"that product overflows the platform\'s size_t.*",
    r'"zstd_buffers" \(merged value\) requests (\d+) x (\d+) bytes = ~(\d+) bytes of '
    r"output-chain memory PER RESPONSE, above the 256 MB hard cap.*"
    r'Lower "zstd_buffers", or set "zstd_buffers_unsafe on;" .*',
)


class Contract(unittest.TestCase):
    """The same lines for the modules that this one replaces. Fails if they take something
    else than DIRECTIVES says."""

    def test_same_answer(self):
        old = (BROTLI_SO, ZSTD_SO)
        for name, (places, good, bad) in DIRECTIVES.items():
            lines = [(place, f"{name} {value};") for value in good for place in places]
            outside = BLOCKS.keys() - set(places)
            place = "http" if places is HTTP else "location"
            lines += [(place, f"{name} {value};") for value in bad]
            lines += [(place, f"{name} {(*good, 'a.dict')[0]};") for place in outside]
            for place, line in lines:
                with self.subTest(line, place=place):
                    block = BLOCKS[place].format(line)
                    ours, theirs = error(block), error(block, modules=old)
                    if line == "zstd_buffers 9000000000000000 1m;":
                        self.check_buffer_error(ours, theirs, 0, ("9000000000000000", "1048576"))
                    elif line == "zstd_buffers 257 1m;":
                        self.check_buffer_error(ours, theirs, 1, ("257", "1048576", "269484032"))
                    else:
                        self.assertEqual(ours, theirs)

    def check_buffer_error(self, ours, theirs, kind, expected):
        for text, pattern in ((ours, BUFFER_ERRORS[kind]), (theirs, OLD_BUFFER_ERRORS[kind])):
            match = re.fullmatch(pattern, text or "")
            self.assertIsNotNone(match, text)
            self.assertEqual(match.groups(), expected)

    def test_buffer_controls(self):
        block = BLOCKS["location"].format("zstd_buffers 257 1m;")
        ours, theirs = error(block), error(block, modules=(ZSTD_SO,))
        expected = ("257", "1048576", "269484032")
        self.check_buffer_error(ours, theirs, 1, expected)
        with self.assertRaises(AssertionError):
            self.check_buffer_error(ours.replace("269484032", "269484033"), theirs, 1, expected)
        with self.assertRaises(AssertionError):
            self.check_buffer_error(
                ours, theirs.replace("zstd_buffers_unsafe", "zstd_bypass"), 1, expected
            )

    def test_examples(self):
        for name, example in EXAMPLES.items():
            with self.subTest(name):
                # The zstd module that the tests build is from before this variable.
                example = example.replace("$zstd_dcz_dict_hit", "$zstd_ratio")
                self.assertIsNone(error(example, modules=(BROTLI_SO, ZSTD_SO)))

    def test_memory_budget(self):
        """The one value that only the old module refuses: it works out what a compressor
        takes. This module has other compressors, and a budget of its own."""

        def config(cap):
            return f"zstd on; zstd_comp_level 3; zstd_max_cctx_memory {cap};" + LOCATION

        diagnostic = (
            r"the configured zstd parameters need ~(\d+) bytes of per-request compressor memory, "
            r'which exceeds "zstd_max_cctx_memory" (\d+); .*'
        )
        below = error(config(1024), modules=(ZSTD_SO,))
        matched = re.fullmatch(diagnostic, below or "")
        self.assertIsNotNone(matched, below)
        estimate, cap = map(int, matched.groups())
        self.assertEqual(cap, 1024)
        self.assertGreater(estimate, cap)
        below = error(config(estimate - 1), modules=(ZSTD_SO,))
        matched = re.fullmatch(diagnostic, below or "")
        self.assertIsNotNone(matched, below)
        self.assertEqual(tuple(map(int, matched.groups())), (estimate, estimate - 1))
        for enough in (estimate, estimate + 1):
            self.assertIsNone(error(config(enough), modules=(ZSTD_SO,)))
        self.assertIsNone(error(config(1024)))


class Server(unittest.TestCase):
    """An nginx that reads its configuration again."""

    def start(self, http, modules=(OURS,), outer=""):
        self.root = web_root({"page.html": PAGE, "off.html": PAGE}, self.addCleanup)
        with load_order(*modules):
            self.nginx = Nginx(http, self.root, self.addCleanup, outer=outer)
        self.config = self.nginx.work / "nginx.conf"
        self.modules = modules

    def reload(self, modules=None, change=None, good=True):
        """Has nginx read a changed configuration. Returns what it wrote to its log."""
        text = self.config.read_text()
        if modules:
            load = "".join(f"load_module {module};\n" for module in modules)
            text = load + re.sub(r"^(load_module [^;]*;\s*)+", "", text)
        if change:
            self.assertIn(change[0], text)
            text = text.replace(*change)
        self.config.write_text(text)
        start, old = len(self.nginx.log_text()), set(self.nginx.workers())
        self.nginx.process.send_signal(signal.SIGHUP)

        def new():
            return self.nginx.log_text()[start:]

        if good:
            wait_for(
                lambda: (now := set(self.nginx.workers())) and not now & old, "the new worker", 60
            )
        else:
            wait_for(lambda: "[emerg]" in new(), "the error", 60)
        return new()

    def blocks(self, log):
        """What the debug log says about the blocks of a configuration, in its order: the
        name, and for each family of directives the values with their origin."""
        found = []
        for name, family, line in re.findall(
            r'autocompress: block "(.*?)": (\w+): (.*) in \S+:\d+$', log, re.MULTILINE
        ):
            if family == "gzip":
                found.append((name, {}))
            values = re.findall(r"(\w+) ([^,]*) (default|above|here)(?:,|$)", line)
            found[-1][1].update({f"{family} {key}": (v, o) for key, v, o in values})
            found[-1][1][f"{family} elsewhere"] = "elsewhere true" in line
        return found


class Blocks(Server):
    """What holds in each block, and where it comes from. nginx writes its debug log about a
    configuration only when it reads one again."""

    def test_an_off_is_seen(self):
        """Fails if gzip's settings are read after its merge: then an `off` in a block and no
        directive at all look the same."""
        extra = web_root({"off.conf": b"gzip off;"}, self.addCleanup) / "off.conf"
        self.start(
            f"""
            location /none/ {{ }}
            location /off/ {{ gzip off; location /off/below/ {{ }} }}
            location /on/ {{ gzip on; location /on/off/ {{ gzip off; }} }}
            location /if/ {{ if ($arg_a) {{ gzip off; }} }}
            location /include/ {{ include {extra}; }}
            """
        )
        expected = [
            ("", ("false", "default")),
            ("/if/", ("false", "default")),
            ("/if/", ("false", "here")),
            ("/include/", ("false", "here")),
            ("/none/", ("false", "default")),
            ("/off/", ("false", "here")),
            ("/off/below/", ("false", "above")),
            ("/on/", ("true", "here")),
            ("/on/off/", ("false", "here")),
        ]

        def seen(log):
            return sorted((name, block["gzip on"]) for name, block in self.blocks(log))

        self.assertEqual(seen(self.reload()), expected)
        # A configuration that nginx refuses leaves nothing behind.
        bad = self.reload(
            change=("location /none/ { }", "location /none/ { gzip of; }"), good=False
        )
        self.assertIn('invalid value "of" in "gzip" directive', bad)
        self.assertEqual(fetch(self.nginx.port, "/page.html").body, PAGE)
        good = self.reload(change=("gzip of;", ""))
        self.assertEqual(seen(good), expected)
        # And from the http block.
        above = seen(self.reload(change=("access_log off;", "access_log off; gzip off;")))
        self.assertIn(("/none/", ("false", "above")), above)

    def test_types(self):
        self.start(
            """
            location /a/ { gzip_types text/css; brotli_types *; zstd_types TEXT/CSS text/css; }
            location /b/ { gzip_types *; location /b/c/ { } }
            """,
            outer="brotli_types text/plain;",
        )
        blocks = dict(self.blocks(self.reload()))
        self.assertEqual(blocks[""]["gzip types"], ("", "default"))
        self.assertEqual(blocks[""]["zstd types"], ("", "default"))
        self.assertEqual(blocks[""]["brotli types"], ("text/html text/plain", "above"))
        self.assertEqual(blocks["/a/"]["gzip types"], ("text/html text/css", "here"))
        self.assertEqual(blocks["/a/"]["brotli types"], ("*", "here"))
        self.assertEqual(blocks["/a/"]["zstd types"], ("text/html text/css", "here"))
        self.assertEqual(blocks["/b/"]["gzip types"], ("*", "here"))
        self.assertEqual(blocks["/b/c/"]["gzip types"], ("*", "above"))

    def test_defaults(self):
        """Those of the source of both modules."""
        self.start("location / { }")
        blocks = self.blocks(self.reload())
        self.assertLessEqual({"", "/"}, {name for name, _ in blocks})
        for _, block in blocks:
            self.assertEqual(
                {key: value[0] for key, value in block.items() if "elsewhere" not in key},
                {
                    "gzip on": "false",
                    "gzip min_length": "20",
                    "gzip types": "",
                    "brotli on": "false",
                    "brotli level": "6",
                    "brotli window": "19",
                    "brotli min_length": "20",
                    "brotli types": "",
                    "zstd on": "false",
                    "zstd level": "3",
                    "zstd window": "0",
                    "zstd long": "false",
                    "zstd block": "0",
                    "zstd buffers": str(2 * 131591),
                    "zstd unsafe": "false",
                    "zstd memory": "0",
                    "zstd min_length": "1024",
                    "zstd max_length": str(2**64 - 1),
                    "zstd bypass": "0",
                    "zstd vary": "",
                    "zstd secure": "false",
                    "zstd types": "",
                    "zstd dictionaries": "",
                },
            )
            self.assertEqual({value[1] for key, value in block.items() if value}, {"default"})

    def test_inheritance(self):
        """Each value once from above and once from the block itself."""
        # The word for it in the debug log, the value above and here, and what the log shows.
        values = {
            "brotli": ("on", "on", "off", ("true", "false")),
            "brotli_comp_level": ("level", "0", "11", ("0", "11")),
            "brotli_window": ("window", "1k", "16m", ("10", "24")),
            "brotli_min_length": ("min_length", "0", "1k", ("0", "1024")),
            "zstd": ("on", "on", "off", ("true", "false")),
            # 0 stands for libzstd's own default.
            "zstd_comp_level": ("level", "-1", "0", ("-1", "3")),
            "zstd_window_log": ("window", "10", "0", ("10", "0")),
            "zstd_long": ("long", "on", "off", ("true", "false")),
            "zstd_target_cblock_size": ("block", "1340", "0", ("1340", "0")),
            "zstd_buffers": ("buffers", "4 1k", "8 1k", ("4096", "8192")),
            "zstd_buffers_unsafe": ("unsafe", "on", "off", ("true", "false")),
            "zstd_max_cctx_memory": ("memory", "256m", "0", (str(256 << 20), "0")),
            "zstd_min_length": ("min_length", "0", "1m", ("0", str(1 << 20))),
            "zstd_max_length": ("max_length", "1m", "0", (str(1 << 20), "0")),
            "zstd_bypass": ("bypass", "$arg_a", "$arg_a $arg_b", ("1", "2")),
            "zstd_bypass_vary": ("vary", "X-A", "X-B", ("X-A", "X-B")),
            "zstd_dcz_assume_secure_transport": ("secure", "on", "off", ("true", "false")),
        }
        above = "".join(f"{name} {first};" for name, (_, first, _, _) in values.items())
        here = "".join(f"{name} {second};" for name, (_, _, second, _) in values.items())
        self.start(f"location /above/ {{ }} location /here/ {{ {here} }}", outer=above)
        blocks = dict(self.blocks(self.reload()))
        for name, (key, _, _, (first, second)) in values.items():
            family = name.partition("_")[0]
            with self.subTest(name):
                self.assertEqual(blocks["/above/"][f"{family} {key}"], (first, "above"))
                self.assertEqual(blocks["/here/"][f"{family} {key}"], (second, "here"))

    def test_dictionaries_keep_their_order(self):
        directory = web_root({f"{n}.dict": DICTIONARY + n.encode() for n in "abc"}, self.addCleanup)
        lines = "".join(f"zstd_dcz_dict_file {directory}/{n}.dict;" for n in "cab")
        self.start(
            f"location /own/ {{ zstd_dcz_dict_file {directory}/b.dict; }} location /none/ {{ }}",
            outer=lines,
        )
        blocks = dict(self.blocks(self.reload()))
        above = "".join(f"{directory}/{n}.dict#" for n in "cab")
        self.assertEqual(blocks["/none/"]["zstd dictionaries"], (above, "above"))
        self.assertEqual(blocks["/own/"]["zstd dictionaries"], (f"{directory}/b.dict#", "here"))


class Variables(Server):
    NAMES = [name for family in VARIABLES.values() for name in family]

    def log(self, accepted):
        """The variables in the log line of a request, by their names."""
        log = web_root({}, self.addCleanup) / "access.log"
        # "add_header" leaves a header out if the variable has nothing, as it has here:
        # the sizes come with the end of the response.
        headers = "".join(f"add_header X-{name.replace('_', '-')} ${name};" for name in self.NAMES)
        self.start(
            f"gzip on; brotli on; zstd on; access_log {log} old; {headers} add_header X-Control $uri;",
            outer=f"log_format old '{' '.join(f'${name}' for name in self.NAMES)}';",
        )
        response = fetch(self.nginx.port, "/page.html", {"Accept-Encoding": accepted})
        coding = response.headers.get("content-encoding")
        self.assertEqual(coding, accepted)
        self.assertEqual(unpack(response.body, coding), PAGE)
        extra = [name for name in response.headers if name.startswith("x-")]
        # nginx sends no header without a value: only the number of dictionaries has one.
        self.assertEqual(extra, ["x-zstd-dcz-dicts-hashed", "x-control"])
        self.assertEqual(response.headers["x-zstd-dcz-dicts-hashed"], "0")
        wait_for(lambda: log.exists() and log.read_text(), "the log line")
        self.size = len(response.body)
        return dict(zip(self.NAMES, log.read_text().split(), strict=True))

    def test_of_the_other_codings(self):
        """Each shows its own coding only, as when each had a module."""
        nothing = dict.fromkeys(self.NAMES, "-") | {"zstd_dcz_dicts_hashed": "0"}
        self.assertEqual(self.log("gzip"), nothing)
        ratio = self.log("br")
        self.assertEqual(ratio, nothing | {"brotli_ratio": f"{len(PAGE) / self.size:.2f}"})

    def test_zstd(self):
        shown = self.log("zstd")
        # Three digits, not rounded.
        thousandths = len(PAGE) * 1000 // self.size
        self.assertEqual(
            shown,
            dict.fromkeys(self.NAMES, "-")
            | {
                "zstd_ratio": f"{thousandths // 1000}.{thousandths % 1000:03}",
                "zstd_bytes_in": str(len(PAGE)),
                "zstd_bytes_out": str(self.size),
                "zstd_dcz_dicts_hashed": "0",
            },
        )

    def test_vary_checks_the_shared_listener_header_policy(self):
        default = "server_name default.invalid;"
        permissive = f"{default} underscores_in_headers on;"
        self.start(default, outer="zstd on; gzip_vary on;")
        self.reload(
            change=(
                default,
                f"""
                {permissive}
                }}
                server {{
                    listen 127.0.0.1:{free_port()};
                    underscores_in_headers on;
                }}
                server {{
                    listen 127.0.0.1:{self.nginx.port};
                    server_name test;
                    underscores_in_headers off;
                    zstd_bypass $http_x_one;
                    zstd_bypass_vary X-One;
                """,
            )
        )

        def varies():
            response = fetch(self.nginx.port, "/page.html", {"Accept-Encoding": "zstd"})
            self.assertEqual(response.status, 200)
            head = response.raw.partition(b"\r\n\r\n")[0].decode()
            return re.findall(r"(?mi)^vary: (.*?)\r?$", head)

        self.assertCountEqual(varies(), ["Accept-Encoding", "*"])
        self.reload(change=(permissive, default))
        self.assertCountEqual(varies(), ["Accept-Encoding", "X-One"])


ALL = "gzip, deflate, br, zstd"


class DropIn(Case):
    """A configuration for the old modules, without "autocompress on": every coding has the
    rules and the level of its own directives."""

    @classmethod
    def files(cls):
        return super().files() | {
            "page.css": PAGE,
            "page.json": PAGE,
            "long.html": PAGE * 40,
            "noise.html": cls.NOISE,
        }

    def coding(self, path, accepted, **options):
        """The coding and the level of a response."""
        facts = self.facts(path, {"Accept-Encoding": accepted}, **options)
        self.assertEqual(facts["step"], "-")
        body = (
            PAGE * 40
            if "long" in path
            else (self.root / re.sub(r".*/|\?.*", "", path)).read_bytes()
        )
        coding = self.response.headers.get("content-encoding")
        self.assertTrue(unpack(self.response.body, coding) == body)
        if coding is None:
            return facts["reason"]
        self.assertEqual(facts["coding"], coding)
        return coding, int(facts["level"])

    def check(self, table):
        for path, accepted, expected in table:
            with self.subTest(path=path, accepted=accepted):
                self.assertEqual(self.coding(path, accepted), expected)

    LEVELS = "gzip_comp_level 4; brotli_comp_level 3; zstd_comp_level 7;"

    def test_the_level_of_each(self):
        """And the order for a client that likes all the same: that of the old filters."""
        self.start(
            """
            location /all/ { ROOT }
            location /no_zstd/ { ROOT zstd off; }
            location /brotli/ { ROOT zstd off; gzip off; }
            location /zstd/ { ROOT brotli off; gzip off; }
            location /gzip/ { ROOT brotli off; zstd off; }
            location /off/ { ROOT gzip off; brotli off; zstd off; }
            location /other/ { ROOT zstd_comp_level -5; brotli_comp_level 0; }
            location /default/ { ROOT zstd_comp_level 0; }
            """,
            f"gzip on; brotli on; zstd on; {self.LEVELS}",
        )
        self.check(
            (
                ("/all/page.html", ALL, ("zstd", 7)),
                ("/all/page.html", "gzip, br", ("br", 3)),
                ("/all/page.html", "gzip", ("gzip", 4)),
                ("/all/page.html", "deflate", "client"),
                ("/all/page.html", "br;q=0.9, gzip, zstd;q=0.2", ("gzip", 4)),
                ("/all/page.html", "br, gzip, zstd;q=0.9", ("br", 3)),
                ("/all/page.html", "br;q=0, gzip;q=0.1, zstd;q=0", ("gzip", 4)),
                ("/no_zstd/page.html", ALL, ("br", 3)),
                ("/brotli/page.html", ALL, ("br", 3)),
                ("/brotli/page.html", "gzip, zstd", "client"),
                ("/zstd/page.html", ALL, ("zstd", 7)),
                ("/zstd/page.html", "gzip, br", "client"),
                ("/gzip/page.html", ALL, ("gzip", 4)),
                ("/off/page.html", ALL, "off"),
                ("/other/page.html", "zstd", ("zstd", -5)),
                ("/other/page.html", "br", ("br", 0)),
                ("/default/page.html", "zstd", ("zstd", 3)),
            )
        )

    def test_the_defaults_of_each(self):
        """zstd has more types and a longer shortest length, and gzip's rules for proxies and
        for old versions of HTTP are for gzip only."""
        self.start("gzip on; brotli on; zstd on;")
        self.check(
            (
                ("/page.html", "zstd", ("zstd", 3)),
                ("/page.html", "br", ("br", 6)),
                ("/page.txt", ALL, ("zstd", 3)),
                ("/page.txt", "gzip, br", "client"),
                ("/page.bin", ALL, "type"),
                ("/256.html", ALL, ("br", 6)),
                ("/256.html", "zstd", "client"),
                ("/19.html", ALL, "length"),
            )
        )
        for accepted, coding in (("gzip", None), ("br", "br"), (ALL, "zstd")):
            with self.subTest(accepted):
                headers = {"Accept-Encoding": accepted}
                self.assertEqual(self.get("/page.html", headers, version="1.0"), coding)
                self.assertEqual(self.get("/page.html", headers | {"Via": "1.1 proxy"}), coding)

    def test_the_rules_of_each(self):
        """Fails if a coding follows the types, the lengths or the bypass of another one."""
        self.start(
            """
            types { text/html html; text/css css; application/json json; }
            brotli_types text/css; brotli_min_length 1024;
            zstd_types application/json; zstd_min_length 100; zstd_max_length 100000;
            zstd_bypass $arg_plain; zstd_bypass_vary X-Plain;
            """,
            "gzip on; brotli on; zstd on;",
        )
        self.check(
            (
                ("/page.css", ALL, ("br", 6)),
                ("/page.json", ALL, ("zstd", 3)),
                ("/page.json", "br, gzip", "client"),
                ("/256.html", ALL, ("zstd", 3)),
                ("/99.html", ALL, ("gzip", 1)),
                ("/long.html", ALL, ("br", 6)),
                ("/page.html?plain=1", ALL, ("br", 6)),
                ("/page.html?plain=0", ALL, ("zstd", 3)),
                ("/page.json?plain=1", ALL, "bypass"),
            )
        )

    def varies(self, path, accepted=ALL):
        response = fetch(self.nginx.port, path, {"Accept-Encoding": accepted})
        head = response.raw.partition(b"\r\n\r\n")[0].decode()
        return sorted(re.findall(r"(?mi)^vary: (.*?)\r?$", head))

    def test_vary(self):
        """Caches must know both headers, also for the plain body and for another coding, but
        not where nobody gets zstd."""
        self.start(
            "location /on/ { ROOT } location /auto/ { ROOT autocompress on; }"
            "location /brotli/ { ROOT zstd off; }",
            "brotli on; zstd on; zstd_bypass $http_x_plain; zstd_bypass_vary X-Plain;",
        )
        both = ["Accept-Encoding", "X-Plain"]
        for location in ("on", "auto"):
            for accepted in (ALL, "br", "identity"):
                self.assertEqual(self.varies(f"/{location}/page.html", accepted), both)
        self.assertEqual(self.varies("/on/256.html"), ["Accept-Encoding"])
        self.assertEqual(self.varies("/brotli/page.html"), ["Accept-Encoding"])
        self.assertEqual(self.varies("/on/page.bin"), [])

    def test_vary_without_a_bypass(self):
        """Fails if the header is there where no answer depends on it, or is not there for
        autocompress_bypass, which can look at the same one."""
        own = "autocompress_bypass $http_x_plain;"
        self.start(
            f"location /none/ {{ ROOT }} location /old/ {{ ROOT {own} }}"
            f"location /auto/ {{ ROOT autocompress on; }}"
            f"location /own/ {{ ROOT autocompress on; {own} }}",
            "brotli on; zstd on; zstd_bypass_vary X-Plain;",
        )
        for location, more, plain in (
            ("none", [], "zstd"),
            ("old", [], "zstd"),
            ("auto", [], "zstd"),
            ("own", ["X-Plain"], None),
        ):
            with self.subTest(location):
                path = f"/{location}/page.html"
                self.assertEqual(self.varies(path), ["Accept-Encoding", *more])
                headers = {"Accept-Encoding": "zstd", "X-Plain": "1"}
                self.assertEqual(self.get(path, headers), plain)

    def test_vary_for_uncovered_direct_dependencies(self):
        self.start(
            """
            location /named/ { ROOT zstd_bypass $http_one; zstd_bypass_vary One; }
            location /legacy/ { ROOT zstd_bypass $http_one $http_two; zstd_bypass_vary One; }
            location /adaptive/ {
                ROOT autocompress on;
                autocompress_breach_guard off;
                zstd_bypass ${http_one} $cookie_fixture;
                zstd_bypass_vary One;
            }
            location /unlisted/ { ROOT zstd_bypass $cookie_fixture; }
            location /type/ {
                ROOT zstd_bypass $content_type; zstd_bypass_vary Content-Type;
            }
            location /type-unlisted/ { ROOT zstd_bypass $content_type; }
            location /custom/ {
                ROOT zstd_bypass $http_custom_fixture; zstd_bypass_vary One;
            }
            location /weak-registration/ { ROOT set $http_fixture 0; }
            location /weak-unlisted/ {
                ROOT zstd_bypass $http_fixture; zstd_bypass_vary One;
            }
            location /weak-named/ {
                ROOT zstd_bypass $http_fixture; zstd_bypass_vary Fixture;
            }
            location /dedicated/ {
                ROOT zstd_bypass $http_user_agent; zstd_bypass_vary User-Agent;
            }
            location /combined/ {
                ROOT autocompress on;
                zstd_bypass $http_one;
                autocompress_bypass $http_two;
                zstd_bypass_vary One;
            }
            """,
            "zstd on; underscores_in_headers on; map $arg_fixture $http_custom_fixture { default 0; }",
        )
        for location, vary in (
            ("named", "One"),
            ("legacy", "*"),
            ("adaptive", "*"),
            ("unlisted", "*"),
            ("type", "Content-Type"),
            ("type-unlisted", "*"),
            ("custom", "One"),
            ("weak-unlisted", "*"),
            ("weak-named", "Fixture"),
            ("dedicated", "User-Agent"),
            ("combined", "*"),
        ):
            for value in ("0", "1"):
                with self.subTest(location=location, value=value):
                    response = fetch(
                        self.nginx.port,
                        f"/{location}/page.html",
                        {"Accept-Encoding": "zstd", "One": value},
                    )
                    self.assertEqual(response.status, 200)
                    head = response.raw.partition(b"\r\n\r\n")[0].decode()
                    self.assertCountEqual(
                        re.findall(r"(?mi)^vary: (.*?)\r?$", head), ["Accept-Encoding", vary]
                    )
        for location, chosen in (
            ("legacy", {"Two": "1"}),
            ("adaptive", {"Cookie": "fixture=1"}),
            ("combined", {"Two": "1"}),
            ("type", {"Content-Type": "text/plain"}),
        ):
            for other, expected in (({}, "zstd"), (chosen, None)):
                with self.subTest(location=location, headers=other):
                    response = fetch(
                        self.nginx.port,
                        f"/{location}/page.html",
                        {"Accept-Encoding": "zstd", "One": "0", **other},
                    )
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.headers.get("content-encoding"), expected)

    def test_status(self):
        """Only zstd compressed 201 and 410."""
        statuses = (200, 201, 206, 403, 404, 410, 500)
        body = PAGE[:1500].decode().replace("\n", " ").replace('"', "")
        self.start(
            "default_type text/html;"
            + "".join(
                f"location = /{status} {{ return {status} '{body}'; }}" for status in statuses
            ),
            "gzip on; brotli on; zstd on;",
        )
        for accepted, compressed in (("zstd", {200, 201, 403, 404, 410}), ("br", {200, 403, 404})):
            for status in statuses:
                with self.subTest(accepted=accepted, status=status):
                    response = fetch(self.nginx.port, f"/{status}", {"Accept-Encoding": accepted})
                    self.assertEqual(response.status, status)
                    coding = response.headers.get("content-encoding")
                    self.assertEqual(coding, accepted if status in compressed else None)
                    self.assertEqual(unpack(response.body, coding).decode(), body)

    def test_the_guard_is_for_all(self):
        self.start("autocompress_breach_guard on;", "gzip on; brotli on; zstd on;")
        cookie = {"Cookie": "a=1"}
        for accepted in ("zstd", "br", "gzip"):
            self.assertIsNone(self.get("/page.html", cookie | {"Accept-Encoding": accepted}))

    NOISE = random.Random(5).randbytes(12 << 20)

    def test_large_levels_stay_in_the_budget(self):
        """At level 19 zstd takes 90 MiB for a body of unknown length, and Brotli at 11 with
        16 MiB of window more. Fails if such a response is refused, or if a short one does not
        get the level that is set. At 16 MiB of budget a short page does not fit Brotli at 11
        and gets 9."""
        long = PAGE * 90
        self.assertGreater(len(long), 1 << 19)
        upstream = Upstream({"long": lambda request: request.chunks([long])}, self.addCleanup)
        self.start(
            f"location /up/ {{ proxy_pass http://127.0.0.1:{upstream.port}/; }}"
            "location /ssi/ { ROOT ssi on; }"
            "location /limit/ { ROOT zstd_max_cctx_memory 2m; }"
            "location /none/ { ROOT zstd_max_cctx_memory 1k; }",
            "brotli on; brotli_comp_level 11; brotli_window 16m;"
            "zstd on; zstd_comp_level 19; autocompress_memory 64m;",
        )
        for accepted, highest in (("zstd", 19), ("br", 11)):
            with self.subTest(accepted):
                facts = self.facts("/up/long", {"Accept-Encoding": accepted})
                self.assertTrue(unpack(self.response.body, accepted) == long)
                self.assertEqual(facts["coding"], accepted)
                self.assertTrue(4 < int(facts["level"]) < highest, facts)
                for location in ("", "/ssi"):
                    path = f"{location}/page.html"
                    self.assertEqual(self.coding(path, accepted), (accepted, highest))
        limited = self.coding("/limit/long.html", "zstd")
        self.assertTrue(limited[0] == "zstd" and 0 < limited[1] < 19, limited)
        self.assertEqual(self.coding("/none/page.html", "zstd"), "memory")
        self.assertEqual(self.coding("/none/page.html", "zstd, br"), ("br", 11))
        self.start(
            "location / { ROOT }",
            "brotli on; brotli_comp_level 11; brotli_window 16m; autocompress_memory 16m;",
        )
        self.assertEqual(self.coding("/page.html", "br"), ("br", 9))

    def test_levels_10_and_11_for_short_bodies_only(self):
        """Brotli at 10 and 11 takes far more memory for a long body than for a short one.
        Fails if a body that fits in 64 MiB does not get the level that is set, or if a longer
        one gets it."""
        for level, fits, longer in ((10, 32_000, 40_000), (11, 16_000, 20_000)):
            self.start(
                "location / { ROOT }",
                f"brotli on; brotli_comp_level {level}; autocompress_memory 64m;",
            )
            for size in (fits, longer):
                with self.subTest(level=level, size=size):
                    (self.root / f"{size}b.html").write_bytes((PAGE * 7)[:size])
                    coding, chosen = self.coding(f"/{size}b.html", "br")
                    self.assertEqual(coding, "br")
                    if size == fits:
                        self.assertEqual(chosen, level)
                    else:
                        self.assertLess(chosen, level)

    def test_a_full_budget(self):
        """gzip steps in, which is never refused, and without gzip the page is plain."""
        self.start(
            "location /gzip/ { ROOT gzip on; }",
            "zstd on; zstd_comp_level 12; brotli on; autocompress_memory 8m;",
        )
        held = []
        while self.facts("/noise.html", {"Accept-Encoding": "zstd"})["coding"] != "-":
            held.append(self.hold("/noise.html", {"Accept-Encoding": "zstd"}))
            self.assertLess(len(held), 12)
        self.assertGreater(len(held), 1)
        facts = self.facts("/noise.html", {"Accept-Encoding": "zstd"})
        self.assertEqual(facts["reason"], "memory")
        self.assertIn('"autocompress_memory" is used up', self.nginx.log_text())
        facts = self.facts("/gzip/noise.html", {"Accept-Encoding": "gzip, zstd"})
        self.assertEqual(facts["coding"], "gzip")
        start = len(self.nginx.module_log())
        for sock in held:
            sock.close()
        self.given_back(start)
        self.assertEqual(self.coding("/long.html", "zstd"), ("zstd", 12))

    def test_head_respects_the_configured_zstd_limit(self):
        self.start(
            "location /enough/ { ROOT zstd_max_cctx_memory 8m; }"
            "location /small/ { ROOT zstd_max_cctx_memory 1k; }",
            "zstd on; brotli on; autocompress_memory 16m;",
        )
        for location, accepted, expected in (
            ("enough", "zstd", "zstd"),
            ("small", "zstd", None),
            ("small", "zstd, br", "br"),
        ):
            with self.subTest(location=location, accepted=accepted):
                path = f"/{location}/page.html"
                headers = {"Accept-Encoding": accepted}
                self.assertEqual(self.get(path, headers), expected)
                start = len(self.nginx.module_log())
                head = fetch(self.nginx.port, path, headers, method="HEAD")
                self.assertEqual(head.status, 200)
                self.assertEqual(head.headers.get("content-encoding"), expected)
                self.assertEqual(head.body, b"")
                self.assertNotRegex(
                    "\n".join(self.nginx.module_log(start)), r"compressor (created|reused)"
                )

    def test_cached_zstd_context_respects_the_configured_limit(self):
        cap = 192 << 10
        self.start(
            f"location /capped/ {{ ROOT zstd_max_cctx_memory {cap}; }}",
            "zstd on; zstd_comp_level 3; zstd_window_log 19; autocompress_memory 64m;",
        )
        self.assertEqual(self.coding("/long.html", "zstd"), ("zstd", 3))
        large_log = "\n".join(self.nginx.module_log())
        (large,) = re.findall(r"idle compressors take (\d+) bytes", large_log)
        self.assertGreater(int(large), cap)

        for expected in ("created", "reused"):
            start = len(self.nginx.module_log())
            self.assertEqual(self.coding("/capped/1024.html", "zstd"), ("zstd", 3))
            log = "\n".join(self.nginx.module_log(start))
            self.assertEqual(re.findall(r"compressor (created|reused)", log), [expected])
            (total,) = re.findall(r"idle compressors take (\d+) bytes", log)
            self.assertGreater(int(total), int(large))
            self.assertLessEqual(int(total) - int(large), cap)


class Together(Case):
    """The old directives next to "autocompress on"."""

    ZSTD = {"Accept-Encoding": "zstd"}

    def test_an_off_counts(self):
        """In a block below. Fails if a page that was taken out for its secrets comes back."""
        self.start(
            """
            location /gzip/ {
                ROOT gzip off;
                location /gzip/again/ { ROOT gzip on; }
                location /gzip/auto/ { ROOT autocompress on; }
                location /gzip/other/ { ROOT brotli on; }
            }
            location /zstd/ { ROOT zstd off; location /zstd/below/ { ROOT } }
            location /both/ { ROOT zstd off; brotli off; }
            location /only/ { ROOT zstd off; autocompress_codings zstd; }
            location /old/ { ROOT autocompress off; }
            location /fixed/ {
                ROOT autocompress off; gzip on; gzip_comp_level 2; brotli off; zstd off;
            }
            location /all/ { ROOT autocompress off; gzip off; brotli off; zstd off; }
            """,
            "autocompress on; gzip on; brotli on; zstd on;",
        )
        for location, accepted, expected in (
            ("", "zstd", "zstd"),
            ("/gzip", ALL, "off"),
            ("/gzip/other", ALL, "off"),
            ("/gzip/again", "gzip", "gzip"),
            ("/gzip/auto", "br", "br"),
            ("/zstd", "zstd", "client"),
            ("/zstd", "br", "br"),
            ("/zstd/below", "zstd", "client"),
            ("/both", "br, zstd", "client"),
            ("/both", ALL, "gzip"),
            ("/only", ALL, "client"),
            ("/old", ALL, "zstd"),
            ("/fixed", ALL, "gzip"),
            ("/all", ALL, "off"),
        ):
            with self.subTest(location, accepted=accepted):
                facts = self.facts(f"{location}/page.html", {"Accept-Encoding": accepted})
                self.assertIn(expected, (facts["coding"], facts["reason"]))
                if location == "/fixed":
                    self.assertEqual(facts["level"], "2")
                self.assertEqual(
                    facts["step"] == "-",
                    expected in ("off", "client") or location in ("/old", "/fixed"),
                )

    def test_types_and_lengths(self):
        """Each adds to what is built in, for every coding, and the shortest length counts."""
        self.start(
            """
            location /brotli/ { ROOT brotli_types application/octet-stream; brotli_min_length 100; }
            location /zstd/ { ROOT zstd_types *; zstd_min_length 1000; }
            location /both/ { ROOT gzip_min_length 1000; zstd_min_length 100; }
            location /most/ { ROOT zstd_max_length 2000; }
            """,
            "autocompress on;",
        )
        for path, coding in (
            ("/page.bin", None),
            ("/brotli/page.bin", "gzip"),
            ("/zstd/page.bin", "gzip"),
            ("/both/page.bin", None),
            ("/brotli/100.html", "gzip"),
            ("/brotli/99.html", None),
            ("/zstd/256.html", None),
            ("/zstd/1024.html", "gzip"),
            ("/both/100.html", "gzip"),
        ):
            with self.subTest(path):
                size = path.rpartition("/")[2].partition(".")[0]
                body = PAGE[: int(size)] if size.isdigit() else PAGE
                self.assertEqual(self.get(path, body=body, vary=coding is not None), coding)
        self.assertEqual(self.get("/most/1024.html", self.ZSTD, body=PAGE[:1024]), "zstd")
        self.assertIsNone(self.get("/most/page.html", self.ZSTD))
        self.assertEqual(self.get("/most/page.html"), "gzip")

    def test_bypass(self):
        """zstd_bypass is there for pages with a secret, so no other coding steps in."""
        self.start(
            "zstd_bypass $arg_plain $http_x_plain; zstd_bypass_vary X-Plain;",
            "autocompress on; gzip on;",
        )
        self.assertEqual(self.get("/page.html"), "gzip")
        facts = self.facts("/page.html?plain=1", {"Accept-Encoding": ALL})
        self.assertEqual((facts["coding"], facts["reason"]), ("-", "bypass"))
        self.assertNotIn("content-encoding", self.response.headers)
        for coding in ("gzip", "br", "zstd"):
            for value, expected in (("0", coding), ("1", None)):
                with self.subTest(coding=coding, header=value):
                    headers = {"Accept-Encoding": coding, "X-Plain": value}
                    self.assertEqual(self.get("/page.html", headers), expected)
                    head = self.response.raw.partition(b"\r\n\r\n")[0].decode()
                    self.assertCountEqual(
                        re.findall(r"(?mi)^vary: (.*?)\r?$", head), ["Accept-Encoding", "X-Plain"]
                    )

    def test_automatic_owns_zstd_with_the_standalone_filter_loaded(self):
        """Automatic mode owns zstd and honors the standalone filter's explicit off."""
        with load_order(ZSTD_SO, OURS):
            self.start(
                "location /off/ { ROOT zstd off; } location /only/ { ROOT zstd off;"
                "autocompress_codings zstd; }",
                "autocompress on; zstd on;",
            )
        self.assertEqual(self.get("/page.html", self.ZSTD), "zstd")
        self.assertEqual(self.facts("/page.html", self.ZSTD)["coding"], "zstd")
        self.assertIsNone(self.get("/off/page.html", self.ZSTD))
        self.assertIsNone(self.get("/only/page.html", self.ZSTD))
        self.assertIn(self.get("/off/page.html", {"Accept-Encoding": ALL}), ("br", "gzip"))


class Notices(unittest.TestCase):
    """What nginx says at its start about directives that do something else now."""

    def notices(self, directives):
        return [text for level, text in messages(directives) if level == "notice"]

    def test_tuning(self):
        """One line for all blocks. The control: none where they do their work."""
        lines = """
            brotli on; brotli_window 1m; zstd on; zstd_comp_level 9; zstd_long on;
            server { location / { gzip_comp_level 9; } location /a/ { gzip_buffers 4 8k; } }
        """
        (notice,) = self.notices("autocompress on;" + lines)
        self.assertIn(
            "makes these choices itself and ignores gzip_comp_level, gzip_buffers, "
            "brotli_window, zstd_comp_level, zstd_long",
            notice,
        )
        self.assertEqual(self.notices("autocompress on; brotli on; zstd off;" + LOCATION), [])
        (notice,) = self.notices(lines)
        self.assertNotIn("ignores", notice)

    def test_limits(self):
        for line, names in (
            ("zstd_comp_level 20;", "zstd_comp_level"),
            ("zstd_comp_level -8;", "zstd_comp_level"),
            ("zstd_window_log 24;", "zstd_window_log"),
            ("zstd_long on; zstd_target_cblock_size 1340;", "zstd_long, zstd_target_cblock_size"),
            ("zstd_comp_level 19; zstd_window_log 23;", None),
            ("zstd_comp_level -7; zstd_long off; zstd_target_cblock_size 0;", None),
            ("zstd_comp_level 22; zstd off;", None),
        ):
            with self.subTest(line):
                zstd = "" if "zstd off" in line else "zstd on;"
                found = self.notices(f"{zstd} {line} {LOCATION}")
                self.assertEqual(len(found), int(names is not None), found)
                if names:
                    self.assertIn(f"not all of this is done as it is set: {names}. ", found[0])

    def test_dictionaries(self):
        """Plain dictionaries are limited to locations that enable legacy zstd."""
        common = "zstd_dict_file a.dict; zstd_dict_file_unsafe on;"
        block = "server { listen 127.0.0.1:8080; location / { zstd_dcz_dict_file a.dict; } }"
        flags = (
            "zstd_dict_file_unsafe on; zstd_dict_strict_path on; zstd_dcz_dict_trust_hashes on;"
            "zstd_dcz_assume_secure_transport on;"
        )
        for lines, plain in (
            (common + LOCATION, True),
            (block, False),
            (f"{common} zstd_dcz_dict_file a.dict; {block}", True),
            (flags + LOCATION, False),
        ):
            for mode in ("zstd on;", "autocompress on;"):
                with self.subTest(lines=lines, mode=mode):
                    result = messages(mode + lines)
                    self.assertNotIn("emerg", [level for level, _ in result], result)
                    notices = [text for level, text in result if level == "notice"]
                    if plain and mode == "autocompress on;":
                        (notice,) = notices
                        self.assertIn(
                            '"zstd_dict_file" is only for the places with "zstd on"', notice
                        )
                    else:
                        self.assertEqual(notices, [])
        with self.subTest("a module that has the directives itself"):
            found = messages(f"zstd on; {block}", modules=(OURS, ZSTD_SO))
            self.assertNotIn("emerg", [level for level, _ in found], found)
            self.assertNotIn("dictionaries", str(found))


class SameAsBefore(unittest.TestCase):
    """The examples of the old modules, with those modules and with this one: the same coding
    for every client, and about the same size, so the same level."""

    PAGES = {f"{size}.html": html_page(size) for size in (300, 1000, 5000, 60_000, 1_500_000)}
    CLIENTS = (
        "br",
        "zstd",
        "gzip",
        "gzip, br",
        "gzip, zstd",
        ALL,
        "identity",
        "br;q=0.5, identity",
        "zstd;q=0.5, identity",
        "zstd;q=0, br",
    )
    LINES = {
        "brotli": EXAMPLES["brotli"],
        "brotli, fast": "brotli on; brotli_comp_level 1; brotli_window 64k;",
        "brotli, best": "brotli on; brotli_comp_level 9; brotli_min_length 1000;",
        "zstd": "zstd on;",
        "zstd, types": "zstd on;" + EXAMPLES["zstd_types"],
        "zstd, fast": "zstd on; zstd_comp_level -3; zstd_min_length 1;",
        "zstd, best": EXAMPLES["zstd_window_log"],
        "all": "gzip on; gzip_comp_level 6; brotli on; brotli_comp_level 4; zstd on;"
        "zstd_comp_level 6; zstd_min_length 256; zstd_buffers 4 16k;",
    }

    def test_examples(self):
        root = web_root(self.PAGES, self.addCleanup)
        for name, lines in self.LINES.items():
            servers = []
            # Of the old modules the one that is loaded last goes first.
            for modules in ((OURS,), (BROTLI_SO, ZSTD_SO)):
                with load_order(*modules):
                    servers.append(Nginx(lines, root, self.addCleanup))
            for page, accepted in itertools.product(self.PAGES, self.CLIENTS):
                with self.subTest(name, page=page, accepted=accepted):
                    new, old = (
                        fetch(server.port, f"/{page}", {"Accept-Encoding": accepted})
                        for server in servers
                    )
                    coding = old.headers.get("content-encoding")
                    self.assertEqual(new.headers.get("content-encoding"), coding)
                    for response in (old, new):
                        self.assertTrue(unpack(response.body, coding) == self.PAGES[page])
                    # zlib-ng is another library than zlib.
                    if coding != "gzip":
                        larger = len(new.body) / len(old.body)
                        self.assertTrue(0.98 < larger < 1.02, larger)


class OldModules(Server):
    """An old module that is still loaded does its work, and nginx starts."""

    OLD = {"brotli": (BROTLI_SO, "br", unbrotli), "zstd": (ZSTD_SO, "zstd", unzstd)}
    HTTP = "brotli on; zstd on; location = /off.html { brotli off; zstd off; }"
    # The variables would be there twice.
    OUTER = "log_format old '$brotli_ratio $zstd_ratio';"

    def coding(self, accepted, path="/page.html"):
        response = fetch(self.nginx.port, path, {"Accept-Encoding": accepted})
        coding = response.headers.get("content-encoding")
        unpack = {coding: unpack for _, coding, unpack in self.OLD.values()}
        self.assertEqual(unpack.get(coding, bytes)(response.body), PAGE)
        return coding

    def check(self, loaded, log):
        """These old modules do their work, and this one has the names of the others."""
        for family, (_, coding, _) in self.OLD.items():
            block = dict(self.blocks(log))[""]
            self.assertEqual(block[f"{family} elsewhere"], family in loaded)
            if family in loaded:
                self.assertEqual(self.coding(coding), coding)
                self.assertIsNone(self.coding(coding, "/off.html"))
                self.assertEqual(block[f"{family} on"], ("false", "default"))
            else:
                # The directives are read, whatever the filter makes of them.
                self.assertEqual(block[f"{family} on"], ("true", "here"))
        notices = re.findall(r"\[notice\] .*?autocompress: (.*) in \S+:\d+$", log, re.MULTILINE)
        self.assertEqual(len(notices), 1 if loaded else 0, notices)
        for family in loaded:
            file = os.path.realpath(self.OLD[family][0])
            self.assertIn(
                f'the "{family}" directives go to ngx_http_{family}_filter_module, '
                f'remove the load_module line of "{file}"',
                notices[0],
            )
        for family in self.OLD.keys() - set(loaded):
            self.assertNotIn(f"ngx_http_{family}_filter_module", " ".join(notices))

    def test_both_load_orders(self):
        """Fails if this module keeps a name that an old one has: nginx would give it to the
        first of the two, or refuse the second variable."""
        both = [so for so, _, _ in self.OLD.values()]
        for order in ((*both, OURS), (OURS, *both), (both[0], OURS, both[1])):
            with self.subTest(order=[Path(so).name for so in order]):
                self.start(self.HTTP, order, self.OUTER)
                # Also at the first start, which has no debug log yet.
                self.assertRegex(self.nginx.log_text(), r"\[notice\] .*autocompress: ")
                self.check(self.OLD, self.reload())

    def test_one_old_module(self):
        for family, (so, _, _) in self.OLD.items():
            for order in ((so, OURS), (OURS, so)):
                with self.subTest(family, order=[Path(so).name for so in order]):
                    self.start(self.HTTP, order, self.OUTER)
                    self.check([family], self.reload())

    def test_a_module_comes_and_goes(self):
        """Fails if this module decides about its names only once: it stays in memory."""
        self.start(self.HTTP, outer=self.OUTER)
        self.check([], self.reload())
        self.check(["brotli"], self.reload((OURS, BROTLI_SO)))
        self.check(["zstd"], self.reload((ZSTD_SO, OURS)))
        # nginx refuses this one, after this module has left all names to others.
        failed = self.reload((OURS, *self.sos()), ("brotli on;", "brotli om;"), good=False)
        self.assertIn('invalid value "om" in "brotli" directive', failed)
        self.assertEqual(self.coding("zstd"), "zstd")
        self.check([], self.reload((OURS,), ("brotli om;", "brotli on;")))

    def sos(self):
        return [so for so, _, _ in self.OLD.values()]


class Place(unittest.TestCase):
    def test_a_gzip_module_that_comes_first_is_refused(self):
        """Without its place before gzip, this module would not see "gzip off" and say
        nothing. An nginx with another name for its gzip module shows that it does not
        start. The name is also in the table of symbols, where it has to stay."""
        name = b"\0ngx_http_gzip_filter_module\0"
        program = Path(NGINX_BIN).read_bytes()
        places = [match.start() for match in re.finditer(re.escape(name), program)]
        answers = []
        with tempfile.TemporaryDirectory(prefix="autocompress-legacy-") as work:
            nginx = Path(work) / "nginx"
            for place in places:
                changed = bytearray(program)
                changed[place : place + len(name)] = name.upper()
                nginx.write_bytes(changed)
                nginx.chmod(0o700)
                try:
                    answers.append(error("gzip off;", nginx=nginx))
                except AssertionError:
                    # The loader refuses this one.
                    continue
        self.assertIn(
            'autocompress: this nginx has its gzip module in another place, so "gzip off" '
            "cannot be seen",
            answers,
        )


if __name__ == "__main__":
    unittest.main()
