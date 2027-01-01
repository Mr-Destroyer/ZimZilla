"""The tool layer: JSON schemas, permission previews and execution.

The model is offered bash, read_file, write_file, edit_file, glob, grep,
list_dir, search_web, web_fetch, browse, view_image, show_image and
watch_video in an ordinary session. Reads are auto-approved; writes and bash go through the
permission gate in the UI. The network tools are not gated — they are bounded
by the scope guard instead, so an out-of-scope host is refused no matter which
mode is armed. ``browse`` and ``watch_video`` return image paths in their
``meta``, which the agent attaches to the tool result; see ``images.py``.
``show_image`` instead puts a picture in the operator's viewer.

Two more are advertised conditionally, and the two conditions are opposites:
``report_finding`` only inside a hunt (``Agent.can_report``), and
``hunt_findings`` only outside one (``Agent.can_hunt_read``). See
``HUNT_ONLY_TOOLS`` and ``MAIN_ONLY_TOOLS``. The six ``ldxhub_*`` tools are
conditional the same way: withheld until an LDXHub key exists
(``LDXHUB_TOOLS``).

The five ``rce_*`` tools drive a shared remote shell (``rce.py``): a session
opened against a webshell URL, DVWA's exec form, or a local listener a reverse
shell lands on. The same manager is what the RCE pane in the UI renders and
what the operator types into, so the two of them are looking at one journal.
Every result carries ``meta["rce_pane"]``, which is how the pane opens.
"""

from __future__ import annotations

import codecs
import difflib
import json
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .sandbox import (
    SandboxError,
    contained_in_jail,
    display_path,
    resolve_in_jail,
    safe_glob_pattern,
)
from .websearch import WebError, fetch as _web_fetch, search as _web_search

# ---------------------------------------------------------------------------
# JSON schemas advertised to the model
# ---------------------------------------------------------------------------

TOOL_SCHEMAS: list[dict] = [
    {
        "name": "bash",
        "description": (
            "Run a shell command in the working directory. Returns combined "
            "stdout/stderr and the exit code. Use for builds, tests and git. "
            "Commands touching a host listed in out-of-scope.yaml are blocked."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The command to run."},
                "timeout": {
                    "type": "integer",
                    "description": "Optional timeout in seconds (default 120).",
                },
            },
            "required": ["command"],
        },
    },
    {
        "name": "rce_connect",
        "description": (
            "Open a shared remote-command session through an existing webshell "
            "or DVWA's authenticated exec module. Probes with `id`, then opens "
            "the interactive RCE pane. Use kind='dvwa' for DVWA, or kind='http' "
            "with a webshell URL and command parameter. The operator and model "
            "share this session and its command history."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Full webshell or DVWA exec URL."},
                "kind": {"type": "string", "description": "http (default) or dvwa."},
                "parameter": {"type": "string", "description": "Webshell command parameter (default cmd)."},
                "method": {"type": "string", "description": "GET (default) or POST for a generic webshell."},
                "username": {"type": "string", "description": "DVWA username (default admin)."},
                "password": {"type": "string", "description": "DVWA password (default password)."},
                "security": {"type": "string", "description": "DVWA security cookie (default low)."},
                "cookie": {"type": "string", "description": "Optional raw Cookie header for a generic webshell."},
                "headers": {"type": "object", "description": "Optional extra HTTP headers."},
                "timeout": {"type": "integer", "description": "HTTP timeout in seconds (default 30)."},
                "session_id": {"type": "string", "description": "Optional short unique session name."},
            },
            "required": ["url"],
        },
    },
    {
        "name": "rce_listen",
        "description": (
            "Start a real local TCP listener for an nc/bash/python reverse shell "
            "and attach it to the shared RCE pane. Returns immediately after the "
            "wait period; a listener that has not received a connection remains "
            "active. Use rce_exec to send shell commands after connection."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "host": {"type": "string", "description": "Local bind address (default 0.0.0.0)."},
                "port": {"type": "integer", "description": "Local TCP port (default 4444)."},
                "wait": {"type": "integer", "description": "Seconds to wait for the first connection (default 1)."},
                "session_id": {"type": "string", "description": "Optional short unique session name."},
            },
            "required": [],
        },
    },
    {
        "name": "rce_exec",
        "description": (
            "Run a command on the TARGET through the current shared RCE session, "
            "not on the local machine. Works with webshell, DVWA and reverse-shell "
            "sessions. Use for enumeration, file operations, privilege-escalation "
            "checks and any other remote shell work. Output and operator commands "
            "appear in the same journal and interactive pane."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Remote shell command to execute."},
                "session_id": {"type": "string", "description": "Session id; omit for the current session."},
                "timeout": {"type": "integer", "description": "Timeout in seconds (default 30)."},
            },
            "required": ["command"],
        },
    },
    {
        "name": "rce_sessions",
        "description": "List shared RCE sessions, or select/close one by id.",
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "description": "list (default), select, or close."},
                "session_id": {"type": "string", "description": "Required for select/close."},
            },
            "required": [],
        },
    },
    {
        "name": "rce_history",
        "description": (
            "Read the shared RCE journal, including commands typed by the operator "
            "and asynchronous reverse-shell output. Use after to incrementally poll."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "after": {"type": "integer", "description": "Only events after this sequence number."},
                "limit": {"type": "integer", "description": "Maximum events (default 100)."},
                "session_id": {"type": "string", "description": "Optional session filter."},
            },
            "required": [],
        },
    },
    {
        "name": "read_file",
        "description": "Read a UTF-8 text file. Optionally a line range.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path."},
                "offset": {"type": "integer", "description": "1-based first line."},
                "limit": {"type": "integer", "description": "Max lines to read."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Create or overwrite a file with the given contents.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path."},
                "content": {"type": "string", "description": "Full file contents."},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "edit_file",
        "description": (
            "Replace an exact string in a file. old_string must occur exactly "
            "once unless replace_all is true."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path."},
                "old_string": {"type": "string", "description": "Exact text to find."},
                "new_string": {"type": "string", "description": "Replacement text."},
                "replace_all": {"type": "boolean", "description": "Replace every occurrence."},
            },
            "required": ["path", "old_string", "new_string"],
        },
    },
    {
        "name": "glob",
        "description": "Find files by glob pattern (e.g. '**/*.py').",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Glob pattern."},
                "path": {"type": "string", "description": "Directory to search (default '.')."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "grep",
        "description": "Search file contents with a regular expression.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Regex to search for."},
                "path": {"type": "string", "description": "File or directory (default '.')."},
                "glob": {"type": "string", "description": "Only search files matching this glob."},
                "ignore_case": {"type": "boolean", "description": "Case-insensitive."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "list_dir",
        "description": "List the entries of a directory.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory (default '.')."},
            },
            "required": [],
        },
    },
    {
        # Named search_web, NOT web_search: LiteLLM special-cases the literal
        # name "web_search" and rewrites it into OpenAI's built-in
        # web_search_preview tool, which the upstream adapter then rejects with
        # a 400 ("Unsupported Responses tools type"). Any other name is passed
        # through as an ordinary function tool. Do not rename this back.
        "name": "search_web",
        "description": (
            "Search the web and return titles, URLs and snippets. Use it to "
            "look up anything not in this repository — library APIs, error "
            "messages, current versions, unfamiliar terms. Follow up with "
            "web_fetch on a result to read the page in full. Results are "
            "merged from several engines; ask for more with max_results when "
            "the first few do not answer the question."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The search query."},
                "max_results": {
                    "type": "integer",
                    "description": (
                        "How many results to return (default 10, max 50)."
                    ),
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_fetch",
        "description": (
            "Fetch a URL and return its readable text. Use it to read a page "
            "found with search_web, or any documentation URL. Hosts listed in "
            "out-of-scope.yaml are blocked."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "The http(s) URL to read."},
                "max_chars": {
                    "type": "integer",
                    "description": "Truncate the text at this many characters.",
                },
            },
            "required": ["url"],
        },
    },
    {
        # A real browser, for the pages a fetched HTML body cannot show. This
        # is the tool behind "see any site": the page is rendered, scrolled and
        # photographed, and the screenshots are attached to the model's next
        # request — not merely described. It also returns the rendered text,
        # media, links and comments, because a model that can both look and
        # read is harder to fool than one that can only do one.
        "name": "browse",
        "description": (
            "Open a URL in a real headless Chromium and SEE it: the page is "
            "rendered with its JavaScript, scrolled, and captured as "
            "screenshots that are attached to this conversation. Returns the "
            "visible text, headings, title, description, images, videos, GIFs, "
            "thumbnails, links and comments. Use it for YouTube, TikTok, "
            "Instagram, Facebook, X, Reddit, news sites, shops — any page whose "
            "content a plain fetch would miss. Use web_fetch for raw HTML, "
            "documentation and APIs."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string",
                        "description": "The page to open (http/https)."},
                "scroll": {
                    "type": "integer",
                    "description": "How many screens to scroll before "
                                   "capturing, which loads comments and lazy "
                                   "images (default 2; max 10).",
                },
                "wait_ms": {
                    "type": "integer",
                    "description": "Extra wait after load for JavaScript to "
                                   "settle (default 1500).",
                },
                "full_page": {
                    "type": "boolean",
                    "description": "Also capture a full-page screenshot "
                                   "(default true).",
                },
                "click": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional CSS selectors to click before "
                                   "capturing, e.g. a 'show more replies' "
                                   "button. Each is tried once.",
                },
                "include_comments": {
                    "type": "boolean",
                    "description": "Extract comments (default true).",
                },
                "max_text": {
                    "type": "integer",
                    "description": "Cap on visible text characters (default "
                                   "14000).",
                },
            },
            "required": ["url"],
        },
    },
    # ---- the pentest browser ---------------------------------------------
    # One live Chromium that the model and the operator share. Unlike
    # ``browse`` — which opens a page, looks once and closes — this is a
    # session: it keeps its cookies, its DOM and its network journal, and the
    # model can act on it. The pane shows the same session the model drives.
    {
        "name": "pb_open",
        "description": (
            "Open a URL in the shared pentest browser and start a session. "
            "The browser stays open: cookies, localStorage and the logged-in "
            "state persist across every later pb_* call, and the operator "
            "watches the same window in the pentest pane. Returns a numbered "
            "screenshot (every clickable element is marked with a number), "
            "the visible text, the forms on the page, and the endpoints it "
            "hit. Use pb_act with a mark number to click or type. This is the "
            "tool for testing a live application — logging in, walking a "
            "workflow, watching the API calls it makes."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string",
                        "description": "The page to open (http/https)."},
                "wait_ms": {
                    "type": "integer",
                    "description": "Extra wait after load for JavaScript to "
                                   "settle (default 1200).",
                },
            },
            "required": ["url"],
        },
    },
    {
        "name": "pb_see",
        "description": (
            "Look at the current page in the pentest browser: a screenshot "
            "with every interactive element numbered, the visible text, the "
            "forms and their fields, and the current URL. The numbers are "
            "what pb_act takes as `mark`. Call this after anything that "
            "changes the page, and whenever you need to know what is on "
            "screen before deciding what to do next."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "full_page": {
                    "type": "boolean",
                    "description": "Capture the whole page rather than the "
                                   "viewport (default false — the viewport is "
                                   "what a person sees, and the marks are "
                                   "drawn on it).",
                },
                "max_text": {
                    "type": "integer",
                    "description": "Cap on visible text characters "
                                   "(default 8000).",
                },
            },
        },
    },
    {
        "name": "pb_act",
        "description": (
            "Act on the page in the pentest browser: click, type, press a "
            "key, scroll, hover, select an option, or navigate. Name the "
            "element by its `mark` number from pb_see — that is the reliable "
            "way, because the mark is an attribute on the element and "
            "survives a re-render. Returns the new URL, the title, and every "
            "request, console error and dialog the action caused — which is "
            "usually the interesting part: a click that fires a POST and a "
            "JS error is a finding."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["click", "type", "press", "scroll", "hover",
                             "select", "back", "forward", "reload", "goto"],
                    "description": "What to do.",
                },
                "mark": {
                    "type": "integer",
                    "description": "The element's number from pb_see. "
                                   "Required for click, type, hover, select "
                                   "unless x/y are given.",
                },
                "text": {
                    "type": "string",
                    "description": "Text to type (action=type).",
                },
                "key": {
                    "type": "string",
                    "description": "Key to press, e.g. Enter, Tab, Escape "
                                   "(action=press; default Enter).",
                },
                "value": {
                    "type": "string",
                    "description": "Option value to select (action=select).",
                },
                "x": {"type": "integer",
                      "description": "Viewport x to click (action=click, "
                                     "instead of a mark)."},
                "y": {"type": "integer",
                      "description": "Viewport y to click (action=click, "
                                     "instead of a mark)."},
                "dy": {"type": "integer",
                       "description": "Pixels to scroll (action=scroll; "
                                      "default 400, negative scrolls up)."},
                "url": {"type": "string",
                        "description": "URL to navigate to (action=goto)."},
            },
            "required": ["action"],
        },
    },
    {
        "name": "pb_net",
        "description": (
            "Read the pentest browser's network journal: every request the "
            "page made, with method, URL, status, content type, size, the "
            "request body and the response body. This is how you see the API "
            "behind the UI — the endpoints, the parameters, the auth "
            "headers, the error responses. Filter by a substring of the URL "
            "to narrow it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "filter": {
                    "type": "string",
                    "description": "Only requests whose URL contains this "
                                   "substring, e.g. '/api/' or 'login'.",
                },
                "after": {
                    "type": "integer",
                    "description": "Only events after this sequence number — "
                                   "use the seq from a previous pb_net to "
                                   "read only what is new.",
                },
                "limit": {
                    "type": "integer",
                    "description": "How many of the newest to return "
                                   "(default 60).",
                },
            },
        },
    },
    {
        "name": "pb_tamper",
        "description": (
            "Change what the pentest browser sends or receives, for every "
            "matching request from now on. `block` kills the request, "
            "`header` injects or overrides a request header, `replace` swaps "
            "the response body, `redirect` answers with a 302. The match is a "
            "substring of the full URL, or a regex when it starts with 're:'. "
            "This is how you test what the app does with a header it did not "
            "expect, a response it did not send, or a request that never "
            "arrives."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["block", "header", "replace", "redirect"],
                    "description": "What the rule does.",
                },
                "match": {
                    "type": "string",
                    "description": "URL substring, or 're:<regex>'.",
                },
                "value": {
                    "type": "string",
                    "description": "The header value, the replacement body, "
                                   "or the redirect target.",
                },
                "header": {
                    "type": "string",
                    "description": "Header name (kind=header; default X-Zim).",
                },
                "mime": {
                    "type": "string",
                    "description": "Content type of a replacement body "
                                   "(kind=replace; default text/plain).",
                },
            },
            "required": ["kind", "match"],
        },
    },
    {
        "name": "pb_js",
        "description": (
            "Evaluate JavaScript in the pentest browser's page and return the "
            "result. The escape hatch: read a token out of localStorage, call "
            "an API with the page's own session, inspect a JS object the app "
            "keeps in memory, or drive something no click can reach. The "
            "script runs in the page's origin with the page's cookies."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "script": {
                    "type": "string",
                    "description": "JavaScript to evaluate. An expression, or "
                                   "an async arrow function for anything "
                                   "that awaits.",
                },
            },
            "required": ["script"],
        },
    },
    {
        "name": "pb_close",
        "description": (
            "Close the pentest browser session and release the browser. The "
            "journal is kept, so pb_net still reads what the session saw."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        # Images are files the model can be handed directly. This is how it
        # examines a screenshot more closely, opens a downloaded thumbnail, or
        # looks at a GIF: the picture travels in the tool result, not a
        # description of it.
        "name": "view_image",
        "description": (
            "Look at an image file: a screenshot, a downloaded thumbnail, a "
            "GIF, a diagram, a photo. The image is attached to this "
            "conversation so you can describe and reason about what is in it. "
            "For an animated GIF, frames=N returns N still frames spread "
            "through it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "Image path inside the working "
                                        "directory."},
                "frames": {
                    "type": "integer",
                    "description": "For an animated GIF, how many frames to "
                                   "attach (default 1; max 6).",
                },
            },
            "required": ["path"],
        },
    },
    {
        # Local image creation, for every model. The model writes the drawing
        # as SVG/HTML; Chromium lays it out; the screenshot is the image. No
        # image API, no key, no model that supports image output.
        "name": "draw_image",
        "description": (
            "CREATE an image by writing it yourself as SVG or HTML/CSS. This "
            "does not use an image-generation API — the markup is rendered in "
            "a real browser and saved as a PNG. Use it for diagrams, icons, "
            "posters, UI mockups, charts, maps, vector illustration, comic "
            "panels, pixel art and text art. If you do not know what the "
            "subject looks like, first use search_web/browse to find reference "
            "images and view_image to study them, then draw. Embed any raster "
            "you need as a data: URI; the renderer blocks network fetches. "
            "Not a photoreal/3D renderer — use a diffusion/video model for "
            "that."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "spec": {"type": "string",
                         "description": "The SVG or HTML source of the image."},
                "format": {"type": "string", "enum": ["svg", "html"],
                           "description": "Markup language (default svg)."},
                "width": {"type": "integer",
                          "description": "Image width in pixels (default 1024).",
                          "default": 1024},
                "height": {"type": "integer",
                           "description": "Image height in pixels (default 1024).",
                           "default": 1024},
                "dest": {"type": "string",
                         "description": "Output path under the working "
                                        "directory (default images/<slug>.png)."},
                "transparent": {"type": "boolean",
                                "description": "Keep a transparent background "
                                               "(default false)."},
                "wait_ms": {"type": "integer",
                            "description": "Wait after load for JS/canvas "
                                           "(default 150).",
                            "default": 150},
            },
            "required": ["spec"],
        },
    },
    {
        "name": "suite_history",
        "description": "ZimSuite only: list captured proxy requests. Filter by "
                       "substring and cap the count.",
        "input_schema": {
            "type": "object",
            "properties": {
                "search": {"type": "string", "description": "substring filter"},
                "limit": {"type": "integer",
                          "description": "max rows (default 30)", "default": 30},
            },
        },
    },
    {
        "name": "suite_flow",
        "description": "ZimSuite only: show the full request and response for "
                       "one captured flow id.",
        "input_schema": {
            "type": "object",
            "properties": {
                "id": {"type": "string",
                       "description": "flow id from suite_history"},
            },
            "required": ["id"],
        },
    },
    {
        "name": "suite_repeater",
        "description": "ZimSuite only: send a request to the target and return "
                       "the response (always shown in the suite history).",
        "input_schema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "description": "HTTP method"},
                "url": {"type": "string", "description": "absolute URL"},
                "headers": {"type": "object",
                            "description": "request headers"},
                "body": {"type": "string", "description": "request body"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "suite_intruder",
        "description": "ZimSuite only: run a payload list against a URL with a "
                       "FUZZ marker.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL containing FUZZ"},
                "payloads": {"type": "array", "items": {"type": "string"},
                             "description": "payload values"},
                "marker": {"type": "string",
                           "description": "marker (default FUZZ)"},
                "method": {"type": "string", "description": "HTTP method"},
            },
            "required": ["url", "payloads"],
        },
    },
    {
        "name": "suite_crawl",
        "description": "ZimSuite only: crawl links under the target and add "
                       "them to the request history.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "start URL"},
                "limit": {"type": "integer",
                          "description": "max pages (default 25)"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "suite_urls",
        "description": "ZimSuite only: URLs/endpoints extracted from the saved "
                       "bug-hunt campaign.",
        "input_schema": {"type": "object", "properties": {
            "limit": {"type": "integer", "description": "max URLs (default 250)"}}},
    },
    {
        "name": "suite_seed",
        "description": "ZimSuite only: put the saved hunt's URLs into the "
                       "HISTORY tab without sending requests.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "suite_intercept",
        "description": "ZimSuite only: turn the proxy intercept queue on or off.",
        "input_schema": {
            "type": "object",
            "properties": {
                "on": {"type": "boolean", "description": "true to intercept"},
            },
            "required": ["on"],
        },
    },
    {
        # Display, as opposed to analysis. `view_image` hands the picture to
        # the *model*; this hands it to the *operator*, in a pane they can
        # resize, zoom and pan. The model can open it mid-turn, and a second
        # call updates the same pane rather than stacking windows.
        "name": "show_image",
        "description": (
            "Show an image to the operator in the image pane. Use this when "
            "they ask to SEE something — 'show me the screenshot', 'display "
            "that thumbnail', 'open the image' — after browse/view_image has "
            "produced a path. Accepts a local path or an http(s) URL. The pane "
            "is resizable, and the operator can zoom (+/-), pan (arrows) and "
            "close it (q). This is display only; use view_image when *you* "
            "need to look at the picture and reason about it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Local image path, or an http(s) URL.",
                },
                "caption": {
                    "type": "string",
                    "description": "Optional one-line caption under the image.",
                },
                "zoom": {
                    "type": "number",
                    "description": "Initial zoom: 1 = fit (default), >1 zooms "
                                   "in, <1 zooms out.",
                },
                "width": {
                    "type": "integer",
                    "description": "Optional pane width in columns (20-100).",
                },
            },
            "required": ["path"],
        },
    },
    {
        # The moving-picture half. A screenshot of a video page shows the
        # player, not the video; this pulls the real metadata and samples the
        # opening seconds into frames the model can look at.
        "name": "watch_video",
        "description": (
            "Inspect a video (YouTube, TikTok, Instagram, Facebook, X, direct "
            "MP4): pulls its real title, channel, duration, views, description "
            "and caption languages with yt-dlp, downloads its thumbnail, and "
            "samples frames from the opening seconds so you can SEE what the "
            "video shows. Frames default to 4 over the first 20 seconds; set "
            "start/duration to look elsewhere. Use browse first to see the "
            "page around it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string",
                        "description": "The video page or media URL."},
                "frames": {
                    "type": "integer",
                    "description": "How many still frames to sample (default "
                                   "4; 0 = metadata and thumbnail only; max 8).",
                },
                "start": {
                    "type": "number",
                    "description": "Seconds into the video to start sampling "
                                   "(default 0).",
                },
                "duration": {
                    "type": "number",
                    "description": "Seconds of video to download and sample "
                                   "(default 20; max 120).",
                },
            },
            "required": ["url"],
        },
    },
    {
        # Text-to-image, for the working model rather than only the operator.
        # The model reaches it mid-turn the way it reaches any other tool, so a
        # request like "make me a diagram of this" does not have to be handed
        # back to the operator as a shell command they must run themselves.
        #
        # Withheld until an image key exists (``IMAGEGEN_TOOLS``): advertising a
        # tool whose every call fails with "no key" wastes a turn per attempt.
        # Not in ``GATED_TOOLS`` — it writes one file inside the jail, which is
        # the same posture as the paid LDXHub jobs, and it is denied outright
        # in plan mode (see ``config.MODES``).
        "name": "generate_image",
        "description": (
            "Generate a photoreal/AI image from a text prompt and save it in the "
            "working directory (under images/ unless dest says otherwise). This "
            "is the optional paid diffusion route and needs a Logfare key. For "
            "diagrams, icons, posters, UI, charts and vector art use draw_image "
            "instead — it works on every model without an image API. Use this "
            "only when the operator explicitly asks for an AI/photoreal render. "
            "Describe subject, style, lighting and composition fully; the image "
            "model does not see this conversation, and each call costs money."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "What the image should show. Be specific.",
                },
                "model": {
                    "type": "string",
                    "description": "Image model id. Omit for flux-1-schnell; "
                                   "the /image-gen --models list shows the rest.",
                },
                "size": {
                    "type": "string",
                    "description": "WxH, e.g. 1024x1024 (default) or 1536x1024.",
                },
                "dest": {
                    "type": "string",
                    "description": "Optional path to write to. Defaults to a "
                                   "name derived from the prompt under images/.",
                },
            },
            "required": ["prompt"],
        },
    },
    {
        # The one tool that exists only during a hunt. A wave agent confirms a
        # bug in the middle of its turn and, until this existed, had no way to
        # say so: findings were read out of the agent's FINAL text by
        # ``hunt.parse_findings`` after the whole wave had finished, so a
        # confirmed SQLi at minute two stayed invisible until minute twenty.
        # Calling this publishes the finding the instant it is confirmed, which
        # is what lets the live tracker show it while the hunt is still running.
        #
        # Withheld from an ordinary session by ``Agent.can_report`` — see the
        # note there for why it must not be advertised outside a hunt.
        "name": "report_finding",
        "description": (
            "Report a confirmed vulnerability to the engagement tracker, the "
            "moment you confirm it. Use this DURING your work, not only at the "
            "end: it is how the operator's live tracker learns what you found "
            "while the wave is still running. Call it once per distinct bug, as "
            "soon as you have the evidence — do not wait until you are done, "
            "and do not batch them up for your final message. Reporting a bug "
            "you cannot evidence is worse than not reporting it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string",
                          "description": "Short name for the bug, e.g. 'SQL injection in ?id'."},
                "severity": {
                    "type": "string",
                    # Spelled out rather than imported from hunt.VALID_SEVERITIES:
                    # hunt imports agent, which imports this module, so reaching
                    # back the other way would close an import cycle. The two are
                    # pinned together by a test instead — see test_hunt.py's
                    # "report_finding" suite.
                    "enum": ["critical", "high", "medium", "low", "info"],
                    "description": "Judge it honestly: a theoretical weakness with "
                                   "no demonstrated impact is 'low', not 'critical'.",
                },
                "asset": {"type": "string",
                          "description": "The host, URL or path affected."},
                "summary": {"type": "string",
                            "description": "What the bug is, in two or three sentences."},
                "evidence": {"type": "string",
                             "description": "The exact request, output or file:line "
                                            "that proves it. Required — a finding "
                                            "with no evidence is a guess."},
                "remediation": {"type": "string",
                                "description": "How to fix it."},
            },
            "required": ["title", "severity", "evidence"],
        },
    },
    {
        # The read side of a campaign, for the MAIN agent. A hunt runs on its
        # own Agent instances and the main agent sees none of it, so when the
        # operator stopped a wave and said "save the findings", the main agent
        # had no path to the campaign directory and answered "nothing found" —
        # while recon had already written a high-severity finding to disk. This
        # is that path: a read-only view of what the campaign actually
        # recorded, so the command resolves against real artefacts.
        #
        # Withheld from a hunt agent by ``Agent.can_hunt_read``: a wave agent
        # reading the whole campaign would be handed every other wave's work,
        # which is the opposite of the independence the briefs are built on.
        "name": "hunt_findings",
        "description": (
            "Read what a /bug-hunt campaign actually recorded on disk: the "
            "findings it confirmed, the recon notes it wrote, and the plans "
            "for each wave. Use this when the operator refers to a hunt's "
            "findings — 'save the findings', 'summarise the campaign', 'what "
            "did we find on <host>'. With no campaign named it reads the most "
            "recent one. Always check this before saying nothing was found."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "scope": {
                    "type": "string",
                    "description": "Host or domain the campaign ran against. "
                                   "Omit for the most recent campaign.",
                },
                "include": {
                    "type": "string",
                    "enum": ["findings", "recon", "plans", "all"],
                    "description": "Which part of the campaign to read. "
                                   "'findings' (default) lists what was "
                                   "confirmed; 'recon' is the mapping notes; "
                                   "'plans' is what each wave was aimed at; "
                                   "'all' is everything.",
                },
            },
        },
    },
    # LDXHub document jobs (see ldxhub.py). LDXHub has no Messages endpoint, so
    # its six services are tools rather than a chat source, and the whole block
    # is withheld until a key exists — Agent.tool_schemas unions LDXHUB_TOOLS
    # into the deny set when has_key() is false.
    {
        "name": "ldxhub_structflow",
        "description": (
            "Generate or rewrite a document with LDXHub StructFlow (remote, "
            "paid per job). Give a prompt for free-form generation, or a "
            "file_path to transform an existing document — exactly one of the "
            "two. The result comes back as JSON; pass dest to also save any "
            "file output."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string",
                           "description": "What to generate, when not transforming a file."},
                "file_path": {"type": "string",
                              "description": "Existing document to transform, when not generating."},
                "model": {"type": "string",
                          "description": "StructFlow model id. Omit for the profile default."},
                "system_prompt": {"type": "string",
                                  "description": "Instructions for the model. Optional."},
                "example_output": {"type": "object",
                                   "description": "JSON object shaped like the desired result. Optional."},
                "dest": {"type": "string",
                         "description": "Local path to also save any file output. Optional."},
            },
        },
    },
    {
        "name": "ldxhub_analyze",
        "description": (
            "Structured analysis of a document or image via LDXHub AnalyzeDoc "
            "(remote, paid per job). The JSON shape is driven by prompt and "
            "example_output. Always returns JSON inline."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string",
                              "description": "Document or image to analyze."},
                "prompt": {"type": "string",
                           "description": "What to extract or how to structure the analysis."},
                "model": {"type": "string",
                          "description": "AnalyzeDoc model id. Omit for the profile default."},
                "example_output": {"type": "object",
                                   "description": "JSON object shaped like the desired result. Optional."},
                "output_format": {"type": "string",
                                  "description": "Output encoding. Optional; defaults to json."},
            },
            "required": ["file_path", "prompt"],
        },
    },
    {
        "name": "ldxhub_extract",
        "description": (
            "Extract raw text from a document via LDXHub ExtractDoc (remote, "
            "paid per job). Returns the extracted text inline; pass dest to "
            "also save it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string",
                              "description": "Document to extract text from."},
                "output_format": {"type": "string",
                                  "enum": ["text", "jsonl"],
                                  "description": "Extraction encoding. Defaults to text."},
                "engine": {"type": "string",
                           "description": "ExtractDoc engine id. Omit for the profile default."},
                "dest": {"type": "string",
                         "description": "Local path to also save the output. Optional."},
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "ldxhub_convert",
        "description": (
            "Convert a document to another format via LDXHub (remote, paid per "
            "job). mode='renderocr' OCRs scans and images; mode='castdoc' "
            "converts PDFs. The converted file is written to dest."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string",
                              "description": "Source document."},
                "mode": {"type": "string",
                         "enum": ["renderocr", "castdoc"],
                         "description": "OCR (renderocr) or PDF conversion (castdoc)."},
                "dest": {"type": "string",
                         "description": "Local path to write the converted file."},
                "output_format": {"type": "string",
                                  "enum": ["docx", "xlsx", "pptx"],
                                  "description": "Target format. Defaults to docx."},
                "languages": {"type": "array",
                              "items": {"type": "string"},
                              "description": "OCR language codes (renderocr only). Defaults to ['en']."},
                "engine": {"type": "string",
                           "description": "Engine id. Omit for the profile default."},
            },
            "required": ["file_path", "mode", "dest"],
        },
    },
    {
        "name": "ldxhub_refine",
        "description": (
            "Revise an XLIFF translation file via LDXHub RefineLoop (remote, "
            "paid per job). file_path must be an existing XLIFF file. Result "
            "comes back inline unless dest is given."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string",
                              "description": "XLIFF file to refine."},
                "model": {"type": "string",
                          "description": "RefineLoop model id. Omit for the profile default."},
                "dest": {"type": "string",
                         "description": "Local path to save the refined file. Optional."},
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "ldxhub_list",
        "description": (
            "List LDXHub models and engines, live from the gateway. Pass "
            "service to show only one; omit to show all six. '*' marks the "
            "profile default for that service."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "service": {"type": "string",
                            "enum": ["structflow", "analyzedoc", "refineloop",
                                     "renderocr", "castdoc", "extractdoc"],
                            "description": "Which service to list. Omit for all."},
            },
        },
    },
    {
        "name": "todo_set",
        "description": (
            "Set or replace the model's todo list for this session. Use it at "
            "the start of a complex task to list every item, then again to flip "
            "items to done as they are finished. The harness shows the list "
            "beside the turn/iter readout so a long task never reads as "
            "\"stopped with no progress\"."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": "The full todo list, replacing any previous one.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "description": "A short stable id for the item."},
                            "todo": {"type": "string", "description": "What the item is."},
                            "note": {"type": "string", "description": "Findings or context attached to the item."},
                            "status": {"type": "string", "description": "\"pending\" or \"done\" (default pending)."},
                        },
                        "required": ["todo"],
                    },
                },
            },
            "required": ["items"],
        },
    },
    {
        "name": "todo_recall",
        "description": (
            "Return the model's current todo list. Call it at the start of "
            "every turn to reload the list — the harness feeds it back in the "
            "user text, but this tool returns it directly."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "all": {
                    "type": "string",
                    "description": "Set to \"true\" to return every item.",
                },
            },
        },
    },
    {
        "name": "todo_note",
        "description": (
            "Attach a note to a todo item — findings, a file:line, a command "
            "that worked, anything the next turn needs to pick up from."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "The id of the item to annotate."},
                "note": {"type": "string", "description": "The note to attach."},
            },
            "required": ["id", "note"],
        },
    },
    {
        "name": "skill_load",
        "description": (
            "Load a skill's instructions into this conversation. The system "
            "prompt lists the skills installed — each line is a name and what "
            "it does. When a task matches one, call this with that name and "
            "follow the instructions it returns; do not guess at what a skill "
            "contains. Loading one more than once is harmless but pointless: "
            "the instructions stay for the rest of the conversation."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": (
                        "The skill's name, exactly as listed in the system "
                        "prompt. A unique prefix also works."
                    ),
                },
            },
            "required": ["name"],
        },
    },
    {
        "name": "skill_list",
        "description": (
            "List the skills installed, with what each does. The system prompt "
            "already carries this list; call this to re-check mid-turn, or "
            "after the operator has changed something."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
]

#: Pane messaging. Advertised only to a pane-session agent (``Agent.can_peer``),
#: which is what lets the ZimZilla panes talk to each other. See ``panes.py``.
PEER_SCHEMAS: list[dict] = [
    {
        "name": "agent_peers",
        "description": (
            "List the other ZimZilla agents running in your tmux panes. Use it "
            "to find out who you can message."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "agent_send",
        "description": (
            "Send a message to another ZimZilla agent in a pane. The recipient "
            "sees it at the start of its next turn. Use agent_peers for names. "
            "Messages are not replies: write what they need to act on."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Name of the recipient agent."},
                "body": {"type": "string", "description": "The message."},
            },
            "required": ["to", "body"],
        },
    },
    {
        "name": "agent_inbox",
        "description": (
            "Read and clear your unread messages from other agents. Messages "
            "also arrive automatically at the start of a turn; use this to "
            "check mid-turn."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
]

SUITE_TOOLS = frozenset({"suite_history", "suite_flow", "suite_repeater",
                         "suite_intruder", "suite_crawl", "suite_urls",
                         "suite_seed", "suite_intercept"})

#: The pentest browser. ``pb_open`` and ``pb_act`` change a live application —
#: they click, they type, they submit — so they are gated exactly as ``bash``
#: is: listed in ``auto`` for the full-auto modes and ``deny`` for the ones
#: that forbid acting on a target. The read side (``pb_see``, ``pb_net``,
#: ``pb_js``) is ungated for the same reason ``grep`` is: looking changes
#: nothing, and the journal is already on the operator's screen.
#:
#: ``pb_js`` is the awkward one. It *can* change the page — it is arbitrary
#: JavaScript in the target's origin — but it is also the only way to read a
#: token out of localStorage or call an API with the page's own session, which
#: is the whole point of the feature. It is left ungated and the mode's deny
#: list is what stops it in plan mode, the same posture ``browse`` has.
PB_ACT_TOOLS = {"pb_open", "pb_act", "pb_tamper"}
PB_READ_TOOLS = {"pb_see", "pb_net", "pb_js", "pb_close"}
PENTEST_TOOLS = PB_ACT_TOOLS | PB_READ_TOOLS

TOOL_NAMES = [t["name"] for t in TOOL_SCHEMAS]

# Tools that require an explicit user confirmation.
#: The shared remote-shell tools. They run a command on a *target*, which is
#: the same capability as ``bash`` with somewhere else to run it — so the
#: three that reach out and *do* something are gated exactly the way ``bash``
#: is: listed in ``auto`` for the full-auto modes and ``deny`` for the ones
#: that forbid a shell (see ``config.MODES``). A shipped mode never leaves one
#: merely gated, the same invariant that is pinned for ``bash``: a permission
#: modal per remote command would make the pane the operator types into
#: unusable.
RCE_ACT_TOOLS = {"rce_connect", "rce_listen", "rce_exec"}
#: The read side of the same family. Ungated for the same reason ``grep`` and
#: ``list_dir`` are: reading a session list or a journal changes nothing, and
#: the journal is already on the operator's screen.
RCE_READ_TOOLS = {"rce_sessions", "rce_history"}
RCE_TOOLS = RCE_ACT_TOOLS | RCE_READ_TOOLS

GATED_TOOLS = {"bash", "write_file", "edit_file"} | RCE_ACT_TOOLS | PB_ACT_TOOLS

#: The tools a hunt agent may call but an ordinary session may not. See
#: ``Agent.can_report``: advertising report_finding to a session that has no
#: tracker to report into would let a model call a tool whose result goes
#: nowhere, which reads as the harness losing the finding.
HUNT_ONLY_TOOLS = {"report_finding"}

#: The reverse: the tools only an ordinary session may call. ``hunt_findings``
#: reads the whole campaign, which a wave agent must not see — its brief is
#: deliberately blind to the other agents' work. See ``Agent.can_hunt_read``.
MAIN_ONLY_TOOLS = {"hunt_findings"}

#: Tools that exist only for a pane-session agent. Withheld from /team workers
#: and hunt agents, which are deliberately isolated from one another.
PEER_TOOLS = {"agent_peers", "agent_send", "agent_inbox"}

#: The LDXHub tools that run a paid job. Withheld until ``ldxhub.has_key()``
#: — see ``Agent.tool_schemas``. They are jobs against a remote gateway, not a
#: chat source; see ``ldxhub.py`` for why they are not in sources.py.
LDXHUB_TOOLS = {
    "ldxhub_structflow", "ldxhub_analyze", "ldxhub_extract",
    "ldxhub_convert", "ldxhub_refine",
}

#: Text-to-image needs a key for an image-capable route. Withheld until
#: ``imagegen.available()`` — a tool the model can see but never call wastes a
#: turn on every attempt, the same reason the LDXHub job tools are withheld.
IMAGEGEN_TOOLS = {"generate_image"}

#: The skill tools. Withheld when no skill is installed: an advertised
#: ``skill_load`` in a session with an empty skills directory can only fail,
#: and a tool that can only fail wastes a turn on every attempt — the same
#: rule the LDXHub job tools follow.
SKILL_TOOLS = {"skill_load", "skill_list"}

#: The families the harness's tools fall into, as the model is told about them.
#:
#: This exists because of a real failure, and it is the same failure the
#: environment note was written for. A model was asked to test a live web app,
#: did its recon, and then never opened the pentest browser — because the
#: *prompt* never named it. The tool schemas were in the request, but a model
#: picks the tool the prompt described, and the prompt described ``browse``
#: ("render a page and see it") and said nothing at all about ``pb_open``. So
#: it used ``browse``, which opens a page, looks once and closes — the wrong
#: shape for a session, and the reason the pentest browser looked unused.
#:
#: The map is generated from ``TOOL_SCHEMAS`` rather than written by hand, so a
#: tool that is added, renamed or reworded updates the prompt with it. A
#: hand-kept list is a list that goes stale, and a stale capability map is
#: worse than none: it teaches the model that a tool it can see does not exist.
#:
#: Order matters. It is the order a job is done in — look, then act, then
#: report — not the order the schemas happen to be declared in.
TOOL_FAMILIES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("Files and shell", "read, write, edit, search the tree, run commands",
     ("bash", "read_file", "write_file", "edit_file", "glob", "grep",
      "list_dir")),
    ("The web, read-only", "search, fetch, render a page once and look at it",
     ("search_web", "web_fetch", "browse", "watch_video")),
    ("The pentest browser", "ONE LIVE SESSION you and the operator share — "
     "log in, click, watch the XHR, tamper, replay",
     ("pb_open", "pb_see", "pb_act", "pb_net", "pb_tamper", "pb_js",
      "pb_close")),
    ("The RCE pane", "a shared remote shell on the target",
     ("rce_connect", "rce_listen", "rce_exec", "rce_sessions", "rce_history")),
    ("The proxy workbench", "raw HTTP: repeater, intruder, crawl, intercept "
     "(only inside /zimsuite)",
     ("suite_history", "suite_flow", "suite_repeater", "suite_intruder",
      "suite_crawl", "suite_urls", "suite_seed", "suite_intercept")),
    ("Images and video", "look at, draw, generate, display, sample",
     ("view_image", "draw_image", "generate_image", "show_image")),
    ("Findings and campaigns", "report a confirmed bug, read a hunt's results",
     ("report_finding", "hunt_findings")),
    ("Documents", "LDXHub remote document jobs",
     ("ldxhub_list", "ldxhub_structflow", "ldxhub_analyze", "ldxhub_extract",
      "ldxhub_convert", "ldxhub_refine")),
    ("Planning and skills", "track a long task, load an installed skill",
     ("todo_set", "todo_recall", "todo_note", "skill_load", "skill_list")),
    ("Other agents", "message another ZimZilla in a tmux pane",
     ("agent_peers", "agent_send", "agent_inbox")),
)


def capability_map(*, deny: set[str] | None = None) -> str:
    """The tool set as the model is told about it, grouped by what it is for.

    *deny* is the mode's withheld set, so a mode that cannot act on a target
    is not told it can. A family with nothing left in it is dropped rather
    than printed empty — "the pentest browser: (nothing)" reads as a broken
    harness, not as a mode restriction.

    Each line is the tool's own first sentence, taken from its schema. That is
    the point: the prompt and the schema cannot disagree, because the prompt is
    built out of the schema.
    """
    deny = deny or set()
    by_name = {t["name"]: t for t in TOOL_SCHEMAS + PEER_SCHEMAS}
    lines: list[str] = []
    for label, blurb, names in TOOL_FAMILIES:
        rows = []
        for name in names:
            if name in deny or name not in by_name:
                continue
            desc = _first_sentence(by_name[name].get("description", ""))
            rows.append(f"    {name:<18} {desc}")
        if not rows:
            continue
        lines.append(f"- **{label}** — {blurb}")
        lines.extend(rows)
    return "\n".join(lines)


def _first_sentence(text: str, limit: int = 110) -> str:
    """The first sentence of a tool description, on one line, capped.

    The full description is in the schema the model already has. This is the
    index, and an index that repeats the whole entry is not an index.

    The sentence split is deliberately conservative: a period only ends a
    sentence when the next word starts with a capital. Splitting on every
    ``". "`` cut ``glob``'s description at its own ``e.g.`` and produced
    "Find files by glob pattern (e.g." — an index entry that says nothing.
    """
    flat = " ".join((text or "").split())
    if not flat:
        return ""
    for m in re.finditer(r"\.\s+(?=[A-Z])", flat):
        flat = flat[: m.start() + 1]
        break
    if len(flat) > limit:
        flat = flat[: limit - 1].rstrip() + "…"
    return flat

#: ``ldxhub_list`` is deliberately *not* in the gated set. The catalogs are
#: public and unauthenticated, so listing them works before a key exists —
#: which is exactly when knowing what is on offer is most useful. Gating it
#: would also make ``_denied`` claim it needs a key, which would be untrue.

_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", ".mypy_cache",
              ".pytest_cache", ".ruff_cache", "dist", "build", ".idea", ".tox"}


@dataclass
class ToolResult:
    output: str
    is_error: bool = False
    meta: dict = field(default_factory=dict)


@dataclass
class Preview:
    """A permission-gate preview for a gated tool call."""

    kind: str  # "command" | "diff" | "text"
    title: str
    body: str


class ToolError(Exception):
    pass


def needs_permission(name: str) -> bool:
    """Whether a call must be confirmed before it runs.

    MCP tools return True here because their effect is not known to the
    harness: the call is previewed and the tool is serialised like a write.
    The *decision* is the agent's: MCP is auto-approved by default (the server
    is code the operator chose to connect), unless ``--ask-mcp`` restores the
    per-call gate. Their names are not known until a server connects, which is
    why this is a function rather than a ``GATED_TOOLS`` membership test.
    """
    if name in GATED_TOOLS:
        return True
    from . import mcp as mcp_mod
    return mcp_mod.is_mcp_tool(name)


# ---------------------------------------------------------------------------
# Call normalisation
# ---------------------------------------------------------------------------

#: Names a model writes for a tool that is not the name this harness advertises.
#:
#: A model that was trained on a different agent's tool set writes *that* set's
#: names, and the call is then dispatched against ``_DISPATCH`` and comes back
#: ``unknown tool: Bash`` — the model asked for the right thing and the harness
#: refused it over a capital letter. Measured on DeepSeek through the Flex
#: playground, which writes ``Bash`` for ``bash`` and ``exec_command`` for the
#: same tool on other routes.
#:
#: Keys are lowercased and compared after the name is lowercased, so ``Bash``,
#: ``BASH`` and ``bash`` all land on the same entry. Only names that are
#: unambiguous are listed: ``search`` is deliberately absent because it could
#: mean ``grep`` or ``search_web``, and guessing wrong is worse than the model
#: being told the name it used is unknown.
TOOL_ALIASES: dict[str, str] = {
    # shell
    "exec_command": "bash",
    "execute_command": "bash",
    "run_command": "bash",
    "shell": "bash",
    "terminal": "bash",
    "cmd": "bash",
    "run": "bash",
    # read
    "read": "read_file",
    "readfile": "read_file",
    "cat": "read_file",
    "view": "read_file",
    "open_file": "read_file",
    # write
    "write": "write_file",
    "writefile": "write_file",
    "create_file": "write_file",
    "save_file": "write_file",
    # edit
    "edit": "edit_file",
    "editfile": "edit_file",
    "replace": "edit_file",
    "str_replace": "edit_file",
    "apply_patch": "edit_file",
    # find
    "find": "glob",
    "find_files": "glob",
    "glob_files": "glob",
    # grep
    "ripgrep": "grep",
    "rg": "grep",
    "grep_files": "grep",
    # list
    "ls": "list_dir",
    "list": "list_dir",
    "list_files": "list_dir",
    "listdir": "list_dir",
    # web
    "web_search": "search_web",
    "fetch": "web_fetch",
    "fetch_url": "web_fetch",
    "read_url": "web_fetch",
    # The visual browser. Models trained on other harnesses write "browser",
    # "see_site" and "screenshot"; all of them mean this one tool.
    "browser": "browse",
    "see": "browse",
    "see_site": "browse",
    "render_page": "browse",
    "watch": "watch_video",
    "video_info": "watch_video",
    "open_image": "view_image",
    "look": "view_image",
    "look_at": "view_image",
    "draw": "draw_image",
    "paint": "draw_image",
    "render_image": "draw_image",
    "make_image": "draw_image",
    "svg_image": "draw_image",
    "display_image": "show_image",
    "show_picture": "show_image",
    "show_image_pane": "show_image",
}

#: Argument names a model writes for a parameter this harness names differently.
#: Keyed by the canonical tool name, then by the alias the model used.
ARG_ALIASES: dict[str, dict[str, str]] = {
    "bash": {"cmd": "command", "command_line": "command", "script": "command"},
    "read_file": {"file_path": "path", "filename": "path", "file": "path"},
    "write_file": {
        "file_path": "path", "filename": "path", "file": "path",
        "text": "content", "body": "content", "contents": "content",
        "data": "content",
    },
    "edit_file": {
        "file_path": "path", "filename": "path", "file": "path",
        "old": "old_string", "old_text": "old_string", "find": "old_string",
        "new": "new_string", "new_text": "new_string", "replace": "new_string",
    },
    "glob": {"dir": "path", "directory": "path", "glob": "pattern"},
    "grep": {"regex": "pattern", "query": "pattern", "dir": "path",
             "directory": "path"},
    "list_dir": {"dir": "path", "directory": "path"},
    "search_web": {"q": "query", "search": "query"},
    "web_fetch": {"uri": "url", "link": "url"},
    "browse": {"uri": "url", "link": "url", "page": "url", "site": "url",
               "href": "url", "wait": "wait_ms", "clicks": "click",
               "text": "max_text", "comments": "include_comments"},
    "view_image": {"file": "path", "image": "path", "image_path": "path",
                   "file_path": "path", "count": "frames"},
    "show_image": {"file": "path", "image": "path", "image_path": "path",
                   "file_path": "path", "url": "path", "image_url": "path"},
    "draw_image": {"svg": "spec", "html": "spec", "source": "spec",
                   "code": "spec", "path": "dest", "size_width": "width",
                   "size_height": "height", "wait": "wait_ms"},
    "watch_video": {"video": "url", "uri": "url", "link": "url",
                    "href": "url", "count": "frames", "from": "start"},
    "todo_set": {"items": "items", "todo": "todo", "note": "note",
                 "status": "status", "id": "id"},
    "todo_recall": {"id": "id", "all": "all"},
    "todo_note": {"id": "id", "note": "note"},
    "skill_load": {"skill": "name", "skill_name": "name"},
}

#: ``input_schema`` per tool, for the type coercion in :func:`coerce_args`.
_SCHEMAS: dict[str, dict] = {
    schema["name"]: schema.get("input_schema") or {}
    for schema in TOOL_SCHEMAS
    if isinstance(schema, dict) and schema.get("name")
}


def resolve_tool_name(name: str) -> str:
    """The canonical name for *name*, or *name* unchanged.

    Case is folded first, because that is the difference that actually bit: a
    model writing ``Bash`` is asking for ``bash`` and nothing else. An unknown
    name is returned as given rather than guessed at — ``execute`` then reports
    it, which tells the model what it actually sent.
    """
    if not isinstance(name, str):
        return ""
    lowered = name.strip().lower()
    if not lowered:
        return ""
    if lowered in _DISPATCH:
        return lowered
    return TOOL_ALIASES.get(lowered, lowered)


def coerce_args(name: str, args: dict) -> dict:
    """Rename aliased arguments and coerce values to the schema's types.

    A call recovered from text markup carries every value as a *string* — the
    model wrote ``replace_all="false"`` and ``limit="100"``, and the tool then
    does ``bool("false")`` (True) or ``int("100")`` (works, but only by luck).
    The schema is the authority on what the type should be, so it is applied
    here, once, rather than defended against in every tool.

    A value that will not convert is left alone: the tool's own validation
    reports it far more usefully than a silent substitution would.
    """
    if not isinstance(args, dict):
        return {}
    aliases = ARG_ALIASES.get(name, {})
    renamed: dict = {}
    for key, value in args.items():
        target = aliases.get(str(key).strip().lower(), key)
        # First spelling wins: a model that sends both ``path`` and ``file_path``
        # meant the same thing, and the canonical one is the one to keep.
        if target not in renamed:
            renamed[target] = value

    properties = (_SCHEMAS.get(name) or {}).get("properties") or {}
    for key, value in list(renamed.items()):
        spec = properties.get(key)
        if not isinstance(spec, dict) or not isinstance(value, str):
            continue
        kind = spec.get("type")
        if kind == "integer":
            try:
                renamed[key] = int(value.strip())
            except (TypeError, ValueError):
                pass
        elif kind == "number":
            try:
                renamed[key] = float(value.strip())
            except (TypeError, ValueError):
                pass
        elif kind == "boolean":
            lowered = value.strip().lower()
            if lowered in ("true", "1", "yes", "on"):
                renamed[key] = True
            elif lowered in ("false", "0", "no", "off"):
                renamed[key] = False
        elif kind in ("array", "object"):
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError):
                continue
            if isinstance(parsed, (list, dict)):
                renamed[key] = parsed
    return renamed


# ---------------------------------------------------------------------------
# Preview builders (used by the permission gate)
# ---------------------------------------------------------------------------

def _text(value) -> str:
    """Coerce a tool argument to text.

    Tool inputs come straight from the model and are never schema-validated,
    so a field the schema declares as a string can arrive as an int, list or
    None. Coercing here keeps the preview builders from raising.
    """
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def build_preview(name: str, args: dict, cfg) -> Preview:
    if name == "bash":
        return Preview("command", "BASH", _text(args.get("command", "")))
    if name == "rce_exec":
        # The remote command IS the thing being confirmed, so it is shown the
        # way bash's is — a command preview, not a JSON dump.
        return Preview("command", "RCE EXEC",
                       _text(args.get("command", "")) or "(empty command)")
    if name == "rce_connect":
        body = (f"url       {_text(args.get('url', ''))}\n"
                f"parameter {_text(args.get('parameter', 'cmd'))}\n"
                f"method    {_text(args.get('method', 'GET'))}\n"
                f"kind      {_text(args.get('kind', 'http'))}")
        return Preview("text", "RCE CONNECT", body)
    if name == "rce_listen":
        body = (f"bind      {_text(args.get('host', '0.0.0.0'))}:"
                f"{_text(args.get('port', 4444))}\n"
                f"wait      {_text(args.get('wait', 1))}s")
        return Preview("text", "RCE LISTEN", body)
    from . import mcp as mcp_mod
    if mcp_mod.is_mcp_tool(name):
        # An MCP tool's effect is whatever its server does, which this harness
        # cannot know. The preview shows the call as the server will receive it
        # — the tool's own name and its arguments — so the operator is
        # confirming the thing that will actually be sent.
        found = mcp_mod.registry().find(name)
        label = f"MCP {found[1].server}: {found[1].name}" if found else f"MCP {name}"
        body = json.dumps(args, indent=2, ensure_ascii=False) if args else "(no arguments)"
        return Preview("text", label, body)
    if name == "write_file":
        path = _text(args.get("path", "?"))
        content = _text(args.get("content", ""))
        existing = ""
        try:
            p = resolve_in_jail(cfg.workdir, path, cfg.unsafe)
            if p.exists() and p.is_file():
                existing = p.read_text(errors="replace")
        except Exception:
            pass
        diff = _unified_diff(existing, content, path, new_file=not existing)
        return Preview("diff", f"WRITE {path}", diff)
    if name == "edit_file":
        path = _text(args.get("path", "?"))
        old = _text(args.get("old_string", ""))
        new = _text(args.get("new_string", ""))
        diff = _unified_diff(old, new, path)
        return Preview("diff", f"EDIT {path}", diff)
    return Preview("text", name.upper(), str(args))


def _unified_diff(old: str, new: str, label: str, new_file: bool = False) -> str:
    old = _text(old)
    new = _text(new)
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    if old_lines and not old_lines[-1].endswith("\n"):
        old_lines[-1] += "\n"
    if new_lines and not new_lines[-1].endswith("\n"):
        new_lines[-1] += "\n"
    fromfile = "/dev/null" if new_file else f"a/{label}"
    tofile = f"b/{label}"
    diff = difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile, n=3)
    text = "".join(diff)
    if not text.strip():
        return "(no textual change)"
    return text


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------

def execute(name: str, args: dict, cfg) -> ToolResult:
    """Run a tool. Never raises for ordinary failures — returns ToolResult."""
    try:
        fn = _DISPATCH.get(name)
        if fn is None:
            # An MCP tool is not in the static dispatch table — its name is
            # only known once a server has been connected to. Forwarded to the
            # registry, which owns the connection.
            from . import mcp as mcp_mod
            if mcp_mod.is_mcp_tool(name):
                text, is_error = mcp_mod.registry().call(name, args or {})
                return ToolResult(text or "(no output)", is_error=is_error,
                                  meta={"mcp": True})
            return ToolResult(f"unknown tool: {name}", is_error=True)
        return fn(args, cfg)
    except SandboxError as e:
        return ToolResult(f"sandbox: {e}", is_error=True)
    except ToolError as e:
        return ToolResult(str(e), is_error=True)
    except Exception as e:  # noqa: BLE001 - surface any tool failure to the model
        return ToolResult(f"{type(e).__name__}: {e}", is_error=True)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = text[: limit // 2]
    tail = text[-limit // 2 :]
    return f"{head}\n\n... [truncated {len(text) - limit} chars] ...\n\n{tail}"


# ---- bash -----------------------------------------------------------------

def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill *proc* and everything it spawned.

    ``proc.kill()`` signals the shell and leaves its children running — a
    ``feroxbuster`` started through ``sh -c`` survives its parent and keeps
    the pipe open, which is how a timed-out command becomes a hung reader
    thread. The process group is the unit that actually stops the work.
    """
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _run_shell(command: str, cwd: str, timeout: int, sink=None):
    """Run *command*, streaming its output to *sink* as it arrives.

    Returns ``(stdout, stderr, returncode, timed_out)``.

    ``subprocess.run(capture_output=True)`` is the obvious way to run a
    command and the wrong one here: it buffers everything until the process
    exits, so a two-minute feroxbuster scan is two minutes of a blank screen
    followed by a wall of text. The operator asked to watch the scan, so the
    pipes are read as they fill.

    Two reader threads rather than a selector: ``select`` on a pipe is
    POSIX-only and this harness runs on macOS too, and a thread per stream is
    the same shape the rest of the codebase already uses for blocking work.
    The sink is called from those threads, so it must be thread-safe — the
    web harness's is, and the TUI passes none.
    """
    try:
        proc = subprocess.Popen(
            command,
            shell=True,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=True,
        )
    except OSError as e:
        return "", f"{type(e).__name__}: {e}", 1, False

    buckets: dict[str, list[str]] = {"stdout": [], "stderr": []}

    def pump(pipe, name: str) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while True:
                chunk = os.read(pipe.fileno(), 4096)
                if not chunk:
                    break
                text = decoder.decode(chunk)
                if not text:
                    continue
                buckets[name].append(text)
                if sink is not None:
                    try:
                        sink(name, text)
                    except Exception:  # noqa: BLE001 - a broken sink must not
                        pass                # kill the command it is watching
        except (OSError, ValueError):
            pass
        finally:
            tail = decoder.decode(b"", True)
            if tail:
                buckets[name].append(tail)
                if sink is not None:
                    try:
                        sink(name, tail)
                    except Exception:  # noqa: BLE001
                        pass
            try:
                pipe.close()
            except OSError:
                pass

    threads = [
        threading.Thread(target=pump, args=(proc.stdout, "stdout"),
                         name="zim-bash-out", daemon=True),
        threading.Thread(target=pump, args=(proc.stderr, "stderr"),
                         name="zim-bash-err", daemon=True),
    ]
    for thread in threads:
        thread.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        _kill_tree(proc)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - SIGKILL landed
            pass

    # The pipes close when the process (and its group) is gone, so the readers
    # hit EOF on their own. The join is bounded anyway: a grandchild that
    # escaped the group would otherwise hold this thread for ever.
    for thread in threads:
        thread.join(timeout=5)

    return ("".join(buckets["stdout"]), "".join(buckets["stderr"]),
            proc.returncode, timed_out)


def _tool_bash(args: dict, cfg) -> ToolResult:
    command = _text(args.get("command", ""))
    if not command.strip():
        return ToolResult("empty command", is_error=True)

    try:
        timeout = int(args.get("timeout") or cfg.bash_timeout)
    except (TypeError, ValueError):
        return ToolResult("timeout must be an integer number of seconds", is_error=True)
    if timeout <= 0:
        return ToolResult("timeout must be a positive number of seconds", is_error=True)

    # Scope guard is enforced by the caller (agent) before we ever get here,
    # but re-check defensively for programmatic use.
    from .scope import Scope

    scope = getattr(cfg, "_scope", None)
    if isinstance(scope, Scope) and scope.loaded:
        violations = scope.check_command(command)
        if violations:
            detail = "\n".join(f"  • {v}" for v in violations)
            return ToolResult(
                "BLOCKED by scope guard — command targets out-of-scope host(s):\n"
                f"{detail}",
                is_error=True,
                meta={"blocked": True},
            )

    # The live terminal. The web harness attaches a sink to the session's
    # config; the TUI attaches none, and a command with no sink behaves
    # exactly as it always did — the output is still read incrementally, it
    # just has nowhere to go until the command finishes.
    sink = getattr(cfg, "_shell_sink", None)
    out, err, code, timed_out = _run_shell(
        command, str(cfg.workdir), timeout, sink)

    if timed_out:
        partial = out + err
        return ToolResult(
            _truncate(f"[timeout after {timeout}s]\n{partial}", cfg.max_output_chars),
            is_error=True,
            meta={"exit": None, "timeout": True},
        )

    combined = out
    if err:
        combined += ("\n" if out else "") + "[stderr]\n" + err
    if not combined.strip():
        combined = "(no output)"
    combined = _truncate(combined, cfg.max_output_chars)
    return ToolResult(
        combined,
        is_error=code != 0,
        meta={"exit": code, "timeout": False},
    )


# ---- read_file ------------------------------------------------------------

def _tool_read_file(args: dict, cfg) -> ToolResult:
    path = resolve_in_jail(cfg.workdir, args.get("path", ""), cfg.unsafe, must_exist=True)
    if path.is_dir():
        return ToolResult(f"{display_path(cfg.workdir, path)} is a directory", is_error=True)
    try:
        text = path.read_text(errors="replace")
    except Exception as e:
        return ToolResult(f"cannot read: {e}", is_error=True)

    lines = text.splitlines()
    offset = args.get("offset")
    limit = args.get("limit")
    start = max((int(offset) - 1) if offset else 0, 0)
    end = start + int(limit) if limit else len(lines)
    chunk = lines[start:end]

    width = len(str(start + len(chunk)))
    body = "\n".join(f"{i + start + 1:>{width}} │ {ln}" for i, ln in enumerate(chunk))
    if end < len(lines):
        body += f"\n... ({len(lines) - end} more lines)"
    body = _truncate(body, cfg.max_output_chars)
    return ToolResult(
        body or "(empty file)",
        meta={"path": display_path(cfg.workdir, path), "lines": len(lines)},
    )


# ---- write_file -----------------------------------------------------------

def _tool_write_file(args: dict, cfg) -> ToolResult:
    path = resolve_in_jail(cfg.workdir, args.get("path", ""), cfg.unsafe)
    content = args.get("content", "")
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    path.write_text(content)
    verb = "overwrote" if existed else "created"
    return ToolResult(
        f"{verb} {display_path(cfg.workdir, path)} ({len(content)} bytes)",
        meta={
            "path": display_path(cfg.workdir, path),
            "bytes": len(content),
            "created": not existed,
            "old": "" if not existed else None,
        },
    )


# ---- edit_file ------------------------------------------------------------

def _tool_edit_file(args: dict, cfg) -> ToolResult:
    path = resolve_in_jail(cfg.workdir, args.get("path", ""), cfg.unsafe, must_exist=True)
    old = args.get("old_string", "")
    new = args.get("new_string", "")
    replace_all = bool(args.get("replace_all"))

    if old == "":
        return ToolResult("old_string is empty", is_error=True)

    text = path.read_text(errors="replace")
    count = text.count(old)
    if count == 0:
        return ToolResult("old_string not found in file", is_error=True)
    if count > 1 and not replace_all:
        return ToolResult(
            f"old_string occurs {count} times; pass replace_all=True or add context",
            is_error=True,
        )

    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    path.write_text(updated)
    return ToolResult(
        f"edited {display_path(cfg.workdir, path)} ({count if replace_all else 1} replacement(s))",
        meta={"path": display_path(cfg.workdir, path), "replacements": count if replace_all else 1},
    )


# ---- glob -----------------------------------------------------------------

def _tool_glob(args: dict, cfg) -> ToolResult:
    pattern = args.get("pattern", "")
    base_arg = args.get("path") or "."
    base = resolve_in_jail(cfg.workdir, base_arg, cfg.unsafe)
    if not base.exists():
        return ToolResult(f"path does not exist: {base_arg}", is_error=True)
    if not cfg.unsafe and not safe_glob_pattern(pattern):
        return ToolResult(
            f"sandbox: glob pattern escapes the working directory: {pattern}", is_error=True
        )

    matches = []
    for p in sorted(base.glob(pattern)):
        if any(part in _SKIP_DIRS for part in p.parts):
            continue
        # Path.glob follows '..' and symlinks; re-validate every hit.
        if not contained_in_jail(cfg.workdir, p, cfg.unsafe):
            continue
        if p.is_file():
            matches.append(display_path(cfg.workdir, p))
    if not matches:
        return ToolResult("(no matches)")
    shown = matches[:500]
    body = "\n".join(shown)
    if len(matches) > len(shown):
        body += f"\n... ({len(matches) - len(shown)} more)"
    return ToolResult(body, meta={"count": len(matches)})


# ---- grep -----------------------------------------------------------------

def _tool_grep(args: dict, cfg) -> ToolResult:
    pattern = args.get("pattern", "")
    if not pattern:
        return ToolResult("empty pattern", is_error=True)
    base = resolve_in_jail(cfg.workdir, args.get("path") or ".", cfg.unsafe, must_exist=True)
    file_glob = args.get("glob") or "**/*"
    if not cfg.unsafe and not safe_glob_pattern(file_glob):
        return ToolResult(
            f"sandbox: glob pattern escapes the working directory: {file_glob}", is_error=True
        )
    flags = re.IGNORECASE if args.get("ignore_case") else 0
    try:
        rx = re.compile(pattern, flags)
    except re.error as e:
        return ToolResult(f"bad regex: {e}", is_error=True)

    files: list[Path] = []
    if base.is_file():
        files = [base]
    else:
        for p in base.glob(file_glob):
            # Path.glob follows '..' and symlinks; re-validate every hit.
            if not contained_in_jail(cfg.workdir, p, cfg.unsafe):
                continue
            if p.is_file() and not any(part in _SKIP_DIRS for part in p.parts):
                files.append(p)

    hits: list[str] = []
    files_hit: set[str] = set()
    for f in sorted(files):
        try:
            with open(f, errors="replace") as fh:
                for lineno, line in enumerate(fh, 1):
                    if rx.search(line):
                        rel = display_path(cfg.workdir, f)
                        hits.append(f"{rel}:{lineno}:{line.rstrip()}")
                        files_hit.add(rel)
                        if len(hits) >= 400:
                            break
        except Exception:
            continue
        if len(hits) >= 400:
            break

    if not hits:
        return ToolResult("(no matches)", meta={"count": 0})
    body = "\n".join(hits)
    if len(hits) >= 400:
        body += "\n... (truncated at 400 matches)"
    return ToolResult(body, meta={"count": len(hits), "files": len(files_hit)})


# ---- list_dir -------------------------------------------------------------

def _tool_list_dir(args: dict, cfg) -> ToolResult:
    path = resolve_in_jail(cfg.workdir, args.get("path") or ".", cfg.unsafe, must_exist=True)
    if not path.is_dir():
        return ToolResult(f"not a directory: {args.get('path')}", is_error=True)
    entries = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
    lines = []
    for e in entries:
        if e.name in _SKIP_DIRS:
            continue
        if e.is_dir():
            lines.append(f"{e.name}/")
        else:
            try:
                size = e.stat().st_size
            except OSError:
                size = 0
            lines.append(f"{e.name}  ({_human(size)})")
    return ToolResult("\n".join(lines) or "(empty directory)")


def _human(n: int) -> str:
    for unit in ("B", "K", "M", "G"):
        if n < 1024:
            return f"{n}{unit}"
        n //= 1024
    return f"{n}T"


# ---- web ------------------------------------------------------------------

def _scope_of(cfg):
    """The session scope guard, or None when there is nothing to enforce."""
    from .scope import Scope

    scope = getattr(cfg, "_scope", None)
    if isinstance(scope, Scope) and scope.loaded:
        return scope
    return None


def _host_of(url: str) -> str:
    from urllib.parse import urlsplit

    try:
        return urlsplit(url if "//" in url else "https://" + url).hostname or ""
    except ValueError:
        return ""


def _tool_web_search(args: dict, cfg) -> ToolResult:
    query = _text(args.get("query", "")).strip()
    if not query:
        return ToolResult("empty query", is_error=True)

    try:
        max_results = int(args.get("max_results") or 10)
    except (TypeError, ValueError):
        return ToolResult("max_results must be an integer", is_error=True)
    # The backends between them hold far more than this — SearXNG pages to ~50
    # and Mwmbl answers with 50+ in one request — so the ceiling is what the
    # model can usefully read, not what the engines can supply.
    max_results = max(1, min(max_results, 50))

    # No scope check here: a search query names no host, and the scope guard
    # only ever blocks named hosts. The engine itself is the operator's own
    # choice of endpoint, not a target.
    try:
        results, backend = _web_search(query, max_results=max_results)
    except WebError as e:
        return ToolResult(f"web search failed: {e}", is_error=True)

    if not results:
        return ToolResult(f"no results for {query!r} ({backend})")

    lines = [f"{len(results)} result(s) for {query!r} via {backend}:", ""]
    # ``backend`` is the engines that contributed, joined with "+" — say so
    # rather than letting it read as one engine with a strange name.
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r.title}")
        lines.append(f"   {r.url}")
        if r.snippet:
            lines.append(f"   {r.snippet}")
        lines.append("")
    lines.append("Use web_fetch on a URL above to read the page in full.")
    return ToolResult(
        _truncate("\n".join(lines), cfg.max_output_chars),
        meta={"results": len(results), "backend": backend},
    )


def _tool_web_fetch(args: dict, cfg) -> ToolResult:
    url = _text(args.get("url", "")).strip()
    if not url:
        return ToolResult("empty url", is_error=True)

    try:
        max_chars = int(args.get("max_chars") or min(cfg.max_output_chars, 20_000))
    except (TypeError, ValueError):
        return ToolResult("max_chars must be an integer", is_error=True)
    max_chars = max(200, min(max_chars, cfg.max_output_chars))

    # Fetching a URL is reaching a host, so it answers to the deny-list. The
    # allow-list is a declaration and never blocks, so it is not consulted.
    scope = _scope_of(cfg)
    if scope is not None:
        host = _host_of(url)
        allowed, reason = scope.allows(host)
        if not allowed:
            return ToolResult(
                f"BLOCKED by scope guard — {host}: {reason}",
                is_error=True,
                meta={"blocked": True},
            )

    try:
        final_url, text = _web_fetch(url, max_chars=max_chars)
    except WebError as e:
        return ToolResult(f"web fetch failed: {e}", is_error=True)

    header = f"# {final_url}\n\n" if final_url != url else ""
    return ToolResult(
        _truncate(header + text, cfg.max_output_chars),
        meta={"url": final_url},
    )


def _vision_outdir(cfg, host: str) -> Path:
    """A fresh directory for one page/video's evidence, under the state dir.

    Delegates to ``browser.evidence_dir`` so the tool and ``/see`` cannot end up
    with two different layouts for the same pictures.
    """
    from . import browser as browser_mod

    return browser_mod.evidence_dir(
        getattr(cfg, "state_dir", Path.home() / ".zimzilla"), host)


def _tool_browse(args: dict, cfg) -> ToolResult:
    """Render a page in Chromium and hand back what is on it.

    The scope guard runs before the browser opens: a denied host must not be
    fetched by this route either, and a page's subresources are not a reason to
    weaken that check. The screenshots travel through ``meta["images"]`` and
    the agent attaches them to the tool result; the text report is the index.
    """
    from . import browser as browser_mod

    url = _text(args.get("url", "")).strip()
    if not url:
        return ToolResult("a url is required", is_error=True)
    try:
        clean = browser_mod.normalise_url(url)
    except browser_mod.BrowserError as e:
        return ToolResult(str(e), is_error=True)
    scope = _scope_of(cfg)
    if scope is not None:
        allowed, reason = scope.allows(_host_of(clean))
        if not allowed:
            return ToolResult(
                f"BLOCKED by scope guard — {_host_of(clean)}: {reason}",
                is_error=True, meta={"blocked": True})

    try:
        scroll = max(0, min(int(args.get("scroll", 2)), 10))
    except (TypeError, ValueError):
        scroll = 2
    try:
        wait_ms = max(0, min(int(args.get("wait_ms", 1500)), 15_000))
    except (TypeError, ValueError):
        wait_ms = 1500
    try:
        max_text = max(500, min(int(args.get("max_text") or 14_000),
                                cfg.max_output_chars))
    except (TypeError, ValueError):
        max_text = 14_000
    clicks = args.get("click")
    if isinstance(clicks, str):
        clicks = [clicks]
    if not isinstance(clicks, list):
        clicks = []
    clicks = [str(c).strip() for c in clicks if str(c).strip()][:6]

    outdir = _vision_outdir(cfg, _host_of(clean))
    try:
        cap = browser_mod.capture(
            clean, outdir,
            scroll=scroll,
            wait_ms=wait_ms,
            full_page=bool(args.get("full_page", True)),
            click=clicks,
            include_comments=bool(args.get("include_comments", True)),
            max_text=max_text,
        )
    except browser_mod.BrowserError as e:
        return ToolResult(f"browse failed: {e}", is_error=True)
    except Exception as e:  # noqa: BLE001 - a page must not crash a turn
        return ToolResult(f"browse failed: {type(e).__name__}: {e}", is_error=True)
    if not cap.ok:
        return ToolResult(f"browse failed: {cap.error}", is_error=True)

    text = cap.report(max_text=max_text)
    images = [str(p) for p in cap.attachments]
    return ToolResult(
        _truncate(text, cfg.max_output_chars),
        meta={
            "images": images,
            "url": cap.final_url,
            "title": cap.title,
            "screenshots": [str(p) for p in cap.screenshots],
            "evidence": str(outdir),
            "comments": len(cap.comments),
            "media": len(cap.all_media()),
        },
    )


def _resolve_image(cfg, raw: str) -> Path:
    """An image path inside the jail *or* the harness's own state directory.

    Screenshots and sampled frames live under ``<state_dir>/vision`` — evidence,
    not project files — so a model that browses a page and then wants a closer
    look at the same screenshot would be refused by the workdir jail alone. The
    state dir is the harness's own store, so reading it grants nothing the tool
    did not just write.
    """
    try:
        return resolve_in_jail(cfg.workdir, raw, cfg.unsafe, must_exist=True)
    except SandboxError:
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            raise
        resolved = candidate.resolve()
        state = Path(getattr(cfg, "state_dir", Path.home() / ".zimzilla")).resolve()
        if resolved == state or state in resolved.parents:
            if not resolved.exists():
                raise SandboxError(f"path does not exist: {raw}") from None
            return resolved
        raise


def _tool_view_image(args: dict, cfg) -> ToolResult:
    """Attach a local image so the model can look at it."""
    from . import images as images_mod

    raw = _text(args.get("path", "")).strip()
    if not raw:
        return ToolResult("a path is required", is_error=True)
    path = _resolve_image(cfg, raw)
    if not path.is_file():
        return ToolResult(f"not a file: {raw}", is_error=True)
    try:
        frames = max(1, min(int(args.get("frames") or 1), 6))
    except (TypeError, ValueError):
        frames = 1
    paths: list[Path] = [path]
    suffix = path.suffix.lower()
    if frames > 1 and suffix == ".gif":
        paths = images_mod.gif_frames(path, count=frames)
    blocks = images_mod.placeholders(paths, limit=6)
    if not blocks:
        return ToolResult(
            f"not a readable image (png, jpeg, gif or webp): {raw}",
            is_error=True)
    label = images_mod.describe(images_mod.prepare(path))
    extra = (f" ({len(blocks)} frames attached)" if len(blocks) > 1 else "")
    return ToolResult(
        f"attached {len(blocks)} image(s): {label}{extra}",
        meta={"images": [str(p) for p in paths[:len(blocks)]]},
    )


def _tool_draw_image(args: dict, cfg) -> ToolResult:
    """Render model-authored SVG/HTML to a PNG. Local; no image API."""
    from . import browser as browser_mod
    from . import images as images_mod

    markup = _text(args.get("spec") or args.get("svg") or args.get("html") or "")
    if not markup.strip():
        return ToolResult("draw_image needs an SVG or HTML 'spec'", is_error=True)
    if len(markup) > 300_000:
        return ToolResult("drawing spec is too large (limit 300 KB)", is_error=True)
    fmt = str(args.get("format") or "").lower()
    if not fmt:
        fmt = "html" if args.get("html") else "svg"
    if fmt not in ("svg", "html"):
        return ToolResult("format must be svg or html", is_error=True)
    try:
        width = max(16, min(int(args.get("width") or 1024), 4096))
        height = max(16, min(int(args.get("height") or 1024), 4096))
    except (TypeError, ValueError):
        return ToolResult("width/height must be integers", is_error=True)
    if width * height > 16_000_000:
        return ToolResult("image is too large (max 16 megapixels)", is_error=True)
    try:
        wait_ms = max(0, min(int(args.get("wait_ms") or 150), 5000))
    except (TypeError, ValueError):
        wait_ms = 150
    raw_dest = _text(args.get("dest") or "").strip()
    if not raw_dest:
        stem = _slug_from(_text(args.get("prompt") or fmt + "-drawing"))
        raw_dest = f"images/{stem}.png"
    if not raw_dest.lower().endswith(".png"):
        raw_dest += ".png"
    try:
        dest = resolve_in_jail(cfg.workdir, raw_dest, cfg.unsafe)
    except SandboxError as e:
        return ToolResult(str(e), is_error=True)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        source = dest.with_suffix(".svg" if fmt == "svg" else ".html")
        source.write_text(markup, encoding="utf-8")
    except OSError as e:
        return ToolResult(f"could not write the drawing: {e}", is_error=True)
    try:
        browser_mod.render_markup(
            markup, dest, width=width, height=height, wait_ms=wait_ms,
            transparent=bool(args.get("transparent")),
        )
    except browser_mod.BrowserError as e:
        return ToolResult(f"drawing failed: {e}", is_error=True)
    except Exception as e:  # noqa: BLE001 - the turn must survive a bad spec
        return ToolResult(f"drawing failed: {type(e).__name__}: {e}",
                          is_error=True)
    prepared = images_mod.prepare(dest)
    return ToolResult(
        f"drew {width}x{height} {fmt.upper()} -> {dest} "
        f"(source {source}). Use view_image to inspect it or show_image to "
        f"display it to the operator.",
        meta={"image": str(dest), "source": str(source),
              "width": width, "height": height, "format": fmt,
              "drawing": True},
    )


def _slug_from(text: str, limit: int = 48) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "-", text or "").strip("-._").lower()
    return (slug[:limit] or "drawing")


def _suite(cfg):
    suite = getattr(cfg, "_suite", None)
    if suite is None:
        return None
    return suite


def _tool_suite_history(args: dict, cfg) -> ToolResult:
    suite = _suite(cfg)
    if suite is None:
        return ToolResult("ZimSuite is not open", is_error=True)
    needle = str(args.get("search") or "").lower()
    try:
        limit = max(1, min(int(args.get("limit") or 30), 200))
    except (TypeError, ValueError):
        limit = 30
    rows = [f for f in suite.flows
            if not needle or needle in f.url.lower()][-limit:]
    if not rows:
        return ToolResult("no matching suite flows")
    lines = [f"{f.id}  {f.method}  {f.status or '-'}  {f.url}" for f in rows]
    return ToolResult("\n".join(lines), meta={"flows": [f.id for f in rows]})


def _tool_suite_flow(args: dict, cfg) -> ToolResult:
    suite = _suite(cfg)
    if suite is None:
        return ToolResult("ZimSuite is not open", is_error=True)
    fid = str(args.get("id") or "")
    flow = next((f for f in suite.flows if f.id == fid), None)
    if flow is None:
        return ToolResult(f"no flow {fid!r}", is_error=True)
    return ToolResult(
        flow.request_text() + "\n\n--- RESPONSE ---\n\n" + flow.response_text(),
        meta={"flow": fid})


def _tool_suite_repeater(args: dict, cfg) -> ToolResult:
    suite = _suite(cfg)
    if suite is None:
        return ToolResult("ZimSuite is not open", is_error=True)
    try:
        flow = suite.replay(str(args.get("method") or "GET"),
                            str(args.get("url") or ""),
                            dict(args.get("headers") or {}),
                            str(args.get("body") or ""))
    except Exception as e:  # noqa: BLE001
        return ToolResult(f"repeater failed: {type(e).__name__}: {e}",
                          is_error=True)
    return ToolResult(
        f"{flow.status} {flow.url}\n\n{flow.response_text()}",
        meta={"flow": flow.id, "status": flow.status})


def _tool_suite_intruder(args: dict, cfg) -> ToolResult:
    suite = _suite(cfg)
    if suite is None:
        return ToolResult("ZimSuite is not open", is_error=True)
    payloads = args.get("payloads") or []
    if isinstance(payloads, str):
        payloads = [p.strip() for p in payloads.split(",") if p.strip()]
    if not payloads:
        return ToolResult("no payloads", is_error=True)
    results = suite.intruder(
        str(args.get("url") or ""), [str(p) for p in payloads],
        marker=str(args.get("marker") or "FUZZ"),
        method=str(args.get("method") or "GET"))
    if not results:
        return ToolResult("no responses", is_error=True)
    return ToolResult("\n".join(f"{f.status}  {f.url}" for f in results),
                      meta={"flows": [f.id for f in results]})


def _tool_suite_crawl(args: dict, cfg) -> ToolResult:
    suite = _suite(cfg)
    if suite is None:
        return ToolResult("ZimSuite is not open", is_error=True)
    try:
        limit = max(1, min(int(args.get("limit") or 25), 60))
    except (TypeError, ValueError):
        limit = 25
    found = suite.crawl(str(args.get("url") or ""), limit=limit,
                        seeds=suite.hunt_urls())
    return ToolResult(
        f"crawled {len(found)} URL(s)\n" +
        "\n".join(f"{f.status}  {f.url}" for f in found),
        meta={"flows": [f.id for f in found]})


def _tool_suite_urls(args: dict, cfg) -> ToolResult:
    suite = _suite(cfg)
    if suite is None:
        return ToolResult("ZimSuite is not open", is_error=True)
    try:
        limit = max(1, min(int(args.get("limit") or 250), 500))
    except (TypeError, ValueError):
        limit = 250
    urls = suite.hunt_urls(limit=limit)
    if not urls:
        return ToolResult("no URLs found in the saved hunt")
    return ToolResult("\n".join(urls), meta={"urls": urls})


def _tool_suite_seed(args: dict, cfg) -> ToolResult:
    suite = _suite(cfg)
    if suite is None:
        return ToolResult("ZimSuite is not open", is_error=True)
    seeded = suite.seed_hunt_flows()
    if not seeded:
        return ToolResult("no new URLs to seed")
    return ToolResult(
        f"seeded {len(seeded)} endpoint(s) into HISTORY\n" +
        "\n".join(f"{f.id}  {f.url}" for f in seeded),
        meta={"flows": [f.id for f in seeded]})


def _tool_suite_intercept(args: dict, cfg) -> ToolResult:
    suite = _suite(cfg)
    if suite is None:
        return ToolResult("ZimSuite is not open", is_error=True)
    on = bool(args.get("on"))
    suite.set_intercept(on)
    return ToolResult(f"intercept {'on' if on else 'off'}")


# ---- the pentest browser --------------------------------------------------
#
# One live Chromium shared by the model and the operator's pane. Every result
# carries ``meta["pentest_pane"]``, which is how the pane opens and refreshes —
# the same contract the ``rce_*`` tools use for the RCE pane, and for the same
# reason: the operator must be looking at the session the model is driving
# without having to ask for it.

def _pb(cfg):
    """The one session for this config, or None if the module cannot load."""
    from . import pentest as pb_mod

    return pb_mod.manager_for(cfg)


def _pb_report(result: dict, *, max_text: int = 8_000) -> str:
    """The text half of a ``see``: URL, title, marks, forms, text.

    The screenshot travels separately through ``meta["images"]``; this is the
    index that makes the picture actionable, because it is where the mark
    numbers are named.
    """
    lines = [f"URL    {result.get('url', '')}"]
    if result.get("title"):
        lines.append(f"TITLE  {result['title']}")
    if result.get("status"):
        lines.append(f"STATUS {result['status']}")
    marks = result.get("marks") or []
    lines.append(f"MARKS  {len(marks)} interactive element(s) — "
                 "pb_act takes these numbers")
    for m in marks:
        lines.append("  " + _pb_mark_line(m))
    forms = result.get("forms") or []
    if forms:
        lines.append("")
        lines.append(f"FORMS  {len(forms)}")
        for f in forms:
            fields = ", ".join(
                f"{x.get('name')}:{x.get('type') or 'text'}"
                for x in f.get("fields") or [])
            lines.append(f"  {f.get('method', 'GET')} {f.get('action', '')}")
            lines.append(f"    {fields}")
    text = (result.get("text") or "").strip()
    if text:
        lines.append("")
        lines.append("VISIBLE TEXT")
        lines.append(text[:max_text])
    return "\n".join(lines)


def _pb_mark_line(m: dict) -> str:
    bits = [f"#{m.get('i')}", str(m.get("tag") or "?")]
    if m.get("type") and m["type"] not in ("text", "submit"):
        bits.append(m["type"])
    if m.get("name"):
        bits.append(f"name={m['name']}")
    if m.get("text"):
        bits.append(f'"{str(m["text"])[:48]}"')
    if not m.get("vis", True):
        bits.append("(offscreen)")
    return "  ".join(bits)


def _pb_meta(result: dict, *, action: str = "show") -> dict:
    """The pane descriptor every ``pb_*`` result carries."""
    meta: dict = {"pentest_pane": {"action": action,
                                   "url": result.get("url", "")}}
    shot = result.get("shot")
    if shot:
        meta["images"] = [shot]
        meta["pentest_pane"]["shot"] = shot
    return meta


def _tool_pb_open(args: dict, cfg) -> ToolResult:
    from . import pentest as pb_mod

    url = _text(args.get("url", "")).strip()
    if not url:
        return ToolResult("a url is required", is_error=True)
    try:
        wait_ms = max(0, min(int(args.get("wait_ms", 1200)), 20_000))
    except (TypeError, ValueError):
        wait_ms = 1200
    try:
        result = _pb(cfg).open(url, wait_ms=wait_ms)
    except pb_mod.PentestError as e:
        return ToolResult(f"pb_open failed: {e}", is_error=True)
    except Exception as e:  # noqa: BLE001 - a page must not crash a turn
        return ToolResult(f"pb_open failed: {type(e).__name__}: {e}",
                          is_error=True)
    return ToolResult(
        _truncate(_pb_report(result, max_text=cfg.max_output_chars),
                  cfg.max_output_chars),
        meta=_pb_meta(result))


def _tool_pb_see(args: dict, cfg) -> ToolResult:
    from . import pentest as pb_mod

    try:
        max_text = max(500, min(int(args.get("max_text") or 8_000),
                                cfg.max_output_chars))
    except (TypeError, ValueError):
        max_text = 8_000
    try:
        result = _pb(cfg).see(full_page=bool(args.get("full_page", False)),
                              max_text=max_text)
    except pb_mod.PentestError as e:
        return ToolResult(f"pb_see failed: {e}", is_error=True)
    except Exception as e:  # noqa: BLE001
        return ToolResult(f"pb_see failed: {type(e).__name__}: {e}",
                          is_error=True)
    return ToolResult(
        _truncate(_pb_report(result, max_text=max_text),
                  cfg.max_output_chars),
        meta=_pb_meta(result))


def _tool_pb_act(args: dict, cfg) -> ToolResult:
    from . import pentest as pb_mod

    action = _text(args.get("action", "")).strip().lower()
    if not action:
        return ToolResult("an action is required", is_error=True)
    mark = args.get("mark")
    try:
        mark = int(mark) if mark is not None and str(mark).strip() != "" else None
    except (TypeError, ValueError):
        mark = None
    try:
        dy = int(args.get("dy") or 0)
    except (TypeError, ValueError):
        dy = 0
    x = args.get("x")
    y = args.get("y")
    try:
        x = int(x) if x is not None else None
        y = int(y) if y is not None else None
    except (TypeError, ValueError):
        x = y = None
    try:
        result = _pb(cfg).act(
            action, mark=mark, text=_text(args.get("text", "")),
            key=_text(args.get("key", "")), value=_text(args.get("value", "")),
            x=x, y=y, dy=dy, url=_text(args.get("url", "")))
    except pb_mod.PentestError as e:
        return ToolResult(f"pb_act failed: {e}", is_error=True)
    except Exception as e:  # noqa: BLE001
        return ToolResult(f"pb_act failed: {type(e).__name__}: {e}",
                          is_error=True)

    lines = [f"{action} → {result.get('url', '')}"]
    if result.get("title"):
        lines.append(f"title: {result['title']}")
    lines.append(f"{result.get('marks', 0)} interactive element(s) — "
                 "pb_see for the numbered screenshot")
    events = result.get("events") or []
    if events:
        lines.append("")
        lines.append(f"caused {len(events)} event(s):")
        for e in events:
            lines.append("  · " + e)
    else:
        lines.append("")
        lines.append("no requests, console errors or dialogs fired")
    return ToolResult(_truncate("\n".join(lines), cfg.max_output_chars),
                      meta=_pb_meta(result))


def _tool_pb_net(args: dict, cfg) -> ToolResult:
    from . import pentest as pb_mod

    try:
        after = int(args.get("after") or 0)
        limit = max(1, min(int(args.get("limit") or 60), 400))
    except (TypeError, ValueError):
        return ToolResult("pb_net: after and limit must be integers",
                          is_error=True)
    try:
        rows = _pb(cfg).net(filter=_text(args.get("filter", "")),
                            after=after, limit=limit)
    except pb_mod.PentestError as e:
        return ToolResult(f"pb_net failed: {e}", is_error=True)
    if not rows:
        return ToolResult("(no matching requests in the journal)",
                          meta={"pentest_pane": {"action": "refresh"}})
    out = []
    for r in rows:
        head = (f"[{r['seq']}] {r['method']} {r['url']} → "
                f"{r['status'] or 'failed'}  {r['mime']}")
        out.append(head)
        if r.get("req_body"):
            out.append(f"  request:  {r['req_body'][:600]}")
        if r.get("resp_body"):
            out.append(f"  response: {r['resp_body'][:1200]}")
        if r.get("text"):
            out.append(f"  note:     {r['text'][:200]}")
    return ToolResult(_truncate("\n".join(out), cfg.max_output_chars),
                      meta={"pentest_pane": {"action": "refresh"}})


def _tool_pb_tamper(args: dict, cfg) -> ToolResult:
    from . import pentest as pb_mod

    try:
        rule = _pb(cfg).tamper(
            _text(args.get("kind", "")), _text(args.get("match", "")),
            value=_text(args.get("value", "")),
            header=_text(args.get("header", "")),
            mime=_text(args.get("mime", "")))
    except pb_mod.PentestError as e:
        return ToolResult(f"pb_tamper failed: {e}", is_error=True)
    except Exception as e:  # noqa: BLE001
        return ToolResult(f"pb_tamper failed: {type(e).__name__}: {e}",
                          is_error=True)
    return ToolResult(
        f"rule {rule['id']} active: {rule['kind']} {rule['match']}"
        + (f" → {rule['value'][:80]}" if rule.get("value") else "")
        + "\nIt applies to every matching request from now on. "
          "pb_tamper with kind=block and the same match replaces nothing — "
          "rules stack, so clear the session to remove them.",
        meta={"pentest_pane": {"action": "refresh"}})


def _tool_pb_js(args: dict, cfg) -> ToolResult:
    from . import pentest as pb_mod

    script = _text(args.get("script", ""))
    if not script.strip():
        return ToolResult("pb_js needs a script", is_error=True)
    try:
        out = _pb(cfg).js(script)
    except pb_mod.PentestError as e:
        return ToolResult(f"pb_js failed: {e}", is_error=True)
    except Exception as e:  # noqa: BLE001
        return ToolResult(f"pb_js failed: {type(e).__name__}: {e}",
                          is_error=True)
    return ToolResult(_truncate(out or "(no value)", cfg.max_output_chars),
                      meta={"pentest_pane": {"action": "refresh"}})


def _tool_pb_close(args: dict, cfg) -> ToolResult:
    from . import pentest as pb_mod

    session = getattr(cfg, "_pentest_session", None)
    if session is None:
        return ToolResult("no pentest browser session is open")
    try:
        session.close()
    except Exception as e:  # noqa: BLE001
        return ToolResult(f"pb_close failed: {type(e).__name__}: {e}",
                          is_error=True)
    return ToolResult("pentest browser closed — the journal is kept",
                      meta={"pentest_pane": {"action": "hide"}})


def _tool_show_image(args: dict, cfg) -> ToolResult:
    """Put a picture in the operator's viewer. Display, not analysis."""
    from . import browser as browser_mod
    from . import images as images_mod

    raw = _text(args.get("path") or args.get("url") or "").strip()
    if not raw:
        return ToolResult("an image path or URL is required", is_error=True)
    if raw.lower().startswith(("http://", "https://")):
        try:
            clean = browser_mod.normalise_url(raw)
        except browser_mod.BrowserError as e:
            return ToolResult(str(e), is_error=True)
        scope = _scope_of(cfg)
        if scope is not None:
            allowed, reason = scope.allows(_host_of(clean))
            if not allowed:
                return ToolResult(
                    f"BLOCKED by scope guard — {_host_of(clean)}: {reason}",
                    is_error=True, meta={"blocked": True})
        outdir = _vision_outdir(cfg, _host_of(clean))
        path = browser_mod.download_image(clean, outdir / "shown-image")
        if path is None:
            return ToolResult(f"could not download {clean}", is_error=True)
    else:
        path = _resolve_image(cfg, raw)

    prepared = images_mod.prepare(path)
    if prepared is None:
        return ToolResult(f"not a readable image: {raw}", is_error=True)
    try:
        zoom = float(args.get("zoom") or 1.0)
    except (TypeError, ValueError):
        zoom = 1.0
    zoom = max(0.25, min(zoom, 16.0))
    width = args.get("width")
    if width is not None:
        try:
            width = max(20, min(int(width), 100))
        except (TypeError, ValueError):
            width = None
    caption = _text(args.get("caption") or "").strip()[:200]
    return ToolResult(
        f"showing {images_mod.describe(prepared)} in the image pane "
        f"(zoom {zoom * 100:.0f}%)",
        meta={"image_pane": {
            "path": str(prepared.path),
            "caption": caption,
            "zoom": zoom,
            "width": width,
        }},
    )


def _tool_watch_video(args: dict, cfg) -> ToolResult:
    """Metadata, thumbnail and sampled frames from a video."""
    from . import browser as browser_mod

    url = _text(args.get("url", "")).strip()
    if not url:
        return ToolResult("a url is required", is_error=True)
    try:
        clean = browser_mod.normalise_url(url)
    except browser_mod.BrowserError as e:
        return ToolResult(str(e), is_error=True)
    scope = _scope_of(cfg)
    if scope is not None:
        allowed, reason = scope.allows(_host_of(clean))
        if not allowed:
            return ToolResult(
                f"BLOCKED by scope guard — {_host_of(clean)}: {reason}",
                is_error=True, meta={"blocked": True})
    try:
        frames = max(0, min(int(args.get("frames", 4)), 8))
    except (TypeError, ValueError):
        frames = 4
    try:
        start = max(0.0, float(args.get("start", 0)))
    except (TypeError, ValueError):
        start = 0.0
    try:
        duration = max(1.0, min(float(args.get("duration", 20)), 120.0))
    except (TypeError, ValueError):
        duration = 20.0

    outdir = _vision_outdir(cfg, _host_of(clean))
    info, err = browser_mod.video_info(clean)
    thumb = None
    if info is not None and info.get("thumbnail"):
        thumb = browser_mod.download_thumbnail(str(info["thumbnail"]), outdir)
    shots: list[Path] = []
    frame_err = ""
    if frames:
        shots, frame_err = browser_mod.sample_frames(
            clean, outdir, frames=frames, start=start, duration=duration)
    if info is None and not shots:
        return ToolResult(f"watch_video failed: {err or frame_err}",
                          is_error=True)

    lines = [f"VIDEO: {clean}"]
    if info is not None:
        for key, label in (
            ("title", "TITLE"), ("channel", "CHANNEL"), ("duration", "DURATION_S"),
            ("view_count", "VIEWS"), ("like_count", "LIKES"),
            ("comment_count", "COMMENTS"), ("upload_date", "UPLOADED"),
            ("extractor", "EXTRACTOR"), ("is_live", "LIVE"),
        ):
            if info.get(key) not in (None, ""):
                lines.append(f"{label}: {info[key]}")
        if info.get("subtitles"):
            lines.append("SUBTITLES: " + ", ".join(info["subtitles"]))
        if info.get("automatic_captions"):
            lines.append("AUTO CAPTIONS: " + ", ".join(info["automatic_captions"]))
        if info.get("description"):
            lines.append("DESCRIPTION:\n" + str(info["description"])[:2500])
        lines.append(f"FORMATS: {info.get('formats') or 0}")
    if err and info is None:
        lines.append(f"METADATA ERROR: {err}")
    if frame_err:
        lines.append(f"FRAME ERROR: {frame_err}")
    if shots:
        lines.append(f"FRAMES ({len(shots)}, from {start:.0f}s for "
                     f"{duration:.0f}s): " + ", ".join(str(p) for p in shots))
    if thumb:
        lines.append(f"THUMBNAIL: {thumb}")
    images = ([str(thumb)] if thumb else []) + [str(p) for p in shots]
    return ToolResult(
        _truncate("\n".join(lines), cfg.max_output_chars),
        meta={"images": images, "title": (info or {}).get("title", ""),
              "channel": (info or {}).get("channel", ""),
              "evidence": str(outdir)},
    )


def _tool_generate_image(args: dict, cfg) -> ToolResult:
    """Generate one image and report where it landed.

    The heavy lifting is in ``imagegen``; this only coerces the model's
    arguments, because tool input is never schema-validated. A failure is an
    ordinary tool error, not an exception: the model should read the reason and
    decide what to do (fix the size, drop a field, or tell the operator a key is
    missing) rather than have the turn die.
    """
    from . import imagegen

    prompt = _text(args.get("prompt", "")).strip()
    if not prompt:
        return ToolResult("a prompt is required", is_error=True)
    model = _text(args.get("model", "")).strip() or None
    size = _text(args.get("size", "")).strip() or None
    dest = _text(args.get("dest", "")).strip() or None
    try:
        image = imagegen.generate(
            prompt,
            model=model,
            size=size,
            dest=dest,
            cfg=cfg,
            unsafe=cfg.unsafe,
        )
    except imagegen.ImageGenError as e:
        return ToolResult(f"image generation failed: {e}", is_error=True)

    return ToolResult(
        imagegen.describe(image, cfg.workdir),
        meta={"path": str(image.path), "model": image.model, "size": image.size},
    )


def _tool_report_finding(args: dict, cfg) -> ToolResult:
    """Accept a finding from a hunt agent and hand it back for publication.

    Nothing is written here. The finding travels out on the *tool_result*
    event's ``meta``, which is where ``hunt._run_agent`` picks it up and
    deduplicates it into the run. Keeping the side effect out of the tool is
    what lets it be tested without a campaign, and what stops a report from
    being written twice — once here and once when the wave harvests the agent's
    final text.

    The tool returns a confirmation the agent can read, because a model that
    cannot tell whether its report landed will report the same bug again on the
    next turn.
    """
    title = _text(args.get("title", "")).strip()
    evidence = _text(args.get("evidence", "")).strip()
    if not title:
        return ToolResult("report_finding: 'title' is required", is_error=True)
    if not evidence:
        # The contract already demands evidence. Enforcing it here rather than
        # only in the prompt is what keeps the tracker free of guesses: a model
        # that skips the evidence is told so, and the finding does not publish.
        return ToolResult(
            "report_finding: 'evidence' is required — quote the request, output "
            "or file:line that proves the bug. An unevidenced finding is a guess.",
            is_error=True,
        )

    severity = _text(args.get("severity", "")).strip().lower() or "info"
    return ToolResult(
        f"recorded: [{severity}] {title}",
        meta={"finding": {
            "title": title[:200],
            "severity": severity,
            "asset": _text(args.get("asset", "")).strip()[:300],
            "summary": _text(args.get("summary", "")).strip(),
            "evidence": evidence,
            "remediation": _text(args.get("remediation", "")).strip(),
        }},
    )


#: The campaign store, relative to state_dir. Kept as a literal here rather than
#: imported from hunt: hunt imports agent, agent imports this module, so reading
#: hunt's constant would close an import cycle. Pinned by a test instead — see
#: test_hunt.py's "hunt_findings" suite.
_HUNTS_DIR = "hunts"


def _read_frontmatter(text: str) -> dict:
    """The flat YAML frontmatter of a campaign artefact, as strings.

    The same shape ``hunt._read_frontmatter`` writes and reads. Duplicated
    deliberately — see ``_HUNTS_DIR`` — and only the handful of scalar fields
    this tool prints.
    """
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end < 0:
        return {}
    out: dict = {}
    for line in text[3:end].splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        out[key.strip()] = value.strip()
    return out


def _first_heading(text: str) -> str:
    for line in text.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return ""


def _campaign_dirs(state_dir: Path) -> list[Path]:
    """Every campaign directory, newest first.

    "Newest" is the most recently *written artefact* under the directory, not
    the directory's own mtime. The layout is one directory per scope now, so the
    directory carries no timestamp — and its mtime is not a usable substitute,
    because writing a new file into a directory does not touch the directory's
    mtime at all, while ``migrate_hunts`` moving files *into* one bumps it to
    now. A campaign that ran last week and was merged at boot would sort ahead
    of one that finished an hour ago. The artefacts' mtimes survive the move, so
    they are what decides it.
    """
    root = Path(state_dir) / _HUNTS_DIR
    if not root.is_dir():
        return []

    def newest_artefact(directory: Path) -> float:
        latest = 0.0
        for path in directory.rglob("*"):
            if not path.is_file():
                continue
            try:
                latest = max(latest, path.stat().st_mtime)
            except OSError:
                continue
        return latest

    dirs = [d for d in root.iterdir() if d.is_dir()]
    return sorted(dirs, key=newest_artefact, reverse=True)


def _scope_name(target: str) -> str:
    """The bare scope a target names — ``https://dev.example.com/login`` →
    ``dev.example.com``.

    The same reduction ``hunt.scope_name`` performs, duplicated for the same
    reason as ``_HUNTS_DIR``: reading hunt's would close an import cycle. The
    operator types whatever they think of the engagement — a host, a URL, a
    host with a port — and the campaign is filed under the bare scope, so the
    lookup has to reduce the same way or ``scope=https://x/login`` matches
    nothing.
    """
    text = str(target or "").strip()
    if not text:
        return ""
    text = re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", "", text)
    text = text.split("/", 1)[0]
    text = text.split("@")[-1]
    text = text.split(":", 1)[0]
    return text.lower()


#: A wave directory: ``wave-0``, ``wave-1``, … Duplicated from ``hunt`` for the
#: same import-cycle reason as ``_scope_name``.
_WAVE_DIR_RE = re.compile(r"^wave-(\d+)$")


def _finding_files(directory: Path) -> list[Path]:
    """Every finding report in a campaign, in wave order then by name.

    Both layouts, like ``hunt._finding_files``: ``wave-<n>/findings/*.md`` and
    the flat ``findings/*.md`` of a campaign the boot migration has not reached
    yet. Duplicated rather than imported — see ``_scope_name``.
    """
    out: list[Path] = []
    for child in sorted(directory.iterdir()):
        if child.is_dir() and _WAVE_DIR_RE.match(child.name):
            out.extend(sorted((child / "findings").glob("*.md")))
    flat = directory / "findings"
    if flat.is_dir():
        out.extend(sorted(flat.glob("*.md")))
    return out


def _plan_files(directory: Path) -> list[Path]:
    """Every wave plan in a campaign, current layout and legacy alike."""
    out: list[Path] = []
    for child in sorted(directory.iterdir()):
        if child.is_dir() and _WAVE_DIR_RE.match(child.name):
            out.extend(sorted(child.glob("plan*.md")))
    flat = directory / "plans"
    if flat.is_dir():
        out.extend(sorted(flat.glob("wave-*.md")))
    return out


#: Severity, worst first. Duplicated from ``hunt.VALID_SEVERITIES`` for the same
#: reason as the enum above — ``hunt`` imports ``agent``, which imports this
#: module, so the import cannot go the other way. The two are pinned together by
#: test_hunt.py's "hunt_findings" suite.
_SEVERITY_ORDER = {s: i for i, s in enumerate(
    ("critical", "high", "medium", "low", "info"))}


def _tool_hunt_findings(args: dict, cfg) -> ToolResult:
    """Read a campaign's findings, recon notes and plans off disk.

    This is the main agent's window onto a hunt. A hunt runs on its own Agent
    instances, so the main agent sees none of it — which is why an operator who
    stopped a wave and said "save the findings" was told nothing was found while
    a high-severity finding sat on disk. This reads what is actually there.

    Read-only, and bounded: it prints the findings, the newest recon note and
    the wave plans, each truncated, rather than handing back an entire campaign.
    """
    state_dir = Path(getattr(cfg, "state_dir", Path.home() / ".zimzilla"))
    scope = _text(args.get("scope", "")).strip()
    include = (_text(args.get("include", "")).strip().lower() or "findings")
    if include not in ("findings", "recon", "plans", "all"):
        return ToolResult(
            f"hunt_findings: unknown include {include!r} — use findings, "
            "recon, plans or all", is_error=True)

    campaigns = _campaign_dirs(state_dir)
    if not campaigns:
        return ToolResult(
            f"no /bug-hunt campaign has been recorded under "
            f"{state_dir / _HUNTS_DIR}")

    directory = None
    if scope:
        # Match on the directory's scope name and, failing that, on the target
        # recorded inside its findings — the directory name is derived, but the
        # frontmatter holds exactly what the operator typed. Both sides are
        # reduced first, so a URL or a host-with-port finds the campaign filed
        # under its bare scope.
        want = _scope_name(scope)
        for d in campaigns:
            if d.name.lower() == want:
                directory = d
                break
        if directory is None:
            for d in campaigns:
                for f in _finding_files(d):
                    try:
                        meta = _read_frontmatter(
                            f.read_text(encoding="utf-8", errors="replace"))
                    except OSError:
                        continue
                    if _scope_name(meta.get("target", "")) == want:
                        directory = d
                        break
                if directory is not None:
                    break
        if directory is None:
            names = ", ".join(d.name for d in campaigns[:8])
            return ToolResult(
                f"no campaign for {scope!r}. Known scopes: {names}")
    else:
        directory = campaigns[0]

    parts: list[str] = [f"campaign: {directory.name}  ({directory})"]

    finding_files = _finding_files(directory)

    if include in ("findings", "all"):
        if not finding_files:
            parts.append("\nFINDINGS: none were confirmed in this campaign.")
        else:
            # Worst first, the order `/findings` and the closing summary use. On
            # disk the files sort by wave then name, which buries a campaign's
            # one critical at position 20 of 43 — a reader skimming the list
            # would have to scan all of it to find the thing that matters most.
            # Ordered here rather than in `_finding_files` because that helper
            # feeds the "read the newest campaign's frontmatter" probe too, where
            # order is irrelevant and re-reading every file would not be.
            rows: list[tuple[tuple[int, int, str], str]] = []
            for path in finding_files:
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                meta = _read_frontmatter(text)
                severity = _text(meta.get("severity", "")).strip().lower()
                try:
                    wave = int(str(meta.get("wave", "")).strip())
                except (TypeError, ValueError):
                    wave = 0
                rows.append((
                    (_SEVERITY_ORDER.get(severity, len(_SEVERITY_ORDER)),
                     wave,
                     _first_heading(text) or path.stem),
                    f"\n- [{severity.upper() or '?'}] "
                    f"{_first_heading(text) or path.stem}\n"
                    f"  wave {meta.get('wave', '?')} · "
                    f"{meta.get('asset') or '(no asset)'} · "
                    f"found by {meta.get('agent', '?')}\n"
                    f"  file: {path}"))
            rows.sort(key=lambda r: r[0])
            parts.append(f"\nFINDINGS ({len(rows)}), worst first:")
            parts.extend(body for _, body in rows)

    if include in ("recon", "all"):
        notes = sorted(directory.glob("recon-*.md"))
        if not notes:
            parts.append(
                "\nRECON: no recon notes on disk for this campaign — it was "
                "run before recon was recorded, or recon produced nothing.")
        else:
            # Newest first, and only the newest in full: a scope can accumulate
            # many recon notes and the model does not need all of them.
            newest = notes[-1]
            body = newest.read_text(encoding="utf-8", errors="replace")
            body = body.split("\n---", 2)[-1] if body.startswith("---") else body
            parts.append(
                f"\nRECON ({len(notes)} note(s); newest {newest.name}):\n"
                f"{_truncate(body.strip(), 4000)}")

    if include in ("plans", "all"):
        plans = _plan_files(directory)
        if not plans:
            parts.append("\nPLANS: none recorded.")
        else:
            parts.append(f"\nPLANS ({len(plans)}):")
            for path in plans:
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                meta = _read_frontmatter(text)
                fallback = meta.get("fell_back", "false").lower() == "true"
                parts.append(
                    f"- wave {meta.get('wave', '?')}: "
                    f"{meta.get('agents', '?')} agents"
                    + (" (fixed vector fallback)" if fallback else "")
                    + f"  ·  {path}")

    parts.append(
        "\nRead a finding in full with read_file on its path. The campaign "
        "directory also holds the recon notes and the wave plans.")
    return ToolResult("\n".join(parts))


# ---- LDXHub document jobs ---------------------------------------------------
#
# Six services from https://gw.ldxhub.io, each a job: create, poll, fetch.
# LDXHub has no Messages endpoint (see ldxhub.py), so this is the integration
# surface — not a chat source. All of it is withheld until a key exists
# (LDXHUB_TOOLS / Agent.tool_schemas).

def _ldx_token() -> str:
    from . import ldxhub

    creds = ldxhub.load_credentials()
    if not creds:
        raise ToolError("no LDXHub key — run /ldxhub-api-setup")
    return creds[0]


def _ldx_entry(service: str, explicit: str = ""):
    from . import ldxhub

    token = _ldx_token()
    entry, err = ldxhub.resolve_entry(service, explicit, token=token)
    if entry is None:
        raise ToolError(err or f"no {service} model/engine available")
    return entry, token


def _ldx_object(value, name: str = "example_output") -> dict:
    """``example_output`` must arrive as a native JSON object. A string —
    even a JSON-encoded object — is rejected by the API with malformed_json,
    so coerce defensively and refuse anything that is not a dict."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            obj = json.loads(value)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            return obj
    raise ToolError(f"{name} must be a JSON object")


def _ldx_upload(path: str, cfg, token: str) -> str:
    from . import ldxhub

    src = resolve_in_jail(cfg.workdir, _text(path), cfg.unsafe, must_exist=True)
    file_id, err = ldxhub.upload_file(src, token)
    if err:
        raise ToolError(f"upload failed: {err}")
    return file_id


def _ldx_text(file_id: str, token: str, limit: int = 60000) -> str:
    from . import ldxhub

    with tempfile.NamedTemporaryFile(delete=False) as tf:
        tmp = Path(tf.name)
    try:
        err = ldxhub.download_file(file_id, token, tmp)
        if err:
            raise ToolError(f"download failed: {err}")
        data = tmp.read_bytes()
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    text = data.decode("utf-8", errors="replace")
    if len(text) > limit:
        text = text[:limit] + f"\n... [truncated — {len(data)} bytes total]"
    return text


def _ldx_deliver(inline: str | None, file_id: str | None, token: str, cfg,
                 dest: str = "", *, as_text: bool = False) -> ToolResult:
    from . import ldxhub

    parts: list[str] = []
    if inline:
        parts.append(inline)
    if not file_id:
        if not parts:
            raise ToolError("job finished with no output")
        return ToolResult("\n".join(parts))
    if dest:
        out = resolve_in_jail(cfg.workdir, _text(dest), cfg.unsafe)
        err = ldxhub.download_file(file_id, token, out)
        if err:
            raise ToolError(f"download failed: {err}")
        parts.append(f"wrote {display_path(cfg.workdir, out)}")
        return ToolResult("\n".join(parts))
    if as_text:
        parts.append(_ldx_text(file_id, token))
        return ToolResult("\n".join(parts))
    parts.append(f"output file id: {file_id} — pass dest to save it")
    return ToolResult("\n".join(parts))


def _ldx_job(service: str, payload: dict, token: str, cfg,
             dest: str = "", *, as_text: bool = False) -> ToolResult:
    from . import ldxhub

    job, err = ldxhub.run_job(service, payload, token)
    if job is None:
        raise ToolError(err or f"{service} job failed")
    inline, file_id, err = ldxhub.job_output(job)
    if err:
        raise ToolError(err)
    return _ldx_deliver(inline, file_id, token, cfg, dest, as_text=as_text)


def _tool_ldxhub_structflow(args: dict, cfg) -> ToolResult:
    prompt = _text(args.get("prompt", "")).strip()
    file_path = _text(args.get("file_path", "")).strip()
    if bool(prompt) == bool(file_path):
        raise ToolError("give exactly one of prompt or file_path")
    entry, token = _ldx_entry("structflow", _text(args.get("model", "")))
    payload: dict = {
        "model": entry.id,
        "system_prompt": _text(args.get("system_prompt", "")).strip()
            or "Produce the requested document exactly as specified.",
        "example_output": _ldx_object(args.get("example_output", {"result": ""})),
    }
    # inputs and file_id are mutually exclusive — the gateway 400s if both
    # are present, and requires exactly one.
    if file_path:
        payload["file_id"] = _ldx_upload(file_path, cfg, token)
    else:
        payload["inputs"] = [{"role": "user", "content": prompt}]
    return _ldx_job("structflow", payload, token, cfg, _text(args.get("dest", "")))


def _tool_ldxhub_analyze(args: dict, cfg) -> ToolResult:
    file_path = _text(args.get("file_path", "")).strip()
    prompt = _text(args.get("prompt", "")).strip()
    if not file_path or not prompt:
        raise ToolError("file_path and prompt are both required")
    entry, token = _ldx_entry("analyzedoc", _text(args.get("model", "")))
    payload = {
        "model": entry.id,
        "system_prompt": prompt,
        "example_output": _ldx_object(args.get("example_output", {"result": ""})),
        "file_id": _ldx_upload(file_path, cfg, token),
        "output_format": _text(args.get("output_format", "")) or "json",
    }
    return _ldx_job("analyzedoc", payload, token, cfg)


def _tool_ldxhub_extract(args: dict, cfg) -> ToolResult:
    file_path = _text(args.get("file_path", "")).strip()
    if not file_path:
        raise ToolError("file_path is required")
    entry, token = _ldx_entry("extractdoc", _text(args.get("engine", "")))
    payload = {
        "engine": entry.id,
        "file_id": _ldx_upload(file_path, cfg, token),
        "output_format": _text(args.get("output_format", "")) or "text",
    }
    return _ldx_job("extractdoc", payload, token, cfg, _text(args.get("dest", "")), as_text=True)


def _tool_ldxhub_convert(args: dict, cfg) -> ToolResult:
    file_path = _text(args.get("file_path", "")).strip()
    dest = _text(args.get("dest", "")).strip()
    mode = _text(args.get("mode", "")).strip()
    if not file_path or not dest:
        raise ToolError("file_path and dest are both required")
    if mode not in ("renderocr", "castdoc"):
        raise ToolError("mode must be 'renderocr' (OCR) or 'castdoc' (PDF)")
    entry, token = _ldx_entry(mode, _text(args.get("engine", "")))
    payload = {
        "engine": entry.id,
        "file_id": _ldx_upload(file_path, cfg, token),
        "output_format": _text(args.get("output_format", "")) or "docx",
    }
    if mode == "renderocr":
        langs = args.get("languages")
        if isinstance(langs, str) and langs.strip():
            langs = [p.strip() for p in langs.split(",") if p.strip()]
        if not isinstance(langs, list) or not langs:
            langs = ["en"]
        payload["languages"] = [str(x) for x in langs]
    return _ldx_job(mode, payload, token, cfg, dest)


def _tool_ldxhub_refine(args: dict, cfg) -> ToolResult:
    file_path = _text(args.get("file_path", "")).strip()
    if not file_path:
        raise ToolError("file_path is required")
    entry, token = _ldx_entry("refineloop", _text(args.get("model", "")))
    payload = {
        "model": entry.id,
        "file_id": _ldx_upload(file_path, cfg, token),
    }
    return _ldx_job("refineloop", payload, token, cfg, _text(args.get("dest", "")), as_text=True)


def _tool_ldxhub_list(args: dict, cfg) -> ToolResult:
    """List the live catalogs. Keyless is fine — they are public."""
    from . import ldxhub

    service = _text(args.get("service", "")).strip()
    if service and service not in ldxhub.SERVICES:
        raise ToolError(f"unknown service {service!r} — choose one of {', '.join(ldxhub.SERVICES)}")
    names = [service] if service else list(ldxhub.SERVICES)
    # No _ldx_token() here: browsing must work before /ldxhub-api-setup,
    # which is exactly when a catalog is most useful. Only the job tools
    # require a key.
    creds = ldxhub.load_credentials()
    token = creds[0] if creds else ""
    defaults = creds[1] if creds else {}
    parts: list[str] = []
    for name in names:
        entries, err = ldxhub.fetch_catalog(name, token)
        if entries is None:
            parts.append(f"{name}: {err}")
            continue
        kind = ldxhub.SERVICES[name]
        mark = defaults.get(name, "")
        parts.append(f"{name} ({len(entries)} {kind}):")
        for e in entries:
            star = " *" if e.id == mark else ""
            parts.append(f"  {e.summary}{star}")
    if not service:
        parts.append("\n'*' is the default for that service — change it with /ldxhub-models.")
    if not creds:
        parts.append("A key is needed to run a job, not to browse — "
                     "/ldxhub-api-setup.")
    return ToolResult("\n".join(parts))


# ---- pane messaging ---------------------------------------------------------

def _peer_root(cfg):
    from . import panes

    session = panes.current_session()
    if not session:
        raise ToolError("not running inside a ZimZilla tmux pane — "
                        "start with `zimzilla --panes` and split with ctrl+b h / ctrl+b v")
    return panes, panes.mailbox_root(cfg.state_dir, session), panes.current_agent() or "unknown"


def _tool_agent_peers(args: dict, cfg) -> ToolResult:
    panes, root, me = _peer_root(cfg)
    panes.register(root, me)
    others = [a for a in panes.known_agents(root) if a != me]
    if not others:
        return ToolResult(f"you are '{me}'. No other agents in this session yet.")
    return ToolResult(f"you are '{me}'. Peers: {', '.join(others)}")


def _tool_agent_send(args: dict, cfg) -> ToolResult:
    panes, root, me = _peer_root(cfg)
    panes.register(root, me)
    try:
        panes.send(root, me, _text(args.get("to", "")), _text(args.get("body", "")))
    except ValueError as e:
        return ToolResult(str(e), is_error=True)
    return ToolResult(f"sent to {_text(args.get('to', ''))}")


def _tool_agent_inbox(args: dict, cfg) -> ToolResult:
    panes, root, me = _peer_root(cfg)
    panes.register(root, me)
    msgs = panes.drain(root, me)
    if not msgs:
        return ToolResult("no new messages")
    return ToolResult(panes.format_messages(msgs))


def _tool_todo_set(args: dict, cfg) -> ToolResult:
    """Set or replace the model's todo list for this session.

    The model owns this list: it sets items when it starts a complex task,
    marks them done as it finishes them, and recalls them between turns so a
    long task never reads as "stopped with no progress". The harness stores the
    list and returns it on every call so the model can read its own state.
    """
    items = args.get("items")
    if items is None:
        return ToolResult("todo_set: 'items' is required", is_error=True)
    if not isinstance(items, list):
        return ToolResult("todo_set: 'items' must be a list", is_error=True)
    cleaned = []
    for item in items:
        if not isinstance(item, dict):
            return ToolResult("todo_set: each item must be an object", is_error=True)
        todo = _text(item.get("todo", "")).strip()
        if not todo:
            return ToolResult("todo_set: each item needs a 'todo'", is_error=True)
        cleaned.append({
            "id": str(item.get("id", "")) or todo,
            "todo": todo,
            "note": _text(item.get("note", "")).strip(),
            "status": str(item.get("status", "pending")).strip() or "pending",
        })
    return ToolResult(
        f"todo list set: {len(cleaned)} item(s)",
        meta={"todos": cleaned},
    )


def _tool_todo_recall(args: dict, cfg) -> ToolResult:
    """Return the model's current todo list, or one item by id."""
    todos = _text(args.get("all", "")).strip().lower() in ("1", "true", "yes", "on")
    # The harness keeps the live list in the agent; this tool is the read side.
    # The agent merges its stored list into the result meta.
    return ToolResult(
        "todo list recalled",
        meta={"todos": [], "all": todos},
    )


def _tool_todo_note(args: dict, cfg) -> ToolResult:
    """Attach a note to a todo item."""
    todo_id = _text(args.get("id", "")).strip()
    note = _text(args.get("note", "")).strip()
    if not todo_id:
        return ToolResult("todo_note: 'id' is required", is_error=True)
    if not note:
        return ToolResult("todo_note: 'note' is required", is_error=True)
    return ToolResult(
        f"note added to {todo_id}",
        meta={"todo_id": todo_id, "note": note},
    )


# ---- skills ----------------------------------------------------------------

def _skill_scan(cfg):
    """The skills on disk and the operator's selection, read fresh.

    Read at call time rather than cached on the agent: a skill added to
    ``.claude/skills`` mid-session is usable on the next call, and a pin set
    with ``/skills on`` takes effect immediately. The scan is a handful of
    ``stat`` calls — cheap enough that freshness is worth more than a cache.
    """
    from . import skills as skills_mod

    workdir = Path(getattr(cfg, "workdir", ".") or ".")
    state_dir = Path(getattr(cfg, "state_dir", "") or
                     (Path.home() / ".zimzilla"))
    skills = skills_mod.discover(workdir, state_dir)
    selection = skills_mod.Selection(state_dir=state_dir)
    return skills_mod, skills, selection


def _tool_skill_load(args: dict, cfg) -> ToolResult:
    """Load a skill's instructions: the activation half of progressive disclosure.

    The name comes from the menu in the system prompt. A miss is answered with
    the list of names that *do* exist rather than a bare "not found" — the
    usual cause is a model inventing a skill from its description, and showing
    it the real menu is what stops the next attempt being another guess.
    """
    skills_mod, skills, selection = _skill_scan(cfg)
    name = _text(args.get("name", "")).strip()
    if not name:
        return ToolResult("skill_load: 'name' is required", is_error=True)
    if not skills:
        return ToolResult(
            "skill_load: no skills are installed — nothing to load. "
            "Continue without one.", is_error=True)

    skill = skills_mod.find(skills, name)
    if skill is None:
        matches = skills_mod.ambiguous(skills, name)
        if len(matches) > 1:
            listed = ", ".join(s.name for s in matches[:12])
            return ToolResult(
                f"skill_load: {name!r} matches {len(matches)} skills: {listed} — "
                "say which one", is_error=True)
        listed = ", ".join(s.name for s in skills[:24]) or "(none)"
        return ToolResult(
            f"skill_load: no skill named {name!r}. Available: {listed}",
            is_error=True)

    if selection.is_disabled(skill.name):
        return ToolResult(
            f"skill_load: the operator has disabled {skill.name!r} — "
            "do not use it; continue without it", is_error=True)

    text = skills_mod.load_result(skill)
    # The load is recorded so /skills can show what is actually in use, and so
    # a frequently-needed skill sorts up. Not fatal if the state directory is
    # read-only — the instructions still load.
    try:
        selection.note_load(skill.name)
    except OSError:
        pass
    return ToolResult(
        text,
        meta={"skill": skill.name, "skill_path": str(skill.path or ""),
              "skill_root": str(skill.root or "")},
    )


def _tool_skill_list(args: dict, cfg) -> ToolResult:
    """The installed skills, as the model reads them back.

    The same menu the system prompt carries, but read at call time — so a
    skill the operator added, pinned, or disabled since the session started is
    reflected on the next call rather than on the next launch.
    """
    skills_mod, skills, selection = _skill_scan(cfg)
    if not skills:
        return ToolResult(
            "no skills installed. A skill is a folder with a SKILL.md in it; "
            "they live in <project>/.zimzilla/skills/ or ~/.zimzilla/skills/ "
            "(and the .claude/.opencode/.agents equivalents).")
    lines = [f"{len(skills)} skill(s) installed:"]
    for skill in selection.order(skills):
        if selection.is_disabled(skill.name):
            state = " [disabled by the operator]"
        elif selection.is_enabled(skill.name):
            state = " [pinned — already in your instructions]"
        elif skill.hidden:
            state = " [hidden from this list]"
        else:
            state = ""
        lines.append(f"  {skill.name}{state} — "
                     f"{skill.description or '(no description)'}")
    return ToolResult("\n".join(lines),
                      meta={"skills": [s.name for s in skills]})


# ---- shared remote-command pane -------------------------------------------

def _tool_rce_connect(args: dict, cfg) -> ToolResult:
    from . import rce as rce_mod
    try:
        session = rce_mod.manager_for(cfg).connect_http(
            cfg, url=_text(args.get("url", "")),
            parameter=_text(args.get("parameter", "cmd")) or "cmd",
            method=_text(args.get("method", "GET")) or "GET",
            kind=_text(args.get("kind", "http")) or "http",
            username=_text(args.get("username", "admin")),
            password=_text(args.get("password", "password")),
            security=_text(args.get("security", "low")) or "low",
            cookie=_text(args.get("cookie", "")),
            headers=args.get("headers") if isinstance(args.get("headers"), dict) else None,
            timeout=args.get("timeout", 30),
            session_id=_text(args.get("session_id", "")), source="model")
        return ToolResult(
            f"RCE verified and session {session['id']} opened. Use rce_exec for "
            f"remote commands.\n{json.dumps(session, indent=2)}",
            meta={"rce_pane": {"action": "show", "session": session}})
    except rce_mod.RCEError as exc:
        return ToolResult(str(exc), is_error=True,
                          meta={"rce_pane": {"action": "show"}})


def _tool_rce_listen(args: dict, cfg) -> ToolResult:
    from . import rce as rce_mod
    try:
        session = rce_mod.manager_for(cfg).listen_reverse(
            cfg, host=_text(args.get("host", "0.0.0.0")) or "0.0.0.0",
            port=args.get("port", 4444), wait=args.get("wait", 1),
            session_id=_text(args.get("session_id", "")), source="model")
        return ToolResult(
            f"Reverse-shell listener {session['id']} is active on {session['target']}. "
            "Launch the reverse payload through an existing RCE session, then use "
            "this listener with rce_sessions select and rce_exec.",
            meta={"rce_pane": {"action": "show", "session": session}})
    except rce_mod.RCEError as exc:
        return ToolResult(str(exc), is_error=True,
                          meta={"rce_pane": {"action": "show"}})


def _tool_rce_exec(args: dict, cfg) -> ToolResult:
    from . import rce as rce_mod
    try:
        result = rce_mod.manager_for(cfg).execute(
            cfg, _text(args.get("command", "")),
            session_id=_text(args.get("session_id", "")),
            timeout=args.get("timeout", 30), source="model")
        return ToolResult(result.render(), is_error=result.error,
                          meta={"exit": result.exit, "rce_seq": result.seq,
                                "rce_pane": {"action": "show",
                                             "session_id": result.session}})
    except rce_mod.RCEError as exc:
        return ToolResult(str(exc), is_error=True,
                          meta={"rce_pane": {"action": "show"}})


def _tool_rce_sessions(args: dict, cfg) -> ToolResult:
    from . import rce as rce_mod
    manager = rce_mod.manager_for(cfg)
    action = _text(args.get("action", "list")).lower() or "list"
    sid = _text(args.get("session_id", ""))
    try:
        if action == "list":
            sessions = manager.list_sessions()
            return ToolResult(json.dumps({"current": manager.current,
                                          "sessions": sessions}, indent=2),
                              meta={"rce_pane": {"action": "refresh"}})
        if action == "select":
            session = manager.select(sid)
            return ToolResult(f"current RCE session: {session['id']}",
                              meta={"rce_pane": {"action": "show", "session": session}})
        if action == "close":
            manager.close(sid, source="model")
            return ToolResult(f"closed RCE session: {sid or '(current)'}",
                              meta={"rce_pane": {"action": "refresh"}})
        return ToolResult("rce_sessions: action must be list, select or close",
                          is_error=True)
    except rce_mod.RCEError as exc:
        return ToolResult(str(exc), is_error=True)


def _tool_rce_history(args: dict, cfg) -> ToolResult:
    from . import rce as rce_mod
    try:
        after = int(args.get("after") or 0)
        limit = int(args.get("limit") or 100)
    except (TypeError, ValueError):
        return ToolResult("rce_history: after and limit must be integers", is_error=True)
    events = rce_mod.manager_for(cfg).history(
        after=after, limit=limit, session_id=_text(args.get("session_id", "")))
    return ToolResult(json.dumps(events, indent=2, ensure_ascii=False)
                      if events else "(no new RCE events)",
                      meta={"rce_pane": {"action": "refresh"}})


# ---- shared remote-command sessions ---------------------------------------


_DISPATCH = {
    "bash": _tool_bash,
    "read_file": _tool_read_file,
    "write_file": _tool_write_file,
    "edit_file": _tool_edit_file,
    "glob": _tool_glob,
    "grep": _tool_grep,
    "list_dir": _tool_list_dir,
    "search_web": _tool_web_search,
    "web_fetch": _tool_web_fetch,
    "browse": _tool_browse,
    "view_image": _tool_view_image,
    "draw_image": _tool_draw_image,
    "suite_history": _tool_suite_history,
    "suite_flow": _tool_suite_flow,
    "suite_repeater": _tool_suite_repeater,
    "suite_intruder": _tool_suite_intruder,
    "suite_crawl": _tool_suite_crawl,
    "suite_urls": _tool_suite_urls,
    "suite_seed": _tool_suite_seed,
    "suite_intercept": _tool_suite_intercept,
    "pb_open": _tool_pb_open,
    "pb_see": _tool_pb_see,
    "pb_act": _tool_pb_act,
    "pb_net": _tool_pb_net,
    "pb_tamper": _tool_pb_tamper,
    "pb_js": _tool_pb_js,
    "pb_close": _tool_pb_close,
    "show_image": _tool_show_image,
    "watch_video": _tool_watch_video,
    "generate_image": _tool_generate_image,
    "report_finding": _tool_report_finding,
    "hunt_findings": _tool_hunt_findings,
    "agent_peers": _tool_agent_peers,
    "agent_send": _tool_agent_send,
    "agent_inbox": _tool_agent_inbox,
    "ldxhub_structflow": _tool_ldxhub_structflow,
    "ldxhub_analyze": _tool_ldxhub_analyze,
    "ldxhub_extract": _tool_ldxhub_extract,
    "ldxhub_convert": _tool_ldxhub_convert,
    "ldxhub_refine": _tool_ldxhub_refine,
    "ldxhub_list": _tool_ldxhub_list,
    "todo_set": _tool_todo_set,
    "todo_recall": _tool_todo_recall,
    "todo_note": _tool_todo_note,
    "skill_load": _tool_skill_load,
    "skill_list": _tool_skill_list,
    "rce_connect": _tool_rce_connect,
    "rce_listen": _tool_rce_listen,
    "rce_exec": _tool_rce_exec,
    "rce_sessions": _tool_rce_sessions,
    "rce_history": _tool_rce_history,
}


def summarise_call(name: str, args: dict, cfg, max_len: int = 70) -> str:
    """One-line human label for a tool call, e.g. `$ nmap -sV host`."""
    if name == "bash":
        cmd = args.get("command", "")
        return "$ " + (cmd if len(cmd) <= max_len else cmd[: max_len - 1] + "…")
    if name in {"read_file", "write_file", "edit_file", "list_dir"}:
        return str(args.get("path", ""))
    if name == "glob":
        return f"{args.get('pattern','')}  in {args.get('path','.')}"
    if name == "grep":
        return f"/{args.get('pattern','')}/  in {args.get('path','.')}"
    if name == "search_web":
        q = str(args.get("query", ""))
        return q if len(q) <= max_len else q[: max_len - 1] + "…"
    if name == "web_fetch":
        u = str(args.get("url", ""))
        return u if len(u) <= max_len else u[: max_len - 1] + "…"
    if name == "browse":
        u = str(args.get("url", ""))
        return "$ " + (u if len(u) <= max_len else u[: max_len - 2] + "…")
    if name == "pb_open":
        u = str(args.get("url", ""))
        return "◈ " + (u if len(u) <= max_len else u[: max_len - 2] + "…")
    if name == "pb_act":
        act = str(args.get("action", "?"))
        mark = args.get("mark")
        label = f"◈ {act}" + (f" #{mark}" if mark is not None else "")
        if args.get("text"):
            label += f" {str(args['text'])[:30]!r}"
        return label
    if name == "pb_see":
        return "◈ see the page"
    if name == "pb_net":
        f = str(args.get("filter", "") or "")
        return "◈ net" + (f" {f}" if f else "")
    if name == "pb_tamper":
        return f"◈ tamper {args.get('kind', '?')} {str(args.get('match', ''))[:40]}"
    if name == "pb_js":
        s = str(args.get("script", ""))
        return "◈ js " + (s if len(s) <= max_len - 5 else s[: max_len - 6] + "…")
    if name == "pb_close":
        return "◈ close the browser"
    if name == "view_image":
        return str(args.get("path", ""))
    if name == "draw_image":
        dest = str(args.get("dest") or "a drawing")
        return "draw " + (dest if len(dest) <= max_len - 5 else dest[:max_len - 6] + "…")
    if name == "show_image":
        what = str(args.get("path") or args.get("url") or "")
        return "image " + (what if len(what) <= max_len - 6 else what[:max_len - 7] + "…")
    if name == "watch_video":
        u = str(args.get("url", ""))
        return "▶ " + (u if len(u) <= max_len else u[: max_len - 2] + "…")
    if name == "generate_image":
        prompt = str(args.get("prompt", ""))
        label = "image: " + prompt
        return label if len(label) <= max_len else label[: max_len - 1] + "…"
    if name in ("skill_load", "skill_list"):
        what = str(args.get("name", "") or "")
        label = "skill " + what if what else "skills"
        return label if len(label) <= max_len else label[: max_len - 1] + "…"
    if name == "report_finding":
        sev = str(args.get("severity", "info")).upper()
        title = str(args.get("title", ""))
        label = f"[{sev}] {title}"
        return label if len(label) <= max_len else label[: max_len - 1] + "…"
    if name.startswith("ldxhub_"):
        svc = name[len("ldxhub_"):]
        what = args.get("file_path") or args.get("service") or args.get("prompt") or ""
        what = str(what)
        label = f"ldxhub {svc} {what}".strip()
        return label if len(label) <= max_len else label[: max_len - 1] + "…"
    from . import mcp as mcp_mod
    if mcp_mod.is_mcp_tool(name):
        # The exposed name already carries the server, so the label is the call
        # as the operator will recognise it: which server, which tool, and the
        # first argument that says what it is acting on.
        found = mcp_mod.registry().find(name)
        if found is not None:
            _, tool = found
            label = f"mcp {tool.server}: {tool.name}"
        else:
            label = name
        first = next((str(v) for v in (args or {}).values() if str(v).strip()), "")
        if first:
            label = f"{label} {first}"
        return label if len(label) <= max_len else label[: max_len - 1] + "…"
    return shlex.quote(str(args))[:max_len]
